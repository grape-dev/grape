"""Issue #5472：仓库级 bot 凭据生命周期（校验 / 清理 / 级联 / 失败落库）。

覆盖验收：
- 权限矩阵 200/401/403/404/权限不足 + 上游抖动 unknown（不误删）；
- 解除托管级联清理 grape_t_repo_credentials；
- 未注册仓库托管失败落库且不污染 managed_repos；
- 托管/修复托管源码接入同一校验并回落邀请。
"""
import inspect
import os
import sys
from types import SimpleNamespace

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


@pytest.fixture(autouse=True)
def _clean():
    _keys = ("gitcode:i5472/rc", "github:i5472/rc", "gitcode:i5472/unregistered",
             "github:i5472/unregistered")
    with db_lock:
        c = db.cursor()
        for sql, params in (
            ("DELETE FROM managed_repos WHERE repo_key IN (?,?,?,?)", _keys),
            ("DELETE FROM grape_t_repo_host_failures WHERE repo_key IN (?,?,?,?)", _keys),
        ):
            try:
                c.execute(sql, params)
            except Exception:
                pass
        try:
            c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key IN (?,?,?,?)",
                      _keys)
        except Exception:
            pass
        db.commit()
    yield


def _seed_rc(repo_key, *rows):
    from src.domains.insight import public as _insight
    from datetime import datetime
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for cred_type, value in rows:
        _insight.upsert_repo_credential_value(repo_key, cred_type, value, now)


def _rc_exists(repo_key, cred_type="bot"):
    from src.domains.insight import public as _insight
    return bool(_insight.repo_credential_value(repo_key, cred_type))


def _upstream(code, msg="boom"):
    from src.domains.mgmt.user.repo_manager import UpstreamAPIError
    return UpstreamAPIError("GET", "https://example.invalid", code, msg)


# ── 权限矩阵：GitHub ────────────────────────────────────────────────────────

def test_validate_github_permission_matrix(monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    monkeypatch.setattr(rm, "_dialect_of", lambda _p: "github_web")

    monkeypatch.setattr(rm, "_github_req",
                        lambda *_a, **_k: {"permissions": {"admin": True}})
    assert rm.validate_repo_bot_credential("github", "t", "o", "r", "bot")["state"] == "valid"

    monkeypatch.setattr(rm, "_github_req",
                        lambda *_a, **_k: {"permissions": {"pull": True}})
    assert rm.validate_repo_bot_credential("github", "t", "o", "r", "bot")["state"] == "invalid"
    assert rm.validate_repo_bot_credential(
        "github", "t", "o", "r", "bot")["reason"] == "insufficient_permission"

    for code in (401, 403, 404):
        monkeypatch.setattr(rm, "_github_req",
                            lambda *_a, _code=code, **_k: (_ for _ in ()).throw(_upstream(_code)))
        val = rm.validate_repo_bot_credential("github", "t", "o", "r", "bot")
        assert val["state"] == "invalid" and val["http_code"] == code

    monkeypatch.setattr(rm, "_github_req",
                        lambda *_a, **_k: (_ for _ in ()).throw(_upstream(500)))
    assert rm.validate_repo_bot_credential("github", "t", "o", "r", "bot")["state"] == "unknown"

    monkeypatch.setattr(rm, "_github_req",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("network down")))
    assert rm.validate_repo_bot_credential("github", "t", "o", "r", "bot")["state"] == "unknown"


# ── 权限矩阵：Gitee 系（gitcode/gitee）──────────────────────────────────────

