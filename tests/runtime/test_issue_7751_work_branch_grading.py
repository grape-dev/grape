"""Issue #7751: GRAPE_WORK_BRANCH dispatch injection and runtime grading regression.

Covers the dispatch -> runtime contract chain for PR pseudo cards, PR subscriptions
with a linked Issue, and scene-recommend dispatches, plus the redo/rebuild env path.
"""
import json
import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "../..")
sys.path.insert(0, ROOT)

from src.domains.runtime.pipeline import event_pipeline as ep  # noqa: E402
from src.domains.runtime.agents import executor as ex  # noqa: E402

REPO = "gitcode:owner/test-7751-workbranch"
LABEL_QA = "[Agent:qa|repo:owner/test-7751-workbranch] "
LABEL_VOD = "[Agent:vod|repo:owner/test-7751-workbranch] "
LABEL_ISSUE = "[Agent:issue|repo:owner/test-7751-workbranch] "


def _pr_evt(issue_id="#pr_4459", payload=None):
    payload = dict(payload or {"issue_number": "pr_4459", "pr_number": "4459"})
    return {
        "type": "a2a_event",
        "event_type": "a2a_event",
        "issue_id": issue_id,
        "repository": "owner/test-7751-workbranch",
        "actor": "alice",
        "payload": payload,
    }


def _issue_evt(scene_recommend=False):
    payload = {
        "repository": "owner/test-7751-workbranch",
        "issue_number": "7751",
        "title": "work branch grading",
    }
    if scene_recommend:
        payload["scene_recommend"] = True
    return {
        "type": "issue_opened",
        "event_type": "issue_opened",
        "issue_id": "#7751",
        "repository": "owner/test-7751-workbranch",
        "actor": "alice",
        "payload": payload,
    }


def _subscription_scene_reader(repo_key, issue_id="", scene_id=""):
    if scene_id == "scene-no-wb":
        return ""
    if str(issue_id).lstrip("#") == "7751":
        return "issue-scene-baseline"
    return ""


