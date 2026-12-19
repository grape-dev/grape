"""2026-12-19 批次 2：退役列清理 + 会话令牌加密（#5 家族收口）回归锁。

覆盖：
- T1 scrub_retired_plaintext_credentials：清空非空值、幂等、dry-run 不写
- T2 encrypt_session_repo_tokens：明文就地加密、密文跳过、解密回环、幂等
- T3 写侧 _enc_session_token：非空→密文，空串直通
- T4 读侧 _decrypt_session_token：明文直通 / 密文解密 / 坏信封→空串
"""
from __future__ import annotations

import sqlite3

import pytest


@pytest.fixture()
def rt_db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, repo_gitcode_token TEXT DEFAULT '')")
    conn.execute(
        "CREATE TABLE user_accounts (id TEXT PRIMARY KEY, gitcode_api_token TEXT DEFAULT '',"
        " github_api_token TEXT DEFAULT '')")
    conn.execute(
        "CREATE TABLE devops_agent_session (id TEXT PRIMARY KEY, repo_gitcode_token TEXT DEFAULT '')")
    from src.kernel import session_manager

    monkeypatch.setattr(session_manager, "db", conn, raising=False)
    try:
        yield conn
    finally:
        conn.close()


# ===== T1 退役列清理 =====

def test_scrub_clears_retired_columns_and_is_idempotent(monkeypatch, rt_db):
    from src.domains.runtime.migrations.scrub_retired_plaintext_credentials import (
        scrub_retired_plaintext_credentials as scrub,
    )

    rt_db.execute("INSERT INTO agent_tasks (id, repo_gitcode_token) VALUES ('t1','tok-a'),('t2','tok-b')")
    rt_db.execute("INSERT INTO user_accounts (id, gitcode_api_token, github_api_token) "
                  "VALUES ('u1','pat-1','gh-1')")
    rt_db.commit()

    rep = scrub(dry_run=True)
    assert rep["per_target"]["agent_tasks.repo_gitcode_token"] == 2
    assert rt_db.execute("SELECT COUNT(*) FROM agent_tasks WHERE repo_gitcode_token!=''").fetchone()[0] == 2

    rep = scrub()
    assert rep["scrubbed"] == 2
    # 死表一行不动（本迁移不写死表）
    assert rt_db.execute("SELECT gitcode_api_token FROM user_accounts WHERE id='u1'").fetchone()[0] == "pat-1"
    assert rt_db.execute("SELECT COUNT(*) FROM agent_tasks WHERE repo_gitcode_token!=''").fetchone()[0] == 0

    rep2 = scrub()
    assert rep2["scrubbed"] == 0


def test_scrub_reports_missing_targets(monkeypatch, rt_db):
    from src.domains.runtime.migrations.scrub_retired_plaintext_credentials import (
        scrub_retired_plaintext_credentials as scrub,
    )

    rt_db.execute("DROP TABLE agent_tasks")
    rep = scrub()
    assert "agent_tasks.repo_gitcode_token" in rep["missing"]


def test_dead_table_retirement_is_dry_run_by_default(monkeypatch, rt_db):
    from src.domains.runtime.migrations.dead_table_retirement import drop_dead_tables

    rep = drop_dead_tables(True)
    # 本测试库无这两张表：只报告存在性，不报错
    assert rep["dry_run"] is True and rep["dropped"] == []


# ===== T2 会话令牌加密迁移 =====

def test_encrypt_session_tokens_roundtrip_and_idempotent(monkeypatch, rt_db):
    from src.domains.mgmt.auth.credential_crypto import decrypt, is_ciphertext
    from src.domains.runtime.migrations.encrypt_session_repo_tokens import (
        encrypt_session_repo_tokens,
    )

    monkeypatch.setenv("JWT_SECRET", "z" * 40)
    rt_db.execute("INSERT INTO devops_agent_session (id, repo_gitcode_token) VALUES ('s1','plain-tok')")
    rt_db.execute("INSERT INTO devops_agent_session (id, repo_gitcode_token) VALUES ('s2','')")
    rt_db.commit()

    rep = encrypt_session_repo_tokens(dry_run=True)
    assert rep["scanned"] == 1 and rep["encrypted"] == 0

    rep = encrypt_session_repo_tokens()
    assert rep["encrypted"] == 1
    raw = rt_db.execute("SELECT repo_gitcode_token FROM devops_agent_session WHERE id='s1'").fetchone()[0]
    assert is_ciphertext(raw) and decrypt(raw) == "plain-tok"

    rep = encrypt_session_repo_tokens()
    assert rep["encrypted"] == 0 and rep["skipped"] == 1


