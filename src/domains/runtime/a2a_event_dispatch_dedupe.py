"""A2A 事件派发幂等（Issue #7179）。

``issue_comment`` 轮已有 ``(repo, issue, comment)`` 去重键，a2a_event 轮需要
``(repo, pr, head_sha)`` 维度的派发权收敛：同一复审诉求并发到达多个副本时，
只允许一个派发会话建任务。

本模块把派发权收敛到一张台账：

- 有 PR 号与 head 时，键 = ``(repo_key, pr, head_sha, agent, round)``；
- 无 head 锚点（issue 级）时回落到事件 ``seq`` 键——同一事件重派折叠，
  不同事件不互相吞掉；
- 命中在途/已终态返回已有事件 seq；绑定事件已 failed/cancelled/superseded
  或窗口过期且绑定事件非在途时允许本事件抢占重派；
- 未绑定占位（``event_seq=0``）不代表在途派发，派发层可直接接管；
- 同一事件（seq 相同）重入视为自身，直接放行。

键同时写入事件 payload 的 ``_a2a_dispatch_key``，供并发副本按事件表读取状态、
供报告发布侧按同一键归到单槽。台账名 ``grape_t_a2a_event_dispatch``，独立于
``a2afp:`` / ``prrev:`` / ``cmtdisp:`` 命名空间，避免与既有闸门互相改写。
"""
from __future__ import annotations

import hashlib
import os
import time
import uuid

from src.kernel.config import log

TABLE = "grape_t_a2a_event_dispatch"

# 同一执行轮的重投/双副本在同一窗口内折叠；窗口口径与 PR-head 闸门
# （``PR_REVIEW_DEDUPE_WINDOW_SECONDS``）一致，同一 (repo, pr, head) 诉求不因
# 入口不同而保护时长不同。
DEFAULT_WINDOW_SECONDS = 600
# 绑定事件处于这些终态时允许本事件抢占重派（与既有重派口径一致）。
_RETRYABLE_STATUSES = (
    "failed", "cancelled", "canceled", "timeout", "timeout_failed", "superseded",
)
# 这些事件状态表示任务仍在推进：即使窗口过期也不得抢占（长跑复审期间到达的
# 冗余事件必须折叠，不能触发第二次执行）。
_ACTIVE_STATUSES = (
    "running", "queued", "dispatched", "pending", "processing", "in_progress",
)
# purge 节流：派发热路径不做每次全表 DELETE（cf #7094）。
# B2 数值五源（架构守护 MR !4448 复审，Issue #7179）：
# 五源注释（pending-values 登记：docs/issue-7179/pending-values.md）：
#   1. 取值来源：本批 a2a_event_dispatch_dedupe.py 新增，非既有配置迁移
#   2. 上游约束：无——本服务自管
#   3. 影响面：过期派发台账行的最长滞留=值本身（过大台账膨胀，过小派发热路径
#      频繁带全表 DELETE 扫描）
#   4. 回退路径：env GRAPE_A2A_PURGE_INTERVAL_SECONDS 可覆盖
#   5. 定案证据：<undecided: 需要过期派发行产生频率与清理耗时实测来收敛
#      （过大过期行滞留拉长，过小派发热路径被清理扫描拖慢）>
_PURGE_INTERVAL_SECONDS = float(
    os.environ.get("GRAPE_A2A_PURGE_INTERVAL_SECONDS", "300") or 300)  # <undecided: pending-values>

DISPATCH_KEY_PAYLOAD_FIELD = "_a2a_dispatch_key"
DUPLICATE_A2A_EVENT_DISPATCH_REASON = "duplicate_a2a_event_dispatch"

_last_purge_at = 0.0
# 创建期并发败者等待赢家绑定真实 seq 的宽限期：赢家 append+bind 在秒级完成，
# 超出后仍为空占位视为崩溃残留。
# B2 数值五源（架构守护 MR !4448 复审，Issue #7179）：
# 五源注释（pending-values 登记：docs/issue-7179/pending-values.md）：
#   1. 取值来源：本批 a2a_event_dispatch_dedupe.py 新增，非既有配置迁移
#   2. 上游约束：无——本服务自管
#   3. 影响面：并发败者额外等待上限=值本身（过大并发路径拖慢，过小赢家
#      append+bind 未完成即被当作崩溃残留、同键被误判可抢占）
#   4. 回退路径：env GRAPE_A2A_CREATION_BIND_GRACE_SECONDS 可覆盖
#   5. 定案证据：<undecided: 需要 append+bind 链路 p95 耗时实测来收敛
#      （过大并发败者拖慢，过小正常绑定被误判崩溃残留）>
_CREATION_BIND_GRACE_SECONDS = float(
    os.environ.get("GRAPE_A2A_CREATION_BIND_GRACE_SECONDS", "2") or 2)  # <undecided: pending-values>


