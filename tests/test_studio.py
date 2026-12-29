from __future__ import annotations

import io
import json
import time
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import MockOpenAIState, make_mock_openai_transport
from immersive_epub_studio.web import create_app
from test_web_ui import _wait_for_job


@pytest.fixture
def studio(tmp_path, ed25519_pair, monkeypatch):
    _, public_key, sign = ed25519_pair
    monkeypatch.setenv("IEP_LICENSE_FILE", str(tmp_path / "license.key"))
    monkeypatch.delenv("IEP_LICENSE_TOKEN", raising=False)
    state = MockOpenAIState()

    def app():
        return create_app(
            license_public_key=public_key, data_root=tmp_path / "jobs",
            transport=make_mock_openai_transport(state),
        )

    with TestClient(app()) as client:
        yield client, state, sign, app


def upload(client, *books):
    return client.post("/api/books", files=[
        ("files", ("book.epub", book.read_bytes(), "application/epub+zip")) for book in books
    ])


def start(client, *ids, **options):
    return client.post("/api/queue", json={"job_ids": ids, "provider": "ollama", **options})


def test_trial_preview_edit_and_protection(studio, epub3_path):
    client, state, _, _ = studio
    book = upload(client, epub3_path).json()[0]
    assert book["free_tier_capped"] and book["estimate"]["input"] > 0
    job_id = book["job_id"]
    url = f"/api/jobs/{job_id}"
    assert client.post(url + "/extract", json={"provider": "ollama"}).status_code == 403
    assert start(client, job_id, glossary=True).status_code == 403
    assert state.glossary_calls == 0
    assert start(client, job_id, workers=8).status_code == 200
    finished = _wait_for_job(client, job_id)
    assert finished["chapters_done"] == 2 and state.peak_in_flight == 1
    proof = client.get(url + "/preview/0").json()
    assert proof["total"] == proof["aligned"] > 0
    assert proof["protected"] == {"math": 1, "code": 2, "footnote": 1}
    assert client.get(url + "/preview/4").status_code == 404
    outside = client.get(url + "/preview/2").json()["units"][0]
    restricted = url + "/units/" + outside["id"]
    assert client.put(restricted, json={"previous": "", "translation": "edit"}).status_code == 403
    assert client.post(restricted + "/retranslate", json={"provider": "ollama"}).status_code == 403
    paragraph = next(u for u in proof["units"] if any(s["style"] == "math" for s in u.get("source", [])))
    assert proof["units"][3]["status"] == "protected"
    edit = url + "/units/" + paragraph["id"]
    old = paragraph["translation"]
    assert client.put(edit, json={"previous": old, "translation": "lost markers"}).status_code == 400
    assert client.get(url + "/preview/0").json() == proof
    before = len(state.seen_unit_ids)
    suggested = client.post(edit + "/retranslate", json={"provider": "ollama"}).json()
    assert suggested["translation"] == old
    assert state.seen_unit_ids[before:] == [paragraph["id"]]
    change = {"previous": old, "translation": "revised <script> " + old}
    assert client.put(edit, json=change).status_code == 200
    assert client.put(edit, json=change).status_code == 409
    with zipfile.ZipFile(io.BytesIO(client.get(url + "/download").content)) as archive:
        text = archive.read("OEBPS/ch1.xhtml").decode()
        assert "revised &lt;script&gt;" in text and 'href="#fn-1"' in text


def test_glossary_roundtrip_and_review(studio, epub2_path):
    client, state, sign, app = studio
    path = "/api/glossary"
    term = {"source": "compass", "target": "指南针", "note": "navigation"}
    assert client.put(path, json=[term]).json() == [term]
    assert client.put(path, json=[term, term]).status_code == 400
    term["target"] = "罗盘"
    assert client.put(path, json=[term]).json() == [term]
    assert client.post(path + "/import", files={"file": ("bad.json", b"[]bad")}).status_code == 400
    assert client.get(path).json() == [term]
    exported = client.get(path + "/export").content
    assert client.put(path, json=[]).json() == []
    assert client.post(path + "/import", files={"file": ("terms.json", exported)}).json() == [term]
    imported = client.post(path + "/import", files={"file": ("flat.json", b'{"north":"Nord"}')}).json()
    assert len(imported) == 2
    with TestClient(app()) as restored:
        assert restored.get(path).json() == imported
    job_id = upload(client, epub2_path).json()[0]["job_id"]
    start(client, job_id, apply_glossary=True)
    assert _wait_for_job(client, job_id)["status"] == "completed"
    assert state.glossaries_seen[0] == {"compass": "罗盘", "north": "Nord"}
    client.post("/api/license/activate", json={"key": sign()})
    suggestions = client.post(f"/api/jobs/{job_id}/extract", json={"provider": "ollama"}).json()
    assert suggestions[0]["source"] == "Quantum Drift"
    assert client.get(path).json() == imported


