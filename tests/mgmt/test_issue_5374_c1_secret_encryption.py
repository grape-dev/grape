from __future__ import annotations

import re

import pytest

from src.kernel.session_manager import db, db_lock

_PREFIX = "enc5374"
_ENVELOPE_RE = re.compile(r"^[A-Za-z0-9_-]+:[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+$")


@pytest.fixture(autouse=True)
def _clean():
    _purge()
    yield
    _purge()


def _purge():
    from src.domains.mgmt.user.db import _mg_db
    with db_lock:
        c = _mg_db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key LIKE ?", (f"%{_PREFIX}%",))
        try:
            c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key LIKE ?",
                      (f"%{_PREFIX}%",))
        except Exception:
            pass
        try:
            c.execute("DELETE FROM user_repos WHERE repo_key LIKE ?", (f"%{_PREFIX}%",))
        except Exception:
            pass
        _mg_db.commit()


def _rk(tag: str, provider: str = "github") -> str:
    return f"{provider}:o/{_PREFIX}-{tag}"


def _raw(repo_key: str) -> str:
    from src.domains.mgmt.user.db import _mg_db
    with db_lock:
        c = _mg_db.cursor()
        c.execute("SELECT webhook_secret FROM managed_repos WHERE repo_key=?", (repo_key,))
        row = c.fetchone()
    return (row[0] if row else "") or ""


def _insert_plaintext(repo_key: str, secret: str):
    from src.domains.mgmt.user.db import _mg_db
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, webhook_secret) VALUES (?,?,?,?,?,?)",
            (repo_key, "o", _PREFIX, f"o/{_PREFIX}", 0, secret))
        _mg_db.commit()



def test_add_managed_repo_writes_envelope_and_reads_plaintext():
    from src.domains.mgmt.user.db import add_managed_repo, get_webhook_secret

    rk = _rk("write")
    add_managed_repo(rk, "o", _PREFIX, webhook_id=1, webhook_secret="S-plain-in")

    raw = _raw(rk)
    assert _ENVELOPE_RE.match(raw), f"库里必须是 kid:nonce:ct 信封：{raw!r}"
    assert get_webhook_secret(rk) == "S-plain-in"


def test_add_managed_repo_does_not_double_encrypt_existing():
    from src.domains.mgmt.user.db import add_managed_repo

    rk = _rk("no-double")
    add_managed_repo(rk, "o", _PREFIX, webhook_id=1, webhook_secret="S-old")
    first = _raw(rk)
    add_managed_repo(rk, "o", _PREFIX, webhook_id=2)
    assert _raw(rk) == first, "保留分支改写了已存密文（二次加密）"


def test_set_managed_repo_webhook_secret_readback_compares_plaintext():
    from src.domains.mgmt.user.db import (add_managed_repo, get_webhook_secret,
                                          set_managed_repo_webhook_secret)

    rk = _rk("set")
    add_managed_repo(rk, "o", _PREFIX, webhook_id=1)
    assert set_managed_repo_webhook_secret(rk, "S-set", actor_user_id="u-1") is True
    assert _ENVELOPE_RE.match(_raw(rk)), "set 也必须落密文"
    assert get_webhook_secret(rk) == "S-set", "回读比对须解密后再比，否则永远不一致"


def test_degraded_secret_update_leaves_no_false_audit(monkeypatch):
    import sqlite3

    from src.domains.mgmt.user import db as mgmt_db

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE managed_repos (repo_key TEXT PRIMARY KEY, repo_owner TEXT DEFAULT '', "
        "repo_name TEXT DEFAULT '', full_name TEXT DEFAULT '', webhook_id INTEGER DEFAULT 0, "
        "dev_scene TEXT DEFAULT '', bot_gitcode_token TEXT DEFAULT '', "
        "gitcode_webhook_token TEXT DEFAULT '', bot_username TEXT DEFAULT '', "
        "github_webhook_token TEXT DEFAULT '', bot_github_token TEXT DEFAULT '', "
        "webhook_secret TEXT DEFAULT '', host_user_id TEXT DEFAULT '', org_id TEXT DEFAULT '')")
    conn.execute("INSERT INTO managed_repos (repo_key, webhook_secret) VALUES (?, ?)",
                 ("github:o/degraded", ""))
    conn.commit()

    class _Cursor:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *a):
            if "webhook_secret=?" in sql:
                raise sqlite3.OperationalError("no such column: webhook_secret")
            return self._real.execute(sql, *a)

        def __getattr__(self, name):
            return getattr(self._real, name)

    class _Conn:
        def cursor(self):
            return _Cursor(conn.cursor())

        def commit(self):
            return conn.commit()

    monkeypatch.setattr(mgmt_db, "_mg_db", _Conn())
    rows = []
    monkeypatch.setattr(mgmt_db, "_audit_managed_secret_change",
                        lambda rk, before, after: rows.append((rk, before, after)))

    mgmt_db.add_managed_repo("github:o/degraded", "o", "degraded",
                             webhook_id=1, webhook_secret="S-NOT-STORED")
    changed = [r for r in rows if r[1] != r[2]]
    assert changed == [], f"写入降级时不得声称密钥已写：{changed}"



