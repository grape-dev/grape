"""历史 Issue 批量回填（Issue #7692）测试。

覆盖：真实枚举（含 GitHub PR 过滤）、跳过判定（issue_done / already_dispatched /
invalid_issue_number）、补发成功并写回单条幂等键、幂等重跑、批次级单飞、僵尸批次
自愈、已完成批次复用、结果统计、幂等键写回契约。补发链路用真实
``_issue_opened_pipeline_trigger`` 构造 payload，仅在流水线落库处打桩。
"""
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_backfill.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest

from src.api.db_setup import init_database

init_database()

from src.domains.runtime import issue_backfill
from src.kernel.owner_db import db_pair

REPO = "gitcode:org/backfill"


def _rows(sql, params=()):
    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(sql, params)
        return c.fetchall()


def _exec(sql, params=()):
    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(sql, params)
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    issue_backfill._ensure_tables()
    for _t in (issue_backfill.BATCH_TABLE, issue_backfill.ITEM_TABLE, "events",
               "issue", "issue_state"):
        try:
            _exec(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
        except Exception:
            pass
    yield
    for _t in (issue_backfill.BATCH_TABLE, issue_backfill.ITEM_TABLE, "events",
               "issue", "issue_state"):
        try:
            _exec(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
        except Exception:
            pass


def _make_event(issue_number, idempotency_key=""):
    from src.domains.runtime.event_store import append_event
    return append_event(
        repo_key=REPO, event_type="issue_opened", title="t",
        issue_id=f"#{issue_number}", source="gitcode", agent_type="vod",
        actor="u1", summary="s", payload={}, status="pending",
        idempotency_key=idempotency_key)


def test_completed_issue_skipped(monkeypatch):
    _exec("INSERT INTO issue (user_id, assignee, repo_key, issue_number, status) "
          "VALUES ('1','u',?,7,'completed')", (REPO,))
    monkeypatch.setattr(issue_backfill, "_list_open_issues",
                        lambda _rk, **_kw: [{"number": 7, "title": "done", "user_login": "u"}])
    monkeypatch.setattr(issue_backfill, "_emit_issue_opened",
                        lambda *a, **k: pytest.fail("should not emit"))
    batch = issue_backfill.start_backfill(REPO, trigger="manual", run_async=False)
    assert batch["skipped"] == 1 and batch["success"] == 0
    items = issue_backfill.list_batch_items(REPO, batch["batch_id"])
    assert items[0]["status"] == "skipped"
    assert items[0]["reason"] == issue_backfill.SKIP_REASON_ISSUE_DONE


def test_already_in_pipeline_skipped(monkeypatch):
    _exec("INSERT INTO issue_state (repo_key, issue_id, stage) VALUES (?,?,?)",
          (REPO, "#8", "coding"))
    monkeypatch.setattr(issue_backfill, "_list_open_issues",
                        lambda _rk, **_kw: [{"number": 8, "title": "x", "user_login": ""}])
    monkeypatch.setattr(issue_backfill, "_emit_issue_opened",
                        lambda *a, **k: pytest.fail("should not emit"))
    batch = issue_backfill.start_backfill(REPO, trigger="manual", run_async=False)
    items = issue_backfill.list_batch_items(REPO, batch["batch_id"])
    assert items[0]["status"] == "skipped"
    assert items[0]["reason"] == issue_backfill.SKIP_REASON_ALREADY_DISPATCHED


def test_emit_success_attaches_idempotency_and_rerun_skips(monkeypatch):
    def _emit(_rk, number, *_a, **_k):
        return _make_event(number)

    monkeypatch.setattr(issue_backfill, "_list_open_issues",
                        lambda _rk, **_kw: [{"number": 9, "title": "x", "user_login": "u"}])
    monkeypatch.setattr(issue_backfill, "_emit_issue_opened", _emit)
    batch = issue_backfill.start_backfill(REPO, trigger="manual", run_async=False)
    assert batch["success"] == 1
    key = issue_backfill.backfill_idempotency_key(9)
    row = _rows("SELECT seq, idempotency_key FROM events WHERE repo_key=? "
                "AND issue_id='#9'", (REPO,))
    assert row and row[0][1] == key
    seq = int(row[0][0])

    # 第二次重跑：同一 issue 经幂等键命中 -> 跳过并回显既有 seq，不再补发。
    monkeypatch.setattr(issue_backfill, "_emit_issue_opened",
                        lambda *a, **k: pytest.fail("idempotent rerun must not emit"))
    batch2 = issue_backfill.start_backfill(REPO, trigger="manual", run_async=False)
    assert batch2["batch_id"] != batch["batch_id"]
    assert batch2["skipped"] == 1
    items = issue_backfill.list_batch_items(REPO, batch2["batch_id"])
    assert items[0]["status"] == "skipped"
    assert items[0]["reason"] == issue_backfill.SKIP_REASON_ALREADY_DISPATCHED
    assert items[0]["event_seq"] == seq


def _insert_running(batch_id="running-1", trigger="hosting", created_at=None,
                    heartbeat_at=None):
    now = created_at or issue_backfill._now()
    _exec(
        f"INSERT INTO {issue_backfill.BATCH_TABLE} (id, repo_key, trigger_type, "
        "status, total, success_count, failed_count, skipped_count, error, active, "
        "created_at, completed_at, heartbeat_at) "
        "VALUES (?,?,?,'running',0,0,0,0,'',1,?,'',?)",
        (batch_id, REPO, trigger, now, heartbeat_at or now))


def test_batch_single_flight_reuses_running_row(monkeypatch):
    # 另一进程已写入运行中批次：同仓库再次触发复用同一批次，不再新建。
    _insert_running()
    monkeypatch.setattr(issue_backfill, "_run_batch",
                        lambda *_a, **_k: pytest.fail("must not run a new batch"))
    got = issue_backfill.start_backfill(REPO, trigger="manual", run_async=False)
    assert got["reused"] is True
    assert got["batch_id"] == "running-1"
    _n = _rows(f"SELECT COUNT(*) FROM {issue_backfill.BATCH_TABLE} WHERE repo_key=?", (REPO,))
    assert _n[0][0] == 1


def test_stale_running_batch_reclaimed_and_rerun(monkeypatch):
    # 进程被 kill 后留下的 active=1 批次心跳陈旧：下次触发收口为失败并新建批次。
    _insert_running(batch_id="zombie-1", created_at="2000-01-01T00:00:00+00:00",
                    heartbeat_at="2000-01-01T00:00:00+00:00")
    monkeypatch.setattr(issue_backfill, "_list_open_issues", lambda _rk, **_kw: [])
    batch = issue_backfill.start_backfill(REPO, trigger="manual", run_async=False)
    assert batch["batch_id"] != "zombie-1"
    assert batch["status"] == "completed"
    old = issue_backfill.get_batch(REPO, "zombie-1")
    assert old["status"] == "failed"
    assert old["error"].startswith("stale_timeout")


def test_completed_batch_reused_within_window_for_hosting(monkeypatch):
    monkeypatch.setattr(issue_backfill, "_list_open_issues", lambda _rk, **_kw: [])
    first = issue_backfill.start_backfill(REPO, trigger="manual", run_async=False)
    again = issue_backfill.start_backfill(REPO, trigger="hosting", run_async=False)
    assert again["reused"] is True and again["batch_id"] == first["batch_id"]
    # 手动重跑始终新建，以便回填新出现的 open Issue。
    rerun = issue_backfill.start_backfill(REPO, trigger="manual", run_async=False)
    assert rerun.get("reused") is not True and rerun["batch_id"] != first["batch_id"]


def test_invalid_issue_number_reason(monkeypatch):
    monkeypatch.setattr(issue_backfill, "_list_open_issues",
                        lambda _rk, **_kw: [{"number": 0, "title": "x", "user_login": ""}])
    monkeypatch.setattr(issue_backfill, "_emit_issue_opened",
                        lambda *a, **k: pytest.fail("invalid number must not emit"))
    batch = issue_backfill.start_backfill(REPO, trigger="manual", run_async=False)
    items = issue_backfill.list_batch_items(REPO, batch["batch_id"])
    assert items[0]["reason"] == issue_backfill.SKIP_REASON_INVALID_NUMBER


def test_list_open_issues_filters_pull_requests(monkeypatch):
    from src.domains.runtime.vcs.api_client import VcsApiClient

    pages = {
        1: [
            {"number": 1, "title": "issue one", "state": "open",
             "user": {"login": "alice"}},
            {"number": 2, "title": "a PR", "state": "open",
             "pull_request": {"url": "x"}, "user": {"login": "bob"}},
        ],
        2: [{"number": 3, "title": "issue three", "state": "open",
             "author": {"username": "carol"}}],
    }

    def _fake_request(_self, _method, url, *_a, **_k):
        page = int(url.rsplit("page=", 1)[1])
        return pages.get(page, [])

    monkeypatch.setattr(VcsApiClient, "_request", _fake_request)
    client = VcsApiClient("github", "tok", "org", "repo")
    seen_pages = []
    got = client.list_open_issues(max_pages=10, per_page=2, timeout=30, on_page=seen_pages.append)
    assert [i["number"] for i in got] == [1, 3]
    assert got[0]["user_login"] == "alice"
    assert got[1]["user_login"] == "carol"
    assert seen_pages == [1, 2]


def test_enumeration_pages_refresh_heartbeat(monkeypatch):
    # 长枚举分页期间必须持续刷新心跳，否则并发触发会把活批次当僵尸收口并重复补发。
    import datetime as _dt

    ticks = iter(range(100))

    def _now():
        return (_dt.datetime.now(_dt.timezone.utc)
                + _dt.timedelta(seconds=next(ticks))).isoformat()

    monkeypatch.setattr(issue_backfill, "_now", _now)
    beats = []

    def _enumerate(_rk, on_page=None):
        assert callable(on_page)
        for _ in range(2):
            before = _rows(f"SELECT heartbeat_at FROM {issue_backfill.BATCH_TABLE} "
                           "WHERE repo_key=? AND active=1", (REPO,))
            on_page(1)
            after = _rows(f"SELECT heartbeat_at FROM {issue_backfill.BATCH_TABLE} "
                          "WHERE repo_key=? AND active=1", (REPO,))
            beats.append((before[0][0], after[0][0]))
        return []

    monkeypatch.setattr(issue_backfill, "_list_open_issues", _enumerate)
    batch = issue_backfill.start_backfill(REPO, trigger="manual", run_async=False)
    assert batch["status"] == "completed"
    assert len(beats) == 2
    assert all(before != after for before, after in beats)


def _stub_pipeline_persist(monkeypatch):
    import json as _json

    def _fake_run(payload_bytes, headers, account="", repo_key_override=""):
        payload = _json.loads(payload_bytes)
        if "issue" in payload:
            num = payload["issue"]["number"]
            title = payload["issue"].get("title", "")
        else:
            num = payload["object_attributes"]["iid"]
            title = payload["object_attributes"].get("title", "")
        seq = _make_event(num)
        _exec("UPDATE events SET payload=? WHERE repo_key=? AND seq=?",
              (_json.dumps(payload), REPO, seq))
        return {"seq": seq}

    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline.run_pipeline", _fake_run)


def test_emit_persists_backfill_marker_and_idempotency(monkeypatch):
    # 端到端：真实枚举 -> 真实 issue_opened 构造/路由 -> 落库带 backfill 标记。
    monkeypatch.setattr(issue_backfill, "_list_open_issues",
                        lambda _rk, **_kw: [{"number": 21, "title": "open issue",
                                      "user_login": "u"}])
    _stub_pipeline_persist(monkeypatch)
    batch = issue_backfill.start_backfill(REPO, trigger="manual", run_async=False)
    assert batch["success"] == 1
    row = _rows("SELECT payload, idempotency_key FROM events "
                "WHERE repo_key=? AND issue_id='#21'", (REPO,))
    assert row
    import json as _json
    payload = _json.loads(row[0][0])
    assert payload.get("backfill") is True
    assert payload.get("backfill_batch_id") == batch["batch_id"]
    assert row[0][1] == issue_backfill.backfill_idempotency_key(21)


def test_set_event_idempotency_key_contract():
    from src.domains.runtime.event_store import set_event_idempotency_key
    seq = _make_event(31, idempotency_key="seed-key")
    assert set_event_idempotency_key(seq, "other-key", REPO) is False
    row = _rows("SELECT idempotency_key FROM events WHERE repo_key=? AND seq=?",
                (REPO, seq))
    assert row[0][0] == "seed-key"
    assert set_event_idempotency_key(seq, "seed-key", REPO) is True
    assert set_event_idempotency_key(999999, "k", REPO) is False


def test_result_statistics(monkeypatch):
    _exec("INSERT INTO issue (user_id, assignee, repo_key, issue_number, status) "
          "VALUES ('1','u',?,11,'completed')", (REPO,))
    monkeypatch.setattr(issue_backfill, "_list_open_issues", lambda _rk, **_kw: [
        {"number": 10, "title": "ok", "user_login": "u"},
        {"number": 11, "title": "done", "user_login": "u"},
        {"number": 12, "title": "boom", "user_login": "u"},
    ])

    def _emit(_rk, number, *_a, **_k):
        if number == 12:
            raise RuntimeError("emit boom")
        return _make_event(number)

    monkeypatch.setattr(issue_backfill, "_emit_issue_opened", _emit)
    batch = issue_backfill.start_backfill(REPO, trigger="manual", run_async=False)
    assert batch["status"] == "completed"
    assert batch["total"] == 3
    assert batch["success"] == 1
    assert batch["skipped"] == 1
    assert batch["failed"] == 1
    items = {i["issue_number"]: i for i in
             issue_backfill.list_batch_items(REPO, batch["batch_id"])}
    assert items[12]["status"] == "failed" and items[12]["reason"] == "emit_failed"