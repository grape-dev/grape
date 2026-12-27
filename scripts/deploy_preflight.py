#!/usr/bin/env python3
from __future__ import annotations

import argparse
import glob
import importlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from src.domains.contracts.registry_files import (
    CONTRACTS_DIR,
    REQUIRED_REGISTRY_FILES,
    REQUIRED_RELEASED_GLOB,
)

DOMAINS = ("mgmt", "runtime", "insight")

ROLE_ALIAS = {"server": "mgmt", "main": "mgmt", "mgmt": "mgmt",
              "event": "runtime", "worker": "runtime", "runtime": "runtime",
              "insight": "insight"}


@dataclass(frozen=True)
class CriticalImport:

    module: str
    symbols: tuple[str, ...] = ()
    mgmt_venv: bool = False


CRITICAL_IMPORTS: dict[str, tuple[CriticalImport, ...]] = {
    "mgmt": (
        CriticalImport("src.domains.runtime.engine.health_scorer",
                       ("get_health_score", "get_health_scores")),
        CriticalImport("src.domains.runtime.engine.health",
                       ("engine_health_ok", "derive_runtime_health", "parse_dt")),
        CriticalImport("src.domains.runtime.public",
                       ("get_health_score", "engine_health_ok", "derive_runtime_health")),
        CriticalImport("jsonschema", ("Draft202012Validator",), mgmt_venv=True),
    ),
    "runtime": (
        CriticalImport("src.domains.runtime.engine.health_scorer",
                       ("get_health_score", "is_healthy", "filter_healthy")),
        CriticalImport("src.domains.runtime.engine.health",
                       ("engine_health_ok", "derive_runtime_health", "parse_dt")),
        CriticalImport("src.domains.runtime.public", ("get_health_score",)),
    ),
    "insight": (),
}

REQUIRED_TABLES: dict[str, tuple[str, ...]] = {
    "mgmt": (
        "grape_t_oauth_channels",
        "grape_t_repo_platforms",
        "grape_t_channel_repo_link",
        "grape_t_user_repo_platform_link",
    ),
    "runtime": ("meta",),
    "insight": ("grape_t_repo_credentials",),
}

LEDGER = "grape_t_schema_migrations"

UPSTREAM_ROLE_PORT = {"mgmt": 38081, "event": 38082, "worker": 38083, "insight": 38084}

ROLE_LOCATION_HINTS: tuple[tuple[str, str], ...] = (
    ("/api/runtime", "worker"),
    ("/api/tasks", "worker"),
    ("/api/runs", "worker"),
    ("/api/webhook", "event"),
    ("/webhook", "event"),
    ("/api/chat", "worker"),
    ("/api/pipeline/handoff", "event"),
    # Issue #7649：a2a base sha resolve 只读入口挂 worker（比 /api/a2a 更长前缀，优先匹配）。
    ("/api/a2a/base-sha", "worker"),
    ("/api/a2a", "event"),
    ("/api/dashboard", "insight"),
    ("/api/obs", "insight"),
    ("/api/search", "insight"),
    ("/api/latency", "insight"),
)

GATEWAY_REQUIRED_LOCATION_PREFIXES: tuple[tuple[str, str], ...] = tuple(
    (prefix, role)
    for prefix, role in ROLE_LOCATION_HINTS
    if prefix not in ("/api/webhook", "/api/runtime")
)


class Check:
    def __init__(self, name: str):
        self.name = name
        self.ok = True
        self.detail = ""
        self.hint = ""

    def fail(self, detail: str, hint: str = "") -> "Check":
        self.ok = False
        self.detail = detail
        self.hint = hint
        return self

    def as_dict(self) -> dict:
        return {"check": self.name, "ok": self.ok, "detail": self.detail, "hint": self.hint}


def _split_topology() -> bool:
    return all(os.environ.get(f"GRAPE_DSN_{d.upper()}", "").strip() for d in DOMAINS)


