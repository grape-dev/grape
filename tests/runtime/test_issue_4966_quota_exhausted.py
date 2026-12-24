"""Issue #4966：模型配额耗尽（429/42901）归类 quota_exhausted（不可重试）。

根因：配额耗尽文案被 `upstream_transient` 的 `too many requests`/`retry` 等
特征命中，平台按「上游瞬时抖动（模型流异常）」自动重试，错误标签误导排查。
公开契约：
  1. 429 + code=42901（含「额度已用完」文案）→ `quota_exhausted`，transient=False；
  2. `retry_transient_task` 返回 False、不安排 Timer、attempts 不增长、任务保持 running；
  3. `task_errors` 出现 QUOTA_EXHAUSTED，不出现 upstream_transient / TRANSIENT_RETRY；
  4. `format_stream_failure_result` 给出可行动文案，且不含「上游瞬时抖动」；
  5. 回归：5xx / 流中断等真正瞬态错误仍可重试。
"""
import json

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import transient_retry as tr

TID = "t_4966_quota"
REPO = "gitcode:issue4966/test"
QUOTA_BODY = (
    '429: {"message":"您当日免费模型Token额度已用完，每日零点刷新额度，'
    '您也可点击 自定义模型 配置您自己的模型API-Key 继续使用","code":"42901"}'
)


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


def _seed_task(status="running", attempts=0, errors=None, event_seq=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, issue_id, attempts, "
            "stream_ended, self_reported, result_text, event_seq, errors, exit_code, started_at) "
            "VALUES (?,?,0,?, 'issue', 'a2a_event', ?, 'x', '', '{}', '{}', '#4966', ?, "
            "0, 0, '', ?, ?, NULL, '2020-01-01T00:00:00+00:00')",
            (TID, "sess-4966", REPO, status, attempts, event_seq,
             json.dumps(errors) if errors else None))
        db.commit()
    return TID


def _task_row():
    with db_lock:
        c = db.cursor()
        return c.execute(
            "SELECT status, attempts, errors, result_text FROM agent_tasks WHERE id=?",
            (TID,)).fetchone()


def _task_errors():
    row = _task_row()
    if row and row[2]:
        try:
            return json.loads(row[2])
        except Exception:
            return []
    return []


# ── 分类：配额耗尽 → quota_exhausted（不可重试）──

@pytest.mark.parametrize("txt", [
    QUOTA_BODY,                                                        # 实测 429 错误体
    '{"message":"quota exhausted for today","code":"42901"}',          # 仅业务码
    "HTTP 429: daily token quota exceeded",                            # 状态码 + 英文配额
    "您当日免费模型Token额度已用完，请稍后再试",                          # 中文额度文案
    "API error: insufficient_quota",                                   # OpenAI 兼容配额码
])
def test_classify_quota_as_non_retryable(txt):
    r = tr.classify_stream_failure(1, txt, has_output=False)
    assert r["error_class"] == tr.QUOTA_EXHAUSTED
    assert r["transient"] is False


def test_quota_wins_over_transient_keywords():
    """文案同时带 retry/too many requests 时仍必须归为配额，不进入重试链路。"""
    txt = QUOTA_BODY + " please retry later, too many requests"
    r = tr.classify_stream_failure(1, txt, has_output=False)
    assert r["error_class"] == tr.QUOTA_EXHAUSTED
    assert r["transient"] is False


@pytest.mark.parametrize("txt", [
    "upstream 502 Bad Gateway",
    "connection reset by peer",
    "model stream aborted mid-turn",
    "HTTP 503 Service Unavailable",
    # 边界：429 但无限流固定关键词/无配额证据 → 不判配额，仍瞬态可重试
    "HTTP 429 slow down",
    "HTTP 429 Too Many Requests",
])
def test_regression_transient_still_retryable(txt):
    r = tr.classify_stream_failure(-1, txt, has_output=False)
    assert r["transient"] is True
    assert r["error_class"] == tr.TRANSIENT


