from __future__ import annotations

import logging
import os
import platform
import re
import shlex
import struct
import sys
from collections.abc import Iterable

log = logging.getLogger("devops-bot")


ELF_MAGIC = b"\x7fELF"
ELF_E_MACHINE_OFFSET = 18
ELF_EI_DATA_OFFSET = 5
_ELF_DATA_LSB = 1
_ELF_DATA_MSB = 2

_E_MACHINE_TO_ARCH = {
    0x3E: "x86-64",
    0xB7: "aarch64",
}

_ARCH_ALIASES = {
    "x86_64": "x86-64",
    "x86-64": "x86-64",
    "amd64": "x86-64",
    "x64": "x86-64",
    "linux64": "x86-64",
    "linux-x64": "x86-64",
    "linux-x86_64": "x86-64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
    "linux-arm64": "aarch64",
    "linux_arm64": "aarch64",
    "linux_arm": "aarch64",
    "linux-aarch64": "aarch64",
}

NATIVE_BINARY_NAMES = frozenset({
    "chrome",
    "chrome-headless-shell",
    "chrome_crashpad_handler",
    "chromedriver",
    "chromium",
    "headless_shell",
})

NATIVE_CACHE_DIRNAME = ".native-cache"
NATIVE_CACHE_FRAMEWORKS = ("puppeteer", "playwright")

_BROWSER_CACHE_HOME_SUBDIRS = {
    "puppeteer": os.path.join(".cache", "puppeteer"),
    "playwright": os.path.join(".cache", "ms-playwright"),
}

_BROWSER_EXECUTABLE_NAMES = frozenset({
    "chrome",
    "chromium",
    "chrome-headless-shell",
    "headless_shell",
})

_MACHO_MAGICS = {
    b"\xce\xfa\xed\xfe": "<",
    b"\xcf\xfa\xed\xfe": "<",
    b"\xfe\xed\xfa\xce": ">",
    b"\xfe\xed\xfa\xcf": ">",
}
_MACHO_FAT_MAGICS = {
    b"\xca\xfe\xba\xbe": 20,
    b"\xca\xfe\xba\xbf": 32,
}
_MACHO_CPU_TO_ARCH = {
    0x01000007: "x86-64",
    0x0100000C: "aarch64",
}
_PE_MACHINE_TO_ARCH = {
    0x8664: "x86-64",
    0xAA64: "aarch64",
}

_CACHE_SUBDIRS = (
    NATIVE_CACHE_DIRNAME,
    ".cache/puppeteer",
    ".cache/ms-playwright",
    "node_modules/.cache/puppeteer",
    "node_modules/.cache/ms-playwright",
    "node_modules/puppeteer/.local-chromium",
    "node_modules/puppeteer-core/.local-chromium",
)


_SCAN_MAX_DEPTH = int(
    os.environ.get("GRAPE_NATIVE_ARCH_SCAN_MAX_DEPTH", "8") or 8)

_SCAN_MAX_DIRS = int(
    os.environ.get("GRAPE_NATIVE_ARCH_SCAN_MAX_DIRS", "4000") or 4000)

_SCAN_MAX_FILES = int(
    os.environ.get("GRAPE_NATIVE_ARCH_SCAN_MAX_FILES", "256") or 256)

_RELEVANT_DIR_TOKENS = (
    "puppeteer",
    "chrome",
    "chromium",
    "playwright",
    "browser",
    "headless",
    "pnpm",
)


def normalize_arch(value: str) -> str:
    token = str(value or "").strip().lower()
    if not token:
        return ""
    return _ARCH_ALIASES.get(token, "")


def host_machine() -> str:
    try:
        machine = os.uname().machine
    except (AttributeError, OSError):
        machine = platform.machine()
    return str(machine or "")


def host_arch() -> str:
    return normalize_arch(host_machine())


def cache_arch_tag(arch: str | None = None) -> str:
    canonical = normalize_arch(arch or "") if arch else host_arch()
    return canonical or "unknown"


def native_cache_root(workdir: str) -> str:
    return os.path.join(workdir, NATIVE_CACHE_DIRNAME) if workdir else ""


def native_cache_dir(workdir: str, arch: str | None = None) -> str:
    root = native_cache_root(workdir)
    return os.path.join(root, cache_arch_tag(arch)) if root else ""


