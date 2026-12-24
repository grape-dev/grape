"""Worker-pull job 契约：心跳 / 租约 / claim / 重试退避 / 能力协商的唯一口径。

控制面（mgmt）与数据面（runtime routes / cloud_worker）都只读这一份常量，
不允许各自硬编码（历史债务：120s / 90s / 600s 三套心跳口径）。

口径定义（与文档 §10.22 / §10.23 对应）：
- ``WORKER_HEARTBEAT_SEC``：Worker 在线窗口（last_seen 超过即视为离线）。
  claim 入队闸、scan 在线判定、executor precheck 共用同一个值。
- claim 租约（lease_until）：Worker 认领后 job 的独占窗口，默认 5 个心跳
  （120s × 5 = 600s，与历史 PROBE_LEASE_SECONDS 默认一致）。迟到/失联的
  Worker 不会永久占号：租约到期后 job 回到 queued。
- claim ``limit``：单次 claim 最多取几个 job（默认 1，上限 ``claim_limit_max()``，
  契约 ≤100，env ``WORKER_CLAIM_LIMIT_MAX``）。
- claim ``timeout_s``：本次租约覆盖值（clamp 30..3600），不改变全局口径。
- 重试退避：失败回报 → ``attempt+1`` 后按 ``retry_backoff_schedule()`` 递进，
  封顶 ``retry_backoff_cap_seconds()``；超过 max_attempts（默认
  ``max_attempts_default()``，job 行可按行覆盖）进 dead_letter。
- 能力协商：老 Worker 不声明 capabilities 时只投递历史 job_type
  （probe/health/scan/observe/cleanup）；check_template / kill_sandbox /
  validate_cred 需要 Worker 显式声明且带非空 worker_version，否则不投递
  （不是 claim 后判失败）。

环境变量（均为可选）：
  WORKER_HEARTBEAT_SEC   在线窗口（默认 120；旧名 PROBE_EXECUTOR_TTL_SEC 兼容读取）
  WORKER_CLAIM_LEASE_SEC 租约覆盖（默认 5 × 心跳；旧名 PROBE_LEASE_SECONDS 兼容读取）
  WORKER_CLAIM_LIMIT_MAX claim 上限（默认 100，下限 1）
  WORKER_JOB_MAX_ATTEMPTS 默认最大尝试次数（默认 5，下限 1）
  WORKER_JOB_MAX_ATTEMPTS_MAX job 行最大尝试次数上限（默认 20，下限 1）
  WORKER_JOB_RETRY_BACKOFF_SEC 退避序列，逗号分隔（默认 5,15,60,300；非法整条回落）
  WORKER_JOB_RETRY_BACKOFF_CAP_SEC 退避封顶（默认 600，下限 1）
"""
from __future__ import annotations

import os

from src.kernel.env_values import env_int


# ── env 解析（数值口径：空白/非法回落默认，下限夹紧，不抛异常）───────────
def _env_int(name: str, default: int) -> int | None:
    """读 env 整数；空/非法返回 None（多来源回退链用 None 表示「没配」）。"""
    raw = os.environ.get(name, "")
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _env_int_list(name: str, default: tuple[int, ...],
                  minimum: int = 1) -> tuple[int, ...]:
    """读 env 正整数序列（逗号分隔）；空/任一项非法 → 整条回落 default。"""
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    out: list[int] = []
    for part in str(raw).split(","):
        part = part.strip()
        if part == "":
            return default
        try:
            out.append(max(minimum, int(part)))
        except (TypeError, ValueError):
            return default
    return tuple(out) if out else default


def claim_limit_max() -> int:
    """claim 上限（契约 1..100 的运行时投影）：env ``WORKER_CLAIM_LIMIT_MAX``。

    空白/非法 → 100；<1 → 1（0 上限等于禁止 claim，按误配夹紧）。
    """
    return env_int("WORKER_CLAIM_LIMIT_MAX", CLAIM_LIMIT_MAX, minimum=1)


