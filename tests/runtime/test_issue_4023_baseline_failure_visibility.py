import json
import logging
from datetime import datetime, timezone

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service
from src.domains.runtime.engine.repogit import (
    WorkspaceBaselineError, parse_baseline_error_text,
)

REPO = "gitcode:issue4023/test"
PATH = "/root/grape-workspaces/gitcode/grape-dev/grape/issues/3564/coding"
BASELINE_TEXT = (
    "workspace baseline mismatch: issue=#3564 "
    f"path={PATH} expected_baseline=arch-weekly-11-ljt "
    "actual_head=feat/issue-3564@abc123 ahead=2 behind=5 "
    "reason=diverged requested_baseline=main"
)


# 这些用例跑在共享库里（session_manager.db），events.seq 是全局主键。硬编码 seq
# 会被流水线自动生成的回执事件抢占：fail_task 触发 runtime_blocked 回执时按
# max(seq)+1 落库，于是「第 i 次」硬编码的 40240+i 正好被「第 i-1 次」的回执占掉，
# 报 UNIQUE constraint failed: events.seq（且顺序依赖、只在跑过一轮后才红）。
# 改为每轮从当前 MAX(seq) 之后整块预留，块内按 stride 步进，给自动回执留足空位。
_SEQ = {"base": 0}
_SEQ_STRIDE = 1000


def _reserve_seq_base():
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COALESCE(MAX(seq), 0) FROM events")
        _SEQ["base"] = int(c.fetchone()[0] or 0) + _SEQ_STRIDE


def _seq(i=0):
    return _SEQ["base"] + _SEQ_STRIDE * i


@pytest.fixture(autouse=True)
def _isolate():
    _clear_state()
    _wipe()
    _reserve_seq_base()
    yield
    _wipe()
    _clear_state()


def _clear_state():
    with service._baseline_failure_lock:
        service._baseline_failure_state.clear()


def _wipe():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        db.commit()


def _insert_event(seq, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, issue_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (seq, REPO, "a2a_event", status, "#3564"),
        )
        db.commit()


def _insert_task(task_id, seq, issue_id="#3564", status="running"):
    ts = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, "sess-4023", 7, seq, issue_id, REPO, "coding", "p", status, ts),
        )
        db.commit()


