from __future__ import annotations

import ast
import inspect
import textwrap

import pytest

from src.domains.runtime import public as rt
from src.domains.runtime.public import set_meta_value_any
from src.kernel.session_manager import db, db_lock

KEY = "probe:meta_upsert_idem"


def _ensure_meta_table() -> None:
    with db_lock:
        c = db.cursor()
        c.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        db.commit()


def _body_source(fn) -> str:
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    node = tree.body[0]
    if (node.body and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)):
        node.body = node.body[1:]
    return ast.unparse(node)


def _rows(key: str) -> list:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT key, value FROM meta WHERE key=?", (key,))
        return c.fetchall()


@pytest.fixture()
def clean_key():
    _ensure_meta_table()
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key=?", (KEY,))
        db.commit()
    yield KEY
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key=?", (KEY,))
        db.commit()


def test_s1_same_value_rewrite_twice_keeps_single_row(clean_key):
    payload = '{"gitee": {"auth_url": "https://gitee.com/oauth/authorize"}}'
    set_meta_value_any(clean_key, payload)
    set_meta_value_any(clean_key, payload)

    rows = _rows(clean_key)
    assert len(rows) == 1
    assert rows[0][1] == payload


def test_s2_value_change_updates_in_place(clean_key):
    set_meta_value_any(clean_key, "v1")
    set_meta_value_any(clean_key, "v2")

    rows = _rows(clean_key)
    assert len(rows) == 1 and rows[0][1] == "v2"


def test_s3_source_never_uses_rowcount():
    src = _body_source(set_meta_value_any)
    assert "rowcount" not in src, "set_meta_value_any 又用 rowcount 判存在性了"
    sql = rt._ANY_QUERIES.get("meta_upsert") or ""
    assert "ON CONFLICT(" in sql and "DO UPDATE" in sql, "meta upsert 必须走 ON CONFLICT"
    assert "`key`" in sql, "key 是 MySQL 保留字，SQL 里应显式加反引号"
    assert "excluded.value" in sql


def test_s4_oauth_providers_no_longer_writes_meta():
    from src.domains.mgmt.user import db as udb

    src = _body_source(udb._sync_providers_from_config)
    for banned in ("set_meta_value_any", "set_meta_if_absent", "oauth_providers_config"):
        assert banned not in src, f"_sync_providers_from_config 仍在写 meta（{banned}）"
    assert "grape_t_oauth_channels" in inspect.getsource(udb._sync_providers_from_config)
