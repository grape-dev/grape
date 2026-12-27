from __future__ import annotations

import contextlib
import os
import time
from datetime import datetime, timezone

from src.kernel.config import log
from src.domains.runtime.engine.queue_timeline import (
    PHASE_CLAIMED_NO_SESSION,
    PHASE_SERIAL_SESSION,
    PHASE_WAITING_CLAIM,
    DEFAULT_NO_SESSION_TIMEOUT_SECONDS,
    DEFAULT_WAIT_TIMEOUT_SECONDS as DEFAULT_TIMEOUT_SECONDS,
    classify_waiting_phase,
    queue_baseline_epoch,
)

DEFAULT_MIN_AGE_SECONDS = 120

#: 单轮候选行数上限。无独立 DSN 的部署形态下整轮扫描持 ``db_lock``（见
#: ``cleanup._sweep_cursor``），队列堆积时无上限会让持锁时长随队列深度线性爬升、
#: 挤压同一把锁上的认领路径。上限封顶单轮持锁，超出部分下一轮再扫（oldest 优先）。
#: Issue #7231 R3 实测（SQLite 单库，单轮含逐行占槽读 + 幂等标记写，7 轮）：
#: 候选 200/500/1000 的 p95 持锁 ≈76/98/80ms，随行数近似线性（约 0.06~0.1ms/行）；
#: 取 500 在 5s 看门狗预算内留足余量（实测 p95 < 100ms），1000 未显著更差但按
#: 「更小单轮持锁」保守取 500。env 可覆盖。
DEFAULT_SWEEP_LIMIT = 500

DEFAULT_IDLE_THRESHOLD_SECONDS = 900

#: queue-triage 分页默认/上限（路由层与本原语共用同一控制点）。
#: Issue #7231 R1 实测（SQLite 单库，批量取占槽兄弟/首条消息后，7 轮）：
#: 等待 100/500 行时 p95 ≈6/18ms，单次查询往返次数恒为 8（不再随行数增长）。
#: 默认 100 覆盖常见面板，上限 500 仍在查询预算内。env/显式参数可覆盖。
TRIAGE_LIMIT_DEFAULT = 100
TRIAGE_LIMIT_MAX = 500

#: 路由层可见仓库截断上界（`keys[:cap]`）。与 overview rollup 考虑范围(<=200)同量级。
#: Issue #7231 实测（SQLite 单库）：空队列下 repo_keys 200 → queue-triage p95 ≈13ms，
#: 500 → ≈58ms（IN 列表与可见性解析成本随仓库数增长）。取 200 守住面板 p95 预算；
#: 截断对调用方显式可见（响应回显 repo_keys_truncated，见路由层）。
REPO_KEYS_CAP = 200

SIGNAL_MARKER = "waiting_claim_signal_at="
SERIAL_MARKER = "waiting_serialized_session="

UNMARKED_ROWS_COND = (
    "INSTR(COALESCE(errors,''), '" + SIGNAL_MARKER + "') = 0"
    " AND INSTR(COALESCE(errors,''), '" + SERIAL_MARKER + "') = 0"
)
_MAX_ERRORS_TEXT = 8000


def _env_flag(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "off", "no")


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(float(raw))
    except Exception:
        return default
    return value if value > 0 else default


def sweep_enabled() -> bool:
    return _env_flag("WAITING_CLAIM_SWEEP", True)


def sweep_limit() -> int:
    return _env_int("WAITING_CLAIM_SWEEP_LIMIT", DEFAULT_SWEEP_LIMIT)


def fail_enabled() -> bool:
    return _env_flag("WAITING_CLAIM_FAIL_ENABLED", False)


