"""Issue #516 M2：worker 侧超时自动重试（_wrap attempts 循环）集成测试。

通过 _run_loop（_test_execute=None + monkeypatch _execute_task）驱动真实 _wrap 路径：
- 超时 → kill 引擎 → 退避 → 重试（task 带 _grape_resume_attempt 标记）→ 续跑成功不 fail
- 重试耗尽仍超时 → fail 消息保留 "timed out after" 签名（M3 观测依赖）+ attempts 数
- 重试次数可配置禁用（RUNTIME_TASK_TIMEOUT_RETRIES=0 → 仅 1 次尝试）
- 超时上限从 task env_extra 解析（M1 配置化在执行层的接入验证）
"""
import asyncio
import json
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import agent as agent_mod


@pytest.fixture(autouse=True)
def _fast_knobs(monkeypatch):
    monkeypatch.setenv("RUNTIME_TASK_TIMEOUT_RETRY_BACKOFF", "0.01")
    # Issue #5471（QA Judgment）：清空看门狗总预算/进度轮询/静默相关进程 env，
    # 避免 QA 任务注入值改变本文件的超时策略（任务级 env 仍由用例自行设置）。
    for _env_key in (
        "RUNTIME_TASK_TIMEOUT", "RUNTIME_TASK_TIMEOUT_RETRIES",
        "GRAPE_TASK_TIMEOUT_CONFIG", "RUNTIME_TIMEOUT_TIER",
        "RUNTIME_TASK_TOTAL_BUDGET", "RUNTIME_TOTAL_BUDGET",
        "RUNTIME_PROGRESS_POLL_INTERVAL", "AGENT_SILENT_WINDOW",
        "RUNTIME_HEARTBEAT_INTERVAL", "RUNTIME_STALE_WINDOW",
    ):
        monkeypatch.delenv(_env_key, raising=False)
    monkeypatch.setattr(agent_mod, "_kill_stale_engine", lambda *a, **k: None)
    yield


class FakeClient:
    def __init__(self, task_dicts):
        self.queue = list(task_dicts)
        self.completed = []
        self.failed = []
        self.requeued = []

    async def claim(self, rid, **kwargs):
        if self.queue:
            return {"task": self.queue.pop(0), "scan_request": False}
        return None

    async def get_tags(self, rid):
        return []

    async def claim_by_tag(self, rid, tag, **kwargs):
        return None

    async def heartbeat(self, runtime_ids, **kwargs):
        return {"status": "ok"}

    def heartbeat_offline(self, threshold=0):
        return False

    async def reset_session(self):
        pass

    async def task_start(self, task_id):
        return {"status": "running"}

    async def complete(self, task_id, text, exit_code=0, **kw):
        self.completed.append((task_id, text, exit_code))
        return {"status": "ok"}

    async def fail(self, task_id, reason, **kw):
        self.failed.append((task_id, reason))
        return {"status": "ok"}

    async def requeue(self, task_id, **kwargs):
        self.requeued.append(task_id)

    async def get_task_state(self, task_id):
        return ""


def _task(timeout="0.05", retries="1"):
    return {
        "id": "t-retry-1",
        "issue_session_id": "isess-retry",
        "agent_session_id": "asess-retry",
        "agent_type": "coding",
        "repo_key": "gitcode:test/retry",
        "skill": "coding-cli-1",
        "prompt": "p",
        "cwd": os.getcwd(),
        "env_extra": json.dumps({"RUNTIME_TASK_TIMEOUT": timeout,
                                 "RUNTIME_TASK_TIMEOUT_RETRIES": retries}),
    }


def _drive(client):
    async def _run():
        await agent_mod._run_loop(client, [4], poll_interval=0.001,
                                  heartbeat_interval=999, max_concurrent=20)

    try:
        asyncio.run(asyncio.wait_for(_run(), timeout=1.5))
    except asyncio.TimeoutError:
        pass


def test_timeout_retry_succeeds_no_fail(monkeypatch):
    """第 1 次尝试超时 → 第 2 次带续跑标记重试 → 成功 complete，不 fail。"""
    calls = []

    async def _fake_execute(client, task, engine_name=""):
        calls.append(task.get("_grape_resume_attempt") or 0)
        if len(calls) == 1:
            await asyncio.sleep(2)  # > 0.05s 超时
        return {"exit_code": 0, "text": "done after retry"}

    monkeypatch.setattr(agent_mod, "_execute_task", _fake_execute)
    client = FakeClient([_task()])
    _drive(client)
    assert calls == [0, 2], "第 2 次尝试应带 _grape_resume_attempt=2 续跑标记"
    assert client.completed and client.completed[0][1] == "done after retry"
    assert client.failed == []


