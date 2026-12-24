from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import queue_starve as qs

RT_ID = 96141
CRED_ID = 96141
TAG = "sre"
REPO = "gitcode:grape-dev/issue-6147"
UUID_UID = "64965c55-7cde-43b0-a6da-722f257085bc"
OWNER_NAME = "u6147-owner"


def _iso(seconds_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        for tid in (RT_ID,):
            for t, col in (("engine_capabilities", "runtime_id"), ("agent_runtimes", "id"),
                           ("runtime_credentials", "id")):
                try:
                    c.execute(f"DELETE FROM {t} WHERE {col}=?", (tid,))
                except Exception:
                    pass
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_6147%'")
        c.execute("DELETE FROM grape_accounts WHERE username=?", (OWNER_NAME,))
        db.commit()


def _mk_cred(scope: str, owner_name: str = ""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO runtime_credentials (id, token_hash, name, device_name, "
            "scope, owner_id, owner_name, status) VALUES (?,?,?,?,?,?,?, 'active')",
            (CRED_ID, "h6147", "c-6147", "dev-6147", scope, "", owner_name))
        db.commit()


def _mk_engine():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes (id, name, display_name, credential_id, "
            "status, healthy, installed, probe_status, last_seen_at, scope, owner_id) "
            "VALUES (?,?,?,?,'online',1,1,'ok',?,'global','')",
            (RT_ID, f"eng-{RT_ID}", f"eng-{RT_ID}", CRED_ID, _iso(5)))
        db.commit()


def _mk_cap():
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO engine_capabilities (runtime_id, tag, enabled) "
                  "VALUES (?,?,1)", (RT_ID, TAG))
        db.commit()


def _mk_account(username: str) -> str:
    uid = str(uuid4())
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO grape_accounts (id, username, password_hash, status) "
                  "VALUES (?,?,?,1)", (uid, username, "x-test-only"))
        db.commit()
    return uid


def _mk_task(tid: str, *, user_id, repo_key: str = REPO, seconds_ago: float = 0,
             errors: str = ""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "repo_key, agent_type, user_id, pool_tag, pool_agent_type, event_type, status, "
            "prompt, cwd, skill_files, env_extra, issue_id, created_at, errors) "
            "VALUES (?,?,0,0,?,'sre',?,?,?,'pull_request_merged','queued','x','','{}','{}','',?,?)",
            (tid, f"sess-{tid}", repo_key, user_id, TAG, TAG, _iso(seconds_ago), errors))
        db.commit()


def _task_row(tid: str):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, result_text, errors FROM agent_tasks WHERE id=?", (tid,))
        return c.fetchone()


def _probe(**kw):
    with db_lock:
        c = db.cursor()
        return qs.probe_claim_candidates(c, **kw)


def _sweep(tids, **kw):
    kw.setdefault("warn_seconds", 1800)
    kw.setdefault("cancel_seconds", 3600)
    kw.setdefault("min_age_seconds", 120)
    return qs.sweep_queue_starved_once(task_ids=list(tids), **kw)


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()



def test_safe_uid_returns_int_and_raw_for_uuid():
    assert qs._safe_uid(UUID_UID) == (0, UUID_UID)
    assert qs._safe_uid("12345") == (12345, "12345")
    assert qs._safe_uid(12345) == (12345, "12345")
    assert qs._safe_uid("") == (0, "")
    assert qs._safe_uid(None) == (0, "")


def test_scope_covers_user_scope_uses_string_match_for_uuid():
    assert qs._scope_covers("user", "", OWNER_NAME, REPO, UUID_UID,
                            lambda _n: UUID_UID, explicit_set=False) is False
    assert qs._scope_covers("user", "", OWNER_NAME, REPO, UUID_UID,
                            lambda _n: UUID_UID, explicit_set=True) is True
    assert qs._scope_covers("user", "", OWNER_NAME, REPO, UUID_UID,
                            lambda _n: str(uuid4()), explicit_set=True) is False
    assert qs._scope_covers("user", "", OWNER_NAME, REPO, "12345",
                            lambda _n: 12345, explicit_set=True) is True



