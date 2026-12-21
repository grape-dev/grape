from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import threading
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.log_dedupe import WindowDeduper
from src.kernel.owner_db import owner_db
from src.domains.runtime.engine.backend_capability import (
    BLOCKING_STATUSES,
    STATUS_AVAILABLE,
    STATUS_DEGRADED,
    STATUS_UNKNOWN,
    STATUS_UNAVAILABLE,
    canonical_engine_type,
    is_cli_missing_reason,
)

CIRCUIT_COOLDOWN_SECONDS = max(1, int(os.environ.get("RUNTIME_BACKEND_CIRCUIT_SECONDS", "300")))
CIRCUIT_COOLDOWN_MAX_SECONDS = max(
    CIRCUIT_COOLDOWN_SECONDS, int(os.environ.get("RUNTIME_BACKEND_CIRCUIT_MAX_SECONDS", "3600")))
# QA 复审 R1（Issue #3928）：degraded（命令在但探活/spawn 失败）同样必须开一次短冷却，
# 冷却结束走半开试探——否则单次瞬时探活失败就会让引擎拒领到下一次 ok 探活（600s），
# 相对 #1982「连续 2 次 fail 才 healthy=0」是可用性回归。
DEGRADED_COOLDOWN_SECONDS = max(
    1, int(os.environ.get("RUNTIME_BACKEND_DEGRADED_SECONDS", "120")))
DEGRADED_COOLDOWN_MAX_SECONDS = max(
    DEGRADED_COOLDOWN_SECONDS,
    int(os.environ.get("RUNTIME_BACKEND_DEGRADED_MAX_SECONDS", "600")))
# Issue #6132：磁盘/容量类失败（ENOSPC/EDQUOT/EIO）的独立冷却时长。一次容量失败
# 即熔断失败 runtime（认领排除），避免同机继续吞任务；容量恢复通常靠运维清理，
# 因此默认窗口比普通后端熔断（300s）略长，仍可被后续探活/成功上报提前恢复。
CAPACITY_COOLDOWN_SECONDS = max(
    1, int(os.environ.get("RUNTIME_BACKEND_CAPACITY_SECONDS", "600")))
CAPACITY_COOLDOWN_MAX_SECONDS = max(
    CAPACITY_COOLDOWN_SECONDS,
    int(os.environ.get("RUNTIME_BACKEND_CAPACITY_MAX_SECONDS", "3600")))
#: 容量类失败原因前缀：调用方（service.fail_task）经既有 note_backend_failure 入口
#: 打标记，不改签名；此处据此选独立冷却时长。
CAPACITY_REASON_PREFIX = "capacity:"
# Issue #7586：CLI 永久缺失是终态而非瞬时故障——终态窗口独立于瞬时熔断常量
# （RUNTIME_BACKEND_CIRCUIT_SECONDS 300s 指数退避），need_open 只在首次进入
# 终态或本窗口到期时重开，终态存续期内心跳只刷新原因，不再按 300s 续期熔断。
TERMINAL_UNAVAILABLE_REOPEN_SECONDS = max(
    1, int(os.environ.get("RUNTIME_BACKEND_TERMINAL_SECONDS", "3600")))
#: 终态归因 reason_class：与 enospc/disk_io_error 等瞬时/环境类互斥，
#: 指标 grape_engine_probe_failure_total{reason="cli_missing"} 据此与瞬时分列。
TERMINAL_REASON_CLASS = "cli_missing"
#: 认领后未建立会话的引擎短期黑名单前缀。与后端不可用区分只用于审计/冷却口径：
#: 两者都经同一熔断字段（circuit_open_until）排除认领，跨主控共享且到期自动恢复。
NO_SESSION_REASON_PREFIX = "no_session:"
#: no-session 黑名单默认时长：引擎未起会话多为进程/拉起瞬态，短于后端熔断，
#: 让它在窗口后重新参与调度，而不是长期被判不可用。
NO_SESSION_COOLDOWN_SECONDS = max(
    1, int(os.environ.get("RUNTIME_NO_SESSION_COOLDOWN_SECONDS", "120")))
NO_SESSION_COOLDOWN_MAX_SECONDS = max(
    NO_SESSION_COOLDOWN_SECONDS,
    int(os.environ.get("RUNTIME_NO_SESSION_COOLDOWN_MAX_SECONDS", "600")))

