import sys
import os
import re
import time

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

from unittest.mock import patch, MagicMock

import pytest

import src.domains.runtime.routes.pipeline as pipeline_mod
import src.domains.runtime.pipeline.event_pipeline as ep_mod


@pytest.fixture(autouse=True)
def _isolate_repo_vcs_ledger(monkeypatch):
    from src.domains.runtime.vcs import issue_poll_breaker as br

    _mem: dict = {}

    def _read(rk):
        return dict(_mem.get(rk, {}))

    def _write(rk, fields):
        _mem[rk] = {**_mem.get(rk, {}), **fields}
        return True

    monkeypatch.setattr(br, "_read_state_db", _read)
    monkeypatch.setattr(br, "_write_state_db", _write)
    monkeypatch.setattr(br, "probe_repo", lambda rk, **kw: "unknown")
    br.clear_cache()
    yield
    br.clear_cache()


class _FakeCursor:

    def __init__(self, issues, repo_key="gitcode:o/r"):
        self.issues = issues
        self.repo_key = repo_key
        self.rows = []
        self.updates = []
        self.rowcount = -1

    def _get(self, rk, num):
        if (rk, num) in self.issues:
            return self.issues[(rk, num)]
        if rk == self.repo_key and num in self.issues:
            return self.issues[num]
        return None

    def _all_rows(self):
        for k, v in self.issues.items():
            if isinstance(k, tuple):
                yield k[0], k[1], v
            else:
                yield self.repo_key, k, v

    def execute(self, sql, params=()):
        s = " ".join(str(sql).split())
        self.rowcount = -1
        if s.startswith("SELECT repo_key, issue_number, title_fetched_at"):
            m = re.search(r"repo_key IN \(([^)]*)\) AND issue_number IN \(([^)]*)\)", s)
            rk_n = m.group(1).count("?")
            num_n = m.group(2).count("?")
            repo_keys = set(params[:rk_n])
            nums = set(params[rk_n:rk_n + num_n])
            self.rows = [(rk, num, v.get("marker", ""))
                         for rk, num, v in self._all_rows()
                         if rk in repo_keys and num in nums]
            return self
        if s.startswith("UPDATE issue SET"):
            self.updates.append((s, params))
            _set, _where = s.split("WHERE", 1)
            _rk = params[-3]
            _num = params[-2]
            row = None
            if "repo_key=?" in _where and "issue_number=?" in _where:
                row = self._get(_rk, _num)
            if row is None:
                self.rowcount = 0
                return self
            if "(title='' OR title IS NULL OR title=?)" in _where:
                _old = params[-1]
                _cur = row.get("title", "")
                if not (_cur in ("", None) or _cur == _old):
                    self.rowcount = 0
                    return self
            if "SET title=?" in _set and "title_fetched_at=?" in _set:
                row["title"] = params[0]
                row["marker"] = params[1]
            elif "SET title=?" in _set:
                row["title"] = params[0]
            elif "SET title_fetched_at=?" in _set:
                row["marker"] = params[0]
            self.rowcount = 1
            return self
        return self

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def close(self):
        pass


class _FakeDb:
    def __init__(self, issues):
        self.cur = _FakeCursor(issues)
        self.commits = 0

    def cursor(self, *a, **kw):
        return self.cur

    def commit(self):
        self.commits += 1


@pytest.fixture(autouse=True)
def _reset_process_cache():
    pipeline_mod._TITLE_NEG_CACHE.clear()
    pipeline_mod._TITLE_REAL_CACHE.clear()
    yield
    pipeline_mod._TITLE_NEG_CACHE.clear()
    pipeline_mod._TITLE_REAL_CACHE.clear()


def _mark_attempted(kw, ids):
    _st = kw.get("stats")
    if isinstance(_st, dict):
        _st["attempted"] = len(ids)
        _st["attempted_ids"] = set(ids)
        _st["submitted"] = len(ids)
    return _st


def _setup_db(monkeypatch, issues, marker_ok=True):
    db = _FakeDb(issues)
    monkeypatch.setattr(pipeline_mod, "_rt_db", db)
    monkeypatch.setattr(
        "src.domains.runtime.schema_probe.column_exists",
        lambda c, t, col: marker_ok)
    return db


