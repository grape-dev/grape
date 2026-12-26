import asyncio
import pytest

from unittest.mock import patch

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service
from src.domains.runtime.engine import agent as agent_mod


@pytest.fixture(autouse=True)
def _clean_tasks():
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/%' OR repo_key LIKE 'org/%' OR repo_key LIKE 'gitcode:owner/%' OR repo_key LIKE 'owner/%' OR repo_key LIKE 'gitcode:tc_%' OR repo_key LIKE 'gitcode:o/r' OR repo_key LIKE 'o/r' OR repo_key LIKE 'gitcode:a/%' OR repo_key LIKE 'a/b' OR repo_key LIKE 'gitcode:b/%' OR repo_key LIKE 'gitcode:x/%' OR repo_key LIKE 'gitcode:new/%' OR repo_key LIKE 'gitcode:empty/%' OR repo_key LIKE 'gitcode:navuser/%' OR repo_key LIKE 'gitcode:nonexistent/%' OR repo_key LIKE 'gitcode:repair/%' OR repo_key LIKE 'gitcode:ghost/%' OR repo_key LIKE 'gitcode:iso/%' OR repo_key LIKE 'gitcode:iac/%' OR repo_key LIKE 'gitcode:Jason7602/%' OR repo_key LIKE 'gitcode:evapi/%' OR repo_key LIKE 'gitcode:sweep/%' OR repo_key LIKE 'gitcode:no-%' OR repo_key LIKE 'other/%' OR repo_key LIKE 'github:org/%' OR repo_key LIKE 'github:other/%' OR repo_key LIKE 'gitcode:chat:%'")
        db.commit()


def _enqueue(session_id="vod:gitcode:test/repo", runtime_id=4, seq=1,
             issue_session_id="", issue_id="#1"):
    return service.enqueue_task(
        agent_session_id=session_id, runtime_id=runtime_id, prompt="p",
        event_seq=seq, issue_id=issue_id, repo_key="gitcode:test/repo", agent_type="vod",
        skill="repo-onboarding", issue_session_id=issue_session_id,
    )



class TestRequeueTask:
    def test_requeue_dispatched_back_to_queued(self):
        tid = _enqueue(seq=1, issue_session_id="isess-A")
        claimed = service.claim(4)
        assert claimed and claimed["id"] == tid
        assert service.get_task(tid)["status"] == "running"
        ok = service.requeue_task(tid)
        assert ok
        t = service.get_task(tid)
        assert t["status"] == "queued"
        assert t["started_at"] is None
        again = service.claim(4)
        assert again and again["id"] == tid

    def test_requeue_only_recycles_active(self):
        tid = _enqueue(seq=1, issue_session_id="isess-A")
        assert service.requeue_task(tid) is False, "queued 任务无需回滚"
        service.claim(4)
        service.complete_task(tid, "done", 0)
        assert service.requeue_task(tid) is False, "已完成任务不可回滚"



class FakeClient:

    def __init__(self, task_dicts, on_claim=None):
        self.queue = list(task_dicts)
        self.requeued = []
        self.requeue_kwargs = []
        self.task_states = {}
        self.heartbeat_fail_streak = 0
        self.consecutive_failures = 0
        self.on_claim = on_claim

    async def claim(self, rid, **kwargs):
        if self.queue:
            _task = self.queue.pop(0)
            if self.on_claim is not None:
                self.on_claim()
            return {"task": _task, "scan_request": False}
        return None

    async def get_tags(self, rid):
        return []

    async def claim_by_tag(self, rid, tag, **kwargs):
        return None

    async def heartbeat(self, runtime_ids, log_lines=None, metrics=None, probe_results=None):
        pass

    def heartbeat_offline(self, threshold=3):
        return False

    async def reset_session(self):
        pass

    async def fail(self, task_id, reason):
        pass

    async def task_start(self, task_id):
        return {"status": "running"}

    async def requeue(self, task_id, **kwargs):
        self.requeued.append(task_id)
        self.requeue_kwargs.append(kwargs)

    async def get_task_state(self, task_id):
        return self.task_states.get(task_id, "")


