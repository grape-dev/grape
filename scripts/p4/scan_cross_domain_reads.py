#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
OWNERSHIP_MANIFEST = REPO_ROOT / "configs" / "table_ownership.json"
BASELINE = REPO_ROOT / "scripts" / "p4" / "read_inventory_baseline.json"

LIB_FUNCS: dict[str, str] = {
    "mgmt_lib": "mgmt",
    "runtime_lib": "runtime",
    "insight_lib": "insight",
}

NAMED_QUERY_ATTRS = frozenset({"read_one", "read_all"})

_TABLE_POS_RE = re.compile(r"(?i)\b(FROM|JOIN)(\s+)([`\"\[]?)(\w+)([`\"\]]?)")

_SKIP_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)

CLS_AUTO = "auto"
CLS_DYN_COLUMN = "manual_dynamic_column"
CLS_DYN_IN = "manual_dynamic_in"
CLS_DYN_OTHER = "manual_dynamic_other"
CLS_NON_FETCH = "manual_non_fetch"

CLS_ORDER: tuple[str, ...] = (CLS_AUTO, CLS_DYN_COLUMN, CLS_DYN_IN,
                              CLS_DYN_OTHER, CLS_NON_FETCH)

_STATUS_CONVERTED = "converted"
_STATUS_BARE = "bare"


@dataclass
class ReadSite:

    file: str
    line: int
    func: str
    host: str
    status: str
    classification: str
    tables: list[str]
    dynamic: bool
    sql: str

    def as_dict(self) -> dict:
        return {
            "file": self.file, "line": self.line, "func": self.func,
            "host": self.host, "status": self.status,
            "classification": self.classification,
            "tables": self.tables, "dynamic": self.dynamic, "sql": self.sql,
        }


@dataclass
class Inventory:

    files_scanned: int = 0
    sites: list[ReadSite] = field(default_factory=list)

    def count(self, status: str | None = None) -> int:
        return sum(1 for s in self.sites if status is None or s.status == status)

    @property
    def bare(self) -> list[ReadSite]:
        return [s for s in self.sites if s.status == _STATUS_BARE]

    @property
    def converted(self) -> list[ReadSite]:
        return [s for s in self.sites if s.status == _STATUS_CONVERTED]

    def by_table(self, status: str | None = None) -> dict[str, list[ReadSite]]:
        out: dict[str, list[ReadSite]] = {}
        for s in sorted(self.sites, key=lambda x: (x.file, x.line)):
            if status is not None and s.status != status:
                continue
            for t in s.tables:
                out.setdefault(t, []).append(s)
        return out

    DOMAIN_HOSTS = ("mgmt", "runtime", "insight")

    @staticmethod
    def _bare_by_table_cls(w1_bare: list[ReadSite]) -> dict[str, Counter]:
        out: dict[str, Counter] = {}
        for s in w1_bare:
            for tb in s.tables:
                out.setdefault(tb, Counter())[s.classification] += 1
        return out

    def stats(self) -> dict:
        bare_by_host = Counter(s.host for s in self.bare)
        cls_counter = Counter(s.classification for s in self.sites)
        w1 = [s for s in self.sites if s.host in self.DOMAIN_HOSTS]
        w1_bare = [s for s in w1 if s.status == _STATUS_BARE]
        shared = [s for s in self.sites if s.host not in self.DOMAIN_HOSTS]
        w1_bare_cls = Counter(s.classification for s in w1_bare)
        w1_bare_by_cls = self._bare_by_table_cls(w1_bare)
        return {
            "total": len(self.sites),
            "bare": len(self.bare),
            "converted": len(self.converted),
            "bare_by_host": dict(sorted(bare_by_host.items())),
            "w1_scope": {
                "bare": len(w1_bare),
                "bare_by_host": dict(sorted(
                    {**{h: 0 for h in self.DOMAIN_HOSTS},
                     **Counter(s.host for s in w1_bare)}.items())),
                "converted": len(w1) - len(w1_bare),
                "by_file_bare": dict(sorted(Counter(
                    s.file for s in w1_bare).most_common())),
                "classification": dict(sorted(Counter(
                    s.classification for s in w1).items())),
                "bare_classification": dict(sorted(w1_bare_cls.items())),
                "bare_tables": len(w1_bare_by_cls),
                "bare_by_table": {tb: sum(c.values())
                                  for tb, c in sorted(w1_bare_by_cls.items())},
                "bare_classification_by_table": {
                    tb: {k: c.get(k, 0) for k in CLS_ORDER}
                    for tb, c in sorted(w1_bare_by_cls.items())},
            },
            "shared_scope": {
                "total": len(shared),
                "bare": sum(1 for s in shared if s.status == _STATUS_BARE),
                "by_host": dict(sorted(Counter(s.host for s in shared).items())),
            },
            "tables": len({t for s in self.sites for t in s.tables}),
            "bare_tables": len({t for s in self.bare for t in s.tables}),
            "table_sites": {t: len(v) for t, v in sorted(self.by_table().items())},
            "classification": dict(sorted(cls_counter.items())),
        }




