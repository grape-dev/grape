from __future__ import annotations

import hashlib
import uuid

import pytest

from src.domains.mgmt.public import session_token_insert, session_token_rotate
from src.kernel.auth_sdk.auth_token import issue_session_token
from src.kernel.session_manager import db, db_lock

REPO_KEY = "gitcode:idem/r"
KEY_PREFIX = "idem:test:"


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _rows(session_key: str) -> list:
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT session_key, repo_key, agent_type, token_sha256, expires_at "
            "FROM session_api_tokens WHERE session_key=?",
            (session_key,),
        )
        return c.fetchall()


@pytest.fixture()
def unique_session_key_index():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 'idem:test:%'")
        try:
            c.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uniq_session_key_probe "
                "ON session_api_tokens(session_key)"
            )
        except Exception:
            pass
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 'idem:test:%'")
        try:
            c.execute("DROP INDEX IF EXISTS uniq_session_key_probe")
        except Exception:
            pass
        db.commit()


@pytest.fixture()
def no_unique_session_key_index():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 'multi:test:%'")
        for _idx in ("uniq_session_key", "uniq_session_key_probe"):
            try:
                c.execute(f"DROP INDEX IF EXISTS {_idx}")
            except Exception:
                pass
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM session_api_tokens WHERE session_key LIKE 'multi:test:%'")
        db.commit()


def test_rotate_twice_keeps_single_row(unique_session_key_index):
    key = KEY_PREFIX + uuid.uuid4().hex
    now = 1_700_000_000

    session_token_rotate(key, REPO_KEY, "issue", "42", _sha("tk-first"), now + 600, now)
    session_token_rotate(key, REPO_KEY, "issue", "42", _sha("tk-second"), now + 900, now)

    rows = _rows(key)
    assert len(rows) == 1, f"同一 session_key 应恒定 1 行，实际 {len(rows)}"
    assert rows[0][3] == _sha("tk-second"), "应覆盖为最新 token_sha256"
    assert int(rows[0][4]) == now + 900, "expires_at 应更新为最新值"


def test_issue_session_token_twice_is_idempotent(unique_session_key_index):
    key = KEY_PREFIX + uuid.uuid4().hex

    first = issue_session_token(session_key=key, repo_key=REPO_KEY, agent_type="issue", user_id="42")
    second = issue_session_token(session_key=key, repo_key=REPO_KEY, agent_type="issue", user_id="42")

    assert first and second and first != second
    rows = _rows(key)
    assert len(rows) == 1, f"重复签发应幂等，实际 {len(rows)} 行"
    assert rows[0][3] == _sha(second), "库里应只保留最新 token 的 sha256"


def test_rotate_and_insert_mixed_same_key_no_conflict(unique_session_key_index):
    key = KEY_PREFIX + uuid.uuid4().hex
    now = 1_700_000_500

    session_token_insert(key, REPO_KEY, "issue", "42", _sha("tk-a"), now + 300)
    session_token_rotate(key, REPO_KEY, "issue", "42", _sha("tk-b"), now + 600, now)
    session_token_insert(key, REPO_KEY, "issue", "42", _sha("tk-c"), now + 900)

    rows = _rows(key)
    assert len(rows) == 1
    assert rows[0][3] == _sha("tk-c")


def test_insert_returns_row_id_on_upsert(unique_session_key_index):
    key = KEY_PREFIX + uuid.uuid4().hex
    first_id = session_token_insert(key, REPO_KEY, "issue", "42", _sha("tk-x"), 1_700_001_000)
    second_id = session_token_insert(key, REPO_KEY, "issue", "42", _sha("tk-y"), 1_700_001_100)
    assert first_id > 0 and second_id == first_id, "upsert 后应返回同一行 id，保证调用方契约不变"


def test_same_value_rewrite_twice_keeps_single_row(unique_session_key_index):
    key = KEY_PREFIX + uuid.uuid4().hex
    now = 1_700_002_000

    for _ in range(2):
        session_token_insert(key, REPO_KEY, "issue", "42", _sha("tk-same"), now + 600)
    for _ in range(2):
        session_token_rotate(key, REPO_KEY, "issue", "42", _sha("tk-same"), now + 600, now)

    rows = _rows(key)
    assert len(rows) == 1, f"同值重写也必须恒定 1 行，实际 {len(rows)}"
    assert rows[0][3] == _sha("tk-same")


def test_primitives_insert_first_and_fall_back_on_conflict():
    import inspect

    from src.domains.mgmt.public import session_token_insert, session_token_rotate

    for fn in (session_token_insert, session_token_rotate):
        src = inspect.getsource(fn)
        assert "rowcount" not in src, (
            f"{fn.__name__} 仍在用 rowcount 判存在性：MySQL 同值重写 rowcount=0 会再 INSERT 撞唯一键")
        assert "INSERT INTO session_api_tokens" in src, f"{fn.__name__} 必须裸 INSERT 优先"
        assert "_is_unique_conflict" in src, (
            f"{fn.__name__} 缺少撞唯一键降级路径（部署侧可能存在 uniq_session_key）")


def test_no_unique_index_allows_multiple_rows(no_unique_session_key_index):
    from src.kernel.auth_sdk.auth_token import verify_session_token
    from src.domains.mgmt.public import session_token_insert

    key = "multi:test:conv"
    t1 = issue_session_token(session_key=key, repo_key=REPO_KEY, agent_type="chat", user_id="7")
    t2 = issue_session_token(session_key=key, repo_key=REPO_KEY, agent_type="chat", user_id="7")
    rows = _rows(key)
    assert len(rows) == 2, f"无唯一索引时必须两行并存（原设计），实际 {len(rows)}"
    assert verify_session_token(t1) is not None, "先签发的 token 被后一条顶掉了"
    assert verify_session_token(t2) is not None



def test_upsert_sql_translates_to_mysql_duplicate_key():
    from src.kernel.mysql_compat import translate_sql

    sql = ("INSERT INTO session_api_tokens (session_key, repo_key, token_sha256) "
           "VALUES (?,?,?) ON CONFLICT(session_key) DO UPDATE SET "
           "repo_key=excluded.repo_key, token_sha256=excluded.token_sha256")
    out = translate_sql(sql)

    assert "ON DUPLICATE KEY UPDATE" in out.upper()
    assert "ON CONFLICT" not in out.upper()
    assert "VALUES(repo_key)" in out or "VALUES(`repo_key`)" in out
    assert "excluded." not in out.lower()
