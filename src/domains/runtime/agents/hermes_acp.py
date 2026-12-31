
import hashlib
import os

import stat as _stat

import json

import re

import time

import threading

import subprocess

import shutil

import shlex
import select as _select_mod
from typing import Generator, Protocol, Callable
from src.domains.runtime.engine.child_process_ownership import (
    spawn_popen,
    release_popen,
)
from src.kernel.config import log
from src.domains.runtime.engine.session_guard import format_session_error as _format_session_error
from src.domains.runtime.engine.transient_retry import (
    GATEWAY_DATA_TEXT_KEYS, GATEWAY_DISCONNECTED,
    data_without_private_keys as _data_without_private_keys,
    is_gateway_disconnect as _is_gateway_disconnect,
)
from src.domains.runtime.vcs.redact import redact_text as _redact_text

from .sandbox import env_policy

_bwrap_fail_notified = False

def _note_bwrap_fail_once(message: str) -> None:
    global _bwrap_fail_notified
    if _bwrap_fail_notified:
        log.debug(message)
        return
    _bwrap_fail_notified = True
    log.warning(message)

def _global_timeout_for(max_exec_seconds: float, env: dict | None = None) -> float:
    _src = (env or {}).get("RUNTIME_TASK_TIMEOUT") or os.environ.get("RUNTIME_TASK_TIMEOUT")
    try:
        _v = float(_src) if _src not in (None, "") else 3600.0
    except Exception:
        _v = 3600.0
    return max(_v, float(max_exec_seconds))

PREMATURE_END_MARKER = "[PREMATURE_END_TURN]"

def _text_incomplete_timeout_for() -> float:
    try:
        _v = float(os.environ.get("RUNTIME_TEXT_SILENT_TIMEOUT", "300"))
    except Exception:
        _v = 300.0
    return max(_v, 0.0)

def _silent_timeout_for(env: dict | None = None) -> float:
    _silent_src = (env or {}).get("HERMES_SILENT_TIMEOUT") or \
        os.environ.get("HERMES_SILENT_TIMEOUT", "300")
    try:
        return max(float(_silent_src), 0.0)
    except Exception:
        return 300.0

def _init_timeout_for(env: dict | None = None) -> float:
    _src = (env or {}).get("HERMES_INIT_TIMEOUT") or \
        os.environ.get("HERMES_INIT_TIMEOUT", "100")
    try:
        return max(float(_src), 1.0)
    except Exception:
        return 100.0

def _init_retries_for(env: dict | None = None) -> int:
    _src = (env or {}).get("HERMES_INIT_RETRIES") or \
        os.environ.get("HERMES_INIT_RETRIES", "1")
    try:
        return max(int(float(_src)), 0)
    except Exception:
        return 1

