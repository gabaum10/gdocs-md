"""token.json can be shared with other tools: the lock they take in common,
what a save keeps, and what `auth login` does. No live Google calls -- the
refresh and the consent flow are both faked, and every token is made up."""

import errno
import json
import os
import stat
import struct
import subprocess
import sys
import textwrap
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gdocs_md import auth
from gdocs_md.config import resolve_config

fcntl = pytest.importorskip("fcntl")

SRC = Path(__file__).resolve().parents[1] / "src"
NOT_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _past():
    return (_now() - timedelta(hours=1)).isoformat()


def _future():
    return (_now() + timedelta(hours=1)).isoformat()


class Args:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _config(credentials_dir):
    return resolve_config(
        Args(config_file=None, credentials_dir=str(credentials_dir), oauth_client_file=None, registry_file=None, account=None)
    )


def _token_data(**fields):
    return {
        "token": "old-token",
        "refresh_token": "refresh-token",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "cid",
        "client_secret": "csecret",
        "scopes": ["openid"],
        **fields,
    }


def _write_token(config, **fields):
    path = config.token_path("a")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_token_data(**fields)))
    return path


def _read(path):
    return json.loads(path.read_text())


def _lock_path(token_path):
    return Path(os.path.realpath(token_path) + ".lock")


def _fake_refresh(monkeypatch, during=None):
    """Replace the network refresh. `during` runs while the refresh is in
    flight, standing in for whatever another process does meanwhile."""
    calls = []

    def fake(self, request):
        calls.append(1)
        if during:
            during()
        self.token = "new-token"
        self.expiry = _now() + timedelta(hours=1)

    monkeypatch.setattr("google.oauth2.credentials.Credentials.refresh", fake)
    return calls


def _fake_login(monkeypatch, config):
    config.oauth_client_file.parent.mkdir(parents=True, exist_ok=True)
    config.oauth_client_file.write_text(json.dumps({"client_id": "cid", "client_secret": "csecret"}))
    granted = types.SimpleNamespace(
        token="login-token",
        refresh_token="login-refresh-token",
        token_uri="https://oauth2.googleapis.com/token",
        client_id="cid",
        client_secret="csecret",
        scopes=["openid"],
        expiry=_now() + timedelta(hours=1),
    )
    flow = types.SimpleNamespace(run_local_server=lambda **kwargs: granted)
    monkeypatch.setattr(
        "google_auth_oauthlib.flow.InstalledAppFlow.from_client_config", lambda *args, **kwargs: flow
    )

    def no_network(*args, **kwargs):
        raise RuntimeError("no network in tests")

    monkeypatch.setattr("googleapiclient.discovery.build", no_network)


# --- expiry ---------------------------------------------------------------


@pytest.fixture
def local_time_is_not_utc(monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("needs time.tzset")
    monkeypatch.setenv("TZ", "XXX+05")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize(
    "raw",
    ["2026-01-01T12:00:00Z", "2026-01-01T12:00:00+00:00", "2026-01-01T17:30:00+05:30", "2026-01-01T12:00:00"],
)
def test_expiry_is_read_as_utc_whatever_the_local_zone(local_time_is_not_utc, raw):
    assert auth._parse_expiry({"expiry": raw}) == datetime(2026, 1, 1, 12, 0, 0)


# --- refresh --------------------------------------------------------------


def test_refresh_adopts_a_live_token_another_tool_saved(tmp_path, monkeypatch):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_future())
    creds = auth.load_credentials(config, "a")
    _write_token(config, token="their-token", expiry=_future())
    calls = _fake_refresh(monkeypatch)

    creds.refresh(None)

    assert calls == []
    assert creds.token == "their-token"
    assert _read(path)["token"] == "their-token"


def test_refresh_does_not_adopt_an_expired_saved_token(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _write_token(config, expiry=_future())
    creds = auth.load_credentials(config, "a")
    _write_token(config, token="stale-token", expiry=_past())
    calls = _fake_refresh(monkeypatch)

    creds.refresh(None)

    assert calls == [1]
    assert creds.token == "new-token"


def test_a_refresh_the_library_starts_itself_is_saved(tmp_path, monkeypatch):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_future())
    creds = auth.load_credentials(config, "a")
    _fake_refresh(monkeypatch)

    creds.refresh(None)  # what the HTTP transport does on a 401

    assert _read(path)["token"] == "new-token"


