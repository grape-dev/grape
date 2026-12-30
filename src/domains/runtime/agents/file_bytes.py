from __future__ import annotations

import contextlib
import dataclasses
import errno
import hashlib
import json
import logging
import os
import stat

_log = logging.getLogger(__name__)

_TRAILING_WHITESPACE = b" \t\r\n\x0b\x0c"

CHANGE_CREATED = "created"
CHANGE_IDENTICAL = "identical"
CHANGE_TRAILING = "trailing_whitespace_only"
CHANGE_CONTENT = "content"

#: errno values a filesystem answers when it carries no such attribute: there
#: is nothing to preserve rather than a failure to preserve it.
_XATTR_UNSUPPORTED = frozenset(
    getattr(errno, name) for name in ("EOPNOTSUPP", "ENOTSUP", "ENODATA")
    if hasattr(errno, name)
)

#: errno values meaning the attribute could not be placed on the replacement:
#: the target still owns metadata the new inode cannot carry, so the caller
#: keeps the original inode. Every other failure (ENOSPC, EIO, EDQUOT, ...)
#: leaves the target untouched and must propagate instead of becoming an
#: in-place rewrite that could half-write the file.
_XATTR_FALLBACK = frozenset(
    getattr(errno, name) for name in (
        "EPERM", "EACCES", "EOPNOTSUPP", "ENOTSUP", "ERANGE",
    )
    if hasattr(errno, name)
)


def _sha256_hex(data: bytes | None) -> str:
    return hashlib.sha256(data or b"").hexdigest()


def _contains_runtime_event(data: bytes | None) -> bool:
    if not data:
        return False
    for raw in data.decode("utf-8", "replace").splitlines():
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except (ValueError, TypeError) as exc:
            _log.debug("event scan skipped unparsable line: %s", exc)
            continue
        if isinstance(payload, dict) and str(payload.get("event") or "").startswith("session tmpdir "):
            return True
    return False


class FileByteMismatch(RuntimeError):
    pass

    def __init__(self, path: str, expected: bytes, actual: bytes | None, *,
                 rolled_back: bool = False, rollback_error: str = "") -> None:
        self.path = path
        self.expected_hash = _sha256_hex(expected)
        self.actual_hash = _sha256_hex(actual) if actual is not None else ""
        self.expected_bytes = len(expected)
        self.actual_bytes = len(actual or b"")
        self.foreign_event = _contains_runtime_event(actual)
        self.rolled_back = rolled_back
        self.rollback_error = rollback_error
        message = (
            f"{path}: content hash differs: wrote {self.expected_bytes} bytes "
            f"(sha256={self.expected_hash}), read back {self.actual_bytes} bytes "
            f"(sha256={self.actual_hash or '<missing>'}); "
            f"foreign_event={self.foreign_event}, rolled_back={rolled_back}"
        )
        if rollback_error:
            message += f", rollback_error={rollback_error}"
        super().__init__(message)


@dataclasses.dataclass(frozen=True)
class WriteReceipt:
    path: str
    bytes_written: int
    change: str


def encode_content(content: str) -> bytes:
    return content.encode("utf-8", "surrogateescape")


