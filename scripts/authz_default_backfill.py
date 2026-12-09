"""B3 默认档回填：managed_repos → meta.repo_default；组织 → org_default=members。

默认 dry-run；--apply 才写。幂等；写库前建议先 dump 备份。
只读 mgmt 的受管仓库事实；auth 不反向依赖业务（本脚本是运维侧 glue，不在服务内）。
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=100000)
    args = parser.parse_args()

    auth_dsn = _env("GRAPE_AUTHZ_DSN")
    if not auth_dsn:
        print("缺 GRAPE_AUTHZ_DSN")
        return 2
    mgmt_dsn = auth_dsn.rsplit("/", 1)[0] + "/grape_dev_mgmt"

    mg = _conn(mgmt_dsn)
    with mg.cursor() as cur:
        cur.execute("SELECT org_id, repo_name FROM managed_repos LIMIT %s", (args.limit,))
        repos = list(cur.fetchall())
        cur.execute("SELECT id FROM organization LIMIT %s", (args.limit,))
        orgs = [str(r["id"]) for r in cur.fetchall()]
    mg.close()

    print(f"repos={len(repos)} orgs={len(orgs)} mode={'APPLY' if args.apply else 'DRY-RUN'}")

    if args.apply:
        au = _conn(auth_dsn)
        with au.cursor() as cur:
            for r in repos:
                cur.execute(
                    "REPLACE INTO grape_t_auth_meta(k,v) VALUES(%s,'1')",
                    (f"repo_default:{r['org_id']}:{r['repo_name']}",),
                )
            for org in orgs:
                cur.execute("DELETE FROM grape_t_auth_meta WHERE k=%s", (f"org_default:{org}",))
                cur.execute("INSERT INTO grape_t_auth_meta(k,v) VALUES(%s,'members')",
                            (f"org_default:{org}",))
        au.commit()
        with au.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM grape_t_auth_meta WHERE k LIKE 'repo_default:%'")
            print("  repo_default rows:", cur.fetchone()["n"])
            cur.execute("SELECT COUNT(*) AS n FROM grape_t_auth_meta WHERE k LIKE 'org_default:%'")
            print("  org_default rows:", cur.fetchone()["n"])
        au.close()
    else:
        print("  dry-run：未写任何数据；--apply 才执行")

    return 0


if __name__ == "__main__":
    sys.exit(main())