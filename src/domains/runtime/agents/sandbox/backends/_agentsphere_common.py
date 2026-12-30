from __future__ import annotations

import errno
import importlib
import inspect
import json
import logging
import random
import re
import threading
import time
from contextlib import ExitStack, contextmanager
from typing import Any

from src.kernel.agentsphere_metrics import normalize_reason, record_operation

from ..types import CommandResult
from .cloud_base import (
    HEALTH_FAILURE_CHECKER,
    HEALTH_FAILURE_PLATFORM,
    HEALTH_FAILURE_UNREACHABLE,
    _http_status_of,
)

log = logging.getLogger(__name__)

# Contract errors that must never be masked as transient provider failures.
# AgentSphere keeps its own tuple; the shared cloud base is left untouched.
_PROGRAMMING_BOUNDARY_ERRORS = (
    TypeError, AttributeError, NameError, KeyError, IndexError,
    ValueError, AssertionError,
)

# Operational knobs are fixed module constants (no environment overrides); the
# provenance of each value is recorded in docs/issue-8018/task.md.
_LIST_PAGE_LIMIT = 100
_LIST_MAX_PAGES = 50
# 来源: backends/api.py ParsedConfig.max_sandboxes=10 与 cubesandbox.py 默认值 10。
_DEFAULT_MAX_SANDBOXES = 10
# 来源: devbox.py 默认会话时长 3600s（devbox.py:77/785）与 cubesandbox.py:297 默认 3600s。
_DEFAULT_TIMEOUT = 3600
# 来源（B2）：平台运营默认值（固定常量），仅在 Provider/Client 无显式配置时兜底。
# 30s 为 SDK 单请求保守上限；300s 为 sandbox 生命周期 refresh 的默认额度
# （与既有 E2B set_timeout 默认生命周期同族）。
_DEFAULT_REQUEST_TIMEOUT = 30
_DEFAULT_REFRESH_TIMEOUT = 300
# 所有超时、退避、抖动、重试、PTY/进度阈值与网关预算均为模块级固定常量，
# 不作为配置面暴露（`.env.example` 不再登记 AgentSphere 运行参数）。
_LONG_CMD_TAIL_BYTES = 65536
_LONG_CMD_POLL_DEFAULT_S = 2.0
# 来源（B2）：钳制上下限为平台运营固定边界（1s–30s）；轮询基准为固定常量，
# 不提供任何环境变量覆盖。
_LONG_CMD_POLL_MIN_S = 1.0
_LONG_CMD_POLL_MAX_S = 30.0
_LONG_CMD_PROGRESS_POLLS = 3
_LONG_CMD_PROGRESS_TAIL_BYTES = 400
_LONG_CMD_PROGRESS_LOG_CHARS = 160
_LONG_CMD_KILL_GRACE_S = 1.0
_LONG_CMD_CLEANUP_TIMEOUT_S = 10
# 来源（B2）：以下仓库/传输/探针超时统一为平台运营保守默认值（本需求设定），
# 与既有 devbox/cubesandbox 短探针 5–15s 同族；生产实测后回填建议值。
_REPO_PROBE_TIMEOUT_S = 10
_REPO_INIT_TIMEOUT_S = 15
_REPO_CONFIG_TIMEOUT_S = 10
_REPO_SETUP_TIMEOUT_S = 5
_GIT_CRED_CURL_MAX_TIME_S = 10
_HOME_PROBE_TIMEOUT_S = 10
_ACP_MAX_LINE_BYTES = 10 * 1024 * 1024
_ACP_SETUP_TIMEOUT_S = 5
_ACP_CMD_TIMEOUT_S = 600
_ACP_POLL_INTERVAL_S = 0.5
# 自适应退避：空闲时逐步拉长，有数据/进度变化立即回到基准；上限保守，避免
# 完成/输出感知延迟过长。抖动用于避免多会话同时撞网关。
_ACP_POLL_BACKOFF_MAX_S = 2.0
_ACP_POLL_JITTER_RATIO = 0.2
_LONG_CMD_POLL_BACKOFF_MAX_S = 8.0
_LONG_CMD_POLL_JITTER_RATIO = 0.2
# 按 gateway_url 共享的进程内轮询令牌桶；0 表示关闭（兼容默认行为）。
_GATEWAY_POLL_QPS = 20.0
_GATEWAY_POLL_BUCKET_LOCK = threading.Lock()
_GATEWAY_POLL_BUCKETS: dict[str, tuple[float, float]] = {}
_GATEWAY_POLL_COOLDOWN: dict[str, float] = {}
# Bounded process-wide state: gateways can rotate, so drop expired cool-downs
# and evict the oldest buckets once the cap is exceeded.
# rationale: 单 worker 进程接入的 gateway 数受 provider 配置约束（当前部署为 1）；
# 64 覆盖多模板/账号轮换测试，超限按最旧时间戳淘汰（等价 LRU），保证进程内状态有界。
_GATEWAY_STATE_MAX = 64


