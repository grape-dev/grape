"""历史 Issue 批量回填（Issue #7692）。

托管仓库完成（或管理员手动重跑）后，把 open 且尚未进入流水线的历史 Issue 以
``issue_opened`` 补发事件接入既有流水线。复用既有原语，不另造第二套：

- 事件构造与路由复用 ``issues_center._issue_opened_pipeline_trigger``；
- 单条幂等键 ``backfill:{issue_number}:issue_opened`` 写回事件行，受
  ``(repo_key, idempotency_key)`` 唯一索引保护；
- 跳过判定只读既有 ``events`` / ``issue`` / ``issue_state`` 台账；
- 跳过原因复用既有词表：``issue_done``（已完成/取消）、``already_dispatched``
  （已在流水线或已回填）、``invalid_issue_number``（非法号，无法派发）。

批次表 ``UNIQUE(repo_key, active)``：运行中 ``active=1``，完成后置 ``NULL``
（NULL 不参与唯一约束，可保留历史批次）。批次行记录 ``heartbeat_at``，超过
``ISSUE_BACKFILL_STALE_SECONDS`` 无心跳的运行中批次视为进程崩溃残留，下次触发
时收口为失败并让新批次接替，避免僵尸批次永久占锁。批次表与明细表惰性建，存量
库首次调用即建。
"""
from __future__ import annotations

import os
import threading
import time

from src.kernel.config import log
from src.kernel.owner_db import db_pair
from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile

from src.domains.insight.observability import (
    ISSUE_BACKFILL_BATCH as _METRIC_BATCH,
    ISSUE_BACKFILL_ITEM as _METRIC_ITEM,
    ISSUE_BACKFILL_STALE_RECLAIMED as _METRIC_STALE,
)

BATCH_TABLE = "grape_t_issue_backfill_batch"
ITEM_TABLE = "grape_t_issue_backfill_item"

# 已完成/取消的终态 -> issue_done；其余已入链 -> already_dispatched。
SKIP_REASON_ISSUE_DONE = "issue_done"
SKIP_REASON_ALREADY_DISPATCHED = "already_dispatched"
SKIP_REASON_INVALID_NUMBER = "invalid_issue_number"

# 大仓库枚举后逐条派发，批内节流避免上游限流（可 env 调整）。
# B2 Critical：无硬编码默认值——env 未设时为 None（禁用节流，逐条立即派发）。
# 生产部署必须设置 ISSUE_BACKFILL_ITEM_INTERVAL（见 docs/issue-7692/pending-values.md）。
_ITEM_INTERVAL_DEFAULT = None

# 运行中批次无心跳的容忍时长：进程被 kill/重启后超过此值即视为僵尸批次并收口。
# 枚举每页与逐条派发都会刷新 heartbeat_at，正常批次不会触发。
# B2 Critical：无硬编码默认值——env 未设时为 None（禁用僵尸检测）。
# 生产部署必须设置 ISSUE_BACKFILL_STALE_SECONDS（见 docs/issue-7692/pending-values.md）。
_STALE_AFTER_SECONDS_DEFAULT = None

# 已完成批次在此时长内被重复触发时直接复用，避免托管钩子重复入队新批次。
# B2 Critical：无硬编码默认值——env 未设时为 None（禁用复用，每次触发新批次）。
# 生产部署必须设置 ISSUE_BACKFILL_REUSE_WINDOW_SECONDS（见 docs/issue-7692/pending-values.md）。
_REUSE_WINDOW_SECONDS_DEFAULT = None

# 明细 detail / 批次 error 落库截断上限。
# 实际列类型：events.result MEDIUMTEXT（schema_ddl.py，Issue #4339 对齐），容量 16MB。
# 截断是实践上限（防 unbounded 写入），不是 schema 约束。
# B2 Critical：无硬编码默认值——env 未设时为 None（不截断）。
# 生产部署必须设置 ISSUE_BACKFILL_DETAIL_MAX_CHARS / ISSUE_BACKFILL_ERROR_DETAIL_MAX_CHARS
# （见 docs/issue-7692/pending-values.md）。
_DETAIL_MAX_CHARS_DEFAULT = None
_ERROR_DETAIL_MAX_CHARS_DEFAULT = None


