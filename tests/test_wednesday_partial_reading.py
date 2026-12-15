"""Keep a shorter public reading separate from the full Wednesday sermon text."""
import json
import subprocess
from pathlib import Path

import pytest
from pptx import Presentation

from media_automation.web.original.production_order import build_order, wednesday_references
from test_generated_file_integrity import approve, built
from test_isolated_real_rendering import isolated_assets


PARSER = Path("src/media_automation/web/original/ui/notice-parser.js").resolve()


def parse_notice(raw):
    script = """
    const p = require(process.argv[1]), raw = process.argv[2];
    const specific = p.parseWednesday(raw);
    const common = p.parseCommon(raw, ['성경 본문','설교 제목'], {}, 'wednesday');
    console.log(JSON.stringify({...specific.fields, ...common.fields}));
    """
    return json.loads(subprocess.check_output(["node", "-e", script, str(PARSER), raw],
                                              text=True, encoding="utf-8"))


@pytest.mark.parametrize("label", ["설교", "말씀 봉독", "성경 봉독", "설교 본문"])
def test_import_reading_preserves_sermon_title_and_none(label):
    fields = parse_notice(f"찬송：\n{label}: 요 3:1~21(봉독은 2~4절) / 시험 제목 / 부제")
    assert fields["추가 찬양"] == {"state": "NONE", "value": ""}
    assert fields["설교 제목"]["value"] == "시험 제목 / 부제"
    order = build_order([["말씀", ["성경 본문", "설교 제목"]]], fields, "wednesday")
    reading, boundary, title = order
    assert reading["content"] == "요 3:2~4"
    assert boundary["kind"] == "blank"
    assert title["subtitle"] == "요 3:1~21"
    assert fields["성경 본문"]["value"] == "요 3:1~21(봉독은 2~4절)"


def test_regular_sermon_title_is_not_a_passage_and_missing_hymn_stays_unset():
    fields = parse_notice("설교: 시험 제목")
    assert fields == {"설교 제목": {"state": "VALUE", "value": "시험 제목"}}
    assert wednesday_references("요 3:16") == ("요 3:16", "요 3:16")
    assert wednesday_references("요 3:1~21 (봉독 16절)") == ("요 3:1~21", "요 3:16")


@pytest.mark.parametrize("bad", ["1~3절", "12~17절", "8~6절", "절 미정", "3~5절, 9절"])
def test_ambiguous_or_outside_reading_is_not_silently_expanded(bad):
    with pytest.raises(ValueError, match="봉독 범위"):
        wednesday_references(f"요 3:2~16 (봉독은 {bad})")


@pytest.mark.parametrize("built", ["요 3:16~17 (봉독은 16절)"], indirect=True)
def test_only_displayed_verse_can_receive_review_credit(built):
    store, path, url, payload = built
    report = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    rows = {row["key"]: row for row in report["mapping"]}
    section = rows["성경 본문"]
    assert section["start"] == section["end"]
    slides = Presentation(path).slides
    title = slides[rows["설교 제목"]["start"] - 1]
    assert any("요 3:16~17" in shape.text for shape in title.shapes if shape.has_text_frame)
    assert approve(url, payload)["complete"]
    receipts = store.bible_review_receipts(["요3:16", "요3:17"])
    assert set(receipts) == {"요3:16"}
