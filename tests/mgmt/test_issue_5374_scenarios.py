"""Issue #5374 场景用例：存量 403 仓的可恢复性（S1–S8）。

与 `test_issue_5374_webhook_secret_alignment.py`（单元/决策表）互补：本文件按
用户旅程组织，一条场景对应设计文档 plan.md §6 的一张表行：

| 场景 | 用户旅程 | 用例 |
|---|---|---|
| S1 | 存量 GitHub 仓没有托管人令牌时，对齐仍能用历史 admin token 重建 | test_s1_* |
| S2 | 第一个候选令牌 404（bot 无 hooks 权限）时自动换下一个候选 | test_s2_* |
| S3 | 所有候选都失败 → 记 webhook_pending，且不写新密钥 | test_s3_* |
| S4 | clear_path_a_stale_secrets 默认只读（legacy_clear 显式启用） | test_s4_* |
| S5 | 全局换发 bot token：GitHub / path A 均用仓库级随机密钥 | test_s5_* |
| S6 | 复用已有 hook 时 ping 自愈：健康不动 / 不一致重建一次 / 重建失败 loud fail | test_s6_* |
| S7 | 纯复用不需要所有者令牌（缺令牌不再 400），重建才取令牌 | test_s7_* |
| S8 | owner 模式重建失败（webhook_id=0）不清掉库内 hook id | test_s8_* |
| S17 | 修复后 /create 路由仍绑定 create_new_repo（不能被 helper 抢走装饰器） | test_s17_* |
| S18 | 全局换发兜底路径 webhook 凭据写随机 secret，不写访问 token | test_s18_* |
| S19 | host_repo 路径 B 建 hook 403 走 owner 权限文案分类 | test_s19_* |
| S20 | 路径 A 已有库内 secret 时复用，不再每轮删建 hook | test_s20_* |
"""
from __future__ import annotations

import pytest

from src.domains.mgmt.admin import config_store as cfg_store
from src.domains.mgmt.user import repo_manager as rm
from src.domains.mgmt.user import webhook_alignment as align


def _patch_mgmt_db(monkeypatch, *, setup_fail=(), setup_ok=77):
    import src.domains.mgmt.user.db as db

    calls = {"remove": [], "setup": [], "added": [], "cleared_token": []}

    def _setup(tok, owner, repo, url, **kw):
        calls["setup"].append((tok, kw))
        if tok in setup_fail:
            raise RuntimeError("404 no admin")
        return setup_ok

    cfg = {"remove_webhook": lambda tok, o, r, hid: calls["remove"].append(hid),
           "setup_webhook": _setup,
           "setup_webhook_kwargs": lambda s, t, ow: {"webhook_secret": s}}
    monkeypatch.setattr(db, "add_managed_repo",
                        lambda *a, **kw: calls["added"].append(kw) or True)
    monkeypatch.setattr(db, "clear_managed_repo_webhook_token",
                        lambda rk, provider="": calls["cleared_token"].append(rk))
    monkeypatch.setattr(db, "clear_managed_webhook_state", lambda rk: True)
    monkeypatch.setattr(db, "get_webhook_url", lambda: "https://grape.example.com")
    monkeypatch.setattr(db, "_rebuild_webhook_url_for_provider", lambda u, p: u + "/" + p)
    return cfg, calls


def test_s1_alignment_prefers_historical_admin_token(monkeypatch):
    import src.domains.mgmt.user.db as db
    from src.domains.insight import public as insight_public

    monkeypatch.setattr(db, "get_host_user_id", lambda rk: 0)
    monkeypatch.setattr(db, "get_platform_webhook_token", lambda rk: "gho_admin")
    monkeypatch.setattr(insight_public, "repo_credential_value", lambda rk, ct: "")
    monkeypatch.setattr(db, "get_repo_bot_token_no_global", lambda rk: "bot-token")
    monkeypatch.setattr(rm, "get_hosting_provider_config",
                        lambda p: {"bot_token": "global-bot"})
    cands = align._default_token_candidates("github:acme/repo")
    assert [src for src, _ in cands] == ["platform_column", "repo_bot", "global_bot"], \
        "host_user_id 为空时必须先试历史 admin token（平台列），再回落 bot"


