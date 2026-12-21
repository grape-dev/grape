"""Issue #7397：PR 订阅事件正文 head、派发/去重锚点、注入 env 同源。

回归现场：PR #4037 squash 后 `pull_request_updated` 正文 head=bd167ef（squash 前
备份），现场 `pulls get` 与 env 均为 cc94293（真实 tip）。审查会话按正文 sha 搭配旧
worktree 产出「被审 head 与现场权威值不一致（显式失败）」的假失败，废掉一整轮。

这里的回归保证：订阅闸门先以现场 `pulls.get` head 校正正文与去重键，env 注入直接
采信同一权威值（不重复外呼），因此消费方拿到的 `_review_head_sha` / 去重锚点 / env
与现场 head 一致，不再触发上述假失败。
"""
from __future__ import annotations

import pytest

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:XOcto/pr-sub-head-7397"
_PR = 4037
_OLD_SHA = "bd167ef" + "a" * 33
_NEW_SHA = "cc94293" + "b" * 33
_H2_SHA = "e0f1a2b" + "c" * 33


def _clean():
    with db_lock:
        c = db.cursor()
        for table in ("grape_t_pr_review_dedupe_keys", "grape_t_pr_review_dedupe_guard",
                      "events", "agent_tasks", "event_skipped"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key LIKE ?", (f"{_REPO}%",))
            except Exception as e:  # noqa: BLE001 - 缺表的表跳过清理，不影响断言
                print(f"cleanup {table} skipped: {e}")
        db.commit()


@pytest.fixture(autouse=True)
def _setup():
    from src.domains.runtime.vcs.pr_resync import clear_pr_head_authority_cache
    _clean()
    clear_pr_head_authority_cache()
    yield
    _clean()
    clear_pr_head_authority_cache()


def _evt(sha: str = _OLD_SHA) -> dict:
    return {
        "type": "pull_request_updated",
        "repository": "XOcto/pr-sub-head-7397",
        "issue_id": "#0",
        "payload": {
            "pull_request": {
                "number": _PR,
                "head": {"sha": sha, "ref": "feat/issue-4037"},
                "base": {"ref": "weekly-mys"},
            },
        },
    }


def test_gate_uses_live_head_for_dedupe_body_and_env(monkeypatch):
    """squash 后正文 head 滞后：去重键、正文、env 全部收敛到现场 head。"""
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.pipeline import event_pipeline as ep

    calls = []
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda *a, **k: calls.append(1) or {
                            "sha": _NEW_SHA, "ref": "feat/issue-4037", "reason": ""})
    evt = _evt()
    target_branch = ep.resolve_pr_target_branch(evt)
    out = ep._gate_pr_review_matches(
        _REPO, evt, "pull_request_updated", [("scene-A", "qa-cli", [], "", [])])

    assert len(out) == 1
    assert evt["_pr_sub_head_sha"] == _NEW_SHA
    assert evt["_pr_sub_head_sha_source"] == "pulls.get:head.sha"
    payload = evt["payload"]
    # 正文 head 与现场一致，原始值留档供对账
    assert payload["pull_request"]["head"]["sha"] == _NEW_SHA
    assert payload["_review_head_sha"] == _NEW_SHA
    assert payload["recorded_head_sha"] == _OLD_SHA
    assert payload["remote_head_sha"] == _NEW_SHA
    assert payload["head_stale_reason"] == "head_sha_mismatch"
    # 派发/去重锚点与现场 head 同源（不按滞后正文建键）
    dedupe_key = payload["_pr_review_dedupe_keys"]["qa-cli"]
    assert dedupe_key == ep._pr_review_dedupe_key(
        _REPO, _PR, _NEW_SHA, "qa-cli", target_branch)
    # 消费方从 payload 读到的被审 head 也是现场值
    from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
        ensure_pr_review_meta,
    )
    assert ensure_pr_review_meta(dict(payload))["_review_head_sha"] == _NEW_SHA

    # env 注入直接采信同一权威值，不再重复外呼 pulls.get
    env = {}
    ep._inject_issue_pr_env(env, evt, _REPO, "qa")
    assert env["GRAPE_REVIEW_HEAD_SHA"] == _NEW_SHA
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == "pulls.get:head.sha"
    assert len(calls) == 1, f"闸门已解析现场 head，env 不应重复外呼: {len(calls)}"


