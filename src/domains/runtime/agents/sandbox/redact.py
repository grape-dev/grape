from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Sequence

log = logging.getLogger("devops-bot")

_PLACEHOLDER = "[REDACTED]"
_MAX_INPUT_LEN = 1_000_000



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


_PATTERN_MAP: list[tuple[re.Pattern, str, str]] = [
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
]



@dataclass
class RedactResult:
    text: str
    redacted_count: int = 0
    matches: list[dict] = field(default_factory=list)



class RedactEngine:

    def __init__(self, secret_values: Sequence[str] | None = None):
        # 构造后完全不可变——tuple 快照
        self._secret_values: tuple[str, ...] = tuple(
            v for v in (secret_values or []) if v and len(v) >= 4)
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
                result_text = result_text.replace(secret, _PLACEHOLDER)
                matches.append({
                    "type": "exact_value",
                    "confidence": "high",
                    "count": count,
                })

        # 第二层：正则模式令牌化（后跑——在精确值替换后的文本上兜底）
        for pattern, type_name, confidence in _PATTERN_MAP:
            try:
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
