"""Issue #6063: 关联仓自动提交不得把平台自产物当改动建空 PR。

覆盖三层防线：
1. `_write_askpass` 落盘即登记 worktree `info/exclude`（status/add -A 均看不到）；
2. worker / direct 两处 `git add -A` 显式排除 `:(exclude).git-askpass*` / `:(exclude).grape-*`；
3. 暂存清单全为平台产物（`_is_platform_asset_name` 判据）→ 判 no changes，不 commit / 不建 PR。
另覆盖 worker PR body 主仓字段用真实主仓 repo_key（不再用关联仓 `_rk`）。
"""
import json
import subprocess
from types import SimpleNamespace


def _git(args, cwd):
    return subprocess.run(["git", "-C", str(cwd)] + args,
                          capture_output=True, text=True)


def _make_wt(tmp_path, branch="feat/issue-42"):
    """本地 git 仓库 + 已存在的 origin/<base> 远端跟踪 ref（ahead=0 可控）。"""
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(["init", "-b", "main"], wt)
    _git(["config", "user.email", "test@example.com"], wt)
    _git(["config", "user.name", "Test User"], wt)
    (wt / "a.txt").write_text("a", encoding="utf-8")
    _git(["add", "-A"], wt)
    _git(["commit", "-m", "init"], wt)
    base_sha = _git(["rev-parse", "HEAD"], wt).stdout.strip()
    _git(["update-ref", "refs/remotes/origin/main", base_sha], wt)
    _git(["checkout", "-b", branch], wt)
    return wt


