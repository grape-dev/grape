from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Sequence

log = logging.getLogger("devops-bot")

_PLACEHOLDER = "[REDACTED]"
# 已脱敏的值原样跳过：写侧可能收到 executor 先脱敏过的文本，再次掩码必须幂等，
# 否则占位串被当成新明文改写。
_PLACEHOLDERS = frozenset({_PLACEHOLDER, "***REDACTED***"})
_MAX_INPUT_LEN = 1_000_000

# 数值五源（架构闸 B2）：来源=五源登记：<undecided: 需要短凭据明文暴露面与可辨认
# 首尾的权衡测量>。长度保留掩码在首尾各留该宽度字符，值 12–16 时会露出 8 位明文。
MASK_VISIBLE_CHARS = 4
# 数值五源（架构闸 B2）：来源=五源登记：<undecided: 需要短凭据明文暴露面的泄漏度量>。
# 短于该长度的凭据整段打星，不保留首尾。
MIN_SECRET_LEN = 12
# 数值五源（架构闸 B2）：来源=本项目已记录（Issue #7104 结构化键名层口径：dict 值 ≥8 位
# 才掩码，避免把 `token: none` 一类普通词误伤）。
MIN_VALUE_FOR_MASK = 8
# 数值五源（架构闸 B2）：来源=本项目已记录（Issue #7104 精确值层口径：精确值 ≥4 位，
# 更短的值做全局子串替换误伤面过大）。
MIN_SECRET_VALUE_LEN = 4
# 键值对规则的值下限沿旧 payload_guard 口径（裸值 ≥3 位起掩）；带引号的值不设下限，
# 否则 prompts 里 `client_secret="ab"` 一类短值原样回显。更短的值误伤面过大。
MIN_KV_VALUE_LEN = 3
# 裸值区间停在引号与 JSON/分隔标点之前：值区间含引号会把 JSON 结构改写坏。
_MASKED_VALUE_BODY = r'[^\s"\'`,;&|<>]'
# 值区间不含引号：带引号的值用 lookbehind/ahead 只取内层，引号与标点留在原地，
# 整串掩码后 JSON 仍可解析。
_MIN_KV_VALUE_REPEAT = '{' + str(MIN_KV_VALUE_LEN) + ',}'
_MASKED_VALUE = (
    r'(?P<v>(?<=["\'])[^"\'\n]+(?=["\'])|'
    + _MASKED_VALUE_BODY + _MIN_KV_VALUE_REPEAT + r')'
)


def mask_secret_value(value: str) -> str:
    """长度保留掩码：首尾各留 ``MASK_VISIBLE_CHARS`` 字符，中间等量星号。

    日志链路用它可以原位回显（前端按长度渲染、人工可辨认首尾）；
    非日志链路仍用占位串 ``[REDACTED]``。已是占位串的值原样返回，保证重复掩码不变形。
    """
    s = str(value or "")
    if s.strip("\"'") in _PLACEHOLDERS:
        return s
    n = len(s)
    if n < MIN_SECRET_LEN:
        return "*" * n
    return (s[:MASK_VISIBLE_CHARS] + "*" * (n - 2 * MASK_VISIBLE_CHARS)
            + s[-MASK_VISIBLE_CHARS:])


def _is_placeholder(value: str) -> bool:
    return str(value or "").strip("\"'") in _PLACEHOLDERS


# 凭据键名模式，来源为 credential-filter.json 的敏感子串与 OAuth 客户端字段。
_CREDENTIAL_KEY_ALT = (
    r'client[_-]?secret|client[_-]?id|secret[_-]?key|secret[_-]?id|secret'
    r'|api[_-]?key|apikey|api-key|access[_-]?key|access[_-]?token'
    r'|private[_-]?key|private-key|token[_-]?url|auth[_-]?token|refresh[_-]?token'
    r'|passphrase|password|passwd|pwd|pass|pw|token|repo[_-]?cr|credential'
)
# 键名以凭据词收尾即命中（`gitcode_webhook_token` 这类带前缀键也纳入），
# 左边界排除字母数字以免 `compass` 一类普通词误伤。
_CREDENTIAL_KEY_NAME = re.compile(
    r'(?i)(?:^|[^A-Za-z0-9])(?:' + _CREDENTIAL_KEY_ALT + r')$')


