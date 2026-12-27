import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import alerts as al
from src.domains.insight.observability import gap as gmod
from src.domains.insight.observability import logs as lg

UID = 9955
REPO = "gitcode:org/i6505-mine"
OTHER = "gitcode:org/i6505-theirs"
MARK = "i6505"


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.isoformat()


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for sql, params in (
            ("DELETE FROM obs_log WHERE msg LIKE ? OR source LIKE ?",
             ("%" + MARK + "%", MARK + "%")),
            ("DELETE FROM agent_tasks WHERE id LIKE 't_6505%'", ()),
            ("DELETE FROM user_repos WHERE user_id=?", (UID,)),
            ("DELETE FROM runtime_credentials WHERE name LIKE ?", (MARK + "%",)),
            ("DELETE FROM obs_alert_events WHERE rule_name='logs_last_seen_at'", ()),
        ):
            try:
                c.execute(sql, params)
            except Exception:
                pass
        db.commit()


def _grant(repo_key):
    from src.kernel.session_manager import db, db_lock
    owner, _, name = repo_key.split(":", 1)[1].partition("/")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin,"
                  " is_join) VALUES (?,?,?,?,1,1)", (UID, repo_key, owner, name))
        db.commit()


def _reset_logs_rule():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE obs_alert_rules SET enabled=1, threshold=900, window_sec=900"
                  " WHERE name='logs_last_seen_at'")
        db.commit()
    al._short_cache_clear("rules")


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    al.seed_rules()
    _grant(REPO)
    _reset_logs_rule()
    yield
    _reset_logs_rule()
    _clean()


def _rows(**kw):
    from src.kernel.session_manager import db, db_lock
    sql = "SELECT * FROM obs_log WHERE msg LIKE ?"
    params = ["%" + MARK + "%"]
    for k, v in kw.items():
        sql += f" AND {k}=?"
        params.append(v)
    with db_lock:
        c = db.cursor()
        c.execute(sql, tuple(params))
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in c.fetchall()]


def _events(status=None):
    from src.kernel.session_manager import db, db_lock
    sql = "SELECT * FROM obs_alert_events WHERE rule_name='logs_last_seen_at'"
    params = []
    if status:
        sql += " AND status=?"
        params.append(status)
    with db_lock:
        c = db.cursor()
        c.execute(sql, tuple(params))
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in c.fetchall()]


def _ingest(ts, level, msg, source=MARK + "-s", repo=REPO):
    return lg.ingest([{"ts": ts, "level": level, "source": source, "repo_key": repo,
                       "msg": msg}])


def _mk_task(tid, completed_ago_sec, status="completed", repo=REPO):
    from src.kernel.session_manager import db, db_lock
    now = _now()
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, repo_key,"
                  " agent_type, user_id, status, created_at, started_at, completed_at)"
                  " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (tid, "s-" + tid, 1, "p", repo, "coding", UID, status,
                   _iso(now - timedelta(minutes=30)),
                   _iso(now - timedelta(minutes=29)),
                   _iso(now - timedelta(seconds=completed_ago_sec))))
        db.commit()


def test_worker_buffer_retains_logs_until_heartbeat_ack():
    from src.domains.runtime.engine import agent as ag
    ag._worker_log_buffer.clear()
    try:
        first = {"ts": "2026-12-27T10:00:00+00:00", "level": "WARNING",
                 "message": MARK + " first"}
        second = {"ts": "2026-12-27T10:00:01+00:00", "level": "ERROR",
                  "message": MARK + " second"}
        ag._worker_log_buffer.extend([first, second])
        sent = ag._collect_recent_logs()
        assert sent == [first, second]
        assert list(ag._worker_log_buffer) == [first, second]

        third = {"ts": "2026-12-27T10:00:02+00:00", "level": "WARNING",
                 "message": MARK + " third"}
        ag._worker_log_buffer.append(third)
        assert not ag._heartbeat_logs_accepted(None)
        assert not ag._heartbeat_logs_accepted(
            {"status": "ok", "log_ingest": {"ok": False}})
        assert ag._heartbeat_logs_accepted(
            {"status": "ok", "log_ingest": {"ok": True}})
        assert ag._heartbeat_logs_accepted({"status": "ok"})
        assert list(ag._worker_log_buffer) == [first, second, third]

        ag._ack_sent_logs(sent)
        assert list(ag._worker_log_buffer) == [third]
    finally:
        ag._worker_log_buffer.clear()


