from __future__ import annotations

from src.kernel.db_errors import missing_schema

SCRUB_TARGETS = (
    ("agent_tasks", "repo_gitcode_token"),
)

SCRUB_BATCH_SIZE = 500


def _columns(c, table: str) -> set[str]:
    try:
        c.execute(f"SELECT * FROM {table} WHERE 1=0")
        return {str(d[0]) for d in (c.description or ())}
    except Exception as e:
        if missing_schema(e):
            return set()
        raise


def scrub_retired_plaintext_credentials(dry_run: bool = False) -> dict:
    from src.kernel.config import log
    from src.kernel.session_manager import db, db_lock

    report = {
        "dry_run": bool(dry_run),
        "scrubbed": 0,
        "per_target": {},
        "missing": [],
        "non_owner_skip": [],
        "error": "",
        "batches": 0,
    }
    for table, col in SCRUB_TARGETS:
        key = f"{table}.{col}"
        with db_lock:
            c = db.cursor()
            cols = _columns(c, table)
            if col not in cols:
                report["missing"].append(key)
                report["per_target"][key] = 0
                continue
            row = c.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {col} IS NOT NULL AND {col} != ''"
            ).fetchone()
            n = int((row or (0,))[0] or 0)
            report["per_target"][key] = n
        if dry_run or not n:
            continue
        last_id = None
        while True:
            with db_lock:
                c = db.cursor()
                if last_id is None:
                    cur = c.execute(
                        f"SELECT id FROM {table} "
                        f"WHERE {col} IS NOT NULL AND {col} != '' "
                        f"ORDER BY id LIMIT ?", (SCRUB_BATCH_SIZE,))
                else:
                    cur = c.execute(
                        f"SELECT id FROM {table} "
                        f"WHERE {col} IS NOT NULL AND {col} != '' AND id > ? "
                        f"ORDER BY id LIMIT ?", (last_id, SCRUB_BATCH_SIZE))
            rows = cur.fetchall()
            ids = [r[0] for r in rows]
            if not ids:
                break
            with db_lock:
                c = db.cursor()
                placeholders = ",".join("?" for _ in ids)
                cur = c.execute(
                    f"UPDATE {table} SET {col} = '' WHERE id IN ({placeholders})",
                    tuple(ids))
                _rc = getattr(cur, "rowcount", None)
                changed = len(ids) if _rc is None or _rc < 0 else int(_rc)
                db.commit()
            report["scrubbed"] += changed
            report["batches"] += 1
            last_id = ids[-1]
            if len(ids) < SCRUB_BATCH_SIZE:
                break
    log.info(
        f"202612190002 退役凭据列清理完成（dry_run={dry_run} scrubbed={report['scrubbed']} "
        f"per_target={report['per_target']} missing={report['missing']} "
        f"batches={report['batches']} non_owner_skip={report['non_owner_skip']}）")
    if not dry_run:
        try:
            from src.domains.mgmt.public import log_audit
            log_audit("security_plaintext_scrub", detail={
                "scrubbed": int(report["scrubbed"]),
                "batches": int(report["batches"]),
                "per_target": dict(report["per_target"]),
                "missing": list(report["missing"]),
            })
        except Exception:
            pass
    return report


MIGRATION = {
    "version": "202612190002",
    "name": "scrub-retired-plaintext-credentials",
    "kind": "backfill",
    "fn": scrub_retired_plaintext_credentials,
    "domains": ("runtime",),
}