def test_placeholder_single_source():
    assert pipeline_mod._is_placeholder_title("")
    assert pipeline_mod._is_placeholder_title("issue_opened")
    assert pipeline_mod._is_placeholder_title("A2A: coding")
    assert pipeline_mod._is_placeholder_title("A2A (订阅): coding")
    assert pipeline_mod._is_placeholder_title("PR 订阅 QA: 1")
    assert not pipeline_mod._is_placeholder_title("修复流水线标题 N+1")


def test_window_only_backfill_and_writeback(monkeypatch):
    issues = {n: {"title": "issue_opened", "marker": ""} for n in (1, 2, 3, 4, 5)}
    db = _setup_db(monkeypatch, issues)
    title_map = {"#1": "issue_opened", "#2": "issue_opened", "#3": "issue_opened",
                 "#4": "issue_opened", "#5": "issue_opened"}
    calls = []

    def _fake_batch(repo_key, ids, **kw):
        calls.append(list(ids))
        _mark_attempted(kw, ids)
        return {iid: f"真实标题 {iid}" for iid in ids}

    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch", _fake_batch)
    out = pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], title_map, ["#1", "#2", "#3", "#4", "#5"],
        events_by_issue={}, window_size=3)

    assert calls == [["#1", "#2", "#3"]]
    assert out["#1"] == "真实标题 #1" and out["#3"] == "真实标题 #3"
    assert out["#4"] == "issue_opened" and out["#5"] == "issue_opened"
    assert set(db.cur.issues) == {1, 2, 3, 4, 5}
    assert db.cur.issues[1]["title"] == "真实标题 #1"
    assert db.cur.issues[4]["title"] == "issue_opened"
    assert db.cur.issues[4]["marker"] == ""
    assert db.commits == 1


def test_placeholder_result_not_written_but_marked(monkeypatch):
    issues = {1: {"title": "", "marker": ""}}
    db = _setup_db(monkeypatch, issues)
    title_map = {"#1": ""}
    def _fake_batch(repo_key, ids, **kw):
        _mark_attempted(kw, ids)
        return {"#1": "issue_opened"}

    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch", _fake_batch)

    out = pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], title_map, ["#1"], {}, window_size=1)

    assert out["#1"] == ""
    assert issues[1]["title"] == ""
    assert issues[1]["marker"] != ""


def test_real_title_not_overwritten(monkeypatch):
    issues = {1: {"title": "真实标题", "marker": ""}}
    _setup_db(monkeypatch, issues)
    called = []
    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch",
                        lambda *a, **kw: called.append(1) or {})
    out = pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#1": "真实标题"}, ["#1"], {}, 1)
    assert out["#1"] == "真实标题"
    assert called == []
    assert issues[1]["title"] == "真实标题"


def test_fresh_marker_skips_vcs(monkeypatch):
    issues = {1: {"title": "", "marker": str(int(time.time()))}}
    _setup_db(monkeypatch, issues)
    called = []
    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch",
                        lambda *a, **kw: called.append(1) or {})
    out = pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#1": ""}, ["#1"], {}, 1)
    assert out["#1"] == ""
    assert called == []


def test_expired_marker_retries(monkeypatch):
    _setup_db(monkeypatch, {1: {"title": "", "marker": "1"}})
    called = []
    def _fake_batch(repo_key, ids, **kw):
        called.append(ids)
        _mark_attempted(kw, ids)
        return {"#1": "新标题"}

    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch", _fake_batch)
    out = pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#1": ""}, ["#1"], {}, 1)
    assert called == [["#1"]]
    assert out["#1"] == "新标题"


def test_no_marker_column_uses_process_cache(monkeypatch):
    _setup_db(monkeypatch, {1: {"title": "", "marker": ""}}, marker_ok=False)
    calls = []
    def _fake_batch(repo_key, ids, **kw):
        calls.append(ids)
        _mark_attempted(kw, ids)
        return {}

    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch", _fake_batch)

    pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#1": ""}, ["#1"], {}, 1)
    assert calls == [["#1"]]

    pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#1": ""}, ["#1"], {}, 1)
    assert calls == [["#1"]]