def test_s2_alignment_retries_next_candidate(monkeypatch):
    cfg, calls = _patch_mgmt_db(monkeypatch, setup_fail=("gho_admin",))
    rows = [{"repo_key": "github:acme/repo", "provider": "github", "owner": "acme",
             "repo": "repo", "hook_id": 5, "cfg": cfg}]
    out = align.align_webhook_secrets(
        rows_provider=lambda: rows,
        token_resolver=lambda rk: [("platform_column", "gho_admin"), ("repo_bot", "bot-token")])
    assert out["aligned"] == 1 and out["pending"] == 0
    assert [t for t, _ in calls["setup"]] == ["gho_admin", "bot-token"], \
        "第一个候选 404 后必须继续试下一个候选"
    assert calls["added"] and calls["added"][0]["webhook_secret"]


def test_s3_all_candidates_failed_marks_pending_without_secret(monkeypatch):
    cfg, calls = _patch_mgmt_db(monkeypatch, setup_fail=("a", "b"))
    rows = [{"repo_key": "github:acme/repo", "provider": "github", "owner": "acme",
             "repo": "repo", "hook_id": 5, "cfg": cfg}]
    out = align.align_webhook_secrets(
        rows_provider=lambda: rows,
        token_resolver=lambda rk: [("platform_column", "a"), ("repo_bot", "b")])
    assert out["pending"] == 1 and out["aligned"] == 0
    assert calls["added"] == [], "全部失败时不得写新密钥"


def test_s4_path_a_stale_secret_is_cleared_only_for_non_owner(monkeypatch):
    import src.domains.mgmt.user.db as db

    cleared = []
    monkeypatch.setattr(db, "clear_managed_repo_webhook_secret",
                        lambda rk, **kw: cleared.append(rk) or True)
    # 注意：不设 webhook_path_b——gitcode 的保留靠 version-independent 迁移保护
    # （webhook_secret_migration_protected，vcs 层硬编码），与切开关/卡位无关，
    # 新证「混版本旧进程（还没切开关）也保留 gitcode secret」。
    monkeypatch.setattr(rm, "get_hosting_provider_config", lambda p: {
        "webhook_dialect": "github_web" if p == "github" else "v5",
        "bot_token": "global-bot"})
    rows = [{"repo_key": "gitcode:acme/pathA"}, {"repo_key": "github:acme/owner"},
            {"repo_key": "gitee:acme/pathA"}]
    # 2026-12-19（无灰度）：路径 A 的随机密钥是验签真源 → 默认一律不清且不扫表
    out = align.clear_path_a_stale_secrets(rows_provider=lambda: rows)
    assert out["cleared"] == 0 and cleared == []
    assert out.get("disabled") is True and out["items"] == [] and out["total"] == 0
    # 历史行为只在显式 legacy_clear=True 下可用（供排查，不得进常规调度）
    monkeypatch.setattr(db, "clear_managed_repo_webhook_secret",
                        lambda rk, **kw: cleared.append(rk) or True)
    out = align.clear_path_a_stale_secrets(rows_provider=lambda: rows, legacy_clear=True)
    assert out["cleared"] == 1 and cleared == ["gitee:acme/pathA"]


def test_s5_global_swap_uses_random_secret_for_github(monkeypatch):
    monkeypatch.setattr(rm, "get_hosting_provider_config", lambda p: {
        "webhook_dialect": "github_web" if p == "github" else "v5",
        "webhook_path_b": p == "gitcode",
        "bot_token": "global-bot"})
    owner, secret = cfg_store._swap_webhook_secret("github", "new-bot-token")
    assert owner is True and secret != "new-bot-token" and len(secret) >= 32
    owner2, secret2 = cfg_store._swap_webhook_secret("gitcode", "new-bot-token")
    assert owner2 is True and secret2 != "new-bot-token", "gitcode 已切路径 B，走随机密钥"
    # 2026-12-19：默认 random → 路径 A（gitee）也用随机密钥
    owner3, secret3 = cfg_store._swap_webhook_secret("gitee", "new-bot-token")
    assert owner3 is False and secret3 != "new-bot-token" and len(secret3) >= 32



