"""Issue #6609：pr_number=0 派发卡 target_base_sha unresolved 的解析/重派入口。

覆盖：
1. branch-tip resolver 命中与显式错误（不回落默认分支）；
2. 解析优先级 PR base.sha → 目标分支 tip → 已有快照；
3. pr_number=0 派发走 branch-tip 快照；历史 unresolved 命中后标记重派并清空错误；
4. 纯空载荷保持 skipped；
5. `POST /api/a2a/base-sha/resolve` 返回确定 sha 并回写最近 a2a 事件；
6. 事件回显可见 target_base_sha / source / at / error。
"""
from __future__ import annotations

import types

import pytest

RK = "gitcode:owner/repo"
SHA_PR = "a" * 40
SHA_TIP = "b" * 40
SHA_OLD = "c" * 40
BRANCH = "weekly-mys"


def _tip_resolver(monkeypatch, *, sha=SHA_TIP, ref=BRANCH, error=""):
    import src.domains.runtime.engine.repogit as repogit

    def _fake(repo_key, branch, token=""):
        return {"sha": sha, "ref": ref, "source": "api:branch_tip",
                "error": error}

    monkeypatch.setattr(repogit, "resolve_branch_tip_sha", _fake)
    return _fake


def _ls_remote_result(stdout):
    return types.SimpleNamespace(returncode=0, stdout=stdout, stderr="")


# ---------------------------------------------------------------- branch tip


def test_branch_tip_resolver_hit(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: "https://x/y.git")
    monkeypatch.setattr(repogit, "_branch_lookup_token", lambda repo_key: "tok")
    monkeypatch.setattr(
        repogit, "_run_git",
        lambda *a, **k: _ls_remote_result(f"{SHA_TIP}\trefs/heads/{BRANCH}\n"))
    out = repogit.resolve_branch_tip_sha(RK, BRANCH)
    assert out["sha"] == SHA_TIP
    assert out["error"] == ""


def test_branch_tip_resolver_explicit_errors(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit

    assert repogit.resolve_branch_tip_sha(RK, "")["error"] == "target_branch_unresolved"

    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: "https://x/y.git")
    monkeypatch.setattr(repogit, "_branch_lookup_token", lambda repo_key: "tok")
    monkeypatch.setattr(repogit, "_run_git", lambda *a, **k: None)
    assert repogit.resolve_branch_tip_sha(RK, BRANCH)["error"] == "vcs_unreachable"

    monkeypatch.setattr(
        repogit, "_run_git",
        lambda *a, **k: _ls_remote_result(""))
    assert repogit.resolve_branch_tip_sha(
        RK, BRANCH)["error"] == "target_branch_not_found"


# ---------------------------------------------------------------- priority


def test_resolve_priority_pr_then_tip_then_snapshot():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    pr = resolve_target_base_sha(
        RK, pr_base_sha=SHA_PR, pr_base_ref=BRANCH, target_branch=BRANCH)
    assert pr["target_base_sha"] == SHA_PR
    assert pr["target_base_sha_source"] == "pulls.get:base.sha"

    tip = resolve_target_base_sha(
        RK, target_branch=BRANCH,
        branch_resolver=lambda repo_key, branch: {
            "sha": SHA_TIP, "ref": branch, "source": "api:branch_tip",
            "error": ""})
    assert tip["target_base_sha"] == SHA_TIP
    assert tip["target_base_sha_source"] == "api:branch_tip"

    snap = resolve_target_base_sha(
        RK, target_branch=BRANCH, existing_base_sha=SHA_OLD,
        existing_base_ref=BRANCH,
        branch_resolver=lambda repo_key, branch: {
            "sha": "", "error": "target_branch_not_found"})
    assert snap["target_base_sha"] == SHA_OLD
    assert snap["target_base_sha_source"] == "existing_snapshot"


def test_resolve_failure_returns_explicit_error_never_default_branch():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    no_branch = resolve_target_base_sha(RK)
    assert no_branch["target_base_sha"] == ""
    assert no_branch["target_base_sha_error"] == "target_branch_unresolved"

    not_found = resolve_target_base_sha(
        RK, target_branch=BRANCH,
        branch_resolver=lambda repo_key, branch: {
            "sha": "", "error": "target_branch_not_found"})
    assert not_found["target_base_sha"] == ""
    assert not_found["target_base_sha_error"] == "no_associated_pr"


# ---------------------------------------------------------------- dispatch


def test_build_pr_number_zero_uses_branch_tip(monkeypatch):
    from src.domains.runtime.engine.a2a_sha_authority import build_sha_authority_payload

    _tip_resolver(monkeypatch)
    out = build_sha_authority_payload(
        "建 PR 派发", "", RK, "coding", capture_base=True, target_branch=BRANCH)
    assert out["target_base_sha"] == SHA_TIP
    assert out["target_base_sha_source"] == "api:branch_tip"
    assert out["target_base_sha_unresolved"] is False
    assert out["target_base_sha_error"] == ""


