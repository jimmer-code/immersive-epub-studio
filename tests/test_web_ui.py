from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from conftest import MockOpenAIState, make_mock_openai_transport
from immersive_epub_studio.exporter import validate_epub
from immersive_epub_studio.web import create_app


def _wait_for_job(client: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get(f"/api/jobs/{job_id}").json()
        if data["status"] in ("completed", "failed"):
            return data
        time.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not finish within {timeout}s")


def test_web_api_fallback_and_static_serving(tmp_path: Path, ed25519_pair, monkeypatch):
    _, pub_b64, _ = ed25519_pair
    monkeypatch.setenv("IEP_LICENSE_FILE", str(tmp_path / "license.key"))

    missing_ui = tmp_path / "absent_ui"
    app = create_app(web_ui_dir=missing_ui, license_public_key=pub_b64, data_root=tmp_path / "jobs")
    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200
        assert root.json() == {"ok": True, "service": "immersive-epub-studio-local"}

        status = client.get("/api/status").json()
        assert status["license"]["active"] is False
        assert status["license"]["tier"] == "free"
        assert any(p["id"] == "deepseek" for p in status["providers"])
        assert any(lang["code"] == "zh-CN" for lang in status["languages"])

    present_ui = tmp_path / "ui"
    present_ui.mkdir()
    (present_ui / "index.html").write_text("<h1>Custom UI</h1>", encoding="utf-8")
    app2 = create_app(web_ui_dir=present_ui, license_public_key=pub_b64, data_root=tmp_path / "jobs2")
    with TestClient(app2) as client:
        res = client.get("/")
        assert res.status_code == 200
        assert "Custom UI" in res.text
        assert client.get("/../secret.txt").status_code in (403, 404)


def test_web_api_license_and_job_lifecycle(epub3_path: Path, tmp_path: Path, ed25519_pair, monkeypatch):
    _, pub_b64, sign = ed25519_pair
    monkeypatch.setenv("IEP_LICENSE_FILE", str(tmp_path / "license.key"))
    secret_api_key = "sk-super-secret-never-persist-12345"
    state = MockOpenAIState()

    app = create_app(
        web_ui_dir=tmp_path / "no_ui",
        transport=make_mock_openai_transport(state),
        license_public_key=pub_b64,
        data_root=tmp_path / "jobs",
    )

    with TestClient(app) as client:
        # Invalid activation rejected cleanly.
        bad = client.post("/api/license/activate", json={"key": "iep_pro_invalid.token"})
        assert bad.status_code == 400
        assert bad.json()["active"] is False
        assert bad.json()["tier"] == "free"

        # Free tier job: glossary=true blocked with 403.
        with open(epub3_path, "rb") as fh:
            blocked = client.post(
                "/api/jobs",
                files={"file": ("sample.epub", fh, "application/epub+zip")},
                data={"provider": "openai", "api_key": secret_api_key, "glossary": "true"},
            )
        assert blocked.status_code == 403

        # Free tier job: capped at 2 of 4 chapters.
        with open(epub3_path, "rb") as fh:
            created = client.post(
                "/api/jobs",
                files={"file": ("sample.epub", fh, "application/epub+zip")},
                data={
                    "provider": "deepseek",
                    "api_key": secret_api_key,
                    "target_lang": "zh-CN",
                    "mode": "bilingual",
                    "workers": "8",
                    "glossary": "false",
                },
            )
        assert created.status_code == 200
        c_data = created.json()
        assert c_data["chapters_total"] == 4
        assert c_data["free_tier_capped"] is True

        finished = _wait_for_job(client, c_data["job_id"])
        assert finished["status"] == "completed"
        assert finished["chapters_done"] == 2
        assert finished["download_url"] == f"/api/jobs/{c_data['job_id']}/download"

        dl = client.get(finished["download_url"])
        assert dl.status_code == 200
        assert dl.headers["content-type"] == "application/epub+zip"
        downloaded = tmp_path / "downloaded.epub"
        downloaded.write_bytes(dl.content)
        assert validate_epub(str(downloaded)) == []

        # API key must never appear anywhere on disk inside the job directory.
        job_root = tmp_path / "jobs" / c_data["job_id"]
        for disk_file in job_root.rglob("*"):
            if disk_file.is_file():
                assert secret_api_key.encode("utf-8") not in disk_file.read_bytes()

        # Activate Pro, confirm status, then deactivate.
        token = sign(lid="iep_web_001")
        act = client.post("/api/license/activate", json={"key": token})
        assert act.status_code == 200
        assert act.json() == {"active": True, "tier": "pro", "license_id": "iep_web_001"}

        st = client.get("/api/status").json()
        assert st["license"] == {"active": True, "tier": "pro", "license_id": "iep_web_001"}

        deact = client.post("/api/license/deactivate")
        assert deact.status_code == 200
        assert deact.json() == {"ok": True}
        assert client.get("/api/status").json()["license"]["active"] is False
