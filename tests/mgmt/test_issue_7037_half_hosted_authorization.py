"""Issue #7037：半截托管用户侧入口 + GitHub 无托管人停止建 hook 重试。

覆盖：
- 列表/设置页共用的两态布尔：只有「webhook 已建但不完整」才算半截托管；
- GitHub 且 host_user_id=0 且无 admin 令牌 → 落终态需管理员授权，不发起上游建 hook；
- host_user_id>0 → 候选链首位仍是托管人令牌；
- 非 GitHub（gitee/gitcode/gitlab）平台不进入该授权终态，行为不变。
"""
import os
import sys

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock  # noqa: E402

RK_HALF = "github:issue7037/half"
RK_UNHOSTED = "github:issue7037/unhosted"
RK_GH = "github:issue7037/ghadmin"
RK_GITEE = "gitee:issue7037/legacy"
_KEYS = (RK_HALF, RK_UNHOSTED, RK_GH, RK_GITEE)


@pytest.fixture(autouse=True)
def _clean():
    def _wipe():
        with db_lock:
            c = db.cursor()
            _ph = ",".join("?" * len(_KEYS))
            for sql in (
                f"DELETE FROM managed_repos WHERE repo_key IN ({_ph})",
                f"DELETE FROM grape_t_repo_credentials WHERE repo_key IN ({_ph})",
            ):
                try:
                    c.execute(sql, _KEYS)
                except Exception:
                    pass
            db.commit()

    _wipe()
    yield
    _wipe()


def _insert(repo_key, webhook_id=0, webhook_secret="", host_user_id=""):
    owner, name = repo_key.split(":", 1)[1].split("/", 1)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, host_user_id, webhook_secret) VALUES (?,?,?,?,?,?,?)",
            (repo_key, owner, name, f"{owner}/{name}", webhook_id, host_user_id,
             webhook_secret))
        db.commit()


def test_half_hosted_boolean_requires_existing_webhook():
    """两态布尔：webhook 已建但不完整才是半截托管；完全未托管不报缺项。"""
    from src.domains.mgmt.user.db import (
        managed_repo_credential_state, credential_state_fields)

    _insert(RK_HALF, webhook_id=123)
    _half = credential_state_fields(managed_repo_credential_state(RK_HALF))
    assert _half["is_hosted"] is False
    assert _half["credential_missing"] is True
    assert "push_credential" in _half["credential_missing_fields"]

    _insert(RK_UNHOSTED, webhook_id=0)
    _none = credential_state_fields(managed_repo_credential_state(RK_UNHOSTED))
    assert _none["is_hosted"] is False
    assert _none["credential_missing"] is False
    assert _none["credential_missing_fields"] == []


def _github_cfg():
    return {"webhook_dialect": "github_web", "bot_token": "global-bot"}


def _row(repo_key, cfg):
    owner, name = repo_key.split(":", 1)[1].split("/", 1)
    provider = repo_key.split(":", 1)[0]
    return {"repo_key": repo_key, "provider": provider, "owner": owner,
            "repo": name, "hook_id": 0, "cfg": cfg}


def test_github_without_host_marks_admin_required_without_upstream_call(monkeypatch):
    """GitHub 无托管人且只有 bot 候选 → 终态需管理员授权，不建 hook、不落 pending。"""
    import src.domains.mgmt.user.db as mgmt_db
    import src.domains.mgmt.user.repo_manager as rm_mod
    from src.domains.mgmt.user import webhook_alignment as align

    status, built = [], []
    monkeypatch.setattr(mgmt_db, "get_host_user_id", lambda rk: "0")
    monkeypatch.setattr(mgmt_db, "set_host_status",
                        lambda rk, st="", step="", err="": status.append((rk, st, step)))
    monkeypatch.setattr(mgmt_db, "_rebuild_webhook_url_for_provider",
                        lambda url, provider: url + "/webhook/" + provider)
    monkeypatch.setattr(rm_mod, "build_repo_webhook_with_candidates",
                        lambda *a, **kw: built.append(a) or {
                            "hook_id": 1, "secret": "s", "token_source": "x"})

    out = align._align_one(_row(RK_GH, _github_cfg()), "https://grape.example.com",
                           lambda rk: [("global_bot", "bot-token")])
    assert out["action"] == align.ADMIN_REQUIRED_STATUS
    assert (RK_GH, align.ADMIN_REQUIRED_STATUS, align.ADMIN_REQUIRED_STEP) in status
    assert built == [], "终态分支不得发起必然 404 的建 hook 调用"


