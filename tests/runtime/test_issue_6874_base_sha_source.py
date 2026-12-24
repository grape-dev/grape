"""Issue #6874：派发卡片目标 base 的可解析来源与 unresolved 清标。

覆盖：
1. 同 Issue open PR 的 base.sha 优先于分支 tip；只有 base.ref 时用该 ref 解析 tip；
2. pr_number=0 建 PR 卡的派发装配 / apply 走 open PR 预检；
3. 有 PR 但 base.sha 缺失时回退目标分支 tip，不再落 unresolved；既有快照可兜底；
4. 失败态携带候选 target_base_ref 与显式错误码；
5. 已有快照可兜底本轮缺失的 PR base.sha；
6. worker 进程挂载 `POST /api/a2a/base-sha/resolve`；
7. 契约：unresolved 失败态必须带 target_base_ref / target_base_sha_error。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
RK = "gitcode:owner/repo"
SHA_PR = "a" * 40
SHA_TIP = "b" * 40
SHA_HEAD = "c" * 40
SHA_OLD = "d" * 40
BRANCH = "weekly-mys"


def _open_pr(base_sha=SHA_PR, base_ref=BRANCH, pr_number=12):
    def _resolver(repo_key, issue_number):
        return {"pr_number": pr_number, "base_sha": base_sha,
                "base_ref": base_ref, "source": "open_pr:base.sha", "error": ""}

    return _resolver


def _tip(sha=SHA_TIP, ref=BRANCH):
    return lambda repo_key, branch, token="": {
        "sha": sha, "ref": ref, "source": "api:branch_tip", "error": ""}


# ---------------------------------------------------------------- resolver


def test_open_pr_base_sha_wins_over_branch_tip():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, target_branch=BRANCH, issue_number="6874",
        open_pr_resolver=_open_pr(), branch_resolver=_tip())
    assert out["target_base_sha"] == SHA_PR
    assert out["target_base_ref"] == BRANCH
    assert out["target_base_sha_source"] == "open_pr:base.sha"
    assert out["target_base_sha_unresolved"] is False


def test_open_pr_ref_only_resolves_branch_tip():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, issue_number="6874",
        open_pr_resolver=_open_pr(base_sha="", base_ref=BRANCH),
        branch_resolver=_tip())
    assert out["target_base_sha"] == SHA_TIP
    assert out["target_base_ref"] == BRANCH
    assert out["target_base_sha_source"] == "api:branch_tip"


def test_open_pr_ref_wins_over_scene_work_branch():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    open_ref = "feat/stack-base"

    def _tip_by_ref(repo_key, branch, token=""):
        return {"sha": SHA_TIP if branch == open_ref else SHA_OLD,
                "ref": branch, "source": "api:branch_tip", "error": ""}

    out = resolve_target_base_sha(
        RK, target_branch=BRANCH, issue_number="6874",
        open_pr_resolver=_open_pr(base_sha="", base_ref=open_ref),
        branch_resolver=_tip_by_ref)
    assert out["target_base_sha"] == SHA_TIP
    assert out["target_base_ref"] == open_ref
    assert out["target_base_sha_source"] == "api:branch_tip"
    assert out["target_base_sha_unresolved"] is False


def test_failure_keeps_candidate_ref_and_explicit_error():
    from src.domains.runtime.engine.a2a_sha_authority import resolve_target_base_sha

    out = resolve_target_base_sha(
        RK, issue_number="6874", open_pr_resolver=_open_pr(base_sha="", base_ref=""),
        default_branch_resolver=lambda repo_key: "main")
    assert out["target_base_sha"] == ""
    assert out["target_base_ref"] == "main"
    assert out["target_base_sha_unresolved"] is True
    assert out["target_base_sha_error"] == "pr_base_missing"


# ---------------------------------------------------------------- dispatch


def test_build_pr_zero_uses_open_pr_base():
    from src.domains.runtime.engine.a2a_sha_authority import (
        build_sha_authority_payload,
    )

    out = build_sha_authority_payload(
        "建 PR 派发", 0, RK, "coding", capture_base=True,
        issue_number="6874", open_pr_resolver=_open_pr(), branch_resolver=_tip())
    assert out["target_base_sha"] == SHA_PR
    assert out["target_base_ref"] == BRANCH
    assert out["target_base_sha_source"] == "open_pr:base.sha"
    assert out["target_base_sha_unresolved"] is False
    assert out["target_base_sha_error"] == ""


def test_build_pr_missing_base_sha_falls_back_to_branch_tip():
    from src.domains.runtime.engine.a2a_sha_authority import (
        build_sha_authority_payload,
    )

    out = build_sha_authority_payload(
        "PR 派发", 12, RK, "coding", capture_base=True, issue_number="6874",
        resolver=lambda repo_key, pr: {
            "sha": SHA_HEAD, "ref": "feat/issue-6874",
            "base_sha": "", "base_ref": BRANCH},
        branch_resolver=_tip(), open_pr_resolver=_open_pr(base_sha="", base_ref=""))
    assert out["target_base_sha"] == SHA_TIP
    assert out["target_base_ref"] == BRANCH
    assert out["target_base_sha_source"] == "api:branch_tip"
    assert out["target_base_sha_unresolved"] is False


def test_build_pr_missing_base_sha_uses_existing_snapshot():
    from src.domains.runtime.engine.a2a_sha_authority import (
        build_sha_authority_payload,
    )

    out = build_sha_authority_payload(
        "PR 派发", 12, RK, "coding", capture_base=True,
        existing_base_sha=SHA_OLD, existing_base_ref=BRANCH,
        resolver=lambda repo_key, pr: {
            "sha": SHA_HEAD, "ref": "feat/issue-6874",
            "base_sha": "", "base_ref": ""},
        branch_resolver=_tip(sha="", ref=BRANCH))
    assert out["target_base_sha"] == SHA_OLD
    assert out["target_base_sha_source"] == "existing_snapshot"
    assert out["target_base_sha_unresolved"] is False


def test_apply_build_card_prechecks_open_pr(monkeypatch):
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority

    monkeypatch.setattr(repogit, "resolve_issue_open_pr_base", _open_pr())
    monkeypatch.setattr(repogit, "resolve_repo_default_branch", lambda *a, **k: "main")

    payload = {"issue_number": "6874", "context": "建 PR 派发", "pr_number": 0}
    evt = {"payload": payload, "issue_id": "#6874"}
    fields = apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    assert fields["target_base_sha"] == SHA_PR
    assert fields["target_base_sha_source"] == "open_pr:base.sha"
    assert fields["target_base_sha_unresolved"] is False
    assert payload["target_base_sha"] == SHA_PR


# ---------------------------------------------------------------- endpoint / route


_WORKER_ROUTES_TPL = (
    "import json,sys;"
    "from importlib import import_module;"
    "from src.api.openapi import _registered_pairs;"
    "m=import_module(sys.argv[1]);"
    "print(json.dumps(sorted(_registered_pairs(m.app))))"
)


def test_worker_mounts_base_sha_resolve_route():
    proc = subprocess.run(
        [sys.executable, "-c", _WORKER_ROUTES_TPL, "src.api.grape_worker_server"],
        cwd=ROOT, capture_output=True, timeout=180, check=False,
        env={**os.environ, "PYTHONUNBUFFERED": "1"})
    assert proc.returncode == 0, (
        "worker 进程装配失败：" + (proc.stderr or b"").decode(errors="replace")[-800:])
    pairs = {(str(p), str(m).upper()) for p, m in json.loads(proc.stdout or "[]")}
    assert ("/api/a2a/base-sha/resolve", "POST") in pairs


# ---------------------------------------------------------------- contract


def test_contract_requires_fields_for_unresolved_state():
    jsonschema = pytest.importorskip("jsonschema")
    with open(os.path.join(ROOT, "contracts", "a2a_handoff.schema.json"),
              encoding="utf-8") as f:
        schema = json.load(f)

    # resolved ref + error → valid
    jsonschema.validate({
        "agent": "coding",
        "payload": {"repository": "o/r", "issue_number": "6874",
                    "target_base_sha_unresolved": True,
                    "target_base_ref": "main",
                    "target_base_sha_error": "target_branch_unresolved"},
    }, schema)

    # Issue #6874: omitted ref (no candidate) + error → valid
    jsonschema.validate({
        "agent": "coding",
        "payload": {"repository": "o/r", "issue_number": "6874",
                    "target_base_sha_unresolved": True,
                    "target_base_sha_error": "target_branch_unresolved"},
    }, schema)

    # empty-string ref violates minLength:1 even when key is present
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({
            "agent": "coding",
            "payload": {"repository": "o/r", "issue_number": "6874",
                        "target_base_sha_unresolved": True,
                        "target_base_ref": "",
                        "target_base_sha_error": "target_branch_unresolved"},
        }, schema)

    # missing error still fails (required)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({
            "agent": "coding",
            "payload": {"repository": "o/r", "issue_number": "6874",
                        "target_base_sha_unresolved": True,
                        "target_base_ref": "main"},
        }, schema)


def test_producer_no_candidate_omits_ref_and_passes_contract():
    """End-to-end: when no candidate branch exists, the producer omits
    target_base_ref (instead of writing an empty string) and the output
    passes contract validation."""
    jsonschema = pytest.importorskip("jsonschema")
    from src.domains.runtime.engine.a2a_sha_authority import (
        build_sha_authority_payload,
    )

    out = build_sha_authority_payload(
        "PR dispatch", 12, RK, "coding", capture_base=True, issue_number="6874",
        resolver=lambda repo_key, pr: {
            "sha": SHA_HEAD, "ref": "feat/issue-6874",
            "base_sha": "", "base_ref": ""},
        branch_resolver=_tip(sha="", ref=""),
        default_branch_resolver=lambda repo_key: "")

    assert out["target_base_sha"] == ""
    assert out["target_base_sha_unresolved"] is True
    assert "target_base_ref" not in out, (
        "producer should omit target_base_ref when no candidate, "
        f"got: {out.get('target_base_ref')!r}")

    with open(os.path.join(ROOT, "contracts", "a2a_handoff.schema.json"),
              encoding="utf-8") as f:
        schema = json.load(f)
    jsonschema.validate({
        "agent": "coding",
        "payload": {"repository": "o/r", "issue_number": "6874",
                    **out},
    }, schema)

def test_resolve_endpoint_uses_open_pr_base(monkeypatch):
    from src.domains.runtime.routes import webhook
    from src.domains.runtime.engine import repogit

    class _Scope:
        resolved = True
        repo_key = RK
        probe_key = RK
        attempted_keys = (RK,)
        resolution_source = "explicit"

        def error(self):
            return None

    monkeypatch.setattr(webhook, "_resolve_a2a_repo_scope", lambda repository: _Scope())
    monkeypatch.setattr(webhook, "_authorize_a2a", lambda request, repo_key: None)
    monkeypatch.setattr(
        webhook, "_a2a_base_sha_latest_event",
        lambda repo_key, issue_query="", pr_query="", event_seq=0: {})
    monkeypatch.setattr(repogit, "resolve_issue_open_pr_base", _open_pr())
    monkeypatch.setattr(repogit, "resolve_repo_default_branch", lambda *a, **k: "main")

    body = webhook.A2ABaseShaResolveBody(
        repository="owner/repo", issue_number="6874", pr_number=0)
    out = webhook.a2a_base_sha_resolve_endpoint(None, body, user=None)

    assert out["ok"] is True
    assert out["target_base_sha"] == SHA_PR
    assert out["target_base_ref"] == BRANCH
    assert out["target_base_sha_source"] == "open_pr:base.sha"
    assert out["target_base_sha_unresolved"] is False
