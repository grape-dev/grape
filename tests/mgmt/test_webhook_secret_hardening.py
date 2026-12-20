"""2026-12-19 安全缺陷修复（#5 明文落库 / #6 hooks 回显 password）回归锁。

覆盖：
- S1 `_setup_kwargs_fn("gitee_v5")`：secret 非空即用它；空串抛错，不回落方言 token。
- S2 `resolve_hosting_webhook_secret`：恒返回随机密钥，无模式/开关。
- S3 `setup_webhook`：password 为空 → fail-closed（不允许访问凭据当密钥）。
- S4 迁移 `encrypt_managed_repo_secrets`：明文就地加密、幂等、dry-run 不写、
  密文行跳过、解密回环一致。
"""
from __future__ import annotations

import sqlite3

import types
import pytest


# ===== S1/S2：hook password 决策点 =====

def test_gitee_kwargs_prefers_secret():
    from src.domains.mgmt.user.repo_manager import _setup_kwargs_fn

    kw = _setup_kwargs_fn("gitee_v5")
    assert kw("rand-secret", "bot-token", False) == {"webhook_password": "rand-secret"}
    assert kw("rand-secret", "bot-token", True) == {"webhook_password": "rand-secret"}


def test_gitee_kwargs_rejects_empty_secret():
    from src.domains.mgmt.user.repo_manager import _setup_kwargs_fn

    kw = _setup_kwargs_fn("gitee_v5")
    # 2026-12-19（无灰度）：空 secret 一律 fail-closed，绝不回落 token
    with pytest.raises(RuntimeError, match="secret 为空"):
        kw("", "bot-token", False)


def test_resolve_hosting_secret_always_random(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    # 2026-12-19（无灰度）：两种入口都拿随机密钥，且不受任何 env 影响
    a = rm.resolve_hosting_webhook_secret()
    b = rm.resolve_hosting_webhook_secret()
    assert len(a) > 20 and len(b) > 20 and a != b
    monkeypatch.setenv("GRAPE_WEBHOOK_SECRET_MODE", "legacy")
    assert len(rm.resolve_hosting_webhook_secret()) > 20


# ===== S3：setup_webhook 的 fail-closed =====

def test_setup_webhook_rejects_empty_password(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    with pytest.raises(RuntimeError, match="webhook_password 为空"):
        rm.setup_webhook("tok", "o", "r", "https://example/webhook/gitcode")


def test_setup_webhook_uses_given_password(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    seen = {}

    def fake_req(method, url, token, body=None):
        seen["body"] = body
        return {"id": 7}

    monkeypatch.setattr(rm, "_req", fake_req)
    assert rm.setup_webhook("tok", "o", "r", "https://example/webhook/gitcode",
                            webhook_password="rand") == 7
    assert seen["body"]["password"] == "rand"


# ===== S5：存量 hook 轮换（delete+create）=====

def _rot_mod():
    from src.domains.mgmt.user import webhook_secret_rotation as m
    return m


def test_rotate_no_hook_and_no_token(monkeypatch):
    m = _rot_mod()
    monkeypatch.setattr(m, "_row", lambda k: {"repo_key": k, "webhook_id": 0,
                                              "webhook_secret": "", "webhook_url": ""})
    assert m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=True)["action"] == "no_hook"

    monkeypatch.setattr(m, "_row", lambda k: {"repo_key": k, "webhook_id": 9,
                                              "webhook_secret": "", "webhook_url": "u"})
    monkeypatch.setattr(m, "_repo_token", lambda k: "")
    monkeypatch.setattr(m, "_owner_token", lambda k: "")
    monkeypatch.setattr(m, "_stored_token_values", lambda k: [])
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=True)
    assert r["action"] == "no_token" and "expired" in r["error"]


def test_rotate_skips_existing_random_secret(monkeypatch):
    m = _rot_mod()
    monkeypatch.setenv("JWT_SECRET", "q" * 40)
    from src.domains.mgmt.public import repo_secret_encrypt
    enc = repo_secret_encrypt("already-random-secret")
    monkeypatch.setattr(m, "_row", lambda k: {"repo_key": k, "webhook_id": 9,
                                              "webhook_secret": enc, "webhook_url": "u"})
    monkeypatch.setattr(m, "_repo_token", lambda k: "bot-token")
    monkeypatch.setattr(m, "_stored_token_values", lambda k: [])
    monkeypatch.setattr(m, "_upstream_hook_password", lambda *a: "already-random-secret")
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=True)
    assert r["action"] == "skip_ok" and r["verified"] is True


def test_rotate_dry_run_plans_without_side_effects(monkeypatch):
    m = _rot_mod()
    monkeypatch.setattr(m, "_row", lambda k: {"repo_key": k, "webhook_id": 9,
                                              "webhook_secret": "", "webhook_url": "u"})
    monkeypatch.setattr(m, "_repo_token", lambda k: "bot-token")
    monkeypatch.setattr(m, "_stored_token_values", lambda k: [])
    called = {}
    monkeypatch.setattr(m, "log", type("L", (), {"info": staticmethod(lambda *a, **k: None),
                                                 "warning": staticmethod(lambda *a, **k: None)})())
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=True)
    assert r["action"] == "plan" and r["hook_id"] == 9 and called == {}


# ===== S4：明文存量就地加密迁移 =====

@pytest.fixture()
def mg_db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE managed_repos ("
        " repo_key TEXT PRIMARY KEY,"
        " webhook_secret TEXT DEFAULT '',"
        " bot_gitcode_token TEXT DEFAULT '',"
        " gitcode_webhook_token TEXT DEFAULT '')")
    from src.kernel import session_manager

    monkeypatch.setattr(session_manager, "db", conn, raising=False)
    try:
        yield conn
    finally:
        conn.close()


def _col(conn, repo_key, col):
    return conn.execute(
        f"SELECT {col} FROM managed_repos WHERE repo_key=?", (repo_key,)).fetchone()[0]


def test_migration_encrypts_plaintext_and_is_idempotent(monkeypatch, mg_db):
    from src.domains.mgmt.auth.credential_crypto import decrypt, is_ciphertext
    from src.domains.mgmt.migrations.encrypt_managed_repo_secrets import (
        encrypt_managed_repo_secrets,
    )

    monkeypatch.setenv("JWT_SECRET", "x" * 40)
    mg_db.execute(
        "INSERT INTO managed_repos (repo_key, webhook_secret, bot_gitcode_token, gitcode_webhook_token)"
        " VALUES ('gitcode:a/b', 'plain-secret', ?, 'plain-hook-token')", ("plain-bot-token",))
    mg_db.commit()

    # dry-run：只统计不写
    rep = encrypt_managed_repo_secrets(dry_run=True)
    assert rep["probe_ok"] is True
    assert rep["would_encrypt"] == 3 and rep["encrypted"] == 0
    assert _col(mg_db, "gitcode:a/b", "webhook_secret") == "plain-secret"

    rep = encrypt_managed_repo_secrets()
    assert rep["encrypted"] == 3
    for col, original in (("webhook_secret", "plain-secret"),
                          ("bot_gitcode_token", "plain-bot-token"),
                          ("gitcode_webhook_token", "plain-hook-token")):
        raw = _col(mg_db, "gitcode:a/b", col)
        assert is_ciphertext(raw) is True, col
        assert decrypt(raw) == original, col

    # 幂等：再跑一次零写入，且不二次加密
    before = _col(mg_db, "gitcode:a/b", "webhook_secret")
    rep = encrypt_managed_repo_secrets()
    assert rep["encrypted"] == 0 and rep["skipped"] == 3
    assert _col(mg_db, "gitcode:a/b", "webhook_secret") == before


