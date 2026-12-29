"""Zero-bloat FastAPI backend API for ``iep-studio serve``.

Serves static frontend files from ``src/immersive_epub_studio/web_ui/`` when present
and falls back to JSON status on ``GET /``. API keys are held strictly in memory for
the active translation task and are never persisted to SQLite, disk, or logs.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import re
import shutil
import tempfile
import sqlite3
import uuid
import zipfile
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from lxml import etree
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from starlette.background import BackgroundTask

from . import __version__
from .context import build_chapter_labels, build_glossary_sample
from .engine import SUPPORTED_LANGUAGES, select_eligible_units, translate_epub
from .errors import LicenseError, ProviderError, StudioError
from .exporter import export_epub
from .jobdb import JobStore
from .license import (
    activate_license,
    current_license_status,
    remove_license_token,
)
from .preview import chapter_preview
from .providers import PROVIDER_PRESETS, OpenAICompatClient, ProviderConfig, resolve_provider_config
from .segments import parse_protected
from .web_jobs import WEB_MODELS, WebJob

WEB_UI_DIR = Path(__file__).resolve().parent / "web_ui"
MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MB safety guard


class LicenseActivateRequest(BaseModel):
    key: str


class ProviderRequest(BaseModel):
    provider: str = "openai"
    model: str = ""
    base_url: str = ""
    api_key: str = ""

    def resolve(self) -> ProviderConfig:
        model = self.model or WEB_MODELS.get(self.provider, ("",))[0]
        try:
            return resolve_provider_config(
                self.provider, model=model, base_url=self.base_url, api_key=self.api_key,
            )
        except ProviderError as exc:
            raise HTTPException(400, str(exc)) from exc


class QueueRequest(ProviderRequest):
    job_ids: list[str] = Field(min_length=1)
    source_lang: str = "auto"
    target_lang: str = Field(default="zh-CN", pattern=r"^[a-zA-Z0-9_-]{1,48}$")
    mode: Literal["bilingual", "target-only"] = "bilingual"
    workers: int = 1
    apply_glossary: bool = False
    glossary: bool = False


class Term(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    source: str = Field(min_length=1, max_length=500)
    target: str = Field(min_length=1, max_length=1000)
    note: str = Field(default="", max_length=2000)


class EditRequest(BaseModel):
    translation: str
    previous: str


def _license_summary(
    *,
    token_override: str | None = None,
    public_key: str | None = None,
) -> dict[str, Any]:
    st = current_license_status(token_override=token_override, public_key=public_key)
    return {
        "active": st.active,
        "tier": "pro" if st.active else "free",
        "license_id": st.license_id,
    }


def _safe_filename(name: str) -> str:
    base = Path(name or "book.epub").name
    cleaned = re.sub(r"[^\w. -]+", "_", base).strip("._")
    if not cleaned:
        cleaned = "book.epub"
    if not cleaned.lower().endswith(".epub"):
        cleaned += ".epub"
    return cleaned


def _parse_bool(raw: str | bool | None) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    return raw.strip().lower() in ("1", "true", "yes", "on")


def create_app(
    *,
    web_ui_dir: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    license_public_key: str | None = None,
    exchange_endpoint: str | None = None,
    data_root: Path | None = None,
) -> FastAPI:
    """Create the local FastAPI application for ``iep-studio serve``."""
    static_root = (web_ui_dir or WEB_UI_DIR).resolve()
    default_root = Path.home() / ".local" / "share" / "immersive-epub-studio" / "web"
    jobs_root = Path(data_root or os.getenv("IEP_STUDIO_DATA_DIR") or default_root).resolve()
    jobs_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    jobs: dict[str, WebJob] = {}
    app = FastAPI(title="Immersive EPUB Studio Local API", version=__version__)

    queue_lock = asyncio.Lock()
    for directory in sorted(jobs_root.iterdir(), key=lambda path: path.stat().st_mtime):
        if re.fullmatch("[a-f0-9]{12}", directory.name):
            try:
                jobs[directory.name] = WebJob.restore(directory)
            except (StudioError, ValueError, TypeError, sqlite3.Error):
                # One missing or damaged checkpoint should not hide other books.
                continue

    app.state.jobs = jobs
    app.state.jobs_root = jobs_root

    def update_ready_estimates() -> None:
        lic = current_license_status(public_key=license_public_key)
        for job in jobs.values():
            if job.status == "ready":
                try:
                    with JobStore(job.job_dir, readonly=True) as store:
                        job.measure(store, lic)
                except StudioError:
                    job.status = "failed"
                    job.error = "Source EPUB unavailable. Add the book again."

    update_ready_estimates()

    @app.get("/api/status")
    async def api_status() -> dict[str, Any]:
        providers = [
            {
                "id": p.id,
                "label": p.label,
                "base_url": p.base_url,
                "default_model": WEB_MODELS[p.id][0] if p.id in WEB_MODELS else p.default_model,
                "rates": WEB_MODELS[p.id][1:] if p.id in WEB_MODELS else None,
                "requires_api_key": p.requires_api_key,
                "notes": p.notes,
            }
            for p in PROVIDER_PRESETS.values()
        ]
        return {
            "version": __version__,
            "license": _license_summary(public_key=license_public_key),
            "providers": providers,
            "languages": SUPPORTED_LANGUAGES,
        }

    @app.post("/api/license/activate")
    async def api_license_activate(body: LicenseActivateRequest) -> JSONResponse:
        try:
            st = activate_license(
                body.key,
                exchange_endpoint=exchange_endpoint,
                public_key=license_public_key,
                persist=True,
            )
        except LicenseError as exc:
            return JSONResponse(
                status_code=400,
                content={
                    "active": False,
                    "tier": "free",
                    "license_id": None,
                    "error": str(exc),
                },
            )
        update_ready_estimates()
        return JSONResponse(
            content={
                "active": st.active,
                "tier": "pro" if st.active else "free",
                "license_id": st.license_id,
            }
        )

    @app.post("/api/license/deactivate")
    async def api_license_deactivate() -> dict[str, bool]:
        remove_license_token()
        update_ready_estimates()
        return {"ok": True}

    def require_pro() -> None:
        if not current_license_status(public_key=license_public_key).active:
            raise HTTPException(403, "Batch translation and automatic extraction require Pro Lifetime.")

    def find_job(job_id: str) -> WebJob:
        if job_id not in jobs:
            raise HTTPException(404, "Job not found.")
        return jobs[job_id]

    glossary_path = jobs_root / "glossary.json"

    def read_terms() -> list[dict]:
        return json.loads(glossary_path.read_text(encoding="utf-8")) if glossary_path.exists() else []

    @app.get("/api/glossary")
    async def get_terms() -> list[dict]:
        return read_terms()

    @app.put("/api/glossary")
    async def save_terms(body: list[Term]) -> list[dict]:
        if len({term.source for term in body}) != len(body):
            raise HTTPException(400, "Each source term must be unique.")
        terms = [term.model_dump() for term in body]
        temporary = glossary_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(terms, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(glossary_path)
        return terms

    @app.post("/api/glossary/import")
    async def import_terms(file: UploadFile) -> list[dict]:
        try:
            if file.size and file.size > 2_000_000:
                raise HTTPException(413, "Choose a JSON glossary under 2 MB.")
            raw = json.loads(await file.read())
            if isinstance(raw, dict):
                raw = [{"source": k, "target": v} for k, v in raw.items()]
            terms = TypeAdapter(list[Term]).validate_python(raw)
        except ValueError as exc:
            raise HTTPException(400, "Use a JSON term list or a source-to-translation object.") from exc
        if len({term.source for term in terms}) != len(terms):
            raise HTTPException(400, "Duplicate source term in glossary.")
        merged = {term["source"]: Term(**term) for term in read_terms()}
        merged.update({term.source: term for term in terms})
        return await save_terms(list(merged.values()))

    @app.get("/api/glossary/export")
    async def export_terms() -> JSONResponse:
        return JSONResponse(read_terms(), headers={"Content-Disposition": 'attachment; filename="glossary.json"'})

    @app.post("/api/jobs/{job_id}/extract")
    async def extract(job_id: str, body: ProviderRequest, target_lang: str = "zh-CN", source_lang: str = "auto"):
        require_pro()
        job = find_job(job_id)
        with JobStore(job.job_dir, readonly=True) as store:
            sample = build_glossary_sample(store, build_chapter_labels(store, job.input_path))
            if source_lang == "auto":
                source_lang = store.meta("source_language")
        async with OpenAICompatClient(body.resolve(), transport=transport) as client:
            terms = await client.extract_glossary(sample, source_lang=source_lang, target_lang=target_lang)
        return [{"source": k, "target": v, "note": ""} for k, v in terms.items()]

    @app.exception_handler(StudioError)
    async def studio_error(request, exc):
        return JSONResponse({"detail": str(exc).replace(str(jobs_root), "Studio")}, status_code=400)

    async def stage(file: UploadFile) -> WebJob:
        if not file.filename or not file.filename.lower().endswith(".epub"):
            raise HTTPException(400, "Choose an EPUB file.")
        filename = _safe_filename(file.filename)
        directory = jobs_root / uuid.uuid4().hex[:12]
        directory.mkdir(mode=0o700)
        path = directory / filename
        try:
            with path.open("wb") as dest:
                while chunk := await file.read(1 << 20):
                    if dest.tell() + len(chunk) > MAX_UPLOAD_BYTES:
                        raise HTTPException(413, "EPUB file exceeds 100 MB limit.")
                    dest.write(chunk)
            with JobStore.create_or_open(str(directory / "checkpoint"), str(path), target_lang="zh-CN")[0] as store:
                store.set_meta("detected_language", store.meta("source_language"))
                return WebJob.create(directory, filename, store, current_license_status(public_key=license_public_key))
        except (StudioError, ValueError, KeyError, zipfile.BadZipFile, OSError) as exc:
            shutil.rmtree(directory, ignore_errors=True)
            raise HTTPException(400, "Cannot read this EPUB. Check the archive and try again.") from exc
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise

    @app.post("/api/books")
    async def upload_books(files: list[UploadFile] = File(...)):
        if len(files) > 1:
            require_pro()
        staged = []
        try:
            for file in files:
                staged.append(await stage(file))
        except BaseException:
            for job in staged:
                shutil.rmtree(job.directory, ignore_errors=True)
            raise
        jobs.update({job.job_id: job for job in staged})
        return [job.to_response() for job in staged]

    async def run(job: WebJob, config: ProviderConfig, workers: int, batch: bool) -> None:
        try:
            async with queue_lock:
                if batch or job.auto_glossary:
                    require_pro()
                job.status = "running"
                report = await translate_epub(
                    job.input_path, output_path=str(job.output_path), job_dir=job.job_dir,
                    provider_config=config, target_lang=job.target_lang, source_lang=job.source_lang,
                    mode=job.mode, workers=workers, glossary_pass=job.auto_glossary,
                    resume=True, license_public_key=license_public_key, transport=transport,
                    on_progress=lambda snapshot: job.progress(snapshot["chapters"]), on_usage=job.account,
                )
                job.free_tier_capped = report.free_tier_capped
                if report.paused or report.last_error or not report.output_path:
                    job.status = "failed"
                    job.error = report.last_error or "No translated content. Check the book and trial limits."
                else:
                    job.status = "completed"
        except asyncio.CancelledError:
            job.status = "paused"
            raise
        except HTTPException as exc:
            job.status = "failed"
            job.error = exc.detail
        except StudioError as exc:
            job.status = "failed"
            job.error = str(exc).replace(str(jobs_root), "Studio")
        except Exception:
            job.status = "failed"
            job.error = "Translation interrupted. Check the book and provider, then resume."
        finally:
            with JobStore(job.job_dir) as store:
                job.refresh(store)
                job.save(store)
            job.task = None

    @app.post("/api/queue")
    async def enqueue(body: QueueRequest):
        batch = len(body.job_ids) > 1
        if batch or body.glossary:
            require_pro()
        if len(set(body.job_ids)) != len(body.job_ids):
            raise HTTPException(400, "Duplicate book in queue.")
        selected = [find_job(job_id) for job_id in body.job_ids]
        lic = current_license_status(public_key=license_public_key)
        if not lic.active and any(job.active for job in jobs.values()):
            raise HTTPException(409, "Free Trial runs one book at a time.")
        config = body.resolve()
        for job in selected:
            if job.active or (job.status == "completed" and not (lic.active and job.free_tier_capped)):
                raise HTTPException(409, "Book already queued or completed.")
            if job.auto_glossary:
                require_pro()
            with JobStore(job.job_dir) as store:
                store.verify_source()
                if store.meta("tier") == "pro_lifetime" and not lic.active:
                    raise HTTPException(403, "Reactivate Pro to resume this Pro checkpoint.")

        glossary = {term["source"]: term["target"] for term in read_terms()} if body.apply_glossary else {}
        for job in selected:
            with JobStore(job.job_dir) as store:
                if job.status == "ready":
                    source = store.meta("detected_language") if body.source_lang == "auto" else body.source_lang
                    store.set_meta("source_language", source)
                    store.set_meta("target_language", body.target_lang)
                    store.set_meta("mode", body.mode)
                    store.set_meta("glossary_json", json.dumps(glossary, ensure_ascii=False))
                    job.auto_glossary = body.glossary
                else:
                    store.con.execute("UPDATE units SET tries=0 WHERE status='failed'")
                job.provider = config.provider
                job.model = config.model
                preset = PROVIDER_PRESETS.get(config.provider)
                job.custom_endpoint = not preset or config.base_url != preset.base_url
                job.error = None
                job.refresh(store)
                job.measure(store, lic)
                job.status = "queued"
                job.save(store)
            job.task = asyncio.create_task(run(job, config, body.workers, batch))
        return [job.to_response() for job in selected]

    @app.post("/api/jobs")
    async def api_create_job(
        file: UploadFile = File(...), provider: str = Form("openai"), base_url: str = Form(""),
        api_key: str = Form(""), model: str = Form(""), target_lang: str = Form("zh-CN"),
        source_lang: str = Form("auto"), mode: str = Form("bilingual"), workers: int = Form(1),
        glossary: str = Form("false"), apply_glossary: bool = Form(False),
    ) -> dict:
        if _parse_bool(glossary):
            require_pro()
        try:
            body = QueueRequest(
                job_ids=["upload"], provider=provider, base_url=base_url, api_key=api_key, model=model,
                target_lang=target_lang, source_lang=source_lang, mode=mode, workers=workers,
                glossary=_parse_bool(glossary), apply_glossary=apply_glossary,
            )
        except ValidationError as exc:
            raise HTTPException(400, "Invalid language or output mode.") from exc
        body.resolve()
        job = await stage(file)
        jobs[job.job_id] = job
        body.job_ids = [job.job_id]
        try:
            return (await enqueue(body))[0]
        except Exception:
            jobs.pop(job.job_id)
            shutil.rmtree(job.directory, ignore_errors=True)
            raise

    @app.post("/api/jobs/{job_id}/pause")
    async def pause(job_id: str):
        job = find_job(job_id)
        if job.task and job.active:
            task = job.task
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if job.task is task:
                job.status = "paused"
                job.task = None
                with JobStore(job.job_dir) as store:
                    job.save(store)
        return job.to_response()

    @app.get("/api/jobs")
    async def list_jobs():
        return [job.to_response() for job in jobs.values()]

    @app.get("/api/jobs/{job_id}")
    async def api_get_job(job_id: str):
        return find_job(job_id).to_response()

    @app.delete("/api/jobs/{job_id}")
    async def remove_job(job_id: str):
        job = find_job(job_id)
        if job.active:
            raise HTTPException(409, "Pause translation first.")
        shutil.rmtree(job.directory)
        del jobs[job_id]
        return {"ok": True}

    @app.get("/api/jobs/{job_id}/preview/{chapter}")
    def preview(job_id: str, chapter: int):
        job = find_job(job_id)
        if not 0 <= chapter < len(job.chapters):
            raise HTTPException(404, "Chapter not found.")
        with JobStore(job.job_dir, readonly=True) as store:
            return chapter_preview(store, job.chapters[chapter]["doc"])

    def editable(job: WebJob, store: JobStore, uid: str):
        if job.active:
            raise HTTPException(409, "Pause the translation before editing.")
        row = store.con.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
        if not row or row["doc"] not in job.labels:
            raise HTTPException(404, "Paragraph not found.")
        lic = current_license_status(public_key=license_public_key)
        selection = select_eligible_units(store, job.input_path, license_status=lic)
        if uid not in selection.selected_ids or (not lic.active and store.meta("tier") == "pro_lifetime"):
            raise HTTPException(403, "Paragraph outside the trial limits.")
        if row["status"] != "completed":
            raise HTTPException(409, "Translate this paragraph first.")
        return row

    def validate_translation(row, text: str):
        if not text.strip():
            raise HTTPException(400, "Translation cannot be empty.")
        try:
            # XML rejects control characters even in paragraphs without inline markup.
            etree.Element("p").text = text
            parse_protected(text, json.loads(row["tokens"]), source=row["source"])
        except ValueError as exc:
            raise HTTPException(400, "Unsupported XML character.") from exc

    @app.post("/api/jobs/{job_id}/units/{uid}/retranslate")
    async def suggest(job_id: str, uid: str, body: ProviderRequest):
        job = find_job(job_id)
        with JobStore(job.job_dir, readonly=True) as store:
            row = editable(job, store, uid)
            glossary = store.glossary()
        async with queue_lock:
            async with OpenAICompatClient(body.resolve(), transport=transport) as client:
                result = await client.translate_batch(
                    [dict(row, chapter=job.labels[row["doc"]])], source_lang=job.source_lang,
                    target_lang=job.target_lang, glossary=glossary,
                )
        text = result.get(uid, "")
        validate_translation(row, text)
        return {"translation": text}

    @app.put("/api/jobs/{job_id}/units/{uid}")
    async def revise(job_id: str, uid: str, body: EditRequest):
        job = find_job(job_id)
        with JobStore(job.job_dir) as store:
            store.lock()
            row = editable(job, store, uid)
            if body.previous != row["translation"]:
                raise HTTPException(409, "This paragraph has changed. Reopen the chapter to review it.")
            validate_translation(row, body.translation)
            store.con.execute("UPDATE units SET translation=? WHERE id=?", (body.translation, uid))
            if job.status == "completed":
                export_epub(
                    store, str(job.output_path), allow_partial=store.meta("tier") == "free",
                    trial=job.free_tier_capped,
                )
            store.commit()
        return {"ok": True}

    def ready_path(job: WebJob) -> Path:
        if job.status != "completed" or not job.output_path.is_file():
            raise HTTPException(409, "Translated EPUB is not ready yet.")
        return job.output_path

    @app.get("/api/jobs/{job_id}/download")
    async def api_download_job(job_id: str) -> FileResponse:
        path = ready_path(find_job(job_id))
        return FileResponse(path, media_type="application/epub+zip", filename=path.name)

    @app.get("/api/bundle")
    def download_bundle(ids: str):
        require_pro()
        paths = [ready_path(find_job(key)) for key in dict.fromkeys(ids.split(","))]
        with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as temp:
            path = Path(temp.name)
        try:
            with zipfile.ZipFile(path, "w") as bundle:
                for index, book in enumerate(paths, 1):
                    bundle.write(book, arcname=f"{index:02d}-{book.name}")
            return FileResponse(path, filename="translations.zip", background=BackgroundTask(path.unlink))
        except Exception:
            path.unlink(missing_ok=True)
            raise

    @app.get("/")
    async def serve_index():
        index_path = static_root / "index.html"
        if index_path.is_file():
            return FileResponse(index_path, media_type="text/html; charset=utf-8")
        return {"ok": True, "service": "immersive-epub-studio-local"}

    @app.get("/{asset_path:path}")
    async def serve_static(asset_path: str):
        if asset_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API endpoint not found.")
        if not static_root.is_dir():
            raise HTTPException(status_code=404, detail="Static frontend not installed.")
        candidate = (static_root / asset_path).resolve()
        try:
            candidate.relative_to(static_root)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail="Forbidden path.") from exc
        if candidate.is_file():
            media_type, _ = mimetypes.guess_type(str(candidate))
            return FileResponse(candidate, media_type=media_type or "application/octet-stream")
        index_path = static_root / "index.html"
        if index_path.is_file() and not Path(asset_path).suffix:
            return FileResponse(index_path, media_type="text/html; charset=utf-8")
        raise HTTPException(status_code=404, detail="Not found.")

    return app