def _prune_gateway_state(now: float) -> None:
    for key, until in list(_GATEWAY_POLL_COOLDOWN.items()):
        if until <= now:
            _GATEWAY_POLL_COOLDOWN.pop(key, None)
    overflow = len(_GATEWAY_POLL_BUCKETS) - _GATEWAY_STATE_MAX
    if overflow > 0:
        oldest = sorted(_GATEWAY_POLL_BUCKETS,
                        key=lambda k: _GATEWAY_POLL_BUCKETS[k][1])[:overflow]
        for key in oldest:
            _GATEWAY_POLL_BUCKETS.pop(key, None)
# Consecutive idle polls after the ACP process disappears before the transport
# treats the session as finished: the platform may reap the whole command group
# when hermes exits, so the launcher tail that writes exit_code can be lost.
_ACP_DEAD_GRACE_POLLS = 2
_ACP_START_GRACE_S = 0.5
_ACP_READLINE_TIMEOUT_S = 30.0
_ACP_STDERR_TAIL_CHARS = 2000
_LONG_CMD_PROBE_TIMEOUT_S = 15
_LONG_CMD_MARKER_TIMEOUT_S = 10
_LONG_CMD_TAIL_TIMEOUT_S = 15
_GIT_CRED_MKDIR_TIMEOUT_S = 10
_GIT_CRED_CONFIG_TIMEOUT_S = 20
# 来源（B2）：平台运营默认值（本需求设定），生产首轮观测后回填实测值。
_DEFAULT_RUN_CMD_TIMEOUT_S = 60
_UPLOAD_SKILL_RETRY = 2
_UPLOAD_SKILL_MAX_TIME_S = 60
_UPLOAD_SKILL_TIMEOUT_S = 120
_PTY_DEFAULT_ROWS = 50
_PTY_DEFAULT_COLS = 200


_SECRET_TEXT_RE = re.compile(
    r"(?i)(token|password|passwd|secret|authorization|api[_-]?key)"
    r"(\s*[=:]\s*|\s+)([^\s,;]+)")

# 编程/契约错误直接上抛，不能当成外部故障降级或归类为 runtime_error。
# 类型清单在本模块定义一份（通用层不再持有该专有常量）。


def _is_programming_error(exc: BaseException) -> bool:
    return isinstance(exc, _PROGRAMMING_BOUNDARY_ERRORS)


def _reraise_programming_error(exc: BaseException) -> None:
    if _is_programming_error(exc):
        raise exc


def _next_poll_interval(current: float, base: float, cap: float,
                        jitter_ratio: float = 0.0) -> float:
    """Return next idle poll delay with bounded exponential backoff + jitter."""
    if jitter_ratio > 0:
        jitter = 1.0 + random.uniform(-jitter_ratio, jitter_ratio)
    else:
        jitter = 1.0
    return max(base, min(cap, current * 2.0 * jitter))


def _acquire_gateway_poll(gateway_url: str = "") -> None:
    """Process-local token bucket keyed by gateway_url.

    ``_GATEWAY_POLL_QPS <= 0`` disables throttling (keeps legacy behavior).
    """
    rate = _GATEWAY_POLL_QPS
    if rate <= 0:
        return
    key = str(gateway_url or "__default__")
    capacity = max(1.0, rate)
    while True:
        with _GATEWAY_POLL_BUCKET_LOCK:
            now = time.monotonic()
            _prune_gateway_state(now)
            cooldown_until = _GATEWAY_POLL_COOLDOWN.get(key, 0.0)
            tokens, last = _GATEWAY_POLL_BUCKETS.get(key, (capacity, now))
            tokens = min(capacity, tokens + max(0.0, now - last) * rate)
            if now < cooldown_until:
                wait_s = cooldown_until - now
                _GATEWAY_POLL_BUCKETS[key] = (tokens, now)
            elif tokens >= 1.0:
                _GATEWAY_POLL_BUCKETS[key] = (tokens - 1.0, now)
                return
            else:
                wait_s = (1.0 - tokens) / rate
                _GATEWAY_POLL_BUCKETS[key] = (tokens, now)
        if wait_s > 0:
            time.sleep(min(wait_s, 1.0))


def _note_gateway_throttled(gateway_url: str = "", seconds: float = 5.0) -> None:
    # rationale: 429 冷却取 5s，低于既有 _LONG_CMD_POLL_BACKOFF_MAX_S=8.0 的退避上限，
    # 满足“429 后快速恢复、不长期阻塞多会话”的明确业务要求（第 7 轮数值基线同族）。
    if _GATEWAY_POLL_QPS <= 0:
        return
    key = str(gateway_url or "__default__")
    until = time.monotonic() + max(1.0, float(seconds))
    with _GATEWAY_POLL_BUCKET_LOCK:
        _prune_gateway_state(time.monotonic())
        _GATEWAY_POLL_COOLDOWN[key] = max(
            _GATEWAY_POLL_COOLDOWN.get(key, 0.0), until)


def _gateway_key_of(host_or_sandbox: Any) -> str:
    if host_or_sandbox is None:
        return ""
    for attr in ("_gateway_url", "gateway_url"):
        val = getattr(host_or_sandbox, attr, "")
        if val:
            return str(val)
    cfg = getattr(host_or_sandbox, "_config", None) or {}
    return str(cfg.get("gateway_url") or cfg.get("api_url") or "")


def _redact_text(value: Any, limit: int = 160) -> str:
    text = str(value or "")
    text = _SECRET_TEXT_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", text)
    return text[:limit]


def _cmd_summary(cmd: str) -> str:
    raw = str(cmd or "")
    first_line = raw.splitlines()[0] if raw else ""
    return f"cmd_len={len(raw)} cmd_head={_redact_text(first_line, 100)}"


def _observability_contexts(op: str, sandbox_id: str) -> ExitStack:
    stack = ExitStack()
    attrs = {"sandbox.op": op, "sandbox.id": str(sandbox_id or "-")[:64]}
    try:
        from src.kernel.otel import external_call_span, feature_span
        from src.kernel.profiling import feature_profile
        stack.enter_context(feature_span(f"agentsphere.{op}", attrs))
        stack.enter_context(external_call_span("agentsphere", op, attrs))
        stack.enter_context(feature_profile(
            {"feature": "agentsphere", "operation": op}))
    except (ImportError, RuntimeError, AttributeError, TypeError, ValueError) as exc:
        log.debug(f"[agentsphere] observability setup skipped op={op}: {exc}")
    return stack


@contextmanager
def _op_scope(op: str, sandbox_id: str = "", detail: str = ""):
    started = time.monotonic()
    try:
        with _observability_contexts(op, sandbox_id):
            yield
    except Exception as exc:
        duration_ms = (time.monotonic() - started) * 1000.0
        reason = normalize_reason(exc)
        log.warning(
            f"[agentsphere] op={op} sandbox_id={sandbox_id or '-'} "
            f"outcome=error reason={reason} duration_ms={int(duration_ms)} "
            f"error={type(exc).__name__}: {_redact_text(exc, 120)} {detail}")
        record_operation(op, "error", duration_ms, reason)
        raise
    else:
        duration_ms = (time.monotonic() - started) * 1000.0
        log.info(
            f"[agentsphere] op={op} sandbox_id={sandbox_id or '-'} "
            f"outcome=ok duration_ms={int(duration_ms)} {detail}")
        record_operation(op, "ok", duration_ms, "ok")


class _SandboxAbsent(Exception):
    pass


class AgentSphereError(RuntimeError):
    code = "runtime_error"


class AgentSphereConfigError(AgentSphereError):
    code = "config_missing"