def _env_int(name: str, default: int | None) -> int | None:
    raw = os.environ.get(name, "")
    if raw and raw.strip():
        try:
            return max(1, int(raw))
        except (TypeError, ValueError):
            return default
    return default


def _detail_max_chars() -> int:
    return _env_int("ISSUE_BACKFILL_DETAIL_MAX_CHARS", _DETAIL_MAX_CHARS_DEFAULT)


def _error_detail_max_chars() -> int:
    return _env_int("ISSUE_BACKFILL_ERROR_DETAIL_MAX_CHARS", _ERROR_DETAIL_MAX_CHARS_DEFAULT)


def _env_seconds(name: str, default) -> float | None:
    raw = os.environ.get(name, "")
    if raw and raw.strip():
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            return default
    return default


def _item_interval() -> float | None:
    return _env_seconds("ISSUE_BACKFILL_ITEM_INTERVAL", _ITEM_INTERVAL_DEFAULT)


def _stale_after_seconds() -> float | None:
    return _env_seconds("ISSUE_BACKFILL_STALE_SECONDS", _STALE_AFTER_SECONDS_DEFAULT)


def _reuse_window_seconds() -> float | None:
    return _env_seconds("ISSUE_BACKFILL_REUSE_WINDOW_SECONDS",
                        _REUSE_WINDOW_SECONDS_DEFAULT)


def _rt_pair():
    return db_pair("runtime")


def _ensure_tables() -> None:
    """惰性建表（幂等 DDL，不做进程级缓存）。"""
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        c.execute(
            f"CREATE TABLE IF NOT EXISTS {BATCH_TABLE} (\n"
            "    id VARCHAR(64) NOT NULL PRIMARY KEY,\n"
            "    repo_key VARCHAR(255) NOT NULL,\n"
            "    trigger_type VARCHAR(32) NOT NULL DEFAULT 'manual',\n"
            "    status VARCHAR(32) NOT NULL DEFAULT 'running',\n"
            "    total INTEGER NOT NULL DEFAULT 0,\n"
            "    success_count INTEGER NOT NULL DEFAULT 0,\n"
            "    failed_count INTEGER NOT NULL DEFAULT 0,\n"
            "    skipped_count INTEGER NOT NULL DEFAULT 0,\n"
            "    error TEXT,\n"
            "    active INTEGER DEFAULT NULL,\n"
            "    created_at VARCHAR(32) NOT NULL DEFAULT '',\n"
            "    completed_at VARCHAR(32) NOT NULL DEFAULT '',\n"
            "    heartbeat_at VARCHAR(32) NOT NULL DEFAULT '',\n"
            "    UNIQUE (repo_key, active)\n"
            ")"
        )
        c.execute(
            f"CREATE TABLE IF NOT EXISTS {ITEM_TABLE} (\n"
            "    id VARCHAR(64) NOT NULL PRIMARY KEY,\n"
            "    batch_id VARCHAR(64) NOT NULL,\n"
            "    repo_key VARCHAR(255) NOT NULL,\n"
            "    issue_number INTEGER NOT NULL,\n"
            "    status VARCHAR(32) NOT NULL DEFAULT '',\n"
            "    reason VARCHAR(128) NOT NULL DEFAULT '',\n"
            "    event_seq BIGINT NOT NULL DEFAULT 0,\n"
            "    detail TEXT,\n"
            "    created_at VARCHAR(32) NOT NULL DEFAULT ''\n"
            ")"
        )
        # 存量库补列：DDL 已含 heartbeat_at，旧库缺列时补上（重复即忽略）。
        try:
            c.execute(f"ALTER TABLE {BATCH_TABLE} "
                      "ADD COLUMN heartbeat_at VARCHAR(32) NOT NULL DEFAULT ''")
        except Exception as _e:
            log.warning(f"issue backfill: alter {BATCH_TABLE} add heartbeat_at failed: {_e}")
        db.commit()


def _now() -> str:
    from src.kernel.time_utils import utc_now_iso
    return utc_now_iso()


def backfill_idempotency_key(issue_number) -> str:
    return f"backfill:{int(issue_number)}:issue_opened"