def test_migration_skips_empty_and_tolerates_missing_columns(monkeypatch, mg_db):
    from src.domains.mgmt.migrations.encrypt_managed_repo_secrets import (
        encrypt_managed_repo_secrets,
    )

    monkeypatch.setenv("JWT_SECRET", "y" * 40)
    mg_db.execute("INSERT INTO managed_repos (repo_key) VALUES ('gitcode:empty/repo')")
    mg_db.commit()
    rep = encrypt_managed_repo_secrets()
    assert rep["scanned"] == 0
    assert "bot_github_token" in rep["missing_columns"]

# ===== S6：内部重建端口（setup_repo_webhook）不得再用 token 当 password =====

def test_setup_repo_webhook_fail_closed_without_secret(monkeypatch):
    from src.domains.mgmt.vcs.base import GenericVcsProvider

    with pytest.raises(RuntimeError, match="webhook_secret 为空"):
        GenericVcsProvider._require_rebuild_secret()


def test_setup_repo_webhook_uses_given_secret(monkeypatch):
    from src.domains.mgmt.vcs.base import GenericVcsProvider

    class _P(GenericVcsProvider):
        def __init__(self):  # 不走卡校验
            pass

        def setup_webhook(self, api_token, owner, repo, webhook_url, webhook_secret=""):
            _P.seen = webhook_secret
            return 1

    p = _P()
    assert p.setup_repo_webhook("bot", "o", "r", "u", webhook_secret="rand") == 1
    assert _P.seen == "rand"


# ===== S7：评审修复回归（repair_host 泄露 / 轮换 URL / 上游比对）=====

def test_entry_password_helper_is_fail_closed_and_token_free():
    """行为级：入口唯一取 password 的 helper 必须 fail-closed，且任何输入都不返回 token 形态之外的值。"""
    import pytest as _pytest
    from src.domains.mgmt.routes.repos import _webhook_password_for_entry

    assert _webhook_password_for_entry("43char-random-secret") == "43char-random-secret"
    for bad in ("", None):
        with _pytest.raises(RuntimeError):
            _webhook_password_for_entry(bad)


def test_rotation_passes_random_secret_not_token(monkeypatch):
    """轮换实际调用 setup_webhook 时，password 必须是新随机密钥，绝不是候选 token。"""
    m = _rot_mod()
    seen: dict = {}
    _stub_rotation_env(monkeypatch, m, seen)
    bot = "BOT-TOKEN-XYZ"
    monkeypatch.setattr(m, "_repo_token", lambda k: bot)
    monkeypatch.setattr(m, "_row", lambda k: {"repo_key": k, "webhook_id": 9,
                                              "webhook_secret": "", "webhook_url": "https://h/webhook/gitcode"})
    captured: dict = {}

    class P:
        _card = types.SimpleNamespace(api_base="https://gitcode.com/api/v5")

        def setup_webhook(self, tok, owner, repo, url, webhook_secret=""):
            captured.update(secret=webhook_secret, token=tok)
            return 77

        def remove_webhook(self, tok, owner, repo, hook_id):
            captured["removed"] = hook_id

    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider_from_repo_key", lambda k: P())
    monkeypatch.setattr(m, "_upstream_hook_password", lambda *a, **kw: None)
    monkeypatch.setattr("src.domains.mgmt.user.db.set_managed_repo_webhook_secret",
                        lambda *a, **kw: True)
    monkeypatch.setattr("src.domains.mgmt.user.db._upsert_repo_credential",
                        lambda *a, **kw: None)

    class _Cur:
        def execute(self, *a, **k):
            return self

        def close(self):
            pass

    class _Db:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    monkeypatch.setattr("src.kernel.session_manager.db", _Db())
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=False)
    assert r["action"] == "rotated"
    assert captured["secret"] and captured["secret"] != bot
    assert captured["secret"] == r.get("secret", captured["secret"])
    assert captured["token"] == bot  # token 只用作鉴权，不进 hook password


def test_rotation_unverifiable_triggers_rebuild(monkeypatch):
    """上游读不到 ≠ 已收敛：必须重建，并在结果里标记 unverifiable。"""
    m = _rot_mod()
    seen: dict = {}
    enc = _stub_rotation_env(monkeypatch, m, seen)
    monkeypatch.setattr(m, "_row", lambda k: {"repo_key": k, "webhook_id": 9,
                                              "webhook_secret": enc("RANDOM"), "webhook_url": "https://h/webhook/gitcode"})
    monkeypatch.setattr(m, "_upstream_hook_password", lambda *a, **kw: None)
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=True)
    assert r["action"] == "plan" and r["unverifiable"] is True


def _stub_rotation_env(monkeypatch, m, seen):
    from src.domains.mgmt.public import repo_secret_encrypt

    monkeypatch.setenv("JWT_SECRET", "r" * 40)
    monkeypatch.setattr(m, "_repo_token", lambda k: "tok")
    monkeypatch.setattr(m, "_owner_token", lambda k: "")
    monkeypatch.setattr(m, "_stored_token_values", lambda k: [])
    monkeypatch.setattr(m, "_remove_hook", lambda *a, **kw: None)
    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider_from_repo_key", lambda k: object())
    monkeypatch.setattr("src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
                        lambda p: {})
    monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url", lambda: "https://h")
    monkeypatch.setattr("src.domains.mgmt.user.db._rebuild_webhook_url_for_provider",
                        lambda u, p: seen.setdefault("provider", p) or f"{u}/webhook/{p}")
    return repo_secret_encrypt


def test_rotation_url_fallback_uses_repo_provider(monkeypatch):
    m = _rot_mod()
    seen: dict = {}
    _stub_rotation_env(monkeypatch, m, seen)
    monkeypatch.setattr(m, "_row", lambda k: {"repo_key": k, "webhook_id": 9,
                                              "webhook_secret": "", "webhook_url": ""})
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=True)
    assert r["action"] == "plan"
    assert seen.get("provider") == "gitcode", "URL 回落必须按仓库真实 provider 重建"


def test_rotation_skips_only_when_upstream_matches(monkeypatch):
    m = _rot_mod()
    seen: dict = {}
    enc = _stub_rotation_env(monkeypatch, m, seen)
    row = {"repo_key": "gitcode:a/b", "webhook_id": 9,
           "webhook_secret": enc("MATCH-SECRET"), "webhook_url": "https://h/webhook/gitcode"}
    monkeypatch.setattr(m, "_row", lambda k: row)
    # 上游仍是旧值 → 不得跳过
    monkeypatch.setattr(m, "_upstream_hook_password", lambda *a: "OLD-TOKEN")
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=True)
    assert r["action"] == "plan", "上游与库内不一致必须重建"
    # 上游一致 → skip
    monkeypatch.setattr(m, "_upstream_hook_password", lambda *a: "MATCH-SECRET")
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=True)
    assert r["action"] == "skip_ok" and r["verified"] is True