def test_probe_with_uuid_user_id_and_global_engine_is_not_structural():
    _mk_cred("global")
    _mk_engine()
    _mk_cap()
    probe = _probe(pool_tag=TAG, repo_key=REPO, user_id=UUID_UID)
    assert probe.reason_code == ""
    assert probe.structural is False
    assert probe.scope_engines == 1


def test_probe_user_scope_engine_matches_uuid_account():
    uid = _mk_account(OWNER_NAME)
    _mk_cred("user", owner_name=OWNER_NAME)
    _mk_engine()
    _mk_cap()
    probe = _probe(pool_tag=TAG, repo_key=REPO, user_id=uid, engine_ids=[RT_ID])
    assert probe.reason_code == "", f"UUID 账号应被 scope=user 覆盖，实际 {probe}"
    assert probe.scope_engines == 1



def test_sweep_processes_uuid_user_id_task():
    _mk_cred("global")
    _mk_engine()
    _mk_cap()
    _mk_task("t_6147uuid", user_id=UUID_UID, seconds_ago=2000)
    _sweep(["t_6147uuid"])
    row = _task_row("t_6147uuid")
    assert row[0] == "queued", "软阈值只告警，不改变任务状态"
    assert qs.already_warned(row[2] or ""), "UUID 行必须落告警标记（原实现在此抛 ValueError）"


def test_sweep_uuid_row_does_not_abort_remaining_tasks():
    _mk_cred("global")
    _mk_engine()
    _mk_cap()
    _mk_task("t_6147uuid2", user_id=UUID_UID, seconds_ago=2000)
    _mk_task("t_6147int2", user_id="12345", seconds_ago=2000)
    _sweep(["t_6147uuid2", "t_6147int2"])
    for tid in ("t_6147uuid2", "t_6147int2"):
        row = _task_row(tid)
        assert qs.already_warned(row[2] or ""), f"{tid} 未被龄期扫描处理（整轮被中断？）"


def test_sweep_isolates_per_task_exception(monkeypatch):
    bad_repo = "gitcode:grape-dev/issue-6147-bad"

    def _fake_probe(cursor, *, pool_tag, repo_key="", user_id=0, **_kw):
        if repo_key == bad_repo:
            raise RuntimeError("boom-6147")
        return qs.CandidateProbe(pool_tag=pool_tag, repo_key=repo_key,
                                 total_runtimes=1, tag_engines=1, scope_engines=1)

    monkeypatch.setattr(qs, "probe_claim_candidates", _fake_probe)
    _mk_task("t_6147bad", user_id="1", repo_key=bad_repo, seconds_ago=4200)
    _mk_task("t_6147good", user_id="2", repo_key=REPO, seconds_ago=4200)
    converged = _sweep(["t_6147bad", "t_6147good"])
    assert converged == 1, "异常任务之外的其它任务必须继续收敛"
    assert _task_row("t_6147bad")[0] == "queued", "异常行跳过，不被误改状态"
    assert _task_row("t_6147good")[0] == "cancelled", "后续任务必须继续扫描并取消"


def test_classify_poll_timeout_uuid_user_id_no_raise():
    from src.domains.runtime.engine.scheduler import (
        _classify_poll_timeout, ERROR_QUEUE_WAIT_TIMEOUT)
    _mk_cred("global")
    _mk_engine()
    _mk_cap()
    _mk_task("t_6147poll", user_id=UUID_UID, seconds_ago=2000)
    with db_lock:
        c = db.cursor()
        out = _classify_poll_timeout(
            c, exec_id=1, task_id="t_6147poll", status="queued",
            started_at="", created_at=_iso(2000), timeout=5400)
    assert out["error_code"] == ERROR_QUEUE_WAIT_TIMEOUT
    assert isinstance(out["text"], str) and out["text"]
    assert out["runtime_sec"] == 0.0 and out["recent_claim"] is False
