"""Translation-unit extraction from XHTML, NCX, and OPF documents."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from lxml import etree

from .epubfile import DC_NS, localname
from .segments import Segment, element_path, iter_segments, serialize_segment

WORD_RE = re.compile(r"[^\W_]+(?:[’'\-][^\W_]+)*")


@dataclass(slots=True)
class Unit:
    id: str
    doc: str
    kind: str  # "xhtml" | "ncx" | "opf"
    path: str
    seg_index: int
    order: int
    source: str
    tokens: dict
    plain: str
    words: int
    char_count: int
    status: str = "pending"  # "pending" | "completed" | "failed" | "excluded"
    segment: Segment | None = field(default=None, repr=False)
    element: etree._Element | None = field(default=None, repr=False)


def _unit_id(doc: str, path: str, seg_index: int, source: str) -> str:
    digest = hashlib.sha256(f"{doc}\x00{path}\x00{seg_index}\x00{source}".encode("utf-8"))
    return digest.hexdigest()[:20]


def _make_unit(
    doc: str,
    kind: str,
    path: str,
    seg_index: int,
    order: int,
    source: str,
    tokens: dict,
    plain: str,
    status: str = "pending",
) -> Unit:
    return Unit(
        id=_unit_id(doc, path, seg_index, source),
        doc=doc,
        kind=kind,
        path=path,
        seg_index=seg_index,
        order=order,
        source=source,
        tokens=tokens,
        plain=plain,
        words=len(WORD_RE.findall(plain)),
        char_count=len(plain.strip()),
        status=status,
    )


def extract_xhtml_units(root: etree._Element, doc: str, start_order: int = 0) -> tuple[list[Unit], int]:
    units: list[Unit] = []
    order = start_order
    segments, excluded = iter_segments(root)
    for seg in segments:
        src, tokens, plain = serialize_segment(seg)
        if not plain.strip():
            continue
        seg.path = element_path(seg.anchor)
        unit = _make_unit(doc, "xhtml", seg.path, seg.index, order, src, tokens, plain)
        unit.segment = seg
        units.append(unit)
        order += 1
    for el in excluded:
        plain = "".join(el.itertext())
        if plain.strip():
            path = element_path(el) + "#protected"
            units.append(_make_unit(doc, "xhtml", path, 0, order, plain, {}, plain, status="excluded"))
            order += 1
    return units, order


def extract_ncx_units(root: etree._Element, doc: str, start_order: int = 0) -> tuple[list[Unit], int]:
    units: list[Unit] = []
    order = start_order
    for el in root.iter():
        if localname(el.tag) != "text":
            continue
        parent = el.getparent()
        if parent is None or localname(parent.tag) not in ("navLabel", "docTitle", "docAuthor"):
            continue
        text = el.text or ""
        if not text.strip():
            continue
        unit = _make_unit(doc, "ncx", element_path(el), 0, order, text, {}, text)
        unit.element = el
        units.append(unit)
        order += 1
    return units, order


def extract_opf_units(root: etree._Element, doc: str, start_order: int = 0) -> tuple[list[Unit], int]:
    units: list[Unit] = []
    order = start_order
    dc_prefix = "{" + DC_NS + "}"
    for el in root.iter():
        if not isinstance(el.tag, str) or not el.tag.startswith(dc_prefix):
            continue
        if localname(el.tag) not in ("title", "description"):
            continue
        text = el.text or ""
        if not text.strip():
            continue
        unit = _make_unit(doc, "opf", element_path(el), 0, order, text, {}, text)
        unit.element = el
        units.append(unit)
        order += 1
    return units, order