def test_github_with_host_user_uses_host_token_first(monkeypatch):
    """host_user_id>0 → 托管人个人令牌优先，建 hook 成功写库。"""
    import src.domains.mgmt.user.db as mgmt_db
    import src.domains.mgmt.user.repo_manager as rm_mod
    from src.domains.mgmt.user import webhook_alignment as align

    status, added, seen = [], [], {}
    monkeypatch.setattr(mgmt_db, "get_host_user_id", lambda rk: "u1")
    monkeypatch.setattr(mgmt_db, "set_host_status",
                        lambda rk, st="", step="", err="": status.append((rk, st, step)))
    monkeypatch.setattr(mgmt_db, "add_managed_repo",
                        lambda *a, **kw: added.append(kw))
    monkeypatch.setattr(mgmt_db, "clear_managed_repo_webhook_token",
                        lambda *a, **kw: None)
    monkeypatch.setattr(mgmt_db, "clear_managed_webhook_state", lambda rk: True)
    monkeypatch.setattr(mgmt_db, "_rebuild_webhook_url_for_provider",
                        lambda url, provider: url + "/webhook/" + provider)

    def _build(cfg, repo_key, owner, repo, url, hook_id, candidates):
        seen["candidates"] = list(candidates)
        return {"hook_id": 55, "secret": "secret", "token_source": "host_user"}

    monkeypatch.setattr(rm_mod, "build_repo_webhook_with_candidates", _build)

    out = align._align_one(_row(RK_GH, _github_cfg()), "https://grape.example.com",
                           lambda rk: [("host_user", "admin-token"),
                                       ("global_bot", "bot-token")])
    assert out["action"] == "aligned"
    assert seen["candidates"][0] == ("host_user", "admin-token")
    assert added and added[0].get("webhook_id") == 55


def test_non_github_bot_only_keeps_existing_pending_path(monkeypatch):
    """非 GitHub 平台 + 无托管人不进入「需管理员授权」，仍按既有失败/待重试口径。"""
    import src.domains.mgmt.user.db as mgmt_db
    import src.domains.mgmt.user.repo_manager as rm_mod
    from src.domains.mgmt.user import webhook_alignment as align

    status = []
    monkeypatch.setattr(mgmt_db, "get_host_user_id", lambda rk: "0")
    monkeypatch.setattr(mgmt_db, "set_host_status",
                        lambda rk, st="", step="", err="": status.append((rk, st, step)))
    monkeypatch.setattr(mgmt_db, "_rebuild_webhook_url_for_provider",
                        lambda url, provider: url + "/webhook/" + provider)
    monkeypatch.setattr(mgmt_db, "clear_managed_webhook_state", lambda rk: True)
    monkeypatch.setattr(rm_mod, "build_repo_webhook_with_candidates",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("403")))

    out = align._align_one(_row(RK_GITEE, {"webhook_dialect": "gitee_v5"}),
                           "https://grape.example.com",
                           lambda rk: [("global_bot", "bot-token")])
    assert out["action"] == align.PENDING_STATUS
    assert (RK_GITEE, align.PENDING_STATUS, align.PENDING_STEP) in status


def test_owner_scan_excludes_admin_required_terminal(monkeypatch):
    """终态行不得再被 15min 对齐扫描选中（webhook_id=0 与 >0 都排除）。"""
    seen = {}

    def _fake_scan(sql, params=(), page_size=200):
        seen["sql"], seen["params"] = sql, params
        return []

    from src.domains.mgmt.user import webhook_alignment as align
    monkeypatch.setattr(align, "_paged_scan", _fake_scan)
    align._owner_mode_rows()
    assert "<>" in seen["sql"] and "host_status" in seen["sql"]
    assert align.ADMIN_REQUIRED_STATUS in seen["params"]
