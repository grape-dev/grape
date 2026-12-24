"""RuntimeAgent 客户端并发槽 + 任务回滚测试（seq#622 卡死回归看护）。

背景：seq#622 卡死根因——客户端 _run_loop 的 active_sessions 用 agent_session_id 做并发 key，
与服务端 claim 的 issue_session_id 粒度不一致：不同 Issue（不同 issue_session_id）的任务被服务端放行，
客户端却因相同 agent_session_id 误判冲突 skip → 任务 dispatched 悬空、无人执行。
修复：① 客户端 key 改为 issue_session_id（回退 agent_session_id）；② skip 时 requeue 回滚。
"""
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


# ===================== 服务端 requeue_task =====================

class TestRequeueTask:
    def test_requeue_dispatched_back_to_queued(self):
        tid = _enqueue(seq=1, issue_session_id="isess-A")
        claimed = service.claim(4)
        assert claimed and claimed["id"] == tid
        # claim 现在直接把任务置 running（worker 领取即进入执行代次），不再是 dispatched。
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


# ===================== 客户端 _run_loop 并发槽 key =====================

class FakeClient:
    """模拟 RuntimeClient：记录 claim 出的任务与 requeue 调用。"""

    def __init__(self, task_dicts, on_claim=None):
        self.queue = list(task_dicts)
        self.requeued = []
        self.requeue_kwargs = []
        self.task_states = {}  # tid → status（sid 看门狗测试用）
        self.heartbeat_fail_streak = 0
        self.consecutive_failures = 0
        # Issue #6757：模拟「claim 期间另一任务占满会话槽」的竞态——claim 返回前
        # 回调可以改动外部 active 集合，让领取前通过、领取后二次校验失败。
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
        return {"status": "running"}  # mock success

    async def requeue(self, task_id, **kwargs):
        self.requeued.append(task_id)
        self.requeue_kwargs.append(kwargs)

    async def get_task_state(self, task_id):
        return self.task_states.get(task_id, "")


def _drive_loop(client, execute_fn, active_prefill=None, max_concurrent=20,
                active_tasks_prefill=None, active_task_objs=None,
                active_run_tokens_prefill=None):
    """单线程驱动 _run_loop 至 queue 耗尽（用 wait_for 超时兜底）。"""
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
    """跨 Issue（不同 issue_session_id）+ 相同 agent_session_id → 客户端都执行，不误判冲突不 requeue。

    回归看护 seq#622：修复前客户端用 agent_session_id 会误判两个不同 Issue 任务冲突并 skip。
    """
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
    """同 agent_session_id + 不同 issue_session_id → 并发 key 不同，任务不互相阻塞。"""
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
    """同 issue_session_id（同 Issue）已有在跑任务 → 冲突分支 requeue 回滚，不悬空。

    幽灵判定以在跑账本登记为「在跑」证据；本用例预置对应账本，
    模拟「占位者确为另一在跑任务」。
    """
    tid = _enqueue(seq=1, issue_session_id="isess-A", issue_id="#1")
    task = service.get_task(tid)

    async def _fake_execute(client, task, engine_name=""):
        await asyncio.sleep(1)  # 保持活跃，使同 key 冲突分支可触发

    occupant = {"id": "occupant-A", "issue_session_id": "isess-A"}
    client = FakeClient([task])
    _drive_loop(client, _fake_execute, active_prefill={"isess-A"},
                active_tasks_prefill={"occupant-A": "isess-A"},
                active_task_objs_prefill={"occupant-A": occupant},
                active_run_tokens_prefill={"occupant-A": "gen-1"})
    assert client.requeued == [tid], "同 Issue 冲突应 requeue 回滚，避免 dispatched 悬空"


# ===================== Issue #6746：会话槽幽灵占位止血 =====================

