"""PPTX-to-PDF preview contract tests; no Office application needed."""
from pathlib import Path
import hashlib
import subprocess

import pytest
from pptx import Presentation
from reportlab.pdfgen import canvas

from media_automation.web import pptx_preview, job_previews
from media_automation.web.existing_inspections import ExistingInspections


def _pptx(path: Path, n: int = 2):
    prs = Presentation()
    for _ in range(n):
        prs.slides.add_slide(prs.slide_layouts[6])
    prs.save(path)


def _mock_office(monkeypatch, count: int):
    monkeypatch.setattr(pptx_preview, "availability", lambda: ("powerpoint", "PowerPoint ready"))
    def fake_run(command, **kwargs):
        assert command[0] == "osascript"
        target = Path(command[-1])
        doc = canvas.Canvas(str(target))
        for _ in range(count):
            doc.drawString(20, 20, "rendered")
            doc.showPage()
        doc.save()
        return subprocess.CompletedProcess(command, 0, b"", b"")
    monkeypatch.setattr(pptx_preview.subprocess, "run", fake_run)


def test_powerpoint_preview_writes_matching_pdf(monkeypatch, tmp_path):
    _mock_office(monkeypatch, 2)
    source = tmp_path / "original.pptx"
    _pptx(source)
    original = hashlib.sha256(source.read_bytes()).hexdigest()
    output = tmp_path / "render" / "slides.pdf"
    assert pptx_preview.convert_pptx(source, output) == "powerpoint"
    assert output.is_file()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == original


def test_page_mismatch_rejects_preview(monkeypatch, tmp_path):
    _mock_office(monkeypatch, 1)
    source = tmp_path / "original.pptx"
    _pptx(source, n=2)
    output = tmp_path / "preview.pdf"
    with pytest.raises(ValueError, match="페이지 수"):
        pptx_preview.convert_pptx(source, output)
    assert not output.exists()


def test_existing_file_preview_can_use_powerpoint(monkeypatch, tmp_path):
    _mock_office(monkeypatch, 2)
    src = tmp_path / "source.pptx"
    _pptx(src)
    lib = ExistingInspections(tmp_path / "archive")
    meta = lib.create("sunday", "2026-09-27", "source.pptx", src.read_bytes())
    result = lib.build_preview(meta["inspection_id"])
    assert result["available"]
    assert result["method"] == "powerpoint"
    assert lib.preview_bytes(meta["inspection_id"]).startswith(b"%PDF")
    assert lib._dir(meta["inspection_id"]).joinpath("source.pptx").read_bytes() == src.read_bytes()


def test_generated_job_preview_uses_existing_artifact(monkeypatch, tmp_path):
    _mock_office(monkeypatch, 2)
    src = tmp_path / "slides.pptx"
    _pptx(src)
    folder = tmp_path / "job"
    preview = job_previews.build(folder, "output/sunday/slides.pptx", src)
    assert preview["available"]
    assert job_previews.read(folder, "output/sunday/slides.pptx", src).startswith(b"%PDF")


def test_pdf_previews_need_no_converter(monkeypatch, tmp_path):
    monkeypatch.setattr(pptx_preview, "availability", lambda: (None, "unavailable"))
    p = tmp_path / "bulletin.pdf"
    p.write_bytes(b"%PDF-irrelevant-for-direct-preview")
    assert job_previews.status(tmp_path, "output/test.pdf", p)["available"]
    assert job_previews.read(tmp_path, "output/test.pdf", p) == p.read_bytes()


def test_libreoffice_preview_rejects_missing_korean_font(monkeypatch, tmp_path):
    monkeypatch.setattr(pptx_preview, 'availability', lambda: ('libreoffice', 'ready'))
    monkeypatch.setattr(pptx_preview, '_libreoffice_binary', lambda: 'mock-soffice')
    def fake_run(command, **kwargs):
        out = Path(command[command.index('--outdir')+1])/'presentation.pdf'
        doc = canvas.Canvas(str(out)); doc.drawString(20,20,'1.'); doc.showPage(); doc.save()
        return subprocess.CompletedProcess(command,0,b'',b'')
    monkeypatch.setattr(pptx_preview.subprocess,'run',fake_run)
    source=tmp_path/'source.pptx';prs=Presentation();slide=prs.slides.add_slide(prs.slide_layouts[6]);slide.shapes.add_textbox(0,0,1000000,1000000).text='기도 제목';prs.save(source)
    output=tmp_path/'preview.pdf'
    with pytest.raises(ValueError, match='한글 글꼴'):pptx_preview.convert_pptx(source,output)
    assert not output.exists()


