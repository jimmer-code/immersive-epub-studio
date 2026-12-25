from __future__ import annotations

import asyncio
import base64
import json
import zipfile
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def make_ed25519_keypair():
    priv = Ed25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes_raw()
    pub_b64 = base64.urlsafe_b64encode(pub_raw).rstrip(b"=").decode("ascii")

    def sign(
        *,
        email: str = "reader@example.com",
        lid: str = "iep_test_001",
        plan: str = "pro_lifetime",
        iat: int = 1_760_000_000,
        exp: int | None = None,
    ) -> str:
        payload: dict[str, object] = {
            "v": 1,
            "plan": plan,
            "lid": lid,
            "email": email,
            "iat": iat,
        }
        if exp is not None:
            payload["exp"] = exp
        payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        sig_bytes = priv.sign(payload_bytes)
        p64 = base64.urlsafe_b64encode(payload_bytes).rstrip(b"=").decode("ascii")
        s64 = base64.urlsafe_b64encode(sig_bytes).rstrip(b"=").decode("ascii")
        return f"iep_pro_{p64}.{s64}"

    return priv, pub_b64, sign


def build_synthetic_epub3(
    path: Path,
    *,
    num_chapters: int = 4,
    extra_paragraphs_per_chapter: int = 0,
    paragraph_padding: str = "",
) -> Path:
    manifest_items = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '<item id="css" href="styles.css" media-type="text/css"/>',
        '<item id="img1" href="images/dot.png" media-type="image/png"/>',
    ]
    spine_items = []
    nav_links = []
    ncx_points = []
    chapters: dict[str, str] = {}

    for idx in range(1, num_chapters + 1):
        ch_file = f"ch{idx}.xhtml"
        manifest_items.append(
            f'<item id="ch{idx}" href="{ch_file}" media-type="application/xhtml+xml"/>'
        )
        spine_items.append(f'<itemref idref="ch{idx}"/>')
        nav_links.append(f'<li><a href="{ch_file}">Chapter {idx}: Quantum Drift</a></li>')
        ncx_points.append(
            f'<navPoint id="np{idx}" playOrder="{idx}">'
            f"<navLabel><text>Chapter {idx}: Quantum Drift</text></navLabel>"
            f'<content src="{ch_file}"/>'
            f"</navPoint>"
        )
        extra_html = "".join(
            f"<p>Extra paragraph {p} in chapter {idx}. {paragraph_padding}</p>\n"
            for p in range(1, extra_paragraphs_per_chapter + 1)
        )
        chapters[f"OEBPS/{ch_file}"] = f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="en" xml:lang="en">
  <head>
    <title>Chapter {idx}</title>
    <link rel="stylesheet" type="text/css" href="styles.css"/>
  </head>
  <body>
    <h1 id="heading-{idx}">Chapter {idx}: Quantum Drift</h1>
    <p>In <em>chapter {idx}</em>, Ada checks <code>value = {idx}</code> and notes <math xmlns="http://www.w3.org/1998/Math/MathML"><semantics><mi>E</mi><annotation encoding="application/x-tex">E=mc^2</annotation></semantics></math> with a tiny image <img src="images/dot.png" alt="dot"/> and a footnote.<a id="ref-{idx}" href="#fn-{idx}" epub:type="noteref"><sup>{idx}</sup></a></p>
    <p>Literal bracket test: ⟦alpha⟧ stays readable.</p>
    <pre><code>def compute_{idx}(x):
    return x * {idx}</code></pre>
    <ul>
      <li>First observation in chapter {idx}.</li>
      <li>Second observation in chapter {idx}.</li>
    </ul>
    {extra_html}
    <aside id="fn-{idx}" epub:type="footnote">
      <p>Footnote {idx}: verified experimentally by Turing Lab.</p>
    </aside>
  </body>
</html>
"""

    opf = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="bookid">urn:uuid:11111111-2222-3333-4444-555555555555</dc:identifier>
    <dc:title>Synthetic Science Handbook</dc:title>
    <dc:language>en</dc:language>
    <meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>
  </metadata>
  <manifest>
    {"".join(manifest_items)}
  </manifest>
  <spine toc="ncx">
    {"".join(spine_items)}
  </spine>
</package>
"""

    nav = f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="en" xml:lang="en">
  <head><title>Table of Contents</title></head>
  <body>
    <nav epub:type="toc" id="toc">
      <h1>Contents</h1>
      <ol>{"".join(nav_links)}</ol>
    </nav>
  </body>
