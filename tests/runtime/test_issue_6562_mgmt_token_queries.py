"""Issue #6562：mgmt 侧 token 查询/批量改期原语的真库用例。

滑动续期（`sweep_extend_running_session_tokens`）依赖 `session_token_list_expiring`
按「token 自己的到期时间」取数；任务终态批量作废依赖 `session_token_set_expiry_by_prefix`
的前缀转义。这两条 SQL 一旦写错，续期会饿死或误伤别的会话，所以在这里用真表验证。
"""
from __future__ import annotations

import uuid

import pytest

import src.domains.mgmt.public as mgmt
from src.kernel.session_manager import db, db_lock


def _insert(key: str, expires_at: int, kind: str = "session") -> None:
    with db_lock:
        db.cursor().execute(
            "INSERT INTO session_api_tokens"
            "(session_key, repo_key, agent_type, user_id, token_sha256, expires_at, kind)"
            " VALUES (?,?,?,?,?,?,?)",
            (key, "r", "a", "0", "sha-" + key, int(expires_at), kind))
        db.commit()


def _cleanup(prefix: str) -> None:
    with db_lock:
        db.cursor().execute(
            "DELETE FROM session_api_tokens WHERE session_key LIKE ?", (prefix + "%",))
        db.commit()


@pytest.fixture()
def tag():
    t = "t6562-" + uuid.uuid4().hex[:8]
    _cleanup(t)
    try:
        yield t
    finally:
        _cleanup(t)


def test_list_expiring_orders_by_expiry_and_filters_kind(tag):
    _insert(f"{tag}-late", 900, kind="session")
    _insert(f"{tag}-early", 100, kind="session")
    _insert(f"{tag}-mid", 500, kind="session")
    _insert(f"{tag}-other-kind", 100, kind="gitcredential")
    _insert(f"{tag}-beyond", 5000, kind="session")

    rows = mgmt.session_token_list_expiring(1000, limit=2000)
    keys = [str(r[0]) for r in rows if str(r[0]).startswith(tag)]

    assert keys == [f"{tag}-early", f"{tag}-mid", f"{tag}-late"]
    assert f"{tag}-other-kind" not in keys   # 续期只针对会话 token
    assert f"{tag}-beyond" not in keys        # 窗口外的不取


def test_list_expiring_respects_limit(tag):
    for i in range(5):
        _insert(f"{tag}-{i}", 100 + i)
    rows = mgmt.session_token_list_expiring(1000, limit=2)
    keys = [str(r[0]) for r in rows if str(r[0]).startswith(tag)]
    assert keys == [f"{tag}-0", f"{tag}-1"]


def test_set_expiry_by_prefix_escapes_like_wildcards(tag):
    """前缀里的 % / _ / ! 必须按字面匹配，不能当成 LIKE 通配。"""
    _insert(f"{tag}%x-hit", 10)
    _insert(f"{tag}%x-hit2", 10)
    _insert(f"{tag}ax-miss", 10)     # `a` 不能被 `%` 通配吞掉
    _insert(f"{tag}_ux-hit", 10)
    _insert(f"{tag}xux-miss", 10)    # `x` 不能被 `_` 通配吞掉

    n = mgmt.session_token_set_expiry_by_prefix(f"{tag}%x", 777)
    assert n == 2, n
    n2 = mgmt.session_token_set_expiry_by_prefix(f"{tag}_ux", 888)
    assert n2 == 1, n2

    with db_lock:
        cur = db.cursor()
        rows = dict(cur.execute(
            "SELECT session_key, expires_at FROM session_api_tokens "
            "WHERE session_key LIKE ?", (tag + "%",)).fetchall())
    assert rows[f"{tag}%x-hit"] == 777 and rows[f"{tag}%x-hit2"] == 777
    assert rows[f"{tag}ax-miss"] == 10
    assert rows[f"{tag}_ux-hit"] == 888
    assert rows[f"{tag}xux-miss"] == 10