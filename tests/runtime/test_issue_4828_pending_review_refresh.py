"""Issue #6361（reland #4828）：pending_review 在位刷新 review_points / review_refs。

覆盖 Issue #6545 验收：
- 在位且库内为空 → 传入新内容可刷新落库（changed=true、详情可回读、status 仍 pending_review）；
- 在位且库内非空、内容不同 → 更新为最新内容；
- 内容完全相同（含都为空）→ changed=false 幂等；
- 首次置位行为不变（省略 references 键仍写空，不从库中保留旧参考）；
- 并发 CAS 未命中 → changed=false。
"""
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

RK = "gitcode:test/i4828"
NUM = 4828


@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import src.api.db_setup as _dbs
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    import src.domains.mgmt.user.db as _mg_db
    _mg_db.init_db()
    _dbs.init_database()
    yield
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        wait_pi_refresh_drain(timeout=35.0)
    except Exception:
        pass
    _conn.close()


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


def _seed(status="pending_review", points="", refs=""):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (RK, NUM))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, review_points, review_refs) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (1, "realuser", RK, NUM, "审核点刷新需求", "desc", status, points, refs))
        db.commit()


def _row():
    with db_lock:
        return db.cursor().execute(
            "SELECT status, review_points, review_refs FROM issue "
            "WHERE repo_key=? AND issue_number=?", (RK, NUM)).fetchone()


def _set(**kwargs):
    return ic._set_issue_pending_review_with_prior(RK, NUM, **kwargs)


def test_no_snapshot_pending_review_refreshes_and_reads_back():
    _seed(status="pending_review")
    prior, status, changed = _set(review_points="新增复审质疑", references="PR#4828")
    assert changed is True
    assert prior == "pending_review" and status == "pending_review"
    assert _row() == ("pending_review", "新增复审质疑", "PR#4828")


def test_changed_content_refreshes_in_place():
    _seed(status="pending_review", points="旧审核点", refs="PR#1")
    changed = _set(review_points="新审核点", references="PR#2")[2]
    assert changed is True
    assert _row() == ("pending_review", "新审核点", "PR#2")


def test_identical_content_is_idempotent():
    _seed(status="pending_review", points="同一审核点", refs="PR#1")
    changed = _set(review_points="同一审核点", references="PR#1")[2]
    assert changed is False
    assert _row() == ("pending_review", "同一审核点", "PR#1")


def test_both_empty_is_idempotent():
    _seed(status="pending_review")
    changed = _set(review_points="", references="")[2]
    assert changed is False


def test_first_placement_semantics_unchanged():
    _seed(status="processing")
    prior, status, changed = _set(review_points="首次审核点", references="PR#4828")
    assert changed is True
    assert prior == "processing" and status == "pending_review"
    assert _row() == ("pending_review", "首次审核点", "PR#4828")


def test_first_placement_omitted_references_writes_empty():
    """首次置位省略 references 键时写空，不保留库中历史 review_refs（#6361 AC5）。"""
    _seed(status="active", points="旧审核点", refs="PR#legacy")
    changed = _set(review_points="新审核点", references="")[2]
    assert changed is True
    assert _row() == ("pending_review", "新审核点", "")


def test_concurrent_miss_keeps_changed_false(monkeypatch):
    _seed(status="pending_review", points="旧审核点", refs="PR#1")
    real_read = ic._read_issue_status
    calls = {"n": 0}

    def _read_then_steal(repo_key, issue_number, c=None):
        value = real_read(repo_key, issue_number, c=c)
        calls["n"] += 1
        if calls["n"] == 1:
            with db_lock:
                c2 = db.cursor()
                c2.execute("UPDATE issue SET status='processing' WHERE repo_key=? AND issue_number=?",
                           (RK, NUM))
                db.commit()
        return value

    monkeypatch.setattr(ic, "_read_issue_status", _read_then_steal)
    changed = _set(review_points="新审核点", references="PR#2")[2]
    assert changed is False
