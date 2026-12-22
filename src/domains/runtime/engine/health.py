import os
import re
from datetime import datetime, timedelta, timezone

_STALE_SECONDS = int(os.environ.get("RUNTIME_STALE_SECONDS", "100"))

# probe_status 判定为「探活硬失败」的唯一口径（Issue #5126）。
# 与认领侧 service._has_verified_executor / _claim_reject_reason 对齐：
# worker 实际上报 ``fail``（不是 ``failed``）；``spawn_failed``/``model_unreachable``
# 同为探活硬失败。``degraded`` 是「可认领但降权」的软失败，不在此列。
PROBE_FAILURE_STATUSES = frozenset(
    {"fail", "failed", "spawn_failed", "model_unreachable"})

# Issue #7470：启动期并发占用（引擎正被其它会话/流水线占用）不是不可用。
# 该状态的消费面（健康分级 / 心跳落库 / 后端能力闸 / 认领闸）必须同读一个判据，
# 否则写侧计连败、读侧判降级会互相矛盾。状态值与文本标记在此单一登记。
PROBE_CONCURRENT_STATUS = "concurrent_occupied"
PROBE_CONCURRENT_MARKERS = (
    "concurrent_occupied", "concurrent", "occupied", "busy",
    "at capacity", "in use", "already running",
)
# 端口/地址冲突虽含 "in use"，但属结构性故障，不可归为并发占用放行。
_PROBE_STRUCTURAL_MARKERS = (
    "address already in use", "eaddrinuse",
    "port is in use", "port already in use",
)
# 端口号会插在 "port" 与 "in use" 之间（"port 8081 is in use"、"listen :8081 ... in use"），
# 裸子串只命中不带号码的写法，带号码的端口冲突会被裸 "in use" 误放为并发占用，
# 使实际绑不上端口的引擎产出可用事实。用正则覆盖中间穿插的号码与绑定地址。
_PROBE_STRUCTURAL_IN_USE_RE = re.compile(
    r"\b(?:port|address|addr)\b[^\n]{0,40}\bin use\b"
    r"|:\d{1,5}\b[^\n]{0,40}\bin use\b"
)


def _is_structural_probe_failure(text: str) -> bool:
    return (any(m in text for m in _PROBE_STRUCTURAL_MARKERS)
            or bool(_PROBE_STRUCTURAL_IN_USE_RE.search(text)))
# probe_status 允许认领的非失败态（并发占用是软占用，不是跑不了活）。
PROBE_CLAIMABLE_STATUSES = frozenset({"ok", "pending", ""})


def is_concurrent_occupied(probe_status: str = "", probe_reason: str = "",
                           error: str = "") -> bool:
    """探活结果是否只是启动期并发占用（Issue #7470 单一判据）。

    结构化状态 ``concurrent_occupied`` 直接命中；否则仅按 reason/error 文本判定，
    端口/地址冲突等结构性故障排除在外（``address already in use`` 不得被放行）。
    """
    ps = (probe_status or "").strip().lower()
    if ps == PROBE_CONCURRENT_STATUS:
        return True
    text = f"{probe_reason or ''} {error or ''}".lower()
    if _is_structural_probe_failure(text):
        return False
    return any(m in text for m in PROBE_CONCURRENT_MARKERS)


def probe_status_allows_claim(probe_status: str = "", probe_reason: str = "") -> bool:
    """该 probe_status 是否不阻断认领（Issue #7470）。

    ``ok``/``pending``/空与并发占用放行；``degraded`` 等其他态交由各自闸门判定。
    """
    ps = (probe_status or "").strip().lower()
    if ps in PROBE_CLAIMABLE_STATUSES:
        return True
    return is_concurrent_occupied(ps, probe_reason)


def apply_runtime_state(c, runtime_id: int, status: str, last_seen_at: str) -> None:
    _now = datetime.now(timezone.utc).timestamp()
    # Issue #1496 返工（2026-11-08）：本机直连（credential_id=0）的派生 health 必须走
    # Issue #592 口径 derive_local_runtime_health(installed, healthy)，不能用远端心跳
    # 口径 derive_runtime_health(status, last_seen)——本机引擎只由 10min 探活刷新
    # last_seen_at，套远端 100s 新鲜度会把健康的本机引擎刷成 recently_lost。
    _derived = None
    try:
        c.execute("SELECT credential_id, installed, healthy FROM agent_runtimes WHERE id=?",
                  (runtime_id,))
        _row = c.fetchone()
    except Exception:
        _row = None
    if _row and not (_row[0] or 0):
        _derived = derive_local_runtime_health(
            bool(_row[1] if _row[1] is not None else 1), bool(_row[2]))
    else:
        _derived = derive_runtime_health(status, last_seen_at, _now)
    try:
        c.execute(
            "UPDATE agent_runtimes SET status=?, last_seen_at=?, health=? WHERE id=?",
            (status, last_seen_at, _derived, runtime_id))
    except Exception:
        # 库无遗留 health 列（当前 DDL 口径）→ 只写 status+last_seen_at 主语义。
        # 注意：异常可能发生在列缺失之外的场景（表锁等），此时第二条 UPDATE 同样
        # 会失败并由调用方的事务回滚兜底，不会出现半写状态。
        c.execute(
            "UPDATE agent_runtimes SET status=?, last_seen_at=? WHERE id=?",
            (status, last_seen_at, runtime_id))


