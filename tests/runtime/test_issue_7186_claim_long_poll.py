"""Issue #7186：claim 长轮询、云沙箱工作区复用、队列阻塞消费的行为守卫。

- R1：空转窗口内 claim 请求数受控，wait_seconds 缺省 0 兼容旧 worker；
- R2：同一 repo 增量 fetch 更新既有工作区，origin 不符时重建，未推送提交保留；
- R3：队列消费走事件循环直连，取消即传播。
"""
import asyncio
import gc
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


def _idle_claims_in_cold_window(round_seconds, poll=3.0, window=60.0):
    """模拟空转：每轮消耗 round_seconds，再补睡到目标间隔。"""
    elapsed = 0.0
    requests = 0
    while elapsed < window:
        requests += 1
        interval = agent_mod._claim_idle_interval(False, poll)
        elapsed += max(round_seconds, interval)
    return requests


def test_idle_claims_in_cold_window_drop_tenfold():
    poll = 3.0
    baseline = 60.0 / poll
    # 两条路径都要满足：服务端 hold 生效（轮次阻塞 30s）与 hold 关闭/多引擎（轮次立即返回）。
    for round_seconds in (agent_mod.CLAIM_IDLE_BACKOFF_MAX_SECONDS, 0.0):
        requests = _idle_claims_in_cold_window(round_seconds, poll)
        assert baseline / requests >= 10.0, (
            f"round={round_seconds}s 时 60s 内空转 claim {requests} 次"
            f"（基线 {baseline:.0f}），下降未达 10 倍")


def test_claim_idle_interval_resets_after_work():
    assert agent_mod._claim_idle_interval(False, 3.0) == \
        agent_mod.CLAIM_IDLE_BACKOFF_MAX_SECONDS
    assert agent_mod._claim_idle_interval(True, 3.0) == 3.0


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


