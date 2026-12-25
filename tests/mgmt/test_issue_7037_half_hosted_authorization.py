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
                except Exception as e:  # noqa: BLE001 - 表未就绪时清库失败不阻断用例
                    # 静默 pass 会让「清不掉」和「没有行」看起来一样：留痕，残留行才好追。
                    print(f"[fixture] purge skipped: {e}")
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


def test_half_hosted_boolean_is_credential_completeness():
    """两态布尔：``is_hosted`` 是「三项齐备」的对外兼容口径，缺任一要件即 false。

    只要托管行存在、任一项缺失或凭据实测失效，都必须拿到缺项信标与补全入口——
    包括 webhook_id=0 的行（生产 58 行，上游 hook 压根没建）与仅缺推送凭据的行；
    托管存在性由调用方的 ``in_managed`` 表达，不与齐备性混用。
    """
    from src.domains.mgmt.user.db import (
        managed_repo_credential_state, credential_state_fields)

    _insert(RK_HALF, webhook_id=123)
    _half = credential_state_fields(managed_repo_credential_state(RK_HALF))
    assert _half["is_hosted"] is False
    assert _half["credential_complete"] is False
    assert _half["credential_missing"] is True
    assert "push_credential" in _half["credential_missing_fields"]

    # 托管行存在但 webhook 未建：已托管 + 缺项（不是未托管）。
    # 兼容字段 credential_missing 保留旧门控（webhook 已建才谈缺凭据），
    # 全量缺项只看 missing——第三方按 help/api 的旧描述读不会被改语义。
    _insert(RK_UNHOSTED, webhook_id=0)
    _none = credential_state_fields(managed_repo_credential_state(RK_UNHOSTED))
    assert _none["is_hosted"] is False
    assert _none["credential_complete"] is False
    assert _none["credential_missing"] is False, "webhook 未建不计入兼容字段"
    assert _none["credential_missing_fields"] == []
    assert "webhook" in _none["missing"], "全量缺项必须含 webhook"

    # 托管行不存在：唯一显示「未托管 + 加入并托管」的分支。
    _absent = credential_state_fields(None)
    assert _absent["is_hosted"] is False
    assert _absent["credential_missing"] is False
    assert _absent["credential_missing_fields"] == []


def test_list_fields_expose_managed_and_completeness_separately():
    """存在性字段（``in_managed``）与完整性字段必须分开下发。

    ``is_hosted`` 保持对外旧口径「三项齐备」；缺项走 ``missing``（全量，含 webhook），
    兼容字段 ``credential_missing`` / ``credential_missing_fields`` 维持旧门控。
    """
    from src.domains.mgmt.user.db import (
        managed_repo_credential_state, credential_state_fields)

    _insert(RK_HALF, webhook_id=123)
    _half = credential_state_fields(managed_repo_credential_state(RK_HALF))
    assert _half["is_hosted"] is False
    assert _half["credential_complete"] is False
    assert "push_credential" in _half["missing"]
    assert _half["missing"] == _half["credential_missing_fields"], (
        "webhook 已建时两条口径同值；webhook 未建则只有 missing 有值")

    _insert(RK_UNHOSTED, webhook_id=0)
    _none = credential_state_fields(managed_repo_credential_state(RK_UNHOSTED))
    assert _none["is_hosted"] is False
    assert _none["credential_complete"] is False
    assert "webhook" in _none["missing"], "webhook 缺失也必须进 missing（否则信标不亮）"
    # 兼容字段维持旧门控：webhook 未建时 credential_missing 仍为 false。
    assert _none["credential_missing"] is False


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
    # Issue #7632 越权收口：无托管人（get_host_user_id=""）的仓写长期凭据要过「认领」
    # 闸门。本文件测的是令牌链与错误码映射，认领判定另有
    # tests/mgmt/test_issue_7632_claim_gate.py 专项覆盖。
    monkeypatch.setattr("src.domains.mgmt.routes.repos._claim_allowed",
                        lambda user, rk: True)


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

    def _rebuild(repo_key, *, token_resolver=None, webhook_url="", operator=""):
        handed["chain"] = token_resolver(repo_key) if token_resolver else None
        # 验签密钥重置属高价值写操作：触发人必须随审计一起落到上游（C3 补充项）。
        handed["operator"] = operator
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
    assert handed["operator"] == "u9", "审计必须带触发人（不能只有 repo_key/provider/action）"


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
        # 生产侧 raise 的是带 error_code 的 WebhookAlignError；这里照抄真实形态，
        # 不再用「纯文本 RuntimeError」逼实现去匹配文案（REQ-D16）。
        raise align.WebhookAlignError(
            align.WEBHOOK_SECRET_NOT_APPLICABLE,
            "not owner-mode repo (path A webhook secret is the dialect token)")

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


# ===== 增量 D：写仓前兜底 / 403 引导与 host-request / 上游四类结果语义 =====

def test_repo_credential_guard_blocks_writes_and_admin_can_force(monkeypatch):
    """D2：凭据不完整 → 409 REPO_CREDENTIAL_INCOMPLETE；管理员显式豁免放行并留审计。

    豁免参数是专用的 ``allow_incomplete_credentials``，与派发门禁的 ``force`` 无关
    （复审 CS5-16：同一个 force 既越过派发去重又关掉凭据守卫，语义被耦合）。
    """
    from fastapi import HTTPException
    from src.domains.mgmt.auth import audit as audit_mod
    from src.domains.mgmt.user import repo_credential_guard as guard

    _insert(RK_HALF, webhook_id=5)
    with pytest.raises(HTTPException) as exc:
        guard.require_repo_credentials_complete(
            RK_HALF, "派发节点 coding", {"id": "u9", "role": "user"})
    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == guard.REPO_CREDENTIAL_INCOMPLETE
    assert "push_credential" in exc.value.detail["missing_fields"]
    assert exc.value.detail["repair"]["view"] == "settings"

    audits = []
    monkeypatch.setattr(audit_mod, "log_audit", lambda et, **kw: audits.append((et, kw)))
    assert guard.require_repo_credentials_complete(
        RK_HALF, "派发节点 coding", {"id": "a1", "role": "admin"},
        allow_incomplete_credentials=True) is None
    assert audits and audits[0][0] == "repo_credential_incomplete_forced"


