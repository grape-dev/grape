import base64
import json
import os
import time
import uuid

import pytest

from src.kernel.session_manager import db, db_lock


def _mk_account(prefix="mpd"):
    from src.domains.mgmt.auth.grape_account_db import create_grape_account
    uname = f"{prefix}_{uuid.uuid4().hex[:8]}"
    acc = create_grape_account(username=uname, email="", password="pw")
    assert acc, "create_grape_account failed"
    return acc


def _mk_identity(uid, provider, external_id, access_token, refresh_token=""):
    from src.domains.mgmt.auth.grape_account_db import create_external_identity
    assert create_external_identity(uid, provider, str(external_id),
                                     external_login=f"l{external_id}",
                                     access_token=access_token,
                                     refresh_token=refresh_token)


def _set_oauth_credential(uid, provider, cfg: dict):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO user_credentials (user_id, provider, config_json, updated_at) "
            "VALUES (?,?,?,datetime('now'))",
            (uid, f"{provider}_oauth", json.dumps(cfg)))
        db.commit()


def _cleanup_credential(uid, provider):
    with db_lock:
        db.cursor().execute("DELETE FROM user_credentials WHERE user_id=? AND provider=?",
                            (uid, f"{provider}_oauth"))
        db.commit()



def test_s2_oauth_token_read_from_identity_only():
    from src.api.deps import get_user_token
    acc = _mk_account()
    _mk_identity(acc["id"], "gitcode", 90001, "at_s2_read")
    assert get_user_token(acc["username"]) == "at_s2_read"
    _cleanup_credential(acc["id"], "gitcode")


def test_s2_github_token_read_from_identity_only():
    from src.api.deps import get_user_github_token
    acc = _mk_account()
    _mk_identity(acc["id"], "github", 90002, "gh_s2_read")
    assert get_user_github_token(acc["username"]) == "gh_s2_read"



def test_s3_no_refresh_token_skips_refresh_even_if_expired():
    from src.api.deps import get_user_token_with_refresh
    acc = _mk_account()
    _mk_identity(acc["id"], "gitcode", 90003, "at_s3_pat", refresh_token="")
    _set_oauth_credential(acc["id"], "gitcode", {
        "gitcode_id": "90003", "access_token": "at_s3_pat",
        "refresh_token": "", "token_expires_at": int(time.time()) - 600,
    })
    assert get_user_token_with_refresh(acc["username"], user_id=acc["id"]) == "at_s3_pat"
    _cleanup_credential(acc["id"], "gitcode")



def test_s8_basic_auth_scheme_is_x_access_token():
    from src.domains.runtime.engine.repogit import _basic_auth
    tok = "tok_s8"
    assert _basic_auth(tok) == base64.b64encode(f"x-access-token:{tok}".encode()).decode()


def test_s8_clone_url_gitcode_and_github():
    from src.domains.runtime.engine.repogit import clone_url_for
    assert clone_url_for("gitcode:o/r") == "https://gitcode.com/o/r.git"
    assert clone_url_for("github:o/r") == "https://github.com/o/r.git"


def test_s8_askpass_token_env_chain_order():
    from src.domains.runtime.engine.repogit import _write_askpass
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p_gh = _write_askpass(td, "github:o/r")
        s_gh = open(p_gh).read()
        assert "BOT_GITHUB_TOKEN" in s_gh and "USER_GITHUB_TOKEN" in s_gh
        assert s_gh.index("BOT_GITHUB_TOKEN") < s_gh.index("BOT_TOKEN")
        p_gc = _write_askpass(td, "gitcode:o/r")
        s_gc = open(p_gc).read()
        assert s_gc.index("BOT_GITCODE_TOKEN") < s_gc.index("BOT_TOKEN")
        assert "echo" in s_gc and "x-access-token" not in s_gc



def _detect_k4_mismatches() -> list:
    mismatches = []
    with db_lock:
        rows = db.cursor().execute(
            "SELECT user_id, config_json FROM user_credentials "
            "WHERE provider='gitcode_oauth'").fetchall()
    for user_id, raw in rows:
        try:
            cfg = json.loads(raw or "{}")
        except Exception:
            continue
        gid = str(cfg.get("gitcode_id") or "")
        if not gid or not cfg.get("access_token"):
            continue
        with db_lock:
            owner = db.cursor().execute(
                "SELECT grape_user_id FROM external_identities "
                "WHERE provider='gitcode' AND external_id=? AND status IN (1,4) LIMIT 1",
                (gid,)).fetchone()
        if owner and owner[0] != user_id:
            mismatches.append({"credential_user_id": user_id,
                               "current_owner_id": owner[0],
                               "gitcode_id": gid})
    return mismatches


def test_s22_k4_mismatch_detect_report_only():
    acc_new = _mk_account()
    _mk_identity(acc_new["id"], "gitcode", 90022, "at_new")
    legacy_uid = f"legacy-{acc_new['id']}"
    _set_oauth_credential(legacy_uid, "gitcode", {
        "gitcode_id": "90022", "access_token": "at_legacy",
        "refresh_token": "rt_legacy",
    })
    try:
        before = db.cursor().execute(
            "SELECT COUNT(*) FROM user_credentials WHERE provider='gitcode_oauth'").fetchone()[0]
        report = _detect_k4_mismatches()
        assert any(r["gitcode_id"] == "90022" and r["credential_user_id"] == legacy_uid
                   and r["current_owner_id"] == acc_new["id"] for r in report), report
        after = db.cursor().execute(
            "SELECT COUNT(*) FROM user_credentials WHERE provider='gitcode_oauth'").fetchone()[0]
        assert before == after
        row = db.cursor().execute(
            "SELECT config_json FROM user_credentials WHERE user_id=? AND provider='gitcode_oauth'",
            (legacy_uid,)).fetchone()
        assert row and json.loads(row[0])["access_token"] == "at_legacy"
    finally:
        _cleanup_credential(legacy_uid, "gitcode")


def test_s22_k4_no_mismatch_when_owner_matches():
    acc = _mk_account()
    _mk_identity(acc["id"], "gitcode", 90023, "at_ok")
    _set_oauth_credential(acc["id"], "gitcode", {
        "gitcode_id": "90023", "access_token": "at_ok", "refresh_token": ""})
    try:
        report = [r for r in _detect_k4_mismatches() if r["gitcode_id"] == "90023"]
        assert report == []
    finally:
        _cleanup_credential(acc["id"], "gitcode")



def test_s5_structure_guard_k1_k4_symbols_removed():
    K1_SYM = "get_user_github_token_with_refresh"
    K1_ALLOWED = {("api/deps.py", 1)}
    hits = []
    for root, _dirs, files in os.walk(os.path.join(os.path.dirname(__file__), "..", "..", "src")):
        for fn in files:
            if not fn.endswith(".py"):
                continue
            path = os.path.join(root, fn)
            rel = os.path.relpath(path, os.path.join(os.path.dirname(__file__), "..", "..", "src")).replace(os.sep, "/")
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
            for sym in ("get_user_github_token_with_refresh",
                        "_get_gitcode_credential_by_gitcode_id"):
                n = text.count(sym)
                if not n:
                    continue
                if sym == K1_SYM and (rel, n) in K1_ALLOWED:
                    continue
                hits.append(f"{path}: {sym} x{n}")
    assert hits == [], "K1/K4 符号残留：\n" + "\n".join(hits)
