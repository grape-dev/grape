"""清理 demo 能力码：删除无效码、从包/绑定快照中剔除、修正 password 的 resource。

默认 dry-run；`--apply` 才写。先 `--backup-out` 导出受影响行，再写库。

无效码来自 `module='demo'` 的测试登记，代码中没有守卫引用：
  repo.issue.invoke / repo.issue.review / repo.issue.write
`repo.issue.write` 与 `repo.issue.update` 语义重复。
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

BAD_CODES = ("repo.issue.invoke", "repo.issue.review", "repo.issue.write")
FIX_RESOURCE = {"self.password.write": "password"}


def _dsn() -> str:
    env = Path("/etc/grape-authz/env")
    if env.exists():
        for line in env.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("GRAPE_AUTHZ_DSN="):
                return line.split("=", 1)[1].strip()
    return os.environ.get("GRAPE_AUTHZ_DSN", "").strip()


def _conn(dsn: str):
    import pymysql

    u = urlparse(dsn)
    return pymysql.connect(host=u.hostname, port=u.port or 3306,
                           user=unquote(u.username or ""), password=unquote(u.password or ""),
                           database=(u.path or "").lstrip("/"), cursorclass=pymysql.cursors.DictCursor,
                           autocommit=False)


def _clean_list(raw: str | None) -> tuple[str, int]:
    if not raw:
        return raw or "", 0
    try:
        items = json.loads(raw)
    except Exception:  # noqa: BLE001
        return raw, 0
    if not isinstance(items, list):
        return raw, 0
    kept = [x for x in items if x not in BAD_CODES]
    return json.dumps(kept, ensure_ascii=False), len(items) - len(kept)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--backup-out", default="")
    args = ap.parse_args()
    dsn = _dsn()
    if not dsn:
        print("缺 GRAPE_AUTHZ_DSN")
        return 2

    c = _conn(dsn)
    cur = c.cursor()
    fmt = ",".join(["%s"] * len(BAD_CODES))
    cur.execute(f"SELECT * FROM grape_t_auth_capability WHERE code IN ({fmt})", BAD_CODES)
    caps = cur.fetchall()
    cur.execute(f"SELECT * FROM grape_t_auth_bundle_capability WHERE capability_code IN ({fmt})", BAD_CODES)
    bundle_caps = cur.fetchall()
    cur.execute("SELECT id,code,selector FROM grape_t_auth_bundle")
    bundles = []
    for b in cur.fetchall():
        raw = b.get("selector") or ""
        fixed, n = _clean_list(raw)
        if n:
            bundles.append({"id": b["id"], "code": b["code"], "before": raw, "after": fixed})

    cur.execute("SELECT id,bundle_id,caps_snapshot,exclusions FROM grape_t_auth_binding")
    bindings = []
    for b in cur.fetchall():
        snap, n1 = _clean_list(b.get("caps_snapshot"))
        exc, n2 = _clean_list(b.get("exclusions"))
        if n1 or n2:
            bindings.append({"id": b["id"], "caps_snapshot": snap,
                             "exclusions": exc, "removed": n1 + n2})

    print(f"caps={len(caps)} bundle_caps={len(bundle_caps)} bundles={len(bundles)} bindings={len(bindings)}")
    if args.backup_out:
        Path(args.backup_out).write_text(json.dumps({
            "ts": time.time(), "caps": caps, "bundle_caps": bundle_caps,
            "bundles": bundles, "bindings": bindings,
        }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print("backup", args.backup_out)
    if not args.apply:
        print("dry-run；--apply 才写")
        return 0

    for b in bundles:
        cur.execute("UPDATE grape_t_auth_bundle SET selector=%s WHERE id=%s", (b["after"], b["id"]))
    for b in bindings:
        cur.execute("UPDATE grape_t_auth_binding SET caps_snapshot=%s, exclusions=%s WHERE id=%s",
                    (b["caps_snapshot"], b["exclusions"], b["id"]))
    cur.execute(f"DELETE FROM grape_t_auth_bundle_capability WHERE capability_code IN ({fmt})", BAD_CODES)
    cur.execute(f"DELETE FROM grape_t_auth_capability WHERE code IN ({fmt})", BAD_CODES)
    for code, resource in FIX_RESOURCE.items():
        cur.execute("UPDATE grape_t_auth_capability SET resource=%s WHERE code=%s", (resource, code))
    c.commit()
    c.close()
    print("applied")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())