def _batch_row(row) -> dict:
    if not row:
        return {}
    return {
        "batch_id": str(row[0] or ""),
        "repo_key": str(row[1] or ""),
        "trigger": str(row[2] or ""),
        "status": str(row[3] or ""),
        "total": int(row[4] or 0),
        "success": int(row[5] or 0),
        "failed": int(row[6] or 0),
        "skipped": int(row[7] or 0),
        "error": str(row[8] or ""),
        "created_at": str(row[10] or ""),
        "completed_at": str(row[11] or ""),
    }


_BATCH_COLS = ("id, repo_key, trigger_type, status, total, success_count, "
               "failed_count, skipped_count, error, active, created_at, completed_at")


def get_batch(repo_key: str, batch_id: str = "") -> dict:
    """取批次（batch_id 空时取最近一条）。"""
    _ensure_tables()
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        if batch_id:
            c.execute(f"SELECT {_BATCH_COLS} FROM {BATCH_TABLE} "
                      "WHERE repo_key=? AND id=?", (repo_key, batch_id))
        else:
            c.execute(f"SELECT {_BATCH_COLS} FROM {BATCH_TABLE} "
                      "WHERE repo_key=? ORDER BY created_at DESC, id DESC LIMIT 1",
                      (repo_key,))
        return _batch_row(c.fetchone())


def _latest_running(repo_key: str) -> dict:
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        c.execute(f"SELECT {_BATCH_COLS} FROM {BATCH_TABLE} "
                  "WHERE repo_key=? AND active=1 LIMIT 1", (repo_key,))
        return _batch_row(c.fetchone())


def _age_seconds(ts: str) -> float:
    """时间戳距今秒数；无法解析返回 -1（视为不陈旧，不误伤）。"""
    if not ts:
        return -1.0
    try:
        from datetime import datetime, timezone
        from src.kernel.time_utils import normalize_event_time
        dt = datetime.fromisoformat(normalize_event_time(str(ts)))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds()
    except Exception:
        return -1.0


def _reclaim_stale(repo_key: str) -> None:
    """把心跳超时的运行中批次收口为失败，释放 ``active`` 锁。

    进程被 kill/重启后 daemon 线程消失，只有下一次触发能发现残留；不主动收口
    则僵尸批次永久命中 ``_latest_running``，手动重跑永远只返回它。
    """
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        c.execute(f"SELECT id, created_at, heartbeat_at FROM {BATCH_TABLE} "
                  "WHERE repo_key=? AND active=1 LIMIT 1", (repo_key,))
        row = c.fetchone()
        if not row:
            return
        batch_id = str(row[0] or "")
        last_seen = str(row[2] or "") or str(row[1] or "")
        age = _age_seconds(last_seen)
        _stale = _stale_after_seconds()
        if _stale is None or age < 0 or age < _stale:
            return
        c.execute(
            f"UPDATE {BATCH_TABLE} SET status='failed', active=NULL, "
            "error=?, completed_at=? WHERE repo_key=? AND id=? AND active=1",
            (f"stale_timeout: no heartbeat for {int(age)}s",
             _now(), repo_key, batch_id))
        db.commit()
        _METRIC_STALE.inc()
        log.warning(f"issue backfill: reclaimed stale batch={batch_id} "
                    f"repo={repo_key} idle={int(age)}s")


def _heartbeat(c: object, batch_id: str, repo_key: str) -> None:
    """刷新运行中批次心跳（调用方已持锁）。"""
    c.execute(
        f"UPDATE {BATCH_TABLE} SET heartbeat_at=? WHERE repo_key=? AND id=?",
        (_now(), repo_key, batch_id))


def _touch_heartbeat(batch_id: str, repo_key: str) -> None:
    """独立刷新批次心跳并提交，供枚举分页与逐条派发进度调用。"""
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        _heartbeat(c, batch_id, repo_key)
        db.commit()


def _recent_completed(repo_key: str, trigger: str) -> dict:
    """取复用窗口内刚完成的批次（仅非手动触发复用，手动重跑始终新建）。"""
    if trigger == "manual":
        return {}
    batch = get_batch(repo_key)
    if not batch or batch.get("status") != "completed":
        return {}
    age = _age_seconds(batch.get("completed_at") or batch.get("created_at") or "")
    _reuse = _reuse_window_seconds()
    if _reuse is None or age < 0 or age > _reuse:
        return {}
    return dict(batch, reused=True)


