from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from urllib.parse import unquote, urlparse

import pytest

_DSN = os.environ.get("GRAPE_TEST_MYSQL_DSN", "").strip()

pytestmark = pytest.mark.skipif(
    not _DSN,
    reason="GRAPE_TEST_MYSQL_DSN 未设置：本用例需要隔离的 MySQL（CI 用 service 注入）",
)


def _dsn_parts(dsn: str) -> dict:
    u = urlparse(dsn)
    if u.scheme != "mysql" or not u.hostname or not u.path.strip("/"):
        raise pytest.skip(f"GRAPE_TEST_MYSQL_DSN 非法: {dsn!r}")
    return {
        "host": u.hostname,
        "port": u.port or 3306,
        "user": unquote(u.username or ""),
        "password": unquote(u.password or ""),
        "database": u.path.strip("/"),
    }


@pytest.fixture()
def compat_db(monkeypatch):
    from src.kernel.mysql_compat import MySQLCompatDB
    import src.domains.runtime.webhook_inbox as wi

    db = MySQLCompatDB(charset="utf8mb4", **_dsn_parts(_DSN))
    lock = threading.RLock()
    c = db.cursor()
    try:
        c.execute("DROP TABLE IF EXISTS grape_t_webhook_inbox")
        db.commit()
    except Exception:
        db.rollback()

    monkeypatch.setattr(wi, "db", db, raising=False)
    monkeypatch.setattr(wi, "db_lock", lock, raising=False)

    yield db

    try:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_webhook_inbox")
        db.commit()
    except Exception:
        db.rollback()
    db.close()


def _read(db, sql, params=None):
    c = db.cursor()
    c.execute(sql, params or ())
    row = c.fetchone()
    db.commit()
    return row


def test_inbox_table_ddl_is_mysql_safe(compat_db):
    from src.domains.runtime.webhook_inbox import ensure_webhook_inbox_table

    assert ensure_webhook_inbox_table() is True

    row = _read(
        compat_db,
        "SELECT IS_NULLABLE, DATA_TYPE FROM information_schema.columns "
        "WHERE TABLE_SCHEMA=? AND TABLE_NAME='grape_t_webhook_inbox' AND COLUMN_NAME='last_error'",
        (_dsn_parts(_DSN)["database"],),
    )
    assert row is not None, "last_error 列不存在"
    assert str(row[0]).upper() == "YES"
    assert str(row[1]).lower() in ("text", "mediumtext", "longtext")


def test_enqueue_is_idempotent_and_redacts_headers(compat_db):
    from src.domains.runtime.webhook_inbox import enqueue_webhook, ensure_webhook_inbox_table

    ensure_webhook_inbox_table()
    first = enqueue_webhook(
        repo_key="gitlab-corp:grp/proj", provider="gitlab-corp",
        event_header="Merge Request Hook", body=b'{"object_kind":"merge_request"}',
        headers={"X-Gitlab-Event": "Merge Request Hook", "X-Gitlab-Token": "s3cret"},
        delivery_id="delivery-1364",
    )
    assert first["duplicate"] is False
    assert first["status"] == "pending"

    dup = enqueue_webhook(
        repo_key="gitlab-corp:grp/proj", provider="gitlab-corp",
        event_header="Merge Request Hook", body=b'{"object_kind":"merge_request"}',
        headers={}, delivery_id="delivery-1364",
    )
    assert dup["duplicate"] is True and dup["id"] == first["id"]

    headers = _read(
        compat_db, "SELECT headers FROM grape_t_webhook_inbox WHERE id=?", (first["id"],)
    )[0]
    assert "s3cret" not in str(headers)
    payload = _read(
        compat_db, "SELECT payload FROM grape_t_webhook_inbox WHERE id=?", (first["id"],)
    )[0]
    assert "merge_request" in str(payload)


