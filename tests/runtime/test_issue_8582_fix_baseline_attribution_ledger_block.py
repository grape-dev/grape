from __future__ import annotations

from pathlib import Path
import json
import subprocess
import sys
import os
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.domains.runtime.engine import repogit
from src.domains.runtime.agents import termination_attribution as ta
from src.domains.runtime.agents import failure_info as fi
from src.kernel import outbound_ledger

RK = "gitcode:owner/repo8582"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


def _init_repo(path):
    path.mkdir()
    _git(["init", "-b", "main"], str(path))
    _git(["config", "user.email", "test@example.com"], str(path))
    _git(["config", "user.name", "Test User"], str(path))
    (path / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(path))
    _git(["commit", "-m", "init"], str(path))
    return path


@pytest.fixture
def git_src(tmp_path):
    src = _init_repo(tmp_path / "src")
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "--bare", str(src), str(bare)],
                   check=True, capture_output=True, text=True)
    return src, bare


@pytest.fixture(autouse=True)
def _patch(git_src, tmp_path, monkeypatch):
    src, bare = git_src
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(bare))
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    yield


def _advance_main(src, bare, count=3):
    for i in range(count):
        (src / "a.txt").write_text(f"v{i + 2}", encoding="utf-8")
        _git(["add", "-A"], str(src))
        _git(["commit", "-m", f"advance {i}"], str(src))
    _git(["push", str(bare), "main"], str(src))


def test_merged_behind_branch_revalidation_accepts_aligned_worktree_head(git_src, tmp_path):
    src, bare = git_src
    wt = repogit.ensure_issue_worktree(RK, "coding", "8582", work_branch="main")
    assert wt
    base = repogit.repo_base_dir(RK)
    _advance_main(src, bare, 3)
    _git(["fetch", "origin", "main"], base)
    _git(["checkout", "--detach", "origin/main"], wt)
    assert repogit._baseline_validation_valid(
        None, wt, base, "feat/issue-8582", "main") is True


def test_ensure_issue_worktree_succeeds_for_merged_behind_branch(git_src):
    src, bare = git_src
    wt = repogit.ensure_issue_worktree(RK, "coding", "8582", work_branch="main")
    assert wt
    _advance_main(src, bare, 3)
    wt2 = repogit.ensure_issue_worktree(RK, "coding", "8582", work_branch="main")
    assert wt2 == wt, "已合并落后的分支复验必须成功复用，不得判成锁异常"


def test_baseline_validation_failure_is_not_reported_as_lock_state(git_src):
    src, bare = git_src
    wt = repogit.ensure_issue_worktree(RK, "coding", "8582", work_branch="main")
    assert wt
    _advance_main(src, bare, 1)
    (Path(wt) / "a.txt").write_text("dirty", encoding="utf-8")
    base = repogit.repo_base_dir(RK)
    _git(["fetch", "origin", "main"], wt)
    with repogit._repo_lock(base):
        with pytest.raises(Exception) as exc:
            repogit._validate_issue_baseline_locked(
                base, wt, "8582", "coding", "main",
                token="", requested="", strict_override=False,
                expected_branch="feat/issue-8582", pre_align_failed="",
                skip_for_author_pr=False, baseline_refreshed=False,
                baseline_source="", task_id="", event_seq=None,
                check_baseline=True)
    assert not isinstance(exc.value, repogit._RepoLockStateChanged), \
        "基线复验失败不得以仓库锁异常归因"
    assert type(exc.value).__name__ == "_BaselineValidationFailed"


def test_ensure_issue_worktree_baseline_failure_reaches_structured_block_attribution(
        git_src, monkeypatch):
    monkeypatch.setenv("GRAPE_WORKSPACE_STRICT", "0")
    src, bare = git_src
    wt = repogit.ensure_issue_worktree(RK, "coding", "8582", work_branch="main")
    assert wt
    (Path(wt) / "a.txt").write_text("local", encoding="utf-8")
    _git(["add", "-A"], wt)
    _git(["commit", "-m", "ahead"], wt)
    _advance_main(src, bare, 1)
    _git(["fetch", "origin", "main"], wt)
    with pytest.raises(repogit.WorkspaceBaselineError) as exc:
        repogit.ensure_issue_worktree(RK, "coding", "8582", work_branch="main")
    msg = str(exc.value)
    assert "workspace baseline mismatch" in msg
    assert ta.has_structured_block_reason([msg])
    info = fi.failure_info_for_exit([msg], msg, -15)
    assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
    assert info["phase"] == fi.WORKSPACE_PHASE
    assert info["suggested_action"] != "manual_intervention"
    attr = ta.build_termination_attribution(
        -15, context={"upgrade_window": False}, had_output=False,
        elapsed_seconds=4.0, has_structured_reason=ta.has_structured_block_reason([msg]))
    assert attr["termination_source"] != "startup_kill"


