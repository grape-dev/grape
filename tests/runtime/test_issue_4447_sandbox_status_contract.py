"""Issue #4447 回归：sandbox-status 上报 int/str 契约 + 失败可见化 + killed 幂等。

覆盖
----
1. 服务端 ``SandboxStatusBody``：int ``issue_id`` / ``provider_id`` 归一为 str 落库；
   其它类型（float/bool/list）显式 422（ValidationError）；
2. 客户端 ``report_sandbox_status`` 唯一出口：int issue_id、int/UUID provider_id 统一 str；
   ``provider_id=0`` 归 ""；非 2xx → task_messages + 指标；
3. ``state=killed`` 同一 sandbox_id 只上报一次（幂等）；
4. 端点直打：int 形态 payload 返回 ok 且落库为字符串。
"""
import asyncio
import contextlib
import sqlite3
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from src.domains.runtime.engine.client import RuntimeClient
from src.domains.runtime.routes import runtime as runtime_routes
from src.kernel import sandbox_status_metrics as ssm


# ---------------------------------------------------------------------------
# 1. 服务端模型
# ---------------------------------------------------------------------------

def test_model_normalizes_int_ids_to_str():
    body = runtime_routes.SandboxStatusBody(issue_id=4443, provider_id=1)
    assert body.issue_id == "4443"
    assert body.provider_id == "1"


def test_model_preserves_str_and_empty():
    body = runtime_routes.SandboxStatusBody(issue_id="4443", provider_id="uuid-abc")
    assert body.issue_id == "4443"
    assert body.provider_id == "uuid-abc"

    body = runtime_routes.SandboxStatusBody(issue_id=None, provider_id=None)
    assert body.issue_id == ""
    assert body.provider_id == ""


@pytest.mark.parametrize("bad", [1.5, True, ["1"], {"x": 1}])
def test_model_rejects_non_int_str_types(bad):
    with pytest.raises(ValidationError):
        runtime_routes.SandboxStatusBody(issue_id=bad)
    with pytest.raises(ValidationError):
        runtime_routes.SandboxStatusBody(provider_id=bad)


# ---------------------------------------------------------------------------
# 2. 客户端归一 + 失败可见化
# ---------------------------------------------------------------------------

def _client_with_request(impl, report_messages=None):
    c = RuntimeClient("https://srv", "tok", timeout=1)
    c._request = impl
    if report_messages is not None:
        c.report_messages = report_messages
    return c


def test_client_normalizes_ids_at_single_exit():
    captured = {}

    async def fake_request(method, path, body=None, **kwargs):
        captured.update(body)
        return {"status": "ok"}

    c = _client_with_request(fake_request)
    asyncio.run(c.report_sandbox_status(
        "t1", issue_id=4443, repo_key="r", sandbox_id="s1",
        state="running", provider_id=1))
    assert captured["issue_id"] == "4443"
    assert captured["provider_id"] == "1"


@pytest.mark.parametrize("raw,expected", [(0, ""), ("0", ""), (None, ""), ("", ""),
                                          (7, "7"), ("uuid-1", "uuid-1")])
def test_client_provider_id_zero_becomes_empty(raw, expected):
    captured = {}

    async def fake_request(method, path, body=None, **kwargs):
        captured.update(body)
        return {"status": "ok"}

    c = _client_with_request(fake_request)
    asyncio.run(c.report_sandbox_status(
        "t1", issue_id=4443, repo_key="r", sandbox_id="s1",
        state="running", provider_id=raw))
    assert captured["provider_id"] == expected


def test_client_failure_is_visible_via_task_messages_and_metric():
    from prometheus_client import CollectorRegistry

    reg = CollectorRegistry()
    ssm.install(reg)
    before = reg.get_sample_value(ssm.FAILED_TOTAL_METRIC, {"status": "422"}) or 0

    async def fake_request(method, path, body=None, error_sink=None, **kwargs):
        error_sink.update({"status": 422, "text": '{"detail":"string_type"}'})
        return None

    report_messages = AsyncMock(return_value={"status": "ok"})
    c = _client_with_request(fake_request, report_messages=report_messages)
    result = asyncio.run(c.report_sandbox_status(
        "t1", issue_id=4443, repo_key="r", sandbox_id="s1", state="killed"))
    assert result is None
    report_messages.assert_awaited_once()
    _tid, msgs = report_messages.await_args.args
    assert _tid == "t1"
    text = msgs[0]["data"]
    assert "sandbox_status_report_failed" in text
    assert "state=killed" in text
    assert "status=422" in text

    after = reg.get_sample_value(ssm.FAILED_TOTAL_METRIC, {"status": "422"})
    assert after == before + 1


# ---------------------------------------------------------------------------
# 3. killed 幂等
# ---------------------------------------------------------------------------

