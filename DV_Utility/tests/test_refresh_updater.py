"""DV_Utility puts the dv_updater.exe built into it beside itself when the one there is older.

12-09: an update swaps only DV_Utility.exe, so a 10-14 updater stayed and failed on every
sftp:// release. No Windows version resources here: version_of is replaced.
"""
import os
import shutil
import sys
import threading
import time

import pytest

import update_check as uc


def _setup(tmp_path, disk=b'OLD-UPD', bundled=b'NEW-UPD'):
    exe = tmp_path / 'app' / 'DV_Utility.exe'
    exe.parent.mkdir()
    exe.write_bytes(b'APP')
    if disk is not None:
        (exe.parent / 'dv_updater.exe').write_bytes(disk)
    b = tmp_path / 'cache' / 'dv_updater.exe'
    b.parent.mkdir()
    b.write_bytes(bundled)
    return exe, b


def _versions(disk, bundled):
    return lambda p: bundled if 'cache' in str(p) else disk


def test_older_updater_is_replaced(tmp_path):
    exe, b = _setup(tmp_path)
    r = uc.refresh_updater(str(b), exe=str(exe), version_of=_versions((2026, 10, 14, 0), (2026, 12, 9, 0)))
    assert r == 'replaced'
    assert (exe.parent / 'dv_updater.exe').read_bytes() == b'NEW-UPD'
    assert not (exe.parent / 'dv_updater.exe.new').exists()


def test_updater_without_version_counts_as_oldest(tmp_path):
    exe, b = _setup(tmp_path)
    assert uc.refresh_updater(str(b), exe=str(exe), version_of=_versions((0, 0, 0, 0), (2026, 12, 8, 0))) == 'replaced'


def test_missing_updater_is_put_in_place(tmp_path):
    exe, b = _setup(tmp_path, disk=None)
    assert uc.refresh_updater(str(b), exe=str(exe), version_of=_versions((0, 0, 0, 0), (2026, 12, 8, 0))) == 'replaced'
    assert (exe.parent / 'dv_updater.exe').read_bytes() == b'NEW-UPD'


@pytest.mark.parametrize('disk', [(2026, 12, 8, 0), (2027, 1, 1, 0)])
def test_same_or_newer_updater_is_kept(tmp_path, disk):
    exe, b = _setup(tmp_path, disk=b'KEEP')
    assert uc.refresh_updater(str(b), exe=str(exe), version_of=_versions(disk, (2026, 12, 8, 0))) == 'current'
    assert (exe.parent / 'dv_updater.exe').read_bytes() == b'KEEP'


def test_no_bundled_copy(tmp_path):
    exe, _ = _setup(tmp_path)
    assert uc.refresh_updater(str(tmp_path / 'nope.exe'), exe=str(exe)) == 'missing'
    assert uc.refresh_updater(None, exe=str(exe)) == 'missing'


def test_locked_updater_is_retried_then_left(tmp_path, monkeypatch):
    exe, b = _setup(tmp_path)
    calls, logs = [], []
    real = uc.os.replace

    def locked(src, dst):
        calls.append(dst)
        raise PermissionError('in use')
    monkeypatch.setattr(uc.os, 'replace', locked)
    r = uc.refresh_updater(str(b), exe=str(exe), version_of=_versions((2026, 10, 14, 0), (2026, 12, 9, 0)),
                           attempts=3, delay=0, log=logs.append)
    monkeypatch.setattr(uc.os, 'replace', real)
    assert r == 'failed' and len(calls) == 3
    assert (exe.parent / 'dv_updater.exe').read_bytes() == b'OLD-UPD'
    assert not (exe.parent / 'dv_updater.exe.new').exists()
    assert any('failed' in m for m in logs)


def test_a_bad_copy_never_becomes_the_updater(tmp_path, monkeypatch):
    exe, b = _setup(tmp_path)
    monkeypatch.setattr(uc.shutil, 'copyfile', lambda src, dst: open(dst, 'wb').write(b'NEW'))  # cut off
    r = uc.refresh_updater(str(b), exe=str(exe), version_of=_versions((2026, 10, 14, 0), (2026, 12, 9, 0)),
                           attempts=2, delay=0)
    assert r == 'failed'
    assert (exe.parent / 'dv_updater.exe').read_bytes() == b'OLD-UPD'