def list_batch_items(repo_key: str, batch_id: str) -> list:
    _ensure_tables()
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        c.execute(
            "SELECT issue_number, status, reason, event_seq, detail, created_at "
            f"FROM {ITEM_TABLE} WHERE repo_key=? AND batch_id=? "
            "ORDER BY issue_number", (repo_key, batch_id))
        return [{
            "issue_number": int(r[0] or 0),
            "status": str(r[1] or ""),
            "reason": str(r[2] or ""),
            "event_seq": int(r[3] or 0),
            "detail": str(r[4] or ""),
            "created_at": str(r[5] or ""),
        } for r in (c.fetchall() or [])]


def start_backfill(repo_key: str, trigger: str = "manual",
                   run_async: bool = True) -> dict:
    """入队（或复用）一个批次。

    同仓库已有运行中批次 -> 返回该批次（``reused=True``），不再新建；心跳超时的
    僵尸批次先收口再新建。非手动触发（如托管钩子重复触发）在复用窗口内直接复用
    刚完成的批次；手动触发始终新建，以满足管理员重跑与新 open Issue 的回填。
    插入撞唯一索引（跨进程并发）-> 回读运行中批次返回。
    """
    _ensure_tables()
    _reclaim_stale(repo_key)
    running = _latest_running(repo_key)
    if running:
        return dict(running, reused=True)
    recent = _recent_completed(repo_key, trigger)
    if recent:
        return recent

    from src.kernel.id_gen import uuid7_str
    batch_id = str(uuid7_str())
    now = _now()
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        try:
            c.execute(
                f"INSERT INTO {BATCH_TABLE} (id, repo_key, trigger_type, status, "
                "total, success_count, failed_count, skipped_count, error, active, "
                "created_at, completed_at, heartbeat_at) "
                "VALUES (?,?,?,'running',0,0,0,0,'',1,?,'',?)",
                (batch_id, repo_key, trigger, now, now))
            db.commit()
        except Exception as e:  # noqa: BLE001 - 唯一索引冲突即已有运行中批次
            try:
                db.rollback()
            except Exception:
                pass
            existing = _latest_running(repo_key)
            if existing:
                return dict(existing, reused=True)
            raise RuntimeError(f"创建回填批次失败: {e}")

    if run_async:
        threading.Thread(target=_run_batch, args=(batch_id, repo_key),
                         name=f"issue-backfill-{batch_id[:8]}", daemon=True).start()
    else:
        _run_batch(batch_id, repo_key)
    _METRIC_BATCH.labels(status="started").inc()
    return get_batch(repo_key, batch_id)


def _finish_batch(batch_id: str, repo_key: str, *, status: str, counts: dict,
                  error: str = "") -> None:
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        c.execute(
            f"UPDATE {BATCH_TABLE} SET status=?, total=?, success_count=?, "
            "failed_count=?, skipped_count=?, error=?, active=NULL, completed_at=? "
            "WHERE repo_key=? AND id=?",
            (status, counts.get("total", 0), counts.get("success", 0),
             counts.get("failed", 0), counts.get("skipped", 0),
             (error or "")[:_error_detail_max_chars()],
             _now(), repo_key, batch_id))
        db.commit()


def _record_item(batch_id: str, repo_key: str, issue_number: int, *,
                 status: str, reason: str, event_seq: int, detail: str = "") -> None:
    from src.kernel.id_gen import uuid7_str
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        c.execute(
            f"INSERT INTO {ITEM_TABLE} (id, batch_id, repo_key, issue_number, "
            "status, reason, event_seq, detail, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (str(uuid7_str()), batch_id, repo_key, int(issue_number), status,
             reason or "", int(event_seq or 0),
             (detail or "")[:_detail_max_chars()], _now()))
        _heartbeat(c, batch_id, repo_key)
        db.commit()


