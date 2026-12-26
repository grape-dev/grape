from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

from src.domains.runtime import handoff_guard as hg
from src.domains.runtime.event_store import append_event
from src.kernel import time_utils

REPO = "gitcode:tz/repo"

NODES = [
    {"id": "coding", "tag": "coding", "next": "qa", "handoff": "a2a"},
    {"id": "qa", "tag": "qa", "next": "done", "handoff": "complete"},
]


def setup_function(_fn):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id='scene-tz-5425'")
        c.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, name, nodes_json, is_active, repo_key) "
            "VALUES ('scene-tz-5425', 'tz', ?, 1, '')",
            (json.dumps(NODES, ensure_ascii=False),))
        db.commit()


def _issue(number: int) -> int:
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO, str(number)))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, scene_id) "
            "VALUES (0, 'u', ?, ?, 't', 'processing', 'scene-tz-5425')",
            (REPO, str(number)))
        db.commit()
    return number


def _wallclock_event(number: int) -> int:
    seq = append_event(repo_key=REPO, event_type="a2a_event",
                       issue_id=f"#{number}", agent_type="qa",
                       payload={"issue_number": number}, status="queued")
    with db_lock:
        db.cursor().execute(
            "UPDATE events SET created_at='2026-12-03 22:50:36' WHERE seq=?", (seq,))
        db.commit()
    return seq



def test_parse_dt_naive_is_utc_under_sqlite():
    dt = hg._parse_dt_safe("2026-12-03 22:50:36")
    assert dt is not None and dt.utcoffset().total_seconds() == 0
    assert (dt.hour, dt.minute) == (22, 50)


def test_parse_dt_naive_mysql_wallclock_is_cst(monkeypatch):
    monkeypatch.setattr(time_utils, "_db_backend", lambda: "mysql")
    dt = hg._parse_dt_safe("2026-12-03 22:50:36")
    assert dt is not None and dt.utcoffset().total_seconds() == 0
    assert (dt.hour, dt.minute) == (14, 50)


def test_parse_dt_aware_passthrough():
    dt = hg._parse_dt_safe("2026-12-03T14:55:36+00:00")
    assert dt is not None and dt.utcoffset().total_seconds() == 0
    assert (dt.hour, dt.minute) == (14, 55)



def test_fallback_mysql_wallclock_no_false_positive(monkeypatch):
    monkeypatch.setattr(time_utils, "_db_backend", lambda: "mysql")
    n = _issue(2001)
    _wallclock_event(n)
    rep = hg.check_task_handoff({
        "id": "t-tz-1", "repo_key": REPO, "agent_type": "coding",
        "issue_id": f"#{n}", "event_seq": 0,
        "started_at": "2026-12-03T14:55:36+00:00",
    })
    assert rep["status"] == hg.STATUS_MISSING
    assert rep["reason"] == "no_handoff"


def test_fallback_matches_when_event_after_start(monkeypatch):
    monkeypatch.setattr(time_utils, "_db_backend", lambda: "mysql")
    n = _issue(2002)
    _wallclock_event(n)
    rep = hg.check_task_handoff({
        "id": "t-tz-2", "repo_key": REPO, "agent_type": "coding",
        "issue_id": f"#{n}", "event_seq": 0,
        "started_at": "2026-12-03T14:45:36+00:00",
    })
    assert rep["status"] == hg.STATUS_OK
    assert rep["reason"] == "a2a_event_since_start"
