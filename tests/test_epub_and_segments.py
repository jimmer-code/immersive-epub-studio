from __future__ import annotations

import pytest
from lxml import etree

from immersive_epub_studio.epubfile import EpubArchive
from immersive_epub_studio.errors import ProtectedTokenError
from immersive_epub_studio.exporter import validate_epub
from immersive_epub_studio.segments import apply_segment, iter_segments, parse_protected, serialize_segment


def test_synthetic_epubs_are_valid(epub3_path, epub2_path):
    assert validate_epub(str(epub3_path)) == []
    assert validate_epub(str(epub2_path)) == []
    with EpubArchive(str(epub3_path)) as book:
        assert book.version == "3.0"
        assert book.nav_path is not None
        assert book.ncx_path is not None
        assert len(book.content_spine_docs()) == 4
    with EpubArchive(str(epub2_path)) as book2:
        assert book2.version == "2.0"
        assert book2.ncx_path is not None
        assert book2.nav_path is None


def test_protected_tokens_roundtrip_and_movable_rules():
    xml = (
        '<p>Read <em>alpha</em> and <strong>beta</strong> with <code>x = 1</code>'
        ' and <math><mi>y</mi></math> plus <img src="a.png" alt="a"/>'
        ' and ⟦raw⟧<a id="r1" href="#fn1"><sup>1</sup></a>.</p>'
    )
    root = etree.fromstring(xml)
    segments, excluded = iter_segments(root)
    assert excluded == []
    seg = segments[0]
    protected, tokens, plain = serialize_segment(seg)
    assert "⟦0⟧raw⟧" in protected
    assert "alpha" in plain

    # Exact replay passes.
    lead, elems = parse_protected(protected, tokens, source=protected)
    assert "Read" in lead
    assert len(elems) == 6

    # Reordering pure styling + inline code tokens is allowed.
    swapped = protected.replace("⟦1⟧alpha⟦/1⟧", "TMP_A").replace("⟦2⟧beta⟦/2⟧", "⟦1⟧阿尔法⟦/1⟧").replace("TMP_A", "⟦2⟧贝塔⟦/2⟧")
    parse_protected(swapped, tokens, source=protected)

    # Dropping a token is rejected.
    with pytest.raises(ProtectedTokenError):
        parse_protected(protected.replace("⟦5/⟧", ""), tokens, source=protected)

    # Duplicating a token is rejected.
    with pytest.raises(ProtectedTokenError):
        parse_protected(protected + "⟦3/⟧", tokens, source=protected)

    # Injecting an unescaped bracket is rejected.
    with pytest.raises(ProtectedTokenError):
        parse_protected(protected + "⟦99⟧", tokens, source=protected)

    # Reordering a footnote link with href/id against another fixed token is rejected.
    reordered_link = protected.replace("⟦5/⟧", "TMP").replace("⟦6⟧⟦7⟧1⟦/7⟧⟦/6⟧", "⟦5/⟧").replace("TMP", "⟦6⟧⟦7⟧1⟦/7⟧⟦/6⟧")
    with pytest.raises(ProtectedTokenError):
        parse_protected(reordered_link, tokens, source=protected)


def test_bilingual_deduplicates_cloned_ids():
    xml = '<body><p>Note<a id="ref-1" href="#fn-1"><sup>1</sup></a>.</p><aside id="fn-1"><p>Body.</p></aside></body>'
    root = etree.fromstring(xml)
    segments, _ = iter_segments(root)
    seg = next(s for s in segments if serialize_segment(s)[2].strip())
    protected, tokens, _ = serialize_segment(seg)
    doc_ids = {"ref-1", "fn-1"}
    apply_segment(seg, f"[ja] {protected}", tokens, "bilingual", "ja", doc_ids)
    all_ids = [el.get("id") for el in root.iter() if el.get("id")]
    assert len(all_ids) == len(set(all_ids))
    assert "ref-1" in all_ids
    assert "ref-1-ja" in all_ids
    wrapper = root.find("div")
    assert wrapper is not None
    assert wrapper.get("class") == "iep-target"
    assert wrapper.get("lang") == "ja"
