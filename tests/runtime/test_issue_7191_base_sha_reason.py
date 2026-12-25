"""Issue #7191：派发卡片目标基线 sha 的来源 PR 号与失败原因码。

覆盖：
1. 关联 PR 的 base.sha 命中：卡片带 target_base_sha / ref / 来源 PR 号；
2. 分支 tip / 既有快照命中：不写来源 PR 号（其 sha 可能不同于 PR base.sha）；
3. 失败三态：无关联 PR → no_associated_pr；PR 缺 base → pr_base_missing；
   VCS 异常 → vcs_error（含分支 tip 不可得时同 Issue open PR 预检失败）；卡片未
   声明目标分支 → target_branch_unresolved 原样保留（Issue #7290 闸门放行）；
4. 快照复用与失配重派仍走既有语义（不因原因码改造回落实时 tip）；
5. 只读解析出口与事件回显同步来源 PR 号。
"""
from __future__ import annotations

RK = "gitcode:owner/repo"
SHA_PR = "a" * 40
SHA_HEAD = "b" * 40
SHA_TIP = "c" * 40
SHA_OLD = "d" * 40
BRANCH = "weekly-mys"


def _open_pr(base_sha=SHA_PR, base_ref=BRANCH, pr_number=12):
    return lambda repo_key, issue_number: {
        "pr_number": pr_number, "base_sha": base_sha,
        "base_ref": base_ref, "source": "open_pr:base.sha", "error": ""}


def _tip(sha=SHA_TIP, ref=BRANCH, error=""):
    return lambda repo_key, branch, token="": {
        "sha": sha, "ref": ref, "source": "api:branch_tip", "error": error}


# ---------------------------------------------------------------- success / source PR


def test_pr_base_sha_carries_source_pr_number():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, pr_base_sha=SHA_PR, pr_base_ref=BRANCH, associated_pr_number="218")
    assert out["target_base_sha"] == SHA_PR
    assert out["target_base_ref"] == BRANCH
    assert out["target_base_sha_pr"] == "218"
    assert out["target_base_sha_unresolved"] is False


def test_build_payload_carries_source_pr_number():
    from src.domains.runtime.engine.a2a_sha_authority import (
        build_sha_authority_payload,
    )

    out = build_sha_authority_payload(
        "PR 派发", 218, RK, "coding", capture_base=True,
        resolver=lambda repo_key, pr: {
            "sha": SHA_HEAD, "ref": "feat/issue-7191",
            "base_sha": SHA_PR, "base_ref": BRANCH})
    assert out["target_base_sha"] == SHA_PR
    assert out["target_base_sha_pr"] == "218"


def test_open_pr_resolution_carries_source_pr_number():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, issue_number="7191", open_pr_resolver=_open_pr(pr_number=12))
    assert out["target_base_sha"] == SHA_PR
    assert out["target_base_sha_pr"] == "12"


def test_branch_tip_hit_omits_source_pr_number():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, issue_number="7191",
        open_pr_resolver=_open_pr(base_sha="", pr_number=12),
        branch_resolver=_tip())
    assert out["target_base_sha"] == SHA_TIP
    assert out["target_base_sha_source"] == "api:branch_tip"
    assert "target_base_sha_pr" not in out


def test_build_payload_branch_tip_fallback_omits_source_pr_number():
    from src.domains.runtime.engine.a2a_sha_authority import (
        build_sha_authority_payload,
    )

    out = build_sha_authority_payload(
        "PR 派发", 218, RK, "coding", capture_base=True,
        resolver=lambda repo_key, pr: {
            "sha": SHA_HEAD, "ref": "feat/issue-7191",
            "base_sha": "", "base_ref": BRANCH},
        branch_resolver=_tip())
    assert out["target_base_sha"] == SHA_TIP
    # 分支 tip 命中不写来源 PR；卡片层显式空串覆盖上一派残留的 PR 号。
    assert out.get("target_base_sha_pr", "") == ""


# ---------------------------------------------------------------- failure reasons


def test_no_associated_pr_reason():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, issue_number="7191", target_branch=BRANCH,
        open_pr_resolver=lambda repo_key, issue_number: {},
        branch_resolver=_tip(sha="", ref="", error="target_branch_not_found"),
        default_branch_resolver=lambda repo_key: "main")
    assert out["target_base_sha"] == ""
    assert out["target_base_sha_unresolved"] is True
    assert out["target_base_sha_error"] == "no_associated_pr"


def test_pr_base_missing_reason():
    from src.domains.runtime.engine.a2a_sha_authority import (
        build_sha_authority_payload,
    )

    out = build_sha_authority_payload(
        "PR 派发", 218, RK, "coding", capture_base=True,
        resolver=lambda repo_key, pr: {
            "sha": SHA_HEAD, "ref": "feat/issue-7191",
            "base_sha": "", "base_ref": ""},
        branch_resolver=_tip(sha="", ref="", error="target_branch_not_found"),
        default_branch_resolver=lambda repo_key: "")
    assert out["target_base_sha"] == ""
    assert out["target_base_sha_error"] == "pr_base_missing"


