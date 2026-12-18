"""Issue #6770：worker 会话（tk_）只读 runtime 任务/健康视图。

巡检在 worker 会话下需要任务粒度统计，但 `runtime tasks list` / `machine health
detail` 原被 `user_scope` 闸门拒绝（tk_ → 403）。本用例锁定方案 B 的授权边界：

1. worker 会话读取**自身任务所在 runtime** 的整机任务列表与健康详情 → 200；
2. 任务列表按 runtime 归属放行，同机跨账号任务可见（整机视图，与既有 task_detail
   / task_logs 对 tk_ 的信任口径一致）；
3. worker 会话语义目标指向他机 runtime → 403 `RUNTIME_READ_FORBIDDEN`；
4. 会话尚未被设备认领（runtime_id=0 / 无任务）→ 403 `RUNTIME_READ_UNBOUND`；
5. 无 user_scope 且非 worker 会话（接管 tko_ 语义）→ 403 `CAPABILITY_REQUIRED`。
"""
import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:6770/demo"
_OTHER_REPO = "gitcode:6770/other"
_PREFIX = "b6770-"
_TASK_PREFIX = "t6770-"


def _insert_runtime(name, credential_id=0, host_name=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, "
            "status, host_name) VALUES (?,?,?,1,'online',?)",
            (credential_id, name, name, host_name))
        rid = c.lastrowid
        db.commit()
        return rid


def _insert_task(task_id, runtime_id, user_id, account, repo_key=_REPO,
                 status="completed", result_text="secret-result"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status, "
            "result_text, account, user_id, repo_key, agent_type) "
            "VALUES (?,?,?,?,?,?,?,?,?, 'coding')",
            (task_id, "s-" + task_id, runtime_id, "p", status, result_text,
             account, user_id, repo_key))
        db.commit()


def _worker(user_id, session_key, repo_key=_REPO):
    """Worker session user dict, matching get_current_user_or_api_key's tk_ shape."""
    return {"id": user_id, "username": "", "token": "tk_test",
            "token_type": "session_token", "auth_type": "session_token",
            "session_key": session_key, "repo_key": repo_key, "agent_type": "coding"}


@pytest.fixture(autouse=True)
def _clean():
    def _run():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", (_TASK_PREFIX,))
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (_PREFIX,))
            db.commit()
    _run()
    yield _run()


@pytest.fixture
def make_client():
    from src.api.main import app

    def _make(user):
        app.dependency_overrides[get_current_user_or_api_key] = lambda: user
        return TestClient(app)

    yield _make
    app.dependency_overrides.pop(get_current_user_or_api_key, None)


class TestWorkerSessionOwnRuntime:
    def test_list_tasks_own_runtime_returns_whole_device(self, make_client):
        rid = _insert_runtime(_PREFIX + "mine")
        # 会话自身任务（worker 正在执行）
        _insert_task(_TASK_PREFIX + "self", rid, "0", "", _REPO)
        # 同机跨账号任务：整机视图应可见（runtime 归属锚，非账户锚）
        _insert_task(_TASK_PREFIX + "other-acct", rid, "5005", "someone", _OTHER_REPO)
        client = make_client(_worker("0", _TASK_PREFIX + "self"))
        r = client.get(f"/api/runtime/runtimes/{rid}/tasks")
        assert r.status_code == 200, r.text
        ids = {t["id"] for t in r.json()["tasks"]}
        assert {_TASK_PREFIX + "self", _TASK_PREFIX + "other-acct"} <= ids

    def test_machine_health_own_runtime_ok(self, make_client):
        rid = _insert_runtime(_PREFIX + "health")
        _insert_task(_TASK_PREFIX + "h", rid, "0", "")
        client = make_client(_worker("0", _TASK_PREFIX + "h"))
        r = client.get(f"/api/runtime/admin/machine-health/{rid}")
        assert r.status_code == 200, r.text
        assert r.json().get("runtime_id") == rid


class TestWorkerSessionCrossRuntimeDenied:
    def test_list_tasks_other_runtime_forbidden(self, make_client):
        mine = _insert_runtime(_PREFIX + "mine2")
        other = _insert_runtime(_PREFIX + "other2")
        _insert_task(_TASK_PREFIX + "sess2", mine, "0", "")
        _insert_task(_TASK_PREFIX + "victim", other, "6006", "victim")
        client = make_client(_worker("0", _TASK_PREFIX + "sess2"))
        r = client.get(f"/api/runtime/runtimes/{other}/tasks")
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "RUNTIME_READ_FORBIDDEN"
        assert _TASK_PREFIX + "victim" not in r.text

    def test_machine_health_other_runtime_forbidden(self, make_client):
        mine = _insert_runtime(_PREFIX + "mine3")
        other = _insert_runtime(_PREFIX + "other3")
        _insert_task(_TASK_PREFIX + "sess3", mine, "0", "")
        client = make_client(_worker("0", _TASK_PREFIX + "sess3"))
        r = client.get(f"/api/runtime/admin/machine-health/{other}")
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "RUNTIME_READ_FORBIDDEN"


class TestWorkerSessionUnbound:
    def test_session_task_not_claimed_is_unbound(self, make_client):
        rid = _insert_runtime(_PREFIX + "unclaimed")
        # 会话任务存在但未被设备认领（runtime_id=0）
        _insert_task(_TASK_PREFIX + "unclaimed", 0, "0", "")
        client = make_client(_worker("0", _TASK_PREFIX + "unclaimed"))
        r = client.get(f"/api/runtime/runtimes/{rid}/tasks")
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "RUNTIME_READ_UNBOUND"

    def test_missing_session_task_is_unbound(self, make_client):
        rid = _insert_runtime(_PREFIX + "missing")
        client = make_client(_worker("0", _TASK_PREFIX + "does-not-exist"))
        r = client.get(f"/api/runtime/admin/machine-health/{rid}")
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "RUNTIME_READ_UNBOUND"


class TestTakeoverStillDenied:
    def test_takeover_identity_denied(self, make_client):
        rid = _insert_runtime(_PREFIX + "tk")
        _insert_task(_TASK_PREFIX + "tk", rid, "0", "")
        takeover = {"id": "7007", "username": "", "token": "tko_test",
                    "token_type": "takeover", "auth_type": "takeover",
                    "session_key": "sess", "repo_key": _REPO, "agent_type": "coding"}
        client = make_client(takeover)
        r = client.get(f"/api/runtime/runtimes/{rid}/tasks")
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "CAPABILITY_REQUIRED"