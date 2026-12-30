import hashlib
import http.client
import io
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
from urllib.parse import urlencode, urlsplit

from src.kernel import endpoint_guard_metrics as guard_metrics
from src.kernel.config import log
from src.kernel.endpoint_guard import (
    EndpointGuardError,
    PinnedTarget,
    open_pinned_connection,
    parse_allowed_hosts,
    resolve_pinned_target,
)
from src.kernel.env_values import env_flag_on
from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile

from .credentials import redact
from .errors import CallTimeout, TransportError

_ALLOW_PRIVATE_ENV = "PLUGIN_RUNNER_ALLOW_PRIVATE_ENDPOINT"
_ALLOWED_HOSTS_ENV = "PLUGIN_RUNNER_ALLOWED_HOSTS"
_LEGACY_ALLOWED_BASE_URLS_ENV = "PLUGIN_ALLOWED_BASE_URLS"


class _BodyTooLarge(TransportError):
    pass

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


def _allow_private_endpoint() -> bool:
    return env_flag_on(os.environ.get(_ALLOW_PRIVATE_ENV))


def _legacy_allowed_hosts() -> tuple[str, ...]:
    hosts: list[str] = []
    for item in os.environ.get(_LEGACY_ALLOWED_BASE_URLS_ENV, "").split(","):
        raw = item.strip()
        if not raw:
            continue
        try:
            parts = urlsplit(raw)
            host = parts.hostname or ""
        except ValueError:
            continue
        if parts.scheme.lower() in ("http", "https") and host:
            hosts.append(host)
    return parse_allowed_hosts(hosts)


def _allowed_hosts() -> tuple[str, ...]:
    hosts = list(parse_allowed_hosts(os.environ.get(_ALLOWED_HOSTS_ENV, "")))
    for host in _legacy_allowed_hosts():
        if host not in hosts:
            hosts.append(host)
    return tuple(hosts)


def _plugin_target(url: str, *, operation: str = "call_http", span=None) -> PinnedTarget:
    try:
        return resolve_pinned_target(
            url, allow_private=_allow_private_endpoint(),
            allowed_hosts=_allowed_hosts())
    except EndpointGuardError as e:
        guard_metrics.record("plugin_runner", operation, "blocked", e.code)
        if span is not None:
            span.set_attribute("guard.outcome", "blocked")
            span.set_attribute("guard.reason", e.code)
        log.warning(
            "plugin_runner: outbound blocked "
            f"feature=plugin_runner operation={operation} status={e.code}")
        raise TransportError(f"插件端点被拒绝: {e.code}") from e


def _encode_query(params) -> str:
    pairs = []
    for key, value in (params or {}).items():
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            for item in value:
                if item is not None:
                    pairs.append((str(key), str(item)))
        else:
            pairs.append((str(key), str(value)))
    return urlencode(pairs)


def _with_query(path: str, params) -> str:
    encoded = _encode_query(params)
    if not encoded:
        return path
    if path.endswith("?") or path.endswith("&"):
        sep = ""
    elif "?" in path:
        sep = "&"
    else:
        sep = "?"
    return path + sep + encoded


