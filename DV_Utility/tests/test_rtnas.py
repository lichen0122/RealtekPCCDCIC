"""Tests for rtnas — the shared RT NAS (SFTP) client (spec §27).

The pure helpers are tested directly; the I/O helpers run against a fake SFTP
client, so no network and no paramiko are needed."""
import base64
import hashlib
import io
import json
import stat as stat_mod
import sys
from pathlib import Path

import pytest

import rtnas


@pytest.fixture(autouse=True)
def _nas_on(monkeypatch):
    """These tests exercise the NAS channel itself, whatever the shipped NAS_ENABLED is."""
    monkeypatch.setattr(rtnas, "NAS_ENABLED", True)


def test_nas_off_fails_fast_without_login(monkeypatch):
    monkeypatch.setattr(rtnas, "NAS_ENABLED", False)

    class NoStore:
        def load(self):
            raise AssertionError("credentials must not be read while the NAS is off")
    with pytest.raises(rtnas.RtnasError) as e:
        rtnas.fetch_url("sftp://rt-nas.realsil.com.cn/PC/DV_RT/DV_Utility/T/v.json", store=NoStore())
    assert not isinstance(e.value, rtnas.AuthError)   # no login prompt in DV_Utility
    with pytest.raises(rtnas.RtnasError):
        rtnas.connect("rt-nas.realsil.com.cn", 22, "u", "p")


def test_nas_off_publish_release_is_a_logged_no_op(monkeypatch, tmp_path):
    monkeypatch.setattr(rtnas, "NAS_ENABLED", False)
    lines = []
    rtnas.publish_release([(tmp_path / "missing.zip", "/x/missing.zip")], log=lines.append)
    assert lines and "off" in lines[0]


# ── URL parsing ──────────────────────────────────────────────────────────────

def test_is_sftp_url():
    assert rtnas.is_sftp_url("sftp://rt-nas.realsil.com.cn/Audio/x.zip")
    assert rtnas.is_sftp_url("SFTP://host/x")
    assert not rtnas.is_sftp_url("https://storage.googleapis.com/b/x.zip")
    assert not rtnas.is_sftp_url("")
    assert not rtnas.is_sftp_url(None)


def test_parse_sftp_url_default_port():
    assert rtnas.parse_sftp_url(
        "sftp://rt-nas.realsil.com.cn/PC/DV_RT/DV_Utility/PCDICskills/app.zip"
    ) == ("rt-nas.realsil.com.cn", 22,
          "/PC/DV_RT/DV_Utility/PCDICskills/app.zip")


def test_parse_sftp_url_explicit_port_and_quoted_path():
    assert rtnas.parse_sftp_url("sftp://h:2222/a%20b/c.json") == ("h", 2222, "/a b/c.json")


@pytest.mark.parametrize("bad", [
    "https://h/x", "sftp://", "sftp://h", "sftp://h/", "sftp:///x"])
def test_parse_sftp_url_rejects(bad):
    with pytest.raises(ValueError):
        rtnas.parse_sftp_url(bad)


def test_build_sftp_url_round_trips():
    url = rtnas.build_sftp_url("rt-nas.realsil.com.cn", "/Audio/a b/x.zip")
    assert url == "sftp://rt-nas.realsil.com.cn/Audio/a%20b/x.zip"
    assert rtnas.parse_sftp_url(url) == ("rt-nas.realsil.com.cn", 22, "/Audio/a b/x.zip")


# ── hashing / identity ───────────────────────────────────────────────────────

def test_sha256_helpers(tmp_path):
    data = b"hello nas"
    p = tmp_path / "f.bin"
    p.write_bytes(data)
    want = hashlib.sha256(data).hexdigest()
    assert rtnas.sha256_bytes(data) == want
    assert rtnas.sha256_file(p) == want


def test_default_username_prefixes_domain():
    assert rtnas.default_username({"USERNAME": "lichen.liu"}) == "rtdomain\\lichen.liu"


def test_default_username_keeps_existing_domain():
    assert rtnas.default_username({"USERNAME": "rtdomain\\x"}) == "rtdomain\\x"


def test_default_username_empty_when_unknown():
    assert rtnas.default_username({}) == ""


# ── host key pinning ─────────────────────────────────────────────────────────

def _fp(blob):
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def test_fingerprint_matches_openssh_format():
    blob = b"\x00\x00\x00\x0bssh-ed25519fake"
    assert rtnas.fingerprint(blob) == _fp(blob)


