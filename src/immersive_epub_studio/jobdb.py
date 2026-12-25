"""SQLite durable checkpoint database for resumable translation jobs."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import IO

from .epubfile import EpubArchive, parse_xml, sha256_file
from .errors import StudioError
from .extract import extract_ncx_units, extract_opf_units, extract_xhtml_units

DB_FILENAME = "job.sqlite"
MAX_UNIT_TRIES = 6

SCHEMA = """
CREATE TABLE meta (
    k TEXT PRIMARY KEY,
    v TEXT
);
CREATE TABLE units (
    id TEXT PRIMARY KEY,
    ord INTEGER NOT NULL,
    doc TEXT NOT NULL,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    seg INTEGER NOT NULL,
    source TEXT NOT NULL,
    tokens TEXT NOT NULL,
    plain TEXT NOT NULL,
    words INTEGER NOT NULL,
    chars INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    translation TEXT,
    tries INTEGER NOT NULL DEFAULT 0,
    batch INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    provider TEXT
);
CREATE INDEX idx_units_status_ord ON units(status, ord);
CREATE INDEX idx_units_doc_ord ON units(doc, ord);
"""


class JobStore:
    """Durable SQLite checkpoint for a single EPUB translation job."""

    def __init__(self, job_dir: str, *, readonly: bool = False) -> None:
        self.dir = os.path.abspath(job_dir)
        self.db_path = os.path.join(self.dir, DB_FILENAME)
        if not os.path.isfile(self.db_path):
            raise StudioError(f"No job checkpoint database found at {self.db_path}")
        if readonly:
            uri = Path(self.db_path).resolve().as_uri() + "?mode=ro"
            self.con = sqlite3.connect(uri, uri=True)
        else:
            self.con = sqlite3.connect(self.db_path, timeout=30)
        self.con.row_factory = sqlite3.Row
        self._lock_fh: IO[str] | None = None

    @classmethod
    def create_or_open(
        cls,
        job_dir: str,
        source_path: str,
        *,
        target_lang: str,
        source_lang: str = "auto",
        mode: str = "bilingual",
        glossary: dict[str, str] | None = None,
        resume: bool = False,
    ) -> tuple[JobStore, bool]:
        """Open an existing job on ``resume=True``, or create a fresh checkpoint DB.

        Returns ``(store, created_new)``.
        """
        db_path = os.path.join(os.path.abspath(job_dir), DB_FILENAME)
        if os.path.isfile(db_path):
            if not resume:
                raise StudioError(
                    f"Job checkpoint already exists at {db_path}. Pass --resume to continue or choose another --job-dir."
                )
            store = cls(job_dir)
            store.verify_source(expected_path=source_path)
            if glossary:
                store.set_meta("glossary_json", json.dumps(glossary, ensure_ascii=False))
                store.commit()
            return store, False

        cls._create(
            job_dir,
            source_path,
            target_lang=target_lang,
            source_lang=source_lang,
            mode=mode,
            glossary=glossary or {},
        )
        return cls(job_dir), True

    @classmethod
    def _create(
        cls,
        job_dir: str,
        source_path: str,
        *,
        target_lang: str,
        source_lang: str,
        mode: str,
        glossary: dict[str, str],
    ) -> None:
        if not os.path.isfile(source_path):
            raise StudioError(f"Source EPUB not found: {source_path}")
        if mode not in ("bilingual", "target-only"):
            raise StudioError(f"Unsupported mode: {mode!r} (expected 'bilingual' or 'target-only')")

        abs_job_dir = os.path.abspath(job_dir)
        os.makedirs(abs_job_dir, exist_ok=True)
        db_path = os.path.join(abs_job_dir, DB_FILENAME)
        tmp_path = f"{db_path}.tmp-{os.getpid()}-{time.monotonic_ns()}"
        source_sha = sha256_file(source_path)

        con = sqlite3.connect(tmp_path)
        try:
            con.executescript(SCHEMA)
            order = 0
            with EpubArchive(source_path) as book:
                for doc_path, kind in book.translatable_docs():
                    root = parse_xml(book.read(doc_path), doc_path)
                    if kind == "xhtml":
                        units, order = extract_xhtml_units(root, doc_path, order)
                    elif kind == "ncx":
                        units, order = extract_ncx_units(root, doc_path, order)
                    else:
                        units, order = extract_opf_units(root, doc_path, order)
                    con.executemany(
                        """
                        INSERT INTO units(
                            id, ord, doc, kind, path, seg, source, tokens,
                            plain, words, chars, status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                u.id,
                                u.order,
                                u.doc,
                                u.kind,
                                u.path,
                                u.seg_index,
                                u.source,
                                json.dumps(u.tokens, ensure_ascii=False),
                                u.plain,
                                u.words,
                                u.char_count,
                                u.status,
                            )
                            for u in units
                        ],
                    )
                meta = {
                    "tool": "immersive-epub-studio",
                    "source_sha256": source_sha,
                    "source_path": os.path.abspath(source_path),
                    "epub_version": book.version,
                    "title": book.titles[0] if book.titles else "",
                    "source_language": source_lang if source_lang != "auto" else (book.languages[0] if book.languages else "auto"),
                    "target_language": target_lang,
                    "mode": mode,
                    "glossary_json": json.dumps(glossary, ensure_ascii=False),
                    "provider": "",
                    "tier": "free",
                    "created_at": str(int(time.time())),
                    "last_error": "",
                }
            con.executemany("INSERT INTO meta(k, v) VALUES (?, ?)", list(meta.items()))
            con.commit()
        except BaseException:
            con.close()
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise
        con.close()
        os.replace(tmp_path, db_path)

    def meta(self, key: str, default: str = "") -> str:
        row = self.con.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
        return row["v"] if row and row["v"] is not None else default

    def set_meta(self, key: str, value: str) -> None:
        self.con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (key, value))

    def glossary(self) -> dict[str, str]:
        raw = self.meta("glossary_json", "{}")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def verify_source(self, expected_path: str | None = None) -> str:
        src = expected_path or self.meta("source_path")
        expected_sha = self.meta("source_sha256")
        if not src or not os.path.isfile(src):
            raise StudioError(f"Source EPUB missing: {src}")
        actual_sha = sha256_file(src)
        if actual_sha != expected_sha:
            raise StudioError(
                f"Source EPUB changed since checkpoint creation ({actual_sha[:12]} != {expected_sha[:12]}). "
                "Refusing to mix translations across different source files."
            )
        return os.path.abspath(src)

    def lock(self) -> None:
        if self._lock_fh is not None:
            return
        os.makedirs(self.dir, exist_ok=True)
        fh = open(os.path.join(self.dir, "run.lock"), "w", encoding="utf-8")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise StudioError(
                f"Another run is already active for {self.dir}. Wait for it to finish or adjust --workers."
            ) from exc
        self._lock_fh = fh

    def counts(self) -> dict[str, int]:
        rows = self.con.execute("SELECT status, COUNT(*) AS c FROM units GROUP BY status").fetchall()
        by_status = {r["status"]: int(r["c"]) for r in rows}
        return {
            "total": sum(by_status.values()),
            "completed": by_status.get("completed", 0),
            "pending": by_status.get("pending", 0),
            "failed": by_status.get("failed", 0),
            "excluded": by_status.get("excluded", 0),
        }

    def chapter_progress(self) -> list[dict[str, object]]:
        rows = self.con.execute(
            """
            SELECT doc, kind,
                   MIN(ord) AS first_ord,
                   SUM(CASE WHEN status != 'excluded' THEN 1 ELSE 0 END) AS total,
                   SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
                   SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                   SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                   SUM(CASE WHEN status = 'completed' THEN chars ELSE 0 END) AS completed_chars,
                   SUM(CASE WHEN status != 'excluded' THEN chars ELSE 0 END) AS total_chars
            FROM units
            GROUP BY doc, kind
            ORDER BY first_ord
            """
        ).fetchall()
        result: list[dict[str, object]] = []
        for row in rows:
            total = int(row["total"] or 0)
            if total == 0:
                continue
            completed = int(row["completed"] or 0)
            result.append(
                {
                    "doc": row["doc"],
                    "kind": row["kind"],
                    "total": total,
                    "completed": completed,
                    "failed": int(row["failed"] or 0),
                    "pending": int(row["pending"] or 0),
                    "completed_chars": int(row["completed_chars"] or 0),
                    "total_chars": int(row["total_chars"] or 0),
                    "percent": round((completed / total) * 100, 1) if total else 100.0,
                }
            )
        return result

    def eligible_units(self, provider_label: str) -> list[sqlite3.Row]:
        return self.con.execute(
            """
            SELECT * FROM units
            WHERE status = 'pending'
               OR (status = 'failed' AND (tries < ? OR provider IS NULL OR provider != ?))
            ORDER BY ord
            """,
            (MAX_UNIT_TRIES, provider_label),
        ).fetchall()

    def completed_translations(self) -> dict[str, str]:
        return {
            row["id"]: row["translation"]
            for row in self.con.execute(
                "SELECT id, translation FROM units WHERE status = 'completed' AND translation IS NOT NULL"
            ).fetchall()
        }

    def max_batch(self) -> int:
        row = self.con.execute("SELECT COALESCE(MAX(batch), 0) AS b FROM units").fetchone()
        return int(row["b"] or 0) if row else 0

    def status_dict(self) -> dict[str, object]:
        data: dict[str, object] = dict(self.counts())
        data.update(
            {
                "job_dir": self.dir,
                "title": self.meta("title"),
                "epub_version": self.meta("epub_version"),
                "source_language": self.meta("source_language"),
                "target_language": self.meta("target_language"),
                "mode": self.meta("mode"),
                "provider": self.meta("provider") or None,
                "tier": self.meta("tier") or "free",
                "last_error": self.meta("last_error") or None,
                "glossary_terms": len(self.glossary()),
                "chapters": self.chapter_progress(),
            }
        )
        return data

    def commit(self) -> None:
        self.con.commit()

    def close(self) -> None:
        self.con.close()
        if self._lock_fh is not None:
            self._lock_fh.close()
            self._lock_fh = None

    def __enter__(self) -> JobStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