</html>
"""

    ncx = f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="urn:uuid:11111111-2222-3333-4444-555555555555"/></head>
  <docTitle><text>Synthetic Science Handbook</text></docTitle>
  <navMap>{"".join(ncx_points)}</navMap>
</ncx>
"""

    container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""

    with zipfile.ZipFile(path, "w") as zf:
        zi = zipfile.ZipInfo("mimetype")
        zi.compress_type = zipfile.ZIP_STORED
        zf.writestr(zi, b"application/epub+zip")
        zf.writestr("META-INF/container.xml", container.encode("utf-8"))
        zf.writestr("OEBPS/content.opf", opf.encode("utf-8"))
        zf.writestr("OEBPS/nav.xhtml", nav.encode("utf-8"))
        zf.writestr("OEBPS/toc.ncx", ncx.encode("utf-8"))
        zf.writestr("OEBPS/styles.css", b"body { font-family: serif; }\n")
        zf.writestr("OEBPS/images/dot.png", TINY_PNG)
        for member, content in chapters.items():
            zf.writestr(member, content.encode("utf-8"))
    return path


def build_synthetic_epub2(path: Path) -> Path:
    opf = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">urn:uuid:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee</dc:identifier>
    <dc:title>Classic Field Notes</dc:title>
    <dc:language>en</dc:language>
  </metadata>
  <manifest>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine toc="ncx">
    <itemref idref="ch1"/>
  </spine>
</package>
"""
    ncx = """<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="urn:uuid:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"/></head>
  <docTitle><text>Classic Field Notes</text></docTitle>
  <navMap>
    <navPoint id="np1" playOrder="1">
      <navLabel><text>Field Entry One</text></navLabel>
      <content src="ch1.xhtml"/>
    </navPoint>
  </navMap>
</ncx>
"""
    ch1 = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" lang="en" xml:lang="en">
  <head><title>Field Entry One</title></head>
  <body>
    <h1>Field Entry One</h1>
    <p>The compass pointed <em>north</em> under clear skies.</p>
  </body>
</html>
"""
    container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""
    with zipfile.ZipFile(path, "w") as zf:
        zi = zipfile.ZipInfo("mimetype")
        zi.compress_type = zipfile.ZIP_STORED
        zf.writestr(zi, b"application/epub+zip")
        zf.writestr("META-INF/container.xml", container.encode("utf-8"))
        zf.writestr("OEBPS/content.opf", opf.encode("utf-8"))
        zf.writestr("OEBPS/toc.ncx", ncx.encode("utf-8"))
        zf.writestr("OEBPS/ch1.xhtml", ch1.encode("utf-8"))
    return path


class MockOpenAIState:
    def __init__(self, *, fail_chapter_once: str | None = None, delay_seconds: float = 0.0) -> None:
        self.seen_unit_ids: list[str] = []
        self.glossaries_seen: list[dict[str, str]] = []
        self.glossary_calls = 0
        self.fail_chapter_once = fail_chapter_once
        self.failed_once = False
        self.delay_seconds = delay_seconds
        self.in_flight = 0
        self.peak_in_flight = 0
        self.auth_headers: list[str | None] = []


def make_mock_openai_transport(state: MockOpenAIState) -> httpx.MockTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        state.auth_headers.append(request.headers.get("authorization"))
        body = json.loads(request.content.decode("utf-8"))
        system_msg = body["messages"][0]["content"]
        user_payload = json.loads(body["messages"][1]["content"])

        if "Extract up to" in system_msg:
            state.glossary_calls += 1
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {"glossary": {"Quantum Drift": "量子漂移", "Turing Lab": "图灵实验室"}},
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ]
                },
            )

        target_lang = str(user_payload.get("target_language", "tr"))
        units = user_payload["units"]
        if isinstance(user_payload.get("glossary"), dict):
            state.glossaries_seen.append(user_payload["glossary"])

        if (
            state.fail_chapter_once
            and not state.failed_once
            and any(state.fail_chapter_once in str(u.get("chapter", "")) for u in units)
        ):
            state.failed_once = True
            return httpx.Response(503, text="simulated outage")

        state.in_flight += 1
        state.peak_in_flight = max(state.peak_in_flight, state.in_flight)
        try:
            if state.delay_seconds > 0:
                await asyncio.sleep(state.delay_seconds)
            translations = {}
            for unit in units:
                uid = unit["id"]
                state.seen_unit_ids.append(uid)
                translations[uid] = f"[{target_lang}] {unit['text']}"
        finally:
            state.in_flight -= 1

        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"translations": translations}, ensure_ascii=False)
                        }
                    }
                ]
            },
        )

    return httpx.MockTransport(handler)


@pytest.fixture
def epub3_path(tmp_path: Path) -> Path:
    return build_synthetic_epub3(tmp_path / "sample.epub", num_chapters=4)


@pytest.fixture
def epub2_path(tmp_path: Path) -> Path:
    return build_synthetic_epub2(tmp_path / "sample2.epub")


@pytest.fixture
def ed25519_pair():
    return make_ed25519_keypair()
