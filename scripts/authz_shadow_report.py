"""影子差异报表：聚合 mgmt 日志里的 [AUTHZ] shadow deny。

用法：
  journalctl -u grape@mgmt --since "24 hours ago" --no-pager | \
    python scripts/authz_shadow_report.py
  python scripts/authz_shadow_report.py --file /tmp/shadow.log

输出：总数、按 reason、按能力码、按 scope 的 Top N；可选 --json。
不写任何状态，纯只读。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default="")
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if args.file:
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