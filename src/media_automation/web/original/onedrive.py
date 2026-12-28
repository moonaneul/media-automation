"""Personal OneDrive integration. Credentials never leave the server.

One shared connection is used by the media team. File operations are restricted
by this application to the two explicitly chosen folders; Graph's delegated
Files.ReadWrite permission itself is broader than those folders.
"""
import base64
import hashlib
import json
import os
import re
import secrets
import threading
import time
import unicodedata
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
import requests

from ..artifact_integrity import ArtifactChanged, check_digest, expected_digest, file_digest

AUTHORITY = 'https://login.microsoftonline.com/consumers'
GRAPH = 'https://graph.microsoft.com/v1.0'
SCOPES = ['Files.ReadWrite', 'User.Read']  # MSAL adds offline_access / OIDC scopes.
CLIENT_ID = '8831211f-ba82-43b8-b76e-98451efb0a6c'
CALLBACK = '/api/onedrive/callback'
MAX_FILE = 128 * 1024 * 1024
MAX_ARCHIVE_FILE = 512 * 1024 * 1024


class CloudError(ValueError):
    pass


def valid_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9!_.-]{1,200}', value):
        raise CloudError('OneDrive 항목을 확인하세요.')
    return quote(value, safe='')


def public_item(item):
    return {k: item[k] for k in ('id', 'name', 'size', 'webUrl', 'folder', 'file', 'parentReference', 'lastModifiedDateTime') if k in item}


