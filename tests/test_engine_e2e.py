from __future__ import annotations

import zipfile
from pathlib import Path

from lxml import etree

from conftest import MockOpenAIState, build_synthetic_epub3, make_mock_openai_transport
from immersive_epub_studio.cli import main as cli_main
from immersive_epub_studio.engine import translate_epub, translate_folder
from immersive_epub_studio.epubfile import EpubArchive, parse_xml
from immersive_epub_studio.exporter import validate_epub
from immersive_epub_studio.providers import resolve_provider_config


async def test_bilingual_epub3_e2e_preserves_structure(epub3_path: Path, tmp_path: Path, ed25519_pair):
    _, pub_b64, sign = ed25519_pair
    state = MockOpenAIState()
    out_epub = tmp_path / "out.bilingual.epub"
    job_dir = tmp_path / "job"
    cfg = resolve_provider_config("deepseek", api_key="test-key", model="deepseek-chat")

    report = await translate_epub(
        str(epub3_path),
        output_path=str(out_epub),
        job_dir=str(job_dir),
        provider_config=cfg,
        target_lang="ja",
        mode="bilingual",
        workers=4,
        glossary_pass=True,
        license_token=sign(),
        license_public_key=pub_b64,
        transport=make_mock_openai_transport(state),
        retry_delay=0.0,
    )

    assert report.tier == "pro_lifetime"
    assert report.free_tier_capped is False
    assert report.glossary_terms == 2
    assert report.output_path == str(out_epub.resolve())
    assert validate_epub(str(out_epub)) == []
    assert state.glossary_calls == 1
    assert state.glossaries_seen and state.glossaries_seen[0]["Quantum Drift"] == "量子漂移"

    with EpubArchive(str(out_epub)) as book:
        assert "OEBPS/iep-bilingual.css" in book.names()
        ch1 = parse_xml(book.read("OEBPS/ch1.xhtml"), "OEBPS/ch1.xhtml")
        targets = [el for el in ch1.iter() if el.get("class") == "iep-target"]
        assert len(targets) >= 4
        assert all(el.get("lang") == "ja" for el in targets)
        raw_ch1 = etree.tostring(ch1, encoding="unicode")
        assert "[ja]" in raw_ch1
        assert "def compute_1(x):" in raw_ch1
        assert "E=mc^2" in raw_ch1
        assert 'src="images/dot.png"' in raw_ch1
        assert 'href="#fn-1"' in raw_ch1
        assert 'id="fn-1"' in raw_ch1
        assert "⟦alpha⟧" in raw_ch1
        assert "OEBPS/images/dot.png" in book.names()


async def test_target_only_and_epub2_e2e(epub3_path: Path, epub2_path: Path, tmp_path: Path, ed25519_pair):
    _, pub_b64, sign = ed25519_pair
    cfg = resolve_provider_config("ollama")

    out3 = tmp_path / "out.es.epub"
    report3 = await translate_epub(
        str(epub3_path),
        output_path=str(out3),
        job_dir=str(tmp_path / "job3"),
        provider_config=cfg,
        target_lang="es",
        mode="target-only",
        license_token=sign(),
        license_public_key=pub_b64,
        transport=make_mock_openai_transport(MockOpenAIState()),
    )
    assert report3.output_path is not None
    assert validate_epub(str(out3)) == []
    with zipfile.ZipFile(out3) as zf:
        assert "OEBPS/iep-bilingual.css" not in zf.namelist()
        opf_text = zf.read("OEBPS/content.opf").decode("utf-8")
        assert "<dc:language>es</dc:language>" in opf_text
        ch1_text = zf.read("OEBPS/ch1.xhtml").decode("utf-8")
        assert "[es]" in ch1_text
        assert "iep-target" not in ch1_text

    out2 = tmp_path / "out2.bilingual.epub"
    report2 = await translate_epub(
        str(epub2_path),
        output_path=str(out2),
        job_dir=str(tmp_path / "job2"),
        provider_config=cfg,
        target_lang="zh-CN",
        mode="bilingual",
        license_token=sign(),
        license_public_key=pub_b64,
        transport=make_mock_openai_transport(MockOpenAIState()),
    )
    assert report2.output_path is not None
    assert validate_epub(str(out2)) == []
    with zipfile.ZipFile(out2) as zf:
        ncx_text = zf.read("OEBPS/toc.ncx").decode("utf-8")
        assert "[zh-CN] Field Entry One" in ncx_text


async def test_resume_after_interruption_skips_completed_units(epub3_path: Path, tmp_path: Path, ed25519_pair):
    _, pub_b64, sign = ed25519_pair
    job_dir = tmp_path / "resume_job"
    out_epub = tmp_path / "resumed.epub"
    cfg = resolve_provider_config("openai", api_key="test-key")

    first_state = MockOpenAIState(fail_chapter_once="Chapter 2")
    first = await translate_epub(
        str(epub3_path),
        output_path=str(out_epub),
        job_dir=str(job_dir),
        provider_config=cfg,
        target_lang="zh-CN",
        mode="bilingual",
        workers=1,
        license_token=sign(),
        license_public_key=pub_b64,
        transport=make_mock_openai_transport(first_state),
        retries=0,
        retry_delay=0.0,
    )
    assert first.paused is True
    assert first.output_path is None
    assert len(first_state.seen_unit_ids) > 0
    already_done = set(first_state.seen_unit_ids)

    second_state = MockOpenAIState()
    second = await translate_epub(
        str(epub3_path),
        output_path=str(out_epub),
        job_dir=str(job_dir),
        provider_config=cfg,
        target_lang="zh-CN",
        mode="bilingual",
        workers=1,
        resume=True,
        license_token=sign(),
        license_public_key=pub_b64,
        transport=make_mock_openai_transport(second_state),
        retries=0,
        retry_delay=0.0,
    )
    assert second.paused is False
    assert second.output_path == str(out_epub.resolve())
    assert validate_epub(str(out_epub)) == []
    # Already-completed units from run 1 must never be re-sent on resume.
    assert already_done.isdisjoint(set(second_state.seen_unit_ids))


async def test_parallel_workers_and_batch_folder(tmp_path: Path, ed25519_pair):
    _, pub_b64, sign = ed25519_pair
    in_dir = tmp_path / "books"
    out_dir = tmp_path / "translated"
    in_dir.mkdir()
    build_synthetic_epub3(in_dir / "book_a.epub", num_chapters=4)
    build_synthetic_epub3(in_dir / "book_b.epub", num_chapters=2)

    state = MockOpenAIState(delay_seconds=0.03)
    cfg = resolve_provider_config("openrouter", api_key="test-key")
    reports = await translate_folder(
        str(in_dir),
        str(out_dir),
        provider_config=cfg,
        target_lang="fr",
        mode="bilingual",
        workers=4,
        license_token=sign(),
        license_public_key=pub_b64,
        transport=make_mock_openai_transport(state),
    )
    assert len(reports) == 2
    assert state.peak_in_flight >= 2
    for rep in reports:
        assert rep.output_path is not None
        assert validate_epub(rep.output_path) == []


def test_cli_smoke(epub3_path: Path, capsys):
    assert cli_main(["presets"]) == 0
    assert "deepseek" in capsys.readouterr().out
    assert cli_main(["inspect", str(epub3_path)]) == 0
    assert '"epub_version": "3.0"' in capsys.readouterr().out
    assert cli_main(["license"]) == 0
    assert '"plan": "free"' in capsys.readouterr().out