def test_gate_fail_open_degrades_and_env_marks_degraded(monkeypatch):
    """现场回读失败：不阻断派发，保留 payload 值并显式标注 degraded。"""
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.pipeline import event_pipeline as ep

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda *a, **k: {"sha": "", "ref": "",
                                         "reason": "pr_query_failed: timeout"})
    evt = _evt()
    out = ep._gate_pr_review_matches(
        _REPO, evt, "pull_request_updated", [("scene-A", "qa-cli", [], "", [])])

    assert len(out) == 1, "回读失败不得阻断派发"
    assert evt["_pr_sub_head_sha"] == _OLD_SHA
    assert evt["_pr_sub_head_sha_source"].startswith("payload:degraded:")
    assert "pr_query_failed" in evt["_pr_sub_head_sha_source"]
    payload = evt["payload"]
    assert payload["pull_request"]["head"]["sha"] == _OLD_SHA

    env = {}
    ep._inject_issue_pr_env(env, evt, _REPO, "coding")
    assert env["GRAPE_REVIEW_HEAD_SHA"] == _OLD_SHA
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"].startswith("payload:degraded:")


def test_resolve_pr_subscription_head_annotates_drift(monkeypatch):
    """pr_resync 权威解析复用 head_sync_fields 标注漂移，并缓存现场值。"""
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.vcs import pr_resync

    calls = []
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda *a, **k: calls.append(1) or {
                            "sha": _NEW_SHA, "ref": "feat/issue-4037", "reason": ""})
    first = pr_resync.resolve_pr_subscription_head(
        _REPO, _PR, recorded_sha=_OLD_SHA, head_ref="feat/issue-4037")
    assert first["sha"] == _NEW_SHA
    assert first["source"] == "pulls.get:head.sha"
    assert first["stale"]["head_stale_reason"] == "head_sha_mismatch"

    second = pr_resync.resolve_pr_subscription_head(
        _REPO, _PR, recorded_sha=_OLD_SHA, head_ref="feat/issue-4037")
    assert second["sha"] == _NEW_SHA
    assert len(calls) == 1, "同一 PR 的短窗缓存应复用现场 head"
    # 缓存只存现场解析结果：下一条事件的 recorded 已等于现场值，不得复用上一条
    # 的 recorded 产生假漂移。
    third = pr_resync.resolve_pr_subscription_head(
        _REPO, _PR, recorded_sha=_NEW_SHA, head_ref="feat/issue-4037")
    assert third["sha"] == _NEW_SHA
    assert third["stale"] == {}


def test_cache_rereads_on_new_head_and_push(monkeypatch):
    """更新后的 payload head 与 push 落地新 tip 都必须重新回读，不得沿用缓存旧现场值。"""
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.vcs import pr_resync

    responses = [{"sha": _NEW_SHA, "ref": "feat/issue-4037", "reason": ""},
                 {"sha": _H2_SHA, "ref": "feat/issue-4037", "reason": ""},
                 {"sha": _H2_SHA, "ref": "feat/issue-4037", "reason": ""}]
    calls = []

    def _resolve(*a, **k):
        calls.append(1)
        return responses[len(calls) - 1]

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _resolve)
    first = pr_resync.resolve_pr_subscription_head(
        _REPO, _PR, recorded_sha=_OLD_SHA, head_ref="feat/issue-4037")
    assert first["sha"] == _NEW_SHA

    second = pr_resync.resolve_pr_subscription_head(
        _REPO, _PR, recorded_sha=_H2_SHA, head_ref="feat/issue-4037")
    assert len(calls) == 2, "新 payload head 不应命中旧 recorded 的缓存"
    assert second["sha"] == _H2_SHA, f"不得回退到缓存的旧现场值: {second['sha']}"

    pr_resync.note_push_event(_REPO, {"ref": "refs/heads/feat/issue-4037",
                                      "after": _H2_SHA})
    after_push = pr_resync.resolve_pr_subscription_head(
        _REPO, _PR, recorded_sha=_OLD_SHA, head_ref="feat/issue-4037")
    assert len(calls) == 3, "push 后同一 recorded head 也必须重新回读"
    assert after_push["sha"] == _H2_SHA


def test_degraded_inspector_does_not_reread_and_diverge(monkeypatch):
    """降级后 qa（inspector）不得二次回读：否则 env 现场 head 与正文/锚点旧 head 分叉。"""
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.pipeline import event_pipeline as ep

    calls = []

    def _resolve(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            return {"sha": "", "ref": "", "reason": "pr_query_failed: timeout"}
        return {"sha": _NEW_SHA, "ref": "feat/issue-4037", "reason": ""}

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _resolve)
    evt = _evt()
    out = ep._gate_pr_review_matches(
        _REPO, evt, "pull_request_updated", [("scene-A", "qa-cli", [], "", [])])
    assert len(out) == 1
    assert len(calls) == 1, "闸门降级只回读一次"

    env = {}
    ep._inject_issue_pr_env(env, evt, _REPO, "qa")
    assert len(calls) == 1, "qa inspector 在降级结果上不得二次回读"
    # 正文、锚点、env 三处同源：均为 payload 旧 head。
    assert env["GRAPE_REVIEW_HEAD_SHA"] == _OLD_SHA
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"].startswith("payload:degraded:")
    assert evt["_pr_sub_head_sha"] == _OLD_SHA
    assert evt["payload"]["pull_request"]["head"]["sha"] == _OLD_SHA
