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
from urllib.parse import unquote, urlparse


def _dsn() -> str:
    env = os.environ.get("GRAPE_AUTHZ_DSN", "").strip()
    if env:
        return env
    path = Path("/etc/grape-authz/env")
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("GRAPE_AUTHZ_DSN="):
                return line.split("=", 1)[1].strip()
    return ""


def _rows(cur, sql, params=()):
    cur.execute(sql, params)
    return list(cur.fetchall())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write grants (default dry-run)")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    dsn = _dsn()
    if not dsn:
        print("GRAPE_AUTHZ_DSN is required", file=sys.stderr)
        return 2
    import pymysql

    u = urlparse(dsn)
    c = pymysql.connect(host=u.hostname, port=u.port or 3306,
                        user=unquote(u.username or ""), password=unquote(u.password or ""),
                        database=(u.path or "").lstrip("/"), cursorclass=pymysql.cursors.DictCursor)
    try:
        with c.cursor() as cur:
            cur.execute("SELECT v FROM grape_t_auth_meta WHERE k='api_key_legacy_backfill_cutoff'")
            cut = cur.fetchone()
            if cut:
                cutoff = int(cut.get("v") or 0)
            else:
                cur.execute("SELECT COALESCE(MAX(id),0) AS n FROM api_tokens")
                cutoff = int((cur.fetchone() or {}).get("n") or 0)
            keys = _rows(cur, "SELECT id, user_id, name FROM api_tokens WHERE revoked=0 AND id <= ? ORDER BY id", (cutoff,))
            if args.limit:
                keys = keys[:args.limit]
            planned = []
            for k in keys:
                kid, owner = str(k["id"]), str(k.get("user_id") or "")
                if not owner:
                    continue
                cur.execute("SELECT id FROM grape_t_auth_subject WHERE external_ref=?", (f"key:{kid}",))
                sub = cur.fetchone()
                if not sub:
                    continue
                cur.execute("SELECT id FROM grape_t_auth_binding WHERE subject_id=? AND status='active' AND active_flag=1 LIMIT 1", (sub["id"],))
                if cur.fetchone():
                    continue
                cur.execute("SELECT id FROM grape_t_auth_subject WHERE external_ref=?", (f"grape:{owner}",))
                owner_sub = cur.fetchone()
                if not owner_sub:
                    continue
                cur.execute(
                    "SELECT bundle_id, scope_ref, exclusions, template_version, caps_snapshot, valid_from, valid_until, layer"
                    " FROM grape_t_auth_binding WHERE subject_id=? AND status='active' AND active_flag=1"
                    " AND (valid_until IS NULL OR valid_until > ?)",
                    (owner_sub["id"], __import__("time").time()),
                )
                for b in cur.fetchall():
                    planned.append((f"key:{kid}", sub["id"], b))
            print(f"unbound_keys_to_backfill={len({p[0] for p in planned})} bindings={len(planned)}")
            for ref, _, b in planned[:20]:
                print(f"  {ref} <- {b['scope_ref']} bundle={b['bundle_id']}")
            if not args.apply or not planned:
                return 0
            now = __import__("time").time()
            for _, sub_id, b in planned:
                cur.execute(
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