def _drive_loop(client, execute_fn, active_prefill=None, max_concurrent=20,
                active_task_objs=None):
    if active_prefill is None:
        active_prefill = set()
    if active_task_objs is None and active_task_objs_prefill is not None:
        active_task_objs = active_task_objs_prefill

    async def _run():
        await agent_mod._run_loop(client, [4], poll_interval=0.001,
                                  heartbeat_interval=999, max_concurrent=max_concurrent,
                                  _test_execute=execute_fn, _test_active=active_prefill,
                                  _test_active_tasks=active_tasks_prefill,
                                  _test_active_task_objs=active_task_objs,
                                  _test_active_run_tokens=active_run_tokens_prefill)
    try:
        asyncio.run(asyncio.wait_for(_run(), timeout=0.8))
    except asyncio.TimeoutError:
        pass


def test_cross_issue_parallel_same_agent_session(monkeypatch):
    a = _enqueue(seq=1, issue_session_id="isess-A", issue_id="#1")
    b = _enqueue(seq=2, issue_session_id="isess-B", issue_id="#2")
    executed = []

    async def _fake_execute(client, task, engine_name=""):
        executed.append(task.get("id"))

    client = FakeClient([service.get_task(a), service.get_task(b)])
    _drive_loop(client, _fake_execute)
    assert sorted(executed) == sorted([a, b]), "跨 Issue 两个任务都应执行"
    assert client.requeued == [], "无并发冲突，不应 requeue"


def test_same_agent_session_different_issue_no_conflict(monkeypatch):
    a = _enqueue(seq=1, issue_session_id="isess-A", issue_id="#1")
    b = _enqueue(seq=2, issue_session_id="isess-B", issue_id="#2")
    executed = []

    async def _fake_execute(client, task, engine_name=""):
        executed.append(task.get("id"))

    client = FakeClient([service.get_task(a), service.get_task(b)])
    _drive_loop(client, _fake_execute)
    assert len(executed) == 2
    assert client.requeued == []


def test_same_issue_conflict_requeued():
    tid = _enqueue(seq=1, issue_session_id="isess-A", issue_id="#1")
    task = service.get_task(tid)

    async def _fake_execute(client, task, engine_name=""):
        await asyncio.sleep(1)

    client = FakeClient([task])
    _drive_loop(client, _fake_execute, active_prefill={"isess-A"},
                active_tasks_prefill={"occupant-A": "isess-A"},
                active_task_objs_prefill={"occupant-A": occupant},
                active_run_tokens_prefill={"occupant-A": "gen-1"})
    assert client.requeued == [tid], "同 Issue 冲突应 requeue 回滚，避免 dispatched 悬空"



def test_capacity_full_does_not_claim():
    tid = _enqueue(seq=1, issue_session_id="isess-A", issue_id="#1")
    executed = []

    async def _fake_execute(client, task, engine_name=""):
        executed.append(task.get("id"))

    client = FakeClient([service.get_task(tid)])
    _drive_loop(client, _fake_execute, active_prefill={"isess-BUSY"}, max_concurrent=1)
    assert executed == [], "满载时不应领取并执行任何任务"
    assert [t["id"] for t in client.queue] == [tid], "满载时任务应留在队列未被 claim"
    assert client.requeued == [], "未领取就不需要回队"


def test_capacity_full_chat_parent_hint_reachable(monkeypatch):
    tid = _enqueue(seq=1, issue_session_id="isess-CHILD", issue_id="#2")
    child = service.get_task(tid)
    child["event_type"] = "a2a_event"
    executed = []

    async def _fake_execute(client, task, engine_name=""):
        executed.append(task.get("id"))

    captured = []

    class _RecordingLog:
        def __getattr__(self, name):
            def _record(msg="", *args, **kwargs):
                captured.append(str(msg))
            return _record

    monkeypatch.setattr(agent_mod, "log", _RecordingLog())
    monkeypatch.setenv("RUNTIME_EMPTY_IDS_WARN_INTERVAL", "0.001")

    client = FakeClient([child])
    _drive_loop(client, _fake_execute, active_prefill={"isess-PARENT"},
                active_task_objs={"parent-x": {"id": "parent-x",
                                               "event_type": "chat",
                                               "issue_session_id": "isess-PARENT"}},
                max_concurrent=1)
    assert executed == [], "满载时子任务不应被领取执行"
    assert [t["id"] for t in client.queue] == [tid], "子任务应留在队列"
    assert client.requeued == [], "未领取就不需要回队"
    assert any("a2a child" in m and "cannot be scheduled" in m for m in captured), \
        "满载主路径必须输出父子等待提示，不能只剩通用 worker at capacity"


