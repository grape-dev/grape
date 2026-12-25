import os

import pytest

from src.kernel.session_manager import db, db_lock
from src.kernel.token_resolver import credential_workflows_write
from src.domains.mgmt.user.db import set_credential

NS = "d105m"


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_credentials WHERE CAST(user_id AS TEXT) LIKE ?", (f"{NS}%",))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_credentials WHERE CAST(user_id AS TEXT) LIKE ?", (f"{NS}%",))
        db.commit()


def _declare(user_id, provider, value):
    cfg = {"token": "t", "login": "lg"}
    if value is not None:
        cfg["workflows_write"] = value
    set_credential(user_id, f"{provider}_pat", cfg)


def test_unit_three_state():
    _declare(f"{NS}u1", "zzp", True)
    assert credential_workflows_write(f"{NS}u1", "zzp") is True
    _declare(f"{NS}u1", "zzp", False)
    assert credential_workflows_write(f"{NS}u1", "zzp") is False
    _declare(f"{NS}u1", "zzp", None)
    assert credential_workflows_write(f"{NS}u1", "zzp") is None
    assert credential_workflows_write(f"{NS}nobody", "zzp") is None


@pytest.fixture
def push_env(tmp_path, monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    tpl_id = f"{NS}tpl"
    tpl_dir = tmp_path / tpl_id
    (tpl_dir / ".github" / "workflows").mkdir(parents=True)
    (tpl_dir / "README.md").write_text("x")
    (tpl_dir / ".github" / "workflows" / "ci.yml").write_text("on: push")
    monkeypatch.setattr("src.kernel.config.EXAMPLE_DIR", str(tpl_dir.parent))
    seen = {}

    def fake_git(args, cwd, timeout=120):
        if seen.get("workflows_kept") is None and args and args[0] == "push":
            seen["workflows_kept"] = os.path.isdir(os.path.join(cwd, ".github", "workflows"))
        return ""

    monkeypatch.setattr(rm, "_run_git", fake_git)
    monkeypatch.setattr(rm, "_run_git_has_origin", lambda wd: False)
    return seen


def _push(provider, user_id, monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    return rm.push_template_to_repo(
        {"source": "local", "id": f"{NS}tpl"}, "owner-1", f"repo-{provider}-{user_id}",
        user_token="tok", provider=provider, user_id=user_id)


def test_true_declared_keeps_workflows(push_env, monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    uid = f"{NS}w1"
    _declare(uid, "github", True)
    monkeypatch.setattr(rm, "credential_workflows_write", lambda u, p: True)
    _push("github", uid, monkeypatch)
    assert push_env["workflows_kept"] is True, "声明有权限的凭据仍被删 workflows"


def test_false_declared_removes_workflows(push_env, monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    uid = f"{NS}w2"
    _declare(uid, "gitcode", False)
    monkeypatch.setattr(rm, "credential_workflows_write", lambda u, p: False)
    _push("gitcode", uid, monkeypatch)
    assert push_env["workflows_kept"] is False, "声明受限的凭据未被删 workflows"


def test_undeclared_github_keeps_workflows(push_env, monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    uid = f"{NS}w3"
    monkeypatch.setattr(rm, "credential_workflows_write", lambda u, p: None)
    _push("github", uid, monkeypatch)
    assert push_env["workflows_kept"] is True, "未声明态仍被按平台默认删除 = 拍板 A 未落地"


def test_undeclared_gitcode_falls_back_to_keep(push_env, monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    uid = f"{NS}w4"
    monkeypatch.setattr(rm, "credential_workflows_write", lambda u, p: None)
    _push("gitcode", uid, monkeypatch)
    assert push_env["workflows_kept"] is True, "gitcode 未声明被删 workflows=行为翻转回归"


def test_oauth_path_keeps_workflows(push_env, monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    uid = f"{NS}w5"
    monkeypatch.setattr(rm, "credential_workflows_write", lambda u, p: None)
    _push("github", uid, monkeypatch)
    assert push_env["workflows_kept"] is True


def test_workflow_scope_rejection_maps_to_actionable_error(push_env, monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    uid = f"{NS}w6"
    monkeypatch.setattr(rm, "credential_workflows_write", lambda u, p: None)
    seen = push_env

    def fake_git(args, cwd, timeout=120):
        if args and args[0] == "push":
            seen["workflows_kept"] = __import__("os").path.isdir(
                __import__("os").path.join(cwd, ".github", "workflows"))
            raise RuntimeError(
                "refusing to allow a Personal Access Token to create or update workflow "
                "`.github/workflows/ci.yml` without `workflow` scope")
        return ""

    monkeypatch.setattr(rm, "_run_git", fake_git)
    with pytest.raises(RuntimeError) as ei:
        _push("github", uid, monkeypatch)
    msg = str(ei.value)
    assert "workflow 写权限" in msg and "经典 PAT" in msg, f"报错不可执行: {msg}"
    assert "without `workflow` scope" in msg, "应保留平台原文首行便于排障"
    assert seen.get("workflows_kept") is True, "被拒前目录应仍在（保留分支）"


def test_unrelated_push_error_not_relabelled(push_env, monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    uid = f"{NS}w7"
    monkeypatch.setattr(rm, "credential_workflows_write", lambda u, p: True)

    def fake_git(args, cwd, timeout=120):
        if args and args[0] == "push":
            raise RuntimeError("fatal: unable to access: Could not resolve host")
        return ""

    monkeypatch.setattr(rm, "_run_git", fake_git)
    with pytest.raises(RuntimeError) as ei:
        _push("github", uid, monkeypatch)
    assert "Could not resolve host" in str(ei.value)
    assert "workflow 写权限" not in str(ei.value)