# Issue #6708：探活失败按 host+engine+reason 归因限流。冷却到期不等于需要再喊一次
# ——同一原因在一个更宽的观察窗口内只完整告警一次，其余只累计计数；窗口内仍照常
# 刷新状态/递增 strikes，摘流行为不变。
PROBE_WARN_DEDUPE_SECONDS = max(
    1.0, float(os.environ.get("PROBE_WARN_DEDUPE_SECONDS", "1800")))
_PROBE_WARN_DEDUPER = WindowDeduper(PROBE_WARN_DEDUPE_SECONDS)
_PROBE_REASON_LOCK = threading.Lock()
_PROBE_REASON_COUNTS: dict[str, int] = {}
_PROBE_REASON_SUPPRESSED = 0

# ``eio`` 只按独立 token 匹配：裸子串会命中文案里恰好含 e/i/o 连写的无关片段
# （引擎名、路径段等），误归 disk_io_error。
_EIO_TOKEN_RE = re.compile(r"(^|[^a-z0-9])eio([^a-z0-9]|$)")


def _host_id() -> str:
    try:
        return (socket.gethostname() or "").strip() or "unknown"
    except Exception:
        return "unknown"


def _mask_credential(credential_uid: str) -> str:
    """凭据脱敏单点（Issue #7586）：cred_uid 前 8 位 + sha256 前 8 位。

    任何告警/审计分支都经此输出凭据指纹，禁止输出令牌/uid 明文。
    """
    uid = str(credential_uid or "").strip()
    if not uid:
        return ""
    digest = hashlib.sha256(uid.encode("utf-8")).hexdigest()[:8]
    return f"{uid[:8]}:{digest}"


def _runtime_locator(c, runtime_id: int) -> dict:
    """告警/审计定位字段单点：host_name / instance_name / 脱敏 credential。

    任一来源读不到时降级（host 回退本机 hostname、实例/凭据留空），不阻断主链路。
    """
    out = {"host_name": "", "instance_name": "", "credential": ""}
    host = ""
    cid = 0
    try:
        row = c.execute(
            "SELECT host_name, credential_id FROM agent_runtimes WHERE id=?",
            (runtime_id,)).fetchone()
        if row:
            host = row[0] or ""
            cid = row[1] or 0
    except Exception:
        pass
    out["host_name"] = host or _host_id()
    cred_uid = ""
    try:
        row = c.execute(
            "SELECT credential_uid FROM runtime_credentials WHERE id=?", (cid,)).fetchone()
        cred_uid = (row[0] if row else "") or ""
    except Exception:
        pass
    out["credential"] = _mask_credential(cred_uid)
    # 实例名取 worker 上报的可读 device_name；instance_key 是宿主机+工作目录哈希，
    # 只在老 worker 未报 device_name 时兜底（否则告警里只有一串不可读哈希）。
    try:
        row = c.execute(
            "SELECT device_name, instance_key FROM grape_t_worker_instances "
            "WHERE credential_uid=? "
            "ORDER BY last_seen_at DESC LIMIT 1", (cred_uid,)).fetchone()
        if row:
            out["instance_name"] = (row[0] or "").strip() or (row[1] or "")
    except Exception:
        pass
    return out


def audit_lifecycle(c, runtime_id: int, runtime_name: str, kind: str, detail: dict) -> None:
    """生命周期审计公开入口（Issue #7586 软归档等跨模块复用，不复制 SQL）。"""
    _audit(c, runtime_id, runtime_name, kind, detail)


def classify_probe_failure_reason(reason: str) -> str:
    """把探活/执行失败文案归一为可归因 reason（终态 CLI 缺失优先于容量类）。"""
    text = str(reason or "").strip().lower()
    if not text:
        return "other"
    # Issue #7586：CLI 自身缺失是终态（补装前不会自愈），必须先于容量类判定，
    # 否则文案里夹带的路径/IO 词会被误归瞬时桶、终态窗口与告警分列失效。
    if is_cli_missing_reason(text):
        return TERMINAL_REASON_CLASS
    if ("no space left" in text or "enospc" in text
            or "errno 28" in text or "没有空间" in text):
        return "enospc"
    if ("disk quota" in text or "edquot" in text or "errno 122" in text):
        return "edquot"
    if ("disk i/o error" in text or "input/output error" in text
            or "errno 5 " in text or "errno 5:" in text
            or _EIO_TOKEN_RE.search(text)):
        return "disk_io_error"
    return "other"


