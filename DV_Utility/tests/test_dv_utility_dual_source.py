"""RT NAS + GCS dual-source tools: the NAS first, GCS only when the NAS fails; the source is shown.

setting.json value {"gcs": https manifest, "nas": sftp manifest}. No network: requests.get and
rtnas.fetch_url / verify_signed_json are replaced.
"""

import io
import json
import os
import zipfile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import requests  # noqa: E402

import dv_utility  # noqa: E402
import rtnas  # noqa: E402
import setting_menu  # noqa: E402

GCS = 'https://storage.googleapis.com/realtek-pccdcic-dv/Tool/tool_version.json'
NAS = 'sftp://rt-nas.realsil.com.cn/PC/DV_RT/DV_Utility/Tool/tool_version.json'
ENTRY = {'gcs': GCS, 'nas': NAS}
GCS_ZIP = 'https://storage.googleapis.com/realtek-pccdcic-dv/Tool/t.zip'
NAS_ZIP = 'sftp://rt-nas.realsil.com.cn/PC/DV_RT/DV_Utility/Tool/t.zip'


def _manifest(version, zip_url):
    return {'target_directory': 'Tool', 'current_version': 'version.json',
            'exe_name': 'app/app.exe', 'version': version, 'release_note': 'note',
            'update_info': [{'url': zip_url, 'overwrite': True, 'extract_to': 'target_directory',
                             'sha256': '0' * 64}]}


class _Resp:
    def __init__(self, body):
        self.text = json.dumps(body)

    def raise_for_status(self):
        pass


class _Store:
    def __init__(self, creds=('u', 'p')):
        self.creds = creds

    def load(self):
        return self.creds

    def clear(self):
        self.creds = None


def _inst(tmp_path, entry=ENTRY):
    inst = dv_utility.AutoUpdateGUI.__new__(dv_utility.AutoUpdateGUI)
    inst.signals = dv_utility.WorkerSignals()
    inst.sources = setting_menu.sources(entry)
    inst.target = inst.sources[0]
    inst.get_install_dir = lambda: str(tmp_path)
    inst.nas_store = _Store()
    rec = {'status': [], 'release': [], 'launched': []}
    inst.signals.update_status.connect(rec['status'].append)
    inst.signals.update_release.connect(lambda v, n: rec['release'].append(v))
    inst.start = lambda: rec['launched'].append(inst.target)
    return inst, rec


def _no_thread(monkeypatch):
    """Record the functions check_for_update / download_file hand to a thread instead of running them."""
    calls = []

    class _T:
        def __init__(self, target=None, daemon=None):
            self.target = target

        def start(self):
            calls.append(self.target.__name__)

    monkeypatch.setattr(dv_utility.threading, 'Thread', _T)
    return calls


def _gcs_down(*a, **k):
    raise requests.ConnectionError('storage.googleapis.com unreachable')


def _raise(exc):
    def _f(*a, **k):
        raise exc
    return _f


def _nas_serves(monkeypatch, manifest):
    monkeypatch.setattr(dv_utility.rtnas, 'fetch_url', lambda url, store=None: b'{}')
    monkeypatch.setattr(dv_utility.rtnas, 'verify_signed_json',
                        lambda body, expected_path=None: dict(manifest))


# -- setting.json --------------------------------------------------------------------------------

def _write(tmp_path, data):
    p = tmp_path / 'setting.json'
    p.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    return p


def test_menu_accepts_gcs_nas_pair_and_single_sources(tmp_path):
    data = {'雙來源': ENTRY, '只有 GCS': GCS, '只有 NAS': NAS, '只寫 nas': {'nas': NAS}}
    assert setting_menu.validate(_write(tmp_path, data)) == data


@pytest.mark.parametrize('entry', [
    {'gcs': NAS, 'nas': NAS},                       # gcs must be https
    {'gcs': GCS, 'nas': GCS},                       # nas must be the RT NAS
    {'gcs': GCS, 'nas': 'sftp://evil.example/Audio/v.json'},
    {'gcs': GCS, 'ftp': NAS},                       # unknown key
    {},
    [GCS, NAS],
])
def test_menu_rejects_bad_pairs(tmp_path, entry):
    with pytest.raises(ValueError):
        setting_menu.validate(_write(tmp_path, {'t': entry}))


def test_sources_order_is_nas_then_gcs():
    assert setting_menu.sources({'gcs': GCS, 'nas': NAS}) == [NAS, GCS]
    assert setting_menu.sources(GCS) == [GCS]
    assert setting_menu.source_label(GCS) == 'GCS' and setting_menu.source_label(NAS) == 'NAS'


