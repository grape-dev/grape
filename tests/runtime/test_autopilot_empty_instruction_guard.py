import asyncio

import pytest

from src.domains.mgmt import public as mgmt_public
from src.domains.mgmt.autopilot_state import (
    AUTOPILOT_EMPTY_INSTRUCTION_REASON,
    AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION as BLOCKED,
)
from src.domains.runtime.engine import scheduler as sched

_AT = "2026-11-22T00:00:00+00:00"


class _FakeTaskTable:

    def __init__(self, rows):
        self.rows = {int(r["id"]): dict(r, state=r.get("state", ""),
                                        reason=r.get("reason", ""), at=r.get("at", ""))
                     for r in rows}
        self.writes = []

    @staticmethod
    def _tuple(r):
        return (r["id"], r["name"], "acme/demo", "coding", r["instruction"], "",
                r.get("cron", "*/30 * * * *"), 1, 0, "", "", "", "",
                0, "", "", "", 0,
                r["state"], r["reason"], r["at"])

    def list_enabled(self):
        return [self._tuple(r) for r in self.rows.values()]

    def row(self, task_id):
        return self._tuple(self.rows[int(task_id)])

    def set_state(self, task_id, state, reason):
        self.writes.append((int(task_id), state, reason))
        r = self.rows.get(int(task_id))
        if r is None or r["state"] == state:
            return 0
        r["state"], r["reason"], r["at"] = state, reason, _AT
        return 1

    def install(self, monkeypatch):
        monkeypatch.setattr(mgmt_public, "list_enabled_autopilot_tasks_any", self.list_enabled)
        monkeypatch.setattr(mgmt_public, "autopilot_task_row_any", self.row)
        monkeypatch.setattr(mgmt_public, "set_autopilot_dispatch_state_any",
                            self.set_state, raising=False)


@pytest.fixture(autouse=True)
def _reset_process_memo(monkeypatch):
    monkeypatch.setattr(sched, "_NOT_DISPATCHABLE_SEEN", {}, raising=False)


def _warns(caplog):
    return [r.message for r in caplog.records
            if r.levelname == "WARNING" and "empty instruction" in r.message]


def _patched_side_effects(monkeypatch):
    called = {"create": 0, "last_run": 0}

    def _create(*a, **k):
        called["create"] += 1
        return 1

    def _run_info(*a, **k):
        called["last_run"] += 1

    monkeypatch.setattr(sched, "_create_execution", _create)
    monkeypatch.setattr(sched, "_update_task_run_info", _run_info)
    return called


def _task(task_id=6, name="Issue看板巡检", instruction="", state="", cron="0 9 * * *"):
    return {"id": task_id, "name": name, "repo_key": "acme/demo", "agent_type": "coding",
            "instruction": instruction, "skill_name": "", "cron": cron, "max_retry": 1,
            "created_by": 0, "engine_runtime_ids": "", "custom_fields": "",
            "work_branch": "", "engine_runtime_uids": "", "dispatch_state": state}



def test_multi_tick_marks_state_once_and_warns_once(monkeypatch, caplog):
    table = _FakeTaskTable([
        {"id": 6, "name": "Issue看板巡检", "instruction": ""},
        {"id": 9, "name": "real", "instruction": "跑一次构建"},
    ])
    table.install(monkeypatch)

    with caplog.at_level("WARNING"):
        seen = [sched._get_enabled_tasks() for _ in range(5)]

    assert [[t["id"] for t in tick] for tick in seen] == [[9]] * 5
    assert len(_warns(caplog)) == 1, _warns(caplog)
    assert table.rows[6]["state"] == BLOCKED
    assert table.rows[6]["reason"] == AUTOPILOT_EMPTY_INSTRUCTION_REASON
    assert table.rows[6]["at"] == _AT
    assert len(table.writes) == 1, table.writes
    assert table.rows[9]["state"] == ""


