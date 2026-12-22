"""Issue #5246：PR 订阅伪 id（#pr_<pr_num>_<scene_id>）支持 pending-review 置位与读回。

覆盖验收：
- AC1 PR 伪 id 调用 pending-review → 2xx、changed=true、status/review_status=pending_review；
- AC2 置位后 status get / detail.review_point / pipeline.review_status 均读回 pending_review；
- AC3 重复置位幂等（changed=false）、内容变更 changed=true；
- AC4 数字 issue_id 既有链路不回归；
- AC5 非法伪 id 在入口 4xx（见 tests/test_issue_2695_pending_review_invalid_id.py 追加用例）。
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

RK = "gitcode:test/i5246"
SCENE = "scene-5246"
REF = f"#pr_777_{SCENE}"
KEY = f"pr_777_{SCENE}"
NUM = 5246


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
    # Issue #5413：detail 前置校验要求仓库已托管，测试种子最小 managed_repos 行。
    with _lock:
        _c = _conn.cursor()
        for _rk in ("gitcode:test/i5246", "test/i5246"):
            _c.execute(
                "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
                "VALUES (?,?,?,?)", (_rk, "test", "i5246", "test/i5246"))
        _conn.commit()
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


def _user():
    return {"auth_type": "session_token", "agent_type": "qa", "repo_key": RK, "id": 1}


def _seed_pr_event(pr_num=777, scene=SCENE, title="PR 订阅审查任务"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=? AND issue_id LIKE '#pr_%'", (RK,))
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, status) "
            "VALUES (?,?,?,?,?,?)",
            (RK, f"#pr_{pr_num}_{scene}", "a2a_event", "qa", title, "completed"))
        db.commit()


def _seed_numeric_issue(status="processing", num=NUM):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (RK, num))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage) VALUES (?,?,?,?,?,?,?,?)",
            (1, "realuser", RK, num, "数字链路回归", "desc", status, "qa"))
        db.commit()


def _carrier_row():
    with db_lock:
        return db.cursor().execute(
            "SELECT id, status, stage, review_points, review_refs FROM issue "
            "WHERE repo_key=? AND issue_number=?", (RK, KEY)).fetchone()


def _pending_review(body_points="审核点A", refs="PR#777"):
    body = ic.TaskPendingReviewBody(review_points=body_points, references=refs)
    return asyncio.run(issues_mod.issue_pending_review(REF, body, None, _user()))


# ---------- AC1：占用/置位成功 ----------

def test_parse_pr_pseudo_issue_id_valid_forms():
    assert issues_mod._parse_pr_pseudo_issue_id("#pr_12_scene-a") == {
        "pr_number": 12, "scene_id": "scene-a",
        "issue_number": "pr_12_scene-a", "ref": "#pr_12_scene-a"}
    assert issues_mod._parse_pr_pseudo_issue_id("#pr_12")["issue_number"] == "pr_12"


def test_parse_pr_pseudo_issue_id_rejects_malformed():
    for bad in ("", "abc", "#pr_", "#pr_abc_x", "#pr_0_scene", "#pr_12_", "#pr_12_a/b"):
        assert issues_mod._parse_pr_pseudo_issue_id(bad) is None, bad


def test_pending_review_pr_pseudo_sets_carrier():
    _seed_pr_event()
    out = _pending_review()
    assert out["ok"] is True
    assert out["changed"] is True
    assert out["status"] == "pending_review"
    assert out["review_status"] == "pending_review"
    row = _carrier_row()
    assert row is not None
    assert row[1] == "pending_review"
    assert row[3] == "审核点A" and row[4] == "PR#777"


# ---------- AC2：三类读回同源 ----------

def test_status_get_reads_pr_pseudo_pending_review():
    _seed_pr_event()
    _pending_review()
    st = issues_mod.get_issue_status(REF, _user())
    assert st["status"] == "pending_review"
    assert st["review_status"] == "pending_review"
    assert st["review_point"] == {"status": "pending_review", "references": "PR#777"}


def test_detail_reads_pr_pseudo_pending_review():
    _seed_pr_event()
    _pending_review()
    out = issues_mod.get_issue_detail("test", "i5246", REF, user=_user())
    assert out["task_status"] == "pending_review"
    assert out["review_point"] == {"status": "pending_review", "references": "PR#777"}
    assert out["pipeline"]["review_status"] == "pending_review"
    assert out.get("is_pr_event") is True


def test_list_pr_card_surfaces_review_status():
    _seed_pr_event()
    _pending_review()
    items = issues_mod._query_pr_subscription_events([RK])
    assert len(items) == 1
    card = items[0]
    assert card["is_pr_event"] is True
    assert card["review_point"]["status"] == "pending_review"
    assert card["review_point"]["references"] == "PR#777"
    assert card["review_status"] == "pending_review"


# ---------- AC3：幂等 / 内容变更 ----------

def test_repeat_is_idempotent_and_content_change_reapplies():
    _seed_pr_event()
    assert _pending_review()["changed"] is True
    assert _pending_review()["changed"] is False
    assert _pending_review("审核点B", "PR#777b")["changed"] is True
    row = _carrier_row()
    assert row[3] == "审核点B" and row[4] == "PR#777b"


# ---------- AC4：数字链路不回归 ----------

def test_numeric_pending_review_unchanged():
    _seed_numeric_issue()
    prior, status, changed = ic._set_issue_pending_review_with_prior(
        RK, NUM, "数字审核点", "PR#5246")
    assert (prior, status, changed) == ("processing", "pending_review", True)
    out = issues_mod.get_issue_detail("test", "i5246", str(NUM), user=_user())
    assert out["review_point"]["status"] == "pending_review"
    st = issues_mod.get_issue_status(str(_carrier_row_id_num()), _user())
    assert st["status"] == "pending_review"


def _carrier_row_id_num():
    with db_lock:
        return db.cursor().execute(
            "SELECT id FROM issue WHERE repo_key=? AND issue_number=?", (RK, NUM)).fetchone()[0]


# ---------- 边界：仓库作用域内的未知 PR 视为不存在 ----------

def test_pending_review_rejects_unknown_pr_subscription():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=? AND issue_id LIKE '#pr_%'", (RK,))
        db.commit()
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        _pending_review()
    assert ei.value.status_code == 404