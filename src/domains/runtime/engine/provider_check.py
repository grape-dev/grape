from __future__ import annotations

import os

from src.kernel.config import log
from src.domains.runtime.engine.finish_reason_terms import (
    FINISH_PROVIDER_EMPTY_RESPONSE,
    is_retriable_finish_reason,
)

# 与 engine_model 的解析口径对齐：这些引擎的 provider 由本地配置文件决定。
_CONFIG_ENGINES = ("hermes", "opencode")

# 明确等价「无 provider」的 env key（本地配置缺失但环境已注入 key 时放行）。
_ENV_KEY_NAMES = (
    "HERMES_API_KEY", "OPENCODE_API_KEY", "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY",
)

# 云端/沙箱运行时：LLM 凭据由平台在任务期 `/env` 注入（llm_cred_selector），
# 注册期本机无 key 属正常形态 → 直接放行 unverified（Issue #6021）。
_MANAGED_RUNTIME_TYPES = (
    "cloud", "cloud_worker", "cloud-worker", "sandbox",
    "managed", "provider-managed",
)


def _engine_family(engine_name: str) -> str:
    name = (engine_name or "").strip().lower()
    if name.startswith("hermes"):
        return "hermes"
    if name.startswith("opencode"):
        return "opencode"
    return ""


def _is_managed_runtime(runtime_type: str | None) -> bool:
    return str(runtime_type or "").strip().lower() in _MANAGED_RUNTIME_TYPES


def _env_key_present(env: dict, extra_names=()) -> str:
    for name in list(_ENV_KEY_NAMES) + list(extra_names or ()):
        if (env.get(name) or "").strip():
            return name
    return ""


#: provider 返回空内容（no content / 无 tool calls）的引擎自报指纹。atomcode 在
#: provider 网关抖动时把整轮判失败并回报 ``stop_reason=ProviderError``（exit=1），
#: 这类失败应换 backend 或按 checkpoint 续跑，而不是整单判死、丢弃已完成工具工作
#: （Issue #6445）。指纹只取引擎自报的空内容句式：``empty response`` 一类短语在本仓
#: 业务文本里高频出现（如候选模型全失败），按其归类会把普通失败误送入回队通道。
_EMPTY_RESPONSE_HINTS = (
    "returned no content",
    "no content and no tool calls",
)

#: 归一后的可读原因：落库条目与日志共用同一句，避免各处拼接出不同文案。
EMPTY_RESPONSE_REASON = "provider returned no content and no tool calls"


def is_empty_provider_response(text: str) -> bool:
    """错误文本是否带引擎自报的「provider 返回空内容且无 tool calls」指纹。

    只认空响应指纹，不把普通超时/权限/业务失败纳入——那些各有独立终态分类；
    调用方须同时具备结构化信号（atomcode ``stop_reason=ProviderError`` 或
    ``error_kind=provider_empty_response``）才可据此归类，指纹本身不单独构成判据。
    """
    low = str(text or "").lower()
    if not low:
        return False
    return any(hint in low for hint in _EMPTY_RESPONSE_HINTS)


#: 引擎把整轮失败回报为 provider 错误的结构化标记（atomcode ``stop_reason`` 落文后）。
_PROVIDER_ERROR_MARKERS = ("providererror", "provider error")


def is_engine_declared_empty_response(text: str) -> bool:
    """文本是否同时带引擎自报的 provider 错误标记与空内容指纹（Issue #6445）。

    atomcode 把整轮失败回报为 ``stop_reason=ProviderError``（落文形如
    ``AtomCode turn failed: ProviderError (exit=1)``），空内容指纹描述失败内容。
    两项同在场才是可归类的空响应；只有指纹（业务文本也可能讨论空响应）或只有
    ProviderError（上下文超限等非空失败同样如此）都不够。
    """
    low = str(text or "").lower()
    if not low or not is_empty_provider_response(low):
        return False
    return any(marker in low for marker in _PROVIDER_ERROR_MARKERS)