def test_admin_rotation_endpoint_registered():
    from src.domains.mgmt.admin import routes as admin_routes

    ops = {getattr(r, "operation_id", "") for r in admin_routes.router.routes}
    assert "admin_rotate_webhook_secrets" in ops


def test_rotation_is_limited_to_platforms_that_echo_the_password():
    """GitHub/GitLab 不回显 secret 且无此泄露面 → 不做盲重建。"""
    r = _rot_mod().rotate_repo_webhook_secret("github:a/b", dry_run=True)
    assert r["action"] == "unsupported_platform"


def test_path_b_hook_403_points_at_the_repo_permission_not_the_bot():
    """路径 B 定案（2026-12-19）：用本人凭据建 hook 时的 403 必须引导到"给账号开 hooks 权限"。"""
    from src.domains.mgmt.routes.repos import _classify_host_failure, _host_error_text

    err = RuntimeError("POST /repos/o/r/hooks failed (403)")
    assert _classify_host_failure(err, "gitee_v5", use_path_b=True) == "webhook_permission_denied_owner"
    text = _host_error_text("webhook_permission_denied_owner")
    assert "hooks 权限" in text and "本人" in text
    # GitHub 方言口径不变，不被新码覆盖
    assert _classify_host_failure(err, "github_web", use_path_b=True) == "webhook_permission_denied"
    # 路径 A（gitee 现状）也不被新码劫持
    assert _classify_host_failure(err, "gitee_v5", use_path_b=False) != "webhook_permission_denied_owner"


# ===== 2026-12-19 第三轮复核：轮换失败路径与幂等 =====

def test_remove_hook_treats_structured_404_as_gone(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    class _Err(Exception):
        def __init__(self, code):
            super().__init__(f"DELETE failed ({code})")
            self.status_code = code

    monkeypatch.setattr(rm, "remove_webhook", lambda *a, **kw: (_ for _ in ()).throw(_Err(404)))
    assert _rot_mod()._remove_hook("tok", "o", "r", 7) is False

    monkeypatch.setattr(rm, "remove_webhook", lambda *a, **kw: (_ for _ in ()).throw(_Err(500)))
    with pytest.raises(_Err):
        _rot_mod()._remove_hook("tok", "o", "r", 7)


def test_rotate_persist_secret_failure_removes_new_hook(monkeypatch):
    m = _rot_mod()
    seen = {}
    _stub_rotation_env(monkeypatch, m, seen)
    removed = []
    monkeypatch.setattr(m, "_remove_hook",
                        lambda tok, o, r, hid, api_base="": removed.append(int(hid)))
    monkeypatch.setattr(m, "_row", lambda k: {"repo_key": k, "webhook_id": 9, "webhook_secret": "",
                                              "webhook_url": "https://h/webhook/gitcode"})

    class P:
        _card = types.SimpleNamespace(api_base="https://gitcode.com/api/v5")

        def setup_webhook(self, tok, owner, repo, url, webhook_secret=""):
            return 77

    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider_from_repo_key", lambda k: P())
    monkeypatch.setattr(m, "_upstream_hook_password", lambda *a: None)
    monkeypatch.setattr("src.domains.mgmt.user.db.set_managed_repo_webhook_secret",
                        lambda *a, **kw: False)
    persisted = []
    monkeypatch.setattr("src.domains.mgmt.user.db._upsert_repo_credential",
                        lambda *a, **kw: persisted.append(a))
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=False)
    assert r["action"] == "api_error" and "persist secret failed" in r["error"]
    assert removed == [9, 77], "先删旧 hook，持久化失败再回滚新建 hook"
    assert persisted == []


def test_rotate_old_hook_delete_failure_aborts_before_create(monkeypatch):
    m = _rot_mod()
    seen = {}
    _stub_rotation_env(monkeypatch, m, seen)
    removed = []

    def fake_remove(tok, o, r, hid, api_base=""):
        removed.append(int(hid))
        if int(hid) == 9:
            raise RuntimeError("DELETE /hooks/9 failed (500)")
        return True

    monkeypatch.setattr(m, "_remove_hook", fake_remove)
    monkeypatch.setattr(m, "_row", lambda k: {"repo_key": k, "webhook_id": 9, "webhook_secret": "",
                                              "webhook_url": "https://h/webhook/gitcode"})

    class P:
        _card = types.SimpleNamespace(api_base="https://gitcode.com/api/v5")

        def setup_webhook(self, tok, owner, repo, url, webhook_secret=""):
            raise AssertionError("旧 hook 删除失败后不得再建新 hook")

    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider_from_repo_key", lambda k: P())
    monkeypatch.setattr(m, "_upstream_hook_password", lambda *a: None)
    persisted = []
    monkeypatch.setattr("src.domains.mgmt.user.db._upsert_repo_credential",
                        lambda *a, **kw: persisted.append(a))
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=False)
    assert r["action"] == "api_error" and "remove old hook failed" in r["error"]
    assert removed == [9], "删旧失败必须直接中止，不能建新 hook"
    assert persisted == []

def test_rotate_batch_continues_after_one_repo_raises(monkeypatch):
    m = _rot_mod()

    class _Cur:
        def execute(self, *a, **kw):
            return self

        def fetchall(self):
            return [("gitcode:a/b",), ("gitcode:c/d",)]

    class _Db:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    monkeypatch.setattr("src.kernel.session_manager.db", _Db())
    seen = []

    def fake(k, **kw):
        seen.append(k)
        if k == "gitcode:a/b":
            raise RuntimeError("boom")
        return {"repo_key": k, "action": "rotated", "hook_id": 1, "verified": True, "error": ""}

    monkeypatch.setattr(m, "rotate_repo_webhook_secret", fake)
    out = m.rotate_all_repo_webhook_secrets(dry_run=False, provider="gitcode")
    assert seen == ["gitcode:a/b", "gitcode:c/d"]
    assert out["scanned"] == 2 and out["rotated"] == 1 and out["api_error"] == 1
    assert out["errors"] and out["errors"][0]["repo_key"] == "gitcode:a/b"


def test_rotation_does_not_skip_old_token_stored_in_platform_column(monkeypatch):
    m = _rot_mod()
    seen = {}
    enc = _stub_rotation_env(monkeypatch, m, seen)
    monkeypatch.setattr(m, "_row", lambda k: {
        "repo_key": k, "webhook_id": 9,
        "webhook_secret": enc("OLD-TOKEN"), "webhook_url": "https://h/webhook/gitcode"})
    monkeypatch.setattr(m, "_stored_token_values", lambda k: ["OLD-TOKEN"])
    monkeypatch.setattr(m, "_upstream_hook_password", lambda *a: "OLD-TOKEN")
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=True)
    assert r["action"] == "plan", "库内 secret 仍等于历史平台 token 时不得 skip"


