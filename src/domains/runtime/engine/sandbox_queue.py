"""沙箱容量预检排队的「回池 + 退避 + 唤醒」闭环（Issue #5400）。

背景（2026-12-03 现场，event seq 159500）：容量预检超限的任务被 worker 以
``requeue(force=True)`` 回池，但回池只改写 ``created_at`` 到队尾、且没有任何退避——
worker 下一次轮询（≈3.7s）立刻再认领、再 throttle、再回池，46 次空转后任务静默
100 分钟无人再认领；同期后建任务因排队序被反复改写而插队获批。

本模块补齐三件事（与 ``sandbox_capacity`` 认领容量闸同一条准入链）：

1. **连续 throttle 计数 + 回池退避**（``record_capacity_throttle``）：
   同一 task 连续容量预检超限次数写 ``agent_tasks.queue_throttle_streak``；
   ``>=3`` 次进入「停放」态（``queue_parked_until``），认领候选枚举按该列过滤，
   worker 不再以 ≈3.7s 的节奏空转（退避不占认领线程）。退避梯度有上限
   （env ``GRAPE_SANDBOX_QUEUE_PARK_BACKOFFS``），不会做成永久沉寂。
2. **槽位释放唤醒**（``wake_earliest_queued``）：任务终态释放槽位时，按
   ``created_at`` 唤醒（清停放/清零连续计数）最早排队任务；容量真正释放后
   下一次认领轮询（worker 轮询间隔数秒）就能拿到它，满足 ≤60s 口径。
3. **长排队可观测**（``note_queued_long`` / ``note_blocked_queue_long``）：
   排队时长 > ``GRAPE_SANDBOX_QUEUED_LONG_S``（默认 900s，与 #5360/#3635 判死
   口径同值）产出 ``sandbox_setup_queued_long`` 指标行 + WARNING，**只告警不判死**，
   按 task 幂等（``queue_long_alerted_at``）。

为什么用列而不是 ``errors`` JSON：认领候选枚举要按停放态在 SQL 里过滤，JSON 列
无法走索引；列全部由注册式迁移 202612020003 补齐，旧库/精简测试 schema 缺列时
本模块的所有 SQL 片段与写点都退化为 no-op（fail-open，不阻塞认领/回队主路径）。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from src.kernel.config import log
from src.domains.runtime.engine.sandbox_setup_retry import (
    build_metric_line,
    parse_task_errors,
)

#: ``agent_tasks.errors`` 里的连续 throttle 状态条目（单条就地更新，不增槽位）
QUEUE_STATE_CODE = "SANDBOX_QUEUE_STATE"

#: 容量预检排队回队原因码（``requeue`` 请求体 ``queue_wait`` 的取值）
QUEUE_REASON = "sandbox_capacity_queue"

#: 长排队指标行名（与 #4449 的 ``sandbox_setup_*`` 指标同族）
QUEUED_LONG_METRIC = "sandbox_setup_queued_long"

#: 槽位释放唤醒指标行名
WAKEUP_METRIC = "sandbox_queue_wakeup"

#: 同一 task 连续 throttle 达到该次数即回池停放（Spec 验收：claim ≤3 次）
THROTTLE_STREAK_LIMIT = 3

#: 告警日志固定签名（值班可 grep）
ALERT_LOG_TAG = "[SANDBOX_QUEUE_ALERT]"

#: 停放退避梯度（秒），第 3 次 throttle 起按梯度停放；最后一档为上限
_DEFAULT_PARK_BACKOFFS = (60, 300, 900)

#: 容量闸侧长排队扫描的最小间隔（秒）：容量满时 worker ≈3.7s/轮询，逐轮 20 行扫描会把
#: 认领临界区拖长；按 provider 限频，60s 一次足够覆盖 900s 阈值口径。
_LONG_SCAN_INTERVAL_S = 60.0

#: 容量闸拒绝时单次扫描的排队任务上限：与认领候选窗口同量级
#: （service._CLAIM_CANDIDATE_LIMIT 默认 20），保持闸侧扫描与认领侧窗口口径一致
_BLOCKED_SCAN_LIMIT = 20

#: 长排队限频缓存的条目上限（provider 维度计数）；超限即清理过期条目，防无界增长
_LONG_SCAN_CACHE_MAX = 200

#: 限频缓存条目的过期时长（= 10×扫描间隔，仅超该时长的条目可被清理）
_LONG_SCAN_STALE_S = 10 * _LONG_SCAN_INTERVAL_S
_long_scan_cache: dict = {}
_long_scan_lock = threading.Lock()


def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_dt().isoformat()


def _env_float(name: str, default: float, lo: float = 1.0) -> float:
    raw = (os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        return max(lo, float(raw))
    except (TypeError, ValueError):
        # 坏 env 值不得炸模块 import（本模块被认领/回队路径 import）
        return default


def queued_long_threshold() -> float:
    """长排队阈值（秒）：默认 900s，与 #5360/#3635 判死口径共用语义。"""
    return _env_float("GRAPE_SANDBOX_QUEUED_LONG_S", 900.0)