class HermesACPBackend:
    name = "hermes"
    binary = "hermes"
    prompt_via_stdin = False


    @property
    def protocol(self) -> str:
        return "acp"

    def pty_wrapper_name(self) -> str | None:
        return "acp_wrapper.py"

    def pty_needs_stdin_payload(self) -> bool:
        return True

    def pty_use_ndjson_common(self) -> bool:
        return False

    def pty_prepare_env(self, env: dict, session_id: str) -> None:
        pass

    def build_remote_invocation(self, prompt: str, session_id: str = "") -> tuple[list[str] | str, str | None]:
        import json as _json
        _init_msg = _json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        _prompt_msg = _json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/prompt", "params": {"prompt": prompt}})
        stdin_payload = _init_msg + "\n" + _prompt_msg + "\n"
        return (["hermes", "acp"], stdin_payload)

    def get_env(self, account: str = "", user_id: int = 0) -> dict:
        env = os.environ.copy()
        from src.kernel.config import SKILLS_DIR
        env["DEVOPS_SKILLS_DIR"] = SKILLS_DIR
        env["NO_COLOR"] = "1"
        env["TERM"] = "dumb"
        env["HERMES_YOLO_MODE"] = "1"
        env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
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
            log.error(f"{label}hermes ACP CLI not found in PATH")
            yield ("done", {
                "exit_code": -1, "text": "", "oc_session_id": session_id,
                "errors": ["hermes not found"], "stderr": ""
            })
            return

        import hashlib
        from src.kernel.hermes_home import hermes_home as _hermes_home
        src_home = _hermes_home()
        _use_overlay = _overlay_supported()
        _shared_home_mode = False
        if _use_overlay:
            _cwd_hash = hashlib.md5((cwd or ".").encode()).hexdigest()[:12]
            _hermes_homes_root = os.path.join(os.path.expanduser("~"), ".cache", "hermes-acp-homes")
            os.makedirs(_hermes_homes_root, exist_ok=True)
            iso_home = os.path.join(_hermes_homes_root, _cwd_hash)
            os.makedirs(iso_home, exist_ok=True)

            _build_notes = _build_overlay_home(iso_home, src_home)
            ensure_overlay_writable_dirs(iso_home)
            _unusable = _overlay_unusable_reasons(iso_home, src_home)
            if _unusable:
                _fallback_total = _record_overlay_fallback()
                _mark_shared_home_fallback(cwd)
                log.warning(
                    f"{label}ACP_OVERLAY_FALLBACK total={_fallback_total} "
                    f"tier={_overlay_fallback_tier(_build_notes)} "
                    f"reasons={';'.join(_unusable[:6])} "
                    f"build_notes={';'.join(_build_notes[:6])} — "
                    f"hermes ACP: overlay home unusable — falling back to "
                    f"shared HERMES_HOME={src_home} (hermes tasks serialized)")
                _remove_overlay_tree(iso_home)
                iso_home = src_home
                _use_overlay = False
                _shared_home_mode = True
            elif _build_notes:
                log.info(f"{label}ACP_OVERLAY_DEGRADED notes={';'.join(_build_notes[:6])}")
        else:
            iso_home = src_home
            _shared_home_mode = True

        _locked = False
        if _shared_home_mode:
            _SHARED_HOME_LOCK.acquire()
            _locked = True

        if env:
            try:
                _refreshed = _refresh_gateway_env_for_task(iso_home, env, label=label)
                if _refreshed and session_id:
                    log.info(f"{label}hermes ACP session resume gateway env refreshed: "
                             f"session={session_id[:12]}...")
            except Exception as _gw_refresh_err:
                log.warning(f"{label}hermes ACP gateway env refresh failed: {_gw_refresh_err}")

        _skip_resume = False
        _state_db_health = None
        if session_id:
            _state_db_health, _skip_resume = _check_state_db_before_resume(
                iso_home, session_id, label=label, shared_home_mode=_shared_home_mode)
            if _skip_resume:
                session_id = ""

        proc_env = dict(env) if env else os.environ.copy()
        proc_env["HERMES_HOME"] = iso_home
        proc_env["HERMES_YOLO_MODE"] = "1"

        log.info(f"{label}hermes ACP starting: HERMES_HOME={iso_home} cwd={cwd}")

        _popen_kwargs = {}
        if hasattr(os, "getpgid"):
            _popen_kwargs["start_new_session"] = True

        _acp_cmd = [agent_cmd, "acp"]
        try:
            from src.domains.runtime.agents.sandbox import sandbox_enabled
            _sbx_on = sandbox_enabled("hermes")
        except Exception as _sbx_e:
            log.warning(f"{label}hermes ACP sandbox criterion import failed, "
                        f"fail-closed to sandbox-on: {_sbx_e}")
            _sbx_on = True
        if _sbx_on:
            try:
                from src.domains.runtime.agents.sandbox import build_bwrap_cmd
                _wrap = build_bwrap_cmd(cwd, backend_name="hermes")
                if _wrap:
                    _acp_cmd = _wrap + _acp_cmd
                    log.info(f"{label}hermes ACP sandboxed via bwrap (cwd={cwd})")
            except Exception as _bw_e:
                _note_bwrap_fail_once(
                    f"{label}hermes ACP bwrap wrap failed, running unsandboxed: {_bw_e}")

        proc_env = env_policy.build_agent_env(proc_env)

        proc = spawn_popen(
            _acp_cmd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=cwd, env=proc_env, bufsize=0, **_popen_kwargs
        )

        try:
            from src.domains.runtime.engine.executor import _track_proc, _untrack_proc, _safe_terminate
        except ImportError:
            _track_proc = _untrack_proc = lambda p: None
            _safe_terminate = lambda p, l: None

        try:
            from src.domains.runtime.agents.executor import _StderrTailBuffer, _stderr_tail_bytes_for
        except ImportError:
            _StderrTailBuffer = None
            _stderr_tail_bytes_for = None
        if _StderrTailBuffer is not None:
            _stderr_tail = _StderrTailBuffer(_stderr_tail_bytes_for(env))
        else:
            _stderr_tail = None

        from src.domains.runtime.engine.resource_stack import TaskResourceStack
        _res = TaskResourceStack(task_id="", cwd=cwd)
        if _use_overlay:
            _res.track_overlay(iso_home)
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

        client = _HermesACPSimpleClient(
            stdin=proc.stdin,
            stdout=proc.stdout,
            label=label,
            on_message=lambda msg_type, content: None,
            task_id=(env or {}).get("GRAPE_TASK_ID") or session_id,
        )

        event_queue: list[tuple[str, object]] = []
        queue_lock = threading.Lock()
        reader_done = threading.Event()
        prompt_done = threading.Event()
        prompt_result: dict = {}
        prompt_error: str = ""

        _text_buf = []
        _think_buf = []
        _BUF_MAX = 200
        probe = {"active": False}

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
            if probe["active"]:
                return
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
                            log.info(f"{label}hermes ACP chat task text stable for {_CHAT_IDLE_SECONDS}s, assuming done")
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
                while True:
                    if _sys.platform == "win32":
                        try:
                            chunk = proc.stdout.read(4096)
                        except OSError:
                            continue
                    else:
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
                        if proc.poll() is not None:
                            break
                        continue
                    _read_buf += chunk
                    while b"\n" in _read_buf:
                        line, _read_buf = _read_buf.split(b"\n", 1)
                        line_str = line.decode("utf-8", errors="replace").strip()
                        if not line_str:
                            continue
                        try:
                            client.handle_line(line_str)
                        except Exception as e:
                            log.warning(f"{label}hermes ACP handle_line error: {e}")
            except Exception as e:
                log.warning(f"{label}hermes ACP reader exception: {e}")
            finally:
                reader_done.set()
                log.info(f"{label}hermes ACP reader EOF")

        reader_thread = threading.Thread(target=_reader, daemon=True)
        reader_thread.start()

        def _stderr_reader():
            try:
                while True:
                    line = proc.stderr.readline()
                    if not line:
                        break
                    if _stderr_tail is not None:
                        _stderr_tail.append(line.decode("utf-8", errors="replace"))
            except Exception:
                pass
        stderr_thread = threading.Thread(target=_stderr_reader, daemon=True)
        stderr_thread.start()

        def _stderr_text() -> str:
            return _stderr_tail.text() if _stderr_tail is not None else ""

        try:
            _INIT_TIMEOUT = _init_timeout_for(env)
            _INIT_RETRIES = _init_retries_for(env)
            init_result, init_err = None, None
            for _init_attempt in range(_INIT_RETRIES + 1):
                init_result, init_err = client.request("initialize", {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "grape-agent", "version": "0.1.0"},
                    "clientCapabilities": {},
                }, timeout=_INIT_TIMEOUT)
                if not init_err:
                    break
                _proc_rc = proc.poll()
                if _proc_rc is not None:
                    init_err = (f"initialize failed: {init_err} "
                                f"(hermes exited rc={_proc_rc})")
                    break
                if _init_attempt < _INIT_RETRIES:
                    log.warning(f"{label}hermes ACP initialize attempt "
                                f"{_init_attempt + 1}/{_INIT_RETRIES + 1} failed: "
                                f"{init_err}, retrying (timeout={_INIT_TIMEOUT:.0f}s)")
            if init_err:
                error_events.append(init_err)
                try:
                    stderr_thread.join(timeout=2)
                except Exception:
                    pass
                yield ("done", _done_result(-1, "", session_id, error_events, _stderr_text()))
                return

            log.info(f"{label}hermes ACP initialized")

            yield ("step_start", "Step 1 started (session: ACP)")
            cwd_arg = cwd if cwd else "."
            if session_id:
                result, err = client.request("session/resume", {
                    "cwd": cwd_arg, "sessionId": session_id, "mcpServers": [],
                }, timeout=100)
                if err:
                    log.warning(f"{label}hermes ACP resume {session_id[:12]}... failed: {err}, creating new")
                    result, err = client.request("session/new", {
                        "cwd": cwd_arg, "mcpServers": [],
                    }, timeout=100)
                    if err:
                        error_events.append(_format_session_error("session/new", err))
                        yield ("done", _done_result(-1, "", session_id, error_events, _stderr_text()))
                        return
                    new_session_id = _extract_session_id(result) or ""
                else:
                    new_session_id = _extract_session_id(result)
                    if not new_session_id:
                        log.warning(
                            f"{label}hermes ACP resume {session_id[:12]}... returned no session id "
                            f"(session missing/expired), creating new")
                        result, err = client.request("session/new", {
                            "cwd": cwd_arg, "mcpServers": [],
                        }, timeout=100)
                        if err:
                            error_events.append(_format_session_error("session/new", err))
                            yield ("done", _done_result(-1, "", session_id, error_events, _stderr_text()))
                            return
                        new_session_id = _extract_session_id(result) or ""
            else:
                result, err = client.request("session/new", {
                    "cwd": cwd_arg, "mcpServers": [],
                }, timeout=100)
                if err:
                    error_events.append(_format_session_error("session/new", err))
                    yield ("done", _done_result(-1, "", session_id, error_events, _stderr_text()))
                    return
                new_session_id = _extract_session_id(result) or ""
            log.info(f"{label}hermes ACP session: {new_session_id[:12]}...")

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
            _SILENT_TIMEOUT = _silent_timeout_for(env)
            _TEXT_SILENT_TIMEOUT = 60
            _TEXT_INCOMPLETE_TIMEOUT = _text_incomplete_timeout_for()
            _GLOBAL_TIMEOUT = _global_timeout_for(max_exec_seconds, env)
            _last_event_type = ""
            _timeout_secs = None
            _rec_check_n = -1
            _rec_ok = False
            _silent_wait_logged = False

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

                if prompt_done.is_set():
                    break

                if reader_done.is_set() and not prompt_done.is_set():
                    if collected_text:
                        log.info(f"{label}hermes ACP reader EOF with {len(collected_text)} text chunks, assuming done")
                        prompt_result["stopReason"] = "end_turn"
                        break
                    _rc_early = proc.poll()
                    error_events.append(
                        f"hermes exited rc={_rc_early if _rc_early is not None else 'unknown'} "
                        f"before prompt completed")
                    break

                elapsed_silent = time.time() - _last_activity
                if _last_event_type == "text" and elapsed_silent > _TEXT_SILENT_TIMEOUT:
                    if len(collected_text) != _rec_check_n:
                        _rec_check_n = len(collected_text)
                        _rec_ok = _rec_ok or _has_completion_record(collected_text)
                    if _rec_ok:
                        log.info(f"{label}hermes ACP silent {elapsed_silent:.0f}s after text, "
                                 f"completion record detected, assuming done")
                        prompt_result["stopReason"] = "end_turn"
                        break
                    if elapsed_silent > _TEXT_INCOMPLETE_TIMEOUT:
                        log.warning(f"{label}hermes ACP silent {elapsed_silent:.0f}s after text without "
                                    f"completion record (actions/conclusion), premature end "
                                    f"(no forced kill; task will report incomplete)")
                        prompt_result["stopReason"] = "premature_end"
                        break
                    if not _silent_wait_logged:
                        _silent_wait_logged = True
                        log.info(f"{label}hermes ACP silent {elapsed_silent:.0f}s after text, "
                                 f"no completion record yet, waiting up to "
                                 f"{_TEXT_INCOMPLETE_TIMEOUT:.0f}s (model may be generating a large tool call)")
                elif elapsed_silent > _SILENT_TIMEOUT:
                    log.warning(f"{label}hermes ACP silent {elapsed_silent:.0f}s, timeout")
                    prompt_result["stopReason"] = "timeout"
                    _timeout_secs = _SILENT_TIMEOUT
                    break

                if time.time() - _global_start > _GLOBAL_TIMEOUT:
                    _gt_src = (env or {}).get("RUNTIME_TASK_TIMEOUT") or os.environ.get("RUNTIME_TASK_TIMEOUT")
                    _gt_src_txt = f"env RUNTIME_TASK_TIMEOUT={_gt_src}" if _gt_src else "default 3600s"
                    log.warning(f"{label}hermes ACP global timeout ({_GLOBAL_TIMEOUT:.0f}s, {_gt_src_txt}) exceeded")
                    prompt_result["stopReason"] = "timeout"
                    _timeout_secs = _GLOBAL_TIMEOUT
                    break

                time.sleep(0.05)

            _flush_text()
            _flush_thinking()

            stop_reason = prompt_result.get("stopReason", "")
            log.info(f"{label}hermes ACP done: stopReason={stop_reason}")

            _pending_prompt_errors = _consume_pending_prompt_errors(client, label)
            if stop_reason == "error":
                for _pe in _prompt_error_events(prompt_result, _pending_prompt_errors):
                    if _pe not in error_events:
                        error_events.append(_pe)
            elif _pending_prompt_errors:
                log.warning(f"{label}hermes ACP prompt errors arrived without error stop: "
                            f"{_pending_prompt_errors[:2]}")

            _gateway_frames = _gateway_recovery_if_disconnect(
                client, new_session_id, cwd_arg, probe, prompt_result, error_events,
                stop_reason, env=env, home=iso_home,
                budget_left=_GLOBAL_TIMEOUT - (time.time() - _global_start),
                label=label)

            _usage_rec = _extract_prompt_usage(prompt_result.get("result"))
            if _usage_rec is not None:
                log.info(f"{label}hermes ACP prompt usage: {json.dumps(_usage_rec, ensure_ascii=False)}")
                yield ("usage", _usage_rec)

            if stop_reason == "timeout" and not error_events:
                from src.domains.runtime.agents.failure_attribution import timeout_error_text
                error_events.append(timeout_error_text(
                    _timeout_secs if _timeout_secs is not None else _GLOBAL_TIMEOUT,
                    "hermes ACP stopReason=timeout"))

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
                _safe_terminate(proc, f"{label}hermes ACP")

            reader_thread.join(timeout=3)

            with queue_lock:
                if event_queue:
                    for et, data in event_queue[:]:
                        yield (et, data)
                    event_queue.clear()

            stderr_output = _stderr_text()

            if stop_reason == "end_turn" and not error_events:
                exit_code = 0
            elif stop_reason == "premature_end":
                error_events.append(
                    f"{PREMATURE_END_MARKER} 模型输出后静默超过文本静默上限仍无收尾记录"
                    "（actions/conclusion），疑似提前结束；工作可能未做完")
                exit_code = 0
            elif stop_reason == "timeout":
                exit_code = -1
            elif stop_reason == "error":
                exit_code = -1
            elif stop_reason == "refusal":
                error_events.append(
                    f"ACP refused the request (stopReason=refusal, session={new_session_id[:12]}...): "
                    "the session does not exist or the engine rejected it; no output produced")
                exit_code = -1
            elif error_events:
                exit_code = proc.returncode if proc.returncode is not None else -1
            else:
                exit_code = 0

            if exit_code != 0 and not any("hermes exited" in _e for _e in error_events):
                _rc_final = proc.returncode if proc.returncode is not None else -1
                error_events.append(f"hermes exited rc={_rc_final}")

            full_text = "\n".join(collected_text)
            if _detect_structured_output(full_text):
                _fixed = _robust_join_json(collected_text)
                if _fixed and _detect_structured_output(_fixed):
                    full_text = _fixed
            elif _detect_findings_block(full_text):
                _fixed = _robust_join_findings(collected_text)
                if _fixed and _detect_findings_block(_fixed):
                    full_text = _fixed
            if stop_reason == "premature_end":
                full_text = (full_text.rstrip() +
                             f"\n\n{PREMATURE_END_MARKER} 引擎在模型输出后静默 "
                             f"{int(_TEXT_INCOMPLETE_TIMEOUT)}s 未检测到收尾记录"
                             "（actions/conclusion），按疑似提前结束收尾；"
                             "该任务的工作可能未完成，续做需带幂等约束（不要重做已完成部分）。")
            yield ("done", {
                "exit_code": exit_code,
                "text": full_text,
                "oc_session_id": new_session_id,
                "errors": error_events,
                "stderr": stderr_output,
                "backend": "hermes",
                "self_reported_error": stop_reason == "error",
                "error_frames": _gateway_frames,
            })

        except Exception as e:
            log.error(f"{label}hermes ACP exception: {e}", exc_info=True)
            error_events.append(str(e))
            yield ("done", {
                "exit_code": -1, "text": "\n".join(collected_text),
                "oc_session_id": new_session_id,
                "errors": error_events, "stderr": _stderr_text(),
            })
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            if proc.poll() is None:
                _safe_terminate(proc, f"{label}hermes ACP")
            release_popen(proc)
            _res.dispose(kill_procs=False, keep_overlays=True)
            try:
                if _locked:
                    _SHARED_HOME_LOCK.release()
            except (NameError, RuntimeError) as _le:
                log.debug(f"{label}hermes ACP: shared-home lock release skipped: {_le}")

