"""devops_agent_session.repo_gitcode_token 明文存量 → 就地信封加密（幂等）。

为什么需要：该列是仓库级 bot token（路径 A 会话缓存，用于 A2A 鉴权/会话续跑），
线上实测 485 行明文。凭据信封基元早已存在（``credential_crypto`` 的
``{kid}:{nonce}:{ct}``），本迁移只补"存量回填"这一步。

读侧配套（同批改动）：``runtime/im/vod_handler_async.py`` 的三处读取统一走
``_decrypt_session_token``，明文无分隔符原样返回、密文解密、解不开按空串（回落现取）。
写侧（runtime/public）已同步改为写入即加密；本迁移只负责存量回填。

幂等：``is_ciphertext`` 判定为真的行跳过；重复执行零写入。
"""
from __future__ import annotations

from src.kernel.db_errors import missing_schema

TABLE = "devops_agent_session"
COLUMN = "repo_gitcode_token"
#: 每页行数（锁内只处理一页并提交，避免全表 fetchall 长时间持 db_lock）
BATCH_SIZE = 200


def encrypt_session_repo_tokens(dry_run: bool = False) -> dict:
    """返回 ``{dry_run, probe_ok, scanned, encrypted, skipped, error}``。"""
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
    # devops_agent_session.id 是 TEXT（uuid）；游标初值用空串，避免 MySQL 把
    # TEXT 与整数 0 比较时做数值转换导致首查漏行。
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