def park_backoffs() -> tuple:
    """停放退避梯度（秒）：env ``GRAPE_SANDBOX_QUEUE_PARK_BACKOFFS="60,300,900"``。"""
    raw = (os.environ.get("GRAPE_SANDBOX_QUEUE_PARK_BACKOFFS", "") or "").strip()
    if not raw:
        return _DEFAULT_PARK_BACKOFFS
    out: list = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            v = int(float(part))
        except (TypeError, ValueError):
            continue
        if v > 0:
            out.append(v)
    return tuple(out) or _DEFAULT_PARK_BACKOFFS


def park_backoff_seconds(streak: int) -> int:
    """第 ``streak`` 次（1-based）连续 throttle 的停放时长；超出梯度取最后一档。"""
    ladder = park_backoffs()
    idx = min(max(int(streak or THROTTLE_STREAK_LIMIT) - THROTTLE_STREAK_LIMIT, 0), len(ladder) - 1)
    return int(ladder[idx])


def queue_columns(cursor=None) -> set:
    """``agent_tasks`` 实际列（旧库/精简测试 schema 兼容探测；失败返回空集）。

    QA C-3 整改（2026-12-05）：探测顺序按后端分支——原顺序对任意后端先发
    SQLite 专用 PRAGMA，MySQL 下必然抛错才走 SHOW COLUMNS 兜底，认领热路径
    （worker ≈3.7s/轮）每轮先付一条失败语句的往返。现 MySQL 后端先走
    ``service._table_columns`` 的 SHOW COLUMNS（自带进程内缓存）；PRAGMA 仅作
    sqlite/测试库的第一手段与兜底。列探测均为单条只读语句 + 进程内缓存
    （_table_columns 自述无锁竞争风险，Issue #259 Optional 契约不约束本只读路径）。
    """
    _mysql = False
    try:
        from src.kernel.session_manager import _is_mysql_backend
        _mysql = bool(_is_mysql_backend())
    except Exception:
        _mysql = False
    if _mysql:
        try:
            from src.domains.runtime.engine.service import _table_columns
            cols = set(_table_columns("agent_tasks") or set())
            if cols:
                return cols
        except Exception:
            pass
    try:
        if cursor is not None:
            rows = cursor.execute("PRAGMA table_info('agent_tasks')").fetchall()
            if rows:
                return {str(r[1]) for r in rows}
    except Exception:
        pass
    try:
        from src.domains.runtime.engine.service import _table_columns
        return set(_table_columns("agent_tasks") or set())
    except Exception:
        return set()


def queue_schema_ready(cursor=None) -> bool:
    """三列是否在位（缺列 → 本模块全部行为退化为 no-op，保持旧库可启动）。"""
    cols = queue_columns(cursor)
    return {"queue_throttle_streak", "queue_parked_until",
            "queue_long_alerted_at"}.issubset(cols)


def claim_park_filter(cursor, alias: str = "t", now_iso: str = "") -> tuple:
    """认领候选 SQL 的停放过滤片段：停放未到期（``queue_parked_until > now``）→ 不参与认领。

    返回 ``(sql, params)``；列缺失 → ``("", ())``（旧库行为不变）。
    """
    cols = queue_columns(cursor)
    if "queue_parked_until" not in cols:
        return "", ()
    _prefix = f"{alias}." if alias else ""
    return (
        f" AND ({_prefix}queue_parked_until IS NULL OR {_prefix}queue_parked_until=''"
        f" OR {_prefix}queue_parked_until <= ?)",
        (now_iso or _now_iso(),),
    )


