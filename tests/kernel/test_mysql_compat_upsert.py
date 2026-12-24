from __future__ import annotations

from src.kernel.mysql_compat import translate_sql

META_UPSERT = ("INSERT INTO meta (`key`, value) VALUES (?, ?) "
               "ON CONFLICT(`key`) DO UPDATE SET value=excluded.value")


def test_s1_meta_upsert_translates_to_duplicate_key_update():
    out = translate_sql(META_UPSERT)
    assert "ON DUPLICATE KEY UPDATE" in out, out
    assert "ON DUPLICATE `key`" not in out, "ON DUPLICATE KEY 被当成列名加了反引号"
    assert "VALUES(value)" in out
    assert "excluded." not in out


def test_s2_plain_meta_update_still_backticks_key_column():
    out = translate_sql("UPDATE meta SET value=? WHERE key=?")
    assert "WHERE `key`=%s" in out, out


def test_s3_session_token_upsert_regression():
    sql = ("INSERT INTO session_api_tokens (session_key, repo_key) VALUES (?, ?) "
           "ON CONFLICT(session_key) DO UPDATE SET repo_key=excluded.repo_key")
    out = translate_sql(sql)
    assert "ON DUPLICATE KEY UPDATE repo_key=VALUES(repo_key)" in out, out


def test_s4_primary_key_phrase_untouched():
    out = translate_sql("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    assert "PRIMARY KEY" in out
    assert "PRIMARY `key`" not in out