def _open_db(path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def check_role(role: str) -> Check:
    c = Check("role_env")
    if not role:
        return c.fail(
            "进程角色未设置（GRAPE_PROCESS_ROLE / DEVOPS_DB_NAME 都空）",
            "缺角色时表归属守卫按「非 owner」跳过本域 DDL → 平台四表不会建、PAT 关系写不进。"
            "请给每个进程写死角色：mgmt / runtime / insight（四个启动入口已 setdefault，"
            "自定义启动方式需显式 export）。")
    if role not in DOMAINS:
        return c.fail(f"角色非法: {role!r}（应为 {DOMAINS} 之一）")
    c.detail = role
    return c


def _domain_of_role(role: str) -> str:
    return ROLE_ALIAS.get((role or "").strip().lower(), (role or "").strip().lower())


_VENV_PROBE_CODE = (
    "import importlib, importlib.util, json, sys\n"
    "name, symbols = sys.argv[1], json.loads(sys.argv[2])\n"
    "try:\n"
    "    importlib.invalidate_caches()\n"
    "    spec = importlib.util.find_spec(name)\n"
    "except Exception as exc:\n"
    "    print(json.dumps([False, f\"{name}: 不可解析（{type(exc).__name__}: {exc}）\"]))\n"
    "    sys.exit(0)\n"
    "if spec is None:\n"
    "    print(json.dumps([False, f\"{name}: 模块不可解析（部署包缺文件或包路径不完整）\"]))\n"
    "    sys.exit(0)\n"
    "try:\n"
    "    module = importlib.import_module(name)\n"
    "except Exception as exc:\n"
    "    print(json.dumps([False, f\"{name}: import 失败（{type(exc).__name__}: {exc}）\"]))\n"
    "    sys.exit(0)\n"
    "missing = [s for s in symbols if not hasattr(module, s)]\n"
    "if missing:\n"
    "    print(json.dumps([False, f\"{name}: 缺导出符号 {missing}\"]))\n"
    "    sys.exit(0)\n"
    "print(json.dumps([True, name]))\n"
)


def _venv_python(base: str | os.PathLike[str]) -> str | None:
    try:
        p = Path(base).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        for cand in (p / "bin" / "python", p / "bin" / "python3",
                     p / "Scripts" / "python.exe", p / "Scripts" / "python"):
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    except (OSError, RuntimeError):
        return None
    return None


def _mgmt_runtime_python() -> tuple[str | None, str]:
    explicit = (os.environ.get("GRAPE_MGMT_VENV") or "").strip()
    if explicit:
        return _venv_python(explicit), f"GRAPE_MGMT_VENV={explicit}"
    candidates: list[tuple[str, str]] = []
    virtual_env = (os.environ.get("VIRTUAL_ENV") or "").strip()
    if virtual_env:
        candidates.append((virtual_env, f"VIRTUAL_ENV={virtual_env}"))
    candidates.extend([
        (str(REPO / "venv"), str(REPO / "venv")),
        (str(REPO / ".venv"), str(REPO / ".venv")),
    ])
    for base, source in candidates:
        py = _venv_python(base)
        if py:
            return py, source
    return None, ""


def _venv_import_probe(target: CriticalImport, python: str, source: str) -> tuple[bool, str]:
    name = target.module
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONHOME", "PYTHONPATH")}
    try:
        proc = subprocess.run(
            [python, "-c", _VENV_PROBE_CODE, name, json.dumps(list(target.symbols))],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, env=env, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, (f"{name}: mgmt 运行时 venv 探活异常（{source}，python={python}；"
                       f"{type(exc).__name__}: {exc}）")
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if proc.returncode == 0 and lines:
        try:
            ok, detail = json.loads(lines[-1])
        except (ValueError, TypeError):
            ok, detail = False, None
        if isinstance(ok, bool) and isinstance(detail, str):
            if ok:
                return True, f"{detail}（mgmt 运行时 venv {source}）"
            return False, f"{detail}（探活解释器: mgmt 运行时 venv {source}，python={python}）"
    err = " ".join(proc.stderr.split())[:200]
    return False, (f"{name}: mgmt 运行时 venv 探活失败（{source}，python={python}；"
                   f"rc={proc.returncode}: {err}）")


def _import_probe_inprocess(target: CriticalImport) -> tuple[bool, str]:
    name = target.module
    try:
        importlib.invalidate_caches()
        spec = importlib.util.find_spec(name)
    except Exception as exc:
        return False, f"{name}: 不可解析（{type(exc).__name__}: {exc}）"
    if spec is None:
        return False, f"{name}: 模块不可解析（部署包缺文件或包路径不完整）"
    try:
        module = importlib.import_module(name)
    except Exception as exc:
        return False, f"{name}: import 失败（{type(exc).__name__}: {exc}）"
    missing = [s for s in target.symbols if not hasattr(module, s)]
    if missing:
        return False, f"{name}: 缺导出符号 {missing}"
    return True, name


def _import_probe(target: CriticalImport) -> tuple[bool, str]:
    if not target.mgmt_venv:
        return _import_probe_inprocess(target)
    python, source = _mgmt_runtime_python()
    if source and not python:
        return False, (f"{target.module}: mgmt 运行时 venv 解释器不可用（{source} "
                       "未指向可执行 python）")
    if python:
        return _venv_import_probe(target, python, source)
    ok, detail = _import_probe_inprocess(target)
    note = (f"未找到 mgmt 运行时 venv 解释器（GRAPE_MGMT_VENV、{REPO / 'venv'}、"
            f"{REPO / '.venv'} 均无 python），已回退预检当前解释器 {sys.executable}")
    return ok, f"{detail}（{note}）"


def check_critical_imports(role: str, probe=None) -> Check:
    c = Check("critical_imports")
    domain = _domain_of_role(role)
    if domain not in DOMAINS:
        return c.fail(
            f"未知进程角色 {role or '∅'!r}（归一化后 {domain or '∅'!r}），无关键模块清单",
            f"角色必须是 {DOMAINS} 之一或其 systemd 别名 "
            f"{sorted(ROLE_ALIAS)}；未知角色无法确定探活清单，按 fail-closed 判 FAIL。")
    targets = CRITICAL_IMPORTS.get(domain, ())
    if not targets:
        c.detail = f"skip: 角色 {role or '∅'}（域 {domain or '∅'}）无关键模块清单"
        return c
    handler = probe or _import_probe
    failed: list[str] = []
    passed: list[str] = []
    for target in targets:
        try:
            ok, detail = handler(target)
        except Exception as exc:
            ok, detail = False, f"{target.module}: 探活异常（{type(exc).__name__}: {exc}）"
        (passed if ok else failed).append(detail)
    if failed:
        return c.fail(
            f"组件 {domain} 关键模块不可导入（{len(failed)}/{len(targets)}）: " + "; ".join(failed),
            "部署包不完整或运行时依赖缺失（半部署状态）：先确认 src/ 整树已完整解包"
            "（缺件时重解包/重新同步），并确认运行时依赖已按 requirements.txt 安装；"
            "再重跑预检；本项 FAIL 时不要切流、不要重启。")
    c.detail = f"{len(passed)} 个模块: " + ", ".join(passed)
    return c


def check_contracts_registry(contracts_dir: str) -> Check:
    c = Check("contracts_registry")
    root = Path(contracts_dir)
    missing: list[str] = []
    invalid: list[str] = []
    for name in REQUIRED_REGISTRY_FILES:
        p = root / name
        if not p.is_file():
            missing.append(name)
            continue
        try:
            json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            invalid.append(f"{name}: {exc}")
    released = sorted((root / "released").glob("*.json")) if (root / "released").is_dir() else []
    if missing or invalid or not released:
        parts = []
        if missing:
            parts.append(f"缺文件 {missing}")
        if invalid:
            parts.append("损坏 " + "; ".join(invalid))
        if not released:
            parts.append("released/ 无 *.json 发布快照")
        return c.fail(
            f"契约登记表不就位（{root}）: " + "，".join(parts),
            "发布产物须包含 " + CONTRACTS_DIR + "/ 整目录（"
            + " / ".join(REQUIRED_REGISTRY_FILES) + " / " + REQUIRED_RELEASED_GLOB
            + "）。请确认打包基线并重新打包/同步；缺登记表时 /openapi.json "
            "会降级或整体不可用。")
    c.detail = f"{root}（released={len(released)}）"
    return c


ORG_SKILLS = ("org-intake-cli", "org-dispatch-cli", "org-aggregate-cli")


def check_org_skill_bundles(skills_root: str | None = None) -> Check:
    c = Check("org_skill_bundles")
    root = Path(skills_root) if skills_root else (REPO / ".grape" / "skills")
    problems: list[str] = []
    for skill in ORG_SKILLS:
        sdir = root / "org" / skill
        if not (sdir / "SKILL.md").is_file():
            problems.append(f"{skill}: SKILL.md 缺失")
            continue
        refs = sdir / "references"
        if not refs.is_dir() or not any(refs.iterdir()):
            problems.append(f"{skill}: references/ 缺失或为空")
    if problems:
        return c.fail(
            f"组织技能包未随发布就位（{root / 'org'}）: " + "；".join(problems),
            "确保 .grape/skills/org/ 随发布产物进入运行时技能目录（release_pack 的 "
            "skills 子包 / sync_skills.sh 保留 org），否则组织场景建单会被预检拦截。")
    c.detail = f"{root / 'org'}（{len(ORG_SKILLS)} 包）"
    return c


def _iter_pipeline_skill_refs(pipelines_path: Path):
    data = json.loads(Path(pipelines_path).read_text(encoding="utf-8"))
    seen: set[tuple[str, int]] = set()
    refs: list[dict] = []
    for scene_name, scene in (data.get("scenes") or {}).items():
        for node in (scene or {}).get("nodes") or []:
            node = node if isinstance(node, dict) else {}
            skill = str(node.get("skill") or "").strip()
            if not skill:
                continue
            try:
                sid = int(node.get("skill_id") or 0)
            except (TypeError, ValueError):
                sid = 0
            key = (skill, sid)
            if key in seen:
                continue
            seen.add(key)
            refs.append({"scene": scene_name, "node": str(node.get("id") or node.get("tag") or ""),
                         "skill": skill, "skill_id": sid})
    return refs


def _verify_skill_materializable(skill: str, skill_id: int = 0) -> tuple:
    from src.domains.runtime.engine.service import verify_skill_materializable
    return verify_skill_materializable(skill, skill_id=skill_id, allow_user=False)


def check_pipeline_skills(pipelines_path: str | None = None, *,
                          warn_only: bool = False) -> Check:
    c = Check("pipeline_skills")
    path = Path(pipelines_path) if pipelines_path else (REPO / "configs" / "pipelines.json")
    if not path.is_file():
        c.detail = f"pipelines 不存在，跳过: {path}"
        return c
    try:
        refs = _iter_pipeline_skill_refs(path)
    except Exception as exc:
        return c.fail(f"pipelines.json 解析失败（{path}）: {exc}",
                      "修正 configs/pipelines.json 后重新发布")
    missing: list[str] = []
    for ref in refs:
        try:
            ok, reason, _sid = _verify_skill_materializable(ref["skill"], ref["skill_id"])
        except Exception as exc:
            ok, reason = False, f"materialization check failed: {exc}"
        if ok:
            continue
        missing.append(
            f"场景 {ref['scene']} / 节点 {ref['node'] or '-'} / "
            f"技能 {ref['skill']} / reason {reason}")
    if not missing:
        c.detail = f"{path}（{len(refs)} 个技能引用全部可物化）"
        return c
    detail = "以下技能不可物化：\n  " + "\n  ".join(missing)
    if warn_only:
        c.detail = "WARN（--warn-only，未阻断）" + detail
        return c
    return c.fail(
        detail,
        "补齐缺失技能（随发布进入 .grape/skills 或登记 skill 表/OBS）后重新发布；"
        "紧急热修可用 --warn-only 显式放行并留痕。")


def check_db(path: str) -> tuple[Check, sqlite3.Connection | None]:
    c = Check("db_reachable")
    if not path or not Path(path).is_file():
        return c.fail(f"数据库文件不存在: {path!r}", "检查 DEVOPS_DB_PATH / --db-path"), None
    try:
        conn = _open_db(path)
        conn.execute("SELECT 1")
    except Exception as exc:
        return c.fail(f"数据库不可读: {exc}"), None
    c.detail = path
    return c, conn


def check_ledger(conn: sqlite3.Connection) -> tuple[Check, dict]:
    c = Check("migration_ledger")
    try:
        rows = conn.execute(f"SELECT version, name FROM {LEDGER}").fetchall()
    except Exception as exc:
        return c.fail(f"迁移台账表缺失（{LEDGER}）: {exc}",
                      "空库首跑：请先起 runtime 进程（meta 归 runtime），再起 mgmt。"), {}
    if not rows:
        return c.fail(f"迁移台账为空（{LEDGER} 0 行）",
                      "空库首跑：请先起 runtime 进程（meta 归 runtime），再起 mgmt。"), {}
    stamped = {v: n for v, n in rows}
    c.detail = f"{len(stamped)} rows, max={max(stamped)}"
    return c, stamped


def check_registry_alignment(stamped: dict) -> Check:
    c = Check("ledger_vs_registry")
    from src.api import db_setup

    registry = {m.version: m.name for m in db_setup._MIGRATIONS}
    collisions = [
        f"{v}: 库内={stamped[v]!r} 代码={registry[v]!r}"
        for v in sorted(set(stamped) & set(registry))
        if stamped[v] and stamped[v] != registry[v]
    ]
    if collisions:
        return c.fail("同号不同名（撞号，该版本会被判「已执行」永久跳过）: " + "; ".join(collisions),
                      "把本分支迁移 renumber 到未占用号后重来。")
    pending = [v for v in registry if v not in stamped]
    c.detail = (f"registered={len(registry)} pending={len(pending)}"
                + (f" ({', '.join(sorted(pending)[:4])}{'…' if len(pending) > 4 else ''})"
                   if pending else ""))
    return c


def check_tables(conn: sqlite3.Connection, role: str, split: bool) -> Check:
    c = Check("owned_tables_exist")
    have = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    need: list[str] = []
    if not split:
        need.append("meta")
    need += [t for t in REQUIRED_TABLES.get(role, ()) if t not in need]
    missing = [t for t in need if t not in have]
    if missing:
        return c.fail(f"owner 表缺失: {missing}",
                      "台账可能已盖章而 DDL 未落地（2026-11-16 实锤）。先跑一次启动让 "
                      "202611170041 ensure-platform-object-tables 自愈，或人工重放 "
                      "src/api/platform_object_ddl.py 的四表 DDL。")
    c.detail = f"{len(need)} 张: " + ", ".join(need)
    return c


@dataclass
class UpstreamServer:
    host: str
    port: int
    line: int


@dataclass
class NginxLocation:
    modifier: str
    pattern: str
    proxies: list[tuple[str, int]]
    line: int


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _find_block(text: str, open_pos: int) -> tuple[str, int]:
    depth = 1
    i = open_pos
    while i < len(text) and depth:
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        i += 1
    return text[open_pos:i - 1], open_pos


def _split_host_port(token: str) -> tuple[str, int | None]:
    token = token.strip()
    if not token or token.startswith("unix:"):
        return token, None
    if token.startswith("["):
        end = token.find("]")
        if end == -1:
            return token, None
        host = token[1:end]
        rest = token[end + 1:]
        if rest.startswith(":"):
            try:
                return host, int(rest[1:])
            except ValueError:
                return host, None
        return host, None
    if ":" in token:
        host, _, port = token.rpartition(":")
        try:
            return host, int(port)
        except ValueError:
            return token, None
    return token, None


def _strip_nginx_comments(text: str) -> str:
    out_lines: list[str] = []
    for line in text.splitlines():
        buf: list[str] = []
        in_quote = ""
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            if in_quote:
                if ch == "\\" and i + 1 < n:
                    buf.append(ch)
                    buf.append(line[i + 1])
                    i += 2
                    continue
                if ch == in_quote:
                    in_quote = ""
                buf.append(ch)
            elif ch in "\"'":
                in_quote = ch
                buf.append(ch)
            elif ch == "#":
                break
            else:
                buf.append(ch)
            i += 1
        out_lines.append("".join(buf))
    return "\n".join(out_lines)


def parse_upstreams(text: str) -> dict[str, list[UpstreamServer]]:
    text = _strip_nginx_comments(text)
    upstreams: dict[str, list[UpstreamServer]] = {}
    for m in re.finditer(r"\bupstream\s+([A-Za-z0-9_.-]+)\s*\{", text):
        body, body_start = _find_block(text, m.end())
        servers: list[UpstreamServer] = []
        for sm in re.finditer(r"\bserver\s+([^;]+);", body):
            token = sm.group(1).split()[0]
            host, port = _split_host_port(token)
            if port is not None:
                servers.append(UpstreamServer(host, port, _line_of(text, body_start + sm.start())))
        upstreams[m.group(1)] = servers
    return upstreams


def parse_locations(text: str) -> list[NginxLocation]:
    text = _strip_nginx_comments(text)
    locations: list[NginxLocation] = []
    pattern = re.compile(r"\blocation\s+(?:([=]|\^~|~\*|~)\s+)?([^\s{]+)\s*\{")
    for m in pattern.finditer(text):
        body, body_start = _find_block(text, m.end())
        proxies = [
            (pm.group(1).strip(), _line_of(text, body_start + pm.start()))
            for pm in re.finditer(r"\bproxy_pass\s+([^;]+);", body)
        ]
        locations.append(NginxLocation(
            m.group(1) or "", m.group(2), proxies, _line_of(text, m.start())))
    return locations


def _normalized_pattern(loc: NginxLocation) -> str:
    p = loc.pattern
    if p.startswith("^"):
        p = p[1:]
    if p.startswith("~"):
        p = p[1:]
    if p.startswith("*"):
        p = p[1:]
    return p


def _is_runtime_location(loc: NginxLocation) -> bool:
    return _normalized_pattern(loc).startswith("/api/runtime")


def _location_role(loc: NginxLocation) -> str | None:
    p = _normalized_pattern(loc)
    for key, role in ROLE_LOCATION_HINTS:
        if p.startswith(key):
            return role
    return None


def _resolve_proxy(raw: str, upstreams: dict[str, list[UpstreamServer]]
                   ) -> tuple[list[UpstreamServer] | None, str]:
    m = re.match(r"https?://([^/;]+)", raw)
    if not m:
        return None, raw
    authority = m.group(1)
    if authority in upstreams:
        return upstreams[authority], authority
    host, port = _split_host_port(authority)
    if port is None:
        return None, authority
    return [UpstreamServer(host, port, 0)], authority


CONTAINER_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})


