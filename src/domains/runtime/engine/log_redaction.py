"""任务日志脱敏唯一入口。

写侧（``service.report_messages`` 落库/fanout）与读侧（``task_logs`` 的
messages/stream/info）都从这里取判据，避免各端点各持一套：

- 精确值层：调用方给的 secret（本任务 VCS token）+ 平台凭据全集；
  平台凭据仅在进程内读入内存，**不写日志、不落库、不进异常信息**。
- 键名/形态层：``sandbox.redact.RedactEngine`` 的规则表（既有敏感模式 +
  credential-filter 键名 + 预签名 query / Bearer / sshpass / private key 块）。

掩码形态：日志链路用长度保留掩码（``mask_secret_value``），提示词回显等
非日志面用占位串 ``[REDACTED]``，保持既有渲染与断言。
"""
from __future__ import annotations

import json
import logging
import os
import threading

from src.domains.runtime.agents.sandbox.redact import (
    RedactEngine, is_credential_key, mask_secret_value,
)

log = logging.getLogger("devops-bot")

# 仓库根下 configs/ 的绝对路径：自本模块向上直到仓库根，再拼 configs。
_CONFIG_DIR = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
_CONFIG_DIR = os.path.join(_CONFIG_DIR, "configs")

# 键名「要不要掩码」由 sandbox.redact 的 _CREDENTIAL_KEY_ALT 单一维护（正则命中即掩码）；
# 这里只决定「哪些键的值进入精确值集合」，因此用更宽的子串（`token` 覆盖 `*_token`，
# `repo[_-]cr` 对应仓库凭据），并单独排除公开 URL 后缀——`token_url` 的值是公开端点：
# 日志文本里仍按键名掩码，但不作为精确值参与全局子串替换。
_SECRET_KEY_MARKERS = (
    "secret", "password", "passwd", "passphrase", "pwd", "pass", "pw",
    "apikey", "api_key", "api-key", "token",
    "private_key", "private-key", "access_key", "access-key",
    "client_id", "credential", "repo-cr", "repo_cr",
)
# URL/展示类键虽然含 token/secret 字样，但其值是公开端点，不进精确值集合。
_NON_SECRET_KEY_SUFFIXES = ("url", "uri", "endpoint")

_SECRETS_LOCK = threading.Lock()
_SECRETS_CACHE: dict[str, tuple[str, ...]] = {}


def _collect_secret_values(obj, out: list[str]) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            name = str(key or "").strip().lower()
            if isinstance(value, str):
                if (value and len(value) >= 4
                        and not name.endswith(_NON_SECRET_KEY_SUFFIXES)
                        and any(m in name for m in _SECRET_KEY_MARKERS)):
                    out.append(value)
            else:
                _collect_secret_values(value, out)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _collect_secret_values(item, out)


def _load_config_secrets(config_dir: str) -> tuple[str, ...]:
    values: list[str] = []
    paths = []
    for name in ("oauth-providers.json", "global-bot-token.json"):
        paths.append(os.path.join(config_dir, name))
    platforms_dir = os.path.join(config_dir, "platforms")
    if os.path.isdir(platforms_dir):
        paths.extend(os.path.join(platforms_dir, n)
                     for n in sorted(os.listdir(platforms_dir)) if n.endswith(".json"))
    for path in paths:
        try:
            with open(path, encoding="utf-8") as f:
                _collect_secret_values(json.load(f) or {}, values)
        except Exception as e:
            # 不可达/损坏 → 跳过该来源（降级只做键名层），不记值也不阻断，
            # 但必须留痕，否则「精确值层为空」在运行期不可观测。
            log.warning(f"log redaction: skip unreadable config "
                        f"{os.path.basename(path)}: {type(e).__name__}")
            continue
    return tuple(dict.fromkeys(values))


def platform_secret_values(config_dir: str | None = None) -> tuple[str, ...]:
    """平台已知凭据全集（进程启动后首次调用读入，之后走内存缓存）。

    configs 里没有可读凭据时返回空 tuple——调用方据此降级为仅键名层。
    """
    key = config_dir or _CONFIG_DIR
    with _SECRETS_LOCK:
        cached = _SECRETS_CACHE.get(key)
        if cached is None:
            cached = _load_config_secrets(key)
            _SECRETS_CACHE[key] = cached
        return cached


def log_redact_engine(secret_values=None, *, placeholder: bool = False) -> RedactEngine:
    values = list(secret_values or ())
    values.extend(platform_secret_values())
    return RedactEngine(secret_values=values, mask=not placeholder)


def redact_text(text, engine: RedactEngine) -> str:
    if not isinstance(text, str) or not text:
        return text
    return engine.redact(text).text


def redact_structure(value, engine: RedactEngine):
    """递归掩码结构里的字符串（dict/list 保形，键名不动）。"""
    if isinstance(value, str):
        return redact_text(value, engine)
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            # 结构体的键名不进入被掩码文本，需按凭据键名单独判定值（≥8 位才掩码）。
            if (isinstance(v, str) and len(v) >= 8 and is_credential_key(k)
                    and engine.masking):
                out[k] = mask_secret_value(v)
            else:
                out[k] = redact_structure(v, engine)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_structure(v, engine) for v in value]
    return value


_MESSAGE_TEXT_FIELDS = ("data", "content", "input", "output")


def redact_message(message, engine: RedactEngine) -> dict:
    """返回消息副本，掩码已知文本载体（写入用 data、读侧用 content/input/output）。"""
    if not isinstance(message, dict):
        return message
    out = dict(message)
    for key in _MESSAGE_TEXT_FIELDS:
        if key in out:
            out[key] = redact_structure(out[key], engine)
    return out