def test_host_key_ok_accepts_only_pinned(monkeypatch):
    blob = b"pinned-key"
    monkeypatch.setitem(rtnas.PINNED_HOST_KEYS, "nas.example", {_fp(blob)})
    assert rtnas.host_key_ok("nas.example", blob)
    assert not rtnas.host_key_ok("nas.example", b"other-key")
    assert not rtnas.host_key_ok("unknown.example", blob)


def test_rt_nas_fingerprint_is_pinned():
    assert ("SHA256:Z/IwWr8lc+eo5FRuygy6DVTJyNkAuwF/ckQqGOnPkBc"
            in rtnas.PINNED_HOST_KEYS["rt-nas.realsil.com.cn"])


# ── credential store ─────────────────────────────────────────────────────────

def _fake_protect(b):
    return b[::-1] + b"!"


def _fake_unprotect(b):
    assert b.endswith(b"!")
    return b[:-1][::-1]


def test_credential_store_round_trip(tmp_path):
    store = rtnas.CredentialStore(tmp_path / "c" / "credential.json",
                                  protect=_fake_protect, unprotect=_fake_unprotect)
    assert store.load() is None
    store.save("rtdomain\\u", "s3cret-pw")
    assert store.load() == ("rtdomain\\u", "s3cret-pw")


def test_credential_store_file_has_no_plaintext(tmp_path):
    path = tmp_path / "credential.json"
    store = rtnas.CredentialStore(path, protect=_fake_protect, unprotect=_fake_unprotect)
    store.save("rtdomain\\u", "s3cret-pw")
    assert b"s3cret-pw" not in path.read_bytes()


def test_credential_store_corrupt_file_is_none(tmp_path):
    path = tmp_path / "credential.json"
    path.write_text("{not json", encoding="utf-8")
    store = rtnas.CredentialStore(path, protect=_fake_protect, unprotect=_fake_unprotect)
    assert store.load() is None


def test_credential_store_clear(tmp_path):
    path = tmp_path / "credential.json"
    store = rtnas.CredentialStore(path, protect=_fake_protect, unprotect=_fake_unprotect)
    store.save("u", "p")
    store.clear()
    assert not path.exists()
    store.clear()  # idempotent


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")
def test_dpapi_round_trip():
    secret = "pässwörd-測試".encode("utf-8")
    blob = rtnas.dpapi_protect(secret)
    assert blob != secret
    assert rtnas.dpapi_unprotect(blob) == secret


# ── fake SFTP client ─────────────────────────────────────────────────────────

class _Attr:
    def __init__(self, size, is_dir):
        self.st_size = size
        self.st_mode = (stat_mod.S_IFDIR if is_dir else stat_mod.S_IFREG) | 0o777


class FakeSftp:
    """Minimal in-memory stand-in for paramiko.SFTPClient."""

    def __init__(self, dirs=("/",), files=None, short_write=False):
        self.dirs = set(dirs)
        self.files = dict(files or {})
        self.short_write = short_write
        self.calls = []

    def stat(self, path):
        if path in self.dirs:
            return _Attr(0, True)
        if path in self.files:
            return _Attr(len(self.files[path]), False)
        raise FileNotFoundError(path)

    def mkdir(self, path):
        self.calls.append(("mkdir", path))
        if path in self.dirs or path in self.files:
            raise OSError("Failure")
        self.dirs.add(path)

    def putfo(self, fl, remotepath, file_size=0, callback=None, confirm=True):
        data = fl.read()
        if self.short_write:
            data = data[:-1]
        self.files[remotepath] = data
        self.calls.append(("putfo", remotepath))

    def getfo(self, remotepath, fl, callback=None):
        data = self.files[remotepath]
        fl.write(data)
        if callback:
            callback(len(data), len(data))
        return len(data)

    def posix_rename(self, old, new):
        self.calls.append(("posix_rename", old, new))
        self.files[new] = self.files.pop(old)

    def remove(self, path):
        self.calls.append(("remove", path))
        del self.files[path]


# ── makedirs ─────────────────────────────────────────────────────────────────

