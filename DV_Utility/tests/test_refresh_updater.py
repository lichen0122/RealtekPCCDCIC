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


# -- DV_Utility: the update button launches the refreshed updater ------------------------------

def _gui(monkeypatch, tmp_path, info):
    import dv_utility
    exe = tmp_path / 'DV_Utility.exe'
    exe.write_bytes(b'APP')
    (tmp_path / 'dv_updater.exe').write_bytes(b'UPD')
    inst = dv_utility.AutoUpdateGUI.__new__(dv_utility.AutoUpdateGUI)
    inst._update_info = info
    quit_calls = []
    inst.app = type('A', (), {'quit': lambda self: quit_calls.append(1)})()
    monkeypatch.setattr(uc, 'launcher_exe', lambda: str(exe))
    launched = []
    monkeypatch.setattr(dv_utility.subprocess, 'Popen', lambda args, **k: launched.append(args))
    return dv_utility, inst, launched, quit_calls


def _arg(args, name):
    return args[args.index(name) + 1]


def test_update_hands_old_updaters_the_gcs_zip(monkeypatch, tmp_path):
    info = {'version': 'v20261210', 'zip_url': 'sftp://rt-nas.realsil.com.cn/x/DV_Utility.zip', 'sha256': 'abc',
            'gcs_zip_url': uc.GCS_ZIP_PREFIX + 'DV_Utility.zip'}
    dvu, inst, launched, quit_calls = _gui(monkeypatch, tmp_path, info)
    inst.on_update_clicked()
    assert _arg(launched[0], '--zip-url') == uc.GCS_ZIP_PREFIX + 'DV_Utility.zip'
    assert _arg(launched[0], '--sha256') == 'abc' and quit_calls == [1]


class _Label:
    def __init__(self):
        self.text = ''

    def setText(self, t):
        self.text = t


def test_update_waits_for_the_refresh_without_blocking(monkeypatch, tmp_path):
    info = {'version': 'v20261210', 'zip_url': uc.GCS_ZIP_PREFIX + 'DV_Utility.zip', 'sha256': 'abc'}
    dvu, inst, launched, _ = _gui(monkeypatch, tmp_path, info)
    inst.update_label = _Label()
    order, timers = [], []
    t = threading.Thread(target=lambda: (time.sleep(0.3), order.append('refreshed')))
    t.start()
    monkeypatch.setattr(dvu, '_updater_refresh', t)
    monkeypatch.setattr(dvu.subprocess, 'Popen', lambda args, **k: order.append('launched'))

    class Timer:      # the Qt event loop: run each re-check after its delay
        @staticmethod
        def singleShot(ms, fn):
            timers.append(ms)
            time.sleep(ms / 1000)
            fn()
    monkeypatch.setattr(dvu, 'QTimer', Timer)
    inst.on_update_clicked()
    assert order == ['refreshed', 'launched']
    assert timers and all(ms == 300 for ms in timers)       # never one long blocking wait
    assert inst.update_label.text == '準備更新中 …'


def test_failed_start_up_refresh_is_tried_again_before_launch(monkeypatch, tmp_path):
    info = {'version': 'v20261210', 'zip_url': uc.GCS_ZIP_PREFIX + 'DV_Utility.zip', 'sha256': 'abc'}
    dvu, inst, launched, _ = _gui(monkeypatch, tmp_path, info)
    order = []
    monkeypatch.setattr(uc, '_is_packaged', lambda: True)
    monkeypatch.setattr(dvu, '_updater_refresh', None)
    monkeypatch.setattr(dvu, '_updater_refresh_result', 'failed')
    monkeypatch.setattr(dvu, 'refresh_updater_now', lambda **k: order.append(('refresh', k)) or 'replaced')
    monkeypatch.setattr(dvu.subprocess, 'Popen', lambda args, **k: order.append('launched'))
    inst.on_update_clicked()
    assert order[0][0] == 'refresh' and order[1] == 'launched'


def test_stale_copy_cleanup_runs_even_when_current_and_spares_other_names(tmp_path):
    exe, b = _setup(tmp_path)
    old = time.time() - 3600
    mine = exe.parent / 'dv_updater.k3j_9x.new'
    other = exe.parent / 'dv_updater.exe.new'        # the fixed name an older build might use
    for f in (mine, other):
        f.write_bytes(b'x')
        os.utime(f, (old, old))
    assert uc.refresh_updater(str(b), exe=str(exe), version_of=_versions((3, 0, 0, 0), (2, 0, 0, 0))) == 'current'
    assert not mine.exists() and other.exists()


def test_unlistable_folder_still_returns_an_answer(tmp_path, monkeypatch):
    exe, b = _setup(tmp_path)

    def denied(p):
        raise PermissionError('no listing')
    monkeypatch.setattr(uc.os, 'listdir', denied)
    assert uc.refresh_updater(str(b), exe=str(exe), version_of=_versions((1, 0, 0, 0), (2, 0, 0, 0))) == 'replaced'