def is_credential_key(name) -> bool:
    """键名是否凭据类（结构体逐键掩码用；值是否 ≥8 位由调用方判断）。"""
    return bool(_CREDENTIAL_KEY_NAME.search(str(name or "")))


class _SensitivePatterns:

    OPENAI_KEY: re.Pattern = re.compile(r'sk-[a-zA-Z0-9]{20,}')
    # GitCode PAT（已知前缀格式兜底，精确值 redact 为主）
    GITCODE_PAT: re.Pattern = re.compile(r'\b[A-Z]{4}_\d_[A-Za-z0-9_]{18,}_[A-Za-z0-9_]{16,}\b')
    # GitHub / Slack / Google 常见 token 形态（上游/工具回显兜底）
    GITHUB_PAT: re.Pattern = re.compile(r'\b(?:ghp|gho|ghs|ghr|ghu)_[A-Za-z0-9]{20,}\b')
    GITHUB_FINE_PAT: re.Pattern = re.compile(r'\bgithub_pat_[A-Za-z0-9_]{20,}\b')
    SLACK_TOKEN: re.Pattern = re.compile(r'\bxox[abprs]-[A-Za-z0-9-]{10,}\b')
    GOOGLE_API_KEY: re.Pattern = re.compile(r'\bAIza[0-9A-Za-z_\-]{16,}\b')
    # grape 自签票据形态（sk-grape- 随机串 / 历史 rbt_、tkh1）——平台 sk- 规则
    # 因连字符不命中 sk-grape-，必须单列，防票据明文进任务日志/错误摘要。
    GRAPE_TICKET: re.Pattern = re.compile(r'\b(?:sk-grape-|rbt_|tkh1)[A-Za-z0-9_.\-]{8,}\b')
    AWS_AK: re.Pattern = re.compile(r'\bAKIA[0-9A-Z]{16}\b')
    AWS_SK: re.Pattern = re.compile(
        r'(?i)aws_secret(?:_access)?_key["\s:=]+([A-Za-z0-9/+=]{40})')
    HUAWEI_AK: re.Pattern = re.compile(r'\bHPUA[A-Z0-9]{16,20}\b')
    # 华为云等 env_extra 展开的 ak/sk 形态：前缀保留，值部分掩码。
    AKSK: re.Pattern = re.compile(r'\b(?:ak|sk)(?P<v>[a-z0-9]{16,})\b', re.IGNORECASE)
    # 私钥块大小写不敏感：prompt 里小写 `-----begin … private key-----` 同样是私钥。
    PRIVATE_KEY: re.Pattern = re.compile(
        r'-----BEGIN\s+(?:RSA\s+|EC\s+|OPENSSH\s+|PGP\s+)?PRIVATE\s+KEY-----',
        re.IGNORECASE)
    JWT: re.Pattern = re.compile(
        r'\beyJ[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}\b')
    DB_CONN: re.Pattern = re.compile(
        r'\b(?:postgres|postgresql|mysql|mongodb|redis)://[^\s:]+:[^\s@]+@[^\s]+')
    PASSWORD: re.Pattern = re.compile(
        r'(?i)(?:password|passwd|pwd)["\'\s:=]+' + _MASKED_VALUE)
    SSH_PATH: re.Pattern = re.compile(r'(?:~/\.ssh|/home/[^\s]+/\.ssh)/[^\s]+')
    # 凭据键名（同 _CREDENTIAL_KEY_ALT）：值 ≥8 位才掩码，避免把 `token: none`
    # 之类普通词误伤；键名与分隔符原样保留。
    CREDENTIAL_KV: re.Pattern = re.compile(
        r'(?i)(?<![A-Za-z0-9])'
        r'(?:' + _CREDENTIAL_KEY_ALT + r')'
        r'(?P<sep>["\']?\s*[:=]\s*["\']?)'
        + _MASKED_VALUE)
    # 预签名 query / Bearer / sshpass / 私钥块规则与 payload_guard 日志兜底同构。
    PRESIGNED_QUERY: re.Pattern = re.compile(
        r'(?i)(?P<pre>[?&](?:x-amz-signature|x-amz-credential|x-amz-security-token'
        r'|accesskeyid|ossaccesskeyid|signature|security-token|expires)=)'
        r'(?P<v>[^&\s"\'<>]+)')
    BEARER: re.Pattern = re.compile(
        r'(?i)(?P<pre>\bbearer\s+)(?P<v>[a-z0-9._\-]{8,})')
    SSHPASS: re.Pattern = re.compile(
        r'(?i)(?P<pre>sshpass\s+-p\s*)(?P<v>[^\s]+)')
    PRIVATE_KEY_BLOCK: re.Pattern = re.compile(
        r'-----BEGIN\s+(?:[A-Z]+\s+)*PRIVATE\s+KEY-----'
        r'(?P<v>.*?)'
        r'-----END\s+(?:[A-Z]+\s+)*PRIVATE\s+KEY-----',
        re.DOTALL | re.IGNORECASE)


