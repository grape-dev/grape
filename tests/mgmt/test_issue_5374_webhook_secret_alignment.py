"""Issue #5374 回归用例：webhook 验签密钥单一事实源 + 托管复用幂等。

锁定四档改动：
  S1/B：`resolve_webhook_reuse` 决策表（复用时禁止轮换 / 无密钥重建 / 删旧失败 loud fail）
        与四入口接线（源码级：入口不再各自写删旧判定）。
  S2/C：`setup_github_webhook` 缺密钥必须抛错（不得回落调用方 token）。
  S3/A+D：`get_repo_webhook_config` 读优先级 secret > rc > 平台列（平台列仅末位兼容），并输出来源。
  S4：存量对齐（单仓失败记 webhook_pending 不阻塞）、对账（仅密钥类 reason + 1h 冷却）、
      GitHub ping 校验。
"""
from __future__ import annotations

import inspect

import pytest

from src.domains.mgmt.routes import repos as repos_mod
from src.domains.mgmt.user import repo_manager as rm
from src.domains.mgmt.user import webhook_alignment as align


# ===========================================================================
# S1：决策表
# ===========================================================================

_CFG_REMOVE_OK = {"remove_webhook": lambda *a, **kw: True}
_REMOVE_ARGS = ("tok", "owner", "repo")


class TestResolveWebhookReuse:
    def test_reuse_keeps_stored_secret_and_never_rotates(self):
        calls = []
        cfg = {"remove_webhook": lambda *a: calls.append(a)}
        out = rm.resolve_webhook_reuse(cfg, "github:o/r", 77, True,
                                       stored_secret="S-REGISTERED", remove_args=_REMOVE_ARGS)
        assert out["action"] == rm.WEBHOOK_REUSE_REUSE
        assert out["secret"] == "S-REGISTERED"
        assert out["hook_id"] == 77
        assert calls == [], "复用分支不得删旧 hook"

    def test_reuse_never_generates_new_secret(self):
        cfg = {"remove_webhook": lambda *a: True}
        out = rm.resolve_webhook_reuse(cfg, "github:o/r", 1, True,
                                       stored_secret="S", remove_args=_REMOVE_ARGS)
        assert out["secret"] == "S"

    def test_owner_mode_without_stored_secret_rebuilds(self):
        removed = []
        cfg = {"remove_webhook": lambda *a: removed.append(a[-1])}
        out = rm.resolve_webhook_reuse(cfg, "github:o/r", 88, True,
                                       stored_secret="", remove_args=_REMOVE_ARGS)
        assert out["action"] == rm.WEBHOOK_REUSE_REBUILD
        assert removed == [88], "旧 hook（令牌即密钥形态）必须删掉"
        assert out["secret"] and out["secret"] != ""
        assert out["hook_id"] == 0

    def test_no_existing_hook_creates_with_new_secret(self):
        cfg = {"remove_webhook": lambda *a: True}
        out = rm.resolve_webhook_reuse(cfg, "github:o/r", 0, True,
                                       stored_secret="", remove_args=_REMOVE_ARGS)
        assert out["action"] == rm.WEBHOOK_REUSE_CREATE
        assert out["secret"]

    def test_no_existing_hook_reuses_stored_secret(self):
        cfg = {"remove_webhook": lambda *a: True}
        out = rm.resolve_webhook_reuse(cfg, "github:o/r", None, True,
                                       stored_secret="S-KEPT", remove_args=_REMOVE_ARGS)
        assert (out["action"], out["secret"]) == (rm.WEBHOOK_REUSE_CREATE, "S-KEPT")

    def test_path_a_without_stored_secret_rebuilds_with_random(self):
        """2026-12-19（无灰度）：路径 A 无库内密钥 → 删旧重建 + 新随机密钥。

        旧语义（复用 + secret="" = 方言 token 当密码）随缺陷退役。
        """
        removed = []
        cfg = {"remove_webhook": lambda *a: removed.append(a[-1])}
        out = rm.resolve_webhook_reuse(cfg, "gitcode:o/r", 9, False,
                                       stored_secret="", remove_args=_REMOVE_ARGS)
        assert out["action"] == rm.WEBHOOK_REUSE_REBUILD
        assert removed == [9]
        assert len(str(out["secret"] or "")) > 20

    def test_path_a_with_stored_secret_reuses(self):
        """路径 A 的库内密钥也是随机密钥；命中后原样复用，不再每轮删建 hook。"""
        removed = []
        cfg = {"remove_webhook": lambda *a: removed.append(a[-1])}
        out = rm.resolve_webhook_reuse(cfg, "gitcode:o/r", 10, False,
                                       stored_secret="RANDOM", remove_args=_REMOVE_ARGS)
        assert out["action"] == rm.WEBHOOK_REUSE_REUSE
        assert out["secret"] == "RANDOM" and out["hook_id"] == 10
        assert removed == []

    def test_remove_failure_is_loud_and_writes_nothing(self):
        def _boom(*a):
            raise RuntimeError("403")

        cfg = {"remove_webhook": _boom}
        out = rm.resolve_webhook_reuse(cfg, "github:o/r", 11, True,
                                       stored_secret="", remove_args=_REMOVE_ARGS)
        assert out["action"] == rm.WEBHOOK_REUSE_ERROR
        assert out["secret"] == "", "删旧失败不得产生新密钥"
        assert out["hook_id"] == 11
        assert out["reason"] == "remove_failed"

    def test_rebuild_without_remove_capability_is_error(self):
        out = rm.resolve_webhook_reuse({}, "github:o/r", 12, True,
                                       stored_secret="", remove_args=None)
        assert out["action"] == rm.WEBHOOK_REUSE_ERROR
        assert out["reason"] == "remove_unavailable"

    def test_three_consecutive_hostings_keep_one_secret(self):
        """验收 1：连续 3 次托管 = 1 个密钥 + 1 条 hook。"""
        removed, created = [], []
        cfg = {"remove_webhook": lambda *a: removed.append(a[-1])}
        hook_id, stored = 0, ""
        secrets = []
        for _ in range(3):
            out = rm.resolve_webhook_reuse(cfg, "github:o/r", hook_id, True,
                                           stored_secret=stored,
                                           remove_args=_REMOVE_ARGS)
            if out["action"] in (rm.WEBHOOK_REUSE_CREATE, rm.WEBHOOK_REUSE_REBUILD):
                hook_id = 100
                stored = out["secret"]
                created.append(out["secret"])
            secrets.append(out["secret"])
        assert len(created) == 1, f"只应生成一次密钥，实际 {created}"
        assert len(set(secrets)) == 1, "三次托管密钥必须完全一致"
        assert removed == [], "复用不得删 hook（hook 数不增）"


class TestOwnerWebhookModeCanonical:
    """判定的唯一实现下沉到 repo_manager，路由层只做薄封装。"""

    def test_github_dialect_is_owner_mode(self):
        assert rm.owner_webhook_mode({"webhook_dialect": "github_web"}, False) is True

    def test_path_b_is_owner_mode(self):
        assert rm.owner_webhook_mode({}, True) is True

    def test_v5_path_a_is_not_owner_mode(self):
        assert rm.owner_webhook_mode({"webhook_dialect": "gitee_v5"}, False) is False

    def test_route_layer_delegates_to_canonical(self):
        assert repos_mod._owner_webhook_mode({"webhook_dialect": "github_web"}, False) is True
        src = inspect.getsource(repos_mod._owner_webhook_mode)
        assert "owner_webhook_mode(hcfg, use_path_b)" in src


# ===========================================================================
# S1：setup_webhook_kwargs 第三参 = owner_webhook 语义
# ===========================================================================

class TestSetupWebhookKwargsSemantics:
    def test_github_style_sends_secret_in_owner_mode(self):
        fn = rm._setup_kwargs_fn("github_web")
        assert fn("S", "tok", True) == {"webhook_secret": "S"}

    def test_github_style_never_sends_token_as_secret(self):
        fn = rm._setup_kwargs_fn("github_web")
        # owner 模式但密钥空 → 不下发（由 setup_github_webhook 抛错），绝不回落 token
        assert fn("", "tok", True) == {}
        assert fn("S", "tok", False) == {}

    def test_gitee_style_rejects_dialect_token_for_path_a(self):
        """2026-12-19（无灰度）：路径 A 不允许再用方言 token 当 password（空 secret 抛错）。"""
        kw = rm._setup_kwargs_fn("gitee_v5")
        with pytest.raises(RuntimeError, match="secret 为空"):
            kw("", "dialect-token", False)
        assert kw("rand-secret", "dialect-token", False) == {"webhook_password": "rand-secret"}


# ===========================================================================
# S1：四入口接线（源码级，防再次各自手写判定）
# ===========================================================================

def test_all_four_entries_call_the_unique_helper():
    """AGENTS.md §5 源级守卫：入口不得自己手写复用判定。

    路由层的收口点是 `_apply_webhook_reuse`（调唯一实现 + 失败结构化 502，CS1-14）；
    既承认直调 `resolve_webhook_reuse(`，也承认经由该 seam——但 seam 自身必须调用
    唯一实现（下一段断言），这样「换一层壳」不会悄悄绕开决策表。
    """
    for func in (repos_mod.host_repo, repos_mod.create_new_repo, repos_mod.repair_host):
        src = inspect.getsource(func)
        assert ("resolve_webhook_reuse(" in src or "_apply_webhook_reuse(" in src), \
            f"{func.__name__} 必须调用唯一判定实现（或其收口 seam）"
    seam = inspect.getsource(repos_mod._apply_webhook_reuse)
    assert "resolve_webhook_reuse(" in seam, "_apply_webhook_reuse 必须委托唯一实现"
    # 旧写法（各自 try/remove + 静默复用）不得残留
    joined = "".join(inspect.getsource(f) for f in
                     (repos_mod.host_repo, repos_mod.create_new_repo, repos_mod.repair_host))
    assert "remove old webhook failed (will reuse)" not in joined


def test_removal_is_centralised_in_helper():
    src = inspect.getsource(rm.resolve_webhook_reuse)
    assert 'cfg.get("remove_webhook")' in src
    assert "loud fail" in src, "删旧失败必须标注 loud fail 语义"


# ===========================================================================
# S2：建 hook 不得把调用方 token 当密钥
# ===========================================================================

