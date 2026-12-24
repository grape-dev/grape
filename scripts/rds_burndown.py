#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
OWNER = REPO / "configs/table_ownership.json"
BASELINE = REPO / "docs/weekly-11/foreign-refs-allowlist.csv"


def _load_scanner():
    spec = importlib.util.spec_from_file_location("ftr", REPO / "scripts/foreign_table_refs.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def static_backlog() -> tuple[list[dict], int]:
    scanner = _load_scanner()
    owner = scanner.load_owner_json(OWNER)
    rows = scanner.scan(REPO / "src", owner)
    backlog = []
    total = 0
    for r in rows:
        by = {d: n for d, n in r["_by"].items() if d not in (r["owner_domain"], "other")}
        n = sum(by.values())
        if not n:
            continue
        total += n
        files = [f for f in r["_files"] if not f.startswith(f"src/domains/{r['owner_domain']}/")]
        backlog.append({"table": r["table"], "owner": r["owner_domain"], "refs": n,
                        "consumers": by, "files": files[:5]})
    backlog.sort(key=lambda x: -x["refs"])
    return backlog, total


def baseline_pairs() -> int:
    if not BASELINE.is_file():
        return -1
    with BASELINE.open(newline="", encoding="utf-8") as f:
        return sum(1 for _ in csv.DictReader(f))


def rank_files(top: int = 12) -> None:
    import collections
    import importlib.util

    spec = importlib.util.spec_from_file_location("ftr", REPO / "scripts/foreign_table_refs.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    mod_sys = __import__("sys")
    mod_sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    owner = mod.load_owner_json(OWNER)
    per: collections.Counter = collections.Counter()
    tabs: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for path in sorted((REPO / "src").rglob("*.py")):
        dom = mod.domain_of(path.relative_to(REPO / "src"))
        for name in mod._REF_RE.findall(path.read_text("utf-8", errors="replace")):
            if name in owner and owner[name] != dom:
                key = str(path.relative_to(REPO))
                per[key] += 1
                tabs[key][name] += 1
    print(f"[归位候选] 有跨域引用的文件 {len(per)} 个，合计 {sum(per.values())} 处")
    for f, n in per.most_common(top):
        top_tables = ", ".join(f"{t}:{c}" for t, c in tabs[f].most_common(3))
        print(f"  {n:>4}  {f}  ← {top_tables}")


def smoke_backlog() -> tuple[list[dict], int]:
    cmd = [sys.executable, str(REPO / "scripts/stage_api_smoke.py"), "--with-ids", "--write", "--json"]
    if os.environ.get("STAGE_DB_USER"):
        cmd += ["--db-user", os.environ["STAGE_DB_USER"]]
    if os.environ.get("STAGE_DB_PWD"):
        cmd += ["--db-password", os.environ["STAGE_DB_PWD"]]
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=REPO, timeout=900)
    payload = None
    out = (proc.stdout or "").strip()
    for candidate in (out, out[out.find("{"):] if "{" in out else ""):
        try:
            cand = json.loads(candidate)
        except Exception:
            continue
        if isinstance(cand, dict) and "total" in cand:
            payload = cand
            break
    if payload is None:
        return [{"path": "<smoke 未产出 JSON>", "error": (proc.stderr or "")[-300:]}], 1
    failed = payload.get("failed") or []
    return failed, len(failed)


def report(it: int, smoke: bool) -> int:
    backlog, total = static_backlog()
    print(f"\n===== 第 {it} 轮 =====")
    print(f"[静态] 剩余跨域 SQL：{total} 处 / {len(backlog)} 张表（基线 pair 数 {baseline_pairs()}）")
    for row in backlog[:12]:
        cons = ",".join(f"{d}:{n}" for d, n in sorted(row["consumers"].items(), key=lambda kv: -kv[1]))
        print(f"  {row['refs']:>4}  {row['table']:<32} owner={row['owner']:<8} ← {cons}")
        for f in row["files"][:3]:
            print(f"        {f}")
    if len(backlog) > 12:
        print(f"  … 其余 {len(backlog) - 12} 张表见 docs/weekly-11/independent-rds-foreign-table-matrix.csv")

    smoke_fail = 0
    if smoke:
        failed, smoke_fail = smoke_backlog()
        print(f"[运行] stage 冒烟失败：{smoke_fail}")
        for f in failed[:15]:
            print(f"  {f.get('status')} {f.get('path')}  {str(f.get('error'))[:100]}")

    if total == 0 and smoke_fail == 0:
        print("\nRESULT: 清零（静态 0 / 运行 0）")
        return 0
    print(f"\nRESULT: 未清零（静态 {total} / 运行 {smoke_fail}）")
    return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="三库独立化剩余工作清单")
    ap.add_argument("--loop", type=int, default=1, help="连续跑几轮（默认 1）")
    ap.add_argument("--rank", action="store_true", help="列出跨域引用最多的文件（归位候选）")
    ap.add_argument("--smoke", action="store_true", help="叠加 stage 冒烟（需要 stage DSN）")
    args = ap.parse_args(argv)
    if args.rank:
        rank_files()
    rc = 1
    for it in range(1, max(1, args.loop) + 1):
        rc = report(it, args.smoke)
        if rc == 0:
            break
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
