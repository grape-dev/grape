"""Issue #6570: GitCode Note Hook 评论恢复断链（编号解析漏读 issue.iid + 阶段未回落 owner）。

真实 GitCode Note Hook 载荷里 issue 号只在 ``issue.iid``：
``object_attributes.iid/number/noteable_iid`` 与 ``issue.number`` 全为空。
旧实现手写字段链只回落到 ``payload["issue"]["number"]`` → 读成空串 →
/ done /cancel /resume 与「澄清回复自动恢复」整段静默跳过 → 按 stage 路由 no route 跳过。
即使读对编号，恢复只翻 status 而阶段仍停在 ``awaiting_input``，
``_STAGE_EVENT_AGENT_MAP`` 没有该列 → 评论仍然唤不醒等待态单子。

覆盖：
- ``_comment_issue_ident`` 单一口径（GitCode issue.iid / GitHub issue.number / PR 讨论不误判）；
- ``_resume_issue_waiting`` 从 ``stage=awaiting_input`` 恢复后阶段回落到 owner；
- pending_review 审核点回落行为不变（回归）；
- run_pipeline 端到端：真实 GitCode Note Hook 载荷能把等待态单子恢复成 processing 且阶段回到 vod。
"""
import json
import sqlite3
import sys
import threading
from unittest.mock import patch

import pytest


class _DbProxy:
    def __getattr__(self, attr):
        import src.kernel.session_manager as _sm
        return getattr(_sm.db, attr)


class _DbLockProxy:
    def __enter__(self):
        import src.kernel.session_manager as _sm
        self._real = _sm.db_lock
        return self._real.__enter__()

    def __exit__(self, *args):
        return self._real.__exit__(*args)


db = _DbProxy()
db_lock = _DbLockProxy()

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
)


@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import src.api.db_setup as _dbs
    import src.kernel.session_manager as _sm
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    _dbs.init_database()
    yield
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    _conn.close()


from src.domains.runtime.pipeline import event_pipeline as ep
from src.domains.runtime import issues_center as ic
from src.api.session_store import set_issue_stage

RK = "gitcode:test/i6570"
NUM = 6570


def _seed(status="awaiting_input", stage="awaiting_input", owner_agent="vod", num=NUM):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (RK, num))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, task_description, status) "
            "VALUES (?,?,?,?,?,?,?)",
            (1, "realuser", RK, num, "需求标题", "desc", status))
        db.commit()
    set_issue_stage(RK, f"#{num}", stage, owner_agent)


def _status(num=NUM):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, stage FROM issue WHERE repo_key=? AND issue_number=?",
            (RK, num)).fetchone()


# ---------- 编号解析：单一口径 ----------

def _gitcode_note_payload(num=NUM, note="重新派发"):
    """真实 GitCode Note Hook 形态：编号只在 issue.iid。"""
    return {
        "object_kind": "note",
        "event_type": "note",
        "project": {"path_with_namespace": "test/i6570", "name": "i6570"},
        "user": {"id": 11847533, "name": "realuser", "username": "realuser"},
        "object_attributes": {
            "id": 210264374,
            "note": note,
            "noteable_type": "Issue",
            "iid": None,
            "number": None,
            "noteable_iid": None,
        },
        "issue": {"id": 99001, "iid": num, "number": None, "title": "需求标题"},
    }


def _github_note_payload(num=NUM):
    return {
        "action": "created",
        "issue": {"number": num, "title": "需求标题"},
        "comment": {"body": "重新派发", "id": 555},
        "sender": {"login": "realuser"},
    }


def _pr_note_payload():
    return {
        "object_kind": "note",
        "object_attributes": {
            "note": "LGTM",
            "noteable_type": "PullRequest",
            "noteable_iid": 42,
        },
        "merge_request": {"iid": 42, "target_branch": "dev"},
    }


def test_comment_issue_ident_reads_gitcode_issue_iid():
    assert ep._comment_issue_ident(_gitcode_note_payload()) == str(NUM)


def test_comment_issue_ident_reads_github_issue_number():
    assert ep._comment_issue_ident(_github_note_payload()) == str(NUM)


def test_comment_issue_ident_does_not_treat_pr_note_as_issue():
    assert ep._comment_issue_ident(_pr_note_payload()) == ""


def test_old_handrolled_chain_would_have_missed_gitcode_payload():
    """守护点：旧手写链对该载荷读空（证明新用例确实覆盖真实形态而不是自造字段）。"""
    p = _gitcode_note_payload()
    _oa = p["object_attributes"]
    legacy = str(_oa.get("iid") or _oa.get("number") or _oa.get("noteable_iid")
                 or (p.get("issue", {}) or {}).get("number") or "").lstrip("#")
    assert legacy == ""


# ---------- 恢复：阶段必须回落 owner ----------

def test_resume_from_awaiting_input_stage_returns_to_owner():
    _seed(status="awaiting_input", stage="awaiting_input", owner_agent="vod")
    assert ic._resume_issue_waiting(RK, NUM, preserve_review=True) is True
    st = _status()
    assert st[0] == "processing", st
    assert st[1] == "vod", st


def test_resume_keeps_owner_sentinel_mapping():
    _seed(status="awaiting_input", stage="awaiting_input", owner_agent="issue_closed")
    assert ic._resume_issue_waiting(RK, NUM, preserve_review=True) is True
    st = _status()
    assert st[0] == "processing", st
    assert st[1] == "issue", st


def test_resume_pending_review_stage_falls_back_to_owner_unchanged():
    _seed(status="pending_review", stage="pending_review", owner_agent="qa")
    assert ic._resume_issue_waiting(RK, NUM) is True
    st = _status()
    assert st[0] == "processing", st
    assert st[1] == "qa", st


def test_resume_preserve_review_ignores_pending_review():
    _seed(status="pending_review", stage="pending_review", owner_agent="qa")
    assert ic._resume_issue_waiting(RK, NUM, preserve_review=True) is False
    st = _status()
    assert st[0] == "pending_review", st
    assert st[1] == "pending_review", st


# ---------- 端到端：真实 GitCode 评论恢复等待态 ----------

def _run_pipeline(payload, replay=False):
    return ep.run_pipeline(
        json.dumps(payload).encode(),
        {"X-GitCode-Event": "Note Hook"},
        account="test/i6570", repo_key_override="test/i6570", replay=replay)


def test_pipeline_gitcode_comment_resumes_awaiting_input_issue():
    _seed(status="awaiting_input", stage="awaiting_input", owner_agent="vod")
    _run_pipeline(_gitcode_note_payload())
    st = _status()
    assert st[0] == "processing", st
    assert st[1] == "vod", st