def _git_out(cwd, *args):
    proc = subprocess.run(["git", *args], cwd=cwd, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return proc.stdout.decode("utf-8", "replace").strip()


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


def test_second_task_updates_shallow_history(tmp_path):
    bare = _seed_bare_repo(tmp_path)
    box = _LocalRepoBox(str(bare), tmp_path / "work" / "repo", tmp_path / "home")
    box._clone_repo()
    with open(os.path.join(box._REPO_DIR, "README.md"), encoding="utf-8") as fh:
        assert fh.read() == "first\n"

    src = tmp_path / "src"
    (src / "README.md").write_text("second\n", encoding="utf-8")
    _git(src, "commit", "-q", "-am", "second")
    _git(src, "push", "-q", str(bare), "main")

    box.commands.clear()
    box._clone_repo()
    with open(os.path.join(box._REPO_DIR, "README.md"), encoding="utf-8") as fh:
        assert fh.read() == "second\n"
    assert any(" fetch --depth 1 --prune " in c for c in box.commands)
    assert not any(" git clone " in c for c in box.commands)


def test_dirty_workspace_is_kept_not_reset(tmp_path):
    bare = _seed_bare_repo(tmp_path)
    box = _LocalRepoBox(str(bare), tmp_path / "work" / "repo", tmp_path / "home")
    box._clone_repo()
    tracked = os.path.join(box._REPO_DIR, "README.md")
    (tmp_path / "src" / "README.md").write_text("remote\n", encoding="utf-8")
    _git(tmp_path / "src", "commit", "-q", "-am", "remote")
    _git(tmp_path / "src", "push", "-q", str(bare), "main")
    with open(tracked, "w", encoding="utf-8") as fh:
        fh.write("local work\n")

    box.commands.clear()
    box._clone_repo()
    with open(tracked, encoding="utf-8") as fh:
        assert fh.read() == "local work\n", "未提交改动必须保留"
    joined = "\n".join(box.commands)
    assert " reset --hard " not in joined
    assert "rm -rf " not in joined
    assert " fetch --depth 1 --prune " not in joined


def test_no_work_branch_keeps_workspace(tmp_path):
    bare = _seed_bare_repo(tmp_path)
    box = _LocalRepoBox(str(bare), tmp_path / "work" / "repo", tmp_path / "home")
    box._clone_repo()
    box._work_branch = ""

    box.commands.clear()
    box._clone_repo()
    assert os.path.isdir(os.path.join(box._REPO_DIR, ".git"))
    joined = "\n".join(box.commands)
    assert " fetch " not in joined, "无目标分支不得空 refspec fetch"
    assert " reset --hard " not in joined
    assert "rm -rf " not in joined


class _FailingFetchBox(_LocalRepoBox):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._failed_once = False

    def run_cmd(self, cmd, timeout=60, envs=None):
        if " fetch --depth 1 --prune " in cmd and not self._failed_once:
            self._failed_once = True
            self.commands.append(cmd)
            return 1, "fetch failed"
        return super().run_cmd(cmd, timeout=timeout, envs=envs)


def test_fetch_failure_falls_back_to_reclone(tmp_path):
    bare = _seed_bare_repo(tmp_path)
    box = _FailingFetchBox(str(bare), tmp_path / "work" / "repo", tmp_path / "home")
    box._clone_repo()
    box.commands.clear()
    box._clone_repo()
    joined = "\n".join(box.commands)
    assert " fetch --depth 1 --prune " in joined
    assert "rm -rf " in joined, "干净工作树 fetch 失败后才允许清理重建"
    assert " git clone --depth 1 " in joined


def test_workspace_origin_mismatch_rebuilds_clone(tmp_path):
    bare_a = _seed_bare_repo(tmp_path)
    box = _LocalRepoBox(str(bare_a), tmp_path / "work" / "repo", tmp_path / "home")
    box._clone_repo()

    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    (other / "README.md").write_text("other\n", encoding="utf-8")
    _git(other, "add", "README.md")
    _git(other, "commit", "-q", "-m", "other")
    bare_b = tmp_path / "other.git"
    _git(tmp_path, "clone", "-q", "--bare", str(other), str(bare_b))

    # 固定工作区被另一个 repo 复用：origin 仍指向 A，必须重建而不是增量拉旧仓库。
    box._repo_url = str(bare_b)
    box.commands.clear()
    box._clone_repo()
    joined = "\n".join(box.commands)
    assert "rm -rf " in joined, "origin 不符必须先清理旧工作区"
    assert any(" git clone --depth 1 " in c for c in box.commands), "origin 不符必须重建 clone"
    assert " fetch " not in joined, "origin 不符不得增量 fetch 旧仓库"
    with open(os.path.join(box._REPO_DIR, "README.md"), encoding="utf-8") as fh:
        assert fh.read() == "other\n"


def test_same_repo_clone_is_serialized():
    import threading
    import time

    box = _LocalRepoBox("/no/such/repo", "/no/such/dir", "/tmp")
    box.repo_key = "test-serial-7186"
    active = 0
    peak = 0
    counter_lock = threading.Lock()

    def _locked():
        nonlocal active, peak
        with counter_lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with counter_lock:
            active -= 1

    box._clone_repo_locked = _locked  # type: ignore[method-assign]
    threads = [threading.Thread(target=box._clone_repo) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak == 1, "同 repo 的 clone 必须串行"


def test_repo_clone_lock_is_stable_and_reclaimed():
    assert devbox_mod._repo_clone_lock("gitcode:o/r") is \
        devbox_mod._repo_clone_lock("gitcode:o/r"), "同一 repo_key 必须复用同一把锁"
    for i in range(1000):
        devbox_mod._repo_clone_lock(f"gitcode:o/r{i}")
    gc.collect()
    assert len(devbox_mod._REPO_CLONE_LOCKS) < 1000, "无引用的锁条目必须被回收"


def test_unpushed_local_commit_is_kept(tmp_path):
    bare = _seed_bare_repo(tmp_path)
    box = _LocalRepoBox(str(bare), tmp_path / "work" / "repo", tmp_path / "home")
    box._clone_repo()
    readme = os.path.join(box._REPO_DIR, "README.md")
    with open(readme, "w", encoding="utf-8") as fh:
        fh.write("local commit\n")
    _git(box._REPO_DIR, "commit", "-q", "-am", "local")
    local_head = _git_out(box._REPO_DIR, "rev-parse", "HEAD")

    src = tmp_path / "src"
    (src / "README.md").write_text("remote\n", encoding="utf-8")
    _git(src, "commit", "-q", "-am", "remote")
    _git(src, "push", "-q", str(bare), "main")

    box.commands.clear()
    box._clone_repo()
    assert _git_out(box._REPO_DIR, "rev-parse", "HEAD") == local_head, \
        "已提交未推送的本地提交必须保留"
    joined = "\n".join(box.commands)
    assert " fetch --depth 1 --prune " not in joined, "存在未推送提交时不得切换分支"
    assert "rm -rf " not in joined


# ---------------------------------------------------------------------------
# R3 · 队列消费走事件循环直连，取消即传播
# ---------------------------------------------------------------------------

def test_dispatch_async_streams_events_in_order(monkeypatch):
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

    assert asyncio.run(_run()) == [("text", "a"), ("done", {"exit_code": 0, "text": "ok"})]


def test_dispatch_async_close_does_not_wait_for_poll_timeout(monkeypatch):
    import threading
    import time

    def _slow_dispatch(*args, **kwargs):
        yield ("text", "a")
        time.sleep(5)
        yield ("done", {})

    monkeypatch.setattr(executor_mod, "dispatch_execution", _slow_dispatch)

    async def _run():
        agen = executor_mod.dispatch_execution_async(
            object(), object(), "prompt", "/tmp", {})
        first = await agen.__anext__()
        _t0 = time.monotonic()
        await agen.aclose()
        return first, time.monotonic() - _t0

    first, close_seconds = asyncio.run(_run())
    assert first == ("text", "a")
    assert close_seconds < 1.0, "消费端退出必须立即返回，不等生产者的阻塞 put 或轮询超时"
    assert not any(t.name.startswith("dispatch-q") for t in threading.enumerate())