def _pinned_request(target: PinnedTarget, method: str, *, path: str,
                    headers=None, body=None, timeout=None, max_bytes=None):
    """Send a pinned request and return (status, headers, raw).

    3xx responses are not followed: the body is discarded without reading and
    an empty bytes payload is returned. When max_bytes is set, the body is read
    in io.DEFAULT_BUFFER_SIZE chunks and TransportError is raised once the
    accumulated size exceeds the limit.
    """
    conn = open_pinned_connection(target, timeout=timeout)
    try:
        hdrs = {str(k): v for k, v in (headers or {}).items()
                if str(k).lower() != "host"}
        hdrs["Host"] = target.netloc
        hdrs.setdefault("Connection", "close")
        conn.request(method, path or target.request_path, body=body, headers=hdrs)
        resp = conn.getresponse()
        if 300 <= resp.status < 400:
            return resp.status, resp.headers, b""
        if max_bytes is None:
            raw = resp.read()
            return resp.status, resp.headers, raw
        chunks = []
        total = 0
        while True:
            chunk = resp.read(io.DEFAULT_BUFFER_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise _BodyTooLarge(
                    f"插件响应体超过上限 {max_bytes} 字节，已中断读取")
            chunks.append(chunk)
        return resp.status, resp.headers, b"".join(chunks)
    finally:
        conn.close()


def _decode_response_text(headers, raw: bytes) -> str:
    charset = ""
    try:
        charset = headers.get_content_charset() or ""
    except AttributeError:
        charset = ""
    try:
        return raw.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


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
              timeout_seconds=None, max_bytes=None):
    """Call an HTTP plugin endpoint over a pinned connection.

    Returns (status, text, error). 3xx responses are not followed and their
    body is discarded before reading: returns (status, "", "HTTP {status}")
    while recording a blocked metric. Other non-2xx responses return
    (status, text, "HTTP {status}") and record a failed metric. Rejected
    endpoints and transport failures raise TransportError; timeouts raise
    CallTimeout. When max_bytes is set, reading stops with TransportError once
    the body exceeds that limit.
    """
    method = str((adapter.get("method") or "GET")).upper()
    with feature_span("outbound_guard.plugin_runner.call_http", {
            "feature": "plugin_runner", "operation": "call_http"}) as span, \
            feature_profile({"feature": "plugin_runner", "operation": "call_http"}):
        target = _plugin_target(adapter["url"], operation="call_http", span=span)
        headers = dict(inject_headers or {})
        query = {**(inject_query or {})}
        body = None
        try:
            if method == "GET":
                query.update(params or {})
                path = _with_query(target.request_path, query)
            else:
                body = json.dumps(params or {}).encode("utf-8")
                if not any(str(k).lower() == "content-type" for k in headers):
                    headers["Content-Type"] = "application/json"
                path = _with_query(target.request_path, query)
            status, resp_headers, raw = _pinned_request(
                target, method, path=path, headers=headers, body=body,
                timeout=timeout_seconds, max_bytes=max_bytes)
        except TimeoutError as e:
            guard_metrics.record(
                "plugin_runner", "call_http", "failed", "timeout")
            if span is not None:
                span.set_attribute("guard.outcome", "failed")
                span.set_attribute("guard.reason", "timeout")
            log.warning(
                "plugin_runner: call_http failed "
                "feature=plugin_runner operation=call_http status=timeout")
            raise CallTimeout(str(e)) from e
        except _BodyTooLarge as e:
            guard_metrics.record(
                "plugin_runner", "call_http", "degraded", "too_large")
            if span is not None:
                span.set_attribute("guard.outcome", "degraded")
                span.set_attribute("guard.reason", "too_large")
            log.warning(
                "plugin_runner: call_http degraded "
                "feature=plugin_runner operation=call_http status=too_large")
            raise TransportError(str(e)) from e
        except (OSError, http.client.HTTPException, ValueError, TypeError) as e:
            guard_metrics.record(
                "plugin_runner", "call_http", "failed", "network_error")
            if span is not None:
                span.set_attribute("guard.outcome", "failed")
                span.set_attribute("guard.reason", "network_error")
            log.warning(
                "plugin_runner: call_http failed "
                f"feature=plugin_runner operation=call_http "
                f"status=network_error error_type={type(e).__name__}")
            raise TransportError(f"HTTP 请求失败: {e}") from e
        if 300 <= status < 400:
            guard_metrics.record(
                "plugin_runner", "call_http", "blocked", "redirect_blocked")
            if span is not None:
                span.set_attribute("guard.outcome", "blocked")
                span.set_attribute("guard.reason", "redirect_blocked")
            log.warning(
                "plugin_runner: redirect blocked "
                f"feature=plugin_runner operation=call_http status={status}")
        elif 200 <= status < 300:
            guard_metrics.record(
                "plugin_runner", "call_http", "allowed", "ok")
            if span is not None:
                span.set_attribute("guard.outcome", "allowed")
            log.info(
                "plugin_runner: interface call allowed "
                f"feature=plugin_runner operation=call_http status={status}")
        else:
            guard_metrics.record(
                "plugin_runner", "call_http", "failed", "http_status")
            if span is not None:
                span.set_attribute("guard.outcome", "failed")
                span.set_attribute("guard.reason", "http_status")
            log.warning(
                "plugin_runner: call_http failed "
                f"feature=plugin_runner operation=call_http status={status}")
        err = None if 200 <= status < 300 else f"HTTP {status}"
        return status, _decode_response_text(resp_headers, raw), err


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


