"""Issue #5931：pull_request_updated 任务 env 必须刷新为权威 PR head。

回归现场：PR #2946 新 head `d1453e89…` 触发的 QA 任务，env 的
`GRAPE_REVIEW_HEAD_SHA` / `GRAPE_DELIVERY_SHA` 仍是上一轮已归档的旧 head
`6fc686f0…`。根因两层：

1. `a2a_dispatch.apply_a2a_sha_authority` 已用 pulls.get 解析权威 delivery_sha，
   但写 `evt["_env_extra"]` 用 `setdefault`，旧值存在时永不刷新；
2. `event_pipeline._inject_issue_pr_env` 在 `_env_extra` 合并之后又用 webhook
   payload 的 head 无条件覆盖，权威值被滞后的 payload 覆盖回去。

覆盖：权威值覆盖旧 payload、注入侧不以 payload 覆盖权威、inspector（qa）在
未经过 A2A 派发时以 pulls.get 为准、解析失败降级保留旧值并显式标注，以及
`GRAPE_DELIVERY_SHA` 与 `GRAPE_REVIEW_HEAD_SHA` 同源。
"""
from __future__ import annotations

import inspect
import re

import pytest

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
    from src.api.a2a_dispatch import apply_a2a_sha_authority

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
    assert evt["_env_extra"]["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == "pulls.get:head.sha"


def test_inject_keeps_authoritative_env_over_stale_payload(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit

    called = []
    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda *a, **k: called.append(1) or {"sha": "", "reason": ""})
    env = {
        "GRAPE_REVIEW_HEAD_SHA": NEW_SHA,
        "GRAPE_REVIEW_HEAD_REF": "feat/issue-5931",
        "GRAPE_REVIEW_HEAD_SHA_SOURCE": "pulls.get:head.sha",
    }
    _inject_issue_pr_env(env, _pr_updated_evt(), RK, "qa")

    assert env["GRAPE_REVIEW_HEAD_SHA"] == NEW_SHA
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == "pulls.get:head.sha"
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
    assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == "pulls.get:head.sha"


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


def test_qa_delivery_sha_shares_authoritative_review_head():
    from src.domains.runtime.engine.repogit import _build_qa_delivery_env

    env = {"GRAPE_REVIEW_HEAD_SHA": NEW_SHA}
    out = _build_qa_delivery_env(
        env, RK, 5931, "/tmp/wt",
        delivery_info={"sha": env["GRAPE_REVIEW_HEAD_SHA"], "aligned": True,
                       "ref": "feat/issue-5931"},
        task_id="")
    assert out["GRAPE_DELIVERY_SHA"] == NEW_SHA


def test_delivery_sha_readers_use_authoritative_review_head():
    """审计：direct/worker 建树都以 `GRAPE_REVIEW_HEAD_SHA` 为交付 sha 来源。"""
    from src.domains.runtime.engine import agent, direct_executor

    direct_src = inspect.getsource(direct_executor._execute_agent_inner)
    worker_src = inspect.getsource(agent._execute_task_impl)
    pattern = re.compile(
        r'delivery_sha=\((env_extra|env)\.get\("GRAPE_REVIEW_HEAD_SHA"\)')
    assert pattern.search(direct_src), "direct 建树未使用权威 review head"
    assert pattern.search(worker_src), "worker 建树未使用权威 review head"