@pytest.mark.parametrize("success", [True, False])
def test_blocked_mac_preview_never_reuses_partial_pdf(tmp_path, monkeypatch, success):
    source = tmp_path / 'slides.pptx'
    output = tmp_path / 'slides.pdf'
    _pptx(source)
    original = source.read_bytes()
    monkeypatch.setattr(pptx_preview, 'availability', lambda: ('powerpoint', 'installed'))
    monkeypatch.setattr(pptx_preview, '_libreoffice_binary', lambda: 'soffice')
    calls = []

    def render(command, **kwargs):
        calls.append(command[0])
        if command[0] == 'osascript':
            Path(command[-1]).write_bytes(b'partial' * 100)
            raise subprocess.CalledProcessError(1, command)
        pdf = Path(command[command.index('--outdir') + 1]) / 'presentation.pdf'
        assert not pdf.exists()
        if not success:
            raise subprocess.CalledProcessError(1, command)
        doc = canvas.Canvas(str(pdf))
        for _ in range(2):
            doc.drawString(12, 15, 'preview')
            doc.showPage()
        doc.save()

    monkeypatch.setattr(pptx_preview.subprocess, 'run', render)
    if success:
        assert pptx_preview.convert_pptx(source, output) == 'libreoffice'
        assert output.read_bytes().startswith(b'%PDF')
    else:
        with pytest.raises(pptx_preview.PreviewConversionError, match='LibreOffice'):
            pptx_preview.convert_pptx(source, output)
        assert not output.exists()
    assert calls == ['osascript', 'soffice']
    assert original == source.read_bytes()


def test_first_preview_of_hash_named_original_uses_copy_and_cache(tmp_path, monkeypatch):
    from media_automation.web.original import ppt_preview
    from media_automation.web.original.work_store import WorkStore
    _mock_office(monkeypatch, 2)
    deck = tmp_path / "original.pptx"
    _pptx(deck)
    store = WorkStore(tmp_path / "work.db")
    file = store.attach("2026-12-09", "wednesday", "시작 찬양 1", deck.name, deck.read_bytes())
    digest = file["digest"]
    path, name = store.original(digest)
    assert not path.suffix
    cache = tmp_path / "cache"
    cache.mkdir()
    rendered = ppt_preview.original_preview(path, name, digest, cache)
    assert rendered.read_bytes().startswith(b"%PDF")
    assert path.read_bytes() == deck.read_bytes()
    monkeypatch.setattr(ppt_preview, "convert_pptx", lambda *args: pytest.fail("unexpected conversion"))
    assert ppt_preview.original_preview(path, name, digest, cache) == rendered
    assert list(cache.iterdir()) == [rendered]


def test_repeated_korean_fallback_glyph_is_not_a_valid_preview(tmp_path, monkeypatch):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    monkeypatch.setattr(pptx_preview, 'availability', lambda: ('libreoffice', 'ready'))
    monkeypatch.setattr(pptx_preview, '_libreoffice_binary', lambda: 'mock-soffice')

    def fake_run(command, **kwargs):
        pdfmetrics.registerFont(UnicodeCIDFont("HYSMyeongJo-Medium"))
        out = Path(command[command.index('--outdir') + 1]) / 'presentation.pdf'
        doc = canvas.Canvas(str(out))
        doc.setFont("HYSMyeongJo-Medium", 15)
        doc.drawString(20, 20, "기기기기")
        doc.showPage()
        doc.save()
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(pptx_preview.subprocess, 'run', fake_run)
    source = tmp_path / 'source.pptx'
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(0, 0, 1000000, 1000000).text = '기도 제목'
    deck.save(source)
    with pytest.raises(pptx_preview.PreviewConversionError, match='한글 글꼴'):
        pptx_preview.convert_pptx(source, tmp_path / 'preview.pdf')
    assert not (tmp_path / 'preview.pdf').exists()