def call_mcp_remote(adapter, params, *, command_name, inject_headers=None, timeout_seconds=None,
                    max_bytes=None):
    """Run an MCP initialize + tools/call session over a pinned connection.

    Returns (status, text, error) for the tools/call response, where error is
    the MCP error message or None. 3xx responses for either request are not
    followed and raise TransportError without reading the body; non-2xx
    initialize responses raise TransportError; transport failures and invalid
    JSON raise TransportError; timeouts raise CallTimeout. When max_bytes is
    set, reading stops with TransportError once a body exceeds that limit.
    """
    with feature_span("outbound_guard.plugin_runner.call_mcp_remote", {
            "feature": "plugin_runner", "operation": "call_mcp_remote"}) as span, \
            feature_profile({"feature": "plugin_runner", "operation": "call_mcp_remote"}):
        target = _plugin_target(adapter["url"], operation="call_mcp_remote", span=span)
        headers = {"Accept": "application/json", "Content-Type": "application/json",
                   **(inject_headers or {})}
        deadline = time.monotonic() + timeout_seconds if timeout_seconds else None

        def remaining():
            if deadline is None:
                return None
            left = deadline - time.monotonic()
            return left if left > 0 else 0.001

        try:
            status, resp_headers, raw = _pinned_request(
                target, "POST", path=target.request_path, headers=headers,
                body=json.dumps(_initialize_request()).encode("utf-8"),
                timeout=remaining(), max_bytes=max_bytes)
            if 300 <= status < 400:
                guard_metrics.record(
                    "plugin_runner", "call_mcp_remote", "blocked", "redirect_blocked")
                if span is not None:
                    span.set_attribute("guard.outcome", "blocked")
                    span.set_attribute("guard.reason", "redirect_blocked")
                log.warning(
                    "plugin_runner: redirect blocked "
                    f"feature=plugin_runner operation=call_mcp_remote status={status}")
                raise TransportError(f"mcp-remote 重定向被拦截: HTTP {status}")
            if not 200 <= status < 300:
                guard_metrics.record(
                    "plugin_runner", "call_mcp_remote", "failed", "http_status")
                if span is not None:
                    span.set_attribute("guard.outcome", "failed")
                    span.set_attribute("guard.reason", "http_status")
                log.warning(
                    "plugin_runner: call_mcp_remote failed "
                    f"feature=plugin_runner operation=call_mcp_remote status={status}")
                raise TransportError(
                    f"mcp-remote initialize 失败: HTTP {status}"
                )
            sid = resp_headers.get("Mcp-Session-Id")
            if sid:
                headers["Mcp-Session-Id"] = sid
            payload = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": command_name,
                "arguments": params or {},
            }}
            status2, _resp_headers2, raw2 = _pinned_request(
                target, "POST", path=target.request_path, headers=headers,
                body=json.dumps(payload).encode("utf-8"), timeout=remaining(),
                max_bytes=max_bytes)
            if 300 <= status2 < 400:
                guard_metrics.record(
                    "plugin_runner", "call_mcp_remote", "blocked", "redirect_blocked")
                if span is not None:
                    span.set_attribute("guard.outcome", "blocked")
                    span.set_attribute("guard.reason", "redirect_blocked")
                log.warning(
                    "plugin_runner: redirect blocked "
                    f"feature=plugin_runner operation=call_mcp_remote status={status2}")
                raise TransportError(f"mcp-remote 重定向被拦截: HTTP {status2}")
            try:
                body = json.loads(raw2.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as e:
                guard_metrics.record(
                    "plugin_runner", "call_mcp_remote", "failed", "invalid_json")
                if span is not None:
                    span.set_attribute("guard.outcome", "failed")
                    span.set_attribute("guard.reason", "invalid_json")
                log.warning(
                    "plugin_runner: call_mcp_remote failed "
                    f"feature=plugin_runner operation=call_mcp_remote "
                    f"status=invalid_json status_code={status2}")
                raise TransportError(
                    f"mcp-remote 响应非法 JSON: HTTP {status2}: {e}"
                ) from e
        except TimeoutError as e:
            guard_metrics.record(
                "plugin_runner", "call_mcp_remote", "failed", "timeout")
            if span is not None:
                span.set_attribute("guard.outcome", "failed")
                span.set_attribute("guard.reason", "timeout")
            log.warning(
                "plugin_runner: call_mcp_remote failed "
                "feature=plugin_runner operation=call_mcp_remote status=timeout")
            raise CallTimeout(f"mcp-remote 调用超时终止（>{timeout_seconds}s 墙钟）") from e
        except _BodyTooLarge as e:
            guard_metrics.record(
                "plugin_runner", "call_mcp_remote", "degraded", "too_large")
            if span is not None:
                span.set_attribute("guard.outcome", "degraded")
                span.set_attribute("guard.reason", "too_large")
            log.warning(
                "plugin_runner: call_mcp_remote degraded "
                "feature=plugin_runner operation=call_mcp_remote status=too_large")
            raise TransportError(str(e)) from e
        except (OSError, http.client.HTTPException, ValueError, TypeError) as e:
            guard_metrics.record(
                "plugin_runner", "call_mcp_remote", "failed", "network_error")
            if span is not None:
                span.set_attribute("guard.outcome", "failed")
                span.set_attribute("guard.reason", "network_error")
            log.warning(
                "plugin_runner: call_mcp_remote failed "
                f"feature=plugin_runner operation=call_mcp_remote "
                f"status=network_error error_type={type(e).__name__}")
            raise TransportError(f"mcp-remote 请求失败: {e}") from e
        if 200 <= status2 < 300:
            guard_metrics.record(
                "plugin_runner", "call_mcp_remote", "allowed", "ok")
            if span is not None:
                span.set_attribute("guard.outcome", "allowed")
            log.info(
                "plugin_runner: interface call allowed "
                f"feature=plugin_runner operation=call_mcp_remote status={status2}")
        else:
            guard_metrics.record(
                "plugin_runner", "call_mcp_remote", "failed", "http_status")
            if span is not None:
                span.set_attribute("guard.outcome", "failed")
                span.set_attribute("guard.reason", "http_status")
            log.warning(
                "plugin_runner: call_mcp_remote failed "
                f"feature=plugin_runner operation=call_mcp_remote status={status2}")
        if "error" in body:
            return status2, None, f"MCP error: {body['error'].get('message')}"
        return status2, _extract_text(body.get("result") or {}), None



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
