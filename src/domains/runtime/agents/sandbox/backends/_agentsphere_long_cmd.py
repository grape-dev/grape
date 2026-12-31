from __future__ import annotations

import shlex
import time

from ._agentsphere_common import (
    _LONG_CMD_CLEANUP_TIMEOUT_S,
    _LONG_CMD_KILL_GRACE_S,
    _LONG_CMD_MARKER_TIMEOUT_S,
    _LONG_CMD_POLL_BACKOFF_MAX_S,
    _LONG_CMD_POLL_DEFAULT_S,
    _LONG_CMD_POLL_JITTER_RATIO,
    _LONG_CMD_POLL_MAX_S,
    _LONG_CMD_POLL_MIN_S,
    _LONG_CMD_PROBE_TIMEOUT_S,
    _LONG_CMD_PROGRESS_LOG_CHARS,
    _LONG_CMD_PROGRESS_POLLS,
    _LONG_CMD_PROGRESS_TAIL_BYTES,
    _LONG_CMD_TAIL_BYTES,
    _LONG_CMD_TAIL_TIMEOUT_S,
    AgentSphereError,
    AgentSphereQuotaError,
    AgentSphereRuntimeError,
    _acquire_gateway_poll,
    _gateway_key_of,
    _next_poll_interval,
    _note_gateway_throttled,
    log,
)


