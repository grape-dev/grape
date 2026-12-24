import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH",
                      os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

import pytest

from src.domains.runtime import issues_center as ics
from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

OWNER = "org6336"
REPO = "asyncattach"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"

USER = {"id": 1, "username": "u6336", "auth_type": "internal", "token": "tok6336"}


def _body(title, description="d", scene_id=""):
    return ics.TaskCreateBody(repo_key=f"{OWNER}/{REPO}", title=title,
                              description=description, scene_id=scene_id)


def _clean_repo():
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "issue_state", "events", "agent_tasks",
                   "grape_t_issue_external_sync"):
            try:
                c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _clean_repo()
    yield
    _clean_repo()


def _patch_create_path(monkeypatch, post):
    monkeypatch.setattr(ics, "_attach_list", lambda *a, **k: [])
    monkeypatch.setattr(ics, "ensure_issue_task", lambda *a, **k: 1)
    monkeypatch.setattr(ics, "_create_issue_unified", post)
    monkeypatch.setattr("src.domains.mgmt.public.get_repo_scene", lambda *a, **k: "")
    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                        lambda *a, **k: {"seq": 0})
    monkeypatch.setattr("src.domains.runtime.engine.service.warm_knowledge_cache",
                        lambda *a, **k: None)


def _patch_worker_path(monkeypatch, create_ret):
    monkeypatch.setattr(ics, "_resolve_external_sync_token", lambda *a, **k: "tok-worker")
    monkeypatch.setattr(ics, "ensure_issue_task", lambda *a, **k: 1)
    monkeypatch.setattr(ics, "_create_issue_unified", create_ret)
    monkeypatch.setattr(ics, "_internal_issue_trigger_contract",
                        lambda *a, **k: ({}, {}))
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                        lambda *a, **k: {"seq": 0})
    monkeypatch.setattr("src.api.session_store.set_issue_stage", lambda *a, **k: None)
    monkeypatch.setattr("src.api.session_store.set_issue_scene", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.vcs.api_client.remember_open_issue_title",
                        lambda *a, **k: None)


async def _degrade_create(monkeypatch, title):
    import time

    monkeypatch.setenv("ISSUE_EXTERNAL_SYNC", "1")
    monkeypatch.setenv("ISSUE_EXTERNAL_SYNC_AUTORUN", "0")

    def _hang(*a, **k):
        time.sleep(0.6)
        return {"number": 999}

    _patch_create_path(monkeypatch, _hang)
    monkeypatch.setattr(ics, "CREATE_UPSTREAM_TIMEOUT", 0.15)
    monkeypatch.setattr(ics, "CREATE_HTTP_TIMEOUT", 0.1)
    monkeypatch.setattr(ics, "_find_open_issue_by_title", lambda *a, **k: None)

    async def _no_reconcile(*a, **k):
        return None

    monkeypatch.setattr(ics, "_reconcile_created_issue", _no_reconcile)
    return await ics.create_task_via_issue(_body(title), USER)



async def test_fast_path_keeps_upstream_number_contract(monkeypatch):
    monkeypatch.setenv("ISSUE_EXTERNAL_SYNC", "1")
    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 700})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", lambda *a, **k: None)

    result = await ics.create_task_via_issue(_body("fast"), USER)

    assert result["created"] is True
    assert result["issue_number"] == 700
    assert "external_sync" not in result



async def test_timeout_degrades_to_preassigned_number_and_pending(monkeypatch):
    result = await _degrade_create(monkeypatch, "slow")

    assert result["created"] is True
    assert result["external_sync"]["status"] == "pending"
    pre = result["issue_number"]
    assert isinstance(pre, int) and pre > 0
    assert result["external_sync"]["preassigned_number"] == pre
    assert "预分配号" in result["message"]

    status = ics.get_external_sync_status(REPO_KEY, pre)
    assert status is not None
    assert status["status"] == "pending"
    assert status["preassigned_number"] == pre



async def test_worker_syncs_new_issue_and_migrates_card_key(monkeypatch):
    result = await _degrade_create(monkeypatch, "migrate")
    pre = result["issue_number"]

    created = {}

    def _create(*a, **k):
        created["called"] = True
        return {"number": 501}

    _patch_worker_path(monkeypatch, _create)
    monkeypatch.setattr(ics, "_find_open_issue_by_title", lambda *a, **k: None)

    n = ics.run_external_sync_tick()
    assert n == 1
    assert created.get("called") is True

    status = ics.get_external_sync_status(REPO_KEY, pre)
    assert status["status"] == "synced"
    assert status["issue_number"] == "501"
    status2 = ics.get_external_sync_status(REPO_KEY, 501)
    assert status2["preassigned_number"] == pre



async def test_worker_adopts_existing_issue_without_duplicate(monkeypatch):
    result = await _degrade_create(monkeypatch, "webhook-first")
    pre = result["issue_number"]

    def _must_not_create(*a, **k):
        raise AssertionError("后台查重命中既有单时不得重复建单")

    _patch_worker_path(monkeypatch, _must_not_create)
    monkeypatch.setattr(ics, "_find_open_issue_by_title", lambda *a, **k: 612)

    assert ics.run_external_sync_tick() == 1
    status = ics.get_external_sync_status(REPO_KEY, pre)
    assert status["status"] == "synced"
    assert status["issue_number"] == "612"



async def test_worker_failure_marks_failed_with_backoff_then_retry(monkeypatch):
    result = await _degrade_create(monkeypatch, "fail")
    pre = result["issue_number"]

    def _boom(*a, **k):
        raise RuntimeError("create issue failed: HTTP 502 upstream")

    _patch_worker_path(monkeypatch, _boom)
    monkeypatch.setattr(ics, "_find_open_issue_by_title", lambda *a, **k: None)

    assert ics.run_external_sync_tick() == 1
    status = ics.get_external_sync_status(REPO_KEY, pre)
    assert status["status"] == "failed"
    assert status["attempts"] == 1
    assert status["next_retry_at"] > 0
    assert "502" in status["last_error"]

    assert ics.retry_failed_issue_sync() >= 1
    status2 = ics.get_external_sync_status(REPO_KEY, pre)
    assert status2["status"] == "pending"
    assert status2["next_retry_at"] == 0



def test_backoff_sequence_and_cap(monkeypatch):
    monkeypatch.delenv("ISSUE_EXTERNAL_SYNC_BACKOFF_SEC", raising=False)
    assert ics._external_sync_backoff_sec(1) == 15
    assert ics._external_sync_backoff_sec(2) == 30
    assert ics._external_sync_backoff_sec(3) == 60
    assert ics._external_sync_backoff_sec(4) == 120
    assert ics._external_sync_backoff_sec(20) == 3600