# -- manifest ------------------------------------------------------------------------------------

def _nas_down(monkeypatch, exc=None):
    monkeypatch.setattr(dv_utility.rtnas, 'fetch_url',
                        _raise(exc or rtnas.RtnasError('cannot reach rt-nas: timed out')))


def test_nas_reachable_installs_from_the_nas_when_gcs_is_not_newer(tmp_path, monkeypatch):
    inst, rec = _inst(tmp_path)
    calls = _no_thread(monkeypatch)
    _nas_serves(monkeypatch, _manifest('2', NAS_ZIP))
    monkeypatch.setattr(dv_utility.requests, 'get', lambda url, timeout=None: _Resp(_manifest('2', GCS_ZIP)))

    inst.check_for_update()

    assert inst.target == NAS and calls == ['download_file']
    assert not any('改從 GCS' in s for s in rec['status'])
    assert inst.extract_info[0][0] == NAS_ZIP
    assert dv_utility.load_nas_manifest_cache(str(tmp_path), NAS)['exe_name'] == 'app/app.exe'


@pytest.mark.parametrize('exc', [rtnas.RtnasError('timed out'), rtnas.AuthError('no saved login'),
                                 rtnas.IntegrityError('manifest is not signed')])
def test_nas_failure_switches_to_gcs_and_says_so(tmp_path, monkeypatch, exc):
    inst, rec = _inst(tmp_path)
    calls = _no_thread(monkeypatch)
    _nas_down(monkeypatch, exc)
    monkeypatch.setattr(dv_utility.requests, 'get',
                        lambda url, timeout=None: _Resp(_manifest('2', GCS_ZIP)))

    inst.check_for_update()

    assert inst.target == GCS and calls == ['download_file']
    assert any('公司 RT NAS 無法連線, 改從 GCS' in s for s in rec['status'])
    assert inst.extract_info[0][0] == GCS_ZIP
    # a later NAS + GCS outage can still open the installed tool
    assert dv_utility.load_nas_manifest_cache(str(tmp_path), NAS)['exe_name'] == 'app/app.exe'


def test_rejected_saved_password_is_forgotten_on_fallback(tmp_path, monkeypatch):
    inst, _ = _inst(tmp_path)
    _no_thread(monkeypatch)
    _nas_down(monkeypatch, rtnas.AuthError('NAS login rejected'))
    monkeypatch.setattr(dv_utility.requests, 'get',
                        lambda url, timeout=None: _Resp(_manifest('2', GCS_ZIP)))

    inst.check_for_update()

    assert inst.target == GCS and inst.nas_store.load() is None


def test_gcs_only_tool_does_not_fall_back(tmp_path, monkeypatch):
    inst, rec = _inst(tmp_path, entry=GCS)
    _no_thread(monkeypatch)
    monkeypatch.setattr(dv_utility.requests, 'get', _gcs_down)
    monkeypatch.setattr(dv_utility.rtnas, 'fetch_url', lambda *a, **k: pytest.fail('no NAS source'))

    inst.check_for_update()

    assert inst.target == GCS
    assert any('請確認網路連線' in s for s in rec['status'])


def test_both_down_opens_the_installed_tool(tmp_path, monkeypatch):
    inst, rec = _inst(tmp_path)
    dv_utility.save_nas_manifest_cache(str(tmp_path), NAS, _manifest('1', NAS_ZIP))
    (tmp_path / 'Tool' / 'app').mkdir(parents=True)
    (tmp_path / 'Tool' / 'app' / 'app.exe').write_bytes(b'MZ')
    (tmp_path / 'Tool' / 'version.json').write_text(json.dumps({'version': '1'}), encoding='utf-8')
    monkeypatch.setattr(dv_utility.requests, 'get', _gcs_down)
    _nas_down(monkeypatch)

    inst.check_for_update()

    assert rec['launched'] == [GCS]
    assert any('公司 RT NAS 與 GCS 都無法連線' in r for r in rec['release'])


def test_both_down_without_install_names_both(tmp_path, monkeypatch):
    inst, rec = _inst(tmp_path)
    monkeypatch.setattr(dv_utility.requests, 'get', _gcs_down)
    _nas_down(monkeypatch)

    inst.check_for_update()

    assert rec['launched'] == []
    assert any('公司 RT NAS 與 GCS 都無法連線' in s for s in rec['status'])


