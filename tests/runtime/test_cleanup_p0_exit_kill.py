"""P0 回归：云沙箱正常退出必须收敛台账，不得再留下永久 running 行。

并入 cleanup_p0_killed_terminal：killed 是权威终态，低代次不得回退，缺行不报 applied。"""
from src.domains.runtime.agents.sandbox.backends.cloud_base import CloudSandboxBase

# 合并导入（来自并入的同族测试文件）
import contextlib

import sqlite3

from src.domains.runtime.routes import runtime as rt

import pytest



class _FakeSandbox(CloudSandboxBase):
    def __init__(self, *, ok=True, reporter=None, kill_raises=False, cleanup_raises=False):
        super().__init__(issue_id="t_exit", repo_key="", provider_name="fake",
                         state_reporter=reporter)
        self.ok = ok
        self.kill_raises = kill_raises
        self.cleanup_raises = cleanup_raises
        self.do_kill_calls = 0
        self.cleanup_calls = 0
        self.order: list[str] = []

    def _do_kill(self) -> bool:
        self.do_kill_calls += 1
        self.order.append("kill")
        if self.kill_raises:
            raise RuntimeError("kill boom")
        return self.ok

    def cleanup(self) -> None:
        self.cleanup_calls += 1
        self.order.append("cleanup")
        if self.cleanup_raises:
            raise RuntimeError("cleanup boom")


def _recorder():
    states: list[str] = []

    def rep(**kw):
        states.append(kw.get("state"))
        return {"skipped": False}

    return states, rep


def test_exit_success_kills_reports_killed_and_cleans_up():
    states, rep = _recorder()
    sb = _FakeSandbox(ok=True, reporter=rep)
    sb._sandbox_id = "sid-1"

    sb.__exit__(None, None, None)

    assert sb.do_kill_calls == 1
    assert sb.cleanup_calls == 1
    assert sb.order == ["kill", "cleanup"], "必须先 kill 再 cleanup（cleanup 会清 _sandbox）"
    assert states[-1] == "killed"
    assert "running" not in states
    assert sb._killed is True


def test_exit_kill_failure_reports_kill_failed_never_running():
    states, rep = _recorder()
    sb = _FakeSandbox(ok=False, reporter=rep)
    sb._sandbox_id = "sid-2"

    sb.__exit__(None, None, None)

    assert sb.do_kill_calls == 1
    assert sb.cleanup_calls == 1
    assert states[-1] == "kill_failed"
    assert "running" not in states, "kill 失败不得伪装 running"
    assert sb._killed is False


def test_exit_kill_exception_reports_kill_failed_and_still_cleans_up():
    states, rep = _recorder()
    sb = _FakeSandbox(kill_raises=True, reporter=rep)
    sb._sandbox_id = "sid-2b"

    sb.__exit__(None, None, None)  # 不得抛出

    assert states[-1] == "kill_failed"
    assert "running" not in states
    assert sb.cleanup_calls == 1


def test_exit_already_killed_does_not_double_kill():
    states, rep = _recorder()
    sb = _FakeSandbox(ok=True, reporter=rep)
    sb._sandbox_id = "sid-3"
    sb._killed = True

    sb.__exit__(None, None, None)

    assert sb.do_kill_calls == 0, "已 killed 不得重复打平台（404 会被误判成失败）"
    assert sb.cleanup_calls == 1
    assert states == []


def test_exit_without_sandbox_id_does_not_kill():
    states, rep = _recorder()
    sb = _FakeSandbox(ok=True, reporter=rep)
    sb._sandbox_id = None

    sb.__exit__(None, None, None)

    assert sb.do_kill_calls == 0
    assert sb.cleanup_calls == 1
    assert states == []


def test_exit_cleanup_exception_is_isolated():
    states, rep = _recorder()
    sb = _FakeSandbox(ok=True, reporter=rep, cleanup_raises=True)
    sb._sandbox_id = "sid-4"

    sb.__exit__(None, None, None)  # cleanup 异常不得外泄

    assert sb.do_kill_calls == 1
    assert sb.cleanup_calls == 1
    assert states[-1] == "killed", "cleanup 异常掩盖了任务结果"


