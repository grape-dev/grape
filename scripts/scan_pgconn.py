#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import csv
import json
import os
import sys

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
MANIFEST = os.path.join(REPO_ROOT, "configs", "table_ownership.json")
BASELINE = os.path.join(REPO_ROOT, "scripts", "pgconn_baseline.json")
SQL_KW = ("select ", "insert ", "update ", "delete ")
RISK_DOMAINS = ("runtime", "insight")


def load_owned() -> dict[str, set[str]]:
    data = json.load(open(MANIFEST, encoding="utf-8"))
    owned: dict[str, set[str]] = {}
    for table, domain in (data.get("tables") or {}).items():
        owned.setdefault(domain, set()).add(table.lower())
    return owned


def const_str(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value for v in node.values
                       if isinstance(v, ast.Constant) and isinstance(v.value, str))
    return None


def origin_of(expr, env: dict[str, str]) -> str:
    if isinstance(expr, ast.Name):
        return env.get(expr.id, "unknown")
    if isinstance(expr, ast.Call):
        f = expr.func
        if isinstance(f, ast.Attribute):
            base = f.value
            if isinstance(base, ast.Name) and base.id == "session_manager" and f.attr == "cursor":
                return "pg"
            if isinstance(base, ast.Name) and base.id in ("db", "_db"):
                return env.get(base.id, "unknown")
            if f.attr in ("read_one", "read_all") or f.attr.upper().endswith("_ANY"):
                return "owner"
            name = f.attr
        elif isinstance(f, ast.Name):
            name = f.id
        else:
            name = ""
        if name in ("db_pair", "owner_db", "owner_lock"):
            return "owner"
        if name in ("_any_cursor", "_owner_cursor", "read_one_any", "read_all_any"):
            return "owner"
        if name in ("cursor", "_domain_cursor", "cursor_for", "transaction_for"):
            return "domain"
    return "unknown"


