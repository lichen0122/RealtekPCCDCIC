"""DV_Utility puts the dv_updater.exe built into it beside itself when the one there is older.

12-09: an update swaps only DV_Utility.exe, so a 10-14 updater stayed and failed on every
sftp:// release. No Windows version resources here: version_of is replaced.
"""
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


import pytest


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


def test_file_version_reads_a_real_exe():
    import sys
    v = uc.file_version(sys.executable)
    assert isinstance(v, tuple) and len(v) == 4 and v > (0, 0, 0, 0)
    assert uc.file_version(__file__) == (0, 0, 0, 0)