# ===== T3/T4 读写接缝 =====

def test_enc_session_token_encrypts_and_passes_empty(monkeypatch):
    from src.domains.mgmt.auth.credential_crypto import decrypt, is_ciphertext
    from src.domains.runtime import public as rt_public

    monkeypatch.setenv("JWT_SECRET", "w" * 40)
    assert rt_public._enc_session_token("") == ""
    enc = rt_public._enc_session_token("tok-abc")
    assert is_ciphertext(enc) and decrypt(enc) == "tok-abc"


def test_decrypt_session_token_handles_plain_cipher_and_garbage(monkeypatch):
    from src.domains.mgmt.auth.credential_crypto import encrypt
    from src.domains.runtime.im.vod_handler_async import _decrypt_session_token

    monkeypatch.setenv("JWT_SECRET", "v" * 40)
    assert _decrypt_session_token("") == ""
    assert _decrypt_session_token(None) == ""
    assert _decrypt_session_token("plain-tok") == "plain-tok"
    assert _decrypt_session_token(encrypt("secret-tok")) == "secret-tok"
    # 坏信封 / 未知 kid：按空串（回落运行时现取），绝不把密文当 token
    assert _decrypt_session_token("no-such-kid:AAAA:BBBB") == ""

# ===== 2026-12-19 第三轮复核：清理迁移失败语义 / 会话 token fail-closed =====

def test_scrub_migration_is_runtime_owned():
    from src.domains.runtime.migrations.scrub_retired_plaintext_credentials import MIGRATION

    assert MIGRATION["domains"] == ("runtime",), "agent_tasks 归 runtime，不得在 mgmt 视图上假成功"


def test_scrub_propagates_update_error_instead_of_stamping(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE agent_tasks_base (id TEXT PRIMARY KEY, repo_gitcode_token TEXT DEFAULT '')")
    conn.execute("INSERT INTO agent_tasks_base (id, repo_gitcode_token) VALUES ('t1','tok')")
    conn.execute("CREATE VIEW agent_tasks AS SELECT id, repo_gitcode_token FROM agent_tasks_base")
    conn.commit()
    from src.kernel import session_manager
    monkeypatch.setattr(session_manager, "db", conn, raising=False)
    from src.domains.runtime.migrations.scrub_retired_plaintext_credentials import (
        scrub_retired_plaintext_credentials as scrub,
    )

    with pytest.raises(sqlite3.OperationalError):
        scrub()
    assert conn.execute("SELECT repo_gitcode_token FROM agent_tasks_base WHERE id='t1'").fetchone()[0] == "tok"


def test_enc_session_token_fails_closed_when_encrypt_unavailable(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    from src.domains.runtime import public as rt_public

    def _boom(value):
        raise RuntimeError("key ring unavailable")

    monkeypatch.setattr(mgmt_public, "repo_secret_encrypt", _boom)
    assert rt_public._enc_session_token("tok-abc") == "", "加密失败不得回落明文落库"

def test_scrub_and_session_probe_propagate_non_missing_db_error(monkeypatch):
    """探测遇到锁超时/连接错误不得伪装成「表不存在」后盖章。"""
    from contextlib import nullcontext
    import src.kernel.session_manager as sm
    from src.domains.runtime.migrations.scrub_retired_plaintext_credentials import (
        scrub_retired_plaintext_credentials as scrub,
    )
    from src.domains.runtime.migrations.encrypt_session_repo_tokens import (
        encrypt_session_repo_tokens,
    )
    from src.domains.runtime.migrations.dead_table_retirement import drop_dead_tables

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

    monkeypatch.setattr(sm, "db", _Db())
    monkeypatch.setattr(sm, "db_lock", nullcontext())
    with pytest.raises(sqlite3.OperationalError):
        scrub()
    with pytest.raises(sqlite3.OperationalError):
        encrypt_session_repo_tokens()
    with pytest.raises(sqlite3.OperationalError):
        drop_dead_tables(True)