def test_no_token_does_not_poison_negative_cache(monkeypatch):
    issues = {1: {"title": "", "marker": ""}}
    _setup_db(monkeypatch, issues)
    monkeypatch.setattr(ep_mod, "_resolve_issue_read_token", lambda rk: "")
    pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#1": ""}, ["#1"], {}, 1)
    assert issues[1]["marker"] == ""
    assert pipeline_mod._TITLE_NEG_CACHE == {}


def test_get_issue_pipeline_no_serial_vcs_call(monkeypatch):
    calls = []

    def _record(*a, **kw):
        calls.append((a, kw))
        return ""

    monkeypatch.setattr(ep_mod, "_fetch_issue_title_via_api", _record)
    with patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=[]), \
         patch("src.domains.runtime.pipeline.event_pipeline.get_agent_display_name",
               side_effect=lambda a: a):
        events = [{"seq": 1, "issue_id": "#1", "event_type": "issue_opened",
                   "agent_type": "issue", "title": "issue_opened",
                   "status": "completed", "actor": "u",
                   "created_at": "2026-08-04 10:00:00", "payload": ""}]
        p = pipeline_mod._get_issue_pipeline(
            "gitcode:o/r", "#1", events, {"#1": "issue_opened"})
    assert p is not None
    assert p["title"] == "issue_opened"
    assert calls == []


def _fake_client(delay=0.0, titles=None):
    class _C:
        def __init__(self):
            self.calls = []

        def get_issue(self, num, timeout=30):
            self.calls.append(num)
            if delay:
                time.sleep(delay)
            title = (titles or {}).get(num)
            return {"title": title} if title else {"error": "x"}

    return _C()


def test_batch_resolves_token_and_client_once(monkeypatch):
    tok_calls = []
    built = []
    client = _fake_client(titles={1: "T1", 2: "T2", 3: "T3"})

    monkeypatch.setattr(ep_mod, "_resolve_issue_read_token",
                        lambda rk: tok_calls.append(rk) or "tok")
    monkeypatch.setattr(ep_mod, "_build_issue_read_client",
                        lambda rk, tok: built.append((rk, tok)) or client)

    stats = {}
    out = ep_mod.fetch_issue_titles_batch(
        "gitcode:o/r", ["#1", "#2", "#3", "#pr_9_x"],
        max_workers=3, deadline_seconds=2, timeout=1, stats=stats)
    assert out == {"#1": "T1", "#2": "T2", "#3": "T3"}
    assert stats["attempted"] == 3
    assert tok_calls == ["gitcode:o/r"]
    assert built == [("gitcode:o/r", "tok")]
    assert sorted(client.calls) == [1, 2, 3]


def test_batch_no_token_returns_empty(monkeypatch):
    monkeypatch.setattr(ep_mod, "_resolve_issue_read_token", lambda rk: "")
    built = []
    monkeypatch.setattr(ep_mod, "_build_issue_read_client",
                        lambda *a: built.append(1) or None)
    assert ep_mod.fetch_issue_titles_batch("gitcode:o/r", ["#1"]) == {}
    assert built == []


def test_batch_deadline_bounds_elapsed(monkeypatch):
    monkeypatch.setattr(ep_mod, "_resolve_issue_read_token", lambda rk: "tok")
    monkeypatch.setattr(ep_mod, "_build_issue_read_client",
                        lambda *a: _fake_client(delay=0.2))

    ids = [f"#{n}" for n in range(1, 21)]
    started = time.monotonic()
    out = ep_mod.fetch_issue_titles_batch(
        "gitcode:o/r", ids, max_workers=2, deadline_seconds=0.25, timeout=0.25)
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, elapsed
    assert isinstance(out, dict)



