"""security_rotation.contract — split module (facade: src.kernel.security_rotation)."""
from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, timezone



class RotationError(RuntimeError):
    """密钥轮换配置/校验/写入失败（调用方不得据此假设原文件被修改）。"""


def _coerce_now(now=None) -> datetime:
    """把 now（None/datetime/epoch/ISO 串）规整为秒精度 UTC datetime。"""
    if now is None:
        dt = datetime.now(timezone.utc)
    elif isinstance(now, datetime):
        dt = now
    elif isinstance(now, (int, float)) and not isinstance(now, bool):
        dt = datetime.fromtimestamp(float(now), tz=timezone.utc)
    elif isinstance(now, str):
        raw = now.strip()
        if not raw:
            raise RotationError("now 不能为空字符串")
        try:
            if _EPOCH_RE.match(raw):
                dt = datetime.fromtimestamp(float(raw), tz=timezone.utc)
            else:
                parsed = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
                dt = datetime.fromisoformat(parsed)
        except (ValueError, OverflowError) as e:
            raise RotationError(f"now 不是合法时间（ISO UTC 或 epoch 秒）：{now!r}") from e
    else:
        raise RotationError(f"now 类型不支持：{type(now).__name__}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(_ISO_FMT)


def _parse_iso(value, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise RotationError(f"{label} 不是合法 ISO UTC 时间：{value!r}")
    raw = value.strip()
    try:
        parsed = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        dt = datetime.fromisoformat(parsed)
    except ValueError as e:
        raise RotationError(f"{label} 不是合法 ISO UTC 时间：{value!r}") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _as_bool(value, label: str, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off", ""):
            return False
    raise RotationError(f"{label} 必须是布尔值（true/false）")


def _as_number(value, label: str, default: float | None = None,
               *, allow_zero: bool = False) -> float:
    if value is None:
        if default is None:
            raise RotationError(f"{label} 不能为空")
        return float(default)
    if isinstance(value, bool):
        raise RotationError(f"{label} 必须是数字")
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        try:
            num = float(value.strip())
        except ValueError as e:
            raise RotationError(f"{label} 必须是数字") from e
    else:
        raise RotationError(f"{label} 必须是数字")
    if num != num or num in (float("inf"), float("-inf")):
        raise RotationError(f"{label} 必须是有限数字")
    if num < 0 or (num == 0 and not allow_zero):
        bound = "非负数" if allow_zero else "正数"
        raise RotationError(f"{label} 必须是{bound}")
    return num


log = logging.getLogger("devops-bot")


DOMAINS = ("jwt", "admin_jwt", "llm_broker")


KID_PREFIXES = {"jwt": "j", "admin_jwt": "aj", "llm_broker": "bk"}


ENV_SECRET_NAMES = {
    "jwt": "JWT_SECRET",
    "admin_jwt": "ADMIN_JWT_SECRET",
    "llm_broker": "GRAPE_LLM_TOKEN_SECRET",
}


_DEFAULT_CHECK_MINUTES = 60.0


_DEFAULT_INTERVAL_DAYS = 30.0


_DEFAULT_GRACE_DAYS = 30.0


_DEFAULT_GRACE_MINUTES = 70.0  # 票 TTL 默认 65min + 5min 余量；省略时按 helper 动态推导


_DEFAULT_PROPAGATION_SECONDS = 5.0


_SECONDS_PER_MINUTE = 60.0


_DEFAULT_LOCK_TTL_SECONDS = 60


_LEADER_TTL_MIN_SECONDS = 120


_LEADER_TTL_MARGIN_SECONDS = 60


_DEFAULT_STOP_TIMEOUT_SECONDS = 5.0


_ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"


_BACKUP_SUFFIX = ".bak-key-rotation"


_LOCK_SUFFIX = ".rotation.lock"


_SCHEDULER_MIN_SLEEP = 0.05


_SCHEDULER_ENV = "GRAPE_SECURITY_ROTATION_POLL_SECONDS"


_GENERATE_RETRIES = 64


_EPOCH_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


_MODE_SINGLE = "single_host"


_MODE_SHARED = "shared"


_LEADER_LOCK_PREFIX = "security-rotation:"


_PENDING_KEYS = ("pending_kid", "pending_since", "pending_old_kid")


_LOCK_REGISTRY: dict[str, threading.Lock] = {}


_LOCK_REGISTRY_GUARD = threading.Lock()


_PROCESS_LOCK_WARNED: set[str] = set()


_LEADER_LOCAL_LOCKS: dict[str, threading.Lock] = {}


_LEADER_LOCAL_GUARD = threading.Lock()