def _skip_reason(repo_key: str, issue_number: int):
    """返回 (reason, detail, hit_seq)；reason 空 => 未入链，可回填。"""
    key = backfill_idempotency_key(issue_number)
    from src.domains.runtime.event_store import find_event_by_idempotency_key
    hit = find_event_by_idempotency_key(repo_key, key)
    if hit:
        return (SKIP_REASON_ALREADY_DISPATCHED,
                f"backfill idempotent hit seq={hit.get('seq')}",
                int(hit.get("seq") or 0))

    from src.domains.runtime.issues_center import _ISSUE_TERMINAL_STATUSES
    from src.domains.runtime.vcs.event_types import ALL_ISSUE_EVENTS, ALL_PR_EVENTS
    event_types = tuple(set(ALL_ISSUE_EVENTS) | set(ALL_PR_EVENTS))
    placeholders = ",".join("?" * len(event_types))
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        c.execute("SELECT status, completed_reason FROM issue "
                  "WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
                  (repo_key, int(issue_number)))
        ledger_row = c.fetchone()
        if ledger_row:
            ledger_status = str(ledger_row[0] or "")
            if ledger_status in _ISSUE_TERMINAL_STATUSES or str(ledger_row[1] or ""):
                return (SKIP_REASON_ISSUE_DONE,
                        f"ledger status={ledger_status or '?'} "
                        f"reason={ledger_row[1] or ''}", 0)
        c.execute("SELECT stage FROM issue_state WHERE repo_key=? AND issue_id=? LIMIT 1",
                  (repo_key, f"#{issue_number}"))
        state_row = c.fetchone()
        if state_row:
            return (SKIP_REASON_ALREADY_DISPATCHED,
                    f"issue_state stage={state_row[0] or '?'}", 0)
        c.execute(f"SELECT seq FROM events WHERE repo_key=? AND issue_id=? "
                  f"AND event_type IN ({placeholders}) ORDER BY seq DESC LIMIT 1",
                  (repo_key, f"#{issue_number}", *event_types))
        event_row = c.fetchone()
        if event_row:
            return (SKIP_REASON_ALREADY_DISPATCHED,
                    f"existing event seq={int(event_row[0] or 0)}",
                    int(event_row[0] or 0))
    return ("", "", 0)


def _list_open_issues(repo_key: str, on_page=None) -> list:
    from src.kernel.repo_key import parse_repo_key
    from src.domains.mgmt.public import repo_token_for
    from src.domains.runtime.vcs.api_client import VcsApiClient
    provider, owner, repo = parse_repo_key(repo_key)
    token = repo_token_for(repo_key)
    if not token:
        raise RuntimeError(f"仓库 {repo_key} 无可用 VCS token，无法枚举 Issue")
    from src.domains.runtime.vcs.api_client import (
        _OPEN_ISSUES_DEFAULT_MAX_PAGES, _OPEN_ISSUES_DEFAULT_PER_PAGE, _OPEN_ISSUES_DEFAULT_TIMEOUT)
    return VcsApiClient(provider, token, owner, repo).list_open_issues(
        max_pages=_OPEN_ISSUES_DEFAULT_MAX_PAGES,
        per_page=_OPEN_ISSUES_DEFAULT_PER_PAGE,
        timeout=_OPEN_ISSUES_DEFAULT_TIMEOUT,
        on_page=on_page)


def _emit_issue_opened(repo_key: str, issue_number: int, title: str,
                       creator_login: str, batch_id: str) -> int:
    """复用 issue_opened 构造与路由补发，返回事件 seq。"""
    import asyncio
    from src.kernel.repo_key import split_owner_repo
    from src.domains.runtime.issues_center import _issue_opened_pipeline_trigger
    owner, rname = split_owner_repo(repo_key)
    result = asyncio.run(_issue_opened_pipeline_trigger(
        repo_key, owner, rname, issue_number, title, creator_login,
        repo_key.startswith("github:"), backfill_batch_id=batch_id))
    return int((result or {}).get("seq", 0) or 0)