class AgentSphereLongCmdRunner:
    """Bounded long-command poller using marker/log files in the sandbox."""

    def __init__(self, host) -> None:
        self._host = host
        self._last_poll_started = 0.0

    def _long_cmd_poll_interval(self) -> float:
        # Fixed constant (no env override); kept clamped so the poll loop can
        # never be driven outside the documented 1s-30s window.
        return max(_LONG_CMD_POLL_MIN_S, min(_LONG_CMD_POLL_DEFAULT_S, _LONG_CMD_POLL_MAX_S))

    def _prepare_long_cmd(self, cmd: str,
                          envs: dict | None) -> tuple[str, str, str, str, str]:
        import uuid
        uid = uuid.uuid4().hex[:8]
        paths = (
            f"/tmp/_grape_long_{uid}.sh",
            f"/tmp/_grape_long_{uid}.log",
            f"/tmp/_grape_long_{uid}.done",
            f"/tmp/_grape_long_{uid}.code",
            f"/tmp/_grape_long_{uid}.pid",
        )
        script, log_file, done_marker, code_marker, pid_file = paths
        exports = ""
        if envs:
            exports = "".join(
                f"export {k}={shlex.quote(str(v))}\n" for k, v in envs.items())
        body = (
            "#!/bin/sh\n"
            f"echo $$ > {pid_file}\n"
            f"{exports}"
            f"{cmd} > {log_file} 2>&1\n"
            f"echo $? > {code_marker}\n"
            f"touch {done_marker}\n"
        )
        self._host.write_file(script, body)
        _ec, _out = self._host.run_cmd(
            f"chmod +x {script}", timeout=_LONG_CMD_MARKER_TIMEOUT_S)
        if _ec != 0:
            raise AgentSphereRuntimeError(
                f"runtime_error: long command script setup failed ({_out[:120]})")
        launch = (
            "if command -v setsid >/dev/null 2>&1; then "
            f"setsid {script} </dev/null >/dev/null 2>&1 & "
            f"else nohup {script} </dev/null >/dev/null 2>&1 & fi; echo started")
        _ec, _out = self._host.run_cmd(launch, timeout=_LONG_CMD_PROBE_TIMEOUT_S)
        if _ec != 0:
            raise AgentSphereRuntimeError(
                f"runtime_error: long command launch failed ({_out[:120]})")
        return paths

    def _run_long_cmd_impl(self, cmd: str, timeout: int,
                           envs: dict | None = None) -> tuple[int, str]:
        if self._host._sandbox is None:
            raise AgentSphereRuntimeError("runtime_error: sandbox not connected")
        paths = self._prepare_long_cmd(cmd, envs)
        log_file, done_marker, code_marker, pid_file = paths[1:]
        tail_cmd = f"tail -c {_LONG_CMD_TAIL_BYTES} {log_file} 2>/dev/null"
        done = self._poll_long_cmd(
            done_marker, code_marker, tail_cmd, log_file, timeout)
        if done is not None:
            return done
        try:
            self._kill_long_cmd(pid_file)
            _ec, tail = self._host.run_cmd(
                tail_cmd, timeout=_LONG_CMD_TAIL_TIMEOUT_S)
        finally:
            # Always remove sandbox-side script/log/marker files and the pid
            # file, even if the kill or the final tail read raises.
            self._cleanup_long_cmd(*paths)
        elapsed = int(time.monotonic() - self._last_poll_started)
        return -1, (tail or "") + f"\n[long_cmd timeout after {elapsed}s]"

    def _poll_long_cmd(self, done_marker: str, code_marker: str,
                       tail_cmd: str, log_file: str,
                       timeout: int) -> tuple[int, str] | None:
        base_interval = self._long_cmd_poll_interval()
        backoff_cap = min(_LONG_CMD_POLL_MAX_S,
                          max(base_interval, _LONG_CMD_POLL_BACKOFF_MAX_S))
        poll_interval = base_interval
        started = time.monotonic()
        self._last_poll_started = started
        deadline = started + max(1, int(timeout))
        polls = 0
        gateway_key = _gateway_key_of(self._host)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(poll_interval, remaining))
            polls += 1
            _acquire_gateway_poll(gateway_key)
            try:
                _ec, probe = self._host.run_cmd(
                    f"if test -f {done_marker}; then echo done; "
                    f"cat {code_marker} 2>/dev/null; else echo wait; fi",
                    timeout=_LONG_CMD_PROBE_TIMEOUT_S)
            except AgentSphereQuotaError as exc:
                _note_gateway_throttled(gateway_key)
                log.warning(
                    f"[agentsphere] long cmd poll quota limited: {exc}")
                probe = ""
            if "done" in (probe or ""):
                lines = (probe or "").splitlines()
                code_hint = next(
                    (line.strip() for line in lines if line.strip().isdigit()), "")
                return self._collect_long_cmd(
                    code_marker, tail_cmd, done_marker, code_hint=code_hint)
            if polls % _LONG_CMD_PROGRESS_POLLS == 0:
                self._log_long_cmd_progress(log_file, started)
            poll_interval = _next_poll_interval(
                poll_interval, base_interval, backoff_cap,
                jitter_ratio=_LONG_CMD_POLL_JITTER_RATIO)

    def _collect_long_cmd(self, code_marker: str, tail_cmd: str,
                          done_marker: str, *, code_hint: str = "") -> tuple[int, str]:
        if code_hint.isdigit():
            code_text = code_hint
        else:
            _ec, code_out = self._host.run_cmd(
                f"cat {code_marker} 2>/dev/null",
                timeout=_LONG_CMD_MARKER_TIMEOUT_S)
            code_text = (code_out or "").strip()
        _ec, tail = self._host.run_cmd(tail_cmd, timeout=_LONG_CMD_TAIL_TIMEOUT_S)
        exit_code = int(code_text) if code_text.isdigit() else -1
        script = code_marker.replace(".code", ".sh")
        log_file = done_marker.replace(".done", ".log")
        pid_file = done_marker.replace(".done", ".pid")
        self._cleanup_long_cmd(script, log_file, done_marker, code_marker, pid_file)
        return exit_code, (tail or "")

    def _log_long_cmd_progress(self, log_file: str, started: float) -> None:
        _acquire_gateway_poll(_gateway_key_of(self._host))
        _ec, tail = self._host.run_cmd(
            f"tail -c {_LONG_CMD_PROGRESS_TAIL_BYTES} "
            f"{shlex.quote(log_file)} 2>/dev/null",
            timeout=_LONG_CMD_PROBE_TIMEOUT_S)
        elapsed = int(time.monotonic() - started)
        preview = (tail or "").strip()[-_LONG_CMD_PROGRESS_LOG_CHARS:] or "..."
        log.info(f"[agentsphere] long cmd progress [{elapsed}s]: {preview}")

    def _kill_long_cmd(self, pid_file: str) -> None:
        self._host.run_cmd(
            f"if [ -f {pid_file} ]; then "
            f"pgid=$(cat {pid_file} 2>/dev/null); "
            "if [ -n \"$pgid\" ]; then "
            "kill -TERM -- -$pgid 2>/dev/null || kill -TERM $pgid 2>/dev/null || true; "
            f"sleep {_LONG_CMD_KILL_GRACE_S:g}; "
            "kill -KILL -- -$pgid 2>/dev/null || kill -KILL $pgid 2>/dev/null || true; "
            "fi; fi",
            timeout=_LONG_CMD_PROBE_TIMEOUT_S)

    def _cleanup_long_cmd(self, *paths: str) -> None:
        try:
            self._host.run_cmd(
                "rm -f " + " ".join(shlex.quote(x) for x in paths),
                timeout=_LONG_CMD_CLEANUP_TIMEOUT_S)
        except (AgentSphereError, OSError, RuntimeError, TimeoutError) as exc:
            log.warning(f"[agentsphere] long cmd cleanup failed: {exc}")
