"""Issue #4842：QA 会话 worktree 必须落到被审 PR head sha。

背景：QA 注入的 worktree 只挂 PR 分支名，内容停在旧 tip；`scripts/run-checks.sh`
在滞后树上复跑，new finding 全是未触碰文件的伪命中。修复后：

1. 派发侧把 `pull_request.head.sha` / `head.ref` 注入任务 env
   （`GRAPE_REVIEW_HEAD_SHA` / `GRAPE_REVIEW_HEAD_REF`）；
2. inspector（qa）物化 worktree 时以 PR head sha 为检出锚点：本地没有该提交时先
   fetch（sha → head ref → `refs/pull/<n>/head`），再 checkout --detach；
3. 注入后校验 `HEAD == pulls head.sha`，不一致（非只读）显式失败；
4. 只读 gitdir 无法刷新时显式降级，并给出 `git show <sha>:<path>` 替代读取。

跑法：``python3 -m pytest -q tests/runtime/test_issue_4842_pr_head_worktree.py``
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from src.domains.runtime.engine import repogit
from src.domains.runtime.engine import worktree_guard
from src.domains.runtime.pipeline.event_pipeline import _inject_issue_pr_env

RK = "gitcode:owner/repo"
ISSUE = "4842"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _commit(src, name, content):
    (src / name).write_text(content, encoding="utf-8")
    assert _git(["add", name], str(src)).returncode == 0
    r = _git(["commit", "-m", f"add {name}"], str(src))
    assert r.returncode == 0, r.stderr
    return _git(["rev-parse", "HEAD"], str(src)).stdout.strip()


@pytest.fixture
def src_repo(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    assert _git(["init", "-b", "main"], str(src)).returncode == 0
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(["add", "-A"], str(src))
    assert _git(["commit", "-m", "init"], str(src)).returncode == 0
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))
    repogit.clear_worktree_failure()
    yield src
    repogit.clear_worktree_failure()


def _head(wt):
    return repogit.worktree_head_sha(wt)


# ---------------------------------------------------------------- env 注入


def test_dispatch_env_injects_reviewed_head_sha_and_ref():
    evt = {
        "type": "pull_request_opened",
        "issue_id": f"#{ISSUE}",
        "payload": {"pull_request": {
            "number": 11769,
            "head": {"sha": "a" * 40, "ref": "feat/issue-11769"},
        }},
    }
    env = {}
    _inject_issue_pr_env(env, evt, RK)
    assert env.get("PR_NUMBER") == "11769"
    assert env.get("GRAPE_REVIEW_HEAD_SHA") == "a" * 40
    assert env.get("GRAPE_REVIEW_HEAD_REF") == "feat/issue-11769"


def test_dispatch_env_omits_review_head_sha_when_payload_missing_sha():
    evt = {
        "type": "note_hook_pr",
        "issue_id": f"#{ISSUE}",
        "payload": {"pull_request": {"number": 7, "head": {"ref": "hotfix"}}},
    }
    env = {}
    _inject_issue_pr_env(env, evt, RK)
    assert "GRAPE_REVIEW_HEAD_SHA" not in env
    assert env.get("GRAPE_REVIEW_HEAD_REF") == "hotfix"


# ---------------------------------------------------------------- 三分支


def test_inspector_worktree_fetches_and_lands_on_pr_head(src_repo):
    """分支一：复用 worktree 时按新 PR head sha fetch + checkout，HEAD 落在 head.sha。"""
    first = _head(repo_head := repogit.ensure_issue_worktree(
        RK, "qa", ISSUE, delivery_sha=_git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip(),
        delivery_ref="main"))
    assert first == _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()

    new_sha = _commit(src_repo, "b.txt", "v2\n")
    wt = repogit.ensure_issue_worktree(
        RK, "qa", ISSUE, delivery_sha=new_sha, delivery_ref="main")
    assert wt == repo_head
    assert _head(wt) == new_sha
    assert (src_repo.parent / "ws").exists()


def test_inspector_resolves_head_from_pulls_get(src_repo, monkeypatch):
    """派发 payload 只有 pr_number 时，物化层从 pulls get 补取 head sha。"""
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, pr_number="11769",
                                       delivery_sha=init_sha)
    assert _head(wt) == init_sha

    new_sha = _commit(src_repo, "c.txt", "v3\n")
    calls = []

    def _fake_pr_head(repo_key, pr_number, token=""):
        calls.append((repo_key, str(pr_number)))
        return {"sha": new_sha, "ref": "main", "reason": ""}

    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", _fake_pr_head)
    wt2 = repogit.ensure_issue_worktree(RK, "qa", ISSUE, pr_number="11769")
    assert wt2 == wt
    assert _head(wt2) == new_sha
    assert calls == [(RK, "11769")]


def test_unrefreshable_head_fails_closed(src_repo):
    """分支二：目标 head sha 无法 fetch（非只读）→ 显式失败，不静默复用旧树。"""
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    bad_sha = "0" * 40
    with pytest.raises(repogit.WorkspaceBaselineError) as ei:
        repogit.ensure_issue_worktree(
            RK, "qa", ISSUE, delivery_sha=bad_sha, delivery_ref="no-such-branch")
    assert ei.value.reason == "delivery_head_unrefreshable"
    assert ei.value.expected_baseline == bad_sha


def test_readonly_gitdir_degrades_with_alternative(src_repo, monkeypatch):
    """分支三：只读 gitdir 无法刷新 → 显式降级 + 按 head sha 取文件替代。"""
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    base = repogit.repo_base_dir(RK)
    info: dict = {}
    monkeypatch.setattr(repogit, "ensure_delivery_commit", lambda *a, **k: {
        "ok": False, "readonly": True, "reason": "readonly_gitdir: EROFS",
        "attempts": [], "fetched": ""})
    res = repogit._align_inspector_delivery(
        wt, base, ISSUE, f"feat/issue-{ISSUE}", delivery_info=info, token="",
        delivery_sha="f" * 40, delivery_ref="main", pr_number="", repo_key=RK)
    assert res["aligned"] is False
    assert res["reason"] == "readonly_unrefreshable"
    assert res["head_check"] == "degraded_readonly"
    # R2：对象不在本地（fetch 被只读阻断），git show 必然失败 → 必须给 VCS API 替代
    assert res["alternative_kind"] == "object_missing_api_ref"
    assert "VCS API" in res["alternative"] and "ref=" in res["alternative"]
    assert _head(wt) == init_sha


# ---------------------------------------------------------------- head 校验与替代读取


def test_verify_inspector_head_match_and_mismatch(src_repo):
    wt = repogit.ensure_issue_worktree(
        RK, "qa", ISSUE, delivery_sha=_git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip())
    head = _head(wt)
    ok = worktree_guard.verify_inspector_head(wt, head)
    assert ok["ok"] is True and ok["reason"] == "verified"
    bad = worktree_guard.verify_inspector_head(wt, "1" * 40)
    assert bad["ok"] is False and bad["reason"] == "head_mismatch"


def test_read_file_at_sha_reads_without_touching_worktree(src_repo):
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    assert repogit.read_file_at_sha(wt, init_sha, "a.txt") == "v1\n"
    assert repogit.read_file_at_sha(wt, init_sha, "missing.txt") is None


def test_resolve_pr_head_from_api_extracts_head_sha_and_ref(monkeypatch):
    from src.domains.runtime.vcs import api_client

    class _Client:
        def get_pr(self, n):
            assert n == 11769
            return {"head": {"sha": "b" * 40, "ref": "feat/issue-11769"}}

    monkeypatch.setattr(api_client, "create_client", lambda repo_key, token="": _Client())
    r = repogit.resolve_pr_head_from_api(RK, "11769", token="t")
    assert r == {"sha": "b" * 40, "ref": "feat/issue-11769", "reason": ""}


def test_ensure_worktree_readonly_head_refresh_degrades_not_fails(src_repo, monkeypatch):
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    monkeypatch.setattr(repogit, "ensure_delivery_commit", lambda *a, **k: {
        "ok": False, "readonly": True, "reason": "readonly_gitdir: EROFS",
        "attempts": [], "fetched": ""})
    wt2 = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha="e" * 40)
    assert wt2 == wt
    assert _head(wt2) == init_sha


def test_materialized_platform_files_do_not_block_head_alignment(src_repo):
    """平台物化产物（.skills 等）是未跟踪文件，不得让 head sha 对齐退化为 dirty_skip。"""
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    Path(wt, ".skills").mkdir(parents=True, exist_ok=True)
    Path(wt, ".skills", "x.md").write_text("materialized\n", encoding="utf-8")
    new_sha = _commit(src_repo, "d.txt", "v4\n")
    repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=new_sha, delivery_ref="main")
    assert _head(wt) == new_sha


# ---------------------------------------------------------------- 复审 R1/R2/R3


def test_ensure_delivery_commit_forwards_repo_key_to_fetch(monkeypatch, tmp_path):
    """R1：head sha fetch 必须透传 repo_key（gitlab/gitee/自建 CA 的 scheme/CA 同源）。"""
    calls = []

    def _fake_retry(args, **kwargs):
        calls.append((args, kwargs))
        class _R:
            returncode = 1
            stderr = "network down"
            stdout = ""
        return _R()

    monkeypatch.setattr(repogit, "_run_git_retry", _fake_retry)
    monkeypatch.setattr(repogit, "_delivery_commit_present", lambda *a, **k: False)
    monkeypatch.setattr(repogit, "readonly_errno_reason", lambda *a, **k: "")
    res = repogit.ensure_delivery_commit(
        str(tmp_path), "a" * 40, ref="feat/x", pr_number="9", token="t",
        repo_key="gitlab:owner/repo")
    assert res["ok"] is False
    assert calls and all(c[1].get("repo_key") == "gitlab:owner/repo" for c in calls)


def test_readonly_degrade_picks_alternative_by_object_presence(src_repo):
    """R2：对象已在本地 → git show；对象缺失 → VCS API ref=sha。"""
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    base = str(src_repo)
    present = repogit._readonly_degrade(base, init_sha)
    assert present["alternative_kind"] == "object_present_checkout_blocked"
    assert "git show" in present["alternative"]
    missing = repogit._readonly_degrade(base, "9" * 40)
    assert missing["alternative_kind"] == "object_missing_api_ref"
    assert "VCS API" in missing["alternative"]


def test_read_file_at_ref_via_api_uses_get_file_ref(monkeypatch):
    """R2：对象缺失时的替代读取走 contents API（get_file ref=<sha>）。"""
    from src.domains.runtime.vcs import api_client

    seen = {}

    class _Client:
        def get_file(self, path, ref=""):
            seen["path"], seen["ref"] = path, ref
            return {"content": "hello\n", "endpoint": "contents"}

    monkeypatch.setattr(api_client, "create_client", lambda repo_key, token="": _Client())
    out = repogit.read_file_at_ref_via_api(RK, "b" * 40, "a.txt")
    assert out == "hello\n"
    assert seen == {"path": "a.txt", "ref": "b" * 40}


def test_linked_repo_strict_delivery_disabled_skips_pr_api(src_repo, monkeypatch):
    """R3：关联仓（strict_delivery=False）不得继承主仓 pr_number 去 pulls get。"""
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    base = repogit.repo_base_dir(RK)
    calls = []
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                        lambda *a, **k: calls.append((a, k)) or {"sha": "", "ref": "",
                                                                 "reason": "404"})
    res = repogit._align_inspector_delivery(
        wt, base, ISSUE, "", delivery_info={}, token="", pr_number="11769",
        repo_key=RK, strict_delivery=False)
    assert calls == []
    assert res.get("reason") in ("no_delivery_sha", "")


def test_pr_head_query_jitter_degrades_unverified_not_fails(src_repo, monkeypatch):
    """J7：get_pr 抖动（pr_query_failed）不硬失败，但必须显式标记未核验。"""
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    base = repogit.repo_base_dir(RK)
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", lambda *a, **k: {
        "sha": "", "ref": "", "reason": "pr_query_failed: timeout"})
    res = repogit._align_inspector_delivery(
        wt, base, ISSUE, "", delivery_info={}, token="", pr_number="11769",
        repo_key=RK)
    assert res["reason"].startswith("pr_query_failed")
    assert res["head_check"] == "degraded_unverified"
    assert res["aligned"] is False
    assert _head(wt) == init_sha


def test_linked_repo_worktrees_disable_strict_delivery(monkeypatch):
    """R3：关联仓 worktree 不得继承主仓 pr_number 做 strict 锚定。"""
    seen = {}

    def _fake_ensure(rk, ag, num, **kwargs):
        seen.update(kwargs)
        return f"wt-{rk}"

    monkeypatch.setattr(repogit, "ensure_issue_worktree", _fake_ensure)
    monkeypatch.setattr(repogit, "_linked_repo_token", lambda rk, env: "tok")
    wts = repogit.ensure_linked_repo_worktrees(
        [{"repo_key": "gitcode:owner/linked", "branch": "main"}],
        "qa", ISSUE, token="", pr_number="2459")
    assert wts and wts[0]["worktree_dir"] == "wt-gitcode:owner/linked"
    assert seen.get("strict_delivery") is False
    assert seen.get("pr_number") == "2459"


# ---------------------------------------------------------------- 复审 R2/J7/J2


def test_resolve_pr_head_from_api_classifies_error_dict_by_kind(monkeypatch):
    """J7：get_pr 不抛异常而是返回 error dict，按 error_code/status_code 判抖动。"""
    from src.domains.runtime.vcs import api_client

    class _Client:
        def __init__(self, payload):
            self._payload = payload

        def get_pr(self, n):
            return self._payload

    for payload in (
        {"error": "HTTP 503", "status_code": 503, "error_code": "upstream_error"},
        {"error": "timed out", "error_code": "network_error"},
    ):
        monkeypatch.setattr(api_client, "create_client",
                            lambda repo_key, token="", _p=payload: _Client(_p))
        r = repogit.resolve_pr_head_from_api(RK, "11769", token="t")
        assert r["sha"] == ""
        assert r["reason"].startswith("pr_query_failed"), r

    # 404 / 鉴权失败是真实语义结果，不作抖动降级
    monkeypatch.setattr(api_client, "create_client", lambda repo_key, token="": _Client(
        {"error": "HTTP 404", "status_code": 404, "error_code": "not_found"}))
    r = repogit.resolve_pr_head_from_api(RK, "11769", token="t")
    assert r["reason"].startswith("pr_query_rejected"), r


def test_real_error_dict_jitter_degrades_unverified_not_hard_fails(src_repo, monkeypatch):
    """J7：真实 error dict（HTTP 503）不得把 QA 任务硬失败，且不得报 verified。"""
    from src.domains.runtime.vcs import api_client

    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    base = repogit.repo_base_dir(RK)

    class _Client:
        def get_pr(self, n):
            return {"error": "HTTP 503", "status_code": 503, "error_code": "upstream_error"}

    monkeypatch.setattr(api_client, "create_client", lambda repo_key, token="": _Client())
    monkeypatch.setattr(repogit.time, "sleep", lambda *_: None)
    res = repogit._align_inspector_delivery(
        wt, base, ISSUE, "", delivery_info={}, token="", pr_number="11769",
        repo_key=RK)
    assert res["reason"].startswith("pr_query_failed")
    assert res["head_check"] == "degraded_unverified"
    assert res["aligned"] is False
    assert _head(wt) == init_sha


def test_pr_head_query_jitter_with_origin_branch_never_reports_verified(
        src_repo, monkeypatch):
    """J7 危险路径：origin 分支存在（且可能落后 PR head）+ API 抖动 → 不得分支自洽 verified。

    QA 生产路径 delivery_branch=feat/issue-<N> 非空；旧实现会回落分支 tip 并
    verify_inspector_head 通过后置 verified，API 抖动 + 分支落后时静默检旧树。
    """
    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    # origin 分支继续前进（PR head 本应在新提交上），worktree 仍停在旧 tip
    new_sha = _commit(src_repo, "j7-branch.txt", "new head\n")
    base = repogit.repo_base_dir(RK)
    repogit._run_git(["-C", base, "fetch", "origin", "main"], token="")
    monkeypatch.setattr(repogit, "resolve_pr_head_from_api", lambda *a, **k: {
        "sha": "", "ref": "", "reason": "pr_query_failed: HTTP 503"})
    res = repogit._align_inspector_delivery(
        wt, base, ISSUE, "main", delivery_info={}, token="", pr_number="11769",
        repo_key=RK)
    assert res["head_check"] == "degraded_unverified"
    assert res["head_check"] != repogit.DELIVERY_HEAD_CHECK_VERIFIED
    assert res["aligned"] is False
    assert res["reason"].startswith("pr_query_failed")
    # 分支 tip 必须确实被解析到 new_sha（否则 resolve_delivery_sha 返回空串时用例仍绿）
    assert res["sha"] == new_sha
    # 不静默检出到未核验的分支 tip：worktree 保持原状，由 env/prompt 显式告警
    assert _head(wt) == init_sha
    assert _head(wt) != new_sha

    env = repogit._build_qa_delivery_env({}, RK, ISSUE, wt, delivery_info=res)
    assert env["GRAPE_DELIVERY_SHA"] == ""
    assert env["GRAPE_DELIVERY_HEAD_CHECK"] == "degraded_unverified"
    assert env["GRAPE_DELIVERY_DEGRADED_REASON"].startswith("pr_query_failed")


def test_resolve_pr_head_from_api_retries_transient_then_succeeds(monkeypatch):
    """J7：抖动先做有界重试，第二次成功即返回 head sha（不直接降级）。"""
    from src.domains.runtime.vcs import api_client

    calls = {"n": 0}

    class _Client:
        def get_pr(self, n):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"error": "timed out", "error_code": "network_error"}
            return {"head": {"sha": "e" * 40, "ref": "feat/x"}}

    monkeypatch.setattr(api_client, "create_client", lambda repo_key, token="": _Client())
    monkeypatch.setattr(repogit.time, "sleep", lambda *_: None)
    r = repogit.resolve_pr_head_from_api(RK, "11769", token="t")
    assert r["sha"] == "e" * 40 and r["reason"] == ""
    assert calls["n"] == 2


def test_resolve_pr_head_from_api_bounded_retry_on_persistent_jitter(monkeypatch):
    """J7：持续抖动按 attempts 有界重试，最终归 pr_query_failed（不无限重试）。"""
    from src.domains.runtime.vcs import api_client

    calls = {"n": 0}

    class _Client:
        def get_pr(self, n):
            calls["n"] += 1
            return {"error": "HTTP 503", "status_code": 503, "error_code": "upstream_error"}

    monkeypatch.setattr(api_client, "create_client", lambda repo_key, token="": _Client())
    monkeypatch.setattr(repogit.time, "sleep", lambda *_: None)
    r = repogit.resolve_pr_head_from_api(RK, "11769", token="t", attempts=2)
    assert r["reason"].startswith("pr_query_failed")
    assert calls["n"] == 2


def test_breakdown_error_dict_still_fails_closed(src_repo, monkeypatch):
    """J7：404（非抖动）仍按 delivery_head_unresolved 显式失败。"""
    from src.domains.runtime.vcs import api_client

    init_sha = _git(["rev-parse", "HEAD"], str(src_repo)).stdout.strip()
    wt = repogit.ensure_issue_worktree(RK, "qa", ISSUE, delivery_sha=init_sha)
    base = repogit.repo_base_dir(RK)

    class _Client:
        def get_pr(self, n):
            return {"error": "HTTP 404", "status_code": 404, "error_code": "not_found"}

    monkeypatch.setattr(api_client, "create_client", lambda repo_key, token="": _Client())
    with pytest.raises(repogit.WorkspaceBaselineError) as ei:
        repogit._align_inspector_delivery(
            wt, base, ISSUE, "", delivery_info={}, token="", pr_number="11769",
            repo_key=RK)
    assert ei.value.reason == "delivery_head_unresolved"


def test_degraded_alternative_kind_reaches_delivery_env(monkeypatch):
    """R2：只读降级形态必须进任务 env（否则 prompt 只能永给 git show）。"""
    monkeypatch.setattr(repogit, "_persist_delivery_degraded_diag",
                        lambda *a, **k: None, raising=True)
    info = {
        "sha": "a" * 40, "aligned": False,
        "reason": repogit.DELIVERY_REASON_READONLY_UNREFRESHABLE,
        "alternative_kind": repogit.DELIVERY_ALT_OBJECT_MISSING,
        "head_check": repogit.DELIVERY_HEAD_CHECK_DEGRADED_READONLY,
    }
    out = repogit._build_qa_delivery_env({}, RK, ISSUE, "/tmp/grape-ws/qa", delivery_info=info)
    assert out["GRAPE_DELIVERY_SHA"] == ""
    assert out["GRAPE_DELIVERY_ALTERNATIVE_KIND"] == "object_missing_api_ref"
    assert out["GRAPE_DELIVERY_HEAD_CHECK"] == "degraded_readonly"
    assert set(repogit.QA_DELIVERY_ENV_KEYS).issubset(out)

    # 正常对齐仍是严格四键，不因携带可选键破坏既有契约
    aligned = repogit._build_qa_delivery_env(
        {}, RK, ISSUE, "/tmp/grape-ws/qa",
        delivery_info={"sha": "b" * 40, "aligned": True, "reason": "aligned",
                       "head_check": repogit.DELIVERY_HEAD_CHECK_VERIFIED})
    assert set(aligned) == set(repogit.QA_DELIVERY_ENV_KEYS)


def test_prompt_readonly_guidance_branches_on_alternative_kind():
    """R2：prompt 只读指引按形态分支，对象缺失时指向 contents --ref 而非 git show。"""
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {
        "type": "pull_request_opened",
        "repository": "owner/repo",
        "source": "gitcode",
        "repo_key": RK,
        "issue_id": f"#{ISSUE}",
        "payload": {"pull_request": {"number": 11769, "title": "t", "body": "b",
                                     "head": {"sha": "a" * 40, "ref": "feat/x"}}},
    }
    prompt = build_devops_agent_prompt(evt, [], "", ["qa"], agent_type="qa")
    assert "object_missing_api_ref" in prompt
    assert "object_present_checkout_blocked" in prompt
    assert "grape git-repo contents --ref" in prompt
    assert "read_file_at_ref_via_api" in prompt
    assert "GRAPE_DELIVERY_ALTERNATIVE_KIND" in prompt


def test_prompt_review_head_falls_back_to_gitlab_last_commit():
    """J2：prompt 解析对齐 event_pipeline——GitLab last_commit / commits[-1] 兜底。"""
    from src.kernel.prompt_builder import build_devops_agent_prompt

    sha = "c" * 40
    for payload in (
        {"object_attributes": {"last_commit": {"id": sha}}},
        {"commits": [{"id": "d" * 40}, {"id": sha}]},
    ):
        evt = {
            "type": "merge_request_update",
            "repository": "owner/repo",
            "source": "gitlab",
            "repo_key": "gitlab:owner/repo",
            "issue_id": f"#{ISSUE}",
            "payload": dict(payload, merge_request={"iid": 11769},
                            object_attributes=dict(
                                payload.get("object_attributes") or {}, iid=11769)),
        }
        prompt = build_devops_agent_prompt(evt, [], "", ["qa"], agent_type="qa")
        assert sha in prompt


def test_prompt_marks_degraded_unverified_requires_pulls_get_retry():
    """J7：degraded_unverified 必须进 prompt，要求先重取 pulls get 而非在旧树产出 finding。"""
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {
        "type": "pull_request_opened",
        "repository": "owner/repo",
        "source": "gitcode",
        "repo_key": RK,
        "issue_id": f"#{ISSUE}",
        "payload": {"pull_request": {"number": 11769, "title": "t", "body": "b",
                                     "head": {"sha": "a" * 40, "ref": "feat/x"}}},
    }
    prompt = build_devops_agent_prompt(evt, [], "", ["qa"], agent_type="qa")
    assert "degraded_unverified" in prompt
    assert "`GRAPE_DELIVERY_DEGRADED_REASON` prefixed with `pr_query_failed`" in prompt
    assert "grape git-repo pulls get" in prompt


def test_prompt_a2a_pr_number_only_carries_degraded_guidance():
    """J7（A2A 生产路径）：事件仅带 payload.pr_number（无 pull_request 对象）时，
    被审 PR head 锚点与 degraded_unverified 指引仍必须输出。"""
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {
        "type": "a2a_event",
        "repository": "owner/repo",
        "source": "gitcode",
        "repo_key": RK,
        "issue_id": f"#{ISSUE}",
        "payload": {"pr_number": 11769, "context": "请复审 PR"},
    }
    prompt = build_devops_agent_prompt(evt, [], "", ["qa"], agent_type="qa")
    assert "Reviewed PR head (consistency anchor)" in prompt
    assert "This task reviews PR #11769" in prompt
    assert "degraded_unverified" in prompt
    assert "`GRAPE_DELIVERY_DEGRADED_REASON` prefixed with `pr_query_failed`" in prompt
    assert "grape git-repo pulls get" in prompt


def test_prompt_review_head_anchor_only_for_qa():
    """判断项：prompt 锚点与 repogit._INSPECTOR_AGENTS=("qa",) 对齐，sre 不再误看未注入 env。"""
    from src.kernel.prompt_builder import build_devops_agent_prompt

    evt = {
        "type": "pull_request_opened",
        "repository": "owner/repo",
        "source": "gitcode",
        "repo_key": RK,
        "issue_id": f"#{ISSUE}",
        "payload": {"pull_request": {"number": 11769, "title": "t", "body": "b",
                                     "head": {"sha": "a" * 40, "ref": "feat/x"}}},
    }
    assert "Reviewed PR head (consistency anchor)" in build_devops_agent_prompt(
        evt, [], "", ["qa"], agent_type="qa")
    assert "Reviewed PR head (consistency anchor)" not in build_devops_agent_prompt(
        evt, [], "", ["sre"], agent_type="sre")
