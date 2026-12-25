"""Atomic EPUB 2/3 rebuild and structural validation."""

from __future__ import annotations

import os
import posixpath
import tempfile
import zipfile
from urllib.parse import unquote

from lxml import etree

from .epubfile import CONTAINER_PATH, DC_NS, OPF_NS, EpubArchive, localname, parse_xml
from .errors import ProtectedTokenError, StudioError
from .extract import extract_ncx_units, extract_opf_units, extract_xhtml_units
from .segments import XML_LANG, apply_segment, apply_text_unit

BILINGUAL_CSS_NAME = "iep-bilingual.css"
BILINGUAL_CSS = """/* Immersive EPUB Studio bilingual reading styles */
.iep-target {
  margin: 0.35em 0 0.95em;
  padding-left: 0.65em;
  border-left: 0.16em solid #6b7280;
  opacity: 0.94;
}
span.iep-target {
  display: block;
}
"""


def _collect_ids(root: etree._Element) -> list[str]:
    return [el.get("id") for el in root.iter() if el.get("id")]


def _internal_refs(root: etree._Element) -> list[str]:
    refs: list[str] = []
    xlink_href = "{http://www.w3.org/1999/xlink}href"
    for el in root.iter():
        for attr in ("href", "src"):
            val = el.get(attr)
            if val and not val.startswith(("http://", "https://", "mailto:", "data:", "javascript:")):
                refs.append(val)
        xval = el.get(xlink_href)
        if xval and not xval.startswith(("http://", "https://", "data:")):
            refs.append(xval)
    return refs


def validate_epub(path: str) -> list[str]:
    """Validate ZIP structure, mimetype placement, XML well-formedness, IDs, and internal links."""
    errors: list[str] = []
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        return [f"Bad ZIP archive: {exc}"]

    with zf:
        bad_member = zf.testzip()
        if bad_member:
            errors.append(f"CRC failure in member {bad_member}")

        infos = zf.infolist()
        names = set(zf.namelist())
        if not infos or infos[0].filename != "mimetype":
            errors.append("mimetype is not the first archive member")
        elif infos[0].compress_type != zipfile.ZIP_STORED:
            errors.append("mimetype must be stored uncompressed")

        if CONTAINER_PATH not in names:
            errors.append(f"Missing {CONTAINER_PATH}")
            return errors

        try:
            book = EpubArchive(path)
        except StudioError as exc:
            return [str(exc)]

        with book:
            for item in book.manifest:
                if item.href not in names:
                    errors.append(f"Manifest item missing from archive: {item.href}")

            id_maps: dict[str, set[str]] = {}
            parsed_docs: list[tuple[str, etree._Element]] = []
            for name in names:
                if not name.endswith((".xhtml", ".html", ".xml", ".ncx", ".opf")):
                    continue
                try:
                    root = parse_xml(zf.read(name), name)
                except StudioError as exc:
                    errors.append(str(exc))
                    continue
                ids = _collect_ids(root)
                seen_ids: set[str] = set()
                dup_ids: set[str] = set()
                for item_id in ids:
                    if item_id in seen_ids:
                        dup_ids.add(item_id)
                    seen_ids.add(item_id)
                if dup_ids:
                    errors.append(f"{name}: duplicate IDs {sorted(dup_ids)[:5]}")
                id_maps[name] = seen_ids
                parsed_docs.append((name, root))

            for name, root in parsed_docs:
                base = posixpath.dirname(name)
                for ref in _internal_refs(root):
                    target, _, frag = ref.partition("#")
                    if target:
                        resolved = posixpath.normpath(posixpath.join(base, unquote(target)))
                        if resolved not in names:
                            errors.append(f"{name}: broken reference {ref!r}")
                            continue
                    else:
                        resolved = name
                    if frag and resolved in id_maps and resolved != book.ncx_path:
                        if frag not in id_maps[resolved]:
                            errors.append(f"{name}: missing anchor #{frag} in {resolved}")

    return errors


def _serialize_xml(root: etree._Element) -> bytes:
    return etree.tostring(root, encoding="UTF-8", xml_declaration=True)


