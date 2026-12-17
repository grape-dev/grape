"""Issue #4471：「已派发/排队但未被认领」段落的超时信号扫描（无 DDL，只写诊断标记）。

事故事实：88-sandbox 上 coding 任务创建后排队 65.9 分钟，同一 runtime 空闲 63.1 分钟、
后建任务先跑；900s 硬超时与 600s 无会话超时**都没有触发**，事件层 status 恒 running、
零进展信号。根因是既有两条超时口径的候选集只覆盖「已认领」任务
（``pool_engine_ids!=''`` 且走 claim 后路径），「已派发未认领 / 已认领未建会话」两段
既不判死、也无任何可观测信号。

本模块补齐该盲区（与 Issue #3635 的判死策略本体解耦）：

* 候选集：``status IN ('queued','dispatched')`` 且 ``started_at`` 为空（尚未真正启动）；
* ``waiting_claim``（queued 未认领）超 ``WAITING_CLAIM_TIMEOUT_SECONDS``（默认 900s）；
  ``claimed_no_session``（dispatched 但 ``runtime_session_id`` 空）超
  ``WAITING_CLAIM_NO_SESSION_TIMEOUT_SECONDS``（默认 600s）；
* 同会话（``issue_session_id``，为空时回退 ``agent_session_id``）已有 dispatched/running
  兄弟占槽 → ``serial_session``，按 #3635 属合法串行等待：**只留痕，不告警、不判死**；
* 默认**只告警不判死**：一条 WARN + 指标 ``grape_task_waiting_claim_total`` +1，
  幂等标记写 ``agent_tasks.errors``（``waiting_claim_signal_at=``，每任务每阶段一次）；
  ``WAITING_CLAIM_FAIL_ENABLED=1`` 才收敛为 failed（与 #3635 判死开关解耦）。

阈值与阶段口径收敛在 ``queue_timeline.classify_waiting_phase``（单一来源），
本模块只做扫描、幂等落痕与（可选）收敛。
"""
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
#: 200 是保守初值 <undecided: 需要「单轮 db_lock 持有期随候选行数(200/500/1000)
#: 实测」定值>（复审 F1/B2 五源口径；参照 service.py 单任务 0.4~0.8s / 看门狗 5s
#: 预算, 本扫描单行为轻量读, 但无实测不声称对应）。env 可覆盖。
DEFAULT_SWEEP_LIMIT = 200

#: 空闲引擎判定阈值（``idle_runtimes`` / ``waiting_while_idle`` 的「空闲多久算 idle``）。
#: 与 900s/600s 同一批数值：同取 #3635/#5360 的 900s 量级；env 可覆盖。
DEFAULT_IDLE_THRESHOLD_SECONDS = 900

#: queue-triage 分页默认/上限（路由层与本原语共用同一控制点）。
#: 保守初值 <undecided: 需要「可见等待任务规模分布 + 面板 p95 查询预算(100/500 行)
#: 实测」定值>（复审 F1/B2 五源口径；同 docs/issue-4471/spec.md 待决策清单）。
TRIAGE_LIMIT_DEFAULT = 100
TRIAGE_LIMIT_MAX = 500

#: 路由层可见仓库截断上界（`keys[:cap]`）。与 overview rollup 考虑范围(<=200)同量级
#: 的保守初值 <undecided: 需要「可见仓库数量分布 p95 实测」定值>；截断对调用方
#: 显式可见（响应回显 repo_keys_truncated, 见路由层）。
REPO_KEYS_CAP = 200

SIGNAL_MARKER = "waiting_claim_signal_at="
SERIAL_MARKER = "waiting_serialized_session="

