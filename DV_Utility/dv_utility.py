import sys
from ctypes import windll
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel, QComboBox, QListView, QPushButton,
    QProgressBar, QGridLayout, QVBoxLayout, QHBoxLayout, QFrame, QFileDialog,
    QMessageBox, QTableWidget, QTableWidgetItem, QHeaderView, QTextEdit,
    QDialog, QDialogButtonBox, QFormLayout, QLineEdit
)
from PySide6.QtCore import Qt, Signal, QObject, QTimer
from PySide6.QtGui import QFont, QIcon, QShortcut, QKeySequence, QPixmap, QTextOption
import threading
import time
import requests
import json
import subprocess
from pathlib import Path
import os
import logging
from logging.handlers import RotatingFileHandler
import update_check
import update_install
import rtnas
import setting_menu
try:
    import rt_support   # build-time dependency (release_dv_utility.py); absent in a plain checkout
except ImportError:
    rt_support = None

# Packaged build: tool ids enabled at start; None = source run, no filtering.
_RUNTIME_TOOLS = None


# --------------------------------------------------------------------------- #
#  Logging
#  打包成 exe 後沒有 console, print() 全看不到; 改用檔案 log 協助遠端 debug
#  (例如下載卡死 / 網路逾時 / 解壓失敗 / 子程序啟動失敗)。
#  log 位置: USER_HOME/.PCDV/DVUtility/dv_utility.log (輪替保留數份)。
# --------------------------------------------------------------------------- #

# requests 逾時 (秒): (連線逾時, 讀取逾時)。
# 讀取逾時是「兩次收到資料之間」的上限 —— 對 stream 下載而言, 一旦卡住不再有資料
# 就會丟出 ReadTimeout, 不會無限卡死 (這是「下載卡死」最主要的元兇: 原本沒有逾時)。
_CONNECT_TIMEOUT = 15
_READ_TIMEOUT    = 60
_HTTP_TIMEOUT    = (_CONNECT_TIMEOUT, _READ_TIMEOUT)
# GCS asked for a newer release while the NAS answered: short, and not retried for a while
_GCS_CHECK_TIMEOUT = (2, 5)
_GCS_DOWN_SECONDS  = 600
_gcs_down_until    = 0.0

# 工具選單: 啟動時讀 RT NAS 上已簽章的 DVUtility/menu.json, 不通 (或 GCS 那份較新) 用 GCS 的 (setting_menu.py),
# 兩邊都不通用上次成功讀到的副本 (resource/setting.json); 從原始碼執行時最後再退回 repo 內那份。
# 不打包進 exe: 改選單只要 `python setting_menu.py publish`, 不必發一版 DV_Utility。
_REPO_SETTING = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             '..', 'dv_util_resource', 'setting.json')

# 下載進度每累積這麼多 bytes 就記一次 log, 用來觀察下載卡在哪個進度。
_LOG_EVERY_BYTES = 5 * 1024 * 1024

# --------------------------------------------------------------------------- #
#  主題色: 取自 app icon (realtek.png, 切角方容器系列 + 放射 hub)。
#  金黃為 icon 容器色, 米白為 hub 圖案色; 金黃底亮度高, 其上文字須用深墨色才讀得清
#  (米白文字對比不足)。
# --------------------------------------------------------------------------- #
_ACCENT         = '#DBCB6C'   # icon 容器金黃
_ACCENT_HOVER   = '#CABA5A'   # 金黃加深 ~8% (hover)
_ACCENT_PRESSED = '#B4A448'   # 金黃加深 ~18% (pressed)
_ACCENT_INK     = '#3A3312'   # 金黃底上的文字深墨色
_CREAM          = '#F4EFE6'   # icon hub 米白


def _accent_button_qss():
    """主題色按鈕樣式 (與 app icon 同色系), 供各主要按鈕共用。"""
    return (
        "QPushButton { background-color: %s; color: %s; border: none; border-radius: 4px; padding: 4px 12px; }"
        "QPushButton:hover { background-color: %s; }"
        "QPushButton:pressed { background-color: %s; }"
        "QPushButton:disabled { background-color: #A0A0A0; color: #FFFFFF; }"
    ) % (_ACCENT, _ACCENT_INK, _ACCENT_HOVER, _ACCENT_PRESSED)


def _get_log_dir():
    """log 目錄: USER_HOME/.PCDV/DVUtility/。

    建立失敗 (權限 / 唯讀家目錄等) 則退回系統暫存目錄, 仍不讓程式因記 log 而崩潰。
    """
    log_dir = Path.home() / '.PCDV' / 'DVUtility'
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        return log_dir
    except Exception:
        import tempfile
        fallback = Path(tempfile.gettempdir()) / 'PCDV_DVUtility'
        try:
            fallback.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return fallback


def _setup_logging():
    """初始化並回傳共用 logger; 重複呼叫不會重覆掛 handler。"""
    logger = logging.getLogger('DVUtility')
    if logger.handlers:            # 已初始化過
        return logger
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    fmt = logging.Formatter(
        '%(asctime)s [%(levelname)s] (%(threadName)s) %(funcName)s:%(lineno)d - %(message)s'
    )

    log_file = _get_log_dir() / 'dv_utility.log'
    try:
        # 單檔 2MB, 保留 5 份, 避免 log 無限膨脹
        fh = RotatingFileHandler(str(log_file), maxBytes=2 * 1024 * 1024,
                                 backupCount=5, encoding='utf-8')
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except Exception:
        pass

    # 開發模式 (python dv_utility.py) 也同步輸出到 console。
    # 打包成 windowed exe 時 sys.stderr 為 None, 掛上去只會每筆 log 觸發並吞掉 AttributeError,
    # 是無意義的負擔; 故僅在真的有 stderr 時才加。
    if sys.stderr is not None:
        try:
            sh = logging.StreamHandler()
            sh.setLevel(logging.INFO)
            sh.setFormatter(fmt)
            logger.addHandler(sh)
        except Exception:
            pass

    return logger


def _install_excepthook():
    """把未攔截的例外 (主執行緒 + 各 worker thread) 都寫進 log。

    下載 / 檢查工具更新都跑在背景執行緒, 未攔截例外原本會讓該 thread 靜默死掉
    (在打包 exe 裡連 stderr 都看不到), 介面就這樣卡住。攔下來記 log 才有辦法追。
    """
    prev = sys.excepthook

    def _hook(exc_type, exc, tb):
        try:
            log.critical('Uncaught exception on main thread',
                         exc_info=(exc_type, exc, tb))
        except Exception:
            pass
        prev(exc_type, exc, tb)

    sys.excepthook = _hook

    def _thread_hook(args):
        try:
            log.critical('Uncaught exception on thread %s',
                         getattr(args.thread, 'name', '?'),
                         exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
        except Exception:
            pass

    try:
        threading.excepthook = _thread_hook   # Python 3.8+
    except Exception:
        pass


log = _setup_logging()
_install_excepthook()


def get_bundled_path(filename):
    """取得打包後或開發時的資源檔路徑"""
    if hasattr(sys, '_MEIPASS'):
        # PyInstaller onefile/standalone
        return os.path.join(sys._MEIPASS, filename)
    if globals().get('__compiled__'):
        # Nuitka standalone/onefile: __file__ points to the actual extraction dir
        return os.path.join(os.path.dirname(__file__), filename)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)


def _is_packaged_exe():
    """True in the Nuitka-built DV_Utility.exe (no repo copy of the menu there)."""
    return "__compiled__" in globals()


def filter_menu(menu, tools):
    """Menu entries to show: entries outside the release bucket stay; the others need their
    tool id in *tools*."""
    out = {}
    for name, entry in menu.items():
        ids = {rt_support.menu_id_for_url(u) for u in setting_menu.sources(entry)} - {None}
        if not ids or ids & set(tools):
            out[name] = entry
    return out


def repo_setting_path():
    """repo 內的 setting.json (只在從原始碼執行、且 GCS / NAS / 快取都拿不到時使用)。"""
    path = os.path.normpath(_REPO_SETTING)
    return path if os.path.isfile(path) else None


def _read_app_version():
    """App 版本: 由 version.json 定義 (release.py 進版時寫入, 並一起打包進 exe)。"""
    try:
        with open(get_bundled_path('version.json'), encoding='utf-8') as f:
            return json.load(f).get('version', 'vUNKNOWN')
    except Exception:
        log.warning('could not read version.json, using vUNKNOWN', exc_info=True)
        return 'vUNKNOWN'


_updater_refresh = None         # the start-up refresh_updater thread
_updater_refresh_result = None  # its answer: 'replaced' / 'current' / 'missing' / 'failed'
_REFRESH_OK = ('replaced', 'current')


def refresh_updater_now(attempts=5, delay=1.0):
    """Put the signed updater built into this exe beside it when the one there is older (an update
    swaps only DV_Utility.exe, so the updater otherwise stays whatever the first install brought)."""
    global _updater_refresh_result
    try:
        _updater_refresh_result = update_check.refresh_updater(
            get_bundled_path(update_check.UPDATER_BUNDLED_NAME), attempts=attempts, delay=delay, log=log.info)
    except Exception:
        log.exception('refresh_updater failed (non-fatal)')
        _updater_refresh_result = 'failed'
    log.info('updater check: %s', _updater_refresh_result)
    return _updater_refresh_result


def start_updater_refresh():
    """refresh_updater_now in the background: the old updater that just relaunched us may still
    hold its file for a few seconds."""
    global _updater_refresh
    if not update_check._is_packaged():
        return None
    _updater_refresh = threading.Thread(target=refresh_updater_now, daemon=True)
    _updater_refresh.start()
    return _updater_refresh


def prepare_update(wait_s=60, give_up=False):
    """Worker thread, before the updater is launched: let the start-up refresh finish (at most
    wait_s), and retry it once when it failed (its file was still locked; the old updater has
    usually let go by now). Returns 'stuck' when the refresh still runs after wait_s (it normally
    takes seconds): the first click then launches nothing, so an old updater does not run while a
    new one is seconds away; with give_up (a later click, still stuck) it returns 'ready' and the
    updater there is launched, so updating is never blocked for good."""
    t = _updater_refresh
    if t is not None and t.is_alive():
        t.join(timeout=wait_s)
        if t.is_alive():
            log.warning('update: updater refresh still running after %d s; %s', wait_s,
                        'launching the updater there' if give_up else 'not launching yet')
            return 'ready' if give_up else 'stuck'
    if update_check._is_packaged() and _updater_refresh_result not in _REFRESH_OK + ('missing',):
        refresh_updater_now(attempts=3, delay=0.5)
    return 'ready'


class WorkerSignals(QObject):
    update_status      = Signal(str)
    update_progress    = Signal(float, float)
    update_release     = Signal(str, str)
    show_status_frame  = Signal()
    hide_status_frame  = Signal()
    set_btn_enabled    = Signal(bool)
    process_added      = Signal(object)   # 攜帶新 process 紀錄, 於 GUI thread append
    update_available   = Signal(object)   # 更新檢查: 發現新版 (攜帶 manifest info dict)
    update_needs_login = Signal(bool)     # 更新檢查: 需要 NAS 登入 (True = 已存的密碼被 NAS 拒絕)
    update_ready       = Signal(str)      # 更新: prepare_update's answer ('ready' / 'stuck' / 'error')
    show_repair        = Signal(str, bool)  # 權限修復引導: (icacls 指令, 有無 VS Code)
    set_busy           = Signal(bool)       # 連線等「不知道要多久」的步驟: 進度條改轉動 loading


_NAS_CONNECTING = "正在連線公司 RT NAS …"
_NAS_UNREACHABLE = "無法連線到公司 RT NAS, 請確認已連上公司網路或 VPN 後再試"


def _with_log(message):
    """失敗訊息加上 log 檔完整路徑 (第二行), 使用者不必猜 log 在哪。"""
    return f"{message}\nlog: {_get_log_dir() / 'dv_utility.log'}"