def queue_attempt_of(task: Optional[dict]) -> int:
    """当前排队尝试序号（worker 指标 ``attempt`` 维度；无状态返回 1）。"""
    task = task or {}
    try:
        streak = int(task.get("queue_throttle_streak") or 0)
    except (TypeError, ValueError):
        streak = 0
    if not streak:
        entry = next((e for e in parse_task_errors(task.get("errors"))
                      if isinstance(e, dict) and e.get("error_code") == QUEUE_STATE_CODE), {})
        try:
            streak = int((entry or {}).get("throttle_streak") or 0)
        except (TypeError, ValueError):
            streak = 0
    return max(1, streak + 1)


def _write_queue_state(c, task_id: str, *, entries: list, streak: int,
                       parked_until: Optional[str],
                       only_if_queued: bool = False) -> None:
    """就地更新 errors 状态条目 + 列（列缺失时只写 errors）。"""
    cols = queue_columns(c)
    prev = next((e for e in entries
                 if isinstance(e, dict) and e.get("error_code") == QUEUE_STATE_CODE), {}) or {}
    kept = [e for e in entries
            if not (isinstance(e, dict) and e.get("error_code") == QUEUE_STATE_CODE)]
    kept.append({
        "error_code": QUEUE_STATE_CODE,
        "reason": QUEUE_REASON,
        "throttle_streak": int(streak),
        "parked_until": parked_until or "",
        "first_throttle_at": prev.get("first_throttle_at") or _now_iso(),
        "last_throttle_at": _now_iso(),
    })
    sets = ["errors=?"]
    from src.domains.runtime.engine.transient_retry import TASK_ERROR_SLOTS as _ERR_SLOTS
    params: list = [json.dumps(kept[-_ERR_SLOTS:], ensure_ascii=False)]
    if "queue_throttle_streak" in cols:
        sets.append("queue_throttle_streak=?")
        params.append(int(streak))
    if "queue_parked_until" in cols:
        sets.append("queue_parked_until=?")
        params.append(parked_until)
    if "queue_long_alerted_at" in cols and int(streak) <= 1:
        # 新一轮排队：允许长排队告警再次触发
        sets.append("queue_long_alerted_at=NULL")
    params.append(task_id)
    where = "id=? AND status='queued'" if only_if_queued else "id=?"
    c.execute(f"UPDATE agent_tasks SET {', '.join(sets)} WHERE {where}", tuple(params))


def record_capacity_throttle(task_id: str, provider_id: str = "", cursor=None) -> dict:
    """记一次容量预检排队回队：连续 throttle +1，达到阈值进入停放退避。

    返回 ``{streak, parked, parked_until, park_seconds}``；DB 故障返回零值且不抛
    （退避记账不得阻断回队主路径）。
    """
    out = {"streak": 0, "parked": False, "parked_until": "", "park_seconds": 0}
    if not task_id:
        return out

    def _apply(c) -> None:
        cols = queue_columns(c)
        sql = ("SELECT errors, COALESCE(queue_throttle_streak, 0) FROM agent_tasks WHERE id=?"
               if "queue_throttle_streak" in cols
               else "SELECT errors, 0 FROM agent_tasks WHERE id=?")
        row = c.execute(sql, (task_id,)).fetchone()
        if not row:
            return
        entries = parse_task_errors(row[0])
        prev = next((e for e in entries
                     if isinstance(e, dict) and e.get("error_code") == QUEUE_STATE_CODE), {}) or {}
        try:
            streak = max(int(row[1] or 0), int(prev.get("throttle_streak") or 0)) + 1
        except (TypeError, ValueError):
            streak = int(prev.get("throttle_streak") or 0) + 1
        parked_until = ""
        secs = 0
        if streak >= THROTTLE_STREAK_LIMIT:
            secs = park_backoff_seconds(streak)
            parked_until = (_now_dt() + timedelta(seconds=secs)).isoformat()
        _write_queue_state(c, task_id, entries=entries, streak=streak,
                           parked_until=parked_until or None)
        out.update({"streak": streak, "parked": bool(parked_until),
                    "parked_until": parked_until, "park_seconds": secs})

    try:
        if cursor is not None:
            _apply(cursor)
        else:
            from src.kernel.session_manager import db, db_lock
            with db_lock:
                _apply(db.cursor())
                db.commit()
    except Exception as e:  # noqa: BLE001 - 记账失败不得阻断回队
        log.warning(f"sandbox_queue: record throttle failed for {task_id}: {e}")
        return {"streak": 0, "parked": False, "parked_until": "", "park_seconds": 0}
    if out["parked"]:
        log.info(f"sandbox_queue: task {task_id} throttled {out['streak']}x in a row "
                 f"(provider={provider_id or '-'}), parked for {out['park_seconds']}s "
                 f"until {out['parked_until']}")
    return out