def test_exit_returns_none_so_task_exception_propagates():
    """__exit__ 返回 None：主体异常继续上抛，不被收尾逻辑吞掉。"""
    _states, rep = _recorder()
    sb = _FakeSandbox(ok=True, reporter=rep)
    sb._sandbox_id = "sid-5"
    assert sb.__exit__(ValueError, ValueError("boom"), None) is None


def test_explicit_kill_failure_keeps_p2_6_running_report():
    """显式 kill（非退出路径）保留 P2-6：失败报 running 交 idle reaper。"""
    states, rep = _recorder()
    sb = _FakeSandbox(ok=False, reporter=rep)
    sb._sandbox_id = "sid-6"

    assert sb.kill() is False
    assert states == ["running"], "显式 kill 失败仍须报 running（idle reaper 依赖）"


def test_kill_is_idempotent_after_success():
    states, rep = _recorder()
    sb = _FakeSandbox(ok=True, reporter=rep)
    sb._sandbox_id = "sid-7"

    assert sb.kill() is True
    assert sb.kill() is True
    assert sb.do_kill_calls == 1, "成功后的重复 kill 不得再打平台"
    assert states == ["killed"]


def test_cube_cleanup_close_only_is_safe_because_exit_kills():
    """Cube cleanup 保持「只 close」可接受，但前提是 __exit__ 已先 kill。"""
    from src.domains.runtime.agents.sandbox.backends.cubesandbox import CubeSandboxInstance

    calls: list[str] = []
    states: list[str] = []

    class _SdkHandle:
        def kill(self):
            calls.append("sdk.kill")

        def close(self):
            calls.append("sdk.close")

    def rep(**kw):
        states.append(kw.get("state"))
        return {"skipped": False}

    inst = CubeSandboxInstance(issue_id="t_cube", repo_key="", user_id=0,
                               config={"name": "cubesandbox", "provider_id": 0},
                               state_reporter=rep)
    inst._sandbox = _SdkHandle()
    inst._sandbox_id = "cube-sid-1"

    inst.__exit__(None, None, None)

    assert calls == ["sdk.kill", "sdk.close"], f"Cube 退出顺序必须 kill→close，实际 {calls}"
    assert states[-1] == "killed"
    assert inst._sandbox is None


# ----------------------------------------------------------------------------
# 合并自 tests/runtime/test_cleanup_p0_killed_terminal.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

def _db(state="running", generation=3, desired="creating", worker="credential:1"):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE grape_t_cloud_sandboxes (id TEXT, issue_id TEXT, repo_key TEXT, "
        "sandbox_id TEXT, provider TEXT, provider_id TEXT, state TEXT, created_at TEXT, "
        "last_refresh_at TEXT, agent_installed INTEGER, task_id TEXT, created_by INTEGER, "
        "template_id TEXT, template_name TEXT, engine_type TEXT, last_error TEXT, "
        "desired_state TEXT, observed_at TEXT, worker_id TEXT, generation INTEGER DEFAULT 0, "
        "origin_kind TEXT, origin_job_id TEXT, "
        "UNIQUE(sandbox_id))")
    conn.execute(
        "INSERT INTO grape_t_cloud_sandboxes "
        "(id, sandbox_id, state, desired_state, generation, worker_id, task_id, last_refresh_at) "
        "VALUES ('row1', 's1', ?, ?, ?, ?, 't1', '2026-12-18T08:00:00+00:00')",
        (state, desired, generation, worker))
    conn.commit()
    return conn


def _wire(monkeypatch, conn):
    class _FakeDb:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    monkeypatch.setattr(rt, "db", _FakeDb())
    monkeypatch.setattr(rt, "db_lock", contextlib.nullcontext())
    # 授权前置：这组用例覆盖台账状态机；凭据 1 绑定 provider 1（绑定表读取不在本用例范围）。
    monkeypatch.setattr(rt, "_credential_provider_ids", lambda cred: {"1"})


def _cred():
    return rt.CredentialContext(id=1, scope="global", owner_name="", owner_id="",
                                repo_key="")


def _killed(sid="s1", generation=2, desired="killed"):
    return rt.SandboxStatusBody(
        issue_id=4443, repo_key="r", sandbox_id=sid, state="killed",
        provider="cubesandbox", provider_id=1, generation=generation,
        desired_state=desired)


