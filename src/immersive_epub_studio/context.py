"""TOC chapter label mapping and glossary sample builder."""

from __future__ import annotations

import collections
import posixpath
from urllib.parse import unquote, urlsplit

from .epubfile import EpubArchive, parse_xml
from .errors import StudioError
from .segments import element_path, localname


def toc_entries(book: EpubArchive) -> list[tuple[str, str, str]]:
    """Return ``(doc_path, fragment, label)`` entries from NCX or EPUB 3 nav."""
    raw: list[tuple[str, str, str]] = []
    if book.ncx_path and book.ncx_path in set(book.names()):
        root = parse_xml(book.read(book.ncx_path), book.ncx_path)
        base = posixpath.dirname(book.ncx_path)
        for nav_point in root.iter():
            if localname(nav_point.tag) != "navPoint":
                continue
            src: str | None = None
            label: str | None = None
            for child in nav_point:
                ln = localname(child.tag)
                if ln == "content":
                    src = child.get("src")
                elif ln == "navLabel":
                    label = " ".join("".join(child.itertext()).split())
            if src and label:
                raw.append((base, src, label))
    elif book.nav_path and book.nav_path in set(book.names()):
        root = parse_xml(book.read(book.nav_path), book.nav_path)
        base = posixpath.dirname(book.nav_path)
        for nav in root.iter():
            if localname(nav.tag) != "nav":
                continue
            for anchor in nav.iter():
                if localname(anchor.tag) == "a" and anchor.get("href"):
                    label = " ".join("".join(anchor.itertext()).split())
                    if label:
                        raw.append((base, anchor.get("href") or "", label))
            break

    entries: list[tuple[str, str, str]] = []
    for base, href, label in raw:
        parts = urlsplit(href)
        if parts.scheme or not parts.path:
            continue
        doc = posixpath.normpath(posixpath.join(base, unquote(parts.path)))
        entries.append((doc, unquote(parts.fragment), label))
    return entries


def build_chapter_labels(job, source_path: str) -> dict[str, str]:
    """Map unit IDs to the nearest preceding TOC label for translation context."""
    grouped: dict[str, list] = collections.defaultdict(list)
    for row in job.con.execute("SELECT id, doc, kind, path FROM units ORDER BY ord"):
        grouped[row["doc"]].append(row)

    labels: dict[str, str] = {}
    try:
        with EpubArchive(source_path) as book:
            starts: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
            for doc, frag, label in toc_entries(book):
                starts[doc].append((frag, label))
            carry: str | None = None
            for doc, rows in grouped.items():
                if not rows or rows[0]["kind"] != "xhtml":
                    continue
                if doc not in starts:
                    if carry:
                        for row in rows:
                            labels[row["id"]] = carry
                    continue
                root = parse_xml(book.read(doc), doc)
                positions: dict[str, int] = {}
                anchors: dict[str, int] = {}
                for idx, el in enumerate(root.iter()):
                    if not isinstance(el.tag, str):
                        continue
                    positions[element_path(el)] = idx
                    if el.get("id"):
                        anchors[el.get("id") or ""] = idx
                marks = sorted(
                    (anchors.get(frag, -1) if frag else 0, label)
                    for frag, label in starts[doc]
                )
                marks = [mark for mark in marks if mark[0] >= 0]
                for row in rows:
                    pos = positions.get(row["path"].removesuffix("#protected"), 0)
                    prior = [label for mark_pos, label in marks if mark_pos <= pos]
                    chosen = prior[-1] if prior else carry
                    if chosen:
                        labels[row["id"]] = chosen
                if marks:
                    carry = marks[-1][1]
    except StudioError:
        return {}
    return labels


def build_glossary_sample(
    job,
    labels: dict[str, str],
    max_words: int = 2500,
    per_chapter_words: int = 250,
) -> dict[str, object]:
    """Collect TOC entries and opening prose excerpts for optional glossary extraction."""
    toc = list(dict.fromkeys(val for val in labels.values() if val))
    by_chapter: dict[str, list] = collections.OrderedDict()
    total_words = 0

    for row in job.con.execute(
        "SELECT id, plain, words FROM units WHERE kind='xhtml' AND status!='excluded' ORDER BY ord"
    ):
        if total_words >= max_words:
            break
        text = " ".join((row["plain"] or "").split())
        if not text:
            continue
        chapter = labels.get(row["id"], "")
        bucket = by_chapter.setdefault(chapter, [0, []])
        if bucket[0] >= per_chapter_words:
            continue
        w = int(row["words"] or len(text.split()))
        bucket[0] += w
        bucket[1].append(text)
        total_words += w

    excerpts = [
        {"chapter": chapter, "text": "\n".join(lines)}
        for chapter, (_, lines) in by_chapter.items()
    ]
    return {"toc": toc, "excerpts": excerpts}
