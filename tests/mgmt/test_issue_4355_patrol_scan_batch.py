"""Issue #4355：巡检测 completed 窗慢扫描 —— 轮内批量证据 + 分查询计时。

分层（与 test_issue_3813_patrol_scan_cost.py 同款原则）：
- SQL 形状 / 双方言：named query 文本 + `translate_sql`（MySQL 方言）断言，不连真库。
- 归因 / 批量化：真实 SQLite 测试库（conftest init_database）+ 读口计数探针。
- 语义等价（本文件的核心）：同一份数据分别走「逐候选单行查询」与「轮内批量证据」
  两条路径，findings 必须逐字段相同——批量化只许改成本，不许改判定。

验收对齐（Issue #4355 Spec）：
- AC② 分查询计时：detect_broken_chains 的 timings 分段键齐备且单调可加；
- AC③ 分页/探针计划：候选分页与 completed 探针 EXPLAIN 命中复合索引（SQLite 侧）；
  MySQL 侧按 Spec 走复合游标 + FORCE INDEX（单页 500 行 107.5ms vs 原 id 键集
  2.9ms，代价与依据见 _iter_completed_tasks docstring，本文件用一条断言把该
  「按 Spec 保留、待拍板」的形态钉住，防后续被无声改回）；
- AC④ 零候选轮：仍为 5 条常量级 LIMIT 1 探针，批量预取一条都不发；
- AC⑤ 回归：批量化前后 findings 完全等价 + 单查询回退路径（预取失败）行为不变。
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import src.kernel.session_manager as _sm
import src.domains.runtime.public as rt_pub
from src.api import patrol as patrol_mod
from patrol_fakes import FakeDb

REPO = "gitcode:test/scan4355"

_RUNTIME_CFG = {"lookback_mode": "runtime", "confirm_minutes": 10,
                "interval_seconds": 300, "compensate_enabled": False}


def _iso(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _space(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
            ).strftime("%Y-%m-%d %H:%M:%S")


# ====== AC③ 分页形态的实测依据必须留在源码里 ======


def test_paging_form_tradeoff_is_documented():
    # 分页形态（复合游标 + FORCE INDEX）是为满足 AC③ 选的，但生产实测单页 107.5ms
    # （TEXT 前缀索引 → Using filesort），比 id 键集的 2.9ms 慢——两者冲突的事实与
    # 代价必须写进 docstring，后续要回退或调优时不必重新踩一遍（丢了就等于重测）。
    doc = patrol_mod._iter_completed_tasks.__doc__ or ""
    assert "复合游标" in doc or "(completed_at, id)" in doc, doc[:200]
    assert "filesort" in doc, "必须记录「本形态在 MySQL 上仍有 filesort」这一实测结论"
    assert "107.5ms" in doc and "2.9ms" in doc, "必须保留两种形态的单页实测数字作为对比依据"


# ====== AC④ 零候选轮：批量预取一条都不发 ======


def _md(hours: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def _batched_queries(fake) -> list:
    return [sql for sql, _ in fake.executed
            if " IN (" in sql and ("FROM issue" in sql or "FROM events" in sql
                                   or "FROM agent_tasks" in sql)]


def test_zero_candidate_round_keeps_five_probes_and_no_batch_prefetch():
    # 零候选短路轮：探针恒 5 条 LIMIT 1；批量预取（IN 分块）一条都不许发——
    # 否则「空窗轮常量级成本」这条 #3813 的成果会被 #4355 的预取吃掉。
    fake = FakeDb()      # 无脚本行 = 五路探针全空（真库语义：无候选）
    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        stats = patrol_mod.run_patrol_once("runtime")
    selects = [sql for sql, _ in fake.executed if sql.lstrip().upper().startswith("SELECT")]
    probes = [sql for sql in selects if "LIMIT 1" in sql]
    assert len(probes) == 5, f"零候选轮探针必须恒 5 条，实际 {len(probes)}: {selects}"
    assert not _batched_queries(fake), f"零候选轮不得发批量预取，实际: {_batched_queries(fake)}"
    assert stats["duration_ms"] >= 0


# ====== 真实 SQLite 测试库：批量读口 + 语义等价 ======


def _connect() -> sqlite3.Connection:
    con = sqlite3.connect(os.environ["DEVOPS_DB_PATH"])
    con.row_factory = sqlite3.Row
    return con


def _wipe(con) -> None:
    for tbl in ("agent_tasks", "events", "issue", "grape_t_patrol_findings"):
        con.execute(f"DELETE FROM {tbl}")


def _seed_issue(con, num, status="processing", stage="coding", parent="", sub=0):
    con.execute(
        "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, stage,"
        " parent_issue_id, is_subtask_mode, vcs_exists, org_context_snapshot_id)"
        " VALUES ('u1','bot',?,?,?,?,?,?,1,'')",
        (REPO, str(num), status, stage, parent, sub))


def _seed_task(con, tid, issue_num, agent="coding",
               completed_minutes_ago: "int | None" = 60,
               result_text="", event_seq=0, created_minutes_ago=120, status="completed"):
    con.execute(
        "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id,"
        " repo_key, agent_type, prompt, status, result_text, completed_at, created_at, attempts)"
        " VALUES (?,?,0,?,?,?,?,?,?,?,?,?,0)",
        (tid, "sess-1", event_seq, f"#{issue_num}", REPO, agent, "p",
         status, result_text,
         _iso(completed_minutes_ago) if completed_minutes_ago is not None else None,
         _space(created_minutes_ago)))


def _seed_event(con, seq, issue_num, agent="qa", status="queued", payload=None,
                created_minutes_ago=30, event_type="a2a_event"):
    con.execute(
        "INSERT INTO events (seq, repo_key, event_type, issue_id, payload, agent_type,"
        " status, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (seq, REPO, event_type, f"#{issue_num}", json.dumps(payload or {}), agent,
         status, _space(created_minutes_ago)))


def _seed_scan_fixture(con) -> None:
    """覆盖各判定支路：终态 / 结构化 handoff / L1 / L2 / 子任务链 / 无证据。

    时间基准：任务 60 分钟前完成，证据事件 30 分钟前发生（在完成之后）。
    """
    _wipe(con)
    # ① 终态 issue（cancelled）：链已由人收敛 → 不报
    _seed_issue(con, 101, status="cancelled")
    _seed_task(con, "t-terminal", 101)
    # ② 纯无证据候选：报（no_handoff_text）
    _seed_issue(con, 102, status="processing")
    _seed_task(con, "t-bare", 102, event_seq=0)
    # ③ 结构化 handoff：事件 payload.source_seq == 任务 event_seq → 不报
    _seed_issue(con, 103, status="processing")
    _seed_task(con, "t-structured", 103, event_seq=9001)
    _seed_event(con, 9002, 103, payload={"source_seq": 9001})
    # ④ L1：完成任务后在 issue 上出现同棒次 a2a_event（文本声明 a2a-qa）→ 不报
    _seed_issue(con, 104, status="processing")
    _seed_task(con, "t-l1", 104, result_text=json.dumps({"next_step": "a2a-qa"}))
    _seed_event(con, 9003, 104, agent="qa")
    # ⑤ L2：下游任务已出现（同 issue + 目标节点 + created_at 晚于完成）→ 不报
    _seed_issue(con, 105, status="processing")
    _seed_task(con, "t-l2", 105, result_text=json.dumps({"next_step": "a2a-qa"}))
    _seed_task(con, "t-l2-down", 105, agent="qa", status="queued",
               completed_minutes_ago=None, created_minutes_ago=20)
    # ⑥ 子任务链：自身 plan 段（无主链证据），父 issue 上已有下游任务 → 不报
    _seed_issue(con, 200, status="processing", stage="coding")
    _seed_issue(con, 201, status="processing", stage="coding", parent="#200", sub=1)
    _seed_task(con, "t-sub", 201, result_text=json.dumps({"next_step": "a2a-qa"}))
    _seed_task(con, "t-sub-down", 200, agent="qa", status="queued",
               completed_minutes_ago=None, created_minutes_ago=20)
    con.commit()


def _run_detect(con, *, batch: bool):
    # batch=False → 用空证据对象替换预取（等价于「预取失败逐条回退」路径）
    cutoff = _iso(7 * 1440)
    if batch:
        return patrol_mod.detect_broken_chains(cutoff, known=set())
    with patch.object(patrol_mod, "_build_evidence",
                      lambda cands: patrol_mod._ScanEvidence()):
        return patrol_mod.detect_broken_chains(cutoff, known=set())


def _norm(findings):
    return sorted((f["task_id"], f["kind"], f["issue_id"], f["repo_key"],
                   json.loads(f["detail"]).get("reason"),
                   json.loads(f["detail"]).get("target_agent"))
                  for f in findings)


def test_batch_evidence_findings_equal_single_query_path():
    # 核心回归（AC⑤）：轮内批量证据与逐候选单查的 findings 必须逐字段一致。
    con = _connect()
    try:
        _seed_scan_fixture(con)
    finally:
        con.close()
    with patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        batched = _run_detect(None, batch=True)
        single = _run_detect(None, batch=False)
    assert _norm(batched) == _norm(single), (
        f"批量化改变了判定：batched={_norm(batched)} single={_norm(single)}")


def test_batch_evidence_covers_suppression_and_report_paths():
    # 上一条断言「两条路径相同」；本条钉住数据本身覆盖了报/不报两类支路，
    # 防止 fixture 退化后两条路径同时返回空集而假绿。
    con = _connect()
    try:
        _seed_scan_fixture(con)
    finally:
        con.close()
    with patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        got = {f["task_id"] for f in _run_detect(None, batch=True)}
    assert "t-bare" in got, f"无证据候选必须报，实际: {sorted(got)}"
    for suppressed in ("t-terminal", "t-structured", "t-l1", "t-l2", "t-sub"):
        assert suppressed not in got, f"{suppressed} 已有证据/终态，不得报: {sorted(got)}"


# ====== 复审 Required：a2a 段批量失败必须按「键」回退单行查询 ======
#
# 缺陷形态（PR #2232 复审）：a2a 批量读口失败（整段抛错，或读口内部吞掉单块）后，
# 调用方仍把所有 pairs 登记进 event_keys → `_ScanEvidence.a2a_rows()` 返回 [] 而非
# _MISS → structured_handoff_exists / l1_event_exists / has_newer_issue_event 三条
# 抑制判据全部按「无证据」返回 False 且不回退单行查询 → 本轮候选被误判成断链，
# 落库进 known 集后不自愈。下面两条用例分别注入「整段抛错」与「单块失败返回部分
# 结果」，断言 findings 与逐候选单查逐字段相同，并断言回退确实发生（防止未来靠
# 「两边一样都错」假绿）。

def _single_query_findings():
    """逐候选单行查询路径的基准 findings（不挂任何批量证据）。"""
    with patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        return _run_detect(None, batch=False)


def _record_read_all(names: list):
    """包装 read_all_any，记录逐候选单行读口被真实调用的查询名。"""
    orig = rt_pub.read_all_any

    def _all(name, params=()):
        names.append(name)
        return orig(name, params)

    return _all


def test_a2a_batch_port_raise_falls_back_to_single_queries():
    # 情形一：读口整段抛错（锁等待/超时）。全部键都不许登记 → 三条判据各自单查。
    con = _connect()
    try:
        _seed_scan_fixture(con)
    finally:
        con.close()
    expected = _single_query_findings()
    names: list = []
    with patch.object(rt_pub, "a2a_events_by_issues",
                      side_effect=RuntimeError("database is locked")), \
         patch.object(rt_pub, "read_all_any", _record_read_all(names)), \
         patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        got = _run_detect(None, batch=True)
    assert _norm(got) == _norm(expected), (
        "a2a 读口抛错后必须回退单行查询（不得把「没查」当成「无证据」）："
        f"batched={_norm(got)} single={_norm(expected)}")
    # 回退必须真的发生：结构化 handoff 与 L1 两条单行读口都要被调用（否则只是
    # 两边同样漏判）。
    assert "event_payload_status_a2a" in names, \
        f"structured_handoff_exists 未回退单行查询: {sorted(set(names))}"
    assert "event_a2a_created_agent" in names, \
        f"l1_event_exists 未回退单行查询: {sorted(set(names))}"


@contextlib.contextmanager
def _block_failing_cursor(fail_issues: set, real_any_cursor):
    """真实游标外包一层：只有「指定 issue 的 a2a 分块」抛错，其余查询照常。

    用来复现读口内部 `except` 吞掉单块（S5 容错）后返回部分结果的形态——调用方
    看到的是「调用没抛异常」，但其中若干键其实没查到。
    """
    with real_any_cursor() as real:
        yield _BlockFailingCursor(real, fail_issues)


class _BlockFailingCursor:
    def __init__(self, real, fail_issues: set):
        self._real = real
        self._fail = set(fail_issues)

    def execute(self, sql, params=()):
        if "event_type='a2a_event'" in sql and "issue_id IN (" in sql:
            if {str(p) for p in params[1:]} & self._fail:
                raise sqlite3.OperationalError("database is locked")
        return self._real.execute(sql, params)

    def fetchall(self):
        return self._real.fetchall()

    def __getattr__(self, item):
        # 其余查询/元数据读口（fetchone / description / rowcount …）原样透传，
        # 只拦目标分块的 execute。
        return getattr(self._real, item)


def test_a2a_batch_partial_block_failure_falls_back_only_for_that_block():
    # 情形二：部分块失败、其余块返回结果（读口不抛错）。失败块的键必须回退单查，
    # 成功块的键继续零查询，findings 与单查基准逐字段相同。
    # chunk=1 把每个键拆成独立块，才能只毁掉其中几块：
    #   #103（t-structured，event_seq=9001）→ 结构化 handoff 回退 payload 单查；
    #   #104（t-l1）→ L1 回退 a2a 单查；
    #   其余键（#102 无证据 / #105 / #200 / #201）仍走批量结果，一条单查都不发。
    fail_issues = {"#103", "#104"}
    con = _connect()
    try:
        _seed_scan_fixture(con)
    finally:
        con.close()
    expected = _single_query_findings()
    names: list = []
    real_a2a = rt_pub.a2a_events_by_issues
    real_any_cursor = rt_pub._any_cursor
    with patch.object(rt_pub, "_any_cursor",
                      lambda *_a, **_k: _block_failing_cursor(fail_issues, real_any_cursor)), \
         patch.object(rt_pub, "a2a_events_by_issues",
                      lambda pairs, chunk=200: real_a2a(pairs, chunk=1)), \
         patch.object(rt_pub, "read_all_any", _record_read_all(names)), \
         patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        got = _run_detect(None, batch=True)
    assert _norm(got) == _norm(expected), (
        "单块失败后必须只回退该块的键（其余键继续走批量），且 findings 与单查相同："
        f"batched={_norm(got)} single={_norm(expected)}")
    # 回退粒度是「键」而非「段」：只有失败块对应的候选各查一次，成功块一次都不查。
    assert names.count("event_payload_status_a2a") == 1, \
        f"结构化 handoff 回退必须只落在失败块（#103）上，实际单查: {names}"
    assert names.count("event_a2a_created_agent") == 1, \
        f"L1 回退必须只落在失败块（#104）上，实际单查: {names}"


def test_a2a_batch_rows_report_block_level_completion():
    # 读口契约本身：completed_keys 只收成功块的键（含块内「确实无行」），失败块的键
    # 不进集合；普通 dict 语义不变（下标/遍历照旧），既有 caller 无需改动。
    con = _connect()
    try:
        _seed_scan_fixture(con)
    finally:
        con.close()
    real_any_cursor = rt_pub._any_cursor
    pairs = [(REPO, "#103"), (REPO, "#104"), (REPO, "#102")]
    with patch.object(rt_pub, "_any_cursor",
                      lambda *_a, **_k: _block_failing_cursor({"#104"}, real_any_cursor)):
        got = rt_pub.a2a_events_by_issues(pairs, chunk=1)
    assert isinstance(got, dict) and got.completed_keys == {(REPO, "#103"), (REPO, "#102")}, \
        f"completed_keys 只应含成功块: {getattr(got, 'completed_keys', None)}"
    assert (REPO, "#104") not in got.completed_keys, "失败块必须不进完成标记"


def test_batch_evidence_sends_no_per_candidate_queries():
    # 成本面（AC② 的因果）：批量路径下逐候选单行读口一次都不许发；
    # 回退路径（预取失败）必须照常发——否则 fail-open 退化成静默漏判。
    names_batch = []
    names_single = []
    orig_one, orig_all = rt_pub.read_one_any, rt_pub.read_all_any

    def _recorder(sink):
        def _one(name, params=()):
            sink.append(name)
            return orig_one(name, params)

        def _all(name, params=()):
            sink.append(name)
            return orig_all(name, params)
        return _one, _all

    con = _connect()
    try:
        _seed_scan_fixture(con)
    finally:
        con.close()
    one, all_ = _recorder(names_batch)
    with patch.object(rt_pub, "read_one_any", one), patch.object(rt_pub, "read_all_any", all_), \
         patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        _run_detect(None, batch=True)
    one, all_ = _recorder(names_single)
    with patch.object(rt_pub, "read_one_any", one), patch.object(rt_pub, "read_all_any", all_), \
         patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        _run_detect(None, batch=False)

    per_candidate = {"issue_status_by_repo_number", "task_created_at_by_agent",
                     "event_a2a_created_agent", "task_event_seq"}
    assert not (per_candidate & set(names_batch)), \
        f"批量路径仍在逐候选单查: {sorted(per_candidate & set(names_batch))}"
    assert per_candidate <= set(names_single), \
        f"回退路径必须逐条查（fail-open），实际发出: {sorted(set(names_single))}"


def test_issue_status_and_card_batch_chunking():
    # 批量读口自身：分块 IN 覆盖全量（chunk=2 强制多块）、未命中的号不出现在结果里
    # （调用方据此判「确实无行」而非「没查」）。
    con = _connect()
    try:
        _wipe(con)
        for i in (11, 12, 13):
            _seed_issue(con, i, status=("cancelled" if i == 12 else "processing"),
                        stage=f"stage{i}")
        con.commit()
    finally:
        con.close()
    statuses = rt_pub.issue_statuses_by_numbers(REPO, ["11", "12", "13", "14"], chunk=2)
    assert statuses == {"11": "processing", "12": "cancelled", "13": "processing"}, statuses
    cards = rt_pub.issue_card_batch(REPO, ["11", "12", "13", "14"], chunk=2)
    assert set(cards) == {"11", "12", "13"}, cards
    assert cards["13"][0] == "stage13", cards


def test_tasks_created_at_by_repos_handles_both_datetime_formats():
    # L2 批量读口：created_at 混存空格格式与 T 格式时，两种格式的阈值都不能漏，
    # 且早于阈值的行必须被 SQL 侧排除（Python 侧精确比较只做二次确认）。
    con = _connect()
    try:
        _wipe(con)
        _seed_issue(con, 301)
        # 早于阈值（10 分钟前完成，created_at 3 小时前）→ 不构成证据
        _seed_task(con, "t-old", 301, agent="qa", status="queued",
                   completed_minutes_ago=None, created_minutes_ago=180)
        # 晚于阈值（1 分钟前）→ 构成证据
        _seed_task(con, "t-new", 301, agent="qa", status="queued",
                   completed_minutes_ago=None, created_minutes_ago=1)
        con.commit()
        con.execute("UPDATE agent_tasks SET created_at=? WHERE id='t-new'",
                    (_iso(1),))     # T 格式分支
        con.commit()
    finally:
        con.close()
    floor = datetime.now(timezone.utc) - timedelta(minutes=30)
    rows = rt_pub.tasks_created_at_by_repos([REPO], floor.isoformat(),
                                            floor.strftime("%Y-%m-%d %H:%M:%S"))
    created = rows.get((REPO, "#301", "qa"), [])
    assert len(created) == 1, f"跨格式阈值必须只放行晚于阈值的行，实际 {created}"
    parsed = patrol_mod._parse_dt(created[0])
    assert parsed is not None and parsed > floor


# ====== AC② 分查询计时插桩 ======


def test_detect_reports_phase_timings():
    # 计时插桩（归因事实源）：分段键齐备、候选数与实际行数一致、总耗时可加不越界。
    con = _connect()
    try:
        _seed_scan_fixture(con)
    finally:
        con.close()
    timings: dict = {}
    with patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        patrol_mod.detect_broken_chains(_iso(7 * 1440), known=set(), timings=timings)
    for key in ("broken.prefilter", "broken.prefetch", "broken.terminal",
                "broken.texts", "broken.judge"):
        assert key in timings, f"缺少分段计时 {key}: {timings}"
        assert timings[key] >= 0
    assert timings["broken.candidates"] >= 1, timings
    assert sum(timings[k] for k in ("broken.prefilter", "broken.prefetch",
                                    "broken.terminal", "broken.texts",
                                    "broken.judge")) <= 60_000


def test_evidence_cache_cleared_even_when_phase2_raises():
    # 证据缓存只活一轮：判定阶段异常抛出时 finally 也必须清空，
    # 否则残留会跨轮把上一轮的证据当成本轮事实（静默漏报）。
    con = _connect()
    try:
        _seed_scan_fixture(con)
    finally:
        con.close()
    with patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)), \
         patch.object(patrol_mod, "_fetch_result_texts",
                      side_effect=RuntimeError("boom in phase 2")):
        with pytest.raises(RuntimeError):
            patrol_mod.detect_broken_chains(_iso(7 * 1440), known=set())
    assert patrol_mod._EVIDENCE is None, "异常路径必须由 finally 清空轮内证据缓存"
