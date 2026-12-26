import hashlib
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .credentials import redact
from .errors import CallTimeout, TransportError

FALLBACK_REMOVAL_THRESHOLD = 3
HALF_OPEN_PROBE_SLOTS = 1
SCRIPT_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def kill_process_group(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def params_to_cli_flags(params: dict | None) -> list:
    flags = []
    for k, v in (params or {}).items():
        if v is None:
            continue
        if v is True:
            flags.append(f"--{k}")
        elif v is False:
            continue
        elif isinstance(v, (list, tuple)):
            for item in v:
                flags += [f"--{k}", str(item)]
        else:
            flags += [f"--{k}", str(v)]
    return flags


def _resolve_command(adapter, venv_dir) -> str:
    command = adapter["command"]
    if venv_dir:
        from .venv import venv_bin_command
        resolved = venv_bin_command(venv_dir, command)
        if resolved:
            command = resolved
    return command


CHILD_ENV_ALLOWLIST = ("PATH", "LANG", "LC_ALL")


def _isolated_dir(prefix: str, identity: str) -> str:
    digest = hashlib.sha256(identity.encode("utf-8", "replace")).hexdigest()[:16]
    path = Path(tempfile.gettempdir()) / prefix / digest
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def _child_env(inject_env=None, venv_dir=None) -> dict:
    env = {key: os.environ[key] for key in CHILD_ENV_ALLOWLIST if key in os.environ}
    if not env.get("PATH"):
        env["PATH"] = os.defpath
    identity = str(venv_dir or "default")
    try:
        env["HOME"] = _isolated_dir("grape-plugin-home", identity)
        env["TMPDIR"] = _isolated_dir("grape-plugin-tmp", identity)
    except OSError:
        for key in ("HOME", "TMPDIR"):
            if key in os.environ:
                env[key] = os.environ[key]
    for key, value in (inject_env or {}).items():
        if value is not None:
            env[str(key)] = str(value)
    if venv_dir:
        from .venv import venv_bin_dir
        bin_dir = venv_bin_dir(venv_dir)
        if bin_dir:
            env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    from src.kernel.security_audit import strip_keyring_local_admin_env
    return strip_keyring_local_admin_env(env)


def _initialize_request() -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "grape-plugin-runner", "version": "1.0.0"},
    }}


def _extract_text(result: dict) -> str:
    content = result.get("content") or []
    if content and isinstance(content[0], dict) and content[0].get("text") is not None:
        return content[0]["text"]
    return json.dumps(result, ensure_ascii=False)


def call_cli(adapter, params, *, inject_env=None, inject_argv=None, timeout_seconds=None,
             workdir=None, venv_dir=None):
    command = _resolve_command(adapter, venv_dir)
    args = list(adapter.get("args") or [])
    argv = [command] + args + params_to_cli_flags(params) + list(inject_argv or [])
    proc = subprocess.Popen(
        argv,
        env=_child_env(inject_env, venv_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=workdir or None,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        kill_process_group(proc)
        raise CallTimeout(f"cli 调用超时终止（>{timeout_seconds}s）") from None
    return proc.returncode, out, err


def call_http(adapter, params, *, inject_headers=None, inject_query=None,
              timeout_seconds=None):
    import requests

    method = str((adapter.get("method") or "GET")).upper()
    query = {**(inject_query or {})}
    try:
        if method == "GET":
            query.update(params or {})
            resp = requests.get(
                adapter["url"],
                params=query,
                headers=inject_headers or {},
                timeout=timeout_seconds,
            )
        else:
            resp = requests.request(
                method,
                adapter["url"],
                params=query,
                json=params or {},
                headers=inject_headers or {},
                timeout=timeout_seconds,
            )
    except requests.Timeout as e:
        raise CallTimeout(str(e)) from e
    except requests.RequestException as e:
        raise TransportError(f"HTTP 请求失败: {e}") from e
    err = None if resp.ok else f"HTTP {resp.status_code}"
    return resp.status_code, resp.text, err


def call_mcp_stdio(adapter, params, *, command_name, inject_env=None, timeout_seconds=None,
                   workdir=None, venv_dir=None):
    command = _resolve_command(adapter, venv_dir)
    args = list(adapter.get("args") or [])
    deadline = time.monotonic() + timeout_seconds if timeout_seconds else None
    proc = subprocess.Popen(
        [command] + args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_child_env(inject_env, venv_dir),
        cwd=workdir or None,
        start_new_session=True,
    )

    def send(obj):
        try:
            proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
            proc.stdin.flush()
        except OSError as e:
            raise TransportError(f"mcp-stdio 会话中断（写入失败）: {e}") from e

    def recv():
        return _recv_json(proc, deadline, timeout_seconds,
                          redact_secrets=list((inject_env or {}).values()))

    result_text, error = None, None
    try:
        send(_initialize_request())
        recv()
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": command_name,
            "arguments": params or {},
        }})
        resp = recv()
        if "error" in resp:
            error = f"MCP error: {resp['error'].get('message')}"
        else:
            result_text = _extract_text(resp.get("result") or {})
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            kill_process_group(proc)
    return proc.returncode, result_text, error


def _recv_json(proc, deadline, timeout_seconds, redact_secrets=()):
    fd = proc.stdout.fileno()
    sel = selectors.DefaultSelector()
    sel.register(fd, selectors.EVENT_READ)
    buf = bytearray()
    try:
        while b"\n" not in buf:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                kill_process_group(proc)
                raise CallTimeout(f"mcp-stdio 调用超时终止（>{timeout_seconds}s 墙钟）")
            if not sel.select(timeout=remaining):
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                kill_process_group(proc)
                tail = b""
                try:
                    tail = (proc.stderr.read() or b"")[-2000:]
                except Exception:
                    pass
                raise TransportError(
                    "mcp-stdio 服务器提前退出: "
                    + redact(tail.decode("utf-8", "replace"), redact_secrets)
                )
            buf += chunk
    finally:
        sel.close()
    line = bytes(buf).split(b"\n", 1)[0]
    try:
        return json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise TransportError(f"mcp-stdio 响应非法 JSON: {e}") from e