def test_makedirs_creates_missing_levels_only():
    sftp = FakeSftp(dirs={"/", "/PC/DV_RT"})
    rtnas.makedirs(sftp, "/PC/DV_RT/DV_Utility/PCDICskills")
    assert ("mkdir", "/PC/DV_RT") not in sftp.calls
    assert sftp.calls == [("mkdir", "/PC/DV_RT/DV_Utility"),
                          ("mkdir", "/PC/DV_RT/DV_Utility/PCDICskills")]


def test_makedirs_noop_when_present():
    sftp = FakeSftp(dirs={"/", "/a", "/a/b"})
    rtnas.makedirs(sftp, "/a/b")
    assert sftp.calls == []


# ── put_atomic ───────────────────────────────────────────────────────────────

def test_put_atomic_uploads_tmp_then_renames(tmp_path):
    src = tmp_path / "app.zip"
    src.write_bytes(b"zipdata")
    sftp = FakeSftp(dirs={"/", "/d"}, files={"/d/app.zip": b"old"})
    rtnas.put_atomic(sftp, src, "/d/app.zip")
    assert sftp.files == {"/d/app.zip": b"zipdata"}
    assert ("putfo", "/d/app.zip.tmp") in sftp.calls
    assert ("posix_rename", "/d/app.zip.tmp", "/d/app.zip") in sftp.calls


def test_put_atomic_creates_parent_dirs(tmp_path):
    src = tmp_path / "v.json"
    src.write_bytes(b"{}")
    sftp = FakeSftp(dirs={"/", "/d"})
    rtnas.put_atomic(sftp, src, "/d/new/v.json")
    assert sftp.files["/d/new/v.json"] == b"{}"


def test_put_atomic_size_mismatch_aborts_and_cleans_tmp(tmp_path):
    src = tmp_path / "app.zip"
    src.write_bytes(b"zipdata")
    sftp = FakeSftp(dirs={"/", "/d"}, files={"/d/app.zip": b"old"}, short_write=True)
    with pytest.raises(rtnas.IntegrityError):
        rtnas.put_atomic(sftp, src, "/d/app.zip")
    assert sftp.files == {"/d/app.zip": b"old"}  # old release untouched, tmp removed


# ── fetch ────────────────────────────────────────────────────────────────────

def test_fetch_bytes_returns_content():
    sftp = FakeSftp(files={"/d/v.json": b'{"v":1}'})
    assert rtnas.fetch_bytes(sftp, "/d/v.json") == b'{"v":1}'


def test_fetch_bytes_verifies_sha256():
    data = b"archive"
    sftp = FakeSftp(files={"/d/s.zip": data})
    assert rtnas.fetch_bytes(sftp, "/d/s.zip",
                             expected_sha256=hashlib.sha256(data).hexdigest()) == data
    with pytest.raises(rtnas.IntegrityError):
        rtnas.fetch_bytes(sftp, "/d/s.zip", expected_sha256="0" * 64)


def test_download_to_file_writes_and_reports_progress(tmp_path):
    data = b"x" * 100
    sftp = FakeSftp(files={"/d/app.zip": data})
    seen = []
    dest = tmp_path / "app.zip.part"
    rtnas.download_to_file(sftp, "/d/app.zip", dest,
                           progress_cb=lambda done, total: seen.append((done, total)))
    assert dest.read_bytes() == data
    assert seen[-1] == (100, 100)


def test_download_to_file_sha_mismatch_removes_partial(tmp_path):
    sftp = FakeSftp(files={"/d/app.zip": b"data"})
    dest = tmp_path / "app.zip.part"
    with pytest.raises(rtnas.IntegrityError):
        rtnas.download_to_file(sftp, "/d/app.zip", dest, expected_sha256="0" * 64)
    assert not dest.exists()


# ── fetch_url (credentials + connect wiring) ─────────────────────────────────

class _Session:
    def __init__(self, sftp):
        self.sftp = sftp
        self.closed = False

    def __enter__(self):
        return self.sftp

    def __exit__(self, *exc):
        self.closed = True


def test_fetch_url_uses_stored_credentials(tmp_path):
    store = rtnas.CredentialStore(tmp_path / "c.json",
                                  protect=_fake_protect, unprotect=_fake_unprotect)
    store.save("rtdomain\\u", "pw")
    seen = {}

    def fake_connect(host, port, username, password, timeout):
        seen.update(host=host, port=port, username=username, password=password)
        return _Session(FakeSftp(files={"/d/v.json": b"hi"}))

    out = rtnas.fetch_url("sftp://nas.example/d/v.json", store=store, connect=fake_connect)
    assert out == b"hi"
    assert seen == {"host": "nas.example", "port": 22,
                    "username": "rtdomain\\u", "password": "pw"}


