from __future__ import annotations

import re
from collections.abc import Mapping
from urllib.parse import urlsplit

MASK = "***"

#: 非 str / 无法解析的 URL 占位（保留「有东西被吞掉」的信号，便于排障）
URL_PLACEHOLDER = "<url-redacted>"
#: 非 str / 替换失败时的文本占位
TEXT_PLACEHOLDER = "<text-redacted>"

SENSITIVE_PARAMS = (
    "access_token",
    "token",
    "secret",
    "private_token",
    "client_secret",
    "signature",
    "code",
    "x-amz-signature",
    "x-amz-credential",
    "x-amz-security-token",
    # Issue #3737：GitLab `access_key` / 通用 `api_key` / `password` 与 token 同风险，
    # 旧 VcsApiClient 私有实现已覆盖，收敛到本模块时不得收窄覆盖面。
    "access_key",
    "api_key",
    "password",
)

# 长名优先，避免 `token` 抢先匹配 `access_token` 的前半段；
# `_` / `-` 两种分隔符互通（query 用 `private_token`，请求头用 `PRIVATE-TOKEN`）。
def _param_alt(name: str) -> str:
    return r"[-_]".join(re.escape(part) for part in re.split(r"[-_]", name))


_PARAM_ALT = "|".join(sorted((_param_alt(p) for p in SENSITIVE_PARAMS),
                             key=len, reverse=True))

# URL query 段：`?name=value` / `&name=value`，只吃值，其余字节（参数名/顺序/编码）原样保留。
# 不用 parse_qsl + urlencode 重排：那会重写百分号编码与空参数形态。
_URL_PARAM_RE = re.compile(
    r"(?i)(?P<lead>[?&])(?P<name>" + _PARAM_ALT + r")=(?P<value>[^&#\s]*)")

CREDENTIAL_HEADERS = frozenset({"authorization", "private-token", "x-gitee-token"})

_TEXT_KEY_RE = re.compile(
    r"(?i)(?P<prefix>\b(?:" + _PARAM_ALT + r")\b[\"']?\s*[=:]\s*[\"']?)"
    r"(?P<value>[^\s&\"'<>,;)\]]+)")

# `Bearer <凭据>` / `token <凭据>` / `Basic <凭据>`（已掩码的 *** 不变，幂等）
_TEXT_BEARER_RE = re.compile(
    r"(?i)\b(Bearer|token|Basic)\s+(?!\*\*\*)([A-Za-z0-9._~+/=\-]{6,})")

# 裸 token 前缀（异常串里可能只有一个凭据、没有参数名）
_TEXT_PREFIX_RE = re.compile(r"\b(grape_|gcw_|rta_|tk_|ghp_|glpat_)[A-Za-z0-9_\-]{6,}")

# URL 编码赋值形态（嵌套 URL / 上游错误回显）：`access_token%3D<凭据>`、`%26access_token%3D…`。
# 这里不能用 `\b` 定位参数名：编码形态前面是 `%26`，末位 `6` 是 word 字符，`\b` 不成立
# （Issue #3737 复审 Required 项即此边界缺陷 → `%26` 形态整体漏匹配、凭据照旧落日志）。
# 改为显式吞掉可选编码分隔符后再重建，分隔符原样保留，只掩码值。
_TEXT_ENCODED_KV_RE = re.compile(
    r"(?i)(?P<lead>%26|%3F|%23|%3B)?(?P<name>" + _PARAM_ALT + r")(?P<sep>%3[dD])"
    r"(?P<value>[^\s&\"'<>]+)")


def redact_url(url) -> str:
    if not isinstance(url, str):
        return URL_PLACEHOLDER
    try:
        urlsplit(url)
    except Exception:
        return URL_PLACEHOLDER
    try:
        return _URL_PARAM_RE.sub(
            lambda m: f"{m.group('lead')}{m.group('name')}={MASK}", url)
    except Exception:
        return URL_PLACEHOLDER


def redact_headers(headers) -> dict:
    if not isinstance(headers, Mapping):
        return {}
    out = {}
    for key, value in headers.items():
        try:
            sensitive = str(key).strip().lower() in CREDENTIAL_HEADERS
        except Exception:
            sensitive = False
        out[key] = MASK if sensitive else value
    return out


def redact_text(text) -> str:
    if text is None:
        return ""
    if not isinstance(text, str):
        try:
            text = str(text)
        except Exception:
            return TEXT_PLACEHOLDER
    try:
        out = _TEXT_ENCODED_KV_RE.sub(
            lambda m: f"{m.group('lead') or ''}{m.group('name')}{m.group('sep')}{MASK}",
            text)
        out = _TEXT_KEY_RE.sub(lambda m: m.group("prefix") + MASK, out)
        out = _TEXT_BEARER_RE.sub(lambda m: f"{m.group(1)} {MASK}", out)
        out = _TEXT_PREFIX_RE.sub(lambda m: m.group(1) + MASK, out)
        return out
    except Exception:
        return TEXT_PLACEHOLDER