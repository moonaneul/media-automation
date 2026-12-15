"""Compare typed titles with the actual saved work and production file resolver.

Only temporary SQLite stores and text-only dummy bytes are used.
"""
import json
from pathlib import Path
import subprocess

import pytest

from media_automation.web.original.generation import _asset
from media_automation.web.original.work_store import WorkStore

UI = Path('src/media_automation/web/original/ui').resolve()
SLOT = '시작 찬양 1'


def catalog_entry(store, title, edition=None, number=None, ready=True, **extra):
    song = store.register_song(dict(title=title, edition=edition, number=number, **extra))
    if ready:
        item = store.attach_song_asset(song['id'], 'sample.pptx', song['id'].encode())
        store.review_asset(song['id'], item['digest'],
                           dict(technical=True, church=True, permission='allowed'))
    return song['id']


def resolve(store, text, **choices):
    body = dict(date='2026-12-09', service='wednesday')
    fields = {SLOT: dict(state='VALUE', value=text)}
    store.save(body['date'], body['service'], 0, dict(fields=fields, **choices))
    reopened = WorkStore(store.path)
    block = dict(key=SLOT, content=reopened.get(body['date'], body['service'])['data']['fields'][SLOT]['value'])
    selected = _asset(reopened, body, block)
    return selected[0].read_text() if selected else None


@pytest.mark.parametrize('text,edition,expected', [
    ('새찬송가 380장', None, 'new'),
    ('구찬송가 380장', None, 'old'),
    ('구찬송가 380장', 'new', 'old'),
    ('찬송가 380장', 'old', 'old'),
    ('３８０장', 'new', 'new'),
    ('380장', None, None),
    ('380장', 'old', 'old'),
    ('38장', 'new', None),
    ('주-은혜임을', None, 'song'),
    ('주 은혜임을', None, 'song'),
    ('ＡＢＣ', None, 'song'),
    ('abc', None, 'song'),
    ('주 은혜임을', None, 'song'),
    ('ㅈㅇㅎ', None, None),
    ('주 은', None, None),
    ('주 은해임을', None, None),
])
def test_catalog_and_production_agree_after_save(tmp_path, text, edition, expected):
    store = WorkStore(tmp_path/'qa.db')
    ids = {'new':catalog_entry(store, '새 곡', 'new', 380),
           'old':catalog_entry(store, '옛 곡', 'old', 380),
           'song':catalog_entry(store, '주 은혜임을', aliases=['ABC'])}
    js = """
    const [query,songs,edition]=JSON.parse(require('fs').readFileSync(0,'utf8'));
    const match=require(process.argv[1]).search(query,songs,edition);
    console.log(JSON.stringify(match.status==='exact'?match.candidates[0].id:null));
    """
    shown = json.loads(subprocess.check_output(
        ['node','-e',js,str(UI/'song-search.js')],
        input=json.dumps([text,store.songs(),edition]), text=True))
    assert shown == ids.get(expected)
    actual = resolve(store,text,songEditions={SLOT:edition} if edition else {})
    assert actual == shown, f'{text} displayed {expected}, resolved {actual}'


@pytest.mark.parametrize('second', ['같은 제목','같은-제목'])
def test_duplicate_titles_need_a_choice_even_if_only_one_has_assets(tmp_path, second):
    store = WorkStore(tmp_path/'qa.db')
    catalog_entry(store,'같은 제목')
    catalog_entry(store,second,ready=False)
    assert resolve(store,'같은 제목') is None


@pytest.mark.parametrize('text', ['다른 곡','ㅇㅎ','은해','은'])
def test_stale_selected_id_cannot_override_different_title(tmp_path, text):
    store = WorkStore(tmp_path/'qa.db')
    old = catalog_entry(store,'은혜')
    assert resolve(store,text,songChoices={SLOT:old}) is None


def test_initials_registered_as_alias_still_require_selection(tmp_path):
    store = WorkStore(tmp_path/'qa.db')
    catalog_entry(store,'은혜',aliases=['ㅇㅎ'])
    assert resolve(store,'ㅇㅎ') is None


def test_duplicate_title_explicit_selection_survives_reload(tmp_path):
    store = WorkStore(tmp_path/'qa.db')
    catalog_entry(store,'같은 제목')
    chosen = catalog_entry(store,'같은 제목')
    assert resolve(store,'같은 제목',songChoices={SLOT:chosen}) == chosen


def test_old_attachment_waits_for_confirmation_and_is_never_deleted(tmp_path):
    store = WorkStore(tmp_path/'qa.db')
    day, service = '2026-12-09','wednesday'
    item = store.attach(day, service, SLOT, 'original.pptx', b'qa-only')
    assert resolve(store,'새 제목',pendingAttachments={SLOT:item['digest']}) is None
    assert store.attachments(day, service)[0]['digest'] == item['digest']
    saved = store.get(day,service)
    saved['data']['pendingAttachments'].pop(SLOT)
    store.save(day,service,saved['revision'],saved['data'])
    result = _asset(store, dict(date=day,service=service), dict(key=SLOT,content='새 제목'))
    assert result[2]['digest'] == item['digest']


