from __future__ import annotations

import argparse
import collections
import csv
import json
import re
import sys
from pathlib import Path

_REF_RE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|DELETE\s+FROM|TABLE)\s+"
    r"(?:`?[A-Za-z_][\w$]*`?\s*\.\s*)?"
    r"`?([A-Za-z_][\w$]*)`?",
    re.I,
)
_DDL_RE = re.compile(
    r"\b(?:CREATE|ALTER|DROP|RENAME)\s+(?:TEMPORARY\s+)?TABLE\s+"
    r"(?:IF\s+(?:NOT\s+)?EXISTS\s+)?`?[A-Za-z_][\w$]*`?",
    re.I,
)
_SCHEMA_TO_DOMAIN = {
    "grape_mgmt_db": "mgmt",
    "grape_runtime_db": "runtime",
    "grape_insight_db": "insight",
}
BASELINE_FIELDS = ["table", "owner_domain", "consumer", "refs", "reason"]


def load_owner(path: Path) -> dict[str, str]:
    owner: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 2:
            continue
        schema, table = parts[0].strip(), parts[1].strip()
        domain = _SCHEMA_TO_DOMAIN.get(schema)
        if domain:
            owner[table] = domain
    return owner


def load_owner_json(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    per_domain = set(((data.get("_per_domain_tables") or {}).get("tables") or []))
    owner: dict[str, str] = {}
    for table, domain in (data.get("tables") or {}).items():
        if domain in ("mgmt", "runtime", "insight") and table not in per_domain:
            owner[table] = domain
    return owner


def domain_of(rel: Path) -> str:
    parts = rel.parts
    if parts and parts[0] == "domains" and len(parts) >= 2:
        return parts[1]
    if parts and parts[0] in ("api", "kernel"):
        return parts[0]
    return "other"


def scan(src: Path, owner: dict[str, str]) -> list[dict]:
    refs: collections.Counter = collections.Counter()
    files: dict[str, set[str]] = collections.defaultdict(set)
    known = set(owner)
    for path in sorted(src.rglob("*.py")):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = path.relative_to(src)
        dom = domain_of(rel)
        found = collections.Counter()
        for name in _REF_RE.findall(_DDL_RE.sub(" ", text)):
            if name in known:
                found[name] += 1
        for table, n in found.items():
            refs[(table, dom)] += n
            files[table].add(str(Path(src.name) / rel))
    rows = []
    for table, own in owner.items():
        if not files.get(table):
            continue
        by: collections.Counter = collections.Counter()
        for (t, d), n in refs.items():
            if t == table:
                by[d] += n
        if set(by) <= {own}:
            continue
        rows.append({
            "table": table,
            "owner_domain": own,
            "sql_references": sum(by.values()),
            "consumer_domains": ";".join(f"{d}:{n}" for d, n in by.most_common()),
            "consumer_files": len(files[table]),
            "_by": dict(by),
            "_files": sorted(files[table]),
        })
    rows.sort(key=lambda r: (-r["sql_references"], r["table"]))
    return rows


def cross_pairs(rows: list[dict]) -> dict[tuple[str, str], int]:
    pairs: dict[tuple[str, str], int] = {}
    for row in rows:
        own = row["owner_domain"]
        for consumer, n in row["_by"].items():
            if consumer == own or consumer == "other":
                continue
            pairs[(row["table"], consumer)] = n
    return pairs


def load_baseline(path: Path) -> dict[tuple[str, str], int]:
    base: dict[tuple[str, str], int] = {}
    if not path.is_file():
        return base
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if not row.get("table") or not row.get("consumer"):
                continue
            base[(row["table"].strip(), row["consumer"].strip())] = int(row["refs"])
    return base


def load_baseline_reasons(path: Path) -> dict[tuple[str, str], str]:
    reasons: dict[tuple[str, str], str] = {}
    if not path.is_file():
        return reasons
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if not row.get("table") or not row.get("consumer"):
                continue
            reason = (row.get("reason") or "").strip()
            if reason:
                reasons[(row["table"].strip(), row["consumer"].strip())] = reason
    return reasons


def write_baseline(path: Path, rows: list[dict],
                   reasons: dict[tuple[str, str], str] | None = None,
                   ) -> dict[tuple[str, str], int]:
    pairs = cross_pairs(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=BASELINE_FIELDS)
        w.writeheader()
        for (table, consumer), n in sorted(pairs.items()):
            w.writerow({
                "table": table,
                "owner_domain": next(r["owner_domain"] for r in rows if r["table"] == table),
                "consumer": consumer,
                "refs": n,
                "reason": (reasons or {}).get((table, consumer), ""),
            })
    return pairs


def check(rows: list[dict], baseline: dict[tuple[str, str], int],
          reasons: dict[tuple[str, str], str] | None = None,
          ) -> tuple[list[str], list[str]]:
    current = cross_pairs(rows)
    violations: list[str] = []
    improvements: list[str] = []
    reasons = reasons or {}
    for key, n in sorted(current.items()):
        allowed = baseline.get(key)
        note = f"（登记理由：{reasons[key]}）" if reasons.get(key) else ""
        if allowed is None:
            violations.append(f"新增跨域引用 {key[0]}←{key[1]}: {n} 处（未在 allowlist）{note}")
        elif n > allowed:
            violations.append(f"跨域引用上升 {key[0]}←{key[1]}: {allowed} → {n}{note}")
        elif n < allowed:
            improvements.append(f"下降 {key[0]}←{key[1]}: {allowed} → {n}")
    for key in sorted(set(baseline) - set(current)):
        improvements.append(f"清零 {key[0]}←{key[1]}: {baseline[key]} → 0")
    return violations, improvements


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="盘点/守卫外域表引用（三库独立化）")
    src_group = ap.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--owner", help="owner.tsv：schema\\ttable 每行一条")
    src_group.add_argument("--owner-json", help="configs/table_ownership.json（离线归属清单）")
    ap.add_argument("--src", default="src", help="源码根目录（默认 src）")
    ap.add_argument("--out", default="", help="输出盘点 CSV 路径（缺省打印前 30 行）")
    ap.add_argument("--baseline", default="docs/weekly-11/foreign-refs-allowlist.csv",
                    help="棘轮基线 CSV（默认 docs/weekly-11/foreign-refs-allowlist.csv）")
    ap.add_argument("--check", action="store_true", help="对比基线：新增/上升即失败（exit 1）")
    ap.add_argument("--update-baseline", action="store_true",
                    help="用当前结果重写基线（只应在引用数**下降**后执行）")
    args = ap.parse_args(argv)

    if args.owner_json:
        owner = load_owner_json(Path(args.owner_json))
    else:
        owner = load_owner(Path(args.owner))
    rows = scan(Path(args.src), owner)
    baseline_path = Path(args.baseline)
    base = load_baseline(baseline_path)
    reasons = load_baseline_reasons(baseline_path)

    if args.out:
        fields = ["table", "owner_domain", "sql_references", "consumer_domains", "consumer_files"]
        with open(args.out, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        print(f"wrote {len(rows)} rows to {args.out}")
    else:
        for r in rows[:30]:
            print({k: v for k, v in r.items() if not k.startswith("_")})

    total = sum(r["sql_references"] for r in rows)
    cross_total = sum(cross_pairs(rows).values())
    print(f"tables={len(rows)} sql_references={total} cross_domain_refs={cross_total} "
          f"pairs={len(cross_pairs(rows))} baseline={baseline_path}"
          f"{' (missing)' if not baseline_path.exists() else ''}")

    if args.update_baseline:
        if base:
            violations, _ = check(rows, base, reasons)
            if violations:
                print("拒绝刷新基线：存在新增/上升的外域引用，先修代码：", file=sys.stderr)
                for v in violations:
                    print("  " + v, file=sys.stderr)
                return 1
        pairs = write_baseline(baseline_path, rows, reasons)
        print(f"baseline updated: {len(pairs)} pairs, {sum(pairs.values())} refs")
        return 0

    if args.check:
        if not baseline_path.exists():
            print(f"基线文件不存在：{baseline_path}", file=sys.stderr)
            return 2
        violations, improvements = check(rows, base, reasons)
        for i in improvements[:20]:
            print("  ↓ " + i)
        if len(improvements) > 20:
            print(f"  ↓ ... 共 {len(improvements)} 项下降/清零")
        if violations:
            print(f"FAIL: {len(violations)} 项跨域引用新增/上升", file=sys.stderr)
            for v in violations:
                print("  ✗ " + v, file=sys.stderr)
            return 1
        print("OK: 外域引用未上升（棘轮通过）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