@dataclass
class ScopeContext:

    parents: dict[int, ast.AST]
    stmt_blocks: dict[int, tuple[list, int]]
    handles: dict[str, str]
    tail_guards: list[tuple[int, str]]



def load_ownership() -> dict[str, str]:
    if not OWNERSHIP_MANIFEST.is_file():
        raise FileNotFoundError(f"表归属清单缺失: {OWNERSHIP_MANIFEST}")
    data = json.loads(OWNERSHIP_MANIFEST.read_text(encoding="utf-8"))
    return {k: v for k, v in (data.get("tables") or {}).items()}



_KERNEL_PREFIXES = ("src/kernel/", "src/domains/contracts/")


def host_of(rel: str) -> tuple[str | None, str | None]:
    m = re.match(r"src/domains/(mgmt|runtime|insight)/", rel)
    if m:
        return m.group(1), m.group(1)
    if rel.startswith("src/api/"):
        return "api", None
    if rel.startswith(_KERNEL_PREFIXES):
        return "kernel", None
    return None, None



def sql_text(node: ast.AST) -> tuple[str | None, bool]:
    if isinstance(node, ast.Constant):
        return (node.value, False) if isinstance(node.value, str) else (None, True)
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for v in node.values:
            if isinstance(v, ast.FormattedValue):
                parts.append(" ? ")
            elif isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
        return "".join(parts), True
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, ldyn = sql_text(node.left)
        right, rdyn = sql_text(node.right)
        ltext = left if left is not None else " ? "
        rtext = right if right is not None else " ? "
        return ltext + rtext, bool(ldyn or rdyn or left is None or right is None)
    return None, True


def tables_in(text: str, ownership: dict[str, str]) -> list[str]:
    out: list[str] = []
    for m in _TABLE_POS_RE.finditer(text):
        name = m.group(4)
        if name.upper() in {"SELECT", "NOT", "EXISTS", "IF", "DUAL"}:
            continue
        if name in ownership and name not in out:
            out.append(name)
    return out



def scope_nodes(body: Sequence[ast.stmt]) -> Iterable[ast.AST]:
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, _SKIP_NODES):
            continue
        yield node
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _SKIP_NODES):
                continue
            stack.append(child)


def _import_aliases(nodes: Iterable[ast.AST], inherited: dict[str, str] | None = None) -> dict[str, str]:
    aliases: dict[str, str] = dict(inherited or {})
    for node in nodes:
        if not isinstance(node, ast.ImportFrom):
            continue
        module = node.module or ""
        if module.endswith("kernel.domain_read"):
            for a in node.names:
                domain = LIB_FUNCS.get(a.name)
                if domain:
                    aliases[a.asname or a.name] = domain
            continue
        bare = module[len("src."):] if module.startswith("src.") else module
        parts = bare.split(".")
        if (len(parts) == 2 and parts[0] == "domains"
                and any(a.name == "public" for a in node.names)):
            for a in node.names:
                if a.name == "public":
                    aliases[a.asname or a.name] = parts[1]
    return aliases


def _factory_domains(tree: ast.AST, module_aliases: dict[str, str] | None = None) -> dict[str, str]:
    factories: dict[str, str] = {}
    for fn, nodes, aliases in _func_scope(tree, module_aliases):
        if not aliases:
            continue
        for stmt in nodes:
            if not isinstance(stmt, ast.Return) or stmt.value is None:
                continue
            domain = _alias_only_domain(stmt.value, aliases)
            if domain:
                factories[fn.name] = domain
                break
    return factories


def _alias_only_domain(expr: ast.AST, aliases: dict[str, str]) -> str | None:
    if isinstance(expr, ast.Name):
        return aliases.get(expr.id)
    if isinstance(expr, ast.IfExp):
        return _alias_only_domain(expr.body, aliases) or _alias_only_domain(expr.orelse, aliases)
    return None


