"""Core async translation engine: gating, glossary pass, concurrency, resume, batch."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from .context import build_chapter_labels, build_glossary_sample
from .epubfile import EpubArchive
from .errors import LicenseError, ProtectedTokenError, ProviderError, ProviderFormatError, StudioError
from .exporter import export_epub
from .jobdb import JobStore
from .license import (
    FREE_MAX_CHAPTERS,
    FREE_MAX_CHARS,
    FREE_MAX_WORKERS,
    PRO_MAX_WORKERS,
    LicenseStatus,
    current_license_status,
)
from .providers import OpenAICompatClient, ProviderConfig
from .segments import TOKEN_RE, parse_protected

VERBATIM_RE = re.compile(r"[\s\d.,:;/()%+\-−–—×÷=<>≤≥\[\]{}]*")
REPAIR_ROUNDS: tuple[tuple[int, int], ...] = ((450, 8), (200, 1))
PREVIOUS_CONTEXT_ITEMS = 2
PREVIOUS_CONTEXT_CHARS = 500

SUPPORTED_LANGUAGES: list[dict[str, str]] = [
    {"code": "zh-CN", "label": "Simplified Chinese (简体中文)"},
    {"code": "zh-TW", "label": "Traditional Chinese (繁體中文)"},
    {"code": "ja", "label": "Japanese (日本語)"},
    {"code": "ko", "label": "Korean (한국어)"},
    {"code": "es", "label": "Spanish (Español)"},
    {"code": "pt-BR", "label": "Portuguese (Português)"},
    {"code": "de", "label": "German (Deutsch)"},
    {"code": "fr", "label": "French (Français)"},
    {"code": "it", "label": "Italian (Italiano)"},
    {"code": "ru", "label": "Russian (Русский)"},
    {"code": "ar", "label": "Arabic (العربية)"},
    {"code": "en", "label": "English"},
]


@dataclass(slots=True)
class SelectionResult:
    selected_ids: set[str]
    chapters_total: int
    free_tier_capped: bool


@dataclass(slots=True)
class TranslationReport:
    job_dir: str
    output_path: str | None
    mode: str
    target_language: str
    tier: str
    free_tier_capped: bool
    workers_used: int
    glossary_terms: int
    completed_this_run: int
    failed_this_run: int
    paused: bool
    last_error: str | None
    counts: dict[str, int]
    chapters_done: int
    chapters_total: int


def default_job_dir(input_path: str, mode: str, target_lang: str) -> str:
    p = Path(input_path).resolve()
    safe_lang = re.sub(r"[^a-zA-Z0-9_-]+", "-", target_lang.lower()).strip("-") or "target"
    return str(p.parent / ".iep-jobs" / f"{p.stem}.{mode}.{safe_lang}")


def default_output_path(input_path: str, mode: str, target_lang: str) -> str:
    p = Path(input_path).resolve()
    safe_lang = re.sub(r"[^a-zA-Z0-9_-]+", "-", target_lang.lower()).strip("-") or "target"
    suffix = "bilingual" if mode == "bilingual" else safe_lang
    return str(p.with_name(f"{p.stem}.{suffix}.epub"))


def effective_workers(requested: int, license_status: LicenseStatus) -> int:
    count = max(1, int(requested))
    cap = PRO_MAX_WORKERS if license_status.active else FREE_MAX_WORKERS
    return min(count, cap)


def select_eligible_units(
    job: JobStore,
    source_path: str,
    *,
    license_status: LicenseStatus,
) -> SelectionResult:
    """Compute which unit IDs may be translated under the active license tier.

    Free Trial mode caps translation at the first ``FREE_MAX_CHAPTERS`` content
    spine chapters AND ``FREE_MAX_CHARS`` cumulative source characters.
    """
    rows = job.con.execute(
        "SELECT id, doc, kind, chars, status FROM units WHERE status != 'excluded' ORDER BY ord"
    ).fetchall()

    with EpubArchive(source_path) as book:
        spine_docs = book.content_spine_docs()
        nav_path = book.nav_path

    docs_with_text = {r["doc"] for r in rows if r["kind"] == "xhtml"}
    all_content_chapters = [d for d in spine_docs if d in docs_with_text]
    if not all_content_chapters:
        all_content_chapters = [
            d for d in dict.fromkeys(r["doc"] for r in rows if r["kind"] == "xhtml" and r["doc"] != nav_path)
        ]

    if license_status.active:
        return SelectionResult(
            selected_ids={r["id"] for r in rows},
            chapters_total=len(all_content_chapters),
            free_tier_capped=False,
        )

    allowed_chapters = set(all_content_chapters[:FREE_MAX_CHAPTERS])
    capped_by_chapters = len(all_content_chapters) > FREE_MAX_CHAPTERS
    capped_by_chars = False
    chars_used = 0
    selected_ids: set[str] = set()

    # Count already-completed chars so resume respects the exact same free cap.
    completed_rows = job.con.execute(
        "SELECT id, doc, kind, chars FROM units WHERE status = 'completed' ORDER BY ord"
    ).fetchall()
    for row in completed_rows:
        if row["kind"] == "xhtml" and row["doc"] in allowed_chapters:
            chars_used += int(row["chars"] or 0)
            selected_ids.add(row["id"])

    for row in rows:
        if row["id"] in selected_ids:
            continue
        if row["kind"] != "xhtml":
            continue
        if row["doc"] not in allowed_chapters:
            continue
        unit_chars = int(row["chars"] or 0)
        if chars_used + unit_chars > FREE_MAX_CHARS:
            capped_by_chars = True
            break
        chars_used += unit_chars
        selected_ids.add(row["id"])

    return SelectionResult(
        selected_ids=selected_ids,
        chapters_total=len(all_content_chapters),
        free_tier_capped=capped_by_chapters or capped_by_chars,
    )


def _plan_batches(rows: list[dict[str, object]], max_words: int, max_items: int | None = None) -> list[list[dict[str, object]]]:
    batches: list[list[dict[str, object]]] = []
    current: list[dict[str, object]] = []
    current_doc: str | None = None
    word_sum = 0
    for row in rows:
        doc = str(row.get("doc") or "")
        w = int(row.get("words") or 0)
        if current and (
            doc != current_doc
            or word_sum + w > max_words
            or (max_items is not None and len(current) >= max_items)
        ):
            batches.append(current)
            current = []
            word_sum = 0
        current.append(row)
        current_doc = doc
        word_sum += w
    if current:
        batches.append(current)
    return batches


def _build_previous_context(job: JobStore, first_ord: int, doc: str) -> list[dict[str, str]]:
    rows = job.con.execute(
        """
        SELECT source, translation, status
        FROM units
        WHERE doc = ? AND ord < ? AND kind = 'xhtml' AND status != 'excluded' AND words > 0
        ORDER BY ord DESC
        LIMIT ?
        """,
        (doc, first_ord, PREVIOUS_CONTEXT_ITEMS),
    ).fetchall()
    context: list[dict[str, str]] = []
    for row in reversed(rows):
        entry = {"source": TOKEN_RE.sub("", row["source"])[-PREVIOUS_CONTEXT_CHARS:]}
        if row["status"] == "completed" and row["translation"]:
            entry["translation"] = TOKEN_RE.sub("", row["translation"])[-PREVIOUS_CONTEXT_CHARS:]
        context.append(entry)
    return context


def _chapter_counts(job: JobStore, source_path: str) -> tuple[int, int]:
    with EpubArchive(source_path) as book:
        spine_docs = set(book.content_spine_docs())
    done = 0
    total = 0
    for chapter in job.chapter_progress():
        if chapter["kind"] != "xhtml":
            continue
        if spine_docs and chapter["doc"] not in spine_docs:
            continue
        total += 1
        if int(chapter["completed"]) >= int(chapter["total"]) and int(chapter["total"]) > 0:
            done += 1
    return done, total


def load_glossary_file(path: str | None) -> dict[str, str]:
    if not path:
        return {}
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StudioError(f"Could not read glossary JSON from {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise StudioError(f"Glossary JSON must be an object mapping source terms to translations: {path}")
    return {
        str(k).strip(): str(v).strip()
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
    }


async def _run_batch_call(
    client: OpenAICompatClient,
    batch: list[dict[str, object]],
    *,
    source_lang: str,
    target_lang: str,
    glossary: dict[str, str],
    previous_context: list[dict[str, str]],
    retries: int,
    retry_delay: float,
    repair_hint: str | None = None,
) -> tuple[str, dict[str, str] | str]:
    last_error = ""
    for attempt in range(retries + 1):
        try:
            result = await client.translate_batch(
                batch,
                source_lang=source_lang,
                target_lang=target_lang,
                glossary=glossary or None,
                previous_context=previous_context or None,
                repair_hint=repair_hint,
            )
            return "ok", result
        except ProviderFormatError as exc:
            return "format", str(exc)
        except ProviderError as exc:
            last_error = str(exc)
            if attempt < retries:
                await asyncio.sleep(retry_delay)
    return "route", last_error or "Upstream provider unavailable."


async def translate_epub(
    input_path: str,
    *,
    output_path: str | None = None,
    job_dir: str | None = None,
    provider_config: ProviderConfig,
    target_lang: str = "zh-CN",
    source_lang: str = "auto",
    mode: str = "bilingual",
    workers: int = 1,
    batch_words: int = 750,
    glossary_pass: bool = False,
    glossary_override: dict[str, str] | None = None,
    resume: bool = False,
    allow_partial: bool = False,
    retries: int = 2,
    retry_delay: float = 0.5,
    license_token: str | None = None,
    license_public_key: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    on_usage: Callable[[int, int], None] | None = None,
    on_progress: Callable[[dict[str, object]], None] | None = None,
) -> TranslationReport:
    """Translate an EPUB 2/3 file with checkpointing, token validation, and tier gating."""
    if mode not in ("bilingual", "target-only"):
        raise StudioError(f"Unsupported translation mode: {mode!r}")

    license_status = current_license_status(
        token_override=license_token,
        public_key=license_public_key,
    )
    if glossary_pass and not license_status.active:
        raise LicenseError("Automatic glossary extraction requires a Pro Lifetime license.")

    resolved_job_dir = job_dir or default_job_dir(input_path, mode, target_lang)
    resolved_output = output_path or default_output_path(input_path, mode, target_lang)
    workers_used = effective_workers(workers, license_status)
    tier_label = "pro_lifetime" if license_status.active else "free"

    with JobStore.create_or_open(
        resolved_job_dir,
        input_path,
        target_lang=target_lang,
        source_lang=source_lang,
        mode=mode,
        glossary=glossary_override,
        resume=resume,
    )[0] as job:
        job.lock()
        src = job.verify_source()
        job.set_meta("provider", provider_config.label)
        job.set_meta("tier", tier_label)
        job.commit()

        selection = select_eligible_units(job, src, license_status=license_status)
        effective_source_lang = job.meta("source_language", source_lang or "auto")
        effective_target_lang = job.meta("target_language", target_lang)
        effective_mode = job.meta("mode", mode)

        labels = build_chapter_labels(job, src)
        glossary = job.glossary()
        if glossary_override:
            glossary.update(glossary_override)
            job.set_meta("glossary_json", json.dumps(glossary, ensure_ascii=False))
            job.commit()

        completed_this_run = 0
        failed_ids: set[str] = set()
        paused = False
        last_error: str | None = None
        last_batch = job.max_batch()

        async with OpenAICompatClient(provider_config, transport=transport, on_usage=on_usage) as client:
            if glossary_pass and not glossary:
                sample = build_glossary_sample(job, labels)
                if sample.get("excerpts"):
                    extracted = await client.extract_glossary(
                        sample,
                        source_lang=effective_source_lang,
                        target_lang=effective_target_lang,
                    )
                    if extracted:
                        glossary.update(extracted)
                        job.set_meta("glossary_json", json.dumps(glossary, ensure_ascii=False))
                        job.commit()

            eligible_rows = [
                row
                for row in job.eligible_units(provider_config.label)
                if row["id"] in selection.selected_ids
            ]

            work_rows: list[dict[str, object]] = []
            for row in eligible_rows:
                stripped = TOKEN_RE.sub("", row["source"])
                if VERBATIM_RE.fullmatch(stripped):
                    job.con.execute(
                        """
                        UPDATE units
                        SET status = 'completed', translation = source, error = NULL, provider = ?
                        WHERE id = ?
                        """,
                        (provider_config.label, row["id"]),
                    )
                    completed_this_run += 1
                else:
                    item = dict(row)
                    chapter_label = labels.get(row["id"])
                    if chapter_label:
                        item["chapter"] = chapter_label
                    work_rows.append(item)
            job.commit()

            def emit_progress() -> None:
                if on_progress is None:
                    return
                done, total = _chapter_counts(job, src)
                pct = round((done / total) * 100, 1) if total else 100.0
                on_progress(
                    {
                        "chapters_done": done,
                        "chapters_total": total,
                        "progress_pct": pct,
                        "counts": job.counts(),
                        "free_tier_capped": selection.free_tier_capped,
                        "chapters": job.chapter_progress(),
                    }
                )

            emit_progress()

            def persist_batch(batch: list[dict[str, object]], kind: str, value: dict[str, str] | str) -> list[list[dict[str, object]]]:
                nonlocal completed_this_run, last_error, last_batch, paused
                last_batch += 1
                if kind == "ok" and isinstance(value, dict):
                    for unit in batch:
                        uid = str(unit["id"])
                        translated = value.get(uid)
                        if translated is None:
                            job.con.execute(
                                "UPDATE units SET status='failed', tries=tries+1, batch=?, error=?, provider=? WHERE id=?",
                                (last_batch, "Missing unit from provider response", provider_config.label, uid),
                            )
                            failed_ids.add(uid)
                            last_error = "Missing unit from provider response"
                            continue
                        tokens = json.loads(str(unit["tokens"])) if unit["tokens"] else {}
                        try:
                            parse_protected(translated, tokens, source=str(unit["source"]))
                        except ProtectedTokenError as exc:
                            err_msg = f"Token integrity error: {exc}"
                            job.con.execute(
                                "UPDATE units SET status='failed', tries=tries+1, batch=?, error=?, provider=? WHERE id=?",
                                (last_batch, err_msg, provider_config.label, uid),
                            )
                            failed_ids.add(uid)
                            last_error = err_msg
                            continue
                        job.con.execute(
                            """
                            UPDATE units
                            SET status='completed', translation=?, batch=?, error=NULL, provider=?
                            WHERE id=?
                            """,
                            (translated, last_batch, provider_config.label, uid),
                        )
                        failed_ids.discard(uid)
                        completed_this_run += 1
                    job.set_meta("last_error", "")
                    job.commit()
                    emit_progress()
                    return []

                err_text = value if isinstance(value, str) else "Provider error"
                if kind == "format" and len(batch) > 1:
                    cut = len(batch) // 2
                    job.set_meta("last_error", err_text)
                    job.commit()
                    return [batch[:cut], batch[cut:]]

                for unit in batch:
                    uid = str(unit["id"])
                    job.con.execute(
                        "UPDATE units SET status='failed', tries=tries+1, batch=?, error=?, provider=? WHERE id=?",
                        (last_batch, err_text, provider_config.label, uid),
                    )
                    failed_ids.add(uid)
                last_error = err_text
                job.set_meta("last_error", err_text)
                job.commit()
                emit_progress()
                if kind == "route":
                    paused = True
                return []

            async def run_doc_scheduled(batches: list[list[dict[str, object]]], repair_hint: str | None = None) -> None:
                nonlocal paused
                if not batches:
                    return
                doc_queues: OrderedDict[str, deque[list[dict[str, object]]]] = OrderedDict()
                for batch in batches:
                    doc_key = str(batch[0].get("doc") or "")
                    doc_queues.setdefault(doc_key, deque()).append(batch)

                in_flight_docs: set[str] = set()
                active_tasks: dict[asyncio.Task[tuple[str, dict[str, str] | str]], tuple[str, list[dict[str, object]]]] = {}

                def next_ready_doc() -> str | None:
                    for key, queue in doc_queues.items():
                        if queue and key not in in_flight_docs:
                            return key
                    return None

                try:
                    while active_tasks or (any(doc_queues.values()) and not paused):
                        while len(active_tasks) < workers_used and not paused:
                            doc_key = next_ready_doc()
                            if doc_key is None:
                                break
                            batch = doc_queues[doc_key].popleft()
                            in_flight_docs.add(doc_key)
                            prev_ctx = _build_previous_context(job, int(batch[0]["ord"]), doc_key)
                            task = asyncio.create_task(
                                _run_batch_call(
                                    client,
                                    batch,
                                    source_lang=effective_source_lang,
                                    target_lang=effective_target_lang,
                                    glossary=glossary,
                                    previous_context=prev_ctx,
                                    retries=retries,
                                    retry_delay=retry_delay,
                                    repair_hint=repair_hint,
                                )
                            )
                            active_tasks[task] = (doc_key, batch)

                        if not active_tasks:
                            break
                        done_tasks, _ = await asyncio.wait(
                            active_tasks.keys(),
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for finished in done_tasks:
                            doc_key, batch = active_tasks.pop(finished)
                            kind, value = finished.result()
                            split_batches = persist_batch(batch, kind, value)
                            in_flight_docs.discard(doc_key)
                            for split in reversed(split_batches):
                                doc_queues[doc_key].appendleft(split)
                except BaseException:
                    for pending_task in active_tasks:
                        pending_task.cancel()
                    if active_tasks:
                        await asyncio.gather(*active_tasks.keys(), return_exceptions=True)
                    raise

            await run_doc_scheduled(_plan_batches(work_rows, batch_words))

            for r_words, r_cap in REPAIR_ROUNDS:
                if paused or not failed_ids:
                    break
                retry_rows = [
                    dict(r, **({"chapter": labels[r["id"]]} if r["id"] in labels else {}))
                    for r in job.eligible_units(provider_config.label)
                    if r["id"] in failed_ids and r["status"] == "failed"
                ]
                if not retry_rows:
                    break
                hint = last_error or "invalid placeholder tokens"
                before = completed_this_run
                await run_doc_scheduled(
                    _plan_batches(retry_rows, min(r_words, batch_words), r_cap),
                    repair_hint=hint,
                )
                if r_cap == 1 and completed_this_run == before:
                    break

        counts = job.counts()
        chapters_done, chapters_total = _chapter_counts(job, src)
        # Even short trial books leave the NCX, OPF and navigation out of scope.
        trial_complete = not license_status.active and not failed_ids and all(
            row["id"] not in selection.selected_ids
            for row in job.con.execute("SELECT id FROM units WHERE status != 'completed'")
        )
        can_export = (not paused) and (
            trial_complete
            or (counts["pending"] == 0 and counts["failed"] == 0)
            or allow_partial
            or selection.free_tier_capped
        )
        exported_path: str | None = None
        if can_export and counts["completed"] > 0:
            export_info = export_epub(
                job,
                resolved_output,
                mode=effective_mode,
                allow_partial=allow_partial or selection.free_tier_capped or trial_complete,
                trial=selection.free_tier_capped,
                provider_label=provider_config.label,
            )
            exported_path = str(export_info["output_path"])

        return TranslationReport(
            job_dir=job.dir,
            output_path=exported_path,
            mode=effective_mode,
            target_language=effective_target_lang,
            tier=tier_label,
            free_tier_capped=selection.free_tier_capped,
            workers_used=workers_used,
            glossary_terms=len(glossary),
            completed_this_run=completed_this_run,
            failed_this_run=len(failed_ids),
            paused=paused,
            last_error=last_error if (paused or failed_ids) else None,
            counts=counts,
            chapters_done=chapters_done,
            chapters_total=chapters_total,
        )


async def translate_folder(
    input_dir: str,
    output_dir: str,
    *,
    provider_config: ProviderConfig,
    target_lang: str = "zh-CN",
    source_lang: str = "auto",
    mode: str = "bilingual",
    workers: int = 2,
    glossary_pass: bool = False,
    resume: bool = False,
    license_token: str | None = None,
    license_public_key: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[TranslationReport]:
    """Pro-only batch translation over every ``.epub`` in ``input_dir``."""
    license_status = current_license_status(
        token_override=license_token,
        public_key=license_public_key,
    )
    if not license_status.active:
        raise LicenseError("Batch folder translation requires a Pro Lifetime license.")

    src_root = Path(input_dir)
    if not src_root.is_dir():
        raise StudioError(f"Input folder does not exist: {input_dir}")
    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    safe_lang = re.sub(r"[^a-zA-Z0-9_-]+", "-", target_lang.lower()).strip("-") or "target"
    suffix = "bilingual" if mode == "bilingual" else safe_lang

    epubs = sorted(p for p in src_root.iterdir() if p.is_file() and p.suffix.lower() == ".epub")
    if not epubs:
        raise StudioError(f"No .epub files found in {input_dir}")

    reports: list[TranslationReport] = []
    for epub_path in epubs:
        dest = out_root / f"{epub_path.stem}.{suffix}.epub"
        job_dir = out_root / ".iep-jobs" / f"{epub_path.stem}.{mode}.{safe_lang}"
        report = await translate_epub(
            str(epub_path),
            output_path=str(dest),
            job_dir=str(job_dir),
            provider_config=provider_config,
            target_lang=target_lang,
            source_lang=source_lang,
            mode=mode,
            workers=workers,
            glossary_pass=glossary_pass,
            resume=resume,
            license_token=license_token,
            license_public_key=license_public_key,
            transport=transport,
        )
        reports.append(report)
    return reports