def native_framework_cache_dirs(workdir: str, arch: str | None = None) -> dict:
    arch_dir = native_cache_dir(workdir, arch)
    if not arch_dir:
        return {name: "" for name in NATIVE_CACHE_FRAMEWORKS}
    return {name: os.path.join(arch_dir, name) for name in NATIVE_CACHE_FRAMEWORKS}


def _normalize_platform(value: str | None) -> str:
    token = str(value or "").strip().lower()
    if token in ("darwin", "macos", "mac", "osx"):
        return "darwin"
    if token.startswith("win") or token in ("cygwin", "msys", "mingw"):
        return "win32"
    if token.startswith("linux"):
        return "linux"
    return token


def host_platform() -> str:
    return _normalize_platform(sys.platform)


def read_macho_archs(path: str) -> list:
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
            if len(head) < 4:
                return []
            magic = head[:4]
            if magic in _MACHO_MAGICS:
                if len(head) < 8:
                    return []
                endian = _MACHO_MAGICS[magic]
                cpu = struct.unpack_from(f"{endian}I", head, 4)[0]
                arch = _MACHO_CPU_TO_ARCH.get(cpu)
                return [arch] if arch else []
            if magic not in _MACHO_FAT_MAGICS:
                return []
            if len(head) < 8:
                return []
            nfat = struct.unpack_from(">I", head, 4)[0]
            stride = _MACHO_FAT_MAGICS[magic]
            if nfat <= 0:
                return []
            # Structural bound: the fat arch table must fit in the remaining
            # file bytes; no fixed arch-count cap (docs/issue-8289/pending-values.md).
            fh.seek(0, os.SEEK_END)
            file_size = fh.tell()
            fh.seek(8)
            if nfat * stride > max(0, file_size - 8):
                return []
            payload = fh.read(nfat * stride)
    except OSError:
        return []
    archs: list = []
    for idx in range(nfat):
        base = idx * stride
        if len(payload) < base + 4:
            break
        cpu = struct.unpack_from(">I", payload, base)[0]
        arch = _MACHO_CPU_TO_ARCH.get(cpu)
        if arch and arch not in archs:
            archs.append(arch)
    return archs


