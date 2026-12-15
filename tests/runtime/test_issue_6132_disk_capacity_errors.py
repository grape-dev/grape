"""Issue #6132：ENOSPC/EDQUOT/EIO 在基线/建树阶段被识别为独立磁盘/容量错误码。

覆盖 Spec 验收：
- `classify_repo_base_error` 对 ENOSPC/EDQUOT/EIO 返回 `GIT_DISK_FULL`，网络用例不回归；
- `worktree_add` 容量失败 → `WORKSPACE_NO_SPACE`（不再冒充 WORKSPACE_WORKTREE_CONFLICT）；
- 磁盘类 failure_info 恒归 WorkspaceSetupError + phase=workspace，保留 upstream_error_type；
- ENOSPC 不纳入只读判据（只读降级行为不变）；
- 一次容量失败后 runtime 冷却期内 claim_allowed=False；
- task_failed.detail 前 200 字含 error_code / error_type / errno 原文。
"""
import errno
import subprocess
import uuid
from datetime import datetime, timezone

import pytest

from src.kernel.session_manager import db, db_lock
from src.kernel import workspace_errors
from src.domains.runtime.engine import backend_health, repogit, service
from src.domains.runtime.agents import failure_info as fi
from src.domains.insight.observability import events_view

DISK_TEXTS = (
    "fatal: could not create work tree dir 'wt': No space left on device",
    "error: Disk quota exceeded",
    "fatal: write error: Input/output error",
    "error: unable to write loose object file: No space left on device",
)


def _r(stderr="", stdout="", rc=128):
    return subprocess.CompletedProcess(["git"], rc, stdout, stderr)


class TestClassifyRepoBaseError:
    @pytest.mark.parametrize("text", DISK_TEXTS)
    def test_disk_errors_map_to_git_disk_full(self, text):
        assert repogit.classify_repo_base_error(_r(stderr=text)) == repogit.GIT_DISK_FULL
        assert repogit.GIT_DISK_FULL == "GIT_DISK_FULL"

    def test_network_error_not_regressed(self):
        r = _r(stderr=("fatal: unable to access 'https://github.com/o/r.git/': "
                       "HTTP/2 stream 1 was not closed cleanly"))
        assert repogit.classify_repo_base_error(r) == repogit.GIT_FETCH_NETWORK

    def test_timeout_still_wins(self):
        r = _r(stderr="git subprocess timed out after 120s", rc=124)
        assert repogit.classify_repo_base_error(r) == repogit.GIT_FETCH_TIMEOUT

    def test_capacity_errno_reason_is_single_source(self):
        assert workspace_errors.capacity_errno_reason("No space left on device") == "ENOSPC"
        assert workspace_errors.capacity_errno_reason("disk quota exceeded") == "EDQUOT"
        assert workspace_errors.capacity_errno_reason("Input/output error") == "EIO"
        assert workspace_errors.capacity_errno_reason("HTTP/2 stream error") == ""


class TestReadonlyUnchanged:
    def test_disk_errnos_are_not_readonly(self):
        assert errno.ENOSPC not in repogit._READONLY_ERRNOS
        assert errno.EIO not in repogit._READONLY_ERRNOS
        assert errno.EDQUOT not in repogit._READONLY_ERRNOS

    def test_writable_dir_not_readonly(self, tmp_path):
        d = tmp_path / "writable"
        d.mkdir()
        assert repogit.readonly_errno_reason(str(d)) == ""