def test_timeout_exhausted_fails_with_signature(monkeypatch):
    """重试耗尽仍超时 → fail，消息保留 timed out after 签名并带尝试数。"""
    attempts = []

    async def _fake_execute(client, task, engine_name=""):
        attempts.append(1)
        await asyncio.sleep(2)

    monkeypatch.setattr(agent_mod, "_execute_task", _fake_execute)
    client = FakeClient([_task(retries="1")])
    _drive(client)
    assert len(attempts) == 2, "默认重试 1 次 → 共 2 次尝试"
    assert client.completed == []
    assert len(client.failed) == 1
    tid, reason = client.failed[0]
    assert "task timed out after" in reason
    assert "attempts: 2" in reason


def test_budget_exhausted_skips_retry(monkeypatch):
    """Issue #5471：首轮耗尽总预算后不再发起新一轮 attempt（不白等退避）。"""
    attempts = []

    async def _fake_execute(client, task, engine_name=""):
        attempts.append(1)
        await asyncio.sleep(2)

    monkeypatch.setattr(agent_mod, "_execute_task", _fake_execute)
    t = _task(retries="1")
    t["env_extra"] = json.dumps({
        "RUNTIME_TASK_TIMEOUT": "0.05",
        "RUNTIME_TASK_TIMEOUT_RETRIES": "1",
        "RUNTIME_TASK_TOTAL_BUDGET": "0.05",
    })
    client = FakeClient([t])
    _drive(client)
    assert len(attempts) == 1, "总预算已耗尽 → 不得再起第 2 次尝试"
    assert len(client.failed) == 1
    assert "task timed out after" in client.failed[0][1]


def test_retry_disabled_single_attempt(monkeypatch):
    attempts = []

    async def _fake_execute(client, task, engine_name=""):
        attempts.append(1)
        await asyncio.sleep(2)

    monkeypatch.setattr(agent_mod, "_execute_task", _fake_execute)
    client = FakeClient([_task(retries="0")])
    _drive(client)
    assert len(attempts) == 1, "RUNTIME_TASK_TIMEOUT_RETRIES=0 → 不重试"
    assert len(client.failed) == 1


def test_no_timeout_single_attempt(monkeypatch):
    """未超时（正常完成/正常 _error）→ 不重试。"""
    attempts = []

    async def _fake_execute(client, task, engine_name=""):
        attempts.append(1)
        return {"_error": "dependency missing"}

    monkeypatch.setattr(agent_mod, "_execute_task", _fake_execute)
    client = FakeClient([_task()])
    _drive(client)
    assert len(attempts) == 1
    assert client.failed and "dependency missing" in client.failed[0][1]


def test_coding_default_timeout_resolved_in_wrap(monkeypatch):
    """Issue #5165 + Task-Timeout 文档口径：无显式 env 的 coding 任务超时按 max 档派生（7200）。

    文档规定 coding=7200、其余 agent=3600；档位统一由 timeout_policy 派生，
    避免归因（tier=max）与真实执行值分叉。Issue #5471：看门狗改为分段等待
    _await_exec_with_progress，这里断言传入它的基础预算（task_timeout）仍为档位解析值。
    """
    resolved = []
    orig_await = agent_mod._await_exec_with_progress

    async def _spy_await(coro, *, task_id, task_timeout, policy, **kw):
        resolved.append(task_timeout)
        return await orig_await(coro, task_id=task_id,
                                task_timeout=task_timeout, policy=policy, **kw)

    async def _fake_execute(client, task, engine_name=""):
        return {"exit_code": 0, "text": "ok"}

    monkeypatch.setattr(agent_mod, "_execute_task", _fake_execute)
    monkeypatch.setattr(agent_mod, "_await_exec_with_progress", _spy_await)
    t = _task()
    t["env_extra"] = "{}"  # coding → 档位 max → 7200
    # 清除可能污染档位/超时/总预算/进度轮询的进程 env，验证纯档位派生
    # （QA 注入 RUNTIME_TIMEOUT_TIER/RUNTIME_TASK_TIMEOUT/RUNTIME_TASK_TOTAL_BUDGET/
    #  RUNTIME_TOTAL_BUDGET/RUNTIME_PROGRESS_POLL_INTERVAL/AGENT_SILENT_WINDOW 时
    #  不得改变看门狗策略）。
    for _env_key in (
        "RUNTIME_TIMEOUT_TIER", "RUNTIME_TASK_TIMEOUT",
        "RUNTIME_TASK_TOTAL_BUDGET", "RUNTIME_TOTAL_BUDGET",
        "RUNTIME_PROGRESS_POLL_INTERVAL", "AGENT_SILENT_WINDOW",
        "RUNTIME_HEARTBEAT_INTERVAL", "RUNTIME_STALE_WINDOW",
    ):
        monkeypatch.delenv(_env_key, raising=False)
    client = FakeClient([t])
    _drive(client)
    assert resolved and 7200.0 in resolved, f"coding 档位超时应解析为 7200，实际 {resolved}"