def _is_container_host(host: str) -> bool:
    return host.strip().lower() not in CONTAINER_LOOPBACK_HOSTS


def _targets_role(name: str, host: str, role: str) -> bool:
    token = f"{name} {host}".lower()
    return role in token


def _looks_like_gateway(text: str) -> bool:
    return bool(re.search(r"\bserver\s*\{", text) or re.search(r"\bproxy_pass\b", text))


_DEPRECATED_LAYOUT_MARKERS = ("[DEPRECATED]", "三进程 38080-38082", "three-process 38080-38082")


def _header_comment_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.splitlines():
        if re.match(r"^\s*server\s*\{", raw):
            break
        if raw.startswith("#"):
            lines.append(raw)
    return lines


def _is_deprecated_three_process(text: str) -> bool:
    return any(
        marker in line
        for line in _header_comment_lines(text)
        for marker in _DEPRECATED_LAYOUT_MARKERS
    )


@dataclass
class NginxSource:
    label: str
    text: str
    gateway: bool = True


def load_nginx_sources(conf_path: str | None = None, dump_path: str | None = None
                       ) -> list[NginxSource]:
    if conf_path:
        return [NginxSource(f"conf:{conf_path}",
                            Path(conf_path).read_text(encoding="utf-8", errors="replace"))]
    if dump_path:
        return [NginxSource(f"dump:{dump_path}",
                            Path(dump_path).read_text(encoding="utf-8", errors="replace"))]
    env_path = (os.environ.get("GRAPE_NGINX_CONF") or "").strip()
    if env_path:
        return [NginxSource(f"conf:{env_path}",
                            Path(env_path).read_text(encoding="utf-8", errors="replace"))]
    sources: list[NginxSource] = []
    for cand in sorted(glob.glob("/etc/nginx/conf.d/grape*.conf")):
        try:
            text = Path(cand).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        sources.append(NginxSource(f"conf:{cand}", text, _looks_like_gateway(text)))
    return sources


