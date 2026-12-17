"""Issue #6865 R1.4：base 不稳定耗尽重试时的错误码不得误报为 GIT_FETCH_NETWORK。

锁外 fetch 成功后 base 仍持续不稳定（并发清理/重建耗尽 `_BASE_PREPARE_MAX_ATTEMPTS`
次重走准备）时，失败在 base 状态而非网络。旧实现直接 `_fail("fetch", ...)` 经
`classify_repo_base_error` 归成 `GIT_FETCH_NETWORK`，把成功 fetch 报成网络失败。
这里用打桩让每次 fetch 返回 rc=0 且 base 始终不可用，断言落到 `GIT_BASE_UNSTABLE`。
"""
from __future__ import annotations

import contextlib
import subprocess

from src.domains.runtime.engine import repogit as rg


def test_base_unstable_after_successful_fetch_uses_distinct_code(monkeypatch, tmp_path):
    base = tmp_path / "base.git"
    monkeypatch.setattr(rg, "repo_base_dir", lambda _k: str(base))
    monkeypatch.setattr(rg, "clone_url_for", lambda _k: "https://example.invalid/r.git")
    monkeypatch.setattr(rg, "git_clone_timeout_info", lambda _t=None: {
        "effective": 1.0, "configured": 1.0, "budget": 5.0, "clamped": False})
    monkeypatch.setattr(rg, "repo_base_scale", lambda _b: {"repo_bytes": 0})
    monkeypatch.setattr(rg, "_repo_base_event_log", lambda *a, **k: None)
    monkeypatch.setattr(rg, "detect_remote_object_format", lambda *a, **k: "sha1")
    monkeypatch.setattr(rg, "repo_object_format", lambda _b: "")
    # base 始终不存在 → 每次循环都判不稳定；fetch 恒 rc=0（成功）
    monkeypatch.setattr(rg, "repo_base_integrity", lambda _k: {
        "exists": False, "healthy": None, "reason": "missing", "base": str(base)})
    monkeypatch.setattr(rg, "probe_path_writable", lambda _p: (True, ""))
    monkeypatch.setattr(rg, "_run_git_retry", lambda *a, **k: subprocess.CompletedProcess(
        [], 0, stdout="", stderr=""))
    monkeypatch.setattr(rg, "_repo_lock", lambda _b: contextlib.nullcontext())
    monkeypatch.setattr(rg, "_cleanup_repo_base_dir", lambda *a, **k: True)

    from src.domains.runtime.vcs import clone_identity
    monkeypatch.setattr(clone_identity, "username_for_token",
                        lambda provider, token, rk: ("u", "token_derived"))

    captured: dict = {}

    def _record(_rk, _stage, _text, head_repair=None, issue_num=None,
                agent_type="", error_code=""):
        captured["code"] = error_code

    monkeypatch.setattr(rg, "_record_worktree_failure", _record)

    assert rg.ensure_repo_base("gitcode:owner/repo") is None
    assert captured.get("code") == rg.GIT_BASE_UNSTABLE, captured
    assert captured.get("code") != rg.GIT_FETCH_NETWORK


def test_format_heal_syncs_remote_format_and_converges(monkeypatch, tmp_path):
    """C-1：远端格式切换后按 mismatched algorithms 自愈，须同步 _remote_object_format。

    热路径把 ``_remote_object_format`` 取成本地格式（sha1），远端已切 sha256：首轮
    fetch 报 mismatch → 清理重建为 sha256。若不同步远端格式，下一轮顶端仍按陈旧的
    sha1 判不符，把刚自愈好的 base 再清理回 sha1 → fetch 再 mismatch 且已自愈过 →
    误归 GIT_FETCH_NETWORK。这里断言自愈后收敛、只清理一次且成功返回 base。
    """
    base = tmp_path / "base.git"
    base.mkdir()
    url = "https://example.invalid/r.git"
    state = {"fmt": "sha1"}

    monkeypatch.setattr(rg, "repo_base_dir", lambda _k: str(base))
    monkeypatch.setattr(rg, "clone_url_for", lambda _k: url)
    monkeypatch.setattr(rg, "git_clone_timeout_info", lambda _t=None: {
        "effective": 1.0, "configured": 1.0, "budget": 30.0, "clamped": False})
    monkeypatch.setattr(rg, "repo_base_scale", lambda _b: {"repo_bytes": 0})
    monkeypatch.setattr(rg, "_repo_base_event_log", lambda *a, **k: None)
    monkeypatch.setattr(rg, "object_format_supported", lambda *_a, **_k: True)
    monkeypatch.setattr(rg, "detect_remote_object_format", lambda *a, **k: state["fmt"])
    monkeypatch.setattr(rg, "repo_object_format", lambda _b: state["fmt"])
    monkeypatch.setattr(rg, "repo_base_integrity", lambda _k: {
        "exists": bool(state["fmt"]), "healthy": bool(state["fmt"]),
        "reason": "" if state["fmt"] else "missing", "base": str(base)})
    monkeypatch.setattr(rg, "probe_path_writable", lambda _p: (True, ""))
    monkeypatch.setattr(rg, "_is_git_dir", lambda _p: bool(state["fmt"]))
    monkeypatch.setattr(rg, "_repo_lock", lambda _b: contextlib.nullcontext())
    monkeypatch.setattr(rg, "_seed_empty_repo_base", lambda *a, **k: "")
    monkeypatch.setattr(rg, "_resolve_base_branch", lambda *a, **k: ("main", "", ""))
    monkeypatch.setattr(rg, "ensure_bare_head", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(rg, "_reflow_credential_success", lambda *a, **k: None)

    cleanups: list[str] = []

    def _cleanup(_base, _rk, reason):
        cleanups.append(reason)
        state["fmt"] = ""
        return True

    monkeypatch.setattr(rg, "_cleanup_repo_base_dir", _cleanup)

    def _run_git(args, *a, **k):
        if "get-url" in args:
            return subprocess.CompletedProcess(args, 0, stdout=url + "\n", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(rg, "_run_git", _run_git)

    fetches = {"n": 0}

    def _run_git_retry(args, *a, **k):
        if "init" in args:
            fmt = "sha1"
            for it in args:
                if isinstance(it, str) and it.startswith("--object-format="):
                    fmt = it.split("=", 1)[1]
            state["fmt"] = fmt
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if "fetch" in args:
            fetches["n"] += 1
            if fetches["n"] == 1:
                return subprocess.CompletedProcess(
                    args, 1, stdout="",
                    stderr="fatal: mismatched algorithms: client sha1; server sha256")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(rg, "_run_git_retry", _run_git_retry)

    from src.domains.runtime.vcs import clone_identity
    monkeypatch.setattr(clone_identity, "username_for_token",
                        lambda provider, token, rk: ("u", "token_derived"))

    captured: dict = {}

    def _record(_rk, _stage, _text, head_repair=None, issue_num=None,
                agent_type="", error_code=""):
        captured["code"] = error_code

    monkeypatch.setattr(rg, "_record_worktree_failure", _record)

    result = rg.ensure_repo_base("gitcode:owner/repo")
    assert result == str(base), f"格式自愈后仍失败: {captured}"
    assert "code" not in captured, f"自愈成功却落了失败码: {captured}"
    assert len(cleanups) == 1, f"格式被反复回滚重建: {cleanups}"
    assert fetches["n"] == 2, fetches