def test_file_version_reads_a_real_exe_under_any_name(tmp_path):
    v = uc.file_version(sys.executable)
    assert isinstance(v, tuple) and len(v) == 4 and v > (0, 0, 0, 0)
    b = tmp_path / 'dv_updater.bin'                 # the bundled copy is not named .exe
    shutil.copyfile(sys.executable, b)
    assert uc.file_version(b) == v
    assert uc.file_version(__file__) == (0, 0, 0, 0)


def test_zero_attempts_returns_failed(tmp_path):
    exe, b = _setup(tmp_path)
    assert uc.refresh_updater(str(b), exe=str(exe), version_of=_versions((1, 0, 0, 0), (2, 0, 0, 0)),
                              attempts=0) == 'failed'


def test_temp_copies_have_names_of_their_own_and_stale_ones_go(tmp_path, monkeypatch):
    exe, b = _setup(tmp_path)
    stale = exe.parent / 'dv_updater.abc.new'
    stale.write_bytes(b'x')
    old = time.time() - 3600
    os.utime(stale, (old, old))
    fresh = exe.parent / 'dv_updater.def.new'      # another instance's copy in progress
    fresh.write_bytes(b'y')
    seen = []
    real = shutil.copyfile
    monkeypatch.setattr(uc.shutil, 'copyfile', lambda s, d: seen.append(d) or real(s, d))
    assert uc.refresh_updater(str(b), exe=str(exe), version_of=_versions((1, 0, 0, 0), (2, 0, 0, 0))) == 'replaced'
    assert not stale.exists() and fresh.exists()
    assert seen and os.path.basename(seen[0]) not in ('dv_updater.exe.new', 'dv_updater.def.new')


# -- DV_Utility: the update button launches the refreshed updater, once ----------------------

class _Label:
    def __init__(self, text='發現新版本 v20261210'):
        self._t = text

    def setText(self, t):
        self._t = t

    def text(self):
        return self._t


class _Button:
    def __init__(self):
        self.enabled = True

    def setEnabled(self, v):
        self.enabled = v


class _Loop:
    """Stands in for the Qt event loop: QTimer.singleShot queues, run() fires them in order."""
    def __init__(self):
        self.queue = []

    def singleShot(self, ms, ctx, fn):
        self.queue.append((ms, fn))

    def run(self, until=lambda: False, limit=1000):
        n = 0
        while self.queue and n < limit and not until():
            ms, fn = self.queue.pop(0)
            time.sleep(ms / 1000 / 30)     # 30x faster than real
            fn()
            n += 1
        return n


def _gui(monkeypatch, tmp_path, info, packaged=False):
    import dv_utility
    exe = tmp_path / 'DV_Utility.exe'
    exe.write_bytes(b'APP')
    (tmp_path / 'dv_updater.exe').write_bytes(b'UPD')
    inst = dv_utility.AutoUpdateGUI.__new__(dv_utility.AutoUpdateGUI)
    inst._update_info = info
    inst.update_label = _Label()
    inst.update_button = _Button()
    quit_calls = []
    inst.app = type('A', (), {'quit': lambda self: quit_calls.append(1)})()
    monkeypatch.setattr(uc, 'launcher_exe', lambda: str(exe))
    monkeypatch.setattr(uc, '_is_packaged', lambda: packaged)
    launched = []
    monkeypatch.setattr(dv_utility.subprocess, 'Popen', lambda args, **k: launched.append(args))
    loop = _Loop()
    monkeypatch.setattr(dv_utility, 'QTimer', loop)
    monkeypatch.setattr(dv_utility, '_updater_refresh', None)
    monkeypatch.setattr(dv_utility, '_updater_refresh_result', 'current')
    return dv_utility, inst, launched, quit_calls, loop


def _arg(args, name):
    return args[args.index(name) + 1]


