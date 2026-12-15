"""Shared persistence for the original UI and production adapters."""
import json
import sqlite3
import uuid
import hashlib
from pathlib import Path
from datetime import date, datetime, timezone


class RevisionConflict(Exception):
    def __init__(self, current):
        self.current = current
        super().__init__('다른 기기에서 변경되었습니다. 최신 내용을 확인하세요.')


def _guard_song_attachments(db, day, service, previous, data):
    """Check saved files in the same transaction as the title change.

    A browser may not yet have received /api/attachments. Only a new upload
    or an explicit reuse of this exact file for the new title can override
    the hold in the same save.
    """
    data = dict(data)
    confirmed = data.pop('attachmentConfirmations', {})
    pending = data.get('pendingAttachments', {})
    if not isinstance(pending, dict) or not isinstance(confirmed, dict):
        raise ValueError('찬양 원본 확인 상태를 확인하세요.')
    pending = dict(pending)
    mode = data.get('fridayMode', 'zoom')
    if service == 'friday' and mode != previous.get('fridayMode', 'zoom'):
        previous = previous.get('fridayModeStates', {}).get(mode, {})

    def identity(work, slot):
        field = work.get('fields', {}).get(slot, {})
        if field.get('state') == 'NONE':
            field = work.get('suspendedFields', {}).get(slot, {})
        return (field.get('value', ''), work.get('songChoices', {}).get(slot),
                work.get('songEditions', {}).get(slot))

    rows = db.execute('SELECT slot,digest FROM attachments WHERE day=? AND service=?', (day, service))
    for slot, digest in rows:
        if slot.startswith('배경음악') or not any(word in slot for word in ('찬양', '찬송', '특송')):
            continue
        old, new = identity(previous, slot), identity(data, slot)
        changed = old[0] and old != new
        held = previous.get('pendingAttachments', {}).get(slot) == digest
        if new[0] and confirmed.get(slot) == {'digest': digest, 'value': new[0]}:
            pending.pop(slot, None)
        elif changed or pending.get(slot) == '*' or (held and 'pendingAttachments' not in data):
            pending[slot] = digest
    # A wildcard only represents an outstanding lookup in the editor.
    pending = {slot: value for slot, value in pending.items() if value != '*'}
    if pending or 'pendingAttachments' in data:
        data['pendingAttachments'] = pending
    return data


