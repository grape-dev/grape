"""coding 失败事件缺少 tasks complete 收尾的结构化归因。

覆盖：缺收尾的失败轮次归因、已收尾/成功/无消息/非 coding 不误报、grep 等
文本不误计调用、具体死因保留为 upstream、failure_info 往返、两个失败入口。
"""
import json
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.kernel.session_manager import db, db_lock

RK = "gitcode:org/issue6533"


@pytest.fixture(autouse=True)
def _cleanup_seeded_rows():
    # events 列表存在性缓存是进程级全局量：其它用例可能换成最小表结构；本文件用真实
    # 库，前后都重置，避免与相邻套件互相污染列探测结果。
    from src.domains.runtime import event_store as _event_store
    _event_store._EVENTS_COLUMNS_CACHE = None
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM task_messages WHERE task_id LIKE 't6533%'")
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't6533%'")
        c.execute("DELETE FROM grape_t_event_agent_logs WHERE event_seq BETWEEN 65330 AND 65399")
        db.commit()
    _event_store._EVENTS_COLUMNS_CACHE = None


def _seed_event_agent_logs(seq, entries):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_event_agent_logs WHERE event_seq=?", (seq,))
        for index, entry in enumerate(entries, start=1):
            data = entry.get("data")
            raw = json.dumps(data, ensure_ascii=False) if data is not None else ""
            c.execute(
                "INSERT INTO grape_t_event_agent_logs "
                "(event_seq, idx, type, ts, data, truncated) VALUES (?,?,?,?,?,0)",
                (seq, index, entry.get("type") or "log", entry.get("ts") or "", raw))
        db.commit()


def _seed_event(seq, *, agent_type="coding", status="running", result="",
                failure_info="", agent_logs="[]"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, source, issue_id, title, summary, "
            "actor, payload, agent_type, runtime, skill, status, exit_code, duration, "
            "agent_logs, result, created_at, started_at, completed_at, failure_info) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),datetime('now'),?,?)",
            (seq, RK, "a2a_event", "a2a", "#6533", "t", "s", "", "{}",
             agent_type, "opencode", "coding-cli-1", status, None, None, agent_logs,
             result, "", failure_info))
        db.commit()


def _seed_messages(task_id, messages):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id=?", (task_id,))
        for index, msg in enumerate(messages, start=1):
            input_json = ""
            if msg.get("input") is not None:
                input_json = json.dumps(msg["input"], ensure_ascii=False)
            c.execute(
                "INSERT INTO task_messages (task_id, seq, type, tool, content, input_json, actor) "
                "VALUES (?,?,?,?,?,?,?)",
                (task_id, index, msg.get("type") or "text", msg.get("tool") or "",
                 msg.get("content") or "", input_json, msg.get("actor") or "agent"))
        db.commit()


def _seed_task(task_id, event_seq, *, agent_type="coding"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "agent_type, prompt, repo_key, issue_id) VALUES (?,?,?,?,?,?,?,?)",
            (task_id, "s6533", 1, event_seq, agent_type, "p", RK, "#6533"))
        db.commit()


def _failure_info(seq):
    with db_lock:
        row = db.cursor().execute(
            "SELECT failure_info FROM events WHERE seq=?", (seq,)).fetchone()
    assert row is not None
    return json.loads(row[0]) if row[0] else {}


def _event_result(seq):
    with db_lock:
        row = db.cursor().execute(
            "SELECT result FROM events WHERE seq=?", (seq,)).fetchone()
    return row[0] if row else ""


_MISSING_MESSAGES = [
    {"type": "tool_use", "tool": "bash", "input": {"command": "git status"}},
    {"type": "tool_use", "tool": "bash", "input": {"command": "git push origin feat/x"}},
    {"type": "text", "content": "已完成实现，正在收尾"},
]
_WITH_COMPLETE_MESSAGES = [
    {"type": "tool_use", "tool": "bash",
     "input": {"command": "grape tasks complete --json '{\"conclusion\":\"done\"}'"}},
    {"type": "text", "content": "任务完成"},
]


