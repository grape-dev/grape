from __future__ import annotations

from src.kernel.db_errors import missing_schema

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
