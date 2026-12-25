from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

__all__ = [
    "read_hermes_model_config",
    "parse_hermes_config",
    "check_models_against_gateway",
    "minimal_model_call",
    "read_opencode_model_config",
    "validate_engine_model",
    "probe_engine_model_call",
    "is_model_not_found_error",
    "split_model_prefix",
    "MODEL_CHECK_DISABLED_ENV",
    "main",
]

try:
    import yaml as _yaml
except ImportError:
    _yaml = None

ENV_PATTERN = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
HERMES_HOME_ENV = "HERMES_HOME"
GATEWAY_TIMEOUT = 8
GATEWAY_RETRIES = 1



def _strip_comment(line: str) -> str:
    out, quote = [], ""
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
    return "".join(out).rstrip()


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    return s


def _split_flow_items(s: str) -> list:
    items, depth, quote, cur = [], 0, "", []
    for ch in s:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        if ch == "," and depth == 0:
            items.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _split_key_value(s: str) -> tuple[str, str]:
    depth, quote = 0, ""
    for i, ch in enumerate(s):
        if quote:
            if ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        elif ch == ":" and depth == 0:
            return s[:i].strip(), s[i + 1:].strip()
    return "", ""


def _parse_scalar_or_flow(s: str, warnings: list | None = None):
    s = s.strip()
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        result = {}
        if not inner:
            return result
        for item in _split_flow_items(inner):
            k, v = _split_key_value(item)
            if not k:
                raise ValueError(f"cannot parse flow mapping item: {item!r}")
            result[_unquote(k)] = _parse_scalar_or_flow(v, warnings)
        return result
    if s.startswith("[") and s.endswith("]"):
        # Issue #3874：流式列表同样降级为非阻断 warning（返回空串占位）。
        msg = ("fallback parser cannot parse YAML flow sequences (value: %r); "
               "that value is skipped and model validation may be incomplete" % s)
        if warnings is not None:
            warnings.append(msg)
        else:
            sys.stderr.write(f"Warning: {msg}\n")
        return ""
    return _unquote(s)


def _fallback_parse(text: str, warnings: list | None = None) -> dict:
    emit_to_stderr = warnings is None
    if warnings is None:
        warnings = []
    lines = []
    for raw in text.splitlines():
        content = _strip_comment(raw.rstrip("\n"))
        if not content.strip():
            continue
        indent = len(content) - len(content.lstrip(" "))
        if "\t" in content[:indent + 1]:
            raise ValueError("fallback parser does not support tab indentation")
        lines.append((indent, content.strip()))

    def _is_item(content: str) -> bool:
        return content == "-" or content.startswith("- ")

    def parse_seq(i: int, indent: int):
        warnings.append(
            "fallback parser parsed YAML block sequences (line: %r) in degraded mode; "
            "model validation may be incomplete" % lines[i][1])
        items = []
        while i < len(lines):
            cur_indent, content = lines[i]
            if cur_indent < indent:
                break
            if cur_indent > indent:
                raise ValueError(f"unexpected indent at line: {content!r}")
            if not _is_item(content):
                break
            rest = content[1:].strip()
            if not rest:
                if i + 1 < len(lines) and lines[i + 1][0] > indent:
                    child, i = parse_block(i + 1, lines[i + 1][0])
                    items.append(child)
                else:
                    items.append("")
                    i += 1
                continue
            if rest[0] in "{[":
                items.append(_parse_scalar_or_flow(rest))
                i += 1
                continue
            k, v = _split_key_value(rest)
            if not k:
                items.append(_unquote(rest))
                i += 1
                continue
            item = {}
            if v:
                item[_unquote(k)] = _parse_scalar_or_flow(v)
                i += 1
            else:
                item[_unquote(k)] = {}
                i += 1
            # 同一项的其余键（`- provider: p1` 之后的 `  model: m1` 等）
            if i < len(lines) and lines[i][0] > indent and not _is_item(lines[i][1]):
                more, i = parse_block(i, lines[i][0])
                if isinstance(more, dict):
                    item.update(more)
            items.append(item)
        return items, i

    def parse_block(i: int, indent: int):
        if i < len(lines) and lines[i][0] == indent and _is_item(lines[i][1]):
            return parse_seq(i, indent)
        result = {}
        while i < len(lines):
            cur_indent, content = lines[i]
            if cur_indent < indent:
                break
            if cur_indent > indent:
                raise ValueError(f"unexpected indent at line: {content!r}")
            if _is_item(content):
                raise ValueError("fallback parser: sequence item inside mapping block")
            k, v = _split_key_value(content)
            if not k:
                raise ValueError(f"cannot parse line: {content!r}")
            if v:
                result[_unquote(k)] = _parse_scalar_or_flow(v, warnings)
                i += 1
            else:
                if i + 1 < len(lines) and lines[i + 1][0] > cur_indent:
                    child, i = parse_block(i + 1, lines[i + 1][0])
                    result[_unquote(k)] = child
                else:
                    result[_unquote(k)] = {}
                    i += 1
        return result, i

    if not lines:
        return {}
    parsed, _ = parse_block(0, lines[0][0])
    if emit_to_stderr:
        for w in warnings:
            sys.stderr.write(f"Warning: {w}\n")
    return parsed


def parse_hermes_config(text: str, warnings: list | None = None) -> dict:
    if _yaml is not None:
        loaded = _yaml.safe_load(text)
        return loaded if isinstance(loaded, dict) else {}
    return _fallback_parse(text, warnings)



def _resolve_env_value(raw, env) -> str:
    if raw is None:
        return ""
    s = str(raw).strip()
    m = ENV_PATTERN.match(s)
    return env.get(m.group(1), "") if m else s


def _resolve_entry_key(entry: dict, env, key_env_first: bool = True) -> str:
    key_env = entry.get("key_env")
    if key_env_first and key_env:
        return _resolve_env_value("${%s}" % key_env, env)
    return (_resolve_env_value(entry.get("api_key"), env)
            or _resolve_env_value("${%s}" % key_env if key_env else None, env))


def _resolve_gateway(model_cfg: dict, cfg: dict, env) -> tuple[str, str]:
    base_url = str(model_cfg.get("base_url") or "").strip().rstrip("/")
    api_key = _resolve_env_value(model_cfg.get("api_key"), env)
    if not api_key:
        provider_name = str(model_cfg.get("provider") or "").strip()
        providers = cfg.get("providers") or {}
        if isinstance(providers, dict) and provider_name:
            p = providers.get(provider_name)
            if isinstance(p, dict):
                api_key = _resolve_entry_key(p, env, key_env_first=True)
                base_url = base_url or str(p.get("api") or "").strip().rstrip("/")
    return base_url, api_key


