import json

import pytest

from src.domains.mgmt.auth.grape_account_db import (
    backfill_pat_identity_tokens,
    create_external_identity,
    get_user_identities,
)
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user.db import set_credential

NS = "d105k"


@pytest.fixture(autouse=True)
def _clean_rows():
    _wipe()
    yield
    _wipe()


def _wipe():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM external_identities WHERE grape_user_id LIKE ?", (f"{NS}%",))
        c.execute("DELETE FROM user_credentials WHERE CAST(user_id AS TEXT) LIKE ?", (f"{NS}%",))
        c.execute("DELETE FROM meta WHERE key LIKE 'oauth_zz%'")
        db.commit()


def _ident(user_id, provider):
    for ident in get_user_identities(str(user_id)):
        if ident["provider"] == provider:
            return ident
    return None


def _raw(user_id, provider):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT access_token, refresh_token, token_expires_at, metadata "
                  "FROM external_identities WHERE grape_user_id=? AND provider=?",
                  (str(user_id), provider))
        return c.fetchone()


def _ensure_password(user_id):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR IGNORE INTO grape_accounts (id, username, password_hash, status) "
                  "VALUES (?, ?, 'x', 1)", (str(user_id), f"{NS}u-{user_id}"))
        c.execute("UPDATE grape_accounts SET password_hash='x' WHERE id=?", (str(user_id),))
        db.commit()


def _cred_token(user_id, provider):
    from src.domains.mgmt.user.db import get_credential
    return str((get_credential(user_id, f"{provider}_pat") or {}).get("token", "") or "")



def test_legacy_pat_row_moved_to_credential_domain_channel_unconfigured():
    from src.domains.mgmt.user.db import set_meta_value
    uid, prov, tok = f"{NS}m1", "zznch", "legacy-pat-secret"
    set_meta_value(f"oauth_{prov}_client_id", "")
    assert create_external_identity(uid, prov, f"{NS}e1", "legacy-login",
                                    access_token=tok)
    backfill_pat_identity_tokens()
    row = _raw(uid, prov)
    assert row[0] in ("", None), "搬家后 ei token 未清空"
    assert _cred_token(uid, prov) == tok, "token 未搬入凭据域=断供"
    assert _ident(uid, prov)["has_oauth_token"] is False
    meta = json.loads(row[3] or "{}")
    assert meta.get("source") == "pat", "归属标缺失（排查锚点）"


def test_oauth_trace_row_preserved():
    uid, prov = f"{NS}m2", "zznch"
    assert create_external_identity(uid, prov, f"{NS}e2", "lg",
                                    access_token="oauth-tok", refresh_token="ref-tok",
                                    expires_in=3600)
    backfill_pat_identity_tokens()
    row = _raw(uid, prov)
    assert row[0] and row[1], "OAuth 痕迹行被误动"
    assert _ident(uid, prov)["has_oauth_token"] is True
    assert _cred_token(uid, prov) == "", "OAuth token 被误搬入 PAT 域"


def test_equal_copy_row_cleared_not_duplicated():
    from src.domains.mgmt.user.db import set_credential
    uid, prov, tok = f"{NS}m3", "zznch", "same-pat"
    set_credential(uid, f"{prov}_pat", {"token": tok, "login": "lg"})
    assert create_external_identity(uid, prov, f"{NS}e3", "lg", access_token=tok)
    backfill_pat_identity_tokens()
    row = _raw(uid, prov)
    assert row[0] in ("", None), "等值副本场景 ei 未清"
    assert _cred_token(uid, prov) == tok, "副本被改写"


def test_ambiguous_row_conservatively_kept():
    from src.domains.mgmt.user.db import set_meta_value
    uid, prov = f"{NS}m4", "zzcfg"
    set_meta_value(f"oauth_{prov}_client_id", "client-xyz")
    assert create_external_identity(uid, prov, f"{NS}e4", "lg", access_token="maybe-oauth")
    backfill_pat_identity_tokens()
    row = _raw(uid, prov)
    assert row[0], "歧义行被误动（可能是真 OAuth）"
    assert _ident(uid, prov)["has_oauth_token"] is True


def test_backfill_idempotent():
    uid, prov, tok = f"{NS}m5", "zznch", "pat-idem"
    assert create_external_identity(uid, prov, f"{NS}e5", "lg", access_token=tok)
    backfill_pat_identity_tokens()
    snap1 = (_raw(uid, prov), _cred_token(uid, prov))
    backfill_pat_identity_tokens()
    snap2 = (_raw(uid, prov), _cred_token(uid, prov))
    assert snap1 == snap2, "二次回填状态漂移（幂等破坏）"