def test_host_request_notifies_host_and_rejects_self(monkeypatch):
    """D3：有托管人时通知其处理并写审计；申请自己 400、无托管人 409。"""
    from fastapi import HTTPException
    import src.domains.mgmt.auth.audit as audit_mod
    import src.domains.mgmt.user.db as mgmt_db
    import src.domains.runtime.public as rt_public
    from src.domains.mgmt.routes import repos as repos_mod

    monkeypatch.setattr(mgmt_db, "resolve_managed_repo_key", lambda *a, **k: RK_GH)
    monkeypatch.setattr(mgmt_db, "managed_repo_exists", lambda rk: True)
    monkeypatch.setattr(mgmt_db, "get_user_repos",
                        lambda uid: [{"repo_key": RK_GH}])
    monkeypatch.setattr(mgmt_db, "get_host_user_id", lambda rk: "u1")
    monkeypatch.setattr(mgmt_db, "get_host_vcs_username", lambda rk, provider="": "hostlogin")
    sent, audits = [], []
    monkeypatch.setattr(rt_public, "notify_repo_group", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(audit_mod, "log_audit", lambda et, **kw: audits.append((et, kw)))

    out = repos_mod.request_repo_host(
        "issue7037", "ghadmin", provider="", repo_key="",
        user={"id": "u9", "username": "member", "role": "user"})
    assert out["host_user_login"] == "hostlogin"
    assert sent and sent[0][0] == RK_GH
    assert audits and audits[0][0] == "repo_host_requested"

    with pytest.raises(HTTPException) as exc:
        repos_mod.request_repo_host(
            "issue7037", "ghadmin", provider="", repo_key="",
            user={"id": "u1", "username": "host", "role": "user"})
    assert exc.value.status_code == 400
    assert exc.value.detail["error_code"] == "ALREADY_REPO_HOST"

    monkeypatch.setattr(mgmt_db, "get_host_user_id", lambda rk: "")
    with pytest.raises(HTTPException) as exc:
        repos_mod.request_repo_host(
            "issue7037", "ghadmin", provider="", repo_key="",
            user={"id": "u9", "username": "member", "role": "user"})
    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "REPO_NO_HOST"


def test_host_request_uses_repo_open_visibility(monkeypatch):
    """D5：可见性口径 = user_repos 行存在（Issue #6915），无行才 403。"""
    from fastapi import HTTPException
    import src.domains.mgmt.user.db as mgmt_db
    from src.domains.mgmt.routes import repos as repos_mod

    monkeypatch.setattr(mgmt_db, "resolve_managed_repo_key", lambda *a, **k: RK_GH)
    monkeypatch.setattr(mgmt_db, "managed_repo_exists", lambda rk: True)
    monkeypatch.setattr(mgmt_db, "get_host_user_id", lambda rk: "u1")
    monkeypatch.setattr(mgmt_db, "get_user_repos", lambda uid: [{"repo_key": "other:o/r"}])
    with pytest.raises(HTTPException) as exc:
        repos_mod.request_repo_host(
            "issue7037", "ghadmin", provider="", repo_key="",
            user={"id": "u9", "username": "member", "role": "user"})
    assert exc.value.status_code == 403
    assert exc.value.detail["error_code"] == "NOT_REPO_VISIBLE"


def test_classify_repo_failure_four_results():
    """D4：上游失败归四类结果语义，文案不含原始 404/接口名。"""
    from src.domains.mgmt.routes import _vcs_error_map as vem

    assert vem.classify_repo_failure(403, "forbidden")["result"] == vem.RESULT_NO_ADMIN
    # GitHub 对无权限回伪 404：默认归「无 admin」，不能误报为删除。
    assert vem.classify_repo_failure(404, "failed (404)")["result"] == vem.RESULT_NO_ADMIN
    assert vem.classify_repo_failure(404, "Repository moved to new location")["result"] \
        == vem.RESULT_REPO_MOVED
    assert vem.classify_repo_failure(404, "repository has been deleted")["result"] \
        == vem.RESULT_REPO_DELETED
    assert vem.classify_repo_failure(401, "Bad credentials")["result"] \
        == vem.RESULT_CREDENTIAL_REJECTED
    assert vem.classify_repo_failure(502, "timeout") == {}
    assert "404" not in vem._RESULT_MESSAGES[vem.RESULT_NO_ADMIN]


def test_align_one_maps_upstream_404_to_terminal_result(monkeypatch):
    """D4：对齐时上游 404 落结果语义终态，不再写 webhook_pending + 原始 404。"""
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
                        lambda *a, **k: (_ for _ in ()).throw(
                            RuntimeError("GitHub API POST failed (404): Not Found")))

    out = align._align_one(_row(RK_GITEE, {"webhook_dialect": "gitee_v5"}),
                           "https://grape.example.com",
                           lambda rk: [("global_bot", "bot-token")])
    assert out["action"] == align.ADMIN_REQUIRED_STATUS
    assert out["result"] == "no_admin"
    assert (RK_GITEE, align.ADMIN_REQUIRED_STATUS) == status[0][:2]
