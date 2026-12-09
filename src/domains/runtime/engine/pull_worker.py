"""Grape Pull Worker (thin outbound install dispatcher, machine side).

Spec: devbox auto-install machine pool (2026-12-04, dual-loop revision 2026-12-05).
One per machine credential, runs as root under ``grape-pull-worker.service``
(installed by ``scripts/install-pull.sh``).

Two independent loops (spec section 0-7 -- never merged, each keeps its own pace):
  1. heartbeat loop, 15s: POST /api/runtime/heartbeat (worker endpoint reuse,
     empty runtime_ids; online judgment + resource columns land in
     runtime_credentials -- the single source of truth). The response carries
     latest_version; a stale local VERSION triggers an idempotent self-upgrade
     (re-run the bootstrap script).
  2. claim loop, 30s: GET /api/install/pending with the machine-level rta_
     credential. When a task exists: run ``install-worker.sh`` as a subprocess
     with the task parameters (user rta_ token + server + device), then report
     via POST /api/install/report.

Deliberately NOT here (see spec section 9: independent thin file, not a third
cloud_worker branch): engine probing, claim, sandbox management, usage
reporting. This module must not import cloud_worker/agent internals -- enforced
by tests/runtime/test_pull_worker_guard.py.

Reuse from the existing worker chain: RuntimeClient (this file never touches
HTTP by hand), the whoami env trio (single implementation source), and the 401
self-terminate semantics (N consecutive 401/403 rounds -> exit, systemd keeps
a revoked credential from respawning into a zombie by RestartSec backoff).
"""
import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import uuid

from src.domains.runtime.engine.client import RuntimeClient
from src.domains.runtime.engine.pull_worker_state import (
    env_float as _env_float,
    read_whoami_cache as _read_whoami_cache,
    write_whoami_cache as _write_whoami_cache,
)
from src.domains.runtime.engine.pull_worker_retire import retire_unit

log = logging.getLogger("devops-bot")

# Pull worker env trio: written once by scripts/install-pull.sh (identity is
# fixed at bootstrap; the worker side never recomputes its own identity).
POLL_INTERVAL = max(5.0, _env_float("PULL_WORKER_POLL_INTERVAL", 30.0))
HEARTBEAT_INTERVAL = max(5.0, _env_float("PULL_WORKER_HEARTBEAT_INTERVAL", 15.0))
REVOKED_EXIT_ROUNDS = 5  # same N=5 rule as cloud_worker whoami/refresh suicide
_UPGRADE_COOLDOWN, _UPGRADE_SCRIPT, _REPORT_LOG_TAIL = 600, "/api/runtime/install-pull", 40  # upgrade backoff / upgrade endpoint / report tail lines

def _heartbeat_metrics() -> dict:
    """Light metrics for the worker heartbeat (mem/disk percents + disk bytes;
    CPU is not reported -- no consumer reads it and the two-sample /proc/stat
    probe costs 0.2s per heartbeat). Keys match the server heartbeat body;
    None = not reported."""
    m: dict = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            total = avail = 0
            for line in f:
                if line.startswith("MemTotal:"):
                    total = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    avail = int(line.split()[1])
                    break
        if total:
            m["memory_percent"] = round((total - avail) * 100.0 / total, 1)
    except Exception as _e:  # noqa: BLE001 - resource report is best-effort
        log.debug(f"[pull] memory report skipped: {_e}")
    try:
        import shutil
        du = shutil.disk_usage("/opt" if os.path.isdir("/opt") else "/")
        m["disk_percent"] = round(100.0 - du.free * 100.0 / du.total, 1)
        m["disk_avail_bytes"] = du.free
        m["disk_total_bytes"] = du.total
    except Exception as _e:  # noqa: BLE001
        log.debug(f"[pull] disk report skipped: {_e}")
    return m