def test_save_keeps_fields_written_during_the_refresh(tmp_path, monkeypatch):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    _fake_refresh(monkeypatch, during=lambda: _write_token(config, expiry=_past(), theirs="keep-me"))

    auth.load_credentials(config, "a")

    saved = _read(path)
    assert saved["token"] == "new-token"
    assert saved["theirs"] == "keep-me"


def test_save_leaves_a_reauthorized_file_alone(tmp_path, monkeypatch, capsys):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    reauthorized = dict(token="login-token", refresh_token="login-refresh-token", expiry=_future())
    _fake_refresh(monkeypatch, during=lambda: _write_token(config, **reauthorized))

    creds = auth.load_credentials(config, "a")

    assert creds.token == "new-token"  # this call still works
    assert _read(path) == _token_data(**reauthorized)
    assert "re-authorized" in capsys.readouterr().err


def test_refresh_keeps_a_symlinked_token_a_symlink(tmp_path, monkeypatch):
    config = _config(tmp_path / "credentials")
    target = tmp_path / "elsewhere" / "real.json"
    target.parent.mkdir()
    target.write_text(json.dumps(_token_data(expiry=_past())))
    link = config.token_path("a")
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    _fake_refresh(monkeypatch)

    auth.load_credentials(config, "a")

    assert link.is_symlink()
    assert _read(target)["token"] == "new-token"
    assert _lock_path(link).exists()
    assert _lock_path(link).parent == target.parent


@pytest.mark.parametrize("mode", [0o600, 0o640, 0o660])
def test_refresh_keeps_the_file_mode(tmp_path, monkeypatch, mode):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    path.chmod(mode)
    _fake_refresh(monkeypatch)

    auth.load_credentials(config, "a")

    assert _read(path)["token"] == "new-token"
    assert stat.S_IMODE(path.stat().st_mode) == mode


def test_refresh_keeps_the_file_group(tmp_path, monkeypatch):
    others = [gid for gid in os.getgroups() if gid != os.getegid()]
    if not others:
        pytest.skip("needs a second group")
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    os.chown(path, -1, others[0])
    _fake_refresh(monkeypatch)

    auth.load_credentials(config, "a")

    assert _read(path)["token"] == "new-token"
    assert path.stat().st_gid == others[0]


