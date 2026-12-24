"""Issue #4809 单元测试：终态上报回执核验 / silent timeout 回收 / 双向对账 sweeper / 指标。

覆盖：
- 纯判据 `terminal_ack_ok`（2xx 业务体未确认落地 ≠ ack）
- 纯判据 `sandbox_orphan_reason`（双条件孤儿 + #4371 真实在跑豁免）
- 状态词表同源（kernel sandbox_states / task_states ← ledger 与 sweeper）
- client.complete/fail 业务回执核验（200 但 status=error → None，保留补报）
- cleanup 有会话但 `started_at=null` 时 idle 分支回退 created_at 计龄（修复卡 running>1h）
- 对账 sweeper 双向孤儿收敛（task desync + sandbox orphan）+ kill 失败计泄漏
  + desync 写入受 dispatched/running 约束 + 杀箱在持锁范围外 + live/终态分窗扫描
- `_default_kill_fn` 复用 normalize_db_config/build_provider 并按 kill 返回值判定
"""
import asyncio
import contextlib
import os
import re
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)


# ── 纯判据：终态回执核验 ────────────────────────────────────────────────

def test_terminal_ack_ok_requires_business_status():
    from src.kernel.sandbox_orphan import terminal_ack_ok

    assert terminal_ack_ok({"status": "failed"}) is True
    assert terminal_ack_ok({"status": "completed"}) is True
    assert terminal_ack_ok({"status": "ok"}) is True    # 老服务端通用 ok
    assert terminal_ack_ok({}) is True                  # 2xx 空体/204
    assert terminal_ack_ok(None) is False               # 网络/重试耗尽
    assert terminal_ack_ok({"status": "error"}) is False
    assert terminal_ack_ok({"status": "rejected"}) is False


# ── 纯判据：孤儿双条件 ──────────────────────────────────────────────────

def test_orphan_reason_task_terminal_plus_stale():
    from src.kernel.sandbox_orphan import sandbox_orphan_reason

    # 状态错位（task 终态）+ last_activity 超阈值 → 孤儿
    assert sandbox_orphan_reason(
        state="running", task_status="failed",
        last_refresh_at="2026-11-27T08:00:00+00:00",
        now_iso="2026-11-27T10:00:00+00:00", window_s=1800).startswith("task_terminal")


def test_orphan_reason_task_terminal_fresh_not_orphan():
    from src.kernel.sandbox_orphan import sandbox_orphan_reason

    # task 终态但刚续租（未超阈值）→ 给 worker 自己收尾的窗口，不判孤儿
    assert sandbox_orphan_reason(
        state="running", task_status="failed",
        last_refresh_at="2026-11-27T09:59:00+00:00",
        now_iso="2026-11-27T10:00:00+00:00", window_s=1800) == ""


def test_orphan_reason_real_running_exempt():
    from src.kernel.sandbox_orphan import sandbox_orphan_reason

    # #4371 反向风险：真实在跑任务（非终态）即使 last_refresh 陈旧也不直接判孤儿，
    # 必须先由 task 侧 sweeper 收敛，避免误杀。
    assert sandbox_orphan_reason(
        state="running", task_status="running",
        last_refresh_at="2026-11-27T08:00:00+00:00",
        now_iso="2026-11-27T10:00:00+00:00", window_s=1800) == ""


def test_orphan_reason_task_missing_plus_stale():
    from src.kernel.sandbox_orphan import sandbox_orphan_reason

    assert sandbox_orphan_reason(
        state="creating", task_status="",
        last_refresh_at="",
        now_iso="2026-11-27T10:00:00+00:00", window_s=1800) != ""


# ── 状态词表同源（REQ-D14） ─────────────────────────────────────────────

def test_task_state_vocabulary_derives_from_kernel():
    """终态/判死集合必须由 kernel 词表派生，新增状态（如 blocked）两侧同时生效。"""
    from src.kernel import sandbox_orphan as so
    from src.kernel.task_states import TERMINAL_TASK_STATUSES

    assert so.TERMINAL_TASK_STATES == frozenset(TERMINAL_TASK_STATUSES)
    # 判死集合与收敛写集合同一份：只有已派发/在跑的任务可被沙箱侧判死。
    assert so.LIVE_TASK_STATES == so.DESYNC_TASK_STATES
    assert so.LIVE_TASK_STATES == frozenset({"dispatched", "running"})
    # 平台显式豁免的状态不得进入判死集合（REQ-D14：派生全集 ≠ 判定集合）
    assert "pending_self_report" not in so.LIVE_TASK_STATES
    assert "queued" not in so.LIVE_TASK_STATES


def test_blocked_task_is_terminal_for_orphan_reclaim():
    """blocked 是内核终态：task 已 blocked 的陈旧 live 箱必须判孤儿回收，不得漏扫。"""
    from src.kernel.sandbox_orphan import sandbox_orphan_reason

    assert sandbox_orphan_reason(
        state="running", task_status="blocked",
        last_refresh_at="2026-11-27T08:00:00+00:00",
        now_iso="2026-11-27T10:00:00+00:00", window_s=1800).startswith("task_terminal")


def test_sandbox_state_vocabulary_shared_with_worker_ledger():
    """worker 账本的终态/收割候选与 kernel 词表同源，任一侧新增状态都会同时在另一侧命中。"""
    from src.domains.runtime.agents.sandbox import ledger
    from src.kernel import sandbox_states as ss

    assert set(ledger.TERMINAL_STATES) == set(ss.ABNORMAL_TERMINAL_SANDBOX_STATES)
    assert set(ledger.OPEN_STATES) == set(ss.RECLAIMABLE_SANDBOX_STATES)
    # kill_failed 占槽位但已归还台账槽——必须同时属于「需动作」且不属于「仍 live」
    assert "kill_failed" in ss.RECLAIMABLE_SANDBOX_STATES
    assert "kill_failed" not in ss.LIVE_SANDBOX_STATES
    assert not (ss.LIVE_SANDBOX_STATES & ss.TERMINAL_SANDBOX_STATES)


# ── client 回执核验 ─────────────────────────────────────────────────────

def _mk_client(monkeypatch, request_result, raw_result=None):
    from src.domains.runtime.engine.client import RuntimeClient

    c = RuntimeClient("http://127.0.0.1:1", "tk_test")
    c._v2_enabled = False

    async def _req(*a, **k):
        return request_result

    monkeypatch.setattr(c, "_request", _req)
    if raw_result is not None:
        async def _raw(*a, **k):
            return raw_result
        monkeypatch.setattr(c, "_request_raw", _raw)
    return c


def test_client_fail_business_error_is_not_ack(monkeypatch):
    c = _mk_client(monkeypatch, {"status": "error"})
    assert asyncio.run(c.fail("t1", "boom")) is None


def test_client_complete_business_ok_is_ack(monkeypatch):
    c = _mk_client(monkeypatch, {"status": "completed"})
    assert asyncio.run(c.complete("t1", "ok", 0)) == {"status": "completed"}


def test_client_fail_v2_business_error_falls_through_to_v1(monkeypatch):
    # v2 返回 200 + status=error（未落地）→ 不得当 ack，继续走 v1 核验
    c = _mk_client(monkeypatch, {"status": "failed"}, raw_result=(200, {"status": "error"}, ""))
    c._v2_enabled = True
    assert asyncio.run(c.fail("t1", "boom", engine_uid="uid1")) == {"status": "failed"}


# ── 对账 sweeper ────────────────────────────────────────────────────────

_SB_COLS = ("id", "sandbox_id", "task_id", "state", "last_refresh_at",
            "provider_id", "created_at")


