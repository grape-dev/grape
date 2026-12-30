
import os

import json

import hashlib

import inspect

import time

import threading

import subprocess

import shutil

import re

from typing import Generator

from src.kernel.config import log
from src.domains.runtime.engine.child_process_ownership import (
    spawn_popen,
    release_popen,
)
from src.domains.runtime.engine.session_guard import format_session_error as _format_session_error
from src.domains.runtime.engine.resource_stack import (
    DEFAULT_OUTPUT_TAIL_LINES,
    PROCESS_STATUS_FAILURE,
    PROCESS_STATUS_RUNNING,
    PROCESS_STATUS_SUCCESS,
    PROCESS_STATUS_UNKNOWN,
    classify_process_status,
)

from .sandbox import env_policy

_bwrap_fail_notified = False

def _note_bwrap_fail_once(message: str) -> None:
    global _bwrap_fail_notified
    if _bwrap_fail_notified:
        log.debug(message)
        return
    _bwrap_fail_notified = True
    log.warning(message)

_PROCESS_BANNER_RE = re.compile(
    r"^\[process:\s*(?P<id>[^\]]+)\]\s*PID:\s*(?P<pid>\d+)\s*[—\-]\s*(?P<status>.*)$")
_OUTPUT_FILES_MARK = "── output files ──"

DEFAULT_PROCESS_WAIT_SECONDS = 120.0
_PROCESS_POLL_INTERVAL = 0.1
_WAIT_STATE_INIT_LOCK = threading.Lock()

_RETRY_UNSAFE_RE = re.compile(
    r"(?:^|[\s;&|()])git\s+(?:push|tag\s+-d|branch\s+-D|reset\s+--hard|clean\s+-[a-z]*f)",
    re.IGNORECASE,
)


def _process_wait_seconds(env: dict | None = None) -> float:
    _src = (env or {}).get("HWCLOUD_PROCESS_WAIT_SECONDS") or \
        os.environ.get("HWCLOUD_PROCESS_WAIT_SECONDS")
    if _src in (None, ""):
        return DEFAULT_PROCESS_WAIT_SECONDS
    try:
        return max(0.0, float(_src))
    except (TypeError, ValueError):
        return DEFAULT_PROCESS_WAIT_SECONDS


def _is_retry_unsafe_command(command: str) -> bool:
    return bool(_RETRY_UNSAFE_RE.search(command or ""))


_WAIT_KWARGS = ("wait", "wait_timeout", "poll_interval", "process_status")


def _reader_accepted_wait_kwargs(reader) -> set:
    try:
        params = inspect.signature(reader).parameters
    except (TypeError, ValueError):
        return set()
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return set(_WAIT_KWARGS)
    return {name for name in _WAIT_KWARGS if name in params}


def _call_process_reader(reader, snapshot: dict, lines: int,
                         wait: bool, wait_timeout: float) -> dict:
    kwargs = {
        "stdout_path": snapshot.get("stdout_path", ""),
        "stderr_path": snapshot.get("stderr_path", ""),
        "exit_code_path": snapshot.get("exit_code_path", ""),
        "lines": lines,
    }
    accepted = _reader_accepted_wait_kwargs(reader)
    if wait:
        if "wait" in accepted:
            kwargs["wait"] = True
        if "wait_timeout" in accepted:
            kwargs["wait_timeout"] = wait_timeout
        if "poll_interval" in accepted:
            kwargs["poll_interval"] = _PROCESS_POLL_INTERVAL
    if "process_status" in accepted:
        kwargs["process_status"] = snapshot.get("status", "")
    return reader(**kwargs)


def _output_tail_lines(env: dict | None = None) -> int:
    _src = (env or {}).get("HWCLOUD_OUTPUT_TAIL_LINES") or \
        os.environ.get("HWCLOUD_OUTPUT_TAIL_LINES")
    try:
        n = int(_src) if _src not in (None, "") else DEFAULT_OUTPUT_TAIL_LINES
    except Exception:
        n = DEFAULT_OUTPUT_TAIL_LINES
    return max(1, n)


def _env_truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _no_wrap_enabled(env: dict | None = None) -> bool:
    if env and "HWCLOUD_SESSION_NO_WRAP" in env:
        return _env_truthy(env.get("HWCLOUD_SESSION_NO_WRAP"))
    return _env_truthy(os.environ.get("HWCLOUD_SESSION_NO_WRAP"))