def _rt_pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def _ensure_table() -> None:
    from src.domains.runtime.migrations.a2a_event_dispatch_dedupe import DDL
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        c.execute(DDL)
        db.commit()


def _pr_ident(pr_number) -> str:
    return str(pr_number or "").strip().lstrip("#")


def _norm_sha(value) -> str:
    return str(value or "").strip().lower()


def _norm_agent(value) -> str:
    return str(value or "").strip().lower()


def _window_seconds(window_seconds=None) -> float:
    if window_seconds is not None:
        try:
            _val = float(window_seconds)
            if _val > 0:
                return _val
        except (TypeError, ValueError):
            pass
    try:
        from src.domains.runtime.pipeline.event_pipeline import (
            _pr_review_dedupe_window_seconds,
        )
        return float(_pr_review_dedupe_window_seconds())
    except Exception:  # noqa: BLE001 - 读不到默认值时保守取模块常量
        return float(DEFAULT_WINDOW_SECONDS)


def compute_a2a_event_dispatch_key(repo_key: str, pr_number, head_sha,
                                   agent: str, event_seq: int = 0,
                                   round_number: int = 0) -> str:
    """派发幂等键：PR+head 优先，缺 head 回落事件 seq。

    返回 ``a2aev:<32hex>`` / ``a2aseq:<32hex>`` / 空串。``round_number`` 只在
    PR+head 键里参与摘要：同 head 更高轮（r5→r6）是合法新轮，不能被当成并发
    重复吞掉。seq 键不参与 round——同一事件只允许一个派发会话。
    """
    _repo = str(repo_key or "").strip()
    _pr = _pr_ident(pr_number)
    _head = _norm_sha(head_sha)
    _agent = _norm_agent(agent)
    if _repo and _pr and _head:
        basis = f"{_repo}|pr:{_pr}|head:{_head}|agent:{_agent}|round:{int(round_number or 0)}"
        return "a2aev:" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
    try:
        _seq = int(event_seq or 0)
    except (TypeError, ValueError):
        _seq = 0
    if _repo and _seq > 0:
        basis = f"{_repo}|seq:{_seq}|agent:{_agent}"
        return "a2aseq:" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
    return ""


def a2a_dispatch_identity(payload: dict) -> dict:
    """从 a2a 事件 payload 取派发身份 ``(pr_number, head_sha, round)``。"""
    _p = payload if isinstance(payload, dict) else {}
    pr = _pr_ident(_p.get("pr_number"))
    head = ""
    round_number = 0
    try:
        from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
            _event_head_sha,
            event_idempotency_key,
            event_round,
        )
        head = _norm_sha(_event_head_sha(_p))
        round_number = event_round(
            _p, event_idempotency_key(_p, str(_p.get("idempotency_key") or "")))
    except Exception as exc:  # noqa: BLE001 - 身份解析失败时退化到 seq 键
        log.warning(f"a2a event dispatch: identity resolve failed: {exc}")
        for _key in ("_review_head_sha", "review_head_sha", "head_sha",
                     "delivery_sha", "_qa_verdict_head_sha",
                     "_qa_verdict_live_head_sha", "reviewed_head_sha",
                     "reviewed_version", "target_version"):
            _val = _norm_sha(_p.get(_key))
            if len(_val) >= 7:
                head = _val
                break
    return {"pr_number": pr, "head_sha": head, "round": int(round_number or 0)}


def compute_dispatch_key_for_payload(repo_key: str, payload: dict,
                                     agent: str, event_seq: int = 0) -> str:
    """按事件 payload 计算派发键（派发层统一入口）。"""
    ident = a2a_dispatch_identity(payload)
    return compute_a2a_event_dispatch_key(
        repo_key, ident["pr_number"], ident["head_sha"], agent,
        event_seq=event_seq, round_number=ident["round"])