GCS = uc.GCS_ZIP_PREFIX + 'DV_Utility.zip'


def test_update_hands_old_updaters_the_gcs_zip(monkeypatch, tmp_path):
    info = {'version': 'v20261210', 'zip_url': 'sftp://rt-nas.realsil.com.cn/x/DV_Utility.zip', 'sha256': 'abc',
            'gcs_zip_url': GCS}
    dvu, inst, launched, quit_calls, _ = _gui(monkeypatch, tmp_path, info)
    inst.on_update_clicked()
    assert _arg(launched[0], '--zip-url') == GCS
    assert _arg(launched[0], '--sha256') == 'abc' and quit_calls == [1]


def _running(seconds):
    t = threading.Thread(target=time.sleep, args=(seconds,), daemon=True)
    t.start()
    return t


def test_update_waits_for_the_refresh_and_clicks_twice_launch_once(monkeypatch, tmp_path):
    dvu, inst, launched, _, loop = _gui(monkeypatch, tmp_path, {'version': 'v1', 'zip_url': GCS, 'sha256': 'a'})
    t = _running(0.3)
    monkeypatch.setattr(dvu, '_updater_refresh', t)
    inst.on_update_clicked()
    inst.on_update_clicked()                          # second click while waiting
    assert launched == [] and not inst.update_button.enabled
    assert inst.update_label.text() == '準備更新中 …'
    loop.run(until=lambda: bool(launched))
    t.join()
    loop.run()
    assert len(launched) == 1


def test_timeout_asks_to_click_again_and_starts_no_second_refresh(monkeypatch, tmp_path):
    dvu, inst, launched, _, loop = _gui(monkeypatch, tmp_path, {'version': 'v1', 'zip_url': GCS, 'sha256': 'a'},
                                        packaged=True)
    monkeypatch.setattr(dvu, '_updater_refresh_result', None)       # still running
    monkeypatch.setattr(dvu, '_updater_refresh', _running(5))
    monkeypatch.setattr(inst, '_UPDATE_WAIT_MAX_MS', 900, raising=False)
    started, boxes = [], []
    monkeypatch.setattr(dvu, 'refresh_updater_now', lambda **k: started.append(k))
    monkeypatch.setattr(dvu.QMessageBox, 'warning', lambda *a: boxes.append(a[1]))
    inst.on_update_clicked()
    loop.run()
    assert launched == [] and started == [] and boxes == ['請稍後再試']
    assert inst.update_button.enabled and inst.update_label.text() == '發現新版本 v20261210'


def test_error_inside_the_sequence_puts_the_button_back(monkeypatch, tmp_path):
    dvu, inst, launched, _, loop = _gui(monkeypatch, tmp_path, {'version': 'v1', 'zip_url': GCS, 'sha256': 'a'})
    boxes = []
    monkeypatch.setattr(dvu.QMessageBox, 'warning', lambda *a: boxes.append(a[1]))

    def bad(info):
        raise ValueError('odd manifest')
    monkeypatch.setattr(uc, 'legacy_zip_url', bad)
    inst.on_update_clicked()
    assert boxes == ['無法更新'] and inst.update_button.enabled and inst._update_pending is False
    inst.on_update_clicked()                          # a later click tries again
    assert len(boxes) == 2


def test_newer_manifest_during_the_wait_is_launched_and_keeps_the_banner(monkeypatch, tmp_path):
    dvu, inst, launched, _, loop = _gui(monkeypatch, tmp_path, {'version': 'v1', 'zip_url': GCS, 'sha256': 'a'})
    inst.version = 'v0'
    inst._set_note_text = lambda *a: None
    inst.update_note_view = None
    inst.update_frame = type('F', (), {'show': lambda self: None})()
    monkeypatch.setattr(dvu, '_updater_refresh', _running(0.3))
    inst.on_update_clicked()
    inst._slot_update_available({'version': 'v2', 'zip_url': GCS, 'sha256': 'b', 'source': 'GCS'})
    assert inst.update_label.text() == '準備更新中 …'
    loop.run(until=lambda: bool(launched))
    time.sleep(0.4)
    loop.run()
    assert _arg(launched[0], '--version') == 'v2' and _arg(launched[0], '--sha256') == 'b'