def test_cloud_execute_fn_uses_progress_watchdog(monkeypatch):
    """Issue #5471：cloud_worker 注入的 _execute_fn 也经进度感知看门狗，
    超时终态带 phase/timeout_reason（此前直接 await，绕过了新看门狗）。"""
    async def _fake_cloud_execute(client, task, engine_name=""):
        await asyncio.sleep(2)
        return {"exit_code": 0, "text": "ok"}

    t = _task(timeout="0.05", retries="0")
    t["id"] = "t-cloud-5471"
    t["env_extra"] = json.dumps({
        "RUNTIME_TASK_TIMEOUT": "0.05",
        "RUNTIME_TASK_TIMEOUT_RETRIES": "0",
        "RUNTIME_TASK_TOTAL_BUDGET": "0.2",
        "AGENT_SILENT_WINDOW": "0.02",
        "RUNTIME_PROGRESS_POLL_INTERVAL": "0.005",
    })
    client = FakeClient([t])

    async def _run():
        await agent_mod._run_loop(
            client, [4], poll_interval=0.001, heartbeat_interval=999,
            max_concurrent=20, _execute_fn=_fake_cloud_execute)

    try:
        asyncio.run(asyncio.wait_for(_run(), timeout=1.5))
    except asyncio.TimeoutError:
        pass
    assert client.completed == []
    assert len(client.failed) == 1
    reason = client.failed[0][1]
    assert "task timed out after" in reason
    assert "phase=" in reason
    assert "timeout_reason=" in reason


def test_cloud_execute_fn_progress_continue_completes(monkeypatch):
    """Issue #5471：云路径有持续进度时越过基础预算续跑，正常返回 → completed。

    对应 QA Judgment：此前云路径只覆盖 silent_timeout，未覆盖「持续进度续跑 +
    正常返回 completed」。fake 内按轮询间隔登记 checkpoint 活动（同 cloud_worker
    record_activity 口径），验证外层不会在 task_timeout 处误杀。
    """
    from src.domains.runtime.engine import checkpoint as ckpt_mod

    async def _fake_cloud_execute(client, task, engine_name=""):
        tid = task.get("id")
        for _ in range(12):
            ckpt_mod.record_activity(tid, phase="tool_use")
            await asyncio.sleep(0.02)
        return {"exit_code": 0, "text": "cloud ok"}

    t = _task(timeout="0.15", retries="0")
    t["id"] = "t-cloud-5471-progress"
    t["env_extra"] = json.dumps({
        "RUNTIME_TASK_TIMEOUT": "0.15",
        "RUNTIME_TASK_TIMEOUT_RETRIES": "0",
        "RUNTIME_TASK_TOTAL_BUDGET": "2",
        "AGENT_SILENT_WINDOW": "0.12",
        "RUNTIME_PROGRESS_POLL_INTERVAL": "0.01",
    })
    client = FakeClient([t])

    async def _run():
        await agent_mod._run_loop(
            client, [4], poll_interval=0.001, heartbeat_interval=999,
            max_concurrent=20, _execute_fn=_fake_cloud_execute)

    try:
        asyncio.run(asyncio.wait_for(_run(), timeout=1.0))
    except asyncio.TimeoutError:
        pass
    finally:
        ckpt_mod.clear_activity("t-cloud-5471-progress")
    assert client.failed == [], f"持续进度不应判超时，failed={client.failed}"
    assert len(client.completed) == 1
    assert client.completed[0][0] == "t-cloud-5471-progress"
