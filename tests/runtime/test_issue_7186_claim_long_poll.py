"""Issue #7186：claim 长轮询 + 云沙箱工作区复用 + 队列阻塞消费。

守卫三条（Spec R4）：
- R1：空转窗口内的 claim 请求数不超过上限（退避排程），wait_seconds 缺省 0 兼容旧 worker；
- R2：同一 repo 第二次进入不再触发 clone，只走 shallow fetch 增量；
- R3：队列消费路径不再 50ms sleep 忙轮询。
"""
import asyncio
import os
import subprocess

import src.domains.runtime.agents.executor as executor_mod
import src.domains.runtime.routes.runtime as rt
from src.domains.runtime.engine import agent as agent_mod
from src.domains.runtime.engine.client import RuntimeClient
from src.domains.runtime.agents.sandbox.backends import devbox as devbox_mod
from src.domains.runtime.agents.sandbox.backends.devbox import DevBoxSandbox


# ---------------------------------------------------------------------------
# R1 · 服务端 hold 语义
# ---------------------------------------------------------------------------

def test_wait_seconds_default_is_zero_and_clamped(monkeypatch):
    assert rt._claim_wait_seconds(None) == 0.0
    assert rt._claim_wait_seconds(rt.RuntimeClaimBody()) == 0.0
    assert rt._claim_wait_seconds(rt.RuntimeClaimBody(wait_seconds=999)) == \
        rt.RUNTIME_CLAIM_MAX_WAIT_SECONDS
    assert rt._claim_wait_seconds(rt.RuntimeClaimBody(wait_seconds=-5)) == 0.0


def test_hold_returns_empty_after_deadline(monkeypatch):
    monkeypatch.setattr(rt, "RUNTIME_CLAIM_HOLD_RECHECK_SECONDS", 0.01)
    calls = []

    async def _empty():
        calls.append(1)
        return {"task": None, "scan_request": False}

    async def _run():
        return await rt._claim_with_hold(_empty, 0.05)

    resp = asyncio.run(_run())
    assert resp == {"task": None, "scan_request": False}
    assert len(calls) >= 2, "hold 窗口内必须重试领取"


def test_hold_returns_task_immediately(monkeypatch):
    monkeypatch.setattr(rt, "RUNTIME_CLAIM_HOLD_RECHECK_SECONDS", 0.01)
    calls = []

    async def _task():
        calls.append(1)
        return {"task": {"id": "t1"}, "scan_request": False}

    async def _run():
        return await rt._claim_with_hold(_task, 30.0)

    resp = asyncio.run(_run())
    assert resp["task"]["id"] == "t1"
    assert len(calls) == 1, "有任务必须立即返回，不等待 hold 到期"


def test_hold_picks_up_task_arriving_during_window(monkeypatch):
    monkeypatch.setattr(rt, "RUNTIME_CLAIM_HOLD_RECHECK_SECONDS", 0.01)
    calls = []

    async def _late():
        calls.append(1)
        if len(calls) < 3:
            return {"task": None, "scan_request": False}
        return {"task": {"id": "late"}, "scan_request": False}

    async def _run():
        return await rt._claim_with_hold(_late, 1.0)

    resp = asyncio.run(_run())
    assert resp["task"]["id"] == "late"
    assert len(calls) == 3


def test_wait_seconds_zero_short_circuits_hold():
    calls = []

    async def _once():
        calls.append(1)
        return {"task": None, "scan_request": False}

    async def _run():
        return await rt._claim_with_hold(_once, 0)

    asyncio.run(_run())
    assert len(calls) == 1, "wait_seconds=0 必须与旧 worker 一样只查一次"


# ---------------------------------------------------------------------------
# R1 · 客户端透传 + 超时对齐 + 空转退避守卫
# ---------------------------------------------------------------------------

class _CaptureClient(RuntimeClient):
    def __init__(self):
        super().__init__("http://example.invalid", "tok")
        self.calls = []

    async def _request(self, method, path, body=None, **kwargs):
        self.calls.append((path, body, kwargs))
        return None


def test_client_passes_wait_seconds_and_aligns_timeout():
    client = _CaptureClient()

    asyncio.run(client._claim_v1(7, wait_seconds=30))
    path, body, kwargs = client.calls[-1]
    assert body["wait_seconds"] == 30
    assert kwargs["request_timeout"] == 40.0, "请求超时必须为 hold+10s"

    asyncio.run(client._claim_v1(7))
    _, body, kwargs = client.calls[-1]
    assert body["wait_seconds"] == 0
    assert kwargs["request_timeout"] is None