def test_validate_v5_permission_matrix(monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    import src.domains.runtime.public as rt_public
    monkeypatch.setattr(rm, "_dialect_of", lambda _p: "gitee_v5")
    monkeypatch.setattr(rt_public, "get_platform_card",
                        lambda _p: SimpleNamespace(api_base="https://example.invalid/api/v5"))

    monkeypatch.setattr(rm, "_req", lambda *_a, **_k: {"access_level": 40})
    assert rm.validate_repo_bot_credential("gitcode", "t", "o", "r", "bot")["state"] == "valid"

    monkeypatch.setattr(rm, "_req", lambda *_a, **_k: {"access_level": 30})
    val = rm.validate_repo_bot_credential("gitcode", "t", "o", "r", "bot")
    assert val["state"] == "invalid" and val["reason"] == "insufficient_permission"

    for code in (401, 403, 404):
        monkeypatch.setattr(rm, "_req",
                            lambda *_a, _code=code, **_k: (_ for _ in ()).throw(_upstream(_code)))
        assert rm.validate_repo_bot_credential(
            "gitcode", "t", "o", "r", "bot")["state"] == "invalid"

    monkeypatch.setattr(rm, "_req",
                        lambda *_a, **_k: (_ for _ in ()).throw(_upstream(429)))
    assert rm.validate_repo_bot_credential("gitcode", "t", "o", "r", "bot")["state"] == "unknown"


# ── 权限矩阵：GitLab（Issue #5472 复审：不再吞异常恒 unknown）──────────────

def test_validate_gitlab_propagates_invalid_and_unknown(monkeypatch):
    import src.domains.mgmt.user.repo_manager as rm
    import src.domains.mgmt.vcs as vcs
    monkeypatch.setattr(rm, "_dialect_of", lambda _p: "gitlab_v4")

    class _Prov:
        def __init__(self, code=0, perm=None):
            self._code = code
            self._perm = perm

        def get_collaborator_permission(self, *_a, **_k):
            if self._code:
                raise _upstream(self._code)
            return self._perm

    monkeypatch.setattr(vcs, "create_provider", lambda _p: _Prov(404))
    val = rm.validate_repo_bot_credential("gitlab", "t", "o", "r", "bot")
    assert val["state"] == "invalid" and val["http_code"] == 404

    monkeypatch.setattr(vcs, "create_provider", lambda _p: _Prov(500))
    assert rm.validate_repo_bot_credential("gitlab", "t", "o", "r", "bot")["state"] == "unknown"

    # 非成员：返回 access_level=0（确定性无权限）→ invalid
    monkeypatch.setattr(vcs, "create_provider",
                        lambda _p: _Prov(perm={"access_level": 0, "permission": ""}))
    val = rm.validate_repo_bot_credential("gitlab", "t", "o", "r", "bot")
    assert val["state"] == "invalid" and val["reason"] == "insufficient_permission"


def test_gitlab_provider_permission_propagates_401(monkeypatch):
    """GitLabProvider 不吞 401（令牌失效）→ 调用方判 invalid。"""
    from src.domains.mgmt.vcs.gitlab import GitLabProvider
    p = GitLabProvider.__new__(GitLabProvider)
    p._card = SimpleNamespace(api_base="https://example.invalid/api/v4", provider="gitlab")

    def _boom(method, path, token, data=None, form=False):
        raise RuntimeError(f"gitlab API {method} {path} failed (401): unauthorized")

    monkeypatch.setattr(GitLabProvider, "_http", _boom)
    with pytest.raises(RuntimeError):
        p.get_collaborator_permission("t", "o", "r", "bot")


def test_gitlab_provider_normalizes_non_member_404(monkeypatch):
    """真实 provider 回归：用户存在但非成员（members 端点 404）→ access_level=0。

    QA r3 major 回归点：404 不能被当成上游故障折成 502，必须确定性判「无权限」。
    """
    from src.domains.mgmt.vcs.gitlab import GitLabProvider
    p = GitLabProvider.__new__(GitLabProvider)
    p._card = SimpleNamespace(api_base="https://example.invalid/api/v4", provider="gitlab")

    def _http(method, path, token, data=None, form=False):
        if path.startswith("/users?"):
            return [{"id": 7, "username": "bot"}]
        raise RuntimeError(f"gitlab API {method} {path} failed (404): not found")

    monkeypatch.setattr(p, "_http", _http)
    assert p.get_collaborator_permission("t", "o", "r", "bot") == {
        "access_level": 0, "permission": ""}


def test_gitlab_precheck_non_member_404_maps_to_403(monkeypatch):
    """真实 provider + 预检：非成员 404 最终是 403 PERMISSION_DENIED，而非 502。"""
    from fastapi import HTTPException
    import src.domains.mgmt.vcs as vcs
    from src.domains.mgmt.vcs.gitlab import GitLabProvider
    from src.domains.mgmt.routes.repos import _gitlab_host_precheck

    p = GitLabProvider.__new__(GitLabProvider)
    p._card = SimpleNamespace(api_base="https://example.invalid/api/v4", provider="gitlab")

    def _http(method, path, token, data=None, form=False):
        if path == "/user":
            return {"id": 1, "username": "someone"}
        if path.startswith("/users?"):
            return [{"id": 7, "username": "someone"}]
        raise RuntimeError(f"gitlab API {method} {path} failed (404): not found")

    monkeypatch.setattr(p, "_http", _http)
    monkeypatch.setattr(vcs, "create_provider", lambda _p: p)
    with pytest.raises(HTTPException) as ei:
        _gitlab_host_precheck("gitlab", "account-a", "private-repo", "tok")
    assert ei.value.status_code == 403
    assert ei.value.detail.get("error_code") == "PERMISSION_DENIED"


# ── 失效清理 ────────────────────────────────────────────────────────────────

def test_invalidate_removes_rc_and_clears_legacy_state():
    from src.domains.mgmt.user.db import add_managed_repo, get_host_status
    from src.domains.mgmt.user.repo_manager import invalidate_repo_bot_credentials

    rk = "gitcode:i5472/rc"
    add_managed_repo(rk, "i5472", "rc", webhook_id=1,
                     bot_gitcode_token="legacy-bot", bot_username="old-bot")
    _seed_rc(rk, ("bot", "enc-bot"), ("webhook", "enc-wh"))
    invalidate_repo_bot_credentials(rk, "gitcode", reason="credential_rejected", token="")

    assert _rc_exists(rk, "bot") is False
    assert _rc_exists(rk, "webhook") is False
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT bot_gitcode_token, gitcode_webhook_token, webhook_secret, "
                        "bot_token_status FROM managed_repos WHERE repo_key=?", (rk,)).fetchone()
    assert row[0] == "" and row[1] == "" and row[2] == ""
    assert get_host_status(rk) == ""


