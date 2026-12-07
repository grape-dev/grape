"""Issue #6139：通知统一入口 + 失败终态 error 通知回归。

覆盖三件事：
1. 会话模板写入唯一实现 ``notify._write_conv_note``，三族（task / awaiting /
   pending_review）文案与旧版逐字对齐；
2. 三份通知协程收敛到同一实现（``_run_notify_event``）：一次调用只扇出一次，
   计数值口径一致；
3. ``fail_task`` 终态失败只通知一次：归属人优先、无归属人兜底仓库群，
   ``FAILURE_ALERTED{epoch}`` 标记幂等（重派后才允许再发）。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from src.domains.runtime.im import notify as im_notify
from src.domains.runtime.engine import service
from src.kernel.session_manager import db, db_lock


def _run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ 会话模板

def test_write_conv_note_templates(monkeypatch):
    """三族模板与旧协程逐字对齐（标题/仓库/正文位置一致）。"""
    import src.kernel.session_manager as sm

    captured: dict = {}

    def _fake_add(conv_id, role, text):
        captured.update({"conv_id": conv_id, "role": role, "text": text})

    monkeypatch.setattr(sm, "add_message", _fake_add)

    assert im_notify._write_conv_note(
        "conv-1", "task", issue_number=11, repo_key="gitcode:org/test",
        body="请到任务中心『去对话』查看并处理。你的第一条回复将创建会话。") is True
    assert captured["role"] == "agent"
    assert "📋 任务已分配 · Issue #11" in captured["text"]
    assert "仓库: org/test" in captured["text"]
    assert "请到任务中心" in captured["text"]

    assert im_notify._write_conv_note(
        "conv-2", "awaiting", issue_number=12, repo_key="gitcode:org/test",
        issue_title="火警演练", body="请提供部署环境清单") is True
    assert "❓ 需要你补充信息 · Issue #12" in captured["text"]
    assert "标题: 火警演练" in captured["text"]
    assert "请提供部署环境清单" in captured["text"]

    assert im_notify._write_conv_note(
        "conv-3", "pending_review", issue_number=13, repo_key="gitcode:org/test",
        issue_title="火警演练", body="请确认是否合并\n\n参考: PR#13") is True
    assert "🔎 需要你审核确认 · Issue #13" in captured["text"]
    assert "请确认是否合并" in captured["text"]
    assert "参考: PR#13" in captured["text"]

    assert im_notify._write_conv_note("", "task") is False
    assert im_notify._write_conv_note("conv-4", "unknown", body="x") is False


# ------------------------------------------------------------------ 三族统一入口

def _fake_notify_user(monkeypatch, result):
    calls: list[tuple] = []

    async def _fake(user_id, kind, text, **kwargs):
        calls.append((user_id, kind, text, kwargs))
        return result

    monkeypatch.setattr(im_notify, "notify_user", _fake)
    return calls


def _fake_conv_note(monkeypatch):
    calls: list[tuple] = []

    def _fake(conv_id, kind, **kwargs):
        calls.append((conv_id, kind, kwargs))
        return True

    monkeypatch.setattr(im_notify, "_write_conv_note", _fake)
    return calls


_FAMILY_CALLS = {
    "task": lambda ic: ic._run_notify(
        None, None, "uuid-1", "conv-1", "", "任务描述", "gitcode:org/test", 21, {}),
    "awaiting": lambda ic: ic._run_awaiting_notify(
        None, None, "uuid-1", "conv-1", "", "补充信息", "gitcode:org/test", 22, {},
        "标题"),
    "pending_review": lambda ic: ic._run_pending_review_notify(
        None, None, "uuid-1", "conv-1", "", "请审核", "PR#22", "gitcode:org/test", 23, {},
        "标题"),
}


@pytest.mark.parametrize("family", sorted(_FAMILY_CALLS))
def test_three_families_share_single_entry(family, monkeypatch):
    import src.domains.runtime.issues_center as ic

    conv_notes = _fake_conv_note(monkeypatch)
    calls = _fake_notify_user(monkeypatch, {"sent": ["wecom"], "failed": [], "skipped": {}})
    monkeypatch.setattr(ic, "_resolve_pr_titles", lambda *a, **k: [])
    ic._IM_NOTIFY_COUNTERS.clear()

    _run(_FAMILY_CALLS[family](ic))

    assert len(calls) == 1, calls
    assert calls[0][1] == family
    assert calls[0][0] == "uuid-1"
    assert len(conv_notes) == 1 and conv_notes[0][0] == "conv-1"
    assert ic.get_im_notify_counters().get("sent_ok") == 1


# ------------------------------------------------------------------ 失败终态通知

def _wipe():
    with db_lock:
        db.cursor().execute("DELETE FROM agent_tasks")
        db.commit()


@pytest.fixture(autouse=True)
def _clean_tasks():
    _wipe()
    yield
    _wipe()


def _insert_task(task_id, event_seq=700, issue_id="#42",
                 repo_key="gitcode:test/repo", agent_type="coding", status="running"):
    ts = datetime.now(timezone.utc).isoformat()
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, issue_id, "
            "repo_key, agent_type, prompt, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, "sess-1", 1, event_seq, issue_id, repo_key, agent_type,
             "p", status, ts))
        db.commit()


def _task_row(task_id="t_6139a", event_seq=700):
    return {"id": task_id, "event_seq": event_seq, "repo_key": "gitcode:test/repo",
            "issue_id": "#42", "agent_type": "coding"}


def _patch_side_channels(monkeypatch, owner_uid, *, owner_queued=True,
                         group_queued=1):
    """隔离归属解析 / 链接 / 节点名，只保留通知调用本身可断言。"""
    import src.domains.runtime.handoff_guard as hg
    import src.domains.runtime.pipeline.event_pipeline as ep

    monkeypatch.setattr(im_notify, "_issue_owner",
                        lambda repo_key, issue_number: (owner_uid, "conv-1", "标题"))
    monkeypatch.setattr(hg, "event_detail_url", lambda task: "https://web/app/o/r/#event/700")
    monkeypatch.setattr(ep, "get_agent_display_name", lambda name: name)
    sent: list = []
    grouped: list = []

    def _fake_issue_event(repo_key, issue_number, kind, text, **kwargs):
        sent.append({"repo_key": repo_key, "issue_number": issue_number,
                     "kind": kind, "text": text, **kwargs})
        return owner_queued

    def _fake_repo_group(repo_key, kind, text, **kwargs):
        grouped.append({"repo_key": repo_key, "kind": kind, "text": text, **kwargs})
        return {"queued": group_queued,
                "reason": "" if group_queued else "no_binding"}

    monkeypatch.setattr(im_notify, "notify_issue_event", _fake_issue_event)
    monkeypatch.setattr(im_notify, "notify_repo_group", _fake_repo_group)
    return sent, grouped


def test_terminal_failure_notifies_owner_once(monkeypatch):
    _insert_task("t_6139a", event_seq=700)
    sent, grouped = _patch_side_channels(monkeypatch, "uuid-uid")

    out = service._notify_terminal_failure(
        "t_6139a", _task_row(), "engine crashed", -1, "ENGINE_CRASH", "failed")

    assert out["notified"] is True and out["reason"] == "issue_owner"
    assert len(sent) == 1 and sent[0]["kind"] == "error"
    assert sent[0]["issue_number"] == 42
    assert sent[0]["event_url"].endswith("#event/700")
    assert not grouped
    assert service._has_failure_alert_marker("t_6139a", "FAILURE_ALERTED700")

    # 同纪元二次调用：标记幂等，不再发第二次
    out2 = service._notify_terminal_failure(
        "t_6139a", _task_row(), "engine crashed again", -1, "ENGINE_CRASH", "failed")
    assert out2["notified"] is False and out2["reason"] == "already_alerted"
    assert len(sent) == 1


def test_terminal_failure_falls_back_to_repo_group(monkeypatch):
    _insert_task("t_6139b", event_seq=701)
    sent, grouped = _patch_side_channels(monkeypatch, 0)

    out = service._notify_terminal_failure(
        "t_6139b", _task_row("t_6139b", 701), "engine crashed", -1, "", "failed")

    assert out["notified"] is True and out["reason"] == "repo_group"
    assert not sent
    assert len(grouped) == 1 and grouped[0]["kind"] == "error"
    assert service._has_failure_alert_marker("t_6139b", "FAILURE_ALERTED701")


def test_terminal_failure_skips_non_failed_status(monkeypatch):
    sent, grouped = _patch_side_channels(monkeypatch, "uuid-uid")
    out = service._notify_terminal_failure(
        "t_none", _task_row("t_none", 702), "blocked", 1, "", "blocked")
    assert out["notified"] is False and out["reason"] == "non_failed"
    assert not sent and not grouped


def test_terminal_failure_repo_group_not_queued_keeps_retry(monkeypatch):
    """QA Required：兜底 queued=0 落标记会静默丢告警——未入队必须保留可重试。"""
    _insert_task("t_6139c", event_seq=703)
    sent, grouped = _patch_side_channels(monkeypatch, 0, group_queued=0)

    out = service._notify_terminal_failure(
        "t_6139c", _task_row("t_6139c", 703), "engine crashed", -1, "", "failed")

    assert out["notified"] is False and out["reason"] == "no_binding"
    assert len(grouped) == 1
    assert not service._has_failure_alert_marker("t_6139c", "FAILURE_ALERTED703")

    # 入队恢复后重试：标记未被永久占用，仍可补发一次
    sent2, grouped2 = _patch_side_channels(monkeypatch, 0, group_queued=1)
    out2 = service._notify_terminal_failure(
        "t_6139c", _task_row("t_6139c", 703), "engine crashed", -1, "", "failed")
    assert out2["notified"] is True and out2["reason"] == "repo_group"
    assert len(grouped2) == 1
    assert service._has_failure_alert_marker("t_6139c", "FAILURE_ALERTED703")


def test_terminal_failure_owner_not_queued_keeps_retry(monkeypatch):
    """归属人路径未真正派发（schedule 返回 False）同样不落标记、可重试。"""
    _insert_task("t_6139d", event_seq=704)
    sent, grouped = _patch_side_channels(monkeypatch, "uuid-uid", owner_queued=False)

    out = service._notify_terminal_failure(
        "t_6139d", _task_row("t_6139d", 704), "engine crashed", -1, "", "failed")

    assert out["notified"] is False and out["reason"] == "not_queued"
    assert len(sent) == 1
    assert not service._has_failure_alert_marker("t_6139d", "FAILURE_ALERTED704")

    sent2, grouped2 = _patch_side_channels(monkeypatch, "uuid-uid", owner_queued=True)
    out2 = service._notify_terminal_failure(
        "t_6139d", _task_row("t_6139d", 704), "engine crashed", -1, "", "failed")
    assert out2["notified"] is True and out2["reason"] == "issue_owner"
    assert len(sent2) == 1
    assert service._has_failure_alert_marker("t_6139d", "FAILURE_ALERTED704")


def test_failure_alert_marker_atomic_claim():
    """QA Required：标记必须发送前原子抢占，第二抢占者不得重复发送。"""
    _insert_task("t_6139e", event_seq=705)
    marker = "FAILURE_ALERTED705"

    assert service._claim_failure_alert_marker("t_6139e", marker) is True
    assert service._has_failure_alert_marker("t_6139e", marker)
    # 模拟并发第二进程：发送前抢占即被拒（不等发送完成后才发现）
    assert service._claim_failure_alert_marker("t_6139e", marker) is False
    # 回滚后允许补发
    service._release_failure_alert_marker("t_6139e", marker)
    assert not service._has_failure_alert_marker("t_6139e", marker)
    assert service._claim_failure_alert_marker("t_6139e", marker) is True