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

AI_FILL_MAX_TOKENS = int(os.environ.get("GRAPE_AI_FILL_MAX_TOKENS", "16000"))
AI_FILL_TEMPERATURE = float(os.environ.get("GRAPE_AI_FILL_TEMPERATURE", "0.2"))
AI_FILL_TIMEOUT_SECONDS = int(os.environ.get("GRAPE_AI_FILL_TIMEOUT_SECONDS", "180"))

_log = logging.getLogger("grape.llm")


class LLMConfigError(RuntimeError):
    pass


class LLMRequestError(RuntimeError):
    pass


ENV_BASE_URL = "GRAPE_LLM_BASE_URL"
ENV_MODEL = "GRAPE_LLM_MODEL"
ENV_API_KEY = "GRAPE_LLM_API_KEY"
ENV_KEY_ENV = "GRAPE_LLM_API_KEY_ENV"


def _config_from_env() -> dict:
    """按部署环境变量拼一份与 hermes config.yaml 同形的配置。

    容器部署里没有 `~/.hermes`：控制面进程不等同于装了 hermes 的 worker 节点，
    平台侧的 AI 填写与润色仍要能配到同一个 OpenAI 兼容网关。
    """
    base_url = str(os.environ.get(ENV_BASE_URL) or "").strip().rstrip("/")
    if not base_url:
        return {}
    model_cfg: dict = {"base_url": base_url}
    model = str(os.environ.get(ENV_MODEL) or "").strip()
    if model:
        model_cfg["model"] = model
    key_env = str(os.environ.get(ENV_KEY_ENV) or "").strip()
    if key_env:
        model_cfg["key_env"] = key_env
    else:
        api_key = str(os.environ.get(ENV_API_KEY) or "").strip()
        if api_key:
            model_cfg["api_key"] = api_key
    return {"model": model_cfg}


def _config_from_system_credential() -> dict:
    """取管理后台配置的系统级 LLM 凭据，与沙箱侧用的是同一张表、同一套解密。"""
    from src.domains.mgmt.public import system_llm_credential_row
    from src.kernel.crypto import decrypt

    row = system_llm_credential_row("common")
    if not row:
        return {}
    _provider, api_key_enc, base_url, model = (tuple(row) + ("",) * 4)[:4]
    base_url = str(base_url or "").strip().rstrip("/")
    if not base_url:
        return {}
    model_cfg: dict = {"base_url": base_url}
    model = str(model or "").strip()
    if model:
        model_cfg["model"] = model
    if api_key_enc:
        model_cfg["api_key"] = decrypt(api_key_enc)
    return {"model": model_cfg}


def load_hermes_config() -> dict:
    import yaml

    from src.kernel.hermes_home import hermes_home as _hermes_home_path
    hermes_home = _hermes_home_path()
    cfg_path = os.path.join(hermes_home, "config.yaml")
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        pass
    except Exception as e:
        raise LLMConfigError(f"无法读取 LLM 配置: {e}") from e

    try:
        cfg = _config_from_system_credential()
    except Exception as e:
        _log.debug(f"llm config: system credential unavailable: {e}")
        cfg = {}
    source = "system credential"
    if not cfg:
        cfg = _config_from_env()
        source = ENV_BASE_URL
    if cfg:
        _log.info(f"llm config: {cfg_path} absent, using {source}")
        return cfg
    raise LLMConfigError(
        f"AI 服务未配置：请在管理后台配置系统级 LLM 凭据，"
        f"或设置 {ENV_BASE_URL}（可选 {ENV_MODEL}、{ENV_API_KEY}）") from None


def _resolve_api_key(raw_key: str) -> str:
    raw_key = str(raw_key or "")
    if raw_key.startswith("${") and raw_key.endswith("}"):
        return os.environ.get(raw_key[2:-1], "")
    return raw_key


def _resolve_fb_api_key(fb: dict) -> str:
    key_env = str(fb.get("key_env", "") or "")
    if key_env:
        return os.environ.get(key_env, "")
    return _resolve_api_key(fb.get("api_key", ""))


def _iter_fallback_providers(cfg: dict):
    for fb in cfg.get("fallback_providers", []) or []:
        fb = fb or {}
        url = str(fb.get("base_url", "") or "").rstrip("/")
        model = str(fb.get("model") or "")
        yield url, model, _resolve_fb_api_key(fb)


def resolve_llm_endpoint(hermes_cfg: dict, *, force_model: str = "") -> tuple[str, str, str]:
    cfg = hermes_cfg if isinstance(hermes_cfg, dict) else {}
    model_cfg = cfg.get("model", {}) or {}
    base_url = str(model_cfg.get("base_url", "") or "").rstrip("/")
    cfg_model = str(model_cfg.get("model") or model_cfg.get("default") or "")
    model_name = force_model or cfg_model or DEFAULT_MODEL
    api_key = _resolve_api_key(model_cfg.get("api_key", ""))
    _key_env = str(model_cfg.get("key_env") or "")
    if not api_key and _key_env:
        api_key = os.environ.get(_key_env, "")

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


@dataclass(frozen=True)
class LLMCallResult:
    text: str
    model_used: str
    requested_model: str
    fallback: bool = False
    fallback_from: str = ""

    def per_fill_model(self) -> dict:
        return {
            "requested": self.requested_model,
            "actual": self.model_used,
            "fallback": self.fallback,
            "fallback_from": self.fallback_from,
        }


def resolve_llm_candidates(hermes_cfg: dict, *, force_model: str = "") -> list[tuple[str, str, str]]:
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
    except Exception as e:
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
    hermes_cfg = load_hermes_config()
    base_url, model_name, api_key = resolve_llm_endpoint(hermes_cfg, force_model=force_model)
    return _do_chat_completion(
        base_url=base_url, model=model_name, api_key=api_key, prompt=prompt,
        max_tokens=max_tokens, temperature=temperature, timeout=timeout, caller=caller)


FILL_STATUS_VALID = "valid"
FILL_STATUS_DEGRADED = "degraded"
FILL_STATUS_INVALID = "invalid"
COUNT_AS_BACKUP_ROUND = "counts_as_backup_round"


def _prompt_hash(prompt: str) -> str:
    return hashlib.sha1((prompt or "").encode("utf-8")).hexdigest()[:16]


def build_fill_record(result: LLMCallResult, prompt: str, *, fill_round=None) -> dict:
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
