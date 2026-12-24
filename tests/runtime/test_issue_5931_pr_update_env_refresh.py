from __future__ import annotations

import inspect
import re

from src.domains.runtime.engine.a2a_sha_authority import DELIVERY_SHA_SOURCE_API
from src.domains.runtime.pipeline.event_pipeline import _inject_issue_pr_env

RK = "gitcode:owner/repo"
PR = 2946
OLD_SHA = "6fc686f0" + "b" * 32
NEW_SHA = "d1453e89" + "c" * 32


def _pr_updated_evt(sha: str = OLD_SHA, ref: str = "feat/issue-5931") -> dict:
    return {
        "type": "pull_request_updated",
        "issue_id": "#5931",
        "payload": {
            "pull_request": {
                "number": PR,
                "head": {"sha": sha, "ref": ref},
            },
        },
    }


def test_apply_overrides_stale_env_head_with_authoritative_sha(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: {"sha": NEW_SHA, "ref": "feat/issue-5931", "reason": ""})
    evt = {
        "type": "a2a_event",
        "payload": {
            "pr_number": str(PR),
            "context": f"PR #{PR} 以 {OLD_SHA[:7]} 为基准",
        },
        "_env_extra": {
            "GRAPE_REVIEW_HEAD_SHA": OLD_SHA,
            "GRAPE_REVIEW_HEAD_REF": "feat/issue-5931",
        },
    }
    fields = apply_a2a_sha_authority(RK, 0, "qa", evt, evt["payload"])

    assert fields["delivery_sha"] == NEW_SHA
    assert evt["_env_extra"]["GRAPE_REVIEW_HEAD_SHA"] == NEW_SHA
    assert evt["_env_extra"]["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == DELIVERY_SHA_SOURCE_API


def test_inject_keeps_authoritative_env_over_stale_payload(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit

    called = []
    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: called.append(1) or {"sha": "", "reason": ""})
    env = {
        "GRAPE_REVIEW_HEAD_SHA": NEW_SHA,
        "GRAPE_REVIEW_HEAD_REF": "feat/issue-5931",
        "GRAPE_REVIEW_HEAD_SHA_SOURCE": DELIVERY_SHA_SOURCE_API,
    }
    _inject_issue_pr_env(env, _pr_updated_evt(), RK, "qa")

    assert env["GRAPE_REVIEW_HEAD_SHA"] == NEW_SHA
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == DELIVERY_SHA_SOURCE_API
    assert not called, "已有权威值不应再发起 pulls.get"


def test_inject_resolves_live_head_for_inspector(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: {"sha": NEW_SHA, "ref": "feat/live", "reason": ""})
    env = {}
    _inject_issue_pr_env(env, _pr_updated_evt(), RK, "qa")

    assert env["GRAPE_REVIEW_HEAD_SHA"] == NEW_SHA
    assert env["GRAPE_REVIEW_HEAD_REF"] == "feat/live"
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == DELIVERY_SHA_SOURCE_API


def test_inject_non_inspector_keeps_payload_head(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit

    called = []
    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: called.append(1) or {"sha": NEW_SHA})
    env = {}
    _inject_issue_pr_env(env, _pr_updated_evt(), RK, "coding")

    assert env["GRAPE_REVIEW_HEAD_SHA"] == OLD_SHA
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == "payload"
    assert not called


def test_inject_degrades_and_annotates_when_live_head_unresolved(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: {"sha": "", "ref": "", "reason": "pr_query_failed: timeout"})
    env = {}
    _inject_issue_pr_env(env, _pr_updated_evt(), RK, "qa")

    assert env["GRAPE_REVIEW_HEAD_SHA"] == OLD_SHA
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"].startswith("payload:degraded:")
    assert "pr_query_failed" in env["GRAPE_REVIEW_HEAD_SHA_SOURCE"]


def test_qa_delivery_sha_full_chain_from_authoritative_a2a_head(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority
    from src.domains.runtime.engine.repogit import (
        _build_qa_delivery_env, _delivery_info)

    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: {"sha": NEW_SHA, "ref": "feat/issue-5931", "reason": ""})
    evt = {
        "type": "a2a_event",
        "payload": {"pr_number": str(PR), "context": f"PR #{PR} 以 {OLD_SHA[:7]} 为基准"},
        "_env_extra": {"GRAPE_REVIEW_HEAD_SHA": OLD_SHA},
    }
    apply_a2a_sha_authority(RK, 0, "qa", evt, evt["payload"])
    env = dict(evt["_env_extra"])
    _inject_issue_pr_env(env, _pr_updated_evt(sha=OLD_SHA), RK, "qa")

    assert env["GRAPE_REVIEW_HEAD_SHA"] == NEW_SHA
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == DELIVERY_SHA_SOURCE_API
    delivery_info = _delivery_info(
        sha=env["GRAPE_REVIEW_HEAD_SHA"], aligned=True,
        ref=env.get("GRAPE_REVIEW_HEAD_REF") or "feat/issue-5931")
    out = _build_qa_delivery_env(
        env, RK, 5931, "/tmp/wt", delivery_info=delivery_info, task_id="")
    assert out["GRAPE_DELIVERY_SHA"] == NEW_SHA
    assert out["GRAPE_DELIVERY_SHA"] != OLD_SHA


def test_qa_delivery_sha_empty_when_alignment_not_verified():
    from src.domains.runtime.engine.repogit import (
        _build_qa_delivery_env, _delivery_info)

    env = {"GRAPE_REVIEW_HEAD_SHA": NEW_SHA}
    delivery_info = _delivery_info(
        sha="", aligned=False, reason="delivery_head_unrefreshable",
        ref="feat/issue-5931")
    out = _build_qa_delivery_env(
        env, RK, 5931, "/tmp/wt", delivery_info=delivery_info, task_id="")
    assert out["GRAPE_DELIVERY_SHA"] == ""


def test_inject_does_not_trust_existing_head_without_source(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit

    called = []
    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: called.append(1) or {
            "sha": NEW_SHA, "ref": "feat/live", "reason": ""})
    env = {"GRAPE_REVIEW_HEAD_SHA": OLD_SHA, "GRAPE_REVIEW_HEAD_REF": "feat/old"}
    _inject_issue_pr_env(env, _pr_updated_evt(sha=OLD_SHA), RK, "qa")

    assert called, "缺 SOURCE 的已存在 head 必须触发实时解析"
    assert env["GRAPE_REVIEW_HEAD_SHA"] == NEW_SHA
    assert env["GRAPE_REVIEW_HEAD_REF"] == "feat/live"
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == DELIVERY_SHA_SOURCE_API


def test_inject_marks_unverified_source_when_provenance_missing_and_query_fails(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: {"sha": "", "ref": "", "reason": "pr_query_failed: timeout"})
    env = {"GRAPE_REVIEW_HEAD_SHA": OLD_SHA}
    _inject_issue_pr_env(env, _pr_updated_evt(sha=OLD_SHA), RK, "qa")

    assert env["GRAPE_REVIEW_HEAD_SHA"] == OLD_SHA
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == "payload:degraded:unverified_source"


def test_inject_degrades_on_pr_query_rejection(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: {"sha": "", "ref": "",
                         "reason": "pr_query_rejected: HTTP 404 (status=404)"})
    env = {}
    _inject_issue_pr_env(env, _pr_updated_evt(sha=OLD_SHA), RK, "qa")

    assert env["GRAPE_REVIEW_HEAD_SHA"] == OLD_SHA
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"].startswith("payload:degraded:")
    assert "pr_query_rejected" in env["GRAPE_REVIEW_HEAD_SHA_SOURCE"]


def test_inject_degrades_on_invalid_pr_number(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: {"sha": "", "ref": "", "reason": "invalid_pr_number"})
    env = {}
    _inject_issue_pr_env(env, _pr_updated_evt(sha=OLD_SHA), RK, "qa")

    assert env["GRAPE_REVIEW_HEAD_SHA"] == OLD_SHA
    assert "invalid_pr_number" in env["GRAPE_REVIEW_HEAD_SHA_SOURCE"]


def test_delivery_sha_readers_use_authoritative_review_head():
    from src.domains.runtime.engine import agent, direct_executor

    direct_src = inspect.getsource(direct_executor._execute_agent_inner)
    worker_src = inspect.getsource(agent._execute_task_impl)
    pattern = re.compile(
        r'delivery_sha=\((env_extra|env)\.get\("GRAPE_REVIEW_HEAD_SHA"\)')
    assert pattern.search(direct_src), "direct 建树未使用权威 review head"
    assert pattern.search(worker_src), "worker 建树未使用权威 review head"
