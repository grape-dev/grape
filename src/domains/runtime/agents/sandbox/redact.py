from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Sequence

log = logging.getLogger("devops-bot")

_PLACEHOLDER = "[REDACTED]"
_MAX_INPUT_LEN = 1_000_000


def mask_secret_value(value: str) -> str:
    """长度保留掩码：首尾各留 4 字符，中间等量星号（Issue #7104）。

    日志链路用它可以原位回显（前端按长度渲染、人工可辨认首尾），
    非日志链路仍用占位串 ``[REDACTED]``。
    """
    s = str(value or "")
    n = len(s)
    if n < 12:
        return "*" * n
    return s[:4] + "*" * (n - 8) + s[-4:]



# 凭据键名（credential-filter.json 敏感子串 + OAuth 客户端字段）。键值对与结构体
# 键名两处共用同一份，避免「KV 命中而 dict 键不命中」的口径裂缝。
_CREDENTIAL_KEY_ALT = (
    r'client[_-]?secret|client[_-]?id|secret[_-]?key|secret[_-]?id|secret'
    r'|api[_-]?key|apikey|api-key|access[_-]?key|access[_-]?token'
    r'|private[_-]?key|private-key|token[_-]?url|auth[_-]?token|refresh[_-]?token'
    r'|credential'
)
_CREDENTIAL_KEY_NAME = re.compile(r'(?i)^(?:' + _CREDENTIAL_KEY_ALT + r')$')


def is_credential_key(name) -> bool:
    """键名是否凭据类（结构体逐键掩码用；值是否 ≥8 位由调用方判断）。"""
    return bool(_CREDENTIAL_KEY_NAME.match(str(name or "")))


class _SensitivePatterns:

    OPENAI_KEY: re.Pattern = re.compile(r'sk-[a-zA-Z0-9]{20,}')
    # 2. GitCode PAT（已知前缀格式兜底，精确值 redact 为主）
    GITCODE_PAT: re.Pattern = re.compile(r'\b[A-Z]{4}_\d_[A-Za-z0-9_]{18,}_[A-Za-z0-9_]{16,}\b')
    AWS_AK: re.Pattern = re.compile(r'\bAKIA[0-9A-Z]{16}\b')
    AWS_SK: re.Pattern = re.compile(
        r'(?i)aws_secret(?:_access)?_key["\s:=]+([A-Za-z0-9/+=]{40})')
    HUAWEI_AK: re.Pattern = re.compile(r'\bHPUA[A-Z0-9]{16,20}\b')
    PRIVATE_KEY: re.Pattern = re.compile(
        r'-----BEGIN\s+(?:RSA\s+|EC\s+|OPENSSH\s+|PGP\s+)?PRIVATE\s+KEY-----')
    JWT: re.Pattern = re.compile(
        r'\beyJ[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}\b')
    DB_CONN: re.Pattern = re.compile(
        r'\b(?:postgres|postgresql|mysql|mongodb|redis)://[^\s:]+:[^\s@]+@[^\s]+')
    PASSWORD: re.Pattern = re.compile(
        r'(?i)(?:password|passwd|pwd)["\s:=]+(\S{8,})')
    SSH_PATH: re.Pattern = re.compile(r'(?:~/\.ssh|/home/[^\s]+/\.ssh)/[^\s]+')
    # Issue #7104：凭据键名（credential-filter.json 敏感子串 + oauth 客户端字段）。
    # 值 ≥8 位才掩码，避免把 `token: none` 之类普通词误伤；键名与分隔符原样保留。
    CREDENTIAL_KV: re.Pattern = re.compile(
        r'(?i)(?<![A-Za-z0-9])'
        r'(?:' + _CREDENTIAL_KEY_ALT + r')'
        r'(?P<sep>["\']?\s*[:=]\s*)'
        r'(?P<v>"[^"\n]{8,}"|\'[^\'\n]{8,}\'|[^\s"\'`,;&|<>]{8,})')
    # 以下条目与 payload_guard 的日志兜底同构（Issue #7104 收口读侧口径）。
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
        re.DOTALL)


