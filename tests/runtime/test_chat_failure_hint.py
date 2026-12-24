from datetime import datetime, timedelta, timezone

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service


@pytest.fixture(autouse=True)
def _clean():
    _wipe()
    yield
    _wipe()


def _wipe():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'gitcode:test/%'")
        db.commit()


def _insert_event(seq, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status) VALUES (?, ?, ?, ?)",
            (seq, "gitcode:test/repo", "issue_opened", status),
        )
        db.commit()


def _insert_task(task_id, event_seq, status="running", created_offset_s=0, repo_key="gitcode:test/repo"):
    ts = (datetime.now(timezone.utc) + timedelta(seconds=created_offset_s)).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, prompt, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, "sess-1", 7, event_seq, "#3", repo_key, "chat", "p", status, ts),
        )
        db.commit()


def _task_fields(tid):
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT result_text, errors, exit_code FROM agent_tasks WHERE id=?", (tid,)
        ).fetchone()
    return {"result_text": row[0] or "", "errors": row[1] or "", "exit_code": row[2]} if row else {}


class TestFailTaskDualWrite:

    def test_engine_failure_writes_result_text(self):
        _insert_event(681, status="running")
        _insert_task("t_w", 681, status="running", created_offset_s=-5)

        service.fail_task(
            "t_w",
            "engine exit_code=1, errors: SQLiteError: no such column: replacement_seq",
            exit_code=1,
        )

        f = _task_fields("t_w")
        assert f["result_text"], "失败路径 result_text 不得再恒空"
        assert "replacement_seq" in f["result_text"] or "exit_code" in f["result_text"]
        assert "engine exit_code=1" in f["result_text"]
        assert "replacement_seq" in f["errors"], "errors 保留原始排障详情"

    def test_result_text_truncated_not_huge(self):
        _insert_event(682, status="running")
        _insert_task("t_tr", 682, status="running", created_offset_s=-5)

        service.fail_task("t_tr", "x" * 5000, exit_code=1)

        f = _task_fields("t_tr")
        assert len(f["result_text"]) <= 500

    def test_idempotent_guards_unchanged(self):
        _insert_event(683, status="running")
        _insert_task("t_id", 683, status="running", created_offset_s=-5)

        service.fail_task("t_id", "first", exit_code=-1)
        first = _task_fields("t_id")
        service.fail_task("t_id", "second replay", exit_code=-1)
        after = _task_fields("t_id")

        assert first["result_text"] == after["result_text"], "幂等跳过不得改写已落库失败原因"

    def test_transient_retry_exhausted_still_has_result_text(self):
        _insert_event(684, status="running")
        _insert_task("t_tr2", 684, status="running", created_offset_s=-5)

        service.fail_task("t_tr2", "upstream 5xx", exit_code=-1)

        f = _task_fields("t_tr2")
        assert f["result_text"], "耗尽判死路径也必须有 result_text"
        assert "upstream" in f["result_text"]


class TestFriendlyFailureHint:

    def test_engine_cli_incompatible(self):
        hint, action = service.friendly_failure_hint({
            "errors": '["engine exit_code=1, errors: SQLiteError: no such column: replacement_seq"]',
            "result_text": "",
            "stderr": "",
            "exit_code": 1,
        })
        assert "引擎执行异常" in hint
        assert action and "检查" in action

    def test_timeout(self):
        hint, action = service.friendly_failure_hint({
            "errors": '["task timed out after 3600s"]',
            "result_text": "",
            "stderr": "",
            "exit_code": -1,
        })
        assert "超时" in hint
        assert action

    def test_token_expired(self):
        hint, action = service.friendly_failure_hint({
            "errors": '[{"error_code": "TOKEN_EXPIRED", "message": "user token expired or revoked"}]',
            "result_text": "TOKEN_EXPIRED",
            "stderr": "",
            "exit_code": -1,
        })
        assert "授权" in hint or "token" in hint.lower()
        assert "重新授权" in action

    def test_no_token(self):
        hint, action = service.friendly_failure_hint({
            "errors": '[{"error_code": "NO_TOKEN_AVAILABLE"}]',
            "result_text": "",
            "stderr": "",
            "exit_code": -1,
        })
        assert "凭据" in hint
        assert action

    def test_unknown_error_fallback(self):
        hint, action = service.friendly_failure_hint({
            "errors": '["weird custom failure abc"]',
            "result_text": "",
            "stderr": "",
            "exit_code": 2,
        })
        assert "abc" in hint, "兜底应保留原始片段供排障"
        assert "worker" in action or "任务详情" in action

    def test_empty_task_fallback(self):
        hint, action = service.friendly_failure_hint(None)
        assert hint and action


class TestFormatChatFailureText:

    def test_failure_non_empty_suffix(self):
        from src.domains.runtime.routes.chat import _format_chat_failure_text
        _insert_event(685, status="running")
        _insert_task("t_cv", 685, status="running", created_offset_s=-5)
        service.fail_task(
            "t_cv",
            "engine exit_code=1, errors: SQLiteError: no such column: replacement_seq",
            exit_code=1,
        )

        text = _format_chat_failure_text("t_cv")

        assert text.startswith("查询失败：")
        assert len(text) > len("查询失败：")
        assert not text.endswith(("查询失败：", "查询失败: ", "：", " "))
        assert "；" in text and text.split("；")[-1].strip(), "必须带行动建议"

    def test_unknown_task_id_has_stable_message(self):
        from src.domains.runtime.routes.chat import _format_chat_failure_text
        text = _format_chat_failure_text("t_does_not_exist")
        assert text.startswith("查询失败：")
        assert text.rstrip("：") != "查询失败"
        assert len(text) > len("查询失败：")

    def test_no_regression_completed_path(self):
        _insert_event(686, status="running")
        _insert_task("t_ok", 686, status="running", created_offset_s=-5)

        service.update_task_status(
            "t_ok", "completed", exit_code=0,
            result_text="结论：任务完成，PR #5 已合入")

        f = _task_fields("t_ok")
        assert f["result_text"] == "结论：任务完成，PR #5 已合入"
        assert f["exit_code"] == 0
        from src.domains.runtime.routes.chat import _format_chat_failure_text
        tk = service.get_task("t_ok")
        assert not (tk or {}).get("result_text", "").startswith("查询失败")