def test_ghost_slot_taken_over_not_requeued():
    """Issue #6746：active_sessions 残留 sid、active_tasks 无对应任务 → 清残留槽、正常开跑。

    修复前该会话新任务被无限「认领→退回」；修复后接管开跑且不 requeue。
    """
    tid = _enqueue(seq=1, issue_session_id="isess-GHOSTSLOT", issue_id="#1")
    task = service.get_task(tid)
    executed = []

    async def _fake_execute(client, task, engine_name=""):
        executed.append(task.get("id"))

    client = FakeClient([task])
    _drive_loop(client, _fake_execute, active_prefill={"isess-GHOSTSLOT"},
                active_tasks_prefill={}, active_task_objs_prefill={},
                active_run_tokens_prefill={})
    assert client.requeued == [], "幽灵槽不得把任务退回（否则无限回炉）"
    assert tid in executed, "幽灵槽清理后该会话新任务应正常开跑"


# ===================== Issue #6757：满载不领取 / 领取后退回 =====================

def test_capacity_full_does_not_claim():
    """满载（1/1）时不 claim：任务不进入 running，留在队列等待。"""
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
    """确定性满载：chat 父任务占满唯一槽位 + A2A 子任务在队列 → 领取前闸门跳过并
    输出「父占槽 → 子不可调度」提示（Required：该提示在满载主路径必须可达）。"""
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

    # 父任务在途占用唯一会话槽（chat），子任务 a2a_event 留在队列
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
    """领取前通过、领取后容量被占满（竞态）→ 立即 requeue 回队，不 continue 悬空。"""
    tid = _enqueue(seq=1, issue_session_id="isess-B", issue_id="#1")
    executed = []
    active = set()

    async def _fake_execute(client, task, engine_name=""):
        executed.append(task.get("id"))

    # claim 返回前把会话槽占满，模拟「检查与 claim 之间另一任务抢到最后一个槽」
    client = FakeClient([service.get_task(tid)], on_claim=lambda: active.add("isess-BUSY"))
    _drive_loop(client, _fake_execute, active_prefill=active, max_concurrent=1)
    assert executed == [], "二次校验失败的任务不得执行"
    assert client.requeued == [tid], "领取后容量不足必须 requeue，不能悬空"
    assert client.requeue_kwargs[-1].get("queue_wait") == "worker_capacity_queue"
    assert client.requeue_kwargs[-1].get("force") is True



# ===================== sid 看门狗（seq#1485 根因修复） =====================

