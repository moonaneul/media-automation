"""Sunday output checks. Keep file evidence separate from manual review."""
from datetime import date
import json
from pathlib import Path
import re
import unicodedata

from pptx import Presentation
import pymupdf

from media_automation.bible.provider import BibleVerse
from media_automation.input_text import clean_leading_marks
from media_automation.people import format_people
from ..artifact_integrity import ArtifactChanged, expected_digest, file_digest

HYMNS = ('별도 찬송', '봉헌 찬송', '결단 찬송')
SONGS = ('시작 찬양 1', '시작 찬양 2', '시작 찬양 3', *HYMNS, '특송')
PRAYERS = ('2부 기도 담당자', '2부 봉헌기도 담당자')
SHARED = ('성경 본문', '설교 제목', *PRAYERS, *SONGS, '교회 소식', '오후예배')


def compact(text):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', text or ''))


def value(fields, label):
    field = fields.get(label, {})
    return field.get('value', '').strip() if field.get('state') == 'VALUE' else ''


def common_fields(fields):
    """Resolve shared inputs without overwriting an explicit absence."""
    result = fields.copy()
    for source, target in [('성경 본문', '목장 본문'), ('설교 제목', '목장 제목')]:
        main, study = fields.get(source, {}), fields.get(target, {})
        if main.get('state') not in ('VALUE', 'NONE'):
            continue
        if study.get('state', 'UNSET') == 'UNSET':
            result[target] = main.copy()
        elif (main['state'] != study['state'] or
              compact(value(fields, source)) != compact(value(fields, target))):
            raise ValueError('예배와 목장의 '+source+' 값이 다릅니다. 공통 입력을 수정해 확인하세요.')
    return result


def inspect_ppt(path, report, scripture):
    """Read back the generated text slides. Do not infer music from images."""
    deck = Presentation(path)
    mapping = {entry['key']: entry for entry in report['mapping']}
    fields = report['fields']
    errors, manual = [], []

    def texts(key):
        entry = mapping.get(key)
        if not entry:
            return []
        return [[compact(s.text) for s in deck.slides[i].shapes
                 if s.has_text_frame and compact(s.text)]
                for i in range(entry['start'] - 1, entry['end'])]

    def check(key, expected):
        actual = texts(key)
        if actual != ([[compact(expected)]] if expected else []):
            errors.append(key)

    for label, prefix in zip(PRAYERS, ('기도', '봉헌기도')):
        name = clean_leading_marks(value(fields, label))
        if fields.get(label, {}).get('state') in ('VALUE', 'NONE'):
            check(label, prefix + ':' + format_people(name) if name else '')
    if '광고 순서' in mapping:
        check('광고 순서', '교회 소식')
    else:
        manual.append('교회 소식 화면 미포함')
    ref = clean_leading_marks(value(fields, '성경 본문'))
    title = clean_leading_marks(value(fields, '설교 제목'))
    if '설교 제목' in mapping:
        check('설교 제목', ref + title)
    else:
        manual.append('설교 제목 화면 미포함')
    units = scripture.get('units', [])
    if not units:
        manual.append('성경 본문 원문')
    else:
        expected = []
        for unit in units:
            verse = BibleVerse(unit['start_verse'], unit['text'], unit['end_verse'])
            label = re.sub(r'(?<=\d)-(?=\d)', '~', unit['passage_reference'])
            expected.append([compact(label), compact(unit['text'].replace('세례', '침례')),
                             verse.display_number + '.'])
        if texts('성경 본문') != expected:
            errors.append('성경 본문 또는 절 번호')
        if not scripture.get('source_validated'):
            manual.append('개역개정 원문 대조')
    for label in SONGS:
        if fields.get(label, {}).get('state') == 'NONE':
            if label in mapping:
                errors.append(label)
        elif value(fields, label):
            status = mapping.get(label, {}).get('status')
            manual.append(label + (' 원본 대조' if status == 'original_inserted' else ' 자료 미삽입'))
    return {'errors': errors, 'manual': manual}