def _scope_handles(nodes: Sequence[ast.AST], aliases: dict[str, str],
                   factories: dict[str, str] | None = None) -> dict[str, str]:
    handles: dict[str, str] = {}
    for node in nodes:
        if not isinstance(node, ast.Assign):
            continue
        value = node.value
        domain = None
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
            domain = aliases.get(value.func.id) or (factories or {}).get(value.func.id)
        elif isinstance(value, ast.Name):
            domain = handles.get(value.id) or aliases.get(value.id)
        elif isinstance(value, ast.IfExp):
            for e in (value.body, value.orelse):
                if isinstance(e, ast.Name):
                    domain = aliases.get(e.id) or handles.get(e.id)
                    if domain:
                        break
        if not domain:
            continue
        for t in node.targets:
            if isinstance(t, ast.Name):
                handles[t.id] = domain
    return handles


def _func_scope(tree: ast.AST, module_aliases: dict[str, str] | None = None):
    module_nodes = list(scope_nodes(getattr(tree, "body", [])))
    module_aliases = _import_aliases(module_nodes, module_aliases or {})
    yield None, module_nodes, module_aliases
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            nodes = list(scope_nodes(node.body))
            aliases = _import_aliases(nodes, module_aliases)
            yield node, nodes, aliases


def _parent_map(tree: ast.AST) -> dict[int, ast.AST]:
    parents: dict[int, ast.AST] = {}
    for nd in ast.walk(tree):
        for ch in ast.iter_child_nodes(nd):
            parents[id(ch)] = nd
    return parents


def _stmt_blocks(tree: ast.AST) -> dict[int, tuple[list, int]]:
    blocks: dict[int, tuple[list, int]] = {}

    def _register(block: list) -> None:
        for i, stmt in enumerate(block):
            blocks[id(stmt)] = (block, i)

    for nd in ast.walk(tree):
        for attr in ("body", "orelse", "finalbody"):
            block = getattr(nd, attr, None)
            if isinstance(block, list):
                _register(block)
        for handler in getattr(nd, "handlers", []) or []:
            _register(handler.body)
    return blocks


def _guard_test_names(test: ast.AST) -> tuple[set[str], bool]:
    names: set[str] = set()
    negate = False
    if isinstance(test, ast.Compare) and isinstance(test.left, ast.Name):
        names.add(test.left.id)
        negate = any(isinstance(o, ast.Is) for o in test.ops) and any(
            isinstance(c, ast.Constant) and c.value is None for c in test.comparators)
    elif isinstance(test, ast.UnaryOp) and isinstance(test.operand, ast.Name):
        names.add(test.operand.id)
        negate = True
    elif isinstance(test, ast.Name):
        names.add(test.id)
    elif isinstance(test, ast.Call) and isinstance(test.func, ast.Attribute):
        if test.func.attr == "available" and isinstance(test.func.value, ast.Name):
            names.add(test.func.value.id)
    elif (isinstance(test, ast.UnaryOp) and isinstance(test.operand, ast.Call)
          and isinstance(test.operand.func, ast.Attribute)):
        if test.operand.func.attr == "available" and isinstance(test.operand.func.value, ast.Name):
            names.add(test.operand.func.value.id)
            negate = True
    return names, negate


def _tail_guard_domains(nodes: Sequence[ast.AST], handles: dict[str, str]) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for node in nodes:
        if not isinstance(node, ast.If):
            continue
        names, negate = _guard_test_names(node.test)
        if negate:
            continue
        hit = {handles[n] for n in names if n in handles}
        if not hit:
            continue
        has_return = any(isinstance(x, ast.Return) for x in ast.walk(node))
        if has_return:
            for d in hit:
                out.append((node.lineno, d))
    return out


def _guarded_domains(call: ast.AST, ctx: ScopeContext) -> set[str]:
    out: set[str] = set()
    cur: ast.AST = call
    while True:
        par = ctx.parents.get(id(cur))
        if par is None:
            break
        if isinstance(par, ast.If):
            names, negate = _guard_test_names(par.test)
            hit = {ctx.handles[n] for n in names if n in ctx.handles}
            if hit:
                in_else = id(cur) in {id(x) for x in par.orelse}
                if (in_else and not negate) or (not in_else and negate):
                    out |= hit
        cur = par
    for lineno, domain in ctx.tail_guards:
        if call.lineno > lineno:
            out.add(domain)
    return out



def _same_cursor(node: ast.AST, cursor: ast.AST) -> bool:
    return isinstance(node, ast.Name) and isinstance(cursor, ast.Name) and node.id == cursor.id