def test_strict_mode_reproduces_legacy_1364(compat_db):
    import pymysql

    from src.domains.runtime.schema_ddl import _WEBHOOK_INBOX_DDL

    c = compat_db.cursor()
    c.execute("DROP TABLE IF EXISTS grape_t_webhook_inbox")
    c.execute(_WEBHOOK_INBOX_DDL)
    compat_db.commit()
    c.execute("ALTER TABLE grape_t_webhook_inbox MODIFY last_error MEDIUMTEXT NOT NULL")
    compat_db.commit()

    # id 已是应用侧生成的 VARCHAR(64) 主键（webhook_inbox.new_inbox_id），没有 DEFAULT，
    # 所以 mysql 的「legacy 写入」也必须自己带 id。这里要复现的是 last_error 非空导致的
    # 1364，不是 id 缺省导致的 1364——两次报错 errno 相同，只有 message 里的列名能区分。
    legacy_insert = (
        "INSERT INTO grape_t_webhook_inbox "
        "(id, repo_key, provider, delivery_id, event_header, payload, headers, status, "
        " attempts, max_attempts, next_attempt_at, created_at, updated_at) "
        "VALUES ('legacy-1364','gitlab-corp:g/p','gitlab-corp','d-legacy','Push Hook',"
        "'{}','{}','pending',0,5,'','','')"
    )
    with pytest.raises(pymysql.err.OperationalError) as err:
        c.execute(legacy_insert)
        compat_db.commit()
    assert err.value.args[0] == 1364, f"期望 1364，实际 {err.value.args[0]}"
    assert "last_error" in str(err.value.args[1]), (
        f"1364 必须来自 last_error 列，否则这条用例并没复现 legacy 现场："
        f"{err.value.args[1]}")
    compat_db.rollback()

    c.execute("ALTER TABLE grape_t_webhook_inbox MODIFY last_error MEDIUMTEXT NULL")
    compat_db.commit()
    c.execute(legacy_insert)
    compat_db.commit()
    row = _read(
        compat_db,
        "SELECT IS_NULLABLE FROM information_schema.columns WHERE TABLE_SCHEMA=DATABASE() "
        "AND TABLE_NAME='grape_t_webhook_inbox' AND COLUMN_NAME='last_error'",
    )
    assert str(row[0]).upper() == "YES"


def test_claim_and_finish_visible_with_repeatable_read(compat_db):
    from src.domains.runtime.webhook_inbox import (
        claim_next, enqueue_webhook, ensure_webhook_inbox_table, finish_claim,
    )

    ensure_webhook_inbox_table()
    item = enqueue_webhook(
        repo_key="gitlab-corp:grp/proj2", provider="gitlab-corp",
        event_header="Push Hook", body=b'{"ref":"main"}', headers={}, delivery_id="d-ok",
    )
    claimed = claim_next("owner-ci", lease_seconds=60)
    assert claimed and claimed["id"] == item["id"]

    assert finish_claim(claimed["id"], "owner-ci", ok=True)["status"] == "consumed"
    row = _read(
        compat_db,
        "SELECT status, claim_owner FROM grape_t_webhook_inbox WHERE id=?",
        (item["id"],),
    )
    assert row[0] == "consumed" and row[1] == ""


def test_failure_backoff_and_replay(compat_db):
    from src.domains.runtime.webhook_inbox import (
        claim_next, enqueue_webhook, ensure_webhook_inbox_table, finish_claim,
    )

    ensure_webhook_inbox_table()
    item = enqueue_webhook(
        repo_key="gitlab-corp:grp/proj3", provider="gitlab-corp",
        event_header="Pipeline Hook", body=b'{"status":"failed"}', headers={},
        delivery_id="d-fail",
    )
    claimed = claim_next("owner-ci")
    assert claimed and claimed["id"] == item["id"]

    out = finish_claim(claimed["id"], "owner-ci", ok=False, error="upstream 502")
    assert out["status"] == "failed" and out["attempts"] == 1

    row = _read(
        compat_db,
        "SELECT status, attempts, last_error, next_attempt_at FROM grape_t_webhook_inbox WHERE id=?",
        (item["id"],),
    )
    assert row[0] == "failed" and int(row[1]) == 1
    assert row[2] == "upstream 502"
    assert row[3], "退避时间必须写进 next_attempt_at，否则立即重放打爆上游"

    assert claim_next("owner-ci") is None
    c = compat_db.cursor()
    c.execute(
        "UPDATE grape_t_webhook_inbox SET next_attempt_at=? WHERE id=?",
        ("2000-01-01T00:00:00+00:00", item["id"]),
    )
    compat_db.commit()
    again = claim_next("owner-ci")
    assert again and again["id"] == item["id"]
    assert int(again["attempts"]) == 1


def test_last_error_accepts_null(compat_db):
    from src.domains.runtime.webhook_inbox import enqueue_webhook, ensure_webhook_inbox_table

    ensure_webhook_inbox_table()
    item = enqueue_webhook(
        repo_key="gitlab-corp:grp/proj4", provider="gitlab-corp",
        event_header="Note Hook", body=b'{"object_attributes":{}}', headers={},
        delivery_id="d-null",
    )
    c = compat_db.cursor()
    c.execute("UPDATE grape_t_webhook_inbox SET last_error=NULL WHERE id=?", (item["id"],))
    compat_db.commit()
    row = _read(
        compat_db, "SELECT last_error FROM grape_t_webhook_inbox WHERE id=?", (item["id"],)
    )
    assert row[0] is None


