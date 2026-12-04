"""Issue #5981：PR 审查派发锚点与 pulls head 竞态。

覆盖验收口径：
1. 执行前以 `pulls get` 的 head 为准核对 env/worktree 锚点，不一致时刷新 worktree
   并同步 env 锚点后继续（锚点 = 执行时 pulls head）；
2. head 漂移自动重派一次（上限一次，防活锁）；
3. 兜底无法对齐时不产出 finding，PR 回帖注明期望锚点 sha 与实际 pulls head sha；
4. 入队/执行/重派链路记录锚点与漂移事件（可观测）。

跑法：``python3 -m pytest -q tests/runtime/test_issue_5981_review_anchor_drift.py``
"""
from __future__ import annotations

import subprocess

import pytest

from src.domains.runtime.engine import repogit
from src.domains.runtime.engine import review_anchor

RK = "gitcode:owner/repo"
ISSUE = "5981"
PR = "11769"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _commit(src, name, content):
    (src / name).write_text(content, encoding="utf-8")
    assert _git(["add", name], str(src)).returncode == 0
    r = _git(["commit", "-m", f"add {name}"], str(src))
    assert r.returncode == 0, r.stderr
    return _git(["rev-parse", "HEAD"], str(src)).stdout.strip()


@pytest.fixture
def src_repo(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    assert _git(["init", "-b", "main"], str(src)).returncode == 0
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(["add", "-A"], str(src))
    assert _git(["commit", "-m", "init"], str(src)).returncode == 0
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    repogit.clear_worktree_failure()
    yield src
    repogit.clear_worktree_failure()


def _head(wt):
    return repogit.worktree_head_sha(wt)


# ---------------------------------------------------------------- 纯函数判定


def test_evaluate_anchor_detects_drift():
    drift = review_anchor.evaluate_anchor("a" * 40, "b" * 40)
    assert drift["drift"] is True
    assert drift["live_resolved"] is True
    same = review_anchor.evaluate_anchor("a" * 12, "a" * 40)
    assert same["drift"] is False, "短 sha 前缀一致不得判漂移"


def test_fallback_comment_contains_expected_and_actual_sha():
    body = review_anchor.compose_fallback_comment(
        "82ad380c" + "0" * 32, "ff9cfdb6" + "0" * 32,
        pr_number=PR, reason="delivery_head_unrefreshable")
    assert "82ad380c" in body
    assert "ff9cfdb6" in body
    assert "finding" in body
    assert "pulls head" in body


def test_sync_env_anchor_updates_review_head_sha():
    env = {"GRAPE_REVIEW_HEAD_SHA": "a" * 40}
    changed = review_anchor.sync_env_anchor(
        env, {"aligned": True, "sha": "b" * 40, "ref": "feat/issue-5981"})
    assert env["GRAPE_REVIEW_HEAD_SHA"] == "b" * 40
    assert env["GRAPE_REVIEW_HEAD_REF"] == "feat/issue-5981"
    assert changed == {"previous": "a" * 40, "live": "b" * 40}
    # 未对齐的 delivery_info 不得写进 env（避免 env 声称 X、工作区实际 Y）
    env2 = {"GRAPE_REVIEW_HEAD_SHA": "a" * 40}
    assert review_anchor.sync_env_anchor(env2, {"aligned": False, "sha": "b" * 40}) == {}
    assert env2["GRAPE_REVIEW_HEAD_SHA"] == "a" * 40


# ---------------------------------------------------------------- 执行前刷新锚点


def test_execution_refreshes_anchor_to_live_head(src_repo, monkeypatch):
    """入队锚点落后于执行时 pulls head → 工作区/交付 env 刷新到 live head 并记录漂移。"""
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    _state = {"sha": init_sha}
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda repo_key, pr_number, token="": {
                            "sha": _state["sha"], "ref": "main", "reason": ""})
    wt = repogit.ensure_issue_worktree(
        RK, "qa", ISSUE, delivery_sha=init_sha, pr_number=PR)
    assert _head(wt) == init_sha

    live_sha = _commit(src_repo, "b.txt", "v2\n")
    _state["sha"] = live_sha
    recorded = {}
    monkeypatch.setattr(
        "src.api.event_store.merge_event_payload",
        lambda seq, payload: recorded.update(payload))

    info: dict = {}
    wt2 = repogit.ensure_issue_worktree(
        RK, "qa", ISSUE, delivery_sha=init_sha, delivery_ref="main",
        pr_number=PR, delivery_info=info, event_seq=12345)

    assert wt2 == wt
    assert _head(wt2) == live_sha, "工作区锚点必须刷新到执行时 pulls head"
    assert info.get("aligned") is True
    assert info.get("sha") == live_sha
    assert info.get("anchor_drift") is True
    assert info.get("anchor_expected_sha") == init_sha
    assert info.get("anchor_actual_sha") == live_sha

    obs = recorded.get(review_anchor.OBS_KEY_ANCHOR_DRIFT)
    assert obs and obs["expected_sha"] == init_sha and obs["actual_sha"] == live_sha

    env = {"GRAPE_REVIEW_HEAD_SHA": init_sha}
    review_anchor.sync_env_anchor(env, info)
    assert env["GRAPE_REVIEW_HEAD_SHA"] == live_sha, "env 锚点须同步到执行时 pulls head"