def classify_provider_response(text: str, *, structured_kind: str = "") -> dict:
    """归一 provider 响应失败：结构化分类码或引擎自报空内容 → 可重试分类。

    ``structured_kind`` 来自引擎 parse_output 的 ``error_kind``（如
    ``provider_empty_response``），是首选判据；给出 ``error_kind`` 时按该码直接
    归类。仅当无结构化码时，才采信文本中「引擎 provider 错误标记 + 空内容指纹」
    的组合。返回 ``{"kind", "retriable", "reason"}``；非空响应 ``kind`` 为空串。
    """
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
    """校验引擎 LLM provider 是否可用。

    返回 ``{"engine", "ok", "provider", "reason", "source"}``；永不抛错
    （校验器自身故障不得阻断注册）。

    ``runtime_type`` 为 ``cloud``/``sandbox`` 等平台托管形态时直接放行
    ``unverified``：这类引擎的 LLM key 由任务期 `/env` 注入，注册期本机
    没有 key 不代表「明确缺配置」，不能据此拒绝健康注册（Issue #6021）。
    """
    name = (engine_name or "").strip()
    family = _engine_family(name)
    env = dict(os.environ) if env is None else env
    out = {"engine": name, "ok": True, "provider": "", "reason": "",
           "source": "unverified"}
    if _is_managed_runtime(runtime_type):
        out["reason"] = (f"{family or name or 'unknown'} provider is managed by "
                         f"runtime_type={str(runtime_type).strip()}; skipped")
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
    except Exception as e:  # noqa: BLE001 - 配置解析故障不误拒
        out["reason"] = f"{family} provider config read failed ({e}); skipped"
        return out

    env_key = _env_key_present(env, (cfg or {}).get("key_env_names") or ())
    if cfg is None:
        # 配置文件缺失 ≠ provider 缺失：仓库既有口径是「返回 None = 调用方跳过校验」，
        # 且平台可能在派发期向任务环境注入网关凭据（llm_cred_selector），故只记录
        # `no_config` 不拒绝——否则会把「无本地配置文件」的合法 worker 误摘出池。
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
    """归一注册期 provider 状态：worker 上报优先，缺失时本地校验（同机引擎）。

    ``runtime_type`` 透传给本地校验兜底（Issue #6021）：该分支当前生产不可达
    （``apply_registration_state`` 对缺上报 worker 直接 fail-open），但若未来
    被起用，云端/托管引擎必须走「unverified 放行」口径而非本地配置误杀。
    """
    if isinstance(reported, dict) and "ok" in reported:
        return {
            "engine": (engine_name or "").strip(),
            "ok": bool(reported.get("ok")),
            "provider": str(reported.get("provider") or ""),
            "reason": str(reported.get("reason") or ""),
            "source": str(reported.get("source") or "worker_report"),
        }
    return validate_engine_llm_provider(engine_name, config_path=config_path, env=env,
                                        runtime_type=runtime_type)


def apply_registration_state(c, runtime_id: int, engine_name: str,
                             reported: dict | None = None) -> dict:
    if not (isinstance(reported, dict) and "ok" in reported):
        return {"engine": (engine_name or "").strip(), "ok": True,
                "provider": "", "reason": "worker did not report llm provider state",
                "source": "not_reported"}
    state = registration_state(engine_name, reported)
    try:
        from src.domains.runtime.engine import session_guard
        session_guard.mark_provider_state(
            c, runtime_id, bool(state.get("ok")),
            state.get("reason") or "", state.get("provider") or "")
    except Exception as e:  # noqa: BLE001 - 落库失败不阻断注册
        log.warning(f"provider_check: apply registration state failed "
                    f"(runtime={runtime_id}, engine={engine_name}): {e}")
    if state.get("ok"):
        log.info(f"provider_check: engine={engine_name} runtime={runtime_id} "
                 f"llm provider ok ({state.get('source') or '-'})")
    return state