def test_connect_without_paramiko_raises_rtnas_error(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def no_paramiko(name, *a, **k):
        if name == "paramiko":
            raise ImportError("No module named 'paramiko'")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_paramiko)
    with pytest.raises(rtnas.RtnasError):
        rtnas.connect("nas.example", 22, "u", "p")


def test_fetch_url_without_credentials_raises_auth_error(tmp_path):
    store = rtnas.CredentialStore(tmp_path / "c.json",
                                  protect=_fake_protect, unprotect=_fake_unprotect)
    with pytest.raises(rtnas.AuthError):
        rtnas.fetch_url("sftp://nas.example/d/v.json", store=store,
                        connect=lambda *a, **k: pytest.fail("must not connect"))


# ── signed manifests (spec §27.5) ────────────────────────────────────────────

@pytest.fixture
def signing_key(monkeypatch):
    """A fresh key pair whose public half is the only trusted key."""
    private, public = rtnas.generate_signing_key()
    monkeypatch.setattr(rtnas, "TRUSTED_RELEASE_KEYS", (public,))
    return private


def test_canonical_bytes_ignore_signature_and_key_order():
    a = rtnas.canonical_manifest_bytes({"b": 1, "a": "é", "signature": "x"})
    b = rtnas.canonical_manifest_bytes({"a": "é", "b": 1})
    assert a == b == '{"a":"é","b":1}'.encode("utf-8")


def test_sign_then_verify_round_trip(signing_key):
    signed = rtnas.sign_manifest({"version": "1", "url": "sftp://h/d/a.zip"}, signing_key)
    assert "signature" in signed
    assert rtnas.verify_manifest(signed) == signed


def test_verify_rejects_tampered_field(signing_key):
    signed = rtnas.sign_manifest({"version": "1", "sha256": "aa"}, signing_key)
    signed["sha256"] = "bb"
    with pytest.raises(rtnas.IntegrityError):
        rtnas.verify_manifest(signed)


def test_verify_rejects_missing_or_garbage_signature(signing_key):
    with pytest.raises(rtnas.IntegrityError):
        rtnas.verify_manifest({"version": "1"})
    with pytest.raises(rtnas.IntegrityError):
        rtnas.verify_manifest({"version": "1", "signature": "!!not base64!!"})


def test_verify_rejects_untrusted_key(signing_key):
    other, _pub = rtnas.generate_signing_key()
    with pytest.raises(rtnas.IntegrityError):
        rtnas.verify_manifest(rtnas.sign_manifest({"v": 1}, other))


def test_verify_signed_json_parses_bytes(signing_key):
    import json as _json
    raw = _json.dumps(rtnas.sign_manifest({"v": "測"}, signing_key), ensure_ascii=False).encode("utf-8")
    assert rtnas.verify_signed_json(raw)["v"] == "測"
    with pytest.raises(rtnas.IntegrityError):
        rtnas.verify_signed_json(b"{not json")


def test_require_sha256_for_sftp_entries():
    ok = {"update_info": [{"url": "sftp://h/d/a.zip", "sha256": "aa"},
                          {"url": "https://x/b.zip"}]}
    rtnas.require_sha256_for_sftp(ok)          # https entry may lack one
    with pytest.raises(rtnas.IntegrityError):
        rtnas.require_sha256_for_sftp({"update_info": [{"url": "sftp://h/d/a.zip"}]})
    with pytest.raises(rtnas.IntegrityError):
        rtnas.require_sha256_for_sftp({"url": "sftp://h/d/skills.zip"})
    rtnas.require_sha256_for_sftp({"url": "sftp://h/d/skills.zip", "sha256": "aa"})


def test_signing_key_store_round_trip(tmp_path):
    store = rtnas.SigningKeyStore(tmp_path / "k" / "release_ed25519.key",
                                  protect=_fake_protect, unprotect=_fake_unprotect)
    assert store.load() is None
    private, _pub = rtnas.generate_signing_key()
    store.save(private)
    assert store.load() == private
    assert private not in (tmp_path / "k" / "release_ed25519.key").read_bytes()


def test_public_key_of_matches_generate():
    private, public = rtnas.generate_signing_key()
    assert rtnas.public_key_of(private) == public