from src.domains.runtime.agents.acp_client import (
    _ACPSimpleClient as _ACPSimpleClientBase,
    PipeTransport,
    _UPDATE_TYPE_MAP,
    _normalize_update_type,
    _tool_name_from_title,
)


class _HermesACPSimpleClient(_ACPSimpleClientBase):

    def _process_tool_call(self, update: dict):
        tool_call_id = update.get("toolCallId", "")
        name = update.get("name", "")
        title = update.get("title", "")
        raw_input = _extract_tool_call_input(update)
        tool_name = _tool_name_from_title(title) or name
        if tool_name:
            self.on_message("tool_use", {"tool": tool_name, "input": raw_input,
                                         "tool_call_id": tool_call_id})
            if tool_call_id:
                self._tool_use_ids.add(tool_call_id)
        else:
            self.on_message("tool_use", {"tool": "unknown", "input": raw_input,
                                         "title": title or "",
                                         "tool_call_id": tool_call_id})
            if tool_call_id:
                self._tool_use_ids.add(tool_call_id)

    def _tool_input_from_update(self, update: dict) -> dict:
        return _extract_tool_call_input(update)



_TOOL_INPUT_MAX_BYTES = int(os.environ.get("HERMES_TOOL_INPUT_MAX_BYTES") or 262144)

def _extract_tool_call_input(update: dict) -> dict:
    for key in ("rawInput", "input", "parameters"):
        val = update.get(key)
        if isinstance(val, dict) and val:
            return _clip_tool_input(val)
        if isinstance(val, str) and val.strip():
            try:
                parsed = json.loads(val)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict) and parsed:
                return _clip_tool_input(parsed)
    return _clip_tool_input(_input_from_content_blocks(update.get("content")))

def _input_from_content_blocks(content) -> dict:
    if not isinstance(content, list):
        return {}
    edits: list[dict] = []
    texts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type", "")
        if btype == "diff":
            edit = {"path": str(block.get("path") or "")}
            if block.get("oldText") is not None:
                edit["old"] = block.get("oldText")
            edit["new"] = block.get("newText") or ""
            edits.append(edit)
        elif btype == "text" and block.get("text"):
            texts.append(str(block["text"]))
    if len(edits) == 1:
        edit = edits[0]
        if "old" in edit:
            return {"path": edit["path"], "old": edit["old"], "new": edit["new"]}
        return {"path": edit["path"], "content": edit["new"]}
    if len(edits) > 1:
        return {"edits": edits}
    if texts:
        return {"text": "\n".join(texts)}
    return {}

def _clip_tool_input(inp: dict) -> dict:
    import hashlib as _hashlib
    try:
        payload = json.dumps(inp, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        payload = str(inp)
    raw = payload.encode("utf-8", errors="replace")
    if len(raw) <= _TOOL_INPUT_MAX_BYTES:
        return inp
    digest = _hashlib.sha256(raw).hexdigest()[:16]
    return {
        "truncated": True,
        "original_bytes": len(raw),
        "sha256_prefix": digest,
        "preview": payload[:2048],
    }

def _extract_session_id(result) -> str:
    if not result or not isinstance(result, dict):
        return ""
    sid = result.get("sessionId") or result.get("session_id")
    if sid:
        return sid
    meta = result.get("_meta", {})
    if isinstance(meta, dict):
        hp = meta.get("hermes", {}).get("sessionProvenance", {})
        if isinstance(hp, dict):
            sid = hp.get("acpSessionId") or hp.get("currentHermesSessionId")
            if sid:
                return sid
    return ""


def _extract_prompt_usage(result) -> dict | None:
    if not isinstance(result, dict):
        return None
    usage = result.get("usage")
    if not isinstance(usage, dict) or not usage:
        return None
    tok = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "reasoning": 0}
    try:
        from src.domains.insight.public import normalize_tokens
        _n = normalize_tokens(usage)
        tok = {
            "input": _n.get("input_tokens", 0),
            "output": _n.get("output_tokens", 0),
            "cache_read": _n.get("cache_read_tokens", 0),
            "cache_write": _n.get("cache_write_tokens", 0),
            "reasoning": _n.get("reasoning_tokens", 0),
        }
    except Exception:
        for canon, aliases in (
            ("input", ("input_tokens", "input", "prompt_tokens", "inputTokens")),
            ("output", ("output_tokens", "output", "completion_tokens", "outputTokens")),
            ("cache_read", ("cache_read_tokens", "cache_read", "cachedReadTokens")),
            ("cache_write", ("cache_write_tokens", "cache_write", "cachedWriteTokens")),
            ("reasoning", ("reasoning_tokens", "reasoning", "thoughtTokens")),
        ):
            for a in aliases:
                v = usage.get(a)
                if isinstance(v, (int, float)) and v > 0:
                    tok[canon] = int(v)
                    break
    if not any(tok.values()):
        log.warning(f"hermes ACP prompt usage present but extracted all-zero "
                    f"(keys={sorted(str(k) for k in usage.keys())[:8]}) — key drift?")
        return None
    model = str(usage.get("model") or result.get("model") or "")
    provider = str(usage.get("provider") or result.get("provider") or "")
    rec = dict(tok)
    rec["model"] = model
    rec["provider"] = provider
    return rec


def _has_completion_record(chunks: list) -> bool:
    if not chunks:
        return False
    window = chunks[-40:]
    for candidate in ("\n".join(window), _robust_join_json(window)):
        if not candidate:
            continue
        m = re.search(r'\{\s*"actions', candidate)
        if not m:
            continue
        try:
            obj, _end = json.JSONDecoder(strict=False).raw_decode(candidate[m.start():])
        except Exception:
            continue
        if isinstance(obj, dict):
            keys = {str(k).strip(): v for k, v in obj.items()}
            if keys.get("actions") and keys.get("conclusion"):
                return True
    return False

def _detect_structured_output(text: str) -> bool:
    if not text:
        return False
    compact = re.sub(r'\s+', '', text)
    return '"actions"' in compact and '"conclusion"' in compact and '"issue_summary"' in compact

def _detect_findings_block(text: str) -> bool:
    if not text:
        return False
    compact = re.sub(r'\s+', '', text)
    return '"summary"' in compact and '"findings"' in compact

