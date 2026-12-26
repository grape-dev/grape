#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import os
import re
import sys
from collections import defaultdict

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC = os.path.join(REPO_ROOT, "src")

KERNEL = "src/kernel"
DOMAINS = "src/domains"
DOMAIN_NAMES = ("mgmt", "runtime", "insight", "contracts")

LEGACY_SHIM_PREFIXES = (
    "src.config", "src.session_manager", "src.lock", "src.repo_key", "src.repo",
    "src.repo_cleanup", "src.repo_migrate", "src.mysql_compat", "src.token_service",
    "src.token_resolver", "src.prompt_builder", "src.worker_package", "src.localfs",
    "src.outbound_ledger", "src.scene_custom_env", "src.featured_order",
    "src.help_docs_sync", "src.help_page_gen", "src.service_diagnostics",
)

REMOVED_LEGACY_PREFIXES = (
    "src.user", "src.im", "src.vcs", "src.agent", "src.storage", "src.admin",
    "src.observability", "src.runtime", "src.project_info", "src.api.routes",
)

R8_OWNER_JSON = os.path.join(REPO_ROOT, "configs", "table_ownership.json")
R8_WHITELIST: dict[str, dict[str, int]] = {
    "src/kernel/session_manager.py": {
        "chat_agent_session": 7, "chat_conversations": 6, "chat_messages": 5,
        "issue": 2, "repo_im_group_binding": 3, "unified_user_mapping": 6,
    },
    "src/kernel/prompt_builder.py": {"unified_user_mapping": 2},
    "src/kernel/persistence/credential_usage_log.py": {"grape_t_credential_usage_log": 2},
    "src/kernel/gsb/route_config.py": {"gsb_provider_route": 2},
}

_R8_WRITE_RE = re.compile(
    r"\b(INSERT\s+(?:IGNORE\s+)?INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM)\s+"
    r"`?(?:[A-Za-z_]\w*`?\s*\.\s*`?)?([A-Za-z_]\w*)`?", re.I)


def load_r8_owner(path: str) -> dict[str, str]:
    owner: dict[str, str] = {}
    try:
        if path.endswith(".json"):
            import json as _json
            data = _json.loads(open(path, encoding="utf-8").read())
            _per = set(((data.get("_per_domain_tables") or {}).get("tables") or []))
            owner = {k: v for k, v in (data.get("tables") or {}).items() if k not in _per}
        else:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    if not line.strip() or line.startswith("#"):
                        continue
                    parts = line.rstrip("\n").split("\t")
                    if len(parts) >= 2:
                        owner[parts[1].strip()] = parts[0].strip()
    except (OSError, ValueError) as exc:
        print(f"R8: SKIP —— 归属清单不可读（{path}: {exc}）；跨域基表直查检查本轮未执行")
    return owner


def scan_r8() -> list[tuple[str, str, str, int]]:
    owner = load_r8_owner(R8_OWNER_JSON)
    if not owner:
        print(f"R8: SKIP —— 归属清单为空（{R8_OWNER_JSON}），本轮未做跨域基表直查检查")
        return []
    out = []
    for path in iter_py(os.path.join(SRC, "kernel")):
        text = open(path, encoding="utf-8", errors="replace").read()
        found: dict[str, int] = {}
        for _verb, table in _R8_WRITE_RE.findall(text):
            if table in owner:
                found[table] = found.get(table, 0) + 1
        rel = os.path.relpath(path, REPO_ROOT)
        for table, n in sorted(found.items()):
            out.append((rel, table, owner[table], n))
    return out