def load_nginx_text(conf_path: str | None = None, dump_path: str | None = None
                    ) -> tuple[str | None, str]:
    sources = load_nginx_sources(conf_path, dump_path)
    if not sources:
        return None, ""
    labels = ", ".join(s.label for s in sources)
    gateways = [s for s in sources if s.gateway]
    if not gateways:
        return None, labels
    return "\n".join(s.text for s in gateways), labels


def check_upstream_role_sources(sources: list[NginxSource],
                                ports: dict[str, int] | None = None) -> Check:
    c = Check("nginx_upstream_role")
    sources = [s for s in sources if s.text and s.text.strip()]
    if not sources:
        c.detail = "skip: 未提供/未探测到 nginx 配置"
        return c

    role_ports = {**UPSTREAM_ROLE_PORT, **(ports or {})}
    expected = role_ports["worker"]
    gateway_files = [s for s in sources if s.gateway]
    skipped = [s for s in sources if not s.gateway]
    skipped_note = ""
    if skipped:
        skipped_note = "跳过非网关文件(无 server{/proxy_pass): " + ", ".join(
            s.label for s in skipped)
    if not gateway_files:
        c.detail = ("skip: 未发现网关配置（扫描: "
                    + ", ".join(s.label for s in sources) + "）")
        if skipped_note:
            c.detail += "；" + skipped_note
        return c

    problems: list[str] = []
    warnings: list[str] = []
    file_results: list[str] = []
    for src in gateway_files:
        upstreams = parse_upstreams(src.text)
        locations = parse_locations(src.text)
        runtime_locs = [loc for loc in locations if _is_runtime_location(loc)]
        if not runtime_locs:
            warnings.append(
                f"{src.label}: 网关配置中未发现 /api/runtime* location（无法断言，不静默通过）")
            file_results.append(f"{src.label}: WARN(无 /api/runtime*)")
            continue
        before = len(problems)
        before_warn = len(warnings)
        role_checked: list[str] = []
        port_checked = False
        for loc in runtime_locs:
            if not loc.proxies:
                warnings.append(
                    f"{src.label}: {loc.pattern} (L{loc.line}) 无 proxy_pass，无法断言上游归属")
                continue
            for raw, line in loc.proxies:
                servers, name = _resolve_proxy(raw, upstreams)
                if servers is None:
                    problems.append(
                        f"{src.label}: {loc.pattern} (L{loc.line}) proxy_pass {raw} (L{line}) "
                        "无法解析上游（upstream 未定义或地址缺少端口）")
                    continue
                if not servers:
                    warnings.append(
                        f"{src.label}: {loc.pattern} (L{loc.line}) upstream={name} "
                        "无可解析 server（unix socket 或无端口），无法断言上游归属")
                    continue
                for srv in servers:
                    if _is_container_host(srv.host):
                        role_checked.append(f"{name}:{srv.host}")
                        if not _targets_role(name, srv.host, "worker"):
                            problems.append(
                                f"{src.label}: {loc.pattern} (L{loc.line}) upstream={name} "
                                f"server {srv.host}:{srv.port} 容器拓扑未指向 worker 角色"
                                "（upstream/主机名需含 worker）")
                    else:
                        port_checked = True
                        if srv.port != expected:
                            where = f"server L{srv.line}" if srv.line else f"L{line}"
                            problems.append(
                                f"{src.label}: {loc.pattern} (L{loc.line}) upstream={name} "
                                f"server {srv.host}:{srv.port} ({where}) 期望 worker:{expected}")
        if len(problems) == before and len(warnings) == before_warn:
            if role_checked and not port_checked:
                file_results.append(
                    f"{src.label}: PASS({len(runtime_locs)} 个 /api/runtime* → worker 角色"
                    f"，容器拓扑按服务名校验: {', '.join(sorted(set(role_checked)))})")
            elif role_checked:
                file_results.append(
                    f"{src.label}: PASS({len(runtime_locs)} 个 /api/runtime* → worker"
                    f"（容器按服务名、回环按 {expected} 端口校验）)")
            else:
                file_results.append(
                    f"{src.label}: PASS({len(runtime_locs)} 个 /api/runtime* → worker:{expected})")
        elif len(problems) == before:
            file_results.append(f"{src.label}: WARN(无法断言上游归属)")
        else:
            file_results.append(f"{src.label}: FAIL")

        if not _is_deprecated_three_process(src.text):
            present = {_normalized_pattern(loc) for loc in locations}
            for prefix, role in GATEWAY_REQUIRED_LOCATION_PREFIXES:
                if any(p.startswith(prefix) for p in present):
                    continue
                warnings.append(
                    f"{src.label}: 网关配置缺少 location {prefix}（期望 → {role}）——"
                    "该拓扑下请求会落兜底 location / 造成网关层裸 404（Issue #5182）")
                file_results.append(f"{src.label}: WARN(缺 location {prefix})")

    for src in gateway_files:
        upstreams = parse_upstreams(src.text)
        for loc in parse_locations(src.text):
            if _is_runtime_location(loc):
                continue
            role = _location_role(loc)
            if role is None:
                continue
            exp = role_ports[role]
            for raw, line in loc.proxies:
                servers, name = _resolve_proxy(raw, upstreams)
                if servers is None:
                    warnings.append(
                        f"{src.label}: {loc.pattern} (L{loc.line}) proxy_pass {raw} 无法解析上游")
                    continue
                for srv in servers:
                    if _is_container_host(srv.host):
                        if not _targets_role(name, srv.host, role):
                            warnings.append(
                                f"{src.label}: {loc.pattern} (L{loc.line}) upstream={name} "
                                f"{srv.host}:{srv.port} → 期望容器服务名含 {role}")
                    elif srv.port != exp:
                        warnings.append(
                            f"{src.label}: {loc.pattern} (L{loc.line}) upstream={name} "
                            f"{srv.host}:{srv.port} → 期望 {role}:{exp}")

    summary = "; ".join(file_results)
    if skipped_note:
        summary += "；" + skipped_note
    if problems:
        return c.fail(
            "; ".join(problems) + " | 逐文件: " + summary,
            "上游端口必须归属对应进程：/api/runtime* → worker。请对齐 "
            "deploy/nginx-grape-cluster.conf（入口 38080；mgmt/event/worker/insight="
            "38081/38082/38083/38084）；001 过渡口径可用 --ports 或 "
            "GRAPE_PROCESS_PORTS 覆盖（如 worker=8083）；compose 变体按服务名角色校验。")
    c.detail = summary
    if warnings:
        c.detail += "；warn: " + "; ".join(warnings)
    return c


