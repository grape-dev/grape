import json
import os
import subprocess
import time

import pytest

from src.domains.runtime.engine import branch_guard as bg

REPO_KEY = "gitcode:owner/repo"
BRANCH = "feat/issue-6075"
WORKSPACE_LEASE = bg.WORKSPACE_LEASE_FILE


@pytest.fixture(autouse=True)
def _isolate_guard_state(monkeypatch):
    from src.kernel.session_manager import db
    try:
        db.execute("DELETE FROM distributed_locks WHERE lock_key LIKE 'branch_guard:%'")
        db.execute("DELETE FROM branch_guard_state")
        db.commit()
    except Exception:
        pass
    yield
    try:
        db.execute("DELETE FROM distributed_locks WHERE lock_key LIKE 'branch_guard:%'")
        db.execute("DELETE FROM branch_guard_state")
        db.commit()
    except Exception:
        pass



def _git(*args, cwd=None):
    env = os.environ.copy()
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, check=True, env=env)


def _rev(repo, ref="HEAD"):
    return _git("rev-parse", ref, cwd=repo).stdout.strip()


def _linear_history(tmp_path, name="repo", count=2):
    repo = tmp_path / name
    repo.mkdir()
    _git("init", cwd=repo)
    _git("checkout", "-b", "main", cwd=repo)
    shas = []
    for i in range(count):
        (repo / f"f{i}.txt").write_text(str(i))
        _git("add", "-A", cwd=repo)
        _git("commit", "-m", f"c{i}", cwd=repo)
        shas.append(_rev(repo))
    return repo, shas


def _write_workspace_lease(repo, ttl=3600):
    (repo / WORKSPACE_LEASE).write_text(json.dumps({
        "task_id": "t_test",
        "owner": "coding",
        "expires_at": time.time() + ttl,
        "ttl_hours": 24.0,
    }))


class _UnboundPortLock:

    def __init__(self, holder="fake-lock-holder"):
        self._holder = holder
        self.calls = 0

    def acquire_lock(self, *a, **k):
        self.calls += 1
        from src.kernel.ports._base import PortNotBound
        raise PortNotBound("pipeline")

    def renew_lock(self, *a, **k):
        return False

    def release_lock(self, *a, **k):
        return None


def _arm_unbound_port(monkeypatch, repo_dir):
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _UnboundPortLock())
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound", lambda: False)
    monkeypatch.setattr(bg, "_hook_repo_dir", lambda: str(repo_dir))
    monkeypatch.setattr(bg, "_fetch_pr_state_via_grape", lambda *a, **k: {"state": ""})


def _ref_line(local, remote, branch=BRANCH):
    return f"refs/heads/{branch} {local} refs/heads/{branch} {remote}\n"



def test_dependency_not_assembled_code_in_blocked_lease(monkeypatch):
    monkeypatch.setattr(bg, "_lock_module", lambda *a, **k: _UnboundPortLock())
    monkeypatch.setattr(bg, "_ensure_guard_ports_bound", lambda: False)

    lease = bg.acquire_branch_lease(REPO_KEY, BRANCH)

    assert lease["ok"] is False
    assert lease["reason"] == "guard_unverified"
    assert lease["code"] == bg.ERR_CODE_DEPENDENCY_NOT_ASSEMBLED
    msg = lease["message"]
    assert "dependency-not-assembled" in msg
    assert "会话内自检清单" in msg
    assert "/scripts/install-worker.sh" not in msg
    assert "install-worker.sh" in msg


def test_verification_failed_code_distinct():
    verdict = bg.check_push_allowed(
        REPO_KEY, BRANCH, remote_sha="a", local_sha="b",
        pr_state="merged", pr_number=7, base_branch="main")

    assert verdict["allowed"] is False
    assert verdict["code"] == bg.ERR_CODE_VERIFICATION_FAILED
    assert bg.ERR_CODE_VERIFICATION_FAILED != bg.ERR_CODE_DEPENDENCY_NOT_ASSEMBLED


def test_repair_hints_point_to_existing_installer():
    for hint in (bg.UNVERIFIED_REPAIR_HINT, bg.HOOK_REPAIR_HINT):
        assert "install-worker.sh" in hint
        assert "/scripts/install-worker.sh" not in hint
    root = bg._hook_root()
    assert os.path.isfile(os.path.join(root, bg.WORKER_INSTALL_SCRIPT_SOURCE_REL))



def test_hook_blocks_fast_forward_when_port_unbound_even_with_lease(
        tmp_path, monkeypatch, capsys):
    repo, shas = _linear_history(tmp_path)
    _write_workspace_lease(repo)
    _arm_unbound_port(monkeypatch, repo)
    monkeypatch.setattr(bg.sys, "stdin",
                        __import__("io").StringIO(_ref_line(shas[1], shas[0])))

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "dependency-not-assembled" in err
    assert "reason_code=dependency-unavailable" in err


def test_hook_blocks_fast_forward_when_task_lease_missing(
        tmp_path, monkeypatch, capsys):
    repo, shas = _linear_history(tmp_path)
    _arm_unbound_port(monkeypatch, repo)
    monkeypatch.setattr(bg.sys, "stdin",
                        __import__("io").StringIO(_ref_line(shas[1], shas[0])))

    assert bg.hook_main([REPO_KEY]) == 1
    err = capsys.readouterr().err
    assert "dependency-not-assembled" in err
    assert "会话内自检清单" in err
    assert "reason_code=dependency-unavailable" in err
    assert "fail-open" not in err
