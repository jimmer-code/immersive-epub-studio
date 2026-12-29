"""Local Studio queue records. Store resumable options alongside the engine checkpoint."""

from __future__ import annotations

import asyncio
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from .context import toc_entries
from .engine import VERBATIM_RE, _plan_batches, select_eligible_units
from .epubfile import EpubArchive
from .jobdb import JobStore
from .license import LicenseStatus
from .segments import TOKEN_RE

# USD per million input/output tokens, standard uncached rates (DeepSeek peak).
# Web defaults are separate from CLI presets so existing scripts keep their model.
WEB_MODELS = {
    "openai": ("gpt-4.1-mini", 0.40, 1.60),
    "deepseek": ("deepseek-flash", 0.30, 1.20),
    "openrouter": ("google/gemini-3.5-flash-lite", 0.30, 2.50),
    "gemini": ("gemini-3.5-flash-lite", 0.30, 2.50),
    "ollama": ("qwen2.5:7b", 0, 0),
}


def token_estimate(text: str) -> int:
    # Count CJK separately from Latin prose. Structured IDs and wrappers add overhead.
    ascii_count = len(text.encode("ascii", "ignore"))
    return math.ceil(ascii_count / 4 + (len(text) - ascii_count) * 1.2)


def estimate(store: JobStore, ids: set[str]) -> dict[str, int]:
    rows = [
        dict(row) for row in store.con.execute("SELECT id,doc,source,words FROM units ORDER BY ord")
        if row["id"] in ids and not VERBATIM_RE.fullmatch(TOKEN_RE.sub("", row["source"]))
    ]
    batches = _plan_batches(rows, 750)
    prose = sum(token_estimate(row["source"]) for row in rows)
    # Account for the prompt, unit IDs, chapter labels and two preceding paragraphs.
    context = 0
    previous = []
    for batch in batches:
        if previous and batch[0]["doc"] == previous[0]["doc"]:
            context += sum(2 * token_estimate(row["source"][-500:]) for row in previous[-2:])
        previous = batch
    return {
        "input": prose + len(batches) * 185 + len(rows) * 28 + context,
        "output": math.ceil(prose * 1.15) + len(rows) * 14 + len(batches) * 5,
        "batches": len(batches),
    }


@dataclass
class WebJob:
    directory: Path
    filename: str
    title: str
    labels: dict[str, str]
    target_lang: str = "zh-CN"
    source_lang: str = "auto"
    mode: str = "bilingual"
    status: str = "ready"
    provider: str = ""
    custom_endpoint: bool = False
    model: str = ""
    auto_glossary: bool = False
    free_tier_capped: bool = False
    estimate: dict = field(default_factory=dict)
    usage: dict = field(default_factory=lambda: {"input": 0, "output": 0})
    error: str | None = None
    task: asyncio.Task | None = None
    chapters: list[dict] = field(default_factory=list)

    @property
    def job_id(self) -> str:
        return self.directory.name

    @property
    def job_dir(self) -> str:
        return str(self.directory / "checkpoint")

    @property
    def input_path(self) -> str:
        return str(self.directory / self.filename)

    @property
    def output_path(self) -> Path:
        suffix = "bilingual" if self.mode == "bilingual" else re.sub(r"[^a-z0-9_-]+", "-", self.target_lang.lower())
        return self.directory / f"{Path(self.filename).stem}.{suffix}.epub"

    @property
    def active(self) -> bool:
        return self.status in ("queued", "running")

    @classmethod
    def create(cls, directory: Path, filename: str, store: JobStore, license_status: LicenseStatus):
        with EpubArchive(str(directory / filename)) as book:
            labels = dict.fromkeys(book.content_spine_docs(), "")
            if not labels:
                labels = {c["doc"]: "" for c in store.chapter_progress()
                          if c["kind"] == "xhtml" and c["doc"] != book.nav_path}
            for doc, _, title in toc_entries(book):
                if doc in labels and not labels[doc]:
                    labels[doc] = title
        job = cls(directory, filename, store.meta("title") or Path(filename).stem, labels)
        job.refresh(store)
        job.measure(store, license_status)
        job.save(store)
        return job

    def measure(self, store: JobStore, license_status: LicenseStatus) -> None:
        selection = select_eligible_units(store, self.input_path, license_status=license_status)
        self.free_tier_capped = selection.free_tier_capped
        self.estimate = estimate(store, selection.selected_ids)
        terms = store.glossary()
        if terms:
            self.estimate["input"] += token_estimate(json.dumps(terms, ensure_ascii=False)) * self.estimate["batches"]

    def progress(self, chapters: list[dict]) -> None:
        self.chapters = [
            {**chapter, "label": self.labels[chapter["doc"]] or Path(chapter["doc"]).stem}
            for chapter in chapters if chapter["doc"] in self.labels
        ]

    def refresh(self, store: JobStore) -> None:
        self.target_lang = store.meta("target_language")
        self.source_lang = store.meta("source_language")
        self.mode = store.meta("mode")
        self.progress(store.chapter_progress())

    def save(self, store: JobStore) -> None:
        record = {key: getattr(self, key) for key in (
            "filename", "title", "labels", "status", "provider", "custom_endpoint", "model", "auto_glossary",
            "free_tier_capped", "estimate", "usage",
        )}
        store.set_meta("web_job", json.dumps(record, ensure_ascii=False))
        store.commit()

    @classmethod
    def restore(cls, directory: Path):
        with JobStore(str(directory / "checkpoint"), readonly=True) as store:
            job = cls(directory, **json.loads(store.meta("web_job")))
            job.refresh(store)
            if job.active or (job.status == "completed" and not job.output_path.is_file()):
                job.status = "paused"
            return job

    def account(self, prompt: int, completion: int) -> None:
        self.usage["input"] += prompt
        self.usage["output"] += completion

    def to_response(self) -> dict:
        done = sum(c["completed"] == c["total"] for c in self.chapters)
        total = sum(c["total"] for c in self.chapters)
        translated = sum(c["completed"] for c in self.chapters)
        payload = {
            "job_id": self.job_id, "filename": self.filename, "title": self.title,
            "status": self.status, "chapters_done": done, "chapters_total": len(self.chapters),
            "progress_pct": round(translated * 100 / total, 1) if total else 0,
            "free_tier_capped": self.free_tier_capped, "chapters": self.chapters,
            "target_lang": self.target_lang, "source_lang": self.source_lang, "mode": self.mode,
            "estimate": self.estimate, "usage": self.usage, "provider": self.provider, "model": self.model,
            "custom_endpoint": self.custom_endpoint,
        }
        if self.error:
            payload["error"] = self.error
        if self.status == "completed" and self.output_path.is_file():
            payload["download_url"] = f"/api/jobs/{self.job_id}/download"
        return payload