def test_empty_title_map_still_backfills(monkeypatch):
    issues = {1: {"title": "", "marker": ""}}
    _setup_db(monkeypatch, issues)
    calls = []

    def _fake_batch(repo_key, ids, **kw):
        calls.append(list(ids))
        _mark_attempted(kw, ids)
        return {"#1": "真实标题"}

    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch", _fake_batch)
    out = pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {}, ["#1"], {}, window_size=1)

    assert calls == [["#1"]]
    assert out == {"#1": "真实标题"}
    assert issues[1]["title"] == "真实标题"

    out2 = pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {}, ["#1"], {}, window_size=1)
    assert calls == [["#1"]]
    assert out2.get("#1", "") == ""


def test_cross_repo_same_number_only_hits_matching_repo(monkeypatch):
    issues = {
        ("gitcode:o/r", 7): {"title": "issue_opened", "marker": ""},
        ("gitcode:o/r2", 7): {"title": "issue_opened", "marker": ""},
    }
    _setup_db(monkeypatch, issues)
    calls = []

    def _fake_batch(repo_key, ids, **kw):
        calls.append((repo_key, list(ids)))
        _mark_attempted(kw, ids)
        return {"#7": "r2 真实标题"}

    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch", _fake_batch)
    events_by_issue = {"#7": [{"repo_key": "gitcode:o/r2", "title": "issue_opened"}]}
    out = pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r", "gitcode:o/r2"],
        {"#7": "issue_opened"}, ["#7"], events_by_issue, window_size=1)

    assert calls == [("gitcode:o/r2", ["#7"])]
    assert out["#7"] == "r2 真实标题"
    assert issues[("gitcode:o/r2", 7)]["title"] == "r2 真实标题"
    assert issues[("gitcode:o/r", 7)]["title"] == "issue_opened"
    assert issues[("gitcode:o/r", 7)]["marker"] == ""


def test_concurrent_real_title_guard(monkeypatch):
    issues = {1: {"title": "别人写入的真实标题", "marker": ""}}
    _setup_db(monkeypatch, issues)

    def _fake_batch(repo_key, ids, **kw):
        _mark_attempted(kw, ids)
        return {"#1": "API 标题"}

    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch", _fake_batch)
    out = pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#1": "issue_opened"}, ["#1"], {}, 1)

    assert issues[1]["title"] == "别人写入的真实标题"
    assert issues[1]["marker"] == ""
    assert out["#1"] == "API 标题"


def test_shared_deadline_across_repo_groups(monkeypatch):
    issues = {
        ("gitcode:a/x", 1): {"title": "", "marker": ""},
        ("gitcode:b/y", 2): {"title": "", "marker": ""},
    }
    _setup_db(monkeypatch, issues)
    monkeypatch.setattr(ep_mod, "_title_fetch_deadline", lambda: 0.5)
    deadlines = []

    def _fake_batch(repo_key, ids, **kw):
        deadlines.append(kw.get("deadline_seconds"))
        time.sleep(0.2)
        _mark_attempted(kw, ids)
        return {iid: f"T{iid}" for iid in ids}

    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch", _fake_batch)
    events_by_issue = {
        "#1": [{"repo_key": "gitcode:a/x", "title": ""}],
        "#2": [{"repo_key": "gitcode:b/y", "title": ""}],
    }
    pipeline_mod._backfill_window_titles(
        "gitcode:a/x", ["gitcode:a/x", "gitcode:b/y"], {"#2": "", "#1": ""},
        ["#1", "#2"], events_by_issue, window_size=2)

    assert len(deadlines) == 2
    assert deadlines[0] <= 0.5
    assert deadlines[1] < deadlines[0]


def test_get_pipeline_window_size_wiring(monkeypatch):
    captured = {}

    def _cap(repo_key, repo_keys, title_map, issue_ids,
             events_by_issue=None, window_size=0):
        captured["window_size"] = window_size
        captured["issue_ids"] = list(issue_ids)
        return title_map

    monkeypatch.setattr(pipeline_mod, "_backfill_window_titles", _cap)
    monkeypatch.setattr(pipeline_mod, "_pipeline_window",
                        lambda repo_keys, scene, need: (["#1"], 1, set()))
    import src.api.deps as deps
    monkeypatch.setattr(deps, "check_repo_access", lambda user, repo_key: None)

    resp = pipeline_mod.get_pipeline(
        owner="o", repo="r", history_limit=3, history_offset=2,
        scene_id="", user={"id": 1, "username": "tester"})

    assert captured["window_size"] == 1 + 2 + 3
    assert captured["issue_ids"] == ["#1"]
    assert isinstance(resp, dict)