# ── 级联清理 ────────────────────────────────────────────────────────────────

def test_cascade_cleanup_removes_repo_credentials():
    from src.kernel.repo_cleanup import cascade_cleanup_repo_data
    rk = "gitcode:i5472/rc"
    _seed_rc(rk, ("bot", "enc-bot"), ("webhook", "enc-wh"))
    assert _rc_exists(rk, "bot") is True
    stats = cascade_cleanup_repo_data(rk, "i5472", "rc", trigger="test")
    assert stats["by_table"].get("grape_t_repo_credentials", 0) >= 1
    assert _rc_exists(rk, "bot") is False
    assert _rc_exists(rk, "webhook") is False


# ── 未注册仓库失败落库 ──────────────────────────────────────────────────────

def test_unregistered_host_failure_persists_without_managed_row():
    from src.domains.mgmt.user.db import (get_host_failure, managed_repo_exists,
                                          upsert_host_status)
    rk = "github:i5472/unregistered"
    assert managed_repo_exists(rk) is False
    upsert_host_status(rk, "failed", "resolve_token", "TOKEN_MISSING")
    assert managed_repo_exists(rk) is False
    with db_lock:
        row = db.cursor().execute(
            "SELECT 1 FROM managed_repos WHERE repo_key=?", (rk,)).fetchone()
    assert row is None
    rec = get_host_failure(rk)
    assert rec and rec["step"] == "resolve_token" and rec["status"] == "failed"
    upsert_host_status(rk, "", "", "")
    assert get_host_failure(rk) is None


# ── 源码守卫：托管/修复托管接入同一校验 ─────────────────────────────────────

def test_host_and_repair_reuse_credential_validation():
    from src.domains.mgmt.routes import repos as repos_mod
    host_src = inspect.getsource(repos_mod.host_repo)
    repair_src = inspect.getsource(repos_mod.repair_host)
    helper_src = inspect.getsource(repos_mod._validate_and_maybe_invalidate_rc)
    # GitHub 分支 + 通用分支共用同一 helper（消除复制块）
    assert host_src.count("_validate_and_maybe_invalidate_rc") >= 2
    assert '_vcs_source == "rc":\n            _bot_usable = True' not in host_src
    assert "_validate_and_maybe_invalidate_rc" in repair_src
    assert "validate_repo_bot_credential" in helper_src
    assert "invalidate_repo_bot_credentials" in helper_src
    # QA r3 minor：rc 校验必须前移到 _use_path_b / webhook_token 选择之前，
    # 否则 path B 会把已失效的旧 rc 令牌残留进 webhook_token。
    rc_idx = host_src.index('if _vcs_source == "rc":')
    assert rc_idx < host_src.index("_use_path_b = resolve_use_path_b")
    assert rc_idx < host_src.index("webhook_token = _path_b_owner_token()")


def test_public_cred_types_uses_domain_root_not_private_import():
    """QA r3 minor：mgmt.public 不再跨域 import repo_manager 私有常量。"""
    import inspect
    import src.domains.mgmt.public as pub
    from src.domains.mgmt import REPO_CRED_TYPES_ALL

    src = inspect.getsource(pub._mgmt_purge_cred_types)
    assert "_REPO_CRED_TYPES_ALL" not in src
    assert pub._mgmt_purge_cred_types() == REPO_CRED_TYPES_ALL