def test_already_blocked_task_is_silent_across_ticks(monkeypatch, caplog):
    table = _FakeTaskTable([
        {"id": 6, "name": "Issue看板巡检", "instruction": "", "state": BLOCKED,
         "reason": AUTOPILOT_EMPTY_INSTRUCTION_REASON, "at": _AT},
    ])
    table.install(monkeypatch)

    with caplog.at_level("WARNING"):
        for _ in range(3):
            assert sched._get_enabled_tasks() == []

    assert _warns(caplog) == []
    assert table.writes == [], "库内已是权威状态，不得重复写"


def test_filling_instruction_resumes_dispatch(monkeypatch, caplog):
    table = _FakeTaskTable([
        {"id": 6, "name": "Issue看板巡检", "instruction": "1. 检查 stale issue\n2. 提醒更新或关闭",
         "state": BLOCKED, "reason": AUTOPILOT_EMPTY_INSTRUCTION_REASON, "at": _AT},
    ])
    table.install(monkeypatch)

    with caplog.at_level("WARNING"):
        tasks = sched._get_enabled_tasks()

    assert [t["id"] for t in tasks] == [6]
    assert tasks[0]["instruction"].startswith("1. 检查 stale issue")
    assert table.writes == []
    assert _warns(caplog) == []



def test_trigger_now_refuses_empty_instruction(monkeypatch, caplog):
    table = _FakeTaskTable([{"id": 6, "name": "Issue看板巡检", "instruction": ""}])
    table.install(monkeypatch)
    called = _patched_side_effects(monkeypatch)
    executed = {"n": 0}

    async def _fake_execute(task):
        executed["n"] += 1

    monkeypatch.setattr(sched, "_execute_task", _fake_execute)

    with caplog.at_level("WARNING"):
        result = asyncio.run(sched.trigger_task_now(6))

    assert result["ok"] is False
    assert result["message"] == AUTOPILOT_EMPTY_INSTRUCTION_REASON
    assert called == {"create": 0, "last_run": 0}, "拒绝路径不得建 execution / 写 last_run_at"
    assert executed["n"] == 0, "拒绝路径不得调度执行协程"
    assert table.rows[6]["state"] == BLOCKED, "拒绝也要落库状态（界面据此展示原因）"
    assert len(_warns(caplog)) == 1


def test_trigger_now_on_blocked_task_does_not_repeat_warning(monkeypatch, caplog):
    table = _FakeTaskTable([
        {"id": 6, "name": "Issue看板巡检", "instruction": "", "state": BLOCKED,
         "reason": AUTOPILOT_EMPTY_INSTRUCTION_REASON, "at": _AT},
    ])
    table.install(monkeypatch)
    called = _patched_side_effects(monkeypatch)

    with caplog.at_level("WARNING"):
        results = [asyncio.run(sched.trigger_task_now(6)) for _ in range(3)]

    assert all(r["ok"] is False for r in results)
    assert all(r["message"] == AUTOPILOT_EMPTY_INSTRUCTION_REASON for r in results)
    assert called == {"create": 0, "last_run": 0}
    assert _warns(caplog) == [], "稳态手动触发不得刷 WARNING"
    assert table.writes == [], "状态未变更不重复写库"


def test_execute_task_refuses_empty_instruction(monkeypatch, caplog):
    table = _FakeTaskTable([{"id": 6, "name": "Issue看板巡检", "instruction": ""}])
    table.install(monkeypatch)
    called = _patched_side_effects(monkeypatch)

    with caplog.at_level("WARNING"):
        asyncio.run(sched._execute_task(_task()))

    assert called == {"create": 0, "last_run": 0}
    assert 6 not in sched._RUNNING_TASKS
    assert table.rows[6]["state"] == BLOCKED
    assert len(_warns(caplog)) == 1


def test_execute_task_refusal_logs_once_across_repeated_calls(monkeypatch, caplog):
    table = _FakeTaskTable([{"id": 6, "name": "Issue看板巡检", "instruction": ""}])
    table.install(monkeypatch)
    _patched_side_effects(monkeypatch)

    with caplog.at_level("WARNING"):
        for _ in range(4):
            asyncio.run(sched._execute_task(_task(state=table.rows[6]["state"])))

    assert len(_warns(caplog)) == 1, _warns(caplog)
    assert len(table.writes) == 1, table.writes