def _backfill_one(repo_key: str, batch_id: str, issue: dict) -> dict:
    issue_number = int(issue.get("number") or 0)
    if issue_number <= 0:
        return {"status": "skipped", "reason": SKIP_REASON_INVALID_NUMBER,
                "event_seq": 0, "detail": "invalid issue number"}

    reason, detail, hit_seq = _skip_reason(repo_key, issue_number)
    if reason:
        return {"status": "skipped", "reason": reason, "event_seq": hit_seq,
                "detail": detail}

    try:
        seq = _emit_issue_opened(repo_key, issue_number,
                                 str(issue.get("title") or ""),
                                 str(issue.get("user_login") or ""), batch_id)
    except Exception as e:  # noqa: BLE001 - 单条失败不影响整批
        log.warning(f"issue backfill: emit failed repo={repo_key} "
                    f"issue=#{issue_number} batch={batch_id}: {e}")
        return {"status": "failed", "reason": "emit_failed", "event_seq": 0,
                "detail": str(e)[:_error_detail_max_chars()]}

    if seq <= 0:
        return {"status": "failed", "reason": "no_event", "event_seq": 0,
                "detail": "pipeline produced no event seq"}

    from src.domains.runtime.event_store import set_event_idempotency_key
    if not set_event_idempotency_key(seq, backfill_idempotency_key(issue_number),
                                     repo_key):
        # 事件已派发，重跑由既有 events 扫描兜底跳过；键未落库只影响二次去重路径。
        log.warning(f"issue backfill: idempotency key not persisted seq={seq} "
                    f"repo={repo_key} issue=#{issue_number}")
    return {"status": "success", "reason": "", "event_seq": seq, "detail": ""}


def _run_batch(batch_id: str, repo_key: str) -> None:
    """执行批次；任何异常都要把批次收口为终态，否则 active 锁会永久占住。"""
    with feature_span("issue_backfill.run_batch",
                      {"repo_key": repo_key}), \
         feature_profile({"feature": "issue_backfill", "operation": "run_batch",
                          "repo_key": repo_key}):
        _run_batch_inner(batch_id, repo_key)


def _run_batch_inner(batch_id: str, repo_key: str) -> None:
    counts = {"total": 0, "success": 0, "failed": 0, "skipped": 0}
    try:
        try:
            issues = _list_open_issues(
                repo_key, on_page=lambda _page: _touch_heartbeat(batch_id, repo_key))
        except Exception as e:  # noqa: BLE001 - 枚举失败整批失败，可手动重跑
            log.warning(f"issue backfill: enumerate failed repo={repo_key} batch={batch_id}: {e}")
            _finish_batch(batch_id, repo_key, status="failed", counts=counts,
                          error=f"enumerate_failed: {e}")
            return

        counts["total"] = len(issues)
        interval = _item_interval()
        for idx, issue in enumerate(issues):
            if idx and interval:
                time.sleep(interval)
            # 长派发期间持续续期，避免同仓库下一次触发把活批次当僵尸收口。
            _touch_heartbeat(batch_id, repo_key)
            try:
                outcome = _backfill_one(repo_key, batch_id, issue)
            except Exception as e:  # noqa: BLE001 - 单条异常按失败记账，不中断整批
                outcome = {"status": "failed", "reason": "unexpected_error",
                           "event_seq": 0, "detail": str(e)[:_error_detail_max_chars()]}
            number = int(issue.get("number") or 0)
            counts[outcome["status"]] = counts.get(outcome["status"], 0) + 1
            _METRIC_ITEM.labels(status=outcome["status"]).inc()
            _record_item(batch_id, repo_key, number, status=outcome["status"],
                         reason=outcome.get("reason", ""),
                         event_seq=outcome.get("event_seq", 0),
                         detail=outcome.get("detail", ""))
        _finish_batch(batch_id, repo_key, status="completed", counts=counts)
        _METRIC_BATCH.labels(status="completed").inc()
        log.info(f"issue backfill: batch={batch_id} repo={repo_key} done {counts}")
    except Exception as e:  # noqa: BLE001 - 兜底收口，释放批次锁
        log.warning(f"issue backfill: batch={batch_id} repo={repo_key} crashed: {e}")
        try:
            _finish_batch(batch_id, repo_key, status="failed", counts=counts,
                          error=f"batch_crashed: {e}")
            _METRIC_BATCH.labels(status="failed").inc()
        except Exception as _fe:  # noqa: BLE001
            log.warning(f"issue backfill: finish failed batch={batch_id}: {_fe}")


def enqueue_hosting_backfill(repo_key: str) -> bool:
    """托管完成钩子入口：后台异步入队；失败仅告警，不影响托管主流程。"""
    try:
        start_backfill(repo_key, trigger="hosting", run_async=True)
        return True
    except Exception as e:  # noqa: BLE001 - 托管成功不因回填入队失败而回滚
        log.warning(f"issue backfill: enqueue after hosting failed repo={repo_key}: {e}")
        return False