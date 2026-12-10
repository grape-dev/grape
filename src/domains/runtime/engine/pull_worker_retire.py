import os
import re
import shutil
import subprocess

from src.kernel.config import log

_UNIT_RE = re.compile(r"([A-Za-z0-9@_.\\-]+\.service)")


def _unit_from_cgroup(path: str = "/proc/self/cgroup") -> str:
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return ""
    hits = _UNIT_RE.findall(text)
    return hits[-1] if hits else ""


def _unit_from_credential_uid() -> str:
    uid = (os.environ.get("PULL_WORKER_CREDENTIAL_UID") or "").strip()[:8]
    return f"grape-pull-worker-{uid}" if uid else ""


def resolve_unit_name() -> str:
    return _unit_from_cgroup() or _unit_from_credential_uid()


def retire_unit(reason: str) -> bool:
    unit = resolve_unit_name()
    if not unit:
        log.error(f"[pull] retire requested ({reason}) but the unit name is unknown -- stop this worker manually")
        return False
    if not shutil.which("systemctl"):
        log.error(f"[pull] retire requested ({reason}) but systemctl is absent -- stop {unit} manually")
        return False
    log.error(f"[pull] retiring: disable+stop {unit} ({reason}) -- this install host is no longer "
              f"in the pool; re-run the bootstrap from the console to re-enable it")
    try:
        proc = subprocess.run(["systemctl", "disable", "--now", unit],
                              check=False, timeout=30,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:  # noqa: BLE001 - retiring is best-effort, the exit still happens
        log.error(f"[pull] self-retire failed ({type(e).__name__}: {e}); stop {unit} manually")
        return False
    if proc.returncode != 0:
        log.error(f"[pull] self-retire incomplete: systemctl disable --now {unit} "
                  f"rc={proc.returncode}; stop {unit} manually (Restart=always may relaunch it)")
        return False
    return True