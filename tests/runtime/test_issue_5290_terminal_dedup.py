"""Issue #5290 — 建单同标题查重对已终态任务放行。

覆盖：
1. 台账 `_OPEN_ISSUE_LEDGER_SQL` 分支：同标题命中 failed/cancelled/completed
   终态（issue.status）不再返回命中单号（调用方新建本轮单据，不 409）；
2. 台账分支叠加驱动任务终态：issue.status 仍 processing，但 latest agent_tasks
   状态为 failed/timeout_failed 时同样放行；
3. 非终态在途（active/processing/awaiting_input/pending_review）仍返回单号（409）；
4. VCS 降级探针 `_find_open_issue_by_title_vcs` 分支使用同一终态判定，三类终态放行；
5. 终态词表单源引自 `src.api.pipeline_constants`。
"""
import os
import sys

import asyncio

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH",
                      os.path.join(os.path.dirname(__file__), "..", "..",
                                   "data", "test_sessions.db"))

from src.domains.runtime import issues_center as ics
from src.api.db_setup import init_database
from src.api.pipeline_constants import (DEDUP_TERMINAL_ISSUE_STATUSES,
                                        DEDUP_TERMINAL_TASK_STATUSES)
from src.kernel.session_manager import db, db_lock

init_database()

OWNER = "org5290"
REPO = "dedup"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"

# internal + 非 grape_ token → _preauth_token 直连（跳过建单凭据解析器）。
USER = {"id": 1, "username": "u5290", "auth_type": "internal", "token": "tok5290"}


def _body(title, description="d"):
    return ics.TaskCreateBody(repo_key=f"{OWNER}/{REPO}", title=title,
                              description=description)


def _patch_create_path(monkeypatch, post):
    """建单主链路打桩（同 test_issue_3349_dedup_offload 手法）。"""
    monkeypatch.setattr(ics, "_attach_list", lambda *a, **k: [])
    monkeypatch.setattr(ics, "ensure_issue_task", lambda *a, **k: 1)
    monkeypatch.setattr(ics, "_create_issue_unified", post)
    monkeypatch.setattr("src.domains.mgmt.public.get_repo_scene", lambda *a, **k: "")
    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.run_pipeline",
                        lambda *a, **k: {"seq": 0})


def _clean_repo():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _seed_issue(num, title, status="active", completed_reason="", vcs_exists=1):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (REPO_KEY, num))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, completed_reason, vcs_exists) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (0, "grape_bot", REPO_KEY, num, title, "d", status, completed_reason, vcs_exists))
        db.commit()


def _seed_task(task_id, num, status, issue_id=None):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, issue_id, "
            "repo_key, status, prompt) VALUES (?,?,?,?,?,?,?)",
            (task_id, "sess5290", 1, issue_id or f"#{num}", REPO_KEY, status, "p"))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _clean_repo()
    yield
    _clean_repo()


class _FakeClient:
    def __init__(self, number):
        self._number = number

    def find_open_issue_by_title(self, title, **kwargs):
        return self._number


def _patch_vcs_client(monkeypatch, number):
    import src.domains.runtime.vcs.api_client as vcs_api
    monkeypatch.setattr(vcs_api, "create_client",
                        lambda repo_key, token: _FakeClient(number))


def test_vocabulary_is_single_source():
    """终态词表来自 pipeline_constants，且覆盖需求指定的三类终态。"""
    assert set(DEDUP_TERMINAL_ISSUE_STATUSES) == {"completed", "cancelled", "failed"}
    assert "timeout_failed" in DEDUP_TERMINAL_TASK_STATUSES
    assert "failed" in DEDUP_TERMINAL_TASK_STATUSES
    # pending_review 属在途，不得进入放行词表
    assert "pending_review" not in DEDUP_TERMINAL_ISSUE_STATUSES
    assert "pending_review" not in DEDUP_TERMINAL_TASK_STATUSES


# ===== 台账 SQL 分支 =====

def test_ledger_failed_issue_released(monkeypatch):
    _seed_issue(30, "回归复跑需求", status="failed")
    monkeypatch.setattr(ics, "_find_open_issue_by_title_vcs",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("台账已可判定，不应降级 VCS")))
    assert ics._find_open_issue_by_title("tok", OWNER, REPO, "回归复跑需求") is None


def test_ledger_cancelled_issue_released(monkeypatch):
    _seed_issue(31, "取消需求", status="cancelled")
    monkeypatch.setattr(ics, "_find_open_issue_by_title_vcs",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("台账已可判定，不应降级 VCS")))
    assert ics._find_open_issue_by_title("tok", OWNER, REPO, "取消需求") is None


def test_ledger_completed_issue_released(monkeypatch):
    _seed_issue(32, "完成需求", status="completed")
    monkeypatch.setattr(ics, "_find_open_issue_by_title_vcs",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("台账已可判定，不应降级 VCS")))
    assert ics._find_open_issue_by_title("tok", OWNER, REPO, "完成需求") is None


def test_ledger_issue_closed_completed_released(monkeypatch):
    _seed_issue(33, "VCS 已关闭需求", status="completed",
                completed_reason="issue_closed")
    monkeypatch.setattr(ics, "_find_open_issue_by_title_vcs",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("台账已可判定，不应降级 VCS")))
    assert ics._find_open_issue_by_title("tok", OWNER, REPO, "VCS 已关闭需求") is None