def test_killed_reported_once_per_sandbox():
    calls = []

    async def fake_request(method, path, body=None, **kwargs):
        calls.append(body)
        return {"status": "ok"}

    report_messages = AsyncMock(return_value={"status": "ok"})
    c = _client_with_request(fake_request, report_messages=report_messages)
    for _ in range(2):
        asyncio.run(c.report_sandbox_status(
            "t1", issue_id=4443, repo_key="r", sandbox_id="s1", state="killed"))
    assert len(calls) == 1
    assert calls[0]["state"] == "killed"

    asyncio.run(c.report_sandbox_status(
        "t1", issue_id=4443, repo_key="r", sandbox_id="s2", state="killed"))
    assert len(calls) == 2


def test_http_200_status_error_is_visible_and_retryable():
    """端点写库异常返回 HTTP 200 {"status":"error"}：不再被当成功，且不污染去重。"""
    from prometheus_client import CollectorRegistry

    reg = CollectorRegistry()
    ssm.install(reg)
    before = reg.get_sample_value(ssm.FAILED_TOTAL_METRIC, {"status": "200"}) or 0

    responses = [{"status": "error", "detail": "sandbox-status write failed"},
                 {"status": "ok"}]
    calls = []

    async def fake_request(method, path, body=None, **kwargs):
        calls.append(body)
        return responses.pop(0)

    report_messages = AsyncMock(return_value={"status": "ok"})
    c = _client_with_request(fake_request, report_messages=report_messages)
    result = asyncio.run(c.report_sandbox_status(
        "t1", issue_id=4443, repo_key="r", sandbox_id="s1", state="killed"))
    assert result is None
    report_messages.assert_awaited_once()
    text = report_messages.await_args.args[1][0]["data"]
    assert "sandbox_status_report_failed" in text
    assert "state=killed" in text
    assert "status=200" in text
    assert "write failed" in text

    after = reg.get_sample_value(ssm.FAILED_TOTAL_METRIC, {"status": "200"})
    assert after == before + 1

    # 失败时 in-flight 标记必须释放：同一沙箱下一次合法重报不得被静默跳过。
    assert asyncio.run(c.report_sandbox_status(
        "t1", issue_id=4443, repo_key="r", sandbox_id="s1", state="killed"
    )) == {"status": "ok"}
    assert len(calls) == 2


def test_concurrent_killed_reports_single_http_call():
    """cloud_base fire-and-forget 与 cloud_worker finally 并发上报只应发一次 HTTP。"""
    calls = []

    async def fake_request(method, path, body=None, **kwargs):
        calls.append(body)
        await asyncio.sleep(0.01)  # 让出事件循环，制造并发通过去重检查的窗口
        return {"status": "ok"}

    async def scenario():
        c = _client_with_request(fake_request)
        await asyncio.gather(
            c.report_sandbox_status(
                "t1", issue_id=4443, repo_key="r", sandbox_id="s1", state="killed"),
            c.report_sandbox_status(
                "t1", issue_id=4443, repo_key="r", sandbox_id="s1", state="killed"),
        )

    asyncio.run(scenario())
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 4. 端点直打：int 入参 → ok + 字符串落库
# ---------------------------------------------------------------------------

def _sandbox_db():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE grape_t_cloud_sandboxes (id TEXT, issue_id TEXT, repo_key TEXT, "
        "sandbox_id TEXT, provider TEXT, provider_id TEXT, state TEXT, created_at TEXT, "
        "last_refresh_at TEXT, agent_installed INTEGER, task_id TEXT, created_by INTEGER, "
        "template_id TEXT, template_name TEXT, engine_type TEXT, last_error TEXT, "
        "desired_state TEXT, observed_at TEXT, worker_id TEXT, generation INTEGER DEFAULT 0, "
        "origin_kind TEXT, origin_job_id TEXT, "
        "UNIQUE(sandbox_id))")
    return conn


def test_endpoint_accepts_int_ids_and_stores_str(monkeypatch):
    conn = _sandbox_db()

    class _FakeDb:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    monkeypatch.setattr(runtime_routes, "db", _FakeDb())
    monkeypatch.setattr(runtime_routes, "db_lock", contextlib.nullcontext())
    monkeypatch.setattr(runtime_routes, "_credential_provider_ids", lambda cred: {"1"})

    cred = runtime_routes.CredentialContext(
        id=1, scope="global", owner_name="", owner_id="", repo_key="")
    body = runtime_routes.SandboxStatusBody(
        issue_id=4443, repo_key="r", sandbox_id="s1", state="running",
        provider="devbox", provider_id=1)
    out = runtime_routes.runtime_sandbox_status("t1", body, cred)
    assert out == {"status": "ok", "applied": True, "state": "running"}

    row = conn.execute(
        "SELECT issue_id, provider_id, state FROM grape_t_cloud_sandboxes "
        "WHERE sandbox_id='s1'").fetchone()
    assert row == ("4443", "1", "running")


