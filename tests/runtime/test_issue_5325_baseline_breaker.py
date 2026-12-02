"""Issue #5325：同因连续失败熔断必须持久化（跨进程重启 / 换设备累计）。

既有 `_baseline_failure_state` 是进程内字典，换引擎/换设备后各自从 0 计数，
#4373 在 3 台不同引擎反复 `WORKSPACE_BASELINE_MISMATCH` 仍不熔断。本用例锁定：
1. 清空进程内状态（模拟重启/换设备）后，同因失败仍从持久化记录累计并触发熔断；
2. 已达阈值链的持久化标记阻止重复升级（重启后不刷告警/不重复停派）；
3. 成功完成任务作为持久化链截断点，之后失败重新计数，不误伤正常重试；
4. 阈值/窗口可配置，未达阈值不升级。
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src.domains.runtime.engine import repogit, service
from src.kernel.session_manager import db, db_lock

REPO = "gitcode:issue5325/test"
NUM = "5325"
PATH = "/tmp/grape-workspaces/issue-5325/coding"
BASELINE_TEXT = (
    "workspace baseline mismatch: issue=#5325 "
    f"path={PATH} expected_baseline=local-liufei "
    "actual_head=feat/issue-5325@abc123 ahead=1 behind=2 "
    "reason=diverged_unaligned"
)


@pytest.fixture
def breaker_env(monkeypatch):
    calls = {"label": [], "pause": [], "im": [], "metric": 0}

    def _label(repo_key, issue_num, label="needs-human"):
        calls["label"].append((repo_key, str(issue_num), label))
        return "applied"

    def _pause(repo_key, issue_num, reason="needs_human_terminal"):
        calls["pause"].append((repo_key, str(issue_num), reason))
        return "awaiting_input"

    def _im(repo_key, issue_num, reason, count, threshold, detail=""):
        calls["im"].append((repo_key, str(issue_num), reason, count, threshold, detail))
        return "issue_owner"

    monkeypatch.setattr(service, "_mark_issue_needs_human_label", _label)
    monkeypatch.setattr(service, "_notify_baseline_escalation", _im)
    monkeypatch.setattr(repogit, "note_baseline_escalated", lambda: calls.update(
        metric=calls["metric"] + 1))
    monkeypatch.setattr(
        "src.domains.runtime.issues_center.mark_issue_manual_status",
        lambda repo_key, issue_number, reason="needs_human_terminal": _pause(
            repo_key, issue_number, reason))
    monkeypatch.delenv("GRAPE_BASELINE_ESCALATE_THRESHOLD", raising=False)
    monkeypatch.delenv("GRAPE_BASELINE_ESCALATE", raising=False)
    monkeypatch.delenv("GRAPE_BASELINE_REPEAT_THRESHOLD", raising=False)
    monkeypatch.delenv("GRAPE_BASELINE_REPEAT_WINDOW_SECONDS", raising=False)
    yield calls
    _clear_memory()


def _clear_memory():
    """模拟进程重启 / 换设备：清空所有进程内计数状态。"""
    with service._baseline_failure_lock:
        service._baseline_failure_state.clear()


def _wipe():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        db.commit()


@pytest.fixture(autouse=True)
def _isolate():
    _clear_memory()
    _wipe()
    yield
    _wipe()
    _clear_memory()


def _insert_event(seq):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, status, issue_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (seq, REPO, "a2a_event", "running", f"#{NUM}"))
        db.commit()


def _insert_task(task_id, seq, status="running", completed_at=None, runtime_id=7):
    ts = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, prompt, status, created_at, completed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, f"sess-{runtime_id}", runtime_id, seq, f"#{NUM}", REPO,
             "coding", "p", status, ts, completed_at))
        db.commit()


def _fail_once(i, text=BASELINE_TEXT):
    seq = 53250 + i
    tid = f"t_5325_{i}"
    _insert_event(seq)
    _insert_task(tid, seq)
    service.fail_task(tid, text, exit_code=-1)
    return tid


def _task_errors(task_id):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
    return json.loads(row[0]) if row and row[0] else []


class TestPersistentBreaker:
    def test_counts_across_process_restart(self, breaker_env):
        _fail_once(1)
        assert breaker_env["label"] == [], "首次失败未达阈值（2），不得升级"

        # 模拟进程重启 / 换设备：内存归零，但 DB 失败记录仍在
        _clear_memory()
        _fail_once(2)

        assert len(breaker_env["pause"]) == 1, \
            "重启后仍须从持久化记录累计到 2 次并暂停重派"
        assert breaker_env["pause"][0][2] == "needs_human_baseline"
        assert len(breaker_env["label"]) == 1
        assert len(breaker_env["im"]) == 1
        _repo, _issue, _reason, _count, _thr, _detail = breaker_env["im"][0]
        assert _issue == NUM and _count == 2 and _thr == 2, \
            "熔断次数口径必须跨进程累计，而非各自从 0 开始"

    def test_counts_across_device_task_replacement(self, breaker_env):
        _fail_once(1)
        _clear_memory()
        # 换设备：不同 runtime_id + 新 task id
        seq = 53300
        _insert_event(seq)
        _insert_task("t_5325_device2", seq, runtime_id=99)
        service.fail_task("t_5325_device2", BASELINE_TEXT, exit_code=-1)
        assert len(breaker_env["label"]) == 1, \
            "换设备后同 repo+issue+error_type 仍须累计并熔断"

    def test_persisted_marker_prevents_duplicate_escalation_after_restart(
            self, breaker_env):
        _fail_once(1)
        tid2 = _fail_once(2)
        assert len(breaker_env["label"]) == 1
        codes = [e.get("error_code") for e in _task_errors(tid2) if isinstance(e, dict)]
        assert "BASELINE_FAILURE_ESCALATED" in codes, \
            "升级标记必须持久化到失败记录（跨进程识别）"

        _clear_memory()
        _fail_once(3)
        assert len(breaker_env["label"]) == 1, "已升级链重启后不得重复告警/重复停派"
        assert len(breaker_env["pause"]) == 1

    def test_different_reason_not_accumulated(self, breaker_env):
        _fail_once(1)
        _clear_memory()
        _fail_once(2, BASELINE_TEXT.replace(
            "reason=diverged_unaligned", "reason=head_unreachable"))
        assert breaker_env["label"] == [], \
            "持久化侧须按 reason 过滤，不同根因不得合并累计触发熔断"

    def test_count_never_less_than_memory_when_persisted_stale(
            self, breaker_env, monkeypatch):
        monkeypatch.setattr(
            service, "_persisted_baseline_failure_stats",
            lambda *a, **k: {"count": 0, "first_at": 0, "last_at": 0,
                             "escalated": False})
        rec1 = service._record_baseline_failure(
            NUM, "diverged_unaligned", task_id="t1", repo_key=REPO,
            error_type="WORKSPACE_BASELINE_MISMATCH")
        rec2 = service._record_baseline_failure(
            NUM, "diverged_unaligned", task_id="t2", repo_key=REPO,
            error_type="WORKSPACE_BASELINE_MISMATCH")
        assert rec1["count"] == 1 and rec2["count"] == 2, \
            "持久化面不可见本次写入时，计数须与内存取大，不能少计"

    def test_success_completion_resets_persisted_chain(self, breaker_env):
        _fail_once(1)
        # 成功后持久化链截断：完成时间晚于首次失败
        done = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
        _insert_task("t_5325_success", 53350, status="completed", completed_at=done)
        _clear_memory()

        _fail_once(2)
        assert breaker_env["label"] == [], \
            "成功完成任务后同因失败应从 1 重新计数，不得用历史失败误熔断"

    def test_below_configured_threshold_does_not_escalate(
            self, breaker_env, monkeypatch):
        monkeypatch.setenv("GRAPE_BASELINE_ESCALATE_THRESHOLD", "3")
        _fail_once(1)
        _clear_memory()
        _fail_once(2)
        _clear_memory()
        _fail_once(3)
        assert len(breaker_env["label"]) == 1, "阈值 3 时第 3 次才升级"

    def test_escalation_disabled_leaves_no_actions(self, breaker_env, monkeypatch):
        monkeypatch.setenv("GRAPE_BASELINE_ESCALATE", "0")
        _fail_once(1)
        _clear_memory()
        _fail_once(2)
        _fail_once(3)
        assert breaker_env["label"] == [] and breaker_env["im"] == []