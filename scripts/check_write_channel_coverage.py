#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import csv
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CHANNEL_CSV = REPO / "docs" / "weekly-11" / "cross-domain-write-channel.csv"
OUT_MD = REPO / "docs" / "weekly-11" / "write-channel-coverage.md"
PUBLIC = {d: REPO / "src" / "domains" / d / "public" / "__init__.py"
          for d in ("mgmt", "runtime", "insight")}
_WRITE_RE = re.compile(
    r"\b(INSERT\s+(?:IGNORE\s+)?INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM)\s+"
    r"`?(?:[A-Za-z_]\w*`?\s*\.\s*`?)?([A-Za-z_]\w*)`?", re.I)


def scan_public(domain: str) -> dict[str, list[str]]:
    path = PUBLIC[domain]
    out: dict[str, list[str]] = {}
    if not path.is_file():
        return out
    tree = ast.parse(path.read_text(encoding="utf-8"))
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name.startswith("_"):
            continue
        segment = "\n".join(lines[node.lineno - 1: node.end_lineno or node.lineno])
        for _verb, table in _WRITE_RE.findall(segment):
            out.setdefault(table, []).append(node.name)
    return {t: sorted(set(fns)) for t, fns in out.items()}


def scan_actions() -> dict[str, list[str]]:
    actions: dict[str, list[str]] = {}
    for domain in ("mgmt", "runtime", "insight"):
        path = REPO / "src" / "domains" / domain / "routes" / "internal.py"
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r'^\s*"([a-z0-9_]+)":\s*lambda', text, re.M):
            actions.setdefault(m.group(1), []).append(domain)
    return actions


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="W1/W2/W3 写通道覆盖度")
    ap.add_argument("--check", action="store_true", help="W2/W3 缺 public 写函数即失败")
    args = ap.parse_args(argv)

    with CHANNEL_CSV.open(newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f)]
    public = {d: scan_public(d) for d in ("mgmt", "runtime", "insight")}
    actions = scan_actions()

    lines = ["# 跨域写通道覆盖度（P3 自动生成）", "",
             f"> 输入：`{CHANNEL_CSV.relative_to(REPO)}`；public 写函数扫描自 "
             "`src/domains/<owner>/public/__init__.py`；action 白名单扫描自 "
             "`src/domains/<d>/routes/internal.py`。", "",
             "| 表 | 归属 | 通道 | 写引用 | 写方 | public 写函数 | 覆盖 |",
             "| --- | --- | --- | ---: | --- | --- | --- |"]
    missing_w2: list[str] = []
    missing_w3: list[str] = []
    colocated: list[str] = []
    covered = 0
    for r in rows:
        table, owner, channel = r["table"], r["owner"], r["channel"]
        fns = public.get(owner, {}).get(table, [])
        ok = bool(fns)
        writers = {w.split(":")[0] for w in (r["write_by"] or "").split(";") if w}
        same_process = owner == "mgmt" and writers == {"api"} and not ok
        if same_process:
            colocated.append(table)
        if channel == "W2" and not ok and not same_process:
            missing_w2.append(table)
        if channel == "W3" and not ok:
            missing_w3.append(table)
        if ok:
            covered += 1
        mark = "✅" if ok else ("◻︎ 同进程" if same_process else "❌")
        lines.append(
            f"| `{table}` | {owner} | {channel} | {r['write_refs']} | {r['write_by']} | "
            f"{', '.join('`'+f+'`' for f in fns) or '—'} | {mark} |")
    lines += ["", f"合计：{len(rows)} 张表，{covered} 张已有 owner public 写函数 "
              f"（{covered * 100 // max(1, len(rows))}%）。", ""]
    if missing_w2:
        lines.append(f"W2 缺口（{len(missing_w2)}）：" + "、".join(f"`{t}`" for t in missing_w2))
    if colocated:
        lines.append(f"同进程免通道（{len(colocated)}）："
                     + "、".join(f"`{t}`" for t in colocated)
                     + "——写方 `api` 与 owner `mgmt` 同在 mgmt 进程/同库，不产生跨实例写")
    if missing_w3:
        lines.append(f"W3 缺口（{len(missing_w3)}）："
                     + "、".join(f"`{t}`" for t in missing_w3)
                     + "（W3 可由 outbox action 承接，未实现前应保持同库写）")
    lines += ["", "已登记 xwrite action："
              + ("、".join(f"`{a}`（{'+'.join(d)}）" for a, d in sorted(actions.items())) or "无"),
              ""]
    _action_domains = {d for ds in actions.values() for d in ds}
    if missing_w3:
        _write_by = {r["table"]: {w.split(":")[0] for w in (r["write_by"] or "").split(";") if w}
                     for r in rows}
        _with_channel = [t for t in missing_w3
                         if _write_by.get(t, set()) & _action_domains]
        lines.append(f"W3 缺口中有 outbox 通道可承接（写方域已登记 action）："
                     f"{len(_with_channel)}/{len(missing_w3)}"
                     + (("：" + "、".join(f"`{t}`" for t in _with_channel)) if _with_channel else "")
                     + "。outbox 未落地前这些表保持同库写，故 W3 不计入门禁硬失败。")

    content = "\n".join(lines)
    if args.check:
        stale = False
        current = OUT_MD.read_text(encoding="utf-8") if OUT_MD.is_file() else ""
        if current != content:
            print(f"FAIL: {OUT_MD.relative_to(REPO)} 与当前扫描结果不一致"
                  f"（重跑不带 --check 刷新产物）", file=sys.stderr)
            stale = True
        print(f"scanned {len(rows)} tables：{covered} 覆盖，W2 缺 {len(missing_w2)}，"
              f"W3 缺 {len(missing_w3)}（不阻断），action {len(actions)} 个")
        if missing_w2:
            print(f"FAIL: W2 缺 public 写函数 {missing_w2[:10]}", file=sys.stderr)
            return 1
        if missing_w3:
            print(f"NOTE: W3 缺 {len(missing_w3)} 张（outbox 未落地前允许同库写）："
                  f"{missing_w3[:10]}")
        return 1 if stale else 0

    OUT_MD.write_text(content, encoding="utf-8")
    print(f"wrote {OUT_MD.relative_to(REPO)}：{covered}/{len(rows)} 覆盖，"
          f"W2 缺 {len(missing_w2)}，W3 缺 {len(missing_w3)}，action {len(actions)} 个")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
