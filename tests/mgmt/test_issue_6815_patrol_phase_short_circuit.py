"""Issue #6815：no_handoff 相位级短路 + 断链/交接缺失双检测共享窗口快照。

分层（与 test_issue_3813/4355 同款原则）：
- 零候选短路：FakeDb 脚本（seam=session_manager db 句柄），断言纯谓词零候选时
  no_handoff 相位不发任何行级反查（issue 终态/事件证据/源 seq/结果文本一概不查）；
- N 候选等价：真实 SQLite 测试库，共享快照注入路径、独立预过滤路径、空证据
  （逐行回退）路径三者 findings 逐字段一致——只降成本不改判定。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import src.kernel.session_manager as _sm
import src.domains.runtime.public as rt_pub
from src.api import patrol as patrol_mod
from patrol_fakes import FakeDb

REPO = "gitcode:test/scan6815"

_RUNTIME_CFG = {"lookback_mode": "runtime", "confirm_minutes": 10,
                "interval_seconds": 300, "compensate_enabled": False}


def _iso(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _space(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
            ).strftime("%Y-%m-%d %H:%M:%S")


# ====== 零候选轮：no_handoff 相位零行级反查 ======

# 行级反查的 SQL 标记：issue 单行状态 / 结构化 handoff 源 seq / a2a 事件证据
# 单行 / 结果文本回捞——零候选短路下发出任一即视为短路失效。
_ROW_LEVEL_SQL_MARKERS = (
    "issue_status_by_repo_number",
    "task_event_seq",
    "event_payload_status_a2a",
    "result_text",
)


def test_zero_candidate_no_handoff_phase_issues_no_row_queries():
    # 探针语义：窗内确有 completed 行（非短路轮），但全部未过 confirm 窗 →
    # 纯谓词零候选 → no_handoff 相位直接返回：只允许候选分页，行级反查一条不发。
    fake = FakeDb(results=[
        ("ORDER BY completed_at, id", [
            ("nh-c1", REPO, "#6815", "coding", _space(5)),   # 5 分钟前 < confirm 10
        ]),
    ])
    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        timings: dict = {}
        out = patrol_mod.detect_no_handoff_tasks(
            _iso(7 * 1440), known=set(), timings=timings)
    assert out == []
    assert timings["no_handoff.candidates"] == 0, timings
    row_level = [sql for sql, _ in fake.executed
                 if any(m in sql for m in _ROW_LEVEL_SQL_MARKERS)]
    assert not row_level, f"零候选轮 no_handoff 不得发行级反查: {row_level}"


def test_full_round_zero_candidates_keeps_row_queries_out():
    # 整轮视角：探针命中（窗内有 completed 行）但纯谓词全过滤 → 断链与交接缺失
    # 两检测零行级反查、零 finding 落库；轮内行级反查面必须为空。
    fake = FakeDb(results=[
        ("completed_at > ? LIMIT 1", [("probe-hit",)]),      # completed 探针命中
        ("ORDER BY completed_at, id", [
            ("rt-c1", REPO, "#6815", "coding", _space(5)),  # 未过 confirm 窗 → 过滤
        ]),
    ])
    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        stats = patrol_mod.run_patrol_once("runtime")
    row_level = [sql for sql, _ in fake.executed
                 if any(m in sql for m in _ROW_LEVEL_SQL_MARKERS)]
    assert not row_level, f"纯谓词零候选轮不得发任何行级反查: {row_level}"
    assert not any(sql.lstrip().upper().startswith("INSERT")
                    for sql, _ in fake.executed), "零候选轮不得落库"
    assert stats["broken"] == 0 and stats["zombie"] == 0 and stats["stalled"] == 0, stats


# ====== 真实 SQLite 测试库：共享快照 / 独立路径 / 逐行回退三方等价 ======


def _connect() -> sqlite3.Connection:
    con = sqlite3.connect(os.environ["DEVOPS_DB_PATH"])
    con.row_factory = sqlite3.Row
    return con


def _wipe(con) -> None:
    for tbl in ("agent_tasks", "events", "issue", "grape_t_patrol_findings"):
        con.execute(f"DELETE FROM {tbl}")


def _seed_issue(con, num, status="processing", stage="coding"):
    con.execute(
        "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, stage,"
        " parent_issue_id, is_subtask_mode, vcs_exists, org_context_snapshot_id)"
        " VALUES ('u1','bot',?,?,?,?,?,0,1,'')",
        (REPO, str(num), status, stage, ""))


def _seed_task(con, tid, issue_num, agent="coding", completed_minutes_ago=60,
               result_text="", event_seq=0):
    con.execute(
        "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id,"
        " repo_key, agent_type, prompt, status, result_text, completed_at, created_at, attempts)"
        " VALUES (?,?,0,?,?,?,?,?,?,?,?,?,0)",
        (tid, "sess-1", event_seq, f"#{issue_num}", REPO, agent, "p",
         "completed", result_text,
         _iso(completed_minutes_ago), _space(completed_minutes_ago + 30)))


def _seed_event(con, seq, issue_num, agent="qa", status="queued", payload=None,
               created_minutes_ago=30):
    con.execute(
        "INSERT INTO events (seq, repo_key, event_type, issue_id, payload, agent_type,"
        " status, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (seq, REPO, "a2a_event", f"#{issue_num}", json.dumps(payload or {}), agent,
         status, _space(created_minutes_ago)))


def _seed_fixture(con) -> None:
    """覆盖报/不报支路：无证据（报）/ 终态 / 结构化 handoff / 新段事件 /
    挂待审核 / 提问未答（question_unanswered 归因）。"""
    _wipe(con)
    # ① 纯无证据：报 no_handoff_evidence
    _seed_issue(con, 301)
    _seed_task(con, "t-bare", 301)
    # ② issue 终态（cancelled）：不报
    _seed_issue(con, 302, status="cancelled")
    _seed_task(con, "t-terminal", 302)
    # ③ 结构化 handoff（事件 payload.source_seq == 任务 event_seq）：不报
    _seed_issue(con, 303)
    _seed_task(con, "t-structured", 303, event_seq=9101)
    _seed_event(con, 9102, 303, payload={"source_seq": 9101})
    # ④ 完成之后有新段事件（链在推进）：不报
    _seed_issue(con, 304)
    _seed_task(con, "t-advancing", 304)
    _seed_event(con, 9103, 304)
    # ⑤ issue 行不存在：不报
    _seed_task(con, "t-noissue", 305)
    # ⑥ 结果含提问但 issue 未进 awaiting_input：报 question_unanswered
    _seed_issue(con, 306)
    _seed_task(con, "t-question", 306,
               result_text="我需要你确认：是否继续使用当前方案？")
    con.commit()


def _norm(findings):
    return sorted((f["task_id"], f["kind"], f["issue_id"], f["repo_key"],
                   json.loads(f["detail"])["reason"],
                   json.loads(f["detail"])["completed_at"])
                  for f in findings)


def _cfg():
    return patch.object(patrol_mod, "patrol_runtime_config",
                        lambda: dict(_RUNTIME_CFG))


def test_shared_snapshot_findings_equal_standalone_path():
    # 共享快照注入（run_patrol_once 形态）与独立预过滤（旧签名形态）的
    # findings 必须逐字段一致——共享只许改成本。
    con = _connect()
    try:
        _seed_fixture(con)
    finally:
        con.close()
    cutoff = _iso(7 * 1440)
    with _cfg():
        pre = patrol_mod._prefilter_completed_tasks(cutoff, known=set())
        ev = patrol_mod._build_evidence(pre)
        shared = patrol_mod.detect_no_handoff_tasks(
            cutoff, known=set(), prefiltered=pre, evidence=ev)
        standalone = patrol_mod.detect_no_handoff_tasks(cutoff, known=set())
    assert _norm(shared) == _norm(standalone), (
        f"共享快照改变了判定: shared={_norm(shared)} standalone={_norm(standalone)}")


def test_broken_chains_shared_snapshot_findings_equal_standalone_path():
    # 断链检测同一口径：共享快照注入（run_patrol_once 形态）与独立预过滤
    # （旧签名形态）的 findings 必须逐字段一致——共享只许改成本。
    con = _connect()
    try:
        _seed_fixture(con)
    finally:
        con.close()
    cutoff = _iso(7 * 1440)
    with _cfg():
        pre = patrol_mod._prefilter_completed_tasks(cutoff, known=set())
        ev = patrol_mod._build_evidence(pre)
        shared = patrol_mod.detect_broken_chains(
            cutoff, known=set(), prefiltered=pre, evidence=ev)
        standalone = patrol_mod.detect_broken_chains(cutoff, known=set())
    # 防「两边一样返回空集」假绿：fixture 至少须产出一条断链 finding。
    assert shared, "fixture 未产出断链 finding，等价断言为假绿"
    assert _norm(shared) == _norm(standalone), (
        f"共享快照改变了断链判定: shared={_norm(shared)} "
        f"standalone={_norm(standalone)}")


def test_evidence_cache_findings_equal_single_row_fallback():
    # 批量证据命中路径与「空证据=逐行回退」路径 findings 一致（fail-open 口径：
    # 缓存 _MISS 回退单行查询，判定不得翻转）。
    con = _connect()
    try:
        _seed_fixture(con)
    finally:
        con.close()
    cutoff = _iso(7 * 1440)
    with _cfg():
        batched = patrol_mod.detect_no_handoff_tasks(cutoff, known=set())
        with patch.object(patrol_mod, "_build_evidence",
                          lambda cands: patrol_mod._ScanEvidence()):
            fallback = patrol_mod.detect_no_handoff_tasks(cutoff, known=set())
    assert _norm(batched) == _norm(fallback), (
        f"证据缓存改变了判定: batched={_norm(batched)} fallback={_norm(fallback)}")


def test_fixture_covers_report_and_suppression_paths():
    # 防「两边一样返回空集」假绿：fixture 必须既产出报告也产出豁免。
    con = _connect()
    try:
        _seed_fixture(con)
    finally:
        con.close()
    with _cfg():
        got = patrol_mod.detect_no_handoff_tasks(_iso(7 * 1440), known=set())
    reasons = {json.loads(f["detail"])["reason"] for f in got}
    assert {"t-bare", "t-question"} <= {f["task_id"] for f in got}, (
        f"无证据/提问候选必须报，实际: {sorted(f['task_id'] for f in got)}")
    assert "question_unanswered" in reasons and "no_handoff_evidence" in reasons
    for suppressed in ("t-terminal", "t-structured", "t-advancing", "t-noissue"):
        assert suppressed not in {f["task_id"] for f in got}


def test_evidence_cache_eliminates_single_row_reads():
    # 有候选轮（0–10 个）：共享证据下 no_handoff 的单行读口（read_one_any）命中
    # 缓存即零调用——issue 终态/事件/seq 全走批量预取，仅结果文本按幸存者回捞。
    con = _connect()
    try:
        _seed_fixture(con)
    finally:
        con.close()
    names: list = []
    orig = rt_pub.read_one_any

    def _rec(name, params=()):
        names.append(name)
        return orig(name, params)

    cutoff = _iso(7 * 1440)
    with _cfg(), patch.object(rt_pub, "read_one_any", _rec):
        pre = patrol_mod._prefilter_completed_tasks(cutoff, known=set())
        ev = patrol_mod._build_evidence(pre)
        patrol_mod.detect_no_handoff_tasks(
            cutoff, known=set(), prefiltered=pre, evidence=ev)
    # meta_value 是分页批间让步的配置读（_scan_batch_yield），与候选判定无关；
    # 除此之外的单行读口（issue 终态/状态/源 seq 等）必须全部命中批量证据。
    non_meta = [n for n in names if n != "meta_value"]
    assert non_meta == [], (
        f"批量证据已覆盖的候选不得再走单行查询: {non_meta}")


def test_zero_findings_round_with_candidates_hits_no_single_row_reads():
    # 零 findings 轮（no_handoff.candidates=0）与有候选轮共用同一批量预取：
    # 终态候选由行级证据豁免而不产生 findings；除 meta_value（分页批间让步的
    # 配置读）外，单行读口（issue 终态/源 seq 等）必须全部命中批量证据，
    # 不得逐候选单行反查。
    con = _connect()
    try:
        _wipe(con)
        for num in (311, 312, 313):
            _seed_issue(con, num, status="cancelled")   # 终态：合法出口，不报
            _seed_task(con, f"t-sup-{num}", num)
        con.commit()
    finally:
        con.close()
    names: list = []
    orig = rt_pub.read_one_any

    def _rec(name, params=()):
        names.append(name)
        return orig(name, params)

    cutoff = _iso(7 * 1440)
    timings: dict = {}
    with _cfg(), patch.object(rt_pub, "read_one_any", _rec):
        out = patrol_mod.detect_no_handoff_tasks(
            cutoff, known=set(), timings=timings)
    assert out == [] and timings["no_handoff.candidates"] == 0, timings
    non_meta = [n for n in names if n != "meta_value"]
    assert non_meta == [], (
        f"findings=0 但候选在窗内的轮次不得再逐候选单行反查: {non_meta}")