def _parse_ts(raw: Any) -> Optional[datetime]:
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def note_queued_long(task_id: str, created_at: Any, provider_id: str = "",
                     cursor=None, now: Optional[datetime] = None) -> bool:
    """排队时长超阈值 → 幂等产出 ``sandbox_setup_queued_long``（只告警不判死）。

    幂等键落 ``queue_long_alerted_at``（每 task 每排队轮次最多 1 条）；返回是否本次新发。
    """
    if not task_id:
        return False
    _now = now or _now_dt()
    created = _parse_ts(created_at)
    if created is None:
        return False
    age = (_now - created).total_seconds()
    if age < queued_long_threshold():
        return False

    def _apply(c) -> bool:
        cols = queue_columns(c)
        row = c.execute("SELECT created_at FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            return False
        _created = _parse_ts(row[0])
        if _created is None or (_now - _created).total_seconds() < queued_long_threshold():
            return False
        if "queue_long_alerted_at" in cols:
            cur = c.execute("SELECT COALESCE(queue_long_alerted_at,'') FROM agent_tasks "
                            "WHERE id=?", (task_id,)).fetchone()
            if cur and str(cur[0] or "").strip():
                return False  # 本轮已告警
            c.execute("UPDATE agent_tasks SET queue_long_alerted_at=? WHERE id=?",
                      (_now_iso(), task_id))
        return True

    try:
        if cursor is not None:
            fresh = _apply(cursor)
        else:
            from src.kernel.session_manager import db, db_lock
            with db_lock:
                fresh = _apply(db.cursor())
                db.commit()
    except Exception as e:  # noqa: BLE001
        log.warning(f"sandbox_queue: queued-long check failed for {task_id}: {e}")
        return False
    if not fresh:
        return False
    secs = int((_now - created).total_seconds())
    log.warning(f"{ALERT_LOG_TAG} {build_metric_line(QUEUED_LONG_METRIC, 'sandbox_capacity', provider_id or '', task_id=task_id)}")
    log.warning(f"{ALERT_LOG_TAG} task {task_id} queued {secs}s (> {int(queued_long_threshold())}s) "
                f"waiting for sandbox capacity (provider={provider_id or '-'}); "
                f"kept in pool — alert only, not failed")
    try:
        from src.kernel import sandbox_status_metrics as _metrics
        _metrics.record_queued_long(provider=provider_id or "")
    except Exception:  # noqa: BLE001 - 指标不得影响主路径
        pass
    return True


def note_blocked_queue_long(cursor, runtime_id: int, limit: int = _BLOCKED_SCAN_LIMIT) -> list:
    """容量闸拒绝时扫描最早的一批排队任务，对超阈值者幂等告警（只告警）。

    容量满的窗口里任务根本进不到候选认领（先把闸），因此长排队信号必须由闸侧
    主动打点，否则「排队 >900s」在满容量期间永远观测不到。
    """
    out: list = []
    try:
        row = cursor.execute(
            "SELECT COALESCE(runtime_type,''), COALESCE(runtime_info,'{}') "
            "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
    except Exception:
        return out
    if not row or str(row[0] or "").strip().lower() != "cloud":
        return out
    provider_id = ""
    try:
        from src.domains.runtime.engine.sandbox_capacity import provider_id_of
        provider_id = provider_id_of(row[1])
    except Exception:
        provider_id = ""
    if not provider_id:
        return out
    # 限频：容量满窗口内 worker 每 ≈3.7s 认领一轮，逐轮扫描会把临界区拖长/刷日志。
    _now = _now_dt().timestamp()
    with _long_scan_lock:
        _last = float(_long_scan_cache.get(provider_id) or 0.0)
        if _now - _last < _LONG_SCAN_INTERVAL_S:
            return out
        _long_scan_cache[provider_id] = _now
        if len(_long_scan_cache) > _LONG_SCAN_CACHE_MAX:
            for _k in [k for k, v in _long_scan_cache.items()
                       if _now - float(v or 0.0) > _LONG_SCAN_STALE_S]:
                _long_scan_cache.pop(_k, None)
    try:
        tasks = cursor.execute(
            "SELECT id, created_at FROM agent_tasks WHERE status='queued' "
            f"ORDER BY created_at ASC LIMIT {int(limit)}").fetchall() or []
    except Exception:
        return out
    for _tid, _created in tasks:
        if note_queued_long(_tid, _created, provider_id, cursor=cursor):
            out.append(_tid)
    return out


def wake_earliest_queued(cursor, runtime_id: int) -> str:
    """槽位释放 → 唤醒 ``created_at`` 最早的停放任务（清停放/清零连续计数）。

    返回被唤醒 task id（无停放任务/非云引擎/缺列 → ``""``，纯 no-op）。
    幂等：唤醒只是让任务重新可认领，重复调用不会重复启动（认领仍是原子 UPDATE）。
    """
    if not runtime_id:
        return ""
    cols = queue_columns(cursor)
    if "queue_parked_until" not in cols:
        return ""
    try:
        row = cursor.execute(
            "SELECT COALESCE(runtime_type,''), COALESCE(runtime_info,'{}') "
            "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
    except Exception:
        return ""
    if not row or str(row[0] or "").strip().lower() != "cloud":
        return ""
    try:
        from src.domains.runtime.engine.sandbox_capacity import provider_id_of
        provider_id = provider_id_of(row[1])
    except Exception:
        provider_id = ""
    # QA CS3-08/I-5 整改（2026-12-05）：停放过滤下沉到 SQL、直取最早的停放任务，
    # 去掉「只扫队首 5 条再挑停放者」的窗口截断——深队列里第 6 位以后的停放
    # 任务此前不被唤醒，只能等退避档位自然到期（最长 900s），「释放即唤醒」
    # 退化为概率性。
    try:
        row_t = cursor.execute(
            "SELECT id FROM agent_tasks WHERE status='queued' "
            "AND COALESCE(queue_parked_until,'')!='' "
            "ORDER BY created_at ASC, id ASC LIMIT 1").fetchone()
    except Exception:
        return ""
    target = str(row_t[0]) if row_t else ""
    if not target:
        return ""
    try:
        row_q = cursor.execute(
            "SELECT COALESCE(errors,'') FROM agent_tasks WHERE id=? AND status='queued'",
            (target,)).fetchone()
        if row_q is not None:
            # QA Required（PR #2885 F1）：唤醒必须**同源**复位 errors 内的队列状态条目。
            # 只清列时 record_capacity_throttle 取 max(列, 条目)+1 → 3 → 唤醒 → 1 次
            # throttle 即按 4 次停放 300s，唤醒收益被吞掉、attempt 维度虚高。
            _write_queue_state(cursor, target, entries=parse_task_errors(row_q[0]),
                               streak=0, parked_until=None, only_if_queued=True)
    except Exception as e:  # noqa: BLE001
        log.warning(f"sandbox_queue: wake earliest queued failed for {target}: {e}")
        return ""
    log.info(f"sandbox_queue: slot released on runtime={runtime_id}, wake earliest queued "
             f"task {target} (provider={provider_id or '-'})")
    log.info(f"{build_metric_line(WAKEUP_METRIC, 'slot_released', provider_id or '', task_id=target)}")
    try:
        from src.kernel import sandbox_status_metrics as _metrics
        _metrics.record_queue_wakeup(provider=provider_id or "")
    except Exception:  # noqa: BLE001
        pass
    return target

def reset_long_scan_cache() -> None:
    """清空长排队扫描限频缓存（单测隔离用）。"""
    with _long_scan_lock:
        _long_scan_cache.clear()