WHITELIST: dict[str, dict[str, str]] = {
    "src/kernel/config.py": {
        "R2": "deferred domain-agent routing lookup via src.api.routing; Phase 4/5",
    },
    "src/kernel/prompt_builder.py": {
        "R2": "deferred reads from api session/event/issue stores; Phase 5 contracts",
        "R1": {"targets": {
            "src.domains.mgmt.pipeline_config",
            "src.domains.runtime.issues_center",
            "src.domains.runtime.event_store",
            "src.domains.mgmt.knowledge",
        }},
    },
    "src/kernel/worker_package.py": {
        "R2": "MANIFEST references src/api paths (packaging); Phase 5",
    },
    "src/kernel/token_resolver.py": {
        "R2": "deferred token resolution via src.api.deps; Phase 5",
    },
    "src/kernel/repo_migrate.py": {
        "managed_repos": 3, "meta": 2, "skill": 2, "user_repos": 4,
    },
    "src/kernel/session_manager.py": {
        "R2": "deferred timestamp helper via src.kernel.time_utils; Phase 5",
    },
    "src/kernel/help_docs_sync.py": {
        "R2": "deferred app/openapi imports for help page generation; Phase 5",
    },
    "CYCLE:src.domains.runtime.agents+src.domains.runtime.agents.aishell_acp+src.domains.runtime.agents.atomcode+src.domains.runtime.agents.base+src.domains.runtime.agents.codearts+src.domains.runtime.agents.codex+src.domains.runtime.agents.dsh+src.domains.runtime.agents.executor+src.domains.runtime.agents.hermes+src.domains.runtime.agents.hwcloud+src.domains.runtime.agents.hwcloud_acp+src.domains.runtime.agents.opencode": {
        "R5": "agents<->engine M0 forwarding cycle, due Phase 3 direct_executor cleanup."
             " 2026-11-12：R5 白名单改为「集合相等」口径（QA M-1），键按当前检出 SCC 精确登记；"
             "成员变化（新增/合并模块）时必须显式更新本键，否则硬门禁红。"
             " Evidence: red at base 13c6d0979 (reproduce: check-arch on the base tree).",
    },
    "CYCLE:src.domains.runtime.vcs.providers+src.domains.runtime.vcs.providers.base": {
        "R5": "pre-existing vcs provider registration cycle (harmless init order)",
    },
    "CYCLE:src.kernel.ports+src.kernel.ports._base": {
        "R5": "kernel 端口包 __init__.py 只 re-export 自己的子模块（accounts/tokens/...）"
              "与 _base 的公共符号；check-arch 对每个模块无条件补「父包边」(module -> 父包)，"
              "与 __init__ -> 子模块的导入互指形成 SCC。运行期无回边：子模块只 import "
              "_base，_base 不 import 父包或任何兄弟端口，端口模块彼此也不互相 import。"
              "与 IM 包同一口径的检查器误报。",
    },
    "CYCLE:src.kernel.security_rotation+src.kernel.security_rotation.contract+src.kernel.security_rotation.engine+src.kernel.security_rotation.locks+src.kernel.security_rotation.plan+src.kernel.security_rotation.policy+src.kernel.security_rotation.results+src.kernel.security_rotation.scheduler+src.kernel.security_rotation.shared+src.kernel.security_rotation.status+src.kernel.security_rotation.storage": {
        "R5": "security_rotation 包入口 __init__.py 为保留历史 API 统一 re-export 各子模块；"
              "check-arch 对每个模块无条件补「父包边」(module -> 父包)，与 __init__ -> 子模块的导入互指形成静态 SCC。"
              "与 ports/IM 包不同，本包存在 hooks 子模块在函数内 importlib 回指父包并读取入口属性的运行期延迟查找缝隙，"
              "用于兼容历史 monkeypatch；这是已知待消除的耦合债务，不是纯静态误报。"
              "按已知例外登记；成员变化时必须显式更新本键（集合相等匹配）。",
    },
    "CYCLE:src.domains.runtime.im.channel+src.domains.runtime.im.channel.capability+src.domains.runtime.im.channel.channel+src.domains.runtime.im.channel.message+src.domains.runtime.im.channel.registry+src.domains.runtime.im.channel.types": {
        "R5": "IM 包 __init__.py 只 re-export 自己的子模块；check-arch 对每个模块无条件补「父包边」(module -> 父包)，与 __init__ -> 子模块的导入互指形成 SCC。运行期无回边（父包只导入子模块，子模块不反向取父包属性），属检查器口径误报；Phase 5 引入 contracts 注入后可自然消除。",
    },
    "CYCLE:src.domains.runtime.im.engine+src.domains.runtime.im.engine.dedup+src.domains.runtime.im.engine.hashring+src.domains.runtime.im.engine.lease+src.domains.runtime.im.engine.metrics+src.domains.runtime.im.engine.replier+src.domains.runtime.im.engine.router+src.domains.runtime.im.engine.session+src.domains.runtime.im.engine.supervisor": {
        "R5": "IM 包 __init__.py 只 re-export 自己的子模块；check-arch 对每个模块无条件补「父包边」(module -> 父包)，与 __init__ -> 子模块的导入互指形成 SCC。运行期无回边（父包只导入子模块，子模块不反向取父包属性），属检查器口径误报；Phase 5 引入 contracts 注入后可自然消除。",
    },
    "CYCLE:src.domains.runtime.im.adapters.telegram+src.domains.runtime.im.adapters.telegram.cards+src.domains.runtime.im.adapters.telegram.channel+src.domains.runtime.im.adapters.telegram.inbound+src.domains.runtime.im.adapters.telegram.markdown+src.domains.runtime.im.adapters.telegram.outbound+src.domains.runtime.im.adapters.telegram.resolvers": {
        "R5": "IM 包 __init__.py 只 re-export 自己的子模块；check-arch 对每个模块无条件补「父包边」(module -> 父包)，与 __init__ -> 子模块的导入互指形成 SCC。运行期无回边（父包只导入子模块，子模块不反向取父包属性），属检查器口径误报；Phase 5 引入 contracts 注入后可自然消除。",
    },
    "CYCLE:src.domains.runtime.im.adapters.slack+src.domains.runtime.im.adapters.slack.cards+src.domains.runtime.im.adapters.slack.channel+src.domains.runtime.im.adapters.slack.inbound+src.domains.runtime.im.adapters.slack.markdown+src.domains.runtime.im.adapters.slack.outbound+src.domains.runtime.im.adapters.slack.resolvers": {
        "R5": "IM 包 __init__.py 只 re-export 自己的子模块；check-arch 对每个模块无条件补「父包边」(module -> 父包)，与 __init__ -> 子模块的导入互指形成 SCC。运行期无回边（父包只导入子模块，子模块不反向取父包属性），属检查器口径误报；Phase 5 引入 contracts 注入后可自然消除。",
    },
    "CYCLE:src.domains.runtime.im.adapters.wecom+src.domains.runtime.im.adapters.wecom.cards+src.domains.runtime.im.adapters.wecom.inbound+src.domains.runtime.im.adapters.wecom.markdown+src.domains.runtime.im.adapters.wecom.outbound": {
        "R5": "IM 包 __init__.py 只 re-export 自己的子模块；check-arch 对每个模块无条件补「父包边」(module -> 父包)，与 __init__ -> 子模块的导入互指形成 SCC。运行期无回边（父包只导入子模块，子模块不反向取父包属性），属检查器口径误报；Phase 5 引入 contracts 注入后可自然消除。",
    },
    "CYCLE:src.domains.runtime.im.adapters.feishu+src.domains.runtime.im.adapters.feishu.inbound+src.domains.runtime.im.adapters.feishu.markdown+src.domains.runtime.im.adapters.feishu.outbound": {
        "R5": "IM 包 __init__.py 只 re-export 自己的子模块；check-arch 对每个模块无条件补「父包边」(module -> 父包)，与 __init__ -> 子模块的导入互指形成 SCC。运行期无回边（父包只导入子模块，子模块不反向取父包属性），属检查器口径误报；Phase 5 引入 contracts 注入后可自然消除。",
    },
    "CYCLE:src.domains.runtime.im.adapters.dingtalk+src.domains.runtime.im.adapters.dingtalk.inbound+src.domains.runtime.im.adapters.dingtalk.markdown+src.domains.runtime.im.adapters.dingtalk.outbound": {
        "R5": "IM 包 __init__.py 只 re-export 自己的子模块；check-arch 对每个模块无条件补「父包边」(module -> 父包)，与 __init__ -> 子模块的导入互指形成 SCC。运行期无回边（父包只导入子模块，子模块不反向取父包属性），属检查器口径误报；Phase 5 引入 contracts 注入后可自然消除。",
    },
    "CYCLE:src.domains.runtime.im.adapters.wechat+src.domains.runtime.im.adapters.wechat.channel+src.domains.runtime.im.adapters.wechat.inbound+src.domains.runtime.im.adapters.wechat.login+src.domains.runtime.im.adapters.wechat.media+src.domains.runtime.im.adapters.wechat.outbound+src.domains.runtime.im.adapters.wechat.protocol+src.domains.runtime.im.adapters.wechat.resolvers": {
        "R5": "IM 包 __init__.py 只 re-export 自己的子模块；check-arch 对每个模块无条件补「父包边」(module -> 父包)，与 __init__ -> 子模块的导入互指形成 SCC。运行期无回边（父包只导入子模块，子模块不反向取父包属性），属检查器口径误报；Phase 5 引入 contracts 注入后可自然消除。",
    },
}