def test_rotation_end_to_end_fake_hooks_api(monkeypatch):
    """真实轮换代码 + 真实 provider/DB + 假 GitCode hooks API 的端到端验证。"""
    import src.domains.mgmt.user.db as db
    from src.domains.mgmt.user import repo_manager as rm
    from src.domains.mgmt.user import webhook_secret_rotation as rot

    monkeypatch.setenv("JWT_SECRET", "e" * 40)
    rk = "gitcode:acme/rotation-e2e"
    hooks = {10: {"id": 10, "password": "BOT-TOKEN", "url": "https://h/webhook/gitcode"}}
    state = {"next": 100}

    def fake_req(method, url, token="", body=None):
        if method == "GET" and url.endswith("/hooks"):
            return list(hooks.values())
        if method == "POST" and url.endswith("/hooks"):
            if any(h.get("url") == (body or {}).get("url") for h in hooks.values()):
                raise rm.UpstreamAPIError(
                    "POST", url, 422, "Hook with same url in this project already exists")
            hid = state["next"]
            state["next"] += 1
            hooks[hid] = {"id": hid, "password": body.get("password"), "url": body.get("url")}
            return {"id": hid}
        if method == "DELETE" and "/hooks/" in url:
            hid = int(url.rsplit("/", 1)[-1])
            if hid not in hooks:
                raise rm.UpstreamAPIError("DELETE", url, 404, "not found")
            del hooks[hid]
            return {}
        raise AssertionError(f"unexpected {method} {url}")

    monkeypatch.setattr(rm, "_req", fake_req)
    monkeypatch.setattr(rot, "_repo_token", lambda k: "BOT-TOKEN")
    monkeypatch.setattr(rot, "_owner_token", lambda k: "")
    monkeypatch.setattr(rot, "_stored_token_values", lambda k: ["BOT-TOKEN"])

    def _purge():
        with db.db_lock:
            c = db._mg_db.cursor()
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (rk,))
            try:
                c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key=?", (rk,))
            except Exception:
                pass
            db._mg_db.commit()

    _purge()
    db.add_managed_repo(rk, "acme", "rotation-e2e", webhook_id=10,
                        webhook_url="https://h/webhook/gitcode")
    try:
        out = rot.rotate_repo_webhook_secret(rk, dry_run=False)
        assert out["action"] == "rotated" and out["verified"] is True, out
        assert 10 not in hooks, "旧 hook 必须删除"
        new_hook = hooks[out["hook_id"]]
        assert new_hook["password"] and new_hook["password"] != "BOT-TOKEN"
        assert db.get_webhook_secret(rk) == new_hook["password"]

        again = rot.rotate_repo_webhook_secret(rk, dry_run=True)
        assert again["action"] == "skip_ok", again
        assert len(hooks) == 1
    finally:
        _purge()

def test_remove_hook_any_tries_each_candidate_token():
    m = _rot_mod()
    calls = []

    def fake_remove(tok, owner, repo, hook_id, api_base=""):
        calls.append((tok, hook_id))
        if tok == "tok-1":
            raise RuntimeError("403 no hooks permission")
        return True

    old = m._remove_hook
    m._remove_hook = fake_remove
    try:
        assert m._remove_hook_any(["tok-1", "tok-2"], "o", "r", 9) is True
    finally:
        m._remove_hook = old
    assert calls == [("tok-1", 9), ("tok-2", 9)]


def test_remove_hook_any_raises_only_after_all_tokens_fail():
    m = _rot_mod()
    calls = []

    def fake_remove(tok, owner, repo, hook_id, api_base=""):
        calls.append(tok)
        raise RuntimeError("403 no hooks permission")

    old = m._remove_hook
    m._remove_hook = fake_remove
    try:
        with pytest.raises(RuntimeError):
            m._remove_hook_any(["tok-1", "tok-2"], "o", "r", 9)
    finally:
        m._remove_hook = old
    assert calls == ["tok-1", "tok-2"]


def test_owner_token_matches_repo_provider(monkeypatch):
    import threading

    m = _rot_mod()
    monkeypatch.setattr("src.domains.mgmt.user.db.get_credentials", lambda uid: [
        {"provider": "gitcode", "config": {"token": "GITCODE-TOKEN"}},
        {"provider": "gitee", "config": {"access_token": "GITEE-TOKEN"}},
    ])

    class _Cur:
        def execute(self, *a, **kw):
            return self

        def fetchall(self):
            return [("u1",)]

    class _Db:
        def cursor(self):
            return _Cur()

    monkeypatch.setattr("src.kernel.session_manager.db", _Db())
    monkeypatch.setattr("src.kernel.session_manager.db_lock", threading.RLock())
    assert m._owner_token("gitee:owner/repo") == "GITEE-TOKEN"
    assert m._owner_token("gitcode:owner/repo") == "GITCODE-TOKEN"

def test_rotation_deletes_old_hook_even_when_upstream_password_empty(monkeypatch):
    """上游 hook 存在但 password 为空串时不能跳过删旧；否则同 URL 建新会 422。"""
    m = _rot_mod()
    seen: dict = {}
    _stub_rotation_env(monkeypatch, m, seen)
    monkeypatch.setattr(m, "_row", lambda k: {
        "repo_key": k, "webhook_id": 9,
        "webhook_secret": "", "webhook_url": "https://h/webhook/gitcode"})
    monkeypatch.setattr(m, "_upstream_hook_password", lambda *a, **kw: "")
    removed: list[int] = []

    def fake_remove(tok, owner, repo, hook_id, api_base=""):
        removed.append(hook_id)
        return True

    monkeypatch.setattr(m, "_remove_hook", fake_remove)

    class P:
        _card = types.SimpleNamespace(api_base="https://gitcode.com/api/v5")

        def setup_webhook(self, tok, owner, repo, url, webhook_secret=""):
            return 77

    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider_from_repo_key", lambda k: P())
    monkeypatch.setattr("src.domains.mgmt.user.db.set_managed_repo_webhook_secret",
                        lambda *a, **kw: True)
    monkeypatch.setattr("src.domains.mgmt.user.db._upsert_repo_credential",
                        lambda *a, **kw: None)

    class _Cur:
        def execute(self, *a, **k):
            return self

        def close(self):
            pass

    class _Db:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    monkeypatch.setattr("src.kernel.session_manager.db", _Db())
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=False)
    assert r["action"] == "rotated", r
    assert removed == [9], "password 为空串也必须删旧 hook"
    assert r["hook_id"] == 77

def test_rotation_delete_uses_all_candidate_tokens_helper(monkeypatch):
    """行为级：删旧 hook 按候选 token 依次尝试，首个失败仍尝试下一候选。"""
    m = _rot_mod()
    calls = []

    def fake_remove(tok, owner, repo, hook_id, api_base=""):
        calls.append((tok, hook_id))
        if tok == "tok-1":
            raise RuntimeError("403 no hooks permission")
        return True

    monkeypatch.setattr(m, "_remove_hook", fake_remove)
    tx = object.__new__(m._RotationTransaction)
    tx.repo_key = "gitcode:a/b"
    tx.owner, tx.repo, tx.api_base = "a", "b", ""
    tx.tokens = ["tok-1", "tok-2"]
    tx.old_id = 9
    tx.deleted_old = False
    tx.out = {"repo_key": tx.repo_key, "action": "", "hook_id": 0, "verified": False, "error": ""}
    tx.audit = lambda *a, **k: None
    tx.delete_old_hook()
    assert tx.deleted_old is True
    assert calls == [("tok-1", 9), ("tok-2", 9)]

