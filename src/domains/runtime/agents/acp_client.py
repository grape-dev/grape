from __future__ import annotations

import json
import select as _select_mod
import threading
import time

from src.kernel.config import log
from src.domains.runtime.agents.acp_tool_names import (
    UNKNOWN_TOOL,
    ACPToolNameCache,
    _tool_name_from_title,
    resolve_tool_name,
    tool_name_from_call_id,
)
from src.domains.runtime.agents.policy.guard.command_rules import (
    extract_permission_context,
    select_permission_outcome,
)
from src.domains.runtime.agents.file_bytes import (
    FileByteMismatch,
    write_text_exact,
)
from src.domains.runtime.agents.workspace_read import read_workspace_file
from src.domains.runtime.agents.sandbox.backends.api import (
    TransportTimeout, TransportClosed, ACPTransport,
)
from src.domains.runtime.engine.transient_retry import data_without_private_keys


class PipeTransport:

    def __init__(self, stdin, stdout):
        self.stdin = stdin
        self.stdout = stdout
        self.buf = b""
        self._write_lock = threading.Lock()

    def write(self, data: bytes) -> None:
        with self._write_lock:
            self.stdin.write(data)
            self.stdin.flush()

    def readline(self, timeout: float = 30.0) -> str:
        import os as _os
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buf:
            if len(self.buf) > 10 * 1024 * 1024:
                raise TransportClosed("line exceeds 10MB")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TransportTimeout(f"readline timeout after {timeout}s silent")
            r, _, _ = _select_mod.select([self.stdout], [], [], remaining)
            if not r:
                raise TransportTimeout(f"readline timeout after {timeout}s silent")
            chunk = _os.read(self.stdout.fileno(), 65536)
            if not chunk:
                raise TransportClosed("stdout pipe closed")
            self.buf += chunk
            deadline = time.monotonic() + timeout
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode("utf-8") + "\n"

    def close(self) -> None:
        try:
            self.stdin.close()
        except Exception:
            pass
        try:
            self.stdout.close()
        except Exception:
            pass


_UPDATE_TYPE_MAP = {
    "agentmessagechunk": "agent_message_chunk",
    "agentthoughtchunk": "agent_thought_chunk",
    "toolcall": "tool_call",
    "toolcallupdate": "tool_call_update",
    "planupdate": "plan_update",
    "usageupdate": "usage_update",
    "turnend": "turn_end",
    "endturn": "turn_end",
}


def _normalize_update_type(t: str) -> str:
    key = t.lower().replace("_", "").replace("-", "")
    return _UPDATE_TYPE_MAP.get(key, "")


def _coerce_tool_output_text(output) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, dict):
        for key in ("result", "content", "text", "output"):
            value = output.get(key)
            if isinstance(value, str):
                return value
            if value is not None:
                return json.dumps(value, ensure_ascii=False)[:500]
    return json.dumps(output, ensure_ascii=False)[:500]


def _command_from_raw_input(raw) -> str:
    if isinstance(raw, dict):
        return str(raw.get("command") or raw.get("cmd") or "")
    if isinstance(raw, str):
        return raw
    return ""