def test_credential_read_failure_is_unavailable_not_not_configured(monkeypatch):
    from src.kernel import token_resolver
    from src.kernel.token_resolver import (
        CREDENTIAL_ATTRIBUTION_UNAVAILABLE, resolve_exec_token,
    )
    from issue_3713_fakes import CredWorld, install, restore_ports, snapshot_ports

    snap = snapshot_ports()
    try:
        install(monkeypatch, CredWorld(rc_value=None, host_user_id=""))
        token_resolver.invalidate_repo_bot_token_cache()

        class _BoomTokens:
            def __init__(self, real):
                self._real = real

            def __getattr__(self, name):
                return getattr(self._real, name)

            def get_repo_credential_meta(self, repo_key, cred_type):
                raise RuntimeError("no such table: grape_t_repo_credentials")

        monkeypatch.setattr(token_resolver, "_tokens",
                            _BoomTokens(token_resolver._tokens))
        monkeypatch.setattr(repogit, "repo_base_has_refs", lambda rk: True)

        sel = resolve_exec_token(RK)
        assert sel.token == ""
        assert sel.attribution == CREDENTIAL_ATTRIBUTION_UNAVAILABLE, sel
        assert "RuntimeError" in sel.attribution_detail or "no such table" in sel.attribution_detail
        err = repogit.worktree_credential_error(RK)
        assert "credential_not_configured" not in err
    finally:
        restore_ports(snap)


def test_worktree_failure_keeps_real_reason_when_credential_db_unavailable(monkeypatch):
    from src.kernel import token_resolver
    from src.kernel.token_resolver import CREDENTIAL_ATTRIBUTION_UNAVAILABLE, TokenResult
    from issue_3713_fakes import CredWorld, install, restore_ports, snapshot_ports

    snap = snapshot_ports()
    try:
        install(monkeypatch, CredWorld(rc_value=None, host_user_id=""))
        token_resolver.invalidate_repo_bot_token_cache()

        class _BoomTokens2:
            def __init__(self, real):
                self._real = real

            def __getattr__(self, name):
                return getattr(self._real, name)

            def get_repo_credential_meta(self, repo_key, cred_type):
                raise RuntimeError("no such table: grape_t_repo_credentials")

        monkeypatch.setattr(token_resolver, "_tokens",
                            _BoomTokens2(token_resolver._tokens))
        monkeypatch.setattr(repogit, "repo_base_has_refs", lambda rk: True)
        repogit._record_worktree_failure(
            RK, repogit.WORKTREE_STAGE_ADD, "fatal: ref conflict",
            issue_num="8582", agent_type="coding")
        err = repogit.worktree_failure_error(RK, issue_num="8582", agent_type="coding")
        assert "fatal: ref conflict" in err
        assert "credential_not_configured" not in err
    finally:
        restore_ports(snap)


def test_post_merge_verdict_comment_records_outbound_ledger(monkeypatch):
    from src.api import git_repo_api as gra
    calls = []
    monkeypatch.setattr(outbound_ledger, "record_outbound",
                        lambda *a, **k: calls.append((a, k)) or True)

    def _vcs(provider, method, url, token, body=None):
        if method == "POST" and url.endswith("/pulls/9/comments"):
            return {"id": 777}
        if method == "GET" and "/777" in url:
            return {"id": 777, "body": "verdict"}
        return {"id": 1}

    monkeypatch.setattr(gra, "_vcs_req", _vcs)
    monkeypatch.setattr(gra, "_readback_comment_by_id", lambda *a, **k: {"id": 777})
    out = gra._post_merge_verdict_comment(
        "gitcode", "o", "r", 9, "reviewed1", "merge1", "tok")
    assert out["ok"] is True
    assert calls, "终裁评论成功后必须记录 outbound ledger"
    args, kwargs = calls[0]
    assert args[0] == "gitcode"
    assert args[2] == "issue_comment"
    assert args[3] == "777"
    assert kwargs.get("issue_number") == "9"