def test_ledger_failed_driver_task_released(monkeypatch):
    """issue.status 仍 processing，但驱动任务 latest failed → 放行。"""
    _seed_issue(34, "流水线失败需求", status="processing")
    _seed_task("t_5290_failed", 34, "failed")
    monkeypatch.setattr(ics, "_find_open_issue_by_title_vcs",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("台账已可判定，不应降级 VCS")))
    assert ics._find_open_issue_by_title("tok", OWNER, REPO, "流水线失败需求") is None


def test_ledger_timeout_failed_driver_task_released(monkeypatch):
    _seed_issue(35, "流水线超时需求", status="processing")
    _seed_task("t_5290_timeout", 35, "timeout_failed")
    monkeypatch.setattr(ics, "_find_open_issue_by_title_vcs",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("台账已可判定，不应降级 VCS")))
    assert ics._find_open_issue_by_title("tok", OWNER, REPO, "流水线超时需求") is None


def test_ledger_active_issue_kept(monkeypatch):
    _seed_issue(36, "在途需求", status="active")
    monkeypatch.setattr(ics, "_find_open_issue_by_title_vcs",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("台账已可判定，不应降级 VCS")))
    assert ics._find_open_issue_by_title("tok", OWNER, REPO, "在途需求") == 36


def test_ledger_processing_issue_kept(monkeypatch):
    _seed_issue(37, "处理中需求", status="processing")
    monkeypatch.setattr(ics, "_find_open_issue_by_title_vcs",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("台账已可判定，不应降级 VCS")))
    assert ics._find_open_issue_by_title("tok", OWNER, REPO, "处理中需求") == 37


def test_ledger_pending_review_issue_kept(monkeypatch):
    """pending_review 属在途（待审核），必须保留 409。"""
    _seed_issue(38, "待审核需求", status="pending_review")
    monkeypatch.setattr(ics, "_find_open_issue_by_title_vcs",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("台账已可判定，不应降级 VCS")))
    assert ics._find_open_issue_by_title("tok", OWNER, REPO, "待审核需求") == 38


# ===== VCS 降级探针分支 =====

def test_vcs_failed_issue_released(monkeypatch):
    _seed_issue(40, "VCS 失败需求", status="failed")
    _patch_vcs_client(monkeypatch, 40)
    assert ics._find_open_issue_by_title_vcs(
        "tok", OWNER, REPO, "VCS 失败需求") is None


def test_vcs_cancelled_issue_released(monkeypatch):
    _seed_issue(41, "VCS 取消需求", status="cancelled")
    _patch_vcs_client(monkeypatch, 41)
    assert ics._find_open_issue_by_title_vcs(
        "tok", OWNER, REPO, "VCS 取消需求") is None


def test_vcs_completed_issue_released(monkeypatch):
    _seed_issue(42, "VCS 完成需求", status="completed")
    _patch_vcs_client(monkeypatch, 42)
    assert ics._find_open_issue_by_title_vcs(
        "tok", OWNER, REPO, "VCS 完成需求") is None


def test_vcs_failed_driver_task_released(monkeypatch):
    _seed_issue(43, "VCS 流水线失败需求", status="processing")
    _seed_task("t_5290_vcs_failed", 43, "failed")
    _patch_vcs_client(monkeypatch, 43)
    assert ics._find_open_issue_by_title_vcs(
        "tok", OWNER, REPO, "VCS 流水线失败需求") is None


def test_vcs_active_issue_kept(monkeypatch):
    _seed_issue(44, "VCS 在途需求", status="active")
    _patch_vcs_client(monkeypatch, 44)
    assert ics._find_open_issue_by_title_vcs(
        "tok", OWNER, REPO, "VCS 在途需求") == 44


def test_vcs_hit_without_ledger_kept(monkeypatch):
    """无台账行时无法判终态，保守保留命中（不放行）。"""
    _patch_vcs_client(monkeypatch, 45)
    assert ics._find_open_issue_by_title_vcs(
        "tok", OWNER, REPO, "无台账需求") == 45


# ===== 建单响应级（Spec 验收 1/2：issue_number + idempotency_key 回显）=====

def test_create_response_carries_issue_number_and_idempotency_key(monkeypatch):
    """终态放行后新建本轮单据：成功响应携带可判读 issue_number + idempotency_key。"""
    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 501})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", lambda *a, **k: None)

    result = asyncio.run(ics.create_task_via_issue(_body("终态放行新建"), USER))

    assert result["ok"] is True
    assert result["issue_number"] == 501
    assert result["idempotency_key"] == f"{OWNER}/{REPO}/终态放行新建"


def test_create_duplicate_response_carries_issue_number_and_idempotency_key(monkeypatch):
    """在途同名单据仍 409：错误响应同样携带 issue_number + idempotency_key 便于对账。"""
    _patch_create_path(monkeypatch, lambda *a, **k: {"number": 607})
    monkeypatch.setattr(ics, "_find_open_issue_by_title", lambda *a, **k: 88)

    with pytest.raises(HTTPException) as ei:
        asyncio.run(ics.create_task_via_issue(_body("在途重复需求"), USER))

    assert ei.value.status_code == 409
    assert ei.value.detail["issue_number"] == 88
    assert ei.value.detail["idempotency_key"] == f"{OWNER}/{REPO}/在途重复需求"
