"""从 grape_dev_mgmt 回填 auth 主体 + 组织绑定（幂等；默认 dry-run）。

用途：开 shadow 之前先把「账号 / 组织成员」灌进 auth，否则影子会全是
SUBJECT_DISABLED / NOT_MEMBER，差异没有信号。

范围（本期）：
- grape_accounts → subject（grape:<id>，human；status!=1 → disable）
- organization.owner_id → org-owner 绑定（scope=org:<id>）
- org_member.role → owner/admin/member 绑定
不做：仓库协作者（事实在 VCS，走 D12 对账）、组织默认档（业务设置里没有权威值）

用法（ECS）：
  TOKEN=$(grep ^GRAPE_AUTHZ_TOKEN /etc/grape-authz/env | cut -d= -f2-)
  GRAPE_AUTHZ_TOKEN=$TOKEN venv/bin/python scripts/authz_backfill.py --dry-run
  GRAPE_AUTHZ_TOKEN=$TOKEN venv/bin/python scripts/authz_backfill.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlparse, unquote

ENV_FILE = Path("/etc/grape-authz/env")
ROLE_MAP = {"owner": "org-owner", "admin": "org-admin", "member": "org-member"}


def _authz_env() -> dict[str, str]:
    data: dict[str, str] = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                data[k.strip()] = v.strip()
    return data


def _mgmt_dsn() -> str:
    dsn = os.environ.get("GRAPE_MGMT_DSN", "").strip() or _authz_env().get("GRAPE_AUTHZ_DSN", "")
    if not dsn:
        raise SystemExit("缺 GRAPE_MGMT_DSN / GRAPE_AUTHZ_DSN")
    if "/" not in dsn:
        raise SystemExit("DSN 形态不对")
    return dsn.rsplit("/", 1)[0] + "/grape_dev_mgmt"


def _api(base: str, token: str, version: str, method: str, path: str, payload=None):
    headers = {"Content-Type": "application/json", "X-Contract-Version": version}
    if token:
        headers["X-Authz-Token"] = token
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--authz-url", default=os.environ.get("GRAPE_AUTHZ_BASE_URL", "http://127.0.0.1:38085"))
    parser.add_argument("--apply", action="store_true", help="缺省 dry-run")
    parser.add_argument("--limit", type=int, default=10000)
    args = parser.parse_args()
    base = args.authz_url.rstrip("/")
    token = os.environ.get("GRAPE_AUTHZ_TOKEN", "").strip()

    import pymysql

    u = urlparse(_mgmt_dsn())
    conn = pymysql.connect(host=u.hostname, port=u.port or 3306,
                           user=unquote(u.username or ""), password=unquote(u.password or ""),
                           database=(u.path or "").lstrip("/"), connect_timeout=10,
                           cursorclass=pymysql.cursors.DictCursor)
    with conn.cursor() as cur:
        cur.execute("SELECT id, status FROM grape_accounts LIMIT %s", (args.limit,))
        accounts = list(cur.fetchall())
        cur.execute("SELECT id, owner_id FROM organization LIMIT %s", (args.limit,))
        orgs = list(cur.fetchall())
        cur.execute("SELECT org_id, user_id, role FROM org_member LIMIT %s", (args.limit,))
        members = list(cur.fetchall())
    conn.close()

    version = _api(base, token, "", "GET", "/health")["contract_version"]
    print(f"accounts={len(accounts)} orgs={len(orgs)} members={len(members)} "
          f"mode={'APPLY' if args.apply else 'DRY-RUN'}")

    # 确保组织包存在（系统包已存在时跳过，避免触碰只读系统包）
    existing = {b["code"] for b in _api(base, token, version, "GET", "/v1/roles?org_id=")["items"]}
    for code in ("org-member", "org-admin", "org-owner"):
        if code not in existing:
            if args.apply:
                _api(base, token, version, "PUT", f"/v1/roles/{code}",
                     {"code": code, "selector": {"actions": ["org.*"] if code == "org-owner"
                                                 else (["org.member.*", "org.role.grant",
                                                        "org.settings.write", "org.repo.create"]
                                                       if code == "org-admin" else ["org.member.read"])}})
            print(f"  bundle {code}: {'created' if args.apply else 'would create'}")

    if args.apply:
        for acc in accounts:
            ref = f"grape:{acc['id']}"
            _api(base, token, version, "POST", "/v1/subjects/upsert", {"external_ref": ref, "kind": "human"})
            if int(acc.get("status") or 1) != 1:
                _api(base, token, version, "POST", "/v1/subjects/upsert",
                     {"external_ref": ref, "kind": "human", "op": "disable"})
        print(f"  subjects upserted: {len(accounts)}")

        binds = 0
        for org in orgs:
            if org.get("owner_id") not in (None, ""):
                _api(base, token, version, "POST", "/v1/bindings",
                     {"op": "grant", "subject": f"grape:{org['owner_id']}",
                      "bundle": "org-owner", "scope": f"org:{org['id']}"})
                binds += 1
        for m in members:
            role = ROLE_MAP.get(str(m.get("role") or "member").lower())
            if not role:
                continue
            _api(base, token, version, "POST", "/v1/bindings",
                 {"op": "grant", "subject": f"grape:{m['user_id']}",
                  "bundle": role, "scope": f"org:{m['org_id']}"})
            binds += 1
        print(f"  bindings granted: {binds}")
    else:
        print("  dry-run：未写任何数据；--apply 才执行")

    return 0


if __name__ == "__main__":
    sys.exit(main())