#: 候选 SQL 的「无既有留痕」谓词: 已出过信号或已判串行的行不再进扫描候选集
#: (占满 LIMIT 窗口会让更新的等待任务饿死, 见扫描循环内注释)。errors 为 NULL/空
#: 的行通过 COALESCE 兜成空串后不命中两个 marker, 双后端通用。
SIGNAL_MARKER_COND = (
    "COALESCE(errors,'') NOT LIKE '%" + SIGNAL_MARKER + "%'"
    " AND COALESCE(errors,'') NOT LIKE '%" + SERIAL_MARKER + "%'"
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
    except Exception:  # noqa: BLE001 - 脏 env 回落默认值
        return default
    return value if value > 0 else default


def sweep_enabled() -> bool:
    """扫描开关（默认开；只告警不判死，因此默认开启无杀死风险）。"""
    return _env_flag("WAITING_CLAIM_SWEEP", True)


def sweep_limit() -> int:
    """单轮候选行数上限（env ``WAITING_CLAIM_SWEEP_LIMIT``，默认 200）。"""
    return _env_int("WAITING_CLAIM_SWEEP_LIMIT", DEFAULT_SWEEP_LIMIT)


def fail_enabled() -> bool:
    """判死开关（**默认关**，与 #3635 判死策略本体解耦）。"""
    return _env_flag("WAITING_CLAIM_FAIL_ENABLED", False)


def thresholds() -> tuple[int, int, int]:
    """(waiting_claim 阈值, claimed_no_session 阈值, 扫描下限秒)。"""
    return (
        _env_int("WAITING_CLAIM_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS),
        _env_int("WAITING_CLAIM_NO_SESSION_TIMEOUT_SECONDS",
                 DEFAULT_NO_SESSION_TIMEOUT_SECONDS),
        _env_int("WAITING_CLAIM_MIN_AGE_SECONDS", DEFAULT_MIN_AGE_SECONDS),
    )


def idle_threshold_seconds() -> int:
    """空闲引擎判定阈值（queue_triage 的 idle_runtimes/waiting_while_idle 用）。"""
    return _env_int("WAITING_CLAIM_IDLE_THRESHOLD_SECONDS",
                    DEFAULT_IDLE_THRESHOLD_SECONDS)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _append_diag(errors_text: str, note: str) -> str:
    """复用 queue_starve 的有界诊断追加（JSON list / 纯文本两种历史形态都保形）。"""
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
    try:
        cursor.execute(f"SELECT {column} FROM {table} WHERE 1=0")
        return True
    except Exception:  # noqa: BLE001 - 旧库/精简 schema 缺列按缺失处理
        return False


def serial_holder(cursor, task_id: str) -> str | None:
    """同会话已有 dispatched/running 兄弟 → 返回其 task id（占槽者）。

    判据单一来源 = ``service._session_serial_holder``：任务 ``issue_session_id`` 非空时
    只比它，为空时比 ``agent_session_id``（两支互斥，与 claim SQL 同一把尺子）。公开供
    告警求值（``runtime.public.alerts_task_waiting_claim``）与面板原语
    （``runtime.public.queue_triage``）复用：sweeper 判为串行豁免的任务，告警/面板不得
    再以 ``created_at`` 旧口径误报（Issue #4471 QA Critical）。

    返回 ``""`` = 无兄弟；``None`` = 查询异常，调用方本轮必须跳过该任务——
    fail-closed 于误报：瞬时 DB 错误既不能把合法串行等待告警/判死，也不能让告警侧
    把它计成越界（基线 ``_session_serial_holder`` 同一契约）。
    """
    from src.domains.runtime.engine.service import _session_serial_holder
    return _session_serial_holder(cursor, task_id)


def _holder_changed(errors_text: str, holder: str) -> bool:
    """占槽者是否相对上次留痕发生变化（或从未留痕）——决定是否值得再写一轮。

    只认**最新一条** SERIAL 留痕里的 holder：历史轮次的旧 holder 名会一直残留在
    errors 文本里，全文包含匹配会把「已换人」误判成「未变化」。
    """
    marker = SERIAL_MARKER
    idx = errors_text.rfind(marker)
    if idx < 0:
        return True
    tail = errors_text[idx + len(marker):]
    end = len(tail)
    for sep in ("，", "（", "；", ";", "("):
        _e = tail.find(sep)
        if _e >= 0:
            end = min(end, _e)
    return tail[:end].strip() != str(holder)


def _mark_serial(cursor, task_id: str, holder: str, commit=None,
                 reset_baseline: bool = True,
                 holder_changed: bool = True) -> bool:
    """同会话串行占槽留痕（不改状态、不发信号、不告警）。幂等。

    ``reset_baseline=True`` 时把 queued 任务的 ``serial_wait_since`` 刷新到当前时刻，
    与 service ``_mark_waiting_serialized_session`` 的 #3635 口径一致：兄弟终态后
    **重新计时**，避免「合法串行等待数小时后兄弟一结束就立刻误报 900s 越界」。

    ``holder_changed=False``（同一占槽者的后续扫描轮）时跳过基线刷新——每轮无条件
    UPDATE 是纯写放大（CS4-02）：重新计时的语义只需要「基线不早于 holder 存在的
    时间」，holder 未变时基线仍有效。
    """
    if not holder_changed:
        return False
    _now = _now_iso()
    try:
        row = cursor.execute(
            "SELECT errors FROM agent_tasks WHERE id=? AND status IN ('queued','dispatched')",
            (task_id,)).fetchone()
    except Exception as e:  # noqa: BLE001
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
        if reset_baseline:
            _refresh_serial_baseline(cursor, task_id, _now, commit=None)
        _commit_cursor_scope(cursor, commit)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning(f"waiting_claim: serial mark failed for {task_id}: {e}")
        return False


def _refresh_serial_baseline(cursor, task_id: str, now_iso: str, commit=None) -> bool:
    """queued 任务的 900s 计时基线刷新到 ``now_iso``（#3635 兄弟终态后重新计时）。"""
    try:
        cursor.execute(
            "UPDATE agent_tasks SET serial_wait_since=? WHERE id=? AND status='queued'",
            (now_iso, task_id))
        if cursor.rowcount <= 0:
            return False
        if commit is not None:
            _commit_cursor_scope(cursor, commit)
        return True
    except Exception as e:  # noqa: BLE001 - 旧库缺列时跳过（基线回落 created_at）
        log.debug(f"waiting_claim: serial baseline refresh skipped for {task_id}: {e}")
        return False


def _already_signaled(errors_text: str, phase: str) -> bool:
    return f"{SIGNAL_MARKER}{phase}" in (errors_text or "")


def _record_metric(phase: str, agent_type: str, repo_key: str) -> None:
    try:
        from src.domains.insight import observability as _obs
        _obs.record_task_waiting_claim(phase, agent_type, repo_key)
    except Exception as e:  # noqa: BLE001 - 埋点绝不拖垮扫描
        log.debug(f"waiting_claim: metric record skipped: {e}")


def signal_text(*, phase: str, waited_seconds: int, timeout_seconds: int,
                runtime_id: int, task_id: str) -> str:
    """人话 + key=value（可直接 SQL/日志检索）。"""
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
    """判死开关打开时把 queued/dispatched 等待任务收敛为 failed + 事件终态（幂等）。"""
    _now = _now_iso()
    try:
        row = cursor.execute("SELECT errors, event_seq FROM agent_tasks WHERE id=?",
                             (task_id,)).fetchone()
    except Exception:  # noqa: BLE001
        row = None
    errors = (row[0] or "") if row else ""
    event_seq = row[1] if row else 0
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
            except Exception as _ce:  # noqa: BLE001 - 事件收敛失败不回滚任务终态
                log.warning(f"waiting_claim: cascade event {event_seq} for {task_id} "
                            f"failed: {_ce}")
        _commit_cursor_scope(cursor, commit)
        log.warning(f"waiting_claim: task {task_id} -> failed: {text}")
        return True
    except Exception as e:  # noqa: BLE001
        log.warning(f"waiting_claim: converge task {task_id} failed: {e}")
        return False


def probe_waiting_claim(cursor, *, task_id: str, status: str, created_at: str,
                        serial_wait_since: str = "", started_at: str = "",
                        runtime_session_id: str = "",
                        runtime_id: int = 0, now: float | None = None,
                        timeout_seconds: int | None = None,
                        no_session_timeout_seconds: int | None = None) -> dict:
    """单任务等待阶段探测（纯读；供 sweeper 与测试共用）。

    占槽判定不可得（``serial_holder`` 返回 None）时 ``phase``/``breached`` 置空：
    本轮不判该任务，而不是把它当成「无兄弟占槽」报越界。
    """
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


def sweep_waiting_claim_once(*, cursor_factory=None, commit=None,
                             task_ids: list[str] | None = None,
                             now: float | None = None,
                             timeout_seconds: int | None = None,
                             no_session_timeout_seconds: int | None = None,
                             min_age_seconds: int | None = None,
                             fail_enabled_override: bool | None = None) -> int:
    """扫描一轮「未认领 / 已认领未建会话」等待任务，返回本轮**新发出的信号数**。

    - 默认只告警：WARN + 指标 + errors 幂等标记；返回信号条数。
    - ``WAITING_CLAIM_FAIL_ENABLED=1`` 时收敛为 failed（返回值仍只计信号数）。
    - 同会话串行占槽只留痕（``waiting_serialized_session=``），不计信号、不判死。
    """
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
            # LIMIT 封顶单轮候选行数（无独立 DSN 时整轮持 db_lock, 见模块头注释）。
            # 排除已出过信号/已留痕的行: 它们本轮无事可做, 留在候选集只会占满 LIMIT
            # 窗口让更新的等待任务饿死。排除后 LIMIT 内全部是「待判定」行, 每轮进度
            # 有保证; ORDER BY created_at 让最老任务优先。
            sql = ("SELECT id, status, created_at, " + serial_sel + ", started_at, "
                   "runtime_session_id, agent_type, repo_key, "
                   "runtime_id, event_seq, errors FROM agent_tasks "
                   "WHERE status IN ('queued','dispatched') "
                   "AND (started_at IS NULL OR started_at='') "
                   "AND (" + SIGNAL_MARKER_COND + ") ")
            params: tuple = ()
            if ids:
                sql += f" AND id IN ({','.join('?' * len(ids))})"
                params = tuple(ids)
            sql += " ORDER BY created_at LIMIT " + str(sweep_limit())
            try:
                rows = c.execute(sql, params).fetchall()
            except Exception as e:  # noqa: BLE001
                log.warning(f"waiting_claim: scan failed: {e}")
                return 0
            for (tid, status, created_at, serial_wait_since, started_at,
                 runtime_session_id, agent_type, repo_key,
                 runtime_id, event_seq, errors) in (rows or []):
                baseline = queue_baseline_epoch(created_at, serial_wait_since)
                if baseline is None:
                    continue
                waited = int(round(max(0.0, _now - baseline)))
                if waited < _min_age:
                    continue
                holder = serial_holder(c, tid)
                if holder is None:
                    # 占槽判定不可得（瞬时 DB 错误）：本轮既不告警也不判死，下一轮重试。
                    continue
                phase, breached = classify_waiting_phase(
                    status=status, task_started_at=started_at,
                    runtime_session_id=runtime_session_id, waited_seconds=waited,
                    wait_timeout_seconds=_t, no_session_timeout_seconds=_ns,
                    serialized=bool(holder))
                if phase == PHASE_SERIAL_SESSION:
                    # CS4-02 写放大治理：只在该轮「首次留痕」或「占槽者变化」时落库,
                    # 同一 holder 的后续轮次跳过 UPDATE(此前每轮都刷 serial_wait_since,
                    # 长串行任务 × 扫描轮次 = 无界重复写, 且全部发生在 db_lock 持有期内)。
                    _mark_serial(c, tid, holder, commit=commit,
                                 holder_changed=_holder_changed(errors or "", holder))
                    continue
                if not breached or phase not in (PHASE_WAITING_CLAIM, PHASE_CLAIMED_NO_SESSION):
                    continue
                if _already_signaled(errors or "", phase):
                    continue
                _thr = _ns if phase == PHASE_CLAIMED_NO_SESSION else _t
                text = signal_text(phase=phase, waited_seconds=waited,
                                   timeout_seconds=_thr,
                                   runtime_id=int(runtime_id or 0), task_id=tid)
                _note = (f"{SIGNAL_MARKER}{phase} at={_now_iso()} "
                         f"waited_seconds={waited} timeout_seconds={_thr} "
                         f"runtime_id={int(runtime_id or 0)}（Issue #4471 {phase}）")
                log.warning(f"waiting_claim: repo_key={repo_key or '-'} "
                            f"agent_type={agent_type or '-'} task={tid} {_note}")
                if _do_fail:
                    if _converge_waiting_task(c, task_id=tid, text=text,
                                              diag=_note, commit=commit):
                        # 指标自增放在幂等标记/状态收敛成功之后：失败重试的下一轮
                        # 不得先把指标多计一次（Issue #4471 复审 F3）。
                        _record_metric(phase, agent_type or "", repo_key or "")
                        signals += 1
                    continue
                # 只告警：把幂等标记写进 errors（失败即视为未发出，下一轮重试）
                new_errors = _append_diag(errors or "", _note)
                try:
                    c.execute(
                        "UPDATE agent_tasks SET errors=? WHERE id=? "
                        "AND status IN ('queued','dispatched')",
                        (new_errors[:_MAX_ERRORS_TEXT], tid))
                    if c.rowcount <= 0:
                        continue
                    _commit_cursor_scope(c, commit)
                    # 标记落库成功后才记指标，避免写失败后下一轮重试重复自增。
                    _record_metric(phase, agent_type or "", repo_key or "")
                    signals += 1
                except Exception as e:  # noqa: BLE001
                    log.warning(f"waiting_claim: signal marker write failed for {tid}: {e}")
    except Exception as e:  # noqa: BLE001
        log.warning(f"waiting_claim: sweep failed: {e}")
    return signals