def _resolve_provider_gateway(provider_name: str, cfg: dict, env) -> tuple[str, str]:
    providers = cfg.get("providers") or {}
    if not isinstance(providers, dict) or not provider_name:
        return "", ""
    p = providers.get(provider_name)
    if not isinstance(p, dict):
        return "", ""
    url = str(p.get("api") or p.get("base_url") or "").strip().rstrip("/")
    return url, _resolve_entry_key(p, env, key_env_first=True)


def _fallback_entries(cfg: dict, warnings: list) -> list[dict]:
    out: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for key in ("fallback_providers", "fallback_model"):
        raw = cfg.get(key)
        if isinstance(raw, str) and raw.strip():
            # 旧键 `fallback_model` 的历史写法是裸模型名标量；同样纳入校验（网关回落主网关）
            candidates = [{"model": raw.strip()}]
        elif isinstance(raw, dict):
            candidates = [raw]
        elif isinstance(raw, list):
            candidates = raw
        else:
            if raw not in (None, "", [], {}):
                warnings.append("%s 不是列表/映射，已跳过（格式无法识别）" % key)
            continue
        for entry in candidates:
            if not isinstance(entry, dict):
                warnings.append("%s 含非映射条目，已跳过" % key)
                continue
            provider = str(entry.get("provider") or "").strip()
            model = str(entry.get("model") or "").strip()
            if not model:
                continue
            base_url = str(entry.get("base_url") or "").strip().rstrip("/")
            ident = (provider.lower(), model.lower(), base_url.lower())
            if ident in seen:
                continue
            seen.add(ident)
            out.append({"provider": provider, "model": model,
                        "base_url": base_url, "raw": entry})
    return out


def _resolve_fallback_gateway(entry: dict, cfg: dict, env, default_url: str,
                              default_key: str) -> tuple[str, str]:
    raw = entry.get("raw") or {}
    base_url = entry.get("base_url") or ""
    api_key = _resolve_entry_key(raw, env, key_env_first=False)
    if not api_key:
        api_key_env = str(raw.get("api_key_env") or "").strip()
        if api_key_env:
            api_key = env.get(api_key_env, "")
    if base_url:
        if not api_key and default_url and base_url.rstrip("/") == default_url.rstrip("/"):
            api_key = default_key
        return base_url, api_key
    p_url, p_key = _resolve_provider_gateway(entry.get("provider") or "", cfg, env)
    if p_url:
        return p_url, (api_key or p_key)
    return default_url, (api_key or default_key)


def _collect_key_env_names(cfg: dict) -> list[str]:
    """收集 config 中所有 `key_env` / `api_key_env` 指名的环境变量（去重、保序）。

    Issue #6021：provider_check 需要在 targets 解析不到 api_key 时兜底判断
    「配置声明的 key 环境变量是否已由调用环境提供」。解析器只把已解析出 key 的
    网关放进 targets，未附带 key_env 名字，故在读取视角里显式暴露。
    """
    names: list[str] = []
    seen: set[str] = set()

    def _add(entry) -> None:
        if not isinstance(entry, dict):
            return
        for _k in ("key_env", "api_key_env"):
            v = str(entry.get(_k) or "").strip()
            if v and v not in seen:
                seen.add(v)
                names.append(v)

    _add(cfg.get("model"))
    for _key in ("providers", "model_aliases", "custom_providers"):
        block = cfg.get(_key)
        items = block.values() if isinstance(block, dict) else (
            block if isinstance(block, list) else [])
        for entry in items:
            _add(entry)
    for _key in ("fallback_providers", "fallback_model"):
        block = cfg.get(_key)
        items = block if isinstance(block, list) else (
            [block] if isinstance(block, dict) else [])
        for entry in items:
            _add(entry)
    return names