def scan_file(path: str, rel: str, domain: str, owned: set[str]) -> list[dict]:
    try:
        tree = ast.parse(open(path, encoding="utf-8", errors="ignore").read())
    except SyntaxError:
        return []

    mod_env: dict[str, str] = {}

    def _collect_mod(stmts):
        for n in stmts:
            if isinstance(n, ast.ImportFrom):
                for a in n.names:
                    if n.module and n.module.endswith("session_manager") and a.name in ("db", "_db"):
                        mod_env[a.asname or a.name] = "pg"
            elif isinstance(n, ast.Assign):
                o = origin_of(n.value, mod_env)
                for t in n.targets:
                    if isinstance(t, ast.Name):
                        mod_env[t.id] = o
            elif isinstance(n, (ast.If, ast.Try)):
                for body in (n.body, getattr(n, "orelse", []), getattr(n, "finalbody", [])):
                    _collect_mod(body or [])
            elif isinstance(n, (ast.With, ast.AsyncWith)):
                _collect_mod(n.body)

    _collect_mod(tree.body)

    funcs = [n for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    by_name: dict[str, list] = {}
    for fn in funcs:
        by_name.setdefault(fn.name, []).append(fn)

    def _fn_env(fn, seeds: dict[str, str]) -> dict[str, str]:
        env = dict(mod_env)
        env.update(seeds)
        for n in ast.walk(fn):
            if isinstance(n, ast.ImportFrom):
                for a in n.names:
                    if n.module and n.module.endswith("session_manager") and a.name in ("db", "_db"):
                        env[a.asname or a.name] = "pg"
            elif isinstance(n, ast.Assign):
                o = origin_of(n.value, env)
                for t in n.targets:
                    if isinstance(t, ast.Name):
                        env[t.id] = o
                    elif isinstance(t, (ast.Tuple, ast.List)):
                        for el in t.elts:
                            if isinstance(el, ast.Name):
                                env[el.id] = o
            elif isinstance(n, ast.AnnAssign) and isinstance(n.value, ast.Call):
                if isinstance(n.target, ast.Name):
                    env[n.target.id] = origin_of(n.value, env)
            elif isinstance(n, (ast.With, ast.AsyncWith)):
                for item in n.items:
                    if item.optional_vars is not None and isinstance(item.optional_vars, ast.Name):
                        env[item.optional_vars.id] = origin_of(item.context_expr, env)
        return env

    pg_params: dict[tuple[str, str], set[str]] = {}
    seeds: dict[str, dict[str, str]] = {}
    for _ in range(5):
        changed = False
        for fn in funcs:
            env = _fn_env(fn, seeds.get(fn.name, {}))
            for n in ast.walk(fn):
                if not (isinstance(n, ast.Call) and n.args):
                    continue
                callee = None
                skip_self = 0
                if isinstance(n.func, ast.Name) and n.func.id in by_name:
                    callee = n.func.id
                elif isinstance(n.func, ast.Attribute) and n.func.attr in by_name \
                        and isinstance(n.func.value, ast.Name) and n.func.value.id == "self":
                    callee = n.func.attr
                    skip_self = 1
                if callee is None:
                    continue
                for target in by_name[callee]:
                    params = [a.arg for a in target.args.args]
                    for i, arg in enumerate(n.args):
                        if skip_self + i >= len(params):
                            break
                        o = origin_of(arg, env)
                        key = (callee, params[skip_self + i])
                        if o == "pg" and key not in pg_params:
                            pg_params[key] = set()
                        if o == "pg" and "pg" not in pg_params[key]:
                            pg_params[key].add("pg")
                            seeds.setdefault(callee, {}).setdefault(params[skip_self + i], "pg")
                            changed = True
        if not changed:
            break

    out = []
    for fn in funcs:
        env = _fn_env(fn, seeds.get(fn.name, {}))
        for n in ast.walk(fn):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                    and n.func.attr in ("execute", "executemany") and n.args:
                sql = const_str(n.args[0])
                if not sql:
                    continue
                low = " " + sql.lower().replace("\n", " ") + " "
                tables = sorted(t for t in owned
                                if f" {t} " in low or f"`{t}`" in low or f"{t}(" in low)
                if not tables:
                    continue
                if origin_of(n.func.value, env) != "pg":
                    continue
                out.append({
                    "domain": domain,
                    "file": rel,
                    "line": getattr(n, "lineno", 0),
                    "func": fn.name,
                    "tables": ",".join(tables),
                    "sql": " ".join(sql.split())[:120],
                })
    return out


def walk_src() -> list[dict]:
    if not os.path.isdir(os.path.join(REPO_ROOT, "src")):
        print("[FATAL] src/ not found", file=sys.stderr)
        raise SystemExit(2)
    if not os.path.isfile(MANIFEST):
        print(f"[FATAL] ownership manifest missing: {MANIFEST}", file=sys.stderr)
        raise SystemExit(2)
    owned = load_owned()
    sites = []
    for root, _dirs, files in os.walk(os.path.join(REPO_ROOT, "src")):
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(root, name)
            rel = os.path.relpath(path, REPO_ROOT)
            parts = rel.split(os.sep)
            if len(parts) < 3 or parts[1] != "domains":
                continue
            domain = parts[2]
            sites.extend(scan_file(path, rel, domain, owned.get(domain, set())))
    if not sites:
        print("[FATAL] 0 site scanned — 判据或路径异常（fail-closed）", file=sys.stderr)
        raise SystemExit(2)
    return sites


def summarize(sites: list[dict]) -> dict:
    risk = [s for s in sites if s["domain"] in RISK_DOMAINS]
    by_file: dict[str, int] = {}
    for s in risk:
        by_file[s["file"]] = by_file.get(s["file"], 0) + 1
    return {
        "total_sites": len(sites),
        "risk_sites": len(risk),
        "risk_domains": {d: sum(1 for s in risk if s["domain"] == d) for d in RISK_DOMAINS},
        "files": dict(sorted(by_file.items())),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="pg-connection SQL site scanner")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--check", action="store_true", help="对比基线（棘轮：只减不增）")
    g.add_argument("--update-baseline", action="store_true", help="写入基线（下降后刷新）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--csv", metavar="PATH")
    args = ap.parse_args(argv)

    sites = walk_src()
    summary = summarize(sites)

    if args.csv:
        risk = [s for s in sites if s["domain"] in RISK_DOMAINS]
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=["domain", "file", "line", "func", "tables", "sql"])
            w.writeheader()
            w.writerows(sorted(risk, key=lambda s: (s["file"], s["line"])))
        print(f"CSV -> {args.csv} ({len(risk)} rows)")

    if args.json:
        print(json.dumps({"summary": summary, "sites": sites}, ensure_ascii=False, indent=1))
        return 0

    print(f"进程库 SQL 执行点 {summary['total_sites']}；"
          f"其中风险域（{'/'.join(RISK_DOMAINS)}）{summary['risk_sites']}")
    for f, n in sorted(summary["files"].items(), key=lambda x: -x[1])[:15]:
        print(f"  {n:3d}  {f}")

    if args.update_baseline:
        with open(BASELINE, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, ensure_ascii=False, indent=1, sort_keys=True)
            fh.write("\n")
        print(f"baseline updated -> {os.path.relpath(BASELINE, REPO_ROOT)}")
        return 0

    if args.check:
        if not os.path.isfile(BASELINE):
            print(f"[FATAL] baseline missing: {os.path.relpath(BASELINE, REPO_ROOT)}", file=sys.stderr)
            return 2
        base = json.load(open(BASELINE, encoding="utf-8"))
        base_files = base.get("files") or {}
        grew = []
        for f, n in summary["files"].items():
            old = int(base_files.get(f, 0))
            if n > old:
                grew.append(f"{f}: {old} -> {n}")
        if grew:
            print("\n[FAIL] 进程库执行点上升（分库后应改为 owner 域连接）：")
            for g_line in grew:
                print("  " + g_line)
            return 1
        print(f"\nOK: 未上升（基线 {base.get('risk_sites')} / 现 {summary['risk_sites']}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
