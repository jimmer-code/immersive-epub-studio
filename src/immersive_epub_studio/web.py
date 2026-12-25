"""Zero-bloat FastAPI backend API for ``iep-studio serve``.

Serves static frontend files from ``src/immersive_epub_studio/web_ui/`` when present
and falls back to JSON status on ``GET /``. API keys are held strictly in memory for
the active translation task and are never persisted to SQLite, disk, or logs.
"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from . import __version__
from .engine import SUPPORTED_LANGUAGES, select_eligible_units, translate_epub
from .errors import LicenseError, ProviderError, StudioError
from .jobdb import JobStore
from .license import (
    current_license_status,
    activate_license,
    remove_license_token,
)
from .providers import PROVIDER_PRESETS, resolve_provider_config

WEB_UI_DIR = Path(__file__).resolve().parent / "web_ui"
MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MB safety guard


class LicenseActivateRequest(BaseModel):
    key: str


@dataclass(slots=True)
class WebJob:
    job_id: str
    filename: str
    status: str  # "queued" | "running" | "completed" | "failed"
    input_path: str
    output_path: str
    job_dir: str
    work_dir: str
    chapters_done: int = 0
    chapters_total: int = 0
    progress_pct: float = 0.0
    free_tier_capped: bool = False
    error: str | None = None
    chapters: list[dict[str, object]] = field(default_factory=list)
    task: asyncio.Task[None] | None = None

    def to_response(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "job_id": self.job_id,
            "status": self.status,
            "chapters_done": self.chapters_done,
            "chapters_total": self.chapters_total,
            "progress_pct": self.progress_pct,
            "free_tier_capped": self.free_tier_capped,
        }
        if self.error:
            payload["error"] = self.error
        if self.status == "completed" and os.path.isfile(self.output_path):
            payload["download_url"] = f"/api/jobs/{self.job_id}/download"
        if self.chapters:
            payload["chapters"] = self.chapters
        return payload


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
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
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
    jobs_root = Path(data_root) if data_root else Path(tempfile.mkdtemp(prefix="iep-studio-web-"))
    jobs_root.mkdir(parents=True, exist_ok=True)
    jobs: dict[str, WebJob] = {}
    app = FastAPI(title="Immersive EPUB Studio Local API", version=__version__)

    app.state.jobs = jobs
    app.state.jobs_root = jobs_root

    @app.get("/api/status")
    async def api_status() -> dict[str, Any]:
        providers = [
            {
                "id": p.id,
                "label": p.label,
                "base_url": p.base_url,
                "default_model": p.default_model,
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
        return {"ok": True}

    @app.post("/api/jobs")
    async def api_create_job(
        file: UploadFile = File(...),
        provider: str = Form("openai"),
        base_url: str = Form(""),
        api_key: str = Form(""),
        model: str = Form(""),
        target_lang: str = Form("zh-CN"),
        source_lang: str = Form("auto"),
        mode: str = Form("bilingual"),
        workers: int = Form(1),
        glossary: str = Form("false"),
    ) -> dict[str, Any]:
        if mode not in ("bilingual", "target-only"):
            raise HTTPException(status_code=400, detail="mode must be 'bilingual' or 'target-only'.")

        use_glossary = _parse_bool(glossary)
        lic = current_license_status(public_key=license_public_key)
        if use_glossary and not lic.active:
            raise HTTPException(
                status_code=403,
                detail="Automatic glossary extraction requires a Pro Lifetime license.",
            )

        try:
            provider_config = resolve_provider_config(
                provider,
                base_url=base_url or None,
                model=model or None,
                api_key=api_key or None,
            )
        except ProviderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        safe_name = _safe_filename(file.filename or "book.epub")
        job_id = uuid.uuid4().hex[:12]
        work_dir = jobs_root / job_id
        work_dir.mkdir(parents=True, exist_ok=True)
        input_path = work_dir / safe_name
        job_dir = work_dir / "checkpoint"
        stem = Path(safe_name).stem
        safe_lang = re.sub(r"[^A-Za-z0-9_-]+", "-", target_lang.lower()).strip("-") or "target"
        out_suffix = "bilingual" if mode == "bilingual" else safe_lang
        output_path = work_dir / f"{stem}.{out_suffix}.epub"

        total_bytes = 0
        try:
            with open(input_path, "wb") as dest:
                while chunk := await file.read(1 << 20):
                    total_bytes += len(chunk)
                    if total_bytes > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail="EPUB file exceeds 100 MB limit.")
                    dest.write(chunk)
            if total_bytes == 0:
                raise HTTPException(status_code=400, detail="Uploaded EPUB file is empty.")

            # Validate archive upfront and compute chapter count + free-tier cap synchronously.
            with JobStore.create_or_open(
                str(job_dir),
                str(input_path),
                target_lang=target_lang,
                source_lang=source_lang,
                mode=mode,
                resume=False,
            )[0] as store:
                sel = select_eligible_units(store, str(input_path), license_status=lic)
                initial_chapters = store.chapter_progress()
        except HTTPException:
            shutil.rmtree(work_dir, ignore_errors=True)
            raise
        except StudioError as exc:
            shutil.rmtree(work_dir, ignore_errors=True)
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        web_job = WebJob(
            job_id=job_id,
            filename=safe_name,
            status="queued",
            input_path=str(input_path),
            output_path=str(output_path),
            job_dir=str(job_dir),
            work_dir=str(work_dir),
            chapters_done=0,
            chapters_total=sel.chapters_total,
            progress_pct=0.0,
            free_tier_capped=sel.free_tier_capped,
            chapters=initial_chapters,
        )
        jobs[job_id] = web_job

        def on_progress(snapshot: dict[str, object]) -> None:
            web_job.chapters_done = int(snapshot.get("chapters_done") or 0)
            web_job.chapters_total = int(snapshot.get("chapters_total") or web_job.chapters_total)
            web_job.progress_pct = float(snapshot.get("progress_pct") or 0.0)
            web_job.free_tier_capped = bool(snapshot.get("free_tier_capped"))
            chapters = snapshot.get("chapters")
            if isinstance(chapters, list):
                web_job.chapters = chapters

        async def runner() -> None:
            web_job.status = "running"
            try:
                report = await translate_epub(
                    web_job.input_path,
                    output_path=web_job.output_path,
                    job_dir=web_job.job_dir,
                    provider_config=provider_config,
                    target_lang=target_lang,
                    source_lang=source_lang,
                    mode=mode,
                    workers=workers,
                    glossary_pass=use_glossary,
                    resume=True,
                    allow_partial=False,
                    license_public_key=license_public_key,
                    transport=transport,
                    on_progress=on_progress,
                )
                web_job.chapters_done = report.chapters_done
                web_job.chapters_total = report.chapters_total
                web_job.progress_pct = (
                    round((report.chapters_done / report.chapters_total) * 100, 1)
                    if report.chapters_total
                    else 100.0
                )
                web_job.free_tier_capped = report.free_tier_capped
                if report.paused or (not report.output_path and report.last_error):
                    web_job.status = "failed"
                    web_job.error = report.last_error or "Translation stopped before completion."
                elif report.output_path:
                    web_job.status = "completed"
                    web_job.progress_pct = 100.0 if not report.free_tier_capped else web_job.progress_pct
                    web_job.error = report.last_error
                else:
                    web_job.status = "failed"
                    web_job.error = report.last_error or "No output EPUB was produced."
            except Exception as exc:
                web_job.status = "failed"
                web_job.error = str(exc)

        web_job.task = asyncio.create_task(runner())
        return {
            "job_id": web_job.job_id,
            "status": web_job.status,
            "chapters_total": web_job.chapters_total,
            "free_tier_capped": web_job.free_tier_capped,
        }

    @app.get("/api/jobs/{job_id}")
    async def api_get_job(job_id: str) -> dict[str, Any]:
        web_job = jobs.get(job_id)
        if web_job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        return web_job.to_response()

    @app.get("/api/jobs/{job_id}/download")
    async def api_download_job(job_id: str) -> FileResponse:
        web_job = jobs.get(job_id)
        if web_job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        if web_job.status != "completed" or not os.path.isfile(web_job.output_path):
            raise HTTPException(status_code=409, detail="Translated EPUB is not ready yet.")
        download_name = Path(web_job.output_path).name
        return FileResponse(
            web_job.output_path,
            media_type="application/epub+zip",
            filename=download_name,
        )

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
