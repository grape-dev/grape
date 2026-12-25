from __future__ import annotations

import os

_TABLE = "grape_t_runtime_credential_repos"

_DDL = (
    f"CREATE TABLE IF NOT EXISTS {_TABLE} (\n"
    "    id            VARCHAR(64) PRIMARY KEY,\n"
    "    credential_id INTEGER NOT NULL,\n"
    "    repo_key      TEXT NOT NULL,\n"
    "    seq           INTEGER NOT NULL DEFAULT 0,\n"
    "    created_at    TEXT DEFAULT (datetime('now')),\n"
    "    UNIQUE (credential_id, repo_key)\n"
    ")"
)

INDEXES = (
    f"CREATE INDEX IF NOT EXISTS idx_cred_repos_credential ON {_TABLE}(credential_id)",
    f"CREATE INDEX IF NOT EXISTS idx_cred_repos_repo_key ON {_TABLE}(repo_key)",
)


def _env_batch_size(name: str) -> int | None:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return None


_BACKFILL_BATCH_SIZE = _env_batch_size("GRAPE_CREDENTIAL_REPO_BACKFILL_BATCH")


def ensure_credential_repo_bindings(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.id_gen import uuid7_str
    from src.kernel.mysql_compat import get_db_backend
    from src.kernel.owner_db import db_pair
    from src.kernel.repo_key import to_repo_key

    db, lock = db_pair("runtime")
    if conn is None:
        conn = db
    with lock:
        c = conn.cursor()
        c.execute(_DDL)
        for idx in INDEXES:
            c.execute(idx)
        conn.commit()

    rows = conn.cursor().execute(
        "SELECT id, COALESCE(repo_key, ''), COALESCE(owner_id, '') "
        "FROM runtime_credentials WHERE scope='repo'").fetchall() or []

    ignore = "INSERT IGNORE" if get_db_backend() == "mysql" else "INSERT OR IGNORE"
    backfilled = 0
    batch: list[tuple[str, int, str]] = []
    for cid, repo_key, owner_id in rows:
        raw = (repo_key or "").strip() or (owner_id or "").strip()
        if not raw:
            continue
        try:
            key = to_repo_key(raw)
        except Exception as _e:
            log.warning(f"202612100001: 凭据 {cid} repo_key 归一失败，跳过: {_e}")
            continue
        batch.append((uuid7_str(), int(cid), key))
    step = _BACKFILL_BATCH_SIZE or len(batch) or 1
    for i in range(0, len(batch), step):
        chunk = batch[i:i + step]
        with lock:
            c = conn.cursor()
            for rid, cid, key in chunk:
                cur = c.execute(
                    f"{ignore} INTO {_TABLE} (id, credential_id, repo_key) VALUES (?,?,?)",
                    (rid, cid, key))
                backfilled += int(getattr(cur, "rowcount", 0) or 0)
            conn.commit()
    log.info(f"202612100001: ensured {_TABLE} + 2 索引，存量回填 {backfilled} 行"
             f"（候选 {len(rows)} 条 scope=repo 凭据）")


def verify_credential_repo_bindings(conn=None) -> None:
    from src.kernel.config import log
    from src.kernel.owner_db import db_pair

    db, _lock = db_pair("runtime")
    if conn is None:
        conn = db
    c = conn.cursor()
    rows = c.execute(f"PRAGMA index_list({_TABLE})").fetchall() or []
    names = {r[1] for r in rows}
    missing = [i for i in ("idx_cred_repos_credential", "idx_cred_repos_repo_key")
               if i not in names]
    if missing:
        raise RuntimeError(f"202612100001 post_check 未收敛：{_TABLE} 缺索引 {missing}"
                           "（不盖章，下次启动重试）")
    left = c.execute(
        "SELECT COUNT(*) FROM runtime_credentials rc WHERE rc.scope='repo' "
        "AND (COALESCE(rc.repo_key,'')<>'' OR COALESCE(rc.owner_id,'')<>'') "
        f"AND NOT EXISTS (SELECT 1 FROM {_TABLE} b WHERE b.credential_id=rc.id)"
    ).fetchone()
    if left and int(left[0] or 0) > 0:
        raise RuntimeError(f"202612100001 post_check 未收敛：仍缺绑定的 repo 凭据 "
                           f"{int(left[0])} 条（不盖章，下次启动重试）")
    log.info(f"202612100001 post_check 通过：{_TABLE} 表与 2 索引在位，存量回填无缺口")