def test_ingest_failure_is_counted_and_reported(monkeypatch):
    import threading
    from src.kernel import owner_db

    class _FailCursor:
        rowcount = 0

        def execute(self, *args, **kwargs):
            raise RuntimeError("storage offline")

    class _FailDb:
        def cursor(self):
            return _FailCursor()

        def commit(self):
            pass

    monkeypatch.setattr(owner_db, "db_pair", lambda domain: (_FailDb(), threading.Lock()))
    before = lg.ingest_stats()
    rec = {"ts": _iso(_now()), "level": "ERROR", "source": MARK + "-fail",
           "repo_key": REPO, "msg": MARK + " ingest failure"}
    res = lg.ingest_result([rec])
    assert res["ok"] is False and res["stored"] == 0 and res["failed"] == 1
    assert lg.ingest([rec]) == 0
    after = lg.ingest_stats()
    assert after["failures"] == before["failures"] + 2
    assert after["failed_rows"] >= before["failed_rows"] + 2
    assert after["last_error_at"]
    assert "storage offline" in after["last_error"]
    assert after["last_ok_at"] == before["last_ok_at"]


def test_query_freshness_matches_data_and_explains_stale_window():
    now = _now()
    old = _iso(now - timedelta(hours=2))
    fresh = _iso(now - timedelta(seconds=30))
    _ingest(old, "ERROR", MARK + " old error", source=MARK + "-old")
    _ingest(fresh, "WARNING", MARK + " fresh warning", source=MARK + "-fresh")
    user = {"id": UID, "username": "u", "org_id": 0, "org_role": "owner"}

    res = lg.query(user)
    assert res["total"] == 2
    assert res["data_freshness"]["last_ts"] == res["items"][0]["ts"] == fresh
    assert 0 <= res["data_freshness"]["stale_sec"] < 120
    assert "note" not in res

    only_err = lg.query(user, level="ERROR")
    assert only_err["data_freshness"]["last_ts"] == old
    assert only_err["data_freshness"]["stale_sec"] > 7000

    since = _iso(now - timedelta(minutes=30))
    empty = lg.query(user, level="ERROR", since=since)
    assert empty["total"] == 0
    assert empty["data_freshness"]["last_ts"] == old
    assert empty["data_freshness"]["stale_sec"] > 7000
    note = empty["note"]
    assert note == empty["data_freshness"]["note"]
    assert "最新可见行" in note and "早于 since" in note
    assert "POST /api/admin/obs/logs/backfill" in note
    assert "不可回填" not in note

    no_rows = lg.query(user, q=MARK + "-absent")
    assert no_rows["data_freshness"] == {"last_ts": None, "stale_sec": None}
    assert "note" not in no_rows
    nobody = lg.query({"id": 424243, "username": "nobody", "org_id": 0})
    assert nobody["data_freshness"] == {"last_ts": None, "stale_sec": None}


def test_logs_last_seen_gap_fires_with_terminal_tasks_and_resolves():
    now = _now()
    _ingest(_iso(now - timedelta(minutes=30)), "ERROR", MARK + " stale log")
    _mk_task("t_6505_old", completed_ago_sec=1800)
    gmod.probe_all()
    assert _events("firing") == []

    _mk_task("t_6505_recent", completed_ago_sec=60)
    gmod.probe_all()
    firing = _events("firing")
    assert len(firing) == 1
    ev = firing[0]
    assert ev["source"] == "gap" and ev["level"] == "platform"
    assert ev["metric"] == "gap_logs_last_seen_at"
    assert 1700 < float(ev["value"]) < 1900

    _ingest(_iso(_now()), "WARNING", MARK + " recovered log")
    gmod.probe_all()
    assert _events("firing") == []
    assert len(_events("resolved")) == 1


