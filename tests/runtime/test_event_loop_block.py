import asyncio
import os
import time
import pytest

from src.domains.runtime.engine import agent as runtime_agent


class _SlowClient:
    def __init__(self):
        self.started = []
        self.messages_batches = 0
        self.completed = []
        self.failed = []

    async def task_start(self, tid):
        self.started.append(tid)

    async def report_messages(self, tid, batch):
        self.messages_batches += 1
        return True

    async def complete(self, tid, result_text, exit_code, session_id="", work_dir=""):
        self.completed.append((tid, exit_code))

    async def fail(self, tid, error):
        self.failed.append((tid, error))


def _slow_stream_runtime(*args, **kwargs):
    for i in range(5):
        time.sleep(0.02)
        yield ("step_start", f"Step {i+1}")
    yield ("done", {"exit_code": 0, "text": "done", "oc_session_id": ""})


def _silent_long_stream_runtime(*args, **kwargs):
    for i in range(3):
        time.sleep(0.2)
        yield ("step_start", f"Step {i+1}")
    yield ("done", {"exit_code": 0, "text": "done", "oc_session_id": ""})


class TestEventLoopBlock:
    def _build_task(self, monkeypatch):
        return {
            "id": "t_slow_1",
            "cwd": "/tmp/issues/5/vod",
            "prompt": "p",
            "runtime_session_id": "",
            "event_type": "issue_opened",
            "account": "owner/repo",
            "user_id": 0,
            "repo_gitcode_token": "tok",
            "repo_key": "gitcode:owner/repo",
            "issue_id": "#5",
            "agent_type": "vod",
            "env_extra": "{}",
            "skill_files": "{}",
            "project_info_files": "{}",
            "server_url": "http://localhost:8080",
        }

    def test_heartbeat_scheduled_during_slow_iteration(self, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.engine.executor.stream_runtime", _slow_stream_runtime)

        client = _SlowClient()
        task = self._build_task(monkeypatch)

        async def _run():
            heartbeats = {"n": 0}

            async def _heartbeat():
                while True:
                    heartbeats["n"] += 1
                    await asyncio.sleep(0.005)

            hb_task = asyncio.create_task(_heartbeat())
            exec_task = asyncio.create_task(runtime_agent._execute_task(client, task))
            await exec_task
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass
            return heartbeats["n"], client, exec_task.result()

        hb_count, client, _result = asyncio.run(_run())

        assert hb_count >= 3, (
            f"事件循环被同步生成器阻塞：heartbeat 仅调度 {hb_count} 次（期望持续调度）。"
            f"修复：_execute_task 迭代中 await asyncio.sleep(0) 让出事件循环。"
        )

    def test_task_start_and_complete_called(self, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.engine.executor.stream_runtime", _slow_stream_runtime)
        client = _SlowClient()
        task = self._build_task(monkeypatch)
        result = asyncio.run(runtime_agent._execute_task(client, task))
        assert "t_slow_1" in client.started
        assert isinstance(result, dict) and result.get("exit_code") == 0, \
            f"_execute_task 应返回 done 事件, got {result}"

    def test_heartbeat_scheduled_during_silent_long_command(self, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.engine.executor.stream_runtime", _silent_long_stream_runtime)
        client = _SlowClient()
        task = self._build_task(monkeypatch)

        async def _run():
            heartbeats = {"n": 0}

            async def _heartbeat():
                while True:
                    heartbeats["n"] += 1
                    await asyncio.sleep(0.005)

            hb_task = asyncio.create_task(_heartbeat())
            exec_task = asyncio.create_task(runtime_agent._execute_task(client, task))
            await exec_task
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass
            return heartbeats["n"], client, exec_task.result()

        hb_count, client, _result = asyncio.run(_run())

        assert hb_count >= 10, (
            f"长命令静默期间事件循环被阻塞：heartbeat 仅调度 {hb_count} 次（期望持续调度）。"
            f"修复：_stream_runtime_async 线程化迭代 stream_runtime，readline() 阻塞不占事件循环。"
        )
        assert "t_slow_1" in client.started
        assert _result is not None and isinstance(_result, dict) and _result.get("exit_code") == 0, \
            "静默长任务应正常完成"

    def test_worktree_created_before_skill_materialize(self, monkeypatch, tmp_path):
        import json as _json
        from src.domains.runtime.engine import agent as ra

        task = self._build_task(monkeypatch)
        task.update({
            "id": "t_wt_order",
            "agent_type": "coding",
            "issue_id": "#7",
            "issue_session_id": "sess-7",
            "cwd": str(tmp_path / "issues" / "7" / "coding"),
            "skill_files": _json.dumps({"implementation": {"SKILL.md": "# impl\n", "ref.md": "ref\n"}}),
        })

        seen = {"skills_existed_at_worktree_call": None, "wt_called": False}

        def _fake_ensure_worktree(*a, **k):
            seen["wt_called"] = True
            cwd = task["cwd"]
            seen["skills_existed_at_worktree_call"] = os.path.isdir(os.path.join(cwd, ".skills"))
            return os.path.join(cwd, ".worktree")

        monkeypatch.setattr("src.domains.runtime.engine.repogit.ensure_issue_worktree", _fake_ensure_worktree)
        monkeypatch.setattr("src.domains.runtime.engine.executor.stream_runtime", _slow_stream_runtime)

        client = _SlowClient()
        asyncio.run(runtime_agent._execute_task(client, task))

        assert seen["wt_called"], "coding 任务应触发 ensure_issue_worktree"
        assert seen["skills_existed_at_worktree_call"] is False, (
            "修复要求先建 worktree 再物化技能：ensure_issue_worktree 调用时 .skills 不应已存在。"
            "若为 True（先技能后 worktree）→ 触发 #711 already-exists 冲突。"
        )
        assert os.path.isfile(os.path.join(task["cwd"], ".skills", "implementation", "SKILL.md"))