def _plain_fetch_assign(call: ast.Call, ctx: ScopeContext) -> bool:
    stmt_id = id(call)
    cur: ast.AST = call
    while True:
        par = ctx.parents.get(id(cur))
        if par is None:
            break
        if id(par) in ctx.stmt_blocks:
            stmt_id = id(par)
            break
        cur = par
    block_info = ctx.stmt_blocks.get(stmt_id)
    if block_info is None:
        return False
    block, idx = block_info
    if idx + 1 >= len(block):
        return False
    nxt = block[idx + 1]
    if not isinstance(nxt, ast.Assign):
        return False
    val = nxt.value
    return (isinstance(val, ast.Call) and isinstance(val.func, ast.Attribute)
            and val.func.attr in {"fetchall", "fetchone"}
            and _same_cursor(val.func.value, call.func.value))


def classify(call: ast.Call, text: str, dynamic: bool, ctx: ScopeContext) -> str:
    if dynamic:
        head = text[: text.upper().find(" FROM ")] if " FROM " in text.upper() else text
        if " ? " in head:
            return CLS_DYN_COLUMN
        for m in re.finditer(r"(?i)\bIN\s*\(", text):
            seg = text[m.end(): m.end() + 200]
            if " ? " in seg.split(")")[0]:
                return CLS_DYN_IN
        return CLS_DYN_OTHER
    if not _plain_fetch_assign(call, ctx):
        return CLS_NON_FETCH
    return CLS_AUTO



def scan_source(source: str, filename: str, ownership: dict[str, str],
                repo_root: Path | None = None) -> list[ReadSite]:
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError:
        return []
    host_bucket, host_domain = host_of(filename)
    if host_bucket is None:
        return []
    parents = _parent_map(tree)
    stmt_blocks = _stmt_blocks(tree)
    factories = _factory_domains(tree)
    sites: list[ReadSite] = []
    for fn, nodes, aliases in _func_scope(tree):
        handles = _scope_handles(nodes, aliases, factories)
        guard_handles = {**aliases, **handles}
        tail_guards = _tail_guard_domains(nodes, guard_handles)
        ctx = ScopeContext(parents=parents, stmt_blocks=stmt_blocks,
                           handles=guard_handles, tail_guards=tail_guards)
        for node in nodes:
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr not in {"execute", "executemany"}:
                continue
            if not node.args:
                continue
            text, dynamic = sql_text(node.args[0])
            if text is None:
                continue
            if not text.strip().lstrip("(").upper().startswith(("SELECT", "WITH")):
                continue
            tabs = tables_in(text, ownership)
            foreign = sorted({t for t in tabs if ownership[t] != host_domain})
            if not foreign:
                continue
            guarded = _guarded_domains(node, ctx)
            status = _STATUS_CONVERTED if all(ownership[t] in guarded for t in foreign) \
                else _STATUS_BARE
            sites.append(ReadSite(
                file=filename, line=node.lineno, func=fn.name if fn else "<module>",
                host=host_bucket, status=status,
                classification=classify(node, text, dynamic, ctx),
                tables=foreign, dynamic=dynamic,
                sql=re.sub(r"\s+", " ", text)[:120],
            ))
    return sites