def check_upstream_role(conf_text: str | None, ports: dict[str, int] | None = None,
                        source: str = "") -> Check:
    if not conf_text or not conf_text.strip():
        c = Check("nginx_upstream_role")
        c.detail = "skip: 未提供/未探测到 nginx 配置"
        if source:
            c.detail += f" (source={source})"
        return c
    return check_upstream_role_sources(
        [NginxSource(source or "inline", conf_text)], ports=ports)


def parse_ports(spec: str | None) -> dict[str, int]:
    ports: dict[str, int] = {}
    if not spec or not spec.strip():
        return ports
    for part in re.split(r"[,;\s]+", spec.strip()):
        if not part:
            continue
        if "=" in part:
            role, value = part.split("=", 1)
        elif ":" in part:
            role, value = part.split(":", 1)
        else:
            raise ValueError(f"--ports/GRAPE_PROCESS_PORTS 项格式应为 role=port: {part!r}")
        role = role.strip().lower()
        if role not in UPSTREAM_ROLE_PORT:
            raise ValueError(
                f"未知进程角色: {role!r}（可选 {', '.join(UPSTREAM_ROLE_PORT)}）")
        try:
            value_int = int(value.strip())
        except ValueError as exc:
            raise ValueError(f"端口非整数: {part!r}") from exc
        if not 1 <= value_int <= 65535:
            raise ValueError(f"端口超出 1-65535: {part!r}")
        ports[role] = value_int
    return ports