def _row(conn):
    return conn.execute(
        "SELECT state, desired_state, worker_id, generation "
        "FROM grape_t_cloud_sandboxes WHERE sandbox_id='s1'").fetchone()


def test_killed_wins_over_lower_generation_on_live_row(monkeypatch):
    """worker gen=2 < 台账 gen=3：live 行仍必须落 killed（terminal 权威）。"""
    conn = _db(state="running", generation=3)
    _wire(monkeypatch, conn)
    events = []
    monkeypatch.setattr(rt, "_record_lifecycle_event_safely",
                        lambda *a, **k: events.append(a[1].state))

    out = rt.runtime_sandbox_status("t1", _killed(generation=2), _cred())

    assert out["applied"] is True
    assert out["state"] == "killed"
    assert _row(conn)[:2] == ("killed", "killed")
    assert events == ["killed"]


def test_killed_is_idempotent_and_does_not_duplicate_events(monkeypatch):
    conn = _db(state="running", generation=3)
    _wire(monkeypatch, conn)
    events = []
    monkeypatch.setattr(rt, "_record_lifecycle_event_safely",
                        lambda *a, **k: events.append(a[1].state))

    first = rt.runtime_sandbox_status("t1", _killed(generation=2), _cred())
    second = rt.runtime_sandbox_status("t1", _killed(generation=2), _cred())

    assert first["applied"] is True
    assert second["applied"] is False
    assert second.get("idempotent") is True
    assert second["state"] == "killed"
    assert _row(conn)[0] == "killed"
    assert events == ["killed"], "重复 killed 不得重复落生命周期事件"


def test_terminal_row_not_revived_by_lower_generation_running(monkeypatch):
    """terminal 不被低代次续租覆盖：killed 行收到 running（gen=0）保持 killed。"""
    conn = _db(state="killed", generation=5, desired="killed")
    _wire(monkeypatch, conn)
    monkeypatch.setattr(rt, "_record_lifecycle_event_safely", lambda *a, **k: None)

    body = rt.SandboxStatusBody(
        issue_id=4443, repo_key="r", sandbox_id="s1", state="running",
        provider="cubesandbox", provider_id=1, generation=0, agent_installed=1)
    out = rt.runtime_sandbox_status("t1", body, _cred())

    assert out["applied"] is False
    assert out["state"] == "killed"
    assert _row(conn)[:2] == ("killed", "killed")


def test_killed_on_missing_row_is_not_reported_as_applied(monkeypatch):
    """rowcount=0 且行缺失：applied=False（不静默冒充成功）。"""
    conn = _db()
    _wire(monkeypatch, conn)
    monkeypatch.setattr(rt, "_record_lifecycle_event_safely", lambda *a, **k: None)

    out = rt.runtime_sandbox_status("t1", _killed(sid="missing-id"), _cred())

    assert out["applied"] is False
    assert not out.get("idempotent")


def test_killed_generation_never_regresses(monkeypatch):
    """上报 gen=10 > 台账 3：generation 取 10；上报 gen=2 时单调 +1，不回退。"""
    conn = _db(state="running", generation=3)
    _wire(monkeypatch, conn)
    monkeypatch.setattr(rt, "_record_lifecycle_event_safely", lambda *a, **k: None)

    rt.runtime_sandbox_status("t1", _killed(generation=10), _cred())
    assert _row(conn)[0] == "killed"
    assert _row(conn)[3] >= 10

    conn2 = _db(state="running", generation=3)
    _wire(monkeypatch, conn2)
    rt.runtime_sandbox_status("t1", _killed(generation=2), _cred())
    assert _row(conn2)[0] == "killed"
    assert _row(conn2)[3] >= 3, "较小 generation 不得让代次回退"


@pytest.fixture(autouse=True)
def _task_owner_rows(monkeypatch):
    """P0-1 后任务访问走真实 runtime 库；本文件测状态机，用最小归属桩。"""
    import src.domains.runtime.routes.runtime as _rr
    monkeypatch.setattr(_rr, "_get_task_row", lambda tid: (1, ""))