_PATTERN_MAP: list[tuple[re.Pattern, str, str]] = [
    # 完整私钥块先于「仅 BEGIN 头」规则：否则头先被掩码、块规则再也认不出闭合体，
    # 私钥正文会留在日志里。只有头的残缺块仍由 PRIVATE_KEY 命中。
    (_SensitivePatterns.PRIVATE_KEY_BLOCK, "private_key_block", "high"),
    (_SensitivePatterns.PRIVATE_KEY, "private_key", "high"),
    (_SensitivePatterns.OPENAI_KEY, "openai_key", "high"),
    (_SensitivePatterns.AWS_AK, "aws_ak", "high"),
    (_SensitivePatterns.AWS_SK, "aws_sk", "high"),
    (_SensitivePatterns.HUAWEI_AK, "huawei_ak", "high"),
    (_SensitivePatterns.GITCODE_PAT, "gitcode_pat", "high"),
    (_SensitivePatterns.JWT, "jwt", "medium"),
    (_SensitivePatterns.DB_CONN, "db_connection", "high"),
    (_SensitivePatterns.PASSWORD, "password", "medium"),
    (_SensitivePatterns.SSH_PATH, "ssh_path", "low"),
    (_SensitivePatterns.PRIVATE_KEY_BLOCK, "private_key_block", "high"),
    (_SensitivePatterns.PRESIGNED_QUERY, "presigned_query", "high"),
    (_SensitivePatterns.BEARER, "bearer", "medium"),
    (_SensitivePatterns.SSHPASS, "sshpass", "high"),
    (_SensitivePatterns.CREDENTIAL_KV, "credential_kv", "medium"),
]


def _mask_match(m: re.Match, mask: bool) -> str:
    """替换一次命中的值：掩码模式保留长度与首尾各 4 字符。

    优先掩码命名组 ``v``（键名与分隔符原样保留）；否则掩码 1 号捕获组（规则已
    把值放进该组）；无捕获组时整段掩码。
    """
    if not mask:
        return _PLACEHOLDER
    group_name = "v" if "v" in m.re.groupindex else None
    if group_name is not None and m.group(group_name) is not None:
        start, end = m.start(group_name), m.end(group_name)
        val = m.group(group_name)
    elif m.groups() and m.group(1) is not None:
        start, end = m.start(1), m.end(1)
        val = m.group(1)
    else:
        start, end = m.start(), m.end()
        val = m.group(0)
    whole = m.group(0)
    offset = m.start()
    return (whole[:start - offset] + mask_secret_value(val)
            + whole[end - offset:])



@dataclass
class RedactResult:
    text: str
    redacted_count: int = 0
    matches: list[dict] = field(default_factory=list)



class RedactEngine:

    def __init__(self, secret_values: Sequence[str] | None = None,
                 mask: bool = False):
        # 构造后完全不可变——tuple 快照
        self._secret_values: tuple[str, ...] = tuple(
            v for v in (secret_values or []) if v and len(v) >= 4)
        # mask=True：日志链路用长度保留掩码；默认占位串保持既有调用方语义不变
        self._mask = bool(mask)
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

        # 第一层：精确值替换（先跑——高置信度已知 secret 优先消耗）
        # clear() 后 _secret_values 为空 tuple，跳过
        secrets = self._secret_values if not self._closed else ()
        for secret in secrets:
            if secret and secret in result_text:
                count = result_text.count(secret)
                replacement = mask_secret_value(secret) if self._mask else _PLACEHOLDER
                result_text = result_text.replace(secret, replacement)
                matches.append({
                    "type": "exact_value",
                    "confidence": "high",
                    "count": count,
                })

        # 第二层：正则模式令牌化（后跑——在精确值替换后的文本上兜底）
        for pattern, type_name, confidence in _PATTERN_MAP:
            try:
                if self._mask:
                    count = 0

                    def _sub(m, _type=type_name):
                        nonlocal count
                        count += 1
                        return _mask_match(m, True)

                    result_text = pattern.sub(_sub, result_text)
                    if count:
                        matches.append({
                            "type": type_name,
                            "confidence": confidence,
                            "count": count,
                        })
                else:
                    found = pattern.findall(result_text)
                    if found:
                        count = len(found) if isinstance(found, list) else 1
                        result_text = pattern.sub(_PLACEHOLDER, result_text)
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
                result_text = _PLACEHOLDER
            except Exception as e:
                self._error_count += 1
                log.error(
                    f"redact error (fail-closed): pattern={type_name} "
                    f"input_len={len(text)} error={e}")
                result_text = _PLACEHOLDER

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