def _update_opf_metadata(
    root: etree._Element,
    *,
    mode: str,
    target_lang: str,
    provider_label: str,
    partial: bool,
    trial: bool,
    epub_version: str,
    counts: dict[str, int],
) -> None:
    metadata = next((el for el in root.iter() if localname(el.tag) == "metadata"), None)
    if metadata is None:
        return

    dc_lang_tag = f"{{{DC_NS}}}language"
    langs = [el for el in metadata.iter() if el.tag == dc_lang_tag]
    if mode == "target-only":
        if langs:
            langs[0].text = target_lang
            for extra in langs[1:]:
                metadata.remove(extra)
        else:
            el = etree.SubElement(metadata, dc_lang_tag)
            el.text = target_lang
    else:
        if not any((el.text or "").strip().lower() == target_lang.lower() for el in langs):
            el = etree.SubElement(metadata, dc_lang_tag)
            el.text = target_lang

    contrib = etree.SubElement(metadata, f"{{{DC_NS}}}contributor")
    contrib.text = f"Immersive EPUB Studio ({provider_label})"

    is_epub3 = str(epub_version).startswith("3")
    if is_epub3:
        prefix = root.get("prefix", "")
        if "iep:" not in prefix.split():
            root.set("prefix", (prefix + " iep: urn:immersive-epub-studio:metadata").strip())

    for key, val in (
        ("iep:mode", mode),
        ("iep:target-language", target_lang),
        ("iep:partial", "true" if partial else "false"),
        ("iep:trial", "true" if trial else "false"),
    ):
        meta_el = etree.SubElement(metadata, f"{{{OPF_NS}}}meta")
        if is_epub3:
            meta_el.set("property", key)
            meta_el.text = val
        else:
            meta_el.set("name", key)
            meta_el.set("content", val)

    if trial or partial:
        titles = [el for el in metadata.iter() if el.tag == f"{{{DC_NS}}}title"]
        if titles:
            badge = " [Free Trial Preview]" if trial else " [Partial Export]"
            current = titles[0].text or ""
            if badge.strip() not in current:
                titles[0].text = current + badge

    desc = etree.SubElement(metadata, f"{{{DC_NS}}}description")
    desc.text = (
        f"Translated with Immersive EPUB Studio. Mode: {mode}. Target: {target_lang}. "
        f"Completed={counts['completed']}, Pending={counts['pending']}, Failed={counts['failed']}."
    )


def _add_stylesheet_to_opf(root: etree._Element, css_href: str) -> None:
    manifest = next((el for el in root.iter() if localname(el.tag) == "manifest"), None)
    if manifest is None:
        return
    if any(el.get("href") == css_href for el in manifest if localname(el.tag) == "item"):
        return
    existing_ids = {el.get("id") for el in manifest if el.get("id")}
    item_id = "iep-bilingual-css"
    idx = 2
    while item_id in existing_ids:
        item_id = f"iep-bilingual-css-{idx}"
        idx += 1
    item = etree.SubElement(manifest, f"{{{OPF_NS}}}item")
    item.set("id", item_id)
    item.set("href", css_href)
    item.set("media-type", "text/css")


def _link_stylesheet(root: etree._Element, css_rel_href: str) -> None:
    head = next((el for el in root if localname(el.tag) == "head"), None)
    if head is None:
        return
    for child in head:
        if localname(child.tag) == "link" and child.get("href") == css_rel_href:
            return
    ns = ""
    if isinstance(head.tag, str) and head.tag.startswith("{"):
        ns = head.tag[1 : head.tag.index("}")]
    link_el = etree.SubElement(head, f"{{{ns}}}link" if ns else "link")
    link_el.set("rel", "stylesheet")
    link_el.set("type", "text/css")
    link_el.set("href", css_rel_href)


