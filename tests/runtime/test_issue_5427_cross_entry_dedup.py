"""入站近窗去重按 (repo_key, issue_id, agent_type) + 60s 收敛。

同一 Issue 的建单同步补发与平台 webhook 回流事件类型可能不同
（issue_opened / 空串），去重键不按 event_type 判等。a2a_event 与评论族
有各自更精确的去重窗口，不参与通用近窗，也不作为命中源。
"""
import json
import sys
import threading
from contextlib import ExitStack
from unittest.mock import patch

import pytest

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.kernel.token_resolver",
    "src.domains.runtime.engine.service",
)


@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import sqlite3
    import src.kernel.session_manager as _sm
    import src.api.db_setup as _dbs

    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    _real_db, _real_lock = _sm.db, _sm.db_lock
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    _dbs.init_database()
    from src.domains.runtime.pipeline import event_pipeline as _ep
    _ep._BOT_OPEN_RECOMMEND_WINDOWS.clear()
    yield
    for _m in list(sys.modules.values()):
        try:
            if getattr(_m, "db", None) is _conn:
                _m.db = _real_db
            if getattr(_m, "db_lock", None) is _lock:
                _m.db_lock = _real_lock
        except Exception:
            pass
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    _conn.close()


from src.domains.runtime.pipeline import event_pipeline as ep


def _db():
    from src.kernel.session_manager import db as _conn
    return _conn


def _db_lock():
    from src.kernel.session_manager import db_lock as _lock
    return _lock


RK = "gitcode:test/i5427"
ISSUE = "#901"
AGENT = "vod"


def _issue_payload(num, action="open", description="cross entry dedup"):
    return {
        "object_kind": "issue",
        "project": {"path_with_namespace": "test/i5427"},
        "object_attributes": {"id": num, "iid": num, "number": num,
                              "title": f"T{num}", "action": action,
                              "description": description},
        "issue": {"iid": num, "number": num},
        "user": {"username": "alice"},
    }


def _issue_updated_payload(num, description="cross entry dedup"):
    payload = _issue_payload(num, action="update", description=description)
    payload["changes"] = {"title": {"previous": f"T{num} old"}}
    return payload


def _run(payload, header="Issue Hook"):
    return ep.run_pipeline(
        json.dumps(payload).encode(), {"X-GitCode-Event": header},
        account="test/i5427", repo_key_override="test/i5427")


def _patches():
    return [
        patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]),
        patch("src.kernel.token_resolver.TokenResolver.resolve_config_level",
              side_effect=Exception("no token")),
    ]


def _run_with_patches(payload, header="Issue Hook"):
    with ExitStack() as stack:
        for p in _patches():
            stack.enter_context(p)
        return _run(payload, header=header)


def _seed_stage(num, stage):
    with _db_lock():
        c = _db().cursor()
        c.execute(
            "INSERT OR REPLACE INTO issue_state (repo_key, issue_id, stage, owner_agent) "
            "VALUES (?,?,?,?)",
            (RK, f"#{num}", stage, stage))
        _db().commit()


def _clean():
    with _db_lock():
        c = _db().cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM event_active_guard WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM event_skipped WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM issue_state WHERE repo_key=?", (RK,))
        _db().commit()


def _events_count():
    with _db_lock():
        c = _db().cursor()
        c.execute("SELECT COUNT(*) FROM events WHERE repo_key=?", (RK,))
        return int(c.fetchone()[0])


def _insert_event(event_type, created_at=None, agent_type=AGENT, issue_id=ISSUE):
    from src.kernel.time_utils import db_now_str
    with _db_lock():
        c = _db().cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, created_at) "
            "VALUES (?,?,?,?,?)",
            (RK, issue_id, event_type, agent_type, created_at or db_now_str()))
        seq = int(c.lastrowid or 0)
        _db().commit()
        return seq


def _release_guard():
    from src.domains.runtime.event_store import release_event_guard
    release_event_guard(RK, ISSUE, AGENT, 0)


def test_second_entry_same_event_deduped():
    """两条同 (issue,agent) 入口：第二条在 60s 窗口内判重并复用首条 seq。"""
    _clean()
    first = _run_with_patches(_issue_payload(901))
    assert first.get("seq"), f"首条入口应建事件，实际 {first}"
    _release_guard()

    second = _run_with_patches(_issue_payload(901))
    assert second.get("skipped") == "duplicate_recent_window", second
    assert second.get("existing_seq") == first["seq"]
    assert _events_count() == 1


def test_different_event_type_same_key_deduped():
    """窗口内不同类型入口（issue_updated → issue_opened）同键判重。"""
    _clean()
    _seed_stage(901, "vod")
    first = _run_with_patches(_issue_updated_payload(901))
    assert first.get("seq"), f"首条入口应建事件，实际 {first}"
    assert first.get("event_type") == "issue_updated", first
    _release_guard()

    out = _run_with_patches(_issue_payload(901))
    assert out.get("skipped") == "duplicate_recent_window", out
    assert out.get("existing_seq") == first["seq"]
    assert _events_count() == 1


def test_window_expired_allows_replay():
    """窗口外的事件不构成重复，合法重派放行。"""
    _clean()
    from src.kernel.time_utils import db_now_str
    _insert_event("issue_opened", db_now_str(-120))
    out = _run_with_patches(_issue_payload(901))
    assert out.get("seq"), f"窗口外事件不应被判重，实际 {out}"
    assert out.get("skipped") != "duplicate_recent_window", out
    assert _events_count() == 2


def test_persisted_exempt_rows_do_not_block_generic_entry():
    """已落库的豁免行（a2a/评论/审计留痕）不作为命中源拦截普通入站。"""
    _clean()
    exempt_types = (
        "a2a_event", "issue_comment", "note_hook_pr",
        "runtime_blocked", "admin_action", "cross_scene_handoff",
    )
    for et in exempt_types:
        _insert_event(et)
    out = _run_with_patches(_issue_payload(901))
    assert out.get("seq"), f"豁免源行不应拦掉合法入站，实际 {out}"
    assert out.get("skipped") != "duplicate_recent_window", out
    assert _events_count() == len(exempt_types) + 1