def test_trusted_release_keys_are_pinned():
    assert rtnas.TRUSTED_RELEASE_KEYS
    for key in rtnas.TRUSTED_RELEASE_KEYS:
        assert len(base64.b64decode(key)) == 32


# ── review round 2: replay / path binding / key safety ───────────────────────

@pytest.mark.parametrize("remote,local,want", [
    ("2026-11-20-001", "2026-11-20-000", True),
    ("2026-11-20-000", "2026-11-20-001", False),
    ("2026-11-20-000", "2026-11-20-000", False),
    ("v20261008.10", "v20261008.2", True),     # numeric, not string order
    ("2026-11-20-000", None, True),
    ("", "2026-11-20-000", False),
])
def test_is_newer(remote, local, want):
    assert rtnas.is_newer(remote, local) is want


def test_verify_binds_the_manifest_to_its_nas_path(signing_key):
    signed = rtnas.sign_manifest({"v": 1, "nas_path": "/d/A/skills_version.json"}, signing_key)
    assert rtnas.verify_manifest(signed, expected_path="/d/A/skills_version.json")
    with pytest.raises(rtnas.IntegrityError):
        rtnas.verify_manifest(signed, expected_path="/d/B/skills_version.json")
    unbound = rtnas.sign_manifest({"v": 1}, signing_key)
    with pytest.raises(rtnas.IntegrityError):
        rtnas.verify_manifest(unbound, expected_path="/d/A/skills_version.json")


def test_verify_lone_surrogate_is_an_integrity_error(signing_key):
    with pytest.raises(rtnas.IntegrityError):
        rtnas.verify_manifest({"v": "\ud800", "signature": "AAAA"})


def test_keygen_refuses_when_a_key_file_exists_even_if_unreadable(monkeypatch, tmp_path, capsys):
    path = tmp_path / "release_ed25519.key"
    path.write_bytes(b"not decryptable")
    monkeypatch.setattr(rtnas, "DEFAULT_SIGNING_KEY_PATH", path)
    assert rtnas._cli(["keygen"]) == 1
    assert path.read_bytes() == b"not decryptable"


def test_keygen_force_keeps_a_backup(monkeypatch, tmp_path):
    path = tmp_path / "release_ed25519.key"
    path.write_bytes(b"old key")
    monkeypatch.setattr(rtnas, "DEFAULT_SIGNING_KEY_PATH", path)
    real = rtnas.SigningKeyStore
    monkeypatch.setattr(rtnas, "SigningKeyStore",
                        lambda p=None: real(path, protect=_fake_protect, unprotect=_fake_unprotect))
    assert rtnas._cli(["keygen", "--force"]) == 0
    backups = list(tmp_path.glob("release_ed25519.key.bak*"))
    assert backups and backups[0].read_bytes() == b"old key"



# ── client side: short timeout, skip the NAS for the rest of the run once it did not answer ──

class _Creds:
    def load(self):
        return ("u", "p")


def test_connect_url_uses_the_short_client_timeout():
    seen = []

    def fake_connect(host, port, user, password, timeout):
        seen.append(timeout)
        return object()
    rtnas.connect_url("sftp://rt-nas.realsil.com.cn/PC/x.json", store=_Creds(), connect=fake_connect)
    assert seen == [rtnas.CLIENT_TIMEOUT] and rtnas.CLIENT_TIMEOUT <= 5


def test_unreachable_nas_is_skipped_for_the_rest_of_the_run():
    calls = []

    def down(*a):
        calls.append(a)
        raise rtnas.RtnasError("cannot reach rt-nas: timed out")
    url = "sftp://rt-nas.realsil.com.cn/PC/x.json"
    with pytest.raises(rtnas.RtnasError):
        rtnas.connect_url(url, store=_Creds(), connect=down)
    assert rtnas.nas_down()
    with pytest.raises(rtnas.RtnasError) as e:
        rtnas.connect_url(url, store=_Creds(), connect=down)
    assert len(calls) == 1 and "skipped" in str(e.value)
    assert not isinstance(e.value, rtnas.AuthError)
    rtnas.reset_nas_down()
    with pytest.raises(rtnas.RtnasError):
        rtnas.connect_url(url, store=_Creds(), connect=down)
    assert len(calls) == 2


