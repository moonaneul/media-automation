"""Check the actual Sunday outputs and cross-date/older-file handling."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pymupdf
import pytest
from pptx import Presentation

from media_automation.cloud import http
from media_automation.web.artifact_integrity import ArtifactChanged
from media_automation.web.original import sunday_check as check
from media_automation.web.original.production_order import build_order
from media_automation.web.original.bulletin_generation import generate_bulletin
from media_automation.web.original.generation import generate
from media_automation.web.original.work_store import WorkStore

DAY = "2026-10-25"


def field(value):
    return {"state": "VALUE", "value": value}


def reports():
    fields = {key: {"state": "NONE", "value": ""} for key in check.SHARED}
    fields.update({"성경 본문": field("요 3:16"), "설교 제목": field("검증 예시")})
    return [{"date": DAY, "service": "sunday", "format": fmt,
             "fields": deepcopy(fields), "sunday_check": {"errors": []}} for fmt in ("pptx", "pdf")]


@pytest.mark.parametrize("label", check.SHARED)
def test_mismatch_names_the_changed_input(label):
    ppt, pdf = reports()
    assert check.compare(DAY, ppt, pdf)["status"] == "matched"
    ppt["fields"][label] = field("변경됨")
    result = check.compare(DAY, ppt, pdf)
    assert result["status"] == "mismatch"
    assert result["errors"] == [label + " 입력값"]


def test_absence_is_distinct_from_unset_and_old_reports_are_not_a_pass():
    ppt, pdf = reports()
    del pdf["fields"]["특송"]
    assert check.compare(DAY, ppt, pdf)["status"] == "mismatch"
    del ppt["fields"]["특송"]
    del pdf["sunday_check"]
    result = check.compare(DAY, ppt, pdf)
    assert result["status"] == "pending"
    assert "특송 미제공" in result["pending"] and "주보 재제작 필요" in result["pending"]
    pdf["date"] = "2026-10-18"
    with pytest.raises(ValueError):
        check.compare(DAY, ppt, pdf)


@pytest.mark.parametrize("build", [generate, generate_bulletin])
def test_preflight_preserves_explicit_absence(tmp_path, build):
    store = WorkStore(tmp_path / "test.db")
    fields = {"성경 본문": field("요 3:16"), "설교 제목": field("제목"),
              "목장 제목": {"state": "NONE", "value": ""}}
    store.save(DAY, "sunday", 0, {"fields": fields})
    with pytest.raises(ValueError, match="목장"):
        build(store, {"date": DAY, "service": "sunday", "revision": 1, "groups": []})
    assert store.get(DAY, "sunday")["data"]["fields"] == fields


def test_wednesday_sermon_role_only_goes_to_bulletin():
    key = "수요예배 말씀 담당자"
    assert build_order([["기타", [key]]], {key: field("예시")}, "sunday") == []


def test_sunday_pair_real_files_and_changed_bytes(tmp_path, monkeypatch):
    assets = Path("assets/private/bulletin")
    if not (assets / "original-design.pdf").exists():
        pytest.skip("Private bulletin template is not installed")
    monkeypatch.setenv("MEDIA_BULLETIN_ASSETS", str(assets.resolve()))
    monkeypatch.setenv("MEDIA_WORSHIP_TEMPLATES", str(tmp_path))
    monkeypatch.setenv("MEDIA_BIBLE_SOURCES", str(tmp_path))
    monkeypatch.setenv("MEDIA_BIBLE_FILE", str(tmp_path / "test.json"))
    (tmp_path / "test.json").write_text(json.dumps({"요 3:16": "검증용 가상 본문"}))
    store = WorkStore(tmp_path / "pair.db")
    fields = reports()[0]["fields"]
    fields.update({"확정 주보 호수": field("99-01"), "이번 주 1부 기도": field("첫기도"),
                   "2부 기도 담당자": field("둘기도"), "2부 봉헌기도 담당자": field("둘봉헌"),
                   "오후예배": field("합성 예시"), "교회 소식": field("1. 첫 안내\n2. 둘째 안내"),
                   "수요예배 말씀 담당자": field("수요담당")})
    store.save(DAY, "sunday", 0, {"fields": fields})
    body = dict(date=DAY, service="sunday", revision=1, groups=[
        ["기도", list(check.PRAYERS)], ["말씀", ["설교 제목", "성경 본문"]]])
    generated = {}
    def capture(path, document, day):
        generated["document"] = document
        return check.inspect_pdf(path, document, day)
    monkeypatch.setattr("media_automation.web.original.bulletin_generation.inspect_pdf", capture)
    ppt, pdf = [fn(store, body)["file_id"] for fn in (generate, generate_bulletin)]
    query = {"date": [DAY], "ppt": [ppt], "pdf": [pdf]}
    result = check.local_check(store, query)
    assert result["errors"] == []
    assert "개역개정 원문 대조" in result["pending"]
    folder = tmp_path / "pair.generated"
    with pymupdf.open(folder / (pdf + ".pdf")) as doc:
        page = doc[1]
        assert "수요담당" in page.get_textbox((330, 519, 406, 537))
        assert not page.get_textbox((331, 60, 404, 74)).strip()
        assert not page.get_textbox((331, 288, 404, 302)).strip()
        page.insert_text((335, 70), "STALE", fontsize=9)
        page.insert_text((465, 130), "STALE", fontsize=9)
        page.insert_text((340, 453), "STALE", fontsize=9)
        doc.save(tmp_path / "stale.pdf")
    detected = check.inspect_pdf(tmp_path / "stale.pdf", generated["document"], DAY)
    assert set(detected["errors"]) == {"주일 인도자", "목장 질문 1", "다음 주 수요예배 기도"}
    path = folder / (ppt + ".pptx")
    deck = Presentation(path)
    for slide in deck.slides:
        for shape in slide.shapes:
            if shape.has_text_frame and "둘기도" in shape.text:
                shape.text = "기도 : 첫기도"
    deck.save(path)
    metadata = json.loads(path.with_suffix(".json").read_text())
    assert "2부 기도 담당자" in check.inspect_ppt(path, metadata, {})["errors"]
    with pytest.raises(ArtifactChanged):
        check.local_check(store, query)


def test_hosted_crosscheck_only_fetches_verified_reports(monkeypatch):
    ppt, pdf = reports()
    for report in (ppt, pdf):
        report["artifact_sha256"] = "c" * 64
    def job(identifier):
        return {"result": {"artifact": {"digest": "c" * 64},
                           "report": ppt if identifier == "a" else pdf}}
    hosted = http.Hosted(None, None, None, None, None)
    monkeypatch.setattr(hosted, "client", lambda token: SimpleNamespace(artifact_job=job))
    monkeypatch.setattr(http, "download_verified", lambda cloud, record, path: path.write_text(json.dumps(record)))
    handler = SimpleNamespace(command="GET", reply=lambda code, body: (code, body))
    parsed = urlsplit("/api/sunday-crosscheck?date=" + DAY + "&ppt=a&pdf=b")
    assert hosted.handle(handler, parsed, None, None)[1]["status"] == "matched"
    pdf["artifact_sha256"] = "b" * 64
    assert hosted.handle(handler, parsed, None, None)[0] == 400


def test_http_endpoint_checks_date_and_file_identity(tmp_path):
    import threading
    from urllib.error import HTTPError
    from urllib.request import urlopen
    from media_automation.web.artifact_integrity import record_artifact
    from media_automation.web.original.server import make_server

    store = WorkStore(tmp_path / "http.db")
    folder = tmp_path / "http.generated"
    folder.mkdir(exist_ok=True)
    with store.connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS bulletin_settings (id INTEGER PRIMARY KEY, revision INTEGER, payload TEXT)")
    ppt, pdf = reports()
    pdf["settings_revision"] = 0
    pdf["fields"]["설교 제목"] = field("다른 제목")
    for key, report in [('a', ppt), ('b', pdf)]:
        path = folder / (key*32 + '.' + report["format"])
        path.write_bytes(b"synthetic endpoint fixture")
        record_artifact(store, path, report, revision=0)
    server = make_server(store, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/api/sunday-crosscheck?date={DAY}&ppt={'a'*32}&pdf={'b'*32}"
    try:
        with urlopen(url, timeout=5) as response:
            assert json.load(response)["errors"] == ["설교 제목 입력값"]
        for invalid in (url.replace(DAY, "2026-10-18"), url.replace("a"*32, "../other")):
            with pytest.raises(HTTPError) as exc:
                urlopen(invalid, timeout=5)
            assert exc.value.code == 400
        path.write_bytes(b"changed")
        with pytest.raises(HTTPError) as exc:
            urlopen(url, timeout=5)
        assert exc.value.code == 409
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
