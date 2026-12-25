"""One-time legacy API Key grant backfill.

Existing API keys were created before explicit Key grants. A Key without
bindings would start returning 403 after the authz rollout even though its
owner previously had access through the user identity. This script copies the
owner's current active authz bindings (same bundle + scope) to those unbound
keys. It does not run automatically; run before rollout:

    python scripts/authz_backfill_api_keys.py --apply

Default mode is dry-run. New keys remain ungranted by default.
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.domains.authz import db
from src.domains.authz.dsn import resolve_dsn


def _dsn() -> str:
    return resolve_dsn()


def _rows(conn, sql, params=()):
    # 经 db 翻译层执行，qmark 在 MySQL 侧自动转 %s。
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write grants (default dry-run)")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    sqlite_path = os.environ.get("GRAPE_AUTHZ_DB", "").strip()
    dsn = "" if sqlite_path else (os.environ.get("GRAPE_AUTHZ_DSN", "").strip() or _dsn())
    if not dsn and not sqlite_path:
        print("GRAPE_AUTHZ_DSN is required", file=sys.stderr)
        return 2
    if dsn:
        os.environ.setdefault("GRAPE_AUTHZ_DSN", dsn)
    c = db.conn()
    try:
        cut = dict(c.execute("SELECT v FROM grape_t_auth_meta WHERE k='api_key_legacy_backfill_cutoff'").fetchone() or {})
        if cut:
            cutoff = int(cut.get("v") or 0)
        else:
            row = c.execute("SELECT COALESCE(MAX(id),0) AS n FROM api_tokens").fetchone()
            cutoff = int((dict(row) if row else {}).get("n") or 0)
        keys = _rows(c, "SELECT id, user_id, name FROM api_tokens WHERE revoked=0 AND id <= ? ORDER BY id", (cutoff,))
        if args.limit:
            keys = keys[:args.limit]
        planned = []
        for k in keys:
            kid, owner = str(k["id"]), str(k.get("user_id") or "")
            if not owner:
                continue
            sub = c.execute("SELECT id FROM grape_t_auth_subject WHERE external_ref=?", (f"key:{kid}",)).fetchone()
            if not sub:
                continue
            sub = dict(sub)
            if c.execute("SELECT id FROM grape_t_auth_binding WHERE subject_id=? AND status='active' AND active_flag=1 LIMIT 1", (sub["id"],)).fetchone():
                continue
            owner_sub = c.execute("SELECT id FROM grape_t_auth_subject WHERE external_ref=?", (f"grape:{owner}",)).fetchone()
            if not owner_sub:
                continue
            owner_sub = dict(owner_sub)
            rows = _rows(
                c,
                "SELECT bundle_id, scope_ref, exclusions, template_version, caps_snapshot, valid_from, valid_until, layer"
                " FROM grape_t_auth_binding WHERE subject_id=? AND status='active' AND active_flag=1"
                " AND (valid_until IS NULL OR valid_until > ?)",
                (owner_sub["id"], __import__("time").time()),
            )
            for b in rows:
                planned.append((f"key:{kid}", sub["id"], b))
        print(f"unbound_keys_to_backfill={len({p[0] for p in planned})} bindings={len(planned)}")
        for ref, _, b in planned[:20]:
            print(f"  {ref} <- {b['scope_ref']} bundle={b['bundle_id']}")
        if not args.apply or not planned:
            return 0
        now = __import__("time").time()
        for _, sub_id, b in planned:
            c.execute(
                "INSERT INTO grape_t_auth_binding"
                " (id,subject_id,bundle_id,scope_ref,exclusions,template_version,caps_snapshot,"
                " granted_by,status,valid_from,valid_until,layer,active_flag)"
                " VALUES(?,?,?,?,?,?,?,?,'active',?,?,?,1)",
                (str(uuid.uuid4()), sub_id, b["bundle_id"], b["scope_ref"], b["exclusions"],
                 b["template_version"], b["caps_snapshot"], "legacy-api-key-backfill",
                 b["valid_from"] or now, b["valid_until"], b["layer"]),
            )
        c.commit()
        print(f"applied={len(planned)}")
    finally:
        c.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