def thresholds() -> tuple[int, int, int]:
    return (
        _env_int("WAITING_CLAIM_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS),
        _env_int("WAITING_CLAIM_NO_SESSION_TIMEOUT_SECONDS",
                 DEFAULT_NO_SESSION_TIMEOUT_SECONDS),
        _env_int("WAITING_CLAIM_MIN_AGE_SECONDS", DEFAULT_MIN_AGE_SECONDS),
    )


def idle_threshold_seconds() -> int:
    return _env_int("WAITING_CLAIM_IDLE_THRESHOLD_SECONDS",
                    DEFAULT_IDLE_THRESHOLD_SECONDS)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _append_diag(errors_text: str, note: str) -> str:
    from src.domains.runtime.engine.queue_starve import append_diag
    return append_diag(errors_text, note)


@contextlib.contextmanager
def _default_cursor_factory():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        yield db.cursor()


def _commit_cursor_scope(cursor, commit=None) -> None:
    from src.domains.runtime.engine.queue_starve import _commit_cursor_scope as _commit
    _commit(cursor, commit)


def _has_column(cursor, table: str, column: str) -> bool:
    """列存在探测，复用 ``runtime.public._table_has_column`` 的后端无关实现。

    ``SELECT {column} FROM {table} WHERE 1=0`` 在 PostgreSQL 中止型后端下缺列会中止
    当前事务，污染同轮后续写；``_table_has_column`` 只读 ``SELECT * ... LIMIT 0`` 的
    描述符、不触发列错误。查询失败按缺列处理，不阻断本轮扫描。
    """
    from src.domains.runtime.public import _table_has_column
    try:
        cursor.execute(f"SELECT {column} FROM {table} WHERE 1=0")
        return True
    except Exception:
        try:
            return bool(_table_has_column(cursor, table, column))
        except Exception:  # noqa: BLE001 - 元数据查询失败按缺列处理
            return False


def serial_holder(cursor, task_id: str) -> str | None:
    from src.domains.runtime.engine.service import _session_serial_holder
    return _session_serial_holder(cursor, task_id)


def serial_holders(cursor, task_ids) -> dict[str, str] | None:
    """批量版 ``serial_holder``：一次 ``IN`` 取数算出每个任务的占槽兄弟。

    Issue #7231 R1：面板/告警要逐行判定上千等待任务，逐行 ``serial_holder``（含一次
    任务行查询 + 一次自连接）在独立 DSN 形态下是千级跨主机往返。这里把「任务会话标识」
    与「同会话 dispatched/running 兄弟」各用一条查询取回，内存按
    ``issue_session_id``（优先）/``agent_session_id``（回退）归并，判定口径与
    ``_session_serial_holder`` 一致（最老兄弟优先、排除自身）。

    返回 ``{task_id: holder_id}``（无兄弟为 ``""``）；查询异常返回 ``None``——调用方
    本轮须整体跳过（fail-closed，瞬时 DB 错误不能把合法串行等待报成越界）。
    """
    _ids = [str(i) for i in (task_ids or []) if str(i or "").strip()]
    if not _ids:
        return {}
    try:
        _ph = ",".join("?" * len(_ids))
        rows = cursor.execute(
            "SELECT id, issue_session_id, agent_session_id FROM agent_tasks "
            "WHERE id IN (" + _ph + ")", tuple(_ids)).fetchall()
        sessions: dict[str, tuple[str, str]] = {}
        for r in (rows or []):
            sessions[str(r[0])] = (r[1] or "", r[2] or "")
        issue_keys = sorted({s[0] for s in sessions.values() if s[0]})
        agent_keys = sorted({s[1] for s in sessions.values() if s[1]})
        by_issue: dict[str, list[str]] = {}
        by_agent: dict[str, list[str]] = {}
        if issue_keys or agent_keys:
            clauses: list[str] = []
            params: list = []
            if issue_keys:
                clauses.append("issue_session_id IN (" + ",".join("?" * len(issue_keys)) + ")")
                params.extend(issue_keys)
            if agent_keys:
                clauses.append("agent_session_id IN (" + ",".join("?" * len(agent_keys)) + ")")
                params.extend(agent_keys)
            holder_rows = cursor.execute(
                "SELECT id, issue_session_id, agent_session_id FROM agent_tasks "
                "WHERE status IN ('dispatched','running') AND (" + " OR ".join(clauses) + ") "
                "ORDER BY created_at ASC, id ASC", tuple(params)).fetchall()
            _issue_set, _agent_set = set(issue_keys), set(agent_keys)
            for r in (holder_rows or []):
                hid, isid, asid = str(r[0]), (r[1] or ""), (r[2] or "")
                if isid in _issue_set:
                    by_issue.setdefault(isid, []).append(hid)
                if asid in _agent_set:
                    by_agent.setdefault(asid, []).append(hid)
        out: dict[str, str] = {}
        for tid in _ids:
            isid, asid = sessions.get(tid, ("", ""))
            if isid:
                cand = by_issue.get(isid, [])
            elif asid:
                cand = by_agent.get(asid, [])
            else:
                cand = []
            out[tid] = next((hid for hid in cand if hid != tid), "")
        return out
    except Exception as e:  # noqa: BLE001
        log.warning(f"waiting_claim: batch serial holder failed: {e}")
        return None


def _mark_serial(cursor, task_id: str, holder: str, commit=None) -> bool:
    _now = _now_iso()
    try:
        row = cursor.execute(
            "SELECT errors FROM agent_tasks WHERE id=? AND status IN ('queued','dispatched')",
            (task_id,)).fetchone()
    except Exception as e:
        log.warning(f"waiting_claim: serial-mark read failed for {task_id}: {e}")
        return False
    if not row:
        return False
    errors = row[0] or ""
    _note = (f"{SERIAL_MARKER}{holder}（同会话已有 dispatched/running 兄弟占槽，"
             f"排队/等待合法，兄弟终态后重新计时；Issue #4471/#3635）")
    new = _append_diag(errors, _note)
    try:
        cursor.execute(
            "UPDATE agent_tasks SET errors=? WHERE id=? AND status IN ('queued','dispatched')",
            (new[:_MAX_ERRORS_TEXT], task_id))
        if cursor.rowcount <= 0:
            return False
        _refresh_serial_baseline(cursor, task_id, _now, commit=None)
        _commit_cursor_scope(cursor, commit)
        return True
    except Exception as e:
        log.warning(f"waiting_claim: serial mark failed for {task_id}: {e}")
        return False


def _refresh_serial_baseline(cursor, task_id: str, now_iso: str, commit=None) -> bool:
    try:
        cursor.execute(
            "UPDATE agent_tasks SET serial_wait_since=? WHERE id=? AND status='queued'",
            (now_iso, task_id))
        if cursor.rowcount <= 0:
            return False
        if commit is not None:
            _commit_cursor_scope(cursor, commit)
        return True
    except Exception as e:
        log.debug(f"waiting_claim: serial baseline refresh skipped for {task_id}: {e}")
        return False


def _record_metric(phase: str, agent_type: str, repo_key: str) -> None:
    try:
        from src.domains.insight import observability as _obs
        _obs.record_task_waiting_claim(phase, agent_type, repo_key)
    except Exception as e:
        log.debug(f"waiting_claim: metric record skipped: {e}")


def signal_text(*, phase: str, waited_seconds: int, timeout_seconds: int,
                runtime_id: int, task_id: str) -> str:
    if phase == PHASE_CLAIMED_NO_SESSION:
        human = (f"任务已认领但 {waited_seconds}s 仍未建立执行会话"
                 f"（阈值 {timeout_seconds}s，引擎 id={runtime_id}）")
    else:
        human = (f"任务派发后 {waited_seconds}s 仍未被任何引擎认领"
                 f"（阈值 {timeout_seconds}s，绑定引擎 id={runtime_id or '-'}）")
    return (f"{human}：排队/认领段存在超时盲区，已产出等待信号"
            f"（phase={phase} waited_seconds={waited_seconds} "
            f"timeout_seconds={timeout_seconds} runtime_id={runtime_id} task={task_id}，"
            f"Issue #4471）")


def _converge_waiting_task(cursor, *, task_id: str, text: str, diag: str,
                          commit=None) -> bool:
    _now = _now_iso()
    try:
        row = cursor.execute("SELECT errors, event_seq FROM agent_tasks WHERE id=?",
                             (task_id,)).fetchone()
    except Exception as e:  # noqa: BLE001
        # 读失败放弃本轮：空默认会让下面的 UPDATE 写出 event_seq=0 的 failed 终态，
        # 跳过事件终态级联，制造任务 failed / 事件仍 running 的错位。下一轮重试。
        log.warning(f"waiting_claim: converge read failed for {task_id}, abandon round: {e}")
        return False
    if not row:
        return False
    errors = row[0] or ""
    event_seq = row[1] if row[1] is not None else 0
    new_errors = _append_diag(errors, diag)
    try:
        cursor.execute(
            "UPDATE agent_tasks SET status='failed', result_text=?, errors=?, "
            "completed_at=?, stream_ended=1, exit_code=COALESCE(exit_code, 1) "
            "WHERE id=? AND status IN ('queued','dispatched')",
            (text, new_errors[:_MAX_ERRORS_TEXT], _now, task_id))
        if cursor.rowcount <= 0:
            return False
        if event_seq:
            try:
                from src.domains.runtime.engine.service import _cascade_event_terminal
                _cascade_event_terminal(
                    cursor, event_seq, "failed", exit_code=1,
                    task_status="failed", task_result_text=text, task_id=task_id)
            except Exception as _ce:
                log.warning(f"waiting_claim: cascade event {event_seq} for {task_id} "
                            f"failed: {_ce}")
        _commit_cursor_scope(cursor, commit)
        log.warning(f"waiting_claim: task {task_id} -> failed: {text}")
        return True
    except Exception as e:
        log.warning(f"waiting_claim: converge task {task_id} failed: {e}")
        return False


def probe_waiting_claim(cursor, *, task_id: str, status: str, created_at: str,
                        serial_wait_since: str = "", started_at: str = "",
                        runtime_session_id: str = "",
                        runtime_id: int = 0, now: float | None = None,
                        timeout_seconds: int | None = None,
                        no_session_timeout_seconds: int | None = None) -> dict:
    _t, _ns, _ = thresholds()
    _t = _t if timeout_seconds is None else int(timeout_seconds)
    _ns = _ns if no_session_timeout_seconds is None else int(no_session_timeout_seconds)
    _now = time.time() if now is None else float(now)
    baseline = queue_baseline_epoch(created_at, serial_wait_since)
    waited = None if baseline is None else int(round(max(0.0, _now - baseline)))
    holder = serial_holder(cursor, task_id)
    if holder is None:
        return {
            "task_id": task_id,
            "phase": None,
            "waited_seconds": waited,
            "serial_holder": None,
            "breached": False,
            "threshold_seconds": None,
        }
    phase, breached = classify_waiting_phase(
        status=status, task_started_at=started_at,
        runtime_session_id=runtime_session_id, waited_seconds=waited,
        wait_timeout_seconds=_t, no_session_timeout_seconds=_ns,
        serialized=bool(holder))
    return {
        "task_id": task_id,
        "phase": phase,
        "waited_seconds": waited,
        "serial_holder": holder,
        "breached": breached,
        "threshold_seconds": (_ns if phase == PHASE_CLAIMED_NO_SESSION else _t),
    }


def _process_one_waiting_task(cursor, row, *, now: float, timeout_seconds: int,
                              no_session_timeout_seconds: int, min_age_seconds: int,
                              do_fail: bool, commit=None) -> int:
    """处理单条等待任务：留痕/告警/（可选）判死；返回本轮新发出的信号数（0/1）。

    ``sweep_waiting_claim_once`` 的循环体收敛在此，卫语句单层返回，便于逐任务复核。
    """
    (tid, status, created_at, serial_wait_since, started_at,
     runtime_session_id, agent_type, repo_key,
     runtime_id, event_seq, errors) = row
    baseline = queue_baseline_epoch(created_at, serial_wait_since)
    if baseline is None or int(round(max(0.0, now - baseline))) < min_age_seconds:
        return 0
    waited = int(round(max(0.0, now - baseline)))
    holder = serial_holder(cursor, tid)
    if holder is None:
        # 占槽判定不可得（瞬时 DB 错误）：本轮既不告警也不判死，下一轮重试。
        return 0
    phase, breached = classify_waiting_phase(
        status=status, task_started_at=started_at,
        runtime_session_id=runtime_session_id, waited_seconds=waited,
        wait_timeout_seconds=timeout_seconds,
        no_session_timeout_seconds=no_session_timeout_seconds,
        serialized=bool(holder))
    if phase == PHASE_SERIAL_SESSION:
        # 首次留痕: 候选集已排除带 marker 的行, 后续轮次零重复读+写
        # (CS4-02 写放大治理, 见 _mark_serial docstring)。
        _mark_serial(cursor, tid, holder, commit=commit)
        return 0
    if not breached or phase not in (PHASE_WAITING_CLAIM, PHASE_CLAIMED_NO_SESSION):
        return 0
    _thr = no_session_timeout_seconds if phase == PHASE_CLAIMED_NO_SESSION else timeout_seconds
    text = signal_text(phase=phase, waited_seconds=waited, timeout_seconds=_thr,
                       runtime_id=int(runtime_id or 0), task_id=tid)
    _note = (f"{SIGNAL_MARKER}{phase} at={_now_iso()} "
             f"waited_seconds={waited} timeout_seconds={_thr} "
             f"runtime_id={int(runtime_id or 0)}（Issue #4471 {phase}）")
    log.warning(f"waiting_claim: repo_key={repo_key or '-'} "
                f"agent_type={agent_type or '-'} task={tid} {_note}")
    if do_fail:
        if not _converge_waiting_task(cursor, task_id=tid, text=text,
                                      diag=_note, commit=commit):
            return 0
        # 指标自增放在幂等标记/状态收敛成功之后：失败重试的下一轮
        # 不得先把指标多计一次（Issue #4471 复审 F3）。
        _record_metric(phase, agent_type or "", repo_key or "")
        return 1
    # 只告警：把幂等标记写进 errors（失败即视为未发出，下一轮重试）
    new_errors = _append_diag(errors or "", _note)
    try:
        cursor.execute(
            "UPDATE agent_tasks SET errors=? WHERE id=? "
            "AND status IN ('queued','dispatched')",
            (new_errors[:_MAX_ERRORS_TEXT], tid))
        if cursor.rowcount <= 0:
            return 0
        _commit_cursor_scope(cursor, commit)
        # 标记落库成功后才记指标，避免写失败后下一轮重试重复自增。
        _record_metric(phase, agent_type or "", repo_key or "")
        return 1
    except Exception as e:  # noqa: BLE001
        log.warning(f"waiting_claim: signal marker write failed for {tid}: {e}")
        return 0


def sweep_waiting_claim_once(*, cursor_factory=None, commit=None,
                             task_ids: list[str] | None = None,
                             now: float | None = None,
                             timeout_seconds: int | None = None,
                             no_session_timeout_seconds: int | None = None,
                             min_age_seconds: int | None = None,
                             fail_enabled_override: bool | None = None) -> int:
    if not sweep_enabled():
        return 0
    _t, _ns, _min_age = thresholds()
    _t = _t if timeout_seconds is None else int(timeout_seconds)
    _ns = _ns if no_session_timeout_seconds is None else int(no_session_timeout_seconds)
    _min_age = _min_age if min_age_seconds is None else int(min_age_seconds)
    _do_fail = fail_enabled() if fail_enabled_override is None else bool(fail_enabled_override)
    _now = time.time() if now is None else float(now)
    factory = cursor_factory or _default_cursor_factory
    ids = [str(i) for i in (task_ids or []) if str(i or "").strip()]
    signals = 0
    try:
        with factory() as c:
            cols = _has_column(c, "agent_tasks", "serial_wait_since")
            serial_sel = "serial_wait_since" if cols else "''"
            sql = ("SELECT id, status, created_at, " + serial_sel + ", started_at, "
                   "runtime_session_id, agent_type, repo_key, "
                   "runtime_id, event_seq, errors FROM agent_tasks "
                   "WHERE status IN ('queued','dispatched') "
                   "AND (started_at IS NULL OR started_at='') "
                   "AND (" + UNMARKED_ROWS_COND + ") ")
            params: tuple = ()
            if ids:
                sql += f" AND id IN ({','.join('?' * len(ids))})"
                params = tuple(ids)
            sql += " ORDER BY created_at LIMIT " + str(sweep_limit())
            try:
                rows = c.execute(sql, params).fetchall()
            except Exception as e:
                log.warning(f"waiting_claim: scan failed: {e}")
                return 0
            for row in (rows or []):
                signals += _process_one_waiting_task(
                    c, row, now=_now, timeout_seconds=_t,
                    no_session_timeout_seconds=_ns, min_age_seconds=_min_age,
                    do_fail=_do_fail, commit=commit)
    except Exception as e:  # noqa: BLE001
        log.warning(f"waiting_claim: sweep failed: {e}")
    return signals