def test_legacy_plaintext_row_still_readable():
    from src.domains.mgmt.user.db import get_webhook_secret, get_webhook_token_by_repo

    rk = _rk("legacy")
    _insert_plaintext(rk, "S-legacy-plain")
    assert get_webhook_secret(rk) == "S-legacy-plain"
    assert get_webhook_token_by_repo(f"o/{_PREFIX}-legacy", provider="github") == "S-legacy-plain"


def test_missing_kid_fails_closed_without_leaking_value(caplog):
    from src.domains.contracts.local.mgmt_local import MgmtServiceLocal
    from src.domains.mgmt.user.db import (get_webhook_secret,
                                          get_webhook_secret_by_repo_key_any,
                                          get_webhook_verify_token)

    rk = _rk("nokid")
    bad = "deadkid:AAAAAAAAAAAAAAAA:AAAAAAAAAAAAAAAA"
    _insert_plaintext(rk, bad)

    with caplog.at_level("WARNING"):
        assert get_webhook_secret(rk) == ""
        assert get_webhook_verify_token(rk) == ""
        assert get_webhook_secret_by_repo_key_any(f"o/{_PREFIX}-nokid", provider="github") == ""
        assert MgmtServiceLocal().get_repo_webhook_config(rk)["webhook_token"] == ""

    assert bad not in caplog.text and "deadkid" not in caplog.text


def test_verify_token_bad_webhook_envelope_falls_back_to_legacy_bot_token(monkeypatch):
    from src.domains.mgmt.user import db as mgmt_db

    rk = _rk("badwt")
    bad = "deadkid:AAAAAAAAAAAAAAAA:AAAAAAAAAAAAAAAA"
    with db_lock:
        c = mgmt_db._mg_db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, webhook_secret, github_webhook_token) VALUES (?,?,?,?,?,?,?)",
            (rk, "o", _PREFIX, f"o/{_PREFIX}", 1, "", bad))
        mgmt_db._mg_db.commit()
    monkeypatch.setattr(mgmt_db, "get_repo_bot_token_no_global",
                        lambda repo_key: "OLD-BOT-TOKEN")
    assert mgmt_db.get_webhook_verify_token(rk) == "OLD-BOT-TOKEN"



def test_all_read_paths_agree_on_plaintext():
    from src.domains.contracts.local.mgmt_local import MgmtServiceLocal
    from src.domains.mgmt.user.db import (add_managed_repo, get_webhook_secret,
                                          get_webhook_secret_by_repo_key_any,
                                          get_webhook_token_by_repo,
                                          get_webhook_verify_token)

    rk = _rk("all", provider="gitcode")
    full = f"o/{_PREFIX}-all"
    add_managed_repo(rk, "o", _PREFIX, webhook_id=7, webhook_secret="S-contract")

    assert get_webhook_secret(rk) == "S-contract"
    assert get_webhook_verify_token(rk) == "S-contract"
    assert get_webhook_token_by_repo(full, provider="gitcode") == "S-contract"
    assert get_webhook_token_by_repo(full) == "S-contract"
    assert get_webhook_secret_by_repo_key_any(full, provider="gitcode") == "S-contract"

    cfg = MgmtServiceLocal().get_repo_webhook_config(rk)
    assert cfg["webhook_token"] == "S-contract", f"runtime 验签契约必须回明文：{cfg}"
    assert cfg["webhook_secret_source"] == "webhook_secret"


def test_global_swap_encodes_before_db_write():
    import inspect

    from src.domains.mgmt.admin import config_store

    src_text = inspect.getsource(config_store.global_bot_token_swap)
    assert "_encode_webhook_secret as _enc_ws" in src_text, "换发路径必须加密后才落库"
    assert "_wh_secret_db" in src_text, "落库参数与写 hook 的明文密文必须分开"

def test_get_managed_repos_decrypts_legacy_token_columns():
    from src.domains.mgmt.user.db import (
        _encrypt_repo_secret, _mg_db, db_lock, get_managed_repos,
    )

    rk = _rk("managed")
    uid = 987654321
    with db_lock:
        c = _mg_db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, bot_gitcode_token, gitcode_webhook_token, bot_username, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (rk, "o", _PREFIX, f"o/{_PREFIX}", 0,
             _encrypt_repo_secret("BOT-PLAIN"), _encrypt_repo_secret("HOOK-PLAIN"),
             "bot", "2026-12-19 00:00:00"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES (?,?,?,?,?,?)", (uid, rk, "o", _PREFIX, 1, 1))
        _mg_db.commit()

    row = next(r for r in get_managed_repos(uid) if r["repo_key"] == rk)
    assert row["bot_gitcode_token"] == "BOT-PLAIN"
    assert row["gitcode_webhook_token"] == "HOOK-PLAIN"