_KNOWN_JSON_FIELDS = ("actions", "conclusion", "artifacts", "next_step", "issue_summary")

_FINDINGS_JSON_FIELDS = ("summary", "findings", "id", "title", "severity",
                         "category", "description", "suggested_assignee", "suggested_skill")

def _robust_join_json(chunks: list) -> str:
    full = "\n".join(chunks)
    m = re.search(r'\{\s*"actions"', full)
    if not m:
        return full
    start = m.start()
    json_part = full[start:]
    for marker in ('[PREMATURE_END_TURN]', '\n---', '\n\n['):
        idx = json_part.rfind(marker)
        if idx > 0:
            json_part = json_part[:idx]
    for field in _KNOWN_JSON_FIELDS:
        for i in range(1, len(field)):
            broken = field[:i] + '\n' + field[i:]
            if broken in json_part:
                json_part = json_part.replace(broken, field)
    json_part = _fix_json_newlines(json_part)
    json_part = _ensure_closed(json_part)
    return full[:start] + json_part

def _robust_join_findings(chunks: list) -> str:
    full = "\n".join(chunks)
    m = re.search(r'\{\s*"summary"', full)
    if not m:
        return full
    start = m.start()
    json_part = full[start:]
    for marker in ('-->', '--\n>', '\n---', '\n\n['):
        idx = json_part.rfind(marker)
        if idx > 0:
            json_part = json_part[:idx]
    for field in _FINDINGS_JSON_FIELDS:
        for i in range(1, len(field)):
            broken = field[:i] + '\n' + field[i:]
            if broken in json_part:
                json_part = json_part.replace(broken, field)
    json_part = _fix_json_newlines(json_part)
    json_part = _ensure_closed(json_part)
    return full[:start] + json_part

def _fix_json_newlines(json_str: str) -> str:
    result = []
    in_string = False
    escape = False
    for ch in json_str:
        if escape:
            result.append(ch)
            escape = False
            continue
        if ch == '\\':
            result.append(ch)
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            result.append(ch)
            continue
        if ch == '\n':
            if in_string:
                result.append('\\n')
            continue
        result.append(ch)
    return "".join(result)

def _ensure_closed(json_str: str) -> str:
    s = json_str.rstrip()
    if s.endswith('}'):
        return s
    depth = 0
    in_string = False
    escape = False
    for ch in s:
        if escape:
            escape = False
            continue
        if ch == '\\':
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
    if depth > 0:
        s += '}' * depth
    return s

def _done_result(exit_code, text, session_id, errors, stderr) -> dict:
    return {
        "exit_code": exit_code, "text": text,
        "oc_session_id": session_id, "errors": errors, "stderr": stderr,
    }


_PROMPT_ERROR_MAX_CHARS = 300


def _extract_prompt_error_detail(payload, limit: int = _PROMPT_ERROR_MAX_CHARS) -> str:
    if isinstance(payload, str):
        return payload.strip()[:limit]
    if not isinstance(payload, dict):
        return ""
    err = payload.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("code") or ""
        data = err.get("data")
        text = str(msg or err)
        if data and "data=" not in text:
            data = _data_without_private_keys(data)
            if data:
                text += f" (data={data})"
        return text[:limit]
    if isinstance(err, str) and err.strip():
        return err.strip()[:limit]
    update = payload.get("update")
    if isinstance(update, dict) and update is not payload:
        detail = _extract_prompt_error_detail(update, limit)
        if detail:
            return detail
    for key in ("error_message", "errorMessage", "message"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:limit]
    return ""


def _prompt_error_events(prompt_result, pending_errors=None,
                         limit: int = _PROMPT_ERROR_MAX_CHARS) -> list[str]:
    result = (prompt_result or {}).get("result") if isinstance(prompt_result, dict) else None
    texts: list[str] = []
    for payload in (result, prompt_result):
        detail = _extract_prompt_error_detail(payload, limit)
        if detail:
            texts.append(f"prompt error: {detail}"[:limit])
    for pending in (pending_errors or []):
        detail = str(pending or "").strip()
        if detail:
            texts.append(f"prompt error: {detail}"[:limit])
    out: list[str] = []
    for text in texts:
        if text and text not in out:
            out.append(text)
    if not out and isinstance(prompt_result, dict) \
            and prompt_result.get("stopReason") == "error":
        out.append("prompt error: engine returned stopReason=error without details")
    return out


def _consume_pending_prompt_errors(client, label: str) -> list[str]:
    consume = getattr(client, "consume_pending_errors", None)
    if consume is None:
        log.warning(f"{label}hermes ACP client {type(client).__module__}."
                    f"{type(client).__name__} lacks consume_pending_errors; "
                    f"skip pending error consumption")
        return []
    return list(consume() or [])



GATEWAY_DISCONNECTED_ERROR_CODE = "GATEWAY_DISCONNECTED"
GATEWAY_RESUME_FAILED = "resume_failed"
GATEWAY_RESUME_UNDETERMINED = "undetermined"


def _prompt_result_is_gateway_disconnect(prompt_result) -> bool:
    err = prompt_result.get("error") if isinstance(prompt_result, dict) else None
    if isinstance(err, dict):
        return _is_gateway_disconnect(err.get("message") or err.get("code"),
                                      err.get("data"))
    if isinstance(err, str):
        return _is_gateway_disconnect(err)
    return False


def _mask_session_id(session_id) -> str:
    from src.domains.runtime.agents.failure_info import _mask_session_id as _mask
    return _mask(session_id)


def _mask_session_id_in_text(text, session_id) -> str:
    body = str(text or "")
    raw = str(session_id or "").strip()
    if not raw:
        return body
    masked = _mask_session_id(raw)
    if masked == raw:
        return body
    return body.replace(raw, masked)


def _gateway_profile_name(home: str) -> str:
    parts = [p for p in str(home or "").replace("\\", "/").split("/") if p]
    if "profiles" in parts:
        idx = parts.index("profiles")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return "default"


def _gateway_name_for(transport=None, label: str = "", home: str = "") -> str:
    state = {}
    if not home:
        envs = getattr(transport, "_envs", None) if transport is not None else None
        if isinstance(envs, dict):
            home = str(envs.get("HERMES_HOME") or envs.get("hermes_home") or "")
    sandbox = getattr(transport, "sandbox", None) if transport is not None else None
    if home:
        try:
            if sandbox is not None:
                reader = (getattr(sandbox, "read_file_bytes", None)
                          or getattr(sandbox, "read_file", None))
                raw = reader(home.rstrip("/") + "/gateway_state.json") if callable(reader) else ""
            else:
                path = os.path.join(home, "gateway_state.json")
                if not os.path.isfile(path):
                    raw = ""
                else:
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        raw = fh.read()
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            if raw:
                _parsed = json.loads(raw)
                state = _parsed if isinstance(_parsed, dict) else {}
        except Exception as e:
            log.debug(f"{label}gateway state read failed: {e}")
            state = {}
    kind = str(state.get("kind") or "hermes-gateway").strip() or "hermes-gateway"
    profile = _gateway_profile_name(state.get("hermes_home") or home)
    return f"{kind}/{profile}"


_GATEWAY_TEXT_LIMIT_FALLBACK = 800


def _gateway_text_limit() -> int:
    try:
        from src.domains.runtime.agents.failure_info import MAX_MESSAGE
        return max(int(MAX_MESSAGE), 0)
    except (ImportError, AttributeError) as e:
        log.debug(f"failure_info text limit unavailable, fallback to "
                  f"{_GATEWAY_TEXT_LIMIT_FALLBACK}: {e}")
        return _GATEWAY_TEXT_LIMIT_FALLBACK


def _gateway_disconnect_detail(prompt_result, errors=None, limit=None) -> str:
    payload = prompt_result if isinstance(prompt_result, dict) else {}
    err = payload.get("error")
    detail = ""
    if isinstance(err, dict):
        data = err.get("data")
        if isinstance(data, dict):
            for key in GATEWAY_DATA_TEXT_KEYS:
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    detail = val
                    break
        elif isinstance(data, str):
            detail = data
        if not detail:
            detail = str(err.get("message") or "")
    if not detail:
        for item in (errors or []):
            if _is_gateway_disconnect(item):
                detail = str(item)
                break
    cap = _gateway_text_limit() if limit is None else limit
    return _redact_text(str(detail or "").strip())[:cap]


def _resume_probe_timeout_for(env: dict | None = None, budget_left=None) -> float:
    _src = (env or {}).get("HERMES_RESUME_PROBE_TIMEOUT") or \
        os.environ.get("HERMES_RESUME_PROBE_TIMEOUT")
    try:
        _v = max(float(_src), 1.0) if _src not in (None, "") else _init_timeout_for(env)
    except Exception:
        _v = _init_timeout_for(env)
    if budget_left is not None:
        try:
            _v = min(_v, max(float(budget_left), 1.0))
        except Exception:
            pass
    return _v