def test_rejected_login_does_not_skip_the_nas():
    def rejected(*a):
        raise rtnas.AuthError("NAS login rejected")
    with pytest.raises(rtnas.AuthError):
        rtnas.connect_url("sftp://rt-nas.realsil.com.cn/PC/x.json", store=_Creds(), connect=rejected)
    assert rtnas.nas_down() is None


def test_rejected_saved_password_is_forgotten():
    class Store:
        creds = ("u", "old")

        def load(self):
            return self.creds

        def clear(self):
            self.creds = None
    store = Store()

    def rejected(*a):
        raise rtnas.AuthError("NAS login rejected")
    with pytest.raises(rtnas.AuthError):
        rtnas.connect_url("sftp://rt-nas.realsil.com.cn/PC/x.json", store=store, connect=rejected)
    assert store.creds is None
    with pytest.raises(rtnas.AuthError):      # next read: no password sent again
        rtnas.connect_url("sftp://rt-nas.realsil.com.cn/PC/x.json", store=store,
                          connect=lambda *a: pytest.fail("must not connect"))


def test_nas_is_tried_again_after_the_skip_window(monkeypatch):
    import time as _time
    now = [1000.0]
    monkeypatch.setattr(_time, "monotonic", lambda: now[0])
    calls = []

    def down(*a):
        calls.append(a)
        raise rtnas.RtnasError("timed out")
    url = "sftp://rt-nas.realsil.com.cn/PC/x.json"
    for _ in range(2):
        with pytest.raises(rtnas.RtnasError):
            rtnas.connect_url(url, store=_Creds(), connect=down)
    assert len(calls) == 1
    now[0] += rtnas.NAS_DOWN_SECONDS
    assert rtnas.nas_down() is None
    with pytest.raises(rtnas.RtnasError):
        rtnas.connect_url(url, store=_Creds(), connect=down)
    assert len(calls) == 2


class _Sftp:
    def __init__(self, exc=None, payload=b"data"):
        self.exc, self.payload = exc, payload

    def getfo(self, path, f, callback=None):
        if self.exc:
            f.write(b"ha")
            raise self.exc
        f.write(self.payload)


@pytest.mark.parametrize("exc", [PermissionError(13, "Permission denied"), EOFError(),
                                 OSError("Socket is closed")])
def test_nas_read_failures_become_rtnas_errors(tmp_path, exc):
    with pytest.raises(rtnas.RtnasError):
        rtnas.fetch_bytes(_Sftp(exc), "/PC/x.json")
    dest = tmp_path / "z.part"
    with pytest.raises(rtnas.RtnasError):
        rtnas.download_to_file(_Sftp(exc), "/PC/z.zip", dest)
    assert not dest.exists()


def test_missing_nas_file_stays_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        rtnas.download_to_file(_Sftp(FileNotFoundError(2, "No such file")), "/PC/z.zip", tmp_path / "z")
    assert rtnas.nas_down() is None


def test_a_read_that_fails_midway_skips_the_nas_for_the_next_files(tmp_path):
    import socket
    with pytest.raises(rtnas.RtnasError):
        rtnas.download_to_file(_Sftp(socket.timeout("timed out")), "/PC/z.zip", tmp_path / "z")
    assert rtnas.nas_down()
    with pytest.raises(rtnas.RtnasError) as e:
        rtnas.connect_url("sftp://rt-nas.realsil.com.cn/PC/x.json", store=_Creds(),
                          connect=lambda *a: pytest.fail("must not connect"))
    assert "skipped" in str(e.value)


def test_a_corrupt_nas_file_does_not_skip_the_nas():
    with pytest.raises(rtnas.IntegrityError):
        rtnas.fetch_bytes(_Sftp(), "/PC/x.json", expected_sha256="0" * 64)
    assert rtnas.nas_down() is None


def test_connect_url_shortens_the_read_timeout():
    class Channel:
        timeout = None

        def settimeout(self, s):
            self.timeout = s
    channel = Channel()
    session = rtnas._Session(object(), type("S", (), {"get_channel": lambda self: channel})())
    got, path = rtnas.connect_url("sftp://rt-nas.realsil.com.cn/PC/x.json", store=_Creds(),
                                  connect=lambda *a: session)
    assert got is session and path == "/PC/x.json"
    assert channel.timeout == rtnas.CLIENT_READ_TIMEOUT < rtnas.READ_TIMEOUT


