"""DV_Utility self-update: the signed RT NAS version.json first, the GCS one only when the NAS fails.

No network: requests.get, rtnas.fetch_url and the NAS download are replaced.
"""

import hashlib
import io
import json
import zipfile

import pytest
import requests

import dv_updater
import rtnas
import update_check as uc

GCS_ZIP = uc.GCS_ZIP_PREFIX + 'DV_Utility.zip'
NAS_ZIP = 'sftp://rt-nas.realsil.com.cn/PC/DV_RT/DV_Utility/DVUtility/DV_Utility.zip'


class _Resp:
    def __init__(self, body=None, payload=b'', status=200):
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.payload = payload
        self.status = status
        self.headers = {'content-length': str(len(payload))}

    def raise_for_status(self):
        if self.status >= 400:
            raise requests.HTTPError(f'{self.status}')

    def iter_content(self, chunk_size=8192):
        yield self.payload

    def __enter__(self):
        return self

    def __exit__(self, *e):
        return False


def _gcs_manifest(**over):
    data = {'version': 'v20261201', 'zip_url': GCS_ZIP, 'sha256': 'abc', 'size': 1}
    data.update(over)
    return data


def _gcs_down(*a, **k):
    raise requests.ConnectionError('storage.googleapis.com unreachable')


def _signed_nas(monkeypatch, **over):
    private, public = rtnas.generate_signing_key()
    monkeypatch.setattr(rtnas, 'TRUSTED_RELEASE_KEYS', (public,))
    data = {'version': 'v20261201', 'zip_url': NAS_ZIP, 'sha256': 'abc', 'size': 1,
            'nas_path': rtnas.parse_sftp_url(uc.VERSION_URL)[2]}
    data.update(over)
    return json.dumps(rtnas.sign_manifest(data, private)).encode('utf-8')


# -- update_check ----------------------------------------------------------------------------

def _nas_down(*a, **k):
    raise rtnas.RtnasError('cannot reach rt-nas.realsil.com.cn:22: timed out')


def _no_login(*a, **k):
    raise rtnas.AuthError('no saved RT NAS credentials')


def test_gcs_asked_with_a_short_timeout_while_the_nas_answers(monkeypatch):
    raw = _signed_nas(monkeypatch)
    seen = []

    def get(url, timeout=None):
        seen.append(timeout)
        return _Resp(_gcs_manifest())
    info = uc.fetch_manifest(fetch=lambda u, store=None: raw, get=get)
    assert info['source'] == 'NAS' and info['zip_url'] == NAS_ZIP
    assert seen == [uc._GCS_SECOND_TIMEOUT]


def test_nas_not_newer_takes_newer_gcs_release_and_keeps_the_nas_one(monkeypatch):
    raw = _signed_nas(monkeypatch)
    info = uc.fetch_manifest(fetch=lambda u, store=None: raw,
                             get=lambda *a, **k: _Resp(_gcs_manifest(version='v20261203')))
    assert info['source'] == 'GCS' and info['version'] == 'v20261203'
    assert info['nas_fallback']['source'] == 'NAS' and info['nas_fallback']['version'] == 'v20261201'


@pytest.mark.parametrize('get', [lambda *a, **k: _Resp(_gcs_manifest(version='v20261130')),
                                 lambda *a, **k: _Resp(_gcs_manifest()),
                                 _gcs_down])
def test_nas_answer_stands_when_gcs_older_same_or_down(monkeypatch, get):
    raw = _signed_nas(monkeypatch)
    info = uc.fetch_manifest(fetch=lambda u, store=None: raw, get=get)
    assert info['source'] == 'NAS' and info['version'] == 'v20261201'


def test_banner_and_updater_pick_the_same_release(monkeypatch):
    """installed 1130, NAS 1201, GCS 1203: the banner offers 1203 and the updater fetches 1203."""
    raw = _signed_nas(monkeypatch)
    monkeypatch.setattr(uc, '_is_packaged', lambda: True)
    get = lambda *a, **k: _Resp(_gcs_manifest(version='v20261203'))
    offer = uc.check_for_update('v20261130', fetch=lambda u, store=None: raw, get=get)
    assert offer['version'] == uc.fetch_manifest(fetch=lambda u, store=None: raw, get=get)['version'] == 'v20261203'


def test_check_for_update_offers_gcs_release_missing_on_nas(monkeypatch):
    raw = _signed_nas(monkeypatch)
    monkeypatch.setattr(uc, '_is_packaged', lambda: True)
    info = uc.check_for_update('v20261201', fetch=lambda u, store=None: raw,
                               get=lambda *a, **k: _Resp(_gcs_manifest(version='v20261203')))
    assert info['source'] == 'GCS' and info['version'] == 'v20261203'


