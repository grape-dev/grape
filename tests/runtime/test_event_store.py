import pytest

from src.domains.runtime.event_store import parse_agent_output_json, evaluate_agent_output


class TestParseAgentOutputJson:
    def test_parses_valid_block(self):
        text = "处理完成。\n```json\n{\"actions\": [\"labeled:bug\"], \"conclusion\": \"分类为 bug\", \"artifacts\": [], \"next_step\": \"\", \"issue_summary\": \"s\"}\n```"
        out = parse_agent_output_json(text)
        assert out and out["actions"] == ["labeled:bug"]
        assert out["conclusion"] == "分类为 bug"

    def test_rejects_no_block(self):
        assert parse_agent_output_json("无 JSON 块") is None

    def test_rejects_wrong_shape(self):
        assert parse_agent_output_json('{"foo": "bar"}') is None

    def test_rejects_invalid_json(self):
        assert parse_agent_output_json('{"actions": [' + chr(0x1F600) + '}') is None


class TestEvaluatePrefersJson:
    def test_json_block_wins(self):
        text = "分析完毕。{\"actions\": [], \"conclusion\": \"确定是内存泄漏\", \"artifacts\": [], \"next_step\": \"\", \"issue_summary\": \"\"}"
        has, result = evaluate_agent_output("issue", [], text)
        assert has and result == "确定是内存泄漏"

    def test_fallback_to_regex(self):
        has, result = evaluate_agent_output("issue", [], "已回复该 Issue 并标记完成")
        assert has and "已回复" in result


class TestBuildPromptContract:
    def test_prompt_includes_output_requirement(self):
        from src.kernel.prompt_builder import build_devops_agent_prompt
        evt = {"type": "issue_opened", "repository": "owner/repo", "payload": {"issue": {"number": 5, "title": "t", "body": "b"}}, "source": "gitcode", "issue_id": "#5"}
        prompt = build_devops_agent_prompt(evt, [], "", ["issue"])
        assert "## Task Completion" in prompt
        assert "issue_summary" in prompt


def test_get_issue_visible_skipped_filters_reasons_and_limits(monkeypatch):
    import contextlib
    import sqlite3

    from src.domains.runtime import event_store

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE event_skipped ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, repo_key TEXT DEFAULT '', "
        "issue_id TEXT DEFAULT '', event_type TEXT DEFAULT '', reason TEXT DEFAULT '', "
        "detail TEXT DEFAULT '', created_at TEXT DEFAULT '')"
    )
    conn.executemany(
        "INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail, created_at) "
        "VALUES (?,?,?,?,?,?)",
        [
            ("r1", "#42", "a2a_event", "user_cancel", "d1", "2026-01-01"),
            ("r1", "42", "a2a_event", "user_resume", "d2", "2026-01-02"),
            ("r1", "#42", "a2a_event", "other_reason", "d3", "2026-01-03"),
            ("r2", "#42", "a2a_event", "user_cancel", "d4", "2026-01-04"),
            ("r1", "#42", "a2a_event", "user_confirm_done", "d5", "2026-01-05"),
        ],
    )
    conn.commit()
    monkeypatch.setattr(event_store, "db", conn)
    monkeypatch.setattr(event_store, "db_lock", contextlib.nullcontext())
    try:
        rows = event_store.get_issue_visible_skipped("r1", "#42", limit=10)
        assert [row["detail"] for row in rows] == ["d5", "d2", "d1"]
        assert {row["reason"] for row in rows} <= set(
            event_store.ISSUE_DETAIL_VISIBLE_SKIP_REASONS)
        assert rows[0] == {
            "reason": "user_confirm_done",
            "event_type": "a2a_event",
            "detail": "d5",
            "created_at": "2026-01-05",
        }
        assert [row["detail"] for row in
                event_store.get_issue_visible_skipped("r1", "#42", limit=1)] == ["d5"]
        assert event_store.get_issue_visible_skipped("", "#42") == []
    finally:
        conn.close()


def test_get_issue_visible_skipped_propagates_db_errors(monkeypatch):
    import contextlib

    from src.domains.runtime import event_store

    class BrokenConnection:
        def cursor(self):
            raise RuntimeError("db down")

    monkeypatch.setattr(event_store, "db", BrokenConnection())
    monkeypatch.setattr(event_store, "db_lock", contextlib.nullcontext())
    with pytest.raises(RuntimeError, match="db down"):
        event_store.get_issue_visible_skipped("r1", "#42")
