from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from fastapi import FastAPI
from fastapi.testclient import TestClient

from conftest import MockOpenAIState, build_synthetic_epub3, make_mock_openai_transport
from immersive_epub_studio.engine import translate_epub, translate_folder
from immersive_epub_studio.errors import LicenseError
from immersive_epub_studio.exporter import validate_epub
from immersive_epub_studio.license import (
    FREE_MAX_CHARS,
    activate_license,
    current_license_status,
    remove_license_token,
    verify_license_token,
)
from immersive_epub_studio.providers import resolve_provider_config


def test_ed25519_verification_and_failure_modes(ed25519_pair, monkeypatch):
    priv, pub_b64, sign = ed25519_pair
    token = sign(email="buyer@example.com", lid="iep_abc123")

    ok = verify_license_token(token, public_key=pub_b64)
    assert ok.active is True
    assert ok.plan == "pro_lifetime"
    assert ok.email == "buyer@example.com"
    assert ok.license_id == "iep_abc123"

    pem_pub = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    assert verify_license_token(token, public_key=pem_pub).active is True

    # Fail closed when no public key is configured.
    monkeypatch.delenv("IEP_LICENSE_PUBLIC_KEY", raising=False)
    assert verify_license_token(token, public_key="").active is False

    # Tampered payload rejected.
    prefix, sig = token.split(".")
    bad_payload = base64.urlsafe_b64encode(
        json.dumps({"v": 1, "plan": "pro_lifetime", "lid": "hacked", "email": "x@y.z", "iat": 1}).encode()
    ).rstrip(b"=").decode("ascii")
    assert verify_license_token(f"iep_pro_{bad_payload}.{sig}", public_key=pub_b64).active is False

    # Expired token rejected.
    expired = sign(exp=1_000)
    assert verify_license_token(expired, public_key=pub_b64, now=2_000).active is False

    # Bad prefix rejected.
    assert verify_license_token("bad_prefix.abc", public_key=pub_b64).active is False


async def test_free_tier_chapter_and_char_caps_vs_pro(tmp_path: Path, ed25519_pair):
    _, pub_b64, sign = ed25519_pair
    cfg = resolve_provider_config("gemini", api_key="test-key")

    # 4-chapter EPUB: free tier stops after 2 chapters and forces 1 worker.
    four_ch = build_synthetic_epub3(tmp_path / "four.epub", num_chapters=4)
    free_state = MockOpenAIState(delay_seconds=0.02)
    free_out = tmp_path / "four.free.epub"
    free_rep = await translate_epub(
        str(four_ch),
        output_path=str(free_out),
        job_dir=str(tmp_path / "job_free"),
        provider_config=cfg,
        target_lang="de",
        mode="bilingual",
        workers=8,
        license_public_key=pub_b64,
        transport=make_mock_openai_transport(free_state),
    )
    assert free_rep.tier == "free"
    assert free_rep.free_tier_capped is True
    assert free_rep.workers_used == 1
    assert free_rep.chapters_done == 2
    assert free_rep.chapters_total == 4
    assert free_state.peak_in_flight == 1
    assert free_rep.output_path is not None
    assert validate_epub(free_rep.output_path) == []

    # Long single chapter: free tier stops at <= 15,000 source characters.
    long_ch = build_synthetic_epub3(
        tmp_path / "long.epub",
        num_chapters=1,
        extra_paragraphs_per_chapter=60,
        paragraph_padding="A" * 350,
    )
    long_rep = await translate_epub(
        str(long_ch),
        output_path=str(tmp_path / "long.free.epub"),
        job_dir=str(tmp_path / "job_long"),
        provider_config=cfg,
        target_lang="de",
        mode="bilingual",
        license_public_key=pub_b64,
        transport=make_mock_openai_transport(MockOpenAIState()),
    )
    assert long_rep.free_tier_capped is True
    from immersive_epub_studio.jobdb import JobStore

    with JobStore(long_rep.job_dir, readonly=True) as job:
        completed_chars = job.con.execute(
            "SELECT COALESCE(SUM(chars), 0) FROM units WHERE status = 'completed'"
        ).fetchone()[0]
    assert 0 < completed_chars <= FREE_MAX_CHARS

    # Free tier blocks glossary pass and batch folder translation.
    with pytest.raises(LicenseError):
        await translate_epub(
            str(four_ch),
            job_dir=str(tmp_path / "job_glossary"),
            provider_config=cfg,
            glossary_pass=True,
            license_public_key=pub_b64,
            transport=make_mock_openai_transport(MockOpenAIState()),
        )
    with pytest.raises(LicenseError):
        await translate_folder(
            str(tmp_path),
            str(tmp_path / "batch_out"),
            provider_config=cfg,
            license_public_key=pub_b64,
        )

    # Pro unlocks all 4 chapters and parallel workers.
    pro_rep = await translate_epub(
        str(four_ch),
        output_path=str(tmp_path / "four.pro.epub"),
        job_dir=str(tmp_path / "job_pro"),
        provider_config=cfg,
        target_lang="de",
        mode="bilingual",
        workers=8,
        license_token=sign(),
        license_public_key=pub_b64,
        transport=make_mock_openai_transport(MockOpenAIState()),
    )
    assert pro_rep.tier == "pro_lifetime"
    assert pro_rep.free_tier_capped is False
    assert pro_rep.workers_used == 8
    assert pro_rep.chapters_done == 4


def test_short_code_activation_and_persistence(tmp_path: Path, ed25519_pair, monkeypatch):
    _, pub_b64, sign = ed25519_pair
    lic_file = tmp_path / "license.key"
    monkeypatch.setenv("IEP_LICENSE_FILE", str(lic_file))
    monkeypatch.setenv("IEP_LICENSE_PUBLIC_KEY", pub_b64)

    token = sign(lid="iep_short_001")
    store_app = FastAPI()

    @store_app.post("/api/license/exchange")
    async def exchange(body: dict):
        if body.get("code") == "IEP-1234-5678":
            return {"ok": True, "token": token}
        return {"error": "not found"}

    # Directly test monkeypatched httpx.post against TestClient.
    import httpx
    import immersive_epub_studio.license as lic_mod

    client = TestClient(store_app)
    monkeypatch.setattr(
        lic_mod.httpx,
        "post",
        lambda url, json=None, timeout=15.0: client.post("/api/license/exchange", json=json),
    )

    st = activate_license("IEP-1234-5678", exchange_endpoint="http://test/api/license/exchange")
    assert st.active is True
    assert st.license_id == "iep_short_001"
    assert lic_file.is_file()
    assert current_license_status().active is True

    assert remove_license_token() is True
    assert current_license_status().active is False