def test_s6_reuse_ping_self_heals(monkeypatch):
    calls = {"remove": [], "setup": []}
    cfg = {"remove_webhook": lambda tok, o, r, hid: calls["remove"].append(hid),
           "setup_webhook": lambda tok, o, r, u, **kw: calls["setup"].append(kw) or 88,
           "setup_webhook_kwargs": lambda s, t, ow: {"webhook_secret": s}}

    # 健康：不动
    ok = rm.ensure_github_hook_consistent(cfg, "acme", "repo", "https://x", 7, "S", "tok",
                                          ping_verify=lambda *a: True)
    assert ok["action"] == "healthy" and calls == {"remove": [], "setup": []}
    # 不一致：删旧 + 新随机密钥重建
    bad = rm.ensure_github_hook_consistent(cfg, "acme", "repo", "https://x", 7, "S", "tok",
                                           ping_verify=lambda *a: False)
    assert bad["action"] == "rebuilt" and bad["hook_id"] == 88
    assert bad["secret"] != "S" and len(bad["secret"]) >= 32
    assert calls["remove"] == [7] and calls["setup"][0]["webhook_secret"] == bad["secret"]
    # 重建失败：loud fail（调用方据此 502，不再返回「已托管」）
    broken = dict(cfg, setup_webhook=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("403")))
    err = rm.ensure_github_hook_consistent(broken, "acme", "repo", "https://x", 7, "S", "tok",
                                           ping_verify=lambda *a: False)
    assert err["action"] == "error" and "403" in err["error"]
    # 探测不可用（读不到投递/上游抖动）：保留 hook，绝不重建（CS3-08）
    calls["remove"].clear(); calls["setup"].clear()
    unknown = rm.ensure_github_hook_consistent(
        cfg, "acme", "repo", "https://x", 7, "S", "tok",
        ping_probe=lambda *a: "unavailable")
    assert unknown["action"] == "unknown"
    assert calls["remove"] == [] and calls["setup"] == [], "不可用不得删/建 hook"


def test_s7_pure_reuse_does_not_require_owner_token():
    calls = []

    def _provider():
        calls.append(1)
        raise RuntimeError("TOKEN_NOT_BOUND")

    reuse = rm.resolve_webhook_reuse({"remove_webhook": lambda *a, **k: True}, "github:acme/r",
                                      9, True, stored_secret="S",
                                      remove_args_provider=_provider)
    assert reuse["action"] == rm.WEBHOOK_REUSE_REUSE and reuse["secret"] == "S"
    assert calls == [], "纯复用不得求值取令牌（缺令牌会 400）"
    rebuild = rm.resolve_webhook_reuse({"remove_webhook": lambda *a, **k: True}, "github:acme/r",
                                       9, True, stored_secret="",
                                       remove_args_provider=lambda: ("tok", "acme", "r"))
    assert rebuild["action"] == rm.WEBHOOK_REUSE_REBUILD and rebuild["secret"]


def test_s8_owner_rebuild_failure_keeps_hook_id(monkeypatch):
    import src.domains.mgmt.user.db as db

    sql = []

    class _Cur:
        def execute(self, q, p=None):
            sql.append((str(q), p))

    class _Db:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    class _Prov:
        def token_storage_field(self):
            return "bot_github_token"

        def webhook_token_field(self):
            return "github_webhook_token"

    from src.domains.mgmt import vcs as vcs_mod
    monkeypatch.setattr(vcs_mod, "create_provider", lambda p: _Prov())
    monkeypatch.setattr(db, "_mg_db", _Db())
    monkeypatch.setattr(db, "_encrypt_repo_secret", lambda v: v)
    monkeypatch.setattr(db, "_upsert_repo_credential", lambda *a, **k: None)
    monkeypatch.setattr(rm, "get_hosting_provider_config", lambda p: {
        "webhook_dialect": "github_web", "bot_token": "global-bot"})
    db._update_repo_bot_token("github:acme/r", "new-bot", "github",
                              webhook_token="new-bot", webhook_id="0")
    text = sql[0][0]
    assert "webhook_id=COALESCE(NULLIF(?, 0), webhook_id)" in text
    assert "webhook_secret=''" not in text


def test_s9_alignment_result_has_metric_and_audit(monkeypatch):
    """A13/C3：对齐结果必须同时进指标与 insight 审计（不能只有日志）。"""
    cfg, calls = _patch_mgmt_db(monkeypatch)
    metrics, audits = [], []
    monkeypatch.setattr(align, "_record_outcome",
                        lambda provider, outcome: metrics.append((provider, outcome)))
    monkeypatch.setattr(align, "_audit_webhook_event",
                        lambda ev, detail: audits.append((ev, detail)))
    rows = [{"repo_key": "github:acme/repo", "provider": "github", "owner": "acme",
             "repo": "repo", "hook_id": 5, "cfg": cfg}]
    out = align.align_webhook_secrets(
        rows_provider=lambda: rows, token_resolver=lambda rk: "tok")
    assert out["aligned"] == 1
    assert ("github", "aligned") in metrics
    assert audits and audits[0][0] == "webhook.align"
    assert audits[0][1]["repo_key"] == "github:acme/repo"
    assert "secret" not in str(audits[0][1]), "审计不得记录密钥值"