class TestSetupGithubWebhookSecret:
    def test_missing_secret_generates_and_persists_random(self, monkeypatch):
        """C 档：缺省密钥时生成随机密钥并回写库内，绝不复用调用方 token。"""
        import src.domains.mgmt.user.db as mgmt_db

        seen, persisted = {}, []

        def _req(method, url, token="", body=None):
            seen["body"] = body
            return {"id": 321}

        monkeypatch.setattr(rm, "_github_req", _req)
        monkeypatch.setattr(mgmt_db, "set_managed_repo_webhook_secret",
                            lambda rk, sec: persisted.append((rk, sec)) or True)
        hook_id = rm.setup_github_webhook("tok-oauth", "o", "r", "https://x/webhook/github")
        secret = seen["body"]["config"]["secret"]
        assert hook_id == 321
        assert secret and secret != "tok-oauth", "不得把调用方 token 当验签密钥"
        assert len(secret) >= 32, "必须是生成的随机密钥"
        assert persisted == [("github:o/r", secret)], "生成的密钥必须落到库内（回读确认）"

    def test_persist_failure_removes_hook_and_raises(self, monkeypatch):
        """回写失败必须删掉刚建的 hook 并 loud fail，不留半套状态。"""
        import src.domains.mgmt.user.db as mgmt_db

        removed = []
        monkeypatch.setattr(rm, "_github_req", lambda *a, **kw: {"id": 77})
        monkeypatch.setattr(mgmt_db, "set_managed_repo_webhook_secret",
                            lambda rk, sec: False)
        monkeypatch.setattr(rm, "remove_github_webhook",
                            lambda tok, o, r, hid: removed.append(hid) or True)
        with pytest.raises(RuntimeError) as exc:
            rm.setup_github_webhook("tok", "o", "r", "https://x/webhook/github")
        assert "persisted" in str(exc.value)
        assert removed == [77], "密钥没落库时上游 hook 必须删掉"

    def test_secret_is_passed_through(self, monkeypatch):
        seen = {}

        def _req(method, url, token="", body=None):
            seen["body"] = body
            return {"id": 321}

        monkeypatch.setattr(rm, "_github_req", _req)
        hook_id = rm.setup_github_webhook("tok-oauth", "o", "r", "https://x/webhook/github",
                                          webhook_secret="S1")
        assert hook_id == 321
        assert seen["body"]["config"]["secret"] == "S1"
        assert seen["body"]["config"]["secret"] != "tok-oauth"


# ===========================================================================
# S3：读路径优先级 + 来源可观测（四 provider 参数化）
# ===========================================================================

class _FakeCursor:
    def execute(self, *a, **kw):
        return None

    def fetchone(self):
        return None


class _FakeDb:
    def cursor(self):
        return _FakeCursor()


class _FakeLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _webhook_cfg(monkeypatch, row, rc_value=""):
    from src.domains.contracts.local.mgmt_local import MgmtServiceLocal
    import src.domains.contracts.local.mgmt_local as ml

    monkeypatch.setattr(MgmtServiceLocal, "_db", property(lambda self: _FakeDb()))
    monkeypatch.setattr(MgmtServiceLocal, "_lock", property(lambda self: _FakeLock()))
    monkeypatch.setattr(MgmtServiceLocal, "_managed_repo_row",
                        lambda self, c, k: dict(row))
    monkeypatch.setattr(ml, "_repo_credential", lambda repo_key, cred_type: rc_value)
    return MgmtServiceLocal().get_repo_webhook_config(row.get("repo_key") or "repo")


@pytest.mark.parametrize("provider,col", [
    ("github", "github_webhook_token"),
    ("gitcode", "gitcode_webhook_token"),
    ("gitee", "gitee_webhook_token"),
    ("gitlab", "gitlab_webhook_token"),
])
class TestWebhookReadPriority:
    def test_secret_wins_over_rc_and_platform_column(self, monkeypatch, provider, col):
        row = {"repo_key": f"{provider}:o/r", "webhook_secret": "S-SECRET", col: "TOKEN-COL"}
        cfg = _webhook_cfg(monkeypatch, row, rc_value="USER-OAUTH-TOKEN")
        assert cfg["webhook_token"] == "S-SECRET"
        assert cfg["webhook_secret_source"] == "webhook_secret"

    def test_rc_before_platform_column(self, monkeypatch, provider, col):
        """F0（Critical）：rc 必须先于平台列。

        S82 之后凭据单写 rc、平台 token 列冻结；全局换发只「重建 hook + 写 rc」，
        不写平台列。若平台列优先，换发后的路径 A 仓会拿旧 token 验签 → 该 provider
        下投递全量 403，且库里看不出异常。
        """
        row = {"repo_key": f"{provider}:o/r", "webhook_secret": "", col: "OLD-COLUMN"}
        cfg = _webhook_cfg(monkeypatch, row, rc_value="NEW-RC-TOKEN")
        assert cfg["webhook_token"] == "NEW-RC-TOKEN"
        assert cfg["webhook_secret_source"] == "repo_credential"

    def test_platform_column_used_when_rc_empty(self, monkeypatch, provider, col):
        """rc 没值时平台列仍作存量兼容位（顺序末位，但不可丢）。"""
        row = {"repo_key": f"{provider}:o/r", "webhook_secret": "", col: "TOKEN-COL"}
        cfg = _webhook_cfg(monkeypatch, row, rc_value="")
        assert cfg["webhook_token"] == "TOKEN-COL"
        assert cfg["webhook_secret_source"] == "platform_column"

    def test_secret_then_rc_then_none(self, monkeypatch, provider, col):
        row = {"repo_key": f"{provider}:o/r", "webhook_secret": "", col: ""}
        cfg = _webhook_cfg(monkeypatch, row, rc_value="USER-OAUTH-TOKEN")
        assert cfg["webhook_token"] == "USER-OAUTH-TOKEN"
        assert cfg["webhook_secret_source"] == "repo_credential"

    def test_none_when_every_source_empty(self, monkeypatch, provider, col):
        cfg = _webhook_cfg(monkeypatch, {"repo_key": f"{provider}:o/r",
                                         "webhook_secret": "", col: ""})
        assert cfg["webhook_token"] == ""
        assert cfg["webhook_secret_source"] == "none"

    def test_unknown_repo_returns_empty(self, monkeypatch, provider, col):
        cfg = _webhook_cfg(monkeypatch, {})
        assert cfg == {}

    def test_platform_column_ciphertext_is_decrypted(self, monkeypatch, provider, col):
        """复审 R2：平台列写侧是 N3 密文，验签读回必须解密（否则拿密文当 HMAC 密钥 → 403）。"""
        from src.domains.mgmt.auth.credential_crypto import encrypt

        row = {"repo_key": f"{provider}:o/r", "webhook_secret": "",
               col: encrypt("PLAIN-PLATFORM-TOKEN")}
        cfg = _webhook_cfg(monkeypatch, row, rc_value="")
        assert cfg["webhook_token"] == "PLAIN-PLATFORM-TOKEN", \
            "平台列密文必须解密后再用于验签"
        assert cfg["webhook_secret_source"] == "platform_column"

    def test_platform_column_legacy_plaintext_passes_through(self, monkeypatch, provider, col):
        """存量明文行（无信封分隔符）必须原样可用——向前兼容零迁移。"""
        row = {"repo_key": f"{provider}:o/r", "webhook_secret": "", col: "LEGACY-PLAIN"}
        cfg = _webhook_cfg(monkeypatch, row, rc_value="")
        assert cfg["webhook_token"] == "LEGACY-PLAIN"


# ===========================================================================
# S4：存量对齐（单仓失败不阻塞）
# ===========================================================================

def _patch_alignment_io(monkeypatch, *, token="tok", setup_fail=()):
    import src.domains.mgmt.user.db as mgmt_db

    added, status, cleared, calls = [], [], [], {"remove": [], "setup": []}
    state_cleared = []

    def _remove(tok, owner, repo, hook_id):
        calls["remove"].append((owner, repo, hook_id))

    def _setup(tok, owner, repo, url, **kw):
        calls["setup"].append((owner, repo, kw))
        if repo in setup_fail:
            raise RuntimeError("403 no admin")
        return 900

    cfg = {"remove_webhook": _remove, "setup_webhook": _setup,
           "setup_webhook_kwargs": lambda secret, wh, owner: {"webhook_secret": secret}}
    monkeypatch.setattr(mgmt_db, "add_managed_repo",
                        lambda *a, **kw: added.append((a, kw)))
    monkeypatch.setattr(mgmt_db, "set_host_status",
                        lambda repo_key, st="", step="", err="": status.append(
                            (repo_key, st, step)))
    monkeypatch.setattr(mgmt_db, "clear_managed_repo_webhook_token",
                        lambda repo_key, provider="": cleared.append(repo_key))
    monkeypatch.setattr(mgmt_db, "clear_managed_webhook_state",
                        lambda repo_key: state_cleared.append(repo_key) or True)
    monkeypatch.setattr(mgmt_db, "get_webhook_url", lambda: "https://grape.example.com")
    monkeypatch.setattr(mgmt_db, "_rebuild_webhook_url_for_provider",
                        lambda url, provider: url + "/webhook/" + provider)
    return cfg, added, status, cleared, calls, token, state_cleared


def test_align_backfills_secret_and_isolates_failures(monkeypatch):
    cfg, added, status, cleared, calls, token, _state = _patch_alignment_io(
        monkeypatch, setup_fail=("bad",))
    rows = [
        {"repo_key": "github:o/good", "provider": "github", "owner": "o",
         "repo": "good", "hook_id": 55, "cfg": cfg},
        {"repo_key": "github:o/bad", "provider": "github", "owner": "o",
         "repo": "bad", "hook_id": 56, "cfg": cfg},
    ]
    summary = align.align_webhook_secrets(rows_provider=lambda: rows,
                                          token_resolver=lambda rk: token)
    assert summary["total"] == 2
    assert summary["aligned"] == 1
    assert summary["pending"] == 1, "单仓失败必须隔离，不阻塞其余仓"
    # 成功仓：删旧 → 建新 → 写库 → 清平台令牌列
    assert ("o", "good", 55) in calls["remove"]
    assert added and added[0][1]["webhook_secret"]
    assert "github:o/good" in cleared
    # 失败仓记 webhook_pending（不写密钥）
    assert ("github:o/bad", align.PENDING_STATUS, align.PENDING_STEP) in status
    assert all(a[0][0] != "gitcode:x" for a in added)
    # Issue #7632：凭据去留只由上游对账决定——本例平台卡没有 find_webhook，
    # 对账无法判定，库内 hook 记录与密钥保留，不得按本地推断清空。
    assert _state == [], "无法确认上游状态时不得清空库内 hook 记录"