# 值 = 5；用途：**已发布 settings 端点**（scan-templates / template check）的
#   请求内等待上界——契约要求「成功路径返回真实结果」，所以默认必须有界等待；
#   超界才 additive 返回 status=queued（超界异步化兜底）。
#   来源：e) 四源未命中（不构成来源）→ 待定（见 docs/issue-7754/pending-values.md
#   对应项的测量方法）；实测状态：未测（需 Worker 回执 p95 与前端可接受空白时长）。
#   admin 内部入口（scan-templates / kill_sandbox）不受本默认影响：它们显式
#   `reply_wait_sec=0`（来源 a：管理台入口 <200ms 明确业务要求），入队即返回。
# env WORKER_SYNC_REPLY_WAIT_SEC：空白/非法回落 5，<0 夹紧到 0；调用点走 sync_reply_wait_sec()。
SYNC_REPLY_WAIT_SEC_DEFAULT = 5
SYNC_REPLY_WAIT_SEC_FLOOR = 0


def sync_reply_wait_sec() -> int:
    """请求内等待 Worker 回执的上界（秒）：env ``WORKER_SYNC_REPLY_WAIT_SEC``。"""
    return env_int("WORKER_SYNC_REPLY_WAIT_SEC", SYNC_REPLY_WAIT_SEC_DEFAULT,
                   minimum=SYNC_REPLY_WAIT_SEC_FLOOR)


def max_attempts_default() -> int:
    """默认最大尝试次数：env ``WORKER_JOB_MAX_ATTEMPTS``（空白/非法 → 5，<1 → 1）。"""
    return env_int("WORKER_JOB_MAX_ATTEMPTS", MAX_ATTEMPTS_DEFAULT, minimum=1)


def max_attempts_max() -> int:
    """job 行尝试次数上限：env ``WORKER_JOB_MAX_ATTEMPTS_MAX``（空白/非法 → 20，<1 → 1）。"""
    return env_int("WORKER_JOB_MAX_ATTEMPTS_MAX", MAX_ATTEMPTS_MAX, minimum=1)


def retry_backoff_schedule() -> tuple[int, ...]:
    """重试退避序列（秒）：env ``WORKER_JOB_RETRY_BACKOFF_SEC`` 逗号分隔整条覆盖。

    空白/非法/任一项非整数 → 整条回落 ``(5, 15, 60, 300)``；逐项下限 1。
    """
    return _env_int_list("WORKER_JOB_RETRY_BACKOFF_SEC", RETRY_BACKOFF_SCHEDULE)


def retry_backoff_cap_seconds() -> int:
    """退避封顶（秒）：env ``WORKER_JOB_RETRY_BACKOFF_CAP_SEC``（空白/非法 → 600，<1 → 1）。"""
    return env_int("WORKER_JOB_RETRY_BACKOFF_CAP_SEC", RETRY_BACKOFF_CAP_SEC, minimum=1)


WORKER_HEARTBEAT_SEC_DEFAULT = 120
WORKER_HEARTBEAT_SEC_FLOOR = 15
# 租约 = N 个心跳：Worker 漏报一次心跳不致命，但失联后 5 个窗口内必须回收。
WORKER_LEASE_HEARTBEAT_MULTIPLIER = 5

CLAIM_LIMIT_DEFAULT = 1
# 值 = 100；来源：a) 已有业务要求——设计文档 §10.22.0 口径修正的 claim 契约 body
#   `limit: 1..100`（docs/design/global-workers.md）；
#   实测状态：未测（批量 claim 收益待按 Worker 并发实测，不改契约上限）。
# env WORKER_CLAIM_LIMIT_MAX：空白/非法回落 100，<1 夹紧；调用点走 claim_limit_max()。
CLAIM_LIMIT_MAX = 100
CLAIM_LEASE_MIN_SEC = 30
CLAIM_LEASE_MAX_SEC = 3600

# 值 = 5；来源：c) 沿用既有同口径常量——src/domains/runtime/webhook_inbox.py:15
#   `DEFAULT_MAX_ATTEMPTS = 5` 与 src/domains/runtime/im/outbox.py:42 `MAX_ATTEMPTS = 5`；
#   实测状态：未测（按 job_type 失败率分布校准后回填 §10.22.13）。
# env WORKER_JOB_MAX_ATTEMPTS：空白/非法回落 5，<1 夹紧；调用点走 max_attempts_default()。
MAX_ATTEMPTS_DEFAULT = 5
MAX_ATTEMPTS_MAX = 20
# 值 = (5, 15, 60, 300)；来源：e) 四源未命中（不构成来源）→ 待定（见 docs/issue-7754/pending-values.md 对应项的测量方法）；
#   实测状态：未测（失败后重试成功所需间隔分布 p95 定档，见 §10.22.13）。
# env WORKER_JOB_RETRY_BACKOFF_SEC：逗号分隔整条覆盖；任一项非法 → 整条回落默认。
RETRY_BACKOFF_SCHEDULE = (5, 15, 60, 300)
# 值 = 600；来源：e) 四源未命中（不构成来源）→ 待定（见 docs/issue-7754/pending-values.md 对应项的测量方法）（须 ≥ 序列末档，否则退避被截平）；
#   实测状态：未测（同上）。
# env WORKER_JOB_RETRY_BACKOFF_CAP_SEC：空白/非法回落 600，<1 夹紧。
RETRY_BACKOFF_CAP_SEC = 600