def test_vcs_error_reason_when_branch_unreachable():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, pr_base_sha="", pr_base_ref=BRANCH, associated_pr_number="218",
        branch_resolver=_tip(sha="", error="vcs_unreachable"))
    assert out["target_base_sha_error"] == "vcs_error"


def test_vcs_error_reason_when_open_pr_precheck_failed():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, issue_number="7191",
        open_pr_resolver=lambda repo_key, issue_number: {
            "pr_number": 0, "base_sha": "", "base_ref": "",
            "error": "pr_query_failed: upstream 503"},
        branch_resolver=_tip(sha="", ref="", error="target_branch_not_found"),
        default_branch_resolver=lambda repo_key: "")
    assert out["target_base_sha"] == ""
    assert out["target_base_sha_error"] == "vcs_error"


def test_vcs_error_reason_when_pr_query_failed():
    from src.domains.runtime.engine.a2a_sha_authority import (
        build_sha_authority_payload,
    )

    def _raise(repo_key, pr, **kwargs):
        raise RuntimeError("upstream timeout")

    out = build_sha_authority_payload(
        "PR 派发", 218, RK, "coding", capture_base=True, resolver=_raise,
        branch_resolver=_tip(sha="", ref="", error="target_branch_not_found"),
        default_branch_resolver=lambda repo_key: "")
    assert out["target_base_sha"] == ""
    assert out["target_base_sha_error"] == "vcs_error"


def test_classification_uses_code_prefix_not_free_text():
    from src.kernel.sha_snapshot import classify_base_sha_error

    # 细节里出现 timeout/unreachable 不改变归类，只认错误码前段。
    assert classify_base_sha_error(
        "no_head_sha: upstream timeout unreachable",
        has_associated_pr=True) == "pr_base_missing"
    assert classify_base_sha_error("vcs_unreachable", has_associated_pr=False) == "vcs_error"


def test_open_pr_precheck_without_token_is_vcs_error():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, issue_number="7191",
        open_pr_resolver=lambda repo_key, issue_number: {
            "pr_number": 0, "base_sha": "", "base_ref": "",
            "error": "no_repo_token"},
        branch_resolver=_tip(sha="", ref="", error="target_branch_not_found"),
        default_branch_resolver=lambda repo_key: "main")
    assert out["target_base_sha"] == ""
    assert out["target_base_sha_error"] == "vcs_error"


def test_open_pr_issue_ref_filter_unavailable_is_vcs_error():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, issue_number="7191",
        open_pr_resolver=lambda repo_key, issue_number: {
            "pr_number": 0, "base_sha": "", "base_ref": "",
            "error": "issue_ref_filter_unavailable"},
        branch_resolver=_tip(sha="", ref="", error="target_branch_not_found"),
        default_branch_resolver=lambda repo_key: "")
    assert out["target_base_sha_error"] == "vcs_error"


def test_explicit_pr_missing_base_labels_borrowing_open_pr():
    from src.domains.runtime.engine.a2a_sha_authority import (
        build_sha_authority_payload,
    )

    out = build_sha_authority_payload(
        "PR 派发", 218, RK, "coding", capture_base=True,
        issue_number="7191",
        resolver=lambda repo_key, pr: {
            "sha": SHA_HEAD, "ref": "feat/issue-7191",
            "base_sha": "", "base_ref": BRANCH},
        open_pr_resolver=_open_pr(pr_number=12))
    assert out["target_base_sha"] == SHA_PR
    assert out["target_base_sha_source"] == "open_pr:base.sha"
    # 借用 open PR 的 base.sha，来源 PR 必须是 open PR 本身，不是缺 base 的显式 PR。
    assert out["target_base_sha_pr"] == "12"


# ---------------------------------------------------------------- snapshot reuse


def test_snapshot_mismatch_keeps_reason_code_out_of_aligned_path(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda repo_key, pr_number, token="", attempts=3, with_base=False: {
            "sha": SHA_HEAD, "ref": "feat/issue-7191",
            "base_sha": SHA_PR, "base_ref": BRANCH, "reason": ""})

    payload = {"pr_number": "218", "context": "变基派发",
               "target_base_sha": SHA_OLD, "target_base_ref": BRANCH}
    evt = {"payload": payload}
    fields = apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    assert fields["target_base_sha"] == SHA_PR
    assert fields["base_sha_mismatch"] is True
    assert fields["base_sha_snapshot"] == SHA_OLD
    assert fields.get("target_base_sha_error") == ""
    assert fields["target_base_sha_pr"] == "218"