def test_post_merge_verdict_comment_records_ledger_when_readback_missing(monkeypatch):
    from src.api import git_repo_api as gra
    calls = []
    monkeypatch.setattr(outbound_ledger, "record_outbound",
                        lambda *a, **k: calls.append((a, k)) or True)
    monkeypatch.setattr(gra, "_vcs_req", lambda *a, **k: {"id": 778})
    monkeypatch.setattr(gra, "_readback_comment_by_id", lambda *a, **k: None)
    out = gra._post_merge_verdict_comment(
        "gitcode", "o", "r", 9, "reviewed1", "merge1", "tok")
    assert out["ok"] is False and out["reason"] == "verdict_comment_not_persisted"
    assert calls and calls[0][0][3] == "778"


def test_server_fallback_attribution_does_not_override_blocked_reason():
    attrib = ta.build_server_fallback_attribution(
        -15, started_at="2020-01-01T00:00:00+00:00",
        had_output=False, has_structured_reason=True)
    assert attrib["termination_source"] != "startup_kill"
    assert attrib["recoverable"] is False


def test_blocked_failure_info_keeps_real_reason_not_startup_kill():
    blocked = {
        "error_code": "BLOCKED_WORKSPACE",
        "blocked": True,
        "blocked_reason": {
            "schema": "grape.blocked_reason.v1",
            "kind": "workspace",
            "error_code": "BLOCKED_WORKSPACE",
            "message": "workspace baseline mismatch: issue=#42 reason=diverged",
            "retryable": False,
        },
        "message": "workspace baseline mismatch: issue=#42 reason=diverged",
    }
    attr = ta.build_termination_attribution(
        -15, context={"upgrade_window": False}, had_output=False,
        elapsed_seconds=4.0, has_structured_reason=True)
    info = fi.failure_info_for_exit(
        [blocked, ta.attribution_entry(attr)],
        "workspace baseline mismatch: issue=#42 reason=diverged", -15)
    assert info["termination_source"] != "startup_kill"
    assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
    assert info["phase"] == fi.WORKSPACE_PHASE
    assert "workspace baseline mismatch" in info["message"]
    assert info["suggested_action"] != "manual_intervention"


def test_handle_task_failure_does_not_redispatch_blocked_task(monkeypatch):
    from src.domains.runtime.engine import termination_redispatch as trd
    from src.kernel.session_manager import db, db_lock
    tid, seq = "t_8582_blocked", 8582001
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute("INSERT INTO events (seq, repo_key, event_type, status) VALUES (?, ?, 'a2a_event', 'running')", (seq, RK))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, "
            "agent_type, event_type, status, prompt, cwd, skill_files, env_extra, "
            "issue_id, attempts, stream_ended, self_reported, result_text, event_seq, "
            "errors, exit_code, started_at, created_at, failure_category) "
            "VALUES (?, 's', 0, ?, 'sre', 'a2a_event', 'running', 'x', '', '{}', '{}', "
            "'#8582', 0, 0, 0, '', ?, ?, -15, '2020-01-01T00:00:00+00:00', "
            "'2020-01-01T00:00:00+00:00', '')",
            (tid, RK, seq, json.dumps([{
                "error_code": "BLOCKED_CREDENTIAL",
                "blocked": True,
                "blocked_reason": {"kind": "credential", "message": "credential_not_configured"},
            }])))
        db.commit()
    try:
        attr = ta.attribution_entry(ta.build_termination_attribution(
            -15, context={"upgrade_window": False}, had_output=False,
            elapsed_seconds=4.0, has_structured_reason=True))
        out = trd.handle_task_failure(
            tid, {"id": tid, "event_seq": seq, "status": "running", "attempts": 0},
            exit_code=-15, task_errors=[{
                "error_code": "BLOCKED_CREDENTIAL", "blocked": True,
                "blocked_reason": {"kind": "credential", "message": "credential_not_configured"},
            }, attr])
        assert out["action"] == trd.ACTION_NOT_RECOVERABLE, out
        with db_lock:
            row = db.cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (tid,)).fetchone()
        assert row and row[0] == "running", "阻断任务不得被 requeue"
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            c.execute("DELETE FROM events WHERE seq=?", (seq,))
            db.commit()