def test_idle_backoff_bounds_claims_per_minute():
    poll = 3.0
    backoff = poll
    elapsed = 0.0
    requests = 0
    while elapsed < 60.0:
        requests += 1
        backoff = agent_mod._next_claim_idle_backoff(backoff, poll)
        elapsed += backoff
    assert requests <= 6, f"60s 内空转 claim 请求 {requests} 次，未达到下降 10 倍"


def test_claim_wait_seconds_env_default(monkeypatch):
    monkeypatch.delenv("RUNTIME_CLAIM_WAIT_SECONDS", raising=False)
    assert agent_mod._claim_wait_seconds_env() == 30.0
    monkeypatch.setenv("RUNTIME_CLAIM_WAIT_SECONDS", "0")
    assert agent_mod._claim_wait_seconds_env() == 0.0


# ---------------------------------------------------------------------------
# R2 · 工作区复用：首任务 clone，次任务 only shallow fetch
# ---------------------------------------------------------------------------

class _Files:
    def write(self, path, content):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)


class _Sandbox:
    files = _Files()


class _LocalRepoBox(DevBoxSandbox):
    def __init__(self, repo_url, repo_dir, home, branch="main"):
        self._sandbox = _Sandbox()
        self._sandbox_id = "sid-7186"
        self._repo_url = repo_url
        self._bot_token = "local-token"
        self._work_branch = branch
        self._clone_username = "bot"
        self._REPO_DIR = str(repo_dir)
        self._home = str(home)
        self.commands = []

    def run_cmd(self, cmd, timeout=60, envs=None):
        self.commands.append(cmd)
        env = dict(os.environ)
        env["HOME"] = self._home
        proc = subprocess.run(["/bin/sh", "-c", cmd], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, timeout=timeout)
        return proc.returncode, proc.stdout.decode("utf-8", "replace")


def _git(cwd, *args):
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "t"
    env["GIT_AUTHOR_EMAIL"] = "t@example.com"
    env["GIT_COMMITTER_NAME"] = "t"
    env["GIT_COMMITTER_EMAIL"] = "t@example.com"
    subprocess.run(["git", *args], cwd=cwd, check=True, env=env,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _seed_bare_repo(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q", "-b", "main")
    (src / "README.md").write_text("first\n", encoding="utf-8")
    _git(src, "add", "README.md")
    _git(src, "commit", "-q", "-m", "first")
    bare = tmp_path / "repo.git"
    _git(tmp_path, "clone", "-q", "--bare", str(src), str(bare))
    return bare


def test_second_task_fetches_instead_of_cloning(tmp_path):
    bare = _seed_bare_repo(tmp_path)
    box = _LocalRepoBox(str(bare), tmp_path / "work" / "repo", tmp_path / "home")

    box._clone_repo()
    assert os.path.isdir(os.path.join(box._REPO_DIR, ".git"))
    assert any(" git clone --depth 1 " in c for c in box.commands)

    box.commands.clear()
    box._clone_repo()
    assert any(" fetch --depth 1 --prune " in c for c in box.commands), box.commands
    assert not any(" git clone " in c for c in box.commands), "第二次任务不应再 clone"


def test_repo_clone_lock_is_stable_per_key():
    a = devbox_mod._repo_clone_lock("gitcode:o/r")
    b = devbox_mod._repo_clone_lock("gitcode:o/r")
    c = devbox_mod._repo_clone_lock("gitcode:o/other")
    assert a is b
    assert a is not c


# ---------------------------------------------------------------------------
# R3 · 队列阻塞消费，无 sleep 忙轮询
# ---------------------------------------------------------------------------

def test_dispatch_async_uses_blocking_get(monkeypatch):
    def _fake_dispatch(*args, **kwargs):
        yield ("text", "a")
        yield ("done", {"exit_code": 0, "text": "ok"})

    monkeypatch.setattr(executor_mod, "dispatch_execution", _fake_dispatch)

    async def _run():
        events = []
        async for evt in executor_mod.dispatch_execution_async(
                object(), object(), "prompt", "/tmp", {}):
            events.append(evt)
        return events

    events = asyncio.run(_run())
    assert events == [("text", "a"), ("done", {"exit_code": 0, "text": "ok"})]

    import inspect
    source = inspect.getsource(executor_mod.dispatch_execution_async)
    assert "asyncio.sleep(0.05)" not in source
    assert "get_nowait" not in source