class TestMissingTasksComplete:
    def test_failure_without_tasks_complete_flagged(self):
        from src.domains.runtime.event_store import update_event_complete

        seq, tid = 65330, "t6533_missing"
        _seed_event(seq)
        _seed_messages(tid, _MISSING_MESSAGES)
        update_event_complete(seq, "failed", exit_code=1,
                              result="任务异常中断", task_id=tid)
        fi = _failure_info(seq)
        assert fi["error_type"] == "MissingTasksComplete"
        assert fi["last_agent_message"] == "已完成实现，正在收尾"
        assert fi["message"] == "已完成实现，正在收尾"
        assert fi["task_complete_calls"] == 0
        assert fi["upstream_error_type"] == "ProcessExitError"
        assert fi["exit_code"] == 1
        assert "MissingTasksComplete" in _event_result(seq)

    def test_failure_with_tasks_complete_not_flagged(self):
        from src.domains.runtime.event_store import update_event_complete

        seq, tid = 65331, "t6533_present"
        _seed_event(seq)
        _seed_messages(tid, _WITH_COMPLETE_MESSAGES)
        update_event_complete(seq, "failed", exit_code=1,
                              result="收尾后进程异常退出", task_id=tid)
        fi = _failure_info(seq)
        assert fi["error_type"] != "MissingTasksComplete"
        assert "task_complete_calls" not in fi
        assert fi["error_type"] == "ProcessExitError"

    def test_completed_round_not_flagged(self):
        from src.domains.runtime.event_store import update_event_complete

        seq, tid = 65332, "t6533_success"
        _seed_event(seq)
        _seed_messages(tid, _MISSING_MESSAGES)
        update_event_complete(seq, "completed", exit_code=0, result="ok", task_id=tid)
        assert _failure_info(seq) == {}

    def test_no_messages_not_judged(self):
        from src.domains.runtime.event_store import update_event_complete

        seq, tid = 65333, "t6533_nomessage"
        _seed_event(seq)
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
            db.commit()
        update_event_complete(seq, "failed", exit_code=1,
                              result="任务异常中断", task_id=tid)
        assert _failure_info(seq)["error_type"] != "MissingTasksComplete"

    def test_non_coding_agent_not_judged(self):
        from src.domains.runtime.event_store import update_event_complete

        seq, tid = 65334, "t6533_qa"
        _seed_event(seq, agent_type="qa")
        _seed_messages(tid, _MISSING_MESSAGES)
        update_event_complete(seq, "failed", exit_code=1,
                              result="任务异常中断", task_id=tid)
        assert _failure_info(seq)["error_type"] != "MissingTasksComplete"

    def test_status_entry_uses_event_seq_task(self):
        from src.domains.runtime.event_store import update_event_status

        seq, tid = 65335, "t6533_eventseq"
        _seed_event(seq)
        _seed_task(tid, seq)
        _seed_messages(tid, _MISSING_MESSAGES)
        update_event_status(seq, "failed", result="任务异常中断", exit_code=1)
        fi = _failure_info(seq)
        assert fi["error_type"] == "MissingTasksComplete"
        assert fi["last_agent_message"] == "已完成实现，正在收尾"
        assert fi["upstream_error_type"] == "ProcessExitError"

    def test_status_entry_falls_back_to_event_agent_logs(self):
        from src.domains.runtime.event_store import update_event_status

        seq = 65336
        _seed_event(seq)
        _seed_event_agent_logs(seq, [
            {"type": "tool_use", "ts": "t1",
             "data": {"tool": "bash", "input": {"command": "git status"}}},
            {"type": "tool_use", "ts": "t2",
             "data": {"tool": "bash", "input": {"command": "git push origin feat/x"}}},
            {"type": "text", "ts": "t3", "data": "已完成实现，正在收尾"},
        ])
        update_event_status(seq, "failed", result="任务异常中断", exit_code=1)
        fi = _failure_info(seq)
        assert fi["error_type"] == "MissingTasksComplete"
        assert fi["last_agent_message"] == "已完成实现，正在收尾"

    def test_status_entry_child_table_complete_not_flagged(self):
        from src.domains.runtime.event_store import update_event_status

        seq = 65338
        _seed_event(seq)
        _seed_event_agent_logs(seq, [
            {"type": "tool_use", "ts": "t1",
             "data": {"tool": "bash", "input": {"command": "git status"}}},
            {"type": "tool_use", "ts": "t2",
             "data": {"tool": "bash",
                      "input": {"command": "grape tasks complete --json '{}'"}}},
        ])
        update_event_status(seq, "failed", result="收尾后进程异常退出", exit_code=1)
        assert _failure_info(seq)["error_type"] != "MissingTasksComplete"

    def test_status_entry_reads_direct_msg_shape(self):
        from src.domains.runtime.event_store import update_event_status

        seq = 65339
        _seed_event(seq, agent_logs=json.dumps([
            {"time": "t1", "type": "tool_use",
             "msg": "{'tool': 'bash', 'input': {'command': 'git status'}}"},
            {"time": "t2", "type": "tool_use",
             "msg": "{'tool': 'bash', 'input': {'command': "
                    "'grape tasks complete --json {}'}}"},
            {"time": "t3", "type": "text", "msg": "任务完成"},
        ], ensure_ascii=False))
        update_event_status(seq, "failed", result="收尾后进程异常退出", exit_code=1)
        assert _failure_info(seq)["error_type"] != "MissingTasksComplete"

    def test_status_entry_unknown_exit_code_not_flagged(self):
        from src.domains.runtime.event_store import update_event_status

        seq = 65340
        _seed_event(seq)
        _seed_event_agent_logs(seq, [
            {"type": "tool_use", "ts": "t1",
             "data": {"tool": "bash", "input": {"command": "git status"}}},
            {"type": "text", "ts": "t2", "data": "仍未收尾"},
        ])
        update_event_status(seq, "failed", result="任务异常中断")
        assert _failure_info(seq)["error_type"] != "MissingTasksComplete"

    def test_user_message_not_used_as_agent_summary(self):
        from src.domains.runtime.event_store import update_event_complete

        seq, tid = 65337, "t6533_user"
        _seed_event(seq)
        _seed_messages(tid, _MISSING_MESSAGES + [
            {"type": "text", "content": "用户接管：继续", "actor": "alice"},
        ])
        update_event_complete(seq, "failed", exit_code=1,
                              result="任务异常中断", task_id=tid)
        fi = _failure_info(seq)
        assert fi["error_type"] == "MissingTasksComplete"
        assert fi["last_agent_message"] == "已完成实现，正在收尾"