def test_align_keeps_state_when_remove_itself_fails(monkeypatch):
    """删旧就失败时上游 hook 可能还在，不能清库内 id（否则下轮会重建出第二条）。"""
    cfg, added, status, cleared, calls, token, _state = _patch_alignment_io(monkeypatch)

    def _remove_fail(tok, owner, repo, hook_id):
        raise RuntimeError("403 no admin")

    cfg["remove_webhook"] = _remove_fail
    rows = [{"repo_key": "github:o/r", "provider": "github", "owner": "o",
             "repo": "r", "hook_id": 1, "cfg": cfg}]
    summary = align.align_webhook_secrets(rows_provider=lambda: rows,
                                          token_resolver=lambda rk: token)
    assert summary["pending"] == 1
    assert _state == [], "删旧失败时不能把库内 hook 状态清掉"


def test_align_dry_run_does_not_touch_vcs(monkeypatch):
    cfg, added, status, cleared, calls, _, _state = _patch_alignment_io(monkeypatch)
    rows = [{"repo_key": "github:o/r", "provider": "github", "owner": "o",
             "repo": "r", "hook_id": 1, "cfg": cfg}]
    summary = align.align_webhook_secrets(rows_provider=lambda: rows, apply=False)
    assert summary["items"][0]["action"] == "pending-align"
    assert calls["remove"] == [] and added == []


def test_align_skips_without_webhook_url(monkeypatch):
    cfg, added, status, cleared, calls, token, _state = _patch_alignment_io(monkeypatch)
    import src.domains.mgmt.user.db as mgmt_db
    monkeypatch.setattr(mgmt_db, "get_webhook_url", lambda: "")
    rows = [{"repo_key": "github:o/r", "provider": "github", "owner": "o",
             "repo": "r", "hook_id": 1, "cfg": cfg}]
    summary = align.align_webhook_secrets(rows_provider=lambda: rows,
                                          token_resolver=lambda rk: token)
    assert summary["skipped"] == 1 and summary["aligned"] == 0


# ===========================================================================
# S4：对账（仅密钥类 reason、同仓 1h 冷却、只处理已托管仓）
# ===========================================================================

def test_signature_reasons_exclude_absent():
    assert "absent" not in align.SIGNATURE_REASONS, "没带凭据属平台侧配置缺失，重建无用"
    assert set(align.SIGNATURE_REASONS) >= {"mismatch", "signature_mismatch"}


def test_reconcile_rebuilds_and_respects_cooldown():
    align._save_cooldowns({})
    rebuilt = []
    rejects = [{"repo_key": "github:o/r", "reason": "mismatch", "count": 5}]
    kwargs = dict(rejects_provider=lambda: rejects,
                  rebuild=lambda rk: rebuilt.append(rk) or {"webhook_id": 1},
                  managed_only=False)
    first = align.reconcile_signature_rejects(now=1000.0, **kwargs)
    assert first["rebuilt"] == 1 and rebuilt == ["github:o/r"]
    second = align.reconcile_signature_rejects(now=1000.0 + 60, **kwargs)
    assert second["cooled"] == 1, "同仓 1h 内只重建一次"
    third = align.reconcile_signature_rejects(now=1000.0 + align.COOLDOWN_SEC + 1, **kwargs)
    assert third["rebuilt"] == 1, "冷却结束后允许再次重建"


def test_reconcile_counts_single_repo_failures():
    align._save_cooldowns({})

    def _boom(rk):
        raise RuntimeError("403")

    out = align.reconcile_signature_rejects(
        rejects_provider=lambda: [{"repo_key": "github:o/r", "reason": "mismatch"}],
        rebuild=_boom, managed_only=False)
    assert out["failed"] == 1
    assert out["items"][0]["action"] == "failed"


def test_reconcile_managed_guard(monkeypatch):
    import src.domains.mgmt.user.db as mgmt_db
    monkeypatch.setattr(mgmt_db, "managed_repo_exists", lambda rk: False)
    align._save_cooldowns({})
    called = []
    out = align.reconcile_signature_rejects(
        rejects_provider=lambda: [{"repo_key": "github:o/r", "reason": "mismatch"}],
        rebuild=lambda rk: called.append(rk) or {})
    assert out["skipped"] == 1 and called == []


# ===========================================================================
# S4：GitHub ping 校验
# ===========================================================================

def _ping_delivery(code: int, *, fresh: bool = True, ago: int = 3600):
    """惰性 ping 投递工厂：**调用时刻**即投递生成时刻。

    probe 以「POST ping 之前」为界判断本次投递，所以用例里的投递必须在请求发生时
    才生成（fresh=False 则回拨到上一轮探测）。直接返回 dict 会让时间戳早于 probe
    起始，被正确判成历史投递。
    """
    def _make() -> dict:
        from datetime import datetime, timedelta, timezone

        ts = datetime.now(timezone.utc) - (timedelta(seconds=0 if fresh else ago))
        return {"event": "ping", "status_code": code,
                "status": "OK" if code < 400 else "Forbidden",
                "delivered_at": ts.isoformat().replace("+00:00", "Z")}
    return _make


def _materialize(deliveries):
    return [d() if callable(d) else d for d in deliveries]


class TestGithubPingVerify:
    """复审 R1：三态判定只认**本次探测产生**的最新一条 ping。"""

    def _patch(self, monkeypatch, deliveries, raise_at=None):
        calls = []

        def _req(method, url, token="", body=None):
            calls.append((method, url))
            if raise_at and method == raise_at:
                raise RuntimeError("upstream 403")
            return _materialize(deliveries)

        monkeypatch.setattr(rm, "_github_req", _req)
        return calls

    def test_ok_delivery_passes(self, monkeypatch):
        calls = self._patch(monkeypatch, [_ping_delivery(200)])
        assert align.probe_github_webhook_ping("tok", "o", "r", 7, sleep=lambda s: None) == align.PING_OK
        assert calls[0][0] == "POST" and calls[0][1].endswith("/hooks/7/pings")
        assert calls[1][0] == "GET" and "deliveries" in calls[1][1]

    def test_non_2xx_delivery_is_mismatch(self, monkeypatch):
        self._patch(monkeypatch, [_ping_delivery(403)])
        assert align.probe_github_webhook_ping("tok", "o", "r", 7, sleep=lambda s: None) == align.PING_MISMATCH

    def test_empty_deliveries_is_unavailable(self, monkeypatch):
        self._patch(monkeypatch, [])
        assert align.probe_github_webhook_ping("tok", "o", "r", 7, sleep=lambda s: None) == align.PING_UNAVAILABLE

    def test_upstream_error_is_unavailable_not_exception(self, monkeypatch):
        self._patch(monkeypatch, [], raise_at="POST")
        assert align.probe_github_webhook_ping("tok", "o", "r", 7, sleep=lambda s: None) == align.PING_UNAVAILABLE

    def test_missing_hook_or_token_short_circuits(self, monkeypatch):
        calls = self._patch(monkeypatch, [_ping_delivery(200)])
        assert align.probe_github_webhook_ping("tok", "o", "r", 0, sleep=lambda s: None) == align.PING_UNAVAILABLE
        assert align.probe_github_webhook_ping("", "o", "r", 7, sleep=lambda s: None) == align.PING_UNAVAILABLE
        assert calls == []

    def test_stale_2xx_ping_cannot_mask_current_failure(self, monkeypatch):
        """复审 R1 红相：旧 ping 2xx 仍在窗口内 + 本次 ping 4xx → 必须判 mismatch。"""
        self._patch(monkeypatch, [_ping_delivery(403), _ping_delivery(200, fresh=False)])
        out = align.probe_github_webhook_ping("tok", "o", "r", 7, sleep=lambda s: None)
        assert out == align.PING_MISMATCH, "历史 ping 的 2xx 不得把当前不一致的 hook 判成健康"

    def test_only_stale_ping_is_unavailable(self, monkeypatch):
        """只有上一次探测的 ping（无本次投递）→ 不可归属，判 unavailable 而不是 ok。"""
        self._patch(monkeypatch, [_ping_delivery(200, fresh=False)])
        out = align.probe_github_webhook_ping("tok", "o", "r", 7, sleep=lambda s: None)
        assert out == align.PING_UNAVAILABLE


# ===========================================================================
# 复审 Required：repair_host 行为级用例 + 路径 A stale secret 清理 + 调度接线
# ===========================================================================

def _repair_cfg(*, dialect="gitee_v5", bot_token="bot-token", find_id=61,
                created_id=701, removed=None):
    removed = removed if removed is not None else []

    def _remove(tok, owner, repo, hook_id):
        removed.append(hook_id)

    return {
        "webhook_dialect": dialect,
        "bot_token": bot_token,
        "bot_username": "grape-bot",
        "db_token_field": "gitcode_webhook_token",
        "db_bot_token_field": "bot_gitcode_token",
        "find_webhook": lambda tok, o, r, u: find_id,
        "setup_webhook": lambda tok, o, r, u, **kw: created_id,
        "setup_webhook_kwargs": lambda secret, tok, owner: {
            "webhook_password": secret or tok},
        "remove_webhook": _remove,
    }


def _patch_repair_host(monkeypatch, *, cfg, stored_secret, clear_ok=True):
    import src.api.deps as deps
    import src.domains.mgmt.repo_key_resolve as rkr
    import src.domains.mgmt.user.db as mgmt_db
    import src.domains.mgmt.user.repo_manager as rm2

    added, cleared = [], []
    monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *a, **kw: "owner-token")
    monkeypatch.setattr(repos_mod, "resolve_use_path_b",
                        lambda c, tok: "github_web" == c.get("webhook_dialect"))
    monkeypatch.setattr(repos_mod, "owner_webhook_mode",
                        lambda c, pb: bool(pb) or c.get("webhook_dialect") == "github_web")
    monkeypatch.setattr(rkr, "resolve_repo_key", lambda full, provider="": ("gitcode:o/r", []))
    monkeypatch.setattr(mgmt_db, "resolve_managed_repo_key", lambda o, r: "gitcode:o/r")
    monkeypatch.setattr(mgmt_db, "managed_repo_exists", lambda rk: True)
    monkeypatch.setattr(mgmt_db, "get_webhook_url", lambda: "https://grape.example.com")
    monkeypatch.setattr(mgmt_db, "_rebuild_webhook_url_for_provider",
                        lambda url, prov: url + "/webhook/" + prov)
    monkeypatch.setattr(mgmt_db, "set_host_status", lambda *a, **kw: None)
    monkeypatch.setattr(mgmt_db, "upsert_host_status", lambda *a, **kw: None)
    monkeypatch.setattr(mgmt_db, "add_managed_repo",
                        lambda *a, **kw: added.append((a, kw)))
    monkeypatch.setattr(mgmt_db, "clear_managed_repo_webhook_secret",
                        lambda rk, **kw: cleared.append(rk) or clear_ok)
    monkeypatch.setattr(mgmt_db, "get_webhook_secret", lambda rk: stored_secret)
    monkeypatch.setattr(deps, "check_repo_access", lambda u, rk: None)
    monkeypatch.setattr(rm2, "get_hosting_provider_config", lambda p: cfg)
    monkeypatch.setattr(rm2, "bot_is_maintainer", lambda *a: True)
    # Issue #7632：repair 现在对「无托管人 / 未注册」的行要过认领闸门（上游 admin/owner 探测）。
    # 这些用例验的是 ping/重建/审计链路，与真实上游权限无关——同 test_repos_host_provider.py
    # 口径直接放行，避免探测把要测的分支挡掉。
    monkeypatch.setattr(repos_mod, "_claim_allowed", lambda user, repo_key: True)
    return added, cleared