class _ACPSimpleClient:

    def __init__(self, stdin=None, stdout=None, label="", on_message=None, on_prompt_done=None, on_prompt_error=None,
                 transport=None, workspace_root="", task_id: str = ""):
        self.transport = transport
        self.workspace_root = workspace_root or ""
        self.stdin = stdin
        self.stdout = stdout
        self.label = label
        self.task_id = task_id
        self.on_message = on_message or (lambda t, c: None)
        self.on_prompt_done = on_prompt_done or (lambda r: None)
        self.on_prompt_error = on_prompt_error or (lambda e: None)

        self._write_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, threading.Event] = {}
        self._pending_results: dict[int, any] = {}
        self._pending_errors: dict[int, str] = {}
        self._prompt_req_id: int = 0
        self._lock = threading.Lock()
        self._eof_error: str | None = None
        self._tool_name_cache = ACPToolNameCache()
        self._tool_use_ids: set[str] = set()
        self._tool_command_cache: dict[str, str] = {}
        self._reader_thread: threading.Thread | None = None
        self._running = False
        self._reader_done = threading.Event()


    def start_reader(self, silent_timeout: float = 60.0,
                     global_deadline: float | None = None):
        if not self.transport:
            raise RuntimeError("start_reader requires transport mode")

        def _reader():
            try:
                while self._running:
                    if global_deadline and time.monotonic() > global_deadline:
                        break
                    try:
                        line = self.transport.readline(timeout=silent_timeout)
                    except TransportTimeout:
                        if global_deadline and time.monotonic() < global_deadline:
                            continue
                        break
                    except TransportClosed:
                        break
                    line_str = line.strip()
                    if not line_str:
                        continue
                    try:
                        self.handle_line(line_str)
                    except Exception as e:
                        if self.label:
                            log.debug(f"[{self.label}] acp reader handle_line: {e}")
            finally:
                self._reader_done.set()

        self._running = True
        self._reader_thread = threading.Thread(target=_reader, daemon=True, name="acp-reader")
        self._reader_thread.start()

    def stop_reader(self):
        self._running = False
        self._reader_done.wait(timeout=5)

    def is_reader_done(self) -> bool:
        return self._reader_done.is_set()


    def next_id(self) -> int:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
        return req_id

    def register_pending(self, req_id: int) -> threading.Event:
        evt = threading.Event()
        with self._lock:
            self._pending[req_id] = evt
        return evt

    def clear_pending(self):
        with self._lock:
            for pid in list(self._pending.keys()):
                self._pending.pop(pid, None)

    def consume_pending_errors(self) -> list[str]:
        with self._lock:
            errors = list(self._pending_errors.values())
            self._pending_errors.clear()
        return errors

    def set_prompt_req_id(self, req_id: int):
        self._prompt_req_id = req_id

    @property
    def prompt_req_id(self) -> int:
        return self._prompt_req_id

    def register_prompt_pending(self, req_id: int, event: "threading.Event") -> None:
        with self._lock:
            self._pending[req_id] = event

    def notify_eof(self, reason: str = "agent process exited (stdout EOF)") -> None:
        with self._lock:
            if self._eof_error is None:
                self._eof_error = reason
            for req_id, evt in list(self._pending.items()):
                if req_id not in self._pending_errors:
                    self._pending_errors[req_id] = reason
                evt.set()

    def is_eof(self) -> bool:
        return self._eof_error is not None

    def close(self):
        try:
            self.stop_reader()
        except Exception:
            pass
        if self.transport is not None:
            try:
                self.transport.close()
            except Exception:
                pass
        else:
            for f in (self.stdin, self.stdout):
                try:
                    if f:
                        f.close()
                except Exception:
                    pass

    def write_line(self, data: bytes):
        with self._write_lock:
            if self.transport is not None:
                self.transport.write(data)
            else:
                self.stdin.write(data)
                self.stdin.flush()

    def _write_response(self, resp: dict):
        data = (json.dumps(resp) + "\n").encode("utf-8")
        try:
            self.write_line(data)
        except Exception as e:
            log.warning(f"{self.label}ACP write response error: {e}")

    def request(self, method: str, params: dict, timeout: float = 60) -> tuple[dict | None, str | None]:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            evt = threading.Event()
            self._pending[req_id] = evt

        msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        data = (json.dumps(msg) + "\n").encode("utf-8")
        try:
            self.write_line(data)
        except Exception as e:
            with self._lock:
                del self._pending[req_id]
            return None, f"write {method}: {e}"

        if self._eof_error is not None:
            with self._lock:
                self._pending.pop(req_id, None)
            return None, self._eof_error

        if evt.wait(timeout=timeout):
            with self._lock:
                result = self._pending_results.pop(req_id, None)
                error = self._pending_errors.pop(req_id, None)
                self._pending.pop(req_id, None)
            return result, error
        else:
            with self._lock:
                self._pending.pop(req_id, None)
            return None, f"{method} timeout after {timeout}s"


    def handle_line(self, line: str):
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            return

        if "id" in raw and ("result" in raw or "error" in raw):
            self._handle_response(raw)
            return

        if "id" in raw and "method" in raw:
            self._handle_agent_request(raw)
            return

        if "method" in raw and "id" not in raw:
            self._handle_notification(raw)
            return

    def _handle_response(self, raw: dict):
        req_id = raw["id"]
        with self._lock:
            evt = self._pending.get(req_id)

        if evt is None:
            return

        is_prompt_response = (req_id == self._prompt_req_id)

        if "error" in raw:
            err = raw["error"]
            if isinstance(err, dict):
                err_message = err.get("message", str(err))
                err_data = err.get("data")
                err_code = err.get("code")
            else:
                err_message, err_data, err_code = str(err), None, None
            err_msg = str(err_message)
            if err_data:
                err_msg += f" (data={data_without_private_keys(err_data)})"
            with self._lock:
                self._pending_errors[req_id] = err_msg
            if is_prompt_response:
                self.on_prompt_done({
                    "stopReason": "error",
                    "result": raw,
                    "error": {
                        "code": err_code,
                        "message": err_message,
                        "data": err_data,
                    },
                    "error_message": err_msg,
                    "errors": [f"prompt error: {err_msg}"],
                })
        else:
            result = raw.get("result")
            with self._lock:
                self._pending_results[req_id] = result
            if is_prompt_response:
                if isinstance(result, dict):
                    stop_reason = result.get("stopReason", "")
                    if stop_reason:
                        self.on_prompt_done({"stopReason": stop_reason, "result": result})
                    else:
                        log.info(f"{self.label}ACP prompt response without stopReason, treating as done (id={req_id})")
                        self.on_prompt_done({"stopReason": "end_turn", "result": result})
                else:
                    self.on_prompt_done({"stopReason": "end_turn", "result": result or {}})

        evt.set()

    def _handle_agent_request(self, raw: dict):
        method = raw.get("method", "")
        req_id = raw["id"]

        if method == "fs/read_text_file":
            self._fs_read_text_file(raw, req_id)
            return
        if method == "fs/write_text_file":
            self._fs_write_text_file(raw, req_id)
            return

        if method == "session/request_permission":
            params = raw.get("params", {})
            if not isinstance(params, dict):
                params = {}
            options = params.get("options", [])
            allowed, _reason = self._permission_policy_allows(params)
            outcome = select_permission_outcome(options, allow=allowed)
            resp = {
                "jsonrpc": "2.0", "id": req_id,
                "result": {"outcome": outcome},
            }
        else:
            resp = {
                "jsonrpc": "2.0", "id": req_id,
                "error": {"code": -32601, "message": f"method not found: {method}"},
            }

        self._write_response(resp)

    def _permission_policy_allows(self, params: dict) -> tuple[bool, str]:
        command, paths = extract_permission_context(params)
        task_id = self.task_id or str(params.get("sessionId") or "")
        try:
            from src.domains.runtime.agents.policy import ensure_policy_manager
            from src.domains.runtime.agents.policy.types import Decision
            result = ensure_policy_manager().check_runtime_action(
                command, paths=paths, task_id=task_id)
            return result.decision is not Decision.DENY, result.reason
        except Exception as e:
            log.warning(f"{self.label}ACP permission policy check failed (fail-closed): {e}")
            return False, f"policy check failed: {type(e).__name__}"

    def _fs_read_text_file(self, raw: dict, req_id):
        self._write_response({"jsonrpc": "2.0", "id": req_id,
                              "error": {"code": -32601, "message": "method not found: fs/read_text_file"}})

    def _fs_write_text_file(self, raw: dict, req_id):
        self._write_response({"jsonrpc": "2.0", "id": req_id,
                              "error": {"code": -32601, "message": "method not found: fs/write_text_file"}})

    def _serve_fs_read_text_file(self, params: dict, req_id):
        params = params or {}
        path = params.get("path") or ""
        try:
            info = read_workspace_file(
                path, workspace_root=getattr(self, "workspace_root", ""))
        except Exception as e:
            self._write_response({"jsonrpc": "2.0", "id": req_id,
                                  "error": {"code": -32000, "message": f"read {path}: {e}"}})
            return
        content = info["content"]
        line = params.get("line")
        limit = params.get("limit")
        if line is not None or limit is not None:
            lines = content.splitlines(keepends=True)
            try:
                start = max(int(line) - 1, 0) if line is not None else 0
            except (TypeError, ValueError):
                start = 0
            try:
                end = start + max(int(limit), 0) if limit is not None else len(lines)
            except (TypeError, ValueError):
                end = len(lines)
            content = "".join(lines[start:end])
        self._write_response({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": content,
                "_meta": {
                    "total_lines": info["total_lines"],
                    "file_size": info["file_size"],
                },
            },
        })

    def _serve_fs_write_text_file(self, params: dict, req_id):
        params = params or {}
        path = params.get("path") or ""
        content = params.get("content")
        if not isinstance(content, str):
            self._write_response({"jsonrpc": "2.0", "id": req_id,
                                  "error": {"code": -32602,
                                            "message": "fs/write_text_file requires string content"}})
            return
        try:
            receipt = write_text_exact(path, content)
        except FileByteMismatch as e:
            self._write_response({"jsonrpc": "2.0", "id": req_id,
                                  "error": {"code": -32000,
                                            "message": f"write {path}: {e}",
                                            "data": {
                                                "path": e.path,
                                                "expected_hash": e.expected_hash,
                                                "actual_hash": e.actual_hash,
                                                "expected_bytes": e.expected_bytes,
                                                "actual_bytes": e.actual_bytes,
                                                "foreign_event": e.foreign_event,
                                                "rolled_back": e.rolled_back,
                                                "rollback_error": e.rollback_error,
                                            }}})
            return
        except Exception as e:
            self._write_response({"jsonrpc": "2.0", "id": req_id,
                                  "error": {"code": -32000, "message": f"write {path}: {e}"}})
            return
        self._write_response({"jsonrpc": "2.0", "id": req_id,
                              "result": {"_meta": {"grape": {
                                  "bytesWritten": receipt.bytes_written,
                                  "change": receipt.change}}}})

    def _handle_notification(self, raw: dict):
        method = raw.get("method", "")
        if method not in ("session/update", "session/notification"):
            return

        params = raw.get("params", {})
        if not isinstance(params, dict):
            return
        update = params.get("update", params)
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

        if self._ignore_update(update_type_norm):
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
            _tid = update.get("toolCallId", "")
            _name = _tool_name_from_title(update.get("title", "")) or update.get("name", "")
            if _name:
                self._tool_name_cache.remember(_tid, _name)
            self._process_tool_call(update)
        elif update_type_norm == "tool_call_update":
            status = update.get("status", "")
            title = update.get("title", update.get("name", ""))
            tool_call_id = update.get("toolCallId", "")
            tool_name = resolve_tool_name(
                self._tool_name_cache.lookup(tool_call_id), title, tool_call_id)
            if status in ("completed", "failed"):
                if (tool_call_id and tool_call_id not in self._tool_use_ids
                        and tool_name_from_call_id(tool_call_id)):
                    self.on_message("tool_use", {"tool": tool_name,
                                                 "input": self._tool_input_from_update(update),
                                                 "tool_call_id": tool_call_id})
                    self._tool_use_ids.add(tool_call_id)
                if tool_name != UNKNOWN_TOOL:
                    self._tool_name_cache.remember(tool_call_id, tool_name)
                output = update.get("rawOutput") or update.get("output")
                output_text = ""
                extra = {}
                if output:
                    output_text = _coerce_tool_output_text(output)
                    output_text, extra = self._decorate_tool_output(output_text, update)
                finish = {
                    "text": f"Tool {tool_name} {status}",
                    "tool": tool_name,
                    "tool_call_id": tool_call_id,
                }
                if extra:
                    finish.update(extra)
                self.on_message("tool_finish", finish)
                if output_text:
                    self.on_message("tool_result", {
                        "text": output_text, "tool": tool_name,
                        "tool_call_id": tool_call_id})
        elif update_type_norm == "turn_end":
            stop_reason = update.get("stopReason", "")
            self.on_prompt_done({"stopReason": stop_reason, "result": update})
        else:
            self._process_extra_update(update_type_norm, update)


    def _ignore_update(self, update_type_norm: str) -> bool:
        return False

    def _process_tool_call(self, update: dict):
        tool_call_id = update.get("toolCallId", "")
        name = update.get("name", "")
        title = update.get("title", "")
        raw_input = update.get("rawInput") or update.get("input") or update.get("parameters") or {}
        _command = _command_from_raw_input(raw_input)
        if tool_call_id and _command:
            self._tool_command_cache[tool_call_id] = _command
        tool_name = _tool_name_from_title(title) or name
        if tool_name:
            self.on_message("tool_use", {"tool": tool_name, "input": raw_input,
                                         "tool_call_id": tool_call_id})
            if tool_call_id:
                self._tool_use_ids.add(tool_call_id)

    def _tool_input_from_update(self, update: dict) -> dict:
        return (update.get("rawInput") or update.get("input")
                or update.get("parameters") or {})

    def _decorate_tool_output(self, output_text: str, update: dict) -> tuple[str, dict]:
        return output_text, {}

    def _process_extra_update(self, update_type_norm: str, update: dict):
        return
