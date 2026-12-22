"""How token.json is locked, read and written.

Another tool may share the file, so what happens here is a contract with
it (AGENTS.md, "Sharing the token file"): an exclusive `flock` on
`<real path of token.json>.lock`, and a save that replaces the file in one
step. A save can narrow who can read the file, but does not widen it (see
`_match_access`).

Standard library only, so `auth` can import it without loading google-auth.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows has no fcntl
    fcntl = None  # type: ignore[assignment]

_TEMP_PREFIX = ".token-"
_TEMP_SUFFIX = ".tmp"

# A temp file this old is from a save that was killed; a younger one may
# still be a write in progress.
_STALE_TEMP_SECONDS = 3600

_ACL_XATTR = "system.posix_acl_access"
# What getxattr says when there is no ACL, or the filesystem has none to give.
_NO_ACL_ERRNOS = {getattr(errno, name, None) for name in ("ENODATA", "ENOTSUP", "ENOSYS")}


def warn(message: str) -> None:
    """stderr only: stdout may be carrying `--json` output."""
    print(f"[Warning] {message}", file=sys.stderr)


def parse_expiry(token_data: dict):
    """The token data's `expiry` as the offset-naive UTC datetime that
    google-auth compares against. A time with no suffix is already UTC.
    None when absent or unreadable, which google-auth treats as never
    expiring."""
    raw = token_data.get("expiry")
    if not raw or not isinstance(raw, str):
        return None
    if raw.endswith("Z"):  # fromisoformat only accepts this from Python 3.11
        raw = raw[:-1] + "+00:00"
    try:
        when = datetime.fromisoformat(raw)
        if when.tzinfo is not None:
            when = when.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError):
        return None
    return when


def read_token(token_path: Path) -> dict:
    with open(token_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("token file does not hold a JSON object")
    return data


@contextlib.contextmanager
def token_lock(token_path: Path, wait_seconds: float):
    """One writer at a time per token file, across processes and tools.

    Best effort: if the lock can't be opened, or is still held after
    `wait_seconds`, warn and carry on. The write is atomic either way, so
    the cost is at most a second refresh, while a stuck holder or an
    unwritable folder never fails a call.
    """
    fd = None
    try:
        if fcntl is None:
            warn("Cannot lock the token file on this platform. Going ahead without the lock.")
        else:
            fd = os.open(f"{os.path.realpath(token_path)}.lock", os.O_RDWR | os.O_CREAT, 0o600)
            deadline = time.monotonic() + wait_seconds
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        warn("Token lock still held by another process. Going ahead without it.")
                        break
                    time.sleep(0.1)
    except OSError as e:
        warn(f"Cannot lock the token file: {e}. Going ahead without the lock.")
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)  # releases the lock


def sweep_stale_temps(token_path: Path) -> None:
    """Delete temp files a killed save left beside the token file: each one
    holds the refresh token. Best effort, never fails the call."""
    cutoff = time.time() - _STALE_TEMP_SECONDS
    try:
        folder = Path(os.path.realpath(token_path)).parent
        temps = list(folder.glob(f"{_TEMP_PREFIX}*{_TEMP_SUFFIX}"))
    except OSError as e:
        warn(f"Cannot look for stale token temp files: {e}")
        return
    for temp in temps:
        try:
            if temp.lstat().st_mtime < cutoff:
                temp.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            warn(f"Cannot remove a stale token temp file: {e}")


def _has_acl(file) -> bool:
    """Whether `file` (a path or a descriptor) has a POSIX access ACL. False
    where that can't be told: no xattr call, or none on this filesystem. Any
    other failure counts as yes, which can only narrow access."""
    if not hasattr(os, "getxattr"):
        return False
    try:
        os.getxattr(file, _ACL_XATTR)
    except OSError as e:
        return e.errno not in _NO_ACL_ERRNOS
    return True


def _match_access(fd: int, path: Path, before, require_same_owner: bool) -> None:
    """Give the new file the owner, group and mode of the one at `path`, or
    0600 if there is none.

    A save can narrow access, never widen it. The new file is for its owner
    only if the group can't be kept, or if the old file had a POSIX ACL:
    ACLs aren't copied, and with one the mode's group bits are the ACL mask,
    not what the group could do. An ACL the folder hands the new file is
    removed before the mode could switch it on. An owner that can't be kept
    raises when `require_same_owner`; otherwise the file becomes this
    process's, and so readable by whoever is logging in.

    ACLs are only visible through Linux's xattr call. Elsewhere, and on a
    filesystem without them, the mode alone decides.
    """
    mode = 0o600 if before is None else stat.S_IMODE(before.st_mode)
    if before is not None and hasattr(os, "fchown"):
        try:
            os.fchown(fd, before.st_uid, before.st_gid)
        except OSError:  # EPERM, or EINVAL for an id a user namespace can't map
            now = os.fstat(fd)
            if now.st_uid != before.st_uid:
                if require_same_owner:
                    raise
                warn("The token file belonged to another user; the new one belongs to you.")
                # The owner being refused doesn't mean the group is.
                with contextlib.suppress(OSError):
                    os.fchown(fd, -1, before.st_gid)
                now = os.fstat(fd)
            if now.st_gid != before.st_gid:
                # Others too: the old group's members may now count as others.
                mode &= stat.S_IRWXU
                warn(
                    f"Saving the token file, but cannot keep group {before.st_gid}; "
                    "the new file gives no access to anyone but its owner."
                )
    if before is not None and _has_acl(path):
        mode &= stat.S_IRWXU
        warn("The token file has an ACL, which is not copied; the new file is for its owner only.")
    # With no group bits an inherited ACL's mask is empty, so it grants nothing.
    if mode & stat.S_IRWXG and _has_acl(fd):
        try:
            os.removexattr(fd, _ACL_XATTR)
        except OSError as e:
            mode &= stat.S_IRWXU
            warn(f"Cannot remove the ACL on the new token file ({e}); it is for its owner only.")
    if hasattr(os, "fchmod"):
        os.fchmod(fd, mode)


def write_token(token_path: Path, data: dict, *, require_same_owner: bool = True) -> None:
    """Write to a temp file beside the token file, then rename over it, so a
    reader or a crash sees the old file or the new one, never part of one.

    A symlink stays a symlink: its target is what gets replaced. The temp
    file is private from the moment it exists.
    """
    path = Path(os.path.realpath(token_path))
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        before = os.stat(path)
    except FileNotFoundError:
        before = None
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), prefix=_TEMP_PREFIX, suffix=_TEMP_SUFFIX)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            _match_access(f.fileno(), path, before, require_same_owner)
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise
