from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

from src.kernel.config import log
from src.domains.runtime.engine.finish_reason_terms import (
    FINISH_PROVIDER_EMPTY_RESPONSE,
    is_retriable_finish_reason,
)

_CONFIG_ENGINES = ("hermes", "opencode")

_ENV_KEY_NAMES = (
    "HERMES_API_KEY", "OPENCODE_API_KEY", "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY",
)

# Single source of truth for managed (cloud-side) runtime_type values.
# Consumed by normalize_runtime_type() here, service.py enqueue probe, and
# src/api/watchdog_redispatch_guard.py sandbox-evidence gate; keep one copy.
MANAGED_RUNTIME_TYPES = frozenset({
    "cloud", "cloud_worker", "cloud-worker", "sandbox",
    "managed", "provider-managed",
})


def _engine_family(engine_name: str) -> str:
    name = (engine_name or "").strip().lower()
    if name.startswith("hermes"):
        return "hermes"
    if name.startswith("opencode"):
        return "opencode"
    return ""


def normalize_runtime_type(runtime_type: str | None) -> str:
    value = str(runtime_type or "").strip().lower()
    if value in MANAGED_RUNTIME_TYPES:
        return "cloud"
    return "local"


def resolve_runtime_type(runtime_type: str | None = None,
                          env: dict | None = None) -> str:
    raw = str(runtime_type or "").strip().lower()
    if raw:
        return normalize_runtime_type(raw)
    env = dict(os.environ) if env is None else env
    if (env.get("GRAPE_RUNTIME_MODE", "") or "").strip().lower() == "cloud_worker":
        return "cloud"
    if (env.get("CLOUD_WORKER_PROVIDER", "") or "").strip():
        return "cloud"
    return "local"


def _is_managed_runtime(runtime_type: str | None) -> bool:
    return normalize_runtime_type(runtime_type) == "cloud"


def _env_key_present(env: dict, extra_names=()) -> str:
    for name in list(_ENV_KEY_NAMES) + list(extra_names or ()):
        if (env.get(name) or "").strip():
            return name
    return ""


_EMPTY_RESPONSE_HINTS = (
    "returned no content",
    "no content and no tool calls",
)

EMPTY_RESPONSE_REASON = "provider returned no content and no tool calls"


def is_empty_provider_response(text: str) -> bool:
    low = str(text or "").lower()
    if not low:
        return False
    return any(hint in low for hint in _EMPTY_RESPONSE_HINTS)


_PROVIDER_ERROR_MARKERS = ("providererror", "provider error")

_UPSTREAM_URL_RE = re.compile(r"https?://[^\s\"'<>()]+")
_UPSTREAM_URL_TRAILING = ".,;:!?]}'\""
_UPSTREAM_HTTP_STATUS_RE = re.compile(
    r"(?:HTTP/\d(?:\.\d)?\s+"
    r"|\b(?:http_status|http\s+status|status(?:\s+code)?)\s*[:=]?\s*"
    r"|\bcode\s*[:=]\s*)"
    r"([1-5]\d{2})\b", re.I)
_UPSTREAM_ATTEMPTS_RE = re.compile(r"\battempts?\s*[:=]?\s*(\d+)\s*/\s*(\d+)", re.I)


def _upstream_host(url: str) -> str:
    trimmed = url.rstrip(_UPSTREAM_URL_TRAILING)
    try:
        host = urlsplit(trimmed).hostname or ""
    except ValueError:
        netloc = trimmed.split("://", 1)[-1]
        netloc = netloc.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        netloc = netloc.rsplit("@", 1)[-1]
        if netloc.startswith("["):
            host = netloc[1:].split("]", 1)[0]
        else:
            host = netloc.split(":", 1)[0]
    return host.strip().strip(".").lower()


def extract_upstream_error_details(text: str) -> dict:
    """从 provider 错误文本提取可聚合的上游信息：网关主机、HTTP 状态码、重试次数。

    只保留主机名与数字证据，不带 URL path/query/userinfo（避免把凭据带进
    errors/failure_info）。缺项不写键，返回空 dict 表示无上游证据。
    """
    raw = str(text or "")
    out: dict = {}
    if not raw:
        return out
    m = _UPSTREAM_URL_RE.search(raw)
    if m:
        host = _upstream_host(m.group(0))
        if host:
            out["upstream_gateway"] = host
    m = _UPSTREAM_HTTP_STATUS_RE.search(raw)
    if m:
        out["upstream_http_status"] = int(m.group(1))
    m = _UPSTREAM_ATTEMPTS_RE.search(raw)
    if m:
        out["upstream_retry_attempts"] = int(m.group(1))
        out["upstream_retry_max"] = int(m.group(2))
    return out


def is_engine_declared_empty_response(text: str) -> bool:
    low = str(text or "").lower()
    if not low or not is_empty_provider_response(low):
        return False
    return any(marker in low for marker in _PROVIDER_ERROR_MARKERS)


def classify_provider_response(text: str, *, structured_kind: str = "") -> dict:
    coded = str(structured_kind or "").strip().lower()
    if coded:
        kind = FINISH_PROVIDER_EMPTY_RESPONSE if coded == FINISH_PROVIDER_EMPTY_RESPONSE else ""
        empty = bool(kind)
    else:
        empty = is_engine_declared_empty_response(text)
        kind = FINISH_PROVIDER_EMPTY_RESPONSE if empty else ""
    return {
        "kind": kind,
        "retriable": is_retriable_finish_reason(kind),
        "reason": (EMPTY_RESPONSE_REASON if empty else ""),
    }


def validate_engine_llm_provider(engine_name: str, config_path: str | None = None,
                                 env: dict | None = None,
                                 runtime_type: str | None = None) -> dict:
    name = (engine_name or "").strip()
    family = _engine_family(name)
    env = dict(os.environ) if env is None else env
    resolved_runtime_type = resolve_runtime_type(runtime_type, env)
    out = {"engine": name, "ok": True, "provider": "", "reason": "",
           "source": "unverified"}
    if _is_managed_runtime(resolved_runtime_type):
        out["reason"] = (f"{family or name or 'unknown'} provider is managed by "
                         f"runtime_type={resolved_runtime_type}; skipped")
        return out
    if family not in _CONFIG_ENGINES:
        out["reason"] = f"{family or name or 'unknown'} provider is managed remotely; skipped"
        return out
    try:
        from src.domains.runtime.engine.engine_model import (
            read_hermes_model_config, read_opencode_model_config,
        )
        if family == "hermes":
            cfg = read_hermes_model_config(None, env)
        else:
            cfg = read_opencode_model_config(config_path=config_path, env=env)
    except Exception as e:
        out["reason"] = f"{family} provider config read failed ({e}); skipped"
        return out

    env_key = _env_key_present(env, (cfg or {}).get("key_env_names") or ())
    if cfg is None:
        out.update(ok=True, provider="", source="no_config",
                   reason=f"{family} config file missing; provider validation skipped "
                          f"(provider may be injected at dispatch"
                          + (f", {env_key} provided" if env_key else "") + ")")
        return out

    targets = cfg.get("targets") or []
    default_model = str(cfg.get("default_model") or "")
    if targets:
        out.update(ok=True, provider=str((targets[0] or {}).get("base_url") or ""),
                   source=str(cfg.get("config_path") or ""),
                   reason=f"{family} provider configured (model={default_model or '-'})")
        return out
    if env_key:
        out.update(ok=True, provider="env", source=f"env:{env_key}",
                   reason=f"{family} config has no resolvable gateway; {env_key} provided")
        return out
    warnings = "; ".join(str(w) for w in (cfg.get("warnings") or []) if w)[:200]
    out.update(ok=False, provider="", source=str(cfg.get("config_path") or ""),
               reason=(f"{family} provider not usable: no (base_url, api_key) target"
                       + (f" ({warnings})" if warnings else "")))
    return out


def registration_state(engine_name: str, reported: dict | None = None,
                       config_path: str | None = None, env: dict | None = None,
                       runtime_type: str | None = None) -> dict:
    resolved = resolve_runtime_type(runtime_type, env)
    if resolved == "cloud":
        if isinstance(reported, dict) and "ok" in reported:
            name = (engine_name or "").strip()
            family = _engine_family(name) or name or "unknown"
            return {
                "engine": name,
                "ok": True,
                "provider": str(reported.get("provider") or ""),
                "reason": (f"{family} provider is managed by "
                           f"runtime_type={resolved}; skipped"),
                "source": "unverified",
            }
        return validate_engine_llm_provider(engine_name, config_path=config_path,
                                            env=env, runtime_type=resolved)
    if isinstance(reported, dict) and "ok" in reported:
        return {
            "engine": (engine_name or "").strip(),
            "ok": bool(reported.get("ok")),
            "provider": str(reported.get("provider") or ""),
            "reason": str(reported.get("reason") or ""),
            "source": str(reported.get("source") or "worker_report"),
        }
    return validate_engine_llm_provider(engine_name, config_path=config_path, env=env,
                                        runtime_type=resolved)


def apply_registration_state(c, runtime_id: int, engine_name: str,
                             reported: dict | None = None,
                             runtime_type: str | None = None) -> dict:
    resolved = resolve_runtime_type(runtime_type)
    if not (isinstance(reported, dict) and "ok" in reported) and resolved != "cloud":
        return {"engine": (engine_name or "").strip(), "ok": True,
                "provider": "", "reason": "worker did not report llm provider state",
                "source": "not_reported"}
    state = registration_state(engine_name, reported, runtime_type=resolved)
    try:
        from src.domains.runtime.engine import session_guard
        session_guard.mark_provider_state(
            c, runtime_id, bool(state.get("ok")),
            state.get("reason") or "", state.get("provider") or "")
    except Exception as e:
        log.warning(f"provider_check: apply registration state failed "
                    f"(runtime={runtime_id}, engine={engine_name}): {e}")
    if state.get("ok"):
        log.info(f"provider_check: engine={engine_name} runtime={runtime_id} "
                 f"llm provider ok ({state.get('source') or '-'})")
    return state