def test_batch_queue_live_progress_pause_restart_and_zip(studio, epub3_path, tmp_path):
    client, state, sign, app = studio
    assert upload(client, epub3_path, epub3_path).status_code == 403
    assert start(client, "a", "b").status_code == 403
    assert client.get("/api/bundle?ids=a,b").status_code == 403
    client.post("/api/license/activate", json={"key": sign()})
    broken = tmp_path / "broken.epub"
    broken.write_bytes(b"broken")
    assert upload(client, epub3_path, broken).status_code == 400
    assert client.get("/api/jobs").json() == []
    a, b = [book["job_id"] for book in upload(client, epub3_path, epub3_path).json()]
    state.delay_seconds = .08
    assert start(client, a, b, target_lang="ja").status_code == 200
    assert start(client, b).status_code == 409
    assert client.get(f"/api/jobs/{b}").json()["status"] == "queued"
    deadline = time.monotonic() + 4
    while not client.get(f"/api/jobs/{a}").json()["chapters_done"]:
        assert time.monotonic() < deadline
        time.sleep(.01)
    assert client.get(f"/api/jobs/{a}/preview/0").json()["aligned"] > 0
    for key in (b, a):
        assert client.post(f"/api/jobs/{key}/pause").json()["status"] == "paused"
    done = list(state.seen_unit_ids)
    assert done
    state.delay_seconds = .005
    with TestClient(app()) as restored:
        assert start(restored, a).status_code == 200
        assert _wait_for_job(restored, a)["target_lang"] == "ja"
        assert set(done).isdisjoint(state.seen_unit_ids[len(done):])
        assert start(restored, b).status_code == 200
        assert _wait_for_job(restored, b)["status"] == "completed"
        result = restored.get(f"/api/bundle?ids={a},{b}")
        with zipfile.ZipFile(io.BytesIO(result.content)) as bundle:
            assert len(set(bundle.namelist())) == 2
            for name in bundle.namelist():
                assert zipfile.is_zipfile(io.BytesIO(bundle.read(name)))
        assert restored.delete(f"/api/jobs/{b}").status_code == 200
        assert restored.get(f"/api/jobs/{b}").status_code == 404


def test_provider_usage_and_error_privacy(tmp_path, epub2_path, monkeypatch):
    monkeypatch.setenv("IEP_LICENSE_FILE", str(tmp_path / "license"))
    secret = "local-test-secret"
    failed = False

    def provider(request):
        if failed:
            return httpx.Response(401, text=secret)
        units = json.loads(json.loads(request.content)["messages"][1]["content"])["units"]
        reply = json.dumps({"translations": {unit["id"]: unit["text"] for unit in units}})
        return httpx.Response(200, json={
            "usage": {"prompt_tokens": 300, "completion_tokens": 92},
            "choices": [{"message": {"content": reply}}],
        })

    with TestClient(create_app(data_root=tmp_path / "jobs", transport=httpx.MockTransport(provider))) as client:
        job_id = upload(client, epub2_path).json()[0]["job_id"]
        start(client, job_id, api_key=secret)
        assert _wait_for_job(client, job_id)["usage"] == {"input": 300, "output": 92}
        failed = True
        job_id = upload(client, epub2_path).json()[0]["job_id"]
        start(client, job_id, api_key=secret)
        assert "401" in _wait_for_job(client, job_id)["error"]
        assert secret not in client.get("/api/jobs").text
        for path in (tmp_path / "jobs").rglob("*"):
            if path.is_file():
                assert secret.encode() not in path.read_bytes()
