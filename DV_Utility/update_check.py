"""DV_Utility 更新檢查 (供主程式使用)。

只做「純 JSON 讀取 + 版本比對」——沒有下載 PE / 換檔 / 執行子程序等會被防毒判毒的行為。
真正的下載換裝重啟由獨立的 dv_updater.exe 負責。
"""

import json
import os
import re
import sys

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


def fetch_gcs_manifest(get=None):
    """從 GCS 讀 DV_Utility 的 version.json; 回傳 manifest dict (加上 source="GCS")。

    GCS bucket 只有發佈者能寫, 所以不驗簽章; 但 zip_url 必須在同一個 DVUtility/ 目錄、且帶 sha256,
    不符丟 rtnas.IntegrityError; 連不上 / HTTP 錯誤丟 requests 例外。
    """
    r = (get or requests.get)(GCS_VERSION_URL, timeout=_GCS_TIMEOUT)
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


def fetch_manifest(store=None, fetch=None, get=None, on_fallback=None, current=None):
    """先 NAS、不通 (或沒有較新版) 才 GCS: 回傳 manifest dict, info["source"] = "NAS" 或 "GCS"。

    NAS 失敗時呼叫 on_fallback(exc) (可選, 供顯示 / log), 再讀 GCS。兩邊都失敗: NAS 是因為
    沒有 / 被拒的登入 (rtnas.AuthError) 就丟它 (主程式據此請使用者登入), 否則丟 GCS 的例外。

    NAS 的版本不比 current 新 (current=None: 一律) 時也讀 GCS, GCS 較新就用 GCS — NAS 上傳
    被略過 / 失敗的 release 仍會送到; GCS 較舊或不通則維持 NAS 的答案 (不退版)。
    更新器 (dv_updater) 不傳 current, 因此與主程式提示的版本一致。
    """
    try:
        nas = fetch_nas_manifest(store=store, fetch=fetch)
    except Exception as e:
        nas_error = e
        if on_fallback:
            on_fallback(e)
    else:
        if current and is_newer(nas.get('version', ''), current):
            return nas
        try:
            gcs = fetch_gcs_manifest(get=get)
        except Exception:
            return nas
        return gcs if is_newer(gcs.get('version', ''), nas.get('version', '')) else nas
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
    """讀 version.json (先 NAS、不通或 NAS 沒有較新版時讀 GCS) 比對目前版本; 有更新回 info dict, 否則 None (含非打包)。

    GCS 也不通且未存 NAS 登入 / NAS 拒絕已存的密碼 -> 丟 rtnas.AuthError (主程式據此跳出登入視窗);
    其他錯誤 (兩邊都連不上 / 簽章不符 ...) 照常丟出。
    """
    if not _is_packaged():
        return None
    info = fetch_manifest(store=store, fetch=fetch, get=get, current=current_version)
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
