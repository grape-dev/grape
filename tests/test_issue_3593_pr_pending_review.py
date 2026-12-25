"""Issue #3593：PR 订阅场景（PR 无关联 Issue，伪票据 pr_N_*）pending-review 审核点载体。

本单是 #3593 相对 #5246 的 reland，只补 delta：
- PR 号纯数字路径（`resolved_as=pr_number`，CLI 用 `$PR_NUMBER`）；
- body 显式 `pr_number`（API-only，与路径数字不一致 → 400）；
- 同 PR 订阅任务归属鉴权（跨 PR / 真实 Issue 任务使用 PR 维度 → 403）；
- 无法承载 → 404 降级体（`reason` / `pr_ticket_ids` / `fallback`）+ 官方降级指引；
- 派发侧注入 `GRAPE_PR_TICKET_ID` 并进 hermes ACP env 白名单。

存储口径沿用 #5246：审核点落在 issue 表最小载体卡片行（`pr_<PR号>_<场景id>`），
detail/status/pipeline 同源读回 `pending_review`。既有 #5246 用例见
tests/runtime/test_issue_5246_pr_pseudo_pending_review.py（本文件不重复）。
"""
import asyncio
import sqlite3
import sys
import threading

import pytest

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
    "src.domains.runtime.routes.issues",
)

RK = "gitcode:test/i3593"
SCENE = "scene-3593a"
PR = 1874
REF = f"#pr_{PR}_{SCENE}"
KEY = f"pr_{PR}_{SCENE}"


@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import src.kernel.session_manager as _sm
    import src.api.db_setup as _dbs
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    import contextlib
    import src.domains.mgmt.user.db as _mg_db
    import src.kernel.bulk_read as _bulk
    _mg_db.init_db()
    _dbs.init_database()

    # 请求路径只读走 bulk_read.reader（短连接）；生产短连接直连库文件，
    # 本用例把 db 换成内存连接，故让 reader 复用同一内存连接，读到的才是种子数据。
    @contextlib.contextmanager
    def _fake_reader(domain=""):
        _c = _conn.cursor()
        try:
            yield _c
        finally:
            _c.close()

    monkeypatch.setattr(_bulk, "reader", _fake_reader)
    yield
    _conn.close()


from src.domains.runtime.routes import issues as issues_mod  # noqa: E402
from src.domains.runtime import issues_center as ic  # noqa: E402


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


def _user(session_key="", agent_type="qa", repo_key=RK):
    return {"auth_type": "session_token", "agent_type": agent_type,
            "repo_key": repo_key, "id": 1, "session_key": session_key}


def _seed_task(session_key, ticket=None, issue_id=None, agent_type="qa", repo_key=RK):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, agent_session_id, runtime_id, issue_id, repo_key, agent_type, prompt) "
            "VALUES (?,?,?,?,?,?,?)",
            (session_key, "sess-3593", 1, ticket if ticket is not None else issue_id,
             repo_key, agent_type, "pr3593"))
        db.commit()


def _seed_pr_event(ticket=None, pr_num=PR, scene=SCENE, title="PR 订阅审查任务"):
    _ticket = ticket or (f"#pr_{pr_num}_{scene}" if scene else f"#pr_{pr_num}")
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, status, scene_id) "
            "VALUES (?,?,?,?,?,?,?)",
            (RK, _ticket, "a2a_event", "qa", title, "completed", scene))
        db.commit()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (RK,))
        db.commit()


def _carrier(key=KEY):
    with db_lock:
        return db.cursor().execute(
            "SELECT id, status, review_points, review_refs FROM issue "
            "WHERE repo_key=? AND issue_number=?", (RK, key)).fetchone()


def _call(issue_id, body, user):
    return asyncio.run(issues_mod.issue_pending_review(issue_id, body, None, user))


def _pr_task_user(ticket=REF, key="task-1874"):
    _seed_task(key, ticket=ticket)
    return _user(session_key=key)