def test_get_user_token_for_pat_tier_hits_after_move():
    from src.api.deps import get_user_token_for
    uid, prov, tok = f"{NS}s1", "zznch", "supply-pat"
    assert create_external_identity(uid, prov, f"{NS}e6", "lg", access_token=tok)
    backfill_pat_identity_tokens()
    assert get_user_token_for("", user_id=uid, provider=prov) == tok, \
        "搬家后统一入口取不到 token=断供"


def test_get_user_token_for_pat_priority_over_ei():
    from src.api.deps import get_user_token_for
    uid, prov = f"{NS}s2", "zznch"
    assert create_external_identity(uid, prov, f"{NS}e7", "lg",
                                    access_token="oauth-tok", refresh_token="r",
                                    expires_in=3600)
    from src.domains.mgmt.user.db import set_credential
    set_credential(uid, f"{prov}_pat", {"token": "explicit-pat", "login": "lg"})
    assert get_user_token_for("", user_id=uid, provider=prov) == "explicit-pat"


def test_oauth_fallback_preserved_when_pat_configured_on_top():
    from src.domains.mgmt.auth.grape_account_db import update_external_identity_tokens
    uid, prov = f"{NS}s3", "zznch"
    assert create_external_identity(uid, prov, f"{NS}e8", "lg",
                                    access_token="oauth-tok", refresh_token="ref",
                                    expires_in=3600)
    assert update_external_identity_tokens(uid, prov, access_token="",
                                           external_name="lg2")
    row = _raw(uid, prov)
    assert row[0] and row[1], "OAuth token/refresh 被清——清除 PAT 后无回落，能力丢失"
    assert _ident(uid, prov)["has_oauth_token"] is True



def test_structural_dedicated_path_writes_credential_domain():
    from pathlib import Path
    src = Path("src/domains/mgmt/routes/settings.py").read_text(encoding="utf-8")
    for var, plat in (("_gc_tok", "gitcode"), ("_gh_tok", "github")):
        import re
        for m in re.finditer(r"update_external_identity_tokens\([^;]*?\)\n", src, re.S):
            seg = m.group(0)
            if plat in seg and "access_token=\"\"" not in seg:
                assert var not in seg, \
                    f"{plat} 专用路径仍把明文 token 实参写进 ei（解耦回潮）: {seg[:120]}"
        assert f'{plat}_pat"' in src, f"{plat} 缺凭据域写入"



def _wipe_user_repos():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_repos WHERE user_id LIKE ?", (f"{NS}%",))
        db.commit()


def _seed_user_repo(user_id, provider):
    rk = f"{provider}:owner/repo-{user_id}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR IGNORE INTO user_repos (user_id, repo_key) VALUES (?, ?)",
                  (str(user_id), rk))
        db.commit()
    return rk


def _user_repo_count(user_id, provider):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM user_repos WHERE user_id=? AND repo_key LIKE ?",
                  (str(user_id), f"{provider}:%"))
        return c.fetchone()[0]


def test_cascade_clear_without_oauth_full_unbind():
    from src.domains.mgmt.routes.settings import _cascade_pat_clear
    uid, prov = f"{NS}c1", "zznch"
    set_credential(uid, f"{prov}_pat", {"token": "t1", "login": "lg"})
    assert create_external_identity(uid, prov, f"{NS}ce1", "lg")
    _ensure_password(uid)
    rk = _seed_user_repo(uid, prov)
    user = {"id": uid, "username": f"{NS}u1"}
    result = _cascade_pat_clear(user, prov)
    assert result["oauth_kept"] is False
    assert _ident(uid, prov) is None, "ei 归属行未删——仓库列表/绑定残留"
    assert _cred_token(uid, prov) == "", "PAT 凭据未清"
    assert _user_repo_count(uid, prov) == 0, "user_repos 缓存残留（实弹：清 PAT 后仓库仍可见）"
    _wipe_user_repos()


def test_cascade_clear_with_oauth_keeps_binding_and_fallback():
    from src.domains.mgmt.routes.settings import _cascade_pat_clear
    uid, prov = f"{NS}c2", "zznch"
    set_credential(uid, f"{prov}_pat", {"token": "t2", "login": "lg"})
    assert create_external_identity(uid, prov, f"{NS}ce2", "lg",
                                    access_token="oauth-tok", refresh_token="r",
                                    expires_in=3600)
    _ensure_password(uid)
    _seed_user_repo(uid, prov)
    user = {"id": uid, "username": f"{NS}u2"}
    result = _cascade_pat_clear(user, prov)
    assert result["oauth_kept"] is True
    ident = _ident(uid, prov)
    assert ident is not None and ident["has_oauth_token"] is True, \
        "OAuth 绑定被误删——清除 PAT 后无回落，能力丢失"
    assert _cred_token(uid, prov) == "", "PAT 凭据未清"
    assert _user_repo_count(uid, prov) == 1, "OAuth 在：仓库列表应保留（供给②接管）"
    _wipe_user_repos()