def test_s10_github_reuse_route_wiring(monkeypatch):
    """复用接线行为：verify 阶段只求值 verify_args_provider，不触发删旧 provider。"""
    from src.domains.mgmt.routes import repos as repos_mod

    for name in ("WEBHOOK_REUSE_CREATE", "WEBHOOK_REUSE_REUSE",
                 "WEBHOOK_REUSE_REBUILD", "WEBHOOK_REUSE_ERROR"):
        assert getattr(repos_mod, name, None) is not None, f"缺失导入 {name}"

    called = {"verify": 0, "rebuild": 0}

    def _verify(cfg, token, owner, repo, url, hid, sec, **kw):
        called["verify"] += 1
        return {"action": "healthy"}

    def _rebuild_provider():
        called["rebuild"] += 1
        return ("tok", "o", "r")

    hcfg = {"webhook_dialect": "github_web", "verify_webhook_reuse": _verify}
    out = repos_mod._apply_webhook_reuse(
        hcfg, "github:o/r", 7, False, stored_secret="S",
        remove_args=None, remove_args_provider=_rebuild_provider,
        verify_args_provider=lambda: ("tok", "o", "r"),
        webhook_url="https://g/hook")
    assert out["action"] == "reuse" and out["verified"] is True
    assert out["hook_id"] == 7 and out["rebuilt"] is False
    assert called == {"verify": 1, "rebuild": 0}

    # ping 自愈重建结果必须透出 rebuilt=True，供路由审计/文案识别
    hcfg["verify_webhook_reuse"] = lambda *a, **kw: {
        "action": "rebuilt", "hook_id": 88, "secret": "NEW-S"}
    out2 = repos_mod._apply_webhook_reuse(
        hcfg, "github:o/r", 7, False, stored_secret="S",
        remove_args=("tok", "o", "r"), webhook_url="https://g/hook")
    assert out2["action"] == "reuse" and out2["rebuilt"] is True
    assert out2["hook_id"] == 88 and out2["secret"] == "NEW-S"

def test_s11_alignment_metric_is_registered(monkeypatch):
    """A13：指标必须真正注册进 registry（不能只有常量与写入函数）。"""
    from prometheus_client import CollectorRegistry

    from src.kernel import webhook_metrics as wm

    wm.reset_installs()
    registry = CollectorRegistry()
    assert wm.install(registry) is True
    wm.record_alignment("github", "aligned")
    # prometheus 的 Metric.name 是家族名（counter 去 _total），样本名才带 _total
    samples = [s for m in registry.collect() for s in m.samples]
    named = [s for s in samples if s.name == "grape_webhook_alignment_total"]
    assert named, "对齐指标必须注册后才存在"
    assert any(s.value == 1 for s in named), "record_alignment 必须能自增样本"
    wm.reset_installs()


def test_s11b_terminal_align_outcomes_are_not_folded_to_other(monkeypatch):
    """A13：终态（admin_required / repo_moved / repo_deleted / credential_denied）
    必须有独立 label——折进 other 后面板上看不出「已经落终态、不再重试」。"""
    from prometheus_client import CollectorRegistry

    from src.kernel import webhook_metrics as wm

    wm.reset_installs()
    registry = CollectorRegistry()
    assert wm.install(registry) is True
    for outcome in ("admin_required", "repo_moved", "repo_deleted", "credential_denied"):
        wm.record_alignment("github", outcome)
    samples = [s for m in registry.collect() for s in m.samples
               if s.name == "grape_webhook_alignment_total"]
    labels = {(s.labels.get("outcome")) for s in samples}
    assert {"admin_required", "repo_moved", "repo_deleted", "credential_denied"} <= labels
    assert "other" not in labels, "终态被折成 other 了"
    wm.reset_installs()


def test_s12_remove_missing_hook_is_idempotent():
    """N2：上游 hook 已被删除（404）时删旧视为成功，流程继续（否则永远 pending）。"""
    class _Err(Exception):
        status_code = 404

    def _remove_404(*a, **kw):
        raise _Err("hooks/7 failed (404)")

    rm.remove_repo_webhook({"remove_webhook": _remove_404}, "tok", "o", "r", 7)

    def _remove_500(*a, **kw):
        class _E(Exception):
            status_code = 500
        raise _E("boom")

    with pytest.raises(Exception):
        rm.remove_repo_webhook({"remove_webhook": _remove_500}, "tok", "o", "r", 7)

    built = rm.build_repo_webhook_with_candidates(
        {"remove_webhook": _remove_404,
         "setup_webhook": lambda *a, **kw: 66,
         "setup_webhook_kwargs": lambda sec, tok, ow: {"webhook_secret": sec}},
        "github:o/r", "o", "r", "https://x", 7, [("platform_column", "tok")])
    assert built["hook_id"] == 66 and built["secret"], "404 后必须继续建新"