class TestFailureAttribution:
    @pytest.mark.parametrize("code", ("GIT_DISK_FULL", "WORKSPACE_NO_SPACE"))
    def test_disk_failure_is_workspace_stage_and_keeps_upstream(self, code):
        msg = (f"[workspace_unavailable] git worktree 创建失败：fatal: No space left on device "
               f"error_code={code}")
        info = fi.failure_info_for_exit([msg], msg, -1)
        assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
        assert info["phase"] == fi.WORKSPACE_PHASE
        assert info["upstream_error_type"] == "ProcessKilled"
        assert "No space left on device" in info["message"]

    def test_structured_task_error_capacity_detected(self):
        entry = {"error_code": "WORKSPACE_NO_SPACE",
                 "message": "fatal: could not create work tree dir: No space left on device"}
        info = fi.failure_info_for_exit([entry], "", -1)
        assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
        assert info["phase"] == fi.WORKSPACE_PHASE

    def test_plain_disk_text_without_code_still_workspace(self):
        info = fi.fallback_failure_info(
            "[workspace_unavailable] fatal: No space left on device", exit_code=-1)
        assert info["error_type"] == fi.WORKSPACE_SETUP_ERROR
        assert info["phase"] == fi.WORKSPACE_PHASE


class TestEventsDetail:
    def test_detail_prefix_carries_code_type_and_errno(self):
        detail = events_view._task_failed_detail(
            [{"error_code": "GIT_DISK_FULL",
              "message": "fatal: unable to write new index file: No space left on device"}],
            "ignored", {"error_type": "WorkspaceSetupError", "phase": "workspace"})[:200]
        assert "error_code=GIT_DISK_FULL" in detail
        assert "error_type=WorkspaceSetupError" in detail
        assert "No space left on device" in detail

    def test_non_capacity_detail_keeps_existing_contract(self):
        # 既有契约：非容量结构化错误不得被加 error_code 前缀
        # （tests/insight/test_obs_events_view.py::test_failed_task_errors_dict_entries_do_not_500）。
        detail = events_view._task_failed_detail(
            [{"error_code": "E_NET", "message": "conn refused",
              "localized_message": "网络中断"}],
            "ignored", {})
        assert detail in ("conn refused", "网络中断"), detail


# ---------------------------------------------------------------------------
# runtime 容量标记（复用 backend_health 熔断 / 认领排除）
# ---------------------------------------------------------------------------

def _insert_credential():
    name = f"cred-6132-{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_name, status, last_seen_at) VALUES (?, ?, ?, 'global', '', 'active', ?)",
            (f"h_{name}", name, f"dev-{name}", datetime.now(timezone.utc).isoformat()))
        cid = c.lastrowid
        db.commit()
    return cid


def _insert_runtime(cid, name):
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, status, healthy, installed, "
            "scope, last_seen_at, probe_status, worker_version, backend_status) "
            "VALUES (?, ?, 'online', 1, 1, 'global', ?, 'ok', 'w-6132', 'available')",
            (cid, name, now))
        rid = c.lastrowid
        db.commit()
    return rid


def _cleanup(cid):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def test_capacity_failure_circuit_uses_capacity_cooldown(monkeypatch):
    monkeypatch.setattr(backend_health, "CAPACITY_COOLDOWN_SECONDS", 900)
    monkeypatch.setattr(backend_health, "CAPACITY_COOLDOWN_MAX_SECONDS", 900)
    cid = _insert_credential()
    rid = _insert_runtime(cid, f"cap-{uuid.uuid4().hex[:6]}")
    try:
        out = backend_health.note_backend_failure(
            rid, "capacity:ENOSPC: fatal: No space left on device")
        assert out.get("cooldown_seconds") == 900
        assert backend_health.claim_allowed(rid) is False
        with db_lock:
            row = db.cursor().execute(
                "SELECT backend_status, backend_reason FROM agent_runtimes WHERE id=?",
                (rid,)).fetchone()
        assert row[0] == "unavailable"
        assert row[1].startswith("capacity:ENOSPC")
    finally:
        _cleanup(cid)