def test_aligned_anchor_does_not_record_drift(src_repo, monkeypatch):
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda repo_key, pr_number, token="": {
                            "sha": init_sha, "ref": "main", "reason": ""})
    recorded = {}
    monkeypatch.setattr(
        "src.api.event_store.merge_event_payload",
        lambda seq, payload: recorded.update(payload))
    info: dict = {}
    repogit.ensure_issue_worktree(
        RK, "qa", ISSUE, delivery_sha=init_sha, pr_number=PR,
        delivery_info=info, event_seq=1)
    assert info.get("anchor_drift") is False
    assert review_anchor.OBS_KEY_ANCHOR_DRIFT not in recorded


# ---------------------------------------------------------------- 自动重派一次 + 兜底


def test_drift_unrecoverable_auto_redispatches_once_then_raises_fallback(
        src_repo, monkeypatch):
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    bad_sha = "0" * 40
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda repo_key, pr_number, token="": {
                            "sha": bad_sha, "ref": "no-such-branch", "reason": ""})
    calls = []
    monkeypatch.setattr(repogit, "ensure_delivery_commit", lambda *a, **k: (
        calls.append(a) or {"ok": False, "readonly": False,
                            "reason": "delivery_sha_unreachable",
                            "attempts": [], "fetched": ""}))
    recorded = {}
    monkeypatch.setattr(
        "src.api.event_store.merge_event_payload",
        lambda seq, payload: recorded.update(payload))

    with pytest.raises(repogit.WorkspaceBaselineError) as ei:
        repogit.ensure_issue_worktree(
            RK, "qa", ISSUE, delivery_sha=init_sha, delivery_ref="main",
            pr_number=PR, event_seq=222)

    err = ei.value
    assert err.anchor_fallback is True
    assert err.anchor.get("anchor_expected_sha") == init_sha
    assert err.anchor.get("anchor_actual_sha") == bad_sha
    assert err.anchor.get("anchor_redispatch_count") == 1
    assert len(calls) == 2, "漂移无法对齐须自动重派一次（上限一次）"
    redispatch = recorded.get(review_anchor.OBS_KEY_ANCHOR_REDISPATCH)
    assert redispatch and redispatch["attempt"] == 1


def test_fallback_comment_posted_via_pr_channel(monkeypatch):
    captured = {}

    def _fake_post(repository, pr_number, result_text, bot_token, agent_type,
                   repo_key="", **kwargs):
        captured.update(repository=repository, pr_number=pr_number,
                        body=result_text, agent_type=agent_type, repo_key=repo_key)

    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._post_result_to_pr", _fake_post)
    ok = review_anchor.post_fallback_pr_comment(
        RK, "owner/repo", PR, "a" * 40, "b" * 40,
        reason="delivery_head_unrefreshable", token="")
    assert ok is True
    assert captured["pr_number"] == PR
    assert "a" * 40 in captured["body"] and "b" * 40 in captured["body"]
    assert captured["agent_type"] == "qa"