def _dispatch(monkeypatch, evt, *, agent_type, skill, issue_id,
              is_scene_recommend=False, read_wb=None,
              registered_scene="", scene_opts=None):
    captured = {}

    def _fake_enqueue(**kw):
        captured.update(kw)
        return "t_7751"

    wb_reader = read_wb or (lambda *a, **k: "")
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: True)
    monkeypatch.setattr(ep, "_skip_dispatch_for_takeover", lambda *a, **k: False)
    monkeypatch.setattr(ep, "_mark_scene_recommend_event", lambda seq: True)
    monkeypatch.setattr(
        ep, "_apply_qa_review_skill_routing",
        lambda repo, seq, agent, skill, sid, sp, evt: (skill, sid, sp))
    monkeypatch.setattr(
        ep, "_evaluate_skill_scope",
        lambda *a, **k: {"ok": True, "source": "scene", "reason": "", "actual_scope": "repo"})
    monkeypatch.setattr(ep, "_gate_scene_context", lambda *a, **k: ("", None))
    monkeypatch.setattr(ep, "_resolve_scene_id", lambda *a, **k: "")
    monkeypatch.setattr(ep, "_apply_dispatch_declaration_tail", lambda *a, **k: None)
    monkeypatch.setattr(ep, "get_agent_workdir", lambda *a, **k: "/tmp/issue7751-ws")
    monkeypatch.setattr(ep, "resolve_actor_account", lambda *a, **k: "alice")
    monkeypatch.setattr(ep, "resolve_issue_card_id_traced", lambda *a, **k: ("", ""))
    monkeypatch.setattr(ep, "resolve_issue_card_id", lambda *a, **k: "43601")
    monkeypatch.setattr(
        ep, "_repo_identity_env",
        lambda repo_key, repository, where="": (repo_key, {
            "REPO_FULL_NAME": "owner/test-7751-workbranch",
            "REPO_OWNER": "owner",
            "REPO_NAME": "test-7751-workbranch",
        }))
    monkeypatch.setattr(ep, "_task_linked_repos", lambda *a, **k: [])
    monkeypatch.setattr(ep, "_inject_bot_agent_env", lambda *a, **k: None)
    monkeypatch.setattr(
        ep, "_validate_dispatch_env_contract",
        lambda *a, **k: {"missing": [], "corrected": []})
    monkeypatch.setattr(ep, "_inject_task_python_env", lambda *a, **k: None)
    monkeypatch.setattr(
        "src.domains.runtime.engine.repogit._read_scene_work_branch", wb_reader)
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.resolve_registered_scene_id",
        lambda *a, **k: registered_scene)
    monkeypatch.setattr(
        "src.api.session_store.get_scene_advanced_options",
        lambda repo, sid: (scene_opts if sid == registered_scene else {}) or {})
    monkeypatch.setattr("src.api.event_archive.init_event_json", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.event_store.update_event_config", lambda *a, **k: None)
    monkeypatch.setattr(
        "src.api.session_store.get_or_create_agent_session",
        lambda *a, **k: {"id": "sess-7751"})
    monkeypatch.setattr(
        "src.kernel.prompt_builder.build_devops_agent_prompt",
        lambda *a, **k: "prompt")
    monkeypatch.setattr(
        "src.kernel.prompt_builder.build_scene_recommender_prompt",
        lambda *a, **k: "prompt")
    monkeypatch.setattr(
        "src.kernel.prompt_builder.resolve_task_server_env",
        lambda *a, **k: {
            "GRAPE_SERVER_URL": "https://example.test",
            "RUNTIME_SERVER_URL": "https://example.test",
        })
    monkeypatch.setattr(
        "src.domains.runtime.engine.service.verify_skill_materializable",
        lambda *a, **k: (True, "", 0))
    monkeypatch.setattr(
        "src.domains.runtime.engine.service.enqueue_task", _fake_enqueue)
    monkeypatch.setattr(
        "src.domains.runtime.issues_center.ensure_issue_task", lambda *a, **k: None)
    tid = ep._enqueue_pipeline_task(
        REPO, 775100, agent_type, "opencode", skill, evt, 0, "", 0, issue_id,
        is_scene_recommend=is_scene_recommend)
    assert tid == "t_7751"
    return captured.get("env_extra") or {}


def _apply_contract(env, event_type, label, monkeypatch, *, not_applicable_seen,
                    backend="opencode", declared_wb=""):
    warnings = []
    monkeypatch.setattr(
        "src.domains.runtime.engine.repogit._read_scene_work_branch",
        lambda *a, **k: declared_wb)
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline.resolve_issue_card_id",
        lambda *a, **k: "43601")
    monkeypatch.setattr(
        "src.domains.insight.observability.record_runtime_env_contract_not_applicable",
        lambda backend_name, agent_type, var: not_applicable_seen.append(
            (backend_name, agent_type, var)))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ex.log, "warning",
                   lambda msg, *a, **k: warnings.append(str(msg)))
        out = ex._apply_runtime_env_contract(
            env, event_type=event_type, account="alice", repo_key=REPO,
            label=label, backend_name=backend)
    return out, " ".join(warnings)


@pytest.mark.parametrize("payload, expected_branch, expected_source", [
    ({"target_base_ref": "weekly-mys", "delivery_ref": "feat/issue-4459"},
     "weekly-mys", "payload:target_base_ref"),
    ({"delivery_ref": "feat/issue-4459"},
     "feat/issue-4459", "payload:delivery_ref"),
])
def test_pr_pseudo_dispatch_payload_fallback_reaches_runtime_clean(
        monkeypatch, payload, expected_branch, expected_source):
    seen = []
    env = _dispatch(
        monkeypatch, _pr_evt(payload=payload),
        agent_type="qa", skill="qa-cli", issue_id="#pr_4459")
    assert env.get("GRAPE_WORK_BRANCH") == expected_branch
    assert env.get("GRAPE_WORK_BRANCH_SOURCE") == expected_source
    assert "GRAPE_WORK_BRANCH_MISSING" not in env
    assert env.get("GRAPE_WORK_BRANCH_NOT_APPLICABLE") is None
    out, text = _apply_contract(
        env, "a2a_event", LABEL_QA, monkeypatch, not_applicable_seen=seen)
    assert out.get("GRAPE_WORK_BRANCH") == expected_branch
    assert "GRAPE_WORK_BRANCH" not in text
    assert not [x for x in seen if x[2] == "GRAPE_WORK_BRANCH"]


