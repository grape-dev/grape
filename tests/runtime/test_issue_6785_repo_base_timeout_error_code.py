"""Issue #6785：基线 fetch/clone 超时不得被随后的拒绝降级改写成工作区冲突码。

生产形态：`ensure_repo_base` 的 fetch 超时先记 `GIT_FETCH_TIMEOUT`，随后回落到既有
裸仓继续建树，`worktree add` 失败触发「拒绝降级」。

不变式：阶段码（超时根因）必须存活，`worktree_failure_error` 与
`worktree_failure_code` 同口径，且错误面全文不出现 `WORKSPACE_WORKTREE_CONFLICT`。
"""
import subprocess

import pytest

from src.domains.runtime.engine import agent as agent_mod
from src.domains.runtime.engine import repogit

REPO = "gitcode:owner/repo"


def _git(args, cwd):
    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, text=True)


class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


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
    monkeypatch.delenv(repogit.GRAPE_GIT_CLONE_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv("RUNTIME_NO_PROGRESS_TIMEOUT", raising=False)
    monkeypatch.delenv("GRAPE_TASK_TIMEOUT_CONFIG", raising=False)
    repogit.clear_worktree_failure()
    yield
    repogit.clear_worktree_failure()


def _tokens():
    return type("T", (), {"token": "tk-local", "stage": "", "attribution": ""})()


def _prime_base(git_src):
    """先建一次健康裸仓，使超时路径能回落到既有基线继续建树。"""
    assert repogit.ensure_repo_base(REPO)


def test_fetch_timeout_survives_worktree_refusal(monkeypatch, git_src):
    _prime_base(git_src)
    real_run = repogit._run_git

    def _run(args, **kw):
        if "fetch" in args:
            return _Result(returncode=124, stderr="git subprocess timed out after 120.0s")
        if "worktree" in args and "add" in args:
            return _Result(returncode=128,
                           stderr="fatal: 'refs/heads/feat/issue-6785' is already "
                                  "checked out at '/ws/other'")
        return real_run(args, **kw)

    monkeypatch.setattr(repogit, "_run_git", _run)

    assert repogit.ensure_issue_worktree(REPO, "coding", "6785",
                                         task_id="t_6785") is None

    scene = repogit.worktree_last_failure(REPO, issue_num="6785", agent_type="coding")
    assert scene["stage"] == repogit.WORKTREE_STAGE_BASE, scene
    assert scene["error_code"] == repogit.GIT_FETCH_TIMEOUT, scene
    assert repogit.degrade_refused(REPO, issue_num="6785", agent_type="coding"), \
        "前置条件：worktree add 失败必须触发拒绝降级"

    err = repogit.worktree_failure_error(REPO, issue_num="6785", agent_type="coding",
                                         token_result=_tokens())
    assert f"error_code={repogit.GIT_FETCH_TIMEOUT}" in err, err
    assert "基线 fetch/clone 失败" in err, err
    assert repogit.WORKSPACE_WORKTREE_CONFLICT not in err, err

    code = repogit.worktree_failure_code(REPO, issue_num="6785", agent_type="coding")
    assert code == repogit.GIT_FETCH_TIMEOUT, code

    # 任务阻断结果同样只呈现超时码，failure_info 与 result_text 口径一致。
    # 测试环境无凭据；模拟「凭据可用」以免阻断先落凭据归因（与 #3923 同法）。
    monkeypatch.setattr(repogit, "worktree_credential_error", lambda *a, **k: "")
    block = agent_mod.worktree_block_result("t_6785", REPO, issue_num="6785",
                                            agent_type="coding")
    assert block and block["_started"] is False, block
    assert repogit.WORKSPACE_WORKTREE_CONFLICT not in block["_error"], block
    assert f"error_code={repogit.GIT_FETCH_TIMEOUT}" in block["_error"], block