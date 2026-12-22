"""写入前脱敏（fail-closed）：凭据永不落、正文不落、邮箱/手机掩码、IP/identifier 加密。

键名先做分词（camelCase / 下划线 / 连字符），再按 token 归类：
- sensitive → [REDACTED]（并记录 redacted_keys，保留"该字段存在"的取证信息）
- content   → 丢弃，只留 len + sha256[:12]
值层面的 PII（邮箱/手机/IP）按字段语义处理：
- email/phone 默认掩码；IP/identifier 走 AES-256-GCM 确定性加密（缺密钥置空）；
  subject_ref 用 PBKDF2 便于跨事件聚类
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

from .config import MASK_TEXT_MAX_CHARS

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SPLIT = re.compile(r"[^a-z0-9]+")

SENSITIVE_TOKENS = frozenset({
    "password", "passwd", "pwd", "secret", "pat", "ak", "sk", "otp", "verification",
})
SENSITIVE_SUFFIXES = (
    "token", "secret", "password", "passwd", "credential", "credentials",
    "apikey", "privatekey", "accesskey", "signingkey", "secretkey", "sshkey",
    "authorization", "cookie", "cookies",
)
TOKEN_QUALIFIERS = frozenset({
    "access", "refresh", "auth", "bearer", "session", "api", "csrf", "reset",
    "verify", "verification", "oauth", "personal", "device", "worker", "proxy",
    "admin", "jwt", "client",
})
CONTENT_TOKENS = frozenset({"content", "body", "text", "markdown", "prompt", "result",
                            "comment", "message"})
CONTENT_SUFFIXES = ("content", "body", "markdown", "prompt", "resulttext", "result_text")
EMAIL_TOKENS = frozenset({"email", "mail"})
PHONE_TOKENS = frozenset({"phone", "mobile", "tel"})
IDENT_TOKENS = frozenset({"identifier", "login", "external_login", "username"})
IP_TOKENS = frozenset({"ip", "ipaddr", "ipaddress"})

_EMAIL_RE = re.compile(r"^([^@\s])([^@\s]*)@([^@\s]+)$")
_PHONE_RE = re.compile(r"^(\+?\d{2,3})?(\d{3,4})(\d{4})$")
_REDACTED = "[REDACTED]"
# 复用既有 log_audit 脱敏深度上限（src/domains/mgmt/auth/audit.py:398
# _MASK_DETAIL_MAX_DEPTH = 3），避免新增无出处深度值。
MAX_DEPTH = 3
# PBKDF2-HMAC-SHA256 迭代次数；出处 docs/track-ingest-budget.md §三：
# 本机实测 21.9ms/次、单批 87.6ms，满足 A4 <200ms；密钥缺失时 subject_ref 返回空串（fail-closed）。
PBKDF2_ITERATIONS = 120_000
_SUBJECT_CONTEXT = b"grape-audit:subject:v1:"


def _tokens(key: Any) -> list[str]:
    return [t for t in _SPLIT.split(_CAMEL.sub("_", str(key)).lower()) if t]


def _kind(key: Any, value: Any = None) -> str:
    if isinstance(value, bool):
        return ""  # 布尔开关不是秘密（如 has_password / has_oauth_token）
    toks = _tokens(key)
    compact = "".join(toks)
    if any(t in SENSITIVE_TOKENS for t in toks) or compact.endswith(SENSITIVE_SUFFIXES):
        return "sensitive"
    if (toks and toks[-1] in ("tokens", "secrets", "credentials")
            and any(t in TOKEN_QUALIFIERS for t in toks)):
        return "sensitive"
    if any(t in CONTENT_TOKENS for t in toks) or compact.endswith(CONTENT_SUFFIXES):
        return "content"
    if any(t in EMAIL_TOKENS for t in toks):
        return "email"
    if any(t in PHONE_TOKENS for t in toks):
        return "phone"
    if any(t in IP_TOKENS for t in toks):
        return "ip"
    if any(t in IDENT_TOKENS for t in toks):
        return "identifier"
    if compact in {"userid", "actorid", "subjectid", "operatorid", "targetid"}:
        return "identifier"
    return ""


def mask_email(value: str) -> str:
    m = _EMAIL_RE.match(value.strip())
    if not m:
        return mask_identifier(value)
    return f"{m.group(1)}***@{m.group(3)}"


def mask_phone(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    if len(digits) < 7:
        return mask_identifier(value)
    return f"{digits[:3]}****{digits[-4:]}"


def mask_identifier(value: str) -> str:
    s = str(value)
    if "@" in s:
        return mask_email(s)
    if len(s) <= 2:
        return "*" * len(s)
    return f"{s[0]}***{s[-1]}"


def subject_ref(identifier: str, secret: bytes | None) -> str:
    """PII 关联引用：PBKDF2-HMAC-SHA256；密钥缺失时 fail-closed 返回空串。"""
    raw = str(identifier).strip().lower().encode("utf-8")
    if not raw or not secret:
        return ""
    return hashlib.pbkdf2_hmac(
        "sha256", raw, _SUBJECT_CONTEXT + secret, PBKDF2_ITERATIONS, dklen=16
    ).hex()


def content_digest(value: Any) -> dict[str, Any]:
    if isinstance(value, (dict, list)):
        raw = repr(value).encode("utf-8")
    else:
        raw = str(value).encode("utf-8")
    return {"len": len(raw), "sha256_12": hashlib.sha256(raw).hexdigest()[:12]}


def mask_value(kind: str, value: Any, *, hmac_secret: bytes | None) -> Any:
    if kind == "sensitive":
        return _REDACTED
    if kind == "content":
        # 读侧二次脱敏：写入时已落成摘要，不能对摘要再摘要
        if isinstance(value, dict) and "sha256_12" in value:
            return value
        return content_digest(value)
    if not isinstance(value, str):
        return value
    if kind == "email":
        return mask_email(value)
    if kind == "phone":
        return mask_phone(value)
    if kind == "ip":
        from .privacy import encrypt_field
        return encrypt_field(value)
    if kind == "identifier":
        from .privacy import encrypt_field
        return encrypt_field(value)
    return value


def mask_payload(value: Any, *, hmac_secret: bytes | None = None, _depth: int = 0,
                 redacted: set[str] | None = None) -> Any:
    """递归脱敏（默认 fail-closed：超深度整棵替换）。redacted 收集被处理的键名。"""
    if redacted is None:
        redacted = set()
    if _depth > MAX_DEPTH:
        return _REDACTED
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, sub in value.items():
            kind = _kind(key, sub)
            if kind:
                redacted.add(str(key))
            masked = mask_value(kind, sub, hmac_secret=hmac_secret) if kind else \
                mask_payload(sub, hmac_secret=hmac_secret, _depth=_depth + 1, redacted=redacted)
            if kind != "content":
                out[str(key)] = masked
            elif isinstance(masked, dict):
                out[str(key)] = masked
        return out
    if isinstance(value, (list, tuple)):
        return [mask_payload(v, hmac_secret=hmac_secret, _depth=_depth + 1, redacted=redacted)
                for v in value]
    return value


_SECRET_PAIR = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|credential|api[_-]?key|authorization)"
    r"(\s*[=:]\s*)(\"?)([^\s\",}&]+)(\"?)")
_EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_IPV4_IN_TEXT = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def mask_text(value: Any, *, max_chars: int = MASK_TEXT_MAX_CHARS) -> str:
    """非 JSON 文本兜底：凭据键值对打码、邮箱掩码、超长截断。"""
    text = str(value)
    text = _SECRET_PAIR.sub(lambda m: m.group(1) + m.group(2) + m.group(3)
                            + _REDACTED + m.group(5), text)
    text = _EMAIL_IN_TEXT.sub(lambda m: mask_email(m.group(0)), text)
    text = _IPV4_IN_TEXT.sub(_REDACTED, text)
    if len(text) > max_chars:
        return text[:max_chars] + "...(truncated)"
    return text


def mask_body(raw: Any, *, max_chars: int = MASK_TEXT_MAX_CHARS) -> Any:
    """请求/响应体脱敏：JSON 递归脱敏；非 JSON 走文本兜底。"""
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8", "replace")
    else:
        text = str(raw)
    if not text.strip():
        return None
    stripped = text.strip()
    if stripped[:1] in "{[":
        try:
            import json
            return mask_payload(json.loads(stripped))
        except Exception:
            # 截断或非法的 JSON 无法按键脱敏，只留摘要，避免原文凭据/正文进审计。
            digest = content_digest(text)
            digest["unparsed"] = True
            return digest
    return mask_text(text, max_chars=max_chars)


def response_payload(rv: Any) -> Any:
    """装饰器行：handler 返回值 → 脱敏后的响应体（大对象/流退化为摘要）。"""
    if rv is None:
        return None
    body = getattr(rv, "body", None)
    if isinstance(body, (bytes, bytearray)):
        return mask_body(body)
    if isinstance(rv, (dict, list)):
        return mask_payload(rv)
    if isinstance(rv, (str, int, float, bool)):
        return mask_text(rv)
    return content_digest(rv)