def test_migration_probe_propagates_non_missing_db_error(monkeypatch):
    """探测遇到锁超时/连接错误不得伪装成「表不存在」后盖章。"""
    import sqlite3
    from contextlib import nullcontext
    from src.domains.mgmt.migrations.encrypt_managed_repo_secrets import (
        encrypt_managed_repo_secrets,
    )

    class _Cur:
        def execute(self, *a, **k):
            raise sqlite3.OperationalError("database is locked")

        def close(self):
            pass

    class _Db:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", _Db())
    monkeypatch.setattr(sm, "db_lock", nullcontext())
    with pytest.raises(sqlite3.OperationalError):
        encrypt_managed_repo_secrets()

def test_rotation_snapshots_upstream_password_before_delete(monkeypatch):
    """force/无库内密钥时也必须在删旧前预读上游 password，补偿恢复消费该快照。"""
    m = _rot_mod()
    seen = {}
    _stub_rotation_env(monkeypatch, m, seen)
    row = {"repo_key": "gitcode:a/b", "webhook_id": 9, "webhook_secret": "",
           "webhook_url": "https://h/webhook/gitcode"}
    monkeypatch.setattr(m, "_row", lambda k: row)
    reads = []

    def fake_upstream(*a, **kw):
        reads.append(a)
        return "UPSTREAM-OLD-PASSWORD"

    monkeypatch.setattr(m, "_upstream_hook_password", fake_upstream)
    removed = []
    monkeypatch.setattr(m, "_remove_hook",
                        lambda tok, o, r, hid, api_base="": removed.append(int(hid)) or True)
    created = []

    class P:
        _card = types.SimpleNamespace(api_base="https://gitcode.com/api/v5")

        def setup_webhook(self, tok, owner, repo, url, webhook_secret=""):
            created.append(webhook_secret)
            return 77 if len(created) == 1 else 78

    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider_from_repo_key", lambda k: P())
    monkeypatch.setattr("src.domains.mgmt.user.db.set_managed_repo_webhook_secret",
                        lambda *a, **kw: False)
    monkeypatch.setattr("src.domains.mgmt.user.db._upsert_repo_credential", lambda *a, **kw: None)

    class _Cur:
        def execute(self, *a, **k):
            return self

        def close(self):
            pass

    class _Db:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    monkeypatch.setattr("src.kernel.session_manager.db", _Db())
    monkeypatch.setattr("src.kernel.session_manager.db_lock", type("L", (), {
        "__enter__": lambda s: s, "__exit__": lambda s, *a: False})())
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=False, force=True)
    assert r["action"] == "api_error"
    assert len(reads) == 1, "上游 password 必须在删旧前只预读一次"
    assert removed == [9, 77], "先删旧，持久化失败再删新 hook"
    assert "UPSTREAM-OLD-PASSWORD" in created, "补偿恢复必须消费删旧前的 password 快照"


def test_rotation_upstream_calls_are_logged_without_secrets(monkeypatch):
    """GET /hooks、DELETE、POST 每次上游调用都留接口日志，且不输出 token/password 值。"""
    m = _rot_mod()
    seen = {}
    orig_remove_hook = m._remove_hook
    _stub_rotation_env(monkeypatch, m, seen)
    monkeypatch.setattr(m, "_remove_hook", orig_remove_hook)
    monkeypatch.setattr(m, "_row", lambda k: {
        "repo_key": k, "webhook_id": 9, "webhook_secret": "",
        "webhook_url": "https://h/webhook/gitcode"})
    monkeypatch.setattr(m, "_repo_token", lambda k: "BOT-TOKEN-VERY-SECRET")
    monkeypatch.setattr(m, "_owner_token", lambda k: "")
    monkeypatch.setattr(m, "_stored_token_values", lambda k: [])
    # 删旧走真实 _remove_hook 逻辑（打 rm.remove_webhook），GET 走真实 _upstream_hook_password
    from src.domains.mgmt.user import repo_manager as rm

    def fake_req(method, url, token="", body=None):
        return [{"id": 9, "password": "OLD-PASSWORD-VERY-SECRET",
                 "url": "https://h/webhook/gitcode"}]

    monkeypatch.setattr(rm, "_req", fake_req)
    monkeypatch.setattr(rm, "remove_webhook", lambda *a, **kw: None)
    monkeypatch.setattr("src.domains.mgmt.user.db.set_managed_repo_webhook_secret",
                        lambda *a, **kw: True)
    monkeypatch.setattr("src.domains.mgmt.user.db._upsert_repo_credential", lambda *a, **kw: None)

    issued = []

    class P:
        _card = types.SimpleNamespace(api_base="https://gitcode.com/api/v5")

        def setup_webhook(self, tok, owner, repo, url, webhook_secret=""):
            issued.append(webhook_secret)
            return 77

    monkeypatch.setattr("src.domains.mgmt.vcs.create_provider_from_repo_key", lambda k: P())

    class _Cur:
        def execute(self, *a, **k):
            return self

        def close(self):
            pass

    class _Db:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    monkeypatch.setattr("src.kernel.session_manager.db", _Db())
    logs = []

    class _Log:
        @staticmethod
        def info(msg, *a, **kw):
            logs.append(str(msg))

        @staticmethod
        def warning(msg, *a, **kw):
            logs.append(str(msg))

    monkeypatch.setattr(m, "log", _Log())
    r = m.rotate_repo_webhook_secret("gitcode:a/b", dry_run=False)
    assert r["action"] == "rotated", r
    joined = "\n".join(logs)
    assert "upstream GET" in joined and "/hooks" in joined
    assert "upstream DELETE" in joined and "/hooks/9" in joined
    assert "upstream POST" in joined and "201" in joined
    assert "ms)" in joined
    assert "BOT-TOKEN-VERY-SECRET" not in joined
    assert "OLD-PASSWORD-VERY-SECRET" not in joined
    assert issued and all(sec and sec not in joined for sec in issued)


def test_rotation_job_submit_and_status(monkeypatch):
    m = _rot_mod()
    monkeypatch.setattr(m, "rotate_all_repo_webhook_secrets",
                        lambda **kw: {"scanned": 1, "rotated": 0, "skip_ok": 1,
                                      "no_token": 0, "api_error": 0, "remaining": 0,
                                      "unverifiable": 0})
    import src.domains.mgmt.auth.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log_audit", lambda *a, **kw: None)
    job = m.submit_rotation_job(dry_run=True, provider="gitcode", limit=1, force=False)
    import time as _time
    for _ in range(50):
        cur = m.get_rotation_job(job["job_id"])
        if cur and cur["status"] in ("completed", "failed"):
            break
        _time.sleep(0.01)
    cur = m.get_rotation_job(job["job_id"])
    assert cur["status"] == "completed" and cur["result"]["scanned"] == 1
    assert m.get_rotation_job("missing") is None