def test_s13_reconcile_rebuild_retries_candidates(monkeypatch):
    """F4：对账重建与对齐同一健壮性——首选令牌伪 404 时换下一个候选。"""
    import src.domains.mgmt.user.db as db

    monkeypatch.setattr(align, "_default_token_candidates",
                        lambda rk: [("platform_column", "tok1"), ("repo_bot", "tok2")])
    monkeypatch.setattr(align, "_record_outcome", lambda p, o: None)
    monkeypatch.setattr(align, "_audit_webhook_event", lambda e, d: None)
    monkeypatch.setattr(rm, "get_hosting_provider_config", lambda p: {
        "webhook_dialect": "github_web", "bot_token": "global-bot"})
    used = []

    def _setup(tok, owner, repo, url, **kw):
        used.append(tok)
        if tok == "tok1":
            raise RuntimeError("404 no admin")
        return 88

    def _get_cfg(p):
        return {"webhook_dialect": "github_web", "bot_token": "global-bot",
                "remove_webhook": lambda *a, **kw: True,
                "setup_webhook": _setup,
                "setup_webhook_kwargs": lambda sec, tok, ow: {"webhook_secret": sec}}

    monkeypatch.setattr(rm, "get_hosting_provider_config", _get_cfg)
    added = []
    monkeypatch.setattr(db, "_get_managed_webhook_id", lambda rk: 5)
    monkeypatch.setattr(db, "add_managed_repo", lambda *a, **kw: added.append(kw) or True)
    monkeypatch.setattr(db, "clear_managed_repo_webhook_token", lambda rk, provider="": True)
    monkeypatch.setattr(db, "clear_managed_webhook_state", lambda rk: True)
    monkeypatch.setattr(db, "set_host_status", lambda *a, **kw: True)
    monkeypatch.setattr(db, "get_webhook_url", lambda: "https://grape.example.com")
    monkeypatch.setattr(db, "_rebuild_webhook_url_for_provider", lambda u, p: u + "/" + p)
    out = align.rebuild_managed_webhook("github:o/r")
    assert out["webhook_id"] == 88
    assert used == ["tok1", "tok2"], "首个候选失败后必须换下一个"


@pytest.mark.parametrize("health_action,verified,rebuilt,removed", [
    ("healthy", True, False, False),
    ("rebuilt", True, True, False),
    ("unavailable", False, False, False),
    ("unknown", False, False, False),
])
def test_s14_github_ping_verify_is_tri_state(monkeypatch, health_action,
                                             verified, rebuilt, removed):
    """verify 三态行为：健康复用、自愈重建、不可判定保留原 hook 且不删。"""
    removed_calls = []

    def _verify(cfg, token, owner, repo, url, hid, sec, **kw):
        if health_action == "rebuilt":
            return {"action": "rebuilt", "hook_id": 88, "secret": "NEW-S"}
        return {"action": health_action}

    def _remove(*a, **kw):
        removed_calls.append(a)
        return True

    hcfg = {"webhook_dialect": "github_web", "verify_webhook_reuse": _verify,
            "remove_webhook": _remove}
    out = rm.resolve_webhook_reuse(
        hcfg, "github:o/r", 7, False, stored_secret="OLD-S",
        remove_args=("tok", "o", "r"), webhook_url="https://g/hook")
    assert out["verified"] is verified
    assert out["rebuilt"] is rebuilt
    assert bool(removed_calls) is removed
    if health_action == "rebuilt":
        assert out["hook_id"] == 88 and out["secret"] == "NEW-S"
    elif health_action in ("unavailable", "unknown"):
        assert out["action"] == "reuse" and out["hook_id"] == 7
        assert out["secret"] == "OLD-S"