def run(db_path: str, role: str, contracts_dir: str | None = None, *,
        nginx_text: str | None = None,
        ports: dict[str, int] | None = None, nginx_source: str = "",
        nginx_sources: list[NginxSource] | None = None,
        pipelines_path: str | None = None,
        warn_only: bool = False,
        skills_root: str | None = None) -> list[Check]:
    role = _domain_of_role(role)
    checks: list[Check] = [
        check_role(role),
        check_contracts_registry(contracts_dir or str(REPO / "contracts")),
        check_critical_imports(role),
        check_org_skill_bundles(skills_root),
        check_pipeline_skills(pipelines_path, warn_only=warn_only),
    ]
    db_check, conn = check_db(db_path)
    checks.append(db_check)
    if nginx_sources is not None:
        checks.append(check_upstream_role_sources(nginx_sources, ports=ports))
    else:
        checks.append(check_upstream_role(nginx_text, ports=ports, source=nginx_source))
    if conn is None:
        return checks
    split = _split_topology()
    ledger_check, stamped = check_ledger(conn)
    checks.append(ledger_check)
    checks.append(check_registry_alignment(stamped))
    checks.append(check_tables(conn, role, split))
    conn.close()
    return checks


def main() -> int:
    ap = argparse.ArgumentParser(description="Grape deploy preflight")
    ap.add_argument("--db-path", default=os.environ.get("DEVOPS_DB_PATH", ""),
                    help="sqlite 文件路径（默认取 DEVOPS_DB_PATH）")
    ap.add_argument("--role", default=(os.environ.get("GRAPE_PROCESS_ROLE") or "").strip().lower(),
                    help="进程角色（mgmt/runtime/insight，或 systemd 别名 server/main/event/worker）")
    ap.add_argument("--contracts-dir",
                    default=os.environ.get("GRAPE_CONTRACTS_DIR") or str(REPO / "contracts"),
                    help="契约登记表目录（默认取 GRAPE_CONTRACTS_DIR 或 REPO/contracts）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    ap.add_argument("--nginx-conf", default="",
                    help="nginx 配置文件路径（/api/runtime* 上游端口归属断言用）")
    ap.add_argument("--nginx-dump", default="",
                    help="`nginx -T` 转储文件路径（与 --nginx-conf 等价）")
    ap.add_argument("--ports", default=os.environ.get("GRAPE_PROCESS_PORTS", ""),
                    help="覆盖端口事实源，如 worker=8083 或 mgmt=8081,event=8082,...")
    ap.add_argument("--pipelines", default=os.environ.get("GRAPE_PIPELINES_PATH")
                    or str(REPO / "configs" / "pipelines.json"),
                    help="configs/pipelines.json 路径（默认仓库内文件）")
    ap.add_argument("--skills-root", default=os.environ.get("GRAPE_SKILLS_DIR")
                    or str(REPO / ".grape" / "skills"),
                    help="运行时技能目录（默认 .grape/skills）")
    ap.add_argument("--warn-only", action="store_true",
                    help="技能物化门禁仅告警不阻断（紧急热修留痕）")
    args = ap.parse_args()

    if os.environ.get("DEVOPS_DB_BACKEND", "sqlite").lower() == "mysql":
        print("preflight: mysql 后端暂走 deploy_mysql_gate.py（本脚本覆盖 sqlite 单库/测试拓扑）",
              file=sys.stderr)
        return 2
    try:
        ports = parse_ports(args.ports)
    except ValueError as exc:
        print(f"preflight: {exc}", file=sys.stderr)
        return 2
    try:
        nginx_sources = load_nginx_sources(
            args.nginx_conf or None, args.nginx_dump or None)
    except OSError as exc:
        print(f"preflight: 读取 nginx 配置失败: {exc}", file=sys.stderr)
        return 2
    nginx_source = ", ".join(s.label for s in nginx_sources)
    db_path = args.db_path or str(REPO / "data" / "sessions.db")
    role = _domain_of_role(args.role)
    checks = run(db_path, args.role, args.contracts_dir,
                 ports=ports, nginx_sources=nginx_sources,
                 pipelines_path=args.pipelines, warn_only=args.warn_only,
                 skills_root=args.skills_root)
    failed = [c for c in checks if not c.ok]

    if args.json:
        print(json.dumps({"db": db_path, "role": role, "nginx_source": nginx_source,
                          "pass": not failed, "checks": [c.as_dict() for c in checks]},
                         ensure_ascii=False, indent=2))
    else:
        for c in checks:
            print(f"{'PASS' if c.ok else 'FAIL'}  {c.name:22s} {c.detail}")
            if not c.ok and c.hint:
                print(f"      ↳ {c.hint}")
        print(f"\n{'PASS' if not failed else 'FAIL'}: {len(checks) - len(failed)}/{len(checks)} 项通过"
              f"（db={db_path}, role={role or '∅'}）")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