def _expect(status_code, fn):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        fn()
    assert ei.value.status_code == status_code, ei.value.detail
    return ei.value.detail


# ===== 切片 1：PR 票据 id 受理（#5246 载体上补回执字段）=====

def test_pr_ticket_id_accepted_with_ticket_fields():
    _clean()
    _seed_pr_event()
    out = _call(REF, ic.TaskPendingReviewBody(review_points="Medium", references="PR#1874"),
                _pr_task_user())
    assert out["ok"] is True and out["changed"] is True
    assert out["ticket_id"] == REF and out["pr_number"] == PR and out["scene_id"] == SCENE
    assert out["resolved_as"] == "pr_ticket" and out["carrier"] == "issue_card"
    assert out["status"] == "pending_review" and out["review_status"] == "pending_review"
    row = _carrier()
    assert row and row[1] == "pending_review" and row[2] == "Medium" and row[3] == "PR#1874"


def test_scene_omitted_resolves_latest_ticket():
    _clean()
    _seed_pr_event()
    out = _call(f"pr_{PR}", ic.TaskPendingReviewBody(review_points="省略场景"),
                _pr_task_user())
    assert out["ticket_id"] == REF and out["scene_id"] == SCENE


# ===== 切片 2：纯数字 PR 号 / 显式 pr_number（CLI 纯数字形态）=====

def test_numeric_pr_number_resolves_as_pr_number():
    _clean()
    _seed_pr_event()
    out = _call(str(PR), ic.TaskPendingReviewBody(review_points="纯数字 PR 号"),
                _pr_task_user())
    assert out["resolved_as"] == "pr_number"
    assert out["ticket_id"] == REF and out["changed"] is True
    assert _carrier() and _carrier()[1] == "pending_review"


def test_body_pr_number_matches_path():
    _clean()
    _seed_pr_event()
    out = _call(str(PR), ic.TaskPendingReviewBody(review_points="显式 pr_number", pr_number=PR),
                _pr_task_user())
    assert out["resolved_as"] == "pr_number" and out["ticket_id"] == REF


def test_body_pr_number_mismatch_returns_400():
    _clean()
    _seed_pr_event()
    d = _expect(400, lambda: _call(
        str(PR), ic.TaskPendingReviewBody(review_points="x", pr_number=1900),
        _pr_task_user()))
    assert "pr_number" in d["message"]


def test_scene_id_disambiguates_and_missing_scene_404():
    _clean()
    _seed_pr_event()
    _seed_pr_event(ticket=f"#pr_{PR}_scene-3593b", scene="scene-3593b")
    ok = _call(str(PR), ic.TaskPendingReviewBody(review_points="指定场景", scene_id=SCENE),
               _pr_task_user())
    assert ok["ticket_id"] == REF
    bad = _expect(404, lambda: _call(
        str(PR), ic.TaskPendingReviewBody(review_points="场景不存在", scene_id="scene-missing"),
        _pr_task_user()))
    assert bad["reason"] == "pr_subscription_not_found"
    assert f"pr_{PR}_scene-3593b" in bad["pr_ticket_ids"]


# ===== 切片 3：归属鉴权（跨 PR / 真实 Issue 任务 → 403）=====

def test_cross_pr_ticket_rejected():
    _clean()
    _seed_pr_event()
    _seed_pr_event(ticket=f"#pr_1900_{SCENE}", pr_num=1900)
    d = _expect(403, lambda: _call(
        f"#pr_1900_{SCENE}", ic.TaskPendingReviewBody(review_points="跨 PR"),
        _pr_task_user()))
    assert d["reason"] == "pr_ticket_scope_mismatch"
    assert _carrier(f"pr_1900_{SCENE}") is None


def test_real_issue_task_cannot_use_pr_ticket_path():
    _clean()
    _seed_pr_event()
    _seed_task("task-real", issue_id="6339")
    d = _expect(403, lambda: _call(
        REF, ic.TaskPendingReviewBody(review_points="越权 PR 维度"),
        _user(session_key="task-real")))
    assert d["reason"] == "pr_review_requires_pr_subscription"