def test_repair_host_ping_rebuild_failure_persists_new_state(monkeypatch):
    """复用 ping 不一致时统一走方言级自愈重建，新 hook_id/secret 落库自洽。"""
    cfg = _repair_cfg(dialect="github_web", find_id=88, created_id=777)
    added, _ = _patch_repair_host(monkeypatch, cfg=cfg, stored_secret="S-OLD")
    monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *a, **kw: "owner-token")
    import src.domains.mgmt.user.webhook_alignment as align_mod

    monkeypatch.setattr(align_mod, "probe_github_webhook_ping",
                        lambda *a, **kw: align_mod.PING_MISMATCH)
    out = repos_mod.repair_host(owner="o", repo="r", provider="github",
                                user={"id": "u1", "username": "alice"})
    assert out["status"] == "ok", out
    assert added, "重建后必须落库新 hook 状态"
    kwargs = added[-1][1]
    assert kwargs["webhook_id"] == 777, "库内 hook_id 必须指向新建的 hook"
    assert kwargs["webhook_secret"] and kwargs["webhook_secret"] != "S-OLD"


# （`test_alignment_scheduler_registered_in_three_entrypoints` 已由行为级
#  `test_mgmt_task_group_starts_and_stops_alignment_once` 取代：A8/CS7-08 收敛为
#  mgmt 任务组唯一登记，入口文件里不该再出现直接 start。）


def test_start_alignment_scheduler_creates_task():
    import asyncio

    async def _main():
        task = align.start_webhook_alignment_scheduler(interval=3600)
        assert task is not None and not task.done()
        await align.stop_webhook_alignment_scheduler()

    asyncio.run(_main())


def test_token_resolver_prefers_host_user_token(monkeypatch):
    """Required：host_user_id → 用户该平台令牌，避免 owner 模式仓整批 pending。"""
    import src.api.deps as deps
    import src.domains.mgmt.public as mgmt_public
    import src.domains.mgmt.user.db as mgmt_db

    monkeypatch.setattr(mgmt_db, "get_host_user_id", lambda rk: "u1")
    monkeypatch.setattr(mgmt_public, "get_grape_account_by_id",
                        lambda uid: {"username": "alice"})
    monkeypatch.setattr(deps, "get_user_token_for_repo",
                        lambda rk, u, user_id="": "admin-token")
    assert align._default_token_candidates("github:o/r")[0] == ("host_user", "admin-token")


def test_repair_host_owner_reuse_keeps_secret_and_skips_rebuild(monkeypatch):
    """行为级：hook 已存在且库有密钥时，repair 复用原密钥、不删不建（幂等）。"""
    removed = []
    cfg = _repair_cfg(dialect="github_web", find_id=91, created_id=999, removed=removed)
    added, _ = _patch_repair_host(monkeypatch, cfg=cfg, stored_secret="S-KEEP")
    import src.domains.mgmt.user.webhook_alignment as align_mod

    monkeypatch.setattr(align_mod, "probe_github_webhook_ping",
                        lambda *a, **kw: align_mod.PING_OK)
    out = repos_mod.repair_host(owner="o", repo="r", provider="github",
                                user={"id": "u1", "username": "alice"})
    assert out["status"] == "ok", out
    assert removed == [], "复用不得删旧 hook"
    assert added and added[-1][1]["webhook_secret"] == "S-KEEP"
    assert added[-1][1]["webhook_id"] == 91

# ===========================================================================
# 复审收口：owner 模式写 bot token 不得动 webhook 三件套（Issue #5374）
# ===========================================================================

class _FakeProvider:
    def __init__(self, tok_col, wt_col):
        self._tok, self._wt = tok_col, wt_col

    def token_storage_field(self):
        return self._tok

    def webhook_token_field(self):
        return self._wt


class _RecCursor:
    def __init__(self, sink):
        self.sink = sink

    def execute(self, sql, params=None):
        self.sink.append((str(sql), params))
        return self

    def fetchone(self):
        return None

    def fetchall(self):
        return []


class _RecDb:
    def __init__(self, sink):
        self.sink = sink
        self.commits = 0

    def cursor(self):
        return _RecCursor(self.sink)

    def commit(self):
        self.commits += 1


def _patch_bot_token_io(monkeypatch, provider, tok_col, wt_col):
    import src.domains.mgmt.vcs as vcs_mod
    import src.domains.mgmt.user.db as mgmt_db
    import src.domains.mgmt.user.repo_manager as rm_mod

    sql, creds = [], []
    monkeypatch.setattr(vcs_mod, "create_provider",
                        lambda p: _FakeProvider(tok_col, wt_col))
    monkeypatch.setattr(mgmt_db, "_mg_db", _RecDb(sql))
    monkeypatch.setattr(mgmt_db, "_encrypt_repo_secret", lambda v: v)
    monkeypatch.setattr(mgmt_db, "_upsert_repo_credential",
                        lambda c, rk, ct, v: creds.append((rk, ct, v)))
    monkeypatch.setattr(rm_mod, "get_hosting_provider_config", lambda p: {
        "webhook_dialect": "github_web" if p == "github" else "v5",
        "bot_token": "global-bot",
    })
    return sql, creds


def test_owner_mode_bot_token_write_keeps_webhook_credentials(monkeypatch):
    """GitHub（owner 模式）：写 bot token 只写 bot 列，不碰 webhook token/secret/id。"""
    sql, creds = _patch_bot_token_io(monkeypatch, "github", "bot_github_token",
                                     "github_webhook_token")
    import src.domains.mgmt.user.db as mgmt_db
    mgmt_db._update_repo_bot_token("github:o/r", "new-bot", "github",
                                  webhook_token="new-bot", webhook_id="77")
    assert len(sql) == 1, f"owner 模式只应有一条 UPDATE，实际 {sql}"
    text, params = sql[0]
    assert "bot_github_token" in text and "new-bot" in params
    assert "webhook_secret=''" not in text, "owner 模式不得清 webhook_secret（secret 优先读会退化）"
    assert "github_webhook_token" in text and "webhook_id" in text, "存量列写口径保持"
    assert sorted(c[1] for c in creds) == ["bot", "webhook"]


def test_path_a_bot_token_write_still_rebuilds_webhook_semantics(monkeypatch):
    """路径 A（gitcode）：保持存量语义——写 webhook token 列 + 清 secret + 写 hook id。"""
    sql, creds = _patch_bot_token_io(monkeypatch, "gitcode", "bot_gitcode_token",
                                     "gitcode_webhook_token")
    import src.domains.mgmt.user.db as mgmt_db
    mgmt_db._update_repo_bot_token("gitcode:o/r", "new-bot", "gitcode",
                                  webhook_token="new-bot", webhook_id="77")
    text, _ = sql[0]
    assert "webhook_secret=''" in text and "gitcode_webhook_token" in text
    assert "webhook_id" in text
    assert sorted(c[1] for c in creds) == ["bot", "webhook"]


def test_gitcode_write_still_clears_secret_even_without_global_bot(monkeypatch):
    """对照组：gitcode 即使当前是路径 B（无全局 bot token），写 bot token 仍要清 secret。

    owner 判定只认 `github_web` 方言；若把它写成 `owner_webhook_mode(...)`，路径 B 的
    gitcode 也会被判 owner → secret 不清 → 重建后的 hook 用 bot token 验签、库里仍按
    旧 secret 读 → 403。
    """
    import src.domains.mgmt.user.db as mgmt_db
    import src.domains.mgmt.user.repo_manager as rm_mod

    sql, creds = _patch_bot_token_io(monkeypatch, "gitcode", "bot_gitcode_token",
                                     "gitcode_webhook_token")
    monkeypatch.setattr(rm_mod, "get_hosting_provider_config",
                        lambda p: {"webhook_dialect": "v5", "bot_token": ""})
    mgmt_db._update_repo_bot_token("gitcode:o/r", "new-bot", "gitcode",
                                  webhook_token="new-bot", webhook_id="77")
    assert "webhook_secret=''" in sql[0][0]


class _SelectCursor(_RecCursor):
    def __init__(self, sink, row):
        super().__init__(sink)
        self._row = row

    def fetchone(self):
        return self._row


def test_set_managed_repo_webhook_secret_verifies_by_readback(monkeypatch):
    """回写后必须回读确认；写进去的不是目标值要返回 False（否则上游/库仍不一致）。"""
    import src.domains.mgmt.user.db as mgmt_db

    sql = []
    db = _RecDb(sql)
    db.cursor = lambda: _SelectCursor(sql, ("S-ok",))
    monkeypatch.setattr(mgmt_db, "_mg_db", db)
    assert mgmt_db.set_managed_repo_webhook_secret("github:o/r", "S-ok") is True
    assert any("UPDATE managed_repos SET webhook_secret" in t for t, _ in sql)
    assert any("SELECT webhook_secret" in t for t, _ in sql)

    db2 = _RecDb([])
    db2.cursor = lambda: _SelectCursor([], ("other",))
    monkeypatch.setattr(mgmt_db, "_mg_db", db2)
    assert mgmt_db.set_managed_repo_webhook_secret("github:o/r", "S-ok") is False


def test_rebuild_managed_webhook_clears_state_when_create_fails(monkeypatch):
    import src.domains.mgmt.user.db as mgmt_db
    import src.domains.mgmt.user.repo_manager as rm_mod

    state, added = [], []
    cfg = {
        "webhook_dialect": "github_web",
        "bot_token": "global-bot",
        "remove_webhook": lambda tok, o, r, i: True,
        "setup_webhook": lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("403")),
        "setup_webhook_kwargs": lambda secret, tok, owner: {"webhook_secret": secret},
    }
    monkeypatch.setattr(rm_mod, "get_hosting_provider_config", lambda p: cfg)
    monkeypatch.setattr(mgmt_db, "_get_managed_webhook_id", lambda rk: 9)
    monkeypatch.setattr(mgmt_db, "clear_managed_webhook_state",
                        lambda rk: state.append(rk) or True)
    monkeypatch.setattr(mgmt_db, "add_managed_repo", lambda *a, **kw: added.append(kw))
    monkeypatch.setattr(mgmt_db, "_rebuild_webhook_url_for_provider", lambda u, p: u)
    with pytest.raises(RuntimeError):
        align.rebuild_managed_webhook("github:o/r", token_resolver=lambda rk: "tok",
                                      webhook_url="https://grape.example.com")
    assert state == [], (
        "删旧后建新失败不得据本地推断清 webhook_id/secret——上游可能仍有同 URL hook，"
        "凭据去留只能由失败后的上游对账决定")
    assert added == [], "失败时不得写新密钥"