def test_s14b_verify_does_not_evaluate_rebuild_token_provider():
    """纯校验必须用无副作用的 verify_args_provider，不得求值删旧用的 provider。"""
    called = {"rebuild_provider": 0}

    def _rebuild_provider():
        called["rebuild_provider"] += 1
        return ("tok", "o", "r")

    def _verify(cfg, token, owner, repo, url, hid, sec, **kw):
        return {"action": "healthy"}

    hcfg = {"webhook_dialect": "github_web", "verify_webhook_reuse": _verify}
    out = rm.resolve_webhook_reuse(
        hcfg, "github:o/r", 7, False, stored_secret="S",
        remove_args=None, remove_args_provider=_rebuild_provider,
        verify_args_provider=lambda: ("tok", "o", "r"),
        webhook_url="https://g/hook")
    assert out["action"] == "reuse" and out["verified"] is True
    assert called["rebuild_provider"] == 0


def test_s15_hook_missing_only_accepts_structured_404():
    """复审 S2：删 hook 的「已不存在」只认结构化 404，不能靠文本里出现 404。"""
    class _Err(Exception):
        def __init__(self, code, text):
            super().__init__(text)
            self.status_code = code

    assert rm._hook_missing_error(_Err(404, "hooks/7 failed (404)")) is True
    assert rm._hook_missing_error(_Err(500, "gateway 504 body: upstream returned 404")) is False, \
        "5xx 报文里含「404」不得判成 hook 已删除（会建出双 hook）"
    assert rm._hook_missing_error(RuntimeError("GitCode API DELETE failed (404): nf")) is False, \
        "无结构化状态码时不得靠文本判定"

    def _raise_text_only(*a, **kw):
        raise RuntimeError("boom 404 bytes truncated")

    with pytest.raises(RuntimeError):
        rm.remove_repo_webhook({"remove_webhook": _raise_text_only}, "tok", "o", "r", 7)


def test_s16_host_repo_path_a_persists_random_secret_without_clearing(monkeypatch):
    """2026-12-19（无灰度）：路径 A 的验签真源是随机密钥——host_repo 不再清 secret，
    且落库必须带非空 webhook_secret（否则验签退回旧值）。

    旧用例（token 当 password + 清 secret + 清失败 502）随缺陷一起退役。
    """
    from src.domains.mgmt.routes import repos as repos_mod
    from src.domains.mgmt.vcs import GiteeProvider
    import src.domains.mgmt.user.db as db
    import src.domains.mgmt.auth.credential_resolver as cred_mod
    import src.domains.mgmt.user.repo_manager as rm2

    class _Body:
        full_name = "owner/repo"

    user = {"id": 1, "username": "tester", "auth_type": "session_token"}
    cleared, added = [], []

    class _Cred:
        ok = True
        token = "gbt"
        source = "global"
        degraded = ()

    monkeypatch.setattr(cred_mod, "resolve_credential_detailed", lambda rk, probe=True: _Cred())
    monkeypatch.setattr(repos_mod._host_identity, "resolve_owner_token", lambda *a, **kw: "user_tok")
    monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *a, **kw: "user_tok")
    monkeypatch.setattr(repos_mod, "with_oauth_token", lambda u, p, fn, *a, **k: fn("user_tok"))
    monkeypatch.setattr(GiteeProvider, "get_user_login", lambda self, tok: "owner")
    monkeypatch.setattr(db, "get_webhook_url", lambda: "http://wh/webhook/gitee")
    monkeypatch.setattr(db, "get_global_bot_token_for", lambda p: "gbt")
    monkeypatch.setattr(rm, "resolve_bot_username", lambda p: "hwc-dev-bot")

    fam = dict(rm2._WEBHOOK_FUNC_FAMILIES)
    fam["gitee_v5"] = (
        lambda token, owner, repo, url, api_base="": 71,
        lambda token, owner, repo, url, api_base="", **kw: 900,
        lambda token, owner, repo, hook_id, api_base="": None,
    )
    monkeypatch.setattr(rm2, "_WEBHOOK_FUNC_FAMILIES", fam)
    monkeypatch.setattr(rm, "_req", lambda method, url, token="", body=None:
                        {"login": "owner"} if url.endswith("/user")
                        else {"access_level": 40, "permission": "admin"})
    monkeypatch.setattr(db, "set_host_status", lambda *a, **kw: None)
    monkeypatch.setattr(db, "upsert_host_status", lambda *a, **kw: None)
    monkeypatch.setattr(db, "add_managed_repo",
                        lambda *a, **kw: added.append(kw) or True)
    monkeypatch.setattr(db, "clear_managed_repo_webhook_secret",
                        lambda rk, **kw: cleared.append(rk) or True)
    monkeypatch.setattr(db, "get_managed_repo_owner_row_strict", lambda rk: None)
    monkeypatch.setattr(rm, "add_collaborator", lambda *a, **kw: (True, ""))
    monkeypatch.setattr(rm, "accept_invite_for_repo", lambda *a, **kw: True)
    monkeypatch.setattr(rm, "get_member_permission", lambda *a, **kw: {"access_level": 40})
    monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions", lambda *a, **kw: None)
    monkeypatch.setattr("src.domains.runtime.onboarding.cleanup_stale_repo_data", lambda *a, **kw: None)

    repos_mod.host_repo(_Body(), user, provider="gitee")
    assert cleared == [], "路径 A 不得再清 secret（secret 即验签真源）"
    assert added and len(str(added[-1].get("webhook_secret") or "")) > 20