def _missing_on_server(exc, url):
    """伺服器上沒有這個檔: https 回 404, 或 NAS (sftp) 回 No such file。
    這是維護者發佈漏檔, 不是使用者的網路問題 (2026-11-23 RegisterEditor 2.11.0 缺 zip)。"""
    if isinstance(exc, requests.HTTPError):
        return getattr(exc.response, 'status_code', None) == 404
    return rtnas.is_sftp_url(url) and isinstance(exc, FileNotFoundError)


def _nas_cache_path(install_dir, target):
    import hashlib
    name = hashlib.sha1(target.encode('utf-8')).hexdigest()[:16] + '.json'
    return os.path.join(install_dir, '.nas_cache', name)


def save_nas_manifest_cache(install_dir, target, manifest):
    """記下 NAS 工具的安裝資訊 (已驗章的 manifest 子集), 供連不上 NAS 時開啟已安裝版本。"""
    keep = {k: manifest.get(k) for k in
            ('target_directory', 'current_version', 'exe_name', 'version', 'release_note')}
    path = _nas_cache_path(install_dir, target)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(keep, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        log.exception('save_nas_manifest_cache failed (%s)', path)


def load_nas_manifest_cache(install_dir, target):
    try:
        with open(_nas_cache_path(install_dir, target), encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


_NAS_DECLINED = rtnas.DEFAULT_CREDENTIAL_PATH.parent / 'declined'


def nas_login_declined():
    """使用者曾在「工具改從公司 RT NAS 下載」的登入視窗按取消: 之後不再詢問, 直接用 GCS。"""
    return _NAS_DECLINED.is_file()


def mark_nas_login_declined():
    try:
        _NAS_DECLINED.parent.mkdir(parents=True, exist_ok=True)
        _NAS_DECLINED.write_text('declined\n', encoding='utf-8')
    except OSError:
        log.exception('mark_nas_login_declined failed (%s)', _NAS_DECLINED)


def check_nas_login(host, port, user, password):
    """實際連一次 NAS 驗證帳密 (2~5 秒, 須在背景 thread 呼叫)。
    回傳 None = 成功, 'auth' = 帳密錯誤, 其他字串 = 無法連線的原因。"""
    try:
        with rtnas.connect(host, port, user, password):
            pass
    except rtnas.AuthError:
        return 'auth'
    except Exception as e:  # RtnasError (網路 / host key) 或其他意外, 都當作無法連線
        return str(e) or type(e).__name__
    return None


class NasLoginDialog(QDialog):
    """登入公司 RT NAS 的視窗。按 OK 後在背景 thread 驗證帳密, 期間顯示 loading 並鎖住輸入,
    視窗保持可重繪 —— 不得在 GUI thread 同步連線 (會凍住 2~5 秒, 使用者以為當掉)。"""

    _checked = Signal(object)   # 背景 thread -> GUI thread: check_nas_login 的結果

    _INTRO_TOOL = "此工具放在公司 RT NAS"

    def __init__(self, parent, host, port, user, check=check_nas_login, intro=None):
        super().__init__(parent)
        self._host, self._port, self._check = host, port, check
        self.username = self.password = None
        self._busy = False
        self.setWindowTitle("登入公司 RT NAS")
        form = QFormLayout(self)
        form.addRow(QLabel(f"{intro or self._INTRO_TOOL}, 請輸入公司網域帳號密碼\n"
                           "(即筆電登入密碼; 只存在本機, 以 Windows 加密保存)。"))
        self.user_edit = QLineEdit(user)
        self.pw_edit = QLineEdit()
        self.pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("帳號", self.user_edit)
        form.addRow("密碼", self.pw_edit)
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        form.addRow(self.status_label)
        self.busy_bar = QProgressBar()
        self.busy_bar.setRange(0, 0)            # 不定進度: 轉動的 loading
        self.busy_bar.setTextVisible(False)
        self.busy_bar.setFixedHeight(8)
        self.busy_bar.hide()
        form.addRow(self.busy_bar)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self.submit)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self._checked.connect(self._on_checked)
        self.pw_edit.setFocus()

    def _set_busy(self, busy):
        self._busy = busy
        self.busy_bar.setVisible(busy)
        for w in (self.user_edit, self.pw_edit, self.ok_button):
            w.setEnabled(not busy)

    def submit(self):
        """OK: 驗證欄位, 再到背景 thread 連線驗證。"""
        if self._busy:
            return
        user = self.user_edit.text().strip()
        if user and '\\' not in user:
            user = rtnas.DOMAIN_PREFIX + user
        password = self.pw_edit.text()
        if not user or not password:
            self.status_label.setText("請輸入帳號。" if not user else "請輸入密碼。")
            return
        self.username, self.password = user, password
        self.status_label.setStyleSheet("")
        self.status_label.setText(_NAS_CONNECTING + " (約需數秒)")
        self._set_busy(True)
        threading.Thread(
            target=lambda: self._checked.emit(
                self._check(self._host, self._port, user, password)),
            daemon=True).start()

    def _on_checked(self, outcome):
        if not self._busy:          # 已按取消 —— 忽略遲到的結果
            return
        self._set_busy(False)
        if outcome is None:
            self.accept()
        elif outcome == 'auth':
            log.warning('NasLoginDialog: login rejected for %s', self.username)
            self.status_label.setStyleSheet("color: #E5534B;")
            self.status_label.setText("帳號或密碼錯誤, 請重新輸入。")
            self.pw_edit.clear()
            self.pw_edit.setFocus()
        else:
            log.error('NasLoginDialog: cannot connect: %s', outcome)
            QMessageBox.warning(self, "無法連線", f"{_NAS_UNREACHABLE}。\n\n(詳細: {outcome})")
            self.reject()

    def reject(self):
        self._busy = False
        super().reject()


class AutoUpdateGUI(QMainWindow):
    url       = ''
    version   = _read_app_version()

    # 下載/安裝進行中 (download_file worker thread 寫, closeEvent 於 GUI thread 讀)
    _install_busy = False

    # 右側面板寬度 (展開 / 縮合)。展開寬度須 >= 表格 minimumWidth(360) + 內距留白
    PANEL_EXPANDED_W  = 400
    PANEL_COLLAPSED_W = 36

    # 更新訊息 (release note) 顯示高度上限 (行數); 超過改為捲動, 視窗高度才不會失控
    NOTE_MAX_LINES = 8

    def __init__(self, app):
        super().__init__()
        self.app       = app
        self.signals   = WorkerSignals()
        # 每筆紀錄為 {'popen': Popen, 'label': str}
        self.processes = []

        log.info('AutoUpdateGUI init (version=%s)', self.version)
        self.ensure_resource_files()

        try:
            self.setting = self.load_setting()
            log.info('loaded setting.json (%d tools)', len(self.setting))
        except Exception:
            log.exception('failed to load setting.json: %s', self.setting_file)
            raise

        self.init_window()
        self.connect_signals()

        # 背景檢查是否有新版 (僅打包執行; 純 JSON 讀取, 無下載/執行行為); 有更新則通知 GUI
        self._update_info = None
        threading.Thread(target=self._check_update, daemon=True).start()

    # ------------------------------------------------------------------ #
    #  Resource / settings
    # ------------------------------------------------------------------ #
    def ensure_resource_files(self):
        self.resource           = f'{self.get_install_dir()}/resource'
        self.setting_file       = f'{self.resource}/setting.json'   # 上次讀到的選單 (離線時用)
        self.ico_file           = get_bundled_path('realtek.png')
        self.work_dir_list_file = f'{self.resource}/work_dir_list.json'
        self.tool_history_file  = f'{self.resource}/tool_history.json'

        log.info('resource dir: %s', self.resource)
        if not os.path.exists(self.resource):
            try:
                os.mkdir(self.resource)
            except Exception:
                log.exception('failed to create resource dir: %s', self.resource)
                raise

        # 產生下拉箭頭 (macOS 風格雙 chevron) 資產, 供 QComboBox QSS 使用
        self._ensure_chevron_asset()

        if not os.path.exists(self.work_dir_list_file):
            with open(self.work_dir_list_file, 'w') as f:
                json.dump([], f)

        if not os.path.exists(self.tool_history_file):
            with open(self.tool_history_file, 'w') as f:
                json.dump("", f)

    def load_setting(self):
        """工具選單: RT NAS (驗簽章; GCS 較新則 GCS) -> GCS -> 上次的副本 -> (原始碼執行時) repo 那份。

        JSON 一律以 UTF-8 解碼 (zh-TW 機器預設 cp950, 中文會 UnicodeDecodeError 或亂碼)。"""
        menu, source = setting_menu.load_menu(
            self.setting_file, store=self.nas_store,
            fallback_path=None if _is_packaged_exe() else repo_setting_path(), log=log.warning)
        self.setting_source = source
        if _RUNTIME_TOOLS is not None:
            menu = filter_menu(menu, _RUNTIME_TOOLS)
        log.info('tool menu from %s (%d tools)', source, len(menu))
        return menu

    def get_install_dir(self):
        home_path = Path.home() / 'PCDV'
        home_path.mkdir(exist_ok=True)
        return str(home_path)

    def _ensure_chevron_asset(self):
        """寫出下拉選單指示 icon (macOS 風格圓角實心倒三角) SVG, 供 QComboBox down-arrow 使用。"""
        self.chevron_svg = f'{self.resource}/macos_chevrons.svg'
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="14" viewBox="0 0 12 14">'
            f'<path d="M3.6 5.9 L8.4 5.9 L6 9.2 Z" fill="{_CREAM}" stroke="{_CREAM}" '
            'stroke-width="1.4" stroke-linejoin="round" stroke-linecap="round"/>'
            '</svg>'
        )
        self._chevron_ok = False
        try:
            with open(self.chevron_svg, 'w', encoding='utf-8') as f:
                f.write(svg)
            self._chevron_ok = True
        except Exception:
            pass
        # QSS url() 一律使用正斜線
        self.chevron_svg_url = self.chevron_svg.replace('\\', '/')

    # ------------------------------------------------------------------ #
    #  Window / UI init
    # ------------------------------------------------------------------ #
    def _apply_macos_popup(self, combo):
        """下拉選單彈出視窗: 一次最多顯示 10 項, 超過則出現 macOS 風格捲軸;
        長路徑以中間省略 (…) 取代水平捲軸, 維持乾淨的 macOS 外觀。
        須搭配 QSS 的 combobox-popup:0 (強制非原生彈窗, 10 項上限才會生效);
        另換上全新的 QListView, 否則 QComboBox 內建容器會把捲軸藏起來。"""
        combo.setMaxVisibleItems(10)
        combo.setView(QListView())
        view = combo.view()
        view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        view.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        # 開啟滑鼠追蹤, QSS 的 ::item:hover 才會在游標移過選項時即時觸發
        view.setMouseTracking(True)

    def _make_note_view(self):
        """建立更新訊息 (release note) 顯示區塊: 唯讀、自動換行、超高改捲動。

        原本用 QLabel, 行數多會把視窗撐到超出螢幕, 單行過寬 (URL / 路徑) 又因左側
        固定寬 800 直接被裁掉, 看起來像顯示 BUG。改用透明無框的唯讀 QTextEdit:
        寬度內自動換行 (無空白的長字串也能斷行), 高度依內容調整但有上限
        (NOTE_MAX_LINES), 超過出現捲軸, 訊息再多再寬都完整可讀。"""
        view = QTextEdit()
        view.setReadOnly(True)
        view.setFont(self.default_font)
        view.setFrameShape(QFrame.Shape.NoFrame)
        view.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        opt = view.document().defaultTextOption()
        opt.setAlignment(Qt.AlignmentFlag.AlignHCenter)   # 沿用原 QLabel 的置中外觀
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        view.document().setDefaultTextOption(opt)
        view.setStyleSheet(
            "QTextEdit { background: transparent; color: #FFFFFF; border: none; }"
            # macOS 風格浮層捲軸 (與下拉選單彈窗同款)
            "QScrollBar:vertical { background: transparent; width: 10px;"
            "           margin: 4px 3px 4px 0px; border: none; }"
            "QScrollBar::handle:vertical { background: rgba(255, 255, 255, 0.22);"
            "           min-height: 28px; border: none; border-radius: 3px; margin: 0px 2px 0px 2px; }"
            "QScrollBar::handle:vertical:hover { background: rgba(255, 255, 255, 0.38); }"
            "QScrollBar::handle:vertical:pressed { background: " + _ACCENT + "; }"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {"
            "           height: 0px; width: 0px; background: none; border: none; }"
            "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: none; }"
        )
        view.hide()   # 空白時不佔版面 (QTextEdit 預設 sizeHint 很高); 由 _set_note_text 控制
        return view

    def _set_note_text(self, view, text):
        """設定更新訊息內容, 並把高度調成剛好容納內容 (上限 NOTE_MAX_LINES 行)。"""
        view.setPlainText(text)
        if not text:
            view.hide()
            return
        doc = view.document()
        # 量高度用: 以實際可用寬度換行後取得內容高度 (尚未 show 時 viewport 寬度不可靠,
        # 退回左側固定寬估算; 之後 show 出來的寬度只會更寬或相同, 不會少算)
        width = view.viewport().width()
        if width <= 1:
            width = self.LEFT_W - 24
        doc.setTextWidth(width)
        max_h = view.fontMetrics().lineSpacing() * self.NOTE_MAX_LINES + 12
        need  = int(doc.size().height()) + 10
        view.setFixedHeight(min(need, max_h))
        view.show()

    def init_window(self):
        self.setWindowTitle(f'PCDV DV Utility {self.version}')
        icon = QIcon(self.ico_file)
        self.setWindowIcon(icon)
        self.app.setWindowIcon(icon)
        self.resize(820, 230)

        default_font = QFont("Microsoft JhengHei", 11)
        self.default_font = default_font

        central = QWidget()
        self.setCentralWidget(central)
        # 深色主題: 主 panel 與 process 追蹤 panel 共用同一深色底 + 白色字
        # (套在 central 上, 不影響 QMessageBox 等原生對話框)
        # chevron 圖檔寫入成功才注入 down-arrow image 規則; 否則留給 Fusion 畫預設箭頭
        arrow_rule = (
            "QComboBox::down-arrow { image: url(" + self.chevron_svg_url + "); width: 12px; height: 14px; }"
            if getattr(self, "_chevron_ok", False) else ""
        )
        central.setStyleSheet(
            "QWidget { background-color: #2B2B2B; color: #FFFFFF; }"
            "QLabel { background: transparent; color: #FFFFFF; }"
            # ---- macOS 風格下拉選單 (pop-up button): 圓角控制項 + 金黃 chevron 方塊 (同 app icon 配色) + 圓角浮層 ----
            # combobox-popup:0 強制非原生彈窗, maxVisibleItems(10) 才會生效 (Fusion 預設為原生彈窗會忽略它)
            "QComboBox { background-color: #3A3A3C; color: #FFFFFF; border: 1px solid #48484A;"
            "           border-radius: 6px; padding: 4px 34px 4px 10px; min-height: 22px;"
            "           combobox-popup: 0; }"
            "QComboBox:hover { background-color: #444446; }"
            "QComboBox:on { border: 1px solid " + _ACCENT + "; }"
            "QComboBox::drop-down { subcontrol-origin: padding; subcontrol-position: center right;"
            "           width: 22px; margin: 4px; border-radius: 5px; background-color: " + _ACCENT + "; }"
            + arrow_rule +
            "QComboBox QAbstractItemView { background-color: #2E2E30; color: #FFFFFF;"
            "           border: 1px solid #48484A; border-radius: 8px; padding: 4px; outline: none;"
            "           selection-background-color: " + _ACCENT + "; selection-color: " + _ACCENT_INK + "; }"
            "QComboBox QAbstractItemView::item { border-radius: 5px; padding: 5px 8px; min-height: 22px; }"
            # 滑鼠移到選項上 / 鍵盤移動的目前項目: 金黃底墨字, 讓使用者點下前就看得出會選到哪一項
            # (::item 一旦被自訂樣式接管, 上面 view 層的 selection-background-color 就不會生效, 需在此明確指定)
            "QComboBox QAbstractItemView::item:hover { background-color: " + _ACCENT + "; color: " + _ACCENT_INK + "; }"
            "QComboBox QAbstractItemView::item:selected { background-color: " + _ACCENT + "; color: " + _ACCENT_INK + "; }"
            # ---- macOS 風格浮層捲軸 (僅作用於下拉選單彈出視窗, 不影響右側表格) ----
            "QComboBox QAbstractItemView QScrollBar:vertical {"
            "           background: transparent; width: 10px; margin: 4px 3px 4px 0px; border: none; }"
            "QComboBox QAbstractItemView QScrollBar::handle:vertical {"
            "           background: rgba(255, 255, 255, 0.22); min-height: 28px;"
            "           border: none; border-radius: 3px; margin: 0px 2px 0px 2px; }"
            "QComboBox QAbstractItemView QScrollBar::handle:vertical:hover {"
            "           background: rgba(255, 255, 255, 0.38); }"
            "QComboBox QAbstractItemView QScrollBar::handle:vertical:pressed {"
            "           background: " + _ACCENT + "; }"
            "QComboBox QAbstractItemView QScrollBar::add-line:vertical,"
            "QComboBox QAbstractItemView QScrollBar::sub-line:vertical {"
            "           height: 0px; width: 0px; background: none; border: none; }"
            "QComboBox QAbstractItemView QScrollBar::up-arrow:vertical,"
            "QComboBox QAbstractItemView QScrollBar::down-arrow:vertical {"
            "           background: none; border: none; image: none; width: 0px; height: 0px; }"
            "QComboBox QAbstractItemView QScrollBar::add-page:vertical,"
            "QComboBox QAbstractItemView QScrollBar::sub-page:vertical {"
            "           background: none; }"
            # ---- 表格 ----
            "QTableWidget { background-color: #2B2B2B; color: #FFFFFF; gridline-color: #3F3F46; border: none; }"
            "QTableWidget::item:selected { background-color: " + _ACCENT + "; color: " + _ACCENT_INK + "; }"
            "QHeaderView::section { background-color: #3C3C3C; color: #FFFFFF; border: none;"
            "           padding: 4px; font-weight: bold; }"
            "QTableCornerButton::section { background-color: #3C3C3C; border: none; }"
            # ---- macOS 風格膠囊進度條 ----
            "QProgressBar { background-color: #48484A; border: none; border-radius: 4px;"
            "           text-align: center; color: #FFFFFF; }"
            "QProgressBar::chunk { background-color: " + _ACCENT + "; border-radius: 4px; }"
            "QToolTip { background-color: #1E1E1E; color: #FFFFFF; border: 1px solid #3F3F46; }"
        )
        self.outer_layout = QHBoxLayout(central)
        self._margin = 10
        self._gap    = 8
        self.outer_layout.setContentsMargins(self._margin, self._margin, self._margin, self._margin)
        self.outer_layout.setSpacing(0)
        outer_layout = self.outer_layout

        # 左側主要內容: 固定寬度, 使縮合 / 展開右側面板時其大小永遠不變
        # (右側面板以 stretch 吸收所有寬度變化, 左側被釘死故不會被擠壓或拉伸)
        self.LEFT_W = 820 - 2 * self._margin   # 初始視窗 820 扣掉左右邊距
        left_widget = QWidget()
        left_widget.setFixedWidth(self.LEFT_W)
        main_layout = QVBoxLayout(left_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(6)

        # ---- top frame ----
        self.top_frame = QFrame()
        grid = QGridLayout(self.top_frame)
        grid.setSpacing(5)

        self.path_label = QLabel("請選擇執行路徑:")
        self.path_label.setFont(default_font)
        grid.addWidget(self.path_label, 0, 0)

        self.get_work_dir_list()
        self.choose_work_dir = QComboBox()
        self.choose_work_dir.setFont(default_font)
        self.choose_work_dir.setMinimumWidth(500)
        self.choose_work_dir.addItems(self.work_dir_list)
        self._apply_macos_popup(self.choose_work_dir)
        # activated fires only on user interaction (like <<ComboboxSelected>>)
        self.choose_work_dir.activated.connect(self._on_work_dir_activated)
        grid.addWidget(self.choose_work_dir, 0, 1)

        self.choose_dir_button = QPushButton("選擇路徑")
        self.choose_dir_button.setFont(default_font)
        self.choose_dir_button.setStyleSheet(_accent_button_qss())
        self.choose_dir_button.clicked.connect(self.user_choose_work_dir)
        grid.addWidget(self.choose_dir_button, 0, 2)

        self.tool_label = QLabel("請選擇執行工具:")
        self.tool_label.setFont(default_font)
        grid.addWidget(self.tool_label, 1, 0)

        self.tool_option_list = list(self.setting.keys())
        self.choose_tool = QComboBox()
        self.choose_tool.setFont(default_font)
        self.choose_tool.setMinimumWidth(500)
        self.choose_tool.addItems(self.tool_option_list)
        self._apply_macos_popup(self.choose_tool)
        self.get_tool_history()
        if self.tool_history and self.tool_history in self.tool_option_list:
            self.choose_tool.setCurrentIndex(self.tool_option_list.index(self.tool_history))
        grid.addWidget(self.choose_tool, 1, 1)

        self.start_button = QPushButton("開啟程式")
        self.start_button.setFont(default_font)
        self.start_button.setStyleSheet(_accent_button_qss())
        self.start_button.clicked.connect(self.start_update)
        grid.addWidget(self.start_button, 1, 2)

        main_layout.addWidget(self.top_frame)

        # ---- status frame (hidden initially) ----
        self.status_frame = QFrame()
        status_layout = QVBoxLayout(self.status_frame)
        status_layout.setContentsMargins(0, 0, 0, 0)

        self.progress = QProgressBar()
        self.progress.setMinimum(0)
        self.progress.setMaximum(100)
        self.progress.setMinimumWidth(325)
        self.progress.setTextVisible(False)   # macOS 膠囊進度條不顯示百分比文字
        self.progress.setFixedHeight(8)
        status_layout.addWidget(self.progress, alignment=Qt.AlignmentFlag.AlignCenter)

        self.status_label = QLabel("")
        self.status_label.setFont(default_font)
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # 失敗訊息第二行是 log 完整路徑, 太長時換行而不是撐寬視窗
        self.status_label.setWordWrap(True)
        # log 路徑可以選取複製
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        status_layout.addWidget(self.status_label)

        self.status_frame.hide()
        main_layout.addWidget(self.status_frame)

        # ---- release note frame (hidden initially) ----
        self.release_note_frame = QFrame()
        rn_layout = QVBoxLayout(self.release_note_frame)
        rn_layout.setContentsMargins(0, 0, 0, 0)

        self.version_label = QLabel("")
        self.version_label.setFont(default_font)
        self.version_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        rn_layout.addWidget(self.version_label)

        self.release_note_view = self._make_note_view()
        rn_layout.addWidget(self.release_note_view)

        self.release_note_frame.hide()
        main_layout.addWidget(self.release_note_frame)

        # ---- 更新提示橫幅 (預設隱藏; 發現新版時由 _slot_update_available 顯示) ----
        self.update_frame = QFrame()
        uf_layout = QVBoxLayout(self.update_frame)
        self.update_label = QLabel("")
        self.update_label.setFont(default_font)
        self.update_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.update_label.setWordWrap(True)
        uf_layout.addWidget(self.update_label)
        self.update_note_view = self._make_note_view()
        uf_layout.addWidget(self.update_note_view)
        self.update_button = QPushButton("一鍵更新並重啟")
        self.update_button.setFont(default_font)
        self.update_button.setStyleSheet(_accent_button_qss())
        self.update_button.clicked.connect(self.on_update_clicked)
        uf_layout.addWidget(self.update_button)
        self.update_frame.hide()
        main_layout.addWidget(self.update_frame)

        main_layout.addStretch()

        # 版面: [左側(固定寬)] [固定間距] [彈性 stretch] [右側面板(固定寬)]
        #  - 左側固定寬 -> 縮合/展開面板永遠不改變其大小 (硬性需求)
        #  - 中間 stretch 吸收所有寬度差 (面板縮放、視窗縮放、最大化皆然), 左側不受影響
        #  - 另以 _sync_panel 將視窗縮放成剛好容納內容, 一般情況下不會有空隙
        outer_layout.addWidget(left_widget)
        outer_layout.addSpacing(self._gap)
        outer_layout.addStretch(1)

        # ---- 右側「執行中的程式」面板 (VS Code 風格可縮合側欄) ----
        #  panel_collapsed : 使用者意圖 (展開 / 縮合), 會跨 refresh 保留
        #  _panel_state    : 目前版面狀態 'hidden' / 'collapsed' / 'expanded'
        self.panel_collapsed = False
        self._panel_state    = 'hidden'

        self.process_frame = QFrame()
        self.process_frame.setObjectName("processFrame")
        self.process_frame.setStyleSheet(
            "#processFrame { background-color: #2B2B2B; border: 1px solid #3F3F46; border-radius: 6px; }"
        )
        panel_layout = QVBoxLayout(self.process_frame)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        panel_layout.setSpacing(0)

        # ---- 展開狀態: 標題列 (標題 + 縮合鈕) + 表格 ----
        self.expanded_container = QWidget()
        exp_layout = QVBoxLayout(self.expanded_container)
        exp_layout.setContentsMargins(0, 0, 0, 0)
        exp_layout.setSpacing(0)

        panel_header = QWidget()
        hdr_layout = QHBoxLayout(panel_header)
        hdr_layout.setContentsMargins(10, 6, 6, 6)
        hdr_layout.setSpacing(6)

        self.process_title = QLabel("執行中的程式")
        self.process_title.setFont(default_font)
        hdr_layout.addWidget(self.process_title)
        hdr_layout.addStretch()

        self.collapse_btn = QPushButton("‹")   # 向左收合
        self.collapse_btn.setFont(QFont("Microsoft JhengHei", 13))
        self.collapse_btn.setFixedSize(24, 24)
        self.collapse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.collapse_btn.setToolTip("縮合面板")
        self.collapse_btn.setStyleSheet(
            "QPushButton { background-color: transparent; border: none; border-radius: 4px; color: #FFFFFF; }"
            "QPushButton:hover { background-color: #3E3E42; }"
        )
        self.collapse_btn.clicked.connect(self.toggle_process_panel)
        hdr_layout.addWidget(self.collapse_btn)
        exp_layout.addWidget(panel_header)

        self.process_table = QTableWidget(0, 3)
        self.process_table.setHorizontalHeaderLabels(["Tool Name", "Project 路徑", "操作"])
        self.process_table.setFont(default_font)
        self.process_table.verticalHeader().setVisible(False)
        self.process_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.process_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.process_table.setMinimumWidth(360)
        self.process_table.setStyleSheet("QTableWidget { border: none; background: transparent; }")
        header = self.process_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        exp_layout.addWidget(self.process_table)

        panel_layout.addWidget(self.expanded_container)

        # ---- 縮合狀態: 細長 rail (展開鈕 + 數量徽章) ----
        self.collapsed_rail = QWidget()
        rail_layout = QVBoxLayout(self.collapsed_rail)
        rail_layout.setContentsMargins(2, 6, 2, 6)
        rail_layout.setSpacing(6)

        self.expand_btn = QPushButton("›")   # 向右展開
        self.expand_btn.setFont(QFont("Microsoft JhengHei", 13))
        self.expand_btn.setFixedSize(28, 24)
        self.expand_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.expand_btn.setToolTip("展開執行中的程式面板")
        self.expand_btn.setStyleSheet(
            "QPushButton { background-color: transparent; border: none; border-radius: 4px; color: #FFFFFF; }"
            "QPushButton:hover { background-color: #3E3E42; }"
        )
        self.expand_btn.clicked.connect(self.toggle_process_panel)
        rail_layout.addWidget(self.expand_btn, alignment=Qt.AlignmentFlag.AlignHCenter)

        self.rail_badge = QLabel("0")
        self.rail_badge.setFixedSize(24, 24)
        self.rail_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.rail_badge.setToolTip("執行中的程式數量")
        self.rail_badge.setStyleSheet(
            "QLabel { background-color: " + _ACCENT + "; color: " + _ACCENT_INK + ";"
            "         border-radius: 12px; font: bold 10pt 'Microsoft JhengHei'; }"
        )
        rail_layout.addWidget(self.rail_badge, alignment=Qt.AlignmentFlag.AlignHCenter)
        rail_layout.addStretch()

        self.collapsed_rail.hide()
        panel_layout.addWidget(self.collapsed_rail)

        self.process_frame.hide()
        outer_layout.addWidget(self.process_frame)

        # 定期輪詢 process 狀態, 自動移除已結束的項目
        self.process_timer = QTimer(self)
        self.process_timer.timeout.connect(self.refresh_process_panel)
        self.process_timer.start(1500)

        # ---- hotkey ----
        shortcut = QShortcut(QKeySequence("Ctrl+M"), self)
        shortcut.activated.connect(self.on_ctrl_m)

    def connect_signals(self):
        self.signals.update_status.connect(self.status_label.setText)
        self.signals.update_progress.connect(self._slot_update_progress)
        self.signals.update_release.connect(self._slot_update_release)
        self.signals.show_status_frame.connect(self._slot_show_status_frame)
        self.signals.hide_status_frame.connect(self.status_frame.hide)
        self.signals.set_btn_enabled.connect(self.start_button.setEnabled)
        self.signals.set_busy.connect(self._slot_set_busy)
        # 任何結束 (成功 / 失敗) 都會重新啟用按鈕 -> 同時收掉 loading
        self.signals.set_btn_enabled.connect(lambda enabled: enabled and self._slot_set_busy(False))
        # queued connection (worker thread -> GUI thread): append + 刷新都在 GUI thread
        self.signals.process_added.connect(self._add_process)
        # 更新檢查 (worker thread -> GUI thread)
        self.signals.update_available.connect(self._slot_update_available)
        self.signals.update_needs_login.connect(self._slot_update_needs_login)
        self.signals.update_ready.connect(self._slot_update_ready)
        self.signals.show_repair.connect(self._slot_show_repair)

    # ------------------------------------------------------------------ #
    #  Signal slots (run on main thread)
    # ------------------------------------------------------------------ #
    def _slot_update_progress(self, downloaded, total):
        if self.progress.maximum() == 0:        # 從 loading 轉為實際下載進度
            self.progress.setRange(0, 100)
        percent = int((downloaded / total) * 100)
        self.progress.setValue(percent)

    def _slot_set_busy(self, busy):
        """連線等不知道要多久的步驟: 進度條改為轉動的 loading (range 0..0)。"""
        if busy:
            self.progress.setRange(0, 0)
        elif self.progress.maximum() == 0:
            self.progress.setRange(0, 100)

    def _slot_update_release(self, version_text, note_text):
        self.version_label.setText(version_text)
        self._set_note_text(self.release_note_view, note_text)

    def _slot_show_status_frame(self):
        self.status_frame.show()
        self.release_note_frame.show()

    # ------------------------------------------------------------------ #
    #  Update check (背景 thread) —— 只讀 JSON, 不下載/不執行
    # ------------------------------------------------------------------ #
    _UPDATE_LOGIN_INTRO = "GCS 無法連線, DV_Utility 的更新改從公司 RT NAS 檢查"

    def _check_update(self):
        """背景執行緒: 比對最新版本 (NAS 上已簽章的與 GCS 較新者; NAS 不通只看 GCS), 有新版就通知 GUI thread 顯示更新按鈕。
        GCS 不通且這台電腦沒存 NAS 登入 / 已存的密碼被拒 -> 請 GUI thread 跳出 NAS 登入視窗;
        連不上 NAS 等其他錯誤靜默略過 (只記 log)。"""
        try:
            info = update_check.check_for_update(self.version, store=self.nas_store)
            if info:
                log.info('update-check: new version available: %s', info.get('version'))
                self.signals.update_available.emit(info)
            else:
                log.info('update-check: no update (or not packaged)')
        except rtnas.AuthError:
            rejected = self.nas_store.load() is not None
            log.info('update-check: RT NAS login needed (saved password rejected=%s)', rejected)
            self.signals.update_needs_login.emit(rejected)
        except Exception:
            log.exception('update-check failed')

    def _slot_update_needs_login(self, rejected):
        """GUI thread: 為了檢查更新跳出 NAS 登入視窗; 登入成功立即重新檢查。
        每次啟動最多問一次 (按取消就等下次開啟 DV_Utility 再問)。"""
        if self.__dict__.get('_update_login_asked'):
            return
        self.__dict__['_update_login_asked'] = True
        if rejected:
            self.nas_store.clear()      # NAS 拒絕已存的密碼 (例如公司改密碼): 忘掉, 改問新的
        if self.prompt_nas_login(url=update_check.VERSION_URL, intro=self._UPDATE_LOGIN_INTRO):
            threading.Thread(target=self._check_update, daemon=True).start()
        else:
            log.info('update-check: NAS login cancelled; no update check this session')

    def _slot_update_available(self, info):
        """GUI thread: 顯示更新橫幅 (版本 + release note) 與一鍵按鈕。"""
        if self.__dict__.get('_update_launched'):
            return                              # the updater is already running with its release
        self._update_info = info
        latest = info.get('version', '')
        note = info.get('release_note', '')
        label = f"發現新版本 {latest} (目前 {self.version}, 來源: {info.get('source') or '?'})"
        if self.__dict__.get('_update_pending'):
            # an update is starting: the banner stays on 準備更新中; this release is the one launched
            # (read at launch time) and the log says so; label shown again if the start aborts
            self._update_label_text = label
            log.info('update: %s arrived while an update was starting; it is the one launched', latest)
        else:
            self.update_label.setText(label)
        self._set_note_text(self.update_note_view, note)
        self.update_frame.show()

    _UPDATE_WAIT_S = 60          # longest wait for the start-up updater refresh (normally seconds)

    def on_update_clicked(self):
        """啟動 dv_updater.exe (下載/換裝/重啟由它負責), 隨即結束本程式讓它替換。

        The updater refresh comes first, in a worker thread (prepare_update), never on the GUI thread;
        update_ready then launches the updater here. The button is off from the click on, so one
        click launches one updater; an abort before the launch puts the button and banner back."""
        if self.__dict__.get('_update_pending'):
            return
        target = update_check.launcher_exe()
        if not self._update_info or not target:
            QMessageBox.warning(self, "無法更新",
                                "此為開發模式或找不到可更新的執行檔 (需打包後執行)。")
            return
        updater = os.path.join(os.path.dirname(target), 'dv_updater.exe')
        if not os.path.isfile(updater) and (not update_check._is_packaged()
                                            or _updater_refresh_result == 'missing'):
            QMessageBox.warning(self, "無法更新", f"找不到更新器:\n{updater}")
            return
        self._update_pending = True
        self._update_launched = False
        self._update_target = (target, updater)
        self._update_label_text = self.update_label.text()
        self.update_button.setEnabled(False)
        self.update_label.setText('準備更新中 …')

        give_up = bool(self.__dict__.get('_update_was_stuck'))

        def work():
            answer = 'error'
            try:
                answer = prepare_update(self._UPDATE_WAIT_S, give_up=give_up)
            except Exception:  # noqa: BLE001 - the refresh is best effort: launch what is there
                log.exception('prepare_update failed; launching the updater there')
            finally:
                self.signals.update_ready.emit(answer)
        threading.Thread(target=work, daemon=True).start()

    _MODAL_WAIT_TRIES = 120      # x 500 ms: then drop the update rather than wait under a dialog

    def _slot_update_ready(self, answer='ready', tries=0):
        """GUI thread: prepare_update answered; launch the updater, or ask for another click."""
        if not self.__dict__.get('_update_pending') or self.__dict__.get('_update_launched'):
            return
        if not self.isVisible():
            log.info('update: window closed while the update was starting; not launching')
            self._update_reset()
            return
        if QApplication.activeModalWidget() is not None:
            # a dialog is open (e.g. the close-window question): never launch and quit under it
            if tries >= self._MODAL_WAIT_TRIES:
                log.warning('update: a dialog stayed open %d s; update dropped', tries // 2)
                return self._update_abort("無法更新", "更新等待逾時, 請再按一次「一鍵更新並重啟」。")
            if not tries:
                log.info('update: waiting for the open dialog before launching the updater')
            QTimer.singleShot(500, self, lambda: self._slot_update_ready(answer, tries + 1))
            return
        self._update_was_stuck = answer == 'stuck'   # only the next click gives up waiting
        if answer == 'stuck':
            return self._update_abort("請稍後再試", "更新器還在準備中, 請過幾秒再按一次「一鍵更新並重啟」。")
        target, updater = self._update_target
        try:
            self._launch_updater(target, updater)
        except Exception as e:  # noqa: BLE001 - never leave the button off before a launch
            log.exception('update launch failed')
            if not self._update_launched and self._update_pending:   # not aborted already
                self._update_abort("無法更新", f"準備更新時發生錯誤:\n{e}")

    def _update_reset(self):
        """Before a launch only: the button and the banner as they were before the click."""
        self._update_pending = False
        self.update_button.setEnabled(True)
        self.update_label.setText(self.__dict__.get('_update_label_text', ''))

    def _update_abort(self, title, text):
        self._update_reset()
        QMessageBox.warning(self, title, text)

    def _launch_updater(self, target, updater):
        info = self._update_info        # read now: a newer manifest may have come during the wait
        if not os.path.isfile(updater):
            return self._update_abort("無法更新", f"找不到更新器:\n{updater}")
        legacy_url = update_check.legacy_zip_url(info)   # only updaters from before 11-23 use it
        if rtnas.is_sftp_url(legacy_url):
            if update_check._is_packaged() and _updater_refresh_result not in _REFRESH_OK:
                log.warning('update: updater refresh %s and no GCS copy of %s: an updater older than '
                            '2026-11-23 will fail on the NAS URL', _updater_refresh_result, info.get('version'))
            else:
                log.info('update: no GCS copy of %s known (the updater reads the manifest itself)',
                         info.get('version'))
        args = [
            updater,
            '--version', info.get('version', ''),
            '--zip-url', legacy_url,
            '--sha256', info.get('sha256', ''),
            '--target', target,
            '--parent-pid', str(os.getpid()),
        ]
        try:
            # 一般子行程 (無 detached 旗標); Windows 上子行程於父行程退出後仍繼續執行。
            subprocess.Popen(args, cwd=os.path.dirname(target), close_fds=True)
        except Exception as e:
            log.exception('failed to launch updater')
            return self._update_abort("無法更新", f"啟動更新器失敗:\n{e}")
        self._update_launched = True     # from here on the button stays off whatever happens
        log.info('updater launched (target=%s); quitting for swap', target)
        self.app.quit()

    # ------------------------------------------------------------------ #
    #  Hotkey
    # ------------------------------------------------------------------ #
    def on_ctrl_m(self):
        try:
            subprocess.Popen(['explorer', self.get_install_dir()])
        except Exception:
            log.exception('on_ctrl_m: failed to open install dir in explorer')

    # ------------------------------------------------------------------ #
    #  File helpers
    # ------------------------------------------------------------------ #
    def get_work_dir_list(self):
        self.work_dir_list = []
        if os.path.exists(self.work_dir_list_file):
            try:
                with open(self.work_dir_list_file, 'r') as f:
                    self.work_dir_list = json.load(f)
            except Exception:
                # 檔案損毀 / 被中斷寫入 (truncated JSON) 時, 退回空清單讓程式仍可啟動
                log.exception('get_work_dir_list: failed to read %s (fallback to empty list)',
                              self.work_dir_list_file)

    def get_tool_history(self):
        self.tool_history = ""
        if os.path.exists(self.tool_history_file):
            try:
                with open(self.tool_history_file, 'r') as f:
                    self.tool_history = json.load(f)
            except Exception:
                log.exception('get_tool_history: failed to read %s (fallback to empty)',
                              self.tool_history_file)

    def remove_duplicates(self, input_list):
        seen   = set()
        result = []
        for item in input_list:
            if item not in seen:
                seen.add(item)
                result.append(item)
        return result

    # ------------------------------------------------------------------ #
    #  Work-dir management
    # ------------------------------------------------------------------ #
    def _on_work_dir_activated(self, index):
        selected_value = self.choose_work_dir.currentText()
        self.add_work_dir_list(selected_value)

    def user_choose_work_dir(self):
        path = QFileDialog.getExistingDirectory(self, "選擇路徑")
        if path:
            self.add_work_dir_list(path)

    def add_work_dir_list(self, new_dir):
        self.work_dir_list = [new_dir] + self.work_dir_list
        self.work_dir_list = self.remove_duplicates(self.work_dir_list)
        try:
            with open(self.work_dir_list_file, 'w') as f:
                json.dump(self.work_dir_list, f)
        except Exception:
            # 寫入失敗不阻斷操作 (清單此次未持久化), 但要留下紀錄
            log.exception('add_work_dir_list: failed to write %s', self.work_dir_list_file)

        self.choose_work_dir.blockSignals(True)
        self.choose_work_dir.clear()
        self.choose_work_dir.addItems(self.work_dir_list)
        self.choose_work_dir.setCurrentIndex(0)
        self.choose_work_dir.blockSignals(False)

    # ------------------------------------------------------------------ #
    #  Update logic
    # ------------------------------------------------------------------ #
    def start_update(self):
        self._set_note_text(self.release_note_view, "")
        self.version_label.setText("")

        self.tool_history = self.choose_tool.currentText()
        try:
            with open(self.tool_history_file, 'w') as f:
                json.dump(self.tool_history, f)
        except Exception:
            # 記錄工具選擇失敗不應擋住開啟程式的流程
            log.exception('start_update: failed to write tool history %s', self.tool_history_file)

        log.info('start_update: tool=%s', self.tool_history)
        # 工具可同時列 NAS 與 GCS: 先走公司 RT NAS, NAS 不通才改 GCS (check_for_update 內切換)
        self.sources = setting_menu.sources(self.setting[self.choose_tool.currentText()])
        self.target = self.sources[0]
        self.ensure_work_dir()

    def check_work_dir(self):
        return bool(self.work_dir and os.path.exists(self.work_dir))

    def ensure_work_dir(self):
        self.work_dir = self.choose_work_dir.currentText()
        if not self.check_work_dir():
            self.user_choose_work_dir()
            self.work_dir = self.choose_work_dir.currentText()

        if self.check_work_dir():
            if self.needs_nas_login():
                fallback = self._next_source_url()
                if fallback is None:
                    if not self.prompt_nas_login():
                        log.info('ensure_work_dir: RT NAS login cancelled; not updating')
                        return
                elif nas_login_declined():
                    log.info('ensure_work_dir: no RT NAS login (declined earlier); using %s', fallback)
                    self.target = fallback
                elif not self.prompt_nas_login(intro=self._FIRST_LOGIN_INTRO):
                    log.info('ensure_work_dir: RT NAS login declined; GCS from now on (%s)', fallback)
                    mark_nas_login_declined()
                    self.target = fallback
            threading.Thread(target=self.check_for_update, daemon=True).start()

    # ------------------------------------------------------------------ #
    #  RT NAS (SFTP) 登入 —— 工具放在公司 NAS 時, 用使用者自己的網域帳號下載
    # ------------------------------------------------------------------ #
    @property
    def nas_store(self):
        store = self.__dict__.get('_nas_store')
        if store is None:
            store = self.__dict__['_nas_store'] = rtnas.CredentialStore()
        return store

    @nas_store.setter
    def nas_store(self, store):
        self.__dict__['_nas_store'] = store

    def nas_login_url(self):
        """此工具要登入的 NAS 網址: manifest 本身在 NAS 就用它; 否則用先前下載時
        碰到 NAS 登入問題的 zip 網址 (manifest 在 https、zip 在 NAS 的工具)。"""
        target = getattr(self, 'target', '')
        if rtnas.is_sftp_url(target):
            return target
        return self.__dict__.get('_nas_login_urls', {}).get(self._tool_key())

    def _tool_key(self):
        """目前工具的識別: 第一個來源的網址 (GCS+NAS 雙來源工具改走 NAS 後, self.target 會變)。"""
        return (getattr(self, 'sources', None) or [getattr(self, 'target', '')])[0]

    _FIRST_LOGIN_INTRO = "工具改從公司 RT NAS 下載 (按取消則改用 GCS, 之後不再詢問)"

    def _nas_source_url(self):
        """此工具在 NAS 上的 manifest 網址 (沒有 NAS 來源回 None); 也是離線開啟已安裝版本的 cache 鍵。"""
        for url in getattr(self, 'sources', None) or [getattr(self, 'target', '')]:
            if rtnas.is_sftp_url(url):
                return url
        return None

    def _next_source_url(self):
        """目前來源之後的下一個來源 (NAS 之後是 GCS); 已是最後一個回 None。"""
        sources = getattr(self, 'sources', None) or []
        target = getattr(self, 'target', '')
        if target not in sources:
            return None
        i = sources.index(target)
        return sources[i + 1] if i + 1 < len(sources) else None

    def _switch_source(self, reason):
        """背景 thread: 目前來源失敗 → 此工具改走下一個來源 (NAS 不通改 GCS)。沒有下一個回 False。
        NAS 拒絕已存的密碼 (例如公司改密碼): 忘掉它, 下次點選開啟時重新詢問。"""
        nxt = self._next_source_url()
        if not nxt:
            return False
        was = setting_menu.source_label(self.target)
        log.warning('%s failed for %s (%r); switching to %s', was, self.target, reason, nxt)
        if isinstance(reason, rtnas.AuthError) and self.nas_store.load() is not None:
            log.error('RT NAS login rejected; forgetting saved credentials')
            self.nas_store.clear()
        self.target = nxt
        if rtnas.is_sftp_url(nxt):
            self.signals.update_status.emit("GCS 無法連線, 改從公司 RT NAS 下載 …")
            self.signals.set_busy.emit(True)
        else:
            self.signals.update_status.emit("公司 RT NAS 無法連線, 改從 GCS 下載 …")
        return True

    def _remember_nas_url(self, url):
        """背景 thread: 記住目前工具需要 NAS 登入 (下次按開啟時於 GUI thread 詢問)。"""
        self.__dict__.setdefault('_nas_login_urls', {})[self._tool_key()] = url

    def needs_nas_login(self):
        """所選工具需要 RT NAS, 且這台電腦還沒存過 NAS 登入。https 工具永遠 False。"""
        return bool(self.nas_login_url()) and self.nas_store.load() is None

    def prompt_nas_login(self, url=None, intro=None):
        """GUI thread: 詢問網域帳密, 實際連線驗證通過才存 (DPAPI 加密)。取消或失敗回 False。
        url: 要登入的 NAS 網址 (預設 = 目前工具的); intro: 視窗說明的開頭句。
        任何意外 (網址格式、存檔失敗、build 缺 SFTP 元件) 都以訊息框告知, 不得讓視窗靜默消失。"""
        try:
            return self._prompt_nas_login(url, intro)
        except Exception as e:
            log.exception('prompt_nas_login: unexpected failure')
            QMessageBox.warning(self, "無法登入", f"RT NAS 登入時發生錯誤:\n{e}")
            return False

    def _prompt_nas_login(self, url=None, intro=None):
        host, port, _path = rtnas.parse_sftp_url(url or self.nas_login_url())
        dlg = NasLoginDialog(self, host, port, rtnas.default_username(), intro=intro)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return False
        self.nas_store.save(dlg.username, dlg.password)
        rtnas.reset_nas_down()      # the login just reached the NAS: try it again this run
        log.info('prompt_nas_login: saved RT NAS login for %s', dlg.username)
        return True

    def _open_installed_nas_tool(self):
        """連不上 NAS (不在公司內網): 若此工具已安裝, 直接開啟已安裝的版本 (不更新)。
        安裝資訊來自上次成功連線時存下的 manifest; 沒有記錄或執行檔不在就回傳 False。"""
        cached = load_nas_manifest_cache(self.get_install_dir(), self._nas_source_url() or '')
        if not cached or not cached.get('target_directory') or not cached.get('exe_name'):
            return False
        self.target_directory = self.get_install_dir() + "/" + cached['target_directory']
        self.exe_name = cached['exe_name']
        self.current_version = self.target_directory + "/" + (cached.get('current_version') or '')
        if not os.path.isfile(f"{self.target_directory}/{self.exe_name}"):
            return False
        self.get_current_version()
        installed = self.current_version_info.get('version') or cached.get('version') or '?'
        self.newest_version_info = {'version': installed}
        self.release_note = cached.get('release_note', '')
        log.info('offline: opening installed %s %s', self.exe_name, installed)
        self.start()
        self.signals.update_release.emit(
            f"當前版本 {installed} ({self._unreachable_where()}, 未檢查更新)", self.release_note)
        return True

    def _unreachable_where(self):
        if len(getattr(self, 'sources', None) or []) > 1:
            return "公司 RT NAS 與 GCS 都無法連線"
        return "無法連線公司 RT NAS"

    def _nas_auth_failed(self):
        """背景 thread: NAS 拒絕已存的帳密 → 忘掉它, 下次點選開啟時重新詢問。"""
        log.error('RT NAS login rejected; forgetting saved credentials')
        self.nas_store.clear()
        self.signals.update_status.emit("需要登入公司 RT NAS (或密碼已變更), 請再按一次開啟並輸入密碼")
        self.signals.set_btn_enabled.emit(True)

    def check_for_update(self):
        self.signals.show_status_frame.emit()
        self.signals.set_btn_enabled.emit(False)
        if rtnas.is_sftp_url(getattr(self, 'target', '')):
            self.signals.update_status.emit(_NAS_CONNECTING)
            self.signals.set_busy.emit(True)

        try:
            self._get_newest_version_any()
            self.get_current_version()
            self._prefer_newer_gcs()
            self.get_extract_info()

            if ('version' in self.current_version_info and
                    'version' in self.newest_version_info and
                    self.current_version_info['version'] == self.newest_version_info['version']):
                self.update_required = False
            else:
                self.update_required = True
            # NAS 人人可寫: 不接受「舊版但簽章有效」的 manifest 被放回來讓工具降版 (spec §27.5)。
            # https 工具維持原本「版本不同就更新」。
            if (self.update_required and rtnas.is_sftp_url(getattr(self, 'target', ''))
                    and self.current_version_info.get('version')
                    and not rtnas.is_newer(self.newest_version_info.get('version'),
                                           self.current_version_info['version'])):
                log.warning('check_for_update: NAS manifest %s is not newer than installed %s; '
                            'refusing to roll back', self.newest_version_info.get('version'),
                            self.current_version_info['version'])
                self.update_required = False
            log.info('check_for_update: update_required=%s (current=%s newest=%s)',
                     self.update_required,
                     self.current_version_info.get('version'),
                     self.newest_version_info.get('version'))

            self.signals.update_status.emit("下載更新")
            # daemon: 使用者關窗後, 行程不得為了等下載跑完而殘留背景 (非 daemon 會被
            # interpreter shutdown join 住, 之後還會憑空 Popen 工具視窗)
            threading.Thread(target=self.download_file, daemon=True).start()
        except rtnas.AuthError:
            self._nas_auth_failed()
        except rtnas.IntegrityError:
            log.exception('check_for_update: NAS manifest failed verification (target=%s)',
                          getattr(self, 'target', '?'))
            self.signals.update_status.emit("發佈檔簽章驗證失敗 (檔案可能被竄改), 未更新。請通知工具維護者")
            self.signals.set_btn_enabled.emit(True)
        except rtnas.RtnasError:
            log.exception('check_for_update: RT NAS unreachable (target=%s)', getattr(self, 'target', '?'))
            self._unreachable()
        except Exception as e:
            log.exception('check_for_update FAILED (target=%s)', getattr(self, 'target', '?'))
            if (isinstance(e, requests.RequestException) and not _missing_on_server(e, self.target)
                    and self._nas_source_url()):
                # NAS 與 GCS 都連不上: 已安裝就直接開啟 (與 NAS-only 工具離線時相同)
                self._unreachable()
                return
            if _missing_on_server(e, getattr(self, 'target', '')):
                msg = "檢查更新失敗: 伺服器上的版本檔不存在, 請通知工具維護者"
            else:
                msg = "檢查更新失敗, 請確認網路連線"
            self.signals.update_status.emit(_with_log(msg))
            self.signals.set_btn_enabled.emit(True)

    def _unreachable(self):
        """所有來源都連不上: 開啟已安裝的版本, 沒有就請使用者確認網路。"""
        if not self._open_installed_nas_tool():
            self.signals.update_status.emit(
                _NAS_UNREACHABLE if len(getattr(self, 'sources', None) or []) < 2 else
                "公司 RT NAS 與 GCS 都無法連線, 請確認已連上公司網路或 VPN 後再試")
            self.signals.set_btn_enabled.emit(True)

    def update_progress(self, downloaded, total_length):
        self.signals.update_progress.emit(downloaded, total_length)

    _MANIFEST_ATTRS = ('target', 'newest_version_info', 'target_directory', 'update_info',
                       'current_version', 'exe_name', 'release_note', 'current_version_info')

    def _prefer_newer_gcs(self):
        """The NAS answered with nothing newer than the installed version (or nothing is
        installed): a release whose NAS upload was skipped or failed is still on GCS, so ask GCS
        too. GCS wins only with a release newer than both the installed one and the NAS offer (an
        offer never steps back). Short timeout, and a GCS failure is not retried for
        _GCS_DOWN_SECONDS, so a PC that cannot reach GCS does not wait at every tool launch."""
        global _gcs_down_until
        installed = (getattr(self, 'current_version_info', None) or {}).get('version')
        gcs = self._next_source_url()
        if not (rtnas.is_sftp_url(getattr(self, 'target', '')) and gcs and not rtnas.is_sftp_url(gcs)):
            return
        nas_version = self.newest_version_info.get('version')
        if installed and rtnas.is_newer(nas_version, installed):
            return
        if time.monotonic() < _gcs_down_until:
            return
        try:
            r = requests.get(gcs, timeout=_GCS_CHECK_TIMEOUT)
            r.raise_for_status()
            gcs_manifest = json.loads(r.text)
            gcs_version = gcs_manifest.get('version')
        except Exception as e:
            _gcs_down_until = time.monotonic() + _GCS_DOWN_SECONDS
            log.info('check_for_update: GCS check failed (%s); the RT NAS answer stands', e)
            return
        if not (rtnas.is_newer(gcs_version, installed) and rtnas.is_newer(gcs_version, nas_version)):
            return
        log.warning('check_for_update: RT NAS has %s, GCS has newer %s; installing from GCS',
                    nas_version, gcs_version)
        saved = {k: getattr(self, k, None) for k in self._MANIFEST_ATTRS}
        try:
            self.target = gcs
            self.get_newest_version(manifest=gcs_manifest)
            self.get_current_version()
        except Exception:
            log.exception('check_for_update: reading the GCS manifest failed; the RT NAS answer stands')
            for k, v in saved.items():
                setattr(self, k, v)
            nas = self._nas_source_url()
            if nas and saved['newest_version_info']:
                save_nas_manifest_cache(self.get_install_dir(), nas, saved['newest_version_info'])

    def _get_newest_version_any(self):
        """依序從各來源讀 manifest (先 NAS, 不通 / 未登入 / 驗章失敗才 GCS); 最後一個的例外照常丟出。"""
        while True:
            try:
                self.get_newest_version()
                return
            except Exception as e:
                if isinstance(e, PermissionError) or not self._switch_source(e):
                    raise

    def get_newest_version(self, manifest=None):
        """manifest: the https manifest already read for self.target (not fetched again)."""
        log.info('get_newest_version: fetching %s', self.target)
        if manifest is not None and not rtnas.is_sftp_url(self.target):
            self.newest_version_info = manifest
            nas = self._nas_source_url()
            if nas:
                save_nas_manifest_cache(self.get_install_dir(), nas, manifest)
        elif rtnas.is_sftp_url(self.target):
            try:
                body = rtnas.fetch_url(self.target, store=self.nas_store)
            except rtnas.AuthError:
                self._remember_nas_url(self.target)
                raise
            # 公司 NAS 人人可寫: manifest 必須有受信任的簽章, 且 NAS 上的 zip 必須帶 sha256 (spec §27.5)
            manifest = rtnas.verify_signed_json(
                body, expected_path=rtnas.parse_sftp_url(self.target)[2])
            rtnas.require_sha256_for_sftp(manifest)
            self.newest_version_info = manifest
            save_nas_manifest_cache(self.get_install_dir(), self.target, manifest)
        else:
            r = requests.get(self.target, timeout=_HTTP_TIMEOUT)
            r.raise_for_status()
            self.newest_version_info = json.loads(r.text)
            nas = self._nas_source_url()
            if nas:
                # NAS+GCS 雙來源: 之後 NAS 與 GCS 都連不上時, 仍可開啟已安裝的版本
                save_nas_manifest_cache(self.get_install_dir(), nas, self.newest_version_info)
        self.target_directory    = self.get_install_dir() + "/" + self.newest_version_info["target_directory"]
        self.update_info         = self.newest_version_info['update_info']
        self.current_version     = self.target_directory + "/" + self.newest_version_info["current_version"]
        self.exe_name            = self.newest_version_info["exe_name"]
        self.release_note        = self.newest_version_info.get("release_note", "")
        log.info('get_newest_version: newest=%s exe=%s target_dir=%s',
                 self.newest_version_info.get('version'), self.exe_name, self.target_directory)

    def get_current_version(self):
        version_info = {}
        if os.path.isfile(self.current_version):
            try:
                with open(self.current_version, "r") as f:
                    version_info = json.loads(f.read())
            except Exception:
                log.exception('get_current_version: failed to read %s (treated as no version)',
                              self.current_version)
        self.current_version_info = version_info

    def set_current_version(self, version_info):
        try:
            with open(self.current_version, "w") as f:
                f.write(json.dumps(version_info))
            log.info('set_current_version: wrote %s to %s', version_info, self.current_version)
        except Exception:
            log.exception('set_current_version: failed to write %s', self.current_version)

    def get_zip_file_name(self, url):
        return url.split("/")[-1]

    def get_extract_info(self):
        self.extract_info = []
        self.sha_by_url = {}
        for info in self.update_info:
            if info.get("sha256"):
                self.sha_by_url[info["url"]] = info["sha256"]
            url        = info["url"]
            overwrite  = info["overwrite"]
            extract_to = info["extract_to"]
            extract_path = self.work_dir if extract_to == "work_dir" else self.target_directory
            self.extract_info.append((url, extract_path, overwrite))
        log.info('get_extract_info: %d item(s) to process', len(self.extract_info))

    def download_file(self):
        # 進行中旗標: closeEvent 據此警告 — daemon 下載執行緒會在關窗時被凍結,
        # 可能留下解壓到一半的目錄 (overwrite=False 項目會被 case2 誤判為已安裝)
        self._install_busy = True
        failure  = None      # 第一個失敗的 InstallResult (後面項目的成功不得蓋掉)
        zip_path = None

        # preflight: PCDV 權限異常 (ACL 被改壞) 在下載前就攔 —
        # 等 extractall 半途炸掉才發現, 目錄已污染且訊息無從分類
        try:
            install_dir = self.get_install_dir()
            dir_writable = update_install.probe_writable(install_dir)
        except OSError:
            log.exception('download_file: get_install_dir failed (視同權限異常)')
            dir_writable = False
        if not dir_writable:
            self._report_permission_denied()
            self._install_busy = False
            return

        # 更新會覆蓋既有安裝 → 先確認該目錄下沒有工具還在執行
        # (上次忘記關的不在 self.processes, 須全域掃; 全新安裝沒東西可覆蓋, 免掃)
        target_dir = getattr(self, 'target_directory', None)
        if (self.update_required and target_dir
                and os.path.isdir(target_dir) and os.listdir(target_dir)):
            try:
                running = update_install.procs_under(
                    target_dir, update_install.snapshot_processes())
            except Exception:
                # 掃描失敗不擋更新 — 鎖檔真發生時 promote 會分類成 locked
                log.exception('download_file: process scan failed (略過, 照常更新)')
                running = []
            stop_args = (getattr(self, 'newest_version_info', None) or {}).get('stop_args')
            exe_name = getattr(self, 'exe_name', '')
            if running and isinstance(stop_args, list) and stop_args and exe_name:
                # 背景常駐的工具 (Cue) 自帶優雅關閉指令: 先請舊版自己停下, 再照常更新
                exe_path = os.path.join(target_dir, exe_name)
                log.info('download_file: %s still running %s; asking it to stop (%s)',
                         exe_name, running, stop_args)
                self.signals.update_status.emit("正在關閉背景執行中的舊版, 稍後自動更新 …")
                running = update_install.stop_tool(exe_path, [str(a) for a in stop_args], target_dir)
            if running:
                log.error('download_file: tools still running under %s: %s',
                          target_dir, running)
                self.signals.update_status.emit("偵測到工具仍在執行中, 請關閉工具後再更新")
                self.signals.set_btn_enabled.emit(True)
                self._install_busy = False
                return
        current_url = ''
        try:
            for url, extract_dir, en_overwrite in self.extract_info:
                current_url = url
                log.info('download_file: url=%s extract_dir=%s overwrite=%s',
                         url, extract_dir, en_overwrite)

                zip_file_name = self.get_zip_file_name(url)
                dir_name      = zip_file_name.replace('.zip', '')
                # zip 暫存於 ~/PCDV 下的絕對路徑 + 唯一暫存名:
                #  - 裸檔名會落在行程 CWD (捷徑「開始位置」、唯讀共享、System32...),
                #    部分使用者的 CWD 不可寫, open() 直接 Errno 13 (2026-08 使用者災情)
                #  - 不可暫存在 extract_dir: work_dir 項目會把暫存檔寫進使用者專案
                #    目錄, 同名檔案 (如 input.zip) 會被截斷後刪除
                zip_path = os.path.join(self.get_install_dir(),
                                        f'{zip_file_name}.{os.getpid()}.part')

                case1 = self.update_required and en_overwrite
                case2 = not en_overwrite and not os.path.exists(f"{extract_dir}/{dir_name}")

                if case1 or case2:
                    log.info('download_file: downloading %s -> %s', url, zip_path)
                    self.signals.update_status.emit(
                        f"下載中 (來源: {setting_menu.source_label(url)}) ...")
                    downloaded = self._fetch_to_file(url, zip_path, zip_file_name)
                    log.info('download_file: download done %d bytes -> %s',
                             downloaded, zip_path)

                    self.signals.update_status.emit("安裝中 ...")
                    # 任一項目失敗都不得寫版本檔, 否則壞掉的安裝永遠不會再被重抓
                    res = self.extract_zip(zip_path, extract_dir)
                    if not res.ok and failure is None:
                        failure = res
                else:
                    log.info('download_file: skip %s (already present / no update needed)', url)
        except rtnas.AuthError as e:
            self._discard_temp_zip(zip_path)
            self._install_busy = False
            if not self._restart_from_next_source(e):
                self._nas_auth_failed()
            return
        except rtnas.IntegrityError as e:
            log.exception('download_file: SHA-256 mismatch — not installing')
            self._discard_temp_zip(zip_path)
            if self._restart_from_next_source(e):
                self._install_busy = False
                return
            self.signals.update_status.emit("下載的檔案驗證失敗 (內容與發佈版本不符), 未安裝。請稍後再試或通知工具維護者")
            self.signals.set_btn_enabled.emit(True)
            self._install_busy = False
            return
        except PermissionError:
            # 寫檔被拒與網路無關, 須分開講清楚, 使用者/IT 才不會往網路方向查
            log.exception('download_file FAILED (寫檔被拒; cwd=%s)', os.getcwd())
            self._discard_temp_zip(zip_path)
            self.signals.update_status.emit(_with_log("下載失敗: 檔案寫入被拒 (權限不足)"))
            self.signals.set_btn_enabled.emit(True)
            self._install_busy = False
            return
        except Exception as e:
            log.exception('download_file FAILED (下載或安裝過程發生例外)')
            self._discard_temp_zip(zip_path)
            if self._restart_from_next_source(e):
                # NAS 斷線 / 讀取被拒 / 漏檔: 整個工具改從 GCS 重新檢查並下載
                self._install_busy = False
                return
            if _missing_on_server(e, current_url):
                msg = "下載失敗: 伺服器上的發佈檔不存在, 請通知工具維護者"
            else:
                msg = "下載失敗, 請確認網路連線"
            self.signals.update_status.emit(_with_log(msg))
            self.signals.set_btn_enabled.emit(True)
            self._install_busy = False
            return

        self._install_busy = False
        if failure is None:
            self.signals.update_status.emit("安裝完成")
            self.set_current_version({'version': self.newest_version_info['version']})
            self.start()
        else:
            log.error('download_file: install failed (kind=%s detail=%s)',
                      failure.kind, failure.detail)
            if failure.kind == update_install.KIND_DENIED:
                self._report_permission_denied()
            else:
                self.signals.update_status.emit(
                    update_install.FAIL_MESSAGES.get(failure.kind,
                                                     update_install.FAIL_MESSAGES['error']))
                self.signals.set_btn_enabled.emit(True)

    def _restart_from_next_source(self, reason):
        """背景 thread: 下載途中目前來源失敗 (NAS 斷線 / 驗章不符) → 整個工具改從下一個來源
        (GCS) 重新檢查並下載 (版本以該來源的 manifest 為準)。沒有下一個來源回 False。"""
        if not self._switch_source(reason):
            return False
        threading.Thread(target=self.check_for_update, daemon=True).start()
        return True

    def _fetch_to_file(self, url, zip_path, zip_file_name):
        """下載 url 到 zip_path, 回傳 bytes 數。sftp:// 走 RT NAS, 其餘走 requests;
        manifest 有 sha256 時兩者都驗證, 不符丟 rtnas.IntegrityError。"""
        expected = getattr(self, 'sha_by_url', {}).get(url)
        if rtnas.is_sftp_url(url):
            self.signals.update_status.emit(_NAS_CONNECTING)
            self.signals.set_busy.emit(True)
            try:
                session, remote = rtnas.connect_url(url, store=self.nas_store)
            except rtnas.AuthError:
                self._remember_nas_url(url)
                raise
            self.signals.update_status.emit("下載中 (來源: NAS) ...")
            with session as sftp:
                return rtnas.download_to_file(sftp, remote, zip_path, expected_sha256=expected,
                                              progress_cb=self.update_progress)
        with requests.get(url, stream=True, timeout=_HTTP_TIMEOUT) as r:
            r.raise_for_status()
            try:
                total_length = int(r.headers.get('content-length'))
            except Exception:
                total_length = 36408565
            downloaded = 0
            next_mark  = _LOG_EVERY_BYTES
            with open(zip_path, 'wb') as f:
                for chunk in r.iter_content(chunk_size=8192):
                    if chunk:
                        downloaded += len(chunk)
                        f.write(chunk)
                        self.update_progress(downloaded, total_length)
                        if downloaded >= next_mark:
                            log.info('download_file progress: %d/%d bytes (%s)',
                                     downloaded, total_length, zip_file_name)
                            next_mark += _LOG_EVERY_BYTES
        if expected and rtnas.sha256_file(zip_path).lower() != expected.lower():
            raise rtnas.IntegrityError(f'SHA-256 mismatch for {url}')
        return downloaded

    def _report_permission_denied(self):
        """權限異常的統一出口: 狀態訊息 + 修復引導 (icacls 指令, VS Code / PowerShell)。"""
        self.signals.update_status.emit(
            update_install.FAIL_MESSAGES[update_install.KIND_DENIED])
        try:
            plan = update_install.build_repair_plan(self.get_install_dir())
            self.signals.show_repair.emit(plan.command, plan.vscode_available)
        except Exception:
            log.exception('_report_permission_denied: build_repair_plan failed')
        self.signals.set_btn_enabled.emit(True)

    def start(self):
        self.signals.update_release.emit(
            f"當前版本 {self.newest_version_info['version']} "
            f"(來源: {setting_menu.source_label(getattr(self, 'target', ''))})",
            f"{self.release_note}"
        )
        self.signals.update_status.emit("更新完成, 程式已自動開啟")
        self.update_progress(1, 1)
        self.signals.hide_status_frame.emit()
        self.signals.set_btn_enabled.emit(True)

        self.target_directory = self.target_directory.replace('\\', '/')
        exe_path = f"{self.target_directory}/{self.exe_name}"
        log.info('start: launching %s (work_dir=%s)', exe_path, self.work_dir)
        try:
            proc = subprocess.Popen([exe_path, self.work_dir], cwd=self.target_directory)
        except Exception:
            log.exception('start: failed to launch %s', exe_path)
            self.signals.update_status.emit(_with_log("啟動程式失敗, 請確認檔案是否存在"))
            return
        # start() 跑在 worker thread; 不直接 append (避免與 GUI thread 的 list 重建競態),
        # 改以 queued signal 把紀錄交給 GUI thread 處理
        record = {
            'popen': proc,
            'tool': self.tool_history,
            'work_dir': self.work_dir,
            'label': f"{self.tool_history}  ({self.work_dir})",
        }
        log.info('start: launched pid=%s tool=%s', getattr(proc, 'pid', '?'), self.tool_history)
        self.signals.process_added.emit(record)

    @staticmethod
    def _discard_temp_zip(zip_path):
        """best-effort 移除下載暫存檔 (半截檔不可殘留; 失敗僅記 log, 不擋錯誤回報)。"""
        if not zip_path:
            return
        try:
            if os.path.exists(zip_path):
                os.remove(zip_path)
        except OSError:
            log.warning('could not remove temp zip %s', zip_path, exc_info=True)

    def extract_zip(self, zip_file_name, extract_dir):
        # staging 進位 (update_install): 解壓失敗不污染正式目錄, 失敗附分類
        # (locked/denied/corrupt), 供 download_file 給出正確指示
        log.info('extract_zip: %s -> %s', zip_file_name, extract_dir)
        result = update_install.install_zip_staged(
            zip_file_name, extract_dir, self.get_install_dir())

        try:
            if os.path.exists(zip_file_name):
                os.remove(zip_file_name)
        except Exception:
            log.exception('extract_zip: failed to remove temp zip %s', zip_file_name)

        return result

    # ------------------------------------------------------------------ #
    #  Process panel
    # ------------------------------------------------------------------ #
    def toggle_process_panel(self):
        # 只切換使用者意圖, 實際版面交由 _sync_panel 調和
        self.panel_collapsed = not self.panel_collapsed
        self._sync_panel()

    def _add_process(self, record):
        """GUI thread slot: 由 worker thread 的 process_added signal 觸發, 在主執行緒 append。"""
        self.processes.append(record)
        self.refresh_process_panel()

    def refresh_process_panel(self):
        # 移除已結束的 process (僅在 GUI thread 執行)
        self.processes = [r for r in self.processes if r['popen'].poll() is None]

        # 以 Tool Name 排序後填入表格
        records = sorted(self.processes, key=lambda r: r['tool'].lower())

        self.process_table.setRowCount(len(records))
        for row, record in enumerate(records):
            tool_item = QTableWidgetItem(record['tool'])
            tool_item.setToolTip(record['label'])
            self.process_table.setItem(row, 0, tool_item)

            path_item = QTableWidgetItem(record['work_dir'])
            path_item.setToolTip(record['work_dir'])
            self.process_table.setItem(row, 1, path_item)

            close_btn = QPushButton("關閉")
            close_btn.setFont(self.default_font)
            close_btn.setStyleSheet(
                "QPushButton { background-color: #D83B01; color: white; border: none; border-radius: 4px; padding: 2px 12px; }"
                "QPushButton:hover { background-color: #C23501; }"
                "QPushButton:pressed { background-color: #A32D01; }"
            )
            close_btn.clicked.connect(lambda checked=False, r=record: self.close_process(r))
            self.process_table.setCellWidget(row, 2, close_btn)

        self._sync_panel()

    def _can_compensate(self):
        """視窗最大化時 resize() 無效; 此時略過 (左側為固定寬, 正確性不受影響, 僅外觀有空隙)。"""
        return not (self.isMaximized() or bool(self.windowState() & Qt.WindowState.WindowMaximized))

    def _sync_panel(self):
        """唯一的狀態調和處: 依 (是否有 process, panel_collapsed) 決定面板狀態與視窗大小。

        由 refresh_process_panel (timer / process_added) 與 toggle_process_panel 共同呼叫,
        所以週期性刷新不會把使用者手動縮合的面板強制展開。
        """
        count = len(self.processes)
        has   = count > 0

        # 數量顯示 (標題與 rail 徽章)
        self.process_title.setText(f"執行中的程式 ({count})")
        self.rail_badge.setText(str(count))

        if not has:
            state = 'hidden'
        elif self.panel_collapsed:
            state = 'collapsed'
        else:
            state = 'expanded'

        # 切換內容可見性 (idempotent)。縮合時表格隱藏, 其 minimumWidth(360) 不再參與版面
        self.expanded_container.setVisible(state == 'expanded')
        self.collapsed_rail.setVisible(state == 'collapsed')

        if state == self._panel_state:
            return
        self._panel_state = state
        self._apply_panel_geometry(state)

    def _apply_panel_geometry(self, state):
        """設定面板固定寬度, 並把視窗縮放成剛好容納 (左側固定寬 + 間距 + 面板)。

        左側為固定寬, 中間有彈性 stretch, 因此即使 resize 被夾住 (例如最大化), 左側也絕不位移,
        最壞只是中間出現空隙。activate() 先讓版面重算最小寬, 避免縮小時被尚未更新的舊 min 夾住。
        """
        panel_w = {'hidden': 0,
                   'collapsed': self.PANEL_COLLAPSED_W,
                   'expanded':  self.PANEL_EXPANDED_W}[state]
        visible = state != 'hidden'

        if visible:
            self.process_frame.setFixedWidth(panel_w)
            self.process_frame.show()
        else:
            self.process_frame.hide()

        # 強制版面同步重算, 使視窗最小寬反映新的面板寬度 (否則縮小 resize 會被舊 min 夾住)
        self.outer_layout.activate()
        if self.layout() is not None:
            self.layout().activate()

        # 視窗縮放成剛好容納內容 (左側固定 + 間距 + 面板)。純為外觀, 左側固定寬故不受影響
        if self._can_compensate():
            target = self.LEFT_W + 2 * self._margin + self._gap + panel_w
            self.resize(target, self.height())

    def _slot_show_repair(self, command, vscode_available):
        """權限修復指引: 指令由使用者自己在 VS Code terminal / PowerShell 執行 —
        本程式 (Nuitka exe) 不代跑 icacls, 避免觸發端點防護的行為偵測。"""
        where = ("VS Code 的 Terminal (上方選單 Terminal → New Terminal)"
                 if vscode_available else "PowerShell (開始選單搜尋 PowerShell)")
        box = QMessageBox(self)
        box.setWindowTitle("修復資料夾權限")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(
            "PCDV 資料夾權限異常, 更新無法寫入。\n\n"
            f"請開啟 {where},\n貼上下方指令執行後, 再重試更新:\n\n"
            f"{command}\n\n"
            "若仍失敗, 請聯絡 IT 檢查資料夾擁有者。\n"
            "請勿改用系統管理員身分執行本程式 — 那會讓權限問題更難修復。"
        )
        copy_btn = box.addButton("複製指令", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        if box.clickedButton() is copy_btn:
            QApplication.clipboard().setText(command)

    def close_process(self, record):
        popen = record['popen']
        if popen.poll() is None:
            log.info('close_process: terminating %s', record.get('label'))
            try:
                # kill tree: terminate() 只殺直接子行程, 工具再生的子行程會殘留
                # 並繼續鎖住安裝目錄 (「沒關乾淨」導致更新失敗的來源)
                update_install.kill_process_tree(popen.pid)
            except Exception:
                log.exception('close_process: kill failed for %s', record.get('label'))
        self.refresh_process_panel()

    def closeEvent(self, event):
        # 先停掉輪詢, 避免確認對話框 (內含巢狀事件迴圈) 期間還在重建表格 / 縮放視窗
        self.process_timer.stop()

        # 安裝進行中: daemon 下載執行緒會在關窗時被凍結, overwrite=False 項目
        # 若解壓到一半, 之後會被 case2 誤判為已安裝且永不自我修復 — 先警告
        if self._install_busy:
            reply = QMessageBox.question(
                self,
                "安裝進行中",
                "工具正在下載 / 安裝中, 現在關閉可能造成安裝不完整。\n確定要關閉嗎？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                self.process_timer.start(1500)   # 取消關閉 -> 恢復輪詢
                event.ignore()
                return

        running = [r for r in self.processes if r['popen'].poll() is None]
        if running:
            names = "\n".join(f"  • {r['label']}" for r in running)
            reply = QMessageBox.question(
                self,
                "尚有程式執行中",
                f"以下程式尚未關閉：\n\n{names}\n\n是否要一併關閉這些程式？",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes,
            )
            if reply == QMessageBox.StandardButton.Cancel:
                self.process_timer.start(1500)   # 取消關閉 -> 恢復輪詢
                event.ignore()
                return
            if reply == QMessageBox.StandardButton.Yes:
                for r in running:
                    if r['popen'].poll() is None:
                        log.info('closeEvent: terminating %s', r.get('label'))
                        try:
                            # kill tree: 子行程殘留會繼續鎖住安裝目錄 (下次更新失敗)
                            update_install.kill_process_tree(r['popen'].pid)
                        except Exception:
                            # 單一程序關閉失敗不應擋住視窗關閉
                            log.exception('closeEvent: kill failed for %s', r.get('label'))
        event.accept()


def create_loading_splash(app):
    """程式啟動瞬間顯示的載入畫面 (macOS 風格卡片)。

    在下載設定檔 / 建立主視窗等耗時工作「之前」先顯示, 主視窗就緒後由呼叫端關閉。
    讓使用者一打開程式就立即看到畫面, 不會有開啟初期的空白延遲感。
    """
    splash = QWidget(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
    splash.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    splash.setFixedSize(360, 170)

    card = QFrame(splash)
    card.setObjectName("splashCard")
    card.setGeometry(0, 0, 360, 170)
    card.setStyleSheet(
        "#splashCard { background-color: #2B2B2B; border: 1px solid #3F3F46; border-radius: 12px; }"
    )
    v = QVBoxLayout(card)
    v.setContentsMargins(24, 24, 24, 24)
    v.setSpacing(12)
    v.addStretch()

    pix = QPixmap(get_bundled_path('realtek.png'))
    if not pix.isNull():
        logo = QLabel()
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo.setStyleSheet("background: transparent;")
        logo.setPixmap(pix.scaledToHeight(46, Qt.TransformationMode.SmoothTransformation))
        v.addWidget(logo)

    title = QLabel(f'PCDV DV Utility {AutoUpdateGUI.version}')
    title.setFont(QFont("Microsoft JhengHei", 13, QFont.Weight.Bold))
    title.setStyleSheet("color: #FFFFFF; background: transparent;")
    title.setAlignment(Qt.AlignmentFlag.AlignCenter)
    v.addWidget(title)

    sub = QLabel("載入中…")
    sub.setFont(QFont("Microsoft JhengHei", 10))
    sub.setStyleSheet("color: #A0A0A0; background: transparent;")
    sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
    v.addWidget(sub)
    v.addStretch()

    # 置中於主螢幕 (primaryScreen() 可能為 None: 無顯示器 / session-0 / RDP 重連競態)
    screen = app.primaryScreen()
    if screen is not None:
        geo = screen.availableGeometry()
        splash.move(geo.center().x() - splash.width() // 2,
                    geo.center().y() - splash.height() // 2)
    return splash


if __name__ == "__main__":
    log.info('=' * 60)
    # cwd 一併記錄: 相對路徑類災情 (如寫檔 Errno 13) 一眼就能看出啟動情境
    log.info('DV Utility starting (version=%s, log dir=%s, cwd=%s)',
             _read_app_version(), _get_log_dir(), os.getcwd())

    # 清掉上次更新留下的舊 exe 備份 (*.bak); 趁舊行程已退出, 放在最前面
    try:
        update_check.cleanup_stale_backup()
    except Exception:
        log.exception('cleanup_stale_backup failed (non-fatal)')

    # put the signed updater built into this exe in place when the one on disk is older
    # (background; the update button waits for it)
    start_updater_refresh()

    # Windows 工作列圖示需要設定 AppUserModelID
    windll.shell32.SetCurrentProcessExplicitAppUserModelID('Realtek.PCDV.DVUtility')

    app = QApplication(sys.argv)
    app.setStyle("Fusion")   # 一致的扁平基底, QSS 子控制項 (下拉箭頭/進度條) 才能穩定渲染

    # 一打開程式就立即顯示載入畫面 (在下載設定檔 / 建立主視窗之前)
    splash = create_loading_splash(app)
    splash.show()
    app.processEvents()      # 立即繪製 splash; 之後的同步初始化期間它會持續顯示

    if _is_packaged_exe():
        if rt_support is None:          # build made without its build dependency
            log.warning('rt: e4')
            splash.close()
            sys.exit(3)
        _RUNTIME_TOOLS = rt_support.enabled_tools()
        if "DVUtility" not in _RUNTIME_TOOLS:
            log.warning('rt: e3')
            splash.close()
            rt_support.show_notice("DV Utility")
            sys.exit(3)

    try:
        inst = AutoUpdateGUI(app)   # 下載設定檔 + 建立主視窗 (期間 splash 持續顯示)
        inst.show()
        app.processEvents()         # 先讓主視窗上屏, 再關閉 splash, 避免中間出現空畫面
    except Exception:
        log.exception('Fatal error during startup')
        try:
            QMessageBox.critical(
                None, "啟動失敗",
                "程式啟動時發生錯誤, 請確認網路連線後重試。\n\n"
                f"詳細記錄檔:\n{_get_log_dir()}\\dv_utility.log",
            )
        except Exception:
            pass
        sys.exit(1)
    finally:
        splash.close()
        splash.deleteLater()

    log.info('DV Utility main window shown, entering event loop')
    sys.exit(app.exec())
