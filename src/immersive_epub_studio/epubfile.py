"""EPUB 2/3 archive parsing: container.xml -> OPF -> manifest/spine/TOC."""

from __future__ import annotations

import hashlib
import posixpath
import zipfile
from dataclasses import dataclass
from urllib.parse import unquote

from lxml import etree

from .errors import StudioError

CONTAINER_PATH = "META-INF/container.xml"
XHTML_MT = "application/xhtml+xml"
NCX_MT = "application/x-dtbncx+xml"
OPF_NS = "http://www.idpf.org/2007/opf"
DC_NS = "http://purl.org/dc/elements/1.1/"
XML_NS = "http://www.w3.org/XML/1998/namespace"


def localname(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def safe_xml_parser() -> etree.XMLParser:
    """Create an XML parser hardened against XXE, DTD loading, and network access."""
    return etree.XMLParser(resolve_entities=False, no_network=True, dtd_validation=False)


def parse_xml(data: bytes, label: str) -> etree._Element:
    try:
        return etree.fromstring(data, parser=safe_xml_parser())
    except etree.XMLSyntaxError as exc:
        raise StudioError(f"Cannot parse XML in {label}: {exc}") from exc


def resolve_href(base_path: str, href: str) -> str:
    """Resolve an OPF/document-relative href into a normalized archive path."""
    base_dir = posixpath.dirname(base_path)
    return posixpath.normpath(posixpath.join(base_dir, unquote(href)))


@dataclass(slots=True)
class ManifestItem:
    id: str
    href: str
    media_type: str
    properties: str = ""


class EpubArchive:
    """Read-only view over an EPUB 2 or EPUB 3 archive."""

    def __init__(self, path: str) -> None:
        self.path = path
        try:
            self.zf = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError) as exc:
            raise StudioError(f"Not a readable EPUB/ZIP archive: {path}: {exc}") from exc

        names = set(self.zf.namelist())
        if CONTAINER_PATH not in names:
            self.zf.close()
            raise StudioError(f"{path}: missing {CONTAINER_PATH}")

        try:
            container = parse_xml(self.zf.read(CONTAINER_PATH), CONTAINER_PATH)
            rootfile = None
            for el in container.iter():
                if localname(el.tag) == "rootfile":
                    rootfile = el.get("full-path")
                    break
            if not rootfile or rootfile not in names:
                raise StudioError(f"{path}: OPF rootfile not found in archive")

            self.opf_path = rootfile
            self.opf = parse_xml(self.zf.read(rootfile), rootfile)
        except BaseException:
            self.zf.close()
            raise

        self.version = self.opf.get("version", "unknown")
        self.manifest: list[ManifestItem] = []
        self.manifest_by_id: dict[str, ManifestItem] = {}
        self.spine: list[str] = []
        self.ncx_path: str | None = None
        self.nav_path: str | None = None
        self.titles: list[str] = []
        self.languages: list[str] = []
        self.identifier = ""
        self._parse_opf()

    def _parse_opf(self) -> None:
        id_to_item: dict[str, ManifestItem] = {}
        spine_refs: list[str] = []

        for el in self.opf.iter():
            ln = localname(el.tag)
            if ln == "item":
                href = el.get("href")
                if not href:
                    continue
                item = ManifestItem(
                    id=el.get("id", ""),
                    href=resolve_href(self.opf_path, href),
                    media_type=el.get("media-type", ""),
                    properties=el.get("properties", ""),
                )
                self.manifest.append(item)
                if item.id:
                    id_to_item[item.id] = item
            elif ln == "itemref":
                ref = el.get("idref")
                if ref:
                    spine_refs.append(ref)
            elif isinstance(el.tag, str) and el.tag.startswith("{" + DC_NS + "}"):
                if ln == "title" and el.text and el.text.strip():
                    self.titles.append(el.text.strip())
                elif ln == "language" and el.text and el.text.strip():
                    self.languages.append(el.text.strip())
                elif ln == "identifier" and el.text and el.text.strip():
                    self.identifier = el.text.strip()

        self.manifest_by_id = id_to_item
        self.spine = [id_to_item[ref].href for ref in spine_refs if ref in id_to_item]
        for item in self.manifest:
            if item.media_type == NCX_MT:
                self.ncx_path = item.href
            if "nav" in item.properties.split():
                self.nav_path = item.href

    def names(self) -> list[str]:
        return self.zf.namelist()

    def read(self, name: str) -> bytes:
        return self.zf.read(name)

    def translatable_docs(self) -> list[tuple[str, str]]:
        """Ordered list of ``(archive_path, kind)`` documents containing translatable text."""
        docs: list[tuple[str, str]] = []
        seen: set[str] = set()
        xhtml_paths = {item.href for item in self.manifest if item.media_type == XHTML_MT}

        for path in self.spine:
            if path in xhtml_paths and path not in seen:
                docs.append((path, "xhtml"))
                seen.add(path)
        for item in self.manifest:
            if item.media_type == XHTML_MT and item.href not in seen:
                docs.append((item.href, "xhtml"))
                seen.add(item.href)
        if self.ncx_path and self.ncx_path in set(self.zf.namelist()):
            docs.append((self.ncx_path, "ncx"))
        docs.append((self.opf_path, "opf"))
        return docs

    def content_spine_docs(self) -> list[str]:
        """Spine XHTML documents excluding the EPUB 3 navigation document."""
        xhtml_paths = {item.href for item in self.manifest if item.media_type == XHTML_MT}
        return [
            path
            for path in self.spine
            if path in xhtml_paths and path != self.nav_path
        ]

    def close(self) -> None:
        self.zf.close()

    def __enter__(self) -> EpubArchive:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()