def export_epub(
    job,
    output_path: str,
    *,
    mode: str | None = None,
    allow_partial: bool = False,
    trial: bool = False,
    provider_label: str | None = None,
) -> dict[str, object]:
    """Rebuild an EPUB 2/3 archive from a JobStore checkpoint and validate integrity."""
    src_path = job.verify_source()
    if os.path.realpath(output_path) == os.path.realpath(src_path):
        raise StudioError("Output EPUB path must be different from the source EPUB path.")

    export_mode = mode or job.meta("mode", "bilingual")
    if export_mode not in ("bilingual", "target-only"):
        raise StudioError(f"Unsupported export mode: {export_mode!r}")

    target_lang = job.meta("target_language", "zh-CN")
    label = provider_label or job.meta("provider", "byok")
    counts = job.counts()
    incomplete = counts["pending"] + counts["failed"]
    partial = incomplete > 0

    if partial and not allow_partial:
        raise StudioError(
            f"Job is incomplete ({counts['pending']} pending, {counts['failed']} failed). "
            "Resume translation or pass --allow-partial."
        )

    translations = job.completed_translations()
    modified: dict[str, bytes] = {}
    extra_members: dict[str, bytes] = {}
    applied = 0

    with EpubArchive(src_path) as book:
        opf_dir = posixpath.dirname(book.opf_path)
        css_archive_path = (
            posixpath.normpath(posixpath.join(opf_dir, BILINGUAL_CSS_NAME))
            if opf_dir
            else BILINGUAL_CSS_NAME
        )
        css_opf_href = posixpath.relpath(css_archive_path, opf_dir or ".")
        inject_css = export_mode == "bilingual" and bool(translations)
        if inject_css:
            extra_members[css_archive_path] = BILINGUAL_CSS.encode("utf-8")

        for doc_path, kind in book.translatable_docs():
            root = parse_xml(book.read(doc_path), doc_path)
            doc_applied = 0
            if kind == "xhtml":
                units, _ = extract_xhtml_units(root, doc_path)
                doc_ids = {el.get("id") for el in root.iter() if el.get("id")}
                for unit in units:
                    translated = translations.get(unit.id)
                    if translated is None or unit.segment is None:
                        continue
                    try:
                        apply_segment(unit.segment, translated, unit.tokens, export_mode, target_lang, doc_ids)
                    except ProtectedTokenError as exc:
                        raise StudioError(
                            f"Stored translation for {unit.id} in {doc_path} is invalid: {exc}"
                        ) from exc
                    doc_applied += 1
                if doc_applied > 0:
                    if export_mode == "target-only" and localname(root.tag) == "html":
                        root.set("lang", target_lang)
                        root.set(XML_LANG, target_lang)
                    if inject_css:
                        rel_css = posixpath.relpath(css_archive_path, posixpath.dirname(doc_path) or ".")
                        _link_stylesheet(root, rel_css)
                    modified[doc_path] = _serialize_xml(root)
            elif kind == "ncx":
                units, _ = extract_ncx_units(root, doc_path)
                for unit in units:
                    translated = translations.get(unit.id)
                    if translated is None or unit.element is None:
                        continue
                    apply_text_unit(unit.element, translated, export_mode)
                    doc_applied += 1
                if doc_applied > 0:
                    modified[doc_path] = _serialize_xml(root)
            else:  # opf
                units, _ = extract_opf_units(root, doc_path)
                for unit in units:
                    translated = translations.get(unit.id)
                    if translated is None or unit.element is None:
                        continue
                    apply_text_unit(unit.element, translated, export_mode)
                    doc_applied += 1
                if inject_css:
                    _add_stylesheet_to_opf(root, css_opf_href)
                _update_opf_metadata(
                    root,
                    mode=export_mode,
                    target_lang=target_lang,
                    provider_label=label,
                    partial=partial,
                    trial=trial,
                    epub_version=book.version,
                    counts=counts,
                )
                modified[doc_path] = _serialize_xml(root)
            applied += doc_applied

        out_dir = os.path.dirname(os.path.abspath(output_path)) or "."
        os.makedirs(out_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".iep-export-", suffix=".epub", dir=out_dir)
        os.close(fd)
        try:
            names = book.names()
            info_map = {info.filename: info for info in book.zf.infolist()}
            written: set[str] = set()
            with zipfile.ZipFile(tmp_path, "w") as out_zf:
                if "mimetype" in names:
                    mime_info = zipfile.ZipInfo("mimetype")
                    mime_info.compress_type = zipfile.ZIP_STORED
                    out_zf.writestr(mime_info, book.read("mimetype"))
                    written.add("mimetype")
                for name in names:
                    if name == "mimetype":
                        continue
                    info = info_map[name]
                    payload = modified.get(name)
                    if payload is None:
                        payload = extra_members.get(name)
                    if payload is None:
                        payload = book.read(name)
                    out_zf.writestr(info, payload)
                    written.add(name)
                for name, payload in extra_members.items():
                    if name not in written:
                        out_zf.writestr(name, payload, compress_type=zipfile.ZIP_DEFLATED)

            validation_errors = validate_epub(tmp_path)
            if validation_errors:
                inherited = {
                    err for err in validate_epub(src_path) if ": missing anchor #" in err
                }
                validation_errors = [err for err in validation_errors if err not in inherited]
            if validation_errors:
                raise StudioError(
                    "Exported EPUB failed structural validation: " + "; ".join(validation_errors[:8])
                )
            os.replace(tmp_path, output_path)
        except BaseException:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise

    return {
        "output_path": os.path.abspath(output_path),
        "mode": export_mode,
        "target_language": target_lang,
        "applied": applied,
        "partial": partial,
        "trial": trial,
        **counts,
    }