def _event_status(db, seq: int) -> str:
    if seq <= 0:
        return ""
    try:
        c = db.cursor()
        c.execute("SELECT status FROM events WHERE seq=?", (int(seq),))
        row = c.fetchone()
        return str(row[0] or "") if row else ""
    except Exception:  # noqa: BLE001 - 状态读失败按活跃处理（宁可少派不可重复）
        return ""


def _event_status_of(seq: int) -> str:
    if seq <= 0:
        return ""
    try:
        db, lock = _rt_pair()
        with lock:
            return _event_status(db, seq)
    except Exception:  # noqa: BLE001 - 读不到状态时交由调用方按保护窗口判重
        return ""


def _reclaimable(event_status: str, *, unbound: bool, stale: bool,
                 running: bool, new_seq: int,
                 creation_grace_elapsed: bool = False) -> bool:
    """绑定行是否可被本事件接管。

    可重派终态、宽限/窗口过期的未绑定占位、窗口过期且绑定事件不在途均可接管；
    在途事件即使窗口过期也保持折叠，避免同一派发被二次执行。
    """
    return (
        event_status in _RETRYABLE_STATUSES
        or (unbound and (stale or new_seq > 0 or creation_grace_elapsed))
        or (stale and not running))


def find_a2a_event_dispatch(repo_key: str, dispatch_key: str) -> dict:
    """按幂等键读取派发台账行；无记录返回 ``{}``（供并发副本派发前判重）。"""
    if not (repo_key and dispatch_key):
        return {}
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"SELECT id, pr_number, head_sha, agent_type, event_seq, status, "
                f"created_at, updated_at FROM {TABLE} "
                "WHERE repo_key=? AND dispatch_key=? LIMIT 1",
                (repo_key, dispatch_key))
            row = c.fetchone()
        if not row:
            return {}
        return {"id": str(row[0] or ""), "pr_number": str(row[1] or ""),
                "head_sha": str(row[2] or ""), "agent_type": str(row[3] or ""),
                "event_seq": int(row[4] or 0), "status": str(row[5] or ""),
                "created_at": float(row[6] or 0), "updated_at": float(row[7] or 0),
                "dispatch_key": dispatch_key}
    except Exception as exc:  # noqa: BLE001 - 查询失败不阻断只读调用方
        log.warning(f"a2a event dispatch: read failed key={dispatch_key}: {exc}")
        return {}


def _await_bound_seq(repo_key: str, dispatch_key: str, timeout: float) -> int:
    """创建期并发败者等待赢家绑定 seq；赢家已不存在时立即返回 0。"""
    deadline = time.time() + max(float(timeout or 0), 0.0)
    while True:
        row = find_a2a_event_dispatch(repo_key, dispatch_key)
        if not row:
            return 0
        seq = int(row.get("event_seq") or 0)
        if seq > 0:
            return seq
        if time.time() >= deadline:
            return 0
        time.sleep(0.05)