def iter_source_files(paths: list[Path]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        if p.is_file():
            if p.suffix == ".py":
                out.append(p)
            continue
        for child in sorted(p.rglob("*.py")):
            parts = set(child.parts)
            if "__pycache__" in parts or {".venv", "venv", "node_modules"} & parts:
                continue
            out.append(child)
    return out


def scan_repo(paths: list[Path], ownership: dict[str, str] | None = None) -> Inventory:
    ownership = ownership or load_ownership()
    files = iter_source_files(paths)
    inv = Inventory(files_scanned=len(files))
    for path in files:
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        try:
            rel = path.relative_to(REPO_ROOT).as_posix()
        except ValueError:
            rel = path.as_posix()
        inv.sites.extend(scan_source(source, rel, ownership))
    inv.sites.sort(key=lambda s: (s.file, s.line))
    return inv



def render_markdown(inv: Inventory) -> str:
    st = inv.stats()
    lines = [
        ">>> cross-domain read inventory (B0 in-repo rebuild)",
        f"    files scanned: {inv.files_scanned}",
        f"    total sites: {st['total']} = bare {st['bare']} + converted {st['converted']}",
        f"    bare by host: {st['bare_by_host']}",
        f"    classification: {st['classification']}",
        "",
    ]
    for table, sites in sorted(inv.by_table().items()):
        lines.append(f"## {table} ({len(sites)} 处)")
        for s in sites:
            lines.append(
                f"- [{s.status}/{s.classification}] {s.file}:{s.line} in {s.func}()")
        lines.append("")
    return "\n".join(lines)


def render_json(inv: Inventory) -> dict:
    return {
        "files_scanned": inv.files_scanned,
        "stats": inv.stats(),
        "sites": [s.as_dict() for s in inv.sites],
    }



def site_keys(sites: Iterable) -> dict[tuple, dict]:
    out: dict[tuple, dict] = {}
    for s in sites:
        if isinstance(s, dict):
            key = (s["file"], s["line"], tuple(s["tables"]))
            val = {"status": s["status"], "classification": s["classification"]}
        else:
            key = (s.file, s.line, tuple(s.tables))
            val = {"status": s.status, "classification": s.classification}
        out[key] = val
    return out


def compare_baseline(inv: Inventory, baseline_path: Path | None = None) -> tuple[bool, list[str]]:
    path = baseline_path or BASELINE
    if not path.is_file():
        return False, [f"基线快照缺失: {path}"]
    base = json.loads(path.read_text(encoding="utf-8"))
    if base is None:
        return False, ["基线快照缺失: scripts/p4/read_inventory_baseline.json"]
    diffs: list[str] = []
    base_sites = site_keys(base.get("sites", []))
    cur_sites = site_keys(inv.sites)
    for key in sorted(set(base_sites) - set(cur_sites)):
        diffs.append(f"消失的读点: {key[0]}:{key[1]} {list(key[2])}")
    for key in sorted(set(cur_sites) - set(base_sites)):
        v = cur_sites[key]
        diffs.append(f"新增的读点: {key[0]}:{key[1]} {list(key[2])} [{v['status']}/{v['classification']}]")
    for key in sorted(set(base_sites) & set(cur_sites)):
        b, c = base_sites[key], cur_sites[key]
        if b["status"] != c["status"]:
            diffs.append(
                f"状态翻转: {key[0]}:{key[1]} {list(key[2])} "
                f"{b['status']}→{c['status']}（兜底 guard 被删或新增，读点性质变化）")
        elif b["classification"] != c["classification"]:
            diffs.append(
                f"分类漂移: {key[0]}:{key[1]} {list(key[2])} "
                f"{b['classification']}→{c['classification']}")
    return not diffs, diffs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="B0: cross-domain read inventory scanner")
    parser.add_argument("paths", nargs="*", default=["src"], help="待扫路径（默认 src/）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    gate = parser.add_mutually_exclusive_group()
    gate.add_argument("--check", action="store_true",
                     help="对照基线快照（scripts/p4/read_inventory_baseline.json）")
    gate.add_argument("--update-baseline", action="store_true",
                     help="把本次扫描结果写为基线快照（B1 重扫后更新，须同步差异报告）")
    gate.add_argument("--table", metavar="TABLE",
                     help="单表查询：只输出引用该表（须在 configs/table_ownership.json 登记）的读点")
    args = parser.parse_args(argv)
    if args.json and args.update_baseline:
        parser.error("--json 与 --update-baseline 互斥（更新基线为静默维护流程，"
                     "清单输出请单独跑 --json）")

    try:
        ownership = load_ownership()
    except FileNotFoundError as exc:
        print(f">>> FAIL: fail-closed，{exc}")
        return 2
    if args.table is not None and args.table not in ownership:
        print(f">>> FAIL: fail-closed，表 {args.table} 不在归属清单（{OWNERSHIP_MANIFEST}）")
        return 2

    targets = [p if p.is_absolute() else (REPO_ROOT / p) for p in map(Path, args.paths)]
    inv = scan_repo(targets, ownership)
    if not inv.files_scanned:
        print(f">>> FAIL: fail-closed，未扫到任何 .py 文件（{', '.join(args.paths)}）")
        return 2
    if args.table is not None:
        inv = Inventory(files_scanned=inv.files_scanned,
                        sites=[s for s in inv.sites if args.table in s.tables])

    if args.json:
        payload = render_json(inv)
        if args.check:
            ok, diffs = compare_baseline(inv)
            payload["baseline_ok"] = ok
            payload["baseline_diffs"] = diffs
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if (not args.check or payload.get("baseline_ok")) else 1
    print(render_markdown(inv))

    if args.update_baseline:
        BASELINE.write_text(json.dumps(render_json(inv), ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
        print(f">>> baseline updated: {BASELINE}")
        return 0
    if args.check:
        ok, diffs = compare_baseline(inv)
        if not ok:
            print(">>> FAIL: 读点清单与基线不一致（裸读回归或基线过期）")
            for d in diffs[:50]:
                print(f"      - {d}")
            if len(diffs) > 50:
                print(f"      …… 共 {len(diffs)} 条差异，仅显示前 50 条"
                      "（--json --check 可见全量）")
            return 1
        print(">>> PASS: 读点清单与基线一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