class AgentSphereSdkUnavailable(AgentSphereConfigError):
    code = "sdk_missing"


class AgentSphereAuthError(AgentSphereError):
    code = "auth_failed"


class AgentSphereTemplateError(AgentSphereError):
    code = "template_unavailable"


class AgentSphereTimeoutError(AgentSphereError):
    code = "timeout"


class AgentSphereRuntimeError(AgentSphereError):
    code = "runtime_error"


class AgentSphereQuotaError(AgentSphereRuntimeError):
    code = "quota_exceeded"


class AgentSphereTransportError(AgentSphereRuntimeError):
    code = "transport_error"


def _resolve_pty_size_cls():
    for mod_path in ("e2b.sandbox.commands.command_handle",
                     "e2b.sandbox_sync.commands.command_handle"):
        try:
            mod = importlib.import_module(mod_path)
            cls = getattr(mod, "PtySize", None)
            if cls is not None:
                return cls
        except (ImportError, AttributeError, TypeError) as exc:
            log.debug(f"[agentsphere] PtySize lookup failed in {mod_path}: {exc}")
            continue
    try:
        import e2b
        cls = getattr(e2b, "PtySize", None)
    except ImportError as exc:
        raise AgentSphereRuntimeError(
            f"runtime_error: PtySize unavailable: {exc}") from exc
    if cls is None:
        raise AgentSphereRuntimeError("runtime_error: PtySize unavailable")
    return cls


_PROVIDER_CONFIG_SCHEMA = {
    "api_url": {
        "type": "url", "required": True, "default": "", "label": "API URL",
        "placeholder": "https://",
    },
    "api_key": {
        "type": "secret", "required": True, "default": "", "label": "API Key",
        "sensitive": True,
    },
    "gateway_url": {
        "type": "url", "required": True, "default": "", "label": "Gateway URL",
        "placeholder": "https://",
    },
    "secure": {
        "type": "bool", "required": False, "default": False,
        "label": "Secure connection (HTTPS; disable for HTTP gateway)",
        "help": "AgentSphere Gateway-ENVD only speaks HTTP; keep this off.",
    },
    "max_sandboxes": {
        "type": "number", "required": False, "default": _DEFAULT_MAX_SANDBOXES, "label": "Max Sandboxes",
    },
    "timeout": {
        "type": "number", "required": False, "default": _DEFAULT_TIMEOUT, "label": "Timeout (s)",
    },
    "request_timeout": {
        "type": "number", "required": False, "default": _DEFAULT_REQUEST_TIMEOUT,
        "label": "Request Timeout (s)",
    },
    # Grape-side git proxy base. Fleet default comes from GRAPE_GIT_PROXY_BASE;
    # kept in the config schema for explicit per-provider override, but hidden
    # from the provider form (it is not an AgentSphere credential).
    "git_proxy_base": {
        "type": "url", "required": False, "default": "", "label": "Git Proxy Base",
        "placeholder": "https://",
    },
}

_TEMPLATE_CONFIG_SCHEMA = {
    "template_id": {
        "type": "text", "required": True, "default": "", "label": "Template ID",
    },
    "engines": {
        "type": "select", "required": False, "default": [],
        "label": "Engines", "options": [
            {"value": "hermes", "label": "hermes"},
            {"value": "opencode", "label": "opencode"},
        ],
    },
    "gateway_url": {
        "type": "url", "required": False, "default": "", "label": "Gateway URL",
    },
    "sandbox_url": {
        "type": "url", "required": False, "default": "", "label": "Sandbox URL",
    },
}


def _flatten_config(config: dict | None) -> dict:
    cfg = dict(config or {})
    extra = cfg.get("extra_config")
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except (ValueError, TypeError):
            extra = None
    if isinstance(extra, dict):
        for key, value in extra.items():
            if key not in cfg or cfg.get(key) in (None, ""):
                cfg[key] = value
    if not cfg.get("api_url") and cfg.get("endpoint"):
        cfg["api_url"] = cfg.get("endpoint")
    return cfg


def _missing_required_fields(config: dict | None) -> list[str]:
    cfg = _flatten_config(config)
    api_url = str(cfg.get("api_url") or cfg.get("endpoint") or "").strip()
    api_key = str(cfg.get("api_key") or "").strip()
    gateway_url = str(cfg.get("gateway_url") or "").strip()
    missing: list[str] = []
    if not api_url:
        missing.append("api_url")
    if not api_key:
        missing.append("api_key")
    if not gateway_url:
        missing.append("gateway_url")
    return missing


