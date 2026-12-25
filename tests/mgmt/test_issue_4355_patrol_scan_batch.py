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




def test_iter_completed_tasks_advances_composite_cursor(monkeypatch):
    calls = []

    def fake_page(cutoff, last_id, chunk, last_completed_at):
        calls.append((cutoff, last_id, chunk, last_completed_at))
        if len(calls) == 1:
            return [("t1", "r", "i", "a", "2026-01-01")]
        return []

    monkeypatch.setattr(patrol_mod._rt_patrol, "tasks_completed_page", fake_page)
    monkeypatch.setattr(patrol_mod, "_scan_batch_yield", lambda: None)
    rows = list(patrol_mod._iter_completed_tasks("2026-01-01", 500))
    assert len(rows) == 1
    assert calls[0][1] == ""
    assert calls[1][1] == "t1"
    assert calls[1][3] == "2026-01-01"




def _md(hours: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def _batched_queries(fake) -> list:
    return [sql for sql, _ in fake.executed
            if " IN (" in sql and ("FROM issue" in sql or "FROM events" in sql
                                   or "FROM agent_tasks" in sql)]


def test_zero_candidate_round_keeps_five_probes_and_no_batch_prefetch():
    fake = FakeDb()
    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        stats = patrol_mod.run_patrol_once("runtime")
    selects = [sql for sql, _ in fake.executed if sql.lstrip().upper().startswith("SELECT")]
    probes = [sql for sql in selects if "LIMIT 1" in sql]
    assert len(probes) == 5, f"零候选轮探针必须恒 5 条，实际 {len(probes)}: {selects}"
    assert not _batched_queries(fake), f"零候选轮不得发批量预取，实际: {_batched_queries(fake)}"
    assert stats["duration_ms"] >= 0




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
    _wipe(con)
    _seed_issue(con, 101, status="cancelled")
    _seed_task(con, "t-terminal", 101)
    _seed_issue(con, 102, status="processing")
    _seed_task(con, "t-bare", 102, event_seq=0)
    _seed_issue(con, 103, status="processing")
    _seed_task(con, "t-structured", 103, event_seq=9001)
    _seed_event(con, 9002, 103, payload={"source_seq": 9001})
    _seed_issue(con, 104, status="processing")
    _seed_task(con, "t-l1", 104, result_text=json.dumps({"next_step": "a2a-qa"}))
    _seed_event(con, 9003, 104, agent="qa")
    _seed_issue(con, 105, status="processing")
    _seed_task(con, "t-l2", 105, result_text=json.dumps({"next_step": "a2a-qa"}))
    _seed_task(con, "t-l2-down", 105, agent="qa", status="queued",
               completed_minutes_ago=None, created_minutes_ago=20)
    _seed_issue(con, 200, status="processing", stage="coding")
    _seed_issue(con, 201, status="processing", stage="coding", parent="#200", sub=1)
    _seed_task(con, "t-sub", 201, result_text=json.dumps({"next_step": "a2a-qa"}))
    _seed_task(con, "t-sub-down", 200, agent="qa", status="queued",
               completed_minutes_ago=None, created_minutes_ago=20)
    con.commit()


def _run_detect(con, *, batch: bool):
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



def _single_query_findings():
    with patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        return _run_detect(None, batch=False)


def _record_read_all(names: list):
    orig = rt_pub.read_all_any

    def _all(name, params=()):
        names.append(name)
        return orig(name, params)

    return _all


def test_a2a_batch_port_raise_falls_back_to_single_queries():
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
    assert "event_payload_status_a2a" in names, \
        f"structured_handoff_exists 未回退单行查询: {sorted(set(names))}"
    assert "event_a2a_created_agent" in names, \
        f"l1_event_exists 未回退单行查询: {sorted(set(names))}"


@contextlib.contextmanager
def _block_failing_cursor(fail_issues: set, real_any_cursor):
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
        return getattr(self._real, item)


def test_a2a_batch_partial_block_failure_falls_back_only_for_that_block():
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
    assert names.count("event_payload_status_a2a") == 1, \
        f"结构化 handoff 回退必须只落在失败块（#103）上，实际单查: {names}"
    assert names.count("event_a2a_created_agent") == 1, \
        f"L1 回退必须只落在失败块（#104）上，实际单查: {names}"


def test_a2a_batch_rows_report_block_level_completion():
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
    con = _connect()
    try:
        _wipe(con)
        _seed_issue(con, 301)
        _seed_task(con, "t-old", 301, agent="qa", status="queued",
                   completed_minutes_ago=None, created_minutes_ago=180)
        _seed_task(con, "t-new", 301, agent="qa", status="queued",
                   completed_minutes_ago=None, created_minutes_ago=1)
        con.commit()
        con.execute("UPDATE agent_tasks SET created_at=? WHERE id='t-new'",
                    (_iso(1),))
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




def test_detect_reports_phase_timings():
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