def _tool_command_of(update: dict) -> str:
    if not isinstance(update, dict):
        return ""
    raw = (update.get("rawInput") or update.get("input")
           or update.get("parameters") or {})
    if isinstance(raw, dict):
        return str(raw.get("command") or raw.get("cmd") or "")
    if isinstance(raw, str):
        return raw
    return ""


def _has_no_wrap_flag(command: str) -> bool:
    return bool(re.search(r"(^|\s)--no-wrap(\s|$)", command or ""))


def _parse_process_snapshot(output_text: str) -> dict:
    if not output_text or "[process:" not in output_text or \
            _OUTPUT_FILES_MARK not in output_text:
        return {}
    head, _, tail = output_text.partition(_OUTPUT_FILES_MARK)
    info: dict = {}
    for line in head.splitlines():
        line = line.strip()
        if not line:
            continue
        m = _PROCESS_BANNER_RE.match(line)
        if m:
            info["process_id"] = m.group("id").strip()
            info["pid"] = m.group("pid")
            info["status"] = m.group("status").strip()
            break
    if not info:
        return {}
    paths = [ln.strip() for ln in tail.splitlines() if ln.strip()]
    if not paths:
        return {}
    info["stdout_path"] = paths[0]
    info["stderr_path"] = paths[1] if len(paths) > 1 else ""
    info["exit_code_path"] = paths[2] if len(paths) > 2 else ""
    return info


def _process_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return True
    if pid <= 0:
        return True
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read().decode("utf-8", "replace")
    except OSError:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    try:
        state = stat[stat.rindex(")") + 2]
    except (ValueError, IndexError):
        return True
    return state not in ("Z", "X")


def _format_tail_section(snapshot: dict, result: dict, lines: int,
                         warning: str = "") -> str:
    chunks = []
    stdout_tail = (result.get("stdout_tail") or "").rstrip("\n")
    stderr_tail = (result.get("stderr_tail") or "").rstrip("\n")
    if stdout_tail:
        chunks.append(f"── stdout tail (last {lines} lines) ──\n{stdout_tail}")
    if stderr_tail:
        chunks.append(f"── stderr tail (last {lines} lines) ──\n{stderr_tail}")
    status = result.get("status")
    if status:
        chunks.append(f"[status: {status}]")
    summary = (result.get("summary") or "").strip()
    if summary:
        chunks.append(f"── summary ──\n{summary}")
    exit_code = result.get("exit_code")
    if exit_code is not None:
        chunks.append(f"[exit code: {exit_code}]")
    log_path = result.get("log_path") or snapshot.get("stdout_path") or ""
    if log_path:
        chunks.append(f"[log: {log_path}]")
    if warning:
        chunks.append(warning)
    if not chunks:
        return ""
    return "\n" + "\n".join(chunks) + "\n"


def _global_timeout_for(max_exec_seconds: float, env: dict | None = None) -> float:
    _src = ((env or {}).get("RUNTIME_TASK_TOTAL_BUDGET")
            or os.environ.get("RUNTIME_TASK_TOTAL_BUDGET")
            or (env or {}).get("RUNTIME_TASK_TIMEOUT")
            or os.environ.get("RUNTIME_TASK_TIMEOUT"))
    try:
        _v = float(_src) if _src not in (None, "") else 3600.0
    except Exception:
        _v = 3600.0
    return max(_v, float(max_exec_seconds))

_PROVIDER_NAME = "opengw"

