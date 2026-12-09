"""DV_Utility 更新檢查 (供主程式使用)。

只做「純 JSON 讀取 + 版本比對」——沒有下載 PE / 執行子程序等會被防毒判毒的行為。
真正的下載換裝重啟由獨立的 dv_updater.exe 負責; 唯一寫的 exe 是把主程式內建 (已簽章) 的
dv_updater.exe 換到磁碟上較舊的那顆 (refresh_updater)。
"""

import json
import os
import re
import shutil
import sys
import tempfile
import time

import requests

import rtnas

# 雙來源 (owner 2026-12-03): 先讀公司 RT NAS 上已簽章的 version.json, NAS 不通 (未存登入 / 逾時 /
# 內容不合格) 才讀 GCS 的那份。
# GCS: upload_to_gcs.py 上傳 (zip_url 指向 GCS); NAS: release_dv_utility.py --publish-nas 簽章上傳。
GCS_VERSION_URL = 'https://storage.googleapis.com/realtek-pccdcic-dv/DVUtility/version.json'
GCS_ZIP_PREFIX = 'https://storage.googleapis.com/realtek-pccdcic-dv/DVUtility/'
VERSION_URL = rtnas.build_sftp_url(rtnas.NAS_HOST, rtnas.NAS_RELEASE_ROOT + '/DVUtility/version.json')
NAS_VERSION_URL = VERSION_URL
_GCS_TIMEOUT = (5, 15)      # (connect, read) 秒
_GCS_SECOND_TIMEOUT = (2, 5)  # GCS asked only for a newer release while the NAS answered


def _version_key(v):
    """vYYYYMMDD[.N] -> (Y, M, D, N) tuple, 供大小比較 (避免字串序把 .10 判成 < .2)。"""
    m = re.match(r'v?(\d{4})(\d{2})(\d{2})(?:\.(\d+))?$', str(v))
    return (int(m[1]), int(m[2]), int(m[3]), int(m[4] or 0)) if m else (0, 0, 0, 0)


def is_newer(latest, current):
    """latest 是否比 current 新 (皆為 vYYYYMMDD[.N])。"""
    return _version_key(latest) > _version_key(current)


def _is_packaged():
    """是否為 Nuitka 打包後執行 (非 `python dv_utility.py` 開發模式)。"""
    return globals().get('__compiled__') is not None


def fetch_gcs_manifest(get=None, timeout=None):
    """從 GCS 讀 DV_Utility 的 version.json; 回傳 manifest dict (加上 source="GCS")。

    GCS bucket 只有發佈者能寫, 所以不驗簽章; 但 zip_url 必須在同一個 DVUtility/ 目錄、且帶 sha256,
    不符丟 rtnas.IntegrityError; 連不上 / HTTP 錯誤丟 requests 例外。
    """
    r = (get or requests.get)(GCS_VERSION_URL, timeout=timeout or _GCS_TIMEOUT)
    r.raise_for_status()
    info = json.loads(r.text)
    if not isinstance(info, dict):
        raise rtnas.IntegrityError('GCS version.json is not a JSON object')
    if not str(info.get('zip_url', '')).startswith(GCS_ZIP_PREFIX):
        raise rtnas.IntegrityError(f"GCS version.json zip_url is not under {GCS_ZIP_PREFIX}: "
                                   f"{info.get('zip_url')!r}")
    if not info.get('sha256'):
        raise rtnas.IntegrityError('GCS version.json has no sha256 for the zip')
    info['source'] = 'GCS'
    return info