class TestPingRetry:
    """复审 R1：轮询要等「本次探测」的 ping 投递，不能拿窗口内历史投递交差。"""

    def _scripted(self, monkeypatch, responses):
        seq = list(responses)
        calls = []

        def _req(method, url, token="", body=None):
            if method == "POST":
                return None
            calls.append(url)
            return _materialize(seq.pop(0) if len(seq) > 1 else seq[0])

        import src.domains.mgmt.user.repo_manager as rm_mod
        monkeypatch.setattr(rm_mod, "_github_req", _req)
        return calls

    def test_retries_until_fresh_ping_delivery(self, monkeypatch):
        calls = self._scripted(monkeypatch, [
            [{"event": "issues", "status_code": 403}, _ping_delivery(200, fresh=False)],
            [_ping_delivery(200)],
        ])
        out = align.probe_github_webhook_ping("tok", "o", "r", 7,
                                              sleep=lambda s: None)
        assert out == align.PING_OK and len(calls) == 2, "首次只读到历史投递时必须再轮询一次"

    def test_fresh_non_2xx_is_mismatch_without_extra_polls(self, monkeypatch):
        calls = self._scripted(monkeypatch, [[_ping_delivery(403)]])
        out = align.probe_github_webhook_ping("tok", "o", "r", 7, attempts=3,
                                              sleep=lambda s: None)
        assert out == align.PING_MISMATCH and len(calls) == 1

    def test_no_fresh_delivery_after_attempts_is_unavailable(self, monkeypatch):
        calls = self._scripted(monkeypatch, [[_ping_delivery(200, fresh=False)]])
        out = align.probe_github_webhook_ping("tok", "o", "r", 7, attempts=3,
                                              sleep=lambda s: None)
        assert out == align.PING_UNAVAILABLE and len(calls) == 3


def test_repair_host_ping_unavailable_keeps_hook(monkeypatch):
    """repair 判据不可用：保留 hook、不重建，不返回「修复失败」。"""
    removed = []
    cfg = _repair_cfg(dialect="github_web", find_id=92, created_id=998, removed=removed)
    added, status = _patch_repair_host(monkeypatch, cfg=cfg, stored_secret="S-KEEP")
    import src.domains.mgmt.user.webhook_alignment as align_mod

    monkeypatch.setattr(align_mod, "probe_github_webhook_ping",
                        lambda *a, **kw: align_mod.PING_UNAVAILABLE)
    out = repos_mod.repair_host(owner="o", repo="r", provider="github",
                                user={"id": "u1", "username": "alice"})
    assert out["status"] == "ok", out
    assert removed == [], "不可用不得删健康 hook"


def test_owner_rows_include_pending_without_hook_id(monkeypatch):
    """CS3-08：删旧成功/建新失败的仓（hook_id=0 + pending）下一轮仍须被对齐选中。"""
    seen_sql = []

    def _fake_scan(sql, params=(), page_size=200):
        seen_sql.append(sql)
        # (repo_key, webhook_id, host_status) —— host_status=pending 仍须被纳入（队尾重试）
        return [("github:o/r", 0, "webhook_pending")]

    import src.domains.mgmt.user.repo_manager as rm_mod
    monkeypatch.setattr(align, "_paged_scan", _fake_scan)
    monkeypatch.setattr(rm_mod, "get_hosting_provider_config",
                        lambda p: {"webhook_dialect": "github_web", "bot_token": "g"})
    rows = align._owner_mode_rows()
    assert "host_status" in seen_sql[0], "筛选必须包含 pending 行"
    assert rows and int(rows[0]["hook_id"]) == 0


def test_rc_webhook_candidate_is_decrypted(monkeypatch):
    """N3/F2：rc webhook 行是 N3 密文，候选必须先解密再当令牌。"""
    from src.domains.insight import public as insight_public
    import src.domains.mgmt.user.db as mgmt_db

    monkeypatch.setattr(mgmt_db, "get_host_user_id", lambda rk: 0)
    monkeypatch.setattr(mgmt_db, "get_platform_webhook_token", lambda rk: "")
    monkeypatch.setattr(mgmt_db, "get_repo_bot_token_no_global", lambda rk: "")
    monkeypatch.setattr(insight_public, "repo_credential_value",
                        lambda rk, ct: "enc:v1:nonce:cipher")
    monkeypatch.setattr(mgmt_db, "_decrypt_repo_secret", lambda v: "plain-admin-token")
    import src.domains.mgmt.user.repo_manager as rm_mod
    monkeypatch.setattr(rm_mod, "get_hosting_provider_config", lambda p: {})
    cands = align._default_token_candidates("github:o/r")
    assert ("repo_credential", "plain-admin-token") in cands


def test_alignment_scans_do_not_fetchall_under_lock():
    """A7 门禁：两个扫描函数不得在 db_lock 内 fetchall（分页 fetchone）。"""
    import inspect

    for fn in (align._owner_mode_rows, align.clear_path_a_stale_secrets):
        src = inspect.getsource(fn)
        assert "fetchall" not in src, f"{fn.__name__} 仍持锁 fetchall"


# ===========================================================================
# S5：C3 审计留痕（删旧重建 / 重建失败 / 密钥写入与清空）
# ===========================================================================

def _capture_audit(monkeypatch):
    """替身捕获 `log_audit`（被测代码在调用期 import，patch 源模块即可）。"""
    import src.domains.mgmt.auth.audit as audit_mod

    rows = []

    def fake(event_type, user_id=0, operator_id=0, ip="", detail=None):
        rows.append({"event_type": event_type, "user_id": user_id,
                     "operator_id": operator_id, "detail": detail})

    monkeypatch.setattr(audit_mod, "log_audit", fake)
    return rows


def test_rebuild_branch_writes_one_audit_row_without_secret(monkeypatch):
    """删旧重建必须在 mgmt 审计链留一行，且 detail 不含新密钥值。"""
    rows = _capture_audit(monkeypatch)
    cfg = {"remove_webhook": lambda *a: True}
    out = rm.resolve_webhook_reuse(cfg, "github:owner/repo", 88, True,
                                   stored_secret="", remove_args=_REMOVE_ARGS)
    assert out["action"] == rm.WEBHOOK_REUSE_REBUILD
    assert len(rows) == 1, f"删除上游 hook 必须且只能留一行审计：{rows}"
    row = rows[0]
    assert row["event_type"] == "webhook.rebuild"
    assert row["detail"]["repo_key"] == "github:owner/repo"
    assert row["detail"]["provider"] == "github"
    assert row["detail"]["hook_id"] == 88
    assert row["detail"]["action"] == "rebuild"
    assert row["detail"]["reason"] == "stored_secret_missing"
    assert out["secret"] not in repr(row), "审计 detail 不得包含密钥值"


def test_rebuild_audit_carries_actor(monkeypatch):
    """托管入口把自己的操作者传下去（后台任务可留空），审计要能回答「谁换的」。"""
    rows = _capture_audit(monkeypatch)
    cfg = {"remove_webhook": lambda *a: True}
    rm.resolve_webhook_reuse(cfg, "github:o/r", 9, True, stored_secret="",
                             remove_args=_REMOVE_ARGS, actor_user_id="u-1")
    # CS2-04：user_id 是「被操作的用户」——webhook 操作对象是仓库，故恒 0，只写 operator_id
    assert rows and rows[0]["user_id"] == 0 and rows[0]["operator_id"] == "u-1"


def test_rebuild_failure_branch_writes_error_audit_row(monkeypatch):
    """删旧失败是 loud fail —— 必须留 error 行（否则生产侧只有滚动日志）。"""
    rows = _capture_audit(monkeypatch)

    def _boom(*a):
        raise RuntimeError("upstream 500")

    cfg = {"remove_webhook": _boom}
    out = rm.resolve_webhook_reuse(cfg, "gitcode:owner/repo", 5, False,
                                   stored_secret="", remove_args=_REMOVE_ARGS)
    assert out["action"] == rm.WEBHOOK_REUSE_ERROR
    assert len(rows) == 1
    assert rows[0]["event_type"] == "webhook.rebuild"
    assert rows[0]["detail"]["action"] == "error"
    assert rows[0]["detail"]["reason"] == "remove_failed"
    assert rows[0]["detail"]["provider"] == "gitcode"


def test_reuse_branch_writes_no_audit_row(monkeypatch):
    """纯复用不动上游对象，不刷审计（否则日常重托管会把审计链淹掉）。"""
    rows = _capture_audit(monkeypatch)
    cfg = {"remove_webhook": lambda *a: True}
    rm.resolve_webhook_reuse(cfg, "github:o/r", 3, True,
                             stored_secret="S", remove_args=_REMOVE_ARGS)
    assert rows == []


def test_create_branch_writes_create_audit_row(monkeypatch):
    """create 会真的在上游建 hook（写操作）——必须留痕，否则「哪次托管建的」无行可查。"""
    rows = _capture_audit(monkeypatch)
    cfg = {"remove_webhook": lambda *a: True}
    out = rm.resolve_webhook_reuse(cfg, "github:o/r", None, True,
                                   stored_secret="S", remove_args=_REMOVE_ARGS,
                                   actor_user_id="u-3")
    assert out["action"] == rm.WEBHOOK_REUSE_CREATE
    assert len(rows) == 1, f"create 必须留一行审计：{rows}"
    assert rows[0]["event_type"] == "webhook.rebuild"
    assert rows[0]["operator_id"] == "u-3"
    assert rows[0]["detail"]["action"] == "create"
    assert rows[0]["detail"]["hook_id"] == 0
    assert out["secret"] not in repr(rows), "审计 detail 不得包含密钥值"


def test_clear_webhook_secret_writes_stale_clear_audit(monkeypatch):
    """路径 A 清理 stale secret 是写操作，必须留痕（detail 不含值）。"""
    import src.domains.mgmt.user.db as mgmt_db

    rows = _capture_audit(monkeypatch)
    db = _RecDb([])
    db.cursor = lambda: _SelectCursor([], ("S-stale",))
    monkeypatch.setattr(mgmt_db, "_mg_db", db)
    assert mgmt_db.clear_managed_repo_webhook_secret("gitcode:o/r",
                                                     actor_user_id="u-7") is True
    assert len(rows) == 1
    assert rows[0]["event_type"] == "webhook.stale_clear"
    assert rows[0]["user_id"] == 0 and rows[0]["operator_id"] == "u-7"
    assert rows[0]["detail"] == {"repo_key": "gitcode:o/r", "provider": "gitcode",
                                 "action": "secret_cleared", "result": "ok"}