def test_rejected_password_is_cleared_from_the_store_it_was_loaded_from(monkeypatch):
    cleared = []

    class Store:
        def load(self):
            return ("u", "old")

        def clear(self):
            cleared.append(self)
    created = []

    def default_store(*a, **k):
        s = Store()
        created.append(s)
        return s
    monkeypatch.setattr(rtnas, "CredentialStore", default_store)

    def rejected(*a):
        raise rtnas.AuthError("NAS login rejected")
    with pytest.raises(rtnas.AuthError):
        rtnas.connect_url("sftp://rt-nas.realsil.com.cn/PC/x.json", connect=rejected)
    assert len(created) == 1 and cleared == created


def test_local_write_failure_is_not_a_nas_error(tmp_path, monkeypatch):
    class Full:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *e):
            return False

        def write(self, data):
            raise OSError(28, "No space left on device")
    import builtins
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda p, m="r", *a, **k: Full() if m == "wb" else real_open(p, m, *a, **k))
    with pytest.raises(OSError) as e:
        rtnas.download_to_file(_Sftp(), "/PC/z.zip", tmp_path / "z")
    assert not isinstance(e.value, rtnas.RtnasError)


# ── a slow domain login is not a rejected password (bug 2026-12-04) ─────────
# The client timeout (5 s) also capped the SSH auth wait; paramiko then raises
# AuthenticationException("Authentication timeout."), which connect reported as AuthError and
# connect_url answered by deleting the saved password.

def _fake_paramiko(monkeypatch, auth_exc):
    import socket
    import types

    class AuthenticationException(Exception):
        pass

    seen = {}

    class Key:
        def asbytes(self):
            return b"k"

    class Transport:
        def __init__(self, sock):
            pass

        def start_client(self, timeout=None):
            seen["auth_timeout"] = self.auth_timeout

        def get_remote_server_key(self):
            return Key()

        def auth_password(self, username, password):
            raise AuthenticationException(auth_exc)

        def close(self):
            seen["closed"] = True

    fake = types.SimpleNamespace(Transport=Transport, AuthenticationException=AuthenticationException)
    monkeypatch.setitem(sys.modules, "paramiko", fake)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: object())
    monkeypatch.setattr(rtnas, "host_key_ok", lambda host, key: True)
    return seen


def test_auth_timeout_is_a_nas_problem_not_a_bad_password(monkeypatch):
    _fake_paramiko(monkeypatch, "Authentication timeout.")
    with pytest.raises(rtnas.RtnasError) as e:
        rtnas.connect("rt-nas.realsil.com.cn", 22, "user", "pw", timeout=rtnas.CLIENT_TIMEOUT)
    assert not isinstance(e.value, rtnas.AuthError)


def test_a_real_rejection_is_still_auth_error(monkeypatch):
    _fake_paramiko(monkeypatch, "Authentication failed.")
    with pytest.raises(rtnas.AuthError):
        rtnas.connect("rt-nas.realsil.com.cn", 22, "user", "pw", timeout=rtnas.CLIENT_TIMEOUT)


def test_the_login_gets_longer_than_the_client_connect_timeout(monkeypatch):
    seen = _fake_paramiko(monkeypatch, "Authentication failed.")
    with pytest.raises(rtnas.AuthError):
        rtnas.connect("rt-nas.realsil.com.cn", 22, "user", "pw", timeout=rtnas.CLIENT_TIMEOUT)
    assert seen["auth_timeout"] >= rtnas.AUTH_TIMEOUT > rtnas.CLIENT_TIMEOUT


def test_slow_login_keeps_the_saved_password(monkeypatch, tmp_path):
    _fake_paramiko(monkeypatch, "Authentication timeout.")
    rtnas.reset_nas_down()
    store = rtnas.CredentialStore(tmp_path / "c.json", protect=_fake_protect, unprotect=_fake_unprotect)
    store.save("user", "pw")
    try:
        with pytest.raises(rtnas.RtnasError):
            rtnas.connect_url("sftp://rt-nas.realsil.com.cn/PC/x.json", store=store)
        assert store.load() == ("user", "pw")
    finally:
        rtnas.reset_nas_down()


def test_auth_timeout_closes_the_transport(monkeypatch):
    seen = _fake_paramiko(monkeypatch, "Authentication timeout.")
    with pytest.raises(rtnas.RtnasError):
        rtnas.connect("rt-nas.realsil.com.cn", 22, "user", "pw", timeout=rtnas.CLIENT_TIMEOUT)
    assert seen.get("closed")