def test_note_capacity_failure_from_service_marks_runtime(monkeypatch):
    monkeypatch.setattr(backend_health, "CAPACITY_COOLDOWN_SECONDS", 600)
    monkeypatch.setattr(backend_health, "CAPACITY_COOLDOWN_MAX_SECONDS", 600)
    cid = _insert_credential()
    rid = _insert_runtime(cid, f"cap2-{uuid.uuid4().hex[:6]}")
    try:
        out = service._note_capacity_failure(
            {"id": "t_6132", "runtime_id": rid},
            error="[workspace_unavailable] fatal: No space left on device error_code=GIT_DISK_FULL")
        assert out
        assert backend_health.claim_allowed(rid) is False
        # 非容量失败不打容量标记
        assert service._note_capacity_failure(
            {"id": "t_6132", "runtime_id": rid}, error="HTTP/2 stream error") == {}
    finally:
        _cleanup(cid)


def test_note_capacity_failure_recognizes_worker_error_code_text(monkeypatch):
    """worker 返回体只带 `_error` 文本（含 error_code=WORKSPACE_NO_SPACE）时，
    顶层 error_code 形参为空，容量标记仍须落盘（Spec-2 回归）。"""
    monkeypatch.setattr(backend_health, "CAPACITY_COOLDOWN_SECONDS", 600)
    monkeypatch.setattr(backend_health, "CAPACITY_COOLDOWN_MAX_SECONDS", 600)
    cid = _insert_credential()
    rid = _insert_runtime(cid, f"cap3-{uuid.uuid4().hex[:6]}")
    try:
        out = service._note_capacity_failure(
            {"id": "t_6132_worker", "runtime_id": rid},
            error="[workspace_unavailable] Issue #6132 工作区不可用："
                  "git worktree 创建失败；error_code=WORKSPACE_NO_SPACE")
        assert out
        assert backend_health.claim_allowed(rid) is False
    finally:
        _cleanup(cid)


# ---------------------------------------------------------------------------
# worktree add 阶段容量码（真实本地 git，零网络）
# ---------------------------------------------------------------------------

REPO = "gitcode:issue6132/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


@pytest.fixture
def git_src(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git(["init", "-b", "main"], str(src))
    _git(["config", "user.email", "test@example.com"], str(src))
    _git(["config", "user.name", "Test User"], str(src))
    (src / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(src))
    _git(["commit", "-m", "init"], str(src))
    return src


@pytest.fixture(autouse=True)
def _patch(git_src, tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(git_src))
    monkeypatch.delenv("GRAPE_WORKSPACE_STRICT", raising=False)
    repogit.clear_worktree_failure()
    yield
    repogit.clear_worktree_failure()


def test_worktree_add_enospc_records_no_space(monkeypatch):
    real_run = repogit._run_git

    def _run(args, **kw):
        if "worktree" in args and "add" in args:
            return _r(stderr=("fatal: could not create work tree dir 'wt': "
                              "No space left on device"))
        return real_run(args, **kw)

    monkeypatch.setattr(repogit, "_run_git", _run)
    assert repogit.ensure_issue_worktree(
        REPO, "coding", "6132", task_id="t_cap6132") is None
    scene = repogit.worktree_last_failure(REPO, issue_num="6132", agent_type="coding")
    assert scene["error_code"] == repogit.WORKSPACE_NO_SPACE
    refused = repogit.degrade_refused(REPO, issue_num="6132", agent_type="coding")
    assert refused and refused.get("code") == repogit.WORKSPACE_NO_SPACE
    _tok = type("T", (), {"token": "tk-local", "stage": "", "attribution": ""})()
    err = repogit.worktree_failure_error(REPO, issue_num="6132", agent_type="coding",
                                         token_result=_tok)
    assert f"error_code={repogit.WORKSPACE_NO_SPACE}" in err
    assert "WORKSPACE_WORKTREE_CONFLICT" not in err


def test_worktree_add_error_code_conflict_unchanged():
    assert repogit.worktree_add_error_code("fatal: 'x' already exists") == \
        repogit.WORKSPACE_WORKTREE_CONFLICT
    assert repogit.worktree_add_error_code("No space left on device") == \
        repogit.WORKSPACE_NO_SPACE