def test_credential_read_failure_wins_over_bot_permission_required(monkeypatch):
    from src.kernel import token_resolver
    from src.kernel.token_resolver import (
        CREDENTIAL_ATTRIBUTION_UNAVAILABLE, resolve_exec_token,
    )
    from issue_3713_fakes import (
        CredWorld, FakeProvider, install, restore_ports, snapshot_ports,
    )

    snap = snapshot_ports()
    try:
        world = CredWorld(rc_value=None, host_user_id="owner-1",
                          user_tokens={"owner-1": "OWNER_PAT"},
                          global_bot="GLOBAL_BOT", host_username="grape_bot")
        provider = FakeProvider(world.user_tokens, provider_name="gitcode")
        install(monkeypatch, world)
        monkeypatch.setattr(
            token_resolver, "_vcs_provider",
            type("_P", (), {
                "create_provider_from_repo_key": staticmethod(lambda rk: provider),
            }))
        token_resolver.invalidate_repo_bot_token_cache()
        token_resolver.clear_global_bot_config_cache()

        class _BoomTokens:
            def __init__(self, real):
                self._real = real

            def __getattr__(self, name):
                return getattr(self._real, name)

            def get_repo_credential_meta(self, repo_key, cred_type):
                raise RuntimeError("no such table: grape_t_repo_credentials")

            def global_bot_token_source(self, provider_name):
                raise RuntimeError("no such table: grape_t_repo_credentials")

            def get_global_bot_token_for(self, provider_name):
                raise RuntimeError("no such table: grape_t_repo_credentials")

        monkeypatch.setattr(token_resolver, "_tokens",
                            _BoomTokens(token_resolver._tokens))
        monkeypatch.setattr(repogit, "repo_base_has_refs", lambda rk: True)

        sel = resolve_exec_token("gitcode:owner/repo8582")
        assert sel.token == ""
        assert sel.attribution == CREDENTIAL_ATTRIBUTION_UNAVAILABLE, sel
        assert sel.stage != "bot_permission_required", sel
        err = repogit.worktree_credential_error("gitcode:owner/repo8582")
        assert "credential_not_configured" not in err
        assert "credential_bot_permission_required" not in err
    finally:
        restore_ports(snap)
        token_resolver.clear_global_bot_config_cache()


def test_block_reason_ignores_agent_free_text_and_raw_strings():
    assert not ta.has_structured_block_reason(
        [], "credential_not_configured: 该仓库未配置任何可用凭据")
    assert not ta.has_structured_block_reason(
        ["credential_not_configured"], "")
    assert not ta.has_structured_block_reason(
        ["worktree_failed: repo lock state changed while released"], "")
    assert ta.has_structured_block_reason(
        [{"message": "credential_unavailable"}], "")
    assert ta.has_structured_block_reason(
        [{"reason": "workspace baseline mismatch"}], "")
    assert ta.has_structured_block_reason(
        [{"error_code": "BLOCKED_WORKSPACE"}], "")
    assert ta.has_structured_block_reason([{"blocked": True}], "")
    assert ta.has_structured_block_reason(
        [{"blocked_reason": {"kind": "workspace"}}], "")
    assert ta.has_structured_block_reason(
        ["error_code=BLOCKED_CREDENTIAL"], "")


def test_free_text_quoting_block_words_keeps_recoverable_termination():
    from src.domains.runtime.engine import termination_redispatch as trd

    attr = ta.attribution_entry(ta.build_termination_attribution(
        -15, context={"upgrade_window": True}, had_output=False,
        elapsed_seconds=4.0, has_structured_reason=False))
    out = trd.handle_task_failure(
        "t_8582_free_text",
        {"status": "queued", "attempts": 0, "event_seq": 1,
         "started_at": "2020-01-01T00:00:00+00:00",
         "result_text": "说明中引用了 credential_not_configured 与 worktree_failed"},
        exit_code=-15, task_errors=[attr],
        result_text="credential_not_configured")
    assert out["attribution"]["termination_source"] == "upgrade_restart", out
    assert out["attribution"]["recoverable"] is True, out