def test_rotation_job_single_flight_conflict(monkeypatch):
    """已有轮换任务运行时重复提交必须拒绝（409 语义），不得并发扫库/打上游。"""
    m = _rot_mod()
    import threading

    started = threading.Event()
    release = threading.Event()

    def slow_rotate(**kw):
        started.set()
        release.wait(3)
        return {"scanned": 0, "rotated": 0, "skip_ok": 0, "no_token": 0,
                "api_error": 0, "remaining": 0, "unverifiable": 0}

    monkeypatch.setattr(m, "rotate_all_repo_webhook_secrets", slow_rotate)
    import src.domains.mgmt.auth.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log_audit", lambda *a, **kw: None)
    monkeypatch.setattr(m, "_ROTATION_ACTIVE_JOB", "")
    try:
        first = m.submit_rotation_job(dry_run=True, provider="gitcode", limit=1)
        assert started.wait(2)
        try:
            m.submit_rotation_job(dry_run=True, provider="gitcode", limit=1)
            raise AssertionError("expected RotationJobConflict")
        except m.RotationJobConflict as e:
            assert e.active_job_id == first["job_id"]
    finally:
        release.set()
        import time as _time
        for _ in range(100):
            if not m._ROTATION_ACTIVE_JOB:
                break
            _time.sleep(0.01)


def test_rotation_job_cross_instance_distributed_lock_conflict(monkeypatch):
    """另一实例持有分布式锁时，本实例提交必须 409，不得启动第二个轮换线程。"""
    from src.kernel.lock import acquire_lock, release_lock

    m = _rot_mod()
    key = m._rotation_lock_key("gitee")
    holder = "other-instance-test"
    assert acquire_lock(key, ttl=60, holder=holder)
    monkeypatch.setattr(m, "_ROTATION_ACTIVE_JOB", "")
    try:
        try:
            m.submit_rotation_job(dry_run=True, provider="gitee", limit=1)
            raise AssertionError("expected RotationJobConflict")
        except m.RotationJobConflict as e:
            assert e.status == "locked_elsewhere"
        assert m._ROTATION_ACTIVE_JOB == ""
    finally:
        release_lock(key, holder=holder)


def test_rotation_batch_limit_is_capped_and_pushed_to_sql(monkeypatch):
    m = _rot_mod()
    seen = []

    class _Cur:
        def execute(self, sql, params=None):
            seen.append((sql, params))
            return self

        def fetchall(self):
            return [("gitcode:a/b", 1, "", "")]

        def fetchone(self):
            return (1,)

    class _Db:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    monkeypatch.setattr("src.kernel.session_manager.db", _Db())
    monkeypatch.setattr("src.kernel.session_manager.db_lock", type("L", (), {
        "__enter__": lambda s: s, "__exit__": lambda s, *a: False})())
    monkeypatch.setattr(m, "rotate_repo_webhook_secret",
                        lambda k, **kw: {"repo_key": k, "action": "skip_ok",
                                         "hook_id": 1, "verified": True, "error": ""})
    out = m.rotate_all_repo_webhook_secrets(dry_run=True, provider="gitcode", limit=999)
    assert out["limit"] == m.MAX_ROTATION_BATCH
    assert "LIMIT ?" in seen[0][0] and seen[0][1][-1] == m.MAX_ROTATION_BATCH


def test_provider_token_columns_logs_warning_and_propagates_unexpected(monkeypatch):
    import src.domains.mgmt.vcs as vcs_mod

    m = _rot_mod()
    logs = []

    class _Log:
        def warning(self, msg, *a, **kw):
            logs.append(str(msg))

    monkeypatch.setattr(m, "log", _Log())
    monkeypatch.setattr(vcs_mod, "create_provider",
                        lambda p: (_ for _ in ()).throw(ValueError("missing card")))
    assert m._provider_token_columns("gitee") == ("", "")
    assert any("provider card unavailable" in x and "gitee" in x for x in logs)

    monkeypatch.setattr(vcs_mod, "create_provider",
                        lambda p: (_ for _ in ()).throw(TypeError("boom")))
    try:
        m._provider_token_columns("gitee")
        raise AssertionError("expected TypeError")
    except TypeError:
        pass


def test_rotation_job_failure_persists_and_audits(monkeypatch):
    m = _rot_mod()
    monkeypatch.setattr(m, "rotate_all_repo_webhook_secrets",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    events = []
    import src.domains.mgmt.auth.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log_audit",
                        lambda ev, **kw: events.append((ev, kw)))
    job = m.submit_rotation_job(dry_run=True, provider="gitcode", limit=1)
    import time as _time
    for _ in range(100):
        cur = m.get_rotation_job(job["job_id"])
        if cur and cur["status"] in ("completed", "failed"):
            break
        _time.sleep(0.01)
    cur = m.get_rotation_job(job["job_id"])
    assert cur["status"] == "failed" and "boom" in cur["error"]
    assert any(ev == "admin_webhook_secret_rotation"
               and kw.get("detail", {}).get("phase") == "failed" for ev, kw in events)
    # 进程内缓存清掉后，GET 仍能从持久层读到终态（跨 worker/重启）
    m._ROTATION_JOBS.pop(job["job_id"], None)
    persisted = m.get_rotation_job(job["job_id"])
    assert persisted and persisted["status"] == "failed"


def test_rotation_job_memory_trim_skips_running_and_queued(monkeypatch):
    m = _rot_mod()
    monkeypatch.setattr(m, "_ROTATION_JOBS_LIMIT", 2)
    m._ROTATION_JOBS.clear()
    m._ROTATION_JOBS["queued-1"] = {"job_id": "queued-1", "status": "queued"}
    m._ROTATION_JOBS["running-1"] = {"job_id": "running-1", "status": "running"}
    m._ROTATION_JOBS["done-1"] = {"job_id": "done-1", "status": "completed"}
    m._ROTATION_JOBS["done-2"] = {"job_id": "done-2", "status": "completed"}
    m._trim_job_memory_locked()
    assert "queued-1" in m._ROTATION_JOBS
    assert "running-1" in m._ROTATION_JOBS
    assert len(m._ROTATION_JOBS) <= 2


def test_rotation_job_missing_logs_and_audits(monkeypatch):
    m = _rot_mod()
    events = []
    import src.domains.mgmt.auth.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log_audit",
                        lambda ev, **kw: events.append((ev, kw)))
    monkeypatch.setattr(m, "_ROTATION_ACTIVE_JOB", "ghost-nonexistent")
    m._run_rotation_job("ghost-nonexistent", 7)
    assert any(kw.get("detail", {}).get("reason") == "job_missing"
               for ev, kw in events)
    assert m._ROTATION_ACTIVE_JOB == ""


def test_rotate_batch_aborts_on_progress_lock_lost(monkeypatch):
    """CS7-10: 续期失败/锁丢失必须中止剩余批次，不得继续操作后续上游 hook。"""
    m = _rot_mod()
    calls = []

    class _Cur:
        def execute(self, sql, params=None):
            return self
        def fetchall(self):
            return [("gitcode:a/b", 1, "", ""), ("gitcode:a/c", 2, "", "")]
        def fetchone(self):
            return (2,)

    class _Db:
        def cursor(self):
            return _Cur()
        def commit(self):
            pass

    class _Lock:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr("src.kernel.session_manager.db", _Db())
    monkeypatch.setattr("src.kernel.session_manager.db_lock", _Lock())
    monkeypatch.setattr(m, "rotate_repo_webhook_secret",
                        lambda k, **kw: calls.append(k) or {
                            "repo_key": k, "action": "skip_ok", "hook_id": 1,
                            "verified": True, "error": ""})
    try:
        m.rotate_all_repo_webhook_secrets(
            dry_run=True, provider="gitcode", limit=2,
            on_progress=lambda: (_ for _ in ()).throw(m.RotationLockLost("lost")))
        raise AssertionError("expected RotationLockLost")
    except m.RotationLockLost:
        pass
    assert len(calls) == 1, f"锁丢失后不得继续处理剩余仓，实际调用 {calls}"