def _patch_worker_io(monkeypatch, agent, repogit, api_client):
    monkeypatch.setattr(agent, "_get_task_token", lambda task: "tok")
    monkeypatch.setattr(repogit, "ensure_feature_branch", lambda *a, **k: True)
    monkeypatch.setattr(repogit, "_run_git",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    created = []
    monkeypatch.setattr(api_client, "create_pr_for_repo",
                        lambda **k: (created.append(k) or {"number": 9, "html_url": "u"}))
    return created


def _patch_direct_io(monkeypatch, repogit, api_client):
    import src.kernel.repo as repo_mod
    monkeypatch.setattr(repogit, "ensure_feature_branch", lambda *a, **k: True)
    monkeypatch.setattr(repogit, "_run_git",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(repo_mod, "Repo", lambda rk: SimpleNamespace(bot_token="tok"))
    created = []
    monkeypatch.setattr(api_client, "create_pr_for_repo",
                        lambda **k: (created.append(k) or {"number": 9, "html_url": "u"}))
    return created


# ===== 防线 1：askpass 登记 info/exclude =====

def test_write_askpass_registers_info_exclude(tmp_path):
    from src.domains.runtime.engine import repogit

    wt = _make_wt(tmp_path)
    repogit._write_askpass(str(wt), "gitcode:org/repo")

    status = _git(["status", "--porcelain"], wt).stdout
    assert ".git-askpass" not in status
    _git(["add", "-A"], wt)
    staged = _git(["diff", "--cached", "--name-only"], wt).stdout
    assert ".git-askpass" not in staged


def test_exclude_in_git_is_generic(tmp_path):
    from src.domains.runtime.engine import repogit

    wt = _make_wt(tmp_path)
    repogit._exclude_in_git(str(wt), ".git-askpass.sh", ".custom-asset")

    git_path = _git(["rev-parse", "--git-path", "info/exclude"], wt).stdout.strip()
    import os
    path = git_path if os.path.isabs(git_path) else str(wt / git_path)
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read()
    assert ".git-askpass.sh" in raw
    assert ".custom-asset" in raw


# ===== 判据 =====

def test_is_platform_asset_path():
    from src.domains.runtime.engine import repogit

    assert repogit._is_platform_asset_path(".git-askpass.sh")
    assert repogit._is_platform_asset_path(".git-askpass-wrapper.sh")
    assert repogit._is_platform_asset_path(".grape-workspace.json")
    assert repogit._is_platform_asset_path(".skills/some/SKILL.md")
    assert not repogit._is_platform_asset_path("")
    assert not repogit._is_platform_asset_path("real.py")
    assert not repogit._is_platform_asset_path("sub/.git-askpass.sh")


def test_stage_linked_worktree_changes_unstages_prestaged_assets(tmp_path):
    """混合预暂存：裸 add -A 先暂存平台产物 + 真实改动，helper 必须清掉平台产物。"""
    from src.domains.runtime.engine import repogit

    wt = _make_wt(tmp_path)
    (wt / ".git-askpass.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (wt / ".grape-workspace.json").write_text("{}", encoding="utf-8")
    (wt / "real.py").write_text("x = 1\n", encoding="utf-8")
    _git(["add", "-A"], wt)  # agent 预先裸暂存

    out = repogit.stage_linked_worktree_changes(str(wt))

    assert out["has_staged"] is True
    assert sorted(out["staged"]) == ["real.py"]
    assert sorted(out["assets"]) == [".git-askpass.sh", ".grape-workspace.json"]
    staged = _git(["diff", "--cached", "--name-only"], wt).stdout
    assert "real.py" in staged
    assert ".git-askpass" not in staged
    assert ".grape-" not in staged


# ===== 防线 2/3：worker 仅平台产物不建 PR =====

def test_worker_askpass_only_no_pr(tmp_path, monkeypatch):
    from src.domains.runtime.engine import agent, repogit
    from src.domains.runtime.vcs import api_client

    wt = _make_wt(tmp_path)
    created = _patch_worker_io(monkeypatch, agent, repogit, api_client)
    (wt / ".git-askpass.sh").write_text("#!/bin/sh\necho tok\n", encoding="utf-8")

    task = {"agent_type": "coding", "issue_id": "#42", "repo_key": "gitcode:org/main"}
    env = {"BOT_USERNAME": "bot", "GRAPE_LINKED_WORKTREES": json.dumps(
        [{"repo_key": "gitcode:org/linked", "branch": "main", "dir": str(wt)}])}
    agent._submit_linked_repo_prs(task, env)

    assert not created
    assert task["_linked_pr_results"][0]["status"] == "skipped"
    assert task["_linked_pr_results"][0]["reason"] == "no changes"


def test_worker_platform_asset_dir_only_no_pr(tmp_path, monkeypatch):
    """旧 worktree 无 exclude 且 pathspec 未覆盖的平台目录（.skills）也判 no changes。"""
    from src.domains.runtime.engine import agent, repogit
    from src.domains.runtime.vcs import api_client

    wt = _make_wt(tmp_path)
    created = _patch_worker_io(monkeypatch, agent, repogit, api_client)
    (wt / ".skills" / "demo").mkdir(parents=True)
    (wt / ".skills" / "demo" / "SKILL.md").write_text("x", encoding="utf-8")

    task = {"agent_type": "coding", "issue_id": "#42", "repo_key": "gitcode:org/main"}
    env = {"BOT_USERNAME": "bot", "GRAPE_LINKED_WORKTREES": json.dumps(
        [{"repo_key": "gitcode:org/linked", "branch": "main", "dir": str(wt)}])}
    agent._submit_linked_repo_prs(task, env)

    assert not created
    assert task["_linked_pr_results"][0]["status"] == "skipped"


def test_worker_prestaged_platform_assets_only_no_pr(tmp_path, monkeypatch):
    """仅平台产物被预暂存（旧 index 残留）→ 清暂存后判 no changes，不建 PR。"""
    from src.domains.runtime.engine import agent, repogit
    from src.domains.runtime.vcs import api_client

    wt = _make_wt(tmp_path)
    created = _patch_worker_io(monkeypatch, agent, repogit, api_client)
    (wt / ".git-askpass.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    _git(["add", "-A"], wt)

    task = {"agent_type": "coding", "issue_id": "#42", "repo_key": "gitcode:org/main"}
    env = {"BOT_USERNAME": "bot", "GRAPE_LINKED_WORKTREES": json.dumps(
        [{"repo_key": "gitcode:org/linked", "branch": "main", "dir": str(wt)}])}
    agent._submit_linked_repo_prs(task, env)

    assert not created
    assert task["_linked_pr_results"][0]["status"] == "skipped"
    assert task["_linked_pr_results"][0]["reason"] == "no changes"


def test_worker_prestaged_mixed_assets_not_committed(tmp_path, monkeypatch):
    """混合预暂存：真实改动建 PR，但平台产物不得进入 commit。"""
    from src.domains.runtime.engine import agent, repogit
    from src.domains.runtime.vcs import api_client

    wt = _make_wt(tmp_path)
    created = _patch_worker_io(monkeypatch, agent, repogit, api_client)
    (wt / ".git-askpass.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (wt / ".grape-workspace.json").write_text("{}", encoding="utf-8")
    (wt / "real.py").write_text("x = 1\n", encoding="utf-8")
    _git(["add", "-A"], wt)  # agent 预先裸暂存

    task = {"agent_type": "coding", "issue_id": "#42", "repo_key": "gitcode:org/main"}
    env = {"BOT_USERNAME": "bot", "GRAPE_LINKED_WORKTREES": json.dumps(
        [{"repo_key": "gitcode:org/linked", "branch": "main", "dir": str(wt)}])}
    agent._submit_linked_repo_prs(task, env)

    assert created
    committed = _git(["show", "--name-only", "--pretty=", "HEAD"], wt).stdout
    assert "real.py" in committed
    assert ".git-askpass" not in committed
    assert ".grape-" not in committed


# ===== 真实改动：建 PR 且主仓字段=真实主仓 =====

def test_worker_real_change_pr_body_uses_main_repo_key(tmp_path, monkeypatch):
    from src.domains.runtime.engine import agent, repogit
    from src.domains.runtime.vcs import api_client

    wt = _make_wt(tmp_path)
    created = _patch_worker_io(monkeypatch, agent, repogit, api_client)
    (wt / ".git-askpass.sh").write_text("#!/bin/sh\necho tok\n", encoding="utf-8")
    (wt / "real.py").write_text("x = 1\n", encoding="utf-8")

    task = {"agent_type": "coding", "issue_id": "#42", "repo_key": "gitcode:org/main"}
    env = {"BOT_USERNAME": "bot", "GRAPE_LINKED_WORKTREES": json.dumps(
        [{"repo_key": "gitcode:org/linked", "branch": "main", "dir": str(wt)}])}
    agent._submit_linked_repo_prs(task, env)

    assert created
    body = created[0]["body"]
    assert "gitcode:org/main" in body
    assert "gitcode:org/linked" not in body
    committed = _git(["show", "--name-only", "--pretty=", "HEAD"], wt).stdout
    assert "real.py" in committed
    assert ".git-askpass" not in committed


# ===== 防线 2/3：direct 仅平台产物不建 PR =====

def test_direct_askpass_only_no_pr(tmp_path, monkeypatch):
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.pipeline import event_pipeline
    from src.domains.runtime.vcs import api_client

    wt = _make_wt(tmp_path)
    created = _patch_direct_io(monkeypatch, repogit, api_client)
    (wt / ".git-askpass.sh").write_text("#!/bin/sh\necho tok\n", encoding="utf-8")

    event_pipeline._submit_direct_linked_prs(
        {"BOT_USERNAME": "bot", "GRAPE_LINKED_WORKTREES": json.dumps(
            [{"repo_key": "gitcode:org/linked", "branch": "main", "dir": str(wt)}])},
        "gitcode:org/main", "#42", "tok")

    assert not created


def test_direct_prestaged_mixed_assets_not_committed(tmp_path, monkeypatch):
    """direct 通道混合预暂存：真实改动建 PR，平台产物不得进入 commit。"""
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.pipeline import event_pipeline
    from src.domains.runtime.vcs import api_client

    wt = _make_wt(tmp_path)
    created = _patch_direct_io(monkeypatch, repogit, api_client)
    (wt / ".git-askpass.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (wt / ".grape-workspace.json").write_text("{}", encoding="utf-8")
    (wt / "real.py").write_text("x = 1\n", encoding="utf-8")
    _git(["add", "-A"], wt)  # agent 预先裸暂存

    event_pipeline._submit_direct_linked_prs(
        {"BOT_USERNAME": "bot", "GRAPE_LINKED_WORKTREES": json.dumps(
            [{"repo_key": "gitcode:org/linked", "branch": "main", "dir": str(wt)}])},
        "gitcode:org/main", "#42", "tok")

    assert created
    committed = _git(["show", "--name-only", "--pretty=", "HEAD"], wt).stdout
    assert "real.py" in committed
    assert ".git-askpass" not in committed
    assert ".grape-" not in committed


def test_direct_real_change_creates_pr(tmp_path, monkeypatch):
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.pipeline import event_pipeline
    from src.domains.runtime.vcs import api_client

    wt = _make_wt(tmp_path)
    created = _patch_direct_io(monkeypatch, repogit, api_client)
    (wt / ".git-askpass.sh").write_text("#!/bin/sh\necho tok\n", encoding="utf-8")
    (wt / "real.py").write_text("x = 1\n", encoding="utf-8")

    event_pipeline._submit_direct_linked_prs(
        {"BOT_USERNAME": "bot", "GRAPE_LINKED_WORKTREES": json.dumps(
            [{"repo_key": "gitcode:org/linked", "branch": "main", "dir": str(wt)}])},
        "gitcode:org/main", "#42", "tok")

    assert created
    assert "gitcode:org/main" in created[0]["body"]
    committed = _git(["show", "--name-only", "--pretty=", "HEAD"], wt).stdout
    assert "real.py" in committed
    assert ".git-askpass" not in committed