def test_apply_pr_zero_unresolved_refresh_marks_redispatch(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    _tip_resolver(monkeypatch)
    payload = {"issue_number": "6609", "context": "建 PR 派发",
               "target_branch": BRANCH,
               "target_base_sha_unresolved": True,
               "target_base_sha_error": "no_base_sha"}
    evt = {"payload": payload}
    fields = apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    assert fields["target_base_sha"] == SHA_TIP
    assert fields["base_sha_redispatched"] is True
    assert fields["target_base_sha_unresolved"] is False
    assert fields["target_base_sha_error"] == ""
    assert payload["target_base_sha"] == SHA_TIP
    assert evt["_env_extra"]["GRAPE_TARGET_BASE_SHA"] == SHA_TIP


def test_apply_pr_zero_existing_snapshot_is_last_resort(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    _tip_resolver(monkeypatch, sha="", error="target_branch_not_found")
    payload = {"issue_number": "6609", "context": "建 PR 派发",
               "target_branch": BRANCH, "target_base_sha": SHA_OLD,
               "target_base_ref": BRANCH}
    evt = {"payload": payload}
    fields = apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    assert fields["target_base_sha"] == SHA_OLD
    assert fields["target_base_sha_source"] == "existing_snapshot"


def test_apply_pr_zero_empty_payload_stays_skipped():
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    assert apply_a2a_sha_authority(RK, 0, "coding", {}, {"context": "x"}) == {}


def test_apply_pr_zero_non_build_card_marks_not_applicable(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    # 非建 PR 卡（如 QA 审查）即便带 issue 锚点与场景基线，也不解析 base——
    # Issue #7177 起显式写 not_applicable，而不是留空或 unresolved。
    monkeypatch.setattr(
        "src.domains.runtime.a2a_dispatch._target_branch_for_base_sha",
        lambda *a, **k: BRANCH)
    payload = {"issue_number": "6609", "context": "QA 审查"}
    evt = {"payload": payload, "issue_id": "#6609"}
    fields = apply_a2a_sha_authority(RK, 0, "qa", evt, payload)

    assert fields["target_base_sha_not_applicable"] is True
    assert fields["target_base_sha_source"] == "not_applicable"
    assert fields["target_base_sha_unresolved"] is False
    assert fields["target_base_sha_error"] == ""
    assert "target_base_sha_unresolved" not in payload or \
        payload["target_base_sha_unresolved"] is False


def test_event_echo_surfaces_base_snapshot_and_error():
    from src.domains.runtime.engine.a2a_sha_authority import build_event_sha_echo

    echo = build_event_sha_echo({
        "target_base_sha": SHA_TIP, "target_base_sha_source": "api:branch_tip",
        "target_base_sha_at": "2026-12-11T00:00:00+00:00",
        "target_base_sha_error": "", "target_base_sha_unresolved": False})
    assert echo["target_base_sha"] == SHA_TIP
    assert echo["target_base_sha_source"] == "api:branch_tip"
    assert echo["target_base_sha_at"]
    assert echo["target_base_sha_unresolved"] is False

    unresolved = build_event_sha_echo({
        "target_base_sha_error": "target_branch_not_found",
        "target_base_sha_unresolved": True})
    assert unresolved["target_base_sha_error"] == "target_branch_not_found"
    assert unresolved["target_base_sha_unresolved"] is True


# ---------------------------------------------------------------- API entry


def test_base_sha_latest_event_matches_pr_sub_scene_pseudo_id(monkeypatch):
    import sqlite3

    import src.domains.runtime.routes.webhook as webhook

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE events (seq INTEGER, repo_key TEXT, issue_id TEXT, "
        "event_type TEXT, payload TEXT)")
    for seq, iid, tag in (
            (10, "#pr_257_qa", "pr257_scene"),
            (8, "#pr_257_coding", "pr257_old"),
            (20, "#pr_2570_qa", "decoy_prefix"),
            (30, "#pr_257", "pr257_anchor")):
        conn.execute(
            "INSERT INTO events VALUES (?,?,?,?,?)",
            (seq, RK, iid, "a2a_event", '{"tag": "%s"}' % tag))
    monkeypatch.setattr(webhook, "_runtime_db", lambda: conn)

    out = webhook._a2a_base_sha_latest_event(RK, "", "257", 0)

    # 命中最新一条 `#pr_257_anchor`，且 `#pr_2570_qa` 前缀相同的兄弟 PR 不误命中。
    assert out["seq"] == 30
    assert out["payload"]["tag"] == "pr257_anchor"

    conn.execute("DELETE FROM events WHERE issue_id='#pr_257'")
    scene_out = webhook._a2a_base_sha_latest_event(RK, "", "257", 0)
    assert scene_out["seq"] == 10
    assert scene_out["payload"]["tag"] == "pr257_scene"


def test_resolve_endpoint_returns_sha_and_backfills(monkeypatch):
    import src.domains.runtime.routes.webhook as webhook
    from src.domains.runtime import event_store

    class _Scope:
        resolved = True
        repo_key = RK
        probe_key = RK
        attempted_keys = (RK,)
        resolution_source = "explicit"

        def error(self):
            return None

    monkeypatch.setattr(webhook, "_resolve_a2a_repo_scope",
                        lambda repository: _Scope())
    monkeypatch.setattr(webhook, "_authorize_a2a", lambda request, repo_key: None)
    monkeypatch.setattr(
        webhook, "_a2a_base_sha_latest_event",
        lambda repo_key, issue_query="", pr_query="", event_seq=0: {
            "seq": 42, "payload": {"target_base_sha_unresolved": True}})
    _tip_resolver(monkeypatch)
    merged = {}

    def _merge(seq, extra):
        merged.update({"seq": seq, **extra})
        return True

    monkeypatch.setattr(event_store, "merge_event_payload", _merge)

    body = webhook.A2ABaseShaResolveBody(
        repository="owner/repo", issue_number="6609", target_branch=BRANCH)
    out = webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)

    assert out["ok"] is True
    assert out["target_base_sha"] == SHA_TIP
    assert out["target_base_sha_source"] == "api:branch_tip"
    assert out["backfilled"] is True
    assert out["event_seq"] == 42
    assert merged["target_base_sha"] == SHA_TIP
    assert merged["target_base_sha_unresolved"] is False
    assert merged["target_base_sha_error"] == ""