def claim_a2a_event_dispatch(repo_key: str, dispatch_key: str, *,
                             pr_number="", head_sha="", agent="",
                             event_seq: int = 0,
                             window_seconds=None) -> tuple:
    """原子抢占派发权，返回 ``(kind, info)``。

    - ``("claimed", {})``：本事件获得派发权（可绑定 ``event_seq``）；
    - ``("duplicate", {seq, status, ...})``：同键已有在途/已终态事件；
    - ``("no_key", {})``：无键（放行）；
    - ``("degraded", {})``：台账异常（放行，由其它闸门兜底）。
    """
    if not (repo_key and dispatch_key):
        return "no_key", {}
    try:
        seq = int(event_seq or 0)
    except (TypeError, ValueError):
        seq = 0
    window = _window_seconds(window_seconds)
    now = time.time()
    cutoff = now - window
    _creation_grace_elapsed = False
    if seq <= 0:
        # 创建期登记：若并发赢家刚插入占位、尚未绑定真实 seq，短暂等待其绑定，
        # 以便败者返回「已存在的 seq」而非 0（Spec 期望行为 2）。命中已绑定行时
        # 仍要与派发期同一套可重试/窗口判定，不能无条件判重；宽限结束仍为空占位
        # 视为两段提交之间崩溃的残留，本次按可接管继续，避免事件被静默丢弃。
        _bound = _await_bound_seq(repo_key, dispatch_key, _CREATION_BIND_GRACE_SECONDS)
        if _bound > 0:
            _row = find_a2a_event_dispatch(repo_key, dispatch_key)
            _bound_status = _event_status_of(_bound) or str(_row.get("status") or "")
            _bound_stale = float(_row.get("created_at") or 0) < cutoff
            if not _reclaimable(
                    _bound_status, unbound=False, stale=_bound_stale,
                    running=_bound_status in _ACTIVE_STATUSES, new_seq=0):
                return "duplicate", {
                    "seq": _bound, "status": _bound_status,
                    "dispatch_key": dispatch_key}
            # 绑定事件已可重派：落到下方同一套原子抢占（创建期以 seq=0 接管）。
        else:
            _creation_grace_elapsed = True
    _row = {
        "pr_number": _pr_ident(pr_number),
        "head_sha": _norm_sha(head_sha),
        "agent_type": _norm_agent(agent),
    }
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"SELECT id, event_seq, status, created_at FROM {TABLE} "
                "WHERE repo_key=? AND dispatch_key=? LIMIT 1",
                (repo_key, dispatch_key))
            row = c.fetchone()
            if row:
                old_id, old_seq, old_status, old_created = (
                    str(row[0] or ""), int(row[1] or 0), str(row[2] or ""),
                    float(row[3] or 0))
                event_status = _event_status(db, old_seq) or old_status
                stale = old_created < cutoff
                _unbound = old_seq == 0
                _running = old_seq > 0 and event_status in _ACTIVE_STATUSES
                # 可抢占：绑定事件已失败/取消（可重试）、未绑定占位、或窗口过期且
                # 绑定事件已不在途。在途事件即使窗口过期也保持折叠（不抢占长跑派发）。
                _can_take = _reclaimable(
                    event_status, unbound=_unbound, stale=stale,
                    running=_running, new_seq=seq,
                    creation_grace_elapsed=_creation_grace_elapsed)
                if _can_take:
                    # 条件更新抢占（并发只有一路 rowcount=1）。
                    c.execute(
                        f"UPDATE {TABLE} SET event_seq=?, status=?, pr_number=?, "
                        f"head_sha=?, agent_type=?, created_at=?, updated_at=? "
                        "WHERE id=? AND event_seq=?",
                        (seq, "dispatched" if seq > 0 else "claimed",
                         _row["pr_number"], _row["head_sha"], _row["agent_type"],
                         now, now, old_id, old_seq))
                    won = int(getattr(c, "rowcount", 0) or 0) > 0
                    db.commit()
                    if won:
                        return "claimed", {}
                    return "duplicate", {
                        "seq": old_seq, "status": event_status,
                        "dispatch_key": dispatch_key}
                # 同一事件：创建期只登记（registered/claimed），首个派发消费并放行；
                # 已消费过（dispatched）说明本事件已派发过，重入按重复拦截。
                if seq > 0 and old_seq == seq:
                    if old_status in ("", "registered", "claimed"):
                        c.execute(
                            f"UPDATE {TABLE} SET status='dispatched', updated_at=? "
                            "WHERE id=?", (now, old_id))
                        db.commit()
                        return "claimed", {}
                    return "duplicate", {
                        "seq": old_seq, "status": event_status or old_status,
                        "dispatch_key": dispatch_key}
                return "duplicate", {
                    "seq": old_seq, "status": event_status,
                    "dispatch_key": dispatch_key}
            try:
                c.execute(
                    f"INSERT INTO {TABLE} "
                    "(id, repo_key, dispatch_key, pr_number, head_sha, agent_type, "
                    "event_seq, status, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, repo_key, dispatch_key,
                     _row["pr_number"], _row["head_sha"], _row["agent_type"],
                     seq, "dispatched" if seq > 0 else "claimed", now, now))
                db.commit()
                return "claimed", {}
            except Exception:  # noqa: BLE001 - 唯一键冲突/方言差异统一走复查
                try:
                    db.rollback()
                except Exception:
                    pass
            # 并发同键：另一进程刚插入 → 回读命中行。
            c.execute(
                f"SELECT event_seq, status FROM {TABLE} "
                "WHERE repo_key=? AND dispatch_key=? LIMIT 1",
                (repo_key, dispatch_key))
            row2 = c.fetchone()
        if row2:
            _seq2 = int(row2[0] or 0)
            return "duplicate", {
                "seq": _seq2,
                "status": _event_status(db, _seq2) or str(row2[1] or ""),
                "dispatch_key": dispatch_key}
        return "claimed", {}
    except Exception as exc:  # noqa: BLE001 - 台账异常 fail-open
        log.warning(f"a2a event dispatch: claim failed (allow): "
                    f"repo={repo_key} key={dispatch_key}: {exc}")
        return "degraded", {}