def test_endpoint_never_revives_non_live_ledger_row(monkeypatch):
    """CS7-10：续租上报只推进 live 行，kill_failed 等非 live 行不得被写回 running。"""
    conn = _sandbox_db()

    class _FakeDb:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    monkeypatch.setattr(runtime_routes, "db", _FakeDb())
    monkeypatch.setattr(runtime_routes, "db_lock", contextlib.nullcontext())
    monkeypatch.setattr(runtime_routes, "_credential_provider_ids", lambda cred: {"1"})

    conn.execute(
        "INSERT INTO grape_t_cloud_sandboxes (id, sandbox_id, state, task_id) "
        "VALUES ('row1', 's1', 'kill_failed', 't1')")
    cred = runtime_routes.CredentialContext(
        id=1, scope="global", owner_name="", owner_id="", repo_key="")
    body = runtime_routes.SandboxStatusBody(
        issue_id=4443, repo_key="r", sandbox_id="s1", state="running",
        provider="devbox", provider_id=1, agent_installed=1)

    out = runtime_routes.runtime_sandbox_status("t1", body, cred)
    assert out == {"status": "ok", "applied": False, "state": "kill_failed"}
    row = conn.execute(
        "SELECT state, agent_installed FROM grape_t_cloud_sandboxes "
        "WHERE sandbox_id='s1'").fetchone()
    assert row == ("kill_failed", None), "非 live 行的状态与安装态都不得被上报覆盖"


# ---------------------------------------------------------------------------
# 5. probe 契约：装饰器必须挂在真正的 handler 上 + 归属由服务端派生
# ---------------------------------------------------------------------------

def test_sandbox_status_route_registered_on_handler():
    """回归：helper 不得插在装饰器与 handler 之间（那会把 4 个内部形参暴露成 query）。"""
    routes = [r for r in runtime_routes.router.routes
              if getattr(r, "path", "") == "/api/runtime/tasks/{task_id}/sandbox-status"]
    assert routes, "sandbox-status 路由必须注册"
    assert routes[0].endpoint.__name__ == "runtime_sandbox_status"


def _patch_probe_job(monkeypatch, provider_id="prov-uuid", template_ref=""):
    """[D/P2-5 fail-closed] probe 写路径回源 mgmt 契约取 job 身份 + claim 归属。

    单库测试拓扑没有 mgmt DSN，直查 grape_t_sandbox_worker_jobs 会 404；用契约桩
    模拟「running 且已被本凭据（id=1）认领的 job」。路由在调用时
    ``from ...sandbox_control import sandbox_probe_job_context``，所以桩打在契约模块上
    才生效（旧的 runtime 模块级 _probe_job_context 已不被写路径使用）。
    """
    import src.domains.contracts.sandbox_control as sc
    monkeypatch.setattr(sc, "sandbox_probe_job_context", lambda jid: {
        "provider_id": provider_id, "template_ref": template_ref,
        "template_name": "", "status": "running", "claimed_by": "",
        "claim_credential_id": 1})
    monkeypatch.setattr(sc, "sandbox_probe_job_provider", lambda jid: {
        "provider_id": provider_id, "template_db_id": "", "claimed_by": "",
        "status": "running", "claim_credential_id": 1})


def test_probe_status_stamps_origin_and_schedules_attribution(monkeypatch):
    conn = _sandbox_db()

    class _FakeDb:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    monkeypatch.setattr(runtime_routes, "db", _FakeDb())
    monkeypatch.setattr(runtime_routes, "db_lock", contextlib.nullcontext())
    scheduled = []
    monkeypatch.setattr(runtime_routes, "_schedule_probe_origin_fill",
                        lambda *a: scheduled.append(a))
    _patch_probe_job(monkeypatch, provider_id="prov-uuid", template_ref="tpl-test")
    monkeypatch.setattr(runtime_routes, "_credential_provider_ids",
                        lambda cred: {"prov-uuid"})

    cred = runtime_routes.CredentialContext(
        id=1, scope="global", owner_name="", owner_id="", repo_key="")
    body = runtime_routes.SandboxStatusBody(
        sandbox_id="sbx-1", state="creating", provider="devbox",
        provider_id="prov-uuid",
        # [P1 2026-12-19] probe 回填必须带平台模板引用；缺模板会记 setup_failed，
        # 模板语义由 test_cleanup_p0_template_provenance 覆盖，本测试只验证归属派生。
        template_id="tpl-test")
    out = runtime_routes.runtime_probe_job_sandbox_status("job-1", body, cred)
    assert out == {"status": "ok", "applied": True, "state": "creating"}

    row = conn.execute(
        "SELECT origin_kind, origin_job_id, task_id, created_by "
        "FROM grape_t_cloud_sandboxes WHERE sandbox_id='sbx-1'").fetchone()
    # Worker 不报 origin_kind；服务端从 job 派生归属，台账不再写假 task_id。
    assert row == ("probe", "job-1", "", 0)
    assert scheduled == [("job-1", "sbx-1", "prov-uuid")], \
        "台账提交后必须触发一次异步归属补写"


