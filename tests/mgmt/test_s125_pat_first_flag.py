import os
import uuid

import pytest

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user import db as udb

from src.domains.mgmt.vcs import GenericVcsProvider
from src.domains.runtime.vcs.platform_card import get_platform_card


def _mk_user_with_pat():
    from src.domains.mgmt.auth.grape_account_db import create_grape_account
    uname = "s125_" + uuid.uuid4().hex[:6]
    u = create_grape_account(username=uname, email=f"{uname}@test.local", password="pw123")
    uid = u["id"]
    udb.set_credential(uid, "gitee_pat", {"token": "pat_tok_s125"})
    return uid, uname


def _cleanup(uid, uname):
    with db_lock:
        db.execute("DELETE FROM user_credentials WHERE user_id=?", (uid,))
        db.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        db.execute("DELETE FROM unified_user_mapping WHERE gitcode_user=?", (uname,))
        db.commit()


def _provider():
    card = get_platform_card("gitee")
    assert card is not None, "gitee 内置卡缺失（测试前置）"
    return GenericVcsProvider(card)


def _patch_oauth(monkeypatch, token: str):
    monkeypatch.setattr(
        "src.api.deps.get_user_token_for",
        lambda username, user_id=0, provider="gitee": token)


class TestPatFirstOrder:
    def test_uc29_1_pat_wins_when_present(self, monkeypatch):
        uid, uname = _mk_user_with_pat()
        try:
            _patch_oauth(monkeypatch, "oauth_tok")
            tok = _provider().fetch_user_token("u", uid)
            assert tok == "pat_tok_s125"
        finally:
            _cleanup(uid, uname)

    def test_uc29_2_pat_miss_falls_back_oauth(self, monkeypatch):
        uid, uname = _mk_user_with_pat()
        try:
            with db_lock:
                db.execute("DELETE FROM user_credentials WHERE user_id=? AND provider='gitee_pat'", (uid,))
                db.commit()
            _patch_oauth(monkeypatch, "oauth_tok")
            tok = _provider().fetch_user_token("u", uid)
            assert tok == "oauth_tok"
        finally:
            _cleanup(uid, uname)

    def test_uc29_3_both_empty_returns_empty(self, monkeypatch):
        uid, uname = _mk_user_with_pat()
        try:
            with db_lock:
                db.execute("DELETE FROM user_credentials WHERE user_id=?", (uid,))
                db.commit()
            _patch_oauth(monkeypatch, "")
            tok = _provider().fetch_user_token("u", uid)
            assert tok == ""
        finally:
            _cleanup(uid, uname)

    def test_uc29_4_hit_level_logged(self, monkeypatch, caplog):
        import logging
        uid, uname = _mk_user_with_pat()
        try:
            _patch_oauth(monkeypatch, "oauth_tok")
            with caplog.at_level(logging.INFO):
                _provider().fetch_user_token("u", uid)
            assert any("level=pat" in m for m in caplog.messages)
        finally:
            _cleanup(uid, uname)
