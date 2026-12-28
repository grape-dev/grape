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
from src.domains.runtime.engine.worker_retire import retire_unit
from src.kernel.upgrade_trust import (
    check_install_url,
    download_ssl_context,
    expected_sha256,
    verify_sha256_file,
)

log = logging.getLogger("devops-bot")

POLL_INTERVAL = max(5.0, _env_float("PULL_WORKER_POLL_INTERVAL", 30.0))
HEARTBEAT_INTERVAL = max(5.0, _env_float("PULL_WORKER_HEARTBEAT_INTERVAL", 15.0))
REVOKED_EXIT_ROUNDS = 5
_UPGRADE_COOLDOWN, _UPGRADE_SCRIPT, _REPORT_LOG_TAIL = 600, "/api/runtime/install-pull", 40


def _retire_and_stop(message: str, reason: str) -> None:
    """401 收口：log + 退役 unit，退出原语留给调用循环（心跳直接退出、claim 返回码）。"""
    log.error(message)
    retire_unit(reason)


def _heartbeat_metrics() -> dict:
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
    except Exception as _e:
        log.debug(f"[pull] memory report skipped: {_e}")
    try:
        import shutil
        du = shutil.disk_usage("/opt" if os.path.isdir("/opt") else "/")
        m["disk_percent"] = round(100.0 - du.free * 100.0 / du.total, 1)
        m["disk_avail_bytes"] = du.free
        m["disk_total_bytes"] = du.total
    except Exception as _e:
        log.debug(f"[pull] disk report skipped: {_e}")
    return m