def call_mcp_remote(adapter, params, *, command_name, inject_headers=None, timeout_seconds=None):
    import requests

    url = adapter["url"]
    headers = {"Accept": "application/json", "Content-Type": "application/json",
               **(inject_headers or {})}
    deadline = time.monotonic() + timeout_seconds if timeout_seconds else None

    def remaining():
        if deadline is None:
            return None
        left = deadline - time.monotonic()
        return left if left > 0 else 0.001

    with requests.Session() as session:
        try:
            resp = session.post(
                url,
                json=_initialize_request(),
                headers=headers,
                timeout=remaining(),
            )
            if not resp.ok:
                raise TransportError(
                    f"mcp-remote initialize 失败: HTTP {resp.status_code}"
                )
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                headers["Mcp-Session-Id"] = sid
            resp2 = session.post(
                url,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                    "name": command_name,
                    "arguments": params or {},
                }},
                headers=headers,
                timeout=remaining(),
            )
            try:
                body = resp2.json()
            except ValueError as e:
                raise TransportError(
                    f"mcp-remote 响应非法 JSON: HTTP {resp2.status_code}: {e}"
                ) from e
        except requests.Timeout as e:
            raise CallTimeout(f"mcp-remote 调用超时终止（>{timeout_seconds}s 墙钟）") from e
        except requests.RequestException as e:
            raise TransportError(f"mcp-remote 请求失败: {e}") from e
        if "error" in body:
            return resp2.status_code, None, f"MCP error: {body['error'].get('message')}"
        return resp2.status_code, _extract_text(body.get("result") or {}), None



def script_path_allowed(script) -> bool:
    if not isinstance(script, str) or not script:
        return False
    if script[0] in "/\\" or "\\" in script:
        return False
    if len(script) >= 2 and script[1] == ":":
        return False
    return all(SCRIPT_SEGMENT_RE.fullmatch(p) for p in script.split("/"))


def resolve_script_path(script, plugin_dir) -> Path:
    if not plugin_dir:
        raise TransportError("script 通道需要插件目录（plugin_dir）以解析脚本白名单")
    if not script_path_allowed(script):
        raise TransportError(f"script 路径非法（须为插件目录内相对路径）: {script!r}")
    base = Path(plugin_dir).resolve()
    target = (base / script).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise TransportError(f"script 越出插件目录: {script!r}") from None
    if not target.is_file():
        raise TransportError(f"script 文件不存在: {script!r}")
    return target


def call_script(adapter, params, *, command_name=None, inject_env=None,
                timeout_seconds=None, workdir=None, plugin_dir=None):
    target = resolve_script_path(adapter.get("script"), plugin_dir)
    payload = json.dumps(
        {"command": command_name, "params": params or {}}, ensure_ascii=False
    )
    if target.suffix == ".py":
        argv = [sys.executable, str(target)]
    else:
        argv = [str(target)]
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_child_env(inject_env),
        cwd=workdir or str(target.parent),
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(input=payload, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        kill_process_group(proc)
        raise CallTimeout(f"script 调用超时终止（>{timeout_seconds}s）") from None
    return proc.returncode, out, err



def is_fallback_worthy(outcome: str, exit_code: int | None) -> bool:
    if outcome == "timeout":
        return True
    if outcome == "error" and exit_code is not None:
        return exit_code == 401 or 500 <= exit_code <= 599
    return False


def try_call_with_fallback(channels, call_one, *, health=None, on_fallback=None):
    first_failure = None
    for idx, adapter in enumerate(channels):
        t0 = time.monotonic()
        result = call_one(adapter)
        duration_ms = int((time.monotonic() - t0) * 1000)
        if result.outcome == "ok":
            if health is not None:
                health.record_success(adapter.get("id"))
            return result, adapter
        if first_failure is None:
            first_failure = result
        worthy = is_fallback_worthy(result.outcome, result.exit_code)
        if health is not None and worthy:
            health.record_failure(adapter.get("id"))
        if worthy and idx + 1 < len(channels):
            if on_fallback is not None:
                on_fallback(adapter, channels[idx + 1],
                            result.error or result.outcome, duration_ms)
            continue
        break
    return first_failure, (channels[0] if channels else None)


class ChannelHealth:

    def __init__(self, removal_threshold: int = FALLBACK_REMOVAL_THRESHOLD):
        if removal_threshold < 1:
            raise ValueError("removal_threshold 必须 >= 1")
        self._threshold = removal_threshold
        self._consecutive: dict = {}
        self._removed: set = set()
        self._lock = threading.Lock()

    def record_success(self, adapter_id) -> None:
        with self._lock:
            self._consecutive.pop(adapter_id, None)
            self._removed.discard(adapter_id)

    def record_failure(self, adapter_id) -> None:
        with self._lock:
            count = self._consecutive.get(adapter_id, 0) + 1
            self._consecutive[adapter_id] = count
            if count >= self._threshold:
                self._removed.add(adapter_id)

    def is_removed(self, adapter_id) -> bool:
        with self._lock:
            return adapter_id in self._removed

    def build_chain(self, channels) -> list:
        with self._lock:
            active = [a for a in channels if a.get("id") not in self._removed]
            removed = [a for a in channels if a.get("id") in self._removed]
        return active + removed[:HALF_OPEN_PROBE_SLOTS]