def test_set_webhook_secret_write_result_is_audited(monkeypatch):
    """回读不一致（False）与成功（True）都要各留一行，result 可区分。"""
    import src.domains.mgmt.user.db as mgmt_db

    rows = _capture_audit(monkeypatch)
    ok_db = _RecDb([])
    ok_db.cursor = lambda: _SelectCursor([], ("S-ok",))
    monkeypatch.setattr(mgmt_db, "_mg_db", ok_db)
    assert mgmt_db.set_managed_repo_webhook_secret("github:o/r", "S-ok") is True
    assert [r["detail"]["result"] for r in rows] == ["ok"]
    assert "S-ok" not in repr(rows), "审计 detail 不得包含密钥值"

    bad_db = _RecDb([])
    bad_db.cursor = lambda: _SelectCursor([], ("other",))
    monkeypatch.setattr(mgmt_db, "_mg_db", bad_db)
    assert mgmt_db.set_managed_repo_webhook_secret("github:o/r", "S-ok") is False
    assert [r["detail"]["result"] for r in rows] == ["ok", "failed"]
    assert rows[1]["detail"]["action"] == "secret_written"


def test_webhook_audit_event_types_are_registered():
    """event_type 未登记时 log_audit 只打 warning 就丢弃——名字必须进白名单。"""
    from src.domains.mgmt.auth.audit import EVENT_TYPES

    assert "webhook.rebuild" in EVENT_TYPES
    assert "webhook.stale_clear" in EVENT_TYPES


def test_add_managed_repo_audits_secret_change_only(monkeypatch):
    """常规托管写入走 `add_managed_repo`（CS8-05）：值变了必须留痕，同值复用不刷链。"""
    import src.domains.mgmt.user.db as mgmt_db

    _row = ("", "S-OLD", "", "", "", 0, "", "")   # + webhook_id / dev_scene / bot_username
    rows = _capture_audit(monkeypatch)
    db = _RecDb([])
    db.cursor = lambda: _SelectCursor([], _row)
    monkeypatch.setattr(mgmt_db, "_mg_db", db)

    mgmt_db.add_managed_repo("github:o/r", "o", "r", webhook_id=7,
                             webhook_secret="S-NEW")
    assert len(rows) == 1, f"密钥变更必须留一行审计：{rows}"
    assert rows[0]["event_type"] == "webhook.rebuild"
    assert rows[0]["detail"]["action"] == "secret_written"
    assert "S-NEW" not in repr(rows) and "S-OLD" not in repr(rows)

    rows.clear()
    mgmt_db.add_managed_repo("github:o/r", "o", "r", webhook_id=7,
                             webhook_secret="S-OLD")
    assert rows == [], "复用同值不得再落审计行（否则每次重托管都刷一条）"

    rows.clear()
    mgmt_db.add_managed_repo("github:o/r", "o", "r", webhook_id=7)
    assert rows == [], "不传密钥（保留已存值）不得落行"


def test_add_managed_repo_audits_secret_clear(monkeypatch):
    """路径 A 清密钥（值从有到无）也是写操作，要留 action=secret_cleared。"""
    import src.domains.mgmt.user.db as mgmt_db

    rows = _capture_audit(monkeypatch)
    db = _RecDb([])
    db.cursor = lambda: _SelectCursor([], ("S-OLD",))
    monkeypatch.setattr(mgmt_db, "_mg_db", db)
    mgmt_db.clear_managed_repo_webhook_secret("github:o/r")
    actions = [r["detail"]["action"] for r in rows]
    assert "secret_cleared" in actions


def _consistent_cfg(*, fail_create=False):
    def _remove(tok, o, r, hid):
        return True

    def _setup(tok, o, r, url, **kw):
        if fail_create:
            raise RuntimeError("github 500")
        return 999

    return {"remove_webhook": _remove, "setup_webhook": _setup,
            "setup_webhook_kwargs": lambda secret, tok, owner: {"webhook_secret": secret}}


def test_self_heal_rebuild_writes_audit_row(monkeypatch):
    """架构守护 F1（Critical）：复用自愈的删旧重建与 resolve 分支同口径留痕。"""
    rows = _capture_audit(monkeypatch)
    ok = rm.ensure_github_hook_consistent(
        _consistent_cfg(), "o", "r", "https://x", 7, "S", "tok",
        ping_probe=lambda *a: "mismatch",
        repo_key="github:o/r", actor_user_id="u-9")
    assert ok["action"] == "rebuilt" and ok["hook_id"] == 999
    assert len(rows) == 1, f"自愈重建必须留一行审计：{rows}"
    row = rows[0]
    assert row["event_type"] == "webhook.rebuild"
    assert row["operator_id"] == "u-9"
    assert row["detail"] == {"repo_key": "github:o/r", "provider": "github",
                            "hook_id": 7, "action": "rebuild",
                            "reason": "self_heal_ping_mismatch", "new_hook_id": 999}
    assert ok["secret"] not in repr(row), "审计 detail 不得包含新密钥值"


def test_self_heal_rebuild_failure_writes_error_audit_row(monkeypatch):
    rows = _capture_audit(monkeypatch)
    out = rm.ensure_github_hook_consistent(
        _consistent_cfg(fail_create=True), "o", "r", "https://x", 7, "S", "tok",
        ping_probe=lambda *a: "mismatch", repo_key="github:o/r")
    assert out["action"] == "error"
    assert len(rows) == 1
    assert rows[0]["detail"]["action"] == "error"
    assert rows[0]["detail"]["reason"] == "self_heal_rebuild_failed"


def test_self_heal_healthy_and_unknown_write_no_audit_row(monkeypatch):
    """探测通过 / 不可用都不动上游对象，不得落行。"""
    rows = _capture_audit(monkeypatch)
    rm.ensure_github_hook_consistent(_consistent_cfg(), "o", "r", "https://x", 7, "S", "tok",
                                     ping_probe=lambda *a: "ok", repo_key="github:o/r")
    rm.ensure_github_hook_consistent(_consistent_cfg(), "o", "r", "https://x", 7, "S", "tok",
                                     ping_probe=lambda *a: "unavailable", repo_key="github:o/r")
    assert rows == []


def test_repair_host_ping_rebuild_writes_audit_row(monkeypatch):
    """repair_host 的 ping 强制重建同样要留痕（架构守护 F1 的另一条路径）。"""
    cfg = _repair_cfg(dialect="github_web", find_id=88, created_id=777)
    added, _ = _patch_repair_host(monkeypatch, cfg=cfg, stored_secret="S-OLD")
    rows = _capture_audit(monkeypatch)
    import src.domains.mgmt.user.webhook_alignment as align_mod

    monkeypatch.setattr(align_mod, "probe_github_webhook_ping",
                        lambda *a, **kw: align_mod.PING_MISMATCH)
    monkeypatch.setattr(repos_mod, "get_user_token_for", lambda *a, **kw: "owner-token")
    repos_mod.repair_host(owner="o", repo="r", provider="github",
                          user={"id": "u1", "username": "alice"})
    rebuild_rows = [r for r in rows if r["detail"].get("action") == "rebuild"]
    assert rebuild_rows, f"ping 强制重建必须留痕：{rows}"
    assert rebuild_rows[0]["detail"]["reason"] == "self_heal_ping_mismatch"
    assert rebuild_rows[0]["detail"]["hook_id"] == 88
    assert rebuild_rows[0]["operator_id"] == "u1"
    # 统一自愈重建由 ensure_github_hook_consistent 在新 hook 建成功后直接返回，
    # rebuild 行带 new_hook_id；入口不再二次建 hook。
    assert rebuild_rows[0]["detail"].get("new_hook_id") == 777
    assert added, "重建后仍要落库新 hook 状态"


def test_token_candidate_skips_undecryptable_rc(monkeypatch, caplog):
    """F1（架构守护 Critical）：rc 解不开时不得把密文当令牌上送（fail-open → 401）。

    口径与 `get_platform_webhook_token` 一致：解不开 = 该候选不可用，跳过 + 告警。
    """
    import src.domains.insight.public as insight_public
    import src.domains.mgmt.user.db as mgmt_db

    bad = "deadkid:AAAAAAAAAAAAAAAA:AAAAAAAAAAAAAAAA"
    monkeypatch.setattr(insight_public, "repo_credential_value",
                        lambda rk, ct: bad)
    monkeypatch.setattr(mgmt_db, "get_platform_webhook_token", lambda rk: "")
    monkeypatch.setattr(mgmt_db, "get_repo_bot_token_no_global", lambda rk: "")

    def _boom(raw):
        raise ValueError("UnknownKeyError: deadkid")

    monkeypatch.setattr(mgmt_db, "_decrypt_repo_secret", _boom)

    with caplog.at_level("WARNING"):
        cands = align._default_token_candidates("github:o/r")

    values = [c for _src, c in cands]
    assert bad not in values, f"密文绝不能进候选令牌链：{cands}"
    assert bad not in caplog.text, "告警不得包含密文值"


def test_repair_host_resolve_rebuild_audits_after_rebuild(monkeypatch):
    """CS2-04：path A 库内无密钥（旧 hook 仍是 token 当密码）→ resolve 判 rebuild，
    入口随后建新 hook。

    留痕必须写 `repair_host:after_rebuild`；这条路径此前只在 ping 重建分支置位，
    走 resolve 重建时会误写 `no_existing_hook`。
    """
    cfg = _repair_cfg(dialect="gitee_v5", find_id=61, created_id=702)
    added, _ = _patch_repair_host(monkeypatch, cfg=cfg, stored_secret="")
    rows = _capture_audit(monkeypatch)

    repos_mod.repair_host(owner="o", repo="r", provider="gitee",
                          user={"id": "u2", "username": "bob"})
    create_rows = [r for r in rows if r["detail"].get("action") == "create"]
    assert create_rows, f"建 hook 必须有 create 留痕：{rows}"
    assert create_rows[-1]["detail"]["reason"] == "repair_host:after_rebuild", create_rows[-1]
    assert added, "重建后仍要落库新 hook 状态"