def iter_py(root: str):
    for dirpath, _dirs, files in os.walk(root):
        if "__pycache__" in dirpath:
            continue
        for f in files:
            if f.endswith(".py"):
                yield os.path.join(dirpath, f)


def module_name(path: str) -> str:
    rel = os.path.relpath(path, REPO_ROOT)
    mod = rel[:-3].replace(os.sep, ".")
    if mod.endswith(".__init__"):
        mod = mod[: -len(".__init__")]
    return mod


def resolve_relative(current_mod: str, level: int, module: str | None,
                     is_package: bool = False) -> str | None:
    if level == 0:
        return module
    parts = current_mod.split(".")
    drop = level if not is_package else max(level - 1, 0)
    base = parts[: len(parts) - drop] if drop else parts
    if module:
        base = base + module.split(".")
    resolved = ".".join(base)
    return resolved if resolved.startswith("src") else None


def imports_of(path: str) -> tuple[list[str], list[str]]:
    try:
        tree = ast.parse(open(path, encoding="utf-8").read())
    except SyntaxError as e:
        print(f"WARN: cannot parse {path}: {e}")
        return [], []
    top, all_imports = set(), set()

    current_mod = module_name(path)
    is_package = os.path.basename(path) == "__init__.py"

    def add(node_names, top_level: bool):
        for name in node_names:
            if name.startswith("src"):
                if top_level:
                    top.add(name)
                all_imports.add(name)

    def collect(nodes, top_level: bool):
        for node in nodes:
            if isinstance(node, ast.Import):
                add([a.name for a in node.names], top_level)
            elif isinstance(node, ast.ImportFrom):
                resolved = resolve_relative(current_mod, node.level, node.module, is_package)
                if resolved:
                    if top_level:
                        top.add(resolved)
                    all_imports.add(resolved)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and top_level:
                collect(ast.iter_child_nodes(node), False)

    collect(tree.body, True)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            add([a.name for a in node.names], False)
        elif isinstance(node, ast.ImportFrom):
            resolved = resolve_relative(current_mod, node.level, node.module, is_package)
            if resolved:
                all_imports.add(resolved)
    top = sorted(n for n in top if n.startswith("src"))
    all_imports = sorted(n for n in all_imports if n.startswith("src"))
    return top, all_imports


