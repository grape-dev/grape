"""写入前脱敏（fail-closed）：凭据脱敏、正文摘要、邮箱/手机/IP/identifier 按场景掩码。

键名先做分词（camelCase / 下划线 / 连字符），再按 token 归类：
- sensitive → [REDACTED]（并记录 redacted_keys，保留"该字段存在"的取证信息）
- content   → 丢弃，只留 len + sha256[:12]
值层面的 PII（邮箱/手机/IP）按字段语义处理：
- email/phone 默认掩码；IP 默认完整地址落库，配置前缀时按前缀掩码；identifier 不可逆掩码；
  subject_ref 用 PBKDF2 便于跨事件聚类
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

from .config import MASK_MAX_DEPTH, MASK_TEXT_MAX_CHARS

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
KEY_QUALIFIERS = TOKEN_QUALIFIERS | frozenset({
    "bot", "app", "client", "license", "encryption", "publish", "deploy",
    "webhook", "master", "platform", "provider", "service", "signing",
})
CONTENT_TOKENS = frozenset({"content", "body", "text", "markdown", "prompt", "result",
                            "comment", "message", "msg", "props"})
CONTENT_SUFFIXES = ("content", "body", "markdown", "prompt", "resulttext", "result_text")
EMAIL_TOKENS = frozenset({"email", "mail"})
PHONE_TOKENS = frozenset({"phone", "mobile", "tel"})
IDENT_TOKENS = frozenset({"identifier", "login", "external_login", "username"})
IP_TOKENS = frozenset({"ip", "ipaddr", "ipaddress"})

_EMAIL_RE = re.compile(r"^([^@\s])([^@\s]*)@([^@\s]+)$")
_PHONE_RE = re.compile(r"^(\+?\d{2,3})?(\d{3,4})(\d{4})$")
_REDACTED = "[REDACTED]"
_REQUEST_REDACTED = "***"
PBKDF2_ITERATIONS = 120_000
_SUBJECT_CONTEXT = b"grape-audit:subject:v1:"


def _tokens(key: Any) -> list[str]:
    return [t for t in _SPLIT.split(_CAMEL.sub("_", str(key)).lower()) if t]


def _kind(key: Any, value: Any = None) -> str:
    if isinstance(value, bool):
        return ""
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
    if compact in {"userid", "actorid", "subjectid", "operatorid", "targetid", "deviceid"}:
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
        from .privacy import mask_ip
        return mask_ip(value)
    if kind == "identifier":
        return mask_identifier(value)
    return value


def mask_payload(value: Any, *, hmac_secret: bytes | None = None, _depth: int = 0,
                 redacted: set[str] | None = None) -> Any:
    """递归脱敏（默认 fail-closed：超深度整棵替换）。redacted 收集被处理的键名。"""
    if redacted is None:
        redacted = set()
    if _depth > MASK_MAX_DEPTH:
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


def _request_kind(key: Any, value: Any, *, mask_identifiers: bool = False) -> str:
    kind = _kind(key, value)
    if kind in ("sensitive", "email", "phone", "ip", "content"):
        return kind
    if mask_identifiers and kind == "identifier":
        return "identifier"
    toks = _tokens(key)
    if toks and toks[-1] in ("key", "keys") and any(t in KEY_QUALIFIERS for t in toks[:-1]):
        return "sensitive"
    if "".join(toks) in ("key", "keys"):
        return "sensitive"
    return ""


def mask_request_payload(value: Any, *, _depth: int = 0,
                         mask_identifiers: bool = False) -> Any:
    if _depth > MASK_MAX_DEPTH:
        return _REQUEST_REDACTED
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, sub in value.items():
            kind = _request_kind(key, sub, mask_identifiers=mask_identifiers)
            if kind == "content":
                out[str(key)] = sub if isinstance(sub, dict) and "sha256_12" in sub \
                    else content_digest(sub)
            elif kind == "sensitive" or kind in ("email", "phone", "ip") \
                    or (mask_identifiers and kind == "identifier"):
                out[str(key)] = _REQUEST_REDACTED
            else:
                out[str(key)] = mask_request_payload(sub, _depth=_depth + 1,
                                                     mask_identifiers=mask_identifiers)
        return out
    if isinstance(value, (list, tuple)):
        return [mask_request_payload(v, _depth=_depth + 1,
                                     mask_identifiers=mask_identifiers) for v in value]
    if isinstance(value, str):
        return mask_request_text(value)
    return value


def _mask_text_impl(value: Any, *, max_chars: int, request: bool) -> str:
    text = str(value)
    text = _SECRET_PAIR.sub(
        lambda m: m.group(1) + m.group(2) + m.group(3)
        + (_REQUEST_REDACTED if request else _REDACTED) + m.group(5), text)
    if request:
        text = _EMAIL_IN_TEXT.sub(_REQUEST_REDACTED, text)
        text = _IPV4_IN_TEXT.sub(_REQUEST_REDACTED, text)
        text = _IPV6_IN_TEXT.sub(_REQUEST_REDACTED, text)
        text = _PHONE_IN_TEXT.sub(_REQUEST_REDACTED, text)
    else:
        text = _EMAIL_IN_TEXT.sub(lambda m: mask_email(m.group(0)), text)
        text = _IPV4_IN_TEXT.sub(_REDACTED, text)
        text = _IPV6_IN_TEXT.sub(_REDACTED, text)
        text = _PHONE_IN_TEXT.sub(lambda m: mask_phone(m.group(0)), text)
    if len(text) > max_chars:
        return text[:max_chars] + "...(truncated)"
    return text


def mask_request_text(value: Any, *, max_chars: int = MASK_TEXT_MAX_CHARS) -> str:
    return _mask_text_impl(value, max_chars=max_chars, request=True)


def mask_request_body(raw: Any, *, max_chars: int = MASK_TEXT_MAX_CHARS) -> Any:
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
            return mask_request_payload(json.loads(stripped))
        except Exception:
            digest = content_digest(text)
            digest["unparsed"] = True
            return digest
    return mask_request_text(text, max_chars=max_chars)


def mask_detail_payload(value: Any, *, hmac_secret: bytes | None = None) -> Any:
    if not isinstance(value, dict):
        return mask_payload(value, hmac_secret=hmac_secret)
    out: dict[str, Any] = {}
    for key, sub in value.items():
        if key == "path_params":
            out[str(key)] = mask_request_payload(sub, mask_identifiers=True)
        elif key in ("query", "req", "resp"):
            out[str(key)] = sub
        else:
            out.update(mask_payload({str(key): sub}, hmac_secret=hmac_secret))
    return out


_SECRET_PAIR = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|credential|api[_-]?key|authorization)"
    r"(\s*[=:]\s*)(\"?)([^\s\",}&]+)(\"?)")
_EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_IPV4_IN_TEXT = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_IN_TEXT = re.compile(
    r"(?<![0-9A-Fa-f:])(?:"
    r"(?:[0-9A-Fa-f]{1,4}:){3,7}[0-9A-Fa-f]{0,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,7}:[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){0,6}"
    r"|::(?:[0-9A-Fa-f]{1,4})(?::[0-9A-Fa-f]{1,4}){0,6}"
    r")(?![0-9A-Fa-f:])"
)
_PHONE_IN_TEXT = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")


def mask_text(value: Any, *, max_chars: int = MASK_TEXT_MAX_CHARS) -> str:
    """非 JSON 文本兜底：凭据键值对打码、邮箱掩码、超长截断。"""
    return _mask_text_impl(value, max_chars=max_chars, request=False)


def response_payload(rv: Any) -> Any:
    """装饰器行：handler 返回值 → 脱敏后的响应体（大对象/流退化为摘要）。"""
    if rv is None:
        return None
    body = getattr(rv, "body", None)
    if isinstance(body, (bytes, bytearray)):
        return mask_request_body(body)
    if isinstance(rv, (dict, list)):
        return mask_request_payload(rv)
    if isinstance(rv, (str, int, float, bool)):
        return mask_request_text(rv)
    return content_digest(rv)