def test_end_to_end_selected_hymn_inserts_only_requested_edition(tmp_path,monkeypatch):
    from pptx import Presentation
    from media_automation.ppt.base import create_4x3_presentation, add_centered_text_slide
    from media_automation.web.original.generation import generate

    monkeypatch.setenv('MEDIA_WORSHIP_TEMPLATES',str(tmp_path/'templates'))
    store = WorkStore(tmp_path/'qa.db')
    for edition in ('new','old'):
        song = store.register_song(dict(title='예시 제목',edition=edition,number=380))
        deck = create_4x3_presentation()
        add_centered_text_slide(deck, 'TEST-' + edition)
        file = tmp_path/(edition+'.pptx')
        deck.save(file)
        item = store.attach_song_asset(song['id'],file.name,file.read_bytes())
        store.review_asset(song['id'],item['digest'],dict(technical=True,church=True,permission='allowed'))
    day, service = '2026-12-09','wednesday'
    fields = {name: dict(state='VALUE',value=text) for name,text in [
        (SLOT,'구찬송가 380장'),('성경 본문','단 1:8'),('설교 제목','입력 시험')]}
    store.save(day,service,0,dict(fields=fields,songEditions={SLOT:'new'}))
    result = generate(store,dict(date=day,service=service,revision=1,
                                 groups=[['찬양',[SLOT]],['말씀',['성경 본문','설교 제목']]]))
    out = Path(store.path).with_suffix('.generated')
    deck = Presentation(out/(result['file_id']+'.pptx'))
    texts = [shape.text for slide in deck.slides for shape in slide.shapes if shape.has_text_frame]
    assert 'TEST-old' in texts and 'TEST-new' not in texts


@pytest.mark.parametrize("pending", [None, "*", "old-cache"])
def test_renamed_slot_holds_actual_original_until_confirmation(tmp_path, monkeypatch, pending):
    """A slow, failed or stale attachment GET must not put the old song in a new deck."""
    from io import BytesIO
    from pptx import Presentation
    from media_automation.ppt.base import create_4x3_presentation, add_centered_text_slide
    from media_automation.web.original.generation import generate

    monkeypatch.setenv("MEDIA_WORSHIP_TEMPLATES", str(tmp_path / "templates"))
    store = WorkStore(tmp_path / "work.db")
    day, service = "2026-12-09", "wednesday"
    fields = {name: dict(state="VALUE", value=value) for name, value in [
        (SLOT, "기존 곡"), ("성경 본문", "단 1:8"), ("설교 제목", "첨부 검증")]}
    store.save(day, service, 0, dict(fields=fields))
    deck, stream = create_4x3_presentation(), BytesIO()
    add_centered_text_slide(deck, "PREVIOUS-FILE-MARKER")
    deck.save(stream)
    original = store.attach(day, service, SLOT, "previous.pptx", stream.getvalue())
    fields[SLOT]["value"] = "바뀐 곡"
    data = dict(fields=fields)
    if pending:
        data["pendingAttachments"] = {SLOT: pending}
    saved = store.save(day, service, 1, data)
    assert saved["data"]["pendingAttachments"] == {SLOT: original["digest"]}
    body = dict(date=day, service=service, revision=2,
                groups=[["찬양", [SLOT]], ["말씀", ["성경 본문", "설교 제목"]]])
    result = generate(store, body)
    output = Path(store.path).with_suffix(".generated") / result["file_id"]
    report = json.loads(output.with_suffix(".json").read_text())
    assert report["connections"][SLOT]["status"] == "title_changed"
    slide = next(part for part in report["mapping"] if part["key"] == SLOT)
    assert slide["status"] == "missing_song_asset"
    pages = Presentation(output.with_suffix(".pptx")).slides
    assert not pages[slide["start"] - 1].shapes
    assert not any("PREVIOUS-FILE-MARKER" in getattr(shape, "text", "")
                   for page in pages for shape in page.shapes)
    assert store.original(original["digest"])[0].read_bytes() == stream.getvalue()
    saved["data"]["attachmentConfirmations"] = {SLOT: dict(digest=original["digest"], value="바뀐 곡")}
    confirmed = store.save(day, service, 2, saved["data"])
    assert not confirmed["data"]["pendingAttachments"]
    assert "attachmentConfirmations" not in confirmed["data"]
    assert _asset(store, body, dict(key=SLOT, content="바뀐 곡"))[2]["digest"] == original["digest"]


def test_same_title_different_choice_requires_check_and_new_upload_is_usable(tmp_path):
    store = WorkStore(tmp_path / "work.db")
    day, service = "2026-12-13", "sunday"
    data = dict(fields={SLOT: dict(state="VALUE", value="동명곡")}, songChoices={SLOT: "A"})
    store.save(day, service, 0, data)
    old = store.attach(day, service, SLOT, "a.pptx", b"first")
    data["songChoices"][SLOT] = "B"
    assert store.save(day, service, 1, data)["data"]["pendingAttachments"][SLOT] == old["digest"]
    new = store.attach(day, service, SLOT, "b.pptx", b"second")
    data["fields"][SLOT]["value"] = "새 곡"
    data["attachmentConfirmations"] = {SLOT: dict(digest=new["digest"], value="새 곡")}
    updated = store.save(day, service, 2, data)["data"]
    assert not updated.get("pendingAttachments")
    assert _asset(store, dict(date=day, service=service), dict(key=SLOT, content="새 곡"))[2]["digest"] == new["digest"]