def parse_dt(s: str) -> float | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            # 无时区值语义与存储层归一口径一致（Issue #512）：
            # mysql=naive 视为 CST(+08:00) 本地墙钟 → 转 UTC（防 MySQL 直连链路历史
            # CST 值按 UTC 解析被误判为"未来时间"）；sqlite=naive 视为 UTC（行为不变）
            from src.api.time_utils import _db_backend
            if _db_backend() == "mysql":
                dt = dt.replace(tzinfo=timezone(timedelta(hours=8), "CST"))
            else:
                dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def derive_runtime_health(status: str, last_seen_at: str | None, now: float | None = None) -> str:
    _now = now if now is not None else datetime.now(timezone.utc).timestamp()
    ts = parse_dt(last_seen_at)
    if status in ("online", "active"):
        if ts is None:
            return "recently_lost"
        if _now - ts < _STALE_SECONDS:
            return "online"
        return "recently_lost"
    if ts is None:
        return "offline"
    offline_for = _now - ts
    if offline_for < _STALE_SECONDS:
        return "recently_lost"
    if offline_for > 6 * 24 * 3600:
        return "about_to_gc"
    return "offline"


def derive_local_runtime_health(installed: bool, healthy: bool) -> str:
    return "online" if (installed and healthy) else "offline"


# Issue #7586 shadow 指标：远端分支新增 installed 拒绝的观测计数。命中正常引擎
# （误伤）时以此观测一个发布周期再定去留（Spec Risks 表 mitigations）；出口是
# insight 域的 /metrics Counter，指标不可用不影响认领判定。
def _record_install_denied() -> None:
    try:
        from src.domains.insight.observability import record_engine_install_denied
        record_engine_install_denied()
    except Exception:  # noqa: BLE001 - 指标出口降级不阻断认领判定
        pass


def engine_health_ok(credential_id, status, healthy, installed, last_seen_at,
                     stale_seconds: int | None = None) -> bool:
    _stale = stale_seconds if stale_seconds is not None else _STALE_SECONDS
    if not (credential_id or 0):
        _installed = installed if installed is not None else 1
        return derive_local_runtime_health(bool(_installed), bool(healthy)) == "online"
    # Issue #7586：远端分支与本地分支同尺——installed=0（CLI 缺失/未安装）即不可达。
    # None 视同已安装（旧库/缺列 fail-open，不因列缺失判死）。
    if installed is not None and not int(installed or 0):
        _record_install_denied()
        return False
    if (status or "") not in ("online", "active"):
        return False
    if (healthy if healthy is not None else 0) != 1:
        return False
    _now = datetime.now(timezone.utc).timestamp()
    _ts = parse_dt(last_seen_at or "")
    if _ts is None:
        return False
    return _now - _ts <= _stale


def is_engine_reachable(credential_id, status, healthy, installed, last_seen_at,
                        probe_status: str | None = None,
                        stale_seconds: int | None = None) -> bool:
    if not engine_health_ok(credential_id, status, healthy, installed,
                            last_seen_at, stale_seconds=stale_seconds):
        return False
    if (credential_id or 0) and probe_status is not None:
        if (probe_status or "").strip().lower() in PROBE_FAILURE_STATUSES:
            return False
    return True


def check_skill_consistency(bound_skill: str, actual_skill: str,
                            declared: bool = False) -> dict:
    bound = (bound_skill or "").strip()
    actual = (actual_skill or "").strip()
    if not bound:
        return {"name": "skill_consistency", "ok": True, "mismatch": False,
                "bound": "", "actual": actual,
                "detail": "no bound skill; engine local cache may apply as fallback only"}
    if actual == bound:
        return {"name": "skill_consistency", "ok": True, "mismatch": False,
                "bound": bound, "actual": actual,
                "detail": "actual skill matches agent binding"}
    if declared:
        return {"name": "skill_consistency", "ok": True, "mismatch": True,
                "bound": bound, "actual": actual,
                "detail": (f"declared fallback: bound '{bound}' resolved to declared "
                           f"skill '{actual}' (server-sanctioned, Issue #617)")}
    return {"name": "skill_consistency", "ok": False, "mismatch": True,
            "bound": bound, "actual": actual,
            "detail": (f"skill mismatch: bound '{bound}' but about to execute "
                       f"'{actual}'; refusing execution (Issue #887)")}


def aggregate_skill_consistency(days: int = 7) -> dict:
    out = {"name": "skill_consistency", "status": "unknown", "refused_recent": 0,
           "window_days": int(days), "detail": ""}
    try:
        from datetime import timedelta
        from src.kernel.domain_db import cursor as _domain_cursor
        _since = (datetime.now(timezone.utc) - timedelta(days=int(days))).isoformat()
        with _domain_cursor("runtime") as c:
            c.execute(
                "SELECT COUNT(*) FROM agent_tasks "
                "WHERE status='failed' AND result_text LIKE '[skill_mismatch]%' "
                "AND completed_at >= ?", (_since,))
            n = int(c.fetchone()[0] or 0)
        out["refused_recent"] = n
        if n:
            out["status"] = "warn"
            out["detail"] = (f"{n} task(s) refused by skill consistency gate in last "
                             f"{int(days)}d (bound-skill drift intercepted; check "
                             f"workspace/engine skill cache residue)")
        else:
            out["status"] = "ok"
            out["detail"] = (f"no skill-mismatch refusals in last {int(days)}d "
                             f"(Issue #887 gate active)")
        return out
    except Exception as e:
        out["detail"] = f"skill consistency aggregate failed: {e}"
        return out
