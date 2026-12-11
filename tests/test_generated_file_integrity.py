"""Offline checks for byte changes between build, review, download and archiving."""
import hashlib
import json
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from media_automation.web.original.generation import generate
from media_automation.web.original.onedrive import CloudError, OneDrive
from media_automation.web.original.server import make_server
from media_automation.web.original.work_store import WorkStore
from test_isolated_real_rendering import isolated_assets


@pytest.fixture
def built(isolated_assets, request):
    store = WorkStore(isolated_assets / "review.db")
    day, service = "2026-10-21", "wednesday"
    reference = getattr(request, "param", "요 3:16~17")
    data = {"fields": {"성경 본문": {"state": "VALUE", "value": reference},
                       "설교 제목": {"state": "VALUE", "value": "가상 시험 제목"}}}
    revision = store.save(day, service, 0, data)["revision"]
    result = generate(store, dict(date=day, service=service, revision=revision,
                                  groups=[["시험", ["성경 본문", "설교 제목"]]], output="ppt"))
    assert set(result["unresolved"]) <= {"성경 본문:bible_review"}
    identifier = result["file_id"]
    path = Path(store.path).with_suffix(".generated") / (identifier + ".pptx")
    data["outputs"] = {"ppt": {"fileId": identifier, "changed": False, "complete": False}}
    revision = store.save(day, service, revision, data)["revision"]
    payload = dict(date=day, service=service, revision=revision, file_id=identifier, reviewed=True,
                   acknowledged_unresolved=result["unresolved"], confirmed_manual_reviews=result["unresolved"])
    server = make_server(store, 0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield store, path, f"http://127.0.0.1:{server.server_port}", payload
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=4)


def approve(url, payload):
    request = Request(url + "/api/complete", data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=5) as response:
        return json.load(response)["data"]["outputs"]["ppt"]


def alter(path):
    raw = path.read_bytes()
    path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    assert path.stat().st_size == len(raw)


def test_same_size_change_blocks_review_without_saving_approval(built):
    store, path, url, payload = built
    alter(path)
    with pytest.raises(HTTPError) as error:
        approve(url, payload)
    assert error.value.code == 409
    assert "다시 제작" in json.load(error.value)["error"]
    saved = store.get(payload["date"], payload["service"])
    assert saved["revision"] == payload["revision"]
    assert not saved["data"]["outputs"]["ppt"]["complete"]


@pytest.mark.parametrize("method,route", [
    ("GET", "generated"), ("HEAD", "generated"), ("GET", "ppt-preview"),
])
def test_damaged_file_is_never_served_or_previewed(built, method, route):
    _, path, url, payload = built
    approve(url, payload)
    alter(path)
    request = Request(f"{url}/api/{route}?id={path.stem}", method=method)
    with pytest.raises(HTTPError) as error:
        urlopen(request, timeout=10)
    assert error.value.code == 409


def test_same_size_change_blocks_archive_before_network(built, monkeypatch):
    store, path, url, payload = built
    original = hashlib.sha256(path.read_bytes()).hexdigest()
    approved = approve(url, payload)
    cloud = OneDrive(store)
    monkeypatch.setattr(cloud, "archive_destination", lambda *a: pytest.fail("remote access"))
    alter(path)
    with pytest.raises(CloudError, match="다시 제작"):
        cloud.archive(payload["date"], payload["service"], "ppt")
    assert approved["reviewedSha256"] == original


def test_server_fingerprint_survives_report_edit_and_missing_report(built):
    _, path, url, payload = built
    metadata = path.with_suffix(".json")
    report = json.loads(metadata.read_text(encoding="utf-8"))
    alter(path)
    report["artifact_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    metadata.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(HTTPError) as error:
        approve(url, payload)
    assert error.value.code == 409
    metadata.unlink()
    with pytest.raises(HTTPError) as error:
        urlopen(f"{url}/api/generated?id={path.stem}", timeout=5)
    assert error.value.code == 409


def test_approved_download_keeps_all_bytes_after_hashing(built):
    _, path, url, payload = built
    approved = approve(url, payload)
    with urlopen(f"{url}/api/generated?id={path.stem}", timeout=5) as response:
        data = response.read()
    assert data == path.read_bytes()
    assert hashlib.sha256(data).hexdigest() == approved["reviewedSha256"]


@pytest.mark.parametrize("change", ["settings", "work"])
def test_bulletin_changed_during_render_leaves_no_stale_result(tmp_path, monkeypatch, change):
    from media_automation.web.original import bulletin_generation as bulletin

    store = WorkStore(tmp_path / "trial.db")
    day = "2026-10-25"
    revision = store.save(day, "sunday", 0, {"fields": {}})["revision"]

    def concurrent_edit(document, path, **kwargs):
        path.write_bytes(b"temporary synthetic PDF")
        if change == "work":
            store.save(day, "sunday", revision, {"fields": {"특송": {"state": "NONE"}}})
        else:
            with store.connect() as db:
                db.execute("INSERT INTO bulletin_settings VALUES (1,1,'{}')")

    monkeypatch.setattr(bulletin, "render_original_bulletin", concurrent_edit)
    with pytest.raises(ValueError, match="다시 제작"):
        bulletin.generate_bulletin(store, dict(date=day, service="sunday", revision=revision))
    assert not list((tmp_path / "trial.generated").iterdir())
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM generated_artifacts").fetchone() == (0,)