def read_pe_arch(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            head = fh.read(0x40)
            if len(head) < 0x40 or head[:2] != b"MZ":
                return ""
            pe_offset = struct.unpack_from("<I", head, 0x3C)[0]
            # Structural bound: e_lfanew must point inside the file with a
            # full PE signature available (docs/issue-8289/pending-values.md).
            fh.seek(0, os.SEEK_END)
            file_size = fh.tell()
            if pe_offset < 0x40 or pe_offset + 6 > file_size:
                return ""
            fh.seek(pe_offset)
            sig = fh.read(6)
    except OSError:
        return ""
    if len(sig) < 6 or sig[:4] != b"PE\x00\x00":
        return ""
    machine = struct.unpack_from("<H", sig, 4)[0]
    return _PE_MACHINE_TO_ARCH.get(machine, "")


def _binary_arch_matches(path: str, expected: str, platform_name: str):
    if platform_name == "darwin":
        archs = read_macho_archs(path)
        if not archs:
            return None
        return expected in archs
    if platform_name == "win32":
        actual = read_pe_arch(path)
        if not actual:
            return None
        return actual == expected
    actual = read_elf_arch(path)
    if actual:
        return actual == expected
    if platform_name == "linux":
        return None
    archs = read_macho_archs(path)
    if archs:
        return expected in archs
    actual = read_pe_arch(path)
    if actual:
        return actual == expected
    return None


def _is_executable_binary(path: str, platform_name: str) -> bool:
    if not os.path.isfile(path):
        return False
    if platform_name == "win32":
        return os.path.basename(path).lower().endswith(".exe")
    return os.access(path, os.X_OK)


def usable_browser_binary(path: str, host: str | None = None,
                          platform_id: str | None = None) -> str:
    expected = normalize_arch(host or "") or host_arch()
    if not expected or not path or not os.path.isdir(path):
        return ""
    platform_name = _normalize_platform(platform_id or host_platform())
    for item in _walk_binaries(path, False, _SCAN_MAX_DEPTH,
                               _SCAN_MAX_DIRS, _SCAN_MAX_FILES):
        name = os.path.basename(item).lower()
        is_browser_name = name in _BROWSER_EXECUTABLE_NAMES or (
            platform_name == "win32" and name.endswith(".exe")
            and name[:-4] in _BROWSER_EXECUTABLE_NAMES)
        if not is_browser_name:
            continue
        if not _is_executable_binary(item, platform_name):
            continue
        matched = _binary_arch_matches(item, expected, platform_name)
        if matched is False:
            continue
        if matched is None and platform_name == "linux":
            continue
        return item
    return ""


def local_browser_cache_candidates(framework: str,
                                   home: str | None = None) -> list:
    rel = _BROWSER_CACHE_HOME_SUBDIRS.get(str(framework or "").strip().lower())
    if not rel:
        return []
    home_dir = str(home or "").strip() or os.path.expanduser("~")
    if not home_dir:
        return []
    return [os.path.join(home_dir, rel)]


def detect_local_browser_cache(framework: str, *, home: str | None = None,
                               host: str | None = None,
                               platform_id: str | None = None) -> str:
    for candidate in local_browser_cache_candidates(framework, home=home):
        if usable_browser_binary(candidate, host=host, platform_id=platform_id):
            return candidate
    return ""


def read_elf_arch(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            header = fh.read(ELF_E_MACHINE_OFFSET + 2)
    except OSError:
        return ""
    if len(header) < ELF_E_MACHINE_OFFSET + 2 or header[:4] != ELF_MAGIC:
        return ""
    data_encoding = header[ELF_EI_DATA_OFFSET]
    if data_encoding == _ELF_DATA_LSB:
        endian = "<"
    elif data_encoding == _ELF_DATA_MSB:
        endian = ">"
    else:
        return ""
    e_machine = struct.unpack_from(f"{endian}H", header, ELF_E_MACHINE_OFFSET)[0]
    return _E_MACHINE_TO_ARCH.get(e_machine, "")


def declared_arch_from_path(path: str) -> str:
    for part in reversed(str(path or "").replace("\\", "/").split("/")):
        canonical = normalize_arch(part)
        if canonical:
            return canonical
        for piece in reversed(re.split(r"[-_]", part)):
            canonical = normalize_arch(piece)
            if canonical:
                return canonical
    return ""


def _is_native_binary_name(name: str) -> bool:
    token = name.lower()
    if token in NATIVE_BINARY_NAMES:
        return True
    return token.endswith(".exe") and token[:-4] in NATIVE_BINARY_NAMES


def _resolve_root(workdir: str, raw: str) -> str:
    path = str(raw or "").strip()
    if not path:
        return ""
    return path if os.path.isabs(path) else os.path.join(workdir or "", path)


def _walk_binaries(root: str, prune_top_level: bool, max_depth: int,
                   max_dirs: int, max_files: int) -> list:
    found: list = []
    if not root or not os.path.isdir(root):
        return found
    base_depth = os.path.abspath(root).rstrip(os.sep).count(os.sep)
    for dirs_seen, (dirpath, dirnames, filenames) in enumerate(
            os.walk(root, followlinks=False), start=1):
        if dirs_seen > max_dirs or len(found) >= max_files:
            break
        depth = os.path.abspath(dirpath).rstrip(os.sep).count(os.sep) - base_depth
        if depth >= max_depth:
            dirnames[:] = []
        if prune_top_level and depth == 0:
            dirnames[:] = [
                d for d in dirnames
                if any(tok in d.lower() for tok in _RELEVANT_DIR_TOKENS)
            ]
        for name in filenames:
            if _is_native_binary_name(name):
                found.append(os.path.join(dirpath, name))
                if len(found) >= max_files:
                    break
    return found


def iter_native_binaries(workdir: str, extra_targets: Iterable[str] | None = None,
                         home: str | None = None, cache_dirs: Iterable[str] | None = None,
                         max_depth: int = _SCAN_MAX_DEPTH,
                         max_dirs: int = _SCAN_MAX_DIRS,
                         max_files: int = _SCAN_MAX_FILES) -> list:
    roots: list = []
    if workdir:
        roots.extend(os.path.join(workdir, sub) for sub in _CACHE_SUBDIRS)
        if cache_dirs is not None:
            roots.extend(_resolve_root(workdir, d) for d in cache_dirs
                         if str(d or "").strip())
        node_modules = os.path.join(workdir, "node_modules")
        if os.path.isdir(node_modules):
            roots.append(node_modules)
    if home:
        roots.append(os.path.join(home, ".cache", "puppeteer"))
        roots.append(os.path.join(home, ".cache", "ms-playwright"))

    found: list = []
    seen: set = set()
    ordered_roots: list = []
    for root in roots:
        normalized = os.path.abspath(root)
        if normalized not in ordered_roots:
            ordered_roots.append(normalized)
    for root in ordered_roots:
        if not os.path.isdir(root):
            continue
        prune = os.path.abspath(root).rstrip(os.sep) == \
            os.path.abspath(os.path.join(workdir or "", "node_modules")).rstrip(os.sep)
        for path in _walk_binaries(root, prune, max_depth, max_dirs, max_files):
            real = os.path.abspath(path)
            if real not in seen:
                seen.add(real)
                found.append(real)

    for target in extra_targets or []:
        raw = str(target or "").strip()
        if not raw:
            continue
        path = _resolve_root(workdir, raw)
        if os.path.isfile(path):
            if _is_native_binary_name(os.path.basename(path)):
                real = os.path.abspath(path)
                if real not in seen:
                    seen.add(real)
                    found.append(real)
        elif os.path.isdir(path):
            for item in _walk_binaries(path, False, max_depth, max_dirs, max_files):
                real = os.path.abspath(item)
                if real not in seen:
                    seen.add(real)
                    found.append(real)
    return found


def scan_native_arch(workdir: str, host: str | None = None,
                     extra_targets: Iterable[str] | None = None,
                     home: str | None = None,
                     cache_dirs: Iterable[str] | None = None) -> dict:
    out = {"mismatches": [], "declared_anomalies": []}
    expected = normalize_arch(host or "") or host_arch()
    if not expected:
        return out
    for path in iter_native_binaries(workdir, extra_targets=extra_targets,
                                     home=home, cache_dirs=cache_dirs):
        actual = read_elf_arch(path)
        if not actual:
            continue
        declared = declared_arch_from_path(path)
        item = {
            "path": path,
            "declared": declared,
            "actual": actual,
            "host": expected,
        }
        if actual != expected:
            out["mismatches"].append(item)
        elif declared and declared != actual:
            out["declared_anomalies"].append(item)
    return out


def cleanup_hint(path: str, workdir: str | None = None) -> str:
    normalized = str(path or "").replace("\\", "/")
    native_marker = f"/{NATIVE_CACHE_DIRNAME}/"
    if native_marker not in normalized and normalized.startswith(f"{NATIVE_CACHE_DIRNAME}/"):
        native_marker = f"{NATIVE_CACHE_DIRNAME}/"
    idx = normalized.find(native_marker)
    if idx != -1:
        root = normalized[:idx + len(native_marker)]
        remainder = normalized[idx + len(native_marker):]
        arch_segment = remainder.split("/", 1)[0]
        if arch_segment and normalize_arch(arch_segment):
            root = root + arch_segment
        return f"rm -rf {shlex.quote(root)}"
    for marker in (".cache/puppeteer", ".cache/ms-playwright", ".local-chromium"):
        idx = normalized.find("/" + marker + "/")
        if idx != -1:
            root = normalized[:idx + 1 + len(marker)]
            return f"rm -rf {shlex.quote(root)}"
    if workdir and "/node_modules/" in normalized:
        return f"rm -rf {shlex.quote(os.path.join(workdir, 'node_modules'))}"
    return f"rm -f {shlex.quote(path)}"


def cleanup_mismatched_cache(cache_root: str, host: str | None = None,
                             remove: bool = True) -> dict:
    out = {"root": cache_root or "", "hits": [], "removed": []}
    expected = normalize_arch(host or "") or host_arch()
    if not cache_root or not expected or not os.path.isdir(cache_root):
        return out
    for entry in sorted(os.listdir(cache_root)):
        path = os.path.join(cache_root, entry)
        if not os.path.isdir(path):
            continue
        entry_arch = normalize_arch(entry)
        if not entry_arch or entry_arch == expected:
            continue
        out["hits"].append(path)
    if out["hits"]:
        log.warning("native cache arch cleanup: root=%s host=%s hits=%s removing=%s",
                    cache_root, expected, out["hits"], bool(remove))
    if remove:
        import shutil
        for path in out["hits"]:
            try:
                shutil.rmtree(path)
                out["removed"].append(path)
            except OSError:
                continue
        if out["removed"]:
            log.info("native cache arch cleanup: root=%s removed=%s",
                     cache_root, out["removed"])
    return out