def test_numeric_pr_number_equal_real_card_id_stays_pr_for_pr_task():
    _clean()
    _seed_pr_event()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (id, user_id, assignee, repo_key, issue_number, title, status, stage) "
            "VALUES (?,?,?,?,?,?,?,?)", (PR, 1, "realuser", RK, 9001, "真实需求", "processing", "qa"))
        db.commit()
    out = _call(str(PR), ic.TaskPendingReviewBody(review_points="同号冲突"), _pr_task_user())
    assert out["resolved_as"] == "pr_number"
    with db_lock:
        row = db.cursor().execute("SELECT status FROM issue WHERE id=?", (PR,)).fetchone()
    assert row and row[0] == "processing", "真实 Issue 不应被 PR 维度写入改动"


# ===== 切片 4：404 降级体（无法承载）=====

def test_unknown_pr_ticket_404_carries_degrade_body():
    _clean()
    _seed_task("task-5000", ticket="#pr_5000_scene-none")
    d = _expect(404, lambda: _call(
        "#pr_5000_scene-none", ic.TaskPendingReviewBody(review_points="无处可置"),
        _user(session_key="task-5000")))
    assert d["reason"] == "pr_subscription_not_found"
    assert d["pr_ticket_ids"] == []
    assert d["fallback"]["channel"] == "pr_comment"
    assert "降级路径" in d["message"] and "PR 评论" in d["message"] and "references" in d["message"]


def test_numeric_pr_number_without_ticket_404_points_to_degrade():
    _clean()
    _seed_task("task-4242", ticket="#pr_4242_scene-4242")
    d = _expect(404, lambda: _call(
        "4242", ic.TaskPendingReviewBody(review_points="无票据"),
        _user(session_key="task-4242")))
    assert d["reason"] == "pr_subscription_not_found" and d["pr_ticket_ids"] == []
    assert "references" in d["message"]


# ===== 切片 5：派发注入 GRAPE_PR_TICKET_ID + 文档口径 =====

def test_pr_subscription_dispatch_injects_pr_ticket_id():
    from src.domains.runtime.pipeline import event_pipeline as ep_mod
    env = {}
    ep_mod._inject_issue_pr_env(
        env, {"issue_id": REF, "event_type": "a2a_event", "payload": {}}, RK)
    assert env.get("GRAPE_PR_TICKET_ID") == f"pr_{PR}_{SCENE}"
    # Issue #6944：票据载体与无关联置空语义并行保留
    assert env.get("ISSUE_NUMBER") == ""
    assert env.get("ISSUE_NUMBER_MISSING") == "1"
    assert env.get("ISSUE_LINKED") == "0"
    assert "GRAPE_ISSUE_ID" not in env


def test_pr_ticket_id_in_acp_env_whitelist():
    from src.domains.runtime.agents import executor as executor_mod
    assert executor_mod.is_acp_context_env("GRAPE_PR_TICKET_ID") is True


def _doc_block(rel_path: str) -> str:
    import pathlib
    doc = pathlib.Path(__file__).parent.parent.joinpath(rel_path).read_text(encoding="utf-8")
    block = doc[doc.index("POST /api/issues/{issue_id}/pending-review"):]
    return block[:block.index("\n### ")] if "\n### " in block else block


def test_api_doc_documents_pr_ticket_scope():
    block = _doc_block("help/api/11-issues.md")
    for token in ("pr_<PR号>", "GRAPE_PR_TICKET_ID", "降级", "PR 评论", "references",
                  "pending_review", "review_status", "$PR_NUMBER", "pr_number"):
        assert token in block, f"help/api 端点块缺 {token}"


def test_agent_env_doc_lists_pr_ticket_id():
    import pathlib
    doc = pathlib.Path(__file__).parent.parent.joinpath(
        "help/usage/agent-environment-variables.md").read_text(encoding="utf-8")
    assert "GRAPE_PR_TICKET_ID" in doc and "PR 订阅" in doc