def test_unknown_state_never_invalidates(monkeypatch):
    """blocker 回归：unknown（429/5xx/网络）不得清理凭据，只有 invalid 才清理。"""
    import src.domains.mgmt.user.repo_manager as rm
    from src.domains.mgmt.routes.repos import _validate_and_maybe_invalidate_rc

    calls = []
    monkeypatch.setattr(rm, "invalidate_repo_bot_credentials",
                        lambda *a, **k: calls.append((a, k)))

    monkeypatch.setattr(rm, "validate_repo_bot_credential",
                        lambda *a, **k: {"usable": False, "state": "unknown",
                                         "reason": "upstream_unavailable", "http_code": 500})
    val = _validate_and_maybe_invalidate_rc(
        "gitcode", "t", "o", "r", "bot", "gitcode:i5472/rc", "test")
    assert val["state"] == "unknown"
    assert calls == []

    monkeypatch.setattr(rm, "validate_repo_bot_credential",
                        lambda *a, **k: {"usable": False, "state": "invalid",
                                         "reason": "credential_rejected", "http_code": 401})
    val = _validate_and_maybe_invalidate_rc(
        "gitcode", "t", "o", "r", "bot", "gitcode:i5472/rc", "test")
    assert val["state"] == "invalid"
    assert len(calls) == 1
    # QA r3 major：托管/修复自动清理只删凭据行，不得撤销上游 PAT（GitLab 不可逆，
    # 且令牌可能仍有效/被多仓复用）。撤销仅保留显式解除托管与人工脚本。
    assert calls[0][1].get("revoke_token") is False


def test_stale_credential_script_defaults_to_dry_run():
    import importlib.util
    path = os.path.join(os.path.dirname(__file__), "..", "..",
                        "scripts", "repair_stale_repo_credentials.py")
    spec = importlib.util.spec_from_file_location("repair_stale_creds_5472", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    args = mod._parser().parse_args([])
    assert args.execute is False
    assert args.limit == 0


# ── Issue #5472 复审：存量修复脚本只清 bot 行，保留 webhook / 不撤销 PAT ─────

def test_stale_repair_preserves_webhook_and_skips_revoke(monkeypatch):
    from src.domains.mgmt.user.db import add_managed_repo, get_webhook_secret
    import src.domains.mgmt.user.repo_manager as rm

    rk = "gitcode:i5472/rc"
    add_managed_repo(rk, "i5472", "rc", webhook_id=1, bot_username="old-bot",
                     webhook_secret="wh-secret")
    # 平台 webhook 列是冻结的存量读回退项，直接落库模拟历史行
    with db_lock:
        db.cursor().execute(
            "UPDATE managed_repos SET gitcode_webhook_token='wh-tok', "
            "bot_gitcode_token='legacy-bot' WHERE repo_key=?", (rk,))
        db.commit()
    _seed_rc(rk, ("bot", "enc-bot"), ("webhook", "enc-wh"),
             ("workflows_write", "enc-wf"))
    revoked = []
    monkeypatch.setattr(rm, "revoke_bot_token_best_effort",
                        lambda *a, **k: revoked.append(a) or True)

    rm.invalidate_stale_bot_credential(rk, "gitcode",
                                       reason="credential_rejected", token="tok")

    assert _rc_exists(rk, "bot") is False
    # path B 验签依赖 webhook 凭据/密钥：存量修复不得删除或清空
    assert _rc_exists(rk, "webhook") is True
    assert _rc_exists(rk, "workflows_write") is True
    assert revoked == []
    with db_lock:
        row = db.cursor().execute(
            "SELECT bot_gitcode_token, gitcode_webhook_token, webhook_secret "
            "FROM managed_repos WHERE repo_key=?", (rk,)).fetchone()
    assert row[0] == ""            # bot 历史列已清
    assert row[1] == "wh-tok"      # 平台 webhook 列保留
    assert get_webhook_secret(rk) == "wh-secret"   # webhook 密钥保留（落库加密，按解密口径断言）


def test_stale_credential_script_uses_bot_only_repair():
    import importlib.util
    path = os.path.join(os.path.dirname(__file__), "..", "..",
                        "scripts", "repair_stale_repo_credentials.py")
    spec = importlib.util.spec_from_file_location("repair_stale_creds_5472_guard", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    assert "invalidate_stale_bot_credential" in src
    assert "invalidate_repo_bot_credentials(" not in src


def test_delete_repo_credential_invalidates_resolve_cache(monkeypatch):
    from src.domains.insight import public as ins

    rk = "gitcode:i5472/rc"
    _seed_rc(rk, ("bot", "enc-bot"))
    calls = []
    monkeypatch.setattr(ins, "_invalidate_token_resolve_cache",
                        lambda key: calls.append(key))
    assert ins.delete_repo_credential_value(rk, "bot") == 1
    assert calls == [rk]


def test_host_failure_probes_cross_platform_when_provider_omitted():
    from src.domains.mgmt.routes.repos import get_repo_host_failure
    from src.domains.mgmt.user.db import upsert_host_status

    # 未注册 + 未显式传 provider：默认 gitcode 不能遮蔽 github 的失败记录
    upsert_host_status("github:i5472/unregistered", "failed", "resolve_token",
                       "TOKEN_MISSING")
    out = get_repo_host_failure("i5472", "unregistered", provider="", user={})
    assert out["repo_key"] == "github:i5472/unregistered"
    assert out["host_step"] == "resolve_token"
    assert out["host_status"] == "failed"