def test_capacity_check_fails_after_claim_requeues():
    tid = _enqueue(seq=1, issue_session_id="isess-B", issue_id="#1")
    executed = []
    active = set()

    async def _fake_execute(client, task, engine_name=""):
        executed.append(task.get("id"))

    client = FakeClient([service.get_task(tid)], on_claim=lambda: active.add("isess-BUSY"))
    _drive_loop(client, _fake_execute, active_prefill=active, max_concurrent=1)
    assert executed == [], "二次校验失败的任务不得执行"
    assert client.requeued == [tid], "领取后容量不足必须 requeue，不能悬空"
    assert client.requeue_kwargs[-1].get("queue_wait") == "worker_capacity_queue"
    assert client.requeue_kwargs[-1].get("force") is True



def test_sid_watchdog_cleans_ghost_task():
    tid_a = _enqueue(seq=1, issue_session_id="isess-GHOST", issue_id="#1")
    tid_b = _enqueue(seq=2, issue_session_id="isess-GHOST", issue_id="#1")
    task_a = service.get_task(tid_a)
    task_b = service.get_task(tid_b)
    executed = []

    async def _fake_execute(client, task, engine_name=""):
        if task.get("id") == tid_a:
            await asyncio.sleep(0.5)
        executed.append(task.get("id"))

    client = FakeClient([task_a, task_b])
    client.task_states[tid_a] = "cancelled"

    import os
    os.environ["RUNTIME_SID_WATCHDOG_INTERVAL"] = "0.01"

    from src.domains.runtime.engine import agent as _am

    async def _run():
        await _am._run_loop(client, [4], poll_interval=0.01,
                            heartbeat_interval=999, max_concurrent=20,
                            _test_execute=_fake_execute)

    with patch.object(_am, "_kill_stale_engine") as _mkill:
        try:
            asyncio.run(asyncio.wait_for(_run(), timeout=3.0))
        except asyncio.TimeoutError:
            pass
        finally:
            os.environ.pop("RUNTIME_SID_WATCHDOG_INTERVAL", None)

    assert _mkill.called, "看门狗应调用 _kill_stale_engine 清理幽灵任务的残留引擎"

    assert tid_b in executed, "幽灵 sid 被看门狗清理后，后续任务应能执行"



class FakeRegClient:

    def __init__(self, ids):
        self.ids = ids
        self.recovered = []
        self.resets = 0

    async def reset_session(self):
        self.resets += 1

    async def register(self, runtimes, device_name="", cli_version="", local_skills=None):
        return self.ids, "probe-url"

    async def recover_orphans(self, runtime_id):
        self.recovered.append(runtime_id)


def test_reregister_unpacks_register_tuple():
    client = FakeRegClient([54, 55])
    result = asyncio.run(agent_mod._reregister(client, prev_installed=[], device_name="test"))
    assert result[0] == [54, 55], "应返回真正的 ids 列表，而非 (ids, probe_url) 元组"
    assert client.recovered == [54, 55], "recover_orphans 应逐个收到单值 id，不能收到 [54, 55] 列表"


def test_reregister_recovers_orphans_per_rid():
    client = FakeRegClient([54, 55])
    result = asyncio.run(agent_mod._reregister(client, prev_installed=[], device_name="test"))
    assert result[0] == [54, 55], "元组解包不受回收逻辑影响"
    assert client.recovered == [54, 55], "应按单值 rid 逐个触发 recover_orphans"


def test_reregister_handles_empty_ids():
    client = FakeRegClient([])
    with patch.object(agent_mod, "_discover_local_runtimes", return_value=[]):
        result = asyncio.run(agent_mod._reregister(client, prev_installed=[], device_name="test"))
    assert result == ([], {}, [])
    assert client.recovered == []