def fetch_manifest(store=None, fetch=None, get=None, on_fallback=None):
    """The newest DV_Utility manifest: info["source"] = "NAS" or "GCS".

    The RT NAS first; on a NAS failure on_fallback(exc) is called (optional, for display / log)
    and GCS is read. When both fail, a missing / rejected NAS login (rtnas.AuthError) is raised
    (the main window then asks for the login), otherwise the GCS error.

    When the NAS answers, GCS is read as well (short timeout) and wins only with a newer
    version: a release whose NAS upload was skipped or failed still arrives, an older or
    unreachable GCS leaves the NAS answer (never a step back). The main window and dv_updater
    both call this, so the version the banner offers is the one that gets installed. A GCS
    pick carries the NAS manifest as info["nas_fallback"] for a failed GCS download.
    """
    try:
        nas = fetch_nas_manifest(store=store, fetch=fetch)
    except Exception as e:
        nas_error = e
        if on_fallback:
            on_fallback(e)
    else:
        try:
            gcs = fetch_gcs_manifest(get=get, timeout=_GCS_SECOND_TIMEOUT)
        except Exception:
            return nas
        if is_newer(gcs.get('version', ''), nas.get('version', '')):
            gcs['nas_fallback'] = nas
            return gcs
        if gcs.get('version') == nas.get('version') and gcs.get('sha256') == nas.get('sha256'):
            nas['gcs_zip_url'] = gcs['zip_url']     # same zip over https, see legacy_zip_url()
        return nas
    try:
        return fetch_gcs_manifest(get=get)
    except Exception:
        if isinstance(nas_error, rtnas.AuthError):
            raise nas_error
        raise


def fetch_nas_manifest(store=None, fetch=None):
    """從 NAS 讀 DV_Utility 的 version.json 並驗證; 回傳 manifest dict (加上 source="NAS")。

    NAS 人人可寫, 所以必須: 發佈者 Ed25519 簽章有效、簽進去的 nas_path = VERSION_URL 的路徑
    (防止別的簽章檔被搬過來)、zip_url 是 NAS 的 sftp:// 且帶 sha256。任一不符丟 rtnas 例外
    (未存 NAS 登入 = rtnas.AuthError)。
    """
    raw = (fetch or rtnas.fetch_url)(VERSION_URL, store=store)
    info = rtnas.verify_signed_json(raw, expected_path=rtnas.parse_sftp_url(VERSION_URL)[2])
    if not rtnas.is_sftp_url(info.get('zip_url')):
        raise rtnas.IntegrityError(f"version.json zip_url is not on the RT NAS: {info.get('zip_url')!r}")
    if not info.get('sha256'):
        raise rtnas.IntegrityError('version.json has no sha256 for the zip')
    info['source'] = 'NAS'
    return info


def check_for_update(current_version, store=None, fetch=None, get=None):
    """讀 version.json (fetch_manifest: NAS + GCS 較新者) 比對目前版本; 有更新回 info dict, 否則 None (含非打包)。

    GCS 也不通且未存 NAS 登入 / NAS 拒絕已存的密碼 -> 丟 rtnas.AuthError (主程式據此跳出登入視窗);
    其他錯誤 (兩邊都連不上 / 簽章不符 ...) 照常丟出。
    """
    if not _is_packaged():
        return None
    info = fetch_manifest(store=store, fetch=fetch, get=get)
    latest = info.get('version', '')
    if latest and is_newer(latest, current_version):
        return info
    return None


def check_latest_version(current_version, store=None, fetch=None, get=None):
    """同 check_for_update, 但任何錯誤 (含未登入) 都回 None。

    info = {"version","zip_url","sha256","size","release_note","source", ...}
    """
    try:
        return check_for_update(current_version, store=store, fetch=fetch, get=get)
    except Exception:
        return None


def launcher_exe():
    """使用者啟動的那顆 DV_Utility.exe 絕對路徑 (= 要被更新器替換的本體)。

    onefile 執行期 sys.executable 指向解壓快取, 非 launcher; 需用 __compiled__.original_argv0。
    非打包 / 抓不到合法 .exe -> None。
    """
    comp = globals().get('__compiled__')
    if comp is None:
        return None
    argv0 = getattr(comp, 'original_argv0', None) or sys.argv[0]
    if not argv0:
        return None
    path = os.path.realpath(os.path.abspath(argv0))
    return path if path.lower().endswith('.exe') else None


def legacy_zip_url(info):
    """The --zip-url to hand dv_updater.exe. A current updater ignores it and reads the manifest
    itself, but an updater from before 2026-11-23 downloads exactly this URL over https and fails
    on sftp:// ("No connection adapters"). Such an updater is never replaced by an update that
    only swaps DV_Utility.exe, so it would fail on every update: give it the GCS copy of the same
    zip (same version and sha256) whenever the release came from the RT NAS."""
    url = info.get('zip_url', '')
    if rtnas.is_sftp_url(url) and info.get('gcs_zip_url'):
        return info['gcs_zip_url']
    return url


