"""Issue #7130：autopilot 用户配置面双通道鉴权 + IDOR 归属校验 + 写面审计。

主测模块为 src/domains/mgmt/routes/autopilot.py，按 tests/README.md 放在 tests/mgmt/；
契约来源：tests/api/test_openapi.py（token_scope）、src/api/deps.py（require_no_session_token）。

契约（Spec v1）：
1. 12 个用户配置端点换成 `require_no_session_token`：tk_/tko_ → 403
   `CAPABILITY_REQUIRED`，grape_ API Key 与 Web JWT 放行；
   dispatch / polish 保持既有 dual 通道，留在对外契约。
2. grape_（auth_type=api_key）通道复用全局 `check_repo_access` /
   `check_repo_write_access` 的归属与能力校验；enforce 模式下集合读与
   repo-less 写同样要求已绑定对应能力。
3. 6 个写端点各落一行 audit_logs（who/what/when），token 明文不落盘。
"""
import asyncio
import json
import sqlite3
import threading

import pytest
from fastapi import HTTPException

import src.domains.mgmt.auth.audit as audit
import src.domains.mgmt.routes.autopilot as ap
from src.api.auth_caps import SESSION_TOKEN, USER_SCOPE
from src.api.deps import require_no_session_token
from src.api.openapi import token_scope

# Spec §1 换锁面：12 个用户配置端点（method, path）
SWAPPED_ENDPOINTS = [
    ("GET", "/api/autopilot/tasks"),
    ("GET", "/api/autopilot/skill-candidates"),
    ("GET", "/api/autopilot/tasks/{task_id}"),
    ("POST", "/api/autopilot/tasks"),
    ("PUT", "/api/autopilot/tasks/{task_id}"),
    ("DELETE", "/api/autopilot/tasks/{task_id}"),
    ("POST", "/api/autopilot/tasks/{task_id}/trigger"),
    ("GET", "/api/autopilot/executions"),
    ("GET", "/api/autopilot/executions/{exec_id}/findings"),
    ("POST", "/api/autopilot/tasks/{task_id}/subscribe"),
    ("DELETE", "/api/autopilot/tasks/{task_id}/subscribe"),
    ("GET", "/api/autopilot/tasks/{task_id}/subscription"),
]

# Spec §4 保守面：维持 JWT，不放开 grape_
JWT_ONLY_ENDPOINTS = [
    ("POST", "/api/autopilot/executions/{exec_id}/dispatch"),
    ("POST", "/api/autopilot/polish"),
]


def _route(method: str, path: str):
    for r in ap.router.routes:
        if getattr(r, "path", "") == path and method in (getattr(r, "methods", set()) or set()):
            return r
    raise AssertionError(f"route not found: {method} {path}")


@pytest.mark.parametrize("method,path", SWAPPED_ENDPOINTS)
def test_swapped_endpoint_is_user_scope_only(method, path):
    """依赖链必须命中 require_no_session_token：否则 tk_ 会被放行、契约不进对外。"""
    assert token_scope(_route(method, path)) == "user_only"


@pytest.mark.parametrize("method,path", JWT_ONLY_ENDPOINTS)
def test_dual_endpoint_keeps_existing_channel(method, path):
    assert token_scope(_route(method, path)) == "dual"


def test_session_token_denied_api_key_and_jwt_allowed():
    with pytest.raises(HTTPException) as ei:
        require_no_session_token({"id": "u1", "auth_type": SESSION_TOKEN})
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "CAPABILITY_REQUIRED"
    assert ei.value.detail["capability"] == USER_SCOPE
    for auth_type in ("api_key", "jwt"):
        assert require_no_session_token({"id": "u1", "auth_type": auth_type})["id"] == "u1"


@pytest.fixture()
def repos(monkeypatch):
    """按用户返回托管仓库（get_managed_repos 的唯一事实源）。"""
    table = {
        "u-alice": [{"repo_key": "gitcode:alice/repo"}],
        "u-bob": [{"repo_key": "gitcode:bob/private"}],
    }
    monkeypatch.setattr(
        "src.domains.mgmt.user.db.get_managed_repos",
        lambda user_id, *a, **kw: table.get(str(user_id), []),
    )
    return table


def _api_key_user(uid="u-alice"):
    return {"id": uid, "username": uid, "auth_type": "api_key",
            "api_token_id": "tok-id-1", "token": "grape_SECRET_VALUE_SHOULD_NOT_LEAK"}