def _local_version() -> str:
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))))
    try:
        with open(os.path.join(root, "VERSION"), "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def _upgrade_launch_cmd(path: str, client: "RuntimeClient") -> list:
    base = ["bash", path, "--token", client.token, "--server", client.base]
    if shutil.which("systemd-run"):
        unit = "grape-pull-upgrade-%s" % uuid.uuid4().hex[:8]
        return ["systemd-run", "--collect", "--no-block", "--quiet",
                "--unit", unit] + base
    return base


def _audit_upgrade_rejected(reason: str, detail: dict) -> None:
    try:
        from src.domains.mgmt.public import log_audit
        log_audit("pull_worker_upgrade_rejected", detail={
            "reason": reason,
            **{str(k): str(v)[:200] for k, v in (detail or {}).items()}})
    except Exception as e:
        log.warning(f"[pull] self-upgrade audit write failed: {e}")


def _refuse_upgrade(reason: str, detail: dict, path: str = "") -> None:
    if path:
        try:
            os.unlink(path)
        except OSError as _ue:
            log.warning(f"[pull] temp package cleanup failed path={path}: {_ue}")
    log.warning(f"[pull] self-upgrade refused ({reason}): {detail}")
    _audit_upgrade_rejected(reason, detail)


def _maybe_self_upgrade(client: RuntimeClient, latest: str) -> None:
    if not latest or latest == _local_version():
        return
    now = time.time()
    if now - _maybe_self_upgrade.last_try < _UPGRADE_COOLDOWN:
        return
    _maybe_self_upgrade.last_try = now
    log.info(f"[pull] package VERSION {_local_version()!r} < latest {latest!r}; "
             "re-running bootstrap (idempotent upgrade)")
    import tempfile
    import urllib.request
    url = str(client.base or "").rstrip("/") + _UPGRADE_SCRIPT
    allowed, why = check_install_url(url, configured_base=str(client.base or ""))
    if not allowed:
        _refuse_upgrade("insecure_url", {"url": url, "detail": why})
        return
    path = ""
    try:
        with urllib.request.urlopen(url, timeout=30,
                                    context=download_ssl_context()) as resp:
            content = resp.read().decode("utf-8", "replace")
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
            f.write(content)
            path = f.name
        expected = expected_sha256("GRAPE_PULL_WORKER_SHA256")
        if expected:
            matched, actual = verify_sha256_file(path, expected)
            if not matched:
                _refuse_upgrade("sha256_mismatch",
                                {"url": url, "expected": expected, "actual": actual}, path)
                return
        os.chmod(path, 0o700)
        subprocess.Popen(_upgrade_launch_cmd(path, client),
                         start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log.warning(f"[pull] self-upgrade failed (retry after cooldown): {e}")


_maybe_self_upgrade.last_try = 0.0


async def _whoami_once(client: RuntimeClient) -> dict:
    fresh = await client.whoami()
    if fresh.get("credential_uid"):
        cached = _read_whoami_cache()
        if cached and cached.get("name") and fresh.get("name") != cached.get("name"):
            log.info(f"[pull] host credential renamed: {cached.get('name')} -> {fresh.get('name')}")
        _write_whoami_cache(fresh)
    return fresh


def _download_install_script(client: RuntimeClient, dest: str) -> bool:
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
    except Exception as e:
        log.warning(f"[pull] install script download failed: {e}")
        return False


def _failure_from_log(lines: list) -> str:
    for ln in reversed(lines or []):
        if "Error:" in ln:
            return ln.strip()[:300]
    return ""


async def _run_install_task(client: RuntimeClient, task: dict) -> dict:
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
                except Exception as e:
                    failure = f"install subprocess error: {e}"
    if exit_code != 0 and not failure:
        failure = _failure_from_log(lines) or f"install-worker.sh exit code {exit_code}"
    return {
        "record_id": record_id,
        "status": "succeeded" if exit_code == 0 else "failed",
        "exit_code": exit_code,
        "log_lines": lines,
        "failure_reason": failure,
    }


async def _report(client: RuntimeClient, payload: dict) -> bool:
    try:
        resp = await client.install_report(payload)
        return bool(resp and resp.get("ok"))
    except Exception as e:
        log.warning(f"[pull] report failed (will not retry this cycle): {e}")
        return False


async def _heartbeat_loop(client: RuntimeClient) -> None:
    revoked = 0
    while True:
        try:
            resp = await client.heartbeat([], metrics=_heartbeat_metrics())
            revoked = 0
            if resp and resp.get("status") == "ok":
                _maybe_self_upgrade(client, str(resp.get("latest_version") or ""))
            await _whoami_once(client)
        except Exception as e:
            if type(e).__name__ == "CredentialRevokedError":
                if getattr(e, "revoked_deleted", False):
                    _retire_and_stop(
                        "[pull] credential revoked-deleted signal (credential "
                        f"id={getattr(e, 'credential_id', 0)}), exiting immediately",
                        f"credential revoked-deleted (credential "
                        f"id={getattr(e, 'credential_id', 0)})")
                    os._exit(1)
                revoked += 1
                log.warning(f"[pull] heartbeat revoked streak={revoked}")
                if revoked >= REVOKED_EXIT_ROUNDS:
                    _retire_and_stop(
                        "[pull] machine credential revoked (401 x5), exiting -- "
                        "the host was removed from the install pool",
                        "machine credential revoked (401 x5)")
                    os._exit(1)
            else:
                log.warning(f"[pull] heartbeat error ({type(e).__name__}: {e}); "
                            "retrying next interval")
        await asyncio.sleep(HEARTBEAT_INTERVAL)


async def _claim_loop(client: RuntimeClient) -> int:
    revoked_streak = poll_fail_streak = 0
    while True:
        try:
            task = await client.install_pending(
                {"server_url": os.environ.get("PULL_WORKER_SERVER_URL", "").strip()})
            revoked_streak = poll_fail_streak = 0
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
        except Exception as e:
            name = type(e).__name__
            if name == "CredentialRevokedError":
                if getattr(e, "revoked_deleted", False):
                    _retire_and_stop(
                        "[pull] credential revoked-deleted signal (credential "
                        f"id={getattr(e, 'credential_id', 0)}), exiting immediately",
                        f"credential revoked-deleted (credential "
                        f"id={getattr(e, 'credential_id', 0)})")
                    return 1
                revoked_streak += 1
                log.warning(f"[pull] credential revoked streak={revoked_streak}")
                if revoked_streak >= REVOKED_EXIT_ROUNDS:
                    _retire_and_stop(
                        "[pull] machine credential revoked (401 x5), exiting -- "
                        "the host was removed from the install pool",
                        "machine credential revoked (401 x5)")
                    return 1
            else:
                poll_fail_streak += 1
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
