"""Issue #7637：派发层同源注入 ARTICLE_TARGET_BRANCH，sre 合并门不再读空。"""
from __future__ import annotations

RK = "gitcode:owner/repo"
HEAD = "a" * 40
BASE = "b" * 40


def _resolver(monkeypatch, *, head=HEAD, base=BASE, base_ref="main"):
    import src.domains.runtime.engine.repogit as repogit

    def _fake(repo_key, pr_number, token="", attempts=3, with_base=False):
        out = {"sha": head, "ref": "feat/issue-7637", "reason": ""}
        if with_base:
            out.update(base_sha=base, base_ref=base_ref)
        return out

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake)


def test_a2a_sre_dispatch_injects_same_source_article_target_branch(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    _resolver(monkeypatch)
    payload = {"pr_number": "29", "context": "sre 归档派发",
               "target_base_ref": "main"}
    evt = {"payload": payload}
    fields = apply_a2a_sha_authority(RK, 0, "sre", evt, payload)

    assert fields["target_base_ref"] == "main"
    ext = evt["_env_extra"]
    assert ext["GRAPE_TARGET_BASE_REF"] == "main"
    assert ext["ARTICLE_TARGET_BRANCH"] == "main"


def test_issue_pr_env_injects_same_source_article_target_branch():
    from src.domains.runtime.pipeline.event_pipeline import _inject_issue_pr_env

    evt = {
        "type": "pull_request_merged",
        "payload": {"pull_request": {"number": 29,
                                     "base": {"sha": BASE, "ref": "main"}}},
    }
    env = {}
    _inject_issue_pr_env(env, evt, RK, "sre")

    assert env["GRAPE_TARGET_BASE_REF"] == "main"
    assert env["ARTICLE_TARGET_BRANCH"] == "main"


def test_issue_pr_env_falls_back_to_existing_target_base_ref():
    from src.domains.runtime.pipeline.event_pipeline import _inject_issue_pr_env

    evt = {
        "type": "pull_request_merged",
        "payload": {"pull_request": {"number": 29}},
        "_env_extra": {"GRAPE_TARGET_BASE_REF": "main"},
    }
    env = {"GRAPE_TARGET_BASE_REF": "main"}
    _inject_issue_pr_env(env, evt, RK, "sre")

    assert env["ARTICLE_TARGET_BRANCH"] == "main"


def test_issue_pr_env_without_target_base_ref_keeps_original_behavior():
    from src.domains.runtime.pipeline.event_pipeline import _inject_issue_pr_env

    evt = {
        "type": "pull_request_merged",
        "payload": {"pull_request": {"number": 29}},
    }
    env = {}
    _inject_issue_pr_env(env, evt, RK, "sre")

    assert "GRAPE_TARGET_BASE_REF" not in env
    assert "ARTICLE_TARGET_BRANCH" not in env


def test_issue_pr_env_preserves_explicit_article_target_branch():
    from src.domains.runtime.pipeline.event_pipeline import _inject_issue_pr_env

    evt = {
        "type": "pull_request_merged",
        "payload": {"pull_request": {"number": 29,
                                     "base": {"sha": BASE, "ref": "main"}}},
    }
    env = {"ARTICLE_TARGET_BRANCH": "custom"}
    _inject_issue_pr_env(env, evt, RK, "sre")

    assert env["ARTICLE_TARGET_BRANCH"] == "custom"
    assert env["GRAPE_TARGET_BASE_REF"] == "main"