def test_nas_dropping_the_link_during_login_is_not_a_bad_password(monkeypatch):
    # paramiko's message when the server hangs up mid-login (sshd LoginGraceTime, PAM gave up).
    _fake_paramiko(monkeypatch, "Authentication failed: transport shut down or saw EOF")
    with pytest.raises(rtnas.LoginUnsettledError):
        rtnas.connect("rt-nas.realsil.com.cn", 22, "user", "pw", timeout=rtnas.CLIENT_TIMEOUT)


def test_an_unsettled_login_skips_the_nas_for_login_unsettled_seconds(monkeypatch, tmp_path):
    # A wrong password that the server is slow to reject must not be sent again every minute
    # (domain lockout): one unsettled login per LOGIN_UNSETTLED_SECONDS, or until the user
    # logs in again; then a long-running client (Cue) tries the NAS again without a restart.
    import time as _time
    now = [1000.0]
    monkeypatch.setattr(_time, "monotonic", lambda: now[0])
    _fake_paramiko(monkeypatch, "Authentication timeout.")
    monkeypatch.setattr(rtnas, "NAS_DOWN_SECONDS", 0)
    rtnas.reset_nas_down()
    store = rtnas.CredentialStore(tmp_path / "c.json", protect=_fake_protect, unprotect=_fake_unprotect)
    store.save("user", "pw")
    url = "sftp://rt-nas.realsil.com.cn/PC/x.json"
    try:
        with pytest.raises(rtnas.RtnasError):
            rtnas.connect_url(url, store=store)
        assert rtnas.nas_down() is not None
        with pytest.raises(rtnas.RtnasError) as e:
            rtnas.connect_url(url, store=store,
                              connect=lambda *a, **k: pytest.fail("must not log in again"))
        assert "skipped" in str(e.value)
        now[0] += rtnas.LOGIN_UNSETTLED_SECONDS - 1
        assert rtnas.nas_down() is not None
        now[0] += 1
        assert rtnas.nas_down() is None
        with pytest.raises(rtnas.RtnasError):
            rtnas.connect_url(url, store=store)      # tried again: unsettled again, skip again
        assert rtnas.nas_down() is not None
        rtnas.reset_nas_down()                       # the user logged in again
        assert rtnas.nas_down() is None
    finally:
        rtnas.reset_nas_down()


def test_login_unsettled_skip_is_capped_and_longer_than_a_down_skip():
    assert rtnas.NAS_DOWN_SECONDS < rtnas.LOGIN_UNSETTLED_SECONDS <= 600


def test_installed_paramiko_still_words_a_rejection_as_we_expect():
    # connect tells a rejected password from an unsettled login by paramiko's exact message;
    # a paramiko upgrade that rewords it must fail here, not silently keep a wrong password.
    import inspect
    from paramiko import auth_handler
    src = inspect.getsource(auth_handler)
    assert 'AuthenticationException("Authentication failed.")' in src
    assert 'AuthenticationException("Authentication timeout.")' in src


def test_a_read_failure_does_not_shorten_an_unsettled_login_skip(monkeypatch):
    import time as _time
    now = [1000.0]
    monkeypatch.setattr(_time, "monotonic", lambda: now[0])
    rtnas.reset_nas_down()
    try:
        rtnas._mark_nas_down(rtnas.LoginUnsettledError("slow"), seconds=rtnas.LOGIN_UNSETTLED_SECONDS)
        now[0] += 30
        rtnas._mark_nas_down(rtnas.RtnasError("read failed"))
        assert rtnas._nas_down[0] == "slow"
        now[0] += rtnas.LOGIN_UNSETTLED_SECONDS - 31
        assert rtnas.nas_down() == "slow"
    finally:
        rtnas.reset_nas_down()


def test_an_unsettled_login_extends_a_shorter_down_skip(monkeypatch):
    import time as _time
    now = [1000.0]
    monkeypatch.setattr(_time, "monotonic", lambda: now[0])
    rtnas.reset_nas_down()
    try:
        rtnas._mark_nas_down(rtnas.RtnasError("read failed"))
        rtnas._mark_nas_down(rtnas.LoginUnsettledError("slow"), seconds=rtnas.LOGIN_UNSETTLED_SECONDS)
        now[0] += rtnas.NAS_DOWN_SECONDS + 1
        assert rtnas.nas_down() == "slow"
    finally:
        rtnas.reset_nas_down()