def _require_config(config: dict | None) -> tuple[str, str, str]:
    cfg = _flatten_config(config)
    missing = _missing_required_fields(cfg)
    if missing:
        raise AgentSphereConfigError(
            "config_missing: missing required field(s): " + ", ".join(missing))
    return (
        str(cfg.get("api_url") or cfg.get("endpoint") or "").strip(),
        str(cfg.get("api_key") or "").strip(),
        str(cfg.get("gateway_url") or "").strip(),
    )


def _is_not_found(exc: BaseException) -> bool:
    if _http_status_of(exc) == 404:
        return True
    low = str(exc).lower()
    return ("not found" in low or "does not exist" in low
            or "not_found" in low or "already gone" in low)


def _looks_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ETIMEDOUT:
        return True
    if "timeout" in type(exc).__name__.lower():
        return True
    low = str(exc).lower()
    return "timed out" in low or "timeout" in low or "deadline exceeded" in low


def _status_of(exc: BaseException) -> int:
    status = _http_status_of(exc)
    if status:
        return status
    value = getattr(exc, "status", None)
    if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
        return value
    return 0


def _classify_error(exc: BaseException, *, template_id: str = "") -> AgentSphereError:
    if isinstance(exc, AgentSphereError):
        return exc
    if isinstance(exc, _PROGRAMMING_BOUNDARY_ERRORS):
        raise exc
    if isinstance(exc, ImportError):
        return AgentSphereSdkUnavailable(
            f"sdk_missing: {type(exc).__name__}: {exc}")
    status = _status_of(exc)
    low = str(exc).lower()
    detail = str(exc) or type(exc).__name__
    if status in (401, 403) or any(
            k in low for k in ("unauthorized", "forbidden", "invalid api key",
                               "authentication failed", "unauthenticated")):
        return AgentSphereAuthError(f"auth_failed: {detail}")
    template_phrases = (
        "not ready", "not exist", "not found", "unavailable", "missing",
        "unknown template", "invalid template", "no such template",
    )
    if ("template" in low and any(k in low for k in template_phrases)) or (
            status in (404, 409, 422) and "template" in low) or (
            status == 404 and template_id and "sandbox" not in low):
        return AgentSphereTemplateError(f"template_unavailable: {detail}")
    if _looks_timeout(exc):
        return AgentSphereTimeoutError(f"timeout: {detail}")
    if status == 429 or any(
            k in low for k in ("rate limit", "rate-limit", "too many requests",
                               "quota", "throttl")):
        return AgentSphereQuotaError(f"quota_exceeded: {detail}")
    text_5xx = bool(re.search(
        r"(?:http(?:/\d(?:\.\d)?)?|status(?:\s+code)?)\s*[:=]?\s*5\d{2}(?!\d)"
        r"|(?<!\d)5\d{2}\s+(?:internal server error|bad gateway|"
        r"service unavailable|gateway time-?out|server error)", low))
    if (isinstance(status, int) and 500 <= status <= 599) or text_5xx or any(
            k in low for k in ("connection refused", "connection reset",
                               "failed to establish", "name or service not known",
                               "temporary failure in name resolution",
                               "network is unreachable", "ssl", "broken pipe")):
        return AgentSphereTransportError(f"transport_error: {detail}")
    return AgentSphereRuntimeError(f"runtime_error: {detail}")


def _reason_for_error(exc: BaseException, *, target_url: str = "") -> str:
    err = _classify_error(exc)
    at = f" @ {target_url}" if target_url else ""
    detail = str(err) or type(err).__name__
    if isinstance(err, AgentSphereSdkUnavailable):
        return f"{HEALTH_FAILURE_CHECKER}: sdk_missing{at}: {detail}"
    if isinstance(err, AgentSphereConfigError):
        return f"{HEALTH_FAILURE_CHECKER}: missing_config{at}: {detail}"
    if isinstance(err, AgentSphereAuthError):
        return f"{HEALTH_FAILURE_PLATFORM}: auth_failed{at}: {detail}"
    if isinstance(err, AgentSphereTemplateError):
        return f"{HEALTH_FAILURE_PLATFORM}: template_unavailable{at}: {detail}"
    if isinstance(err, AgentSphereTimeoutError):
        return f"{HEALTH_FAILURE_UNREACHABLE}: timeout{at}: {detail}"
    return f"{HEALTH_FAILURE_PLATFORM}: runtime_error{at}: {detail}"