# 历史 job 类型：老 Worker 包也能执行（不声明 capabilities 时默认只投这些）。
LEGACY_JOB_TYPES = ("probe", "health", "scan", "observe", "cleanup")
# 新契约 job 类型：必须显式声明 capability + worker_version 才投递。
# validate_cred 的语义是「凭据校验（validate_credential）」；存储/协议名受 job 表
# `job_type VARCHAR(16)` 既有列宽约束（202612180013），故用 13 字符短名。
CAPABILITY_JOB_TYPES = ("check_template", "kill_sandbox", "validate_cred")
ALL_JOB_TYPES = LEGACY_JOB_TYPES + CAPABILITY_JOB_TYPES

TERMINAL_JOB_STATUSES = ("succeeded", "failed", "cancelled", "dead_letter")
RETRYABLE_JOB_STATUSES = ("queued", "running")

_REASON_NO_CAPABLE_JOB = "NO_CAPABLE_JOB"
_REASON_REQUIRES_VERSION = "WORKER_CAPABILITY_REQUIRES_VERSION"


def worker_heartbeat_seconds() -> int:
    """Worker 在线窗口（秒）。WORKER_HEARTBEAT_SEC 优先，兼容旧 env。"""
    for name in ("WORKER_HEARTBEAT_SEC", "PROBE_EXECUTOR_TTL_SEC"):
        val = _env_int(name, 0)
        if val is not None:
            return max(WORKER_HEARTBEAT_SEC_FLOOR, val)
    return WORKER_HEARTBEAT_SEC_DEFAULT


def worker_claim_lease_seconds(override=None) -> int:
    """claim 租约（秒）。override（claim timeout_s）优先，clamp 30..3600。"""
    val = None
    if override is not None:
        try:
            val = int(override)
        except (TypeError, ValueError):
            val = None
    if val is None:
        val = _env_int("WORKER_CLAIM_LEASE_SEC", 0)
    if val is None:
        val = _env_int("PROBE_LEASE_SECONDS", 0)
    if val is None:
        val = worker_heartbeat_seconds() * WORKER_LEASE_HEARTBEAT_MULTIPLIER
    return max(CLAIM_LEASE_MIN_SEC, min(CLAIM_LEASE_MAX_SEC, int(val)))


def claim_limit(value=None) -> int:
    """单次 claim 数量：默认 1，clamp 1..claim_limit_max()（上限即契约，不可绕过）。"""
    val = None
    if value is not None:
        try:
            val = int(value)
        except (TypeError, ValueError):
            val = None
    if val is None:
        return CLAIM_LIMIT_DEFAULT
    return max(1, min(claim_limit_max(), int(val)))


def retry_backoff_seconds(attempt) -> int:
    """第 attempt 次失败后的退避秒数：序列见 retry_backoff_schedule()，封顶见 cap。"""
    try:
        n = max(1, int(attempt or 1))
    except (TypeError, ValueError):
        n = 1
    schedule = retry_backoff_schedule()
    if n <= len(schedule):
        return schedule[n - 1]
    return retry_backoff_cap_seconds()


def max_attempts_value(value=None) -> int:
    """单 job 最大尝试次数（行覆盖优先，默认 max_attempts_default()，上限 max_attempts_max()）。"""
    if value is not None:
        try:
            return max(1, min(max_attempts_max(), int(value)))
        except (TypeError, ValueError):
            return max_attempts_default()
    return max_attempts_default()