def _local_version() -> str:
    """Package VERSION at the install root: this file sits five dirnames below it
    (<root>/src/domains/runtime/engine/pull_worker.py). Four = <root>/src, always ""
    in a shipped package -> endless self-upgrade on every heartbeat."""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))))
    try:
        with open(os.path.join(root, "VERSION"), "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:  # noqa: BLE001 - missing VERSION = cannot compare
        return ""


def _upgrade_launch_cmd(path: str, client: "RuntimeClient") -> list:
    """Bootstrap argv, launched outside this unit's cgroup: the bootstrap stops this
    very unit, so a plain detached Popen is TERM'd mid-upgrade (worker left down).
    Transient systemd unit when available, detached session otherwise."""
    base = ["bash", path, "--token", client.token, "--server", client.base]
    if shutil.which("systemd-run"):
        unit = "grape-pull-upgrade-%s" % uuid.uuid4().hex[:8]
        return ["systemd-run", "--collect", "--no-block", "--quiet",
                "--unit", unit] + base
    return base


def _maybe_self_upgrade(client: RuntimeClient, latest: str) -> None:
    """Idempotent self-upgrade when the package VERSION lags latest_version:
    re-run the bootstrap script outside the unit's cgroup (same credential = refresh
    code + restart). Cooldown keeps a
    failing upgrade from looping (agent.py backoff semantics, light)."""
    if not latest or latest == _local_version():
        return
    now = time.time()
    if now - _maybe_self_upgrade.last_try < _UPGRADE_COOLDOWN:
        return
    _maybe_self_upgrade.last_try = now
    log.info(f"[pull] package VERSION {_local_version()!r} < latest {latest!r}; "
             "re-running bootstrap (idempotent upgrade)")
    import urllib.request
    import tempfile
    try:
        with urllib.request.urlopen(client.base + _UPGRADE_SCRIPT, timeout=30) as resp:
            content = resp.read().decode("utf-8", "replace")
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
            f.write(content)
            path = f.name
        os.chmod(path, 0o700)
        subprocess.Popen(_upgrade_launch_cmd(path, client),
                         start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:  # noqa: BLE001 - retried after cooldown
        log.warning(f"[pull] self-upgrade failed (retry after cooldown): {e}")


_maybe_self_upgrade.last_try = 0.0


async def _whoami_once(client: RuntimeClient) -> dict:
    """Single whoami probe: rename-follow + identity refresh + cache write.
    Raises CredentialRevokedError on 401 (caller counts the suicide streak)."""
    fresh = await client.whoami()
    if fresh.get("credential_uid"):
        cached = _read_whoami_cache()
        if cached and cached.get("name") and fresh.get("name") != cached.get("name"):
            log.info(f"[pull] host credential renamed: {cached.get('name')} -> {fresh.get('name')}")
        _write_whoami_cache(fresh)
    return fresh


def _download_install_script(client: RuntimeClient, dest: str) -> bool:
    """Fetch install-worker.sh from the controller's public endpoint (same
    script the manual one-click install uses -- one implementation source)."""
    import urllib.request
    import urllib.error
    url = client.base + "/api/runtime/install"
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=30) as resp:
            content = resp.read().decode("utf-8", "replace")
        with open(dest, "w", encoding="utf-8") as f:
            f.write(content)
        return True
    except Exception as e:  # noqa: BLE001 - reported as install failure
        log.warning(f"[pull] install script download failed: {e}")
        return False


def _failure_from_log(lines: list) -> str:
    """取脚本自己打的最后一条 Error 行当 failure_reason，别只报 exit code。

    安装脚本失败时以 `[install-worker] Error: ...` 收尾；把这一行抬进
    failure_reason，控制台页面（只读 failure_reason）就能直接看到真因，40 行
    tail 仍进 log_excerpt 供深挖。无 Error 行返回空串，调用方回落 exit code。
    """
    for ln in reversed(lines or []):
        if "Error:" in ln:
            return ln.strip()[:300]
    return ""


async def _run_install_task(client: RuntimeClient, task: dict) -> dict:
    """Execute one install task: install-worker.sh subprocess + report.

    task: {record_id, token, server, device_name, root}
    Returns the report payload (exit_code + tail log lines), never raises
    for install failures -- failure is a reportable result, not a crash.

    The install script can run for up to an hour; it is executed on a worker
    thread (``asyncio.to_thread``) so the heartbeat loop sharing this event
    loop keeps its 15s cadence. A synchronous ``subprocess.run`` here froze
    the whole loop and let a live host look dead past ``_HOST_FRESH_SECONDS``
    (REQ-D03/D04, 429-ban bucket feed).
    """
    import tempfile
    record_id = str(task.get("record_id") or "")
    server = (task.get("server") or client.base).rstrip("/")
    device = (task.get("device_name") or "").strip()
    token = (task.get("token") or "").strip()
    lines = []
    exit_code = -1
    failure = ""
    with tempfile.TemporaryDirectory(prefix="grape-pull-") as td:
        script_path = os.path.join(td, "install-worker.sh")
        # A13 Traces 腿（第 10 轮）：安装是机器侧唯一长动作（≤1h），
        # feature_span 后 Tempo 可看 service=grape-worker；OTel 未启用零开销。
        from src.kernel.otel import feature_span
        with feature_span("worker.install_task", {"install.record_id": record_id}):
            if not token:
                failure = "task missing user token"
            elif not _download_install_script(client, script_path):
                failure = "failed to download install-worker.sh from controller"
            else:
                cmd = ["bash", script_path, "--token", token, "--server", server, "--root"]
                if device:
                    cmd += ["--device", device]
                log.info(f"[pull] running install task record={record_id} device={device or '(auto)'}")
                try:
                    proc = await asyncio.to_thread(
                        subprocess.run, cmd, capture_output=True, text=True, timeout=3600)
                    exit_code = proc.returncode
                    _out = proc.stdout or ""
                    _err = proc.stderr or ""
                    if isinstance(_out, (bytes, bytearray)):
                        _out = _out.decode("utf-8", "replace")
                    if isinstance(_err, (bytes, bytearray)):
                        _err = _err.decode("utf-8", "replace")
                    raw = _out + "\n" + _err
                    lines = [ln for ln in raw.splitlines() if ln.strip()][-_REPORT_LOG_TAIL:]
                except subprocess.TimeoutExpired as e:
                    exit_code = 124
                    failure = "install script timeout (3600s)"
                    raw = ((e.stdout or b"").decode("utf-8", "replace")
                           if isinstance(e.stdout, (bytes, bytearray)) else str(e.stdout or ""))
                    lines = [ln for ln in raw.splitlines() if ln.strip()][-_REPORT_LOG_TAIL:]
                except Exception as e:  # noqa: BLE001 - reported, not fatal
                    failure = f"install subprocess error: {e}"
    if exit_code != 0 and not failure:
        failure = _failure_from_log(lines) or f"install-worker.sh exit code {exit_code}"
    # token never goes into logs (spec: user rta_ tokens stay out of machine logs)
    return {
        "record_id": record_id,
        "status": "succeeded" if exit_code == 0 else "failed",
        "exit_code": exit_code,
        "log_lines": lines,
        "failure_reason": failure,
    }


async def _report(client: RuntimeClient, payload: dict) -> bool:
    """Send one report; returns True when the controller accepted it."""
    try:
        resp = await client.install_report(payload)
        return bool(resp and resp.get("ok"))
    except Exception as e:  # noqa: BLE001 - retried on next cycle if lost
        log.warning(f"[pull] report failed (will not retry this cycle): {e}")
        return False


async def _heartbeat_loop(client: RuntimeClient) -> None:
    """Loop 1 (15s): worker heartbeat reuse (online judgment + resource columns
    land in runtime_credentials) + latest_version self-upgrade check. A revoked
    credential shows here even while the claim loop is busy in a 1h install
    subprocess -- so this loop owns the 401 suicide for that case."""
    revoked = 0
    while True:
        try:
            resp = await client.heartbeat([], metrics=_heartbeat_metrics())
            revoked = 0
            if resp and resp.get("status") == "ok":
                _maybe_self_upgrade(client, str(resp.get("latest_version") or ""))
            # whoami: identity refresh + rename-follow (side-channel, cheap)
            await _whoami_once(client)
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ == "CredentialRevokedError":
                revoked += 1
                log.warning(f"[pull] heartbeat revoked streak={revoked}")
                if revoked >= REVOKED_EXIT_ROUNDS:
                    log.error("[pull] machine credential revoked (401 x5), exiting -- "
                               "the host was removed from the install pool")
                    retire_unit("machine credential revoked (401 x5)")
                    os._exit(1)  # retire_unit stopped the unit; this also covers non-systemd
            else:
                log.warning(f"[pull] heartbeat error ({type(e).__name__}: {e}); "
                            "retrying next interval")
        await asyncio.sleep(HEARTBEAT_INTERVAL)


async def _claim_loop(client: RuntimeClient) -> int:
    """Loop 2 (30s): atomic claim of pending installs (pure claim -- no
    heartbeat semantics on this endpoint, spec section 0-6)."""
    revoked_streak = poll_fail_streak = 0
    while True:
        try:
            # 自报 origin 落 last_server_url（白名单校验后派单优先用）。
            task = await client.install_pending(
                {"server_url": os.environ.get("PULL_WORKER_SERVER_URL", "").strip()})
            revoked_streak = poll_fail_streak = 0  # 成功一轮即清零两计数（12-08）
            # server envelope unwrap: {"task": {...}} on claim, null when idle
            # (e2e 2026-12-05: straight-through made idle look like record_id=0).
            if isinstance(task, dict) and "record_id" not in task and "task" in task:
                task = task.get("task") or None
            if task is None:
                await asyncio.sleep(POLL_INTERVAL)
                continue
            report = await _run_install_task(client, task)
            await _report(client, report)
            if report["status"] == "succeeded":
                log.info(f"[pull] install task done: record={report['record_id']}")
            else:
                log.warning(f"[pull] install task failed: record={report['record_id']} "
                            f"reason={report['failure_reason']}")
        except Exception as e:  # noqa: BLE001
            name = type(e).__name__
            if name == "CredentialRevokedError":
                revoked_streak += 1
                log.warning(f"[pull] credential revoked streak={revoked_streak}")
                if revoked_streak >= REVOKED_EXIT_ROUNDS:
                    log.error("[pull] machine credential revoked (401 x5), exiting -- "
                              "the host was removed from the install pool")
                    retire_unit("machine credential revoked (401 x5)")
                    return 1
            else:
                poll_fail_streak += 1  # transient error streak, cleared on a successful round
                backoff = min(POLL_INTERVAL * (2 ** min(poll_fail_streak - 1, 4)), POLL_INTERVAL * 16)
                log.warning(f"[pull] poll error ({name}: {e}); retrying in {backoff:.0f}s")
                await asyncio.sleep(backoff)
                continue
            await asyncio.sleep(POLL_INTERVAL)


async def _amain() -> int:
    server = os.environ.get("PULL_WORKER_SERVER_URL", "").strip()
    token = os.environ.get("PULL_WORKER_TOKEN", "").strip()
    if not server or not token:
        log.error("[pull] missing env trio (PULL_WORKER_SERVER_URL / PULL_WORKER_TOKEN) "
                  "-- bootstrap script must have written pull-worker.env")
        return 2
    client = RuntimeClient(server, token)
    log.info(f"[pull] start: server={server} credential_uid="
             f"{os.environ.get('PULL_WORKER_CREDENTIAL_UID', '?')} "
             f"heartbeat={HEARTBEAT_INTERVAL}s poll={POLL_INTERVAL}s")
    hb = asyncio.create_task(_heartbeat_loop(client))
    try:
        return await _claim_loop(client)
    finally:
        hb.cancel()


def main() -> None:
    try:
        sys.exit(asyncio.run(_amain()))
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