def test_pr_pseudo_without_baseline_is_not_applicable_end_to_end(monkeypatch):
    seen = []
    env = _dispatch(
        monkeypatch, _pr_evt(),
        agent_type="qa", skill="qa-cli", issue_id="#pr_4459")
    assert not str(env.get("GRAPE_WORK_BRANCH") or "").strip()
    assert env.get("GRAPE_WORK_BRANCH_NOT_APPLICABLE") == (
        ep.WORK_BRANCH_NOT_APPLICABLE_PR_PSEUDO)
    assert "GRAPE_WORK_BRANCH_MISSING" not in env
    assert env.get("PR_NUMBER") == "4459"
    out, text = _apply_contract(
        env, "a2a_event", LABEL_QA, monkeypatch, not_applicable_seen=seen)
    assert "GRAPE_WORK_BRANCH" not in text
    assert ("opencode", "qa", "GRAPE_WORK_BRANCH") in seen
    assert not str(out.get("GRAPE_WORK_BRANCH") or "").strip()


def test_pr_subscription_with_linked_issue_uses_subscription_scene_and_payload_fallback(
        monkeypatch):
    evt = _pr_evt(issue_id="#7751", payload={
        "issue_number": "7751", "pr_number": "4459",
        "target_base_ref": "weekly-mys",
    })
    evt["_pr_sub_scene_id"] = "scene-no-wb"
    evt["_pr_sub_linked_issue"] = "7751"
    env = _dispatch(
        monkeypatch, evt, agent_type="qa", skill="qa-cli", issue_id="#7751",
        read_wb=_subscription_scene_reader, registered_scene="scene-no-wb")
    assert env.get("GRAPE_SCENE_ID") == "scene-no-wb"
    assert env.get("ISSUE_NUMBER") == "7751"
    assert env.get("GRAPE_WORK_BRANCH") == "weekly-mys"
    assert env.get("GRAPE_WORK_BRANCH_SOURCE") == "payload:target_base_ref"
    assert env.get("GRAPE_WORK_BRANCH_NOT_APPLICABLE") is None


def test_pr_subscription_with_linked_issue_without_baseline_is_not_applicable(
        monkeypatch):
    seen = []

    evt = _pr_evt(issue_id="#7751", payload={
        "issue_number": "7751", "pr_number": "4459",
    })
    evt["_pr_sub_scene_id"] = "scene-no-wb"
    evt["_pr_sub_linked_issue"] = "7751"
    env = _dispatch(
        monkeypatch, evt, agent_type="qa", skill="qa-cli", issue_id="#7751",
        read_wb=_subscription_scene_reader, registered_scene="scene-no-wb")
    assert not str(env.get("GRAPE_WORK_BRANCH") or "").strip()
    assert env.get("GRAPE_WORK_BRANCH_NOT_APPLICABLE") == (
        ep.WORK_BRANCH_NOT_APPLICABLE_PR_PSEUDO)
    assert "GRAPE_WORK_BRANCH_MISSING" not in env
    out, text = _apply_contract(
        env, "a2a_event", LABEL_QA, monkeypatch, not_applicable_seen=seen)
    assert "GRAPE_WORK_BRANCH" not in text
    assert ("opencode", "qa", "GRAPE_WORK_BRANCH") in seen
    assert not str(out.get("GRAPE_WORK_BRANCH") or "").strip()


def test_scene_recommend_marked_not_applicable_and_plain_issue_still_warns(
        monkeypatch):
    seen = []
    env = _dispatch(
        monkeypatch, _issue_evt(scene_recommend=True),
        agent_type="vod", skill="", issue_id="#7751",
        is_scene_recommend=True)
    assert not str(env.get("GRAPE_WORK_BRANCH") or "").strip()
    assert env.get("GRAPE_WORK_BRANCH_NOT_APPLICABLE") == (
        ep.WORK_BRANCH_NOT_APPLICABLE_SCENE_RECOMMEND)
    assert "GRAPE_WORK_BRANCH_MISSING" not in env
    out, text = _apply_contract(
        env, "issue_opened", LABEL_VOD, monkeypatch, not_applicable_seen=seen)
    assert "GRAPE_WORK_BRANCH" not in text
    assert ("opencode", "vod", "GRAPE_WORK_BRANCH") in seen
    assert not str(out.get("GRAPE_WORK_BRANCH") or "").strip()

    normal_seen = []
    normal_env = _dispatch(
        monkeypatch, _issue_evt(), agent_type="issue", skill="issue-cli",
        issue_id="#7751")
    assert normal_env.get("GRAPE_WORK_BRANCH_MISSING") == "1"
    assert normal_env.get("GRAPE_WORK_BRANCH_NOT_APPLICABLE") is None
    _, normal_text = _apply_contract(
        normal_env, "issue_opened", LABEL_ISSUE, monkeypatch,
        not_applicable_seen=normal_seen)
    assert "GRAPE_WORK_BRANCH" in normal_text
    assert ("opencode", "issue", "GRAPE_WORK_BRANCH") not in normal_seen


