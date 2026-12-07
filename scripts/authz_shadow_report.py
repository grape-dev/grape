"""影子差异报表：聚合 mgmt 日志或 auth 判定流水里的拒绝。

两种来源（二选一）：
  journalctl -u grape@mgmt --since "24 hours ago" --no-pager | \
    python scripts/authz_shadow_report.py
  python scripts/authz_shadow_report.py --file /tmp/shadow.log
  python scripts/authz_shadow_report.py --decisions --authz-url http://127.0.0.1:38085

`--decisions` 更可靠：影子期每次 check 都落 decision_log，不依赖 mgmt 日志去向。
只读，不写任何状态。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from collections import Counter

LINE = re.compile(
    r"\[AUTHZ\]\s+shadow\s+deny\s+subject=(?P<subject>\S*)\s+cap=(?P<cap>\S*)\s+scope=(?P<scope>\S*)\s+reason=(?P<reason>\S*)"
)


def parse(lines) -> list[dict]:
    out = []
    for line in lines:
        m = LINE.search(line)
        if m:
            out.append(m.groupdict())
    return out


def from_decisions(authz_url: str) -> list[dict]:
    base = authz_url.rstrip("/")
    token = os.environ.get("GRAPE_AUTHZ_TOKEN", "").strip()
    with urllib.request.urlopen(base + "/health", timeout=5) as resp:
        version = json.loads(resp.read().decode()).get("contract_version", "")
    headers = {"X-Contract-Version": version}
    if token:
        headers["X-Authz-Token"] = token
    req = urllib.request.Request(base + "/v1/decisions?limit=500", headers=headers)
    with urllib.request.urlopen(req, timeout=10) as resp:
        items = json.loads(resp.read().decode()).get("items", [])
    return [
        {"subject": it.get("subject_id", ""), "cap": it.get("capability", ""),
         "scope": it.get("scope_ref", ""), "reason": it.get("reason", "")}
        for it in items if int(it.get("allow") or 0) == 0
    ]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default="")
    parser.add_argument("--decisions", action="store_true")
    parser.add_argument("--authz-url", default="http://127.0.0.1:38085")
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if args.decisions:
        entries = from_decisions(args.authz_url)
    elif args.file:
        with open(args.file, encoding="utf-8", errors="ignore") as fh:
            entries = parse(fh)
    else:
        entries = parse(sys.stdin)

    reasons = Counter(e["reason"] for e in entries)
    caps = Counter(e["cap"] for e in entries)
    scopes = Counter(e["scope"] for e in entries)
    report = {
        "total": len(entries),
        "by_reason": dict(reasons.most_common()),
        "top_capabilities": dict(caps.most_common(args.top)),
        "top_scopes": dict(scopes.most_common(args.top)),
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"shadow deny total = {report['total']}")
        print("by reason:")
        for reason, count in reasons.most_common():
            print(f"  {reason}: {count}")
        print(f"top {args.top} capabilities:")
        for cap, count in caps.most_common(args.top):
            print(f"  {cap}: {count}")
        print(f"top {args.top} scopes:")
        for scope, count in scopes.most_common(args.top):
            print(f"  {scope}: {count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())