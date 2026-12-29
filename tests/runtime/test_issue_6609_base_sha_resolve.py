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

    def _nonempty_missing_branch(*a, **k):
        args = a[0] if a else []
        if "--symref" in args:
            return _ls_remote_result(f"ref: refs/heads/other\tHEAD\nabc\tHEAD\n")
        return _ls_remote_result("")

    monkeypatch.setattr(repogit, "_run_git", _nonempty_missing_branch)
    assert repogit.resolve_branch_tip_sha(
        RK, BRANCH)["error"] == "target_branch_not_found"

    monkeypatch.setattr(
        repogit, "_run_git",
        lambda *a, **k: _ls_remote_result(""))
    assert repogit.resolve_branch_tip_sha(
        RK, BRANCH)["error"] == "empty_repo"
    assert repogit.resolve_branch_tip_sha(
        RK, BRANCH)["empty_repo"] is True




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

    no_branch = resolve_target_base_sha(
        RK, empty_repo_probe=lambda repo_key: False)
    assert no_branch["target_base_sha"] == ""
    assert no_branch["target_base_sha_error"] == "target_branch_unresolved"

    not_found = resolve_target_base_sha(
        RK, target_branch=BRANCH,
        branch_resolver=lambda repo_key, branch: {
            "sha": "", "error": "target_branch_not_found"})
    assert not_found["target_base_sha"] == ""
    assert not_found["target_base_sha_error"] == "no_associated_pr"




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

    assert out["seq"] == 30
    assert out["payload"]["tag"] == "pr257_anchor"

    conn.execute("DELETE FROM events WHERE issue_id='#pr_257'")
    scene_out = webhook._a2a_base_sha_latest_event(RK, "", "257", 0)
    assert scene_out["seq"] == 10
    assert scene_out["payload"]["tag"] == "pr257_scene"


def test_base_sha_latest_event_falls_back_to_issue_history(monkeypatch):
    """Issue #7649：PR 锚点无派发事件时回退同 Issue 历史派发事件。"""
    import sqlite3

    import src.domains.runtime.routes.webhook as webhook

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE events (seq INTEGER, repo_key TEXT, issue_id TEXT, "
        "event_type TEXT, payload TEXT)")
    # 无初始 PR 的编码派发事件挂在 Issue 上（无 #pr_ 锚点）。
    conn.execute(
        "INSERT INTO events VALUES (?,?,?,?,?)",
        (11, RK, "#7649", "a2a_event", '{"tag": "coding_dispatch"}'))
    # 已建 PR 后另有挂在 #pr_ 锚点上的事件。
    conn.execute(
        "INSERT INTO events VALUES (?,?,?,?,?)",
        (20, RK, "#pr_3894", "a2a_event", '{"tag": "pr_anchor"}'))
    monkeypatch.setattr(webhook, "_runtime_db", lambda: conn)

    # 同时带 pr_query 与 issue_query 时先查 PR 锚点，命中即用，不落 Issue 历史事件。
    anchored = webhook._a2a_base_sha_latest_event(RK, "7649", "3894", 0)
    assert anchored["seq"] == 20
    assert anchored["payload"]["tag"] == "pr_anchor"

    # PR 锚点无事件 → 回退到同 Issue 历史派发事件。
    conn.execute("DELETE FROM events WHERE issue_id='#pr_3894'")
    out = webhook._a2a_base_sha_latest_event(RK, "7649", "3894", 0)
    assert out["seq"] == 11
    assert out["payload"]["tag"] == "coding_dispatch"

    # 显式 event_seq 仍以该序号为唯一锚点，不触发回退。
    assert webhook._a2a_base_sha_latest_event(RK, "7649", "3894", 999) == {}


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