import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import pytest

from src.domains.insight.observability import tokens as T

UID = 7801
REPO = "gitcode:org/tok-x"
NOW = datetime.now(timezone.utc)


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM obs_llm_usage WHERE task_id LIKE 't_tok_%'")
            db.commit()
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    yield
    _clean()


def _mk(task_id, engine_id=1, issue_id="#1", stage="vod", minutes_ago=30, inp=100, out=50,
        cache_r=10, cache_w=5, reason=7, run_kind="task", ts=None):
    from src.kernel.session_manager import db, db_lock
    when = ts or (NOW - timedelta(minutes=minutes_ago)).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO obs_llm_usage (dedup_key, task_id, seq, source, repo_key,"
                  " agent_type, engine_id, user_id, run_kind, run_id, created_at,"
                  " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
                  " reasoning_tokens) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (f"t:{task_id}:{minutes_ago}", task_id, 1, "report", REPO, stage,
                   engine_id, UID, run_kind, task_id if run_kind == "task" else task_id,
                   when, inp, out, cache_r, cache_w, reason))
        db.commit()


def test_total_math_and_engine_split():
    _mk("t_tok_a", engine_id=1, inp=100, out=50, cache_r=10, cache_w=5, reason=7)
    _mk("t_tok_b", engine_id=2, inp=200, out=20, cache_r=0, cache_w=0, reason=999)
    d = T.engine_totals(global_scope=True, range_str="24h", now=NOW)
    assert d["rows"] == 2, d
    assert d["total"]["total"] == 385, d["total"]
    assert d["total"]["reasoning"] == 1006, d["total"]
    by_id = {e["engine_id"]: e for e in d["engines"]}
    assert by_id[1]["total"] == 165 and by_id[2]["total"] == 220, by_id
    assert by_id[1]["tasks"] == 1 and by_id[1]["engine_id"] == 1
    assert [e["engine_id"] for e in d["engines"]] == [2, 1], d["engines"]


def test_cst_style_row_excluded_by_exact_window():
    from src.kernel.time_utils import normalize_event_time
    _mk("t_tok_ok", engine_id=1, minutes_ago=30)
    naive = (datetime.now() ).strftime("%Y-%m-%d %H:%M:%S")
    _mk("t_tok_cst", engine_id=9, minutes_ago=0, ts=naive)
    assert normalize_event_time(naive)
    d = T.engine_totals(global_scope=True, range_str="24h", now=NOW)
    assert {e["engine_id"] for e in d["engines"]} == {1}, d["engines"]


def test_scope_empty_never_degrades():
    _mk("t_tok_any", engine_id=1)
    d = T.engine_totals(user={"id": 424242, "org_id": 0, "org_role": "viewer"},
                        range_str="24h", now=NOW)
    assert d["engines"] == [] and d["total"]["total"] == 0, d
    _, _, ok = T._scope({}, "", False, None)
    assert ok is False


def test_stage_grouping_one_issue_two_stages():
    rows = [
        {"task_id": "t1", "agent_type": "vod", "issue_id": "#1", "engine_id": 1, "repo_key": REPO,
         "run_kind": "task", "run_id": "t1", "created_at": NOW.isoformat(),
         "input_tokens": 10, "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0,
         "reasoning_tokens": 0, "cost_usd": 0},
        {"task_id": "t2", "agent_type": "issue", "issue_id": "#1", "engine_id": 1, "repo_key": REPO,
         "run_kind": "task", "run_id": "t2", "created_at": NOW.isoformat(),
         "input_tokens": 20, "output_tokens": 2, "cache_read_tokens": 0, "cache_write_tokens": 0,
         "reasoning_tokens": 0, "cost_usd": 0},
        {"task_id": "t3", "agent_type": "vod", "issue_id": "#2", "engine_id": 2, "repo_key": REPO,
         "run_kind": "task", "run_id": "t3", "created_at": NOW.isoformat(),
         "input_tokens": 30, "output_tokens": 3, "cache_read_tokens": 0, "cache_write_tokens": 0,
         "reasoning_tokens": 0, "cost_usd": 0},
    ]
    monkey = pytest.MonkeyPatch()
    monkey.setattr(T, "_iter_window", lambda *a, **k: iter(rows))
    try:
        d = T.stage_totals(global_scope=True, range_str="24h", now=NOW)
        got = {(s["issue_id"], s["stage"]): s["total"] for s in d["stages"]}
        assert got == {("#1", "vod"): 11, ("#1", "issue"): 22, ("#2", "vod"): 33}, got
        one = T.issue_stages("#1", global_scope=True, range_str="24h", now=NOW)
        assert {s["stage"] for s in one["stages"]} == {"vod", "issue"}, one
        t = T.task_totals(global_scope=True, range_str="24h", now=NOW)
        assert t["total"]["total"] == 66, t["total"]
        s = T.summary(global_scope=True, range_str="24h", now=NOW)
        assert s["engines"] == s["tasks"] == s["stages"] == 66 and s["equal"], s
    finally:
        monkey.undo()


def test_iter_window_caps_scanned_rows(monkeypatch):
    from src.domains.insight import public as insight_public
    from src.domains.runtime import public as runtime_public

    cols = insight_public.USAGE_DETAIL_COLS
    ts = NOW.isoformat()

    def _rows(per_page):
        return [
            (i, f"t_tok_{i}", "coding", 1, REPO, "task", f"t_tok_{i}", ts,
             10, 1, 0, 0, 0, 0.0)
            for i in range(per_page)
        ]

    def _fake_list(lo, hi, repo_keys=None, engine_ids=None, task_id="",
                   limit=20000, after_id=0):
        if after_id:
            return _rows(min(limit, 2))
        return _rows(min(limit, 2))

    monkeypatch.setattr(insight_public, "list_usage_detail_window", _fake_list)
    monkeypatch.setattr(runtime_public, "task_issue_id_rows", lambda ids: [])
    got = list(T._iter_window(NOW - timedelta(hours=1), NOW + timedelta(hours=1),
                              limit=2, max_rows=3))
    assert len(got) == 3
