"""Bounded, verified OneDrive transfers; never replace an existing output."""
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests

from ..web.original.onedrive import CloudError, valid_id
from ..web.artifact_integrity import file_digest as digest_file

LIMIT = 512 * 1024 * 1024
CHUNK = 5 * 1024 * 1024


def download_verified(cloud, record, target, purpose='archive'):
    size = record['size']
    if type(size) is not int or not 0 < size <= LIMIT:
        raise CloudError('파일 크기를 확인하세요.')
    if purpose == 'archive' and record.get('shared_role'):
        item = cloud.shared_archive_item(record['item_id'], record['shared_role'])
        allowed = item.get('parentReference', {}).get('id') == record['parent_id']
    else:
        item = cloud.item(record['item_id'])
        allowed = cloud.within(item, cloud.selected(purpose))
    if ('file' not in item or item.get('size') != size
            or item.get('parentReference', {}).get('driveId') != record['drive_id']
            or not allowed):
        raise CloudError('보관 파일의 위치·크기가 변경됐습니다.')
    # Graph returns a short-lived Microsoft download URL; never persist it.
    url = item.get('@microsoft.graph.downloadUrl', '')
    parts = urlsplit(url)
    if (parts.scheme != 'https' or parts.username or parts.password
            or parts.port not in (None, 443) or not any(
                parts.hostname == d or (parts.hostname or '').endswith('.' + d)
                for d in ('1drv.com', 'onedrive.com', 'sharepoint.com', 'microsoftpersonalcontent.com'))):
        raise CloudError('Microsoft 다운로드 주소를 확인하지 못했습니다.')
    target = Path(target)
    if target.exists():
        raise FileExistsError('Download destination already exists')
    total = 0
    try:
        with cloud.http.get(url, stream=True, timeout=(10, 120), allow_redirects=False) as response:
            if response.status_code != 200:
                raise CloudError('보관 파일 다운로드에 실패했습니다.')
            with target.open('xb') as stream:
                for chunk in response.iter_content(1024 * 1024):
                    total += len(chunk)
                    if total > size:
                        raise CloudError('보관 파일 크기가 일치하지 않습니다.')
                    stream.write(chunk)
        if total != size or digest_file(target) != record['digest']:
            raise CloudError('보관 파일 검증에 실패했습니다.')
    except Exception:
        target.unlink(missing_ok=True)
        raise CloudError('보관 파일을 안전하게 내려받지 못했습니다.') from None
    return target


def upload_verified(cloud, path, folder, name, purpose='archive', checkpoint=lambda: None, *, expected_sha256=None):
    path = Path(path)
    size = path.stat().st_size
    if not 0 < size <= LIMIT or Path(name).name != name or '\\' in name:
        raise CloudError('업로드 파일명·크기를 확인하세요.')
    checkpoint()
    digest = digest_file(path)
    if expected_sha256 is not None and digest != expected_sha256:
        raise CloudError('제작 후 파일 내용이 변경되어 업로드하지 않았습니다. 다시 제작해 주세요.')
    shared = purpose == 'archive' and bool(folder.get('drive_id'))
    drive = '/drives/' + valid_id(folder['drive_id']) if shared else '/me/drive'
    session = cloud.graph(drive + '/items/' + valid_id(folder['id']) + ':/'
                          + quote(name, safe='') + ':/createUploadSession', method='POST',
                          body={'item': {'@microsoft.graph.conflictBehavior': 'fail', 'name': name}})
    url = session.get('uploadUrl', '')
    parts = urlsplit(url)
    if (parts.scheme != 'https' or parts.username or parts.password or parts.port not in (None, 443)
            or not any(parts.hostname == d or (parts.hostname or '').endswith('.' + d)
                       for d in ('1drv.com', 'onedrive.com', 'sharepoint.com', 'microsoftpersonalcontent.com'))):
        raise CloudError('Microsoft 업로드 주소를 확인하지 못했습니다.')
    item = None
    with path.open('rb') as stream:
        for start in range(0, size, CHUNK):
            checkpoint()
            chunk = stream.read(CHUNK)
            try:
                response = cloud.http.put(url, data=chunk, timeout=(10, 120), allow_redirects=False,
                    headers={'Content-Range': f'bytes {start}-{start + len(chunk) - 1}/{size}'})
                if response.status_code in (200, 201) and start + len(chunk) == size:
                    item = response.json()
                elif response.status_code != 202 or start + len(chunk) == size:
                    raise CloudError('업로드 완료를 확인하지 못했습니다.')
            except (requests.RequestException, ValueError):
                raise CloudError('파일 업로드 결과를 확인하지 못했습니다.') from None
    if not isinstance(item, dict) or item.get('size') != size:
        raise CloudError('업로드 완료 파일의 크기를 확인하세요.')
    record = {'item_id': item['id'], 'drive_id': item['parentReference']['driveId'],
              'size': size, 'digest': digest, 'filename': name}
    if shared:
        if (record['drive_id'] != folder['drive_id'] or item['parentReference'].get('id') != folder['id']
                or item.get('name') != name):
            raise CloudError('업로드한 파일의 공유 폴더 또는 이름이 다릅니다.')
        record.update(shared_role=folder['shared_role'], parent_id=folder['id'])
    checkpoint()
    verified = path.with_name(path.name + '.verified')
    try:
        download_verified(cloud, record, verified, purpose)
    finally:
        verified.unlink(missing_ok=True)
    return record