def read_hermes_model_config(hermes_home: str | None = None, env: dict | None = None) -> dict | None:
    """读取 hermes 模型配置，返回统一校验视角。

    返回 None = config.yaml 不存在（调用方跳过校验）。返回结构：
      {
        "config_path": str,
        "default_model": str,
        "targets": [{"base_url": str, "api_key": str, "models": [str, ...]}],  # 按网关分组
        "warnings": [str, ...],  # 无法解析的别名/自定义 provider（不阻断，仅提示）
        "key_env_names": [str, ...],  # config 中 key_env/api_key_env 指名的环境变量
      }
    模型名全集 = model.default + model_aliases[*].model + custom_providers[*].model
    （Spec 风险缓解：校验 default 与显式 model_aliases/custom_providers.model 全集，
    防别名绕过校验）。
    """
    env = dict(os.environ) if env is None else env
    home = hermes_home or os.path.expanduser(os.environ.get(HERMES_HOME_ENV, "~/.hermes"))
    config_path = os.path.join(home, "config.yaml")
    if not os.path.isfile(config_path):
        return None
    parse_warnings: list[str] = []
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = parse_hermes_config(f.read(), parse_warnings)
    except Exception as e:
        return {"config_path": config_path, "default_model": "", "targets": [],
                "warnings": [f"cannot parse config.yaml ({e}); validation skipped"],
                "key_env_names": []}

    # 对齐 hermes `_normalize_root_model_keys`：兼容 configure-model.sh 实际产出的
    # 「顶层 provider/base_url/api_base + 标量 model」写法。hermes 加载时自动归位为
    # model:{default, provider, base_url}；grape 侧此前没归位 → 标量 model 使
    # isinstance(cfg["model"], dict) 为假 → default_model 空、网关解析为空
    # → 误判 "provider not usable: no (base_url, api_key) target
    # (model.default is not configured)" → 引擎注册被拒（healthy=0）。
    # 归位只在 model.* 为空时兜底，不覆盖显式配置（与 hermes 语义一致）。
    model_cfg = cfg.get("model")
    if isinstance(model_cfg, str):
        model_cfg = {"default": model_cfg}
    elif isinstance(model_cfg, dict):
        model_cfg = dict(model_cfg)
    else:
        model_cfg = {}
    for _k in ("provider", "base_url"):
        _v = str(cfg.get(_k) or "").strip()
        if not model_cfg.get(_k) and _v:
            model_cfg[_k] = _v
    if not model_cfg.get("base_url"):
        _ab = str(cfg.get("api_base") or "").strip()
        if _ab:
            model_cfg["base_url"] = _ab
    default_model = str(model_cfg.get("default") or "").strip()
    base_url, api_key = _resolve_gateway(model_cfg, cfg, env)

    targets: list[dict] = []

    def _target(b: str, k: str) -> dict | None:
        if not b:
            return None
        for t in targets:
            if t["base_url"] == b and t["api_key"] == k:
                return t
        if not k:
            warnings.append(f"gateway {b} has no resolvable api_key; its models are not validated")
            return None
        t = {"base_url": b, "api_key": k, "models": []}
        targets.append(t)
        return t

    warnings: list[str] = list(parse_warnings)
    if default_model:
        t = _target(base_url, api_key)
        if t:
            t["models"].append(default_model)
    else:
        warnings.append("model.default is not configured; default model is not validated")

    aliases = cfg.get("model_aliases") if isinstance(cfg.get("model_aliases"), dict) else {}
    for alias, a_cfg in aliases.items():
        if not isinstance(a_cfg, dict):
            continue
        alias_model = str(a_cfg.get("model") or "").strip()
        if not alias_model:
            continue
        a_url = str(a_cfg.get("base_url") or "").strip().rstrip("/")
        a_key = _resolve_env_value(a_cfg.get("api_key"), env)
        if not a_url or (a_url == base_url and not a_key):
            a_url, a_key = base_url, (a_key or api_key)
        t = _target(a_url, a_key)
        if t and alias_model not in t["models"]:
            t["models"].append(alias_model)

    custom = cfg.get("custom_providers") or {}
    custom_items = custom.values() if isinstance(custom, dict) else (
        custom if isinstance(custom, list) else [])
    for c in custom_items:
        if not isinstance(c, dict):
            continue
        c_model = str(c.get("model") or "").strip()
        if not c_model:
            continue
        c_url = str(c.get("base_url") or c.get("api") or "").strip().rstrip("/")
        c_key = _resolve_entry_key(c, env, key_env_first=False)
        t = _target(c_url, c_key)
        if t and c_model not in t["models"]:
            t["models"].append(c_model)

    for entry in _fallback_entries(cfg, warnings):
        f_url, f_key = _resolve_fallback_gateway(entry, cfg, env, base_url, api_key)
        t = _target(f_url, f_key)
        if t and entry["model"] not in t["models"]:
            t["models"].append(entry["model"])

    return {"config_path": config_path, "default_model": default_model,
            "targets": targets, "warnings": warnings,
            "key_env_names": _collect_key_env_names(cfg)}


def gateway_models_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/models"):
        return base
    return base + ("/models" if base.endswith("/v1") else "/v1/models")


def gateway_chat_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + ("/chat/completions" if base.endswith("/v1") else "/v1/chat/completions")


def _parse_models_payload(text: str) -> list[str]:
    try:
        payload = json.loads(text)
    except Exception:
        raise ValueError("gateway /v1/models returned non-JSON payload")
    items = None
    if isinstance(payload, dict):
        items = payload.get("data")
        if items is None and isinstance(payload.get("models"), list):
            items = payload["models"]
    elif isinstance(payload, list):
        items = payload
    if not isinstance(items, list):
        raise ValueError("gateway /v1/models payload has unexpected shape")
    ids = []
    for it in items:
        mid = it.get("id") if isinstance(it, dict) else it
        if mid:
            ids.append(str(mid))
    return ids