def decode_content(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", "surrogateescape")
    return data.decode("utf-8", "surrogateescape")


def classify_change(before: bytes | None, after: bytes) -> str:
    if before is None:
        return CHANGE_CREATED
    if before == after:
        return CHANGE_IDENTICAL
    if before.rstrip(_TRAILING_WHITESPACE) == after.rstrip(_TRAILING_WHITESPACE):
        return CHANGE_TRAILING
    return CHANGE_CONTENT


def _read_bytes(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _open_temp(directory: str) -> tuple[int, str]:
    while True:
        name = os.path.join(directory, f".fs-write-{os.urandom(8).hex()}.tmp")
        try:
            fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
        except FileExistsError:
            continue
        return fd, name


def _write_in_place(target: str, data: bytes) -> None:
    with open(target, "r+b") as f:
        f.write(data)
        f.truncate()


def _write_denied_by_target_mode(target: str, owner: tuple[int, int]) -> bool:
    if not hasattr(os, "geteuid") or os.geteuid() != owner[0]:
        return False
    return not os.access(target, os.W_OK, effective_ids=True)


def _copy_xattrs(target: str, tmp: str) -> None:
    """Copy the extended attributes of ``target`` onto the replacement ``tmp``.

    A POSIX ACL lives in the ``system.posix_acl_access`` attribute, so the
    attribute copy carries ACL entries together with user and security names.
    Raises ``OSError`` when the target has an attribute that does not land on
    ``tmp``: the caller keeps the original inode instead of replacing it with
    one that lost permissions metadata.
    """
    if not hasattr(os, "listxattr"):
        # No attribute API on this platform: a replacement drops nothing the
        # service could have carried.
        return
    try:
        names = os.listxattr(target)
    except OSError as err:
        if err.errno in _XATTR_UNSUPPORTED:
            return
        raise
    for name in names:
        try:
            value = os.getxattr(target, name)
        except OSError as err:
            if err.errno in _XATTR_UNSUPPORTED:
                # The attribute disappeared between listing and reading.
                continue
            raise
        try:
            os.setxattr(tmp, name, value)
        except OSError as err:
            raise OSError(err.errno, f"{name}: {err.strerror}", tmp) from err


def _atomic_write_bytes(path: str, data: bytes) -> None:
    """Write ``data`` to the file ``path`` names, keeping that file's identity.

    ``path`` is resolved before the rename: replacing a symlink's own entry
    would leave the link pointing at the old target, so the caller would read
    back untouched content. An existing file keeps its mode, owner, extended
    attributes and ACL entries; a new one gets what ``open()`` would create. A
    file with other hard links is rewritten in place, since replacing it would
    detach every other name of the same inode.

    The rename needs a writable directory: a read-only one cannot hold the
    temp file, so an existing file is rewritten in place instead. Creating a
    new file there still fails, since there is nowhere to put it.
    """
    target = os.path.realpath(path)
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    try:
        info = os.stat(target)
    except OSError:
        mode = owner = None
        linked = False
    else:
        mode, linked = stat.S_IMODE(info.st_mode), info.st_nlink > 1
        owner = (info.st_uid, info.st_gid)
    if linked:
        _write_in_place(target, data)
        return
    if mode is not None and _write_denied_by_target_mode(target, owner):
        _log.warning(
            "%s: effective user cannot write target (mode=%o); "
            "falling back to in-place write",
            target, mode,
        )
        _write_in_place(target, data)
        return
    try:
        fd, tmp = _open_temp(directory)
    except PermissionError as err:
        if mode is None:
            raise
        _log.warning(
            "%s: directory rejected the temp file (errno=%s); "
            "falling back to in-place write",
            target, err.errno,
        )
        _write_in_place(target, data)
        return
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if mode is not None:
            if hasattr(os, "chown"):
                try:
                    os.chown(tmp, owner[0], owner[1])
                except PermissionError as err:
                    _log.warning(
                        "%s: chown rejected (errno=%s); "
                        "falling back to in-place write",
                        target, err.errno,
                    )
                    with contextlib.suppress(OSError):
                        os.unlink(tmp)
                    _write_in_place(target, data)
                    return
            os.chmod(tmp, mode)
            try:
                _copy_xattrs(target, tmp)
            except OSError as err:
                if err.errno not in _XATTR_FALLBACK:
                    raise
                # Replacing the inode would drop an attribute or ACL entry the
                # target still carries; keep that inode instead.
                _log.warning(
                    "%s: extended attributes rejected (errno=%s); "
                    "falling back to in-place write",
                    target, err.errno,
                )
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                _write_in_place(target, data)
                return
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _restore_before(path: str, before: bytes | None) -> tuple[bool, str]:
    try:
        if before is None:
            try:
                os.unlink(path)
            except FileNotFoundError as exc:
                _log.debug("%s: rollback unlink found no file: %s", path, exc)
            return True, ""
        _atomic_write_bytes(path, before)
        return True, ""
    except OSError as exc:
        _log.warning("%s: rollback failed: %s", path, exc)
        return False, str(exc)


def write_text_exact(path: str, content: str) -> WriteReceipt:
    data = encode_content(content)
    before = _read_bytes(path)
    change = classify_change(before, data)
    if change == CHANGE_IDENTICAL:
        return WriteReceipt(path=path, bytes_written=len(data), change=change)
    try:
        _atomic_write_bytes(path, data)
    except BaseException:
        if _read_bytes(path) != before:
            _restore_before(path, before)
        raise
    actual = _read_bytes(path)
    if actual != data:
        rolled_back, rollback_error = _restore_before(path, before)
        raise FileByteMismatch(
            path, data, actual, rolled_back=rolled_back,
            rollback_error=rollback_error)
    return WriteReceipt(path=path, bytes_written=len(data), change=change)


def read_text_exact(path: str) -> str:
    with open(path, "rb") as f:
        return decode_content(f.read())