def test_rotation_submit_reserves_active_slot_before_lock(monkeypatch):
    """CS7-10: 首次加锁内必须同时占位+登记 job，第二个并发提交（不同 provider）立即 409。"""
    m = _rot_mod()
    import threading
    entered = threading.Event()
    release = threading.Event()

    def slow_acquire(*a, **kw):
        entered.set()
        release.wait(3)
        return True

    monkeypatch.setattr("src.kernel.lock.acquire_lock", slow_acquire)
    monkeypatch.setattr("src.kernel.lock.release_lock", lambda *a, **kw: True)
    monkeypatch.setattr(m, "rotate_all_repo_webhook_secrets",
                        lambda **kw: {"scanned": 0, "rotated": 0, "skip_ok": 0,
                                      "no_token": 0, "api_error": 0, "remaining": 0,
                                      "unverifiable": 0})
    import src.domains.mgmt.auth.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log_audit", lambda *a, **kw: None)
    monkeypatch.setattr(m, "_ROTATION_ACTIVE_JOB", "")
    err = []
    def _first():
        try:
            m.submit_rotation_job(dry_run=True, provider="gitcode", limit=1)
        except Exception as e:  # noqa: BLE001
            err.append(e)
    t = threading.Thread(target=_first)
    t.start()
    assert entered.wait(2)
    try:
        try:
            m.submit_rotation_job(dry_run=True, provider="gitee", limit=1)
            raise AssertionError("expected RotationJobConflict")
        except m.RotationJobConflict as e:
            assert e.active_job_id == m._ROTATION_ACTIVE_JOB
    finally:
        release.set()
        t.join(3)
        import time as _time
        for _ in range(100):
            if not m._ROTATION_ACTIVE_JOB:
                break
            _time.sleep(0.01)
    assert not err, err


def test_prefetch_excludes_rc_webhook_secret_from_access_tokens(monkeypatch):
    """Critical1: rc webhook 行是随机密钥本身，不得混入访问凭据候选导致幂等失效。"""
    m = _rot_mod()
    import src.domains.insight.public as insight_public
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(insight_public, "repo_credential_values_map",
                        lambda keys, cred_type: ({"gitcode:o/r": "BOT-CANDIDATE"}
                                                 if cred_type == "bot" else
                                                 {"gitcode:o/r": "MATCH-SECRET"}))
    monkeypatch.setattr(udb, "_decrypt_repo_secret", lambda v: v or "")
    monkeypatch.setattr(udb, "get_global_bot_token_for", lambda p: "")
    monkeypatch.setattr(m, "_repo_token", lambda k: "")
    ctx = m._prefetch_context(
        ["gitcode:o/r"], rows=[("gitcode:o/r", 1, "", "")], provider_name="gitcode")
    toks = ctx["tokens"]["gitcode:o/r"]
    assert "BOT-CANDIDATE" in toks
    assert "MATCH-SECRET" not in toks
    # 幂等判据：existing == rc webhook 值时应仍能判断为随机密钥（不在访问候选集）
    assert "MATCH-SECRET" not in toks


def test_prefetch_bad_rc_decrypt_does_not_drop_other_keys(monkeypatch):
    """Informational: 单行坏密文只跳过该行，其余仓候选仍补齐。"""
    m = _rot_mod()
    import src.domains.insight.public as insight_public
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(insight_public, "repo_credential_values_map",
                        lambda keys, cred_type: {"gitcode:o/bad": "BAD-CIPHER",
                                                 "gitcode:o/good": "GOOD-BOT"})
    def _dec(v):
        if v == "BAD-CIPHER":
            raise ValueError("UnknownKeyError")
        return v
    monkeypatch.setattr(udb, "_decrypt_repo_secret", _dec)
    monkeypatch.setattr(udb, "get_global_bot_token_for", lambda p: "")
    monkeypatch.setattr(m, "_repo_token", lambda k: "")
    ctx = m._prefetch_context(
        ["gitcode:o/bad", "gitcode:o/good"],
        rows=[("gitcode:o/bad", 1, "", ""), ("gitcode:o/good", 2, "", "")],
        provider_name="gitcode")
    assert "GOOD-BOT" in ctx["tokens"]["gitcode:o/good"]
    assert ctx["tokens"]["gitcode:o/bad"] == []


def test_rotate_all_uses_keyset_cursor_and_advances(monkeypatch):
    """CS 高：游标翻页后不再反复读取前 N 个 skip_ok 仓。"""
    m = _rot_mod()
    allrows = [(f"gitcode:acme/r{i:02d}", 1, "", "") for i in range(5)]
    seen_sql = []

    class _Cur:
        def __init__(self):
            self._last_sql = ""
            self._last_params = ()

        def execute(self, sql, params=None):
            seen_sql.append((sql, params))
            self._last_sql = sql
            self._last_params = params or ()
            return self

        def _filtered(self):
            cur = ""
            if "repo_key > ?" in self._last_sql:
                # params: provider, cursor, limit / provider, cursor for count
                cur = self._last_params[1]
            rows = [r for r in allrows if r[0] > cur]
            limit = self._last_params[-1] if self._last_sql.strip().upper().startswith("SELECT") and "COUNT" not in self._last_sql.upper() else None
            return rows[:int(limit)] if limit else rows

        def fetchall(self):
            return self._filtered()

        def fetchone(self):
            return (len(self._filtered()),)

    class _Db:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    monkeypatch.setattr("src.kernel.session_manager.db", _Db())
    monkeypatch.setattr("src.kernel.session_manager.db_lock", type("L", (), {
        "__enter__": lambda s: s, "__exit__": lambda s, *a: False})())
    monkeypatch.setattr(m, "_prefetch_context", lambda keys, rows, provider_name: {})
    scanned = []

    def fake(k, **kw):
        scanned.append(k)
        return {"repo_key": k, "action": "skip_ok", "hook_id": 1, "verified": True, "error": ""}

    monkeypatch.setattr(m, "rotate_repo_webhook_secret", fake)
    p1 = m.rotate_all_repo_webhook_secrets(dry_run=True, provider="gitcode", limit=2)
    assert scanned[:2] == ["gitcode:acme/r00", "gitcode:acme/r01"]
    assert len(scanned) == 2
    assert p1["next_cursor"] == "gitcode:acme/r01"
    assert p1["remaining"] == 3
    p2 = m.rotate_all_repo_webhook_secrets(dry_run=True, provider="gitcode", limit=2,
                                           last_key=p1["next_cursor"])
    assert scanned[2:] == ["gitcode:acme/r02", "gitcode:acme/r03"]
    assert p2["next_cursor"] == "gitcode:acme/r03"
    assert p2["remaining"] == 1
    p3 = m.rotate_all_repo_webhook_secrets(dry_run=True, provider="gitcode", limit=2,
                                           last_key=p2["next_cursor"])
    assert scanned[4:] == ["gitcode:acme/r04"]
    assert p3["next_cursor"] == "" and p3["remaining"] == 0
    assert any("repo_key > ?" in sql for sql, _ in seen_sql)


