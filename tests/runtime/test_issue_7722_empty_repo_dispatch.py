"""Issue #7722: empty-repo dispatch baseline state and first-push recovery.

Covers:
- branch-tip resolver distinguishes an empty remote (`empty_repo`) from a
  missing branch in a non-empty remote;
- baseline resolver emits an explicit `empty_repo` state without
  `target_base_sha_unresolved`;
- dispatch card metadata carries `empty_repo` and task env propagates it;
- precheck/incremental gates skip `origin/<default>...HEAD` comparison on an
  empty repo and resume normal baseline comparison after the first push.
"""
from __future__ import annotations

import subprocess
import types

RK = "gitcode:owner/repo"
SHA = "b" * 40
BRANCH = "weekly-mys"


def _ls_remote_result(stdout):
    return types.SimpleNamespace(returncode=0, stdout=stdout, stderr="")


def _empty_tip(repo_key, branch, token=""):
    return {"sha": "", "ref": branch, "source": "api:branch_tip",
            "error": "empty_repo", "empty_repo": True}


def _resolved_tip(repo_key, branch, token=""):
    return {"sha": SHA, "ref": branch, "source": "api:branch_tip", "error": ""}


def test_branch_tip_resolver_empty_remote_and_nonempty_missing_branch(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: "https://x/y.git")
    monkeypatch.setattr(repogit, "_branch_lookup_token", lambda repo_key: "tok")

    monkeypatch.setattr(
        repogit, "_run_git",
        lambda *a, **k: _ls_remote_result(""))
    empty = repogit.resolve_branch_tip_sha(RK, BRANCH)
    assert empty["error"] == "empty_repo", empty
    assert empty["empty_repo"] is True, empty

    def _nonempty_missing(*a, **k):
        args = a[0] if a else []
        if "--symref" in args:
            return _ls_remote_result("ref: refs/heads/other\tHEAD\nabc\tHEAD\n")
        return _ls_remote_result("")

    monkeypatch.setattr(repogit, "_run_git", _nonempty_missing)
    missing = repogit.resolve_branch_tip_sha(RK, BRANCH)
    assert missing["error"] == "target_branch_not_found", missing
    assert not missing.get("empty_repo")

    # A tag-only remote is non-empty: HEAD/--heads are empty but --tags lists
    # a tag, so it must not be classified as empty_repo.
    def _tag_only(*a, **k):
        args = a[0] if a else []
        if "--tags" in args:
            return _ls_remote_result("abc\trefs/tags/v1\n")
        return _ls_remote_result("")

    monkeypatch.setattr(repogit, "_run_git", _tag_only)
    tag_only = repogit.resolve_branch_tip_sha(RK, BRANCH)
    assert tag_only["error"] == "target_branch_not_found", tag_only
    assert not tag_only.get("empty_repo")


def test_target_base_resolver_empty_then_first_push_recovers():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    empty = resolve_target_base_sha(
        RK, target_branch=BRANCH, branch_resolver=_empty_tip)
    assert empty["empty_repo"] is True, empty
    assert empty["target_base_sha"] == ""
    assert empty["target_base_sha_unresolved"] is False, empty
    assert empty["target_base_sha_error"] == "empty_repo", empty
    assert empty["target_base_sha_source"] == "empty_repo", empty

    no_branch = resolve_target_base_sha(
        RK, empty_repo_probe=lambda repo_key: True)
    assert no_branch["empty_repo"] is True, no_branch
    assert no_branch["target_base_sha_unresolved"] is False, no_branch
    assert no_branch["target_base_sha_error"] == "empty_repo", no_branch
    assert no_branch["target_base_sha_at"], no_branch

    nonempty = resolve_target_base_sha(
        RK, empty_repo_probe=lambda repo_key: False)
    assert nonempty["empty_repo"] is False, nonempty
    assert nonempty["target_base_sha_unresolved"] is True, nonempty

    resolved = resolve_target_base_sha(
        RK, target_branch=BRANCH, branch_resolver=_resolved_tip)
    assert resolved["target_base_sha"] == SHA
    assert resolved["target_base_sha_unresolved"] is False
    assert resolved["empty_repo"] is False, resolved
    assert resolved["target_base_sha_error"] == ""
    assert resolved["target_base_sha_source"] == "api:branch_tip"