@pytest.mark.parametrize('nas', [_nas_down, _no_login])
def test_nas_failure_falls_back_to_gcs(nas):
    seen, fell = [], []

    def get(url, timeout=None):
        seen.append(url)
        return _Resp(_gcs_manifest())

    info = uc.fetch_manifest(fetch=nas, get=get, on_fallback=fell.append)
    assert info['source'] == 'GCS' and info['zip_url'] == GCS_ZIP
    assert seen == [uc.GCS_VERSION_URL] and isinstance(fell[0], rtnas.RtnasError)


@pytest.mark.parametrize('raw', [
    b'not json',
    json.dumps({'version': 'v20261201', 'zip_url': NAS_ZIP, 'sha256': 'abc'}).encode(),   # unsigned
])
def test_bad_nas_manifest_falls_back_to_gcs(raw):
    info = uc.fetch_manifest(fetch=lambda u, store=None: raw,
                             get=lambda *a, **k: _Resp(_gcs_manifest()))
    assert info['source'] == 'GCS'


@pytest.mark.parametrize('resp', [
    _Resp(_gcs_manifest(), status=404),
    _Resp('not json'),
    _Resp(_gcs_manifest(zip_url='https://evil.example/DV_Utility.zip')),
    _Resp(_gcs_manifest(zip_url=NAS_ZIP)),
    _Resp(_gcs_manifest(sha256='')),
])
def test_bad_gcs_manifest_is_refused(resp):
    with pytest.raises(Exception):
        uc.fetch_manifest(fetch=_nas_down, get=lambda *a, **k: resp)


def test_both_down_without_nas_login_raises_auth_error(monkeypatch):
    monkeypatch.setattr(uc, '_is_packaged', lambda: True)
    with pytest.raises(rtnas.AuthError):
        uc.check_for_update('v20261101', fetch=_no_login, get=_gcs_down)


def test_both_down_raises_the_gcs_error_when_the_nas_did_not_answer(monkeypatch):
    monkeypatch.setattr(uc, '_is_packaged', lambda: True)
    with pytest.raises(requests.ConnectionError):
        uc.check_for_update('v20261101', fetch=_nas_down, get=_gcs_down)


def test_no_nas_login_still_updates_from_gcs(monkeypatch):
    monkeypatch.setattr(uc, '_is_packaged', lambda: True)
    info = uc.check_for_update('v20261101', fetch=_no_login,
                               get=lambda *a, **k: _Resp(_gcs_manifest()))
    assert info['version'] == 'v20261201' and info['source'] == 'GCS'


# -- dv_updater ------------------------------------------------------------------------------

def _zip_payload():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('DV_Utility.exe', b'NEW-EXE')
    return buf.getvalue()


def test_download_zip_from_gcs_checks_sha(tmp_path):
    payload = _zip_payload()
    good = hashlib.sha256(payload).hexdigest()
    dest = tmp_path / 'part'
    dv_updater.download_zip({'zip_url': GCS_ZIP, 'sha256': good}, str(dest),
                            get=lambda *a, **k: _Resp(payload=payload))
    assert dest.read_bytes() == payload

    with pytest.raises(rtnas.IntegrityError):
        dv_updater.download_zip({'zip_url': GCS_ZIP, 'sha256': '0' * 64}, str(dest),
                                get=lambda *a, **k: _Resp(payload=payload))
    assert not dest.exists()


def test_run_update_shows_nas_source(tmp_path):
    target = tmp_path / 'DV_Utility.exe'
    target.write_bytes(b'OLD')
    statuses = []

    def download(info, dest, progress_cb=None):
        with open(dest, 'wb') as f:
            f.write(_zip_payload())

    v = dv_updater.run_update(str(target), statuses.append, lambda d, t: None,
                              fetch_manifest=lambda **k: {'version': 'v20261201', 'zip_url': NAS_ZIP,
                                                          'sha256': 'abc', 'source': 'NAS'},
                              download=download)
    assert v == 'v20261201' and target.read_bytes() == b'NEW-EXE'
    assert any('來源: NAS' in s for s in statuses)


