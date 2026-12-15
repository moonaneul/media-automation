"""PPTX preview renderer: Microsoft PowerPoint on Mac, LibreOffice otherwise.

Converts a temporary copy, validates PDF page count, never touches source.
This is visual preview only; audio, animation and permissions are not verified.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import re
import subprocess
import sys
import tempfile
import unicodedata
from xml.sax.saxutils import escape

from pptx import Presentation
from pypdf import PdfReader

_HEADLESS_OFFICE = (Path.home() / '.cache/codex-runtimes/codex-primary-runtime'
                    / 'dependencies/bin/override/soffice')


_SCRIPT = '''
on run argv
    set pptFile to POSIX file (item 1 of argv)
    set pdfFile to POSIX file (item 2 of argv)
    tell application "Microsoft PowerPoint"
        activate
        open pptFile
        set openedDeck to active presentation
        try
            save openedDeck in pdfFile as save as PDF
        on error errorMessage
            close openedDeck saving no
            error errorMessage
        end try
        close openedDeck saving no
    end tell
end run
'''


class PreviewConversionError(ValueError):
    """The file is present but an Office preview could not be rendered."""


def _powerpoint_available() -> bool:
    if sys.platform != "darwin" or not shutil.which("osascript"):
        return False
    candidates = (
        Path("/Applications/Microsoft PowerPoint.app"),
        Path.home() / "Applications/Microsoft PowerPoint.app",
    )
    return any(path.is_dir() for path in candidates)


def _libreoffice_binary() -> str | None:
    # The desktop Mac build can require WindowServer even with --headless.
    if sys.platform == "darwin" and _HEADLESS_OFFICE.is_file() and os.access(_HEADLESS_OFFICE, os.X_OK):
        return str(_HEADLESS_OFFICE)
    candidate = shutil.which("soffice") or shutil.which("libreoffice")
    if candidate:
        return candidate
    if sys.platform == "darwin":
        app = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
        if app.is_file():
            return str(app)
    return None


def _office_environment(binary: str, scratch: Path):
    if Path(binary) != _HEADLESS_OFFICE:
        return None
    # This build uses fontconfig rather than CoreText. Keep both its font
    # links and cache private to this conversion. Never modify system fonts.
    fonts = scratch / 'fonts'
    fonts.mkdir()
    sources = [Path('/System/Library/Fonts/AppleSDGothicNeo.ttc'),
               Path('/System/Library/Fonts/Supplemental/AppleGothic.ttf')]
    for folder in (Path.home() / 'Library/Fonts', Path('/Library/Fonts')):
        if folder.is_dir():
            sources.extend(p for p in folder.iterdir()
                           if unicodedata.normalize('NFC', p.name).lower().startswith(
                               ('경기천년', 'gyeonggi', 'nanumgothic', 'malgun', 'arial unicode')))
    for i, source in enumerate(sources):
        if source.is_file() and source.suffix.lower() in ('.ttc', '.ttf', '.otf'):
            (fonts / f'font{i}{source.suffix}').symlink_to(source)
    config = scratch / 'fonts.conf'
    config.write_text('<fontconfig><dir>' + escape(str(fonts)) + '</dir><cachedir>'
                      + escape(str(scratch / 'font-cache')) + '</cachedir></fontconfig>',
                      encoding='utf-8')
    return dict(os.environ, FONTCONFIG_FILE=str(config))


def availability() -> tuple[str | None, str]:
    if _powerpoint_available():
        return "powerpoint", "맥 Microsoft PowerPoint를 이용해 PDF 미리보기를 만듭니다. 자동화 권한이 필요할 수 있습니다."
    if _libreoffice_binary():
        return "libreoffice", "LibreOffice로 PDF 미리보기를 만듭니다. PowerPoint와 차이가 있을 수 있습니다."
    return None, "PPTX 미리보기에 PowerPoint(macOS) 또는 LibreOffice가 필요합니다."


def convert_pptx(source: Path, destination: Path) -> str:
    """Write verified PDF only to destination; returns engine identifier."""
    engine, message = availability()
    if engine is None:
        raise PreviewConversionError(message)
    if source.suffix.lower() != ".pptx":
        raise ValueError("PPTX 미리보기에는 .pptx 파일만 사용할 수 있습니다.")
    presentation = Presentation(str(source))
    slides = len(presentation.slides)
    if slides < 1:
        raise ValueError("슬라이드가 없는 PPTX는 미리보기를 생성할 수 없습니다.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError("이미 미리보기가 있습니다. 기존 결과를 덮어쓰지 않습니다.")

    with tempfile.TemporaryDirectory(prefix="media-preview-") as folder:
        scratch = Path(folder)
        copied = scratch / "presentation.pptx"
        shutil.copy2(source, copied)
        out = scratch / "render"
        out.mkdir()
        generated = out / "presentation.pdf"
        if engine == "powerpoint":
            # A Mac can have PowerPoint installed but lack automation access.
            generated.touch()
            try:
                subprocess.run(
                    ["osascript", "-e", _SCRIPT, str(copied), str(generated)],
                    cwd=scratch, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    timeout=120, check=True,
                )
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                if not _libreoffice_binary():
                    if isinstance(exc, subprocess.TimeoutExpired):
                        raise PreviewConversionError("PowerPoint 미리보기 변환 시간이 초과됐습니다.") from exc
                    raise PreviewConversionError("PowerPoint 미리보기를 만들 수 없습니다. 맥 자동화 권한을 확인하세요.") from exc
                # Keep the two converters' outputs separate. Never accept a partial PDF.
                engine = "libreoffice"
                out = scratch / "fallback"
                out.mkdir()
                generated = out / "presentation.pdf"

        if engine == "libreoffice":
            binary = _libreoffice_binary()
            if not binary:
                raise PreviewConversionError("LibreOffice 실행 파일이 없습니다.")
            try:
                profile = (scratch / "office-profile").as_uri()
                subprocess.run(
                    [binary, f"-env:UserInstallation={profile}", "--headless",
                     "--convert-to", "pdf", "--outdir", str(out), str(copied)],
                    cwd=scratch, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    env=_office_environment(binary, scratch),
                    timeout=120, check=True,
                )
            except subprocess.TimeoutExpired as exc:
                raise PreviewConversionError("LibreOffice 미리보기 변환 시간이 초과됐습니다.") from exc
            except (OSError, subprocess.CalledProcessError) as exc:
                raise PreviewConversionError("LibreOffice 미리보기를 만들 수 없습니다. PPT 파일을 직접 확인하세요.") from exc

        try:
            if not generated.is_file() or generated.stat().st_size < 100:
                raise PreviewConversionError("변환한 PDF 파일이 비어 있습니다.")
            reader = PdfReader(str(generated))
            pages = len(reader.pages)
        except Exception as exc:
            raise PreviewConversionError("PPTX 변환 PDF가 올바르게 생성되지 않았습니다.") from exc
        if pages != slides:
            raise PreviewConversionError(f"미리보기 PDF 페이지 수({pages})와 원본 슬라이드 수({slides})가 다릅니다.")
        if engine == 'libreoffice':
            for slide, page in zip(presentation.slides, reader.pages):
                native_text = '\n'.join(shape.text for shape in slide.shapes if shape.has_text_frame)
                expected = set(re.findall('[가-힣]', unicodedata.normalize('NFC', native_text)))
                rendered = set(re.findall('[가-힣]', unicodedata.normalize('NFC', page.extract_text() or '')))
                # A missing font can also map the entire page to one repeated glyph.
                if expected and (not expected.intersection(rendered) or
                                 (len(expected) >= 4 and len(rendered) == 1)):
                    raise PreviewConversionError('한글 글꼴이 없는 미리보기입니다. 서버 한글 글꼴 설정을 확인하세요.')
        # Destination is a separate new file. No changes to source or temporary copy persist.
        with generated.open("rb") as src, destination.open("xb") as dst:
            shutil.copyfileobj(src, dst)
    return engine
