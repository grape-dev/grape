import os
import re
import shutil

GRAPE_CLI_MIN_VERSION = (0, 3, 4)

MIN_PYTHON = (3, 12)

GRAPE_CLI_ISSUE_ID_INTERCEPT_VERSION = (0, 3, 4)

GRAPE_CLI_ARTIFACT_GATE_VERSION = (0, 3, 5)

_VERSION_RE = re.compile(r"\d+(?:\.\d+)*")


def parse_version(text) -> tuple:
    m = _VERSION_RE.search(str(text or ""))
    if not m:
        return ()
    return tuple(int(p) for p in m.group(0).split("."))


def version_below(version, floor) -> bool:
    cur = parse_version(version) if isinstance(version, str) else tuple(version or ())
    base = parse_version(floor) if isinstance(floor, str) else tuple(floor or ())
    if not cur or not base:
        return False
    width = max(len(cur), len(base))
    cur = cur + (0,) * (width - len(cur))
    base = base + (0,) * (width - len(base))
    return cur < base


def format_version(version) -> str:
    return ".".join(map(str, tuple(version or ())))


def resolve_cli_binary(raw: str) -> str | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    if os.sep in raw or (os.altsep and os.altsep in raw):
        return raw if os.path.isfile(raw) else None
    return shutil.which(raw)


def intercept_floor():
    raw = (os.environ.get("GRAPE_CLI_ISSUE_ID_INTERCEPT_VERSION") or "").strip()
    if raw:
        parsed = parse_version(raw)
        return parsed or None
    return GRAPE_CLI_ISSUE_ID_INTERCEPT_VERSION


def artifact_gate_floor():
    raw = (os.environ.get("GRAPE_ARTIFACT_GATE_VERSION") or "").strip()
    if raw.lower() in ("none", "off", "0"):
        return None
    if raw:
        return parse_version(raw) or None
    return GRAPE_CLI_ARTIFACT_GATE_VERSION
