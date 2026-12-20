"""managed_repos 平台凭据列明文存量 → 就地信封加密（幂等 · 一次执行可重复）。

为什么需要（root cause）：
- S82 之后凭据唯一权威是 ``grape_t_repo_credentials``（写侧 ``_encrypt_repo_secret``），
  ``managed_repos`` 的 8 个平台凭据列（``bot_*_token`` / ``*_webhook_token`` +
  ``webhook_secret``）被"冻结"——**冻结的是写入，不是存量值**。
- 读侧对明文是"兼容直通"（``decrypt`` 无分隔符原样返回），所以存量明文永远不会
  自然消失；staging 实测（runtime / mgmt 三库）：
  ``gitcode_webhook_token`` 218 行全明文、``bot_gitcode_token`` 165 行全明文、
  ``webhook_secret`` 14 行全明文，密文行 0。
- 因此必须有一次显式回填把列值就地加密。加密后读侧三条缝都解密：
  ``token_resolver``（bot 列，``repo_secret_decrypt``）、
  ``mgmt.contracts.local.get_repo_webhook_config``（webhook 列 + secret）、
  ``db.get_platform_webhook_token``（webhook 列）；``db.get_webhook_verify_token``
  本次一并补上解密（此前裸返回列值，见同批改动）。

幂等契约：``is_ciphertext`` 形态判定为真的行原样跳过；重复执行零写入。
失败即抛（迁移执行器约定：抛错=不盖章，下次启动重试），不吞异常。
"""
from __future__ import annotations

from src.kernel.db_errors import missing_schema

#: 平台凭据列（与 mgmt.user.db 的 `_CRED_COLS` 同集合 + webhook_secret）
#: 每页处理行数（锁内只读一页、写一页并提交，避免长事务/长时间持 db_lock）
BATCH_SIZE = 200

PLAINTEXT_CANDIDATE_COLUMNS = (
    "webhook_secret",
    "bot_gitcode_token",
    "gitcode_webhook_token",
    "bot_github_token",
    "github_webhook_token",
    "bot_gitee_token",
    "gitee_webhook_token",
    "bot_gitlab_token",
    "gitlab_webhook_token",
)


def _probe_columns(c) -> set[str]:
    try:
        c.execute("SELECT * FROM managed_repos WHERE 1=0")
        desc = c.description or ()
        return {str(d[0]) for d in desc}
    except Exception as e:
        if missing_schema(e):
            return set()
        raise


def encrypt_managed_repo_secrets(dry_run: bool = False) -> dict:
    """把 managed_repos 仍为明文的凭据列就地加密。

    返回报表 ``{dry_run, probe_ok, scanned, would_encrypt, encrypted, skipped,
    per_column, missing_columns, error}``——``would_encrypt``/``encrypted`` 按行计。
    dry_run=True 只统计不写（SRE 先看影响面）。
    """
    from src.domains.mgmt.auth.credential_crypto import encrypt, is_ciphertext
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    report = {
        "dry_run": bool(dry_run),
        "probe_ok": True,
        "scanned": 0,
        "would_encrypt": 0,
        "encrypted": 0,
        "skipped": 0,
        "per_column": {},
        "missing_columns": [],
        "error": "",
    }
    with db_lock:
        cols = _probe_columns(db.cursor())
    if not cols:
        report["probe_ok"] = False
        report["error"] = "managed_repos 不可探测"
        log.info("202612190001 managed_repos 不存在，跳过")
        return report
    for col in PLAINTEXT_CANDIDATE_COLUMNS:
        if col not in cols:
            report["missing_columns"].append(col)
            report["per_column"][col] = 0
            continue
        n = 0
        last_key = ""
        while True:
            with db_lock:
                c = db.cursor()
                cur = c.execute(
                    f"SELECT repo_key, {col} FROM managed_repos "
                    f"WHERE {col} IS NOT NULL AND {col} != '' AND repo_key > ? "
                    f"ORDER BY repo_key LIMIT ?",
                    (last_key, BATCH_SIZE))
            rows = cur.fetchall()
            if not rows:
                break
            last_key = str(rows[-1][0])
            with db_lock:
                c = db.cursor()
                wrote = 0
                for repo_key, val in rows:
                    report["scanned"] += 1
                    if is_ciphertext(str(val or "")):
                        report["skipped"] += 1
                        continue
                    report["would_encrypt"] += 1
                    n += 1
                    if dry_run:
                        continue
                    c.execute(
                        f"UPDATE managed_repos SET {col}=? WHERE repo_key=?",
                        (encrypt(str(val or "")), repo_key))
                    report["encrypted"] += 1
                    wrote += 1
                if wrote:
                    db.commit()
            if len(rows) < BATCH_SIZE:
                break
        report["per_column"][col] = n
    log.info(
        f"202612190001 managed_repos 凭据列就地加密完成（dry_run={dry_run} "
        f"scanned={report['scanned']} would_encrypt={report['would_encrypt']} "
        f"encrypted={report['encrypted']} skipped={report['skipped']} "
        f"per_column={report['per_column']}）")
    return report


MIGRATION = {
    "version": "202612190001",
    "name": "encrypt-managed-repo-plaintext-secrets",
    "kind": "backfill",
    "fn": encrypt_managed_repo_secrets,
    "domains": ("mgmt",),
}