def test_dual_tool_asks_for_the_nas_login_once(tmp_path, monkeypatch):
    inst, _ = _inst(tmp_path)
    inst.nas_store = _Store(creds=None)
    calls = _no_thread(monkeypatch)
    marker = tmp_path / 'rtnas' / 'declined'
    monkeypatch.setattr(dv_utility, '_NAS_DECLINED', marker)
    inst.check_work_dir = lambda: True
    inst.choose_work_dir = type('C', (), {'currentText': lambda self: str(tmp_path)})()
    asked = []
    inst.prompt_nas_login = lambda url=None, intro=None: asked.append(intro) or False

    assert inst.needs_nas_login()
    inst.ensure_work_dir()
    assert len(asked) == 1 and 'GCS' in asked[0]
    assert inst.target == GCS and marker.is_file() and calls == ['check_for_update']

    inst.target = inst.sources[0]          # next click
    inst.ensure_work_dir()
    assert len(asked) == 1 and inst.target == GCS


def test_dual_tool_login_ok_stays_on_the_nas(tmp_path, monkeypatch):
    inst, _ = _inst(tmp_path)
    inst.nas_store = _Store(creds=None)
    _no_thread(monkeypatch)
    monkeypatch.setattr(dv_utility, '_NAS_DECLINED', tmp_path / 'declined')
    inst.check_work_dir = lambda: True
    inst.choose_work_dir = type('C', (), {'currentText': lambda self: str(tmp_path)})()
    inst.prompt_nas_login = lambda url=None, intro=None: True

    inst.ensure_work_dir()
    assert inst.target == NAS and not (tmp_path / 'declined').exists()


# -- download ------------------------------------------------------------------------------------

def _download_inst(tmp_path, url):
    inst, rec = _inst(tmp_path)
    inst.extract_info = [(url, str(tmp_path / 'PCDV' / 'Tool'), True)]
    inst.sha_by_url = {}
    inst.update_required = True
    inst.newest_version_info = {'version': '2'}
    inst.set_current_version = lambda v: None
    return inst, rec


class _Stream:
    def __init__(self, payload):
        self.payload = payload
        self.headers = {'content-length': str(len(payload))}

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size=8192):
        yield self.payload

    def __enter__(self):
        return self

    def __exit__(self, *e):
        return False