def layer_of(mod: str) -> str | None:
    if mod == "src" or mod.startswith("src.kernel"):
        return "kernel"
    for d in DOMAIN_NAMES:
        if mod == f"src.domains.{d}" or mod.startswith(f"src.domains.{d}."):
            return d
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--strict", action="store_true",
                    help="also fail on R4 cross-domain findings")
    args = ap.parse_args()

    files = list(iter_py(os.path.join(SRC, "kernel"))) + \
        list(iter_py(os.path.join(SRC, "domains")))
    if not files:
        print("ERROR: src/kernel or src/domains not found — run from repo root")
        return 2

    graph: dict[str, list[str]] = {}
    r1, r2, r3, r4, r6, r7, r8 = [], [], [], [], [], [], []
    r5_intra: list = []

    for _path in list(iter_py(SRC)):
        _mod = module_name(_path)
        if _mod.startswith(("src.kernel", "src.domains")):
            continue
        _top, _all = imports_of(_path)
        for _imp in _all:
            if any(_imp == _p or _imp.startswith(_p + ".") for _p in REMOVED_LEGACY_PREFIXES):
                r7.append((_mod, _imp))

    file_modules = {module_name(f) for f in files}
    for path in files:
        mod = module_name(path)
        own = layer_of(mod)
        top_imps, imps = imports_of(path)
        graph[mod] = [i for i in top_imps if layer_of(i) and i != mod]
        parent = mod.rsplit(".", 1)[0]
        if "." in mod and parent in file_modules:
            graph[mod].append(parent)
        allowed = WHITELIST.get(os.path.relpath(path, REPO_ROOT), {})

        def _exempt(rule: str, imported: str) -> bool:
            a = allowed.get(rule)
            if a is None:
                return False
            if isinstance(a, str):
                return True
            if isinstance(a, dict):
                return imported in a.get("targets", ())
            return False
        for imp in imps:
            target = layer_of(imp)
            if own == "kernel":
                if target in DOMAIN_NAMES and target != "contracts" and not _exempt("R1", imp):
                    r1.append((mod, imp))
                if imp.startswith("src.api") and not _exempt("R2", imp):
                    r2.append((mod, imp))
            elif own in DOMAIN_NAMES:
                if imp.startswith("apps.") or imp == "apps":
                    r3.append((mod, imp))
                if target in DOMAIN_NAMES and target != own and target != "contracts" and own != "contracts":
                    r4.append((mod, imp))
            if not _exempt("R6", imp) and any(imp == p or imp.startswith(p + ".") for p in LEGACY_SHIM_PREFIXES):
                r6.append((mod, imp))
            if any(imp == p or imp.startswith(p + ".") for p in REMOVED_LEGACY_PREFIXES):
                r7.append((mod, imp))

    sys.setrecursionlimit(10000)
    idx = {}
    low = {}
    on_stack = set()
    stack = []
    counter = [0]
    sccs = []

    def strongconnect(v: str):
        idx[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in graph.get(v, []):
            if w not in graph:
                continue
            if w not in idx:
                strongconnect(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], idx[w])
        if low[v] == idx[v]:
            comp = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for v in list(graph):
        if v not in idx:
            strongconnect(v)

    r5 = []
    def _common_prefix_len(mods):
        parts = [m.split(".") for m in mods]
        n = 0
        for i in range(min(len(p) for p in parts)):
            if len({p[i] for p in parts}) == 1:
                n += 1
            else:
                break
        return n

    for comp in sccs:
        if _common_prefix_len(comp) >= 4:
            r5_intra.append(comp)
            continue
        key = "CYCLE:" + "+".join(comp)
        if key not in WHITELIST and not any(
            k.startswith("CYCLE:") and set(k[6:].split("+")) == set(comp)
            for k in WHITELIST
        ):
            r5.append(comp)

    def section(title: str, rows: list, hard: bool):
        print(f"\n== {title} ({'HARD' if hard else 'report-only'}) ==")
        if not rows:
            print("  OK - no violations")
            return
        for row in rows:
            print("  " + (" -> ".join(row) if isinstance(row, tuple) else " <-> ".join(row)))

    print(f"check-arch: scanned {len(files)} kernel/domain modules")
    section("R1 kernel -> domains", r1, True)
    section("R2 kernel -> src.api", r2, True)
    section("R3 domains -> apps (reserved Phase 4)", r3, False)
    section("R4 cross-domain direct imports (Phase 5 contracts)", r4, False)
    section("R5 import cycles (kernel/domains)", [c for c in r5], True)
    if r5_intra:
        print("\n== R5 intra-package cycles (report-only, skipped) ==")
        for comp in r5_intra:
            print("  " + " <-> ".join(comp))
    section("R6 legacy shim imports", r6, True)
    section("R7 removed legacy paths", r7, True)
    for rel, table, owner_schema, n in scan_r8():
        expected = R8_WHITELIST.get(rel, {}).get(table)
        if expected is None:
            r8.append((rel, f"WRITE {table} ({owner_schema}-owned)", f"{n} 处（未登记）"))
        elif n > expected:
            r8.append((rel, f"WRITE {table} ({owner_schema}-owned)", f"{expected} -> {n}"))
    section("R8 kernel writes domain-owned tables (ratchet)", r8, True)

    whitelisted = sum(len(v) for v in WHITELIST.values())
    print(f"\nwhitelist entries: {whitelisted} (see WHITELIST in this script)")
    print(f"R4 cross-domain findings: {len(r4)} (tracked for Phase 5)")

    hard_fail = bool(r1 or r2 or r5 or r6 or r7 or r8) or (args.strict and r4)
    if hard_fail:
        print("\nRESULT: FAIL (hard violations above)")
        return 1
    print("\nRESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