def _default_fetch(url: str, api_key: str, timeout: float, method: str = "GET", body: dict | None = None):
    req = urllib.request.Request(url, method=method)
    if api_key:
        req.add_header("Authorization", "Bearer %s" % api_key)
    if body is not None:
        req.add_header("Content-Type", "application/json")
        req.data = json.dumps(body).encode("utf-8")
    last_err = None
    for _ in range(GATEWAY_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", errors="replace")
        except Exception as e:
            last_err = e
    raise ConnectionError(str(last_err))


def check_models_against_gateway(config: dict, fetch=None, timeout: float = GATEWAY_TIMEOUT) -> dict:
    fetch = fetch or _default_fetch
    detail, misaligned = [], []
    for t in config.get("targets", []):
        url = gateway_models_url(t["base_url"])
        try:
            status, text = fetch(url, t["api_key"], timeout)
        except Exception as e:
            detail.append({"base_url": t["base_url"], "status": "unreachable", "error": str(e),
                           "models": t["models"]})
            continue
        if status >= 500 or status in (408, 429):
            detail.append({"base_url": t["base_url"], "status": "unreachable",
                           "error": "HTTP %s" % status, "models": t["models"]})
            continue
        if status != 200:
            detail.append({"base_url": t["base_url"], "status": "http_error",
                           "error": "HTTP %s" % status, "models": t["models"]})
            continue
        try:
            available = _parse_models_payload(text)
        except ValueError as e:
            detail.append({"base_url": t["base_url"], "status": "invalid_response",
                           "error": str(e), "models": t["models"]})
            continue
        missing = [m for m in t["models"] if m not in available]
        detail.append({"base_url": t["base_url"], "status": "ok" if not missing else "misaligned",
                       "configured": t["models"], "available": available, "missing": missing})
        if missing:
            misaligned.append({"base_url": t["base_url"], "missing": missing, "available": available})

    if misaligned:
        status = "misaligned"
    elif any(d["status"] == "unreachable" for d in detail):
        status = "unreachable"
    elif not detail:
        status = "no_validatable_target"
    else:
        status = "ok"
    return {"status": status, "detail": detail,
            "warnings": list(config.get("warnings", []))}


# ===== 探活期最小模型调用（Seam B 后端，Issue #2545）=====

def minimal_model_call(config: dict, timeout: float = GATEWAY_TIMEOUT, post=None) -> tuple[bool, dict]:
    targets = config.get("targets") or []
    if not targets:
        return True, {"model_call": "skipped: no gateway target"}
    t = targets[0]
    model = config.get("default_model") or ""
    if not model or not t.get("api_key"):
        return True, {"model_call": "skipped: model or api_key unresolved"}
    post = post or (lambda url, key, to, body: _default_fetch(url, key, to, method="POST", body=body))
    url = gateway_chat_url(t["base_url"])
    body = {"model": model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1}
    try:
        status, text = post(url, t["api_key"], timeout, body)
    except Exception:
        return True, {"model_call": "skipped: network unreachable"}
    low = text.lower()
    if status == 200:
        return True, {"model_call": "ok", "model": model}
    if status == 404 or "model not found" in low or "model_not_found" in low:
        return False, {"model_call": "model_not_found: %s" % model}
    return True, {"model_call": "http_%s (not model-not-found, ignored)" % status}


# ===== Issue #3820：opencode 模型名对齐校验（启动/注册 + 探活共用）=====

MODEL_CHECK_DISABLED_ENV = "GRAPE_MODEL_CHECK_DISABLED"
MODEL_CHECK_SKIPPED_MARKER = "模型检查已跳过（人工指定）"
_OPENCODE_ENV_REF = re.compile(r"^\{env:([A-Za-z_][A-Za-z0-9_]*)\}$")
_OPENCODE_FILE_REF = re.compile(r"^\{file:([^}]+)\}$")
_TRUTHY = ("1", "true", "yes", "on")
_MODEL_MISSING_RE = re.compile(r"model[\s_-]*(?:is\s+)?not[\s_-]*found", re.I)
_MODEL_CODE_RE = re.compile(r"model[_\-]not[_\-]?found|model[_\-]?not[_\-]found", re.I)
_MODEL_404_CONTEXT_RE = re.compile(r"\b404\b|\bnot\s*found\s*:|\bnotfound(?:error)?\b", re.I)


def is_model_not_found_error(text: str) -> bool:
    raw = str(text or "")
    if not raw.strip():
        return False
    if _MODEL_CODE_RE.search(raw):
        return True
    return bool(_MODEL_MISSING_RE.search(raw) and _MODEL_404_CONTEXT_RE.search(raw))


def _is_truthy(value) -> bool:
    return str(value or "").strip().lower() in _TRUTHY


def _model_check_disabled(env=None) -> bool:
    if _is_truthy(os.environ.get(MODEL_CHECK_DISABLED_ENV)):
        return True
    if env is None or env is os.environ:
        return False
    return _is_truthy(env.get(MODEL_CHECK_DISABLED_ENV))


def opencode_config_path(config_path: str | None = None) -> str:
    if config_path:
        return config_path
    base = os.path.expanduser("~/.config/opencode")
    for name in ("opencode.json", "opencode.jsonc"):
        candidate = os.path.join(base, name)
        if os.path.isfile(candidate):
            return candidate
    return os.path.join(base, "opencode.json")


def _strip_jsonc(text: str) -> str:
    lines = []
    for line in text.splitlines():
        in_single = in_double = False
        cut = len(line)
        i = 0
        while i < len(line):
            ch = line[i]
            if ch == '"' and not in_single:
                in_double = not in_double
            elif ch == "'" and not in_double:
                in_single = not in_single
            elif not in_single and not in_double and ch == "/" and i + 1 < len(line) \
                    and line[i + 1] == "/":
                cut = i
                break
            i += 1
        lines.append(line[:cut])
    return re.sub(r",(\s*[}\]])", r"\1", "\n".join(lines))


def _read_opencode_key_file(ref: str, config_dir: str | None, warnings: list | None) -> str:
    """读取 `{file:path}` 引用的密钥文件内容。

    相对路径按配置文件所在目录解析（opencode 自身规则）；读不到时与 opencode
    一致按空密钥处理，并留一条可诊断告警——单个引用失败不阻断其余网关的校验。
    """
    path = os.path.expanduser(ref.strip())
    if not os.path.isabs(path):
        path = os.path.join(config_dir or "", path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError) as e:
        if warnings is not None:
            warnings.append("opencode apiKey file %s cannot be read (%s); its gateway is not validated"
                            % (path, e))
        return ""


def _resolve_opencode_key(raw, env, config_dir: str | None = None,
                          warnings: list | None = None) -> str:
    if raw is None:
        return ""
    s = str(raw).strip()
    for pattern in (_OPENCODE_ENV_REF, ENV_PATTERN):
        m = pattern.match(s)
        if m:
            return env.get(m.group(1), "")
    m = _OPENCODE_FILE_REF.match(s)
    if m:
        return _read_opencode_key_file(m.group(1), config_dir, warnings)
    return s


def _opencode_models(provider: dict) -> list[str]:
    models = provider.get("models")
    out: list[str] = []
    if isinstance(models, dict):
        out = [str(k) for k in models if str(k)]
    elif isinstance(models, list):
        for item in models:
            if isinstance(item, dict) and item.get("id"):
                out.append(str(item["id"]))
            elif isinstance(item, str) and item:
                out.append(item)
    return out


def split_model_prefix(model: str, provider_ids=None) -> tuple[str, str]:
    raw = str(model or "").strip()
    head, sep, rest = raw.partition("/")
    if not sep or not head or not rest:
        return "", raw
    if provider_ids is None:
        return head, rest
    try:
        known = {str(p).strip().lower() for p in provider_ids if str(p).strip()}
    except TypeError:
        known = set()
    if not known or head.lower() in known:
        return head, rest
    return "", raw


def _opencode_candidate_paths() -> list[str]:
    base = os.path.expanduser("~/.config/opencode")
    return [os.path.join(base, n) for n in ("opencode.json", "opencode.jsonc")]


def _peek_opencode_model(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
        try:
            cfg = json.loads(raw)
        except ValueError:
            cfg = json.loads(_strip_jsonc(raw))
        return str((cfg or {}).get("model") or "").strip() if isinstance(cfg, dict) else ""
    except Exception:
        return ""


def _pick_opencode_config(path: str, explicit: str | None) -> tuple[str, str]:
    if explicit:
        return path, ""
    candidates = _opencode_candidate_paths()
    others = [p for p in candidates if os.path.isfile(p) and p != path]
    other = others[0] if others else ""
    if other and not _peek_opencode_model(path) and _peek_opencode_model(other):
        return other, path
    return path, other


def read_opencode_model_config(config_path: str | None = None,
                               env: dict | None = None) -> dict | None:
    env = dict(os.environ) if env is None else env
    path = opencode_config_path(config_path)
    if not os.path.isfile(path):
        return None
    chosen, alt = _pick_opencode_config(path, config_path)
    path = chosen
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
        try:
            cfg = json.loads(raw)
        except ValueError:
            cfg = json.loads(_strip_jsonc(raw))
    except Exception as e:
        return {"config_path": path, "default_model": "", "targets": [], "local_issues": [],
                "warnings": ["cannot parse opencode config (%s); validation skipped" % e]}
    if not isinstance(cfg, dict):
        return {"config_path": path, "default_model": "", "targets": [], "local_issues": [],
                "warnings": ["opencode config root is not an object; validation skipped"]}

    # V2 把 provider 表放在 `providers`（复数）、端点/密钥放在 provider 的 `settings`；
    # V1 是 `provider`（单数）+ `options`。两者解析到同一份 providers/字段视图，下游一致。
    providers_cfg = cfg.get("providers")
    if not isinstance(providers_cfg, dict) or not providers_cfg:
        providers_cfg = cfg.get("provider")
    providers: dict = providers_cfg if isinstance(providers_cfg, dict) else {}
    provider_ids = {str(k) for k in providers}

    raw_model = str(cfg.get("model") or "").strip()
    provider_id, default_model = split_model_prefix(raw_model, provider_ids)
    if not provider_id:
        # Issue #3822 审查 Required：顶层 `model` 恒为 opencode 的 `provider/model-id` 写法，
        # provider 段未在 `provider` 块声明（内置 provider 形态，如 `deepseek/<id>`）时
        # split 会原样保留整串 → 探活/比对把带前缀名发给网关 → 404 Model not found 误判
        # unhealthy。此处仍剥前缀取裸 id，provider_id 留空（跳过「provider not found」误告警）。
        head, sep, rest = raw_model.partition("/")
        if sep and head and rest:
            default_model = rest
    default_model = default_model.strip()

    targets: list[dict] = []
    warnings: list[str] = []
    if alt:
        warnings.append("检测到两份 opencode 配置（%s / %s），本次按生效的一份（%s）校验；"
                        "两份不一致时请人工确认实际生效配置" % (path, alt, path))
    local_issues: list[dict] = []

    declared_provider = provider_id
    if not declared_provider and default_model:
        _dict_providers = [str(k) for k, v in providers.items() if isinstance(v, dict)]
        if len(_dict_providers) == 1:
            declared_provider = _dict_providers[0]

    def _target(base_url: str, api_key: str) -> dict | None:
        if not base_url:
            return None
        for t in targets:
            if t["base_url"] == base_url and t["api_key"] == api_key:
                return t
        if not api_key:
            warnings.append("gateway %s has no resolvable api_key; its models are not validated"
                            % base_url)
            return None
        t = {"base_url": base_url, "api_key": api_key, "models": []}
        targets.append(t)
        return t

    for pid, provider in providers.items():
        if not isinstance(provider, dict):
            continue
        settings_cfg = provider.get("settings")
        settings: dict = settings_cfg if isinstance(settings_cfg, dict) else {}
        opts_cfg = provider.get("options")
        options: dict = opts_cfg if isinstance(opts_cfg, dict) else {}
        base_url = str(settings.get("baseURL") or settings.get("base_url")
                       or options.get("baseURL") or options.get("base_url") or "").strip().rstrip("/")
        api_key = _resolve_opencode_key(
            settings.get("apiKey") or settings.get("api_key")
            or options.get("apiKey") or options.get("api_key"),
            env, os.path.dirname(path), warnings)
        raw_models = _opencode_models(provider)
        models: list[str] = []
        for raw_id in raw_models:
            # Issue #3822 前缀归一：`opengw/<id>` 与 `<id>` 是同一模型（比对口径取裸 id）；
            # 但键本身带重复 provider 前缀时 opencode 本地查表会失败 → 记录可执行诊断。
            prefix, bare = split_model_prefix(raw_id, {pid})
            if prefix and bare:
                local_issues.append({"code": "prefixed_key", "provider": pid,
                                     "configured": raw_id, "expected": bare})
                models.append(bare)
            else:
                models.append(raw_id)
        declared = {m for m in models if m}
        if str(pid).lower() == str(declared_provider).lower() and default_model:
            if declared and default_model not in declared:
                local_issues.append({"code": "undeclared_default", "provider": pid,
                                     "model": default_model, "declared": sorted(declared)})
            if default_model not in models:
                models.insert(0, default_model)
        target = _target(base_url, api_key)
        if target:
            for model in models:
                if model not in target["models"]:
                    target["models"].append(model)

    if not default_model:
        warnings.append("opencode config model is empty; default model is not validated")
    elif provider_id and not any(str(p).lower() == str(provider_id).lower() for p in providers):
        warnings.append("opencode provider '%s' not found; default model is not validated"
                        % provider_id)
    else:
        # 探活最小调用固定打 targets[0]——default 模型所在网关必须排首位
        for idx, t in enumerate(targets):
            if default_model in t["models"]:
                if idx:
                    targets.insert(0, targets.pop(idx))
                break
    return {"config_path": path, "default_model": default_model,
            "targets": targets, "warnings": warnings, "local_issues": local_issues}


def _engine_model_config(engine_name: str, config_path: str | None = None,
                         env: dict | None = None) -> dict | None:
    name = str(engine_name or "").strip().lower()
    if name.startswith("opencode"):
        return read_opencode_model_config(config_path, env=env)
    if name.startswith("hermes"):
        return read_hermes_model_config(config_path, env=env)
    return None


def _check_status(check: dict) -> str:
    if check.get("status") == "misaligned":
        return "misaligned"
    detail = check.get("detail") or []
    if any(d.get("status") in ("unreachable", "http_error", "invalid_response") for d in detail):
        return "unreachable"
    if not any(d.get("status") == "ok" for d in detail):
        return "no_validatable_target"
    return "ok"


def _misaligned_message(engine_name: str, detail: list) -> str:
    parts = []
    for d in detail:
        if d.get("status") != "misaligned":
            continue
        parts.append(
            "%s 配置模型名不在网关可用列表：配置=%s；缺失=%s；%s 可用=%s" % (
                engine_name, ", ".join(d.get("configured") or []),
                ", ".join(d.get("missing") or []),
                gateway_models_url(d.get("base_url") or ""),
                ", ".join(d.get("available") or [])))
    return "；".join(parts)


def _local_issues_message(engine_name: str, cfg: dict, detail: list | None = None) -> str:
    issues = [i for i in (cfg.get("local_issues") or []) if isinstance(i, dict)]
    if not issues:
        return ""
    parts = []
    for it in issues:
        if it.get("code") == "prefixed_key":
            parts.append(
                "provider '%s' 的 models 键 '%s' 重复 provider 前缀（本地只认裸 id，"
                "运行期会报 Model not found: %s），应改为 '%s'"
                % (it.get("provider", ""), it.get("configured", ""),
                   it.get("configured", ""), it.get("expected", "")))
        elif it.get("code") == "undeclared_default":
            parts.append(
                "default 模型 '%s' 未在 provider '%s' 的 models 中声明"
                "（本地查表会报 Model not found: %s/%s），请把该 id 加入 models 或在已声明模型中改选"
                % (it.get("model", ""), it.get("provider", ""),
                   it.get("provider", ""), it.get("model", "")))
    available: list[str] = []
    for d in detail or []:
        if d.get("status") in ("ok", "misaligned"):
            available.extend(d.get("available") or [])
    msg = "%s 本地模型查表配置错误（运行期必报 Model not found，非上游抖动）：%s" % (
        engine_name, "；".join(parts))
    if available:
        msg += "；网关可用=%s" % ", ".join(sorted({m for m in available if m}))
    return msg


def validate_engine_model(engine_name: str, config_path: str | None = None,
                          env: dict | None = None, fetch=None,
                          timeout: float = GATEWAY_TIMEOUT) -> dict:
    name = str(engine_name or "").strip().lower()
    out = {"engine": name, "status": "not_applicable", "default_model": "",
           "message": "", "detail": []}
    if _model_check_disabled(env):
        out.update(status="disabled",
                   message="model check disabled by %s" % MODEL_CHECK_DISABLED_ENV)
        return out
    if not (name.startswith("opencode") or name.startswith("hermes")):
        out["message"] = "%s has no model-alignment validation; skipped" % name
        return out
    cfg = _engine_model_config(name, config_path=config_path, env=env)
    if cfg is None:
        out.update(status="no_config",
                   message="%s 未找到模型配置文件，跳过模型校验" % name)
        return out
    out["default_model"] = cfg.get("default_model") or ""
    check = check_models_against_gateway(cfg, fetch=fetch, timeout=timeout)
    out["detail"] = check.get("detail") or []
    status = _check_status(check)
    out["status"] = status
    warnings = [w for w in (cfg.get("warnings") or []) if w]
    local_msg = _local_issues_message(name, cfg, out["detail"])
    if status == "misaligned":
        out["message"] = _misaligned_message(name, out["detail"])
        if local_msg:
            out["message"] = (out["message"] + "；" + local_msg) if out["message"] else local_msg
        if warnings:
            out["message"] += "；" + "；".join(warnings)
    elif local_msg:
        out["status"] = "misaligned"
        out["message"] = local_msg
        if warnings:
            out["message"] += "；" + "；".join(warnings)
    elif status == "unreachable":
        errors = [str(d.get("error") or "") for d in out["detail"] if d.get("status") != "ok"]
        out["message"] = ("%s 模型可用性校验 SKIPPED（网关不可达/响应不可用：%s），不阻断注册"
                          % (name, "; ".join(errors)[:300]))
    elif status == "ok":
        models = sorted({m for d in out["detail"] if d.get("status") == "ok"
                         for m in (d.get("configured") or [])})
        out["message"] = "%s 模型 %s 均在网关 /v1/models 可用列表中" % (
            name, ", ".join(models))
        if warnings:
            out["message"] += "；" + "；".join(warnings)
    else:
        out["message"] = "%s 无可校验的网关目标（配置/密钥缺失），跳过模型校验" % name
        if warnings:
            out["message"] += "；" + "；".join(warnings)
    return out


def probe_engine_model_call(engine_name: str, config_path: str | None = None,
                            env: dict | None = None, timeout: float = GATEWAY_TIMEOUT,
                            post=None, fetch=None) -> tuple[bool, dict, str]:
    name = str(engine_name or "").strip().lower()
    if _model_check_disabled(env):
        return True, {"model_call": "skipped: model check disabled"}, ""
    cfg = _engine_model_config(name, config_path=config_path, env=env)
    if cfg is None:
        return True, {"model_call": "skipped: no model config"}, ""
    ok, detail = minimal_model_call(cfg, timeout=timeout, post=post)
    if ok:
        return True, detail, ""
    message = "%s 模型配置错误（不可重试）：%s" % (name, detail.get("model_call", ""))
    try:
        check = check_models_against_gateway(cfg, fetch=fetch, timeout=timeout)
        diff = _misaligned_message(name, check.get("detail") or [])
        if diff:
            message += "；" + diff
        loc = _local_issues_message(name, cfg, check.get("detail") or [])
        if loc:
            message += "；" + loc
    except Exception as e:
        message += "；(/v1/models 对照不可用: %s)" % e
    return False, detail, message



def _print_check_result(cfg: dict, result: dict) -> int:
    for w in result.get("warnings", []):
        print("[model-check] Warning: %s" % w)
    for d in result.get("detail", []):
        if d["status"] == "ok":
            print("[model-check] OK: gateway %s has all configured models: %s"
                  % (d["base_url"], ", ".join(d["configured"])))
        elif d["status"] == "misaligned":
            print("[model-check] MISALIGNED at %s" % d["base_url"])
            print("[model-check]   configured model(s): %s" % ", ".join(d["configured"]))
            print("[model-check]   missing from gateway: %s" % ", ".join(d["missing"]))
            print("[model-check]   available models:     %s" % ", ".join(d["available"]))
        elif d["status"] == "unreachable":
            print("[model-check] Warning: gateway %s unreachable (%s) -- model validation SKIPPED, "
                  "check network/gateway manually later" % (d["base_url"], d.get("error", "")))
        else:
            print("[model-check] Warning: gateway %s response unusable (%s: %s) -- validation skipped"
                  % (d["base_url"], d["status"], d.get("error", "")))
    st = result.get("status")
    if st == "misaligned":
        print("[model-check] FAILED: configured model name(s) not in gateway /v1/models list.")
        print("[model-check] Scope: 仅影响 hermes 引擎 this config belongs to; other engines on this "
              "machine and the worker code upgrade are NOT affected.")
        print("[model-check] Fix: edit model.default / model_aliases / custom_providers in %s to a model "
              "from the available list above (see docs/deployment/model-gateway-alignment.md, shipped "
              "inside the worker package), or switch to a key that covers them."
              % cfg.get("config_path", "config.yaml"))
        print("[model-check] Emergency bypass: set %s=1 to skip this check for one install; the skip is "
              "always printed explicitly (%s), never silent."
              % (MODEL_CHECK_DISABLED_ENV, MODEL_CHECK_SKIPPED_MARKER))
        return 1
    if st == "no_validatable_target":
        print("[model-check] Warning: nothing to validate (no resolvable gateway target in config)")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    hermes_home = None
    if "--check" in argv:
        args = [a for a in argv if a != "--check"]
        for i, a in enumerate(args):
            if a == "--hermes-home" and i + 1 < len(args):
                hermes_home = args[i + 1]
    else:
        print("usage: python -m src.domains.runtime.engine.engine_model --check [--hermes-home <dir>]")
        return 2
    # Issue #4526（A 档）：安装期逃生门必须在 CLI 入口生效。
    # 此前 GRAPE_MODEL_CHECK_DISABLED 只在 validate_engine_model / probe_engine_model_call
    # 生效，`--check`（安装脚本唯一入口）不读该变量 → 逃生门对安装期实际无效。
    # 命中时显式打印固定文案（不得静默通过），退出码 0 让安装继续。
    if _model_check_disabled():
        print("[model-check] SKIPPED: %s - %s=1 was set manually; install continues and the "
              "misalignment (if any) is reported per engine at registration/dispatch."
              % (MODEL_CHECK_SKIPPED_MARKER, MODEL_CHECK_DISABLED_ENV))
        return 0
    cfg = read_hermes_model_config(hermes_home)
    if cfg is None:
        home = hermes_home or os.path.expanduser(os.environ.get(HERMES_HOME_ENV, "~/.hermes"))
        print("[model-check] No hermes config.yaml at %s -- nothing to validate, skipping." % home)
        return 0
    if not cfg.get("targets"):
        for w in cfg.get("warnings", []):
            print("[model-check] Warning: %s" % w)
        print("[model-check] Warning: no resolvable gateway target; validation skipped")
        return 0
    return _print_check_result(cfg, check_models_against_gateway(cfg))


if __name__ == "__main__":
    sys.exit(main())


# ===== Issue #865 服务端兜底段（!1657 移植漏带，自平台线整段补齐）=====
# 平台线单机解析器 + _PARSERS + 指纹缓存 + detect_engine_model（settings.py #865 引用）
_MAX_MODEL_LEN = 120


def _sanitize(value) -> str:
    v = str(value or "").strip()
    return v[:_MAX_MODEL_LEN]


def _hermes_path() -> str:
    return os.path.join(os.path.expanduser(os.environ.get("HERMES_HOME", "~/.hermes")), "config.yaml")


def _opencode_path() -> str:
    return os.path.expanduser("~/.config/opencode/opencode.json")


def _codearts_path() -> str:
    return os.path.expanduser("~/.codeartsdoer/codearts_cli.json")


def _hermes_model() -> str:
    path = _hermes_path()
    if not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8") as f:
        raw = f.read()
    # worker 环境可能无 pyyaml（requirements-worker.txt 未含）——正则兜底：
    # 只在 model: 段内取 default: 值，不碰 api_key/base_url。
    try:
        import yaml  # type: ignore
        cfg = yaml.safe_load(raw) or {}
        model_cfg = cfg.get("model") or {}
        if isinstance(model_cfg, dict):
            return _sanitize(model_cfg.get("default")
                             or model_cfg.get("model")
                             or model_cfg.get("name"))
        if isinstance(model_cfg, str):
            return _sanitize(model_cfg)
    except Exception:
        pass
    m = re.search(r"^\s*model:\s*\n(?:(?!\n\w).)*?^\s+default:\s*([^\s#]+)",
                  raw, re.MULTILINE | re.DOTALL)
    return _sanitize(m.group(1)) if m else ""


def _opencode_model() -> str:
    path = _opencode_path()
    if not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    return _sanitize(cfg.get("model"))


def _codearts_model() -> str:
    # CODEARTS_MODEL 显式覆盖优先（与 runtime/codearts.py build_args 口径一致）
    env_model = _sanitize(os.environ.get("CODEARTS_MODEL"))
    if env_model:
        return env_model
    path = _codearts_path()
    if not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    return _sanitize(cfg.get("model"))


def _profile_patch_model(paths) -> str:
    """patch-list profile 的 agent-default-model 段 → config.model（公共实现）。

    aishell 的 acp profile 与 dsh 的 cordis profile 是同源格式：patch 列表里
    id=agent-default-model 段的 config.model。多 profile 并存取调用方给定的
    字典序最新（paths 已倒序）。只取模型名，apiKeyEnv/base_url 不进返回值
    （Issue #865 安全约束）。worker 可能无 pyyaml——正则兜底：
    [^\\S\\n]* 只吃行内空白，贪婪 \\s* 会吞掉换行+缩进使 (?:\\n...) 起点落空、
    块匹配恒空（真机实证：worker 无 pyyaml 走此分支必得空串）。
    """
    for path in paths:
        if not os.path.isfile(path):
            continue
        # GBK 兼容：Windows 手工保存的 profile 可能是 ANSI/GBK（中文注释），
        # utf-8 硬读会 UnicodeDecodeError——先 utf-8 后 gbk。
        with open(path, "rb") as f:
            raw_bytes = f.read()
        try:
            raw = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raw = raw_bytes.decode("gbk", errors="replace")
        try:
            import yaml  # type: ignore
            for item in (yaml.safe_load(raw) or []):
                if isinstance(item, dict) and item.get("id") == "agent-default-model":
                    return _sanitize((item.get("config") or {}).get("model"))
        except Exception:
            pass
        m = re.search(r"- id:\s*agent-default-model[^\S\n]*(?:\n(?!\s*-\s+id:)[^\n]*)*",
                      raw)
        if m:
            mm = re.search(r"^\s+model:\s*([^\s#]+)", m.group(0), re.M)
            if mm:
                return _sanitize(mm.group(1))
    return ""


def _aishell_dsh_model() -> str:
    """acp profile 的 agent-default-model 段 → 模型名。

    路径：~/.aishell/profiles/acp/*.patch.yml（AISHELL_HOME 可覆盖）。
    只取模型名，不带 provider 前缀（provider 名属内部网关标识，开源合规不外泄）。
    """
    import glob
    home = os.environ.get("AISHELL_HOME", os.path.expanduser("~/.aishell"))
    paths = sorted(glob.glob(os.path.join(home, "profiles", "acp", "*.patch.yml")),
                   reverse=True)
    return _profile_patch_model(paths)


def _dsh_model() -> str:
    """dsh profile 的 agent-default-model 段 → 模型名。

    路径：~/.dsh/profiles/*/cordis.patch.yml（DSH_HOME 可覆盖）。
    多 profile 并存取字典序最新。
    """
    import glob
    home = os.environ.get("DSH_HOME", os.path.expanduser("~/.dsh"))
    paths = sorted(glob.glob(os.path.join(home, "profiles", "*", "cordis.patch.yml")),
                   reverse=True)
    return _profile_patch_model(paths)


def _atomcode_model() -> str:
    """atomcode config.toml 的默认模型：default_model 标量或 default_provider 段内 model。

    worker venv 3.11+ 有 tomllib（stdlib）；无 tomllib（3.10）时正则兜底读同样两种
    形态——兜底只认顶层标量会让 3.10 部署在该配置形态下解析恒空。
    解析失败返回空串（注册侧不写，不编造）。
    """
    path = os.path.expanduser("~/.atomcode/config.toml")
    if not os.path.isfile(path):
        return ""
    with open(path, "rb") as f:
        raw_bytes = f.read()
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raw = raw_bytes.decode("gbk", errors="replace")
    try:
        import tomllib  # type: ignore
        cfg = tomllib.loads(raw)
    except Exception:
        cfg = None
    if isinstance(cfg, dict):
        dm = cfg.get("default_model")
        if isinstance(dm, str) and dm.strip():
            return _sanitize(dm)
        dp = cfg.get("default_provider")
        if isinstance(dp, dict):
            m = dp.get("model")
            if isinstance(m, str) and m.strip():
                return _sanitize(m)
        return ""
    m = re.search(r'^\s*default_model\s*=\s*["\']([^"\'#\s]+)["\']', raw, re.M)
    if m:
        return _sanitize(m.group(1))
    # [default_provider] 段内 model：段头到下一个段头（或文件尾）之间取值。
    s = re.search(
        r'^\s*\[default_provider\][^\S\n]*(?=\n)'                    # 段头
        r'(?:\n(?!\s*\[)[^\n]*)*',                                  # 段体：非新段行
        raw, re.M)
    if s:
        mm = re.search(r'^\s*model\s*=\s*["\']([^"\'#\s]+)["\']', s.group(0), re.M)
        if mm:
            return _sanitize(mm.group(1))
    return ""


def _codex_model() -> str:
    """codex 本机默认模型：`~/.codex/config.toml` 顶层的 `model`，配合
    `model_provider` 组成 `<provider>/<model>` 口径时只取 model 段（provider 名是
    网关别名，不是模型 id）。
    """
    home = os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex"))
    path = os.path.join(home, "config.toml")
    if not os.path.isfile(path):
        return ""
    with open(path, "rb") as f:
        raw_bytes = f.read()
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raw = raw_bytes.decode("gbk", errors="replace")
    # 只认第一个顶层（无缩进）model = "..."；model_providers.* 段内的同名键都有缩进
    m = re.search(r"^model\s*=\s*\"([^\"]+)\"", raw, re.M)
    return _sanitize(m.group(1)) if m else ""


_PARSERS = {
    "hermes": _hermes_model,
    "opencode": _opencode_model,
    "codearts": _codearts_model,
    "aishell-dsh": _aishell_dsh_model,
    "dsh": _dsh_model,
    "atomcode": _atomcode_model,
    "codex": _codex_model,
}


# 性能（2026-11-03）：本机配置解析实测 5.9ms/次（yaml.safe_load 占 5.83ms），而引擎页
# 每次请求都会为"未上报的本机引擎"现算一次。按**文件指纹**（路径+mtime+大小+相关环境变量）
# 缓存：配置一改立刻失效重算，指纹不变时 60s 内直接命中（体积防护，不必每分钟重解析）。
_MODEL_CACHE_TTL = 60.0
_model_cache: dict[str, tuple[tuple, float, str]] = {}

_CONFIG_PATHS = {
    "hermes": _hermes_path,
    "opencode": _opencode_path,
    "codearts": _codearts_path,
}


def _sig_file(path: str) -> tuple:
    """单文件指纹 (路径, mtime_ns, size)；stat 不到（未创建/被删）记 0。"""
    try:
        st = os.stat(path)
        return (path, st.st_mtime_ns, st.st_size)
    except OSError:
        return (path, 0, 0)


def _sig_glob(home: str, *pattern: str) -> tuple:
    """多 profile 形态（dsh / aishell-dsh）指纹：逐文件 stat + env 覆盖值。"""
    import glob
    sig = [home]
    for p in sorted(glob.glob(os.path.join(home, *pattern))):
        sig.append(_sig_file(p))
    return tuple(sig)


def _config_signature(name: str) -> tuple:
    sig = []
    fn = _CONFIG_PATHS.get(name)
    if fn:
        path = fn()
        sig.append(_sig_file(path))
    if name == "codearts":
        sig.append(os.environ.get("CODEARTS_MODEL", ""))
    if name == "dsh":
        sig.append(_sig_glob(os.environ.get("DSH_HOME", os.path.expanduser("~/.dsh")),
                             "profiles", "*", "cordis.patch.yml"))
    if name == "aishell-dsh":
        sig.append(_sig_glob(os.environ.get("AISHELL_HOME", os.path.expanduser("~/.aishell")),
                             "profiles", "acp", "*.patch.yml"))
    if name == "atomcode":
        sig.append(_sig_file(os.path.expanduser("~/.atomcode/config.toml")))
    if name == "codex":
        home = os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex"))
        sig.append(home)
        sig.append(_sig_file(os.path.join(home, "config.toml")))
    return tuple(sig)


# 引擎别名 → 解析器主键。hwcloud 是 sandbox 引擎的 canonical 名，箱内 CLI 与旧登记
# 都叫 aishell（descriptor hwcloud.json: aliases=["aishell"]），两者配置同源
# （`~/.aishell/profiles/*`），不映射就会让注册上报恒空、面板只能显示"—"。
_ENGINE_ALIASES = {
    "hwcloud": "aishell-dsh",
    "aishell": "aishell-dsh",
}


def detect_engine_model(name: str) -> str:
    key = str(name or "").strip().lower()
    key = _ENGINE_ALIASES.get(key, key)
    fn = _PARSERS.get(key)
    if not fn:
        return ""
    sig = _config_signature(key)
    now = time.monotonic()
    hit = _model_cache.get(key)
    if hit and hit[0] == sig and now - hit[1] < _MODEL_CACHE_TTL:
        return hit[2]
    try:
        val = fn()
    except Exception:
        val = ""
    _model_cache[key] = (sig, now, val)
    return val
