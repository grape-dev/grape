"""Issue #5514：派发卡片携带目标 base sha 快照、失配标记与重派。

覆盖：
1. `pulls get` 同一次响应返回 head/base，派发卡片写入 target_base_sha 快照；
2. 无快照首次派发不误报失配；引入失配时标记 base_sha_mismatch 并用实时 tip 重派；
3. 任务 env 注入 GRAPE_TARGET_BASE_SHA，下游以快照为基准；
4. agent prompt 显式声明 non_ff/conflict 以快照为基准、失配需重派；
5. merge readiness 对「派发快照 != 实时 base tip」判 base_sha_mismatch（not_mergeable）。
"""
from __future__ import annotations

import pytest

RK = "gitcode:owner/repo"
HEAD = "a" * 40
BASE_OLD = "1111111" + "b" * 33
BASE_NEW = "2222222" + "c" * 33


def _resolver(monkeypatch, *, head=HEAD, base=BASE_NEW, base_ref="weekly-mys", reason=""):
    import src.domains.runtime.engine.repogit as repogit

    def _fake(repo_key, pr_number, token="", attempts=3, with_base=False):
        out = {"sha": head, "ref": "feat/issue-5514", "reason": reason}
        if with_base:
            out.update(base_sha=base, base_ref=base_ref)
        return out

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)


# ---------------------------------------------------------------- resolver / 快照


