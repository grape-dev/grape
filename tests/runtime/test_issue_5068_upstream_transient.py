"""Issue #5068：上游瞬时抖动（模型流异常）分类、指数退避预算与结构化失败原因。

覆盖：
① network error / task_start 重试耗尽归入 upstream_transient，永久错误不命中；
② 指数退避初始间隔 / 最大间隔 / 总预算可配置，退避期间任务保持存活；
③ 预算耗尽写结构化 TRANSIENT_RETRY_EXHAUSTED（retryable + 建议动作）；
④ failure_info 落 retryable / suggested_action / error_class，旧结构降级；
⑤ fail_task 耗尽判死时事件 failure_info 可直接区分可重试 / 需人工介入。
"""
import json

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service as svc
from src.domains.runtime.engine import transient_retry as tr

TID = "t_5068_transient"
REPO = "gitcode:issue5068/test"


class _FakeTimer:
    fired = []

    def __init__(self, delay, fn, args=None, kwargs=None):
        self.delay, self.fn, self.args = delay, fn, args or ()
        self.daemon = False

    def start(self):
        _FakeTimer.fired.append((self.delay, self.args))

    def cancel(self):
        pass


@pytest.fixture(autouse=True)
def _fixture(monkeypatch):
    monkeypatch.setattr(tr.threading, "Timer", _FakeTimer)
    _FakeTimer.fired.clear()
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id=?", (TID,))
            c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        except Exception:
            pass
        db.commit()


def _seed_task(status="running", attempts=0, errors=None, event_seq=None,
               result_text=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, attempts, "
            "stream_ended, self_reported, result_text, event_seq, errors, exit_code, started_at) "
            "VALUES (?,?,0,?, 'issue', 'issue_opened', ?, 'x', '', '{}', '{}', '#0', ?, "
            "0, 0, ?, ?, ?, NULL, '2020-01-01T00:00:00+00:00')",
            (TID, "sess-5068", REPO, status, attempts, result_text, event_seq,
             json.dumps(errors) if errors else None))
        db.commit()
    return TID


def _task_row():
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, attempts, exit_code, result_text, errors "
            "FROM agent_tasks WHERE id=?", (TID,)).fetchone()


def _task_errors():
    row = _task_row()
    if row and row[4]:
        try:
            return json.loads(row[4])
        except Exception:
            return []
    return []


# ── ① 分类：网络抖动可重试，永久错误不命中 ───────────────────────────

@pytest.mark.parametrize("txt", [
    "network error",
    "task_start failed after 3 retries (network error)",
    "network connection dropped",
    "request failed: upstream disconnected",
    "stream aborted unexpectedly",
    "connection reset by peer",
    "HTTPSConnectionPool: Read timed out",
])
def test_network_errors_classified_transient(txt):
    r = tr.classify_stream_failure(-1, txt, has_output=False)
    assert r["transient"] and r["error_class"] == tr.TRANSIENT


@pytest.mark.parametrize("txt,cls", [
    ("Model not found: gpt-x", tr.CONFIG_ERROR),
    ("401 unauthorized: token expired", tr.AUTH_CONFIG),
    ("tests failed: 2 errors in suite", tr.TASK_FAILURE),
    ("database capacity planning doc", tr.TASK_FAILURE),
])
def test_permanent_errors_not_transient(txt, cls):
    r = tr.classify_stream_failure(-1, txt, has_output=True)
    assert not r["transient"] and r["error_class"] == cls


# ── ② 指数退避可配置，退避期间任务保持存活 ───────────────────────────

def test_retry_schedules_configurable_exponential_backoff(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_BASE", 2)
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX_DELAY", 100)
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_BUDGET", 900)
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 5)
    for attempts, expected in ((0, 2), (1, 4), (2, 8)):
        _clean()
        _seed_task(attempts=attempts)
        assert tr.retry_transient_task(TID, -1, "network error") is True
        assert _FakeTimer.fired[-1][0] == expected
        row = _task_row()
        assert row[0] == "running" and row[2] is None  # 退避中未写终态


def test_max_delay_caps_single_backoff(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_BASE", 10)
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX_DELAY", 15)
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_BUDGET", 0)  # 不限总预算
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 10)
    _seed_task(attempts=3)
    assert tr.retry_transient_task(TID, -1, "network error") is True
    assert _FakeTimer.fired[-1][0] == 15


def test_zero_budget_means_unlimited(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_BASE", 10)
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX_DELAY", 300)
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_BUDGET", 0)
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 10)
    _seed_task(attempts=2)
    assert tr.retry_transient_task(TID, -1, "network error") is True
    assert _FakeTimer.fired


# ── ③ 预算耗尽：结构化原因 + 可重试建议 ─────────────────────────────