def bind_a2a_event_dispatch(repo_key: str, dispatch_key: str, event_seq: int,
                            status: str = "registered", *,
                            pr_number="", head_sha="", agent="") -> bool:
    """把派发台账行绑定到真实事件 seq，并回填创建期未提供的身份列。

    只在行尚未绑定（``event_seq=0``）时写入 seq/status；已绑定同一 seq 时不覆盖
    状态，避免把派发层已置的 ``dispatched`` 降回 ``registered``。身份列（pr/head/
    agent）为空时回填。
    """
    if not (repo_key and dispatch_key and event_seq):
        return False
    try:
        _ensure_table()
        now = time.time()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"UPDATE {TABLE} SET "
                "event_seq=CASE WHEN event_seq=0 THEN ? ELSE event_seq END, "
                "status=CASE WHEN event_seq=0 THEN ? ELSE status END, "
                "pr_number=CASE WHEN pr_number='' THEN ? ELSE pr_number END, "
                "head_sha=CASE WHEN head_sha='' THEN ? ELSE head_sha END, "
                "agent_type=CASE WHEN agent_type='' THEN ? ELSE agent_type END, "
                "updated_at=? WHERE repo_key=? AND dispatch_key=?",
                (int(event_seq), str(status or "registered"),
                 _pr_ident(pr_number), _norm_sha(head_sha), _norm_agent(agent),
                 now, repo_key, dispatch_key))
            won = int(getattr(c, "rowcount", 0) or 0) > 0
            db.commit()
        return won
    except Exception as exc:  # noqa: BLE001
        log.warning(f"a2a event dispatch: bind failed seq={event_seq}: {exc}")
        return False


def release_a2a_event_dispatch(repo_key: str, dispatch_key: str,
                               event_seq: int = 0) -> None:
    """派发失败时释放占位，避免窗口内后续合法派发被阻塞。

    ``event_seq`` 为 0 时删除尚未绑定事件的占位；非 0 时只删该 seq 的绑定行，
    防止误删已被并发抢占的新行。
    """
    if not (repo_key and dispatch_key):
        return
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            if int(event_seq or 0) > 0:
                c.execute(
                    f"DELETE FROM {TABLE} WHERE repo_key=? AND dispatch_key=? "
                    "AND event_seq=?", (repo_key, dispatch_key, int(event_seq)))
            else:
                c.execute(
                    f"DELETE FROM {TABLE} WHERE repo_key=? AND dispatch_key=? "
                    "AND event_seq=0", (repo_key, dispatch_key))
            db.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"a2a event dispatch: release failed key={dispatch_key}: {exc}")


def purge_stale_a2a_event_dispatch(window_seconds=None, *, force: bool = False) -> int:
    """清理过期台账行，返回删除行数；异常返回 0。

    只回收未绑定占位（``event_seq=0``）或绑定事件已不在途（非 ``_ACTIVE_STATUSES``）
    的过期行；在途长跑派发即使在窗口外也保留，避免其脱管后被重复派发。默认按
    ``_PURGE_INTERVAL_SECONDS`` 节流，``force=True`` 立即执行。
    """
    global _last_purge_at
    now = time.time()
    if not force and now - _last_purge_at < _PURGE_INTERVAL_SECONDS:
        return 0
    window = _window_seconds(window_seconds)
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            placeholders = ",".join("?" for _ in _ACTIVE_STATUSES)
            c.execute(
                f"DELETE FROM {TABLE} WHERE created_at<? AND ("
                "event_seq=0 OR event_seq NOT IN ("
                f"SELECT seq FROM events WHERE status IN ({placeholders})))",
                (now - window,) + tuple(_ACTIVE_STATUSES))
            n = c.rowcount
            db.commit()
        _last_purge_at = now
        return int(n or 0)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"a2a event dispatch: purge failed: {exc}")
        return 0