def test_resolve_head_with_base_same_response(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit
    from src.domains.runtime.vcs import api_client

    class _Client:
        def get_pr(self, n):
            return {"head": {"sha": HEAD, "ref": "feat/issue-5514"},
                    "base": {"sha": BASE_NEW, "ref": "weekly-mys"}}

    monkeypatch.setattr(api_client, "create_client", lambda repo_key, token="": _Client())
    out = repogit.resolve_pr_head_from_api(RK, "5514", with_base=True)
    assert out["sha"] == HEAD
    assert out["base_sha"] == BASE_NEW
    assert out["base_ref"] == "weekly-mys"


def test_resolve_head_default_shape_unchanged(monkeypatch):
    import src.domains.runtime.engine.repogit as repogit
    from src.domains.runtime.vcs import api_client

    class _Client:
        def get_pr(self, n):
            return {"head": {"sha": HEAD, "ref": "feat/x"},
                    "base": {"sha": BASE_NEW, "ref": "weekly-mys"}}

    monkeypatch.setattr(api_client, "create_client", lambda repo_key, token="": _Client())
    out = repogit.resolve_pr_head_from_api(RK, "5514")
    assert out == {"sha": HEAD, "ref": "feat/x", "reason": ""}, \
        "默认返回结构必须保持存量兼容"


def test_first_dispatch_snapshots_base_without_mismatch(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    _resolver(monkeypatch)
    payload = {"pr_number": "5514", "context": "审查 PR #5514"}
    evt = {"payload": payload}
    fields = apply_a2a_sha_authority(RK, 0, "qa", evt, payload)

    assert fields["target_base_sha"] == BASE_NEW
    assert fields["target_base_sha_source"] == "pulls.get:base.sha"
    assert fields["target_base_sha_at"]
    assert "base_sha_mismatch" not in fields
    assert evt["_env_extra"]["GRAPE_TARGET_BASE_SHA"] == BASE_NEW
    assert evt["_env_extra"]["GRAPE_TARGET_BASE_REF"] == "weekly-mys"


def test_base_advanced_marks_mismatch_and_redispatches_with_fresh_snapshot(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    _resolver(monkeypatch)
    payload = {"pr_number": "5514", "context": "变基派发",
               "target_base_sha": BASE_OLD, "target_base_sha_source": "pulls.get:base.sha"}
    evt = {"payload": payload}
    fields = apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    assert fields["base_sha_mismatch"] is True
    assert fields["base_sha_snapshot"] == BASE_OLD
    assert fields["base_sha_live"] == BASE_NEW
    assert fields["base_sha_mismatch_reason"] == "baseline_advanced"
    assert fields["base_sha_redispatched"] is True
    # 当前派发卡片改用新快照（旧快照保留在 base_sha_snapshot 审计）
    assert fields["target_base_sha"] == BASE_NEW
    assert payload["target_base_sha"] == BASE_NEW
    assert evt["_env_extra"]["GRAPE_TARGET_BASE_SHA"] == BASE_NEW


def test_base_unresolved_keeps_previous_snapshot(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    _resolver(monkeypatch, base="", reason="no_base_sha")
    payload = {"pr_number": "5514", "context": "变基派发",
               "target_base_sha": BASE_OLD}
    evt = {"payload": payload}
    fields = apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    # Issue #6874：既有快照本身即已解析的派发基准，PR base.sha 缺失时复用它，
    # 不得把卡片改标 unresolved（否则下游误判无基线而重复实现）。
    assert fields["target_base_sha"] == BASE_OLD, "解析失败不得丢掉既有快照"
    assert fields["target_base_sha_source"] == "existing_snapshot"
    assert fields.get("target_base_sha_unresolved") is False
    assert fields.get("target_base_sha_error") == ""


# ---------------------------------------------------------------- env / prompt / merge


def test_inject_issue_pr_env_carries_base_snapshot():
    from src.domains.runtime.pipeline.event_pipeline import _inject_issue_pr_env

    evt = {
        "type": "pull_request_updated",
        "payload": {"pull_request": {"number": 5514,
                                     "base": {"sha": BASE_OLD, "ref": "weekly-mys"}}},
    }
    env = {}
    _inject_issue_pr_env(env, evt, RK)
    assert env["GRAPE_TARGET_BASE_SHA"] == BASE_OLD
    assert env["GRAPE_TARGET_BASE_REF"] == "weekly-mys"


def test_prompt_declares_snapshot_basis_and_mismatch():
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {
        "type": "pull_request_updated",
        "repository": "owner/repo",
        "repo_key": RK,
        "issue_id": "#5514",
        "payload": {"pull_request": {"number": 5514},
                    "target_base_sha": BASE_OLD, "target_base_ref": "weekly-mys"},
    }
    prompt = build_devops_agent_prompt(evt, [], "", [], agent_type="qa")
    assert "## Target base sha (snapshot at dispatch" in prompt
    assert BASE_OLD in prompt
    assert "base_sha_mismatch" in prompt


def test_merge_readiness_flags_base_sha_mismatch():
    from src.api.merge_readiness import NOT_MERGEABLE, evaluate_merge_readiness

    detail = {
        "mergeable": True,
        "can_merge_check": True,
        "mergeable_state": {"approval_reviewers_required_passed": True,
                            "merge_request_switch": {"approval_required_reviewers_count": 0}},
        "base": {"sha": BASE_NEW, "ref": "weekly-mys"},
    }
    r = evaluate_merge_readiness(detail, "gitcode", target_base_sha=BASE_OLD)
    assert r["ready"] is False
    assert r["verdict"] == NOT_MERGEABLE
    assert any(it["code"] == "base_sha_mismatch" for it in r["missing"])


def test_merge_readiness_aligned_snapshot_stays_ready():
    from src.api.merge_readiness import READY, evaluate_merge_readiness

    detail = {
        "mergeable": True,
        "can_merge_check": True,
        "mergeable_state": {"approval_reviewers_required_passed": True,
                            "merge_request_switch": {"approval_required_reviewers_count": 0}},
        "base": {"sha": BASE_NEW, "ref": "weekly-mys"},
    }
    r = evaluate_merge_readiness(detail, "gitcode", target_base_sha=BASE_NEW)
    assert r["verdict"] == READY


# ---------------------------------------------------------------- 收敛/闭环回归


def test_sha_equality_single_implementation():
    """QA Standards 1：sha 等值全仓统一委托 kernel.sha_snapshot.same_commit。"""
    from src.kernel.sha_snapshot import same_commit
    from src.domains.runtime.engine import a2a_sha_authority, qa_verdict_dispatch_guard
    from src.api import merge_readiness

    assert a2a_sha_authority._same_commit("abcdef1", "abcdef1" + "0" * 33) is True
    assert qa_verdict_dispatch_guard._sha_aligned("abcdef1", "abcdef1" + "0" * 33) is True
    assert merge_readiness.evaluate_conflict("abcdef1", "abcdef1" + "0" * 33)["mismatch"] is False
    # 短于 MIN_SHA_LEN 一律不可判定，四处同阈值
    assert same_commit("abc", "abc") is False


def test_capture_base_false_preserves_structure(monkeypatch):
    """QA Standards 7：默认 capture_base=False 不额外产出 target_base_sha 字段。"""
    import src.domains.runtime.engine.repogit as repogit
    from src.domains.runtime.engine.a2a_sha_authority import build_sha_authority_payload

    def _fake(*a, **k):
        return {"sha": HEAD, "ref": "feat/x", "reason": ""}

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)
    out = build_sha_authority_payload("审查 head " + HEAD, "5514", RK, "qa")
    assert "target_base_sha" not in out
    assert "target_base_sha_source" not in out

    out2 = build_sha_authority_payload(
        "审查 head " + HEAD, "5514", RK, "qa", capture_base=True)
    assert out2["target_base_sha"] == ""
    assert out2["target_base_sha_source"] == "unresolved"
    assert out2["target_base_sha_unresolved"] is True


def test_aligned_dispatch_clears_mismatch_keeps_audit(monkeypatch):
    """QA Spec 3：对齐派发显式清空 mismatch/redispatch，保留 base_sha_snapshot 审计。"""
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    _resolver(monkeypatch)
    payload = {"pr_number": "5514", "context": "变基派发",
               "target_base_sha": BASE_NEW,
               "base_sha_mismatch": True, "base_sha_snapshot": BASE_OLD,
               "base_sha_live": BASE_NEW, "base_sha_mismatch_reason": "baseline_advanced",
               "base_sha_mismatch_at": "2026-12-04T00:00:00+00:00",
               "base_sha_redispatched": True}
    evt = {"payload": payload}
    fields = apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    assert fields["base_sha_mismatch"] is False
    assert fields["base_sha_redispatched"] is False
    assert fields["base_sha_snapshot"] == BASE_OLD, "审计快照必须保留"
    assert payload["base_sha_mismatch"] is False
    assert payload["base_sha_snapshot"] == BASE_OLD


def test_first_dispatch_unresolved_is_explicit(monkeypatch):
    """QA Spec 2：首次即解析失败 → 显式 unresolved 卡片态，不再静默派发空快照。"""
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    _resolver(monkeypatch, base="", reason="no_base_sha")
    payload = {"pr_number": "5514", "context": "变基派发"}
    evt = {"payload": payload}
    fields = apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    assert fields["target_base_sha_unresolved"] is True
    assert fields["target_base_sha_source"] == "unresolved"
    assert payload["target_base_sha_unresolved"] is True


def test_evaluate_conflict_never_falls_back_to_live():
    """QA Standards 7：无快照时 basis 为空串，绝不回落实时 tip。"""
    from src.kernel.sha_snapshot import evaluate_conflict

    r = evaluate_conflict("", BASE_NEW)
    assert r["basis"] == ""
    assert r["mismatch"] is False
    assert r["reason"] == "no_base_snapshot"


def test_evaluate_non_ff_uses_snapshot_basis():
    from src.kernel.sha_snapshot import evaluate_non_ff

    ok = evaluate_non_ff(BASE_OLD, HEAD, lambda b, h: True)
    assert ok["passed"] is True and ok["basis"] == BASE_OLD
    bad = evaluate_non_ff(BASE_OLD, HEAD, lambda b, h: False)
    assert bad["passed"] is False and bad["reason"] == "head_not_descendant_of_base_snapshot"
    unresolved = evaluate_non_ff("", HEAD, lambda b, h: True)
    assert unresolved["passed"] is None and unresolved["reason"] == "no_base_snapshot"


def test_merge_readiness_non_ff_blocked_by_snapshot():
    """evaluate_non_ff 接入真实合入判定：non_ff_passed=False 且以派发快照为基准。"""
    from src.api.merge_readiness import NOT_MERGEABLE, evaluate_merge_readiness

    detail = {
        "mergeable": True,
        "can_merge_check": True,
        "head": {"sha": HEAD},
        "mergeable_state": {
            "approval_reviewers_required_passed": True,
            "merge_request_switch": {"approval_required_reviewers_count": 0},
            "non_ff_passed": False,
        },
        "base": {"sha": BASE_OLD, "ref": "weekly-mys"},
    }
    r = evaluate_merge_readiness(detail, "gitcode", target_base_sha=BASE_OLD)
    assert r["verdict"] == NOT_MERGEABLE
    assert any(it["code"] == "non_ff_base_snapshot" for it in r["missing"])
    assert r["fields"]["non_ff"]["basis"] == BASE_OLD


def test_merge_pull_dispatch_snapshot_reads_ledger(monkeypatch):
    """QA Spec 1：合入路径从事件账本自动取最近派发快照（非 opt-in）。"""
    import json
    from src.domains.runtime import public as rt_public
    from src.api.git_repo_api import _dispatch_base_snapshot

    rows = [(42, json.dumps({"target_base_sha": BASE_NEW,
                             "target_base_ref": "weekly-mys"}))]
    seen = {}

    def _fake_query(select, where="", params=(), order_by="", limit=0, offset=0):
        seen["params"] = params
        return rows

    monkeypatch.setattr(rt_public, "query_events_any", _fake_query)
    detail = {"number": 2960, "issues": [{"number": 5514}]}
    got = _dispatch_base_snapshot(RK, detail)
    assert got == BASE_NEW
    assert seen["params"][0] == RK
    assert "#5514" in seen["params"]