_PATTERN_MAP: list[tuple[re.Pattern, str, str]] = [
    # 完整私钥块规则先于单头规则：块整体掩码，否则头被替换后块规则认不出闭合体、
    # 私钥正文留在日志里；只有 BEGIN 头的残缺块由 PRIVATE_KEY 命中。
    (_SensitivePatterns.PRIVATE_KEY_BLOCK, "private_key_block", "high"),
    (_SensitivePatterns.PRIVATE_KEY, "private_key", "high"),
    (_SensitivePatterns.OPENAI_KEY, "openai_key", "high"),
    (_SensitivePatterns.AWS_AK, "aws_ak", "high"),
    (_SensitivePatterns.AWS_SK, "aws_sk", "high"),
    (_SensitivePatterns.HUAWEI_AK, "huawei_ak", "high"),
    (_SensitivePatterns.AKSK, "aksk", "high"),
    (_SensitivePatterns.GITCODE_PAT, "gitcode_pat", "high"),
    (_SensitivePatterns.GITHUB_PAT, "github_pat", "high"),
    (_SensitivePatterns.GITHUB_FINE_PAT, "github_fine_pat", "high"),
    (_SensitivePatterns.SLACK_TOKEN, "slack_token", "high"),
    (_SensitivePatterns.GOOGLE_API_KEY, "google_api_key", "high"),
    (_SensitivePatterns.GRAPE_TICKET, "grape_ticket", "high"),
    (_SensitivePatterns.JWT, "jwt", "medium"),
    (_SensitivePatterns.DB_CONN, "db_connection", "high"),
    (_SensitivePatterns.PASSWORD, "password", "medium"),
    (_SensitivePatterns.SSH_PATH, "ssh_path", "low"),
    (_SensitivePatterns.PRESIGNED_QUERY, "presigned_query", "high"),
    (_SensitivePatterns.BEARER, "bearer", "medium"),
    (_SensitivePatterns.SSHPASS, "sshpass", "high"),
    (_SensitivePatterns.CREDENTIAL_KV, "credential_kv", "medium"),
]


def _match_span(m: re.Match) -> tuple[int, int, str | None]:
    """命中里要被掩码的值区间：优先命名组 ``v``，其次捕获组，否则整段。"""
    if "v" in m.re.groupindex and m.group("v") is not None:
        return m.start("v"), m.end("v"), m.group("v")
    if m.groups() and m.group(1) is not None:
        return m.start(1), m.end(1), m.group(1)
    return m.start(), m.end(), m.group(0)


def _mask_match(m: re.Match) -> str:
    """掩码一次命中的值：键名与分隔符原样保留，保留命中值的长度与首尾各 4 字符。"""
    start, end, val = _match_span(m)
    whole = m.group(0)
    offset = m.start()
    return (whole[:start - offset] + mask_secret_value(val)
            + whole[end - offset:])


def _placeholder_match(m: re.Match, placeholder: str) -> str:
    """用占位串替换命中值：键名与分隔符原样保留，便于读侧识别被掩码的字段。"""
    start, end, _ = _match_span(m)
    whole = m.group(0)
    offset = m.start()
    return whole[:start - offset] + placeholder + whole[end - offset:]


@dataclass
class RedactResult:
    text: str
    redacted_count: int = 0
    matches: list[dict] = field(default_factory=list)