def _resume_gateway_turn(client, session_id: str, cwd: str, probe: dict,
                         timeout: float) -> dict:
    out = {"outcome": GATEWAY_RESUME_UNDETERMINED, "reason": ""}
    sid = str(session_id or "").strip()
    if not sid:
        out["reason"] = "no session id to resume"
        return out
    probe["active"] = True
    try:
        _result, err = client.request("session/resume", {
            "cwd": cwd or ".", "sessionId": sid, "mcpServers": [],
        }, timeout=timeout)
    except Exception as e:
        err = str(e)
    finally:
        probe["active"] = False
    if err:
        out["outcome"] = GATEWAY_RESUME_FAILED
        out["reason"] = _redact_text(
            _mask_session_id_in_text(str(err), sid))[:_PROMPT_ERROR_MAX_CHARS]
    return out


def _gateway_disconnect_outcome(client, session_id: str, cwd: str, probe: dict,
                                prompt_result, error_events, gateway_name: str,
                                probe_timeout: float, label: str = "") -> tuple[list, dict]:
    error_text = next((str(e) for e in error_events if _is_gateway_disconnect(e)), "")
    detail = _gateway_disconnect_detail(prompt_result, error_events) or _redact_text(error_text)
    outcome = _resume_gateway_turn(client, session_id, cwd, probe, probe_timeout)
    _outcome = outcome.get("outcome") or GATEWAY_RESUME_UNDETERMINED
    meta = {
        "gateway_name": gateway_name,
        "disconnect_reason": detail,
        "session_id": _mask_session_id(session_id),
        "resume_outcome": _outcome,
    }
    frame = {
        "error_code": GATEWAY_DISCONNECTED_ERROR_CODE,
        "error_class": GATEWAY_DISCONNECTED,
        "message": _redact_text(error_text or detail)[:_gateway_text_limit()],
        "gateway_name": meta["gateway_name"],
        "disconnect_reason": detail,
        "session_id": meta["session_id"],
        "resume_outcome": _outcome,
    }
    _why = outcome.get("reason") or ""
    log.warning(f"{label}hermes ACP gateway disconnect: turn outcome unknown "
                f"(resume={_outcome}{', ' + _why if _why else ''}), "
                f"session={meta['session_id']}")
    return [frame], meta


def _gateway_disconnect_recovery(client, session_id: str, cwd: str, probe: dict,
                                 prompt_result, error_events, *, env=None,
                                 home: str = "", transport=None, budget_left=None,
                                 label: str = "") -> tuple[list, dict]:
    envs = dict(env) if isinstance(env, dict) else {}
    if not home:
        home = str(envs.get("HERMES_HOME") or envs.get("hermes_home") or "")
    if not home and transport is not None:
        tenvs = getattr(transport, "_envs", None)
        if isinstance(tenvs, dict):
            envs = {**tenvs, **envs}
            home = str(tenvs.get("HERMES_HOME") or tenvs.get("hermes_home") or "")
    return _gateway_disconnect_outcome(
        client, session_id, cwd, probe, prompt_result, error_events,
        _gateway_name_for(transport, label=label, home=home),
        _resume_probe_timeout_for(envs, budget_left),
        label)


def _gateway_recovery_if_disconnect(client, session_id: str, cwd: str, probe: dict,
                                    prompt_result, error_events, stop_reason: str, *,
                                    env=None, home: str = "", transport=None,
                                    budget_left=None, label: str = "") -> list[dict]:
    if stop_reason != "error":
        return []
    if not (any(_is_gateway_disconnect(e) for e in error_events)
            or _prompt_result_is_gateway_disconnect(prompt_result)):
        return []
    frames, _ = _gateway_disconnect_recovery(
        client, session_id, cwd, probe, prompt_result, error_events,
        env=env, home=home, transport=transport, budget_left=budget_left, label=label)
    return frames


_GATEWAY_TASK_ENV_MARKER_NAME = ".grape-task-env.json"
_GATEWAY_TASK_ENV_CONTROL_FILES = (
    "gateway.sock", "gateway.sock.path", "gateway.lock",
    "gateway.pid", "gateway_state.json", "gateway-starts.log",
)


def _task_env_identity(env: dict | None) -> dict:
    if not isinstance(env, dict):
        return {}
    task_id = str(env.get("GRAPE_TASK_ID") or "").strip()
    if not task_id:
        return {}
    token = str(env.get("GRAPE_SESSION_TOKEN") or "").strip()
    token_sha = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16] if token else ""
    return {"task_id": task_id, "token_sha": token_sha}


def _read_gateway_task_env_marker(iso_home: str) -> dict:
    path = os.path.join(iso_home, _GATEWAY_TASK_ENV_MARKER_NAME)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    task_id = str(data.get("task_id") or "").strip()
    if not task_id:
        return {}
    return {"task_id": task_id, "token_sha": str(data.get("token_sha") or "")}