def _normalize_template_engines(raw_engines: Any, *, strict: bool) -> list[str]:
    if raw_engines is None:
        return []
    if isinstance(raw_engines, str):
        raw = raw_engines.strip()
        if not raw:
            return []
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                parsed = None
            raw_engines = parsed if isinstance(parsed, list) else [raw]
        else:
            raw_engines = [seg.strip() for seg in raw.split(",") if seg.strip()]
    elif not isinstance(raw_engines, (list, tuple, set)):
        if strict:
            raise ValueError("模板字段 'engines' 必须是列表或字符串")
        return []
    engines: list[str] = []
    for engine in raw_engines:
        if not isinstance(engine, str):
            if strict:
                raise ValueError("模板字段 'engines' 必须是字符串列表")
            continue
        value = engine.strip()
        if value:
            engines.append(value)
    return engines


def _normalize_template(item: Any, *, strict: bool = False) -> dict | None:
    if not isinstance(item, dict):
        if strict:
            raise ValueError("模板配置必须是对象")
        return None
    template_id = str(item.get("template_id") or item.get("id") or "").strip()
    if not template_id:
        if strict:
            raise ValueError("模板字段 'template_id' 不能为空")
        return None
    return {
        "template_id": template_id,
        "engines": _normalize_template_engines(
            item.get("engines", []), strict=strict),
        "gateway_url": str(item.get("gateway_url") or "").strip(),
        "sandbox_url": str(item.get("sandbox_url") or "").strip(),
    }