class RedactEngine:

    def __init__(self, secret_values: Sequence[str] | None = None,
                 mask: bool = False, placeholder: str = _PLACEHOLDER):
        # 构造后完全不可变——tuple 快照
        self._secret_values: tuple[str, ...] = tuple(
            v for v in (secret_values or []) if v and len(v) >= MIN_SECRET_VALUE_LEN)
        # mask=True：日志链路用长度保留掩码；默认占位串保持既有调用方语义不变。
        # placeholder 允许旧调用方保留 `***REDACTED***` 形态，规则表仍只有一份。
        self._mask = bool(mask)
        self._placeholder = placeholder or _PLACEHOLDER
        self._error_count = 0
        self._closed = False

    def redact(self, text: str) -> RedactResult:
        if text is None:
            log.warning("redact received None input, returning empty")
            return RedactResult(text="")
        if isinstance(text, bytes):
            try:
                text = text.decode("utf-8", errors="replace")
            except Exception as e:
                self._error_count += 1
                log.error(f"redact bytes decode failed (fail-open): {e}")
                return RedactResult(text="")
        elif not isinstance(text, str):
            log.warning(f"redact received non-str input type={type(text).__name__}, "
                        f"caller should json.dumps first")
            text = str(text)
        if not text:
            return RedactResult(text="")

        # 输入长度截断防 ReDoS
        if len(text) > _MAX_INPUT_LEN:
            log.warning(f"redact input truncated: {len(text)} > {_MAX_INPUT_LEN}")
            text = text[:_MAX_INPUT_LEN]

        result_text = text
        matches: list[dict] = []

        # 精确值替换：已知 secret 优先消耗，避免后续正则重复处理同一段。
        # clear() 后 _secret_values 为空 tuple，跳过
        secrets = self._secret_values if not self._closed else ()
        for secret in secrets:
            if secret and secret in result_text:
                count = result_text.count(secret)
                replacement = (mask_secret_value(secret) if self._mask
                               else self._placeholder)
                result_text = result_text.replace(secret, replacement)
                matches.append({
                    "type": "exact_value",
                    "confidence": "high",
                    "count": count,
                })

        # 正则模式令牌化：在精确值替换后的文本上兜底未知凭据。
        for pattern, type_name, confidence in _PATTERN_MAP:
            try:
                if self._mask:
                    count = 0

                    def _sub(m, _type=type_name):
                        nonlocal count
                        if _is_placeholder(_match_span(m)[2]):
                            return m.group(0)
                        count += 1
                        return _mask_match(m)

                    result_text = pattern.sub(_sub, result_text)
                    if count:
                        matches.append({
                            "type": type_name,
                            "confidence": confidence,
                            "count": count,
                        })
                else:
                    count = 0

                    def _sub(m, _type=type_name):
                        nonlocal count
                        if _is_placeholder(_match_span(m)[2]):
                            return m.group(0)
                        count += 1
                        return _placeholder_match(m, self._placeholder)

                    result_text = pattern.sub(_sub, result_text)
                    if count:
                        matches.append({
                            "type": type_name,
                            "confidence": confidence,
                            "count": count,
                        })
            except TypeError as e:
                self._error_count += 1
                log.error(
                    f"redact TypeError (fail-closed): pattern={type_name} "
                    f"input_len={len(text)} error={e}")
                result_text = self._placeholder
            except Exception as e:
                self._error_count += 1
                log.error(
                    f"redact error (fail-closed): pattern={type_name} "
                    f"input_len={len(text)} error={e}")
                result_text = self._placeholder

        return RedactResult(
            text=result_text,
            redacted_count=len(matches),
            matches=matches,
        )

    def clear(self) -> None:
        self._closed = True
        self._secret_values = ()

    @property
    def error_count(self) -> int:
        return self._error_count

    @property
    def masking(self) -> bool:
        return self._mask


class NullRedactEngine:

    def redact(self, text: str) -> RedactResult:
        if text is None:
            return RedactResult(text="")
        if isinstance(text, bytes):
            try:
                text = text.decode("utf-8", errors="replace")
            except Exception:
                return RedactResult(text="")
        elif not isinstance(text, str):
            text = str(text)
        return RedactResult(text=text)

    def clear(self) -> None:
        pass

    @property
    def error_count(self) -> int:
        return 0