def test_align_batch_limit_env_parsing(monkeypatch):
    """CS8-02/CS3-01：WEBHOOK_ALIGN_BATCH 解析——空=不限、正数=该值、非法/0/负数显式抛错。"""
    monkeypatch.delenv("WEBHOOK_ALIGN_BATCH", raising=False)
    assert align._align_batch_limit() is None, "未设 = 不限（存量全量行为）"
    monkeypatch.setenv("WEBHOOK_ALIGN_BATCH", "50")
    assert align._align_batch_limit() == 50
    for bad in ("abc", "0", "-5"):
        monkeypatch.setenv("WEBHOOK_ALIGN_BATCH", bad)
        with pytest.raises(ValueError):
            align._align_batch_limit()


def test_align_webhook_secrets_limit_truncates(monkeypatch):
    """CS8-02：limit 截断——每轮只推进前 N 仓，其余留给后续轮。"""
    rows = [{"repo_key": f"gitcode:acme/r{i}", "provider": "gitcode", "owner": "acme",
             "repo": f"r{i}", "hook_id": i, "cfg": {}} for i in range(5)]
    out = align.align_webhook_secrets(
        rows_provider=lambda: rows, apply=False, limit=2,
        webhook_url="http://wh/webhook/gitcode")
    assert out["total"] == 2
    assert [it["repo_key"] for it in out["items"]] == ["gitcode:acme/r0", "gitcode:acme/r1"]


def test_s17_repos_create_route_is_bound_to_create_new_repo():
    from src.domains.mgmt.routes import repos as repos_mod

    routes = [r for r in repos_mod.router.routes
              if getattr(r, "operation_id", "") == "repos_create"]
    assert len(routes) == 1
    assert routes[0].endpoint is repos_mod.create_new_repo


