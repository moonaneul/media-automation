"""A configured church pastor does not assign a weekly role."""
import json

import pytest

from media_automation.web.original import bulletin_generation as bulletin
from media_automation.web.original.work_store import WorkStore


@pytest.mark.parametrize("label,attribute", [
    ("주일 인도자", "leader"), ("설교자", "preacher"),
    ("수요예배 말씀 담당자", "wednesday_preacher"),
])
@pytest.mark.parametrize("field,expected,pending", [
    (None, None, True),
    ({"state": "UNSET", "value": ""}, None, True),
    ({"state": "NONE", "value": ""}, None, False),
    ({"state": "VALUE", "value": "초청 목사"}, "초청 목사", False),
])
def test_weekly_roles_only_use_explicit_values(tmp_path, monkeypatch, label, attribute,
                                              field, expected, pending):
    store = WorkStore(tmp_path / "review.db")
    fields = {label: field} if field else {}
    store.save("2026-10-18", "sunday", 0, {"fields": fields})

    def render(doc, path, **kwargs):
        assert kwargs["cover_static"].senior_pastor
        assert getattr(doc.worship, attribute) == expected
        path.write_bytes(b"%PDF-1.4\n%%EOF\n")

    monkeypatch.setattr(bulletin, "render_original_bulletin", render)
    result = bulletin.generate_bulletin(
        store, {"date": "2026-10-18", "service": "sunday", "revision": 1}
    )
    assert (label in result["unresolved"]) == pending
    report = json.loads(
        (tmp_path / "review.generated" / (result["file_id"] + ".json")).read_text()
    )
    assert report["derived_defaults"] == {}
    assert report["effective_fields"] == fields
    assert store.get("2026-10-18", "sunday")["data"]["fields"] == fields