def probe_failure_metrics_snapshot() -> dict:
    """按 reason 的探活失败计数（随心跳上报；结构化 metric 归因用）。"""
    with _PROBE_REASON_LOCK:
        counts = dict(_PROBE_REASON_COUNTS)
        suppressed = int(_PROBE_REASON_SUPPRESSED)
    counts["suppressed"] = suppressed
    return {"probe_failure_reason_counts": json.dumps(counts, ensure_ascii=False, sort_keys=True)}


def _record_probe_observation(reason_class: str, host: str = "") -> None:
    """把一次探活失败观测计入指标与快照（含被折叠样本，速率真实）。"""
    try:
        from src.domains.insight.observability import record_engine_probe_failure
        record_engine_probe_failure(reason=reason_class, host=host)
    except Exception:  # noqa: BLE001 - 指标出口不可用不影响主链路
        pass
    with _PROBE_REASON_LOCK:
        _PROBE_REASON_COUNTS[reason_class] = _PROBE_REASON_COUNTS.get(reason_class, 0) + 1


def _emit_probe_warning(level: str, event: str, runtime_id: int, engine: str,
                        reason: str, tail: str, locator: dict | None = None,
                        counted: bool = False, host: str = "") -> bool:
    """按 host+engine+reason 去重输出探活 WARNING；被折叠时只累计折叠计数并返回 False。

    观测计数归 ``observe_capability`` 每次失败观测（``counted=True`` 时本函数不再重复记）；
    无观测上下文的直接调用仍在此补记一次，避免漏数。

    locator（Issue #7586）：host_name/instance_name/credential（脱敏）定位字段，
    只进完整告警行；被折叠样本不重复带，计数侧已含全部观测。
    """
    global _PROBE_REASON_SUPPRESSED
    reason_class = classify_probe_failure_reason(reason)
    _loc = locator or {}
    _host = (str(host or "").strip() or str(_loc.get("host_name", "") or "").strip()
             or _host_id())
    key = f"{_host}|{engine or '-'}|{reason_class}"
    if not counted:
        _record_probe_observation(reason_class, _host)
    decision = _PROBE_WARN_DEDUPER.note(key)
    if not decision.emit_full:
        with _PROBE_REASON_LOCK:
            _PROBE_REASON_SUPPRESSED += 1
        log.info(
            f"{event}_SUPPRESSED: runtime_id={runtime_id} engine={engine} "
            f"reason_class={reason_class} folded={decision.folded} "
            f"metric=grape_engine_probe_failure_total{{reason={reason_class}}}")
        return False
    if decision.folded:
        log.warning(
            f"{event}_FOLDED: {decision.folded} duplicate probe failure(s) suppressed "
            f"in prior window (engine={engine} reason_class={reason_class})")
    getattr(log, level)(
        f"{event}: runtime_id={runtime_id} engine={engine} {tail} "
        f"host_name={_loc.get('host_name', '') or _host} "
        f"instance_name={_loc.get('instance_name', '')} "
        f"credential={_loc.get('credential', '')} "
        f"reason_class={reason_class} "
        f"metric=grape_engine_probe_failure_total{{reason={reason_class}}}")
    return True


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ts(value: str) -> float | None:
    from src.domains.runtime.engine.health import parse_dt
    return parse_dt(value)


def _audit(c, runtime_id: int, runtime_name: str, kind: str, detail: dict) -> None:
    try:
        c.execute(
            "INSERT INTO grape_t_engine_lifecycle_audit "
            "(runtime_id, runtime_name, kind, scene_row_id, node_tag, detail, created_at) "
            "VALUES (?,?,?,0,'',?,?)",
            (runtime_id, runtime_name or "", kind,
             json.dumps(detail, ensure_ascii=False), _now_iso()))
    except Exception as e:
        log.debug(f"backend lifecycle audit insert failed (runtime={runtime_id}, kind={kind}): {e}")


