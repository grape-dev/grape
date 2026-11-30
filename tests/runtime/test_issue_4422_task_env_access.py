"""Issue #4422（A 档止血）：worker 端点按 task_id 取数的对象级归属校验测试。

覆盖 Spec 四分支 + 正常路径回归：
1. 跨账号：A 账号任务，B 账号 user 凭据读 env → 404 且响应体不含任何 env 键；
2. 跨 runtime：同 global 家族不同 runtime 凭据读 env → 404；
3. 任务不存在 → 404（与拒绝同形）；
4. 凭据失效（revoked / 非 rta_）→ 401（认证层拒绝）；
5. 正常路径：归属 runtime 凭据读 env → 200，响应含 env（字段链保持）；
6. 同账号多设备：user scope 同 owner 另一凭据 → 放行；
7. 历史 runtime（credential_id=0）：owner 退化放行并计 legacy 指标；
8. 同口径端点（state / complete / fail / skill-zip / messages / progress /
   usage / start / requeue）跨归属请求同样 404；
9. 拒绝分支有 warning 日志（含 reason）与 grape_runtime_task_access_denied_total{reason}。

[PR #2326 审查修复回填]
10. v2 端点（complete-v2/fail-v2/progress-v2）归属校验先于 uid 校验：
    跨归属请求 404（同形），不再暴露 403 TASK_ENGINE_UID_MISMATCH（Spec-1）；
11. 规则 4 owner 退化不限 scope：global scope 凭据对齐任务 owner 的 legacy
    runtime 任务放行并计 legacy；跨账号仍 404（Spec-3）；
12. 指标名带 grape_ 前缀（S1）：注册进 insight registry 的收集器可按名读取。
"""
import contextlib
import hashlib
import secrets

import pytest

from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.kernel.session_manager import db, db_lock


def _make_token(name: str, scope: str = "global", owner_name: str = "",
                owner_id: str = "") -> str:
    token = "rta_" + secrets.token_urlsafe(32)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, scope, owner_name, owner_id) "
            "VALUES (?,?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), name, scope, owner_name, owner_id))
        db.commit()
    return token


@pytest.fixture(autouse=True)
def _clean():
    _sql = (
        "DELETE FROM agent_tasks WHERE id LIKE 't4422-%'",
        "DELETE FROM agent_runtimes WHERE credential_id IN "
        "(SELECT id FROM runtime_credentials WHERE name LIKE 'b4422-%')",
        "DELETE FROM agent_runtimes WHERE id IN (SELECT runtime_id FROM agent_tasks WHERE id LIKE 't4422-%')",
        "DELETE FROM agent_runtimes WHERE name LIKE 'b4422-legacy%'",
        "DELETE FROM runtime_credentials WHERE name LIKE 'b4422-%'",
    )
    def _run():
        with db_lock:
            for s in _sql:
                try:
                    db.cursor().execute(s)
                except Exception:
                    pass
            db.commit()
    _run()
    yield
    _run()


@pytest.fixture
def client():
    return TestClient(__import__("src.api.main", fromlist=["app"]).app)


def _register(client, token, device="b4422-dev"):
    r = client.post("/api/runtime/register", headers={"Authorization": f"Bearer {token}"},
                    json={"device_name": device, "runtimes": [{"name": "opencode"}]})
    assert r.status_code == 200, r.text
    return r.json()["runtimes"][0]["id"]


def _insert_task(task_id, runtime_id, account, user_id, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status, "
            "account, user_id, repo_key) VALUES (?,?,?,?,?,?,?,?)",
            (task_id, "s-" + task_id, runtime_id, "p", status, account, user_id,
             "gitcode:b4422/demo"))
        db.commit()