def coerce_bool(value: Any, *, field: str = "secure") -> bool:
    """Normalize config-sourced booleans instead of relying on truthiness.

    Plain ``bool("false")`` is ``True`` and would silently enable HTTPS against
    the HTTP-only AgentSphere gateway. Accept only explicit boolean forms and
    fail closed on anything else.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1"):
            return True
        if low in ("false", "0", ""):
            return False
    raise ValueError(f"字段 '{field}' 必须是布尔值")


def warn_http_gateway_secure(config: dict | None) -> bool:
    """Warn when an HTTP gateway is paired with ``secure=true``.

    ``secure`` defaults to ``false`` for AgentSphere (the gateway only speaks
    HTTP); the warning stays so legacy configs that still say ``secure=true``
    surface the mismatch instead of failing later at envd time.
    """
    cfg = config or {}
    if coerce_bool(cfg.get("secure", False)) is False:
        return False
    urls: list[str] = [str(cfg.get("gateway_url") or "").strip()]
    for item in cfg.get("templates") or []:
        if isinstance(item, dict):
            urls.extend([
                str(item.get("gateway_url") or "").strip(),
                str(item.get("sandbox_url") or "").strip(),
            ])
    for url in urls:
        if url.lower().startswith("http://"):
            log.warning(
                "[agentsphere] gateway_url uses http:// while secure=true; "
                "AgentSphere Gateway-ENVD only supports HTTP — set secure=false "
                "to avoid transport_error")
            return True
    return False


def _normalize_templates(value: Any, *, strict: bool = False) -> list[dict]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            if strict:
                raise ValueError("模板配置必须是列表")
            return []
    if isinstance(value, dict):
        if "template_id" in value or "id" in value:
            raw_items = [value]
        else:
            raw_items = []
            for key, entry in value.items():
                if isinstance(entry, dict):
                    item = dict(entry)
                    item.setdefault("template_id", key)
                    raw_items.append(item)
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        if strict:
            raise ValueError("模板配置必须是列表")
        return []
    out: list[dict] = []
    for item in raw_items:
        normalized = _normalize_template(item, strict=strict)
        if normalized is not None:
            out.append(normalized)
    return out


def resolve_template_target(config: dict | None, template_id: str = "") -> dict:
    cfg = config or {}
    templates = _normalize_templates(cfg.get("templates"), strict=False)
    tid = str(template_id or cfg.get("template_id") or "").strip()
    selected: dict | None = None
    if tid:
        for item in templates:
            if item["template_id"] == tid:
                selected = item
                break
    elif templates:
        selected = templates[0]
        tid = selected["template_id"]
    gateway_url = (
        (selected or {}).get("gateway_url")
        or str(cfg.get("gateway_url") or "").strip()
    )
    sandbox_url = (selected or {}).get("sandbox_url") or ""
    engines = list((selected or {}).get("engines") or [])
    return {
        "template_id": tid,
        "gateway_url": gateway_url,
        "sandbox_url": sandbox_url,
        "engines": engines,
    }


def _ensure_agentsphere_extension(sdk: Any) -> None:
    """Make sure the in-repo traffic-token extension is importable.

    Replaces the former out-of-tree ``agentsphere_e2b_patch`` wheel.  The
    extension lives in the sibling ``_agentsphere_e2b_token`` module and is
    applied through a scoped sandbox subclass created by the AgentSphere
    client, so the official E2B classes are never monkey-patched and other
    sandbox backends are unaffected.
    """
    from . import _agentsphere_e2b_token

    _agentsphere_e2b_token.extension(sdk).prepare()   # 事前：校验 SDK + 构建作用域子类




def _load_e2b_sdk() -> Any:
    sdk = None
    last_exc: BaseException | None = None
    for module_name in ("e2b", "e2b_code_interpreter"):
        try:
            sdk = importlib.import_module(module_name)
            break
        except ImportError as exc:
            last_exc = exc
    if sdk is None:
        raise AgentSphereSdkUnavailable(
            "sdk_missing: e2b SDK not installed "
            "(requires e2b==2.42.0, e2b-code-interpreter==2.9.1)") from last_exc
    if not getattr(sdk, "_agentsphere_extension_ready", False):
        _ensure_agentsphere_extension(sdk)
        try:
            sdk._agentsphere_extension_ready = True
        except (AttributeError, TypeError, RuntimeError) as exc:
            log.warning(f"[agentsphere] mark patch applied failed: {exc}")
    if getattr(sdk, "Sandbox", None) is None:
        raise AgentSphereSdkUnavailable("sdk_missing: e2b SDK exposes no Sandbox")
    return sdk


def _call_fn(fn, *args, **kwargs):
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **filtered)


def _obj_get(obj: Any, names: tuple[str, ...], default: Any = None) -> Any:
    if isinstance(obj, dict):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return default
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return default


def _extract_sandbox_id(sandbox: Any, fallback: str = "") -> str:
    value = _obj_get(sandbox, ("sandbox_id", "sandboxId", "sandboxID", "id"), "")
    return str(value or fallback or "").strip()


def _exit_exception_result(exc: BaseException) -> CommandResult | None:
    """Map e2b's CommandExitException onto a normal (exit_code, output) result.

    The sync ``CommandHandle.wait()`` raises on any non-zero exit and exposes no
    ``check=False`` switch, so the backend has to unwrap it to honour the
    CloudSandboxBase contract ``run_cmd -> (exit_code, output)``.
    """
    code = getattr(exc, "exit_code", None)
    if code is None:
        return None
    try:
        code = int(code)
    except (TypeError, ValueError):
        return None
    stdout = getattr(exc, "stdout", "") or ""
    stderr = getattr(exc, "stderr", "") or ""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", errors="replace")
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    return CommandResult(exit_code=code, stdout=str(stdout), stderr=str(stderr))


def _accepts_kwarg(fn, name: str) -> bool:
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _to_command_result(raw: Any) -> CommandResult:
    if isinstance(raw, CommandResult):
        return raw
    exit_code = _obj_get(raw, ("exit_code", "exitCode", "returncode"), -1)
    try:
        exit_code = int(exit_code)
    except (TypeError, ValueError):
        exit_code = -1
    stdout = _obj_get(raw, ("stdout",), "") or ""
    stderr = _obj_get(raw, ("stderr", "error"), "") or ""
    return CommandResult(
        exit_code=exit_code,
        stdout=stdout.decode("utf-8", errors="replace") if isinstance(stdout, bytes) else str(stdout),
        stderr=stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else str(stderr),
    )