def _build_task_settings(iso_home: str) -> str:
    settings_path = os.path.join(iso_home, "settings.json")

    base_url = os.environ.get("HWCLOUD_PROVIDER_BASE_URL", "")
    api_key = os.environ.get("HWCLOUD_PROVIDER_API_KEY", "")
    models_raw = os.environ.get("HWCLOUD_PROVIDER_MODELS", "")
    models = [m.strip() for m in models_raw.split(",") if m.strip()] if models_raw else []

    cfg: dict = {}
    global_cfg_path = os.path.join(os.path.expanduser("~"), ".hwcloud", "settings.json")
    if os.path.isfile(global_cfg_path):
        try:
            with open(global_cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}

    provider = dict(cfg.get("provider", {}))
    if base_url or api_key or models:
        p = dict(provider.get(_PROVIDER_NAME, {}))
        if base_url:
            p["base_url"] = base_url
        if api_key:
            p["api_key"] = api_key
        if models:
            p["models"] = models
        provider[_PROVIDER_NAME] = p
    if not provider:
        return ""

    cfg["provider"] = provider
    cfg["default_mode"] = "auto"

    os.makedirs(iso_home, exist_ok=True)
    with open(settings_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.chmod(settings_path, 0o600)
    try:
        os.chmod(iso_home, 0o700)
    except Exception:
        pass
    return settings_path

def _task_home_root() -> str:
    root = os.path.join(os.path.expanduser("~"), ".cache", "hwcloud-acp-homes")
    os.makedirs(root, exist_ok=True)
    return root

class HwcloudACPBackend:
    name = "hwcloud"
    binary = "hwcloud"
    prompt_via_stdin = False

    def get_env(self, account: str = "", user_id: str = "") -> dict:
        env = os.environ.copy()
        from src.kernel.config import SKILLS_DIR
        env["DEVOPS_SKILLS_DIR"] = SKILLS_DIR
        env["NO_COLOR"] = "1"
        env["TERM"] = "dumb"
        return env

    def stream_execute(
        self,
        prompt: str,
        cwd: str,
        session_id: str = "",
        env: dict | None = None,
        max_exec_seconds: int = 600,
        agent_label: str = "",
    ) -> Generator:
        label = f"{agent_label} " if agent_label else ""
        agent_cmd = shutil.which(self.binary) or shutil.which(self.binary + ".cmd")
        if not agent_cmd:
            log.error(f"{label}hwcloud ACP CLI not found in PATH")
            yield ("done", {
                "exit_code": -1, "text": "", "oc_session_id": session_id,
                "errors": ["hwcloud not found"], "stderr": ""
            })
            return

        _cwd_hash = hashlib.md5((cwd or ".").encode()).hexdigest()[:12]
        iso_home = os.path.join(_task_home_root(), _cwd_hash)
        _provider_env_keys = ("HWCLOUD_PROVIDER_BASE_URL", "HWCLOUD_PROVIDER_API_KEY",
                              "HWCLOUD_PROVIDER_MODELS")
        _saved_env = {}
        try:
            for k in _provider_env_keys:
                if env and env.get(k):
                    _saved_env[k] = os.environ.get(k)
                    os.environ[k] = env[k]
            settings_path = _build_task_settings(iso_home)
        finally:
            for k, v in _saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        proc_env = dict(env) if env else os.environ.copy()
        if settings_path:
            proc_env["OPENAGENT_CLI_CONFIG"] = settings_path

        log.info(f"{label}hwcloud ACP starting: settings={settings_path or '(device default)'} cwd={cwd}")

        _popen_kwargs = {}
        if hasattr(os, "getpgid"):
            _popen_kwargs["start_new_session"] = True

        _acp_cmd = [agent_cmd, "serve", "--acp"]
        try:
            from src.domains.runtime.agents.sandbox import sandbox_enabled
            _sbx_on = sandbox_enabled("hwcloud")
        except Exception as _sbx_e:
            log.warning(f"{label}hwcloud ACP sandbox criterion import failed, "
                        f"fail-closed to sandbox-on: {_sbx_e}")
            _sbx_on = True
        if _sbx_on:
            try:
                from src.domains.runtime.agents.sandbox import build_bwrap_cmd
                _wrap = build_bwrap_cmd(cwd, backend_name="hwcloud")
                if _wrap:
                    _acp_cmd = _wrap + _acp_cmd
                    log.info(f"{label}hwcloud ACP sandboxed via bwrap (cwd={cwd})")
            except Exception as _bw_e:
                _note_bwrap_fail_once(
                    f"{label}hwcloud ACP bwrap wrap failed, running unsandboxed: {_bw_e}")

        proc_env = env_policy.build_agent_env(proc_env)

        proc = spawn_popen(
            _acp_cmd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=cwd, env=proc_env, bufsize=0, **_popen_kwargs
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        try:
            from src.domains.runtime.engine.executor import _track_proc, _untrack_proc, _safe_terminate
        except ImportError:
            _track_proc = _untrack_proc = lambda p: None
            _safe_terminate = lambda p, l: None

        from src.domains.runtime.engine.resource_stack import TaskResourceStack
        _res = TaskResourceStack(task_id="", cwd=cwd)
        _res.track_proc(proc)

        collected_text = []
        new_session_id = session_id
        error_events = []

        _CHAT_STABLE_SECONDS = 3
        _CHAT_IDLE_SECONDS = 5
        _chat_first_text_time = 0.0
        _chat_last_text_time = 0.0
        _is_chat_task = False
        if env:
            _evt = env.get("DEVOPS_EVENT_TYPE", "") or ""
            _ag = env.get("AGENT_NAME", "") or ""
            _is_chat_task = (_evt == "chat") or ("chat" in _ag.lower())

        client = _HwcloudACPSimpleClient(
            stdin=proc.stdin,
            stdout=proc.stdout,
            label=label,
            on_message=lambda msg_type, content: None,
            workspace_root=cwd,
            task_id=(env or {}).get("GRAPE_TASK_ID") or session_id,
        )
        client.output_tail_lines = _output_tail_lines(env)
        client.no_wrap_all = _no_wrap_enabled(env)
        client.process_wait_seconds = _process_wait_seconds(env)
        client.process_output_reader = _res.read_process_output
        client.track_process_output = _res.track_process_output
        client.process_results = []

        event_queue: list[tuple[str, object]] = []
        queue_lock = threading.Lock()
        reader_done = threading.Event()
        prompt_done = threading.Event()
        prompt_result: dict = {}
        prompt_error: str = ""

        _text_buf = []
        _think_buf = []
        _BUF_MAX = 200

        def _flush_text():
            if _text_buf:
                line = "".join(_text_buf)
                _text_buf.clear()
                if line.strip():
                    collected_text.append(line)
                    _enqueue("text", line)

        def _flush_thinking():
            if _think_buf:
                line = "".join(_think_buf)
                _think_buf.clear()
                if line.strip():
                    _enqueue("reasoning", line)

        def _on_message(msg_type: str, content):
            if msg_type == "text":
                _text_buf.append(content)
                if "\n" in content or sum(len(s) for s in _text_buf) >= _BUF_MAX:
                    _flush_text()
                    if _is_chat_task and collected_text and not prompt_done.is_set():
                        nonlocal _chat_first_text_time, _chat_last_text_time
                        if _chat_first_text_time == 0:
                            _chat_first_text_time = time.time()
                        _chat_last_text_time = time.time()
                        _chat_stable = (time.time() - _chat_first_text_time) >= _CHAT_STABLE_SECONDS
                        _chat_idle = (time.time() - _chat_last_text_time) >= _CHAT_IDLE_SECONDS
                        if _chat_stable and _chat_idle:
                            log.info(f"{label}hwcloud ACP chat task text stable for {_CHAT_IDLE_SECONDS}s, assuming done")
                            prompt_result["stopReason"] = "end_turn"
                            prompt_done.set()
            elif msg_type == "thinking":
                _think_buf.append(content)
                if "\n" in content or sum(len(s) for s in _think_buf) >= _BUF_MAX:
                    _flush_thinking()
            elif msg_type == "tool_use":
                _flush_text()
                _flush_thinking()
                _enqueue("tool_use", content)
            elif msg_type == "tool_finish":
                _flush_text()
                _flush_thinking()
                _enqueue("tool_finish", content)
            elif msg_type == "tool_result":
                _enqueue("tool_result", content)

        def _enqueue(et, data):
            with queue_lock:
                event_queue.append((et, data))

        client.on_message = _on_message
        client.on_prompt_done = lambda result: (
            prompt_result.update(result),
            prompt_done.set(),
        )
        client.on_prompt_error = lambda err: (
            error_events.append(err),
            prompt_done.set(),
        )

        import select as _select
        _fd = proc.stdout.fileno()
        import sys as _sys
        if _sys.platform != "win32":
            import fcntl as _fcntl
            _fl = _fcntl.fcntl(_fd, _fcntl.F_GETFL)
            _fcntl.fcntl(_fd, _fcntl.F_SETFL, _fl | os.O_NONBLOCK)

        _read_buf = b""

        def _reader():
            nonlocal _read_buf
            try:
                if _sys.platform == "win32":
                    while True:
                        line = proc.stdout.readline()
                        if not line:
                            break
                        line_str = line.decode("utf-8", errors="replace").strip()
                        if not line_str:
                            continue
                        try:
                            client.handle_line(line_str)
                        except Exception as e:
                            log.warning(f"{label}hwcloud ACP handle_line error: {e}")
                else:
                    while True:
                        readable, _, _ = _select.select([_fd], [], [], 0.5)
                        if not readable:
                            if proc.poll() is not None:
                                break
                            continue
                        try:
                            chunk = proc.stdout.read(4096)
                        except (BlockingIOError, OSError):
                            continue
                        if not chunk:
                            break
                        _read_buf += chunk
                        while b"\n" in _read_buf:
                            line, _read_buf = _read_buf.split(b"\n", 1)
                            line_str = line.decode("utf-8", errors="replace").strip()
                            if not line_str:
                                continue
                            try:
                                client.handle_line(line_str)
                            except Exception as e:
                                log.warning(f"{label}hwcloud ACP handle_line error: {e}")
            except Exception as e:
                log.warning(f"{label}hwcloud ACP reader exception: {e}")
            finally:
                reader_done.set()
                log.info(f"{label}hwcloud ACP reader EOF")

        reader_thread = threading.Thread(target=_reader, daemon=True)
        reader_thread.start()
        _track_proc(proc)

        _stderr_chunks = []

        def _stderr_reader():
            try:
                _stderr = proc.stderr
                while True:
                    chunk = _stderr.read(4096)
                    if not chunk:
                        break
                    _stderr_chunks.append(chunk.decode("utf-8", errors="replace"))
            except Exception:
                pass

        threading.Thread(target=_stderr_reader, daemon=True).start()

        try:
            init_result, init_err = client.request("initialize", {
                "protocolVersion": 1,
                "clientInfo": {"name": "grape-agent", "version": "0.1.0"},
                "clientCapabilities": {
                    "fs": {"readTextFile": True, "writeTextFile": True},
                },
            }, timeout=100)
            if init_err:
                error_events.append(f"initialize failed: {init_err}")
                yield ("done", _done_result(-1, "", session_id, error_events, ""))
                return

            log.info(f"{label}hwcloud ACP initialized")

            yield ("step_start", "Step 1 started (session: ACP)")
            cwd_arg = cwd if cwd else "."
            result, err = client.request("session/new", {
                "cwd": cwd_arg,
                "mcpServers": [],
            }, timeout=100)
            if err:
                error_events.append(_format_session_error("session/new", err))
                yield ("done", _done_result(-1, "", session_id, error_events, ""))
                return
            new_session_id = _extract_session_id(result) or ""
            log.info(f"{label}hwcloud ACP session: {new_session_id[:24]}...")
            with client._lock:
                for _pid in list(client._pending.keys()):
                    client._pending.pop(_pid, None)

            with client._lock:
                _prompt_id = client._next_id
                client._next_id += 1
            _prompt_evt = threading.Event()
            with client._lock:
                client._pending[_prompt_id] = _prompt_evt

            def _send_prompt(_pid=_prompt_id, _sp=prompt):
                msg = {"jsonrpc": "2.0", "id": _pid, "method": "session/prompt",
                       "params": {"sessionId": new_session_id,
                                  "prompt": [{"type": "text", "text": _sp}]}}
                client._prompt_req_id = _pid
                try:
                    client.write_line((json.dumps(msg) + "\n").encode("utf-8"))
                except Exception as e:
                    error_events.append(f"send prompt: {e}")
                    prompt_done.set()

            prompt_thread = threading.Thread(target=_send_prompt, daemon=True)
            prompt_thread.start()

            _last_activity = time.time()
            _global_start = time.time()
            _silent_src = (env or {}).get("RUNTIME_TOOL_SILENT_TIMEOUT") or \
                os.environ.get("RUNTIME_TOOL_SILENT_TIMEOUT", "900")
            try:
                _SILENT_TIMEOUT = float(_silent_src)
            except Exception:
                _SILENT_TIMEOUT = 900.0
            _TEXT_SILENT_TIMEOUT = 60
            _GLOBAL_TIMEOUT = _global_timeout_for(max_exec_seconds, env)
            _last_event_type = ""
            _timeout_secs = None

            while True:
                with queue_lock:
                    if event_queue:
                        events = event_queue[:]
                        event_queue.clear()
                    else:
                        events = []

                if events:
                    _last_activity = time.time()
                    for et, data in events:
                        _last_event_type = et
                        yield (et, data)

                if getattr(client, "process_wait_active", False):
                    _last_activity = time.time()

                if prompt_done.is_set():
                    break

                if reader_done.is_set() and not prompt_done.is_set():
                    if collected_text:
                        log.info(f"{label}hwcloud ACP reader EOF with {len(collected_text)} text chunks, assuming done")
                        prompt_result["stopReason"] = "end_turn"
                        break
                    error_events.append("hwcloud process exited before prompt completed")
                    break

                elapsed_silent = time.time() - _last_activity
                if _last_event_type == "text" and elapsed_silent > _TEXT_SILENT_TIMEOUT:
                    log.info(f"{label}hwcloud ACP silent {elapsed_silent:.0f}s after text, assuming done (response lost)")
                    prompt_result["stopReason"] = "end_turn"
                    break
                if elapsed_silent > _SILENT_TIMEOUT:
                    log.warning(f"{label}hwcloud ACP silent {elapsed_silent:.0f}s, timeout")
                    prompt_result["stopReason"] = "timeout"
                    _timeout_secs = _SILENT_TIMEOUT
                    break

                if time.time() - _global_start > _GLOBAL_TIMEOUT:
                    _gt_src = (env or {}).get("RUNTIME_TASK_TIMEOUT") or os.environ.get("RUNTIME_TASK_TIMEOUT")
                    _gt_src_txt = f"env RUNTIME_TASK_TIMEOUT={_gt_src}" if _gt_src else "default 3600s"
                    log.warning(f"{label}hwcloud ACP global timeout ({_GLOBAL_TIMEOUT:.0f}s, {_gt_src_txt}) exceeded")
                    prompt_result["stopReason"] = "timeout"
                    _timeout_secs = _GLOBAL_TIMEOUT
                    break

                time.sleep(0.05)

            _flush_text()
            _flush_thinking()

            stop_reason = prompt_result.get("stopReason", "")
            log.info(f"{label}hwcloud ACP done: stopReason={stop_reason}")

            if stop_reason == "timeout" and not error_events:
                from src.domains.runtime.agents.failure_attribution import timeout_error_text
                error_events.append(timeout_error_text(
                    _timeout_secs if _timeout_secs is not None else _GLOBAL_TIMEOUT,
                    "hwcloud ACP stopReason=timeout"))

            if stop_reason == "error" and not error_events:
                _pr = prompt_result.get("result") or {}
                if isinstance(_pr, dict) and isinstance(_pr.get("error"), dict):
                    _em = _pr["error"].get("message", str(_pr["error"]))[:300]
                    error_events.append(f"prompt error: {_em}")

            yield ("step_finish", f"Step 1 done (stopReason={stop_reason})")

            with queue_lock:
                if event_queue:
                    for et, data in event_queue[:]:
                        yield (et, data)
                    event_queue.clear()

            try:
                proc.stdin.close()
            except Exception:
                pass

            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _safe_terminate(proc, f"{label}hwcloud ACP")

            reader_thread.join(timeout=3)

            with queue_lock:
                if event_queue:
                    for et, data in event_queue[:]:
                        yield (et, data)
                    event_queue.clear()

            stderr_output = ""
            try:
                stderr_output = "".join(_stderr_chunks)[:500]
            except Exception:
                pass

            if stop_reason == "end_turn" and not error_events:
                exit_code = 0
            elif stop_reason == "timeout":
                exit_code = -1
            elif stop_reason == "error":
                exit_code = -1
            elif error_events:
                exit_code = proc.returncode if proc.returncode is not None else -1
            else:
                exit_code = 0

            full_text = "\n".join(collected_text)

            _done = {
                "exit_code": exit_code,
                "text": full_text,
                "oc_session_id": new_session_id,
                "errors": error_events,
                "stderr": stderr_output[:500],
                "backend": "hwcloud",
            }
            _proc = getattr(client, "process_results", None)
            if _proc:
                _done["process_results"] = list(_proc)
            yield ("done", _done)

        except Exception as e:
            log.error(f"{label}hwcloud ACP exception: {e}", exc_info=True)
            error_events.append(str(e))
            _exc_done = {
                "exit_code": -1, "text": "\n".join(collected_text),
                "oc_session_id": new_session_id,
                "errors": error_events, "stderr": "",
            }
            _proc = getattr(client, "process_results", None)
            if _proc:
                _exc_done["process_results"] = list(_proc)
            yield ("done", _exc_done)
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            if proc.poll() is None:
                _safe_terminate(proc, f"{label}hwcloud ACP")
            release_popen(proc)
            _res.dispose(kill_procs=False)

from src.domains.runtime.agents.acp_client import (
    _ACPSimpleClient as _ACPSimpleClientBase,
    _UPDATE_TYPE_MAP,
    _normalize_update_type,
    _tool_name_from_title,
)

_IGNORED_UPDATE_TYPES = {
    "available_commands_update",
    "available_skills_update",
    "mcp_servers_update",
    "session_info_update",
    "usage_update",
}


class _HwcloudACPSimpleClient(_ACPSimpleClientBase):

    def _ensure_wait_state(self):
        if getattr(self, "_process_wait_lock", None) is None:
            with _WAIT_STATE_INIT_LOCK:
                if getattr(self, "_process_wait_lock", None) is None:
                    self._process_wait_lock = threading.Lock()
                    self._process_wait_count = 0

    def process_wait_begin(self):
        self._ensure_wait_state()
        with self._process_wait_lock:
            self._process_wait_count += 1

    def process_wait_end(self):
        self._ensure_wait_state()
        with self._process_wait_lock:
            if self._process_wait_count > 0:
                self._process_wait_count -= 1

    @property
    def process_wait_active(self) -> bool:
        lock = getattr(self, "_process_wait_lock", None)
        if lock is None:
            return False
        with lock:
            return getattr(self, "_process_wait_count", 0) > 0

    def _ignore_update(self, update_type_norm: str) -> bool:
        return update_type_norm in _IGNORED_UPDATE_TYPES

    def _fs_read_text_file(self, raw: dict, req_id):
        self._serve_fs_read_text_file(raw.get("params") or {}, req_id)

    def _fs_write_text_file(self, raw: dict, req_id):
        self._serve_fs_write_text_file(raw.get("params") or {}, req_id)

    def _decorate_tool_output(self, output_text: str, update: dict) -> tuple[str, dict]:
        if getattr(self, "no_wrap_all", False):
            return output_text, {}
        _command = _tool_command_of(update) or getattr(self, "_tool_command_cache", {}).get(
            str(update.get("toolCallId", "")), "")
        if _has_no_wrap_flag(_command):
            return output_text, {}
        snapshot = _parse_process_snapshot(output_text)
        if not snapshot:
            return output_text, {}

        lines = int(getattr(self, "output_tail_lines", DEFAULT_OUTPUT_TAIL_LINES))
        wait_seconds = float(getattr(self, "process_wait_seconds", 0.0) or 0.0)
        should_wait = bool(snapshot.get("exit_code_path")) and wait_seconds > 0
        reader = getattr(self, "process_output_reader", None)
        if callable(reader):
            if should_wait:
                self.process_wait_begin()
            try:
                result = _call_process_reader(
                    reader, snapshot, lines,
                    wait=should_wait,
                    wait_timeout=wait_seconds,
                )
            finally:
                if should_wait:
                    self.process_wait_end()
        else:
            result = {"exit_code": None, "stdout_tail": "", "stderr_tail": "",
                      "log_path": snapshot.get("stdout_path", ""), "completed": False}
        tracker = getattr(self, "track_process_output", None)
        if callable(tracker):
            try:
                tracker(snapshot.get("stdout_path", ""),
                        snapshot.get("stderr_path", ""),
                        snapshot.get("exit_code_path", ""))
            except Exception as _track_e:
                log.warning(f"{self.label}track_process_output failed: {_track_e}")

        completed = result.get("completed")
        if completed is None:
            completed = result.get("exit_code") is not None
        completed = bool(completed)
        status = result.get("status") or classify_process_status(
            result.get("exit_code"), completed,
            int(result.get("output_bytes") or 0), snapshot.get("status", ""))
        if should_wait and not completed and status == PROCESS_STATUS_RUNNING \
                and not _process_alive(snapshot.get("pid")):
            status = PROCESS_STATUS_UNKNOWN
        resolved = status in (PROCESS_STATUS_SUCCESS, PROCESS_STATUS_FAILURE)
        has_output = bool(
            (result.get("stdout_tail") or "").strip()
            or (result.get("stderr_tail") or "").strip()
            or int(result.get("output_bytes") or 0) > 0)
        retry_unsafe = _is_retry_unsafe_command(_command)
        warning = ""
        if not resolved:
            if status == PROCESS_STATUS_RUNNING:
                warning = (
                    f"进程仍在运行（等待上限 {wait_seconds:g}s 内未拿到 exit.code），"
                    "请稍后用 process_id 回读结果"
                    + ("；该命令重试有副作用（如 git push 可能已成功），"
                       "请先核对远端 ref / PR 状态（git ls-remote、git-repo pulls get）"
                       "再决定，勿盲目重试。"
                       if retry_unsafe else "，勿重复执行。")
                )
            elif completed and not has_output:
                warning = (
                    "[result unknown] 进程已结束但输出为空"
                    f"（exit code {result.get('exit_code')}），无法据此判读结果。"
                    + ("该命令重试有副作用，请先核对远端 ref/PR 状态，勿盲目重试。"
                       if retry_unsafe else "请查看日志确认后再决定是否重试。")
                )
            elif retry_unsafe:
                warning = (
                    "[result unknown] 该命令重试有副作用（如 git push 可能已成功），"
                    "请先核对远端 ref / PR 状态（git ls-remote、git-repo pulls get）"
                    "再决定是否重试，勿盲目重试。"
                )
            else:
                warning = (
                    "[result unknown] 未拿到终态（exit.code 未落盘），"
                    f"请查看日志确认后再决定是否重试（等待上限 {wait_seconds:g}s）。"
                )
        structured = {
            "exit_code": result.get("exit_code"),
            "stdout_tail": result.get("stdout_tail", ""),
            "stderr_tail": result.get("stderr_tail", ""),
            "log_path": result.get("log_path", "") or snapshot.get("stdout_path", ""),
            "completed": completed,
            "status": status,
        }
        summary = (result.get("summary") or "").strip()
        if summary:
            structured["summary"] = summary
        if status == PROCESS_STATUS_RUNNING or status == PROCESS_STATUS_UNKNOWN:
            process_id = snapshot.get("process_id", "")
            if process_id:
                structured["process_id"] = process_id
        if not resolved:
            structured["retry_unsafe"] = retry_unsafe
        _idx = getattr(self, "_process_result_index", None)
        if _idx is None:
            _idx = {}
            self._process_result_index = _idx
        _tool_call_id = str(update.get("toolCallId") or "")
        try:
            if _tool_call_id and _tool_call_id in _idx:
                self.process_results[_idx[_tool_call_id]] = structured
            else:
                if _tool_call_id:
                    _idx[_tool_call_id] = len(self.process_results)
                self.process_results.append(structured)
        except Exception as _append_e:
            log.warning(f"{self.label}append process_result failed: {_append_e}")
        return output_text + _format_tail_section(snapshot, structured, lines,
                                                   warning=warning), structured

    def _process_extra_update(self, update_type_norm: str, update: dict):
        if update_type_norm == "plan_update":
            entries = update.get("entries", [])
            if isinstance(entries, list):
                titles = []
                for e in entries:
                    if isinstance(e, dict):
                        titles.append(e.get("title", e.get("content", "")) or "")
                line = "[plan] " + " | ".join(t for t in titles if t)
                if line.strip() != "[plan]":
                    self.on_message("text", line)



def _extract_session_id(result) -> str:
    if not result or not isinstance(result, dict):
        return ""
    sid = result.get("sessionId") or result.get("session_id")
    if sid:
        return sid
    return ""

def _done_result(exit_code, text, session_id, errors, stderr) -> dict:
    return {
        "exit_code": exit_code, "text": text,
        "oc_session_id": session_id, "errors": errors, "stderr": stderr,
    }