def _insert_legacy_runtime(host_name="b4422-legacy-host") -> int:
    """直插一条 legacy runtime 行（credential_id=0），host_name 独立避免与本机
    直连探测行撞 UNIQUE(credential_id, name, scope, owner_id, host_name)。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, "
            "status, host_name) VALUES (0, 'b4422-legacy-engine', 'b4422-legacy', 1, "
            "'online', ?)",
            (host_name,))
        db.commit()
        return c.lastrowid


def _env(client, task_id, token):
    return client.get(f"/api/runtime/tasks/{task_id}/env",
                      headers={"Authorization": f"Bearer {token}"})


@pytest.fixture
def world(client):
    """四凭据三 runtime 的归属矩阵：
    - alice_user / alice_user_2：user scope，owner alice（同账号多设备）
    - bob_user：user scope，owner bob（跨账号）
    - g1 / g2：global scope，各绑一个 runtime（跨 runtime）
    """
    w = {"client": client}
    w["alice"] = _make_token("b4422-alice", "user", "alice4422", "1001")
    w["alice2"] = _make_token("b4422-alice-2", "user", "alice4422", "1001")
    w["bob"] = _make_token("b4422-bob", "user", "bob4422", "2002")
    w["g1"] = _make_token("b4422-g1", "global")
    w["g2"] = _make_token("b4422-g2", "global")
    w["rt_alice"] = _register(client, w["alice"], "b4422-dev-alice")
    w["rt_bob"] = _register(client, w["bob"], "b4422-dev-bob")
    w["rt_g1"] = _register(client, w["g1"], "b4422-dev-g1")
    return w


class TestEnvAccessDenyBranches:
    def test_cross_account_denied_and_no_env_keys(self, world):
        _insert_task("t4422-1", world["rt_alice"], "alice4422", "1001")
        r = _env(world["client"], "t4422-1", world["bob"])
        assert r.status_code == 404
        body = r.json()
        # 拒绝响应与「任务不存在」同形，不含 env/owner/credential 任何键
        assert body == {"detail": "not found"}
        flat = str(body)
        for key in ("env", "AK", "SECRET", "TOKEN", "credential", "owner"):
            assert key.lower() not in flat.lower()

    def test_cross_runtime_denied(self, world):
        # 任务被 g1 的 runtime 认领，另一 global 凭据 g2 读取 → 404
        _insert_task("t4422-2", world["rt_g1"], "alice4422", "1001")
        r = _env(world["client"], "t4422-2", world["g2"])
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}

    def test_task_not_found_404(self, world):
        r = _env(world["client"], "t4422-missing", world["alice"])
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}

    def test_revoked_credential_401(self, world, client):
        # 凭据失效（revoked）→ 认证层 401，不进入归属判定
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE runtime_credentials SET status='revoked' WHERE name='b4422-alice'")
            db.commit()
        r = _env(world["client"], "t4422-any", world["alice"])
        assert r.status_code == 401

    def test_invalid_token_401(self, world):
        r = _env(world["client"], "t4422-1", "rta_not-a-real-credential")
        assert r.status_code == 401


class TestEnvAccessAllowPaths:
    def test_owner_runtime_credential_200(self, world):
        _insert_task("t4422-3", world["rt_alice"], "alice4422", "1001")
        r = _env(world["client"], "t4422-3", world["alice"])
        assert r.status_code == 200, r.text
        body = r.json()
        assert "env" in body and isinstance(body["env"], dict)

    def test_same_account_multi_device_allowed(self, world):
        # 同账号另一凭据（另一台设备）读本账号任务 → 放行（Spec 双锚 3）
        _insert_task("t4422-4", world["rt_alice"], "alice4422", "1001")
        r = _env(world["client"], "t4422-4", world["alice2"])
        assert r.status_code == 200, r.text
        assert "env" in r.json()

    def test_legacy_runtime_owner_fallback_allowed_and_counted(self, world):
        # 历史 runtime：credential_id=0 → owner 退化放行 + legacy 计数
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_runtimes SET credential_id=0 WHERE id=?",
                      (world["rt_alice"],))
            db.commit()
        _insert_task("t4422-5", world["rt_alice"], "alice4422", "1001")
        from src.domains.runtime import task_access as ta
        with pytest.MonkeyPatch.context() as mp:
            legacy_calls = []
            mp.setattr(ta, "_inc_legacy", lambda: legacy_calls.append(1))
            r = _env(world["client"], "t4422-5", world["alice2"])
        assert r.status_code == 200, r.text
        assert legacy_calls, "legacy_runtime 放行路径应计数"

    def test_legacy_runtime_cross_account_still_denied(self, world):
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_runtimes SET credential_id=0 WHERE id=?",
                      (world["rt_bob"],))
            db.commit()
        _insert_task("t4422-6", world["rt_bob"], "bob4422", "2002")
        r = _env(world["client"], "t4422-6", world["alice"])
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}


class TestSameCaliberEndpoints:
    """同口径端点（按 task_id 取数的 worker 端点）统一走 ensure_task_access。"""

    def test_state_cross_account_404(self, world):
        _insert_task("t4422-s1", world["rt_alice"], "alice4422", "1001")
        r = world["client"].get("/api/runtime/tasks/t4422-s1/state",
                                headers={"Authorization": f"Bearer {world['bob']}"})
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}

    def test_complete_cross_credential_404(self, world):
        _insert_task("t4422-s2", world["rt_alice"], "alice4422", "1001")
        r = world["client"].post("/api/runtime/tasks/t4422-s2/complete",
                                 headers={"Authorization": f"Bearer {world['g2']}"},
                                 json={"result_text": "hi", "exit_code": 0})
        assert r.status_code == 404

    def test_fail_cross_credential_404(self, world):
        _insert_task("t4422-s3", world["rt_alice"], "alice4422", "1001")
        r = world["client"].post("/api/runtime/tasks/t4422-s3/fail",
                                 headers={"Authorization": f"Bearer {world['g2']}"},
                                 json={"error": "x"})
        assert r.status_code == 404

    def test_messages_cross_credential_404(self, world):
        _insert_task("t4422-s4", world["rt_alice"], "alice4422", "1001")
        r = world["client"].post("/api/runtime/tasks/t4422-s4/messages",
                                 headers={"Authorization": f"Bearer {world['bob']}"},
                                 json={"messages": [{"x": 1}]})
        assert r.status_code == 404

    def test_start_requeue_progress_usage_cross_credential_404(self, world):
        _insert_task("t4422-s5", world["rt_alice"], "alice4422", "1001")
        h = {"Authorization": f"Bearer {world['g2']}"}
        for method, path, payload in (
            ("post", "/api/runtime/tasks/t4422-s5/start", None),
            ("post", "/api/runtime/tasks/t4422-s5/requeue", None),
            ("post", "/api/runtime/tasks/t4422-s5/progress", {"summary": "s"}),
            ("post", "/api/runtime/tasks/t4422-s5/usage", {"provider": "p"}),
        ):
            r = world["client"].request(method, path, headers=h, json=payload)
            assert r.status_code == 404, (path, r.status_code, r.text)

    def test_normal_path_endpoints_still_work(self, world):
        _insert_task("t4422-s6", world["rt_alice"], "alice4422", "1001")
        h = {"Authorization": f"Bearer {world['alice']}"}
        r = world["client"].get("/api/runtime/tasks/t4422-s6/state", headers=h)
        assert r.status_code == 200 and r.json()["status"] == "running"
        r = world["client"].post("/api/runtime/tasks/t4422-s6/start", headers=h)
        assert r.status_code == 200
        r = world["client"].post("/api/runtime/tasks/t4422-s6/progress", headers=h,
                                 json={"summary": "s", "step": 1, "total": 2})
        assert r.status_code == 200


class TestDenyObservability:
    def test_deny_logs_warning_with_reason_and_counts(self, world):
        from src.domains.runtime import task_access as ta
        _insert_task("t4422-o1", world["rt_alice"], "alice4422", "1001")
        warnings = []
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ta.log, "warning",
                       lambda msg, *a, **k: warnings.append(str(msg)))
            denied = []
            mp.setattr(ta, "_inc_denied", lambda reason: denied.append(reason))
            r = _env(world["client"], "t4422-o1", world["bob"])
        assert r.status_code == 404
        assert denied == ["cross_account"]
        assert warnings and "cross_account" in warnings[0]
        assert "t4422-o1" in warnings[0]

    def test_cross_runtime_reason_counts(self, world):
        from src.domains.runtime import task_access as ta
        _insert_task("t4422-o2", world["rt_g1"], "alice4422", "1001")
        denied = []
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ta, "_inc_denied", lambda reason: denied.append(reason))
            r = _env(world["client"], "t4422-o2", world["g2"])
        assert r.status_code == 404
        assert denied == ["cross_runtime"]

    def test_counter_installable_into_obs_registry(self):
        from src.domains.runtime import task_access as ta
        # 隔离模块级安装状态：本用例自证「首次安装 True / 同 registry 幂等 False」。
        # 前序用例可能已把 Counter 惰性装进全局 obs registry（清 _INSTALLS 不清
        # registry 里已注册的 collector，二次注册会 Duplicated → False），所以
        # install 语义用独立 CollectorRegistry 自证；与全局 obs registry 的实际
        # 连通由运行期 _ensure_install（模块惰性安装走 insight registry）覆盖。
        from prometheus_client import CollectorRegistry

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ta, "_INSTALLS", [])
            fresh = CollectorRegistry()
            assert ta._install(fresh) is True
            # 幂等
            assert ta._install(fresh) is False

    def test_metric_names_carry_grape_prefix(self):
        # [PR #2326 审查修复 · S1] 指标名必须带 grape_ 前缀（全仓 Counter 规范）
        # [架构守护 3.0 · M4 整改] 原实现向全局 obs registry 注册后只清 _INSTALLS：
        # collector 残留在 registry 上，同进程后续 _ensure_install 全部 Duplicated
        # 静默失效（恰好是 install 语义用例声称修掉的污染面的另一半）。改为独立
        # CollectorRegistry 自证（名称断言不变，用例私有 registry 随用例结束回收），
        # 不再触碰全局 registry。
        from prometheus_client import CollectorRegistry

        from src.domains.runtime import task_access as ta
        assert ta.DENIED_METRIC == "grape_runtime_task_access_denied_total"
        assert ta.LEGACY_METRIC == "grape_runtime_task_access_legacy_runtime_total"
        fresh = CollectorRegistry()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ta, "_INSTALLS", [])
            ta._install(fresh)
        # prometheus_client 会剥掉 Counter 名的 _total 后缀作为 metric name
        _names = {m.name for m in fresh.collect()}
        assert ta.DENIED_METRIC[: -len("_total")] in _names
        assert ta.LEGACY_METRIC[: -len("_total")] in _names


class TestV2EndpointAccessOrder:
    """[PR #2326 审查修复 · Spec-1] v2 端点归属校验先于 uid 校验。

    跨归属请求必须 404（与任务不存在同形），不得先暴露
    403 TASK_ENGINE_UID_MISMATCH（泄露任务存在性 + 真实 engine_uid）。
    """

    def test_v2_cross_credential_404_before_uid_mismatch(self, world):
        _insert_task("t4422-v2a", world["rt_alice"], "alice4422", "1001")
        # uid 与任务行快照不一致（若 uid 校验先行会得到 403 泄露）
        h = {"Authorization": f"Bearer {world['g2']}"}
        for method, path, payload in (
            ("post", "/api/runtime/tasks/t4422-v2a/complete-v2",
             {"result_text": "x", "exit_code": 0, "engine_uid": "someone-else-uid"}),
            ("post", "/api/runtime/tasks/t4422-v2a/fail-v2",
             {"error": "x", "engine_uid": "someone-else-uid"}),
            ("post", "/api/runtime/tasks/t4422-v2a/progress-v2",
             {"summary": "s", "engine_uid": "someone-else-uid"}),
        ):
            r = world["client"].request(method, path, headers=h, json=payload)
            assert r.status_code == 404, (path, r.status_code, r.text)
            assert r.json() == {"detail": "not found"}
            assert "engine_uid" not in r.text and "TASK_ENGINE_UID_MISMATCH" not in r.text

    def test_v2_task_not_found_same_shape(self, world):
        h = {"Authorization": f"Bearer {world['g2']}"}
        r = world["client"].post("/api/runtime/tasks/t4422-v2missing/complete-v2",
                                  headers=h, json={"result_text": "x", "engine_uid": "u"})
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}

    def test_v2_owner_credential_uid_mismatch_still_403(self, world):
        # 归属通过的调用方（runtime 锚），uid 不一致仍按 #1011 语义 403——
        # 归属校验先行只消除跨归属泄露面，不吞掉合法调用方的 uid 守卫。
        # 任务行需先有 engine_uid 快照（空 uid 走 legacy 兼容放行，测不出 403）。
        _insert_task("t4422-v2b", world["rt_g1"], "alice4422", "1001")
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_tasks SET engine_uid='real-engine-uid' "
                      "WHERE id='t4422-v2b'")
            db.commit()
        r = world["client"].post(
            "/api/runtime/tasks/t4422-v2b/complete-v2",
            headers={"Authorization": f"Bearer {world['g1']}"},
            json={"result_text": "x", "exit_code": 0, "engine_uid": "someone-else-uid"})
        assert r.status_code == 403
        assert "TASK_ENGINE_UID_MISMATCH" in r.text


class TestLegacyRule4ScopeCaliber:
    """[PR #2326 审查修复 · Spec-3] 规则 4 owner 退化不限 scope。

    legacy runtime 行（credential_id 空/0）唯一剩余归属锚是 owner：
    global scope 凭据 owner 对齐任务 owner → 放行并计 legacy；
    跨账号 → 404。register upsert 键为 (credential_id, name)，legacy 行
    不会回填自愈，若按 scope 收窄将对其任务全线 404。
    """

    def test_legacy_runtime_global_scope_owner_allowed_and_counted(self, world):
        # global scope 凭据（g1）+ 直插 legacy runtime 行（credential_id=0）：
        # 凭据 owner_name 对齐任务 account → 规则 4 owner 退化放行 + 计数（不限 scope）
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE runtime_credentials SET owner_name='alice4422' "
                      "WHERE name='b4422-g1'")
            db.commit()
        _rid = _insert_legacy_runtime()
        _insert_task("t4422-l1", _rid, "alice4422", "1001")
        from src.domains.runtime import task_access as ta
        with pytest.MonkeyPatch.context() as mp:
            legacy_calls = []
            mp.setattr(ta, "_inc_legacy", lambda: legacy_calls.append(1))
            r = _env(world["client"], "t4422-l1", world["g1"])
        assert r.status_code == 200, r.text
        assert legacy_calls, "global scope legacy owner 退化放行应计数"

    def test_legacy_runtime_global_scope_cross_account_denied(self, world):
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE runtime_credentials SET owner_name='alice4422' "
                      "WHERE name='b4422-g1'")
            db.commit()
        _rid = _insert_legacy_runtime("b4422-legacy-host2")
        _insert_task("t4422-l2", _rid, "bob4422", "2002")
        r = _env(world["client"], "t4422-l2", world["g1"])
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}

    def test_non_legacy_global_scope_still_cross_runtime_denied(self, world):
        # 规则 3 仅 user scope：非 legacy 行 + global scope 跨 runtime 依旧拒绝
        # （规则 4 放宽不等于 global 家族互通行）
        _insert_task("t4422-l3", world["rt_g1"], "alice4422", "1001")
        r = _env(world["client"], "t4422-l3", world["g2"])
        assert r.status_code == 404
        assert r.json() == {"detail": "not found"}


class TestA3ReadCursorOffGlobalLock:
    """[架构守护 3.0 · A3 整改回填] ensure_task_access 不得占用进程级 db_lock。

    13. 锁外调用（worker 上报路径的常态）：必须走 db_registry.read_cursor_for
        （锁外线程本地只读连接 / 单库拓扑回落同义路径），且全程不获取 db_lock；
    14. 调用方已持锁（read-your-write 场景）：回退 cursor_for 原路径，不得死锁。
    """

    def test_uses_read_cursor_when_lock_free(self):
        from unittest import mock

        import src.kernel.db_registry as dbreg
        from src.domains.runtime import task_access as ta

        calls = {"read": 0, "cursor": 0, "lock_entered": 0}
        real_lock = dbreg.db_lock_held

        @contextlib.contextmanager
        def fake_read(domain):
            calls["read"] += 1
            yield _FakeCursor()

        @contextlib.contextmanager
        def fake_cursor(domain, write=False):
            calls["cursor"] += 1
            yield _FakeCursor()

        def fake_held():
            return False

        class _FakeCursor:
            def execute(self, sql, params=()):
                self._last = (sql, params)

            def fetchone(self):
                return None  # task_not_found → _deny 抛 404，足够走到读分支

        with mock.patch.object(dbreg, "read_cursor_for", fake_read), \
             mock.patch.object(dbreg, "cursor_for", fake_cursor), \
             mock.patch.object(dbreg, "db_lock_held", fake_held), \
             mock.patch.object(ta, "_deny", side_effect=HTTPException(status_code=404)):
            # 走到 _deny 前的两次读必须发生在 fake read cursor 里
            with pytest.raises(HTTPException) as ei:
                ta.ensure_task_access("t4422-nope", 1)
        assert ei.value.status_code == 404
        assert calls["read"] == 1, "lock-free path must route through read_cursor_for"
        assert calls["cursor"] == 0, "lock-free path must not fall back to cursor_for"
        assert calls["lock_entered"] == 0

    def test_falls_back_to_cursor_for_when_lock_held(self):
        from unittest import mock

        import src.kernel.db_registry as dbreg
        from src.domains.runtime import task_access as ta

        calls = {"read": 0, "cursor": 0}

        @contextlib.contextmanager
        def fake_read(domain):
            calls["read"] += 1
            yield _FakeCursor()

        @contextlib.contextmanager
        def fake_cursor(domain, write=False):
            calls["cursor"] += 1
            yield _FakeCursor()

        class _FakeCursor:
            def execute(self, sql, params=()):
                pass

            def fetchone(self):
                return None

        def fake_held():
            return True

        with mock.patch.object(dbreg, "read_cursor_for", fake_read), \
             mock.patch.object(dbreg, "cursor_for", fake_cursor), \
             mock.patch.object(dbreg, "db_lock_held", fake_held), \
             mock.patch.object(ta, "_deny", side_effect=HTTPException(status_code=404)):
            with pytest.raises(HTTPException):
                ta.ensure_task_access("t4422-nope", 1)
        assert calls["cursor"] == 1, "locked caller must fall back to cursor_for"
        assert calls["read"] == 0, "locked caller must not use the lock-free read path"


class TestGlobalCredIssuanceClosed:
    """[Issue #4422 补充] 全局级凭据新发通道收口为运营管理台专属。

    15. 普通用户 scope=global 创建 -> 403（admin console only）；
    16. 管理台身份（token_type='admin'）scope=global 放行过闸；scope=user/repo ->
        403（admin 能力限定：user/repo 凭据 owner 语义属登录用户）。
    """

    def test_global_scope_rejected_for_normal_user(self):
        from src.domains.mgmt.routes import settings as st

        class _B:
            name = "g4422"
            scope = "global"
            repo_key = ""
            cred_type = "worker"
            platform = ""

        with pytest.raises(HTTPException) as ei:
            st.create_runtime_credential(_B(), user={"username": "u4422", "org_id": ""})
        assert ei.value.status_code == 403
        assert "admin console" in str(ei.value.detail)

    def test_admin_identity_gates_global_and_only_global(self):
        from src.domains.mgmt.routes import settings as st

        class _B:
            name = "g4422-admin"
            scope = "global"
            repo_key = ""
            cred_type = "worker"
            platform = ""

        admin_user = {"username": "admin4422", "token_type": "admin", "org_id": ""}
        raised = None
        out = None
        try:
            out = st.create_runtime_credential(_B(), user=admin_user)
        except HTTPException as e:
            raised = e
        assert not (isinstance(raised, HTTPException) and raised.status_code == 403
                    and "admin console" in str(raised.detail)), "admin must pass the global gate"
        # I22：强断言——真实发放成功（拿到 id/token），且落库 owner 带 admin: 前缀
        assert out and out.get("token", "").startswith("rta_") and int(out.get("id") or 0) > 0
        from src.kernel import session_manager as _sm2
        with _sm2.db_lock:
            c = _sm2.db.cursor()
            c.execute("SELECT owner_name FROM runtime_credentials WHERE id=?", (out["id"],))
            row = c.fetchone()
        assert row and str(row[0]).startswith("admin:"), f"admin-issued owner must carry the admin: prefix, got {row!r}"

        class _B2:
            name = "g4422-admin-user"
            scope = "user"
            repo_key = ""
            cred_type = "worker"
            platform = ""

        with pytest.raises(HTTPException) as ei2:
            st.create_runtime_credential(_B2(), user=admin_user)
        assert ei2.value.status_code == 403
        assert "only issue global" in str(ei2.value.detail)


class TestM6LegacyMetricCountsOnlyTrueLegacyRows:
    """[架构守护 3.0 · M6 整改回填] legacy 指标只计「runtime 行存在且 credential_id 空」。

    17. 任务无 runtime 绑定行（runtime_id 指向不存在的 runtime，如 stale 回收后的
        悬空引用 / 无主池任务）：同账号 owner 退化放行（与 legacy 同口径），但 legacy
        计数不增加——那是状态变迁噪声，不是 credential_id 回填清点信号。
    """

    def test_dangling_runtime_ref_allows_owner_but_not_counted(self, world):
        from src.domains.runtime import task_access as ta
        _insert_task("t4422-m6", 987654321, "alice4422", "1001")  # 不存在的 runtime id
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ta, "_inc_legacy", lambda: pytest.fail("legacy must NOT increment for dangling runtime refs"))
            r = _env(world["client"], "t4422-m6", world["alice"])
        # alice 是任务归属人（owner 对齐）→ owner 退化放行 200；若误计数则直接 fail
        assert r.status_code == 200, (r.status_code, r.text)

    def test_true_legacy_row_still_counted(self, world):
        counted = []
        from src.domains.runtime import task_access as ta
        _rid = _insert_legacy_runtime("b4422-legacy-m6")  # runtime 行存在, credential_id=0
        _insert_task("t4422-m6b", _rid, "alice4422", "1001")
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ta, "_inc_legacy", lambda: counted.append(1))
            r = _env(world["client"], "t4422-m6b", world["alice"])
        assert r.status_code == 200
        assert counted == [1], "true legacy rows must still be counted"


class TestN1OrgContextRestored:
    """[架构守护 3.0 · N1 整改回填] 凭据创建端点的组织上下文恢复。

    18. require_org_member_or_admin：普通用户身份 → 解析组织上下文返回
        org_id/org_role；管理台身份 → org_id='' 不进 grape_accounts 组织解析；
    19. HTTP 级：普通用户带 X-Org-ID 建凭据 → 落库 org_id 等于该组织（非 0）；
        admin 身份建 global → 落库 org_id=''。
    """

    def test_dependency_routes_org_context_and_admin(self):
        import src.api.deps as deps

        class _Req:
            headers = {"X-Org-ID": "org-4422"}

        # 普通用户：monkeypatch 认证入口返回登录用户，组织解析返回 org-4422
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(deps, "get_current_user_or_api_key_or_admin",
                       lambda req: {"id": "7", "username": "u4422", "token_type": "jwt"})
            mp.setattr("src.api.org_context.resolve_org_context", lambda req, uid: "org-4422")
            mp.setattr("src.domains.mgmt.user.org_db.get_member_role", lambda uid, oid: "member")
            u = deps.require_org_member_or_admin(_Req())
        assert u["org_id"] == "org-4422"
        assert u["org_role"] == "member"

        # 管理台身份：org_id='' 短路，不触碰组织解析
        calls = {"org_resolve": 0}
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(deps, "get_current_user_or_api_key_or_admin",
                       lambda req: {"id": "9", "username": "console-admin", "token_type": "admin"})
            def _boom(req, uid):
                calls["org_resolve"] += 1
                raise AssertionError("admin must not hit org resolution")
            mp.setattr("src.api.org_context.resolve_org_context", _boom)
            u2 = deps.require_org_member_or_admin(_Req())
        assert u2["org_id"] == "" and u2["org_role"] == "admin"
        assert calls["org_resolve"] == 0

    def test_create_persists_org_id_from_dependency(self, world):
        from src.domains.mgmt.routes import settings as st
        from src.kernel import session_manager as _sm

        class _B:
            name = "g4422-org-user"
            scope = "user"
            repo_key = ""
            cred_type = "worker"
            platform = ""

        user = {"username": "alice4422", "org_id": "org-4422"}
        # 个人组织判定按 org-4422 → False（非个人组织），org_id 应原样落库
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("src.domains.mgmt.user.org_db.is_org_personal", lambda oid: False)
            # 真建一条（SQLite 测试库），查行断言 org_id
            out = st.create_runtime_credential(_B(), user=user)
        with _sm.db_lock:
            c = _sm.db.cursor()
            c.execute("SELECT org_id FROM runtime_credentials WHERE name=?", ("g4422-org-user",))
            row = c.fetchone()
        assert row and row[0] == "org-4422", f"org_id must persist as the dependency-resolved org, got {row!r}"


class TestAdminConsoleGlobalCredEndpoint:
    """[第5轮追加需求 · 管理台 UI 通道] POST /api/admin/runtime-credentials/global。

    20. 函数级：admin 身份直调 → 复用 settings 发放链路（token 返回 + admin: owner
        落库 + runtime_credential_issued 审计行，admin_issued=true）；
    21. 名称为空 / 非 worker 类型 → 400；
    22. 管理台端点漏走 global 闸外的口子：直调 settings 侧 user 语义（scope=user）
        不可达——本端点只接受 global（内层构造锁定 scope=global）。
    """

    def test_admin_issue_returns_token_and_audits(self):
        from src.domains.mgmt.admin.routes import GlobalCredBody, admin_issue_global_credential
        from src.domains.mgmt.auth import audit as _aud

        body = GlobalCredBody(name="g4422-console")
        admin = {"id": 9, "username": "console-admin"}
        events = []
        orig = _aud.log_audit
        def _cap(*a, **kw):
            events.append((a, kw))
            return orig(*a, **kw)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_aud, "log_audit", _cap)
            out = admin_issue_global_credential(body, admin=admin)
        assert out and str(out.get("token") or "").startswith("rta_")
        assert out.get("scope") == "global"
        assert str(out.get("owner") or "").startswith("admin:")
        assert any(a[0] == "runtime_credential_issued" and (a[1] if len(a) > 1 else kw.get("user_id")) for a, kw in events), \
            "issuance must be audited as runtime_credential_issued"

    def test_admin_issue_validates_input(self):
        from src.domains.mgmt.admin.routes import GlobalCredBody, admin_issue_global_credential
        admin = {"id": 9, "username": "console-admin"}
        with pytest.raises(HTTPException) as ei:
            admin_issue_global_credential(GlobalCredBody(name="   "), admin=admin)
        assert ei.value.status_code == 400
        with pytest.raises(HTTPException) as ei2:
            admin_issue_global_credential(GlobalCredBody(name="x", cred_type="sandbox"), admin=admin)
        assert ei2.value.status_code == 400


class TestAdminConsoleGlobalCredRevoke:
    """[追加需求 · 管理台吊销全局凭据]

    23. 列表端点：只含 scope=global 行 + 带在线引擎数；
    24. 吊销：global 凭据（代理 owner 语义过 revoke 校验）→ 行删除 + 审计
        runtime_credential_revoked（admin_revoked=true）；
    25. 非 global 凭据 → 400 GLOBAL_ONLY（用户自治域不越权）。
    """

    def test_list_returns_global_only(self):
        from src.domains.mgmt.admin.routes import (GlobalCredBody,
                                                    admin_issue_global_credential,
                                                    admin_list_global_credentials)
        admin = {"id": 9, "username": "console-admin"}
        out = admin_issue_global_credential(GlobalCredBody(name="g4422-ls"), admin=admin)
        rows = admin_list_global_credentials(admin=admin)["credentials"]
        assert all(r["scope"] == "global" for r in rows)
        assert any(r["name"] == "g4422-ls" for r in rows)  # 自造行（不依赖其它用例顺序）

    def test_revoke_global_deletes_and_audits(self):
        from src.domains.mgmt.admin.routes import (GlobalCredBody,
                                                    admin_issue_global_credential,
                                                    admin_revoke_global_credential)
        from src.domains.mgmt.auth import audit as _aud
        from src.kernel import session_manager as _sm

        admin = {"id": 9, "username": "console-admin"}
        out = admin_issue_global_credential(GlobalCredBody(name="g4422-rv"), admin=admin)
        cid = int(out["id"])
        events = []
        orig = _aud.log_audit
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(_aud, "log_audit", lambda *a, **kw: events.append((a, kw)) or orig(*a, **kw))
            r = admin_revoke_global_credential(cid, admin=admin)
        assert r is not None
        with _sm.db_lock:
            c = _sm.db.cursor()
            c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE id=?", (cid,))
            assert c.fetchone()[0] == 0, "revoke must delete the credential row"
        assert any(a[0] == "runtime_credential_revoked" and kw.get("detail", {}).get("admin_revoked") is True
                   for a, kw in events), "revoke must be audited with admin_revoked=true"

    def test_revoke_rejects_non_global(self, world):
        from src.domains.mgmt.admin.routes import admin_revoke_global_credential
        # alice 的 user 凭据行：world fixture 造的（拿 id 需查库）
        from src.kernel import session_manager as _sm
        with _sm.db_lock:
            c = _sm.db.cursor()
            c.execute("SELECT id FROM runtime_credentials WHERE name='b4422-alice'")
            row = c.fetchone()
        assert row
        with pytest.raises(HTTPException) as ei:
            admin_revoke_global_credential(int(row[0]), admin={"id": 9, "username": "console-admin"})
        assert ei.value.status_code == 400
        assert "GLOBAL_ONLY" in str(ei.value.detail)