class TestRoundTrip:
    def test_text_mention_not_counted_as_call(self):
        from src.domains.runtime.agents.tasks_complete_check import (
            count_tasks_complete_calls,
        )

        assert count_tasks_complete_calls([
            {"type": "tool_use", "input": {"command": "grep -n 'tasks complete' log"}},
            {"type": "tool_use", "input": {"command": "echo tasks complete"}},
            {"type": "tool_use", "input": {"command": "grep -n 'grape tasks complete' log"}},
            {"type": "text", "content": "稍后调用 grape tasks complete"},
        ]) == 0
        assert count_tasks_complete_calls([
            {"type": "tool_use", "input": {"command": "cd x && grape tasks complete --json '{}'"}},
        ]) == 1
        assert count_tasks_complete_calls([
            {"type": "tool_use",
             "input": {"command": "FOO=1 timeout 300 /opt/grape/bin/grape tasks complete"}},
        ]) == 1
        assert count_tasks_complete_calls([
            {"type": "tool_use",
             "input": {"command": "nohup grape tasks complete >/tmp/out 2>&1 &"}},
            {"type": "tool_use",
             "input": {"command": "bash -c 'grape tasks complete --json \"{}\"'"}},
        ]) == 2

    def test_existing_upstream_error_type_preserved(self):
        from src.domains.runtime.agents.tasks_complete_check import (
            apply_missing_tasks_complete,
        )

        out = apply_missing_tasks_complete(
            {"error_type": "ProcessExitError", "message": "x",
             "upstream_error_type": "UpstreamTimeout"},
            messages=_MISSING_MESSAGES, exit_code=1, agent_type="coding")
        assert out["error_type"] == "MissingTasksComplete"
        assert out["upstream_error_type"] == "UpstreamTimeout"

    def test_specific_cause_kept_as_upstream(self):
        from src.domains.runtime.agents.tasks_complete_check import (
            apply_missing_tasks_complete,
        )

        out = apply_missing_tasks_complete(
            {"error_type": "TimeoutError", "message": "执行超时"},
            messages=_MISSING_MESSAGES, exit_code=124, agent_type="coding")
        assert out["error_type"] == "MissingTasksComplete"
        assert out["upstream_error_type"] == "TimeoutError"
        assert out["upstream_message"] == "执行超时"

    def test_parse_preserves_attribution_fields(self):
        from src.domains.runtime.agents.failure_info import (
            failure_info_json,
            parse_failure_info,
        )

        parsed = parse_failure_info(failure_info_json({
            "error_type": "MissingTasksComplete", "phase": "execution",
            "message": "最后一条消息", "task_complete_calls": 0,
            "last_agent_message": "最后一条消息",
            "upstream_error_type": "ProcessExitError", "exit_code": 1,
        }))
        assert parsed["error_type"] == "MissingTasksComplete"
        assert parsed["task_complete_calls"] == 0
        assert parsed["last_agent_message"] == "最后一条消息"
        assert parsed["upstream_error_type"] == "ProcessExitError"
        assert parsed["exit_code"] == 1