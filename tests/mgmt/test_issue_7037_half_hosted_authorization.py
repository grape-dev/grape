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


def test_list_fields_expose_managed_and_completeness_separately():
    """Issue #7037：主结论字段（托管行存在）与完整性字段必须分开下发。

    is_hosted 仍是「三件齐备」的老语义（兼容 #6425 与既有调用方），
    但列表主结论吃 in_managed；缺项不再只在 webhook 已建时才报——webhook 缺失
    同样要落进 missing，否则前端信标对 58 行「webhook 丢了」的仓完全哑火。
    """
    from src.domains.mgmt.user.db import (
        managed_repo_credential_state, credential_state_fields)

    _insert(RK_HALF, webhook_id=123)
    _half = credential_state_fields(managed_repo_credential_state(RK_HALF))
    assert _half["credential_complete"] is False
    assert "push_credential" in _half["missing"]
    assert _half["missing"] == _half["credential_missing_fields"]

    _insert(RK_UNHOSTED, webhook_id=0)
    _none = credential_state_fields(managed_repo_credential_state(RK_UNHOSTED))
    assert _none["credential_complete"] is False
    assert "webhook" in _none["missing"], "webhook 缺失也必须进 missing（否则信标不亮）"
    assert _none["credential_missing"] is False, "老口径保留：未建 webhook 不算「缺项」"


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


# ===== 设置页三个写端点：候选链回落 / 鉴权 / admin_required 映射 / rehost 回写 =====

def _stub_action_route(monkeypatch, repo_key=RK_GH):
    """把三个写端点共用的仓库定位与凭据读侧替换成固定值，只留被测行为。"""
    import src.api.deps as deps
    import src.domains.mgmt.user.db as mgmt_db

    monkeypatch.setattr(mgmt_db, "resolve_managed_repo_key", lambda *a, **k: repo_key)
    monkeypatch.setattr(mgmt_db, "managed_repo_exists", lambda rk: True)
    monkeypatch.setattr(mgmt_db, "get_host_status", lambda rk: "")
    monkeypatch.setattr(mgmt_db, "get_host_user_id", lambda rk: "")
    monkeypatch.setattr(mgmt_db, "reconcile_credential_host_status",
                        lambda rk: {"complete": True, "missing": []})
    monkeypatch.setattr(deps, "check_repo_access", lambda user, rk: None)
    monkeypatch.setattr(deps, "get_user_token_for",
                        lambda *a, **k: "caller-token")


def test_caller_token_heads_the_default_candidate_chain(monkeypatch):
    """调用方令牌置顶，库内托管人候选仍在链内——不得替换整条候选链。"""
    from src.domains.mgmt.user import webhook_alignment as align

    monkeypatch.setattr(align, "_default_token_candidates",
                        lambda rk: [("host_user", "host-token"),
                                    ("global_bot", "bot-token")])

    chain = align.candidates_with_caller_token(RK_GH, "caller-token")
    assert chain[0] == ("resolver", "caller-token")
    assert chain[1:] == [("host_user", "host-token"), ("global_bot", "bot-token")]
    # 调用方令牌与托管人令牌同值时只保留一次，来源仍按调用方记
    assert align.candidates_with_caller_token(RK_GH, "host-token") == [
        ("resolver", "host-token"), ("global_bot", "bot-token")]
    assert align.candidates_with_caller_token(RK_GH, "") == [
        ("host_user", "host-token"), ("global_bot", "bot-token")]


@pytest.mark.parametrize("action", ["rebuild", "secret"])
def test_webhook_action_passes_caller_token_plus_fallback_chain(monkeypatch, action):
    """写端点交给重建的是「调用方令牌 + 默认候选链」，代他人仓操作可回落托管人令牌。"""
    from src.domains.mgmt.routes import repos as repos_mod
    from src.domains.mgmt.user import webhook_alignment as align

    _stub_action_route(monkeypatch)
    monkeypatch.setattr(align, "_default_token_candidates",
                        lambda rk: [("host_user", "host-token")])
    handed = {}

    def _rebuild(repo_key, *, token_resolver=None, webhook_url=""):
        handed["chain"] = token_resolver(repo_key) if token_resolver else None
        return {"webhook_id": 77}

    monkeypatch.setattr(align, "rebuild_managed_webhook", _rebuild)
    user = {"id": "u9", "username": "ops", "auth_type": "jwt"}
    handler = (repos_mod.rebuild_repo_webhook_action if action == "rebuild"
               else repos_mod.generate_repo_webhook_secret_action)

    out = handler("issue7037", "ghadmin", provider="", repo_key="", user=user)
    assert handed["chain"] == [("resolver", "caller-token"),
                              ("host_user", "host-token")]
    assert out["webhook_id"] == 77
    assert out["is_hosted"] is True