class WorkStore:
    def __init__(self, path):
        self.path = str(path)
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS works (date TEXT, service TEXT, revision INTEGER NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(date, service))')

            db.execute('CREATE TABLE IF NOT EXISTS generated_artifacts (file_id TEXT PRIMARY KEY, format TEXT NOT NULL, sha256 TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS songs (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS asset_reviews (song_id TEXT, digest TEXT, payload TEXT NOT NULL, PRIMARY KEY(song_id,digest))')
            db.execute('CREATE TABLE IF NOT EXISTS song_assets (song_id TEXT, digest TEXT, filename TEXT, PRIMARY KEY(song_id,digest))')
            db.execute('CREATE TABLE IF NOT EXISTS attachments (day TEXT, service TEXT, slot TEXT, filename TEXT, digest TEXT, PRIMARY KEY(day,service,slot))')
            db.execute('CREATE TABLE IF NOT EXISTS bible_review_receipts (reference TEXT PRIMARY KEY, digest TEXT NOT NULL, approved_at TEXT NOT NULL, evidence_date TEXT NOT NULL, evidence_service TEXT NOT NULL, evidence_file_id TEXT NOT NULL)')

    def bible_review_receipts(self, references):
        """Content-bound prior human approvals; never a claimed external source."""
        if not references:
            return {}
        if any(not isinstance(ref,str) or len(ref)>120 for ref in references):
            raise ValueError('성경 구절 참조 형식이 잘못되었습니다.')
        placeholders=','.join('?' for _ in references)
        with self.connect() as db:
            rows=db.execute(
                'SELECT reference,digest FROM bible_review_receipts WHERE reference IN ('+
                placeholders+')',tuple(references)).fetchall()
        return dict(rows)

    def record_bible_review_receipts(self, approvals, *, date, service, file_id):
        """Called only after server accepts explicit human PPT review."""
        self.validate(date,service)
        if not isinstance(file_id,str) or len(file_id)!=32 or any(
                char not in '0123456789abcdef' for char in file_id):
            raise ValueError('확인한 PPT 파일 ID가 잘못되었습니다.')
        if any(not isinstance(reference,str) or len(reference)>120 or
               not isinstance(digest,str) or len(digest)!=64 or any(
                   char not in '0123456789abcdef' for char in digest)
               for reference,digest in approvals.items()):
            raise ValueError('성경 확인 기록이 올바르지 않습니다.')
        stamped=datetime.now(timezone.utc).isoformat(timespec='seconds')
        with self.connect() as db:
            for reference,digest in approvals.items():
                db.execute('INSERT INTO bible_review_receipts (reference,digest,approved_at,evidence_date,evidence_service,evidence_file_id) VALUES (?,?,?,?,?,?) ON CONFLICT(reference) DO UPDATE SET digest=excluded.digest,approved_at=excluded.approved_at,evidence_date=excluded.evidence_date,evidence_service=excluded.evidence_service,evidence_file_id=excluded.evidence_file_id',
                           (reference,digest,stamped,date,service,file_id))

    def attachments(self, day, service):
        self.validate(day, service)
        with self.connect() as db:
            rows=list(db.execute('SELECT slot,filename,digest FROM attachments WHERE day=? AND service=?', (day,service)))
        from .ppt_conversion import conversion_status
        def status(digest, filename):
            source = Path(self.path).with_suffix('.files') / digest
            if not source.is_file():
                return {'conversion_status': 'missing',
                        'conversion_message': '등록 정보만 있고 실제 원본 파일이 없습니다. 검수용 .files 저장소를 확인하세요.'}
            return conversion_status(source, filename)
        return [{'slot':r[0], 'filename':r[1], 'digest':r[2], 'archive_status':'pending_connection',
                 **status(r[2],r[1])} for r in rows]

    def attach(self, day, service, slot, filename, content, song_id=None):
        self.validate(day, service)
        if not slot or len(slot)>200:raise ValueError('예배 항목을 확인하세요.')
        if song_id:
            from .original_roles import song_candidate
            if not song_candidate(filename):
                raise ValueError('찬양 원본이 아닌 자료는 찬양으로 등록하지 않습니다.')
            with self.connect() as db:
                if not db.execute('SELECT 1 FROM songs WHERE id=?',(song_id,)).fetchone():raise ValueError('등록 곡을 확인하세요.')
        digest, existed, target = self._store_file(filename, content)
        with self.connect() as db:
            db.execute('INSERT INTO attachments VALUES (?,?,?,?,?) ON CONFLICT(day,service,slot) DO UPDATE SET filename=excluded.filename,digest=excluded.digest',(day,service,slot,filename,digest))
            if song_id:
                db.execute('INSERT OR IGNORE INTO song_assets VALUES (?,?,?)',(song_id,digest,filename))
        from .ppt_conversion import conversion_status
        return {'slot':slot,'filename':filename,'digest':digest,'duplicate':existed,'archive_status':'pending_connection',**conversion_status(target,filename)}

    def _store_file(self, filename, content):
        if not filename or len(filename)>255 or Path(filename).name != filename or '/' in filename or '\\' in filename:
            raise ValueError('파일명과 항목을 확인하세요.')
        if Path(filename).suffix.lower() not in ('.ppt', '.pptx', '.mp4', '.mp3', '.wav', '.pdf') or not content or len(content)>128*1024*1024:
            raise ValueError('지원 파일과 크기를 확인하세요.')
        digest=hashlib.sha256(content).hexdigest()
        directory=Path(self.path).with_suffix('.files')
        directory.mkdir(parents=True,exist_ok=True)
        target=directory/digest
        existed=target.exists()
        if not existed:
            temporary=directory/(digest+'.'+uuid.uuid4().hex+'.tmp')
            try:
                temporary.write_bytes(content)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
        return digest, existed, target

    def attach_song_asset(self, song_id, filename, content, replace_digest=None):
        from .original_roles import song_candidate
        if not song_candidate(filename):
            raise ValueError('주보·템플릿·표지 등 찬양 외 자료는 찬양 자료로 등록할 수 없습니다.')
        with self.connect() as db:
            if not db.execute('SELECT 1 FROM songs WHERE id=?',(song_id,)).fetchone():raise ValueError('등록 곡을 확인하세요.')
        digest, existed, target = self._store_file(filename, content)
        with self.connect() as db:
            if replace_digest and replace_digest != digest:
                if not db.execute('SELECT 1 FROM song_assets WHERE song_id=? AND digest=?',(song_id,replace_digest)).fetchone():
                    raise ValueError('교체할 원본이 변경됐습니다. 새로고침하세요.')
                db.execute('DELETE FROM song_assets WHERE song_id=? AND digest=?',(song_id,replace_digest))
                db.execute('DELETE FROM asset_reviews WHERE song_id=? AND digest=?',(song_id,replace_digest))
            db.execute('INSERT OR IGNORE INTO song_assets VALUES (?,?,?)',(song_id,digest,filename))
        from .ppt_conversion import conversion_status
        return dict(digest=digest,filename=filename,duplicate=existed,**conversion_status(target,filename))

    def remove_original(self, data):
        # Remove the chosen attachment/registration only. Shared bytes and
        # already generated files remain available to other services.
        with self.connect() as db:
            if data.get('song_id'):
                db.execute('DELETE FROM song_assets WHERE song_id=? AND digest=?',(data['song_id'],data['digest']))
                db.execute('DELETE FROM asset_reviews WHERE song_id=? AND digest=?',(data['song_id'],data['digest']))
            else:
                self.validate(data['date'],data['service'])
                db.execute('DELETE FROM attachments WHERE day=? AND service=? AND slot=? AND digest=?',
                           (data['date'],data['service'],data['slot'],data['digest']))
        return {'removed':True}

    def songs(self):
        with self.connect() as db:
            songs=[json.loads(row[0]) for row in db.execute('SELECT payload FROM songs ORDER BY rowid')]
            for song in songs:
                song['assets']=[{'digest':r[0],'filename':r[1],'review_status':'unreviewed'} for r in db.execute('SELECT digest,filename FROM song_assets WHERE song_id=?',(song['id'],))]
            for song in songs:
                for asset in song['assets']:
                    row=db.execute('SELECT payload FROM asset_reviews WHERE song_id=? AND digest=?',(song['id'],asset['digest'])).fetchone()
                    asset['review']=json.loads(row[0]) if row else {'technical':False,'church':False,'permission':'unknown','note':''}
                    asset['eligible']=asset['review']['technical'] and asset['review']['church'] and asset['review']['permission']=='allowed'
                    asset['local_file_present']=(Path(self.path).with_suffix('.files')/asset['digest']).is_file()
            return songs

    def review_asset(self, song_id, digest, data):
        if type(data.get('technical')) is not bool or type(data.get('church')) is not bool or data.get('permission') not in ('unknown','allowed','not_allowed') or not isinstance(data.get('note',''),str) or len(data.get('note',''))>2000:
            raise ValueError('확인 상태를 점검하세요.')
        review={key:data.get(key,'') for key in ('technical','church','permission','note')}
        with self.connect() as db:
            if not db.execute('SELECT 1 FROM song_assets WHERE song_id=? AND digest=?',(song_id,digest)).fetchone():
                raise ValueError('등록 원본을 확인하세요.')
            db.execute('INSERT INTO asset_reviews VALUES (?,?,?) ON CONFLICT(song_id,digest) DO UPDATE SET payload=excluded.payload',(song_id,digest,json.dumps(review,ensure_ascii=False)))
        return review

    def original(self, digest):
        if len(digest)!=64 or any(c not in '0123456789abcdef' for c in digest):
            raise ValueError('파일 식별값을 확인하세요.')
        with self.connect() as db:
            row=db.execute('SELECT filename FROM attachments WHERE digest=? UNION SELECT filename FROM song_assets WHERE digest=? LIMIT 1',(digest,digest)).fetchone()
        if not row:
            raise FileNotFoundError()
        return Path(self.path).with_suffix('.files')/digest, row[0]

    def register_song(self, data):
        title = data.get('title', '')
        aliases = data.get('aliases', [])
        edition = data.get('edition') or None
        number = data.get('number')
        if not isinstance(title, str) or not title.strip() or len(title) > 200:
            raise ValueError('곡명을 확인하세요.')
        if not isinstance(aliases, list) or len(aliases) > 20 or any(not isinstance(a, str) or len(a) > 200 for a in aliases):
            raise ValueError('별칭을 확인하세요.')
        if edition not in (None, 'new', 'old') or (edition and (type(number) is not int or not 1 <= number <= 999)) or (not edition and number is not None):
            raise ValueError('찬송가 종류와 번호를 확인하세요.')
        song = {'id': str(uuid.uuid4()), 'title': title.strip(), 'aliases': list(dict.fromkeys(a.strip() for a in aliases if a.strip())), 'edition': edition, 'number': number, 'assets': []}
        with self.connect() as db:
            db.execute('INSERT INTO songs VALUES (?,?)', (song['id'], json.dumps(song, ensure_ascii=False)))
        return song

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def validate(day, service):
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError('날짜 형식을 확인하세요.')
        if service not in ('wednesday', 'friday', 'sunday'):
            raise ValueError('예배 종류를 확인하세요.')

    @staticmethod
    def decode(row):
        return {'revision': row[0], 'data': json.loads(row[1]), 'updated_at': row[2]} if row else {'revision': 0, 'data': {}, 'updated_at': None}

    def get(self, day, service):
        self.validate(day, service)
        with self.connect() as db:
            result = self.decode(db.execute('SELECT revision,payload,updated_at FROM works WHERE date=? AND service=?', (day, service)).fetchone())
        return result

    def save(self, day, service, expected_revision, data):
        self.validate(day, service)
        if type(expected_revision) is not int or expected_revision < 0 or not isinstance(data, dict):
            raise ValueError('저장 요청 형식을 확인하세요.')
        fields = data.get('fields', {})
        if not isinstance(fields, dict):
            raise ValueError('입력 항목 형식을 확인하세요.')
        for field in fields.values():
            if not isinstance(field, dict) or field.get('state') not in ('UNSET', 'NONE', 'VALUE') or not isinstance(field.get('value', ''), str):
                raise ValueError('입력 상태를 확인하세요.')
            value = field.get('value', '')
            if (field['state'] == 'VALUE' and not value.strip()) or (field['state'] != 'VALUE' and value):
                raise ValueError('입력값과 상태가 일치하지 않습니다.')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = self.decode(db.execute('SELECT revision,payload,updated_at FROM works WHERE date=? AND service=?', (day, service)).fetchone())
            if current['revision'] != expected_revision:
                raise RevisionConflict(current)
            data = _guard_song_attachments(db, day, service, current['data'], data)
            payload = json.dumps(data, ensure_ascii=False, allow_nan=False)
            if len(payload.encode()) > 1024 * 1024:
                raise ValueError('입력 내용이 너무 큽니다.')
            revision = expected_revision + 1
            updated = datetime.now(timezone.utc).isoformat()
            db.execute('INSERT INTO works VALUES (?,?,?,?,?) ON CONFLICT(date,service) DO UPDATE SET revision=excluded.revision,payload=excluded.payload,updated_at=excluded.updated_at', (day, service, revision, payload, updated))
            return {'revision': revision, 'data': json.loads(payload), 'updated_at': updated}