def test_bare_429_without_quota_evidence_is_not_quota():
    """仅 429 状态码、无 42901/额度/quota 证据 → 不得判配额（Spec 风险项）。"""
    assert tr.is_quota_exhausted_error("HTTP 429 slow down") is False
    assert tr.is_quota_exhausted_error("429") is False
    # 429 + 配额语义 → 仍判配额
    assert tr.is_quota_exhausted_error("HTTP 429: daily token quota exceeded") is True
    assert tr.is_quota_exhausted_error(QUOTA_BODY) is True


# ── 重试决策：不重试、attempt 不增长、无 TRANSIENT_RETRY 记录 ──

def test_retry_transient_task_does_not_retry_quota():
    _seed_task(attempts=0)
    assert tr.retry_transient_task(TID, 1, QUOTA_BODY) is False
    assert _FakeTimer.fired == [], "配额耗尽不得安排退避重试"
    row = _task_row()
    assert row[0] == "running"      # 未进入 requeue（状态由 fail_task 判死）
    assert row[1] == 0, "attempts 不得增长"
    errs = _task_errors()
    assert any(isinstance(e, dict) and e.get("error_code") == "QUOTA_EXHAUSTED"
               and e.get("error_class") == tr.QUOTA_EXHAUSTED for e in errs)
    dumped = json.dumps(errs, ensure_ascii=False)
    assert "upstream_transient" not in dumped
    assert "TRANSIENT_RETRY" not in dumped


def test_quota_exhaustion_not_affected_by_write_evidence():
    """配额是硬错误：即便有写证据也不进入重试（保持判定顺序）。"""
    _seed_task()
    assert tr.retry_transient_task(
        TID, 1, QUOTA_BODY,
        tool_uses=[{"cmd": "curl -X POST https://api.gitcode.com/api/v5/repos/x/y/comments"}],
    ) is False
    assert not _FakeTimer.fired
    assert any(isinstance(e, dict) and e.get("error_code") == "QUOTA_EXHAUSTED"
               for e in _task_errors())


# ── 结果文案：可行动，且不再出现「上游瞬时抖动」──

def test_failure_summary_is_actionable_for_quota():
    text = tr.format_stream_failure_result(
        tr.QUOTA_EXHAUSTED, 0, 3, reason=QUOTA_BODY[:120], exit_code=1)
    assert "当日模型配额已用尽" in text
    assert "零点" in text
    assert "自定义模型" in text
    assert "API-Key" in text
    assert "上游瞬时抖动" not in text
    assert "模型流异常" not in text


def test_failure_summary_transient_unchanged():
    """回归：瞬态耗尽摘要仍保留原「上游瞬时抖动」口径。"""
    text = tr.format_stream_failure_result(
        tr.TRANSIENT, 1, 3, reason="connection reset", exit_code=-1)
    assert "上游瞬时抖动" in text
    assert "自动重试 1/3" in text

# ── 终态落地：fail_task 失败文案可行动（事件 result / result_text）──

def test_fail_task_quota_result_text_is_actionable():
    from src.domains.runtime.event_store import append_event
    from src.domains.runtime.engine import service as svc

    seq = append_event(REPO, "a2a_event", title="issue4966")
    _seed_task(event_seq=seq)
    svc.fail_task(TID, QUOTA_BODY, exit_code=1)

    row = _task_row()
    assert row[0] != "running", "配额耗尽不得停留在重试等待态"
    assert row[1] == 0, "attempts 不增长"
    result_text = row[3] or ""
    assert "当日模型配额已用尽" in result_text
    assert "零点" in result_text
    assert "自定义模型" in result_text
    assert "上游瞬时抖动" not in result_text
    dumped = json.dumps(_task_errors(), ensure_ascii=False)
    assert "QUOTA_EXHAUSTED" in dumped
    assert "upstream_transient" not in dumped