class _SweepDb:
    """最小 SQL 求值器：只实现 sweeper 用到的查询/更新形态。

    状态是**可变**的：kill 阶段（锁外）可以改任务状态，用来复现「读到快照后被回队」
    与「杀箱期间不得持游标」两类时序。
    """

    def __init__(self, sandbox_rows, task_rows, activity_rows, last_error="",
                 runtime_info=None):
        self.sandbox = [dict(zip(_SB_COLS, r)) for r in sandbox_rows]
        self.tasks = {str(t[0]): {"status": str(t[1] or ""),
                                  "event_seq": (t[2] if len(t) > 2 else 0),
                                  "runtime_id": (t[3] if len(t) > 3 else 0)}
                      for t in task_rows}
        self.activity = list(activity_rows or [])
        self.runtime_info = dict(runtime_info or {})
        self.last_error = last_error
        self.log = []
        self.cursor_open = False
        self.event_updates = []
        self._rows = []
        self.rowcount = 1
        #: 杀箱前复核读取时触发的时序钩子（模拟 worker 在决策之后续租）。
        self.on_recheck = None

    # -- helpers ------------------------------------------------------
    @staticmethod
    def _state_set(sql: str):
        m = re.search(r"state in \(([^)]*)\)", sql.lower())
        return set(re.findall(r"'([a-z_]+)'", m.group(1))) if m else None

    def _scan(self, sql, args):
        s = sql.lower()
        args = list(args or ())
        rows = list(self.sandbox)
        states = self._state_set(s)
        if states:
            rows = [r for r in rows if r["state"] in states]
        if "coalesce(last_refresh_at" in s:
            cutoff = str(args[-1])
            rows = [r for r in rows if str(r.get("last_refresh_at") or "") >= cutoff]
        if "order by created_at asc" in s:
            rows.sort(key=lambda r: str(r.get("created_at") or ""))
        elif "order by last_refresh_at desc" in s:
            rows.sort(key=lambda r: str(r.get("last_refresh_at") or ""), reverse=True)
        m = re.search(r"limit (\d+)", s)
        if m:
            rows = rows[:int(m.group(1))]
        return [tuple(r.get(c) for c in _SB_COLS) for r in rows]

    # -- cursor API ---------------------------------------------------
    def execute(self, sql, args=None):
        args = list(args or ())
        self.log.append((" ".join(sql.split()), args))
        s = sql.lower()
        self.rowcount = 1
        if s.startswith("select last_error from grape_t_cloud_sandboxes"):
            self._rows = [(self.last_error,)]
        elif s.startswith("select state, last_refresh_at from grape_t_cloud_sandboxes"):
            # 单箱杀箱前复核：先给钩子机会改动台账（模拟复核之前 worker 续租），再返回当前值。
            if self.on_recheck:
                self.on_recheck(self)
            rid = args[0] if args else None
            self._rows = [(r["state"], r["last_refresh_at"])
                          for r in self.sandbox if r["id"] == rid]
        elif s.startswith("select") and "from grape_t_cloud_sandboxes" in s:
            self._rows = self._scan(sql, args or ())
        elif "from task_messages" in s:
            ids = set(args or ())
            self._rows = [(tid, ts) for tid, ts in self.activity if tid in ids]
        elif "from agent_runtimes" in s:
            ids = set(args or ())
            self._rows = [(rid, self.runtime_info[rid])
                          for rid in ids if rid in self.runtime_info]
        elif "from agent_tasks" in s and s.startswith("select"):
            ids = set(args or ())
            self._rows = [(tid, v["status"], v["event_seq"], v["runtime_id"])
                          for tid, v in self.tasks.items() if tid in ids]
        elif s.startswith("update agent_tasks"):
            # WHERE 状态集合以绑定参数传入：args = (now, errors, result_text, id, *states)
            allowed = set(str(x) for x in (args[4:] if len(args) > 4 else ()))
            tid = str(args[3])
            cur = self.tasks.get(tid, {}).get("status")
            if cur in allowed:
                self.tasks[tid]["status"] = "failed"
                self.rowcount = 1
            else:
                self.rowcount = 0
        elif s.startswith("update events"):
            self.event_updates.append(args)
            self.rowcount = 1
        elif s.startswith("update grape_t_cloud_sandboxes set provider_id="):
            hit = 0
            for r in self.sandbox:
                if r["id"] == args[1] and not r.get("provider_id"):
                    r["provider_id"] = args[0]
                    hit += 1
            self.rowcount = hit
            self._rows = []
        elif s.startswith("update grape_t_cloud_sandboxes"):
            allowed = set(str(x) for x in (args[3:] if len(args) > 3 else ()))
            rid = args[2]
            hit = 0
            for r in self.sandbox:
                if r["id"] == rid and (not allowed or r["state"] in allowed):
                    r["state"] = "kill_failed" if "kill_failed" in s else "killed"
                    r["last_refresh_at"] = args[0]
                    if "kill_attempts=coalesce" in s:
                        r["kill_attempts"] = int(r.get("kill_attempts") or 0) + 1
                    hit += 1
            self.rowcount = hit
            self._rows = []
        else:
            self._rows = []
        return self.rowcount

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


def _run_sweep(db, kill_fn=None, window_s=1800, max_rows=None, lookback_s=86400,
               grace_s=None, now="2026-11-27T10:00:00+00:00"):
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    @contextlib.contextmanager
    def _cf():
        db.cursor_open = True
        try:
            yield db
        finally:
            db.cursor_open = False

    out = sw.sweep_sandbox_orphans_once(
        cursor_factory=_cf, commit=lambda: None, kill_fn=kill_fn,
        window_s=window_s, now=now,
        max_rows=max_rows, lookback_s=lookback_s, grace_s=grace_s)
    return out, db.log


def _mk(sandbox_rows, task_rows, activity_rows=None, last_error="",
        runtime_info=None):
    return _SweepDb(sandbox_rows, task_rows, activity_rows or [], last_error,
                    runtime_info=runtime_info)


def _task_updates(log):
    return [(s, a) for s, a in log if s.upper().startswith("UPDATE AGENT_TASKS")]


def _counts(out):
    """三个动作计数（段级失败、续租放弃单独断言，不参与逐项全等）。"""
    return {k: out[k] for k in ("task_desync", "orphan_sandbox", "slot_leaked")}


def test_sweep_converges_task_desync_when_sandbox_terminal():
    # sandbox 已 killed，task 仍 running → 收敛 task failed（task_state_desync）
    sandbox_rows = [("row1", "sbx1", "t1", "killed", "2026-11-27T08:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t1", "running", 0)])
    out, log = _run_sweep(db)
    assert out["task_desync"] == 1
    updates = _task_updates(log)
    assert updates, "必须收敛 agent_tasks 终态"
    assert db.tasks["t1"]["status"] == "failed"


def test_sweep_desync_waits_for_settle_grace_after_sandbox_killed():
    """收尾瞬时态不得误收敛：killed 刚落账 + 任务还在写消息 → 不是回报丢失。

    2026-12-22 实证（t_4fb3b1a6f4ad，runtime 3350）：worker 收尾顺序是
    「杀箱 → 报 killed（10:45:41）→ 报 complete-v2（10:45:48）」，sweeper 恰好
    在 10:45:47 跑了一轮，把马上要完成的任务收敛成 failed——complete 到达时任务
    已是终态，真实产物只剩在 task_messages 里。结算宽限要求终态行与任务最近
    执行消息双双静默超过 grace 才认定回报丢失。
    """
    sandbox_rows = [("row_g1", "sbx_g", "t_grace", "killed",
                     "2026-11-27T10:00:00+00:00", "p1", "")]
    activity_rows = [("t_grace", "2026-11-27T09:59:55+00:00")]  # 5s 前还在产出
    db = _mk(sandbox_rows, [("t_grace", "running", 0)], activity_rows)
    out, log = _run_sweep(db, grace_s=120)
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert not _task_updates(log), "收尾瞬时态不得改写任务"
    assert db.tasks["t_grace"]["status"] == "running"

    # 结算静默超过宽限后（此处直接推后 now 2 分钟）仍照常兜底收敛
    out2, log2 = _run_sweep(db, grace_s=120, now="2026-11-27T10:02:30+00:00")
    assert out2["task_desync"] == 1
    assert _task_updates(log2)
    assert db.tasks["t_grace"]["status"] == "failed"


