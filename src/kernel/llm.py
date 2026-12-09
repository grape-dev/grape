"""平台 LLM 调用公共封装（Issue #3976）。

技能 AI 填写（`mgmt/routes/skills.py`）与 autopilot 指令润色（`mgmt/routes/autopilot.py`）
此前各自复制了一份 hermes `config.yaml` 读取 / `fallback_providers` 解析 / `urlopen`
调用逻辑。此处收敛为单一实现，调用方只负责传参并把异常映射为各自的 HTTP 状态码。

用法：
    from src.kernel.llm import LLMConfigError, LLMRequestError, chat_completion
    text = chat_completion(prompt, max_tokens=1200)   # 单端点调用，向后兼容

    from src.kernel.llm import chat_completion_result
    result = chat_completion_result(prompt, max_tokens=1200)  # LLMCallResult
    result.text, result.model_used, result.fallback, result.fallback_from

`force_model` 非空时固定模型（autopilot 润色走轻量模型）；否则用配置里的
`model.model`，缺失时回退 `DEFAULT_MODEL`。

Issue #6079：点名模型空返回/异常时曾静默回退首判模型且不记实际模型，导致
回执冒充点名模型意见、假轮次进台账。现 `chat_completion_result` 每次返回结构化
结果（text/model_used/requested_model/fallback/fallback_from），fill meta 落
`per_fill_model` 与 `model_used`，台账按 fallback 识别降级轮、同模型同 prompt
重问判无效，不计有效备用模型轮。

范围（显式收窄）：本仓只是共享组件，`build_fill_record` / `classify_fill_rounds` /
`aggregate_model_used` 是供任务编排运行时（vod）消费的公开契约函数；逐 fill 记录已由
`skills.ai_fill` 生产写入，step/run 聚合的调用点在 vod 运行时仓库（接入清单见
`docs/issue-6079/integration.md`），本仓不另造台账存储。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

DEFAULT_MODEL = "deepseek-v4.1-flash-1017"

# AI 填写默认调用参数（Issue #3976 QA B2 登记；2026-11-30 本地实测后回填定值）。
# 实测口径（weekly-13 本地冒烟，glm-5.3 / opengw 网关）：网关不响应
# thinking:{type:disabled}，推理 token 稳定消耗 4k-9k；max_tokens=1200/4000 时
# 推理吃满预算、content 为空串（finish_reason=length，out_chars=0），ai-fill
# 必然 502——AI_FILL_MAX_TOKENS 定为 16000（≥ 峰值推理 + 完整 JSON 产出）。
# 五源登记：AI_FILL_TEMPERATURE = <undecided: 同输入多次输出字段可用率实测>，
#           暂用 0.2（沿既有值，未做多样本可用率测量，改动前先补测）。
# 均可用环境变量覆盖（GRAPE_AI_FILL_*）；此处为单一来源，调用方不得再各自硬编码。
# 与 autopilot 润色的 1000/0.3/30 是两套独立口径，互不混用。
AI_FILL_MAX_TOKENS = int(os.environ.get("GRAPE_AI_FILL_MAX_TOKENS", "16000"))
AI_FILL_TEMPERATURE = float(os.environ.get("GRAPE_AI_FILL_TEMPERATURE", "0.2"))
# 实测同上：glm-5.3 本 prompt 完整产出耗时 ~90s（60s 会超时），放宽到 180s
# （≈2× 实测 p 峰）；deepseek-v4.1-flash-1017 同 prompt 实测 3-5s，取宽不取窄。
AI_FILL_TIMEOUT_SECONDS = int(os.environ.get("GRAPE_AI_FILL_TIMEOUT_SECONDS", "180"))

_log = logging.getLogger("grape.llm")


class LLMConfigError(RuntimeError):
    """hermes 配置缺失、不可读或字段不完整。"""


class LLMRequestError(RuntimeError):
    """LLM 上游调用失败（网络/响应解析）。"""


def load_hermes_config() -> dict:
    """读取 hermes config.yaml；读取失败抛 LLMConfigError。"""
    import yaml

    hermes_home = os.path.expanduser(os.environ.get("HERMES_HOME", "~/.hermes"))
    cfg_path = os.path.join(hermes_home, "config.yaml")
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception as e:
        raise LLMConfigError(f"无法读取 LLM 配置: {e}") from e


def _resolve_api_key(raw_key: str) -> str:
    raw_key = str(raw_key or "")
    if raw_key.startswith("${") and raw_key.endswith("}"):
        return os.environ.get(raw_key[2:-1], "")
    return raw_key


def _resolve_fb_api_key(fb: dict) -> str:
    """fallback_providers 项的 api_key 解析（key_env 优先，其次内联 ${ENV}）。"""
    key_env = str(fb.get("key_env", "") or "")
    if key_env:
        return os.environ.get(key_env, "")
    return _resolve_api_key(fb.get("api_key", ""))


def _iter_fallback_providers(cfg: dict):
    """统一解析 `fallback_providers`：逐项产出 (base_url, model, api_key) 原始值。

    端点回退（`resolve_llm_endpoint`）与候选池（`resolve_llm_candidates`）共用本函数，
    避免两处各解析一遍（含 `${ENV}` 展开口径分叉）。是否要求 model/api_key 非空由
    调用方自行判断。
    """
    for fb in cfg.get("fallback_providers", []) or []:
        fb = fb or {}
        url = str(fb.get("base_url", "") or "").rstrip("/")
        model = str(fb.get("model") or "")
        yield url, model, _resolve_fb_api_key(fb)


def resolve_llm_endpoint(hermes_cfg: dict, *, force_model: str = "") -> tuple[str, str, str]:
    """解析 LLM 端点，返回 (base_url, model, api_key)。

    主配置缺 api_key/base_url 时按 `fallback_providers` 逐项回退；主配置已有模型时
    保留主模型，仅主配置未指定模型才采用 fallback 的模型。`force_model` 非空则固定。
    """
    cfg = hermes_cfg if isinstance(hermes_cfg, dict) else {}
    model_cfg = cfg.get("model", {}) or {}
    base_url = str(model_cfg.get("base_url", "") or "").rstrip("/")
    # 新版 hermes 配置用 model.default / key_env 表达模型与密钥（key 由环境变量注入）
    cfg_model = str(model_cfg.get("model") or model_cfg.get("default") or "")
    model_name = force_model or cfg_model or DEFAULT_MODEL
    api_key = _resolve_api_key(model_cfg.get("api_key", ""))
    _key_env = str(model_cfg.get("key_env") or "")
    if not api_key and _key_env:
        api_key = os.environ.get(_key_env, "")

    # model.provider 指向 providers.<name>：补齐缺失的 base_url / key / model
    _prov_name = str(model_cfg.get("provider") or "")
    if _prov_name:
        _prov = (cfg.get("providers") or {}).get(_prov_name) or {}
        if not base_url:
            base_url = str(_prov.get("base_url", "") or "").rstrip("/")
        if not api_key:
            _env = str(_prov.get("key_env") or "")
            api_key = os.environ.get(_env, "") if _env else _resolve_api_key(_prov.get("api_key", ""))
        if not force_model and not cfg_model:
            _pm = str(_prov.get("model") or "")
            if _pm:
                model_name = _pm

    if not api_key or not base_url:
        for fb_url, fb_model, fb_key in _iter_fallback_providers(cfg):
            if not fb_url or not fb_key:
                continue
            base_url = base_url or fb_url
            api_key = api_key or fb_key
            if not force_model and not cfg_model and fb_model:
                model_name = fb_model
            break

    if not base_url or not api_key or not model_name:
        raise LLMConfigError("LLM 配置不完整（缺 base_url/api_key/model）")
    return base_url, model_name, api_key


#: 一次 LLM 原始调用的结构化结果（Issue #6079）。
#: 调用方不仅拿到文本，还能知道「实际用的模型」与是否发生静默回退，供
#: fill meta / 回执 / 台账识别降级轮次（不再把回退当有效备用模型轮）。
@dataclass(frozen=True)
class LLMCallResult:
    text: str
    model_used: str
    requested_model: str
    fallback: bool = False
    fallback_from: str = ""

    def per_fill_model(self) -> dict:
        """per-fill 维度记录：点名模型（requested）vs 实际使用（actual）。"""
        return {
            "requested": self.requested_model,
            "actual": self.model_used,
            "fallback": self.fallback,
            "fallback_from": self.fallback_from,
        }


def resolve_llm_candidates(hermes_cfg: dict, *, force_model: str = "") -> list[tuple[str, str, str]]:
    """解析本次调用的有序候选端点（第一条为点名/主模型，其后为池内备选）。

    点名 `force_model` 时：先在同一网关试点名模型，再退回主配置首判模型，最后按
    `fallback_providers` 顺序补池内模型——任一候选空返回/异常才切下一条。返回项为
    `(base_url, model, api_key)`，按 `(base_url, model)` 去重保序。
    """
    cfg = hermes_cfg if isinstance(hermes_cfg, dict) else {}
    base_url, primary_model, api_key = resolve_llm_endpoint(cfg, force_model="")
    named = str(force_model or "").strip()

    candidates: list[tuple[str, str, str]] = []
    if named:
        candidates.append((base_url, named, api_key))
        if primary_model and primary_model != named:
            candidates.append((base_url, primary_model, api_key))
    else:
        candidates.append((base_url, primary_model, api_key))

    for fb_url, fb_model, fb_key in _iter_fallback_providers(cfg):
        if not fb_url or not fb_key or not fb_model:
            continue
        cand = (fb_url, fb_model, fb_key)
        if all(c[0] != cand[0] or c[1] != cand[1] for c in candidates):
            candidates.append(cand)
    return candidates


def _do_chat_completion(*, base_url: str, model: str, api_key: str, prompt: str,
                        max_tokens: int, temperature: float, timeout: int,
                        caller: str = "") -> str:
    """单条 OpenAI 兼容 chat/completions 调用；上游/解析失败统一抛 LLMRequestError。"""
    model_name = model
    body = json.dumps({
        "model": model_name,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "thinking": {"type": "disabled"},
    }).encode("utf-8")
    req = urllib.request.Request(f"{base_url}/chat/completions", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {api_key}")
    _t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        _log.warning(f"llm call failed caller={caller or '-'} model={model_name} "
                     f"duration_ms={int((time.monotonic() - _t0) * 1000)} "
                     f"class=http_status status={e.code}")
        raise LLMRequestError(f"HTTP {e.code}: {e.reason}") from e
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        is_timeout = isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower()
        _log.warning(f"llm call failed caller={caller or '-'} model={model_name} "
                     f"duration_ms={int((time.monotonic() - _t0) * 1000)} "
                     f"class={'timeout' if is_timeout else 'network'} detail={type(reason).__name__}")
        raise LLMRequestError(str(e)) from e
    except LLMRequestError:
        raise
    except Exception as e:  # 响应非 JSON 等解析类失败
        _log.warning(f"llm call failed caller={caller or '-'} model={model_name} "
                     f"duration_ms={int((time.monotonic() - _t0) * 1000)} "
                     f"class=parse detail={type(e).__name__}")
        raise LLMRequestError(str(e)) from e
    out = ((data.get("choices") or [{}])[0].get("message", {}).get("content", "") or "").strip()
    _log.info(f"llm call caller={caller or '-'} model={model_name} "
              f"duration_ms={int((time.monotonic() - _t0) * 1000)} "
              f"status={status} out_chars={len(out)}")
    return out


def chat_completion_result(prompt: str, *, max_tokens: int = AI_FILL_MAX_TOKENS,
                           temperature: float = AI_FILL_TEMPERATURE,
                           timeout: int = AI_FILL_TIMEOUT_SECONDS,
                           force_model: str = "", caller: str = "") -> LLMCallResult:
    """结构化 LLM 调用（显式选择），返回 `LLMCallResult`（实际模型 + 回退标记）。

    每次调用返回 `LLMCallResult`；点名模型空返回/异常时按候选池逐条切换，成功项若
    非点名模型则 `fallback=true` 且 `fallback_from=<点名模型>`。全部候选失败抛
    `LLMRequestError`；配置缺失抛 `LLMConfigError`。

    注意：多 provider 回退仅在本显式入口生效；`chat_completion` 仍保持单端点语义，
    既有 autopilot / scene_env 调用方不会获得未记录的回退。
    """
    hermes_cfg = load_hermes_config()
    candidates = resolve_llm_candidates(hermes_cfg, force_model=force_model)
    requested_model = candidates[0][1]
    failures: list[str] = []
    for idx, (base_url, model_name, api_key) in enumerate(candidates):
        try:
            text = _do_chat_completion(
                base_url=base_url, model=model_name, api_key=api_key, prompt=prompt,
                max_tokens=max_tokens, temperature=temperature, timeout=timeout,
                caller=caller)
        except LLMRequestError as e:
            failures.append(f"{model_name}: {e}")
            _log.warning(f"llm candidate failed caller={caller or '-'} model={model_name} "
                         f"attempt={idx + 1}/{len(candidates)}")
            continue
        if not text:
            failures.append(f"{model_name}: empty response")
            _log.warning(f"llm candidate empty caller={caller or '-'} model={model_name} "
                         f"attempt={idx + 1}/{len(candidates)}")
            continue
        fallback = idx > 0
        return LLMCallResult(
            text=text,
            model_used=model_name,
            requested_model=requested_model,
            fallback=fallback,
            fallback_from=requested_model if fallback else "",
        )
    raise LLMRequestError("all candidate models failed: " + "; ".join(failures))


def chat_completion(prompt: str, *, max_tokens: int = AI_FILL_MAX_TOKENS,
                    temperature: float = AI_FILL_TEMPERATURE,
                    timeout: int = AI_FILL_TIMEOUT_SECONDS,
                    force_model: str = "", caller: str = "") -> str:
    """向后兼容入口：单端点调用并返回文本内容（已 strip）。

    保持 #6079 之前的语义：只解析一次端点、只调用一次，不引入多 provider 重试回退；
    需要结构化结果与回退标记的调用方改用 `chat_completion_result`。
    配置类失败抛 LLMConfigError；上游调用失败抛 LLMRequestError。
    `caller`：调用方标识（如 "skills.ai_fill"），仅用于接口日志归因，
    不参与请求。日志不含 api_key 与 prompt/正文内容（QA C2）。
    """
    hermes_cfg = load_hermes_config()
    base_url, model_name, api_key = resolve_llm_endpoint(hermes_cfg, force_model=force_model)
    return _do_chat_completion(
        base_url=base_url, model=model_name, api_key=api_key, prompt=prompt,
        max_tokens=max_tokens, temperature=temperature, timeout=timeout, caller=caller)


#: 台账轮次状态（Issue #6079）。
FILL_STATUS_VALID = "valid"
FILL_STATUS_DEGRADED = "degraded"
FILL_STATUS_INVALID = "invalid"
#: 只有 valid 轮计为有效备用模型轮；降级/无效轮不计数。
COUNT_AS_BACKUP_ROUND = "counts_as_backup_round"


def _prompt_hash(prompt: str) -> str:
    """prompt 稳定哈希：识别「同模型同 prompt 重问」的台账键。"""
    return hashlib.sha1((prompt or "").encode("utf-8")).hexdigest()[:16]


def build_fill_record(result: LLMCallResult, prompt: str, *, fill_round=None) -> dict:
    """把一次调用结果落成 per-fill 台账记录（requested vs actual + 回退标记）。

    生产侧由 `skills.ai_fill` 的 LLM 填写路径调用并并入 fill meta。`per_fill_model`
    是 requested/actual/fallback 的唯一来源，记录体内不再重复拼装同名字段。
    """
    record = {
        "model_used": result.model_used,
        "requested_model": result.requested_model,
        "fallback": result.fallback,
        "fallback_from": result.fallback_from,
        "per_fill_model": result.per_fill_model(),
        "prompt_hash": _prompt_hash(prompt),
    }
    if fill_round is not None:
        record["fill_round"] = fill_round
    return record


def classify_fill_rounds(records) -> list[dict]:
    """逐轮判定台账有效性：回退=降级、同模型同 prompt 重问=无效。

    - 与更早轮次同 `(model_used, prompt_hash)` → 同模型同 prompt 重问，判 `invalid`；
      若该轮本身是回退轮（如点名模型失败后回退首判模型、而首判模型已就同 prompt
      答过），`invalid_reason="same_model_same_prompt_reask"`，否则 `duplicate_model_prompt`；
    - 其余回退轮判 `degraded`（不同模型接续，不算有效备用轮）；
    - 未回退轮判 `valid`。
    只有 `valid` 轮 `counts_as_backup_round=true`，降级/无效轮不计有效备用模型轮。
    """
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for raw in records or []:
        row = dict(raw or {})
        pm = row.get("per_fill_model")
        pm = pm if isinstance(pm, dict) else {}
        model = row.get("model_used") or pm.get("actual") or ""
        fallback = bool(row.get("fallback") if "fallback" in row else pm.get("fallback"))
        prompt_hash = str(row.get("prompt_hash") or "")
        key = (model, prompt_hash)
        reason = ""
        if prompt_hash and key in seen:
            status = FILL_STATUS_INVALID
            reason = "same_model_same_prompt_reask" if fallback else "duplicate_model_prompt"
        elif fallback:
            status = FILL_STATUS_DEGRADED
        else:
            status = FILL_STATUS_VALID
        if prompt_hash:
            seen.add(key)
        row["status"] = status
        row["invalid_reason"] = reason
        row[COUNT_AS_BACKUP_ROUND] = status == FILL_STATUS_VALID
        out.append(row)
    return out


def aggregate_model_used(records) -> dict:
    """step/run 聚合：实际模型清单 + 有效备用模型轮计数（vod 运行时契约入口）。"""
    rows = classify_fill_rounds(records)
    model_used: list[str] = []
    valid_model_used: list[str] = []
    for row in rows:
        model = row.get("model_used") or ""
        if model and model not in model_used:
            model_used.append(model)
        if row.get(COUNT_AS_BACKUP_ROUND) and model and model not in valid_model_used:
            valid_model_used.append(model)
    return {
        "model_used": model_used,
        "valid_model_used": valid_model_used,
        "valid_backup_round_count": sum(1 for r in rows if r.get(COUNT_AS_BACKUP_ROUND)),
        "degraded_round_count": sum(1 for r in rows if r.get("status") == FILL_STATUS_DEGRADED),
        "invalid_round_count": sum(1 for r in rows if r.get("status") == FILL_STATUS_INVALID),
    }


__all__ = [
    "AI_FILL_MAX_TOKENS",
    "AI_FILL_TEMPERATURE",
    "AI_FILL_TIMEOUT_SECONDS",
    "COUNT_AS_BACKUP_ROUND",
    "DEFAULT_MODEL",
    "FILL_STATUS_DEGRADED",
    "FILL_STATUS_INVALID",
    "FILL_STATUS_VALID",
    "LLMCallResult",
    "LLMConfigError",
    "LLMRequestError",
    "aggregate_model_used",
    "build_fill_record",
    "chat_completion",
    "chat_completion_result",
    "classify_fill_rounds",
    "load_hermes_config",
    "resolve_llm_candidates",
    "resolve_llm_endpoint",
]