def test_reconcile_failure_writes_cooldown():
    """架构守护 F3：重建失败也写冷却，否则持续失败的仓每小时放大 4 轮候选链。"""
    align._save_cooldowns({})
    calls = []

    def _boom(rk):
        calls.append(rk)
        raise RuntimeError("403")

    kwargs = dict(rejects_provider=lambda: [{"repo_key": "github:o/r", "reason": "mismatch"}],
                  rebuild=_boom, managed_only=False)
    first = align.reconcile_signature_rejects(now=5000.0, **kwargs)
    assert first["failed"] == 1 and calls == ["github:o/r"]
    second = align.reconcile_signature_rejects(now=5000.0 + 60, **kwargs)
    assert second["cooled"] == 1 and calls == ["github:o/r"], "失败仓在冷却窗口内不得重试"
    third = align.reconcile_signature_rejects(now=5000.0 + align.COOLDOWN_SEC + 1, **kwargs)
    assert third["failed"] == 1 and len(calls) == 2, "冷却结束后允许再试一次"


# ===========================================================================
# S6：A13 Traces —— 新增后台周期与上游调用必须产生 span
# ===========================================================================

def _capture_spans(monkeypatch):
    """捕获 span 名（OTel 未启用时 `feature_span`/`external_call_span` 是空上下文，
    这里换成记录器，只验「接不接线」，不验后端导出）。"""
    import src.kernel.otel as otel

    rec = []

    class _Ctx:
        def __init__(self, name):
            self.name = name

        def __enter__(self):
            rec.append(self.name)
            return None

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(otel, "feature_span",
                        lambda name, attrs=None: _Ctx(name))
    monkeypatch.setattr(otel, "external_call_span",
                        lambda kind, target, attrs=None: _Ctx(f"ext:{kind} {target}"))
    return rec


def test_alignment_cycle_span_wired(monkeypatch):
    rec = _capture_spans(monkeypatch)
    monkeypatch.setattr(align, "align_webhook_secrets", lambda **kw: {})
    monkeypatch.setattr(align, "clear_path_a_stale_secrets", lambda **kw: {})
    monkeypatch.setattr(align, "reconcile_signature_rejects", lambda **kw: {})
    align.run_webhook_alignment_once(apply=True)
    assert rec == ["webhook.alignment.cycle"], "整轮周期必须有 span（否则 Tempo 上不知跑没跑）"
    rec.clear()
    align.run_webhook_alignment_once(apply=False)
    assert rec == ["webhook.alignment.cycle"]


def test_align_repo_span_wired(monkeypatch):
    rec = _capture_spans(monkeypatch)
    cfg, added, status, cleared, calls, token, _state = _patch_alignment_io(monkeypatch)
    rows = [{"repo_key": "github:o/good", "provider": "github", "owner": "o",
             "repo": "good", "hook_id": 55, "cfg": cfg}]
    align.align_webhook_secrets(rows_provider=lambda: rows,
                                token_resolver=lambda rk: token)
    assert "webhook.alignment.repo" in rec, "逐仓 span 才能回答「这轮跑到哪个仓」"


def test_reconcile_repo_span_wired(monkeypatch):
    rec = _capture_spans(monkeypatch)
    align._save_cooldowns({})
    align.reconcile_signature_rejects(
        rejects_provider=lambda: [{"repo_key": "github:o/r", "reason": "mismatch"}],
        rebuild=lambda rk: {"webhook_id": 1}, managed_only=False)
    assert "webhook.reconcile.repo" in rec


def test_github_http_call_emits_client_span(monkeypatch):
    """ping / deliveries / hooks 全走 `_github_req`：唯一入口插一次 span 即全覆盖。"""
    import urllib.request as _ur

    rec = _capture_spans(monkeypatch)

    class _Resp:
        status = 200
        headers = {}

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(_ur, "urlopen", lambda req, timeout=None: _Resp())
    monkeypatch.setattr(rm, "upstream_timeout_seconds", lambda: 1.0)
    data, _headers = rm._github_req_with_headers(
        "POST", "https://api.github.com/repos/o/r/hooks/7/pings", "S-token")
    assert data == {"ok": True}
    assert rec and rec[0] == "ext:vcs api.github.com/repos/o/r/hooks/7/pings"
    assert "S-token" not in rec[0], "span 里不得出现令牌"


def test_clear_primitive_skips_audit_when_nothing_changed(monkeypatch):
    """CS8-05：写前就没密钥（无该行 / 本来就是空串）不得写 `secret_cleared` 假事件。

    判据用「写前读到的值」而不是 rowcount —— SQLite=匹配行数 / MySQL=实际改变行数，
    同值重写两边结论相反，跨方言同义只能靠先读。
    """
    import src.domains.mgmt.user.db as mgmt_db

    rows = _capture_audit(monkeypatch)
    for before in (("",), None):     # 空串 / 无该行
        db = _RecDb([])
        db.cursor = lambda before=before: _SelectCursor([], before)
        monkeypatch.setattr(mgmt_db, "_mg_db", db)
        assert mgmt_db.clear_managed_repo_webhook_secret("gitcode:o/r") is True
    assert rows == [], f"未发生值变化时不得落审计：{rows}"


def test_add_managed_repo_audits_outside_db_lock(monkeypatch):
    """CS7-02：审计写库（自己还要拿锁 + 算哈希链 + 重试）必须在 `db_lock` 之外。

    判据不是「commit 之后」——旧实现也是先 commit 再审计，只是整段都在临界区内。
    这里包一层计数锁：审计被调用时 `db.py` 的临界区深度必须为 0。
    """
    import src.domains.mgmt.user.db as mgmt_db
    import src.domains.mgmt.auth.audit as audit_mod

    depth = {"now": 0, "at_audit": None}

    class _CountingLock:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            depth["now"] += 1
            return self._inner.__enter__()

        def __exit__(self, *a):
            depth["now"] -= 1
            return self._inner.__exit__(*a)

        def acquire(self, *a, **kw):
            depth["now"] += 1
            return self._inner.acquire(*a, **kw)

        def release(self):
            depth["now"] -= 1
            return self._inner.release()

    real_lock = mgmt_db.db_lock
    db = _RecDb([])
    db.cursor = lambda: _SelectCursor([], ("", "S-OLD", "", "", "", 0, "", ""))
    monkeypatch.setattr(mgmt_db, "_mg_db", db)
    monkeypatch.setattr(mgmt_db, "db_lock", _CountingLock(real_lock))

    def _audit(event_type, user_id=0, operator_id=0, ip="", detail=None):
        depth["at_audit"] = depth["now"]

    monkeypatch.setattr(audit_mod, "log_audit", _audit)
    mgmt_db.add_managed_repo("github:o/r", "o", "r", webhook_id=1, webhook_secret="S-NEW")
    assert depth["at_audit"] == 0, f"审计仍在 db_lock 内（深度={depth['at_audit']}）"


def test_delivery_time_normalises_naive_timestamp():
    """CS3-08：无偏移的 `delivered_at` 不能与 aware 的探测时刻比较（否则 TypeError）。"""
    from datetime import timezone

    dt = align._delivery_time({"delivered_at": "2026-12-04T05:00:00"})
    assert dt is not None and dt.tzinfo == timezone.utc
    assert align._delivery_time({"delivered_at": "2026-12-04T05:00:00Z"}).tzinfo is not None
    assert align._delivery_time({"delivered_at": "not-a-time"}) is None


def test_hook_created_helper_writes_create_row(monkeypatch):
    """CS8-05：首建 hook 的入口留痕（action=create，reason 带入口名，不含密钥）。"""
    rows = _capture_audit(monkeypatch)
    repos_mod._audit_hook_created("github:o/r", "github", 41, "u-5",
                                  entry="host_repo")
    assert len(rows) == 1
    assert rows[0]["detail"] == {"repo_key": "github:o/r", "provider": "github",
                                 "hook_id": 41, "action": "create",
                                 "reason": "host_repo:no_existing_hook"}
    assert rows[0]["operator_id"] == "u-5" and rows[0]["user_id"] == 0


def test_reuse_error_raises_the_shared_502_contract(monkeypatch):
    """CS1-14（行为级）：复用判定失败与清理失败都抛同一份错误契约。

    此前 5 处各写一遍 502 体；改成对 seam 与构造器直接求值，改名/抽函数不会假红。
    """
    from fastapi import HTTPException

    marked = []
    monkeypatch.setattr(repos_mod, "resolve_webhook_reuse",
                        lambda *a, **kw: {"action": "error", "secret": "",
                                          "hook_id": 7, "reason": "remove_failed"})
    with pytest.raises(HTTPException) as exc:
        repos_mod._apply_webhook_reuse({"remove_webhook": lambda *a: True},
                                       "github:o/r", 7, True,
                                       mark=lambda *a: marked.append(a),
                                       entry="host_repo")
    detail = exc.value.detail
    assert exc.value.status_code == 502
    assert (detail["code"], detail["error_code"], detail["host_status"],
            detail["step"], detail["missing"]) == (
        502, "WEBHOOK_MISMATCH", "webhook_mismatch", "webhook_mismatch", ["webhook"])
    assert marked and marked[0][:2] == ("webhook_mismatch", "webhook_mismatch")

    clear_exc = repos_mod._secret_clear_failed_http()
    assert clear_exc.status_code == 502
    assert (clear_exc.detail["error_code"], clear_exc.detail["step"],
            clear_exc.detail["host_status"]) == (
        "WEBHOOK_SECRET_CLEAR_FAILED", "clear_webhook_secret", "webhook_mismatch")


def test_mgmt_task_group_starts_and_stops_alignment_once(monkeypatch):
    """A8/CS7-08（行为级）：调度器只由 mgmt 任务组启停一次。

    `start_webhook_alignment_scheduler` 非幂等（每次 create_task），此前 main /
    grape_server 的 lifespan 又各自 start 一次 → 每进程两条 15min 循环。这里驱动
    `start_mgmt_tasks` / `stop_mgmt_tasks`，断言回调恰好各一次。
    """
    import asyncio
    import types

    from src.api import server_tasks as st
    import src.domains.mgmt.user.webhook_alignment as wa

    calls = {"start": 0, "stop": 0}

    def _start(*a, **kw):
        calls["start"] += 1
        return object()

    async def _stop():
        calls["stop"] += 1

    monkeypatch.setattr(wa, "start_webhook_alignment_scheduler", _start)
    monkeypatch.setattr(wa, "stop_webhook_alignment_scheduler", _stop)

    async def _run():
        app = types.SimpleNamespace(state=types.SimpleNamespace())
        h = await st.start_mgmt_tasks(app)
        try:
            await st.stop_mgmt_tasks(app, h)
        finally:
            for _t in list(h.values()):
                if hasattr(_t, "cancel"):
                    _t.cancel()

    asyncio.run(_run())
    assert calls == {"start": 1, "stop": 1}, f"调度必须只启停一次：{calls}"