def test_events_without_issue_row_falls_back_to_process_cache(monkeypatch):
    db = _setup_db(monkeypatch, {}, marker_ok=True)
    calls = []

    def _fake_batch(repo_key, ids, **kw):
        calls.append(list(ids))
        _mark_attempted(kw, ids)
        return {}

    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch", _fake_batch)
    events_by_issue = {"#7": [{"repo_key": "gitcode:o/r", "title": "issue_opened"}]}

    pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#7": ""}, ["#7"], events_by_issue, 1)
    assert calls == [["#7"]]
    assert db.cur.updates and all(u[0].startswith("UPDATE issue") for u in db.cur.updates)
    assert ("gitcode:o/r", 7) in pipeline_mod._TITLE_NEG_CACHE

    out2 = pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#7": ""}, ["#7"], events_by_issue, 1)
    assert calls == [["#7"]]
    assert out2["#7"] == ""


def test_no_token_and_no_marker_column_does_not_poison(monkeypatch):
    _setup_db(monkeypatch, {1: {"title": "", "marker": ""}}, marker_ok=False)
    tok_calls = []

    def _no_token(rk):
        tok_calls.append(rk)
        return ""

    monkeypatch.setattr(ep_mod, "_resolve_issue_read_token", _no_token)
    pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#1": ""}, ["#1"], {}, 1)
    pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#1": ""}, ["#1"], {}, 1)

    assert tok_calls == ["gitcode:o/r", "gitcode:o/r"]
    assert pipeline_mod._TITLE_NEG_CACHE == {}


def test_latest_event_repo_key_wins_for_duplicate_numbers(monkeypatch):
    issues = {
        ("gitcode:o/r", 7): {"title": "issue_opened", "marker": ""},
        ("gitcode:o/r2", 7): {"title": "issue_opened", "marker": ""},
    }
    _setup_db(monkeypatch, issues)
    calls = []

    def _fake_batch(repo_key, ids, **kw):
        calls.append((repo_key, list(ids)))
        _mark_attempted(kw, ids)
        return {"#7": "r2 最新标题"}

    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch", _fake_batch)
    events_by_issue = {"#7": [
        {"repo_key": "gitcode:o/r", "title": "issue_opened"},
        {"repo_key": "gitcode:o/r2", "title": "issue_opened"},
    ]}
    out = pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r", "gitcode:o/r2"],
        {"#7": "issue_opened"}, ["#7"], events_by_issue, 1)

    assert calls == [("gitcode:o/r2", ["#7"])]
    assert out["#7"] == "r2 最新标题"
    assert issues[("gitcode:o/r2", 7)]["title"] == "r2 最新标题"
    assert issues[("gitcode:o/r", 7)]["title"] == "issue_opened"


def test_cancelled_futures_not_marked_as_attempted(monkeypatch):
    issues = {n: {"title": "", "marker": ""} for n in (1, 2, 3)}
    _setup_db(monkeypatch, issues)

    def _fake_batch(repo_key, ids, **kw):
        st = kw.get("stats")
        if isinstance(st, dict):
            st["attempted"] = 1
            st["attempted_ids"] = {ids[0]}
        return {}

    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch", _fake_batch)
    pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#1": "", "#2": "", "#3": ""},
        ["#1", "#2", "#3"], {}, 3)

    assert issues[1]["marker"] != ""
    assert issues[2]["marker"] == ""
    assert issues[3]["marker"] == ""




