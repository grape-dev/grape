"""个人空间授权清理：只保留 org-owner，撤销 org-member/org-admin 残留。

默认 dry-run；--apply 才写。幂等；写前请 dump 备份。
不依赖业务数据进 auth：个人空间列表来自 mgmt 的 organization.is_personal。
"""

from __future__ import annotations

import argparse
import sys
from urllib.parse import unquote, urlparse

ENV_FILE = "/etc/grape-authz/env"


def _env(name: str) -> str:
    for line in open(ENV_FILE, encoding="utf-8", errors="ignore"):
        if line.startswith(name + "="):
            return line.split("=", 1)[1].strip()
    return ""


def _conn(dsn: str):
    import pymysql
    u = urlparse(dsn)
    return pymysql.connect(host=u.hostname, port=u.port or 3306,
                           user=unquote(u.username or ""), password=unquote(u.password or ""),
                           database=(u.path or "").lstrip("/"), connect_timeout=10,
                           cursorclass=pymysql.cursors.DictCursor)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    auth_dsn = _env("GRAPE_AUTHZ_DSN")
    if not auth_dsn:
        print("缺 GRAPE_AUTHZ_DSN")
        return 2
    mgmt_dsn = auth_dsn.rsplit("/", 1)[0] + "/grape_dev_mgmt"

    mg = _conn(mgmt_dsn)
    with mg.cursor() as cur:
        cur.execute("SELECT id, owner_id, name FROM organization WHERE is_personal=1")
        orgs = list(cur.fetchall())
    mg.close()

    au = _conn(auth_dsn)
    total = 0
    print(f"personal_orgs={len(orgs)} mode={'APPLY' if args.apply else 'DRY-RUN'}")
    for org in orgs:
        scope = f"org:{org['id']}"
        with au.cursor() as cur:
            cur.execute(
                "SELECT b.id, u.code FROM grape_t_auth_binding b"
                " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
                " WHERE b.scope_ref=%s AND b.status='active' AND u.code IN ('org-member','org-admin')",
                (scope,),
            )
            rows = list(cur.fetchall())
            cur.execute(
                "SELECT COUNT(*) AS n FROM grape_t_auth_binding b"
                " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
                " WHERE b.scope_ref=%s AND b.status='active' AND u.code='org-owner'",
                (scope,),
            )
            owners = int(cur.fetchone()["n"])
        print(f"  {org.get('name')} scope={scope} stale={len(rows)} owners={owners}")
        total += len(rows)
        if args.apply:
            with au.cursor() as cur:
                for r in rows:
                    cur.execute(
                        "UPDATE grape_t_auth_binding SET status='revoked', revoked_at=NOW(),"
                        " valid_until=NOW(), active_flag=NULL WHERE id=%s",
                        (r["id"],),
                    )
            au.commit()
    au.close()
    print(f"stale_total={total}")
    if not args.apply:
        print("  dry-run：未写任何数据；--apply 才执行")
    return 0


if __name__ == "__main__":
    sys.exit(main())