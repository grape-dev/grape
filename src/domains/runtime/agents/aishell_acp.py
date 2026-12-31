from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from typing import Generator

log = logging.getLogger(__name__)

from src.domains.runtime.agents.acp_client import _ACPSimpleClient
from src.domains.runtime.engine.child_process_ownership import (
    spawn_popen,
    release_popen,
)
from src.domains.runtime.agents.hwcloud_acp import (
    _done_result,
    _extract_session_id,
    _global_timeout_for,
    _normalize_update_type,
)
from src.domains.runtime.engine.session_guard import format_session_error as _format_session_error
from src.domains.runtime.agents.acp_tool_names import (
    UNKNOWN_TOOL,
    _tool_name_from_title,
    resolve_tool_name,
    tool_name_from_call_id,
)

from .sandbox import env_policy

_TRIAL_MODEL_VALUE = '["aishell","trial"]'


class AishellDshACPBackend:

    name = "aishell-dsh"
    binary = "aishell"
    prompt_via_stdin = False

    task_env_file_channel = True

    scrubs_parent_env = True
    auth_file_channel = True

    def acp_backend(self):
        return self

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        return ["acp"]

    def prepare_env(self, env: dict, cwd: str = "",
                    task_env: "dict | None" = None) -> "str | None":
        if task_env or env.get("TASK_TMPDIR") or env.get("SESSION_DIR"):
            try:
                from src.domains.runtime.engine.task_env_file import apply_task_env_channel
                apply_task_env_channel(env, cwd, task_env or {})
            except Exception as _texc:
                log.warning("prepare_env: task env file channel failed for cwd=%s: %s "
                            "(fallback to env)", cwd, _texc)
                env.update(task_env or {})

        sess_tok = env.get("GRAPE_SESSION_TOKEN", "")
        if not sess_tok:
            return None
        try:
            import secrets as _secrets
            import tempfile
            if cwd:
                os.makedirs(cwd, exist_ok=True)
                auth_path = os.path.join(cwd, f".grape-sess-{_secrets.token_hex(4)}.tok")
                fd = os.open(auth_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as _f:
                    _f.write(sess_tok)
                from src.domains.runtime.engine.task_env_file import register_git_exclude
                register_git_exclude(cwd, [".grape-sess-*.tok"])
            else:
                fd, auth_path = tempfile.mkstemp(prefix=".grape-sess-", suffix=".tok")
                os.write(fd, sess_tok.encode("utf-8"))
                os.close(fd)
                os.chmod(auth_path, 0o600)
            env["GRAPE_AUTH_FILE"] = auth_path
            return auth_path
        except Exception:
            return None

    def get_env(self, account: str = "", user_id: int = 0) -> dict:
        env = os.environ.copy()
        try:
            from src.kernel.config import SKILLS_DIR
            env["DEVOPS_SKILLS_DIR"] = SKILLS_DIR
        except Exception:
            pass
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
        from src.domains.runtime.engine.os_adapter import find_cli as _find_cli

        agent_cmd = _find_cli(self.binary) or shutil.which(self.binary + ".cmd")
        if not agent_cmd:
            log.error(f"{label}aishell-dsh ACP CLI not found in PATH")
            yield ("done", {
                "exit_code": -1, "text": "", "oc_session_id": session_id,
                "errors": ["aishell-dsh engine not available: aishell CLI not found in PATH"],
                "stderr": "",
            })
            return

        proc_env = dict(env) if env else os.environ.copy()

        log.info(f"{label}aishell-dsh ACP starting: cwd={cwd}")

        _popen_kwargs = {}
        if hasattr(os, "getpgid"):
            _popen_kwargs["start_new_session"] = True

        proc_env = env_policy.build_agent_env(proc_env)

        proc = spawn_popen(
            [agent_cmd, "acp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=cwd or ".", env=proc_env, bufsize=0, **_popen_kwargs,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        try:
            from src.domains.runtime.agents.executor import _track_proc, _untrack_proc, _safe_terminate
        except ImportError:
            _track_proc = _untrack_proc = lambda p: None
            _safe_terminate = lambda p, l: None

        from src.domains.runtime.engine.resource_stack import TaskResourceStack
        _res = TaskResourceStack(task_id="", cwd=cwd)
        _res.track_proc(proc)

        collected_text = []
        new_session_id = session_id
        error_events = []

        client = _AishellACPClient(
            stdin=proc.stdin,
            stdout=proc.stdout,
            label=label,
            workspace_root=cwd,
            task_id=(env or {}).get("GRAPE_TASK_ID") or session_id,
        )

        event_queue: list[tuple[str, object]] = []
        queue_lock = threading.Lock()
        reader_done = threading.Event()
        prompt_done = threading.Event()
        prompt_result: dict = {}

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

        def _enqueue(et, data):
            with queue_lock:
                event_queue.append((et, data))

        def _on_message(msg_type: str, content):
            if msg_type == "text":
                _text_buf.append(content)
                if "\n" in content or sum(len(s) for s in _text_buf) >= _BUF_MAX:
                    _flush_text()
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
            elif msg_type == "usage":
                _flush_text()
                _enqueue("usage", content)

        client.on_message = _on_message
        client.on_prompt_done = lambda result: (
            prompt_result.update(result),
            prompt_done.set(),
        )
        client.on_prompt_error = lambda err: (
            error_events.append(err),
            prompt_done.set(),
        )

        import sys as _sys
        _is_win = _sys.platform == "win32"
        import select as _select
        _fd = proc.stdout.fileno()
        if not _is_win:
            import fcntl as _fcntl
            _fl = _fcntl.fcntl(_fd, _fcntl.F_GETFL)
            _fcntl.fcntl(_fd, _fcntl.F_SETFL, _fl | os.O_NONBLOCK)

        _read_buf = b""

        def _feed(chunk: bytes):
            nonlocal _read_buf
            _read_buf += chunk
            while b"\n" in _read_buf:
                line, _read_buf = _read_buf.split(b"\n", 1)
                line_str = line.decode("utf-8", errors="replace").strip()
                if not line_str:
                    continue
                try:
                    client.handle_line(line_str)
                except Exception as e:
                    log.warning(f"{label}aishell-dsh ACP handle_line error: {e}")

        def _reader():
            nonlocal _read_buf
            try:
                if _is_win:
                    while True:
                        chunk = proc.stdout.readline()
                        if not chunk:
                            break
                        _feed(chunk)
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
                        _feed(chunk)
            except Exception as e:
                log.warning(f"{label}aishell-dsh ACP reader exception: {e}")
            finally:
                reader_done.set()
                log.info(f"{label}aishell-dsh ACP reader EOF")

        reader_thread = threading.Thread(target=_reader, daemon=True)
        reader_thread.start()
        _track_proc(proc)

        _stderr_chunks = []

        def _stderr_reader():
            try:
                while True:
                    chunk = proc.stderr.read(4096)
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

            log.info(f"{label}aishell-dsh ACP initialized")

            yield ("step_start", "Step 1 started (session: ACP)")
            new_session_id = ""
            if session_id:
                result, err = client.request("session/resume", {
                    "sessionId": session_id,
                    "cwd": cwd if cwd else ".",
                }, timeout=100)
                if not err:
                    new_session_id = session_id
                    log.info(f"{label}aishell-dsh ACP session resumed: {new_session_id[:24]}...")
                else:
                    log.warning(f"{label}aishell-dsh ACP resume failed: {err} — falling back to session/new")
            if not new_session_id:
                result, err = client.request("session/new", {
                    "cwd": cwd if cwd else ".",
                    "mcpServers": [],
                }, timeout=100)
                if err:
                    error_events.append(_format_session_error("session/new", err))
                    yield ("done", _done_result(-1, "", session_id, error_events, ""))
                    return
                new_session_id = _extract_session_id(result) or ""
                log.info(f"{label}aishell-dsh ACP session: {new_session_id[:24]}...")

            _resumed = bool(session_id) and new_session_id == session_id
            model_value = "" if _resumed else (
                (env or {}).get("AISHELL_DSH_MODEL") or _select_model_option(result))
            if model_value:
                set_res, set_err = client.request("session/set_config_option", {
                    "sessionId": new_session_id,
                    "configId": "model",
                    "value": model_value,
                }, timeout=30)
                if set_err:
                    error_events.append(f"set_config_option(model) failed: {set_err}")
                    yield ("done", _done_result(-1, "", session_id, error_events, ""))
                    return
                log.info(f"{label}aishell-dsh ACP model set: {model_value[:60]}")

            with client._lock:
                _prompt_id = client._next_id
                client._next_id += 1
            with client._lock:
                client._pending[_prompt_id] = threading.Event()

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

            threading.Thread(target=_send_prompt, daemon=True).start()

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
                    events = event_queue[:]
                    event_queue.clear()
                if events:
                    _last_activity = time.time()
                    for et, data in events:
                        _last_event_type = et
                        yield (et, data)

                if prompt_done.is_set():
                    break

                if reader_done.is_set():
                    if collected_text:
                        log.info(f"{label}aishell-dsh ACP reader EOF with text, assuming done")
                        prompt_result["stopReason"] = "end_turn"
                        break
                    error_events.append("aishell-dsh process exited before prompt completed")
                    break

                elapsed_silent = time.time() - _last_activity
                if _last_event_type == "text" and elapsed_silent > _TEXT_SILENT_TIMEOUT:
                    log.info(f"{label}aishell-dsh ACP silent after text, assuming done")
                    prompt_result["stopReason"] = "end_turn"
                    break
                if elapsed_silent > _SILENT_TIMEOUT:
                    log.warning(f"{label}aishell-dsh ACP silent {elapsed_silent:.0f}s, timeout")
                    prompt_result["stopReason"] = "timeout"
                    _timeout_secs = _SILENT_TIMEOUT
                    break
                if time.time() - _global_start > _GLOBAL_TIMEOUT:
                    log.warning(f"{label}aishell-dsh ACP global timeout ({_GLOBAL_TIMEOUT:.0f}s)")
                    prompt_result["stopReason"] = "timeout"
                    _timeout_secs = _GLOBAL_TIMEOUT
                    break

                time.sleep(0.05)

            _flush_text()
            _flush_thinking()

            stop_reason = prompt_result.get("stopReason", "")
            log.info(f"{label}aishell-dsh ACP done: stopReason={stop_reason}")

            if stop_reason == "timeout" and not error_events:
                from src.domains.runtime.agents.failure_attribution import timeout_error_text
                error_events.append(timeout_error_text(
                    _timeout_secs if _timeout_secs is not None else _GLOBAL_TIMEOUT,
                    "aishell-dsh ACP stopReason=timeout"))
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

            if new_session_id:
                _cres, _cerr = client.request("session/close", {"sessionId": new_session_id}, timeout=15)
                if _cerr:
                    log.warning(f"{label}aishell-dsh ACP session/close best-effort failed: {_cerr}")

            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _safe_terminate(proc, f"{label}aishell-dsh ACP")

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
            elif stop_reason in ("timeout", "error"):
                exit_code = -1
            elif error_events:
                exit_code = proc.returncode if proc.returncode is not None else -1
            else:
                exit_code = 0

            yield ("done", {
                "exit_code": exit_code,
                "text": "\n".join(collected_text),
                "oc_session_id": new_session_id,
                "errors": error_events,
                "stderr": stderr_output[:500],
                "backend": "aishell-dsh",
            })

        except Exception as e:
            log.error(f"{label}aishell-dsh ACP exception: {e}", exc_info=True)
            error_events.append(str(e))
            yield ("done", {
                "exit_code": -1, "text": "\n".join(collected_text),
                "oc_session_id": new_session_id,
                "errors": error_events, "stderr": "",
            })
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            if proc.poll() is None:
                _safe_terminate(proc, f"{label}aishell-dsh ACP")
            release_popen(proc)
            _res.dispose(kill_procs=False)


def aishell_dsh_capable(cli_path: str) -> bool:
    if not cli_path:
        return False

    def _judge(returncode: int, out: str, tail: str) -> tuple[bool, str]:
        if returncode != 0:
            return False, f"exit={returncode}" + (f": {tail}" if tail else "")
        if "agent client protocol" not in out:
            return False, "no ACP signature in output" + (f": {tail}" if tail else "")
        return True, ""

    from src.domains.runtime.agents.cli_capability_probe import run_capability_probe
    return run_capability_probe(
        cli_path, ["acp", "--help"], _judge, "aishell-dsh",
        cache=aishell_dsh_capable._cache, warned=aishell_dsh_capable._warned,
    )


aishell_dsh_capable._cache = {}
aishell_dsh_capable._warned = set()


def _select_model_option(session_new_result) -> str:
    try:
        opts = (session_new_result or {}).get("configOptions") or []
    except Exception:
        return ""
    for o in opts:
        if not isinstance(o, dict) or o.get("id") != "model":
            continue
        cur = o.get("currentValue", "")
        if cur and cur != _TRIAL_MODEL_VALUE:
            return ""
        flat = []
        for g in (o.get("options") or []):
            if isinstance(g, dict):
                for item in (g.get("options") or []):
                    if isinstance(item, dict) and item.get("value"):
                        flat.append(item["value"])
        for v in flat:
            if v != _TRIAL_MODEL_VALUE:
                return v
        return ""
    return ""


class _AishellACPClient(_ACPSimpleClient):

    def _fs_read_text_file(self, raw: dict, req_id):
        self._serve_fs_read_text_file(raw.get("params") or {}, req_id)

    def _fs_write_text_file(self, raw: dict, req_id):
        self._serve_fs_write_text_file(raw.get("params") or {}, req_id)

    def _handle_notification(self, raw: dict):
        method = raw.get("method", "")
        if method not in ("session/update", "session/notification"):
            return
        if not isinstance(raw.get("params"), dict):
            return
        update = raw["params"].get("update", raw["params"])
        if not isinstance(update, dict):
            return

        update_type = update.get("sessionUpdate", update.get("type", ""))
        update_type_norm = _normalize_update_type(update_type)
        if not update_type_norm:
            if len(update) == 1:
                key = list(update.keys())[0]
                update_type_norm = _normalize_update_type(key)
                update = update[key] if isinstance(update.get(key), dict) else update
            if not update_type_norm:
                return

        if update_type_norm == "usage_update":
            _u = update.get("used")
            _z = update.get("size")
            if _u is None or _z is None:
                _c = update.get("content") if isinstance(update.get("content"), dict) else {}
                _u = _u if _u is not None else _c.get("used")
                _z = _z if _z is not None else _c.get("size")
            try:
                _u_f, _z_f = float(_u), float(_z)
                _pct = f" ({_u_f / _z_f * 100:.0f}%)" if _z_f else ""
                self.on_message("usage", f"context usage {_u_f:.0f} / {_z_f:.0f} tokens{_pct}")
            except (TypeError, ValueError, ZeroDivisionError):
                pass
            return

        if update_type_norm == "agent_message_chunk":
            text = update.get("content", {}).get("text", "")
            if text:
                self.on_message("text", text)
        elif update_type_norm == "agent_thought_chunk":
            text = update.get("content", {}).get("text", "")
            if text:
                self.on_message("thinking", text)
        elif update_type_norm == "tool_call":
            tool_call_id = update.get("toolCallId", "")
            title = update.get("title", "")
            name = update.get("name", "")
            raw_input = update.get("rawInput") or update.get("input") or {}
            tool_name = _tool_name_from_title(title) or name
            if tool_name:
                self._tool_name_cache.remember(tool_call_id, tool_name)
                self.on_message("tool_use", {"tool": tool_name, "input": raw_input,
                                             "tool_call_id": tool_call_id})
                if tool_call_id:
                    self._tool_use_ids.add(tool_call_id)
        elif update_type_norm == "tool_call_update":
            tool_call_id = update.get("toolCallId", "")
            status = update.get("status", "")
            title = update.get("title", update.get("name", ""))
            tool_name = resolve_tool_name(
                self._tool_name_cache.lookup(tool_call_id), title, tool_call_id)
            if status in ("completed", "failed"):
                if (tool_call_id and tool_call_id not in self._tool_use_ids
                        and tool_name_from_call_id(tool_call_id)):
                    self.on_message("tool_use", {
                        "tool": tool_name,
                        "input": (update.get("rawInput") or update.get("input")
                                  or update.get("parameters") or {}),
                        "tool_call_id": tool_call_id,
                    })
                    self._tool_use_ids.add(tool_call_id)
                if tool_name != UNKNOWN_TOOL:
                    self._tool_name_cache.remember(tool_call_id, tool_name)
                self.on_message("tool_finish", {
                    "text": f"Tool {tool_name} {status}",
                    "tool": tool_name,
                    "tool_call_id": tool_call_id,
                })
                output_text = _extract_tool_output(update)
                if output_text:
                    self.on_message("tool_result", {
                        "text": output_text, "tool": tool_name,
                        "tool_call_id": tool_call_id})


def _extract_tool_output(update: dict) -> str:
    output = update.get("rawOutput") or update.get("output")
    if output:
        return output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)[:500]
    blocks = update.get("content")
    if isinstance(blocks, list):
        parts = []
        for b in blocks:
            if isinstance(b, dict):
                inner = b.get("content")
                if isinstance(inner, dict) and inner.get("type") == "text":
                    parts.append(inner.get("text", ""))
                elif isinstance(b, dict) and b.get("type") == "text":
                    parts.append(b.get("text", ""))
        if parts:
            return "\n".join(parts)[:500]
    return ""