def test_s18_global_swap_fallback_persists_random_webhook_secret(monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import MagicMock

    import src.domains.mgmt.user.db as db
    import src.domains.mgmt.vcs as vcs_mod
    from src.domains.insight import public as insight_public

    captured = []
    monkeypatch.setattr(insight_public, "repo_bot_credential_pairs",
                        lambda: [("gitee:acme/web", "ENC_OLD")])
    monkeypatch.setattr(insight_public, "upsert_repo_credentials",
                        lambda rk, creds, ts: captured.extend(creds))
    cursor = MagicMock()
    cursor.fetchall.return_value = [("gitee:acme/web", "old_bot")]

    class _Db:
        def cursor(self):
            return cursor

        def commit(self):
            pass

    monkeypatch.setattr("src.kernel.session_manager.db", _Db())
    monkeypatch.setattr("src.kernel.session_manager.db_lock", nullcontext())
    monkeypatch.setattr("src.kernel.domain_read.runtime_lib", lambda *a, **kw: None)

    prov = MagicMock()
    prov.verify_token.return_value = {"login": "new_bot"}
    prov.setup_webhook.return_value = 456
    monkeypatch.setattr(vcs_mod, "create_provider", lambda p: prov)
    monkeypatch.setattr(db, "get_webhook_url", lambda: "https://example.com/webhook/gitee")
    monkeypatch.setattr(db, "_get_managed_webhook_id", lambda rk: 0)
    monkeypatch.setattr(db, "_rebuild_webhook_url_for_provider", lambda u, p: u)
    monkeypatch.setattr(db, "_decrypt_repo_secret",
                        lambda raw: "old_tok" if raw == "ENC_OLD" else raw)
    monkeypatch.setattr(db, "_encrypt_repo_secret", lambda v: v)
    monkeypatch.setattr(db, "_encode_webhook_secret", lambda v: v)
    monkeypatch.setattr(cfg_store, "_swap_webhook_secret",
                        lambda p, t: (False, "WEBHOOK-SECRET"))

    cfg_store.global_bot_token_swap("gitee", "old_tok", "new_tok")

    creds = dict(captured)
    assert creds.get("bot") == "new_tok"
    assert creds.get("webhook") == "WEBHOOK-SECRET"
    assert creds["webhook"] != "new_tok", "换发兜底路径不得把访问 token 当 webhook 凭据"


def test_s19_host_repo_path_b_permission_uses_owner_classifier(monkeypatch):
    """行为级：路径 B 建 hook 403 → host_repo 返回 403 且文案指向「本人 hooks 权限」。"""
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as repos_mod
    from src.domains.mgmt.vcs import GiteeProvider
    import src.domains.mgmt.user.db as db
    import src.domains.mgmt.auth.credential_resolver as cred_mod
    import src.domains.mgmt.user.repo_manager as rm2

    class _Body:
        full_name = "owner/repo"

    user = {"id": 1, "username": "tester", "auth_type": "session_token"}

    class _Cred:
        ok = True
        token = "user_tok"
        source = "global"
        degraded = ()

    monkeypatch.setattr(cred_mod, "resolve_credential_detailed", lambda rk, probe=True: _Cred())
    monkeypatch.setattr(repos_mod._host_identity, "resolve_owner_token", lambda *a, **kw: "user_tok")
    monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *a, **kw: "user_tok")
    monkeypatch.setattr(repos_mod, "with_oauth_token", lambda u, p, fn, *a, **k: fn("user_tok"))
    monkeypatch.setattr(repos_mod, "resolve_use_path_b", lambda *a, **kw: True)
    monkeypatch.setattr(GiteeProvider, "get_user_login", lambda self, tok: "owner")
    monkeypatch.setattr(db, "get_webhook_url", lambda: "http://wh/webhook/gitee")
    monkeypatch.setattr(db, "get_global_bot_token_for", lambda p: "")
    monkeypatch.setattr(rm, "resolve_bot_username", lambda p: "hwc-dev-bot")

    def _forbidden(*a, **kw):
        raise RuntimeError("POST /repos/owner/repo/hooks failed (403)")

    fam = dict(rm2._WEBHOOK_FUNC_FAMILIES)
    fam["gitee_v5"] = (
        lambda token, owner, repo, url, api_base="": 0,      # find
        _forbidden,                                            # setup
        lambda token, owner, repo, hook_id, api_base="": None, # remove
    )
    monkeypatch.setattr(rm2, "_WEBHOOK_FUNC_FAMILIES", fam)
    monkeypatch.setattr(rm, "_req", lambda method, url, token="", body=None:
                        {"login": "owner"} if url.endswith("/user")
                        else {"access_level": 40, "permission": "admin"})
    monkeypatch.setattr(db, "set_host_status", lambda *a, **kw: None)
    monkeypatch.setattr(db, "upsert_host_status", lambda *a, **kw: None)
    monkeypatch.setattr(db, "add_managed_repo", lambda *a, **kw: True)
    monkeypatch.setattr(db, "get_managed_repo_owner_row_strict", lambda rk: None)
    monkeypatch.setattr(rm, "add_collaborator", lambda *a, **kw: (True, ""))
    monkeypatch.setattr(rm, "accept_invite_for_repo", lambda *a, **kw: True)
    monkeypatch.setattr(rm, "get_member_permission", lambda *a, **kw: {"access_level": 40})
    monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions", lambda *a, **kw: None)
    monkeypatch.setattr("src.domains.runtime.onboarding.cleanup_stale_repo_data", lambda *a, **kw: None)

    with pytest.raises(HTTPException) as ei:
        repos_mod.host_repo(_Body(), user, provider="gitee")
    assert ei.value.status_code == 403
    detail = ei.value.detail
    body = str(detail)
    assert "hooks" in body and ("本人" in body or "hook" in body)


def test_s20_path_a_stored_secret_is_reused_without_rebuild():
    removed = []
    cfg = {"remove_webhook": lambda *a: removed.append(a[-1])}
    out = rm.resolve_webhook_reuse(
        cfg, "gitee:acme/web", 9, False,
        stored_secret="RANDOM-SECRET", remove_args=("tok", "acme", "web"))
    assert out["action"] == rm.WEBHOOK_REUSE_REUSE
    assert out["secret"] == "RANDOM-SECRET" and out["hook_id"] == 9
    assert removed == []