class TestRepoOwnership:
    def test_own_repo_allowed_case_insensitive(self, repos):
        ap._check_repo_access(_api_key_user(), "gitcode:Alice/Repo")

    def test_other_users_repo_forbidden(self, repos):
        with pytest.raises(HTTPException) as ei:
            ap._check_repo_access(_api_key_user(), "gitcode:bob/private")
        assert ei.value.status_code == 403
        assert ei.value.detail.get("code") == 403

    def test_other_users_repo_forbidden_with_platform_prefix_variant(self, repos):
        for variant in ("github:bob/private", "bob/private", "BOB/Private"):
            with pytest.raises(HTTPException):
                ap._check_repo_access(_api_key_user(), variant)

    def test_api_key_without_user_or_repo_forbidden(self, repos):
        with pytest.raises(HTTPException):
            ap._check_repo_access({"id": "", "auth_type": "api_key"}, "gitcode:alice/repo")
        with pytest.raises(HTTPException):
            ap._check_repo_access(_api_key_user(), "")

    def test_jwt_channel_keeps_global_semantics(self, monkeypatch):
        calls = []
        monkeypatch.setattr(ap, "check_repo_access", lambda user, key: calls.append((user, key)))
        user = {"id": "u-alice", "auth_type": "jwt"}
        ap._check_repo_access(user, "gitcode:alice/repo")
        assert calls == [(user, "gitcode:alice/repo")]

    def test_api_key_enforce_mode_requires_bound_capability(self, repos, monkeypatch):
        from src.api import authz_pep
        from src.api import authz_pep_guard

        monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
        monkeypatch.setattr(authz_pep, "authorize",
                            lambda **kw: (False, {"reason": "NO_BINDING"}))
        with pytest.raises(HTTPException) as ei:
            ap._check_repo_access(_api_key_user(), "gitcode:alice/repo")
        assert ei.value.status_code == 403

        seen = []
        monkeypatch.setattr(authz_pep, "authorize",
                            lambda **kw: (seen.append(kw), (True, {"reason": "ALLOW"}))[1])
        monkeypatch.setattr(authz_pep_guard, "guard_repo",
                            lambda user, capability, owner, repo:
                            seen.append({"capability": capability, "owner": owner, "repo": repo}))
        ap._check_repo_access(_api_key_user(), "gitcode:alice/repo", "repo.issue.create")
        assert any(x.get("capability") == "repo.issue.create" for x in seen)

    def test_dispatch_route_derives_known_issue_create_capability(self, repos, monkeypatch):
        from src.api import authz_pep_guard
        from src.api.authz_global import derive

        capability, scope = derive(
            "/api/autopilot/executions/{exec_id}/dispatch", "POST")
        assert (capability, scope) == ("repo.issue.create", "repo")
        seen = []
        monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
        monkeypatch.setattr(
            authz_pep_guard, "guard_repo",
            lambda user, cap, owner, repo: seen.append((cap, owner, repo)))
        ap._check_repo_access(
            _api_key_user(), "gitcode:alice/repo", capability)
        assert seen == [("repo.issue.create", "alice", "repo")]


_TASKS_DDL = """
CREATE TABLE autopilot_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    repo_key TEXT DEFAULT '',
    agent_type TEXT DEFAULT 'issue',
    instruction TEXT DEFAULT '',
    skill_name TEXT DEFAULT '',
    cron TEXT DEFAULT '0 9 * * *',
    max_retry INTEGER DEFAULT 3,
    enabled INTEGER DEFAULT 1,
    last_run_at TEXT DEFAULT '',
    next_run_at TEXT DEFAULT '',
    created_at TEXT DEFAULT '',
    updated_at TEXT DEFAULT '',
    created_by INTEGER DEFAULT 0,
    engine_runtime_ids TEXT DEFAULT '',
    custom_fields TEXT DEFAULT '',
    work_branch TEXT DEFAULT '',
    engine_runtime_uids TEXT DEFAULT '',
    dispatch_state TEXT NOT NULL DEFAULT '',
    dispatch_state_reason TEXT NOT NULL DEFAULT '',
    dispatch_state_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE autopilot_subscriptions (
    task_id INTEGER NOT NULL,
    user_id TEXT NOT NULL,
    UNIQUE (task_id, user_id)
);
CREATE TABLE autopilot_executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    status TEXT DEFAULT '',
    retry_count INTEGER DEFAULT 0,
    result TEXT DEFAULT '',
    error TEXT DEFAULT '',
    started_at TEXT DEFAULT '',
    completed_at TEXT DEFAULT '',
    created_at TEXT DEFAULT '',
    agent_type TEXT DEFAULT '',
    findings_json TEXT DEFAULT '',
    issue_number TEXT DEFAULT '',
    agent_task_id TEXT DEFAULT ''
);
CREATE TABLE audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seq INTEGER NOT NULL UNIQUE,
    event_type VARCHAR(64) NOT NULL,
    user_id TEXT DEFAULT 0,
    operator_id TEXT DEFAULT '0',
    ip VARCHAR(64) DEFAULT '',
    detail TEXT DEFAULT '{}',
    prev_hash VARCHAR(64) DEFAULT '',
    curr_hash VARCHAR(64) DEFAULT '',
    created_at TEXT DEFAULT ''
);
"""