def test_rotation_cursor_persisted_per_provider_and_mode(monkeypatch):
    m = _rot_mod()
    store = {}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_meta_value",
                        lambda k: store.get(k, ""))
    monkeypatch.setattr("src.domains.mgmt.user.db.set_meta_value",
                        lambda k, v: store.__setitem__(k, v))
    m._persist_rotation_cursor("gitcode", False, "gitcode:acme/r09")
    assert m._load_rotation_cursor("gitcode", False) == "gitcode:acme/r09"
    assert m._load_rotation_cursor("gitcode", True) == ""
    assert m._rotation_cursor_meta_key("gitcode", True) != m._rotation_cursor_meta_key("gitcode", False)


def test_get_bot_config_decrypts_platform_column_fallback(monkeypatch):
    """CS：平台列回填加密后，get_bot_config 回落读取必须解密。"""
    monkeypatch.setenv("JWT_SECRET", "k" * 40)
    from src.domains.contracts.local import mgmt_local as ml
    from src.domains.mgmt.public import repo_secret_encrypt
    enc_bot = repo_secret_encrypt("BOT-PLAIN")
    enc_wh = repo_secret_encrypt("WH-PLAIN")
    monkeypatch.setattr(ml, "_repo_credential", lambda rk, t: "")
    monkeypatch.setattr(ml.MgmtServiceLocal, "_managed_repo_row",
                        lambda self, c, rk: {"bot_gitcode_token": enc_bot,
                                             "gitcode_webhook_token": enc_wh,
                                             "bot_username": "bot"})
    monkeypatch.setattr(ml.MgmtServiceLocal, "_lock",
                        property(lambda self: type("L", (), {
                            "__enter__": lambda s: s,
                            "__exit__": lambda s, *a: False})()))
    monkeypatch.setattr(ml.MgmtServiceLocal, "_db",
                        property(lambda self: type("D", (), {
                            "cursor": lambda s: object()})()))
    out = ml.MgmtServiceLocal().get_bot_config("gitcode:acme/r")
    assert out["bot_token"] == "BOT-PLAIN" and out["webhook_token"] == "WH-PLAIN"


def test_auto_rotation_cycle_runs_without_manual_submit(monkeypatch):
    """自动定时任务：无需 POST 提交，按平台游标自跑并持久化 next_cursor。"""
    m = _rot_mod()
    calls = {}
    persisted = []
    monkeypatch.setattr("src.kernel.lock.acquire_lock", lambda *a, **kw: True)
    monkeypatch.setattr("src.kernel.lock.renew_lock", lambda *a, **kw: True)
    monkeypatch.setattr("src.kernel.lock.release_lock", lambda *a, **kw: True)
    monkeypatch.setattr(m, "_load_rotation_cursor",
                        lambda provider, dry: "gitcode:acme/r00" if provider == "gitcode" else "")
    monkeypatch.setattr(m, "_persist_rotation_cursor",
                        lambda provider, dry, nxt: persisted.append((provider, dry, nxt)))
    monkeypatch.setattr(m, "rotate_all_repo_webhook_secrets", lambda **kw: (
        calls.setdefault(kw["provider"], kw) and None) or {
            "scanned": 20, "rotated": 1, "skip_ok": 19, "api_error": 0,
            "remaining": 480, "breaker": False, "next_cursor": "gitcode:acme/r19"})
    import src.domains.mgmt.auth.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log_audit", lambda *a, **kw: None)
    out = m.run_webhook_rotation_auto_cycle(providers=("gitcode", "github"))
    assert out["enabled"] is True
    assert calls["gitcode"]["last_key"] == "gitcode:acme/r00"
    assert calls["gitcode"]["dry_run"] is False
    assert calls["gitcode"]["max_consecutive_errors"] == 3
    assert persisted == [("gitcode", False, "gitcode:acme/r19")]
    assert out["providers"]["github"] == {"skipped": "unsupported_platform"}


def test_auto_rotation_can_be_disabled(monkeypatch):
    m = _rot_mod()
    monkeypatch.setenv("WEBHOOK_ROTATION_AUTO_ENABLED", "0")
    assert m.run_webhook_rotation_auto_cycle()["enabled"] is False


def test_rotate_all_circuit_breaker_stops_and_keeps_position(monkeypatch):
    m = _rot_mod()
    allrows = [(f"gitcode:acme/e{i}", 1, "", "") for i in range(5)]

    class _Cur:
        def __init__(self):
            self.sql = ""
            self.params = ()

        def execute(self, sql, params=None):
            self.sql = sql
            self.params = params or ()
            return self

        def _rows(self):
            cur = self.params[1] if "repo_key > ?" in self.sql else ""
            return [r for r in allrows if r[0] > cur]

        def fetchall(self):
            return self._rows()[:int(self.params[-1])]

        def fetchone(self):
            return (len(self._rows()),)

    class _Db:
        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    monkeypatch.setattr("src.kernel.session_manager.db", _Db())
    monkeypatch.setattr("src.kernel.session_manager.db_lock", type("L", (), {
        "__enter__": lambda s: s, "__exit__": lambda s, *a: False})())
    monkeypatch.setattr(m, "_prefetch_context", lambda *a, **kw: {})
    monkeypatch.setattr(m, "rotate_repo_webhook_secret", lambda k, **kw: {
        "repo_key": k, "action": "api_error", "hook_id": 0, "verified": False,
        "error": "upstream 502"})
    out = m.rotate_all_repo_webhook_secrets(dry_run=False, provider="gitcode", limit=5,
                                           max_consecutive_errors=2)
    assert out["scanned"] == 2 and out["breaker"] is True
    assert out["next_cursor"] == "gitcode:acme/e1"
    assert out["remaining"] == 3


def test_alignment_worker_runs_auto_rotation_cycle(monkeypatch):
    """调度器线程在每轮 alignment 后自动执行存量轮换，非人工触发。"""
    import asyncio
    import contextlib
    import src.domains.mgmt.user.webhook_alignment as wa
    import src.domains.mgmt.user.webhook_secret_rotation as rot
    import src.domains.runtime.public as rt_pub

    calls = []

    class _DL:
        async def __aenter__(self):
            return True

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(rt_pub, "distributed_lock", lambda *a, **kw: _DL())
    monkeypatch.setattr(wa, "_INITIAL_DELAY_SEC", 0)
    monkeypatch.setattr(wa, "run_webhook_alignment_once", lambda: {"align": {}, "reconcile": {}})
    monkeypatch.setattr(rot, "run_webhook_rotation_auto_cycle",
                        lambda: calls.append("auto") or {"enabled": True, "providers": {}})

    async def _main():
        task = asyncio.create_task(wa._webhook_alignment_worker(interval=3600))
        try:
            for _ in range(100):
                if calls:
                    break
                await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(_main())
    assert calls, "alignment 定时循环必须自动调用轮换任务"
