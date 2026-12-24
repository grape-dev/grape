from __future__ import annotations

from src.kernel.db_errors import missing_schema

TABLE = "devops_agent_session"
COLUMN = "repo_gitcode_token"
BATCH_SIZE = 200


def encrypt_session_repo_tokens(dry_run: bool = False) -> dict:
    from src.domains.mgmt.auth.credential_crypto import encrypt, is_ciphertext
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    report = {"dry_run": bool(dry_run), "probe_ok": True, "scanned": 0,
              "encrypted": 0, "skipped": 0, "error": ""}
    with db_lock:
        c = db.cursor()
        try:
            c.execute(f"SELECT * FROM {TABLE} WHERE 1=0")
        except Exception as e:
            if not missing_schema(e):
                raise
            report["probe_ok"] = False
            report["error"] = f"{TABLE} 不可探测: {type(e).__name__}"
            log.info(f"202612190003 {report['error']}，跳过")
            return report
    last_id = ""
    while True:
        with db_lock:
            c = db.cursor()
            cur = c.execute(
                f"SELECT id, {COLUMN} FROM {TABLE} "
                f"WHERE {COLUMN} IS NOT NULL AND {COLUMN} != '' AND id > ? "
                f"ORDER BY id LIMIT ?",
                (last_id, BATCH_SIZE))
        rows = cur.fetchall()
        if not rows:
            break
        last_id = rows[-1][0]
        with db_lock:
            c = db.cursor()
            wrote = 0
            for ident, val in rows:
                report["scanned"] += 1
                if is_ciphertext(str(val or "")):
                    report["skipped"] += 1
                    continue
                if dry_run:
                    continue
                c.execute(f"UPDATE {TABLE} SET {COLUMN}=? WHERE id=?",
                          (encrypt(str(val or "")), ident))
                report["encrypted"] += 1
                wrote += 1
            if wrote:
                db.commit()
        if len(rows) < BATCH_SIZE:
            break
    log.info(f"202612190003 会话令牌就地加密完成（dry_run={dry_run} "
             f"scanned={report['scanned']} encrypted={report['encrypted']} "
             f"skipped={report['skipped']}）")
    return report


MIGRATION = {
    "version": "202612190003",
    "name": "encrypt-devops-agent-session-repo-tokens",
    "kind": "backfill",
    "fn": encrypt_session_repo_tokens,
    "domains": ("runtime",),
}