def test_record_failure_upsert_and_promote_on_mysql(compat_db, monkeypatch):
    import src.domains.runtime.webhook_inbox as wi

    monkeypatch.setattr(wi, "_open_failure_conn", lambda: (compat_db, False))

    wi.ensure_webhook_inbox_table()
    repo_key = "gitlab-corp:grp/failure-upsert"
    common = dict(repo_key=repo_key, provider="gitlab-corp",
                  headers={"X-Gitlab-Event": "Push Hook"},
                  body=b'{"ref":"main"}', delivery_id="d-upsert")

    first = wi.record_webhook_failure(error="upstream 502", **common)
    assert first["updated"] is True
    row = _read(
        compat_db,
        "SELECT status, attempts, last_error FROM grape_t_webhook_inbox "
        "WHERE repo_key=? AND delivery_id=?",
        (repo_key, "d-upsert"),
    )
    assert row[0] == wi.FAILURE_PLACEHOLDER_STATUS and int(row[1]) == 1
    assert "upstream 502" in str(row[2])

    second = wi.record_webhook_failure(error="upstream 503", **common)
    assert second["updated"] is True
    row = _read(
        compat_db,
        "SELECT status, attempts, last_error FROM grape_t_webhook_inbox "
        "WHERE repo_key=? AND delivery_id=?",
        (repo_key, "d-upsert"),
    )
    assert row[0] == wi.FAILURE_PLACEHOLDER_STATUS and int(row[1]) == 2
    assert "upstream 503" in str(row[2])

    assert wi.claim_next("owner-ci") is None
    promoted = wi.enqueue_webhook(
        repo_key=repo_key, provider="gitlab-corp", event_header="Push Hook",
        body=b'{"ref":"main"}', headers={}, delivery_id="d-upsert",
    )
    assert promoted["promoted"] is True and promoted["status"] == "pending"


def test_scan_cursor_query_uses_created_id_range_on_mysql(compat_db, monkeypatch):
    import src.domains.runtime.webhook_inbox as wi
    from src.kernel import db_registry

    wi.ensure_webhook_inbox_table()
    repo_key = "gitcode:scan/mysql-cursor"
    rows = []
    for i in range(300):
        ts = f"2026-12-25T08:{i // 60:02d}:{i % 60:02d}+00:00"
        rows.append((
            f"scan-mysql-{i}", repo_key, "gitcode", f"delivery-{i}",
            "Membership Hook" if i % 10 == 0 else "Push Hook",
            "{}", "{}", "consumed", 0, 5, "", "", ts, ts,
        ))
    c = compat_db.cursor()
    c.executemany(
        "INSERT INTO grape_t_webhook_inbox "
        "(id, repo_key, provider, delivery_id, event_header, payload, headers, "
        " status, attempts, max_attempts, next_attempt_at, last_error, "
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    compat_db.commit()
    # 让统计信息基于刚写入的这批行。范围扫描是否被选中取决于优化器的成本估算，
    # 沿用上一轮（别的用例）留下的统计会把这里变成掷骰子。
    c.execute("ANALYZE TABLE grape_t_webhook_inbox")
    try:
        c.fetchall()
    except Exception:
        pass
    compat_db.commit()

    executed: list[tuple[str, object]] = []

    @contextmanager
    def _cursor_for(_domain, write=False):
        inner = compat_db.cursor()

        class _SpyCursor:
            def execute(self, sql, params=None):
                executed.append((sql, params))
                inner.execute(sql, params)
                return self

            @property
            def description(self):
                return inner.description

            def fetchall(self):
                return inner.fetchall()

            def close(self):
                inner.close()

        try:
            yield _SpyCursor()
        finally:
            inner.close()

    monkeypatch.setattr(db_registry, "cursor_for", _cursor_for)
    # 游标必须落在表尾。这条用例要证明的是「游标条件能被 idx_webhook_inbox_created_id
    # 范围化」，而不是「优化器在任何选择性下都愿意走索引」：游标放在表头时范围覆盖大半张
    # 表，MySQL 会（正确地）选全表扫描，断言就退化成在考优化器的成本模型。放到表尾后
    # 索引范围只覆盖最后十来行，走 range 才是唯一合理解。
    scan = wi.scan_inbox_events_after(
        after_created_at="2026-12-25T08:04:48+00:00", after_id="scan-mysql-288",
        tokens=("member",), limit=10)
    assert scan["events"], "scan did not match rows beyond cursor"
    assert executed, "scan did not issue inbox SELECT"
    sql, params = executed[0]
    assert params[2] == "scan-mysql-288", f"游标必须透传进 WHERE：{params}"

    ex = compat_db.cursor()
    ex.execute("EXPLAIN " + sql, params)
    cols = [d[0] for d in (ex.description or [])]
    plan = dict(zip(cols, ex.fetchone() or ()))
    compat_db.commit()

    assert plan.get("type") == "range", plan
    assert plan.get("key") == "idx_webhook_inbox_created_id", plan
    assert plan.get("possible_keys"), plan