class OneDrive:
    def __init__(self, store, connection_backend=None):
        self.store = store
        self.connection_backend = connection_backend
        self.folder = Path(store.path).with_suffix('.onedrive')
        self.lock = threading.RLock()
        self.pending = {}
        self._archive_guard = threading.Lock()
        self._archive_inflight = set()
        self._archive_status = {}
        self._archive_thread = threading.local()
        self.http = requests.Session()

    def _archive_step(self, stage, progress=None, error=None):
        """Only sanitized stage metadata, never file contents, links or tokens."""
        identifier=getattr(self._archive_thread,'file_id',None)
        if not identifier:
            return
        status={'stage':stage,'elapsed':round(max(0,time.monotonic()-getattr(
            self._archive_thread,'started',time.monotonic())),1)}
        if progress is not None:
            status['percent']=int(progress)
        if error is not None:
            status['error']=str(error)[:200]
        with self._archive_guard:
            self._archive_status[identifier]=status

    def archive_progress(self, day, service, kind):
        self.store.validate(day,service)
        if kind not in ('pdf','ppt'):
            raise CloudError('완료본 종류를 확인하세요.')
        current=self.store.get(day,service)['data'].get('outputs',{}).get(kind,{})
        identifier=current.get('fileId','')
        if not re.fullmatch('[a-f0-9]{32}',identifier):
            return {'stage':'no_file'}
        with self._archive_guard:
            report=dict(self._archive_status.get(identifier,{}))
            active=identifier in self._archive_inflight
        if not report:
            report={'stage':'unknown'}
        report['active']=active
        report['complete']=bool(current.get('complete'))
        report['archiveStatus']=current.get('archiveStatus','not_uploaded')
        return report


    def _cipher(self):
        from cryptography.fernet import Fernet
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.folder, 0o700)
        key = self.folder / 'encryption.key'
        if not key.exists():
            try:
                fd = os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(Fernet.generate_key())
            except FileExistsError:
                pass
        os.chmod(key, 0o600)
        return Fernet(key.read_bytes())

    def _read(self):
        if self.connection_backend is not None:
            return self.connection_backend.read()
        path = self.folder / 'connection.enc'
        if not path.exists():
            return {'client_id': CLIENT_ID}
        try:
            return json.loads(self._cipher().decrypt(path.read_bytes()))
        except Exception:
            raise CloudError('OneDrive 연결 정보를 읽지 못했습니다. 서버의 암호화 키를 확인하세요.') from None

    def _write(self, data):
        if self.connection_backend is not None:
            return self.connection_backend.write(data)
        encrypted = self._cipher().encrypt(json.dumps(data).encode())
        temporary = self.folder / ('connection.' + secrets.token_hex(8) + '.tmp')
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(encrypted)
        temporary.replace(self.folder / 'connection.enc')

    def configure(self, client_id, secret):
        try:
            import uuid
            client_id = str(uuid.UUID(client_id))
        except (ValueError, TypeError, AttributeError):
            raise CloudError('애플리케이션(클라이언트) ID를 확인하세요.') from None
        if not isinstance(secret, str) or not 10 <= len(secret) <= 4096:
            raise CloudError('Microsoft에서 만든 클라이언트 비밀 값(Value)을 입력하세요.')
        with self.lock:
            data = self._read()
            if data.get('client_id') != client_id or data.get('secret') != secret:
                data = {'client_id': client_id, 'secret': secret}
                self.pending.clear()
            self._write(data)

    def status(self, origin):
        with self.lock:
            data = self._read()
            local_url = origin.replace('http://127.0.0.1:', 'http://localhost:') if origin.startswith('http://127.0.0.1:') else None
            return dict(configured=bool(data.get('secret')), client_id=data['client_id'],
                        redirect_uri=(local_url or origin) + CALLBACK, local_url=local_url,
                        connected=bool(data.get('account')),
                        account=data.get('account'), folders=data.get('folders', {}),
                        shared_archive={'enabled':True,'name':data['shared_archive']['name']}
                        if data.get('shared_archive') else {'enabled':False},
                        shared_archives={key: {'name': entry['name'], 'reconnectRequired':not entry.get('redeemed')}
                                         for key, entry in data.get('shared_archives', {}).items()})

    def _app(self, data):
        import msal
        if not data.get('secret'):
            raise CloudError('Microsoft 앱의 반환 주소와 클라이언트 비밀을 먼저 설정하세요.')
        cache = msal.SerializableTokenCache()
        if data.get('cache'):
            cache.deserialize(data['cache'])
        app = msal.ConfidentialClientApplication(data['client_id'], client_credential=data['secret'],
                                                authority=AUTHORITY, token_cache=cache)
        return app, cache

    def begin(self, origin, browser_binding, session_token):
        with self.lock:
            if origin.startswith('http://127.0.0.1:'):
                raise CloudError('로컬 Microsoft 로그인은 localhost 주소에서 시작하세요.')
            if not origin.startswith(('https://', 'http://localhost:')):
                raise CloudError('OneDrive 로그인은 이 Mac의 localhost 또는 배포된 HTTPS 주소에서 시작하세요.')
            data = self._read()
            app, _ = self._app({k:v for k,v in data.items() if k != 'cache'})
            flow = app.initiate_auth_code_flow(SCOPES, redirect_uri=origin + CALLBACK, prompt='select_account')
            now = time.time()
            self.pending = {k: v for k, v in self.pending.items() if v['expires'] > now}
            if len(self.pending) >= 20:
                raise CloudError('연결 요청이 많습니다. 잠시 후 다시 시도하세요.')
            self.pending[flow['state']] = dict(flow=flow, binding=browser_binding, session=session_token, expires=now+600)
            return flow['auth_uri']

    def finish(self, query, browser_binding, session_valid):
        with self.lock:
            attempt = self.pending.pop(query.get('state', ''), None)
            if (not attempt or attempt['expires'] < time.time() or not browser_binding
                    or not secrets.compare_digest(attempt['binding'], browser_binding)
                    or not session_valid(attempt['session'])):
                raise CloudError('로그인 요청이 만료됐거나 브라우저가 다릅니다. 연결 버튼으로 다시 시작하세요.')
            data = self._read()
            app, cache = self._app({k:v for k,v in data.items() if k != 'cache'})
            result = app.acquire_token_by_auth_code_flow(attempt['flow'], query)
            if not result.get('access_token'):
                # Microsoft often returns an OAuth error without a token.
                # Map only known error categories to safe guidance. Never echo
                # error_description, auth codes, tokens, client secrets, or URLs.
                oauth_error = str(result.get('error', ''))
                description = str(result.get('error_description', ''))
                if 'AADSTS7000222' in description:
                    message = 'Microsoft 앱의 클라이언트 비밀이 만료됐습니다. 새 비밀의 Value를 서버 설정에 저장하고 다시 로그인하세요.'
                elif 'AADSTS7000215' in description or oauth_error == 'invalid_client':
                    message = 'Microsoft 앱의 클라이언트 ID와 비밀 값(Value)을 확인하세요. 비밀 ID는 사용할 수 없으며 만료 여부도 확인해야 합니다.'
                elif 'AADSTS50011' in description:
                    message = 'Microsoft 앱의 Web 반환 주소와 화면에 표시된 localhost 반환 주소가 일치하는지 확인하세요.'
                elif oauth_error == 'access_denied':
                    message = 'Microsoft 계정에서 앱 권한 승인이 거부되거나 취소됐습니다. 권한 동의 후 다시 로그인하세요.'
                elif oauth_error == 'invalid_grant':
                    message = 'Microsoft 로그인 코드가 만료됐거나 이미 사용됐습니다. OneDrive 연결 버튼에서 새 로그인을 시작하세요.'
                elif oauth_error in ('unauthorized_client', 'invalid_request'):
                    message = 'Microsoft 앱의 계정 유형, Web 반환 주소 및 권한 설정을 확인하세요.'
                else:
                    message = 'Microsoft 로그인이 완료되지 않았습니다. 반환 주소·비밀 만료일·권한 승인을 확인하세요.'
                raise CloudError(message)
            accounts = app.get_accounts()
            if not accounts:
                raise CloudError('로그인한 계정을 확인하지 못했습니다.')
            account = accounts[0]
            # Switching accounts must never retain folder IDs from another drive.
            if data.get('account', {}).get('home_account_id') != account['home_account_id']:
                data.pop('folders', None)
                data.pop('shared_archive', None)
                data.pop('shared_archives', None)
            data.update(account={'home_account_id': account['home_account_id'], 'username': account.get('username', '')},
                        cache=cache.serialize())
            self._write(data)

    def disconnect(self):
        with self.lock:
            data = self._read()
            for key in ('cache', 'account', 'folders', 'shared_archive', 'shared_archives'):
                data.pop(key, None)
            self.pending.clear()
            self._write(data)

    def _token(self):
        with self.lock:
            data = self._read()
            if not data.get('account'):
                raise CloudError('설정에서 OneDrive에 연결하세요.')
            app, cache = self._app(data)
            accounts = [account for account in app.get_accounts()
                        if account.get('home_account_id') == data['account']['home_account_id']]
            result = app.acquire_token_silent(SCOPES, account=accounts[0]) if accounts else None
            if cache.has_state_changed:
                data['cache'] = cache.serialize()
                self._write(data)
            if not result or not result.get('access_token'):
                raise CloudError('OneDrive 연결을 갱신해야 합니다. 설정에서 다시 로그인하세요.')
            return result['access_token']

    def graph(self, path, method='GET', body=None, content=None):
        url = GRAPH + path if path.startswith('/') else path
        parts = urlsplit(url)
        shared_lookup = bool(re.fullmatch(r'/v1[.]0/shares/u![A-Za-z0-9_-]{8,4096}/driveItem', parts.path))
        # valid_id() quotes OneDrive's '!' separators to '%21'. Check the
        # actual URL-encoded path; allowing only '%21' keeps the whitelist
        # narrow while accepting real shared-drive/item IDs.
        identifier = r'(?:[A-Za-z0-9_.-]|%21){1,600}'
        remote_item = bool(re.fullmatch(
            r'/v1[.]0/drives/' + identifier + r'/items/' + identifier +
            r'(?:/children|/createUploadSession|:/[^/?]*:/content|:/[^/?]*:/createUploadSession|:/[^/?]*)?',
            parts.path))
        own_drive = parts.path == '/v1.0/me/drive' or parts.path.startswith('/v1.0/me/drive/')
        if parts.scheme != 'https' or parts.netloc != 'graph.microsoft.com' or not (own_drive or shared_lookup or remote_item):
            raise CloudError('허용되지 않은 OneDrive 요청입니다.')
        headers = {'Authorization': 'Bearer ' + self._token()}
        if shared_lookup:
            # A shared folder visible in the web UI may still need its
            # sharing link redeemed before its drive/item ID is readable.
            # Persistent access is required for later requests to
            # /drives/{ownerDrive}/items/{sharedFolder} after the share
            # lookup completes; the IfNecessary variant is only temporary.
            headers['Prefer'] = 'redeemSharingLink'
        if content is not None:
            headers['Content-Type'] = 'application/octet-stream'
        try:
            response = self.http.request(method, url, headers=headers, json=body, data=content,
                                         timeout=(10,120), allow_redirects=False)
            if not 200 <= response.status_code < 300:
                if shared_lookup and response.status_code in (400,403,404):
                    explanations={
                        400:'공유 링크가 Microsoft Graph에서 유효한 폴더 링크로 인식되지 않았습니다.',
                        403:'현재 앱의 Microsoft 계정이 이 공유폴더에 접근할 수 없습니다.',
                        404:'Microsoft Graph에서 공유 링크 대상 폴더를 찾을 수 없습니다.',
                    }
                    raise CloudError('공유폴더 연결 오류 (HTTP '+str(response.status_code)+') · '+
                        explanations[response.status_code]+
                        ' OneDrive의 공유됨에서 해당 폴더를 열고 “공유 → 링크 복사”로 다시 시도하세요.')
                messages = {
                    401: 'OneDrive 로그인이 만료됐습니다. 설정에서 다시 로그인하세요.',
                    403: 'OneDrive 파일·폴더 접근 권한을 확인하세요.',
                    404: 'OneDrive 파일·폴더를 찾지 못했습니다. 이동·삭제 여부를 확인하고 다시 선택하세요.',
                    429: 'OneDrive 요청이 많습니다. 잠시 후 다시 시도하세요.',
                    507: 'OneDrive 저장 공간이 부족합니다. 여유 공간을 확보하고 다시 저장하세요.',
                }
                if response.status_code in messages:
                    raise CloudError(messages[response.status_code])
                if response.status_code >= 500:
                    raise CloudError('OneDrive에 일시적인 장애가 있습니다. 잠시 후 다시 시도하세요.')
                raise CloudError('OneDrive 요청에 실패했습니다. 연결 상태·폴더 권한·저장 공간을 확인하세요.')
            return response.json()
        except requests.RequestException:
            raise CloudError('OneDrive에 연결하지 못했습니다. 잠시 후 다시 시도하세요.') from None

    def item(self, identifier):
        return self.graph('/me/drive/root' if identifier == 'root' else '/me/drive/items/' + valid_id(identifier))

    def children(self, identifier='root', query='', *, drive_id=None):
        if drive_id:
            if identifier == 'root':
                raise CloudError('공유 드라이브의 폴더 ID를 확인하세요.')
            base = '/drives/' + valid_id(drive_id) + '/items/' + valid_id(identifier)
        else:
            base = '/me/drive/root' if identifier == 'root' else '/me/drive/items/' + valid_id(identifier)
        if query:
            if len(query) > 100:
                raise CloudError('검색어는 100자 이내로 입력하세요.')
            path = base + "/search(q='" + quote(query.replace("'", "''"), safe='') + "')?$top=200"
        else:
            path = base + '/children?$top=200'
        items = []
        for _ in range(20):
            result = self.graph(path)
            items.extend(public_item(v) for v in result.get('value', []) if not v.get('remoteItem'))
            path = result.get('@odata.nextLink')
            if not path:
                return items
        raise CloudError('검색 결과가 너무 많습니다. 하위 폴더나 더 구체적인 검색어를 사용하세요.')

    @staticmethod
    def _share_token(link):
        """Accept only Microsoft sharing URLs, never arbitrary redirect targets."""
        if not isinstance(link, str) or not 20 <= len(link) <= 2048:
            raise CloudError('미디어팀 OneDrive 공유 폴더의 복사 링크를 입력하세요.')
        parts = urlsplit(link.strip())
        host = (parts.hostname or '').lower()
        domains = ('1drv.ms', '1drv.com', 'onedrive.live.com', 'onedrive.com', 'sharepoint.com')
        if (parts.scheme != 'https' or not any(host == d or host.endswith('.' + d) for d in domains)
                or parts.username or parts.password or parts.port not in (None, 443)
                or not parts.path or parts.fragment):
            raise CloudError('Microsoft OneDrive에서 복사한 HTTPS 공유 폴더 링크인지 확인하세요.')
        return 'u!' + base64.urlsafe_b64encode(link.strip().encode('utf-8')).decode('ascii').rstrip('=')

    SHARED_DESTINATIONS = {
        'archive_sunday_pdf': '00.주보',
        'archive_sunday_ppt': '01.주일예배',
        'archive_wednesday': '02.수요예배',
        'archive_friday': '03.금요예배',
    }

    @classmethod
    def shared_archive_role(cls, service, kind):
        if service == 'wednesday' and kind == 'ppt':
            return 'archive_wednesday'
        if service == 'friday' and kind == 'ppt':
            return 'archive_friday'
        if service == 'sunday' and kind in ('ppt', 'pdf'):
            return 'archive_sunday_pdf' if kind == 'pdf' else 'archive_sunday_ppt'
        raise CloudError('해당 예배 완료본 종류를 확인하세요.')

    def select_shared_archive(self, link, purpose=None):
        """Select ONLY a writable external folder for approved output artifacts.

        Do not change the source/Zoom folders or upload any actual file here.
        A sharedWithMe listing is deliberately avoided (deprecated in 2026).
        """
        parts = urlsplit(link.strip()) if isinstance(link, str) else urlsplit('')
        query = parse_qs(parts.query)
        if (parts.scheme == 'https' and parts.netloc.lower() == 'onedrive.live.com'
                and parts.path in ('', '/') and not parts.fragment and set(query) == {'cid', 'id'}
                and len(query['cid']) == len(query['id']) == 1):
            # An existing item's webUrl is a direct address, not a sharing invitation.
            # Graph checks the connected account's access to this exact drive and item.
            item = self.graph('/drives/' + valid_id(query['cid'][0]) + '/items/' + valid_id(query['id'][0]))
        else:
            token = self._share_token(link)
            item = self.graph('/shares/' + token + '/driveItem')
        item = item.get('remoteItem') or item
        parent = item.get('parentReference', {})
        drive_id, item_id = parent.get('driveId'), item.get('id')
        if not drive_id or not item_id or 'folder' not in item:
            raise CloudError('공유 링크가 폴더를 가리키는지 확인하세요. 파일 링크는 사용할 수 없습니다.')
        # A browser-visible share is not necessarily writable through Graph.
        verified = self.graph('/drives/' + valid_id(drive_id) + '/items/' + valid_id(item_id))
        if 'folder' not in verified:
            raise CloudError('미디어팀 공유폴더에 접근할 수 없습니다. 편집 권한을 확인하세요.')
        shared = {'id':item_id, 'drive_id':drive_id, 'name':verified.get('name') or item.get('name') or '미디어팀 공유폴더'}
        if purpose is not None:
            expected = self.SHARED_DESTINATIONS.get(purpose)
            if not expected:
                raise CloudError('완료본의 예배 종류를 확인하세요.')
            if shared['name'] != expected:
                raise CloudError('선택한 폴더가 '+expected+'이(가) 아닙니다. 해당 공유폴더의 링크를 복사하세요.')
        with self.lock:
            data = self._read()
            if purpose is None:
                data['shared_archive'] = shared
            else:
                # Switch away from the earlier single-share mode permanently,
                # so removing a target cannot silently revive old upload paths.
                data.pop('shared_archive', None)
                shared['redeemed']=True
                data.setdefault('shared_archives', {})[purpose] = shared
            self._write(data)
        return {'enabled':True, 'name':shared['name']}

    def clear_shared_archive(self, purpose=None):
        if purpose is not None and purpose not in self.SHARED_DESTINATIONS:
            raise CloudError('완료본의 예배 종류를 확인하세요.')
        with self.lock:
            data = self._read()
            if purpose is None:
                data.pop('shared_archive', None)
            else:
                data.get('shared_archives', {}).pop(purpose, None)
                if not data.get('shared_archives'):
                    data.pop('shared_archives', None)
            self._write(data)

    SOURCE_PURPOSES = frozenset({'source', 'source_video'})
    ARCHIVE_PURPOSES = frozenset({'archive', 'archive_wednesday', 'archive_friday_zoom', 'archive_friday_in_person', 'archive_sunday_ppt', 'archive_sunday_pdf'})
    FOLDER_PURPOSES = SOURCE_PURPOSES | ARCHIVE_PURPOSES

    def select_folder(self, purpose, identifier):
        if purpose not in self.FOLDER_PURPOSES or identifier == 'root':
            raise CloudError('원본·완료본용 하위 폴더를 선택하세요.')
        item = self.item(identifier)
        if 'folder' not in item or item.get('remoteItem'):
            raise CloudError('본인 OneDrive의 폴더를 선택하세요.')
        with self.lock:
            data = self._read()
            folders = data.setdefault('folders', {})
            for other_purpose, other in folders.items():
                if other_purpose == purpose or other_purpose not in self.FOLDER_PURPOSES or not other:
                    continue
                if purpose in self.ARCHIVE_PURPOSES and other_purpose in self.ARCHIVE_PURPOSES:
                    continue
                if self.within(item, other) or self.within(self.item(other['id']), item):
                    raise CloudError('악보·Zoom 원본 폴더와 완료본 폴더는 서로 겹치지 않도록 지정하세요.')
            folders[purpose] = public_item(item)
            self._write(data)
        return folders

    def selected(self, purpose):
        if purpose not in self.FOLDER_PURPOSES:
            raise CloudError('폴더 종류를 확인하세요.')
        with self.lock:
            folder = self._read().get('folders', {}).get(purpose)
        if not folder:
            meaning = {'source':'대면 악보 PPT 원본','source_video':'금요 Zoom 영상·음원 원본','archive':'완료본 최상위'}.get(purpose,'해당 예배 완료본')
            raise CloudError('설정에서 ' + meaning + ' 폴더를 선택하세요.')
        return folder

    def upload_file(self, folder_id, name, content, *, drive_id=None):
        base = ('/drives/' + valid_id(drive_id) + '/items/' if drive_id else '/me/drive/items/')
        path=base+valid_id(folder_id)+':/'+quote(name,safe='')
        if len(content)<4*1024*1024:
            self._archive_step('파일 직접 전송 중',0)
            return self.graph(path+':/content',method='PUT',content=content)
        self._archive_step('공유폴더에 동일한 파일이 있는지 확인 중')
        folder_entries = self.children(folder_id, drive_id=drive_id) if drive_id else self.children(folder_id)
        existing=[item for item in folder_entries if item.get('name')==name]
        if existing:
            if len(existing)==1 and 'file' in existing[0] and existing[0].get('size')==len(content):return existing[0]
            if len(existing)!=1 or 'file' not in existing[0] or existing[0].get('size')!=0:
                raise CloudError('동일 이름의 기존 파일을 확인하세요.')
            session_path=base+valid_id(existing[0]['id'])+'/createUploadSession'
        else:
            session_path=path+':/createUploadSession'
        self._archive_step('대용량 파일 업로드 세션 생성 중',0)
        session=self.graph(session_path,method='POST',
                           body={})
        url=session.get('uploadUrl','');parts=urlsplit(url)
        if parts.scheme!='https' or parts.username or parts.password or parts.port not in (None,443) or not any(
                parts.hostname==domain or (parts.hostname or '').endswith('.'+domain)
                for domain in ('1drv.com','onedrive.com','sharepoint.com','microsoftpersonalcontent.com')):
            raise CloudError('Microsoft 업로드 주소를 확인하지 못했습니다.')
        chunk_size=5*1024*1024
        for start in range(0,len(content),chunk_size):
            chunk=content[start:start+chunk_size]
            self._archive_step('대용량 파일 분할 전송 중',int(start*100/len(content)))
            try:
                response=self.http.put(url,data=chunk,headers={'Content-Range':f'bytes {start}-{start+len(chunk)-1}/{len(content)}'},
                                       timeout=(10,120),allow_redirects=False)
            except requests.RequestException:
                raise CloudError('파일 전송이 중단됐습니다. 다시 저장해 주세요.') from None
            if response.status_code in (200,201):
                self._archive_step('업로드 확인 중',100)
                item=response.json()
                if start+len(chunk)!=len(content) or item.get('size')!=len(content):
                    raise CloudError('업로드 완료 파일의 크기를 확인하세요.')
                return item
            if response.status_code!=202:
                status_text={403:'공유폴더에 파일을 저장할 권한이 없습니다.',404:'공유폴더의 업로드 세션을 찾지 못했습니다.',507:'공유폴더 소유자의 저장 공간이 부족합니다.'}.get(response.status_code,'Microsoft 업로드 응답을 확인하세요.')
                raise CloudError('분할 업로드 실패 · HTTP '+str(response.status_code)+' · '+status_text)
        raise CloudError('OneDrive 업로드 완료를 확인하지 못했습니다.')

    def upload_song(self, song_id, digest):
        with self.store.connect() as db:
            row = db.execute('SELECT filename FROM song_assets WHERE song_id=? AND digest=?',(song_id,digest)).fetchone()
        if not row or not re.fullmatch('[a-f0-9]{64}',digest or ''):
            raise CloudError('등록된 원본을 확인하세요.')
        folder = self.selected('source_video' if Path(row[0]).suffix.lower() in ('.mp4','.mp3','.wav') else 'source')
        path = Path(self.store.path).with_suffix('.files')/digest
        if not path.is_file() or not 0 < path.stat().st_size <= MAX_FILE:
            raise CloudError('원본 파일을 찾지 못했거나 128MB를 초과합니다.')
        original = Path(row[0])
        # Content hash separates versions and deduplicates repeat uploads.
        name = original.stem[:100]+'_'+digest+original.suffix
        item = self.upload_file(folder['id'],name,path.read_bytes())
        return {'item':public_item(item)}

    def within(self, item, folder):
        """Check ancestry on the server, never trust a browser-supplied path."""
        seen = set()
        for _ in range(40):
            if item.get('id') == folder['id']:
                return True
            parent = item.get('parentReference', {})
            parent_id = parent.get('id')
            if not parent_id or parent_id in seen or parent.get('driveId') != folder.get('parentReference', {}).get('driveId'):
                return False
            seen.add(parent_id)
            item = self.item(parent_id)
        return False

    @staticmethod
    def _source_match(filename, query):
        """Normalize Korean names and numbered hymns without guessing song titles."""
        normalize = lambda value: re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', value).casefold())
        term = normalize(query)
        if not term:
            return False
        number = re.fullmatch(r'(새찬송가|구찬송가|찬송가)?(\d{1,3})(?:장)?', term)
        if number:
            stem = unicodedata.normalize('NFKC', Path(filename).stem)
            if (number[1] == '새찬송가' and '구찬송가' in stem
                    or number[1] == '구찬송가' and '새찬송가' in stem):
                return False
            return bool(re.search(r'(?<!\d)' + number[2] + r'(?!\d)', stem))
        return term in normalize(filename)

    @staticmethod
    def _similar_source_title(filename, query):
        # Manual search only. Do not use fuzzy matches in filename_song or auto-connect.
        def clean(text):
            return re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', text).casefold())

        def one_edit(a, b):
            if abs(len(a) - len(b)) > 1:
                return False
            if len(a) < len(b):
                a, b = b, a
            for i, (x, y) in enumerate(zip(a, b)):
                if x == y:
                    continue
                if len(a) != len(b):
                    return a[i+1:] == b[i:]
                return (a[i+1:] == b[i+1:] or
                        a[i:i+2] == b[i:i+2][::-1] and a[i+2:] == b[i+2:])
            return True

        term = clean(query)
        if len(term) < 2 or any(ch.isdigit() for ch in term):
            return False
        stem = unicodedata.normalize('NFKC', Path(filename).stem)
        stem = re.sub(r'_[a-f0-9]{64}$', '', stem)
        stem = re.sub(r'^(?:[새구]?찬송가\s*)?\d{1,3}\s*장[\s_.-]*', '', stem)
        stem = re.sub(r'[\s_.-]*(?:악보|영상|pptx?|mp4|\([^()]*\)|\[[^]]*\])[\s_.-]*$', '', stem, flags=re.I)
        title = clean(stem)
        if len(title) < 2 or any(ch.isdigit() for ch in title):
            return False
        if max(len(term), len(title)) >= 3 and one_edit(term, title):
            return True
        return one_edit(unicodedata.normalize('NFD', term), unicodedata.normalize('NFD', title))

    def _remote_archive_within(self, item, folder):
        """Enforce ancestry in the explicitly selected shared drive only."""
        expected_drive = folder['drive_id']
        seen = set()
        for _ in range(40):
            if item.get('id') == folder['id']:
                return True
            parent = item.get('parentReference', {})
            parent_id = parent.get('id')
            if (not parent_id or parent_id in seen
                    or parent.get('driveId') != expected_drive):
                return False
            seen.add(parent_id)
            item = self.graph('/drives/'+valid_id(expected_drive)+'/items/'+valid_id(parent_id))
        return False

    def shared_archive_item(self, identifier, purpose=None):
        """Read only items within one explicitly chosen shared completion folder."""
        with self.lock:
            data = self._read()
        shares = data.get('shared_archives') or {}
        if shares:
            if purpose:
                role = 'archive_friday' if purpose in ('archive_friday_zoom','archive_friday_in_person') else purpose
                candidates = [shares[role]] if role in shares else []
            else:
                candidates = list(shares.values())
        else:
            legacy = data.get('shared_archive')
            candidates = [legacy] if legacy else []
        if not candidates:
            raise CloudError('해당 미디어팀 공유 완료본 폴더가 지정되지 않았습니다.')
        for folder in candidates:
            try:
                item = self.graph('/drives/'+valid_id(folder['drive_id'])+'/items/'+valid_id(identifier))
                if self._remote_archive_within(item, folder):
                    return item
            except CloudError:
                # A target may have a different owner/drive, so try the next.
                continue
        raise CloudError('지정된 미디어팀 완료본 공유폴더 안의 파일만 확인할 수 있습니다.')

    def list_selected(self, purpose, identifier=None, query=''):
        with self.lock:
            data = self._read()
            targets = data.get('shared_archives') or {}
            legacy = data.get('shared_archive') if purpose in self.ARCHIVE_PURPOSES else None
        if targets and purpose in self.ARCHIVE_PURPOSES:
            role = 'archive_friday' if purpose in ('archive_friday_zoom','archive_friday_in_person') else purpose
            shared = targets.get(role)
            if not shared:
                raise CloudError('미디어팀 '+self.SHARED_DESTINATIONS.get(role,'해당 예배')+' 공유폴더를 먼저 지정하세요.')
            if identifier:
                self.shared_archive_item(identifier, purpose)
            return self.children(identifier or shared['id'], drive_id=shared['drive_id'])
        if legacy and not targets:
            folder = {'id':legacy['id'],'drive_id':legacy['drive_id']}
            if identifier:
                self.shared_archive_item(identifier)
            return self.children(identifier or folder['id'], drive_id=legacy['drive_id'])
        folder = self.selected(purpose)
        if identifier and identifier != folder['id'] and not self.within(self.item(identifier), folder):
            raise CloudError('지정한 자료 폴더 안에서만 조회할 수 있습니다.')
        root = identifier or folder['id']
        if not query.strip() or purpose not in self.SOURCE_PURPOSES:
            return self.children(root, query)
        indexed = self.children(root, query)
        indexed_files = [item for item in indexed if 'file' in item and self._source_match(item.get('name',''), query)]
        if indexed_files:
            return indexed_files
        # Graph's indexed search may not yet know newly uploaded Korean-named
        # files. Scan ONLY the chosen original folder and its descendants.
        suggestions = []
        found, pending, visited, total = [], [root], set(), 0
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            if len(visited) > 120:
                raise CloudError('원본 하위 폴더가 너무 많습니다. 검색할 폴더를 좁혀 주세요.')
            for item in self.children(current):
                total += 1
                if total > 3000:
                    raise CloudError('원본 파일이 너무 많습니다. 검색할 폴더를 좁혀 주세요.')
                if 'folder' in item:
                    pending.append(item['id'])
                elif 'file' in item and self._source_match(item.get('name', ''), query):
                    found.append(item)
                    if len(found) == 100:
                        return found
                elif ('file' in item and not found and len(suggestions) < 100
                      and self._similar_source_title(item.get('name', ''), query)):
                    suggestions.append(dict(item, suggested=True))
        return found or suggestions

    def _download(self, item):
        if not 0 < item.get('size', 0) <= MAX_FILE or 'file' not in item:
            raise CloudError('파일은 128MB 이하만 불러올 수 있습니다.')
        # Graph supplies an expiring preauthenticated URL. Never send the Graph
        # access token to this file host or expose the URL to the browser.
        url = item.get('@microsoft.graph.downloadUrl', '')
        def allowed(value):
            p = urlsplit(value)
            return p.scheme == 'https' and not p.username and not p.password and p.port in (None,443) and any(
                p.hostname == domain or (p.hostname or '').endswith('.'+domain)
                for domain in ('1drv.com','onedrive.com','onedrive.live.com','storage.live.com','sharepoint.com','microsoftpersonalcontent.com'))
        for _ in range(5):
            if not allowed(url):
                raise CloudError('Microsoft 파일 다운로드 주소를 확인하지 못했습니다.')
            try:
                with self.http.get(url, timeout=(10,120), stream=True, allow_redirects=False) as response:
                    if response.status_code in (301,302,303,307,308):
                        url = response.headers.get('Location','')
                        continue
                    if response.status_code != 200:
                        raise CloudError('OneDrive 파일을 내려받지 못했습니다.')
                    chunks=[];size=0
                    for chunk in response.iter_content(1024*1024):
                        size += len(chunk)
                        if size > MAX_FILE:
                            raise CloudError('파일은 128MB 이하만 불러올 수 있습니다.')
                        chunks.append(chunk)
                    if size != item['size']:
                        raise CloudError('다운로드한 파일 크기가 원본과 다릅니다. 다시 시도하세요.')
                    return b''.join(chunks)
            except requests.RequestException:
                raise CloudError('원본 파일 다운로드 중 연결이 끊겼습니다. 다시 시도하세요.') from None
        raise CloudError('다운로드 주소가 너무 많이 변경됐습니다.')

    def import_song(self, identifier, song_id):
        from .original_roles import song_candidate
        folder = self.selected('source')
        if song_id not in {s['id'] for s in self.store.songs()}:
            raise CloudError('연결할 등록 곡을 선택하세요.')
        item = self.item(identifier)
        if not self.within(item, folder):
            raise CloudError('찬양 원본 폴더 안의 파일만 불러올 수 있습니다.')
        if not song_candidate(item.get('name','')):
            raise CloudError('찬양 원본이 아닙니다. 주보·템플릿·기도 자료는 별도 자료로 관리하세요.')
        content = self._download(item)
        result = self.store.attach_song_asset(song_id, item['name'], content)
        with self.store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS cloud_song_sources (song_id TEXT,digest TEXT,drive_item TEXT,PRIMARY KEY(song_id,digest))')
            db.execute('INSERT OR REPLACE INTO cloud_song_sources VALUES (?,?,?)',(song_id,result['digest'],item['id']))
        return result

    def import_for_service(self, identifier, day, service, slot):
        """Import ONE explicitly selected OneDrive source into ONE worship slot.

        No broad auto-linking and no change to the original OneDrive file.
        This preserves the existing field value; the user must rebuild and
        inspect the PPT before the score can be called inserted.
        """
        from .original_roles import song_candidate
        from .generation import compatible_original

        self.store.validate(day, service)
        if not isinstance(slot, str) or len(slot) > 200:
            raise CloudError('예배 찬양 항목을 확인하세요.')
        is_song = any(word in slot for word in ('찬양', '찬송', '특송'))
        is_background = slot.startswith('배경음악 ')
        if not is_song and not is_background:
            raise CloudError('찬양·찬송·특송 원본만 이 기능으로 연결할 수 있습니다.')
        current = self.store.get(day, service)['data']
        field = current.get('fields', {}).get(slot)
        if not is_background and (not isinstance(field, dict) or field.get('state') != 'VALUE'
                                  or not field.get('value', '').strip()):
            raise CloudError('이번 주 예배에 해당 찬양의 곡명을 먼저 입력하세요.')
        mode = current.get('fridayMode', 'zoom')
        if is_background and (service != 'friday' or mode != 'zoom'):
            raise CloudError('배경음악은 금요 Zoom에서만 선택할 수 있습니다.')
        folder = self.selected('source_video' if service == 'friday' and mode == 'zoom' else 'source')
        item = self.item(identifier)
        if not self.within(item, folder):
            raise CloudError('해당 예배 방식의 지정 원본 폴더에 있는 파일만 연결할 수 있습니다.')
        filename = item.get('name', '')
        if (not compatible_original(filename, service, mode, slot)
                or not isinstance(filename, str) or not filename):
            raise CloudError('현재 예배 방식과 맞지 않는 원본입니다. 대면은 악보 PPT, Zoom 찬양은 MP4입니다.')
        if not is_background and not song_candidate(filename):
            raise CloudError('주보·표지·템플릿 등 찬양 이외의 원본은 연결할 수 없습니다.')
        content = self._download(item)
        # WorkStore stores the bytes under SHA-256 and updates only this one
        # attachment; no song-catalog review or copyright permission is inferred.
        result = self.store.attach(day, service, slot, filename, content)
        if result['conversion_status'] == 'failed':
            return dict(result, source='onedrive', imported=True, ready_for_ppt=False)
        return dict(result, source='onedrive', imported=True, ready_for_ppt=True)

    @staticmethod
    def filename_metadata(filename):
        import unicodedata
        stem=unicodedata.normalize('NFKC',Path(filename).stem)
        stem=re.sub(r'_[a-f0-9]{64}$','',stem)
        edition='new' if '새찬송가' in stem else 'old' if '구찬송가' in stem else None
        numbered=re.search(r'(?:^|찬송가\s*)(\d{1,3})\s*장',stem)
        if numbered:
            if not edition:return None
            title=stem[numbered.end():].strip(' _.-')
            title=re.split(r'[_]?(?:새찬송가|구찬송가|악보|PPT)',title,flags=re.I)[0].strip(' _.-')
            if not title:return None
            return {'title':title,'edition':edition,'number':int(numbered[1]),'aliases':[]}
        if re.match(r'^\d',stem):return None
        title=stem.split('_')[0].strip()
        if not title or len(title)>200:return None
        return {'title':title,'edition':None,'number':None,'aliases':[]}

    @staticmethod
    def filename_song(filename, songs):
        import unicodedata
        def normalized(value):
            return ''.join(c for c in unicodedata.normalize('NFKC',value).lower() if c.isalnum())
        stem = unicodedata.normalize('NFKC',Path(filename).stem)
        stem = re.sub(r'_[a-f0-9]{64}$','',stem)
        metadata=OneDrive.filename_metadata(filename)
        if metadata:
            candidates=[song for song in songs if (song.get('edition')==metadata['edition'] and song.get('number')==metadata['number']
                        and normalized(song['title'])==normalized(metadata['title'])) or
                        (not metadata['edition'] and normalized(metadata['title']) in [normalized(v) for v in [song['title'],*song.get('aliases',[])]])]
            if len(candidates)==1:return candidates[0]
        match = re.fullmatch(r'\s*(새찬송가|구찬송가|찬송가)?\s*(\d{1,3})(?:\s*장|[ _.-]+)(.*)',stem)
        if match:
            label,number,title = match.groups()
            edition = {'새찬송가':'new','구찬송가':'old'}.get(label)
            candidates = [song for song in songs if song.get('number') == int(number)
                          and (not edition or song.get('edition') == edition)]
            if title.strip():
                candidates = [song for song in candidates if normalized(title) in
                              [normalized(v) for v in [song['title'],*song.get('aliases',[])]]]
            # A bare number never decides old/new hymnal on its own.
            if not edition and not title.strip():
                return None
        else:
            candidates = [song for song in songs if normalized(stem) in
                          [normalized(v) for v in [song['title'],*song.get('aliases',[])]]]
        return candidates[0] if len(candidates)==1 else None

    def auto_connect(self):
        from .original_roles import original_role, song_candidate, can_auto_register_hymn
        folder = self.selected('source')
        pending = [folder['id']]; seen=set();files=[]
        while pending:
            identifier=pending.pop()
            if identifier in seen:continue
            seen.add(identifier)
            if len(seen)>200:raise CloudError('원본 폴더가 너무 많습니다. 폴더 구성을 확인하세요.')
            for item in self.children(identifier):
                if 'folder' in item:pending.append(item['id'])
                elif 'file' in item and song_candidate(item.get('name','')):
                    files.append(item)
            if len(files)>4000:raise CloudError('원본이 너무 많습니다. 검색 범위를 줄여 주세요.')
        songs=self.store.songs(); groups={}; undecided=[]
        for item in files:
            song=self.filename_song(item['name'],songs)
            if not song:
                metadata=self.filename_metadata(item['name'])
                if can_auto_register_hymn(metadata, item['name']):
                    # Only named hymn scores create songs; other files require selection.
                    conflict=any((metadata['edition'] and v.get('edition')==metadata['edition'] and v.get('number')==metadata['number']) or v['title']==metadata['title'] for v in songs)
                    if not conflict:
                        song=self.store.register_song(metadata);songs.append(song)
            if song:groups.setdefault(song['id'],[]).append(item)
            else:undecided.append({'name':item['name'],'reason':'곡명·찬송가 종류 확인 필요'})
        result={'linked':0,'unchanged':0,'pending':0,'choices':undecided,'errors':[]}
        with self.store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS cloud_auto_sources (item_id TEXT PRIMARY KEY,song_id TEXT,stamp TEXT,digest TEXT)')
        for song_id,items in groups.items():
            if len(items)!=1:
                result['choices'].extend({'name':v['name'],'reason':'같은 곡의 원본이 여러 개 · 직접 선택'} for v in items)
                continue
            item=items[0];stamp=str(item.get('lastModifiedDateTime',''))+':'+str(item.get('size',''))
            with self.store.connect() as db:
                prior=db.execute('SELECT stamp,digest FROM cloud_auto_sources WHERE item_id=? AND song_id=?',(item['id'],song_id)).fetchone()
                registered=prior and db.execute('SELECT 1 FROM song_assets WHERE song_id=? AND digest=?',(song_id,prior[1])).fetchone()
            if prior and not registered and prior[0]==stamp:
                result['choices'].append({'name':item['name'],'reason':'삭제·교체된 원본 · 필요하면 직접 연결'})
                continue
            if prior and registered and prior[0]==stamp:
                result['unchanged']+=1;continue
            if result['linked']>=20:
                result['pending']+=1;continue
            try:
                imported=self.import_song(item['id'],song_id)
                with self.store.connect() as db:
                    db.execute('INSERT OR REPLACE INTO cloud_auto_sources VALUES (?,?,?,?)',(item['id'],song_id,stamp,imported['digest']))
                result['linked']+=1
            except CloudError as error:result['errors'].append({'name':item['name'],'reason':str(error)})
        return result

    def team_output_folder(self, day, service, kind):
        role = self.shared_archive_role(service, kind)
        with self.lock:
            target = (self._read().get('shared_archives') or {}).get(role)
        if not target:
            raise CloudError('예배별 팀 공유 폴더를 먼저 연결하세요.')
        folder = self.resolve_archive_output_folder(target, day, service, kind)
        return {**folder, 'shared_role': role}

    def resolve_archive_output_folder(self, folder, day, service, kind):
        """Find the EXISTING year folder inside the shared Sunday PPT area.

        The linked permission root remains '01.주일예배'; a shared folder
        owner may keep yearly PPT files under 01.예배 PPT/2026년, etc.
        Never create or move folders as part of selecting a destination.
        """
        if (service, kind) != ('sunday', 'ppt') or not folder.get('drive_id') or folder.get('name') != '01.주일예배':
            return folder
        if not isinstance(day,str) or not re.fullmatch(r'20[0-9]{2}-[0-9]{2}-[0-9]{2}',day):
            raise CloudError('주일 PPT 저장 연도를 확인할 예배 날짜가 필요합니다.')
        year_folder = day[:4]+'년'
        result=dict(folder)
        for segment in ('01.예배 PPT',year_folder):
            entries=self.children(result['id'],drive_id=folder['drive_id'])
            candidates=[entry for entry in entries if entry.get('name') == segment]
            if len(candidates)!=1 or 'folder' not in candidates[0] or not candidates[0].get('id'):
                raise CloudError('주일 PPT 저장 폴더를 찾지 못했습니다: 01.주일예배/01.예배 PPT/'+year_folder+
                                 ' · 기존 공유폴더 구조를 확인하세요. 새 폴더는 자동 생성하지 않습니다.')
            result={'id':candidates[0]['id'],'name':candidates[0]['name'],
                    'drive_id':folder['drive_id'],'folder':{}}
        return result

    def verify_archive_target(self, service, kind, mode=None, day=None):
        """Non-mutating Graph probe for the currently selected output folder.

        Confirms metadata and folder enumeration only; it cannot guarantee
        that Microsoft will permit a write until an approved file is uploaded.
        """
        target=self.archive_destination(service,kind,mode)
        if day is not None:
            target=self.resolve_archive_output_folder(target,day,service,kind)
        try:
            if target.get('drive_id'):
                base='/drives/'+valid_id(target['drive_id'])+'/items/'+valid_id(target['id'])
            else:
                base='/me/drive/items/'+valid_id(target['id'])
            item=self.graph(base)
            if 'folder' not in item:
                raise CloudError('완료본 저장 대상이 폴더가 아닙니다.')
            self.graph(base+'/children?$top=1')
        except CloudError as exc:
            raise CloudError('저장소 접근 점검 실패: '+str(exc)) from None
        return {'target':target['name'],'folder_readable':True,
                'write_verified':False,
                'message':'대상 폴더 조회 성공 · 쓰기 권한은 실제 검수 완료 파일 업로드로 확인합니다.'}

    @staticmethod
    def _safe_onedrive_url(value):
        """Only return official Microsoft HTTPS links to the authenticated UI."""
        if not isinstance(value,str) or len(value)>4096:
            return None
        try:
            parts=urlsplit(value)
            host=(parts.hostname or '').lower()
            domains=('onedrive.live.com','1drv.ms','1drv.com','sharepoint.com')
            if (parts.scheme!='https' or parts.username or parts.password
                    or parts.port not in (None,443)
                    or not any(host==domain or host.endswith('.'+domain) for domain in domains)):
                return None
        except ValueError:
            return None
        return value

    def _find_exact_shared_file(self, folder, item_id, expected_name, expected_size):
        """Read the target folder itself, not just the PUT success payload."""
        base='/drives/'+valid_id(folder['drive_id'])+'/items/'
        item=self.graph(base+valid_id(item_id))
        parent=item.get('parentReference') or {}
        if (item.get('id')!=item_id or item.get('name')!=expected_name
                or item.get('size')!=expected_size or 'file' not in item):
            raise CloudError('Microsoft의 파일 조회 결과가 생성본과 일치하지 않습니다. 보관 완료로 처리하지 않습니다.')
        if (parent.get('driveId')!=folder['drive_id'] or parent.get('id')!=folder['id']):
            raise CloudError('업로드 응답의 실제 저장 위치가 선택한 공유폴더와 다릅니다. 보관 완료로 처리하지 않습니다.')
        entries=self.children(folder['id'],drive_id=folder['drive_id'])
        if not any(entry.get('id')==item_id and entry.get('name')==expected_name
                   and entry.get('size')==expected_size and 'file' in entry
                   for entry in entries):
            raise CloudError('Microsoft가 파일을 반환했지만 선택한 공유폴더 목록에는 없습니다. 보관 완료로 처리하지 않습니다.')
        return item

    def _check_approved_bytes(self, path, output, actual):
        try:
            generated = expected_digest(self.store, path)
            check_digest(actual, generated)
            if generated is not None or 'reviewedSha256' in output:
                if output.get('reviewedFileId') != path.stem or output.get('reviewedSha256') != actual:
                    raise ArtifactChanged()
        except ArtifactChanged as exc:
            raise CloudError(str(exc)) from exc

    def verify_saved_archive(self, day, service, kind):
        """Check a previously claimed upload; no write or upload is performed."""
        self.store.validate(day,service)
        if kind not in ('ppt','pdf') or (kind=='pdf' and service!='sunday'):
            raise CloudError('확인할 완료본 종류를 확인하세요.')
        current=self.store.get(day,service)['data']
        output=current.get('outputs',{}).get(kind,{})
        identifier=output.get('fileId','')
        if not re.fullmatch('[a-f0-9]{32}',identifier) or not output.get('complete'):
            raise CloudError('검수 완료된 결과물이 없습니다.')
        extension='pdf' if kind=='pdf' else 'pptx'
        filename=f'{day}_{service}_{kind}_{identifier}.{extension}'
        stored=Path(self.store.path).with_suffix('.generated')/(identifier+'.'+extension)
        if not stored.is_file():
            raise CloudError('서버에서 승인한 완료본 파일을 찾지 못했습니다.')
        size=stored.stat().st_size
        self._check_approved_bytes(stored, output, file_digest(stored))
        mode=current.get('fridayMode','zoom') if service=='friday' else None
        folder=self.resolve_archive_output_folder(
            self.archive_destination(service,kind,mode),day,service,kind)
        if not folder.get('drive_id'):
            raise CloudError('미디어팀 공유 완료본 폴더가 아직 지정되지 않았습니다.')
        folder_base='/drives/'+valid_id(folder['drive_id'])+'/items/'+valid_id(folder['id'])
        folder_info=self.graph(folder_base)
        folder_link=self._safe_onedrive_url(folder_info.get('webUrl'))
        remote=output.get('cloudItem') or {}
        remote_id=remote.get('id')
        if not remote_id:
            return {'verified':False,'target':folder['name'],
                    'targetUrl':folder_link,'status':'no_record',
                    'message':'기존 OneDrive 업로드 기록이 없습니다. 공유폴더에서 아직 확인하지 못했습니다.'}
        if not isinstance(remote_id,str) or not re.fullmatch(r'[A-Za-z0-9!_.-]{1,200}',remote_id):
            raise CloudError('저장된 OneDrive 파일 ID가 올바르지 않습니다.')
        try:
            item=self._find_exact_shared_file(folder,remote_id,filename,size)
        except CloudError as exc:
            return {'verified':False,'target':folder['name'],
                    'targetUrl':folder_link,'status':'not_in_target',
                    'message':'기존 보관 완료 기록을 실제 공유폴더에서 검증하지 못했습니다: '+str(exc)}
        return {'verified':True,'target':folder['name'],'targetUrl':folder_link,
                'itemUrl':self._safe_onedrive_url(item.get('webUrl')),
                'status':'confirmed',
                'message':'공유폴더의 파일 ID·이름·크기·상위 폴더를 모두 다시 조회하여 확인했습니다.'}

    def archive_destination(self, service, kind, mode=None):
        """Use an explicit worship folder when chosen, otherwise existing hierarchy."""
        purpose = ('archive_wednesday' if service == 'wednesday' else
                   ('archive_friday_in_person' if mode == 'in_person' else 'archive_friday_zoom')
                   if service == 'friday' else
                   ('archive_sunday_pdf' if kind == 'pdf' else 'archive_sunday_ppt'))
        with self.lock:
            settings = self._read()
            targets = settings.get('shared_archives') or {}
            shared = settings.get('shared_archive')
            assigned = settings.get('folders', {}).get(purpose)
        if targets:
            role = self.shared_archive_role(service, kind)
            target = targets.get(role)
            if not target:
                raise CloudError('미디어팀 '+self.SHARED_DESTINATIONS[role]+' 공유폴더 링크가 미설정입니다. 설정에서 연결하세요.')
            # Do not create subfolders: these are already the church team's
            # real shared directories. Each one may have a different owner.
            return {'id':target['id'], 'name':target['name'],
                    'drive_id':target['drive_id'], 'folder':{}}
        if shared:
            folder = {'id':shared['id'], 'name':shared['name'],
                      'drive_id':shared['drive_id'], 'folder':{}}
            names = {'wednesday':['수요 예배'], 'friday':['금요 기도회'],
                     'sunday':['주일 예배', '주보' if kind == 'pdf' else '예배 PPT']}[service]
            for name in names:
                entries = [v for v in self.children(folder['id'], drive_id=shared['drive_id'])
                           if v.get('name') == name]
                if len(entries) > 1:
                    raise CloudError('공유폴더의 동일 이름 항목이 여러 개입니다. 보관 위치를 확인하세요.')
                if entries:
                    child = entries[0]
                    if 'folder' not in child:
                        raise CloudError(name+' 이름의 파일이 있습니다. 공유폴더를 확인하세요.')
                else:
                    child = self.graph('/drives/'+valid_id(shared['drive_id'])+'/items/'+valid_id(folder['id'])+'/children',
                                       method='POST',body={'name':name,'folder':{},'@microsoft.graph.conflictBehavior':'fail'})
                if 'folder' not in child or not child.get('id'):
                    raise CloudError('공유 OneDrive 완료본 하위 폴더를 확인하지 못했습니다.')
                folder = {'id':child['id'], 'name':child['name'],
                          'drive_id':shared['drive_id'], 'folder':{}}
            return folder
        if assigned:
            return assigned
        names = {'wednesday':['수요 예배'], 'friday':['금요 기도회'],
                 'sunday':['주일 예배', '주보' if kind == 'pdf' else '예배 PPT']}[service]
        folder = self.selected('archive')
        for name in names:
            matches = [v for v in self.children(folder['id']) if v.get('name') == name]
            if matches:
                child = matches[0]
                if 'folder' not in child:
                    raise CloudError(name + ' 이름의 파일이 있습니다. 폴더 이름을 확인하세요.')
            else:
                child = self.graph('/me/drive/items/'+valid_id(folder['id'])+'/children', method='POST',
                                   body={'name':name, 'folder':{}, '@microsoft.graph.conflictBehavior':'fail'})
            if 'folder' not in child or not child.get('id'):
                raise CloudError('완료본 하위 폴더를 확인하지 못했습니다.')
            folder = child
        return folder

    def archive(self, day, service, kind):
        self.store.validate(day,service)
        if kind not in ('ppt','pdf'):
            raise CloudError('파일 종류를 확인하세요.')
        current = self.store.get(day,service)
        output = current['data'].get('outputs',{}).get(kind,{})
        identifier = output.get('fileId','')
        if not output.get('complete') or output.get('changed') or not re.fullmatch('[a-f0-9]{32}',identifier):
            raise CloudError('최신 결과를 검수하고 제작 완료 표시한 후 보관하세요.')
        extension = 'pdf' if kind == 'pdf' else 'pptx'
        path = Path(self.store.path).with_suffix('.generated')/(identifier+'.'+extension)
        if not path.is_file() or not 0 < path.stat().st_size <= MAX_ARCHIVE_FILE:
            raise CloudError('완료 파일을 찾지 못했거나 512MB를 초과합니다.')
        # Upload may take minutes. A browser refresh/timeout must not start
        # a second upload of the same approved artifact while the first runs.
        with self._archive_guard:
            if identifier in self._archive_inflight:
                raise CloudError('이 완료본은 아직 OneDrive 업로드 중입니다. 완료될 때까지 기다린 뒤 대상 폴더를 확인하세요.')
            self._archive_inflight.add(identifier)
        self._archive_thread.file_id=identifier
        self._archive_thread.started=time.monotonic()
        try:
            return self._archive_once(day,service,kind,current,identifier,path)
        except CloudError as exc:
            self._archive_step('실패',error=str(exc))
            raise
        except Exception:
            self._archive_step('실패',error='OneDrive 전송 중 처리 오류가 발생했습니다.')
            raise
        finally:
            self._archive_thread.file_id=None
            with self._archive_guard:
                self._archive_inflight.discard(identifier)

    def _archive_once(self, day, service, kind, current, identifier, path):
        extension = 'pdf' if kind == 'pdf' else 'pptx'
        # Check and send the very same bytes, even when the path is replaced
        # while a remote folder lookup is in progress.
        output = current['data']['outputs'][kind]
        content = path.read_bytes()
        self._check_approved_bytes(path, output, hashlib.sha256(content).hexdigest())
        size = len(content)
        self._archive_step('공유폴더 저장 경로 확인 중')
        folder = (self.archive_destination(service, kind, 'in_person')
                  if service == 'friday' and current['data'].get('fridayMode') == 'in_person'
                  else self.archive_destination(service, kind))
        folder=self.resolve_archive_output_folder(folder,day,service,kind)
        name = f'{day}_{service}_{kind}_{identifier}.{extension}'
        self._archive_step('Microsoft OneDrive 업로드 요청 중',0)
        if folder.get('drive_id'):
            item = self.upload_file(folder['id'],name,content,drive_id=folder['drive_id'])
        else:
            item = self.upload_file(folder['id'],name,content)
        del content
        self._archive_step('업로드 응답 수신 · 공유폴더 실제 위치 재검증 중',95)
        if folder.get('drive_id'):
            # Graph upload success may refer to a different location or a
            # same-size existing file. Verify ownership, parent, listing
            # and byte count before persisting a success flag.
            item_id=item.get('id','')
            if not isinstance(item_id,str) or not re.fullmatch(r'[A-Za-z0-9!_.-]{1,200}',item_id):
                raise CloudError('업로드 응답에 올바른 OneDrive 파일 ID가 없습니다.')
            verified=None
            for attempt in range(3):
                try:
                    verified=self._find_exact_shared_file(folder,item_id,name,size)
                    break
                except CloudError:
                    if attempt<2:
                        time.sleep(1+attempt)
                    else:
                        raise
            item=verified
        self._archive_step('실제 공유폴더 조회 검증 완료 · 상태 기록 중',100)
        latest = self.store.get(day,service)
        latest_output = latest['data'].get('outputs',{}).get(kind,{})
        if (latest_output.get('fileId') == identifier and latest['revision'] == current['revision']
                and latest_output.get('complete') and not latest_output.get('changed')):
            latest_output.update(archiveStatus='uploaded',cloudVerified=bool(folder.get('drive_id')),
                                 cloudItem=public_item(item))
            saved = self.store.save(day,service,latest['revision'],latest['data'])
        else:
            saved = latest
        with self.store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS cloud_archives (file_id TEXT PRIMARY KEY,day TEXT,service TEXT,kind TEXT,item TEXT)')
            db.execute('INSERT OR REPLACE INTO cloud_archives VALUES (?,?,?,?,?)',(identifier,day,service,kind,json.dumps(public_item(item))))
        self._archive_step('완료',100)
        return dict(item=public_item(item),work=saved,
                    verified=bool(folder.get('drive_id')),target=folder.get('name','기존 완료본 폴더'),
                    itemUrl=self._safe_onedrive_url(item.get('webUrl')))
