import logging
import os
import re
import zipfile

from src.kernel.archive_limits import (
    DEFAULT_MAX_EXTRACT_BYTES,
    PLUGIN_MAX_PACKAGE_ENTRIES,
)

_LOG = logging.getLogger(__name__)
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_ALLOWED_TYPE_BITS = (0, 0o100000, 0o040000)
_READ_CHUNK = 64 * 1024


class UnsafeZipEntryError(ValueError):
    def __init__(self, entry: str, reason: str):
        super().__init__(f"unsafe zip entry {entry!r}: {reason}")
        self.entry = entry
        self.reason = reason


class ZipExtractLimitError(ValueError):
    def __init__(self, limit_bytes: int):
        super().__init__(f"zip extracted size exceeds {limit_bytes} bytes")
        self.limit_bytes = limit_bytes


class ZipEntryLimitError(ValueError):
    def __init__(self, limit_entries: int):
        super().__init__(f"zip entry count exceeds {limit_entries}")
        self.limit_entries = limit_entries


def _validate_entry_name(name: str) -> None:
    if not name or not name.strip():
        raise UnsafeZipEntryError(name, "empty entry name")
    if "\x00" in name:
        raise UnsafeZipEntryError(name, "contains NUL")
    if name.startswith("/") or name.startswith("\\"):
        raise UnsafeZipEntryError(name, "absolute path")
    if _DRIVE_PREFIX.match(name):
        raise UnsafeZipEntryError(name, "drive letter path")
    if name == ".":
        raise UnsafeZipEntryError(name, "invalid entry name")
    if ".." in re.split(r"[/\\]", name):
        raise UnsafeZipEntryError(name, "path traversal segment")


def validate_zip_entries(zf: zipfile.ZipFile, *,
                         max_entries: int = PLUGIN_MAX_PACKAGE_ENTRIES
                         ) -> list[zipfile.ZipInfo]:
    infos = zf.infolist()
    if len(infos) > max_entries:
        raise ZipEntryLimitError(max_entries)
    for info in infos:
        name = info.filename
        _validate_entry_name(name)
        type_bits = (info.external_attr >> 16) & 0o170000
        if type_bits not in _ALLOWED_TYPE_BITS:
            raise UnsafeZipEntryError(name, "symlink or special file entry")
    return infos


def safe_extract_zip(zf: zipfile.ZipFile, dest_dir: str, *,
                     max_bytes: int = DEFAULT_MAX_EXTRACT_BYTES,
                     max_entries: int = PLUGIN_MAX_PACKAGE_ENTRIES,
                     restore_mode: bool = False) -> None:
    real_root = os.path.realpath(dest_dir)
    infos = validate_zip_entries(zf, max_entries=max_entries)
    for info in infos:
        name = info.filename
        target = os.path.realpath(os.path.join(real_root, name))
        if target != real_root and not target.startswith(real_root + os.sep):
            raise UnsafeZipEntryError(name, "escapes destination")

    os.makedirs(real_root, exist_ok=True)
    total = 0
    for info in infos:
        target = os.path.join(real_root, info.filename)
        if info.is_dir():
            os.makedirs(target, exist_ok=True)
            continue
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with zf.open(info, "r") as src, open(target, "wb") as dst:
            while True:
                chunk = src.read(_READ_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ZipExtractLimitError(max_bytes)
                dst.write(chunk)
        if restore_mode:
            mode = info.external_attr >> 16
            if mode:
                real_target = os.path.realpath(target)
                if real_target.startswith(real_root + os.sep):
                    os.chmod(real_target, mode & 0o777)
                else:
                    _LOG.warning("zip member escapes extract dir, skip chmod: %r",
                                 info.filename)