def test_branch_tip_redispatch_clears_stale_source_pr(monkeypatch):
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setattr(
        repogit, "resolve_pr_head_from_api",
        lambda repo_key, pr_number, token="", attempts=3, with_base=False: {
            "sha": SHA_HEAD, "ref": "feat/issue-7191",
            "base_sha": "", "base_ref": BRANCH, "reason": ""})
    monkeypatch.setattr(repogit, "resolve_issue_open_pr_base",
                        lambda repo_key, issue_number, token="": {})
    monkeypatch.setattr(repogit, "resolve_repo_default_branch",
                        lambda repo_key: "")
    monkeypatch.setattr(repogit, "resolve_branch_tip_sha",
                        lambda repo_key, branch, token="": {
                            "sha": SHA_TIP, "ref": branch,
                            "source": "api:branch_tip", "error": ""})

    payload = {"pr_number": "218", "context": "变基派发",
               "target_base_sha": SHA_OLD, "target_base_ref": BRANCH,
               "target_base_sha_pr": "12"}
    evt = {"payload": payload}
    fields = apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    assert fields["target_base_sha"] == SHA_TIP
    assert fields["target_base_sha_source"] == "api:branch_tip"
    # 上一派残留的 PR 号必须被覆盖为空，不得随分支 tip 继续向下游透传。
    assert fields["target_base_sha_pr"] == ""
    assert payload["target_base_sha_pr"] == ""


# ---------------------------------------------------------------- endpoint


class _Scope:
    resolved = True
    repo_key = RK
    probe_key = RK
    attempted_keys = (RK,)
    resolution_source = "explicit"

    def error(self):
        return None


def _patch_endpoint(monkeypatch):
    from src.domains.runtime import event_store
    from src.domains.runtime.routes import webhook

    monkeypatch.setattr(webhook, "_resolve_a2a_repo_scope", lambda repository: _Scope())
    monkeypatch.setattr(webhook, "_authorize_a2a", lambda request, repo_key: None)
    monkeypatch.setattr(
        webhook, "_a2a_base_sha_latest_event",
        lambda repo_key, issue_query="", pr_query="", event_seq=0: {})
    merged = {}

    def _merge(seq, extra):
        merged.update(extra)
        return True

    monkeypatch.setattr(event_store, "merge_event_payload", _merge)
    return webhook, merged


def test_endpoint_surfaces_vcs_error_from_open_pr_precheck(monkeypatch):
    webhook, merged = _patch_endpoint(monkeypatch)
    from src.domains.runtime.engine import repogit

    monkeypatch.setattr(repogit, "resolve_issue_open_pr_base",
                        lambda repo_key, issue_number, token="": {
                            "pr_number": 0, "base_sha": "", "base_ref": "",
                            "error": "no_repo_token"})
    monkeypatch.setattr(repogit, "resolve_repo_default_branch",
                        lambda repo_key: "main")
    monkeypatch.setattr(repogit, "resolve_branch_tip_sha",
                        lambda repo_key, branch, token="": {
                            "sha": "", "ref": branch,
                            "source": "api:branch_tip",
                            "error": "target_branch_not_found"})

    body = webhook.A2ABaseShaResolveBody(
        repository="owner/repo", issue_number="7191", pr_number=0)
    out = webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)

    assert out["ok"] is False
    assert out["target_base_sha"] == ""
    assert out["target_base_sha_error"] == "vcs_error"
    # 解析失败不回写，旧事件快照保持不变。
    assert merged == {}


def test_endpoint_clears_stale_source_pr_on_branch_tip(monkeypatch):
    from src.domains.runtime import event_store
    from src.domains.runtime.routes import webhook

    latest = {"seq": 9, "payload": {
        "target_base_sha": SHA_OLD, "target_base_ref": BRANCH,
        "target_base_sha_pr": "12"}}
    monkeypatch.setattr(webhook, "_resolve_a2a_repo_scope", lambda repository: _Scope())
    monkeypatch.setattr(webhook, "_authorize_a2a", lambda request, repo_key: None)
    monkeypatch.setattr(
        webhook, "_a2a_base_sha_latest_event",
        lambda repo_key, issue_query="", pr_query="", event_seq=0: latest)
    merged = {}

    def _merge(seq, extra):
        merged.update(extra)
        return True

    monkeypatch.setattr(event_store, "merge_event_payload", _merge)
    from src.domains.runtime.engine import repogit

    monkeypatch.setattr(repogit, "resolve_issue_open_pr_base",
                        lambda repo_key, issue_number, token="": {})
    monkeypatch.setattr(repogit, "resolve_repo_default_branch",
                        lambda repo_key: "")
    monkeypatch.setattr(repogit, "resolve_branch_tip_sha",
                        lambda repo_key, branch, token="": {
                            "sha": SHA_TIP, "ref": branch,
                            "source": "api:branch_tip", "error": ""})

    body = webhook.A2ABaseShaResolveBody(
        repository="owner/repo", issue_number="7191", pr_number=0,
        target_branch=BRANCH)
    out = webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)

    assert out["ok"] is True
    assert out["target_base_sha"] == SHA_TIP
    assert out["target_base_sha_pr"] == ""
    # 回写事件快照时也覆盖旧 PR 号，而不是保留上一派的值。
    assert merged["target_base_sha_pr"] == ""


# ---------------------------------------------------------------- echo


def test_event_echo_surfaces_source_pr_number():
    from src.domains.runtime.engine.a2a_sha_authority import build_event_sha_echo

    echo = build_event_sha_echo({
        "target_base_sha": SHA_PR, "target_base_sha_source": "pulls.get:base.sha",
        "target_base_sha_pr": "218", "target_base_sha_unresolved": False})
    assert echo["target_base_sha_pr"] == "218"