def test_retry_budget_exhaustion_records_structured_reason(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_BASE", 10)
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX_DELAY", 100)
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_BUDGET", 15)
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 10)
    _seed_task(attempts=2)  # 累计退避 10+20+40=70 > 15 → 预算耗尽
    assert tr.retry_transient_task(TID, -1, "network error") is False
    assert not _FakeTimer.fired
    errs = _task_errors()
    exhausted = next(e for e in errs
                     if isinstance(e, dict)
                     and e.get("error_code") == "TRANSIENT_RETRY_EXHAUSTED")
    assert exhausted["budget_exhausted"] is True
    assert exhausted["retryable"] is True
    assert exhausted["suggested_action"] == tr.ACTION_REDISPATCH
    assert exhausted["error_class"] == tr.TRANSIENT


def test_retry_max_exhaustion_keeps_retryable_true(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_BUDGET", 900)
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 1)
    _seed_task(attempts=1)
    assert tr.retry_transient_task(TID, -1, "network error") is False
    exhausted = next(e for e in _task_errors()
                     if isinstance(e, dict)
                     and e.get("error_code") == "TRANSIENT_RETRY_EXHAUSTED")
    assert exhausted["budget_exhausted"] is False
    assert exhausted["retryable"] is True


def test_format_result_marks_retryable_vs_manual():
    transient = tr.format_stream_failure_result(
        tr.TRANSIENT, 2, 2, "network error", exit_code=-1)
    assert "可重试" in transient and "重新派发" in transient
    permanent = tr.format_stream_failure_result(
        tr.CONFIG_ERROR, 0, 2, "Model not found", exit_code=1)
    assert "不可重试" in permanent and "人工介入" in permanent


# ── ④ failure_info 结构化字段与旧事件降级 ────────────────────────────

def test_failure_info_retryable_for_transient():
    from src.domains.runtime.agents.failure_info import failure_info_for_exit
    fi = failure_info_for_exit(
        ["task_start failed after 3 retries (network error)"], "", -1)
    assert fi["error_class"] == tr.TRANSIENT
    assert fi["retryable"] is True
    assert fi["suggested_action"] == tr.ACTION_REDISPATCH
    assert fi["action_label"] == "可重新派发"


def test_failure_info_manual_for_permanent():
    from src.domains.runtime.agents.failure_info import failure_info_for_exit
    fi = failure_info_for_exit(["Model not found: gpt-x"], "", 1)
    assert fi["error_class"] == tr.CONFIG_ERROR
    assert fi["retryable"] is False
    assert fi["suggested_action"] == tr.ACTION_MANUAL


def test_parse_legacy_failure_info_has_no_retryable():
    from src.domains.runtime.agents.failure_info import parse_failure_info
    parsed = parse_failure_info(
        '{"error_type":"ProcessKilled","phase":"terminated","message":"killed"}')
    assert parsed["error_type"] == "ProcessKilled"
    assert "retryable" not in parsed  # 旧事件缺省 → 前端降级原文案


def test_parse_preserves_structured_retry_fields():
    from src.domains.runtime.agents.failure_info import parse_failure_info
    parsed = parse_failure_info(json.dumps({
        "error_type": "ProcessKilled", "phase": "terminated",
        "message": "task_start failed after 3 retries (network error)",
        "error_class": tr.TRANSIENT, "retryable": True,
        "suggested_action": tr.ACTION_REDISPATCH,
        "action_label": "可重新派发",
    }))
    assert parsed["error_class"] == tr.TRANSIENT
    assert parsed["retryable"] is True
    assert parsed["suggested_action"] == tr.ACTION_REDISPATCH


# ── ⑤ fail_task 耗尽判死：事件 failure_info 可区分两类 ────────────────

def test_fail_task_exhausted_writes_retryable_failure_info(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 1)
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_BUDGET", 900)
    from src.api.event_store import append_event
    seq = append_event(REPO, "issue_opened", title="issue5068")
    _seed_task(attempts=1, event_seq=seq)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET status='running' WHERE seq=?", (seq,))
        db.commit()
    svc.fail_task(TID, "task_start failed after 3 retries (network error)", exit_code=-1)
    assert _task_row()[0] == "failed"
    with db_lock:
        row = db.cursor().execute(
            "SELECT result, failure_info FROM events WHERE seq=?", (seq,)).fetchone()
    fi = json.loads(row[1])
    assert "上游瞬时抖动" in (row[0] or "")
    assert fi["error_class"] == tr.TRANSIENT
    assert fi["retryable"] is True
    assert fi["suggested_action"] == tr.ACTION_REDISPATCH


def test_fail_task_exhausted_config_error_marks_manual(monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "GRAPE_TRANSIENT_RETRY_MAX", 0)
    from src.api.event_store import append_event
    seq = append_event(REPO, "issue_opened", title="issue5068-config")
    _seed_task(attempts=0, event_seq=seq)
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET status='running' WHERE seq=?", (seq,))
        db.commit()
    svc.fail_task(TID, "Model not found: gpt-x", exit_code=1)
    with db_lock:
        row = db.cursor().execute(
            "SELECT failure_info FROM events WHERE seq=?", (seq,)).fetchone()
    fi = json.loads(row[0])
    assert fi["error_class"] == tr.CONFIG_ERROR
    assert fi["retryable"] is False
    assert fi["suggested_action"] == tr.ACTION_MANUAL