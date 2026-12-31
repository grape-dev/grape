from __future__ import annotations

import base64
import shlex
import threading
import time

from src.domains.runtime.agents.sandbox.backends._agentsphere_common import (
    _ACP_CMD_TIMEOUT_S,
    _ACP_DEAD_GRACE_POLLS,
    _ACP_MAX_LINE_BYTES,
    _ACP_POLL_BACKOFF_MAX_S,
    _ACP_POLL_INTERVAL_S,
    _ACP_POLL_JITTER_RATIO,
    _ACP_READLINE_TIMEOUT_S,
    _ACP_SETUP_TIMEOUT_S,
    _ACP_START_GRACE_S,
    _ACP_STDERR_TAIL_CHARS,
    AgentSphereError,
    AgentSphereQuotaError,
    _acquire_gateway_poll,
    _gateway_key_of,
    _next_poll_interval,
    _note_gateway_throttled,
    _redact_text,
    log,
)
from src.domains.runtime.agents.sandbox.backends.api import (
    TransportClosed,
    TransportTimeout,
)


class AgentSphereTransport:

    _MAX_LINE = _ACP_MAX_LINE_BYTES

    def __init__(self, sandbox, hermes_bin="/tmp/hermes/bin/hermes",
                 workdir="/tmp/_grape_acp", envs=None):
        self.sandbox = sandbox
        self.hermes_bin = hermes_bin
        self.workdir = workdir
        self.out_path = f"{workdir}/out.jsonl"
        self.err_path = f"{workdir}/err.log"
        self.fifo_path = f"{workdir}/acp_stdout.fifo"
        self.exit_code_path = f"{workdir}/exit_code"
        self.read_offset = 0
        self.buf = b""
        self.handle = None
        self._started = False
        self._write_lock = threading.Lock()
        self._envs = envs or {}
        self._exit_seen = False
        self._exit_inferred = False
        self._pid_dead = False
        self._idle_after_death = 0
        self._handle_pid = None
        self._poll_interval = _ACP_POLL_INTERVAL_S

    def start(self):
        if self._started:
            raise RuntimeError("already started; call close() first")

        try:
            self.sandbox.run_command(
                f"rm -f {self.out_path} {self.err_path} {self.fifo_path} {self.exit_code_path} && mkdir -p {self.workdir}",
                timeout=_ACP_SETUP_TIMEOUT_S, background=False, merge_credentials=False,
            )

            self.sandbox.run_command(
                f"mkfifo -m 600 {self.fifo_path}",
                timeout=_ACP_SETUP_TIMEOUT_S, background=False, merge_credentials=False,
            )

            self.sandbox.run_command(
                f"nohup sh -c 'cat {self.fifo_path} > {self.out_path}' >/dev/null 2>&1 &",
                timeout=_ACP_SETUP_TIMEOUT_S, background=True, merge_credentials=False,
            )

            self.handle = self.sandbox.run_command(
                f"PYTHONUNBUFFERED=1 {self.hermes_bin} acp > {self.fifo_path} 2> {self.err_path}; "
                f"ec=$?; echo $ec > {self.exit_code_path}.tmp && mv {self.exit_code_path}.tmp {self.exit_code_path}",
                stdin=True,
                background=True,
                timeout=_ACP_CMD_TIMEOUT_S,
                envs=self._envs,
            )

            time.sleep(_ACP_START_GRACE_S)
            self._handle_pid = getattr(self.handle, "pid", None)
            if not self.handle.pid:
                raise RuntimeError(f"hermes acp failed to start; stderr: {self._tail_stderr()}")
            result = self.sandbox.run_command(
                f"kill -0 {self.handle.pid} 2>/dev/null && echo 1 || echo 0",
                timeout=_ACP_SETUP_TIMEOUT_S, background=False, merge_credentials=False,
            )
            cr = result.wait() if hasattr(result, 'wait') else result
            out = getattr(cr, 'stdout', '') or ''
            if out.strip() != "1":
                raise RuntimeError(f"hermes acp died at startup; stderr: {self._tail_stderr()}")
            self._started = True
        except (AgentSphereError, OSError, RuntimeError, TimeoutError, ValueError):
            self.close()
            raise

    def write(self, data: bytes) -> None:
        with self._write_lock:
            self.handle.send_stdin(data if isinstance(data, (bytes, str)) else str(data))

    def readline(self, timeout: float = _ACP_READLINE_TIMEOUT_S) -> str:
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buf:
            if len(self.buf) > self._MAX_LINE:
                raise TransportClosed(f"line exceeds {self._MAX_LINE} bytes")
            chunk = self._read_new()
            if not chunk:
                if not self._exit_seen and self._pid_dead:
                    self._idle_after_death += 1
                    if self._idle_after_death >= _ACP_DEAD_GRACE_POLLS:
                        # hermes exited but the launcher tail never wrote exit_code
                        # (the platform reaps the command group); close the session
                        # instead of polling a marker that will never appear.
                        self._exit_seen = True
                        self._exit_inferred = True
                        log.warning(
                            "[agentsphere] ACP process gone without exit marker; "
                            "inferring session close (poll #%s)",
                            self._idle_after_death)
                        continue
                elif not self._pid_dead:
                    self._idle_after_death = 0
                if self._exit_seen:
                    chunk = self._read_new()
                    self.buf += chunk
                    if b"\n" not in self.buf:
                        raise TransportClosed(self._tail_stderr())
                    break
                if time.monotonic() > deadline:
                    raise TransportTimeout(
                        f"readline timeout after {timeout}s silent; "
                        f"stderr: {self._tail_stderr()}"
                    )
                time.sleep(self._poll_interval)
                self._poll_interval = _next_poll_interval(
                    self._poll_interval, _ACP_POLL_INTERVAL_S,
                    _ACP_POLL_BACKOFF_MAX_S,
                    jitter_ratio=_ACP_POLL_JITTER_RATIO)
                continue
            self._poll_interval = _ACP_POLL_INTERVAL_S
            self.buf += chunk
            deadline = time.monotonic() + timeout
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode("utf-8") + "\n"

    def _read_new(self) -> bytes:
        """Read only the bytes appended after ``self.read_offset``.

        The container-side follower is still ``cat fifo > out.jsonl``; polling
        ``tail -c +offset | base64`` turns that file into an incremental
        protocol, so a long ACP session transfers O(total bytes) instead of
        re-reading the whole transcript every poll (O(n^2)).
        """
        start = self.read_offset + 1
        gateway_key = _gateway_key_of(self.sandbox)
        _acquire_gateway_poll(gateway_key)
        alive = ""
        if self._handle_pid:
            alive = (f"if kill -0 {int(self._handle_pid)} 2>/dev/null; then echo __ALIVE__; "
                     "else echo __DEAD__; fi; ")
        cmd = (
            f"if [ -f {shlex.quote(self.exit_code_path)} ]; then echo __EXIT__; fi; "
            f"{alive}"
            f"if [ -f {shlex.quote(self.out_path)} ]; then "
            f"tail -c +{start} {shlex.quote(self.out_path)} | base64 -w0; "
            "fi"
        )
        try:
            handle = self.sandbox.run_command(
                cmd, timeout=_ACP_SETUP_TIMEOUT_S, background=False, merge_credentials=False)
            result = handle.wait() if hasattr(handle, "wait") else handle
            raw = getattr(result, "stdout", "") or ""
            if isinstance(raw, bytes):
                raw = raw.decode("ascii", errors="ignore")
            text = str(raw).strip()
            if "__EXIT__" in text:
                self._exit_seen = True
            if "__DEAD__" in text:
                self._pid_dead = True
            elif "__ALIVE__" in text:
                self._pid_dead = False
            if any(m in text for m in ("__EXIT__", "__ALIVE__", "__DEAD__")):
                text = "\n".join(
                    line for line in text.splitlines()
                    if line.strip() not in ("__EXIT__", "__ALIVE__", "__DEAD__")).strip()
            if not text:
                return b""
            chunk = base64.b64decode(text, validate=False)
        except AgentSphereQuotaError as exc:
            _note_gateway_throttled(gateway_key)
            log.warning(
                f"[agentsphere] transport incremental read quota limited: "
                f"{_redact_text(exc, 120)}")
            return b""
        except (AgentSphereError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
            log.warning(
                f"[agentsphere] transport incremental read failed: "
                f"{type(exc).__name__}: {_redact_text(exc, 120)}")
            return b""
        if chunk:
            self._idle_after_death = 0
        self.read_offset += len(chunk)
        return chunk

    def _tail_stderr(self, n=_ACP_STDERR_TAIL_CHARS) -> str:
        try:
            data = self.sandbox.read_file_bytes(self.err_path)
            if isinstance(data, bytes):
                text = data.decode("utf-8", errors="replace")
            else:
                text = str(data)
            return text[-n:] if len(text) > n else text
        except (AgentSphereError, OSError, RuntimeError, TimeoutError, ValueError) as e:
            log.warning(f"[agentsphere] _tail_stderr failed: {e}")
            return ""

    def close(self):
        if self.handle:
            try:
                self.handle.close_stdin()
            except (AgentSphereError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
                log.debug(f"[agentsphere] transport close_stdin failed: {exc}")
            try:
                self.handle.kill()
            except (AgentSphereError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
                log.debug(f"[agentsphere] transport handle kill failed: {exc}")
            self.handle = None
        try:
            self.sandbox.run_command(
                f"rm -rf {self.workdir}", timeout=_ACP_SETUP_TIMEOUT_S, background=False, merge_credentials=False
            )
        except (AgentSphereError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
            log.debug(f"[agentsphere] transport workdir cleanup failed: {exc}")
        self._started = False
        self.read_offset = 0
        self.buf = b""
        self._pid_dead = False
        self._idle_after_death = 0
        self._handle_pid = None
        self._exit_seen = False
        self._exit_inferred = False
