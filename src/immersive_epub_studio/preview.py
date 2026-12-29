"""Safe, structured chapter proofs from the same units used by the EPUB exporter."""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

from lxml import etree

from .epubfile import EpubArchive, localname, parse_xml
from .errors import ProtectedTokenError
from .jobdb import JobStore
from .segments import element_path, iter_segments, parse_protected, serialize_segment

INLINE_STYLES = {"em", "i", "b", "strong", "sup", "sub", "small", "br", "code"}


def _inline(text: str, tokens: dict, source: str, protected: Counter) -> list[dict[str, str]]:
    """Keep text and typography only. Never give the browser arbitrary EPUB markup or URLs."""
    lead, elements = parse_protected(text, tokens, source=source)
    spans = []

    def add(value: str | None, style: str = "") -> None:
        if value or style == "br":
            spans.append({"text": value or "", "style": style})

    def visit(el: etree._Element, inherited: str = "") -> None:
        if not isinstance(el.tag, str):
            return
        tag = localname(el.tag)
        style = tag if tag in INLINE_STYLES else inherited
        if tag == "math":
            protected["math"] += 1
            annotation = next((e.text for e in el.iter() if localname(e.tag) == "annotation"), None)
            add(annotation or "".join(el.itertext()) or "Math", "math")
            return
        if tag in ("img", "svg"):
            add(el.get("alt") or "Illustration", "image")
            return
        if tag in ("script", "style", "iframe", "object"):
            return
        if tag in ("code", "kbd", "samp", "tt"):
            protected["code"] += 1
            style = "code"
        if tag == "a" and (
            any("noteref" in value for value in el.attrib.values())
            or re.search(r"#(?:fn|note|footnote)", el.get("href", ""), re.I)
            or any(localname(child.tag) == "sup" for child in el)
        ):
            protected["footnote"] += 1
            style = "sup"
        add(el.text, style)
        for child in el:
            visit(child, style)
            add(child.tail, style)

    add(lead)
    for element in elements:
        visit(element)
        add(element.tail)
    return spans


def chapter_preview(store: JobStore, doc: str) -> dict[str, Any]:
    protected = Counter()
    units = []
    aligned = 0
    rows = {
        (row["path"], row["seg"]): row
        for row in store.con.execute("SELECT * FROM units WHERE doc=? AND kind='xhtml'", (doc,))
    }
    # Checkpoints append excluded blocks at the end and omit pure math/code runs.
    # Follow the source tree so they appear in the right place in the proof.
    with EpubArchive(store.meta("source_path")) as book:
        root = parse_xml(book.read(doc), doc)
    segments, excluded = iter_segments(root)
    positions = {(el, event): i for i, (event, el) in enumerate(etree.iterwalk(root, events=("start", "end")))}
    ordered = {
        positions[(seg.lead_in, "end")] if seg.lead_in is not None else positions[(seg.anchor, "start")]: seg
        for seg in segments
    }
    for el in excluded:
        if localname(el.tag) == "pre":
            ordered[positions[(el, "start")]] = el
    for _, seg in sorted(ordered.items()):
        if isinstance(seg, etree._Element):
            protected["code"] += 1
            units.append({"status": "protected", "text": "".join(seg.itertext())})
            continue
        path = element_path(seg.anchor)
        if "/head[" in path:
            continue
        row = rows.get((path, seg.index))
        if row is None:
            if seg.elems:
                source, tokens, _ = serialize_segment(seg)
                content = _inline(source, tokens, source, protected)
                if any(span["text"].strip() for span in content):
                    units.append({"status": "protected", "content": content})
            continue
        tokens = json.loads(row["tokens"])
        source = row["source"]
        original = _inline(source, tokens, source, protected)
        translated = []
        status = row["status"]
        if status == "completed":
            try:
                translated = _inline(row["translation"] or "", tokens, source, Counter())
            except (ProtectedTokenError, ValueError):
                status = "invalid"
            if translated and (row["translation"] or "").strip():
                aligned += 1
            else:
                status = "invalid"
        units.append({
            "id": row["id"], "status": status,
            "heading": bool(re.search(r"/h[1-6]\[\d+\]$", row["path"])),
            "source": original, "target": translated, "translation": row["translation"],
        })
    return {
        "units": units, "protected": protected, "aligned": aligned,
        "total": sum("id" in unit for unit in units),
        "source_lang": store.meta("source_language"), "target_lang": store.meta("target_language"),
    }