def _write_gateway_task_env_marker(iso_home: str, identity: dict) -> bool:
    task_id = str((identity or {}).get("task_id") or "").strip()
    if not iso_home or not task_id:
        return False
    path = os.path.join(iso_home, _GATEWAY_TASK_ENV_MARKER_NAME)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(identity, fh, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return True
    except OSError as exc:
        log.debug(f"hermes gateway task env marker write failed: {exc}")
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def _coerce_pid(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 1 else None
    text = str(value or "").strip()
    if text.isdigit():
        pid = int(text)
        return pid if pid > 1 else None
    return None


def _pid_alive(pid: int) -> bool:
    try:
        import psutil as _psutil
    except ImportError:
        from src.domains.runtime.engine.os_adapter import proc_alive
        return proc_alive(pid)
    try:
        if not _psutil.pid_exists(pid):
            return False
        try:
            return _psutil.Process(pid).status() != _psutil.STATUS_ZOMBIE
        except _psutil.AccessDenied:
            return True
        except _psutil.NoSuchProcess:
            return False
    except _psutil.Error:
        return False


def _pid_is_hermes_gateway(pid: int, iso_home: str) -> bool:
    try:
        import psutil as _psutil
    except ImportError:
        from src.domains.runtime.engine.os_adapter import proc_cmdline, proc_environ
        cmdline = proc_cmdline(pid).lower()
        env = proc_environ(pid)
    else:
        try:
            proc = _psutil.Process(pid)
            cmdline = " ".join(proc.cmdline() or []).lower()
            env = proc.environ()
        except (_psutil.Error, OSError, ValueError) as exc:
            log.debug(f"hermes gateway identity check unavailable pid={pid}: {type(exc).__name__}")
            return False
    if not cmdline.strip() or "gateway" not in cmdline:
        return False
    expected = os.path.realpath(iso_home)
    actual = str((env or {}).get("HERMES_HOME") or "").strip()
    if not actual:
        return False
    return os.path.realpath(actual) == expected


def _running_gateway_pid(iso_home: str) -> int | None:
    self_pid = os.getpid()
    for name in ("gateway_state.json", "gateway.pid"):
        path = os.path.join(iso_home, name)
        try:
            with open(path, encoding="utf-8") as fh:
                raw = fh.read().strip()
        except OSError:
            continue
        if not raw:
            continue
        candidates = []
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw
        if isinstance(data, dict):
            candidates = [data.get("pid"), data.get("running_pid"), data.get("gateway_pid")]
        else:
            candidates = [data]
        for candidate in candidates:
            pid = _coerce_pid(candidate)
            if pid is None or pid == self_pid or pid == os.getppid():
                continue
            if not _pid_alive(pid):
                continue
            if not _pid_is_hermes_gateway(pid, iso_home):
                continue
            return pid
    return None


def _stop_gateway_pid(pid: int, label: str = "") -> bool:
    from src.domains.runtime.engine.os_adapter import (
        TERM_GRACE_SECONDS, is_windows, terminate_process_tree)
    facts = terminate_process_tree(
        pid, force=is_windows(), grace_seconds=TERM_GRACE_SECONDS)
    if pid in (facts.get("failed") or ()) or _pid_alive(pid):
        log.warning(f"{label}hermes gateway stop pid={pid} failed: {facts}")
        return False
    return True


def _clear_gateway_task_env_control_files(iso_home: str) -> None:
    for name in _GATEWAY_TASK_ENV_CONTROL_FILES:
        path = os.path.join(iso_home, name)
        try:
            if os.path.lexists(path) and not os.path.isdir(path):
                os.unlink(path)
        except OSError as exc:
            log.debug(f"hermes gateway control file cleanup {name} failed: {exc}")


def _refresh_gateway_env_for_task(iso_home: str, env: dict, label: str = "") -> bool:
    identity = _task_env_identity(env)
    if not identity or not iso_home:
        return False
    marker = _read_gateway_task_env_marker(iso_home)
    if marker == identity:
        return False
    pid = _running_gateway_pid(iso_home)
    stopped = False
    if pid is not None:
        if not _stop_gateway_pid(pid, label=label):
            log.warning(f"{label}hermes gateway task env refresh failed to stop pid={pid} task={identity['task_id']}")
            return False
        _clear_gateway_task_env_control_files(iso_home)
        stopped = True
    if not _write_gateway_task_env_marker(iso_home, identity):
        log.warning(f"{label}hermes gateway task env marker write failed task={identity['task_id']}")
        return stopped
    if stopped:
        log.info(f"{label}hermes gateway task env refreshed task={identity['task_id']} "
                 f"previous_task={marker.get('task_id') or '-'}")
    return stopped


def _check_state_db_before_resume(iso_home: str, session_id: str, label: str = "",
                                  shared_home_mode: bool = False):
    from src.domains.runtime.engine.context_compaction import check_state_db_size
    from src.domains.runtime.engine.state_db_maintenance import record_resume_skipped

    protect = [session_id] if session_id else None
    health = check_state_db_size(iso_home, protect_session_ids=protect)
    if health.skip_resume:
        log.warning(
            f"{label}ACP_RESUME_SKIPPED reason={health.reason or 'unknown'} "
            f"db={health.db_path} bytes={health.after_bytes} "
            f"mode={'shared' if shared_home_mode else 'isolated'} "
            f"hermes ACP state.db too large, skipping resume to avoid context overflow"
        )
        record_resume_skipped(health.reason or "unknown")
        return health, True
    return health, False

_OVERLAY_WRITABLE_DIRS = frozenset({
    "cron", "sessions", "logs", "log", "cache", "tmp", "temp",
    "memories", "history", "backups", "output", "outputs", "data",
})

_OVERLAY_LOCK_FILES = frozenset({
    "processes.json", ".port-locks", "gateway.pid", "hermes.pid",
})

_OVERLAY_READONLY_SYMLINK_ENTRIES = frozenset({
    "skills", "plugins", "venv", "assets", "themes", "prompts",
    "installs", "tools", "bin", "lsp", "huaweicloud-plugins",
    "profiles",
})

_OVERLAY_RUNTIME_SYMLINK_DIRS = frozenset({
    "installs", "tools", "bin", "lsp", "huaweicloud-plugins",
})

_OVERLAY_FORCE_SYMLINK_DIRS = _OVERLAY_RUNTIME_SYMLINK_DIRS | frozenset({"profiles"})

_OVERLAY_NOT_MIRRORED = frozenset({
    "state.db", "state.db-wal", "state.db-shm",
    "config.yaml", ".env", "active_profile",
}) | frozenset(_GATEWAY_TASK_ENV_CONTROL_FILES)

_OVERLAY_REQUIRED_ENTRIES = ("tools", "installs", "skills", "plugins", "auth", "profiles")

def _overlay_entry_kind(entry: str, src_path: str | None = None) -> str:
    if entry.endswith(".lock") or entry in _OVERLAY_LOCK_FILES:
        return "file"
    if entry in _OVERLAY_WRITABLE_DIRS:
        return "dir"
    if entry in _OVERLAY_READONLY_SYMLINK_ENTRIES:
        return "symlink"
    if src_path is not None and os.path.isdir(src_path):
        return "dir"
    return "symlink"

def _is_reparse_point_or_link(path: str) -> bool:
    if os.path.islink(path):
        return True
    if os.name == "nt":
        try:
            st = os.lstat(path)
            return bool(getattr(st, "st_file_attributes", 0)
                        & _stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except OSError:
            return False
    return False

def _remove_path(path: str):
    if os.path.islink(path):
        os.remove(path)
    elif _is_reparse_point_or_link(path):
        os.rmdir(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)
    elif os.path.exists(path):
        os.remove(path)


def _remove_overlay_tree(path: str):
    try:
        if not os.path.exists(path) and not _is_reparse_point_or_link(path):
            return
        if os.path.islink(path) or _is_reparse_point_or_link(path):
            try:
                os.rmdir(path)
            except OSError:
                try:
                    os.remove(path)
                except OSError as _re:
                    log.debug(f"hermes ACP overlay: could not remove link {path}: {_re}")
            return
        for root, dirs, files in os.walk(path, topdown=False, followlinks=False):
            for _f in files:
                try:
                    os.remove(os.path.join(root, _f))
                except OSError as _fe:
                    log.debug(f"hermes ACP overlay: keep file {root}\\{_f}: {_fe}")
            for _d in dirs:
                _p = os.path.join(root, _d)
                try:
                    if os.path.islink(_p):
                        os.remove(_p)
                    else:
                        os.rmdir(_p)
                except OSError:
                    try:
                        os.rmdir(_p)
                    except OSError:
                        log.debug(f"hermes ACP overlay: kept non-empty dir {_p}")
        try:
            os.rmdir(path)
        except OSError as _de:
            log.debug(f"hermes ACP overlay: overlay dir {path} kept: {_de}")
    except Exception as _e:
        log.debug(f"hermes ACP overlay: safe removal of {path} failed: {_e}")

def ensure_overlay_writable_dirs(iso_home: str):
    for name in _OVERLAY_WRITABLE_DIRS:
        p = os.path.join(iso_home, name)
        try:
            if _is_reparse_point_or_link(p):
                _remove_path(p)
                log.info(f"hermes ACP overlay: replaced legacy link '{name}' "
                         f"with real dir (issue #439)")
            os.makedirs(p, exist_ok=True)
        except Exception as _e:
            log.warning(f"hermes ACP overlay: ensure real dir '{name}' failed: {_e}")

_PLATFORM_ENABLE_CRED_KEYS = frozenset({
    "FEISHU_APP_ID", "FEISHU_APP_SECRET",
    "DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET",
    "WECOM_BOT_ID", "WECOM_SECRET",
    "WEIXIN_TOKEN", "WEIXIN_ACCOUNT_ID",
    "TELEGRAM_BOT_TOKEN", "SLACK_BOT_TOKEN", "DISCORD_BOT_TOKEN",
    "MATTERMOST_TOKEN", "MATRIX_ACCESS_TOKEN", "MATRIX_PASSWORD",
    "SIGNAL_HTTP_URL", "QQ_APP_ID", "QQ_CLIENT_SECRET",
    "YUANBAO_APP_ID", "YUANBAO_APP_SECRET",
    "BLUEBUBBLES_SERVER_URL", "BLUEBUBBLES_PASSWORD",
    "WHATSAPP_CLOUD_PHONE_NUMBER_ID", "WHATSAPP_CLOUD_ACCESS_TOKEN", "WHATSAPP_ENABLED",
    "TWILIO_ACCOUNT_SID", "GATEWAY_RELAY_URL",
})


def _is_platform_enable_cred(line: str) -> bool:
    key = line.strip()
    if key.startswith("export "):
        key = key[len("export "):].strip()
    key = key.split("=", 1)[0].strip()
    return key in _PLATFORM_ENABLE_CRED_KEYS


def _overlay_supported() -> bool:
    return True


def _junction_dir(target: str, link: str) -> bool:
    if os.name != "nt" or not os.path.isdir(target) or os.path.exists(link):
        return False
    try:
        import subprocess as _sp
        _r = _sp.run(["cmd", "/c", "mklink", "/J", link, target],
                     capture_output=True, text=True, timeout=20,
                     stdin=_sp.DEVNULL, encoding="utf-8", errors="replace")
        return _r.returncode == 0 and os.path.exists(link)
    except Exception:
        return False


_SHARED_HOME_LOCK = __import__("threading").Lock()

_OVERLAY_FALLBACK_TOTAL = 0
_OVERLAY_FALLBACK_LOCK = __import__("threading").Lock()

_SHARED_HOME_FALLBACK_CWDS: dict[str, None] = {}
_FALLBACK_CWD_MAX = 512


def _mark_shared_home_fallback(cwd: str) -> None:
    with _OVERLAY_FALLBACK_LOCK:
        _SHARED_HOME_FALLBACK_CWDS[cwd or "."] = None
        while len(_SHARED_HOME_FALLBACK_CWDS) > _FALLBACK_CWD_MAX:
            _SHARED_HOME_FALLBACK_CWDS.pop(next(iter(_SHARED_HOME_FALLBACK_CWDS)))


def shared_home_fallback_cwds() -> set[str]:
    with _OVERLAY_FALLBACK_LOCK:
        return set(_SHARED_HOME_FALLBACK_CWDS)


def _record_overlay_fallback() -> int:
    global _OVERLAY_FALLBACK_TOTAL
    with _OVERLAY_FALLBACK_LOCK:
        _OVERLAY_FALLBACK_TOTAL += 1
        return _OVERLAY_FALLBACK_TOTAL


def overlay_fallback_total() -> int:
    with _OVERLAY_FALLBACK_LOCK:
        return _OVERLAY_FALLBACK_TOTAL


def _overlay_fallback_tier(notes: list[str]) -> str:
    joined = " ".join(notes or [])
    for tier in ("build_failed", "build_error", "mirror", "junction"):
        if tier in joined:
            return tier
    return "-"


def _overlay_unusable_reasons(iso_home: str, src_home: str) -> list[str]:
    reasons: list[str] = []
    for entry in _OVERLAY_REQUIRED_ENTRIES:
        if entry in _OVERLAY_NOT_MIRRORED:
            continue
        _src = os.path.join(src_home, entry)
        if not os.path.exists(_src):
            continue
        _dst = os.path.join(iso_home, entry)
        if not os.path.exists(_dst):
            reasons.append(f"{entry}:missing")
            continue
        try:
            if os.path.isdir(_dst) and not os.listdir(_dst) and os.listdir(_src):
                reasons.append(
                    f"{entry}:empty(src={len(os.listdir(_src))})")
        except Exception:
            reasons.append(f"{entry}:listdir_failed")
    return reasons


def _overlay_looks_usable(iso_home: str, src_home: str) -> bool:
    return not _overlay_unusable_reasons(iso_home, src_home)


def _build_overlay_home(iso_home: str, src_home: str) -> list[str]:
    _notes: list[str] = []
    try:
        if os.path.isdir(src_home):
            for entry in os.listdir(src_home):
                dst = os.path.join(iso_home, entry)
                if entry in _OVERLAY_NOT_MIRRORED:
                    continue
                src = os.path.join(src_home, entry)
                kind = _overlay_entry_kind(entry, src)
                try:
                    if kind == "dir":
                        if _is_reparse_point_or_link(dst) or \
                                (os.path.exists(dst) and not os.path.isdir(dst)):
                            _remove_path(dst)
                        os.makedirs(dst, exist_ok=True)
                    elif kind == "file":
                        if _is_reparse_point_or_link(dst) or \
                                (os.path.exists(dst) and not os.path.isfile(dst)):
                            _remove_path(dst)
                        if not os.path.exists(dst):
                            with open(dst, "a", encoding="utf-8"):
                                pass
                    else:
                        if os.path.isdir(dst) and not os.path.islink(dst):
                            if entry in _OVERLAY_FORCE_SYMLINK_DIRS:
                                _remove_path(dst)
                            else:
                                continue
                        if os.path.isfile(dst) and not os.path.islink(dst):
                            if entry in _OVERLAY_FORCE_SYMLINK_DIRS:
                                _remove_path(dst)
                            else:
                                continue
                        if _is_reparse_point_or_link(dst):
                            _remove_path(dst)
                        try:
                            os.symlink(src, dst)
                        except Exception as _sl_e:
                            if os.path.isdir(src) and _junction_dir(src, dst):
                                log.info(f"hermes ACP overlay: dir '{entry}' linked via "
                                         f"junction (symlink failed: {_sl_e})")
                                _notes.append(f"{entry}:tier=junction")
                                continue
                            _notes.append(f"{entry}:tier=mirror(symlink={_sl_e})")
                            _mirror_without_symlink(src, dst, entry, str(_sl_e))
                except Exception as _e_e:
                    log.warning(f"hermes ACP overlay: build entry '{entry}' failed: {_e_e}")
                    _notes.append(f"{entry}:build_failed({_e_e})")

        ensure_overlay_writable_dirs(iso_home)

        for _gw_entry in _GATEWAY_TASK_ENV_CONTROL_FILES:
            _gw_dst = os.path.join(iso_home, _gw_entry)
            try:
                if os.path.islink(_gw_dst):
                    os.unlink(_gw_dst)
            except Exception:
                pass

        src_cfg = os.path.join(src_home, "config.yaml")
        dst_cfg = os.path.join(iso_home, "config.yaml")
        if os.path.isfile(src_cfg):
            try:
                import re
                with open(src_cfg, "r", encoding="utf-8") as f:
                    cfg_text = f.read()
                cfg_text = re.sub(r'(tool_progress:\s*)\w+', r'\g<1>new', cfg_text)
                with open(dst_cfg, "w", encoding="utf-8") as f:
                    f.write(cfg_text)
            except Exception:
                shutil.copy2(src_cfg, dst_cfg)

        src_env = os.path.join(src_home, ".env")
        dst_envf = os.path.join(iso_home, ".env")
        env_body = ""
        if os.path.isfile(src_env):
            try:
                with open(src_env, "r", encoding="utf-8") as f:
                    for line in f:
                        stripped = line.strip()
                        if stripped.startswith("HERMES_HOME=") or stripped.startswith("export HERMES_HOME="):
                            continue
                        if _is_platform_enable_cred(stripped):
                            continue
                        env_body += line
            except Exception:
                pass
        if env_body and not env_body.endswith("\n"):
            env_body += "\n"
        env_body += f"HERMES_HOME='{iso_home}'\n"
        try:
            with open(dst_envf, "w", encoding="utf-8") as f:
                f.write(env_body)
            os.chmod(dst_envf, 0o600)
        except Exception:
            pass

    except Exception as e:
        log.warning(f"hermes ACP overlay build error: {e}")
        _notes.append(f"build_error({e})")
    return _notes

_MIRROR_FILE_MAX_BYTES = 10 * 1024 * 1024

class _MirrorBudgetExceeded(Exception):

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


_MIRROR_MAX_FILES = 5000
_MIRROR_MAX_BYTES = 512 * 1024 * 1024


def _mirror_without_symlink(src: str, dst: str, entry: str, reason: str):
    _budget = {"files": _MIRROR_MAX_FILES, "bytes": _MIRROR_MAX_BYTES}
    _skipped: list[str] = []

    def _copy_tree(_src: str, _dst: str, _rel: str = "") -> None:
        os.makedirs(_dst, exist_ok=True)
        for sub in os.listdir(_src):
            _s = os.path.join(_src, sub)
            _d = os.path.join(_dst, sub)
            _name = f"{_rel}/{sub}" if _rel else sub
            try:
                if os.path.islink(_s) or _is_reparse_point_or_link(_s):
                    _real = os.path.realpath(_s)
                    if os.path.isdir(_real):
                        _copy_tree(_real, _d, _name)
                    elif os.path.isfile(_real):
                        _budget["files"] -= 1
                        _budget["bytes"] -= os.path.getsize(_real)
                        if _budget["files"] < 0 or _budget["bytes"] < 0:
                            raise _MirrorBudgetExceeded(_name)
                        shutil.copy2(_real, _d)
                    else:
                        _skipped.append(_name)
                elif os.path.isdir(_s):
                    _copy_tree(_s, _d, _name)
                elif os.path.isfile(_s):
                    _size = os.path.getsize(_s)
                    if _size > _MIRROR_FILE_MAX_BYTES:
                        _skipped.append(f"{_name}({_size}B)")
                        continue
                    _budget["files"] -= 1
                    _budget["bytes"] -= _size
                    if _budget["files"] < 0 or _budget["bytes"] < 0:
                        raise _MirrorBudgetExceeded(_name)
                    shutil.copy2(_s, _d)
                else:
                    _skipped.append(_name)
            except _MirrorBudgetExceeded:
                raise
            except Exception:
                _skipped.append(_name)

    try:
        if os.path.isfile(src):
            if os.path.getsize(src) > _MIRROR_FILE_MAX_BYTES:
                log.warning(f"hermes ACP overlay: skip large file '{entry}' "
                            f"({os.path.getsize(src)} bytes > cap, symlink failed: {reason})")
                return
            shutil.copy2(src, dst)
        elif os.path.isdir(src):
            _copy_tree(src, dst)
        else:
            log.warning(f"hermes ACP overlay: skip special entry '{entry}' "
                        f"(symlink failed: {reason})")
        if _skipped:
            log.warning(f"hermes ACP overlay: dir '{entry}' mirrored with "
                        f"{len(_skipped)} skipped item(s) (e.g. {_skipped[:3]}; "
                        f"symlink failed: {reason})")
    except _MirrorBudgetExceeded as _b:
        log.warning(f"hermes ACP overlay: mirror of '{entry}' exceeded budget at "
                    f"'{_b.name}' (files={_MIRROR_MAX_FILES}, bytes={_MIRROR_MAX_BYTES}); "
                    f"removing partial copy, overlay will fall back to shared home")
        try:
            _remove_path(dst)
        except Exception as _pe:
            log.debug(f"hermes ACP overlay: partial mirror removal failed: {_pe}")
    except Exception as _cp_e:
        log.warning(f"hermes ACP overlay: mirror fallback for '{entry}' failed: {_cp_e}")


from src.domains.runtime.agents.sandbox.backends.api import (
    TransportError, TransportTimeout, TransportClosed, ACPTransport,
)
from src.domains.runtime.agents.sandbox.backends.devbox import DevBoxTransport
from src.domains.runtime.agents.sandbox.backends.cubesandbox import CubeSandboxTransport


def _run_acp_session(
    transport: ACPTransport,
    prompt: str,
    cwd: str,
    session_id: str,
    label: str,
    max_exec_seconds: int,
    session_mode: str = "new",
    silent_timeout: float = 60.0,
    text_idle_timeout: float = 300.0,
    tool_idle_timeout: float = 300.0,
    on_message: Callable | None = None,
    task_id: str = "",
) -> Generator[tuple[str, object], None, None]:
    collected_text: list[str] = []
    new_session_id = session_id
    error_events: list[str] = []

    event_queue: list[tuple[str, object]] = []
    queue_lock = threading.Lock()
    prompt_done = threading.Event()
    prompt_result: dict = {}

    _text_buf: list[str] = []
    _think_buf: list[str] = []
    _text_mid: str | None = None
    _think_mid: str | None = None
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

    probe = {"active": False}

    def _on_message_internal(msg_type: str, content, message_id: str | None = None):
        nonlocal _text_mid, _think_mid
        if probe["active"]:
            return
        if msg_type == "text":
            if message_id is not None and message_id != _text_mid:
                _flush_text()
                _text_mid = message_id
            _text_buf.append(content)
            if sum(len(s) for s in _text_buf) >= _BUF_MAX:
                _flush_text()
        elif msg_type == "thinking":
            if message_id is not None and message_id != _think_mid:
                _flush_thinking()
                _think_mid = message_id
            _think_buf.append(content)
            if sum(len(s) for s in _think_buf) >= _BUF_MAX:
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
        if on_message:
            try:
                on_message(msg_type, content, prompt_done)
            except Exception:
                log.exception(f"{label}on_message callback raised; ignored")

    def _enqueue(et, data):
        with queue_lock:
            event_queue.append((et, data))

    client = _HermesACPSimpleClient(
        transport=transport,
        label=label,
        task_id=task_id or session_id,
        on_message=_on_message_internal,
        on_prompt_done=lambda result: (
            prompt_result.update(result),
            prompt_done.set(),
        ),
        on_prompt_error=lambda err: (
            error_events.append(err),
            prompt_done.set(),
        ),
    )

    _GLOBAL_TIMEOUT = max_exec_seconds * 2
    _global_deadline = time.monotonic() + _GLOBAL_TIMEOUT
    client.start_reader(
        silent_timeout=silent_timeout,
        global_deadline=_global_deadline,
    )

    try:
        init_result, init_err = client.request("initialize", {
            "protocolVersion": 1,
            "clientInfo": {"name": "grape-agent", "version": "0.1.0"},
            "clientCapabilities": {},
        }, timeout=100)
        if init_err:
            error_events.append(f"initialize failed: {init_err}")
            yield ("done", _done_result(-1, "", session_id, error_events, ""))
            return

        log.info(f"{label}hermes ACP initialized")

        yield ("step_start", "Step 1 started (session: ACP)")
        cwd_arg = cwd if cwd else "."
        if session_mode == "resume" and session_id:
            result, err = client.request("session/resume", {
                "cwd": cwd_arg, "sessionId": session_id, "mcpServers": [],
            }, timeout=100)
            if err:
                log.warning(f"{label}hermes ACP resume {session_id[:12]}... failed: {err}, creating new")
                result, err = client.request("session/new", {
                    "cwd": cwd_arg, "mcpServers": [],
                }, timeout=100)
            else:
                _check_sid = _extract_session_id(result)
                if not _check_sid:
                    log.warning(f"{label}hermes ACP resume returned no session ID "
                                f"(session missing/expired), creating new")
                    result, err = client.request("session/new", {
                        "cwd": cwd_arg, "mcpServers": [],
                    }, timeout=100)
        else:
            result, err = client.request("session/new", {
                "cwd": cwd_arg, "mcpServers": [],
            }, timeout=100)
        if err:
            error_events.append(_format_session_error("session/new", err))
            yield ("done", _done_result(-1, "", session_id, error_events, ""))
            return
        new_session_id = _extract_session_id(result) or session_id
        log.info(f"{label}hermes ACP session: {new_session_id[:12]}...")

        client.clear_pending()

        _prompt_id = client.next_id()
        _prompt_evt = client.register_pending(_prompt_id)
        client.set_prompt_req_id(_prompt_id)

        def _send_prompt(_pid=_prompt_id, _sp=prompt):
            msg = {"jsonrpc": "2.0", "id": _pid, "method": "session/prompt",
                   "params": {"sessionId": new_session_id,
                              "prompt": [{"type": "text", "text": _sp}]}}
            try:
                client.write_line((json.dumps(msg) + "\n").encode("utf-8"))
            except Exception as e:
                error_events.append(f"send prompt: {e}")
                prompt_done.set()

        prompt_thread = threading.Thread(target=_send_prompt, daemon=True)
        prompt_thread.start()

        _last_activity = time.time()
        _global_start = time.time()
        _last_event_type = ""
        _stderr_fp = None
        _stderr_fp_ts = time.time()
        _fp_poll_ts = 0.0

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

            if prompt_done.is_set():
                break

            if client.is_reader_done() and not prompt_done.is_set():
                if collected_text:
                    log.warning(f"{label}hermes ACP reader EOF with {len(collected_text)} text chunks, hermes exited unexpectedly")
                    prompt_result["stopReason"] = "error"
                    error_events.append("hermes exited unexpectedly with partial output (reader EOF before PromptResponse)")
                    break
                error_events.append("hermes process exited before prompt completed")
                try:
                    if hasattr(transport, '_tail_stderr'):
                        _stderr_tail = transport._tail_stderr()
                        if _stderr_tail:
                            error_events.append(f"stderr: {_stderr_tail[:500]}")
                            log.warning(f"{label}hermes process exited, stderr: {_stderr_tail[:500]}")
                    else:
                        log.debug(f"{label}transport has no _tail_stderr (bwrap path), no stderr diagnostics")
                except Exception:
                    pass
                break

            _now_fp = time.time()
            if _now_fp - _fp_poll_ts >= 10:
                _fp_poll_ts = _now_fp
                _fn_fp = getattr(transport, "_tail_stderr", None)
                if _fn_fp:
                    try:
                        _fp_cur = (_fn_fp(300) or "")[-150:]
                        if _fp_cur != _stderr_fp:
                            _stderr_fp = _fp_cur
                            _stderr_fp_ts = _now_fp
                    except Exception:
                        pass
            elapsed_silent = time.time() - _last_activity
            if _last_event_type == "text" and elapsed_silent > text_idle_timeout:
                log.info(f"{label}hermes ACP silent {elapsed_silent:.0f}s after text, assuming done (response lost)")
                prompt_result["stopReason"] = "end_turn"
                break
            if elapsed_silent > tool_idle_timeout and (time.time() - _stderr_fp_ts) > tool_idle_timeout:
                if elapsed_silent > tool_idle_timeout:
                    log.info(f"{label}hermes ACP events silent {elapsed_silent:.0f}s but stderr "
                             f"active {time.time() - _stderr_fp_ts:.0f}s ago, agent alive, keep waiting")
                _stderr_tail = ""
                _stdout_tail = ""
                _tail_fn = getattr(transport, '_tail_stderr', None)
                if _tail_fn:
                    try:
                        _stderr_tail = _tail_fn(3000) or ""
                    except Exception as _e:
                        _stderr_tail = f"(read stderr failed: {_e})"
                _read_fn = getattr(transport, 'sandbox', None)
                if _read_fn:
                    try:
                        _out_path = getattr(transport, 'out_path', '')
                        if _out_path and hasattr(_read_fn, 'read_file_bytes'):
                            _data = _read_fn.read_file_bytes(_out_path)
                            _text = _data.decode("utf-8", errors="replace") if isinstance(_data, bytes) else str(_data)
                            _stdout_tail = _text[-3000:]
                    except Exception as _e:
                        _stdout_tail = f"(read stdout failed: {_e})"
                _diag = f"hermes ACP silent {elapsed_silent:.0f}s, timeout\n--- stderr (last 3000) ---\n{_stderr_tail}\n--- stdout (last 3000) ---\n{_stdout_tail}"
                log.warning(f"{label}{_diag[:500]}")
                yield ("text", f"[diagnostic] {_diag}")
                yield ("error", f"silent timeout {elapsed_silent:.0f}s; stderr: {_stderr_tail[:300]}")
                prompt_result["stopReason"] = "timeout"
                prompt_result["errors"] = [f"silent timeout {elapsed_silent:.0f}s; stderr: {_stderr_tail[:300]}"]
                break

            if time.time() - _global_start > _GLOBAL_TIMEOUT:
                log.warning(f"{label}hermes ACP global timeout ({_GLOBAL_TIMEOUT}s) exceeded")
                prompt_result["stopReason"] = "timeout"
                break

            time.sleep(0.05)

        _flush_text()
        _flush_thinking()

        stop_reason = prompt_result.get("stopReason", "")
        log.info(f"{label}hermes ACP done: stopReason={stop_reason}")

        _pending_prompt_errors = _consume_pending_prompt_errors(client, label)
        if stop_reason == "error":
            for _pe in _prompt_error_events(prompt_result, _pending_prompt_errors):
                if _pe not in error_events:
                    error_events.append(_pe)
        elif _pending_prompt_errors:
            log.warning(f"{label}hermes ACP prompt errors arrived without error stop: "
                        f"{_pending_prompt_errors[:2]}")

        _gateway_frames = _gateway_recovery_if_disconnect(
            client, new_session_id, cwd_arg, probe, prompt_result, error_events,
            stop_reason, transport=transport,
            budget_left=_GLOBAL_TIMEOUT - (time.time() - _global_start),
            label=label)

        _usage_rec = _extract_prompt_usage(prompt_result.get("result"))
        if _usage_rec is not None:
            log.info(f"{label}hermes ACP prompt usage: {json.dumps(_usage_rec, ensure_ascii=False)}")
            yield ("usage", _usage_rec)

        yield ("step_finish", f"Step 1 done (stopReason={stop_reason})")

        with queue_lock:
            if event_queue:
                for et, data in event_queue[:]:
                    yield (et, data)
                event_queue.clear()

        if stop_reason == "end_turn" and not error_events:
            exit_code = 0
        elif stop_reason == "timeout":
            exit_code = -1
        elif stop_reason == "error":
            exit_code = -1
        elif error_events:
            exit_code = -1
        else:
            exit_code = 0

        full_text = "\n".join(collected_text)

        yield ("done", {
            "exit_code": exit_code,
            "text": full_text,
            "oc_session_id": new_session_id,
            "errors": error_events,
            "self_reported_error": stop_reason == "error",
            "error_frames": _gateway_frames,
        })

    except Exception as e:
        log.error(f"{label}hermes ACP exception: {e}", exc_info=True)
        error_events.append(str(e))
        yield ("done", {
            "exit_code": -1, "text": "\n".join(collected_text),
            "oc_session_id": new_session_id,
            "errors": error_events,
        })
    finally:
        client.close()
