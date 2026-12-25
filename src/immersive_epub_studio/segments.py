"""Reversible XHTML segmentation with protected inline token validation.

Each translation unit is a contiguous run of inline nodes inside a block-level
element. Block-level descendants split the parent's flow so no prose is ever
extracted twice.

Inline elements are serialized to compact numbered placeholders:
  - ``⟦n⟧...⟦/n⟧`` wrap elements (em, strong, a, sup, span, ...): inner text is
    translated while the original tag name and attributes are restored verbatim.
  - ``⟦n/⟧`` opaque elements (img, math, svg, code, br, ...): the complete XML
    subtree is preserved untouched.
  - ``⟦0⟧`` escaped literal opening bracket in source prose.

Restoring validates token identity, kind, nesting, and order (allowing only pure
styling/code/math tokens without ``id`` or ``href`` to reorder naturally for the
target language's grammar). Model output can never inject arbitrary markup.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from lxml import etree

from .epubfile import XML_NS, localname
from .errors import ProtectedTokenError

BLOCK_TAGS = frozenset(
    """
    address article aside blockquote body caption dd details div dl dt
    fieldset figcaption figure footer form h1 h2 h3 h4 h5 h6 header hr li
    main nav ol p pre section table tbody td tfoot th thead tr ul title
    """.split()
)

OPAQUE_TAGS = frozenset(
    """
    area audio base br canvas code embed iframe img input kbd link map math
    meta noscript object param picture samp script select source style svg
    template textarea track tt var video wbr
    """.split()
)

SKIP_SUBTREE = OPAQUE_TAGS | frozenset({"pre"})

BLOCK_ONLY_PARENTS = frozenset(
    {
        "ul",
        "ol",
        "dl",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "select",
        "optgroup",
        "head",
        "html",
    }
)

PHRASING_ONLY = frozenset(
    {
        "p",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "title",
        "pre",
        "a",
        "q",
        "cite",
        "button",
        "label",
        "legend",
        "option",
        "summary",
        "em",
        "strong",
        "span",
        "abbr",
        "mark",
        "time",
        "data",
        "dfn",
        "b",
        "i",
        "u",
        "s",
        "small",
        "sub",
        "sup",
        "kbd",
        "samp",
        "var",
        "bdi",
        "bdo",
        "ruby",
        "output",
        "progress",
        "meter",
        "code",
        "tt",
    }
)

MOVABLE_WRAP_TAGS = frozenset({"em", "i", "b", "strong", "small", "cite", "u", "span"})
MOVABLE_WRAP_ATTRS = frozenset({"class", "style", "lang"})
MOVABLE_OPAQUE_TAGS = frozenset({"code", "tt", "kbd", "var", "math"})

TOKEN_RE = re.compile(r"⟦(/?)(\d+)(/?)⟧")
_ID_OR_HREF_RE = re.compile(r"\b(?:id|href)\s*=", re.I)

XML_LANG = f"{{{XML_NS}}}lang"
TARGET_BLOCK_CLASS = "iep-target"
TARGET_BLOCK_STYLE = (
    "margin:0.35em 0 0.95em; padding-left:0.65em; "
    "border-left:0.16em solid #6b7280; opacity:0.94;"
)
TARGET_INLINE_STYLE = "display:block; " + TARGET_BLOCK_STYLE


def _has_block_descendant(el: etree._Element) -> bool:
    return any(localname(desc.tag) in BLOCK_TAGS for desc in el.iter())


def node_role(el: etree._Element) -> str:
    if not isinstance(el.tag, str):
        return "opaque"
    ln = localname(el.tag)
    if ln in OPAQUE_TAGS:
        return "opaque"
    if ln in BLOCK_TAGS or _has_block_descendant(el):
        return "block"
    return "wrap"


@dataclass(slots=True)
class Segment:
    anchor: etree._Element
    lead_in: etree._Element | None
    elems: list[etree._Element]
    path: str = ""
    index: int = 0


def element_path(el: etree._Element) -> str:
    parts: list[str] = []
    cur: etree._Element | None = el
    while cur is not None and isinstance(cur.tag, str):
        parent = cur.getparent()
        if parent is None or not isinstance(parent.tag, str):
            parts.append(localname(cur.tag))
            break
        ln = localname(cur.tag)
        siblings = [child for child in parent if localname(child.tag) == ln]
        parts.append(f"{ln}[{siblings.index(cur) + 1}]")
        cur = parent
    return "/".join(reversed(parts))


def iter_segments(root: etree._Element) -> tuple[list[Segment], list[etree._Element]]:
    """Return ``(segments, excluded_elements)`` in strict document order."""
    segments: list[Segment] = []
    excluded: list[etree._Element] = []

    def visit(el: etree._Element) -> None:
        if not isinstance(el.tag, str):
            return
        if localname(el.tag) in SKIP_SUBTREE:
            excluded.append(el)
            return
        lead: etree._Element | None = None
        inline_elems: list[etree._Element] = []
        seg_idx = 0
        for child in el:
            if node_role(child) == "block":
                segments.append(Segment(anchor=el, lead_in=lead, elems=list(inline_elems), index=seg_idx))
                seg_idx += 1
                visit(child)
                lead = child
                inline_elems = []
            else:
                inline_elems.append(child)
        segments.append(Segment(anchor=el, lead_in=lead, elems=list(inline_elems), index=seg_idx))

    visit(root)
    return segments, excluded


def _escape_literal(text: str) -> str:
    return text.replace("⟦", "⟦0⟧")


def serialize_segment(seg: Segment) -> tuple[str, dict, str]:
    """Serialize a segment into ``(protected_text, tokens_map, plain_text)``."""
    tokens: dict = {}
    events: list[list] = []
    parts: list[str] = []
    plain: list[str] = []
    counter = iter(range(1, 1_000_000))

    def emit(lead_text: str, el_list: list[etree._Element]) -> None:
        if lead_text:
            parts.append(_escape_literal(lead_text))
            plain.append(lead_text)
        for el in el_list:
            token_id = next(counter)
            if node_role(el) == "opaque":
                tokens[str(token_id)] = {
                    "kind": "opaque",
                    "tag": el.tag if isinstance(el.tag, str) else "#node",
                    "xml": etree.tostring(el, encoding="unicode", with_tail=False),
                }
                parts.append(f"⟦{token_id}/⟧")
                events.append(["opaque", token_id])
            else:
                tokens[str(token_id)] = {
                    "kind": "wrap",
                    "tag": el.tag,
                    "attrs": {str(k): str(v) for k, v in el.attrib.items()},
                }
                parts.append(f"⟦{token_id}⟧")
                events.append(["open", token_id])
                emit(el.text or "", list(el))
                parts.append(f"⟦/{token_id}⟧")
                events.append(["close", token_id])
            if el.tail:
                parts.append(_escape_literal(el.tail))
                plain.append(el.tail)

    lead = seg.anchor.text if seg.lead_in is None else seg.lead_in.tail
    emit(lead or "", seg.elems)
    tokens["_events"] = events
    return "".join(parts), tokens, "".join(plain)


def _split_mixed_content(items: list[str | etree._Element]) -> tuple[str, list[etree._Element]]:
    lead_parts: list[str] = []
    elems: list[etree._Element] = []
    last_el: etree._Element | None = None
    for item in items:
        if isinstance(item, str):
            if last_el is None:
                lead_parts.append(item)
            else:
                last_el.tail = (last_el.tail or "") + item
        else:
            elems.append(item)
            last_el = item
    return "".join(lead_parts), elems


def _build_element(spec: dict, children: list[str | etree._Element] | None) -> etree._Element:
    if spec["kind"] == "opaque":
        if children is not None:
            raise ProtectedTokenError("Opaque token cannot wrap child content")
        return etree.fromstring(f"<w>{spec['xml']}</w>")[0]
    if children is None:
        raise ProtectedTokenError("Wrap token cannot be self-closed")
    el = etree.Element(spec["tag"])
    for attr_k, attr_v in spec["attrs"].items():
        el.set(attr_k, attr_v)
    lead, elems = _split_mixed_content(children)
    el.text = lead
    for child in elems:
        el.append(child)
    return el


def _is_movable(spec: dict) -> bool:
    ln = localname(spec.get("tag", ""))
    if (
        spec.get("kind") == "wrap"
        and ln in MOVABLE_WRAP_TAGS
        and {localname(k) for k in spec.get("attrs", {})} <= MOVABLE_WRAP_ATTRS
    ):
        return True
    if (
        spec.get("kind") == "opaque"
        and ln in MOVABLE_OPAQUE_TAGS
        and not _ID_OR_HREF_RE.search(spec.get("xml", ""))
    ):
        return True
    return False


def _event_tree(events: list[list]) -> tuple[dict[int, int], dict[int, list[int]]]:
    parent: dict[int, int] = {}
    children: dict[int, list[int]] = {}
    stack = [0]
    for kind, tok_id in events:
        if kind == "close":
            stack.pop()
            continue
        parent[tok_id] = stack[-1]
        children.setdefault(stack[-1], []).append(tok_id)
        if kind == "open":
            stack.append(tok_id)
    return parent, children


def _reorder_allowed(expected: list[list], observed: list[list], tokens: dict) -> bool:
    exp_parent, exp_children = _event_tree(expected)
    obs_parent, obs_children = _event_tree(observed)
    if exp_parent != obs_parent:
        return False

    def fixed_only(ids: list[int]) -> list[int]:
        return [i for i in ids if not _is_movable(tokens.get(str(i), {}))]

    return all(
        fixed_only(kids) == fixed_only(obs_children.get(parent_id, []))
        for parent_id, kids in exp_children.items()
    )


def parse_protected(
    text: str,
    tokens: dict,
    *,
    source: str | None = None,
) -> tuple[str, list[etree._Element]]:
    """Validate and rebuild inline XML nodes from a translated protected string."""
    root_items: list[str | etree._Element] = []
    stack: list[tuple[int, list[str | etree._Element]]] = [(-1, root_items)]
    used: set[int] = set()
    observed: list[list] = []
    literal_opens = 0
    pos = 0

    for match in TOKEN_RE.finditer(text):
        if match.start() > pos:
            piece = text[pos : match.start()]
            if "⟦" in piece:
                raise ProtectedTokenError("Malformed bracket token in translated output")
            stack[-1][1].append(piece)
        pos = match.end()

        closing, num_s, selfclose = match.group(1), match.group(2), match.group(3)
        num = int(num_s)
        if num == 0:
            if closing or selfclose:
                raise ProtectedTokenError("Reserved literal token 0 used as an element token")
            stack[-1][1].append("⟦")
            literal_opens += 1
            continue

        spec = tokens.get(str(num))
        if spec is None:
            raise ProtectedTokenError(f"Undefined token ⟦{num}⟧ in output")

        if selfclose:
            if spec["kind"] != "opaque":
                raise ProtectedTokenError(f"Wrap token ⟦{num}⟧ used as self-closing")
            if num in used:
                raise ProtectedTokenError(f"Duplicate token ⟦{num}⟧ in output")
            used.add(num)
            observed.append(["opaque", num])
            stack[-1][1].append(_build_element(spec, None))
        elif closing:
            if len(stack) < 2 or stack[-1][0] != num:
                raise ProtectedTokenError(f"Mismatched closing token ⟦/{num}⟧")
            _, children = stack.pop()
            observed.append(["close", num])
            stack[-1][1].append(_build_element(spec, children))
        else:
            if spec["kind"] != "wrap":
                raise ProtectedTokenError(f"Opaque token ⟦{num}⟧ used as wrap")
            if num in used:
                raise ProtectedTokenError(f"Duplicate token ⟦{num}⟧ in output")
            used.add(num)
            observed.append(["open", num])
            stack.append((num, []))

    if pos < len(text):
        tail = text[pos:]
        if "⟦" in tail:
            raise ProtectedTokenError("Malformed bracket token in translated output")
        stack[-1][1].append(tail)

    if source is not None:
        if TOKEN_RE.sub("", text).count("⟧") != TOKEN_RE.sub("", source).count("⟧"):
            raise ProtectedTokenError("Literal closing bracket count changed")
        if literal_opens != source.count("⟦0⟧"):
            raise ProtectedTokenError("Literal opening bracket count changed")

    if len(stack) != 1:
        raise ProtectedTokenError("Unclosed wrap token in output")

    expected_ids = {int(k) for k in tokens if k != "_events"}
    if used != expected_ids:
        missing = sorted(expected_ids - used)
        raise ProtectedTokenError(f"Missing protected tokens: {missing}")

    expected_events = tokens.get("_events")
    if (
        expected_events is not None
        and expected_events != observed
        and not _reorder_allowed(expected_events, observed, tokens)
    ):
        raise ProtectedTokenError("Protected token order or nesting changed")

    return _split_mixed_content(root_items)


def _doc_namespace(el: etree._Element) -> str:
    if isinstance(el.tag, str) and el.tag.startswith("{"):
        return el.tag[1 : el.tag.index("}")]
    return ""


def _new_ns_el(anchor: etree._Element, name: str) -> etree._Element:
    ns = _doc_namespace(anchor)
    return etree.Element(f"{{{ns}}}{name}" if ns else name)


def _allocate_unique_ids(el: etree._Element, existing: set[str], suffix: str) -> None:
    """Rename IDs inside a bilingual cloned element so anchors remain unique."""
    mapping: dict[str, str] = {}
    safe_suffix = re.sub(r"[^a-zA-Z0-9]+", "", suffix.lower()) or "tr"
    for desc in el.iter():
        old_id = desc.get("id")
        if not old_id:
            continue
        candidate = f"{old_id}-{safe_suffix}"
        counter = 2
        while candidate in existing:
            candidate = f"{old_id}-{safe_suffix}{counter}"
            counter += 1
        existing.add(candidate)
        desc.set("id", candidate)
        mapping[old_id] = candidate
    if not mapping:
        return
    for desc in el.iter():
        for attr, val in list(desc.attrib.items()):
            new_val = val
            if val.startswith("#") and val[1:] in mapping:
                new_val = "#" + mapping[val[1:]]
            else:
                for old_id, new_id in mapping.items():
                    new_val = new_val.replace(f"url(#{old_id})", f"url(#{new_id})")
            if new_val != val:
                desc.set(attr, new_val)


def _make_target_wrapper(
    anchor: etree._Element,
    tag_name: str,
    lead: str,
    elems: list[etree._Element],
    target_lang: str,
) -> etree._Element:
    wrapper = _new_ns_el(anchor, tag_name)
    wrapper.set("class", TARGET_BLOCK_CLASS)
    wrapper.set("lang", target_lang)
    wrapper.set(XML_LANG, target_lang)
    wrapper.set("style", TARGET_BLOCK_STYLE if tag_name == "div" else TARGET_INLINE_STYLE)
    wrapper.text = lead
    for elem in elems:
        wrapper.append(elem)
    return wrapper


def _apply_bilingual(
    seg: Segment,
    translation: str,
    tokens: dict,
    doc_ids: set[str],
    target_lang: str,
) -> None:
    source, _, _ = serialize_segment(seg)
    lead, elems = parse_protected(translation, tokens, source=source)
    anchor = seg.anchor
    aln = localname(anchor.tag)
    parent = anchor.getparent()
    pln = localname(parent.tag) if parent is not None else ""

    if aln in ("title", "head") or parent is None:
        merged = lead + "".join("".join(el.itertext()) for el in elems)
        if seg.elems:
            seg.elems[-1].tail = (seg.elems[-1].tail or "") + " / " + merged
        elif seg.lead_in is not None:
            seg.lead_in.tail = (seg.lead_in.tail or "") + " / " + merged
        else:
            anchor.text = (anchor.text or "") + " / " + merged
        return

    is_leaf = not any(node_role(child) == "block" for child in anchor)
    if is_leaf and pln not in BLOCK_ONLY_PARENTS:
        wrapper = _make_target_wrapper(anchor, "div", lead, elems, target_lang)
        _allocate_unique_ids(wrapper, doc_ids, target_lang)
        parent.insert(list(parent).index(anchor) + 1, wrapper)
        return

    if seg.elems:
        pos = list(anchor).index(seg.elems[-1]) + 1
    elif seg.lead_in is not None:
        pos = list(anchor).index(seg.lead_in) + 1
    else:
        pos = 0

    tag_name = "div" if (aln not in PHRASING_ONLY and aln not in BLOCK_ONLY_PARENTS) else "span"
    wrapper = _make_target_wrapper(anchor, tag_name, lead, elems, target_lang)
    _allocate_unique_ids(wrapper, doc_ids, target_lang)
    anchor.insert(pos, wrapper)


def apply_segment(
    seg: Segment,
    translation: str,
    tokens: dict,
    mode: str,
    target_lang: str,
    doc_ids: set[str] | None = None,
) -> None:
    """Apply a validated translation to ``seg`` in ``bilingual`` or ``target-only`` mode."""
    if mode == "bilingual":
        _apply_bilingual(seg, translation, tokens, doc_ids if doc_ids is not None else set(), target_lang)
        return
    if mode != "target-only":
        raise ValueError(f"Unsupported translation mode: {mode!r}")

    source, _, _ = serialize_segment(seg)
    lead, elems = parse_protected(translation, tokens, source=source)
    anchor = seg.anchor
    if seg.lead_in is None:
        anchor.text = lead
    else:
        seg.lead_in.tail = lead
    for old_el in seg.elems:
        anchor.remove(old_el)
    insert_at = list(anchor).index(seg.lead_in) + 1 if seg.lead_in is not None else 0
    for new_el in elems:
        anchor.insert(insert_at, new_el)
        insert_at += 1


def apply_text_unit(el: etree._Element, translation: str, mode: str) -> None:
    """Apply a translation to a plain-text XML element (NCX navLabel, OPF dc:title)."""
    lead, elems = parse_protected(translation, {}, source=el.text or "")
    if elems:
        raise ProtectedTokenError("Unexpected inline markup in plain-text unit")
    if mode == "target-only":
        el.text = lead
    elif mode == "bilingual":
        original = (el.text or "").strip()
        el.text = f"{original} / {lead}" if original and lead.strip() != original else lead
    else:
        raise ValueError(f"Unsupported translation mode: {mode!r}")