_MANAGED_REPOS = {
    "u-alice": [{"repo_key": "gitcode:alice/repo"}],
    "u-bob": [{"repo_key": "gitcode:bob/private"}],
}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    conn = sqlite3.connect(str(tmp_path / "ap7130.db"), check_same_thread=False)
    conn.executescript(_TASKS_DDL)
    conn.commit()
    lock = threading.RLock()
    monkeypatch.setattr(ap, "db", conn, raising=True)
    monkeypatch.setattr(ap, "db_lock", lock, raising=True)
    monkeypatch.setattr(audit, "db", conn, raising=True)
    monkeypatch.setattr(audit, "db_lock", lock, raising=True)
    monkeypatch.setattr(
        "src.domains.mgmt.user.db.get_managed_repos",
        lambda user_id, *a, **kw: _MANAGED_REPOS.get(str(user_id), []),
    )
    # dev→dev-zrr 合流（2026-12-24）：create/update 侧并入 dev #6981 写闸门
    # （check_repo_write_access 依赖真实托管层，测试环境无托管行）——本用例只验
    # 审计面，压成 no-op（_check_repo_access 的 managed 比对已由上方 monkeypatch 覆盖）。
    monkeypatch.setattr(ap, "check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(ap, "_validate_engine_runtime_ids", lambda *a, **k: None)
    monkeypatch.setattr(ap, "_validate_engine_runtime_uids", lambda *a, **k: None)
    # 删任务走的跨域通道在本用例里无关：压成归属域兜底原语 no-op
    monkeypatch.setattr("src.kernel.domain_read.runtime_lib", lambda **kw: None)
    monkeypatch.setattr(ap._rt_ap, "delete_autopilot_executions_by_task_any", lambda *a, **k: 0)
    yield conn, _api_key_user()
    conn.close()


def _audit_rows(conn):
    return [dict(zip(("seq", "event_type", "user_id", "operator_id", "ip", "detail",
                      "prev_hash", "curr_hash", "created_at"), r))
            for r in conn.execute(
                "SELECT seq, event_type, user_id, operator_id, ip, detail, prev_hash, "
                "curr_hash, created_at FROM audit_logs ORDER BY seq").fetchall()]


class TestWriteAudit:
    def test_six_write_actions_land_structured_rows(self, env, monkeypatch):
        conn, user = env
        # 触发动作把执行派发切出去：这里只验审计面
        async def _trigger_now(task_id):
            return {"ok": True, "message": "triggered"}

        monkeypatch.setattr("src.domains.runtime.public.trigger_task_now", _trigger_now)

        task_id = ap.create_task(ap.CreateTaskBody(
            name="ap7130", instruction="巡检仓库", repo_key="gitcode:alice/repo"), user)["id"]
        ap.update_task(task_id, ap.UpdateTaskBody(name="ap7130-renamed"), user)
        asyncio.run(ap.trigger_task(task_id, user))
        ap.subscribe_task(task_id, user)
        ap.unsubscribe_task(task_id, user)
        ap.delete_task(task_id, user)

        rows = _audit_rows(conn)
        assert [r["event_type"] for r in rows] == [
            "autopilot_task_create", "autopilot_task_update", "autopilot_task_trigger",
            "autopilot_task_subscribe", "autopilot_task_unsubscribe", "autopilot_task_delete",
        ]
        for row in rows:
            detail = json.loads(row["detail"])
            assert detail["action"]
            assert detail["task_id"] == task_id
            assert detail["repo_key"] == "gitcode:alice/repo"
            assert detail["auth_type"] == "api_key"
            assert detail["api_token_id"] == "tok-id-1"
            assert detail["at"]
            # who：审计行归属到操作者本人
            assert row["user_id"] == row["operator_id"] == "u-alice"

    def test_audit_detail_never_carries_token_value(self, env):
        conn, user = env
        ap.create_task(ap.CreateTaskBody(
            name="ap7130", instruction="巡检仓库", repo_key="gitcode:alice/repo"), user)
        assert _audit_rows(conn), "写动作没有落任何审计行，零 token 断言会空转"
        raw = " ".join(str(v) for row in conn.execute("SELECT * FROM audit_logs") for v in row)
        assert user["token"] not in raw
        assert "SECRET_VALUE" not in raw

    def test_idempotent_subscribe_repeat_writes_no_second_row(self, env):
        conn, user = env
        task_id = ap.create_task(ap.CreateTaskBody(
            name="ap7130", instruction="巡检仓库", repo_key="gitcode:alice/repo"), user)["id"]
        ap.subscribe_task(task_id, user)
        ap.subscribe_task(task_id, user)
        subs = [r for r in _audit_rows(conn) if r["event_type"] == "autopilot_task_subscribe"]
        assert len(subs) == 1

# ── D1/D2 收口：读面按调用者可见任务范围过滤 ────────────────────────────────
# 共享测试库里的 autopilot_executions 归运行域，真原语读的是 runtime 库连接；
# 用同一条 SQL 语义的本地替身接住，才能让播种数据进入接口路径。

_EXEC_KEYS = ("id", "task_id", "status", "retry_count", "result", "error", "started_at",
              "completed_at", "created_at", "agent_type", "findings_json", "issue_number",
              "agent_task_id")
_ALICE_SECRET = "alice-only-result-text"


def _exec_page(conn, task_id=None, status="", limit=50, offset=0, task_ids=None):
    """list_autopilot_executions 的本地替身：过滤条件与 total 同口径。"""
    conds, args = [], []
    if task_id is not None:
        conds.append("task_id=?")
        args.append(int(task_id))
    if status:
        conds.append("status=?")
        args.append(status)
    if task_ids is not None:
        _ids = sorted({int(x) for x in task_ids})
        conds.append(f"task_id IN ({','.join('?' * len(_ids))})" if _ids else "0")
        args.extend(_ids)
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    rows = conn.execute(
        "SELECT " + ", ".join(_EXEC_KEYS) + " FROM autopilot_executions" + where
        + " ORDER BY id DESC LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
    total = conn.execute(
        "SELECT COUNT(*) FROM autopilot_executions" + where, args).fetchone()[0]
    return {"executions": [dict(zip(_EXEC_KEYS, r)) for r in rows],
            "total": int(total), "limit": limit, "offset": offset}


def _seed_ap_task(conn, name: str, repo_key: str, created_by) -> int:
    cur = conn.execute(
        "INSERT INTO autopilot_tasks (name, repo_key, instruction, created_by) VALUES (?,?,?,?)",
        (name, repo_key, "巡检仓库", created_by))
    conn.commit()
    return cur.lastrowid


def _seed_exec(conn, exec_id: int, task_id: int, result: str) -> None:
    conn.execute(
        "INSERT INTO autopilot_executions (id, task_id, status, retry_count, result, error, "
        "started_at, completed_at, created_at, agent_type, findings_json, issue_number, "
        "agent_task_id) VALUES (?,?,'success',0,?,'','','','2026-12-17T00:00:00+00:00',"
        "'issue','','','evt-7130')", (exec_id, task_id, result))
    conn.commit()


@pytest.fixture()
def scope(env, monkeypatch):
    """两名调用者 + 三类任务：各自仓库任务，以及无仓库任务（创建者认领）。"""
    conn, alice = env
    bob = _api_key_user("u-bob")
    monkeypatch.setattr(
        ap._rt_ap, "list_autopilot_executions",
        lambda task_id=None, status="", limit=50, offset=0, task_ids=None:
        _exec_page(conn, task_id, status, limit, offset, task_ids))
    # 直连列非空的执行记录不触发兜底反查；兜底若被触发即说明本用例越界
    monkeypatch.setattr(ap._rt_ap, "exec_agent_task",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("unexpected fallback")))
    ids = type("Ids", (), {})()
    ids.alice_repo = _seed_ap_task(conn, "alice-repo", "gitcode:alice/repo", "u-alice")
    ids.bob_repo = _seed_ap_task(conn, "bob-repo", "gitcode:bob/private", "u-bob")
    ids.alice_no_repo = _seed_ap_task(conn, "alice-no-repo", "", "u-alice")
    _seed_exec(conn, 8001, ids.alice_repo, _ALICE_SECRET)
    _seed_exec(conn, 8002, ids.alice_repo, _ALICE_SECRET)
    _seed_exec(conn, 8003, ids.alice_no_repo, _ALICE_SECRET)
    _seed_exec(conn, 8004, ids.bob_repo, "bob-only-result-text")
    _seed_exec(conn, 8005, ids.bob_repo, "bob-only-result-text")
    return conn, alice, bob, ids


class TestExecutionListScope:
    """D1：`/executions` 不带 task_id 时只能看到自己任务下的执行记录。"""

    def test_list_without_task_id_is_limited_to_callers_tasks(self, scope):
        _, alice, _, ids = scope
        out = ap.list_executions(user=alice, task_id=None, status=None, limit=50, offset=0)
        assert {e["task_id"] for e in out["executions"]} == {ids.alice_repo, ids.alice_no_repo}
        assert _ALICE_SECRET in {e["result"] for e in out["executions"]}  # A 侧未过度收口
        assert out["total"] == 3, "total 必须与过滤同口径，否则翻页暴露他人记录规模"

    def test_other_callers_executions_are_invisible(self, scope):
        _, _, bob, ids = scope
        out = ap.list_executions(user=bob, task_id=None, status=None, limit=50, offset=0)
        assert {e["task_id"] for e in out["executions"]} == {ids.bob_repo}
        assert out["total"] == 2
        assert _ALICE_SECRET not in {e["result"] for e in out["executions"]}

    def test_total_tracks_filtered_set_across_pages(self, scope):
        _, alice, _, _ids = scope
        first = ap.list_executions(user=alice, task_id=None, status=None, limit=2, offset=0)
        second = ap.list_executions(user=alice, task_id=None, status=None, limit=2, offset=2)
        assert len(first["executions"]) == 2 and first["total"] == 3
        assert len(second["executions"]) == 1 and second["total"] == 3

    def test_explicit_task_id_still_gated(self, scope):
        _, _, bob, ids = scope
        with pytest.raises(HTTPException) as ei:
            ap.list_executions(user=bob, task_id=ids.alice_repo, status=None, limit=50, offset=0)
        assert ei.value.status_code == 403

    def test_explicit_task_id_does_not_leak_repo_less_task(self, scope):
        _, _, bob, ids = scope
        with pytest.raises(HTTPException) as ei:
            ap.list_executions(user=bob, task_id=ids.alice_no_repo, status=None, limit=50, offset=0)
        assert ei.value.status_code == 404

    def test_explicit_task_id_missing_returns_empty(self, scope):
        _, alice, _, _ = scope
        out = ap.list_executions(user=alice, task_id=999999, status=None, limit=50, offset=0)
        assert out["executions"] == [] and out["total"] == 0

    def test_list_without_task_id_requires_capability_in_enforce(self, scope, monkeypatch):
        from src.api import authz_pep

        _, alice, _, _ = scope
        monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
        monkeypatch.setattr(authz_pep, "authorize",
                            lambda **kw: (False, {"reason": "DENY"}))
        out = ap.list_executions(user=alice, task_id=None, status=None, limit=50, offset=0)
        assert out["executions"] == [] and out["total"] == 0
        monkeypatch.setattr(authz_pep, "authorize",
                            lambda **kw: (True, {"reason": "ALLOW"}))
        out = ap.list_executions(user=alice, task_id=None, status=None, limit=50, offset=0)
        assert out["total"] == 2
        assert _ALICE_SECRET in {e["result"] for e in out["executions"]}


class TestRepoLessTaskOwnership:
    """D2：repo_key 为空的任务没有仓库可比对归属，只归创建者。"""

    def test_creator_keeps_read_and_list_access(self, scope):
        _, alice, _, ids = scope
        assert ap.get_task(ids.alice_no_repo, alice)["id"] == ids.alice_no_repo
        assert any(t["id"] == ids.alice_no_repo for t in ap.list_tasks(user=alice, repo_key="", enabled=None)["tasks"])

    def test_other_user_cannot_read_or_list_it(self, scope):
        _, _, bob, ids = scope
        with pytest.raises(HTTPException) as ei:
            ap.get_task(ids.alice_no_repo, bob)
        assert ei.value.status_code == 404, "不得用 403 确认他人任务是否存在"
        assert ids.alice_no_repo not in {t["id"] for t in ap.list_tasks(user=bob, repo_key="", enabled=None)["tasks"]}
        out = ap.list_executions(user=bob, task_id=None, status=None, limit=50, offset=0)
        assert ids.alice_no_repo not in {e["task_id"] for e in out["executions"]}

    def test_creator_can_still_update_it(self, scope):
        _, alice, _, ids = scope
        ap.update_task(ids.alice_no_repo, ap.UpdateTaskBody(name="renamed"), alice)
        assert ap.get_task(ids.alice_no_repo, alice)["name"] == "renamed"

    def test_list_tasks_without_repo_key_requires_capability_in_enforce(self, scope, monkeypatch):
        from src.api import authz_pep

        conn, alice, _, ids = scope
        monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
        monkeypatch.setattr(authz_pep, "authorize",
                            lambda **kw: (False, {"reason": "DENY"}))
        out = ap.list_tasks(user=alice, repo_key="", enabled=None)
        assert out["tasks"] == []
        monkeypatch.setattr(authz_pep, "authorize",
                            lambda **kw: (True, {"reason": "ALLOW"}))
        out = ap.list_tasks(user=alice, repo_key="", enabled=None)
        assert ids.alice_repo in {t["id"] for t in out["tasks"]}
        assert ids.alice_no_repo not in {t["id"] for t in out["tasks"]}

    def test_repo_less_dispatch_write_requires_capability_in_enforce(self, scope, monkeypatch):
        _, alice, _, ids = scope
        monkeypatch.setattr(ap._rt_ap, "read_one_any",
                            lambda *a, **k: (8001, ids.alice_no_repo), raising=True)
        monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
        with pytest.raises(HTTPException) as ei:
            ap._check_exec_access(alice, 8001, "repo.issue.create")
        assert ei.value.status_code == 403

    def test_repo_less_api_key_write_denied_in_enforce(self, scope, monkeypatch):
        conn, alice, _, ids = scope
        monkeypatch.setenv("GRAPE_AUTHZ_MODE", "enforce")
        with pytest.raises(HTTPException) as ei:
            ap.update_task(ids.alice_no_repo, ap.UpdateTaskBody(name="blocked"), alice)
        assert ei.value.status_code == 403
        row = conn.execute("SELECT name FROM autopilot_tasks WHERE id=?",
                           (ids.alice_no_repo,)).fetchone()
        assert row[0] == "alice-no-repo"

    def test_other_user_cannot_mutate_it(self, scope):
        conn, _, bob, ids = scope

        async def _trigger():
            return await ap.trigger_task(ids.alice_no_repo, bob)

        calls = [
            lambda: ap.update_task(ids.alice_no_repo, ap.UpdateTaskBody(name="hijacked"), bob),
            lambda: ap.delete_task(ids.alice_no_repo, bob),
            lambda: asyncio.run(_trigger()),
            lambda: ap.subscribe_task(ids.alice_no_repo, bob),
            lambda: ap.unsubscribe_task(ids.alice_no_repo, bob),
            lambda: ap.get_subscription(ids.alice_no_repo, bob),
        ]
        for call in calls:
            with pytest.raises(HTTPException):
                call()

        row = conn.execute("SELECT name FROM autopilot_tasks WHERE id=?",
                           (ids.alice_no_repo,)).fetchone()
        assert row is not None, "他人不得删除该任务"
        assert row[0] == "alice-no-repo", "他人不得改写该任务"
        assert conn.execute("SELECT COUNT(*) FROM autopilot_subscriptions WHERE task_id=? "
                            "AND user_id='u-bob'", (ids.alice_no_repo,)).fetchone()[0] == 0