def test_global_swap_audits_hook_replacement(monkeypatch):
    """C3（架构守护 F1）：全局换发路径的删 hook / 建 hook / 写密钥必须留痕。"""
    import src.domains.mgmt.admin.config_store as cfg_store
    import src.domains.mgmt.auth.audit as audit_mod
    import src.domains.mgmt.user.db as mgmt_db
    import src.domains.insight.public as insight_public
    import src.domains.mgmt.vcs as vcs_mod
    import src.kernel.session_manager as sess

    rows = _capture_audit(monkeypatch)

    class _Vcs:
        def verify_token(self, tok):
            return {"login": "new-bot"}

        def add_collaborator(self, *a):
            return True

        def remove_webhook(self, tok, owner, repo, hook_id):
            return True

        def setup_webhook(self, tok, owner, repo, url, **kw):
            return 909

        def remove_collaborator(self, *a):
            return True

    class _Cur:
        description = [("repo_key",), ("bot_username",)]

        def execute(self, sql, params=None):
            return self

        def fetchall(self):
            return [("gitcode:o/r", "old-bot")]

        def fetchone(self):
            return None

    class _Db:
        def cursor(self):
            return _Cur()

        def commit(self):
            return None

    monkeypatch.setattr(vcs_mod, "create_provider", lambda p: _Vcs())
    monkeypatch.setattr(insight_public, "repo_bot_credential_pairs",
                        lambda: [("gitcode:o/r", "old-token")])
    monkeypatch.setattr(mgmt_db, "_decrypt_repo_secret", lambda v: v)
    monkeypatch.setattr(mgmt_db, "_encrypt_repo_secret", lambda v: v)
    monkeypatch.setattr(mgmt_db, "get_webhook_url", lambda: "https://x/hook")
    monkeypatch.setattr(mgmt_db, "_rebuild_webhook_url_for_provider",
                        lambda url, p: url + "/" + p)
    monkeypatch.setattr(mgmt_db, "_get_managed_webhook_id", lambda rk: 88)
    monkeypatch.setattr(insight_public, "upsert_repo_credentials", lambda *a, **kw: None)
    monkeypatch.setattr(sess, "db", _Db())
    monkeypatch.setattr(cfg_store, "_swap_webhook_secret", lambda p, t: (False, t))

    cfg_store.global_bot_token_swap("gitcode", "old-token", "new-token")
    swaps = [r for r in rows if r["event_type"] == "webhook.rebuild"]
    assert swaps, f"换发必须留痕：{rows}"
    assert swaps[0]["detail"]["action"] == "rebuild"
    assert swaps[0]["detail"]["reason"] == "replaced"
    assert swaps[0]["detail"]["hook_id"] == 909
    assert swaps[0]["detail"]["provider"] == "gitcode"
    assert "new-token" not in repr(rows), "审计 detail 不得包含令牌"

    # 删旧失败 → 必须留 error 行（此前只有一行 warning）
    rows.clear()

    class _VcsFail(_Vcs):
        def remove_webhook(self, *a):
            raise RuntimeError("403")

    monkeypatch.setattr(vcs_mod, "create_provider", lambda p: _VcsFail())
    cfg_store.global_bot_token_swap("gitcode", "old-token", "new-token")
    errs = [r for r in rows if r["detail"].get("action") == "error"]
    assert errs and errs[0]["detail"]["reason"] == "remove_failed"


def test_repair_host_first_create_writes_create_audit(monkeypatch):
    """CS8-05：入口首建 hook（无同 URL hook）必须落 action=create，不得只有「假 clear」。"""
    cfg = _repair_cfg(dialect="github_web", find_id=0, created_id=555)
    added, _cleared = _patch_repair_host(monkeypatch, cfg=cfg, stored_secret="")
    rows = _capture_audit(monkeypatch)
    out = repos_mod.repair_host(owner="o", repo="r", provider="github",
                                user={"id": "u1", "username": "alice"})
    assert out["status"] == "ok" and added
    creates = [r for r in rows if r["detail"].get("action") == "create"]
    assert creates, f"首建 hook 必须留痕：{rows}"
    assert creates[0]["detail"]["hook_id"] == 555
    assert creates[0]["detail"]["reason"] == "repair_host:no_existing_hook"
    assert creates[0]["operator_id"] == "u1"


# ===========================================================================
# CS3-08：全局换发的方言解析必须 fail-closed（不得回落 token 当 secret）
# ===========================================================================

def test_swap_webhook_secret_raises_instead_of_returning_token(monkeypatch):
    """判不出方言时抛 WebhookDialectUnresolved，绝不把 new_token 当 secret 返回。"""
    import src.domains.mgmt.admin.config_store as cfg_store
    import src.domains.mgmt.user.repo_manager as rm_mod

    def _boom(provider):
        raise ValueError("platform card missing")

    monkeypatch.setattr(rm_mod, "get_hosting_provider_config", _boom)
    with pytest.raises(cfg_store.WebhookDialectUnresolved) as ei:
        cfg_store._swap_webhook_secret("github", "new-token")
    assert "new-token" not in str(ei.value), f"异常信息不得含令牌：{ei.value}"


def test_global_swap_aborts_before_touching_hooks_when_dialect_unresolvable(monkeypatch):
    """CS3-08：方言解析失败 → 整条换发停手（零 hook 变更、零审计行）。

    旧行为会回落 `new_token` 当验签密钥：对 `github_web` 等于重建出「token 即密钥」
    的 hook 并写进库，正是本单要消除的形态。
    """
    import src.domains.mgmt.admin.config_store as cfg_store
    import src.domains.mgmt.user.db as mgmt_db
    import src.domains.mgmt.user.repo_manager as rm_mod
    import src.domains.mgmt.vcs as vcs_mod
    import src.domains.insight.public as insight_public
    import src.kernel.session_manager as sess

    calls: list[str] = []

    class _Vcs:
        def verify_token(self, tok):
            return {"login": "new-bot"}

        def add_collaborator(self, *a):
            calls.append("add_collaborator")
            return True

        def remove_webhook(self, *a):
            calls.append("remove_webhook")
            return True

        def setup_webhook(self, *a, **kw):
            calls.append("setup_webhook")
            return 909

        def remove_collaborator(self, *a):
            calls.append("remove_collaborator")
            return True

    class _Cur:
        description = [("repo_key",), ("bot_username",)]

        def execute(self, sql, params=None):
            return self

        def fetchall(self):
            return [("github:o/r", "old-bot")]

        def fetchone(self):
            return None

    class _Db:
        def cursor(self):
            return _Cur()

        def commit(self):
            return None

    rows = _capture_audit(monkeypatch)
    monkeypatch.setattr(vcs_mod, "create_provider", lambda p: _Vcs())
    monkeypatch.setattr(insight_public, "repo_bot_credential_pairs",
                        lambda: [("github:o/r", "old-token")])
    monkeypatch.setattr(mgmt_db, "_decrypt_repo_secret", lambda v: v)
    monkeypatch.setattr(mgmt_db, "get_webhook_url", lambda: "https://x/hook")
    monkeypatch.setattr(mgmt_db, "_rebuild_webhook_url_for_provider",
                        lambda url, p: url + "/" + p)
    monkeypatch.setattr(mgmt_db, "_get_managed_webhook_id", lambda rk: 88)
    monkeypatch.setattr(insight_public, "upsert_repo_credentials", lambda *a, **kw: None)
    monkeypatch.setattr(sess, "db", _Db())

    def _boom(provider):
        raise ValueError("platform card missing")

    monkeypatch.setattr(rm_mod, "get_hosting_provider_config", _boom)

    cfg_store.global_bot_token_swap("github", "old-token", "new-token")

    assert "remove_webhook" not in calls and "setup_webhook" not in calls, \
        f"方言判不出来时不得动上游 hook：{calls}"
    assert not rows, f"停手分支不得写审计行：{rows}"


# ===========================================================================
# CS4-22：双读分歧日志限频表按时间淘汰，不得整表 clear()
# ===========================================================================

def test_dual_read_throttle_evicts_oldest_and_keeps_others(monkeypatch):
    """超限时只淘汰最旧项：其它仓的 1h 抑制状态必须保留。"""
    import time as _time

    from src.domains.contracts.local import mgmt_local as ml

    monkeypatch.setattr(ml, "_DUAL_READ_LOG_MAX", 3)
    ml._DUAL_READ_LOG_AT.clear()
    now = _time.time()
    ml._DUAL_READ_LOG_AT.update({"a": now - 3000.0, "b": now - 2900.0, "c": now - 2800.0})

    assert ml._dual_read_log_due("d") is True
    assert set(ml._DUAL_READ_LOG_AT) == {"b", "c", "d"}, \
        f"只应淘汰最旧项 a，实际={sorted(ml._DUAL_READ_LOG_AT)}"


class TestResolveWebhookReuseUpstreamVerification:
    def test_gitcode_reuse_reads_password_and_matches(self):
        cfg = {"read_webhook_password": lambda *a: "RANDOM-S",
               "remove_webhook": lambda *a: (_ for _ in ()).throw(AssertionError("must not remove"))}
        out = rm.resolve_webhook_reuse(cfg, "gitcode:o/r", 10, False,
                                       stored_secret="RANDOM-S", remove_args=_REMOVE_ARGS)
        assert out["action"] == rm.WEBHOOK_REUSE_REUSE and out["verified"] is True

    def test_gitcode_reuse_mismatch_rebuilds_and_removes_old(self):
        removed = []
        cfg = {"read_webhook_password": lambda *a: "OLD-TOKEN",
               "remove_webhook": lambda *a: removed.append(a[-1])}
        out = rm.resolve_webhook_reuse(cfg, "gitcode:o/r", 10, False,
                                       stored_secret="RANDOM-S", remove_args=_REMOVE_ARGS)
        assert out["action"] == rm.WEBHOOK_REUSE_REBUILD
        assert removed == [10]
        assert out["secret"] and out["secret"] != "RANDOM-S"

    def test_gitcode_reuse_unverified_is_explicit(self):
        removed = []
        cfg = {"read_webhook_password": lambda *a: None,
               "remove_webhook": lambda *a: removed.append(a)}
        out = rm.resolve_webhook_reuse(cfg, "gitcode:o/r", 10, False,
                                       stored_secret="RANDOM-S", remove_args=_REMOVE_ARGS)
        assert out["action"] == rm.WEBHOOK_REUSE_REUSE
        assert out["verified"] is False
        assert "unverified" in out["reason"]
        assert removed == []


def test_resolve_rebuild_remove_false_returns_error():
    cfg = {"remove_webhook": lambda *a: False}
    out = rm.resolve_webhook_reuse(cfg, "gitcode:o/r", 9, False,
                                   stored_secret="", remove_args=_REMOVE_ARGS)
    assert out["action"] == rm.WEBHOOK_REUSE_ERROR and out["reason"] == "remove_failed"