def test_real_title_without_issue_row_served_from_process_cache(monkeypatch):
    _setup_db(monkeypatch, {}, marker_ok=True)
    calls = []

    def _fake_batch(repo_key, ids, **kw):
        calls.append(list(ids))
        _mark_attempted(kw, ids)
        return {"#7": "真实标题 7"}

    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch", _fake_batch)
    events_by_issue = {"#7": [{"repo_key": "gitcode:o/r", "title": "issue_opened"}]}

    out1 = pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#7": "issue_opened"}, ["#7"],
        events_by_issue, 1)
    assert calls == [["#7"]]
    assert out1["#7"] == "真实标题 7"
    assert ("gitcode:o/r", 7) in pipeline_mod._TITLE_REAL_CACHE

    out2 = pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], {"#7": "issue_opened"}, ["#7"],
        events_by_issue, 1)
    assert calls == [["#7"]]
    assert out2["#7"] == "真实标题 7"


def test_batch_submitted_counts_queued_tasks(monkeypatch):
    monkeypatch.setattr(ep_mod, "_resolve_issue_read_token", lambda rk: "tok")
    monkeypatch.setattr(ep_mod, "_build_issue_read_client",
                        lambda *a: _fake_client(delay=0.6))
    stats = {}
    ep_mod.fetch_issue_titles_batch(
        "gitcode:o/r", ["#1", "#2", "#3"], max_workers=1,
        deadline_seconds=0.3, timeout=0.3, stats=stats)
    assert stats["submitted"] == 3
    assert stats["attempted"] == 1
    assert stats["submitted"] - stats["attempted"] == 2


def test_batch_attempted_counts_started_only(monkeypatch):
    monkeypatch.setattr(ep_mod, "_resolve_issue_read_token", lambda rk: "tok")
    monkeypatch.setattr(ep_mod, "_build_issue_read_client",
                        lambda *a: _fake_client(delay=0.6))
    stats = {}
    ep_mod.fetch_issue_titles_batch(
        "gitcode:o/r", ["#1", "#2", "#3"], max_workers=1,
        deadline_seconds=0.3, timeout=0.3, stats=stats)
    assert stats["attempted"] == 1
    assert len(stats["attempted_ids"]) == 1


def test_batch_deadline_includes_token_resolution(monkeypatch):
    def _slow_token(rk):
        time.sleep(0.2)
        return "tok"

    monkeypatch.setattr(ep_mod, "_resolve_issue_read_token", _slow_token)
    client = _fake_client(titles={1: "T1"})
    built = []
    monkeypatch.setattr(ep_mod, "_build_issue_read_client",
                        lambda *a: built.append(1) or client)
    stats = {}
    started = time.monotonic()
    out = ep_mod.fetch_issue_titles_batch(
        "gitcode:o/r", ["#1"], max_workers=1,
        deadline_seconds=0.1, timeout=0.1, stats=stats)
    elapsed = time.monotonic() - started

    assert out == {}
    assert stats["attempted"] == 0
    assert built == []
    assert client.calls == []
    assert elapsed < 0.5, elapsed


def test_marker_read_chunks_large_window(monkeypatch):
    n = 450
    issues = {i: {"title": "", "marker": ""} for i in range(1, n + 1)}
    db = _setup_db(monkeypatch, issues)
    select_sizes = []
    _orig_execute = db.cur.execute

    def _exec(sql, params=()):
        s = " ".join(str(sql).split())
        if s.startswith("SELECT repo_key, issue_number, title_fetched_at"):
            m = re.search(r"issue_number IN \(([^)]*)\)", s)
            select_sizes.append(m.group(1).count("?"))
        return _orig_execute(sql, params)

    monkeypatch.setattr(db.cur, "execute", _exec)

    def _fake_batch(repo_key, ids, **kw):
        _mark_attempted(kw, ids)
        return {}

    monkeypatch.setattr(ep_mod, "fetch_issue_titles_batch", _fake_batch)
    ids = [f"#{i}" for i in range(1, n + 1)]
    title_map = {iid: "" for iid in ids}
    events_by_issue = {iid: [{"repo_key": "gitcode:o/r", "title": "issue_opened"}]
                       for iid in ids}
    pipeline_mod._backfill_window_titles(
        "gitcode:o/r", ["gitcode:o/r"], title_map, ids, events_by_issue, n)

    assert select_sizes == [200, 200, 50]