def normalize_capabilities(raw) -> dict:
    """把 claim 请求里的 capabilities 归一成 {"job_types": [...], "engine_types": [...]}。

    接受 list（视作 job_types）或 dict；非法项丢弃，结果去重保序。
    """
    out = {"job_types": [], "engine_types": []}
    if isinstance(raw, dict):
        jt, et = raw.get("job_types"), raw.get("engine_types")
    elif isinstance(raw, (list, tuple, set)):
        jt, et = raw, None
    else:
        return out
    for key, val in (("job_types", jt), ("engine_types", et)):
        if not isinstance(val, (list, tuple, set)):
            continue
        for item in val:
            name = str(item or "").strip().lower()
            if name and name not in out[key]:
                out[key].append(name)
    return out


def declared_job_types(capabilities, worker_version: str = ""):
    """(allowed_job_types, reason) —— 服务端 claim 过滤的唯一判据。

    - 未声明 capabilities / 未列 job_types → 仅历史类型（老包兼容）；
    - 声明了新类型但 worker_version 为空 → 过滤掉新类型，reason 说明原因；
    - 未知 job_type 忽略（白名单外不投递）。
    """
    caps = normalize_capabilities(capabilities)
    declared = caps["job_types"]
    if not declared:
        return list(LEGACY_JOB_TYPES), ""
    allowed = [t for t in declared if t in ALL_JOB_TYPES]
    if not allowed:
        return [], _REASON_NO_CAPABLE_JOB
    dropped_new = [t for t in allowed if t in CAPABILITY_JOB_TYPES
                   and not str(worker_version or "").strip()]
    if dropped_new:
        allowed = [t for t in allowed if t not in dropped_new]
        return allowed, _REASON_REQUIRES_VERSION
    return allowed, ""


def retry_decision(attempt, max_attempts=None, retryable: bool = True):
    """(next_status, delay_seconds)。未超限 → ("queued", backoff)；超限 → ("dead_letter", 0)。

    重复回报不重复计数：调用方必须先确认 job 仍为 running（状态机幂等），
    才允许在这里推进 attempt 对应的退避。
    """
    try:
        n = max(0, int(attempt or 0))
    except (TypeError, ValueError):
        n = 0
    limit = max_attempts_value(max_attempts)
    if not retryable or n >= limit:
        return "dead_letter", 0
    return "queued", retry_backoff_seconds(n)


def _normalize_platforms(raw) -> list:
    """platforms 归一：列表照旧；标量字符串视为单个平台，不能逐字符拆分。"""
    if isinstance(raw, str):
        vals = [raw]
    elif isinstance(raw, (list, tuple, set)):
        vals = list(raw)
    else:
        vals = []
    out, seen = [], set()
    for x in vals:
        s = str(x or "").strip()[:64]
        if s and s not in seen:
            seen.add(s)
            out.append(s)
        if len(out) >= 16:
            break
    return out


def claim_request_options(body) -> dict:
    """claim HTTP body → 归一后的选项（唯一解析口径，route 不自己算）。

    返回 {limit, lease_seconds, capabilities, platforms, worker_version,
          worker_name, allowed_job_types, capability_reason}
    """
    b = body if isinstance(body, dict) else {}
    caps = normalize_capabilities(b.get("capabilities") if "capabilities" in b
                                  else b.get("job_types"))
    version = str(b.get("worker_version") or "")[:64]
    allowed, reason = declared_job_types(caps, version)
    return {
        "limit": claim_limit(b.get("limit")),
        "lease_seconds": (worker_claim_lease_seconds(b.get("timeout_s"))
                          if b.get("timeout_s") not in (None, "") else
                          worker_claim_lease_seconds()),
        "capabilities": caps,
        "platforms": _normalize_platforms(b.get("platforms")),
        "worker_version": version,
        "worker_name": str(b.get("worker_name") or "").strip()[:191],
        "allowed_job_types": allowed,
        "capability_reason": reason,
    }


def claim_reason(queued_types, allowed_types, reason: str = "") -> str:
    """claim 为空时给出明确 reason（不投递 ≠ 没有 job）。"""
    if reason:
        return reason
    queued = [str(t or "").strip().lower() for t in (queued_types or []) if str(t or "").strip()]
    if not queued:
        return ""
    allowed = {str(t or "").strip().lower() for t in (allowed_types or [])}
    if all(t not in allowed for t in queued):
        return _REASON_NO_CAPABLE_JOB
    return ""