from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import stat

_log = logging.getLogger(__name__)

_TRAILING_WHITESPACE = b" \t\r\n\x0b\x0c"

CHANGE_CREATED = "created"
CHANGE_IDENTICAL = "identical"
CHANGE_TRAILING = "trailing_whitespace_only"
CHANGE_CONTENT = "content"


class FileByteMismatch(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class WriteReceipt:
    path: str
    bytes_written: int
    change: str


def encode_content(content: str) -> bytes:
    return content.encode("utf-8", "surrogateescape")


def decode_content(data: bytes) -> str:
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


def _atomic_write_bytes(path: str, data: bytes) -> None:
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
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_text_exact(path: str, content: str) -> WriteReceipt:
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
    with open(path, "rb") as f:
        return decode_content(f.read())