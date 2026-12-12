"""Issue #6573：agent_tasks.event_seq 借号拦截。

同一 seq 只有当新任务与既有任务同仓库/同 Issue/同角色时才允许复用（重派、占位复用）；
跨仓库/跨角色的 seq 属于另一台引擎的独立任务，必须拒绝借号：清空 event_seq、置
event_seq_unmapped、写结构化诊断，任务本身仍可入队执行。
"""
import json

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service


_REPOS = ("gitcode:test6573/a", "gitcode:test6573/b")


@pytest.fixture(autouse=True)
def _clean():
    def _purge():
        with db_lock:
            c = db.cursor()
            for repo in _REPOS:
                c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (repo,))
            db.commit()

    _purge()
    yield
    _purge()


def _enqueue(repo, *, seq=6573, issue_id="#99", agent_type="qa"):
    return service.enqueue_task(
        agent_session_id="sess-6573", runtime_id=1, prompt="p", event_seq=seq,
        issue_id=issue_id, repo_key=repo, agent_type=agent_type,
    )


def test_borrowed_seq_is_cleared_and_marked():
    owner = _enqueue("gitcode:test6573/a")
    assert service.get_task(owner)["event_seq"] == 6573

    intruder = _enqueue("gitcode:test6573/b")
    task = service.get_task(intruder)
    assert task["event_seq"] in (None, 0), "跨仓库借号必须被清空"
    assert int(task["event_seq_unmapped"]) == 1

    diags = json.loads(task["errors"] or "[]")
    assert any(d.get("code") == "EVENT_SEQ_UNMAPPED"
               and d.get("occupied_task_id") == owner for d in diags)


def test_same_identity_retry_keeps_seq():
    _enqueue("gitcode:test6573/a", issue_id="#99", agent_type="qa")
    retry = _enqueue("gitcode:test6573/a", issue_id="#99", agent_type="qa")
    task = service.get_task(retry)
    assert task["event_seq"] == 6573, "同仓库/同 Issue/同角色的重派应保留 seq"
    assert int(task["event_seq_unmapped"]) == 0


def test_different_agent_type_is_not_reused():
    _enqueue("gitcode:test6573/a", agent_type="qa")
    other = _enqueue("gitcode:test6573/a", agent_type="coding")
    task = service.get_task(other)
    assert task["event_seq"] in (None, 0)
    assert int(task["event_seq_unmapped"]) == 1


def _seed_polluter(task_id, repo, *, seq=6573, issue_id="#99", agent_type="qa",
                   created_at="9999-12-31T23:59:59"):
    """直插一条历史借号行（后于 owner 写入，模拟污染），绕过入队守卫。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, event_seq, "
            "issue_id, repo_key, agent_type, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (task_id, "sess-6573-polluter", 1, "p", seq, issue_id, repo, agent_type,
             "queued", created_at))
        db.commit()


def test_owner_recognized_amid_borrower_row():
    owner = _enqueue("gitcode:test6573/a")
    _seed_polluter("task-6573-b", "gitcode:test6573/b")

    with db_lock:
        occ_owner = service.event_seq_owned_by_other_task(
            db.cursor(), 6573, repo_key="gitcode:test6573/a",
            issue_id="#99", agent_type="qa", exclude_task_id=owner)
    assert occ_owner is None, "owner 与污染行共存时仍应识别为合法归属"

    with db_lock:
        occ_intruder = service.event_seq_owned_by_other_task(
            db.cursor(), 6573, repo_key="gitcode:test6573/b",
            issue_id="#99", agent_type="qa", exclude_task_id="task-6573-b")
    assert occ_intruder is not None and occ_intruder["task_id"] == owner, \
        "借号方应被判占用，且占用方为 owner"


def test_same_identity_retry_keeps_seq_amid_borrower_row():
    _enqueue("gitcode:test6573/a", issue_id="#99", agent_type="qa")
    _seed_polluter("task-6573-b", "gitcode:test6573/b")

    retry = _enqueue("gitcode:test6573/a", issue_id="#99", agent_type="qa")
    task = service.get_task(retry)
    assert task["event_seq"] == 6573, "污染行共存时同身份重派仍应保留 seq"
    assert int(task["event_seq_unmapped"]) == 0