def test_dispatch_payload_and_env_mark_empty_repo_then_clear_after_push(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setattr(
        "src.domains.runtime.a2a_dispatch._scene_work_branch_for_dispatch",
        lambda *a, **k: BRANCH)
    monkeypatch.setattr(
        "src.domains.runtime.a2a_dispatch._injected_work_branch", lambda *a, **k: "")
    monkeypatch.setattr(repogit, "resolve_issue_open_pr_base",
                        lambda *a, **k: {})
    monkeypatch.setattr(repogit, "resolve_repo_default_branch", lambda *a, **k: "main")

    monkeypatch.setattr(repogit, "resolve_branch_tip_sha", _empty_tip)
    payload = {"issue_number": "7722", "context": "建 PR 派发",
               "target_base_ref": BRANCH}
    evt = {"payload": payload, "issue_id": "#7722"}
    fields = apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    assert fields["empty_repo"] is True, fields
    assert fields["target_base_sha_unresolved"] is False, fields
    assert fields["target_base_sha_error"] == "empty_repo", fields
    assert payload["empty_repo"] is True
    assert payload.get("target_base_sha_unresolved") is False
    assert evt["_env_extra"]["GRAPE_TARGET_BASE_EMPTY_REPO"] == "1"
    assert "GRAPE_TARGET_BASE_SHA" not in evt["_env_extra"]

    # 首次 push 建立远端默认分支后，同一卡片重派解析命中 → 自动清空 empty_repo。
    monkeypatch.setattr(repogit, "resolve_branch_tip_sha", _resolved_tip)
    payload2 = {"issue_number": "7722", "context": "建 PR 派发",
                "target_base_ref": BRANCH, "empty_repo": True,
                "target_base_sha_unresolved": False}
    evt2 = {"payload": payload2, "issue_id": "#7722"}
    fields2 = apply_a2a_sha_authority(RK, 1, "coding", evt2, payload2)

    assert fields2["target_base_sha"] == SHA, fields2
    assert fields2["empty_repo"] is False, fields2
    assert fields2["target_base_sha_unresolved"] is False, fields2
    assert fields2["target_base_sha_error"] == ""
    assert evt2["_env_extra"]["GRAPE_TARGET_BASE_SHA"] == SHA
    assert evt2["_env_extra"]["GRAPE_TARGET_BASE_EMPTY_REPO"] == "0"


def test_dispatch_gate_allows_empty_repo_card():
    from src.domains.runtime.pipeline.dispatch_closure import (
        decision_proceed, evaluate_target_base_sha_gate, is_blocking,
    )

    decision = evaluate_target_base_sha_gate(
        {"empty_repo": True, "target_base_sha": "",
         "target_base_sha_unresolved": False, "target_base_sha_error": "empty_repo"},
        agent_name="coding")
    assert not is_blocking(decision), decision
    assert decision["decision"] == decision_proceed()["decision"]


def test_baseline_resolution_empty_repo_state_and_recovery():
    from src.kernel.baseline_resolution import resolve_dispatch_baseline

    empty = resolve_dispatch_baseline(
        delivery_ref=BRANCH, work_branch=BRANCH, target_base_ref=BRANCH,
        sha_error="empty_repo", empty_repo=True)
    assert empty["baseline_reason"] == "empty_repo", empty
    assert empty["target_base_sha_unresolved"] is False, empty
    assert empty["empty_repo"] is True, empty
    assert empty["target_base_sha"] == ""

    resolved = resolve_dispatch_baseline(
        delivery_ref=BRANCH, work_branch=BRANCH, target_base_ref=BRANCH,
        resolved_sha=SHA, sha_source="api:branch_tip", empty_repo=False)
    assert resolved["baseline_reason"] == "baseline_aligned", resolved
    assert resolved["target_base_sha"] == SHA
    assert resolved["empty_repo"] is False
    assert resolved["target_base_sha_unresolved"] is False

    conflict = resolve_dispatch_baseline(
        delivery_ref="dev", work_branch=BRANCH, target_base_ref="weekly-x",
        sha_error="empty_repo", empty_repo=True)
    assert conflict["baseline_reason"] == "empty_repo", conflict
    assert conflict["baseline_conflict"] is True, conflict
    assert conflict["target_base_sha_unresolved"] is False, conflict
    assert conflict["empty_repo"] is True


def test_env_contract_propagates_empty_repo_and_clears_after_push(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setattr(
        repogit, "_read_scene_work_branch",
        lambda repo_key, issue_id="", scene_id="": BRANCH)
    env = {"GRAPE_TARGET_BASE_REF": BRANCH,
           "GRAPE_TARGET_BASE_EMPTY_REPO": "1"}
    evt = {"seq": 1, "payload": {"empty_repo": True, "target_base_ref": BRANCH}}
    ep._inject_baseline_resolution_env(
        env, evt, RK, "7722", "coding", where="test")

    assert env["GRAPE_BASELINE_REASON"] == "empty_repo", env
    assert env["GRAPE_TARGET_BASE_EMPTY_REPO"] == "1"
    assert env["GRAPE_WORK_BRANCH"] == BRANCH

    env2 = {"GRAPE_TARGET_BASE_REF": BRANCH, "GRAPE_TARGET_BASE_SHA": SHA,
            "GRAPE_TARGET_BASE_EMPTY_REPO": "0"}
    ep._inject_baseline_resolution_env(
        env2, {"seq": 2, "payload": {}}, RK, "7722", "coding", where="test")
    assert env2["GRAPE_BASELINE_REASON"] == "baseline_aligned", env2
    assert env2["GRAPE_TARGET_BASE_EMPTY_REPO"] == "0"
    assert env2["GRAPE_TARGET_BASE_SHA"] == SHA

    # _inject_issue_pr_env reads the env flag from evt._env_extra under the
    # real key and overwrites stale values when the card state changes.
    env3 = {"GRAPE_TARGET_BASE_EMPTY_REPO": "0"}
    evt3 = {"payload": {"pr_number": "4438", "empty_repo": True},
            "_env_extra": {"empty_repo": False}}
    ep._inject_issue_pr_env(env3, evt3, RK, "coding")
    assert env3["GRAPE_TARGET_BASE_EMPTY_REPO"] == "1", env3

    env4 = {"GRAPE_TARGET_BASE_EMPTY_REPO": "0"}
    evt4 = {"payload": {"pr_number": "4438"},
            "_env_extra": {"GRAPE_TARGET_BASE_EMPTY_REPO": "1"}}
    ep._inject_issue_pr_env(env4, evt4, RK, "coding")
    assert env4["GRAPE_TARGET_BASE_EMPTY_REPO"] == "1", env4

    env5 = {"GRAPE_TARGET_BASE_EMPTY_REPO": "1"}
    evt5 = {"payload": {"pr_number": "4438", "target_base_sha": SHA},
            "_env_extra": {}}
    ep._inject_issue_pr_env(env5, evt5, RK, "coding")
    assert env5["GRAPE_TARGET_BASE_EMPTY_REPO"] == "0", env5


def test_prompt_instructs_empty_repo_incremental_gate_and_recovery():
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {
        "type": "issue",
        "repository": "owner/repo",
        "repo_key": RK,
        "issue_id": "#7722",
        "payload": {"empty_repo": True, "target_base_ref": BRANCH,
                    "target_base_sha": "", "target_base_sha_unresolved": False},
    }
    prompt = build_devops_agent_prompt(evt, [], "", [], agent_type="coding")
    assert "`empty_repo`" in prompt
    assert "origin/<default>...HEAD" in prompt
    assert "target_base_sha_unresolved" in prompt
    assert "NOT `target_base_sha_unresolved`" in prompt
    assert "first normal delivery push" in prompt


def test_precheck_skips_empty_repo_baseline_comparison(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setenv("GRAPE_TARGET_BASE_EMPTY_REPO", "1")
    monkeypatch.setattr(repogit, "repo_remote_is_empty", lambda *a, **k: True)
    touched = []

    def _boom(*a, **k):
        touched.append(1)
        raise AssertionError("empty repo must skip branch-vs-baseline comparison")

    monkeypatch.setattr(repogit, "_branch_vs_baseline", _boom)
    out = repogit.precheck_baseline_alignment(
        RK, "coding", 7722, "main", base="repo", token="tok")
    assert out["action"] == "not_needed", out
    assert out["reason"] == "empty_repo", out
    assert touched == []


def test_snapshot_gate_recognizes_empty_repo_and_recovers_after_push(monkeypatch):
    import src.domains.runtime.engine.branch_guard as bg
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.delenv(bg.SNAPSHOT_ENV, raising=False)
    monkeypatch.delenv(bg.SNAPSHOT_REF_ENV, raising=False)
    monkeypatch.setenv("GRAPE_TARGET_BASE_EMPTY_REPO", "1")
    monkeypatch.setattr(repogit, "repo_remote_is_empty", lambda *a, **k: True)
    empty = bg.check_target_base_snapshot(
        RK, "feat/issue-7722", local_sha=SHA, repo_dir=".",
        snapshot_sha="", issue_number="7722")
    assert empty["allowed"] is True, empty
    assert empty["reason"] == "empty_repo", empty

    # After the first push the remote is non-empty even though the same
    # process still carries the stale env flag: the gate must probe and resume
    # snapshot validation instead of trusting env.
    monkeypatch.setattr(repogit, "repo_remote_is_empty", lambda *a, **k: False)
    monkeypatch.setattr(bg, "_object_present", lambda sha, repo: True)
    monkeypatch.setattr(bg, "_ancestor_relation", lambda base, head, repo: True)
    resolved = bg.check_target_base_snapshot(
        RK, "feat/issue-7722", local_sha=SHA, repo_dir=".",
        snapshot_sha="a" * 40, issue_number="7722")
    assert resolved["allowed"] is True, resolved
    assert resolved["reason"] == "ok", resolved

    stale = bg.check_target_base_snapshot(
        RK, "feat/issue-7722", local_sha=SHA, repo_dir=".",
        snapshot_sha="", issue_number="7722")
    assert stale["reason"] == "skipped_no_snapshot", stale


def test_remote_probe_uses_any_refs_criterion_and_real_first_push(tmp_path):
    import src.domains.runtime.engine.repogit as repogit

    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True,
                   capture_output=True, text=True)

    def _real_git(args, token="", timeout=0, repo_key=""):
        return subprocess.run(["git", *args], capture_output=True, text=True)

    assert repogit._remote_url_has_any_refs(
        str(bare), repo_key=RK, run_git=_real_git) is False

    work = tmp_path / "work"
    subprocess.run(["git", "clone", str(bare), str(work)], check=True,
                   capture_output=True, text=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "t"],
                   check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "t@t"],
                   check=True, capture_output=True, text=True)
    (work / "a.txt").write_text("a")
    subprocess.run(["git", "-C", str(work), "add", "a.txt"], check=True,
                   capture_output=True, text=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True,
                   capture_output=True, text=True)
    subprocess.run(["git", "-C", str(work), "push", "origin",
                    "HEAD:refs/heads/main"],
                   check=True, capture_output=True, text=True)
    assert repogit._remote_url_has_any_refs(
        str(bare), repo_key=RK, run_git=_real_git) is True

    # Tag-only remote is non-empty under the same any-ref criterion.
    tag_only = tmp_path / "tags.git"
    subprocess.run(["git", "init", "--bare", str(tag_only)], check=True,
                   capture_output=True, text=True)
    subprocess.run(["git", "-C", str(work), "push", str(tag_only),
                    "HEAD:refs/tags/v1"], check=True, capture_output=True,
                   text=True)
    assert repogit._remote_url_has_any_refs(
        str(tag_only), repo_key=RK, run_git=_real_git) is True
