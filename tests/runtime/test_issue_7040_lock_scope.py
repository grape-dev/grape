"""Issue #7040 R3：repogit 规模统计出锁 / 错误码，worker_package 缺口同口径。"""
from __future__ import annotations

import subprocess

import src.kernel.worker_package as wp
from src.domains.runtime.engine import repogit as rg


class _LockCtx:
    def __init__(self, state):
        self.state = state

    def __enter__(self):
        self.state["held"] += 1
        return self

    def __exit__(self, *exc):
        self.state["held"] -= 1


def _install_lock_probe(monkeypatch):
    state = {"held": 0}
    monkeypatch.setattr(rg, "_repo_lock", lambda _b: _LockCtx(state))
    return state


def _common_repogit_stubs(monkeypatch, base, state):
    monkeypatch.setattr(rg, "repo_base_dir", lambda _k: str(base))
    monkeypatch.setattr(rg, "clone_url_for", lambda _k: "https://example.invalid/r.git")
    monkeypatch.setattr(rg, "git_clone_timeout_info", lambda _t=None: {
        "effective": 1.0, "configured": 1.0, "budget": 30.0, "clamped": False})
    monkeypatch.setattr(rg, "_repo_base_event_log", lambda *a, **k: None)
    monkeypatch.setattr(rg, "probe_path_writable", lambda _p: (True, ""))
    monkeypatch.setattr(rg, "_seed_empty_repo_base", lambda *a, **k: "")
    monkeypatch.setattr(rg, "_resolve_base_branch", lambda *a, **k: ("main", "", ""))
    monkeypatch.setattr(rg, "ensure_bare_head", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(rg, "_reflow_credential_success", lambda *a, **k: None)

    from src.domains.runtime.vcs import clone_identity
    monkeypatch.setattr(clone_identity, "username_for_token",
                        lambda provider, token, rk: ("u", "token_derived"))


def test_repo_base_scale_runs_outside_repo_lock_on_done(monkeypatch, tmp_path):
    base = tmp_path / "base.git"
    base.mkdir()
    state = _install_lock_probe(monkeypatch)
    _common_repogit_stubs(monkeypatch, base, state)
    monkeypatch.setattr(rg, "detect_remote_object_format", lambda *a, **k: "sha1")
    monkeypatch.setattr(rg, "repo_object_format", lambda _b: "sha1")
    monkeypatch.setattr(rg, "repo_base_integrity", lambda _k: {
        "exists": True, "healthy": True, "reason": "", "base": str(base)})
    monkeypatch.setattr(rg, "_is_git_dir", lambda _p: True)

    scale_locks = []

    def _scale(_b):
        scale_locks.append(state["held"])
        return {"repo_bytes": 0}

    monkeypatch.setattr(rg, "repo_base_scale", _scale)

    def _run_git(args, *a, **k):
        return subprocess.CompletedProcess(args, 0, stdout="https://example.invalid/r.git\n",
                                           stderr="")

    monkeypatch.setattr(rg, "_run_git", _run_git)
    monkeypatch.setattr(rg, "_run_git_retry", lambda args, *a, **k:
                        subprocess.CompletedProcess(args, 0, stdout="", stderr=""))

    assert rg.ensure_repo_base("gitcode:owner/repo") == str(base)
    assert scale_locks and all(v == 0 for v in scale_locks), \
        "规模统计必须在 _repo_lock 之外执行"


def test_base_unstable_with_no_fetch_result_falls_back_to_classify(monkeypatch, tmp_path):
    base = tmp_path / "base.git"
    state = _install_lock_probe(monkeypatch)
    _common_repogit_stubs(monkeypatch, base, state)
    monkeypatch.setattr(rg, "detect_remote_object_format", lambda *a, **k: "sha1")
    monkeypatch.setattr(rg, "repo_object_format", lambda _b: "")
    monkeypatch.setattr(rg, "repo_base_integrity", lambda _k: {
        "exists": False, "healthy": None, "reason": "missing", "base": str(base)})
    monkeypatch.setattr(rg, "_run_git", lambda *a, **k: None)
    monkeypatch.setattr(rg, "_run_git_retry", lambda *a, **k: None)
    monkeypatch.setattr(rg, "_cleanup_repo_base_dir", lambda *a, **k: True)

    scale_locks = []

    def _scale(_b):
        scale_locks.append(state["held"])
        return {"repo_bytes": 0}

    monkeypatch.setattr(rg, "repo_base_scale", _scale)

    captured = {}

    def _record(_rk, _stage, _text, head_repair=None, issue_num=None,
                agent_type="", error_code=""):
        captured["code"] = error_code

    monkeypatch.setattr(rg, "_record_worktree_failure", _record)

    assert rg.ensure_repo_base("gitcode:owner/repo") is None
    assert captured.get("code") == rg.GIT_FETCH_NETWORK, captured
    assert scale_locks and all(v == 0 for v in scale_locks), \
        "失败面规模统计必须在 _repo_lock 之外执行"


def test_snapshot_dep_gaps_lists_each_side_once(monkeypatch, tmp_path):
    snap = tmp_path / "snap"
    shared = tmp_path / "shared"
    snap.mkdir()
    shared.mkdir()
    (snap / "foo-1.0-py3-none-any.whl").write_bytes(b"x")
    (shared / "foo-1.0-py3-none-any.whl").write_bytes(b"x")
    (shared / "bar-2.0-py3-none-any.whl").write_bytes(b"x")

    monkeypatch.setattr(wp, "WORKER_DEPS", ["foo>=1.0", "bar>=2.0"])

    calls = []
    real_list = wp._list_wheel_names

    def _list(path):
        calls.append(path)
        return real_list(path)

    monkeypatch.setattr(wp, "_list_wheel_names", _list)

    lost, unavailable = wp._snapshot_dep_gaps(str(snap), str(shared), "3.12")

    assert lost == ["bar>=2.0"], "共享目录仍有、快照缺失 → lost"
    assert unavailable == []
    assert calls == [str(snap), str(shared)], "两侧目录各列举一次，分类共用同一视图"


def test_snapshot_dep_gaps_both_missing_is_unavailable(monkeypatch, tmp_path):
    snap = tmp_path / "snap"
    shared = tmp_path / "shared"
    snap.mkdir()
    shared.mkdir()
    (snap / "foo-1.0-py3-none-any.whl").write_bytes(b"x")
    (shared / "foo-1.0-py3-none-any.whl").write_bytes(b"x")

    monkeypatch.setattr(wp, "WORKER_DEPS", ["foo>=1.0", "bar>=2.0"])

    lost, unavailable = wp._snapshot_dep_gaps(str(snap), str(shared), "3.12")

    assert lost == []
    assert unavailable == ["bar>=2.0"]