def inspect_pdf(path, document, day):
    """Check each printed slot separately, including the 2nd-service table row."""
    errors = []
    try:
        pdf = pymupdf.open(path)
    except pymupdf.FileDataError:
        return {'errors': ['PDF 파일 읽기 실패']}
    with pdf as doc:
        if len(doc) != 2 or any(abs(p.rect.width-841.89)>1 or
                                abs(p.rect.height-595.28)>1 for p in doc):
            return {'errors': ['A4 가로 두 면']}
        outside, inside = doc[0], doc[1]
        def check(page, rect, name, expected):
            if compact(page.get_textbox(pymupdf.Rect(*rect))) != compact(expected):
                errors.append(name)

        d = date.fromisoformat(day)
        check(outside, (700, 24, 824, 44), '날짜', f'{d.year}년 {d.month}월 {d.day}일')
        number = document.cover.bulletin_number
        check(outside, (446, 24, 522, 44), '주보 호수', 'No. '+number if number else '')
        news = ''.join(f'{i}. {line}' for i, line in enumerate(document.news.church_news, 1))
        check(outside, (21, 48, 407, 129), '교회 소식', news)
        w = document.worship
        for rect, label, text in [
            ((174, 132, 245, 148), HYMNS[0], w.separate_hymn),
            ((174, 218, 245, 234), HYMNS[1], w.offering_hymn),
            ((174, 304, 262, 320), HYMNS[2], w.decision_hymn),
            ((155, 270, 262, 286), '성경 본문', w.scripture),
            ((140, 287, 283, 303), '설교 제목', w.sermon_title),
            ((125, 515, 217, 540), '오후예배', w.afternoon_service),
            ((330, 519, 406, 537), '수요예배 말씀 담당자', format_people(w.wednesday_preacher)),
        ]:
            check(inside, rect, label, text)
        # The original table has two separate rows per service and merged
        # cells for duties shared by both services. Test each cell in place.
        for y, label, name in [(60, '주일 인도자', w.leader), (288, '설교자', w.preacher),
                                (322, '폐회 기도 담당자', w.closing_prayer)]:
            actual = compact(inside.get_textbox((330, y-1, 405, y+15)))
            if actual not in (compact(name), compact(format_people(name))):
                errors.append(label)
        for prefix, praise, prayer, offering, rows in [
            ('1부', w.praise_first, w.first_service_prayer, w.first_service_offering_prayer, (82, 150, 237)),
            ('2부', w.praise_second, w.second_service_prayer, w.second_service_offering_prayer, (99, 168, 254)),
        ]:
            for y, label, name in zip(rows, ('찬양 인도자', '기도 담당자', '봉헌기도 담당자'),
                                      (praise, prayer, offering)):
                check(inside, (330, y-2, 405, y+14), prefix+' '+label,
                      prefix+format_people(name) if name else '')
        for week, y, first, second, dishes, prayer in [
            ('이번 주', 405, (w.first_service_prayer, w.first_service_offering_prayer),
             (w.second_service_prayer, w.second_service_offering_prayer),
             w.this_week_dishwashing, w.this_week_wednesday_prayer),
            ('다음 주', 437, (w.next_week_first_service_prayer, w.next_week_first_service_offering_prayer),
             (w.next_week_second_service_prayer, w.next_week_second_service_offering_prayer),
             w.next_week_dishwashing, w.next_week_wednesday_prayer),
        ]:
            for offset, names in enumerate((first, second)):
                top = y + 16 * offset
                for x, label, name in zip((99, 161), ('기도', '봉헌기도'), names):
                    check(inside, (x, top, x+60, top+16), f'{week} {offset+1}부 {label}', name)
            check(inside, (222, y, 314, y+32), week+' 설거지', dishes)
            check(inside, (315, y, 408, y+32), week+' 수요예배 기도', prayer)
        schedule = ''.join((str(a)+':' if a else '') + str(b) for a,b in document.news.monthly_schedule)
        check(outside, (21, 157, 408, 246), '월간 사역 일정', schedule)
        cell = document.cell_group
        heading = f'<{cell.scripture} / {cell.title}>' if cell.scripture and cell.title else ''
        check(inside, (449, 82, 813, 106), '목장 본문과 제목', heading)
        for i, question in enumerate(cell.questions):
            check(inside, (449, 115+i*90, 814, 193+i*90), f'목장 질문 {i+1}',
                  f'{i+1}. {question}' if question else '')
    return {'errors': errors}


def compare(day, ppt, pdf):
    """Compare saved inputs and independent output checks. Never grant approval."""
    errors, pending = [], []
    for report, fmt, label in [(ppt, 'pptx', 'PPT'), (pdf, 'pdf', '주보')]:
        if (report.get('service'), report.get('date'), report.get('format')) != ('sunday', day, fmt):
            raise ValueError('같은 날짜의 주일 PPT와 주보를 선택하세요.')
        audit = report.get('sunday_check')
        if audit is None:
            pending.append(label + ' 재제작 필요')
        else:
            errors.extend(label+' '+key for key in audit['errors'])
            pending.extend(audit.get('manual', []))
    for key in SHARED:
        a = ppt['fields'].get(key, {})
        b = pdf['fields'].get(key, {})
        if (a.get('state','UNSET') != b.get('state','UNSET') or
                compact(value(ppt['fields'], key)) != compact(value(pdf['fields'], key))):
            errors.append(key+' 입력값')
        elif a.get('state','UNSET') == 'UNSET':
            pending.append(key+' 미제공')
    return {'status': 'mismatch' if errors else 'pending' if pending else 'matched',
            'errors': errors, 'pending': pending}


def local_check(store, query):
    directory = Path(store.path).with_suffix('.generated')
    reports = []
    for key, ext in [('ppt', '.pptx'), ('pdf', '.pdf')]:
        identifier = query[key][0]
        if not re.fullmatch('[a-f0-9]{32}', identifier):
            raise ValueError('잘못된 파일 번호입니다.')
        path = directory / (identifier + ext)
        report = json.loads(path.with_suffix('.json').read_text(encoding='utf-8'))
        digest = expected_digest(store, path, report)
        if not digest:
            raise ArtifactChanged()
        file_digest(path, digest)
        reports.append(report)
    return compare(query['date'][0], *reports)