def _task_errors(task_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
    return json.loads(row[0]) if row and row[0] else []


def _baseline_error():
    return WorkspaceBaselineError(3564, PATH, "arch-weekly-11-ljt",
                                  "feat/issue-3564@abc123", 2, 5, "diverged", "main")


class TestBaselineErrorFormatting:
    def test_format_one_line_keeps_all_fields_without_truncation(self):
        err = _baseline_error()
        line = err.format_one_line()
        assert line == str(err)
        assert len(line) > 120, "六要素完整文本必然超过旧 120 字符上限"
        for frag in ("issue=#3564", f"path={PATH}",
                     "expected_baseline=arch-weekly-11-ljt",
                     "actual_head=feat/issue-3564@abc123",
                     "ahead=2", "behind=5", "reason=diverged",
                     "requested_baseline=main"):
            assert frag in line
        assert line.endswith("recovery_endpoint=/api/issues/{issue_id}/workspace/reset"), \
            "不得以半截单词结尾"

    def test_requested_baseline_only_appended_when_different(self):
        err = WorkspaceBaselineError(3564, PATH, "arch-weekly-11-ljt",
                                     "feat/issue-3564@abc123", 0, 0, "unreachable")
        line = err.format_one_line()
        assert line == str(err)
        assert "reason=unreachable" in line
        assert "requested_baseline=" not in line

    def test_parse_baseline_text_round_trips_to_dict(self):
        err = _baseline_error()
        assert parse_baseline_error_text(str(err)) == err.to_dict()

    def test_parse_requested_equals_expected_round_trips_to_dict(self):
        err = WorkspaceBaselineError(3564, PATH, "arch-weekly-11-ljt",
                                     "feat/issue-3564@abc123", 2, 5, "diverged")
        parsed = parse_baseline_error_text(str(err))
        assert parsed == err.to_dict()
        assert parsed["requested_baseline"] == "", \
            "requested == expected 时 errors JSON 仍须含 requested_baseline 字段"

    def test_parse_prefix_only_text_is_not_baseline_error(self):
        assert parse_baseline_error_text(
            "workspace baseline mismatch: expected_baseline=arch") == {}
        assert parse_baseline_error_text(
            "workspace baseline mismatch: issue=#3564") == {}
        text, struct = service._format_failure_error(
            "workspace baseline mismatch: expected_baseline=arch")
        assert struct is None
        assert "workspace baseline mismatch:" in text


class TestFailureErrorFormatting:
    def test_baseline_string_kept_full_and_structured(self):
        text, struct = service._format_failure_error(BASELINE_TEXT)
        assert text == BASELINE_TEXT
        assert struct["issue"] == "3564"
        assert struct["expected_baseline"] == "arch-weekly-11-ljt"
        assert struct["actual_head"] == "feat/issue-3564@abc123"
        assert struct["ahead"] == 2 and struct["behind"] == 5
        assert struct["reason"] == "diverged"
        assert struct["requested_baseline"] == "main"

    def test_generic_long_error_truncated_with_marker(self, monkeypatch):
        monkeypatch.setenv("GRAPE_FAILURE_LOG_LIMIT", "400")
        text, struct = service._format_failure_error("x" * 1000)
        assert struct is None
        assert text.startswith("x" * 400)
        assert text.endswith("…(truncated 600 chars)")

    def test_generic_short_error_unchanged(self):
        text, struct = service._format_failure_error("engine crashed")
        assert text == "engine crashed"
        assert struct is None


class TestFailTaskBaselineVisibility:
    def test_task_failed_log_and_structured_errors(self, caplog):
        caplog.set_level(logging.INFO)
        _insert_event(_seq(0))
        _insert_task("t_4023_visible", _seq(0))

        service.fail_task("t_4023_visible", BASELINE_TEXT, exit_code=-1)

        failed = [r.getMessage() for r in caplog.records
                  if r.getMessage().startswith("Task failed:")]
        assert failed, "必须产出 Task failed 日志行"
        msg = failed[-1]
        assert msg.endswith("requested_baseline=main")
        assert "issue=#3564" in msg
        assert f"path={PATH}" in msg
        assert "expected_baseline=arch-weekly-11-ljt" in msg
        assert "actual_head=feat/issue-3564@abc123" in msg
        assert "ahead=2" in msg and "behind=5" in msg
        assert "reason=diverged" in msg

        errors = _task_errors("t_4023_visible")
        # Issue #6696 起，fail_task 会在 errors **最前面**插入一条
        # TERMINATION_ATTRIBUTION（信号终止归因，见 service._fail_task_errors_and_status_update
        # 的 `_term_extra + [_new_err] + _incoming`），所以基线错位记录已不在 [0]。
        # 断言语义不变：基线结构化条目必须落库且字段完整；只是不再假设它的下标。
        baseline = [e for e in errors
                    if isinstance(e, dict)
                    and e.get("error_code") == "WORKSPACE_BASELINE_MISMATCH"]
        assert len(baseline) == 1, \
            f"完整错误应结构化落库且只落一条（JSON 优先），实际 {len(errors)} 条：{errors}"
        rec = baseline[0]
        assert isinstance(rec, dict), "完整错误应结构化落库（JSON 优先）"
        assert rec["issue"] == "3564"
        assert rec["path"] == PATH
        assert rec["expected_baseline"] == "arch-weekly-11-ljt"
        assert rec["requested_baseline"] == "main"
        assert rec["actual_head"] == "feat/issue-3564@abc123"
        assert rec["ahead"] == 2 and rec["behind"] == 5
        assert rec["reason"] == "diverged"
        assert "workspace baseline mismatch" in rec["message"]


def _fail_once(i):
    seq = _seq(i)
    tid = f"t_4023_repeat_{i}"
    _insert_event(seq)
    _insert_task(tid, seq)
    service.fail_task(tid, BASELINE_TEXT, exit_code=-1)


class TestBaselineRepeatAlert:
    def test_third_consecutive_failure_triggers_error_alert(self, caplog):
        caplog.set_level(logging.INFO)
        for i in range(3):
            _fail_once(i)

        alerts = [r for r in caplog.records
                  if "baseline_mismatch_repeat" in r.getMessage()]
        assert len(alerts) == 1, "第 3 次才触发打点，不应重复"
        assert alerts[0].levelno == logging.ERROR, "达阈值须升级 ERROR"
        alert = alerts[0].getMessage()
        assert "issue=#3564" in alert
        assert "reason=diverged" in alert
        assert "count=3" in alert
        assert "threshold=3" in alert

    def test_two_consecutive_failures_do_not_trigger(self, caplog):
        caplog.set_level(logging.INFO)
        for i in range(2):
            _fail_once(i)

        alerts = [r for r in caplog.records
                  if "baseline_mismatch_repeat" in r.getMessage()]
        assert alerts == [], "未达阈值（2<3）不得打点"

    def test_reason_change_resets_consecutive_chain(self):
        for _ in range(2):
            service._record_baseline_failure("3564", "diverged")
        service._record_baseline_failure("3564", "unreachable")
        rec = service._record_baseline_failure("3564", "diverged")
        assert rec["count"] == 1
        assert rec["triggered"] is False

class TestBaselineFailureKeyNormalization:
    def test_success_reset_with_hash_prefix_clears_chain(self):
        for _ in range(2):
            service._record_baseline_failure("3564", "diverged")
        rec = service._record_baseline_failure("3564", "diverged")
        assert rec["count"] == 3
        assert rec["triggered"] is True

        service._reset_baseline_failure("#3564")

        rec = service._record_baseline_failure("3564", "diverged")
        assert rec["count"] == 1, "成功后失败链须清空，再次失败应从 1 重新计数"
        assert rec["triggered"] is False

    def test_issue_key_normalizes_hash_prefix(self):
        assert service._baseline_issue_key("#3564") == "3564"
        assert service._baseline_issue_key("3564") == "3564"
        assert service._baseline_issue_key(" #3564 ") == "3564"
        assert service._baseline_issue_key("") == "-"
        assert service._baseline_issue_key(None) == "-"