def test_sid_watchdog_cleans_ghost_task():
    """幽灵 sid 清理：active_tasks 里的 task 在服务端已终态（failed/cancelled），
    但 _wrap 的 finally 没执行（opencode 进程 hang 住）→ sid 泄漏在 active_sessions →
    看门狗查服务端状态，主动清理，后续同 sid 任务能正常执行。
    """
    tid_a = _enqueue(seq=1, issue_session_id="isess-GHOST", issue_id="#1")
    tid_b = _enqueue(seq=2, issue_session_id="isess-GHOST", issue_id="#1")
    task_a = service.get_task(tid_a)
    task_b = service.get_task(tid_b)
    executed = []

    async def _fake_execute(client, task, engine_name=""):
        if task.get("id") == tid_a:
            # 模拟 opencode 进程 hang 住：不返回，但服务端已标 cancelled
            # 看门狗会在 60s 后查到 cancelled 并清理 sid
            # 测试里用 monkeypatch 把 60s 间隔改成 0.01s
            await asyncio.sleep(0.5)
        executed.append(task.get("id"))

    # task_a claim 后挂起，task_b 会在 sid 冲突分支被 requeue
    # 看门狗查到 task_a 在服务端已 cancelled → 清理 isess-GHOST → task_b 重跑
    client = FakeClient([task_a, task_b])
    client.task_states[tid_a] = "cancelled"  # 模拟服务端已标 cancelled

    # monkeypatch 看门狗间隔为 0.01s（原 60s，通过环境变量 RUNTIME_SID_WATCHDOG_INTERVAL）
    import os
    os.environ["RUNTIME_SID_WATCHDOG_INTERVAL"] = "0.01"

    from src.domains.runtime.engine import agent as _am

    async def _run():
        await _am._run_loop(client, [4], poll_interval=0.01,
                            heartbeat_interval=999, max_concurrent=20,
                            _test_execute=_fake_execute)

    # 安全隔离（PR #1096 追加）：看门狗会对 active_task_objs 里的任务真实调用
    # _kill_stale_engine，而该函数在 task["cwd"] 为空时兜底 os.getcwd()（= pytest 的
    # 工作目录，通常是仓库根），再做 cwd 前缀匹配 + os.killpg(SIGTERM→SIGKILL)。
    # 若本机正在同一仓库里跑开放引擎（opencode run / hermes acp 等），该调用会命中
    # 真实引擎进程组并把它杀掉，连带杀掉跑 pytest 的 agent 自身（实测踩过）。
    # 本用例只验证「幽灵 sid 被清理 + 后续任务可执行」，进程杀戮不在被测范围 → mock 掉。
    with patch.object(_am, "_kill_stale_engine") as _mkill:
        try:
            asyncio.run(asyncio.wait_for(_run(), timeout=3.0))
        except asyncio.TimeoutError:
            pass
        finally:
            os.environ.pop("RUNTIME_SID_WATCHDOG_INTERVAL", None)

    # 断言看门狗确实走了「清理幽灵 + 杀残留引擎」分支（mock 计数，不碰真实进程）
    assert _mkill.called, "看门狗应调用 _kill_stale_engine 清理幽灵任务的残留引擎"

    # task_b 应该被执行（看门狗清理了幽灵 sid 后不再冲突）
    # 注意：task_a 在 _fake_execute 里 sleep 0.5s 后也会返回（模拟进程最终退出）
    assert tid_b in executed, "幽灵 sid 被看门狗清理后，后续任务应能执行"


# ===================== _reregister 解包回归看护（e5c09544 引入的 bug） =====================

class FakeRegClient:
    """模拟 RuntimeClient：register 返回 (ids, probe_url) 元组，recover_orphans 记录收到的 runtime_id。"""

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
    """_reregister 必须解包 register() 返回的 (ids, probe_url) 元组。

    回归看护 e5c09544（OBS 改造把 register 签名从 list 改为 tuple）漏改 _reregister：
    `ids = await client.register(...)` 会把整个元组当 ids，for rid in ids 时 rid 是
    [54, 55] 列表 → recover_orphans([54, 55]) → URL /runtimes/[54, 55]/... → 422
    （worker 全离线事故，2026-08-17 实测）。
    """
    client = FakeRegClient([54, 55])
    result = asyncio.run(agent_mod._reregister(client, prev_installed=[], device_name="test"))
    assert result[0] == [54, 55], "应返回真正的 ids 列表，而非 (ids, probe_url) 元组"
    assert client.recovered == [54, 55], "recover_orphans 应逐个收到单值 id，不能收到 [54, 55] 列表"


def test_reregister_recovers_orphans_per_rid():
    """_reregister 注册成功后逐个 rid 触发孤儿清扫（当前契约，无可选开关）。"""
    client = FakeRegClient([54, 55])
    result = asyncio.run(agent_mod._reregister(client, prev_installed=[], device_name="test"))
    assert result[0] == [54, 55], "元组解包不受回收逻辑影响"
    assert client.recovered == [54, 55], "应按单值 rid 逐个触发 recover_orphans"


def test_reregister_handles_empty_ids():
    """register 返回 ([], '') 且快照无引擎 → C1 正常状态 ([], {}, [])（无 id 可恢复）。"""
    client = FakeRegClient([])
    with patch.object(agent_mod, "_discover_local_runtimes", return_value=[]):
        result = asyncio.run(agent_mod._reregister(client, prev_installed=[], device_name="test"))
    assert result == ([], {}, [])
    assert client.recovered == []
