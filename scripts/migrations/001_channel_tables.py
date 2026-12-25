from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid

from src.domains.mgmt.schema_ddl import CHANNEL_TABLE_DDL


def _config_fingerprint(config: dict) -> str:
    return hashlib.sha256(
        json.dumps(config, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()[:16]


def ensure_channel_tables(conn) -> None:
    conn.executescript(";\n".join(ddl.strip() for _name, ddl in CHANNEL_TABLE_DDL) + ";")
    _ensure_legacy_unique_index(conn)
    conn.commit()


def _ensure_legacy_unique_index(conn) -> None:
    idx = "uk_channel_installation_legacy"
    from src.kernel.db_health import is_sqlite_conn
    if is_sqlite_conn(conn):
        conn.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {idx} ON grape_t_channel_installation"
            "(legacy_app_id, scope, COALESCE(NULLIF(repo_key,''), owner_user_id))"
        )
        return
    row = conn.execute(
        "SELECT COUNT(*) FROM information_schema.statistics "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='grape_t_channel_installation' "
        f"AND INDEX_NAME='{idx}'"
    ).fetchone()
    if row and row[0]:
        return
    try:
        conn.execute(
            f"CREATE UNIQUE INDEX {idx} ON grape_t_channel_installation "
            "(legacy_app_id, scope, (COALESCE(NULLIF(repo_key,''), owner_user_id)))"
        )
    except Exception as e:
        _ensure_legacy_unique_index_maria(conn)

_MARIA_VIRT_COL = "legacy_owner_key"


def _ensure_legacy_unique_index_maria(conn, log=None) -> bool:
    warn = (log.warning if log else (lambda *a, **k: None))
    row = conn.execute(
        "SELECT COUNT(*) FROM information_schema.columns "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='grape_t_channel_installation' "
        f"AND COLUMN_NAME='{_MARIA_VIRT_COL}'"
    ).fetchone()
    if not (row and row[0]):
        conn.execute(
            "ALTER TABLE grape_t_channel_installation "
            f"ADD COLUMN {_MARIA_VIRT_COL} VARCHAR(512) "
            "GENERATED ALWAYS AS (COALESCE(NULLIF(repo_key,''), owner_user_id)) VIRTUAL"
        )
    row = conn.execute(
        "SELECT COUNT(*) FROM information_schema.statistics "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='grape_t_channel_installation' "
        f"AND INDEX_NAME='uk_channel_installation_legacy'"
    ).fetchone()
    if not (row and row[0]):
        conn.execute(
            "CREATE UNIQUE INDEX uk_channel_installation_legacy "
            "ON grape_t_channel_installation (legacy_app_id, scope, legacy_owner_key)"
        )
    return True

_CHANNEL_TYPES = ("feishu", "dingtalk", "slack", "wecom", "telegram", "wechat")


def _channel_type_of(provider: object, default: str) -> str:
    value = str(provider or "").strip().lower()
    return value if value in _CHANNEL_TYPES else default


def backfill_installations(conn: sqlite3.Connection, channel_type: str = "feishu") -> dict:
    ensure_channel_tables(conn)
    c = conn.cursor()
    results = {"user": 0, "repo": 0, "installations": []}

    try:
        c.execute(
            "SELECT im_app_id, im_app_secret, user_id, COALESCE(im_provider,'') "
            "FROM chat_agent_session "
            "WHERE im_app_id!='' AND im_app_secret!='' AND user_id>0 "
            "  AND (repo_key='' OR repo_key IS NULL)"
        )
        user_rows = c.fetchall()
    except Exception:
        c.execute(
            "SELECT im_app_id, im_app_secret, user_id FROM chat_agent_session "
            "WHERE im_app_id!='' AND im_app_secret!='' AND user_id>0 "
            "  AND (repo_key='' OR repo_key IS NULL)"
        )
        user_rows = [(r[0], r[1], r[2], "") for r in c.fetchall()]

    seen_user_apps: set = set()
    for app_id, secret, user_id, provider in user_rows:
        if app_id in seen_user_apps:
            continue
        seen_user_apps.add(app_id)
        _upsert_installation(conn, _channel_type_of(provider, channel_type),
                             "user", str(user_id), "",
                             {"app_id": app_id, "app_secret": secret}, app_id,
                             update_existing=False)
        results["user"] += 1
        results["installations"].append((app_id, app_id, "user", ""))

    try:
        c.execute(
            "SELECT im_app_id, im_app_secret, repo_key, agent_type, COALESCE(im_provider,'') "
            "FROM devops_agent_session "
            "WHERE im_app_id!='' AND im_app_secret!=''"
        )
        repo_rows = c.fetchall()
    except Exception:
        c.execute(
            "SELECT im_app_id, im_app_secret, repo_key, agent_type FROM devops_agent_session "
            "WHERE im_app_id!='' AND im_app_secret!=''"
        )
        repo_rows = [(r[0], r[1], r[2], r[3], "") for r in c.fetchall()]
    for app_id, secret, repo_key, agent_type, provider in repo_rows:
        if not repo_key:
            continue
        _upsert_installation(conn, _channel_type_of(provider, channel_type),
                             "repo", "", repo_key,
                             {"app_id": app_id, "app_secret": secret}, app_id,
                             update_existing=False)
        results["repo"] += 1
        results["installations"].append((f"{app_id}:{repo_key}", app_id, "repo", repo_key))
    conn.commit()
    return results


def _upsert_installation(conn, channel_type, scope, owner_user_id, repo_key,
                         config: dict, legacy_app_id: str, update_existing: bool = True) -> None:
    c = conn.cursor()
    fp = _config_fingerprint(config)
    row = c.execute(
        "SELECT id FROM grape_t_channel_installation WHERE legacy_app_id=? AND scope=? "
        "AND COALESCE(NULLIF(repo_key,''), owner_user_id)=COALESCE(?,?)",
        (legacy_app_id, scope, repo_key or owner_user_id, repo_key or owner_user_id),
    ).fetchone()
    if row:
        inst_id = row[0]
        if not update_existing:
            return
        c.execute(
            "UPDATE grape_t_channel_installation SET config=?, config_fingerprint=?, updated_at=datetime('now') "
            "WHERE id=?",
            (json.dumps(config, ensure_ascii=False), fp, inst_id),
        )
        return
    c.execute(
        "INSERT INTO grape_t_channel_installation "
        "(id, channel_type, scope, owner_user_id, repo_key, config, config_fingerprint, legacy_app_id) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (str(uuid.uuid4()), channel_type, scope, owner_user_id, repo_key,
         json.dumps(config, ensure_ascii=False), fp, legacy_app_id),
    )


def upsert_installation(conn, channel_type, scope, owner_user_id, repo_key,
                        config: dict, legacy_app_id: str) -> None:
    _upsert_installation(conn, channel_type, scope, owner_user_id, repo_key,
                         config, legacy_app_id)


def list_installations(conn: sqlite3.Connection) -> list:
    c = conn.cursor()
    c.execute(
        "SELECT id, channel_type, scope, owner_user_id, repo_key, config, "
        "config_fingerprint, status FROM grape_t_channel_installation WHERE status='active'"
    )
    out = []
    for row in c.fetchall():
        out.append({
            "installation_id": row[0], "channel_type": row[1], "scope": row[2],
            "owner_user_id": row[3], "repo_key": row[4],
            "config": json.loads(row[5] or "{}"),
            "config_fingerprint": row[6], "status": row[7],
        })
    return out


if __name__ == "__main__":
    from src.kernel.session_manager import db
    stats = backfill_installations(db)
    print(f"backfill done: user={stats['user']} repo={stats['repo']}")