def test_download_status_names_gcs(tmp_path, monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr('a.txt', b'A')
    inst, rec = _download_inst(tmp_path, GCS_ZIP)
    inst.target = GCS
    monkeypatch.setattr(dv_utility.requests, 'get', lambda *a, **k: _Stream(buf.getvalue()))
    monkeypatch.chdir(tmp_path)

    inst.download_file()

    assert '下載中 (來源: GCS) ...' in rec['status']
    assert rec['launched'] == [GCS]


@pytest.mark.parametrize('exc', [rtnas.RtnasError('reset'), rtnas.IntegrityError('sha'),
                                 rtnas.AuthError('rejected')])
def test_nas_zip_download_failure_restarts_from_gcs(tmp_path, monkeypatch, exc):
    inst, rec = _download_inst(tmp_path, NAS_ZIP)
    calls = _no_thread(monkeypatch)
    monkeypatch.setattr(dv_utility.rtnas, 'connect_url', _raise(exc))
    monkeypatch.chdir(tmp_path)

    inst.download_file()

    assert inst.target == GCS and calls == ['check_for_update']
    assert any('改從 GCS' in s for s in rec['status'])
    assert not any('下載失敗' in s or '驗證失敗' in s for s in rec['status'])


def test_gcs_zip_download_failure_is_final(tmp_path, monkeypatch):
    inst, rec = _download_inst(tmp_path, GCS_ZIP)
    inst.target = GCS
    calls = _no_thread(monkeypatch)
    monkeypatch.setattr(dv_utility.requests, 'get', _gcs_down)
    monkeypatch.chdir(tmp_path)

    inst.download_file()

    assert inst.target == GCS and calls == []
    assert any('下載失敗' in s for s in rec['status'])


def test_release_label_names_the_source(tmp_path):
    inst = dv_utility.AutoUpdateGUI.__new__(dv_utility.AutoUpdateGUI)
    inst.signals = dv_utility.WorkerSignals()
    got = []
    inst.signals.update_release.connect(lambda v, n: got.append(v))
    inst.newest_version_info = {'version': '2'}
    inst.release_note = ''
    inst.target_directory = str(tmp_path)
    inst.exe_name = 'missing.exe'
    inst.work_dir = str(tmp_path)
    inst.tool_history = 'Tool'
    inst.target = NAS
    inst.start()
    assert got[0] == '當前版本 2 (來源: NAS)'


# -- the NAS has nothing newer: GCS is asked too (a skipped / failed NAS upload) -----------------

def _installed(tmp_path, version):
    (tmp_path / 'Tool').mkdir(exist_ok=True)
    (tmp_path / 'Tool' / 'version.json').write_text(json.dumps({'version': version}))


def test_nas_not_newer_takes_newer_release_from_gcs(tmp_path, monkeypatch):
    inst, rec = _inst(tmp_path)
    calls = _no_thread(monkeypatch)
    _installed(tmp_path, '2026-12-01-000')
    _nas_serves(monkeypatch, _manifest('2026-12-01-000', NAS_ZIP))
    monkeypatch.setattr(dv_utility.requests, 'get',
                        lambda url, timeout=None: _Resp(_manifest('2026-12-02-000', GCS_ZIP)))

    inst.check_for_update()

    assert inst.target == GCS and calls == ['download_file']
    assert inst.update_required is True
    assert inst.newest_version_info['version'] == '2026-12-02-000'
    assert inst.extract_info[0][0] == GCS_ZIP


def test_nas_not_newer_never_steps_back_to_older_gcs(tmp_path, monkeypatch):
    inst, rec = _inst(tmp_path)
    _no_thread(monkeypatch)
    _installed(tmp_path, '2026-12-02-000')
    _nas_serves(monkeypatch, _manifest('2026-12-02-000', NAS_ZIP))
    monkeypatch.setattr(dv_utility.requests, 'get',
                        lambda url, timeout=None: _Resp(_manifest('2026-12-01-000', GCS_ZIP)))

    inst.check_for_update()

    assert inst.target == NAS and inst.update_required is False
    assert inst.newest_version_info['version'] == '2026-12-02-000'


def test_nas_not_newer_and_gcs_down_keeps_the_nas_answer(tmp_path, monkeypatch):
    inst, rec = _inst(tmp_path)
    calls = _no_thread(monkeypatch)
    _installed(tmp_path, '2026-12-02-000')
    _nas_serves(monkeypatch, _manifest('2026-12-02-000', NAS_ZIP))
    monkeypatch.setattr(dv_utility.requests, 'get', _gcs_down)

    inst.check_for_update()

    assert inst.target == NAS and inst.update_required is False and calls == ['download_file']


def test_nas_newer_than_installed_does_not_ask_gcs(tmp_path, monkeypatch):
    inst, rec = _inst(tmp_path)
    _no_thread(monkeypatch)
    _installed(tmp_path, '2026-12-01-000')
    _nas_serves(monkeypatch, _manifest('2026-12-02-000', NAS_ZIP))
    monkeypatch.setattr(dv_utility.requests, 'get', lambda *a, **k: pytest.fail('GCS asked'))

    inst.check_for_update()

    assert inst.target == NAS and inst.update_required is True


@pytest.fixture(autouse=True)
def _gcs_not_marked_down(monkeypatch):
    monkeypatch.setattr(dv_utility, '_gcs_down_until', 0.0)


def test_fresh_install_takes_newer_release_from_gcs_with_one_fetch(tmp_path, monkeypatch):
    inst, rec = _inst(tmp_path)
    _no_thread(monkeypatch)
    _nas_serves(monkeypatch, _manifest('2026-12-01-000', NAS_ZIP))
    gets = []

    def get(url, timeout=None):
        gets.append((url, timeout))
        return _Resp(_manifest('2026-12-02-000', GCS_ZIP))
    monkeypatch.setattr(dv_utility.requests, 'get', get)

    inst.check_for_update()

    assert inst.target == GCS and inst.extract_info[0][0] == GCS_ZIP
    assert gets == [(GCS, dv_utility._GCS_CHECK_TIMEOUT)]


def test_gcs_failure_is_not_retried_at_the_next_launch(tmp_path, monkeypatch):
    _installed(tmp_path, '2026-12-02-000')
    _nas_serves(monkeypatch, _manifest('2026-12-02-000', NAS_ZIP))
    gets = []

    def down(url, timeout=None):
        gets.append(url)
        raise requests.ConnectionError('blocked')
    monkeypatch.setattr(dv_utility.requests, 'get', down)
    _no_thread(monkeypatch)
    for _ in range(2):
        inst, rec = _inst(tmp_path)
        inst.check_for_update()
        assert inst.target == NAS and inst.update_required is False
    assert gets == [GCS]
