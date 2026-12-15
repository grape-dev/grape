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