def test_missing_bundled_and_no_updater_aborts_at_once(monkeypatch, tmp_path):
    dvu, inst, launched, _, loop = _gui(monkeypatch, tmp_path, {'version': 'v1', 'zip_url': GCS, 'sha256': 'a'},
                                        packaged=True)
    (tmp_path / 'dv_updater.exe').unlink()
    monkeypatch.setattr(dvu, '_updater_refresh_result', 'missing')
    boxes = []
    monkeypatch.setattr(dvu.QMessageBox, 'warning', lambda *a: boxes.append(a[1]))
    inst.on_update_clicked()
    assert boxes == ['無法更新'] and inst.update_button.enabled and launched == []


def test_failed_refresh_is_retried_in_the_background_before_launch(monkeypatch, tmp_path):
    dvu, inst, launched, _, loop = _gui(monkeypatch, tmp_path, {'version': 'v1', 'zip_url': GCS, 'sha256': 'a'},
                                        packaged=True)
    monkeypatch.setattr(dvu, '_updater_refresh_result', 'failed')
    order = []

    def retry(**k):
        order.append(('retry', k, threading.current_thread() is not threading.main_thread()))
        dvu._updater_refresh_result = 'replaced'
    monkeypatch.setattr(dvu, 'refresh_updater_now', retry)
    monkeypatch.setattr(dvu.subprocess, 'Popen', lambda args, **k: order.append('launched'))
    inst.on_update_clicked()
    loop.run(until=lambda: 'launched' in order)
    assert order[0][0] == 'retry' and order[0][2] is True and order[-1] == 'launched'


def test_missing_bundled_updater_is_not_retried(monkeypatch, tmp_path):
    dvu, inst, launched, _, loop = _gui(monkeypatch, tmp_path, {'version': 'v1', 'zip_url': GCS, 'sha256': 'a'},
                                        packaged=True)
    monkeypatch.setattr(dvu, '_updater_refresh_result', 'missing')
    monkeypatch.setattr(dvu, 'refresh_updater_now', lambda **k: pytest.fail('no retry for missing'))
    inst.on_update_clicked()
    assert len(launched) == 1


def test_failed_launch_restores_the_banner(monkeypatch, tmp_path):
    dvu, inst, launched, _, loop = _gui(monkeypatch, tmp_path, {'version': 'v1', 'zip_url': GCS, 'sha256': 'a'})
    boxes = []
    monkeypatch.setattr(dvu.QMessageBox, 'warning', lambda *a: boxes.append(a))

    def boom(args, **k):
        raise OSError('blocked')
    monkeypatch.setattr(dvu.subprocess, 'Popen', boom)
    inst.on_update_clicked()
    assert boxes and inst.update_button.enabled and inst.update_label.text() == '發現新版本 v20261210'
    assert inst._update_pending is False


def test_stale_copy_cleanup_runs_even_when_current(tmp_path):
    exe, b = _setup(tmp_path)
    old = time.time() - 3600
    copies = [exe.parent / 'dv_updater.k3j_9x.new', exe.parent / 'dv_updater.exe.new']
    for f in copies:
        f.write_bytes(b'x')
        os.utime(f, (old, old))
    keep = exe.parent / 'dv_updater.exe'
    assert uc.refresh_updater(str(b), exe=str(exe), version_of=_versions((3, 0, 0, 0), (2, 0, 0, 0))) == 'current'
    assert not any(f.exists() for f in copies) and keep.exists()


def test_unlistable_folder_still_returns_an_answer(tmp_path, monkeypatch):
    exe, b = _setup(tmp_path)

    def denied(p):
        raise PermissionError('no listing')
    monkeypatch.setattr(uc.os, 'listdir', denied)
    assert uc.refresh_updater(str(b), exe=str(exe), version_of=_versions((1, 0, 0, 0), (2, 0, 0, 0))) == 'replaced'