@pytest.mark.parametrize("action", ["rebuild", "secret"])
def test_webhook_action_maps_admin_required_to_403(monkeypatch, action):
    """无管理员身份的仓 → 403 REPO_ADMIN_REQUIRED（不再对外抛 502 通用文案）。"""
    from fastapi import HTTPException

    from src.domains.mgmt.routes import repos as repos_mod
    from src.domains.mgmt.user import webhook_alignment as align
    import src.domains.mgmt.user.db as mgmt_db

    _stub_action_route(monkeypatch)
    monkeypatch.setattr(mgmt_db, "get_host_status", lambda rk: align.ADMIN_REQUIRED_STATUS)

    def _rebuild(*a, **kw):
        raise RuntimeError("repository admin authorization required")

    monkeypatch.setattr(align, "rebuild_managed_webhook", _rebuild)
    user = {"id": "u9", "username": "ops", "auth_type": "jwt"}
    handler = (repos_mod.rebuild_repo_webhook_action if action == "rebuild"
               else repos_mod.generate_repo_webhook_secret_action)

    with pytest.raises(HTTPException) as exc:
        handler("issue7037", "ghadmin", provider="", repo_key="", user=user)
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "REPO_ADMIN_REQUIRED"


@pytest.mark.parametrize("endpoint", ["webhook_rebuild", "webhook_secret", "rehost"])
def test_write_endpoints_reject_non_member_before_any_write(monkeypatch, endpoint):
    """非成员调用三个写端点 → 403，且不落托管人、不重建 hook（先鉴权后写）。"""
    import src.api.deps as deps
    import src.domains.mgmt.repo_hosting as hosting
    import src.domains.mgmt.user.db as mgmt_db
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as repos_mod
    from src.domains.mgmt.user import webhook_alignment as align

    _orig_check_access = deps.check_repo_access
    _stub_action_route(monkeypatch)
    written = []
    monkeypatch.setattr(mgmt_db, "set_managed_repo_host_user",
                        lambda rk, uid: written.append((rk, uid)))
    monkeypatch.setattr(align, "rebuild_managed_webhook",
                        lambda *a, **kw: written.append(("rebuild", a)))
    # 真实归属校验：用户不拥有该仓，且仓库已托管 → 通用 403
    monkeypatch.setattr(deps, "check_repo_access", _orig_check_access)
    monkeypatch.setattr(deps.user_db, "get_managed_repos", lambda uid: [])
    monkeypatch.setattr(hosting, "is_repo_hosted", lambda rk: True)

    user = {"id": "u9", "username": "ops", "auth_type": "jwt", "role": "user"}
    if endpoint == "webhook_rebuild":
        call = lambda: repos_mod.rebuild_repo_webhook_action(
            "issue7037", "ghadmin", provider="", repo_key="", user=user)
    elif endpoint == "webhook_secret":
        call = lambda: repos_mod.generate_repo_webhook_secret_action(
            "issue7037", "ghadmin", provider="", repo_key="", user=user)
    else:
        call = lambda: repos_mod.rehost_repo_with_current_user(
            "issue7037", "ghadmin", provider="", repo_key="", user=user)

    with pytest.raises(HTTPException) as exc:
        call()
    assert exc.value.status_code == 403
    assert written == [], "鉴权失败不得产生任何写入或上游重建"


def test_rehost_writes_host_and_rebuilds_hook_in_same_request(monkeypatch):
    """rehost：托管人写入当前账号后，同一请求内立即重建 hook 并回读托管态。"""
    import src.domains.mgmt.user.db as mgmt_db
    from src.domains.mgmt.routes import repos as repos_mod
    from src.domains.mgmt.user import webhook_alignment as align

    _stub_action_route(monkeypatch)
    bound = {"repo_key": RK_GH, "host_user_id": "u9"}
    monkeypatch.setattr(repos_mod, "bind_repo_host_user", lambda *a, **k: bound)
    rebuilt = []
    monkeypatch.setattr(align, "rebuild_managed_webhook",
                        lambda rk, **kw: rebuilt.append(rk) or {"webhook_id": 5})
    monkeypatch.setattr(mgmt_db, "reconcile_credential_host_status",
                        lambda rk: {"complete": True, "missing": []})

    out = repos_mod.rehost_repo_with_current_user(
        "issue7037", "ghadmin", provider="", repo_key="", user={"id": "u9"})
    assert rebuilt == [RK_GH]
    assert out["host_user_id"] == "u9"
    assert out["is_hosted"] is True
    assert out["admin_required"] is False


def test_rehost_repair_path_rewrites_host_user(monkeypatch):
    """非 owner 模式回落 repair_host：修复后必须再落一次托管人，不能被清零覆盖。"""
    import src.domains.mgmt.user.db as mgmt_db
    from src.domains.mgmt.routes import repos as repos_mod
    from src.domains.mgmt.user import webhook_alignment as align

    _stub_action_route(monkeypatch)
    monkeypatch.setattr(repos_mod, "bind_repo_host_user",
                        lambda *a, **k: {"repo_key": RK_GH, "host_user_id": "u9"})

    def _rebuild(*a, **kw):
        raise RuntimeError("not owner-mode repo (path A webhook secret is the dialect token)")

    monkeypatch.setattr(align, "rebuild_managed_webhook", _rebuild)
    monkeypatch.setattr(repos_mod, "repair_host", lambda *a, **k: {"repaired": True})
    rewritten = []
    monkeypatch.setattr(mgmt_db, "set_managed_repo_host_user",
                        lambda rk, uid: rewritten.append((rk, uid)))
    monkeypatch.setattr(mgmt_db, "reconcile_credential_host_status",
                        lambda rk: {"complete": True, "missing": []})

    out = repos_mod.rehost_repo_with_current_user(
        "issue7037", "ghadmin", provider="", repo_key="", user={"id": "u9"})
    assert rewritten == [(RK_GH, "u9")]
    assert out["host_user_id"] == "u9"