def _runtime_row(c, runtime_id: int):
    try:
        return c.execute(
            "SELECT name, backend_status, backend_reason, backend_checked_at, "
            "circuit_open_until, circuit_fail_count, circuit_half_open, healthy, host_name "
            "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
    except Exception:
        # 存量库尚未迁移（缺列）→ 不阻断主链路（fail-open，旧行为）；缺 host_name
        # 时退化为空 host，由调用方回退本机 hostname。
        try:
            row = c.execute(
                "SELECT name, backend_status, backend_reason, backend_checked_at, "
                "circuit_open_until, circuit_fail_count, circuit_half_open, healthy "
                "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
            return tuple(row) + ("",) if row else None
        except Exception:
            return None


def _cooldown_seconds(fail_count: int) -> int:
    n = max(1, int(fail_count or 1))
    return min(CIRCUIT_COOLDOWN_SECONDS * (2 ** (n - 1)), CIRCUIT_COOLDOWN_MAX_SECONDS)


def _degraded_cooldown_seconds(strikes: int) -> int:
    n = max(1, int(strikes or 1))
    return min(DEGRADED_COOLDOWN_SECONDS * (2 ** (n - 1)), DEGRADED_COOLDOWN_MAX_SECONDS)


def is_capacity_reason(reason: str) -> bool:
    return str(reason or "").strip().lower().startswith(CAPACITY_REASON_PREFIX)


def is_no_session_reason(reason: str) -> bool:
    return str(reason or "").strip().lower().startswith(NO_SESSION_REASON_PREFIX)


def _no_session_cooldown_seconds(fail_count: int) -> int:
    n = max(1, int(fail_count or 1))
    return min(NO_SESSION_COOLDOWN_SECONDS * (2 ** (n - 1)), NO_SESSION_COOLDOWN_MAX_SECONDS)


def _capacity_cooldown_seconds(fail_count: int) -> int:
    n = max(1, int(fail_count or 1))
    return min(CAPACITY_COOLDOWN_SECONDS * (2 ** (n - 1)), CAPACITY_COOLDOWN_MAX_SECONDS)


def observe_capability(c, runtime_id: int, status: str, reason: str = "",
                       checked_at: str = "") -> dict:
    status = (status or "").strip().lower()
    if status not in (STATUS_AVAILABLE, STATUS_DEGRADED, STATUS_UNAVAILABLE, STATUS_UNKNOWN):
        return {}
    row = _runtime_row(c, runtime_id)
    if not row:
        return {}
    name, prev_status, prev_reason, _prev_checked, until, fail_count, half, healthy, host_name = row
    checked_at = checked_at or _now_iso()
    prev_status = (prev_status or "").strip().lower()
    try:
        if status == STATUS_AVAILABLE:
            c.execute(
                "UPDATE agent_runtimes SET backend_status=?, backend_reason='', "
                "backend_checked_at=?, circuit_open_until='', circuit_fail_count=0, "
                "circuit_half_open=0 WHERE id=?",
                (STATUS_AVAILABLE, checked_at, runtime_id))
            if prev_status in BLOCKING_STATUSES:
                log.info(f"ENGINE_BACKEND_RECOVERED: runtime_id={runtime_id} engine={name} "
                         f"prev_status={prev_status} (probe ok, circuit cleared)")
                _audit(c, runtime_id, name, "backend_recovered",
                       {"prev_status": prev_status})
        elif status == STATUS_UNAVAILABLE:
            # 不可用：立即摘除认领资格并熔断。首次进入或窗口已过期才开新窗口，
            # 后续同状态心跳只刷新原因。
            # Issue #7586：终态（cli_missing）与瞬时失败分流——终态用独立窗口
            # （默认 3600s），存续期内不按 300s 续期；告警统一走 _emit_probe_warning
            # 限频通路（#6708 WindowDeduper）。
            # 计数器按每次失败观测累加（含窗口内被折叠样本），速率与告警才真实。
            _reason_class = classify_probe_failure_reason(reason)
            _terminal = _reason_class == TERMINAL_REASON_CLASS
            _obs_host = str(host_name or "").strip() or _host_id()
            _record_probe_observation(_reason_class, _obs_host)
            # 终态的审计/完整告警只在「首次进入终态」写一次；窗口到期只刷新熔断，
            # 不因每 3600s 重开一次就重复落审计/告警（终态是补装前不自愈的一次性事件）。
            _prev_reason_class = classify_probe_failure_reason(prev_reason)
            _entering_terminal = _terminal and (
                prev_status not in BLOCKING_STATUSES
                or _prev_reason_class != TERMINAL_REASON_CLASS)
            _now = datetime.now(timezone.utc)
            _until_ts = _ts(until) if until else None
            need_open = ((prev_status not in BLOCKING_STATUSES) or (not until)
                         or (_until_ts is not None and _until_ts <= _now.timestamp())
                         or _entering_terminal)
            if need_open:
                _window = (TERMINAL_UNAVAILABLE_REOPEN_SECONDS if _terminal
                           else CIRCUIT_COOLDOWN_SECONDS)
                _until = (_now + timedelta(seconds=_window)).isoformat()
                c.execute(
                    "UPDATE agent_runtimes SET backend_status=?, backend_reason=?, "
                    "backend_checked_at=?, healthy=0, circuit_open_until=?, "
                    "circuit_half_open=0 WHERE id=?",
                    (status, reason, checked_at, _until, runtime_id))
                if (not _terminal) or _entering_terminal:
                    _locator = _runtime_locator(c, runtime_id)
                    _emit_probe_warning(
                        "warning", "ENGINE_BACKEND_UNAVAILABLE", runtime_id, name, reason,
                        f"status={status} reason={str(reason)[:240]} terminal={_terminal} "
                        f"window={_window}s "
                        f"circuit_open_until={_until} (excluded from claiming)",
                        locator=_locator, counted=True, host=host_name)
                    _audit(c, runtime_id, name,
                           "backend_unavailable_terminal" if _terminal else "backend_unavailable",
                           {"status": status, "reason": str(reason)[:500],
                            "terminal": _terminal, "window_seconds": _window,
                            "circuit_open_until": _until, **_locator})
            else:
                c.execute(
                    "UPDATE agent_runtimes SET backend_status=?, backend_reason=?, "
                    "backend_checked_at=?, healthy=0 WHERE id=?",
                    (status, reason, checked_at, runtime_id))
        elif status == STATUS_DEGRADED:
            # 命令在但探活/spawn 失败：摘除认领资格（backend_status 闸门），但**不改写
            # healthy** —— 保留 #1982 的 spawn_failed 独立计数/阈值语义（偶发资源紧张
            # 不立即摘除，持续失败由既有阈值降级）。
            # QA 复审 R1：同时开一次短冷却（120s 起、封顶 600s），冷却结束放行一次半开
            # 试探；探活 ok / 任务真实执行成功即恢复。这样偶发失败最多让引擎停领一个
            # 短窗口，不会一直等到 600s 后的下一次 ok 探活（可用性回归）。
            _reason_class = classify_probe_failure_reason(reason)
            _obs_host = str(host_name or "").strip() or _host_id()
            _record_probe_observation(_reason_class, _obs_host)
            _now = datetime.now(timezone.utc)
            _until_ts = _ts(until) if until else None
            _active = _until_ts is not None and _until_ts > _now.timestamp()
            if not _active:
                _strikes = int(fail_count or 0) + 1
                _cooldown = _degraded_cooldown_seconds(_strikes)
                _until = (_now + timedelta(seconds=_cooldown)).isoformat()
                c.execute(
                    "UPDATE agent_runtimes SET backend_status=?, backend_reason=?, "
                    "backend_checked_at=?, circuit_open_until=?, circuit_fail_count=?, "
                    "circuit_half_open=0 WHERE id=?",
                    (status, reason, checked_at, _until, _strikes, runtime_id))
                _locator = _runtime_locator(c, runtime_id)
                _emit_probe_warning(
                    "warning", "ENGINE_BACKEND_DEGRADED", runtime_id, name, reason,
                    f"reason={str(reason)[:240]} strikes={_strikes} cooldown={_cooldown}s "
                    f"circuit_open_until={_until} (excluded from claiming until cooldown ends)",
                    locator=_locator, counted=True, host=host_name)
                _audit(c, runtime_id, name, "backend_degraded",
                       {"reason": str(reason)[:500], "strikes": _strikes,
                        "reason_class": _reason_class,
                        "cooldown_seconds": _cooldown, "circuit_open_until": _until,
                        **_locator})
            else:
                # 已有冷却窗口在飞：只刷新原因，不重复计数/告警，也不缩短窗口
                #（spawn 失败开的 unavailable 熔断不得被一次 degraded 观测降级为更短窗口）
                _write_status = prev_status if prev_status in BLOCKING_STATUSES else status
                c.execute(
                    "UPDATE agent_runtimes SET backend_status=?, backend_reason=?, "
                    "backend_checked_at=? WHERE id=?",
                    (_write_status, reason, checked_at, runtime_id))
        else:
            c.execute(
                "UPDATE agent_runtimes SET backend_status=?, backend_reason=?, "
                "backend_checked_at=? WHERE id=?",
                (STATUS_UNKNOWN, reason, checked_at, runtime_id))
    except Exception as e:
        log.warning(f"observe_capability failed (runtime={runtime_id}, status={status}): {e}")
        return {}
    return {"runtime_id": runtime_id, "status": status, "prev_status": prev_status,
            "healthy": healthy, "circuit_open_until": until}


def _open_circuit_in_tx(c, runtime_id: int, reason: str = "") -> dict:
    row = _runtime_row(c, runtime_id)
    if not row:
        return {}
    name, _prev_status, _prev_reason, _prev_checked, _until, fail_count, _half, _healthy, _host_name = row
    fail_count = int(fail_count or 0) + 1
    # Issue #6132：容量类失败用独立冷却时长（仍是同一熔断/认领排除入口）。
    # Issue #6670：no-session 用更短的黑名单窗口；到期即重新参与认领。
    if is_capacity_reason(reason):
        cooldown = _capacity_cooldown_seconds(fail_count)
    elif is_no_session_reason(reason):
        cooldown = _no_session_cooldown_seconds(fail_count)
    else:
        cooldown = _cooldown_seconds(fail_count)
    until = (datetime.now(timezone.utc) + timedelta(seconds=cooldown)).isoformat()
    checked_at = _now_iso()
    c.execute(
        "UPDATE agent_runtimes SET backend_status=?, backend_reason=?, backend_checked_at=?, "
        "healthy=0, circuit_open_until=?, circuit_fail_count=?, circuit_half_open=0 WHERE id=?",
        (STATUS_UNAVAILABLE, reason, checked_at, until, fail_count, runtime_id))
    _kind = "no_session_blacklist" if is_no_session_reason(reason) else "backend_circuit_open"
    log.warning(
        f"ENGINE_{_kind.upper()}: runtime_id={runtime_id} engine={name} "
        f"reason={str(reason)[:240]} fail_count={fail_count} cooldown={cooldown}s "
        f"circuit_open_until={until}")
    _audit(c, runtime_id, name, _kind,
           {"reason": str(reason)[:500], "fail_count": fail_count,
            "cooldown_seconds": cooldown, "circuit_open_until": until})
    return {"runtime_id": runtime_id, "fail_count": fail_count,
            "cooldown_seconds": cooldown, "circuit_open_until": until}


def note_no_session_blacklist(cursor, runtime_id: int, detail: str = "") -> dict:
    """在调用方事务内登记 no-session 短期黑名单（同事务提交，跨主控共享）。

    ``cursor`` 必须是调用方（sweeper）已在用的连接：回队与拉黑在同一事务落地，
    避免中间窗口被坏引擎再次认领。
    """
    if not runtime_id or int(runtime_id) <= 0:
        return {}
    return _open_circuit_in_tx(cursor, int(runtime_id),
                               f"{NO_SESSION_REASON_PREFIX}{str(detail or '')[:240]}")


def reap_expired_no_session_blacklist(cursor, now: float | None = None) -> int:
    """把 TTL 到期的 no-session 黑名单整行清回可认领态（含 healthy 复位）。

    ``_open_circuit_in_tx`` 拉黑时把 healthy 置 0。派发候选的 only_healthy 过滤器读
    的是 healthy 列，单靠 circuit_open_until 到期只放行 ``claim_eligible``，不恢复
    healthy 会让引擎永远进不了候选池（本机 credential_id=0 不上报心跳时尤甚）。到期
    即清空熔断字段并置 healthy=1，引擎重新入池。
    """
    _now = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    try:
        cursor.execute(
            "SELECT id, circuit_open_until FROM agent_runtimes "
            "WHERE backend_reason LIKE ? AND COALESCE(circuit_open_until,'')!=''",
            (NO_SESSION_REASON_PREFIX + "%",))
        rows = cursor.fetchall() or []
    except Exception as e:  # noqa: BLE001 - 扫描失败不影响本轮清扫
        log.debug(f"reap_expired_no_session_blacklist scan failed: {e}")
        return 0
    cleared = 0
    for rid, until in rows:
        until_ts = _ts(until)
        if until_ts is None or until_ts > _now:
            continue
        try:
            cursor.execute(
                "UPDATE agent_runtimes SET backend_status=?, backend_reason='', "
                "healthy=1, circuit_open_until='', circuit_fail_count=0, "
                "circuit_half_open=0 WHERE id=? AND backend_reason LIKE ?",
                (STATUS_AVAILABLE, rid, NO_SESSION_REASON_PREFIX + "%"))
            cleared += 1
            log.info(f"ENGINE_NO_SESSION_BLACKLIST_EXPIRED: runtime_id={rid} "
                     f"(blacklist window elapsed, healthy restored)")
        except Exception as e:  # noqa: BLE001 - 单行失败不阻断其余
            log.debug(f"reap_expired_no_session_blacklist update rid={rid} failed: {e}")
    return cleared


def _db():
    return owner_db("runtime")


def _lock():
    from src.kernel import db_registry
    if db_registry.uses_own_dsn("runtime"):
        return db_registry.domain_lock("runtime")
    from src.kernel.session_manager import db_lock
    return db_lock


def note_backend_failure(runtime_id: int, reason: str = "") -> dict:
    with _lock():
        d = _db()
        c = d.cursor()
        try:
            out = _open_circuit_in_tx(c, runtime_id, reason)
            d.commit()
            return out
        except Exception as e:
            log.warning(f"note_backend_failure failed (runtime={runtime_id}): {e}")
            try:
                d.rollback()
            except Exception:
                pass
            return {}


def claim_eligible(status: str, until: str, half, now: float | None = None) -> bool:
    _now = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    _status = (status or "").strip().lower()
    if _status not in BLOCKING_STATUSES:
        return True
    if not until:
        return False
    until_ts = _ts(until)
    if until_ts is not None and until_ts > _now:
        return False
    return int(half or 0) == 0


def claim_allowed(runtime_id: int, now: float | None = None, cursor=None) -> bool:
    _now = datetime.now(timezone.utc).timestamp() if now is None else now
    try:
        if cursor is not None:
            row = _runtime_row(cursor, runtime_id)
        else:
            with _lock():
                row = _runtime_row(_db().cursor(), runtime_id)
    except Exception:
        return True
    if not row:
        return True
    _name, status, _reason, _checked, until, _fail_count, half, _healthy, _host_name = row
    if not claim_eligible(status, until, half, _now):
        return False
    # Issue #4346：session 通道闸门（session/new 熔断 / provider 缺失）与 backend
    # 熔断同尺——派发选中与认领必须一致，否则会「选中即被拒」空转到 stale 判死。
    try:
        from src.domains.runtime.engine import session_guard as _sg
        return _sg.session_claim_allowed(runtime_id, now=_now, cursor=cursor)
    except Exception:  # noqa: BLE001 - session 闸门故障按放行（fail-open 旧行为）
        return True


def note_claim_started(c, runtime_id: int) -> None:
    row = _runtime_row(c, runtime_id)
    if not row:
        return
    name, status, reason, _checked, until, _fail_count, half, _healthy, _host_name = row
    status = (status or "").strip().lower()
    if status not in BLOCKING_STATUSES or not until:
        return
    until_ts = _ts(until)
    now_ts = datetime.now(timezone.utc).timestamp()
    if until_ts is not None and until_ts <= now_ts and int(half or 0) == 0:
        c.execute("UPDATE agent_runtimes SET circuit_half_open=1 WHERE id=?", (runtime_id,))
        log.info(f"ENGINE_BACKEND_HALF_OPEN: runtime_id={runtime_id} engine={name} "
                 f"reason={str(reason or '')[:200]}")
    # Issue #4346：session 通道半开占位（与 backend 半开相互独立）
    try:
        from src.domains.runtime.engine import session_guard as _sg
        _sg.note_session_probe_started(c, runtime_id)
    except Exception as _se:
        log.debug(f"session half-open mark failed (runtime={runtime_id}): {_se}")


def note_claim_outcome(c, runtime_id: int, backend_failed: bool = False,
                       executed: bool = True) -> None:
    if backend_failed:
        _open_circuit_in_tx(c, runtime_id, "backend unavailable during task execution")
        return
    row = _runtime_row(c, runtime_id)
    if not row:
        return
    name, status, _reason, _checked, until, fail_count, _half, _healthy, _host_name = row
    status = (status or "").strip().lower()
    if not executed:
        # 未取得真实执行证据：不释放，复位半开并沿用短冷却，避免「探活前无限卡半开」
        if status in BLOCKING_STATUSES or until:
            _cooldown = _degraded_cooldown_seconds(int(fail_count or 1))
            _until = (datetime.now(timezone.utc)
                      + timedelta(seconds=_cooldown)).isoformat()
            c.execute(
                "UPDATE agent_runtimes SET circuit_half_open=0, circuit_open_until=? "
                "WHERE id=?", (_until, runtime_id))
            log.info(f"ENGINE_BACKEND_HOLD: runtime_id={runtime_id} engine={name} "
                     f"status={status or '-'} (no execution evidence, circuit kept)")
        return
    if status not in BLOCKING_STATUSES and not until:
        return
    c.execute(
        "UPDATE agent_runtimes SET backend_status=?, backend_reason='', healthy=1, "
        "circuit_open_until='', circuit_fail_count=0, circuit_half_open=0 WHERE id=?",
        (STATUS_AVAILABLE, runtime_id))
    log.info(f"ENGINE_BACKEND_RECOVERED: runtime_id={runtime_id} engine={name} "
             f"prev_status={status or '-'} (task executed successfully, circuit cleared)")
    _audit(c, runtime_id, name, "backend_recovered",
           {"prev_status": status, "trigger": "task_success"})


def note_task_success(runtime_id: int) -> None:
    if not runtime_id:
        return
    try:
        with _lock():
            d = _db()
            c = d.cursor()
            note_claim_outcome(c, runtime_id, backend_failed=False)
            d.commit()
    except Exception as e:
        log.debug(f"note_task_success failed (runtime={runtime_id}): {e}")



_CROSS_ENGINE_SEEN: OrderedDict[str, float] = OrderedDict()
_CROSS_ENGINE_LOCK = threading.Lock()
_CROSS_ENGINE_TOTAL = 0
_CROSS_ENGINE_SUPPRESSED = 0
_CROSS_ENGINE_MAX_KEYS = 4096


def note_cross_engine(task_id: str, runtime_id: int, engine_name: str,
                      pointer_engine: str) -> bool:
    global _CROSS_ENGINE_TOTAL, _CROSS_ENGINE_SUPPRESSED
    et = canonical_engine_type(engine_name) or (engine_name or "").strip().lower()
    pt = canonical_engine_type(pointer_engine) or (pointer_engine or "").strip().lower()
    if not et or not pt or et == pt:
        return False
    with _CROSS_ENGINE_LOCK:
        if task_id in _CROSS_ENGINE_SEEN:
            _CROSS_ENGINE_SUPPRESSED += 1
            return False
        _CROSS_ENGINE_SEEN[task_id] = datetime.now(timezone.utc).timestamp()
        while len(_CROSS_ENGINE_SEEN) > _CROSS_ENGINE_MAX_KEYS:
            _CROSS_ENGINE_SEEN.popitem(last=False)
        _CROSS_ENGINE_TOTAL += 1
        total = _CROSS_ENGINE_TOTAL
    log.warning(
        f"CROSS_ENGINE_EXECUTION: task_id={task_id} runtime_id={runtime_id} "
        f"engine={et} pointer_engine={pt} runtime={engine_name or '-'} "
        f"pointer={pointer_engine or '-'} "
        f"metric=grape_cross_engine_execution_total value={total}")
    return True


def cross_engine_warning_count() -> int:
    with _CROSS_ENGINE_LOCK:
        return _CROSS_ENGINE_TOTAL


def reset_cross_engine_for_tests() -> None:
    global _CROSS_ENGINE_TOTAL, _CROSS_ENGINE_SUPPRESSED
    with _CROSS_ENGINE_LOCK:
        _CROSS_ENGINE_SEEN.clear()
        _CROSS_ENGINE_TOTAL = 0
        _CROSS_ENGINE_SUPPRESSED = 0


def reset_probe_warn_dedupe_for_tests() -> None:
    global _PROBE_REASON_SUPPRESSED
    _PROBE_WARN_DEDUPER.reset()
    with _PROBE_REASON_LOCK:
        _PROBE_REASON_COUNTS.clear()
        _PROBE_REASON_SUPPRESSED = 0