@pytest.mark.parametrize('err', [rtnas.RtnasError('reset'), rtnas.IntegrityError('sha'), OSError('eof')])
def test_run_update_nas_download_failure_retries_from_gcs(tmp_path, err):
    target = tmp_path / 'DV_Utility.exe'
    target.write_bytes(b'OLD')
    statuses, urls = [], []
    nas_info = {'version': 'v20261201', 'zip_url': NAS_ZIP, 'sha256': 'abc', 'source': 'NAS'}

    def download(info, dest, progress_cb=None):
        urls.append(info['zip_url'])
        if info['zip_url'] == NAS_ZIP:
            with open(dest, 'wb') as f:
                f.write(b'half')
            raise err
        with open(dest, 'wb') as f:
            f.write(_zip_payload())

    v = dv_updater.run_update(str(target), statuses.append, lambda d, t: None,
                              fetch_manifest=lambda **k: nas_info, download=download,
                              fetch_gcs_manifest=lambda: dict(_gcs_manifest(), source='GCS'))
    assert v == 'v20261201' and target.read_bytes() == b'NEW-EXE'
    assert urls == [NAS_ZIP, GCS_ZIP]
    assert any('改從 GCS' in s for s in statuses)
    assert any('來源: GCS' in s for s in statuses)


def test_run_update_gcs_download_failure_is_not_retried(tmp_path):
    target = tmp_path / 'DV_Utility.exe'
    target.write_bytes(b'OLD')

    def download(info, dest, progress_cb=None):
        raise requests.ConnectionError('reset')

    with pytest.raises(requests.ConnectionError):
        dv_updater.run_update(str(target), lambda s: None, lambda d, t: None,
                              fetch_manifest=lambda **k: _gcs_manifest(),
                              download=download,
                              fetch_gcs_manifest=lambda: pytest.fail('already on GCS'))
    assert target.read_bytes() == b'OLD'


def test_failure_message_names_both_sources():
    assert 'GCS 與公司 RT NAS' in dv_updater.failure_message(requests.ConnectionError('x'))


def test_run_update_gcs_pick_failing_installs_the_nas_release(tmp_path):
    """GCS was picked over a working NAS (newer), its zip fails: the NAS release still installs."""
    target = tmp_path / 'DV_Utility.exe'
    target.write_bytes(b'OLD')
    statuses, urls = [], []
    nas_info = {'version': 'v20261201', 'zip_url': NAS_ZIP, 'sha256': 'abc', 'source': 'NAS'}
    gcs_info = dict(_gcs_manifest(version='v20261203'), source='GCS', nas_fallback=nas_info)

    def download(info, dest, progress_cb=None):
        urls.append(info['zip_url'])
        if info['zip_url'] == GCS_ZIP:
            raise requests.ConnectionError('reset')
        with open(dest, 'wb') as f:
            f.write(_zip_payload())

    v = dv_updater.run_update(str(target), statuses.append, lambda d, t: None,
                              fetch_manifest=lambda **k: gcs_info, download=download,
                              fetch_gcs_manifest=lambda: pytest.fail('GCS manifest re-read'))
    assert v == 'v20261201' and target.read_bytes() == b'NEW-EXE'
    assert urls == [GCS_ZIP, NAS_ZIP]
    assert any('改從公司 RT NAS' in s for s in statuses)


# -- --zip-url for updaters from before 11-23 (https only) ------------------------------------

def test_nas_pick_carries_the_same_zip_on_gcs(monkeypatch):
    raw = _signed_nas(monkeypatch)
    info = uc.fetch_manifest(fetch=lambda u, store=None: raw, get=lambda *a, **k: _Resp(_gcs_manifest()))
    assert info['source'] == 'NAS' and info['gcs_zip_url'] == GCS_ZIP
    assert uc.legacy_zip_url(info) == GCS_ZIP


@pytest.mark.parametrize('get', [lambda *a, **k: _Resp(_gcs_manifest(sha256='other')),
                                 lambda *a, **k: _Resp(_gcs_manifest(version='v20261130')),
                                 _gcs_down])
def test_no_gcs_url_unless_the_gcs_zip_is_the_same(monkeypatch, get):
    raw = _signed_nas(monkeypatch)
    info = uc.fetch_manifest(fetch=lambda u, store=None: raw, get=get)
    assert 'gcs_zip_url' not in info
    assert uc.legacy_zip_url(info) == NAS_ZIP      # nothing better to give; a current updater ignores it


def test_legacy_zip_url_keeps_a_gcs_pick():
    assert uc.legacy_zip_url(_gcs_manifest()) == GCS_ZIP


def test_app_hands_the_legacy_url_to_the_updater():
    src = open(uc.__file__.replace('update_check.py', 'dv_utility.py'), encoding='utf-8').read()
    assert "legacy_url = update_check.legacy_zip_url(info)" in src and "'--zip-url', legacy_url," in src
    assert 'update_check.refresh_updater(get_bundled_path(update_check.UPDATER_NAME)' in src