UPDATER_NAME = 'dv_updater.exe'
UPDATER_BUNDLED_NAME = 'dv_updater.bin'   # inside DV_Utility.exe; not .exe, which Nuitka treats as a binary


def file_version(path):
    """Windows file version of an exe as a 4-tuple, (0, 0, 0, 0) when it has none or cannot be read."""
    try:
        import ctypes
        from ctypes import wintypes
        ver = ctypes.windll.version
        size = ver.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return (0, 0, 0, 0)
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(str(path), 0, size, buf):
            return (0, 0, 0, 0)
        ptr, n = ctypes.c_void_p(), wintypes.UINT()
        if not ver.VerQueryValueW(buf, '\\', ctypes.byref(ptr), ctypes.byref(n)) or not n.value:
            return (0, 0, 0, 0)
        ms, ls = ctypes.cast(ptr, ctypes.POINTER(wintypes.DWORD * 13)).contents[2:4]  # dwFileVersionMS/LS
        return (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
    except Exception:  # noqa: BLE001 - not Windows, not an exe, no version resource
        return (0, 0, 0, 0)


def _sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


_COPY_RE = re.compile(r'^dv_updater\.[A-Za-z0-9_.]+\.new$')   # refresh temp copies; no released build writes another dv_updater.*.new (checked 12-09)


def _remove_stale_copies(folder, max_age=600):
    """Remove temp copies a killed refresh left behind (older than max_age: not one being written)."""
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        if _COPY_RE.match(name):
            path = os.path.join(folder, name)
            try:
                if time.time() - os.path.getmtime(path) > max_age:
                    os.remove(path)
            except OSError:
                pass


def refresh_updater(bundled, exe=None, version_of=None, attempts=5, delay=1.0, log=None):
    """Replace the dv_updater.exe beside DV_Utility.exe with the copy built into this DV_Utility.exe
    when the one on disk is older (its file version; none = oldest); never a downgrade.

    An update swaps only DV_Utility.exe, so without this the updater stays whatever the first
    install brought, and an updater from before 2026-11-23 cannot download from the RT NAS
    (12-09: such an updater failed on every update). The copy is written beside the target,
    checked against the bundled file's sha256 (a temp name of its own), then moved over it, so a cut-off copy never becomes
    the updater. The updater that just relaunched DV_Utility may still hold its file for a moment:
    try a few times. Returns 'replaced', 'current', 'missing' (no bundled copy) or 'failed'."""
    version_of = version_of or file_version
    say = log or (lambda m: None)
    exe = exe or launcher_exe()
    if not exe or not bundled or not os.path.isfile(bundled):
        return 'missing'
    target = os.path.join(os.path.dirname(exe), UPDATER_NAME)
    folder = os.path.dirname(target)
    _remove_stale_copies(folder)
    if os.path.isfile(target) and version_of(target) >= version_of(bundled):
        return 'current'
    want = _sha256(bundled)
    err, tmp = None, None
    for i in range(attempts):
        try:
            fd, tmp = tempfile.mkstemp(prefix='dv_updater.', suffix='.new', dir=folder)
            os.close(fd)        # a name of its own: two DV_Utility starting together never share a copy
            shutil.copyfile(bundled, tmp)
            if _sha256(tmp) != want:
                raise OSError('copy does not match the bundled updater')
            os.replace(tmp, target)
            say(f'updater refreshed: {target} -> {".".join(map(str, version_of(target)))}')
            return 'replaced'
        except OSError as e:
            err = e
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            time.sleep(delay * (i + 1))
    say(f'updater refresh failed after {attempts} tries: {err!r}')
    return 'failed'


def cleanup_stale_backup():
    """刪除上次更新留下的 DV_Utility.exe.bak (best-effort; 打包執行且上次有更新過才有)。

    由主程式啟動時呼叫 —— 此時舊行程已退出、鎖已釋放, 刪得掉那顆 ~36MB 備份, 避免無限累積。
    刪一顆備份檔屬良性行為, 不影響主程式的 OPSWAT 乾淨度。
    """
    exe = launcher_exe()
    if not exe:
        return
    try:
        os.remove(exe + '.bak')
    except OSError:
        pass
