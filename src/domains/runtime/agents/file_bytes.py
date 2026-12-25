"""Byte-exact text writes for the engine file service.

Engines that delegate file I/O to the client send whole-file content through
``fs/write_text_file``: the bytes written here are the bytes the tool reports,
so the service encodes, writes and reads back UTF-8 bytes itself instead of
leaving the translation to a text-mode handle. A trailing-whitespace-only
request is reported as such, which keeps "the file did not change" and "only
the tail changed" distinguishable at the receipt.
"""
from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import stat

_log = logging.getLogger(__name__)

#: Tail characters that a write may change without changing the content a
#: reader sees; anything outside this set counts as a content change.
_TRAILING_WHITESPACE = b" \t\r\n\x0b\x0c"

#: Write receipts: how the request changed the file on disk.
CHANGE_CREATED = "created"
CHANGE_IDENTICAL = "identical"
CHANGE_TRAILING = "trailing_whitespace_only"
CHANGE_CONTENT = "content"


class FileByteMismatch(RuntimeError):
    """The bytes read back after a write differ from the bytes written."""


@dataclasses.dataclass(frozen=True)
class WriteReceipt:
    path: str
    bytes_written: int
    change: str


def encode_content(content: str) -> bytes:
    """UTF-8 bytes of ``content``; surrogateescape keeps read→write lossless."""
    return content.encode("utf-8", "surrogateescape")


def decode_content(data: bytes) -> str:
    return data.decode("utf-8", "surrogateescape")


def classify_change(before: bytes | None, after: bytes) -> str:
    """How ``after`` relates to the file's previous bytes (``None`` = absent)."""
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
    """Create a fresh temp file whose mode the kernel derives from the umask.

    ``O_CREAT|O_EXCL`` lets the kernel apply the process umask to ``0o666``, so
    a new file lands on the same bits a plain ``open()`` would give it without
    reading or writing the process-wide mask. ``O_EXCL`` makes a guessed name
    fail rather than reuse a path a symlink already occupies.
    """
    while True:
        name = os.path.join(directory, f".fs-write-{os.urandom(8).hex()}.tmp")
        try:
            fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
        except FileExistsError:
            continue
        return fd, name


def _write_in_place(target: str, data: bytes) -> None:
    """Overwrite the inode ``target`` names, truncating any longer tail."""
    with open(target, "r+b") as f:
        f.write(data)
        f.truncate()


def _write_denied_by_target_mode(target: str, owner: tuple[int, int]) -> bool:
    """Whether the effective user cannot write an existing target in place.

    Replacing the directory entry only needs a writable directory, so a
    read-only file owned by the writer would be swapped without the
    ``PermissionError`` that an in-place open raises. Root keeps its kernel
    write permission, which ``access`` reports.
    """
    if not hasattr(os, "geteuid") or os.geteuid() != owner[0]:
        return False
    return not os.access(target, os.W_OK, effective_ids=True)


def _atomic_write_bytes(path: str, data: bytes) -> None:
    """Write ``data`` to the file ``path`` names, keeping that file's identity.

    ``path`` is resolved before the rename: replacing a symlink's own entry
    would leave the link pointing at the old target, so the caller would read
    back untouched content. An existing file keeps its mode and owner; a new
    one gets what ``open()`` would create. A file with other hard links is
    rewritten in place, since replacing it would detach every other name of
    the same inode.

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
        # The inode is shared, so it must be edited rather than replaced; a
        # crash mid-write leaves the file partially updated and there is no
        # way to swap in new bytes without detaching the other names.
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
        # The directory refuses new names but the existing inode is writable.
        _write_in_place(target, data)
        return
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if mode is not None:
            # The temp file carries the process's identity; the owner is
            # restored first so that a privileged chown cannot strip setuid
            # bits that the following chmod sets.
            if hasattr(os, "chown"):
                try:
                    os.chown(tmp, owner[0], owner[1])
                except PermissionError as err:
                    # A non-root writer cannot give the replacement the target's
                    # owner; replacing the inode would hand the file to the
                    # writer and bypass the target's mode bits. Edit the existing
                    # inode instead so the owner and write permission still rule.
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
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_text_exact(path: str, content: str) -> WriteReceipt:
    """Write ``content`` to ``path`` byte for byte and verify what landed.

    A write that would leave the file unchanged does not touch the disk, so a
    repeated identical write reports ``identical`` without bumping the mtime.
    """
    data = encode_content(content)
    before = _read_bytes(path)
    change = classify_change(before, data)
    if change == CHANGE_IDENTICAL:
        return WriteReceipt(path=path, bytes_written=len(data), change=change)
    _atomic_write_bytes(path, data)
    actual = _read_bytes(path)
    if actual != data:
        raise FileByteMismatch(
            f"{path}: wrote {len(data)} bytes, read back "
            f"{len(actual or b'')} bytes")
    return WriteReceipt(path=path, bytes_written=len(data), change=change)


def read_text_exact(path: str) -> str:
    """Read ``path`` as text that :func:`write_text_exact` puts back unchanged."""
    with open(path, "rb") as f:
        return decode_content(f.read())