def test_backfill_from_worker_files_window_and_idempotence(tmp_path, monkeypatch):
    from src.kernel import config as cfg
    monkeypatch.setattr(cfg, "LOG_DIR", str(tmp_path))
    workers = tmp_path / "workers"
    workers.mkdir()
    now = _now()
    inside = _iso(now - timedelta(minutes=5))
    outside = _iso(now - timedelta(hours=3))
    entries = [
        {"ts": inside, "level": "WARNING", "component": "worker",
         "message": f"[task t_6505bf00] [repo:{REPO}] {MARK} backfill",
         "worker_id": 7, "worker_name": MARK + "-worker"},
        {"ts": inside, "level": "INFO", "component": "worker",
         "message": MARK + " info", "worker_id": 7, "worker_name": MARK + "-worker"},
        {"ts": outside, "level": "ERROR", "component": "worker",
         "message": MARK + " outside", "worker_id": 7, "worker_name": MARK + "-worker"},
    ]
    (workers / "7.log").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\nnot-json\n",
        encoding="utf-8")
    since = _iso(now - timedelta(minutes=10))
    until = _iso(now)

    res = lg.backfill_from_worker_files(since, until)
    assert res["ok"] is True and res["files"] == 1
    assert res["matched"] == 2 and res["ingested"] == 1
    rows = _rows(source=MARK + "-worker")
    assert len(rows) == 1
    assert rows[0]["level"] == "WARNING"
    assert rows[0]["task_id"] == "t_6505bf00" and rows[0]["repo_key"] == REPO

    again = lg.backfill_from_worker_files(since, until)
    assert again["ingested"] == 0
    assert len(_rows(source=MARK + "-worker")) == 1
    with pytest.raises(ValueError):
        lg.backfill_from_worker_files("")


def test_admin_backfill_endpoint_and_audit(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.deps import require_admin
    from src.api.main import app
    from src.domains.mgmt.auth.audit import EVENT_TYPES
    from src.kernel import config as cfg

    monkeypatch.setattr(cfg, "LOG_DIR", str(tmp_path))
    workers = tmp_path / "workers"
    workers.mkdir()
    now = _now()
    inside = _iso(now - timedelta(minutes=2))
    (workers / "9.log").write_text(json.dumps({
        "ts": inside, "level": "ERROR", "component": "worker",
        "message": f"[task t_6505ad00] [repo:{REPO}] {MARK} admin backfill",
        "worker_id": 9, "worker_name": MARK + "-admin",
    }) + "\n", encoding="utf-8")
    app.dependency_overrides[require_admin] = lambda: {"id": 1, "username": "admin"}
    try:
        with TestClient(app) as cli:
            body = {"since": _iso(now - timedelta(minutes=10)), "until": _iso(now)}
            r = cli.post("/api/admin/obs/logs/backfill", json=body)
            assert r.status_code == 200, r.text
            assert r.json()["ingested"] == 1
            r2 = cli.post("/api/admin/obs/logs/backfill", json=body)
            assert r2.status_code == 200 and r2.json()["ingested"] == 0
            r3 = cli.post("/api/admin/obs/logs/backfill", json={"since": "not-a-time"})
            assert r3.status_code == 400
            r4 = cli.post("/api/admin/obs/logs/backfill", json={"until": _iso(now)})
            assert r4.status_code in (400, 422)
        assert "admin_obs_logs_backfilled" in EVENT_TYPES
    finally:
        app.dependency_overrides.pop(require_admin, None)


def test_heartbeat_reports_log_ingest_failure(tmp_path, monkeypatch):
    from src.domains.insight import public as ins_public
    from src.domains.runtime.engine import agent as ag
    from src.domains.runtime.routes import runtime as rt
    from src.kernel import config as cfg

    monkeypatch.setattr(cfg, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(rt, "_client_ip", lambda r: "127.0.0.1")

    class _Req:
        class client:
            host = "127.0.0.1"

    body = rt.HeartbeatBody(runtime_ids=[], log_lines=[rt.LogLineBody(
        ts=_iso(_now()), level="ERROR",
        message=f"[task t_6505cd00] [repo:{REPO}] {MARK} heartbeat log")])

    def _fail(*args, **kwargs):
        raise RuntimeError("insight db down")

    monkeypatch.setattr(ins_public, "ingest_logs_result", _fail)
    failed = asyncio.run(rt.runtime_heartbeat(body, _Req(), credential_id=7))
    assert failed["status"] == "ok"
    assert failed["log_ingest"]["ok"] is False
    assert failed["log_ingest"]["stored"] == 0
    assert not ag._heartbeat_logs_accepted(failed)

    monkeypatch.setattr(ins_public, "ingest_logs_result", lambda recs, default_source="master": {
        "ok": True, "stored": 1, "failed": 0, "received": len(recs),
        "accepted": len(recs), "error": ""})
    ok = asyncio.run(rt.runtime_heartbeat(body, _Req(), credential_id=7))
    assert ok["status"] == "ok"
    assert ok["log_ingest"]["ok"] is True and ok["log_ingest"]["stored"] == 1
    assert ag._heartbeat_logs_accepted(ok)
