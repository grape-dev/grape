"""Shell 变量引用 / 占位符判定（Issue #6369 脱敏收窄共用）。

源码展示层的脱敏只应命中疑似**真实密钥字面量**；`$TOKEN` / `${TOKEN}` 等运行期
变量引用、`$(cat /run/secrets/db)` 等命令替换、`<your-token>` / `CHANGEME` 等
占位符都不是密钥本身，展示时必须原样保留，否则会篡改被审阅源码的语义。

判定不在这里另起一套：整值占位 / 闭合引用规则直接复用
`src.domains.runtime.engine.payload_guard` 的唯一实现，避免两套口径分叉
（曾因本模块用「`$` 开头兜底」把 bcrypt / argon2 / SHA-crypt 等密码哈希误判为
变量引用而不脱敏，QA #6369 复审 P1）。
"""
from __future__ import annotations

import re

from src.domains.runtime.engine.payload_guard import (
    _is_placeholder_ref as _pg_placeholder_ref,
)
from src.domains.runtime.engine.payload_guard import (
    _is_placeholder_value as _pg_placeholder_value,
)

# 密码哈希族（bcrypt / argon2 / SHA-crypt 等）：以 `$<tag>$…` 开头的密文整体
# 形态与 shell 引用相似，但 `$<ident>` 后紧跟 `$` 说明是哈希而非变量引用。
# 这类值必须继续脱敏，不能走“$ 开头即引用”的旧兜底。
_SECRET_HASH_RE = re.compile(r"^\$[A-Za-z0-9]+\$")

# 值内部出现 shell 引用（`abc${TOKEN}` / `prefix-$TOKEN`）→ 语义混合，无法判定
# 整体是否为真实密钥，按“不确定”处理：保留原文并加轻量标记。
_MIXED_REF_RE = re.compile(r"\$[A-Za-z_{(]|`[^`]+`")


def _strip_wrapping_quotes(value: str) -> str:
    raw = (value or "").strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("\"", "'"):
        return raw[1:-1].strip()
    return raw


def _looks_like_secret_hash(value: str) -> bool:
    """`password=$2b$12$…` / `$argon2id$…` / `$6$…` 等密码哈希密文。"""
    return bool(_SECRET_HASH_RE.match(value or ""))


def is_reference_or_placeholder(value) -> bool:
    """整值是否为 shell 变量引用 / 命令替换 / 占位符（不是真实密钥字面量）。"""
    v = _strip_wrapping_quotes(str(value or ""))
    if not v:
        return True
    if _looks_like_secret_hash(v):
        return False
    return _pg_placeholder_value(v) or _pg_placeholder_ref(v)


def is_uncertain_reference(value) -> bool:
    """值是否含 shell 引用但整体不是纯引用（无法判定是否为真实密钥）。

    例如 `prefix-$TOKEN-suffix`、`abc${TOKEN}`：既有字面量又有变量插值，既不能
    当纯变量跳过，也不能把整段当明文密钥替换，展示层保留原文并加标记提示。
    密码哈希密文即使含 `$ident` 也不是混合引用，交由调用方正常脱敏。
    """
    v = _strip_wrapping_quotes(str(value or ""))
    if not v or _looks_like_secret_hash(v) or is_reference_or_placeholder(v):
        return False
    return bool(_MIXED_REF_RE.search(v))