def _patch_build_task_env(monkeypatch, *, scene_id=""):
    monkeypatch.setattr(ep, "_resolve_scene_id", lambda *a, **k: scene_id)
    monkeypatch.setattr(ep, "_apply_dispatch_declaration_tail", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_inject_bot_agent_env", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_task_linked_repos", lambda *a, **k: [])
    monkeypatch.setattr(ep, "resolve_issue_card_id", lambda *a, **k: "43601")


def test_build_task_env_redo_passes_event_to_baseline_resolution(monkeypatch):
    _patch_build_task_env(monkeypatch)
    monkeypatch.setattr(
        "src.domains.runtime.engine.repogit._read_scene_work_branch",
        lambda *a, **k: "")
    env = ep.build_task_env(
        REPO, "coding", "#pr_4459", account="alice", issue_number="#pr_4459",
        pr_number="4459", event_type="a2a_event",
        evt=_pr_evt(payload={"target_base_ref": "weekly-mys"}))
    assert env.get("GRAPE_WORK_BRANCH") == "weekly-mys"
    assert env.get("GRAPE_WORK_BRANCH_SOURCE") == "payload:target_base_ref"
    values = json.loads(env.get("GRAPE_BASELINE_VALUES") or "{}")
    assert values.get("target_base_ref") == "weekly-mys"
    assert env.get("GRAPE_BASELINE_RESOLVED_REF") == "weekly-mys"


def test_pr_pseudo_declared_baseline_warns_and_converges(monkeypatch):
    seen = []
    env = {
        "PR_NUMBER": "4459",
        "GRAPE_SCENE_ID": "scene-declared",
        "REPO_FULL_NAME": "owner/test-7751-workbranch",
        "REPO_OWNER": "owner",
        "REPO_NAME": "test-7751-workbranch",
        "DEVOPS_EVENT_TYPE": "a2a_event",
        "ACCOUNT": "alice",
    }
    out, text = _apply_contract(
        env, "a2a_event", LABEL_QA, monkeypatch,
        not_applicable_seen=seen, declared_wb="weekly-mys")
    assert "missing from dispatch" in text
    assert out.get("GRAPE_WORK_BRANCH") == "weekly-mys"
    assert ("opencode", "qa", "GRAPE_WORK_BRANCH") not in seen

    seen = []
    env = dict(env, GRAPE_WORK_BRANCH="other-branch")
    out, text = _apply_contract(
        env, "a2a_event", LABEL_QA, monkeypatch,
        not_applicable_seen=seen, declared_wb="weekly-mys")
    assert "inconsistent" in text
    assert out.get("GRAPE_WORK_BRANCH") == "weekly-mys"
    assert ("opencode", "qa", "GRAPE_WORK_BRANCH") not in seen


def test_build_task_env_declared_baseline_clears_payload_source(monkeypatch):
    _patch_build_task_env(monkeypatch, scene_id="scene-declared")
    monkeypatch.setattr(
        "src.api.session_store.get_scene_advanced_options", lambda *a, **k: {})
    monkeypatch.setattr(
        "src.api.session_store.get_scene_work_branch", lambda *a, **k: "dev")
    monkeypatch.setattr(
        "src.domains.runtime.engine.repogit._read_scene_work_branch",
        lambda *a, **k: "")
    env = ep.build_task_env(
        REPO, "coding", "#7751", account="alice", issue_number="#7751",
        event_type="issue_opened",
        evt={"seq": 1, "payload": {"issue_number": "7751",
                                   "target_base_ref": "dev"}})
    assert env.get("GRAPE_WORK_BRANCH") == "dev"
    assert "GRAPE_WORK_BRANCH_SOURCE" not in env