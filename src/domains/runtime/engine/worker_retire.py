import os
import re
import shutil
import subprocess

from src.kernel.config import log

_UNIT_RE = re.compile(r"([A-Za-z0-9@_.\\-]+\.service)")
_WORKER_UNIT_PREFIXES = ("sandbox-worker-", "grape-pull-worker-")


def _unit_from_cgroup(path: str = "/proc/self/cgroup") -> str:
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return ""
    hits = [u for u in _UNIT_RE.findall(text)
            if u.startswith(_WORKER_UNIT_PREFIXES)]
    return hits[-1] if hits else ""


_UNIT_BY_ENV = (
    ("sandbox-worker", "CLOUD_WORKER_CREDENTIAL_UID"),
    ("grape-pull-worker", "PULL_WORKER_CREDENTIAL_UID"),
)


def _unit_from_credential_uid() -> str:
    for _prefix, _env_key in _UNIT_BY_ENV:
        _uid = (os.environ.get(_env_key) or "").strip()[:8]
        if _uid:
            return f"{_prefix}-{_uid}"
    return ""


def resolve_unit_name() -> str:
    return _unit_from_cgroup() or _unit_from_credential_uid()


_SYSTEMCTL_TIMEOUT = float(os.getenv("GRAPE_WORKER_RETIRE_SYSTEMCTL_TIMEOUT", "30"))


def retire_unit(reason: str) -> bool:
    unit = resolve_unit_name()
    if unit and not unit.startswith(_WORKER_UNIT_PREFIXES):
        log.error(f"[retire] refusing to retire non-worker unit {unit} ({reason})")
        return False
    if not unit:
        log.error(f"[retire] retire requested ({reason}) but the unit name is unknown -- stop this worker manually")
        return False
    if not shutil.which("systemctl"):
        log.error(f"[retire] retire requested ({reason}) but systemctl is absent -- stop {unit} manually")
        return False
    log.error(f"[retire] retiring: disable+stop {unit} ({reason}) -- this install host is no longer "
              f"in the pool; re-run the bootstrap from the console to re-enable it")
    try:
        proc = subprocess.run(["systemctl", "disable", "--now", unit],
                              check=False,
                              timeout=_SYSTEMCTL_TIMEOUT,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log.error(f"[retire] self-retire failed ({type(e).__name__}: {e}); stop {unit} manually")
        return False
    if proc.returncode != 0:
        log.error(f"[retire] self-retire incomplete: systemctl disable --now {unit} "
                  f"rc={proc.returncode}; stop {unit} manually (Restart=always may relaunch it)")
        return False
    return True