def test_endpoint_advances_existing_live_row(monkeypatch):
    """回归：``state IN (...)`` 绑定参数错位会让 UPDATE 永不命中（MySQL 还报 1292）。

    错位现场：``... sandbox_id, gen, gen, gen, state) + live_states`` 与 SQL 里
    ``sandbox_id / IN(?,?) / (?=0 ...)`` 的占位顺序不一致，``state`` 被拿去和
    ``generation`` 比较，二次上报（creating→running）永远更新不到台账。
    """
    conn = _sandbox_db()

    class _FakeDb:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    monkeypatch.setattr(runtime_routes, "db", _FakeDb())
    monkeypatch.setattr(runtime_routes, "db_lock", contextlib.nullcontext())
    monkeypatch.setattr(runtime_routes, "_credential_provider_ids", lambda cred: {"1"})
    conn.execute(
        "INSERT INTO grape_t_cloud_sandboxes (id, sandbox_id, state, task_id, provider_id) "
        "VALUES ('row1', 's1', 'creating', 't1', '1')")

    cred = runtime_routes.CredentialContext(
        id=1, scope="global", owner_name="", owner_id="", repo_key="")
    body = runtime_routes.SandboxStatusBody(
        issue_id=4443, repo_key="r", sandbox_id="s1", state="running",
        provider="devbox", provider_id=1, agent_installed=1)

    out = runtime_routes.runtime_sandbox_status("t1", body, cred)
    assert out == {"status": "ok", "applied": True, "state": "running"}
    row = conn.execute(
        "SELECT state, agent_installed FROM grape_t_cloud_sandboxes "
        "WHERE sandbox_id='s1'").fetchone()
    assert row == ("running", 1)


@pytest.fixture(autouse=True)
def _task_owner_rows(monkeypatch):
    """P0-1 后任务访问走真实 runtime 库；本文件测状态机/契约，用最小归属桩。"""
    import src.domains.runtime.routes.runtime as _rr
    monkeypatch.setattr(_rr, "_get_task_row", lambda tid: (1, ""))


# ---------------------------------------------------------------------------
# 5. Issue #7484：live 行续租补写 provider_id
# ---------------------------------------------------------------------------

def _patch_sandbox_db(monkeypatch):
    conn = _sandbox_db()

    class _FakeDb:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    monkeypatch.setattr(runtime_routes, "db", _FakeDb())
    monkeypatch.setattr(runtime_routes, "db_lock", contextlib.nullcontext())
    return conn


def _cred():
    return runtime_routes.CredentialContext(
        id=1, scope="global", owner_name="", owner_id="", repo_key="")


def test_live_update_backfills_empty_provider_id(monkeypatch):
    """首报漏 provider_id 时，后续续租把它补上；已知值不被空上报抹掉。"""
    # 合并后状态上报强制 provider 作用域（sandbox_control 契约）；单库测试拓扑
    # 没有 mgmt DSN，作用域读会 503——本用例只验证 #7484 归属回填。
    monkeypatch.setattr(runtime_routes, "_credential_provider_ids",
                        lambda cred: {"prov-7484"})
    conn = _patch_sandbox_db(monkeypatch)
    conn.execute(
        "INSERT INTO grape_t_cloud_sandboxes (id, sandbox_id, state, task_id, provider_id) "
        "VALUES ('row1', 's1', 'running', 't1', '')")

    body = runtime_routes.SandboxStatusBody(
        issue_id="4443", repo_key="r", sandbox_id="s1", state="running",
        provider="devbox-demo", provider_id="prov-7484")
    runtime_routes.runtime_sandbox_status("t1", body, _cred())
    row = conn.execute(
        "SELECT provider_id FROM grape_t_cloud_sandboxes WHERE sandbox_id='s1'").fetchone()
    assert row == ("prov-7484",)

    body = runtime_routes.SandboxStatusBody(
        issue_id="4443", repo_key="r", sandbox_id="s1", state="running",
        provider="devbox-demo", provider_id="")
    runtime_routes.runtime_sandbox_status("t1", body, _cred())
    row = conn.execute(
        "SELECT provider_id FROM grape_t_cloud_sandboxes WHERE sandbox_id='s1'").fetchone()
    assert row == ("prov-7484",), "空上报不得清除已写入的 provider_id"
