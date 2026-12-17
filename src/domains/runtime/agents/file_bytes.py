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
import os
import stat
import tempfile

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


def _new_file_mode() -> int:
    """Permission bits a plain ``open()`` would give a new file.

    ``os.umask`` is the only way to read the process mask; it is restored
    immediately, so the value is the one a create in this process would see.
    """
    mask = os.umask(0)
    os.umask(mask)
    return 0o666 & ~mask


def _atomic_write_bytes(path: str, data: bytes) -> None:
    """Write ``data`` to the file ``path`` names, keeping that file's identity.

    ``path`` is resolved before the rename: replacing a symlink's own entry
    would leave the link pointing at the old target, so the caller would read
    back untouched content. An existing file keeps its mode; a new one gets
    what ``open()`` would create. A file with other hard links is rewritten in
    place, since replacing it would detach every other name of the same inode.
    """
    target = os.path.realpath(path)
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    try:
        info = os.stat(target)
    except OSError:
        mode, linked = _new_file_mode(), False
    else:
        mode, linked = stat.S_IMODE(info.st_mode), info.st_nlink > 1
    if linked:
        with open(target, "r+b") as f:
            f.write(data)
            f.truncate()
        return
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".fs-write-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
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