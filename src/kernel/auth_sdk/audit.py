"""会话令牌生命周期审计（Issue #6562）。

写进平台既有的通用审计流水 `audit_logs`（event_type + detail + 哈希链），不另建专表：
令牌事件只是审计的一类，同一张表才能一个入口检索全部动作、并复用防篡改链。
只记**改变凭据状态**的事件：issue / extend / revoke / leak。
不记每次请求的使用流水（认证热路径不写库）；不落明文令牌，明文在写出前被
``tk_***`` 替换——审计表本身不能变成新的泄漏源。

调用约定：best-effort。审计失败只告警，绝不阻断签发/续期/吊销的业务路径。
"""
from __future__ import annotations

import re

from src.kernel.config import log
from src.kernel.ports import tokens as _tokens

#: 允许的事件枚举；表外取值按 "unknown" 记账前先归一，避免脏数据进表。
AUDIT_EVENTS = ("issue", "extend", "revoke", "leak", "rotate")

#: 明文令牌形态：tk_/tko_ + 足够长的随机体。命中即脱敏（含 tko_ 长令牌）。
_TK_PATTERN = re.compile(r"\b(tko?)_[A-Za-z0-9_\-]{8,}")


def redact_token_plaintext(text: str) -> str:
    """把 detail 里的明文令牌替换成 ``tk_***``（保留前缀以便分辨种类）。"""
    if not text:
        return ""
    return _TK_PATTERN.sub(lambda m: f"{m.group(1)}_***", str(text))


def audit_session_token_event(event: str, session_key: str = "", *,
                              token_sha_prefix: str = "",
                              actor: str = "",
                              detail: str = "") -> None:
    """写一条审计事件（best-effort，失败只告警）。"""
    ev = (event or "").strip().lower()
    if ev not in AUDIT_EVENTS:
        ev = "unknown"
    safe_detail = redact_token_plaintext(detail)[:2000]
    safe_prefix = str(token_sha_prefix or "")[:16]
    try:
        _tokens.session_token_audit_append(
            ev, str(session_key or "")[:191],
            token_sha_prefix=safe_prefix,
            actor=str(actor or "")[:64],
            detail=safe_detail,
        )
    except Exception as e:  # noqa: BLE001 - 审计不得反噬业务
        log.warning(f"session token audit failed event={ev} key={session_key}: {e}")