def test_sweep_desync_grace_also_requires_quiet_task_activity():
    """终态行新鲜、执行消息陈旧也不收敛——两枚时间锚都要静默（与 silent timeout 同构）。"""
    sandbox_rows = [("row_g2", "sbx_g2", "t_grace2", "killed",
                     "2026-11-27T09:59:30+00:00", "p1", "")]
    activity_rows = [("t_grace2", "2026-11-27T06:00:00+00:00")]
    db = _mk(sandbox_rows, [("t_grace2", "running", 0)], activity_rows)
    out, log = _run_sweep(db, grace_s=120)
    assert out["task_desync"] == 0, "终态行未过宽限不得收敛"
    assert not _task_updates(log)


def test_sweep_ignores_stale_row_when_task_requeued_with_new_box():
    """QA 复审 Required-1：stale 是「被同 task 新沙箱取代」的正常态，不是异常终态。

    现场：sandbox setup 失败 requeue 复用同一 task_id 重建箱，runtime sandbox-status
    端点会把旧 running/creating 行置 stale。重试后任务真实在跑（新箱 running）——
    旧 stale 行 + task running 绝不触发 desync 误杀（#4371 反向误判）。
    """
    sandbox_rows = [
        ("row_s1", "sbx_old", "t_s", "stale", "2026-11-27T08:00:00+00:00", "p1", "2026-11-27T07:00:00+00:00"),
        ("row_s2", "sbx_new", "t_s", "running", "2026-11-27T09:59:00+00:00", "p1", "2026-11-27T08:30:00+00:00"),
    ]
    killed = []
    db = _mk(sandbox_rows, [("t_s", "running", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert killed == []
    assert not _task_updates(log)


def test_sweep_ignores_stale_row_even_without_open_box():
    """仅剩 stale 行（新箱尚未建/已终态）+ task 仍 live 也不误杀。

    任务可能仍排队待重建：desync 只认 killed/lost（真实异常终态）。
    """
    sandbox_rows = [("row_s3", "sbx_x", "t_s3", "stale", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_s3", "queued", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: True)
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert not _task_updates(log)


def test_sweep_kill_failed_row_with_live_task_retries_kill_not_desync():
    """kill_failed + 任务仍 live：只重试杀箱（归还平台资源），不把任务误判 failed。"""
    sandbox_rows = [("row_s4", "sbx_kf", "t_kf", "kill_failed", "2026-11-27T06:00:00+00:00", "p1", "")]
    killed = []
    db = _mk(sandbox_rows, [("t_kf", "running", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert out["task_desync"] == 0
    assert killed == ["sbx_kf"]
    assert not _task_updates(log)


def test_sweep_desync_exempts_task_with_newer_open_box():
    """killed 旧行 + 同 task 更新 live 新箱 + task running → 新箱在跑 = 任务活着，豁免 desync。

    新箱行由 B 判据独立评估（refresh 新鲜则整体不动）。
    """
    sandbox_rows = [
        ("row_d1", "sbx_d_old", "t_d", "killed", "2026-11-27T06:00:00+00:00", "p1", "2026-11-27T05:00:00+00:00"),
        ("row_d2", "sbx_d_new", "t_d", "running", "2026-11-27T09:59:00+00:00", "p1", "2026-11-27T08:00:00+00:00"),
    ]
    killed = []
    db = _mk(sandbox_rows, [("t_d", "running", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert killed == []
    assert not _task_updates(log)


def test_sweep_desync_still_fires_for_lost_state():
    """lost（平台侧已无此箱）与 killed 同为真实异常终态，task 仍 live 时照常收敛。"""
    sandbox_rows = [("row_l1", "sbx_l", "t_l", "lost", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_l", "dispatched", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: True)
    assert out["task_desync"] == 1
    assert _task_updates(log)


def test_sweep_scan_splits_live_and_terminal_windows():
    """QA 复审 F4：live 态与终态分两条查询，各自带自己的窗口与排序。

    终态行（killed/lost）无删除路径、随任务量单调累积；与 live 行共用一个 LIMIT 窗口时，
    累积终态行会把最老的 open 孤儿挤出窗口。live 查询按 created_at 升序（最老优先），
    终态查询按 last_refresh_at 下界 + 降序（只回看最近进入终态的行）。
    """
    sandbox_rows = [("row_q", "sbx_q", "t_q", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_q", "running", 0)])
    _, log = _run_sweep(db, kill_fn=lambda r: True)
    scans = [(s, a) for s, a in log if s.upper().startswith("SELECT ID, SANDBOX_ID")
             and "FROM GRAPE_T_CLOUD_SANDBOXES" in s.upper()]
    assert len(scans) == 2, f"live/终态必须分窗扫描，实际 {len(scans)} 条"
    live_sql, live_args = scans[0]
    term_sql, term_args = scans[1]
    live_sql, term_sql = live_sql.upper(), term_sql.upper()
    assert tuple(live_args) == ("creating", "running")
    assert "ORDER BY CREATED_AT ASC" in live_sql
    assert "COALESCE(LAST_REFRESH_AT" not in live_sql
    assert set(term_args[:-1]) == {"kill_failed", "killed", "lost"}
    # 终态窗口比较列必须裸写：任何包裹（COALESCE/函数）都会让
    # (state, last_refresh_at) 复合索引失效、退化成整表排序（CS4-15）。
    assert "COALESCE(LAST_REFRESH_AT" not in term_sql
    assert "AND LAST_REFRESH_AT >= ?" in term_sql
    assert "ORDER BY LAST_REFRESH_AT DESC" in term_sql
    assert "<=" not in term_sql  # 下界只往回看，不放宽到未来
    assert term_args[-1] == "2026-11-26T10:00:00+00:00"  # now - 24h 默认下界


def test_sweep_oldest_open_orphan_survives_terminal_row_accumulation():
    """QA 复审 F4 回归：终态行累积超过扫描上限时，最老 open 孤儿仍必须被回收。

    旧形态 `state IN (...) LIMIT 5000`：6000 条 killed 历史行占满窗口 → 老孤儿漏扫、
    兜底静默失效。
    """
    old = "2026-11-01T00:00:00+00:00"
    sandbox_rows = [("row_open", "sbx_orphan", "t_orphan", "running", old, "p1", old)]
    sandbox_rows += [(f"row_k{i}", f"sbx_k{i}", f"t_k{i}", "killed",
                      "2026-11-27T06:00:00+00:00", "p1", "2026-11-27T05:00:00+00:00")
                     for i in range(6000)]
    db = _mk(sandbox_rows, [("t_orphan", "failed", 0)])
    killed = []
    out, _ = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True,
                        max_rows=5000)
    assert killed == ["sbx_orphan"], "最老 open 孤儿不得被累积终态行挤出窗口"
    assert out["orphan_sandbox"] == 1


def test_sweep_kills_orphan_sandbox_and_returns_slot():
    # sandbox running + task failed + last_refresh 超阈值 → 杀箱 + 台账置非 live
    sandbox_rows = [("row2", "sbx2", "t2", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    killed = []
    db = _mk(sandbox_rows, [("t2", "failed", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert killed == ["sbx2"]
    assert out["orphan_sandbox"] == 1
    sb_updates = [s for s, _ in log
                  if s.upper().startswith("UPDATE GRAPE_T_CLOUD_SANDBOXES")]
    assert sb_updates, "必须把孤儿行置非 live（归还槽位）"
    assert db.sandbox[0]["state"] == "killed"


def test_sweep_kill_failure_counts_slot_leaked():
    sandbox_rows = [("row3", "sbx3", "t3", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t3", "failed", 0)])
    out, _ = _run_sweep(db, kill_fn=lambda r: False)
    assert out["slot_leaked"] == 1
    assert db.sandbox[0]["state"] == "kill_failed"


def test_sweep_does_not_touch_real_running():
    # task 非终态 + refresh 新鲜 → 不动（#4371 反向误判豁免）
    sandbox_rows = [("row4", "sbx4", "t4", "running", "2026-11-27T09:59:00+00:00", "p1", "")]
    killed = []
    db = _mk(sandbox_rows, [("t4", "running", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r) or True)
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert killed == []


def test_sweep_exempts_pending_self_report_task():
    """REQ-D14：pending_self_report 等自报态不判死，杀箱归任务侧收口。

    主控重启把执行中的 REMOTE 任务转成 pending_self_report，工作区仍在被使用；
    调度侧对该状态一律不判死（超时由 `_sweep_pending_self_report_timeouts` 收口）。
    沙箱侧若按它杀箱，写入层又被 DESYNC_TASK_STATES 挡回，只剩「箱被杀、任务不动」。
    这里沙箱与消息双双超窗（否则单靠消息腿也能豁免），断言不杀箱、不改任务。
    """
    sandbox_rows = [("row_p", "sbx_p", "t_p", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    activity_rows = [("t_p", "2026-11-27T06:00:00+00:00")]
    killed = []
    db = _mk(sandbox_rows, [("t_p", "pending_self_report", 0)], activity_rows)
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert killed == [], "等自报的任务不得被杀箱"
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert db.tasks["t_p"]["status"] == "pending_self_report"
    assert not _task_updates(log)


def test_sweep_reclaims_silent_timeout_stuck_running():
    """silent timeout 现场：task running + 沙箱停止续租 + 无执行消息 → 判终态 + 杀箱。

    这是 `started_at=null` 卡 running >1h 的沙箱侧兜底（task 侧无会话时年龄判定无法覆盖）。
    """
    sandbox_rows = [("row5", "sbx5", "t5", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    activity_rows = [("t5", "2026-11-27T06:00:00+00:00")]  # 最后执行消息也已超窗
    killed = []
    db = _mk(sandbox_rows, [("t5", "running", 0)], activity_rows)
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert killed == ["sbx5"]
    assert out["orphan_sandbox"] == 1 and out["task_desync"] == 1
    assert _task_updates(log)


def test_sweep_exempts_running_task_with_fresh_activity():
    """#4371 强化：沙箱 refresh 陈旧但任务仍在写执行消息 → 真实在跑，绝不判死。"""
    sandbox_rows = [("row6", "sbx6", "t6", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    activity_rows = [("t6", "2026-11-27T09:59:00+00:00")]  # 刚刚还有执行消息
    killed = []
    db = _mk(sandbox_rows, [("t6", "running", 0)], activity_rows)
    out, _ = _run_sweep(db, kill_fn=lambda r: killed.append(r) or True)
    assert killed == []
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}


def test_sweep_does_not_converge_queued_task_with_killed_box():
    """QA Required（CS3-08）：killed 旧行 + task queued（#4888 回队待重新认领）不误杀。

    queued 的 runtime_id=0，沙箱旧行只是回队前的历史残留；在重新认领/建箱前的等待
    窗口内，desync 不得把任务收敛成 failed。
    """
    sandbox_rows = [("row_qk", "sbx_qk", "t_qk", "killed", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_qk", "queued", 0)])
    out, log = _run_sweep(db, kill_fn=lambda r: True)
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}
    assert not _task_updates(log)


def test_sweep_desync_write_restricted_to_dispatched_running():
    """QA 复审 F2：收敛写只对 dispatched/running 命中。

    现场时序：写循环按 plan 行序执行，期间含其他箱的远程杀箱（秒级/分钟级）；读到快照后
    任务被 #4888 回队成 queued，写入 SQL 的 WHERE 若仍含 queued 就会把等重新调度的任务
    改写成 failed —— desync 误杀只剩写边界一个缺口。
    """
    sandbox_rows = [
        ("row_f2_orphan", "sbx_other", "t_other", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
        ("row_f2", "sbx_f2", "t_f2", "killed", "2026-11-27T06:00:00+00:00", "p1", ""),
    ]

    def _requeue_during_kill(row):
        # 模拟「杀别的箱」耗时期间，本任务被回队成 queued
        db.tasks["t_f2"]["status"] = "queued"
        return True

    db = _mk(sandbox_rows, [("t_f2", "running", 0), ("t_other", "failed", 0)])
    out, log = _run_sweep(db, kill_fn=_requeue_during_kill)
    updates = _task_updates(log)
    assert updates, "读后回队仍会尝试收敛"
    _sql, _args = updates[0]
    assert set(_args[4:]) == {"dispatched", "running"}, "写入集合必须排除 queued"
    assert "queued" not in _sql.lower().replace("?", "")
    assert out["task_desync"] == 0, "回队任务不得计入 desync"
    assert db.tasks["t_f2"]["status"] == "queued", "写入不得命中 queued 任务"


def test_sweep_event_not_converged_when_task_update_misses():
    """QA 复审 F8：任务收敛命中 0 行时，同分支事件收敛也必须放弃。

    现场时序：杀别的箱期间本任务被 #4888 回队成 queued，任务 UPDATE 的 WHERE 不含
    queued → 命中 0 行；若事件 UPDATE 不随任务命中门控，会把仍待重新调度任务的
    event 单侧置 failed，任务/事件再次分叉（下游按事件终态把重派任务当已失败）。
    """
    sandbox_rows = [
        ("row_f8_orphan", "sbx_f8_other", "t_f8_other", "running",
         "2026-11-27T06:00:00+00:00", "p1", ""),
        ("row_f8", "sbx_f8", "t_f8", "killed", "2026-11-27T06:00:00+00:00", "p1", ""),
    ]

    def _requeue_during_kill(row):
        db.tasks["t_f8"]["status"] = "queued"
        return True

    db = _mk(sandbox_rows,
             [("t_f8", "running", 51), ("t_f8_other", "failed", 52)])
    out, log = _run_sweep(db, kill_fn=_requeue_during_kill)
    assert _task_updates(log), "读后回队仍会尝试收敛任务"
    assert db.tasks["t_f8"]["status"] == "queued", "任务命中 0 行不得被改写"
    assert not db.event_updates, "任务命中 0 行时事件不得被单侧置 failed"
    assert out["task_desync"] == 0


def test_sweep_kills_outside_lock_scope():
    """QA 复审 F3：杀箱（平台远程调用）不得发生在任何游标/持锁范围内。

    否则 db_lock 持有时长 ≈ Σ逐箱远程杀箱耗时，锁随队列深度线性爬升（#3726 事故形态）。
    """
    sandbox_rows = [
        ("row_f3a", "sbx_f3a", "t_f3a", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
        ("row_f3b", "sbx_f3b", "t_f3b", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
    ]
    db = _mk(sandbox_rows, [("t_f3a", "failed", 0), ("t_f3b", "failed", 0)])
    inside = []

    def _kill(row):
        inside.append(db.cursor_open)
        return True

    out, _ = _run_sweep(db, kill_fn=_kill)
    assert out["orphan_sandbox"] == 2
    assert inside == [False, False], f"杀箱时游标仍打开：{inside}"


def test_sweep_skips_kill_when_box_was_renewed_after_decision():
    """CS7-10：决策快照之后 worker 续租 → 杀箱前复核看到新租约，放弃杀箱与写入。

    复核是本单唯一的防误杀隔离：没有它，kill 会销毁仍在执行任务的沙箱环境。
    """
    sandbox_rows = [("row_rn", "sbx_rn", "t_rn", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    killed = []
    db = _mk(sandbox_rows, [("t_rn", "failed", 0)])

    def _renew(state):
        # worker 在「读+决策」与「杀箱」之间续租：state 仍 live，只前进 last_refresh_at
        state.sandbox[0]["last_refresh_at"] = "2026-11-27T09:58:00+00:00"

    db.on_recheck = _renew
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert killed == [], "续租过的活箱不得被杀"
    assert out["renewed_skipped"] == 1
    assert out["orphan_sandbox"] == 0
    assert not [s for s, _ in log if s.upper().startswith("UPDATE GRAPE_T_CLOUD_SANDBOXES")], \
        "放弃的行不得写台账（否则活箱被记账成 killed）"
    assert db.sandbox[0]["state"] == "running"


def test_sweep_rechecks_each_box_right_before_killing():
    """CS7-10 残余：逐箱复核，杀前面箱的耗时期间后面箱续租也要放弃。

    批量复核在 kill 前一次性读完全部行时，第二箱的结论会在第一箱的远程 kill 期间过期，
    刚续租的活箱仍被销毁；只有把回读放在每个箱的 kill 之前才覆盖这段间隔。
    """
    sandbox_rows = [
        ("row_a", "sbx_a", "t_a", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
        ("row_b", "sbx_b", "t_b", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
    ]
    killed = []
    db = _mk(sandbox_rows, [("t_a", "failed", 0), ("t_b", "failed", 0)])

    def _kill(row):
        killed.append(row.get("sandbox_id"))
        if row.get("id") == "row_a":
            # 杀第一箱的远程耗时期间，第二箱的 worker 完成续租
            db.sandbox[1]["last_refresh_at"] = "2026-11-27T09:58:00+00:00"
        return True

    out, log = _run_sweep(db, kill_fn=_kill)
    assert killed == ["sbx_a"], "第二箱在复核时已续租，不得杀"
    assert out["renewed_skipped"] == 1
    assert out["orphan_sandbox"] == 1
    assert db.sandbox[1]["state"] == "running"


def test_sweep_orphan_task_renewal_keeps_task_running():
    """QA F1：orphan_task 的续租放弃必须门控任务/事件收敛，不只是台账写。

    沙箱与执行消息双双超窗 → 判 orphan_task；复核时 worker 续租（last_refresh_at 推进）
    → 任务仍存活，整项跳过：不得写 agent_tasks / events，也不得计入 desync。
    """
    sandbox_rows = [("row_ot", "sbx_ot", "t_ot", "running",
                     "2026-11-27T06:00:00+00:00", "p1", "")]
    activity_rows = [("t_ot", "2026-11-27T06:00:00+00:00")]
    killed = []
    db = _mk(sandbox_rows, [("t_ot", "running", 0)], activity_rows)

    def _renew(state):
        state.sandbox[0]["last_refresh_at"] = "2026-11-27T09:58:00+00:00"

    db.on_recheck = _renew
    out, log = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert killed == []
    assert out["renewed_skipped"] == 1
    assert out["task_desync"] == 0
    assert db.tasks["t_ot"]["status"] == "running", "已续租的活任务不得被判 failed"
    assert not _task_updates(log), "续租放弃时不得写 agent_tasks"
    assert not db.event_updates


def test_sweep_persists_killed_ledger_when_recheck_read_fails():
    """QA F2：单箱复核读失败只让该箱本轮不动，已杀成功箱的台账仍须落账。

    否则段级中止让已销毁箱台账停在 running，下轮对已销毁箱重杀 → kill_failed +
    slot_leaked 假阳性。
    """
    sandbox_rows = [
        ("row_a", "sbx_a", "t_a", "running", "2026-11-27T06:00:00+00:00", "p1",
         "2026-11-27T05:00:00+00:00"),
        ("row_b", "sbx_b", "t_b", "running", "2026-11-27T06:00:00+00:00", "p1",
         "2026-11-27T06:00:00+00:00"),
    ]
    killed = []
    db = _mk(sandbox_rows, [("t_a", "failed", 0), ("t_b", "failed", 0)])
    calls = {"n": 0}

    def _fail_on_second(state):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("recheck read down")

    db.on_recheck = _fail_on_second
    out, _ = _run_sweep(db, kill_fn=lambda r: killed.append(r.get("sandbox_id")) or True)
    assert killed == ["sbx_a"], "第一箱复核通过后被杀；第二箱复核读失败不得动手"
    assert db.sandbox[0]["state"] == "killed", "已杀箱的台账必须落账"
    assert db.sandbox[1]["state"] == "running", "复核读失败的第二箱本轮不动"
    assert out["orphan_sandbox"] == 1
    assert out["failed"].get("recheck") == 1


def test_sweep_segment_failure_differs_from_empty_round():
    """CS3-02：读段失败必须留下失败计数，不能与「本轮无孤儿」同形（全零）。"""
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    @contextlib.contextmanager
    def _broken_cf():
        raise RuntimeError("db down")
        yield  # pragma: no cover

    out = sw.sweep_sandbox_orphans_once(
        cursor_factory=_broken_cf, commit=lambda: None, kill_fn=lambda r: True,
        window_s=1800, now="2026-11-27T10:00:00+00:00", max_rows=10, lookback_s=86400)
    assert out["failed"] == {"sandbox_read": 1}
    assert _counts(out) == {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0}


def test_sweep_writes_audit_rows_for_converge_and_reclaim(monkeypatch):
    """C3：系统自动收敛与回收必须留审计行，detail 可还原 task/沙箱/原因/前后状态。"""
    from src.domains.mgmt import public as mg

    events = []
    monkeypatch.setattr(mg, "log_audit",
                        lambda et, **kw: events.append((et, kw)))
    sandbox_rows = [
        ("row_au1", "sbx_au1", "t_au1", "killed", "2026-11-27T06:00:00+00:00", "p1", ""),
        ("row_au2", "sbx_au2", "t_au2", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
        ("row_au3", "sbx_au3", "t_au3", "running", "2026-11-27T06:00:00+00:00", "p1", ""),
    ]
    db = _mk(sandbox_rows, [("t_au1", "running", 0), ("t_au2", "failed", 0), ("t_au3", "failed", 0)])

    def _kill(row):
        return row["sandbox_id"] != "sbx_au3"  # au3 杀箱失败 → 槽位泄漏

    out, _ = _run_sweep(db, kill_fn=_kill)
    assert out["task_desync"] == 1 and out["orphan_sandbox"] == 2 and out["slot_leaked"] == 1

    by_event = {}
    for et, kw in events:
        by_event.setdefault(et, []).append(kw)
    desync = by_event["task_state_desync_converged"][0]["detail"]
    assert desync["task_id"] == "t_au1"
    assert desync["sandbox_id"] == "sbx_au1"
    assert desync["reason"] == "sandbox_terminal_task_nonterminal"
    assert (desync["from"], desync["to"]) == ("running", "failed")

    reclaimed = by_event["sandbox_orphan_reclaimed"][0]["detail"]
    assert reclaimed["sandbox_id"] == "sbx_au2" and reclaimed["task_id"] == "t_au2"
    assert (reclaimed["from"], reclaimed["to"]) == ("running", "killed")
    assert reclaimed["reason"].startswith("task_terminal")

    leaked = by_event["sandbox_slot_leaked"][0]["detail"]
    assert leaked["sandbox_id"] == "sbx_au3"
    assert (leaked["from"], leaked["to"]) == ("running", "kill_failed")


def test_sweep_desync_releases_busy_slot():
    """QA Required（CS4-21）：收敛 running 任务时同事务释放引擎槽，防僵尸 busy_slots。"""
    sandbox_rows = [("row_rel", "sbx_rel", "t_rel", "killed", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_rel", "running", 0, 77)])
    out, log = _run_sweep(db, kill_fn=lambda r: True)
    assert out["task_desync"] == 1
    release = [s for s, _ in log if "BUSY_SLOTS" in s.upper()]
    assert release, "收敛写必须调用 release_busy_slot 归还引擎槽"


def test_sweep_kill_failure_keeps_single_bounded_reason():
    """杀失败只保留最新原因并截断；不得刷新 last_refresh_at（不是续租）。"""
    sandbox_rows = [("row_b1", "sbx_b1", "t_b1", "running", "2026-11-27T06:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_b1", "failed", 0)], last_error="previous")
    out, log = _run_sweep(db, kill_fn=lambda r: False)
    assert out["slot_leaked"] == 1
    assert not [s for s, _ in log if "||" in s], "SQL 不得使用 `||` 拼接"
    appends = [(s, a) for s, a in log
               if s.upper().startswith("UPDATE GRAPE_T_CLOUD_SANDBOXES") and "KILL_FAILED" in s.upper()]
    assert appends, "杀失败必须写 kill_failed/lost"
    _sql, args = appends[0]
    assert "last_refresh_at" not in _sql, "杀失败不是续租，不能刷新 last_refresh_at"
    assert "kill failed" in str(args)
    assert "previous" not in str(args), "错误只保留最新一次，不能无限追加"


# ── _default_kill_fn：真实配置链路（DB 形状 → normalize → build_provider → kill） ──

class _FakeProvider:
    def __init__(self, config, result):
        self.config = config
        self.result = result
        self.killed = []

    def kill_sandbox(self, sandbox_id):
        self.killed.append(sandbox_id)
        return self.result


class _FakeAdapter:
    """模拟 cubesandbox：normalize 把 endpoint→api_url、展平 extra_config。"""

    def __init__(self, result=True):
        self.result = result
        self.normalized = None
        self.provider = None

    def normalize_db_config(self, db_row):
        self.normalized = db_row
        cfg = {
            "platform": db_row.get("platform"),
            "name": db_row.get("name") or "cube",
            "api_url": db_row.get("endpoint", ""),
            "api_key": db_row.get("api_key", ""),
            "max_sandboxes": db_row.get("max_sandboxes", 10),
            "provider_id": db_row.get("provider_id"),
        }
        cfg.update(db_row.get("extra_config") or {})
        return cfg

    def build_provider(self, *, audit, credential, seccomp, alert_engine, config):
        self.provider = _FakeProvider(config, self.result)
        return self.provider


def _patch_kill_env(monkeypatch, adapter):
    from src.domains.mgmt import public as mg
    from src.domains.runtime.agents.sandbox import backends

    monkeypatch.setattr(mg, "sandbox_provider_kill_config", lambda pid: {
        "platform": "cubesandbox",
        "endpoint": "https://cube.example",
        "api_key": "k",
        "provider_id": pid,
        "max_sandboxes": 4,
        "extra_config": {"sandbox_domain": "s.example", "timeout": 30},
    })
    monkeypatch.setattr(backends, "get_adapter",
                        lambda p: adapter if p == "cubesandbox" else None)


def test_default_kill_fn_normalizes_db_config_and_honors_provider_false(monkeypatch):
    """回归：原始 DB 形状（endpoint + 嵌套 extra_config）不得直接喂 Provider。

    Provider.kill_sandbox 返回 False 时，必须如实返回 False（不得像
    CubeSandboxAdapter.kill_sandbox 那样恒 True 造成假回收/槽位泄漏）。
    生产者不返回 ``name``：杀箱路径若补空串会覆盖 adapter 的默认名，故断言该键缺席。
    """
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    ad = _FakeAdapter(result=False)
    _patch_kill_env(monkeypatch, ad)

    assert sw._default_kill_fn({"provider_id": "p1", "sandbox_id": "sbx1"}) == (
        False, "provider_returned_false")
    assert ad.normalized["endpoint"] == "https://cube.example"
    assert "name" not in ad.normalized, "生产侧不返回 name，不得伪造空串覆盖 adapter 默认"
    assert ad.provider.config["api_url"] == "https://cube.example"
    assert ad.provider.config["name"] == "cube"          # adapter 默认生效
    assert ad.provider.config["max_sandboxes"] == 4      # provider 容量原值透传
    assert ad.provider.config["provider_id"] == "p1"
    assert ad.provider.config["sandbox_domain"] == "s.example"
    assert ad.provider.config["timeout"] == 30
    assert "extra_config" not in ad.provider.config
    assert ad.provider.killed == ["sbx1"]


def test_default_kill_fn_returns_true_only_when_provider_kill_succeeds(monkeypatch):
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    ad = _FakeAdapter(result=True)
    _patch_kill_env(monkeypatch, ad)
    assert sw._default_kill_fn({"provider_id": "p1", "sandbox_id": "sbx2"}) == (True, "")
    assert ad.provider.config["api_url"] == "https://cube.example"


def test_default_kill_fn_missing_config_or_adapter_is_false(monkeypatch):
    from src.domains.mgmt import public as mg
    from src.domains.runtime.agents.sandbox import backends
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    monkeypatch.setattr(mg, "sandbox_provider_kill_config", lambda pid: {})
    assert sw._default_kill_fn({"provider_id": "p1", "sandbox_id": "sbx3"}) == (
        False, "provider_config_missing")

    monkeypatch.setattr(mg, "sandbox_provider_kill_config", lambda pid: {
        "platform": "unknown", "endpoint": "x", "api_key": "k", "extra_config": {}})
    monkeypatch.setattr(backends, "get_adapter", lambda p: None)
    assert sw._default_kill_fn({"provider_id": "p1", "sandbox_id": "sbx3"}) == (
        False, "adapter_unavailable")


# ── 续租回写台账（REQ-D03 活性信号写侧生产者） ──────────────────────────

def test_sandbox_refresh_reports_lease_to_control_plane():
    """续租必须回写主控台账：孤儿判据的 ``last_refresh_at`` 此前无写侧生产者。

    同时断言携带 ``agent_installed=1``：上报端点无条件覆盖该列，缺省值会把建箱后写下的
    安装态每轮抹成 0（CS3-08）。
    """
    from src.domains.runtime.agents.sandbox.backends.cloud_base import CloudSandboxBase

    seen = []

    class _Sandbox(CloudSandboxBase):
        def _do_refresh(self, duration=None):
            seen.append(("refresh", duration))

    sb = _Sandbox(issue_id="4809", repo_key="grape-dev/grape", provider_name="cube",
                  state_reporter=lambda **kw: seen.append(
                      ("report", kw["state"], kw.get("agent_installed"))))
    sb._sandbox_id = "sbx_lease"
    sb.refresh(600)
    assert seen[0] == ("refresh", 600)
    assert ("report", "running", 1) in seen, \
        "续租上报须带 running 与已安装态，否则会覆盖 agent_installed"


# ── cleanup：started_at=null 回退 created_at 计龄 ───────────────────────

def test_cleanup_running_with_null_started_at_uses_created_at():
    """started_at 为空 + 有会话 + 无执行消息 → 用 created_at 计龄回收（#4809 根因）。"""
    from datetime import datetime, timedelta, timezone
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.engine import cleanup

    rt = 9809
    tid = "t_4809cleanup"
    old = (datetime.now(timezone.utc) - timedelta(minutes=180)).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO agent_runtimes (id, name, credential_id, status, "
                  "healthy, installed, busy_slots, max_concurrent) "
                  "VALUES (?,?,0,'online',1,1,1,4)", (rt, "4809-engine"))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, "
            "runtime_session_id, started_at, created_at) "
            "VALUES (?, 'sess4809', ?, '4809/repo', 'coding', 'issue_opened', 'running', "
            "'x','','{}','{}','#4809','sess-rt',NULL,?)",
            (tid, rt, old))
        db.commit()
    try:
        cleanup.sweep_stuck_agent_tasks_once(queued_stale_minutes=180,
                                            dead_runtime_minutes=30,
                                            long_running_minutes=360,
                                            idle_running_minutes=120)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM agent_tasks WHERE id=?", (tid,))
            assert c.fetchone()[0] == "failed"
            c.execute("SELECT busy_slots FROM agent_runtimes WHERE id=?", (rt,))
            assert c.fetchone()[0] == 0
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (rt,))
            db.commit()


# ── 指标 ────────────────────────────────────────────────────────────────

def test_orphan_metrics_install_and_record():
    from prometheus_client import CollectorRegistry
    from src.kernel import sandbox_orphan_metrics as m

    reg = CollectorRegistry()
    assert m.install(reg) is True
    assert m.install(reg) is False  # 同 registry 重复安装幂等
    # record 未安装/已安装都不得抛
    m.record_orphan_sandbox_running("running")
    m.record_task_state_desync("sandbox_terminal_task_running")
    m.record_sandbox_slot_leaked("kill_failed")
    # 段级失败计数：空白轮次与对账失效必须能分开告警（CS3-02）。
    m.record_sweep_failure("sandbox_read")


# ── QA CS3-01 / CS4-15 整改的回归缺口：配置面故障归因与复合索引迁移 ──

def test_default_kill_fn_config_errors_become_kill_reason(monkeypatch):
    """kill_config 的配置面降级（config_errors）必须成为 kill 失败原因（QA CS3-01）。"""
    from src.domains.mgmt import public as mg
    from src.domains.runtime.agents.sandbox import backends
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    ad = _FakeAdapter(result=False)
    monkeypatch.setattr(mg, "sandbox_provider_kill_config", lambda pid: {
        "platform": "cubesandbox", "endpoint": "https://cube.example",
        "api_key": "", "provider_id": pid, "max_sandboxes": 4,
        "extra_config": {}, "config_errors": ["api_key_decrypt_failed"]})
    monkeypatch.setattr(backends, "get_adapter",
                        lambda p: ad if p == "cubesandbox" else None)
    rv = sw._default_kill_fn({"provider_id": "p1", "sandbox_id": "sbx1"})
    assert rv == (False, "api_key_decrypt_failed")
    assert ad.provider.killed == ["sbx1"], "配置降级不阻断 kill 尝试（可能仍可用）"

    # 成功路径不消费原因
    ad2 = _FakeAdapter(result=True)
    monkeypatch.setattr(backends, "get_adapter",
                        lambda p: ad2 if p == "cubesandbox" else None)
    assert sw._default_kill_fn({"provider_id": "p1", "sandbox_id": "sbx2"}) == (True, "")


def test_sweep_slot_leaked_label_carries_kill_reason(monkeypatch):
    """slot_leaked 的 reason 标签承载 kill 失败归因（QA CS3-01）。"""
    from src.kernel import sandbox_orphan_metrics as metrics

    labels = []
    monkeypatch.setattr(metrics, "record_sandbox_slot_leaked",
                        lambda reason="": labels.append(reason))
    sandbox_rows = [("row_k", "sbx_k", "t_k", "running",
                     "2026-11-27T08:00:00+00:00", "p1", "")]
    db = _mk(sandbox_rows, [("t_k", "running", 0)])
    out, _ = _run_sweep(
        db, kill_fn=lambda r: (False, "provider_config_error:extra_config_parse_failed"))
    assert out["slot_leaked"] == 1
    assert labels == ["provider_config_error:extra_config_parse_failed"]


def test_kill_config_flags_and_logs_provider_faults(monkeypatch, caplog):
    """kill_config 两处降级必须出声并带出 config_errors（QA CS3-01）。"""
    import logging
    import sqlite3 as _sqlite3

    caplog.set_level(logging.WARNING, logger="devops-bot")
    from src.domains.mgmt import public as mg

    conn = _sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE grape_t_sandbox_provider_config (platform TEXT, "
                  "endpoint TEXT, api_key_enc TEXT, extra_config TEXT, id TEXT, "
                  "max_sandboxes INTEGER)")
    conn.execute("INSERT INTO grape_t_sandbox_provider_config VALUES "
                 "('cubesandbox', 'https://e', 'not!a!token', '{bad json', 'p1', 4)")

    class _Cur:
        def __init__(self, c):
            self._c = c

        def execute(self, sql, args=None):
            sql = sql.replace("%s", "?")  # kill_config 用 pyformat 占位
            self._rows = self._c.execute(sql, args or ()).fetchall()

        def fetchone(self):
            return self._rows[0] if self._rows else None

    class _Registry:
        def cursor(self, domain):
            class _Ctx:
                def __enter__(self):
                    return _Cur(conn)

                def __exit__(self, *a):
                    return False
            return _Ctx()

    monkeypatch.setattr(mg, "db_registry", _Registry())
    out = mg.sandbox_provider_kill_config("p1")
    assert out["config_errors"] == ["api_key_decrypt_failed",
                                    "extra_config_parse_failed"]
    assert out["api_key"] == "" and out["extra_config"] == {}
    warnings = " | ".join(r.getMessage() for r in caplog.records)
    assert "decrypt api_key failed" in warnings
    assert "parse extra_config failed" in warnings


def test_state_refresh_index_migration_creates_and_verifies(monkeypatch):
    """复合索引迁移 202612160003：建索引幂等 + post_check 在位校验（QA CS4-15）。"""
    import sqlite3 as _sqlite3

    from src.domains.runtime.migrations import cloud_sandboxes_state_refresh_index as mig

    conn = _sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE grape_t_cloud_sandboxes (id TEXT, state TEXT, "
                  "last_refresh_at TEXT)")

    class _Lock:
        def __enter__(self):
            return None

        def __exit__(self, *a):
            return False

    class _Db:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    monkeypatch.setattr("src.kernel.owner_db.db_pair", lambda domain: (_Db(), _Lock()))
    monkeypatch.setattr("src.kernel.table_ownership.should_skip", lambda t: False)

    mig.ensure_cloud_sandboxes_state_refresh_index()
    mig.ensure_cloud_sandboxes_state_refresh_index()  # 幂等：二次执行不抛
    idx = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' "
        "AND name='idx_cloud_sandboxes_state_refresh'").fetchone()
    assert idx, "复合索引 (state, last_refresh_at) 必须建出"
    mig.verify_cloud_sandboxes_state_refresh_index()  # post_check 通过不抛


def test_orphan_window_defaults_from_sweep_interval(monkeypatch):
    """REQ-D14：孤儿窗口缺省与扫描周期同源派生（2 × SWEEPER_INTERVAL_SECONDS）。

    旧形态两处独立常量：运维把周期调到 >=1800 后续租间隔 >= 判死窗口，真实在跑的箱
    被误回收（#4371 反向误判）。显式 CLOUD_SANDBOX_ORPHAN_WINDOW_S 仍最高优先。
    """
    from src.kernel import sandbox_orphan as so

    cases = [
        # (interval env, window env, expected)
        (None, None, 1800),                       # 默认 900 周期 -> 1800
        ("3600", None, 7200),                     # 周期调大 -> 窗口跟着抬高
        ("60", None, 900),                         # 小周期不缩窗（2×周期 < 900 时取 900 下限防误杀）
        ("bad", None, 1800),                       # 非法周期回退默认
        (None, "999", 999),                        # 显式窗口优先
        ("3600", "900", 900),                      # 显式窗口盖过派生值
    ]
    for iv, wv, expected in cases:
        monkeypatch.delenv("SWEEPER_INTERVAL_SECONDS", raising=False)
        monkeypatch.delenv("CLOUD_SANDBOX_ORPHAN_WINDOW_S", raising=False)
        if iv is not None:
            monkeypatch.setenv("SWEEPER_INTERVAL_SECONDS", iv)
        if wv is not None:
            monkeypatch.setenv("CLOUD_SANDBOX_ORPHAN_WINDOW_S", wv)
        assert so.orphan_window_s() == expected, (iv, wv, so.orphan_window_s())


def test_orphan_reason_window_default_derives_from_interval(monkeypatch):
    """F2：reason 函数的 window_s 缺省走 orphan_window_s()（与扫描周期同源派生）。

    旧形态缺省是固定 1800：调大周期后 reason 函数仍按 1800 判死。派生口径下
    SWEEPER_INTERVAL_SECONDS=7200 的窗口是 14400s——3h 陈旧不判死、默认口径判死，
    两条对照证明缺省真的走了派生链。
    """
    from src.kernel import sandbox_orphan as so

    now = "2026-11-27T10:00:00+00:00"
    three_hours_ago = "2026-11-27T07:00:00+00:00"
    monkeypatch.delenv("CLOUD_SANDBOX_ORPHAN_WINDOW_S", raising=False)

    monkeypatch.setenv("SWEEPER_INTERVAL_SECONDS", "7200")  # 派生窗口 14400s
    assert so.sandbox_orphan_reason(
        state="running", task_status="completed",
        last_refresh_at=three_hours_ago, now_iso=now) == ""  # 3h < 14400s：不判死

    monkeypatch.delenv("SWEEPER_INTERVAL_SECONDS", raising=False)  # 缺省 1800
    assert so.sandbox_orphan_reason(
        state="running", task_status="completed",
        last_refresh_at=three_hours_ago, now_iso=now) != ""  # 3h > 1800s：判死

    monkeypatch.setenv("SWEEPER_INTERVAL_SECONDS", "7200")
    assert so.stale_running_orphan_reason(
        task_status="running", last_refresh_at=three_hours_ago,
        last_activity_at=three_hours_ago, now_iso=now) == ""
    monkeypatch.delenv("SWEEPER_INTERVAL_SECONDS", raising=False)
    assert so.stale_running_orphan_reason(
        task_status="running", last_refresh_at=three_hours_ago,
        last_activity_at=three_hours_ago, now_iso=now) != ""


# ── Issue #7484：台账 provider_id 缺失的解析与留痕 ─────────────────────

def test_sweep_resolves_missing_provider_id_from_task_runtime_info():
    """空 provider_id 行先按任务 runtime_info 锚解析，再杀箱并把归属回写台账。"""
    import json

    sandbox_rows = [("row_pid", "sbx_pid", "t_pid", "running",
                     "2026-11-27T06:00:00+00:00", "", "")]
    db = _mk(sandbox_rows, [("t_pid", "failed", 0, 42)],
             runtime_info={42: json.dumps({"provider_id": "prov-7484",
                                           "platform": "devbox-demo"})})
    seen = []
    out, _log = _run_sweep(
        db, kill_fn=lambda r: seen.append(r.get("provider_id")) or True)
    assert seen == ["prov-7484"], "解析出的 provider_id 必须传给 kill"
    assert db.sandbox[0]["provider_id"] == "prov-7484", "解析结果必须回写台账"
    assert db.sandbox[0]["state"] == "killed"
    assert db.sandbox[0]["kill_attempts"] == 1, "成功回收也要留下尝试计数"
    assert out["orphan_sandbox"] == 1


def test_sweep_resolves_missing_provider_id_from_runtime_info_platform(monkeypatch):
    """runtime_info 无 provider 锚时按平台名唯一匹配；台账 provider 列（凭据名）不作平台键。"""
    import json

    from src.domains.mgmt import public as mgmt_public

    seen = []

    def _by_platform(platform):
        seen.append(platform)
        return "prov-platform" if platform == "cubesandbox" else ""

    monkeypatch.setattr(mgmt_public, "sandbox_provider_id_by_platform", _by_platform)
    sandbox_rows = [("row_plat", "sbx_plat", "t_plat", "running",
                     "2026-11-27T06:00:00+00:00", "", "")]
    db = _mk(sandbox_rows, [("t_plat", "failed", 0, 42)],
             runtime_info={42: json.dumps({"platform": "cubesandbox"})})
    killed = []
    out, _log = _run_sweep(
        db, kill_fn=lambda r: killed.append(r.get("provider_id")) or True)
    assert seen == ["cubesandbox"]
    assert killed == ["prov-platform"], "平台兜底解析结果必须传给 kill"
    assert db.sandbox[0]["provider_id"] == "prov-platform"
    assert out["orphan_sandbox"] == 1


def test_resolve_empty_provider_ids_ignores_ledger_provider_name(monkeypatch):
    """台账 provider 列是凭据名，不能喂给按 platform 列匹配的查询。"""
    from src.domains.mgmt import public as mgmt_public
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    seen = []
    monkeypatch.setattr(mgmt_public, "sandbox_provider_id_by_platform",
                        lambda platform: seen.append(platform) or "prov-wrong")
    monkeypatch.setattr(sw, "_runtime_info_anchors", lambda *a, **k: {})
    rows = [{"id": "r1", "task_id": "t1", "provider_id": "",
             "provider": "cubesandbox-cred"}]
    resolved = sw._resolve_empty_provider_ids(rows, {"t1": {"runtime_id": 7}}, None)
    assert resolved == []
    assert seen == [], "无 runtime_info 平台名时不得用台账凭据名兜底"


def test_sweep_unresolvable_provider_id_still_counts_kill_attempt():
    """解析不出归属也必须尝试 kill 并计数留痕，不得静默留存（kill_attempts>0）。"""
    sandbox_rows = [("row_nop", "sbx_nop", "t_nop", "running",
                     "2026-11-27T06:00:00+00:00", "", "")]
    db = _mk(sandbox_rows, [("t_nop", "failed", 0)])

    def _kill(row):
        assert row.get("provider_id") == "", "无锚时不得凭空填 provider_id"
        return False, "missing_provider_or_sandbox_id"

    out, _log = _run_sweep(db, kill_fn=_kill)
    assert db.sandbox[0]["state"] == "kill_failed"
    assert db.sandbox[0]["kill_attempts"] == 1
    assert out["slot_leaked"] == 1


def test_default_kill_fn_empty_provider_reports_missing_without_db():
    from src.domains.runtime.engine import sandbox_orphan_sweep as sw

    assert sw._default_kill_fn({"provider_id": "", "sandbox_id": "sbx"}) == (
        False, "missing_provider_or_sandbox_id")