def test_a_lock_that_stays_held_is_waited_for_then_skipped(tmp_path, monkeypatch, capsys):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    monkeypatch.setattr(auth, "_LOCK_WAIT_SECONDS", 0.3, raising=False)
    _fake_refresh(monkeypatch)

    with open(_lock_path(path), "w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        started = time.monotonic()
        creds = auth.load_credentials(config, "a")
        waited = time.monotonic() - started

    assert creds.token == "new-token"
    assert _read(path)["token"] == "new-token"
    assert waited >= 0.3
    assert "lock still held" in capsys.readouterr().err


@NOT_ROOT
def test_an_unwritable_folder_is_a_warning_not_a_failure(tmp_path, monkeypatch, capsys):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    _fake_refresh(monkeypatch)
    path.parent.chmod(0o500)
    try:
        creds = auth.load_credentials(config, "a")
    finally:
        path.parent.chmod(0o700)

    assert creds.token == "new-token"
    assert _read(path)["token"] == "old-token"
    err = capsys.readouterr().err
    assert "Cannot lock" in err
    assert "could not persist" in err


def test_refresh_removes_only_old_temp_files(tmp_path, monkeypatch):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    old = path.parent / ".token-killed.tmp"
    young = path.parent / ".token-in-progress.tmp"
    old.write_text("{}")
    young.write_text("{}")
    os.utime(old, (time.time() - 7200, time.time() - 7200))
    _fake_refresh(monkeypatch)

    auth.load_credentials(config, "a")

    assert not old.exists()
    assert young.exists()


# --- login ----------------------------------------------------------------


def test_login_creates_a_0600_file(tmp_path, monkeypatch):
    config = _config(tmp_path)
    _fake_login(monkeypatch, config)

    auth.run_login_flow(config, "a")

    path = config.token_path("a")
    assert _read(path)["token"] == "login-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_login_replaces_the_grant_and_keeps_other_fields_and_mode(tmp_path, monkeypatch):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past(), theirs="keep-me")
    path.chmod(0o640)
    _fake_login(monkeypatch, config)

    auth.run_login_flow(config, "a")

    saved = _read(path)
    assert saved["token"] == "login-token"
    assert saved["refresh_token"] == "login-refresh-token"
    assert saved["theirs"] == "keep-me"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_login_keeps_a_symlinked_token_a_symlink(tmp_path, monkeypatch):
    config = _config(tmp_path / "credentials")
    target = tmp_path / "elsewhere" / "real.json"
    target.parent.mkdir()
    target.write_text(json.dumps(_token_data()))
    link = config.token_path("a")
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    _fake_login(monkeypatch, config)

    auth.run_login_flow(config, "a")

    assert link.is_symlink()
    assert _read(target)["token"] == "login-token"


def test_login_repairs_a_corrupt_token_file(tmp_path, monkeypatch):
    config = _config(tmp_path)
    path = _write_token(config)
    path.write_text("not json")
    _fake_login(monkeypatch, config)

    auth.run_login_flow(config, "a")

    assert _read(path)["token"] == "login-token"


# --- ownership the save cannot keep ---------------------------------------
# Root and a second user aren't available here, so `os.stat` is made to report
# someone else's uid or gid on the token file, and `os.fchown` to refuse.

NOT_PERMITTED = PermissionError(errno.EPERM, "Operation not permitted")
UNMAPPED_ID = OSError(errno.EINVAL, "Invalid argument")  # a user namespace


def _report_owner(patch, path, uid=None, gid=None):
    real_stat = os.stat
    target = os.path.realpath(path)

    def fake(file, *args, **kwargs):
        result = real_stat(file, *args, **kwargs)
        if isinstance(file, int) or os.fspath(file) != target:
            return result
        fields = list(result)
        if uid is not None:
            fields[stat.ST_UID] = uid
        if gid is not None:
            fields[stat.ST_GID] = gid
        return os.stat_result(fields)

    patch.setattr(os, "stat", fake)


def _refuse_fchown(patch, error, group_alone_works=False):
    real_fchown = os.fchown

    def fake(fd, uid, gid):
        if group_alone_works and uid == -1:
            return real_fchown(fd, uid, gid)
        raise error

    patch.setattr(os, "fchown", fake)


@pytest.mark.parametrize("error", [NOT_PERMITTED, UNMAPPED_ID], ids=["EPERM", "EINVAL"])
@pytest.mark.parametrize("mode", [0o640, 0o660, 0o604])
def test_a_group_that_cannot_be_kept_loses_the_group_bits(tmp_path, monkeypatch, capsys, mode, error):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    path.chmod(mode)
    _fake_refresh(monkeypatch)

    with monkeypatch.context() as patch:
        _report_owner(patch, path, gid=os.getegid() + 1)
        _refuse_fchown(patch, error)
        auth.load_credentials(config, "a")

    assert _read(path)["token"] == "new-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    err = capsys.readouterr().err
    assert "cannot keep group" in err
    assert "no access" in err


def test_an_ownership_error_keeps_the_mode_when_the_group_is_already_right(tmp_path, monkeypatch, capsys):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    path.chmod(0o640)
    _fake_refresh(monkeypatch)

    with monkeypatch.context() as patch:
        _refuse_fchown(patch, NOT_PERMITTED)
        auth.load_credentials(config, "a")

    assert _read(path)["token"] == "new-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert "cannot keep group" not in capsys.readouterr().err


def test_login_over_another_users_file_keeps_the_group_it_can_set(tmp_path, monkeypatch, capsys):
    others = [gid for gid in os.getgroups() if gid != os.getegid()]
    if not others:
        pytest.skip("needs a second group")
    config = _config(tmp_path)
    path = _write_token(config)
    path.chmod(0o640)
    os.chown(path, -1, others[0])
    _fake_login(monkeypatch, config)

    with monkeypatch.context() as patch:
        _report_owner(patch, path, uid=os.geteuid() + 1)
        _refuse_fchown(patch, NOT_PERMITTED, group_alone_works=True)
        auth.run_login_flow(config, "a")

    assert _read(path)["token"] == "login-token"
    assert path.stat().st_gid == others[0]
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    err = capsys.readouterr().err
    assert "another user" in err
    assert "cannot keep group" not in err


@pytest.mark.parametrize("error", [NOT_PERMITTED, UNMAPPED_ID], ids=["EPERM", "EINVAL"])
def test_login_over_another_users_file_and_group_still_saves(tmp_path, monkeypatch, capsys, error):
    config = _config(tmp_path)
    path = _write_token(config)
    path.chmod(0o640)
    _fake_login(monkeypatch, config)

    with monkeypatch.context() as patch:
        _report_owner(patch, path, uid=os.geteuid() + 1, gid=os.getegid() + 1)
        _refuse_fchown(patch, error)
        auth.run_login_flow(config, "a")

    assert _read(path)["token"] == "login-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    err = capsys.readouterr().err
    assert "another user" in err
    assert "no access" in err


@pytest.mark.parametrize("error", [NOT_PERMITTED, UNMAPPED_ID], ids=["EPERM", "EINVAL"])
def test_refresh_does_not_change_the_owner(tmp_path, monkeypatch, capsys, error):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    before = path.read_text()
    _fake_refresh(monkeypatch)

    with monkeypatch.context() as patch:
        _report_owner(patch, path, uid=os.geteuid() + 1)
        _refuse_fchown(patch, error, group_alone_works=True)
        creds = auth.load_credentials(config, "a")

    assert creds.token == "new-token"
    assert path.read_text() == before
    assert list(path.parent.glob(".token-*.tmp")) == []
    assert "could not persist" in capsys.readouterr().err


# --- ACLs -----------------------------------------------------------------
# Real POSIX ACLs, written as the raw extended attribute so no `setfacl` is
# needed. Skipped, with the reason, where the temp filesystem takes none.

ACCESS_ACL = "system.posix_acl_access"
DEFAULT_ACL = "system.posix_acl_default"


def _set_acl(path, name, group_perm, other_perm=0):
    """Owner rw, one other user read, mask read."""
    if not hasattr(os, "setxattr"):
        pytest.skip("real-ACL test not run: no xattr call on this platform")
    nobody_in_particular = 0xFFFFFFFF
    entries = [
        (0x01, 6, nobody_in_particular),  # owner
        (0x02, 4, os.geteuid() + 1),  # a named user
        (0x04, group_perm, nobody_in_particular),  # owning group
        (0x10, 4, nobody_in_particular),  # mask
        (0x20, other_perm, nobody_in_particular),  # everyone else
    ]
    blob = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
    try:
        os.setxattr(path, name, blob)
    except OSError as e:
        if e.errno != errno.ENOTSUP:
            raise
        pytest.skip(f"real-ACL test not run: the temp filesystem takes no POSIX ACL ({e})")


@pytest.mark.parametrize("other_perm", [0, 4], ids=["0640", "0644"])
def test_a_file_with_an_acl_is_saved_for_its_owner_only(tmp_path, monkeypatch, capsys, other_perm):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    _set_acl(path, ACCESS_ACL, group_perm=0, other_perm=other_perm)
    # The mode shows group read, but that is the mask: the group itself has none.
    assert stat.S_IMODE(path.stat().st_mode) == 0o640 | other_perm
    _fake_refresh(monkeypatch)

    auth.load_credentials(config, "a")

    assert _read(path)["token"] == "new-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    err = capsys.readouterr().err
    assert "ACL" in err
    assert "owner only" in err


def test_login_over_a_file_with_an_acl_saves_it_for_its_owner_only(tmp_path, monkeypatch, capsys):
    config = _config(tmp_path)
    path = _write_token(config)
    _set_acl(path, ACCESS_ACL, group_perm=0)
    _fake_login(monkeypatch, config)

    auth.run_login_flow(config, "a")

    assert _read(path)["token"] == "login-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "ACL" in capsys.readouterr().err


def test_an_acl_the_folder_hands_the_new_file_is_not_switched_on(tmp_path, monkeypatch):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    path.chmod(0o640)
    # Set after the file exists: the old file has no ACL, its replacement would.
    _set_acl(path.parent, DEFAULT_ACL, group_perm=4)
    _fake_refresh(monkeypatch)

    auth.load_credentials(config, "a")

    assert _read(path)["token"] == "new-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert ACCESS_ACL not in os.listxattr(path)


@pytest.mark.parametrize("answer", ["no-xattr-call", errno.ENOTSUP, errno.ENODATA])
def test_where_there_is_no_acl_to_find_the_mode_is_kept(tmp_path, monkeypatch, capsys, answer):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    path.chmod(0o640)
    _fake_refresh(monkeypatch)

    with monkeypatch.context() as patch:
        if answer == "no-xattr-call":
            patch.delattr(os, "getxattr", raising=False)
        else:

            def cannot_say(*args, **kwargs):
                raise OSError(answer, os.strerror(answer))

            patch.setattr(os, "getxattr", cannot_say, raising=False)
        auth.load_credentials(config, "a")

    assert _read(path)["token"] == "new-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert capsys.readouterr().err == ""


def test_an_acl_that_cannot_be_read_counts_as_one(tmp_path, monkeypatch, capsys):
    config = _config(tmp_path)
    path = _write_token(config, expiry=_past())
    path.chmod(0o640)
    _fake_refresh(monkeypatch)

    def refused(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    with monkeypatch.context() as patch:
        patch.setattr(os, "getxattr", refused, raising=False)
        auth.load_credentials(config, "a")

    assert _read(path)["token"] == "new-token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "ACL" in capsys.readouterr().err


# --- two real processes ---------------------------------------------------

_CHILD = textwrap.dedent(
    """
    import json, os, sys, time, types
    from datetime import datetime, timedelta, timezone
    from pathlib import Path

    import google_auth_oauthlib.flow
    import googleapiclient.discovery
    from google.oauth2.credentials import Credentials

    from gdocs_md import auth
    from gdocs_md.config import resolve_config

    mode, credentials_dir, work = sys.argv[1], sys.argv[2], Path(sys.argv[3])

    def now():
        return datetime.now(timezone.utc).replace(tzinfo=None)

    def fake_refresh(self, request):
        with open(work / "grants", "a") as f:
            f.write("grant\\n")
        time.sleep(1.0)
        self.token = f"token-from-{os.getpid()}"
        self.expiry = now() + timedelta(hours=1)

    Credentials.refresh = fake_refresh

    config = resolve_config(types.SimpleNamespace(
        config_file=None, credentials_dir=credentials_dir,
        oauth_client_file=None, registry_file=None, account=None))

    (work / f"ready-{os.getpid()}").touch()
    while not (work / "go").exists():
        time.sleep(0.01)

    if mode == "refresh":
        print(auth.load_credentials(config, "a").token)
    else:
        granted = types.SimpleNamespace(
            token="login-token", refresh_token="login-refresh-token",
            token_uri="https://oauth2.googleapis.com/token",
            client_id="cid", client_secret="csecret",
            scopes=["openid"], expiry=now() + timedelta(hours=1))
        flow = types.SimpleNamespace(run_local_server=lambda **kwargs: granted)
        google_auth_oauthlib.flow.InstalledAppFlow.from_client_config = lambda *a, **k: flow

        def no_network(*args, **kwargs):
            raise RuntimeError("no network in tests")

        googleapiclient.discovery.build = no_network
        auth.run_login_flow(config, "a")
    """
)


def _start(tmp_path, mode, count=1):
    """Start `count` child processes and wait until each is ready to go."""
    work = tmp_path / "work"
    work.mkdir()
    script = work / "child.py"
    script.write_text(_CHILD)
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    children = [
        subprocess.Popen(
            [sys.executable, str(script), mode, str(tmp_path / "credentials"), str(work)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(count)
    ]
    deadline = time.monotonic() + 30
    while len(list(work.glob("ready-*"))) < count:
        assert time.monotonic() < deadline, "children never became ready"
        assert all(child.poll() is None for child in children), "a child died early"
        time.sleep(0.01)
    return work, children


def _finish(child):
    out, err = child.communicate(timeout=30)
    assert child.returncode == 0, err
    return out.strip(), err


def _grants(work):
    path = work / "grants"
    return len(path.read_text().splitlines()) if path.exists() else 0


def test_two_processes_refreshing_at_once_use_one_grant(tmp_path):
    path = _write_token(_config(tmp_path / "credentials"), expiry=_past())
    work, children = _start(tmp_path, "refresh", count=2)

    (work / "go").touch()
    tokens = [_finish(child)[0] for child in children]

    assert _grants(work) == 1
    assert tokens[0] == tokens[1] == _read(path)["token"]


def test_refresh_waits_for_the_other_holder_and_adopts_its_token(tmp_path):
    config = _config(tmp_path / "credentials")
    path = _write_token(config, expiry=_past())
    work, (child,) = _start(tmp_path, "refresh")

    with open(_lock_path(path), "w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        (work / "go").touch()
        time.sleep(1.0)
        assert child.poll() is None, "did not wait for the lock"
        _write_token(config, token="their-token", expiry=_future())
    token, _ = _finish(child)

    assert token == "their-token"
    assert _grants(work) == 0


def test_login_waits_for_the_other_holder_then_wins(tmp_path, monkeypatch):
    config = _config(tmp_path / "credentials")
    path = _write_token(config, expiry=_past())
    config.oauth_client_file.write_text(json.dumps({"client_id": "cid", "client_secret": "csecret"}))
    work, (child,) = _start(tmp_path, "login")

    with open(_lock_path(path), "w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        (work / "go").touch()
        time.sleep(1.0)
        assert child.poll() is None, "did not wait for the lock"
        assert _read(path)["token"] == "old-token"
        _write_token(config, token="their-token", expiry=_future())
    _finish(child)

    assert _read(path)["token"] == "login-token"
