import hashlib
import os
import subprocess

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_cached_version = None
_cached_fingerprint_ts = None

_FINGERPRINT_PATHS = (
    "src/api/db_setup.py",
    "src/api/main.py",
    "src/kernel/config.py",
    "src/kernel/session_manager.py",
    "src/kernel/mysql_compat.py",
)


def current_code_version() -> str:
    global _cached_version
    if _cached_version:
        return _cached_version
    _cached_version = _compute_version()
    return _cached_version


def _compute_version() -> str:
    env_ver = (os.environ.get("GRAPE_DEPLOY_VERSION") or "").strip()
    if env_ver:
        return env_ver
    ver = _git_version()
    if ver:
        return ver
    return "fp-" + _content_fingerprint()[:12]


def _git_version() -> str:
    try:
        out = subprocess.run(
            ["git", "-C", _ROOT, "log", "-1", "--format=%cd-%H",
             "--date=format:%Y.%m.%d"],
            capture_output=True, text=True, timeout=10,
        )
        if out.returncode == 0 and out.stdout.strip():
            return _git_version_from_output(out.stdout.strip())
    except Exception:
        pass
    return ""


def _git_version_from_output(line: str) -> str:
    line = line.strip()
    date_part, sep, full_hash = line.partition("-")
    if not sep or not date_part or not full_hash:
        return ""
    return f"g-{date_part}-{full_hash[:12]}"


def _content_fingerprint() -> str:
    h = hashlib.sha256()
    for rel in _FINGERPRINT_PATHS:
        path = os.path.join(_ROOT, rel)
        try:
            with open(path, "rb") as f:
                h.update(rel.encode())
                h.update(f.read())
        except OSError:
            h.update(rel.encode())
    return h.hexdigest()
