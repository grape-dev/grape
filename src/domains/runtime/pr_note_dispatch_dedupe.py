"""PR 评论双事件派发幂等（Issue #6880）。

同一条 PR note 在 GitCode 系平台会以两个事件到达：``pull_request_updated``
（MR 状态被评论刷新，通常不带 note id）与 ``note_hook_pr``（Note Hook，带评论
id）。两者各自派发一次审查就是「同 head 重复锚定」的根因之一。

去重键为 ``(repo, pr, head_sha, note_id, agent)``，note id 的来源与配对规则：

- 两个事件都带同一 note id → 精确键命中，后者判重；
- 当前事件不带 note id（伴生 MR 事件）→ 同一 (repo, pr, head, agent) 窗口内已有
  任何登记即判重；
- 当前事件带 note id，窗口内已有「无 note id」的登记（伴生事件先到）→ 判重。

带不同 note id 的登记互不判重：同 head 上两条不同 note 是否复审由既有
``prrev:`` head 窗口闸门决定，本台账只负责折叠同一条 note 的双事件。

台账行绑定派发事件 seq；命中行的事件已 failed/cancelled/timeout 时允许本事件
抢占（与既有重派口径一致），窗口外视为新一轮。
"""
from __future__ import annotations

import time
import uuid

from src.kernel.config import log

TABLE = "grape_t_pr_note_dispatch"

# 与 #4385 PR 评审 head 窗口同量级：窗口只覆盖同一 note 双投递的相邻到达，
# 不是复审周期。调用方传入更精确的窗口值。
# 五源：① 代码默认 ② 环境变量（未接入）③ 配置文件（未接入）④ CLI flag（未接入）⑤ 运行时覆盖（未接入）
# <undecided: 需要同一条 PR note 双事件到达间隔分布 P99，才能把窗口从 policy bound
# 收敛为实测上界；待决策项已在 docs/issue-6813/pending-values.md 登记>
DEFAULT_WINDOW_SECONDS = 600
# 命中行对应事件处于这些终态时允许本事件抢占重派；其余状态（含运行中、已完成、
# 已 skipped）一律判重。
_RETRYABLE_STATUSES = ("failed", "cancelled", "timeout")

def _rt_pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def _ensure_table() -> None:
    """惰性建表：每次执行幂等 DDL（测试/迁移未跑的库各自可用，不做进程级缓存）。"""
    from src.domains.runtime.migrations.pr_note_dispatch_dedupe import DDL
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        c.execute(DDL)
        db.commit()


def _pr_ident(pr_number) -> str:
    return str(pr_number or "").strip().lstrip("#")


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


def _matching_row(db, repo_key: str, pr_number: str, head_sha: str,
                  note_id: str, agent: str, window: float, now: float):
    """窗口内与本次派发互为重复的最新登记行；无则 None。

    note id 缺失 → 任意同 head 行；带 note id → 精确同 id 或「无 note id」行。
    """
    c = db.cursor()
    c.execute(
        f"SELECT id, note_id, event_seq, created_at FROM {TABLE} "
        "WHERE repo_key=? AND pr_number=? AND head_sha=? AND agent_type=? "
        "AND created_at>=? ORDER BY created_at DESC",
        (repo_key, pr_number, head_sha, agent, now - window))
    while True:
        row = c.fetchone()
        if not row:
            return None
        _row_note = str(row[1] or "")
        if not note_id or not _row_note or _row_note == note_id:
            return {"id": str(row[0]), "note_id": _row_note,
                    "event_seq": int(row[2] or 0), "created_at": float(row[3] or 0)}


def claim_pr_note_dispatch(repo_key: str, pr_number, head_sha: str, note_id: str,
                           agent: str, event_seq: int,
                           window_seconds: float | None = None) -> tuple[str, dict]:
    """原子抢占「(repo, pr, head, note) 派发权」。返回 ``(kind, info)``。

    - ``("claimed", {})``：本事件获得派发权（已登记事件 seq）；
    - ``("duplicate", {seq, note_id, id})``：同 note 双事件已在窗口内派发；
    - ``("no_key", {})``：缺 PR 号 / head / agent，无法判定（放行）；
    - ``("degraded", {})``：台账异常（放行，由其它闸门兜底）。
    """
    pr_num = _pr_ident(pr_number)
    head = str(head_sha or "").strip()
    agent_s = str(agent or "").strip().lower()
    if not repo_key or not pr_num or not head or not agent_s:
        return "no_key", {}
    try:
        seq = int(event_seq or 0)
    except (TypeError, ValueError):
        seq = 0
    if seq <= 0:
        return "no_key", {}
    _ensure_table()
    window = float(window_seconds if window_seconds and window_seconds > 0
                   else DEFAULT_WINDOW_SECONDS)
    note = str(note_id or "").strip()
    now = time.time()
    db, lock = _rt_pair()
    try:
        with lock:
            hit = _matching_row(db, repo_key, pr_num, head, note, agent_s, window, now)
            if hit is not None:
                status = _event_status(db, hit["event_seq"])
                if status not in _RETRYABLE_STATUSES:
                    return "duplicate", {
                        "seq": hit["event_seq"], "note_id": hit["note_id"],
                        "id": hit["id"], "status": status}
                # 命中行对应事件已失败/取消：抢占重派（删旧行，避免唯一键冲突）
                c = db.cursor()
                c.execute(f"DELETE FROM {TABLE} WHERE id=?", (hit["id"],))
            c = db.cursor()
            try:
                c.execute(
                    f"INSERT INTO {TABLE} "
                    "(id, repo_key, pr_number, head_sha, note_id, agent_type, "
                    "event_seq, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, repo_key, pr_num, head, note, agent_s, seq, now))
                db.commit()
            except Exception:
                db.rollback()
                # 并发同键：另一进程刚插入 → 重新读取命中的登记
                db2, lock2 = _rt_pair()
                with lock2:
                    hit2 = _matching_row(db2, repo_key, pr_num, head, note, agent_s,
                                         window, now)
                if hit2 is not None:
                    return "duplicate", {"seq": hit2["event_seq"],
                                         "note_id": hit2["note_id"], "id": hit2["id"],
                                         "status": _event_status(db2, hit2["event_seq"])}
                raise
            return "claimed", {}
    except Exception as e:  # noqa: BLE001 - 台账异常 fail-open，不阻断派发
        log.warning(f"pr note dispatch dedupe failed (allow): repo={repo_key} "
                    f"pr=#{pr_num} head={head or '-'} note={note or '-'} agent={agent_s}: {e}")
        return "degraded", {}


def purge_stale_pr_note_dispatch(window_seconds: float | None = None) -> int:
    """清理窗口外登记（TTL 兜底），返回删除行数；异常返回 0。"""
    window = float(window_seconds if window_seconds and window_seconds > 0
                   else DEFAULT_WINDOW_SECONDS)
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(f"DELETE FROM {TABLE} WHERE created_at<?", (time.time() - window,))
            n = c.rowcount
            db.commit()
        return int(n or 0)
    except Exception as e:  # noqa: BLE001
        log.warning(f"pr note dispatch dedupe purge failed: {e}")
        return 0
