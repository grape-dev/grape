#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.kernel.runtime_claim_hint import V1_CLAIM_ROUTES

DEFAULT_PORTS = {"mgmt": 8081, "event": 8082, "worker": 8083, "insight": 8084}
DEFAULT_CONF = "/etc/nginx/conf.d/grape.conf"
METHODS = ("get", "post", "put", "patch", "delete")
UPSTREAM_ROLE = {
    "grape_server": "mgmt", "grape_backend": "mgmt",
    "grape_event_server": "event", "grape_worker_server": "worker",
    "grape_insight_server": "insight",
    "grape_mgmt": "mgmt", "grape_event": "event",
    "grape_worker": "worker", "grape_insight": "insight",
}

CLAIM_ROUTES = V1_CLAIM_ROUTES
CLAIM_ROLE = "worker"


def _ports() -> dict[str, int]:
    raw = os.environ.get("GRAPE_PROBE_PORTS", "").strip()
    if not raw:
        return dict(DEFAULT_PORTS)
    out = {}
    for item in raw.split(","):
        if "=" in item:
            role, port = item.split("=", 1)
            out[role.strip()] = int(port)
    return out or dict(DEFAULT_PORTS)


def _http(url: str, method: str = "GET", timeout: float = 30.0, headers: dict | None = None):
    req = urllib.request.Request(url, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers.get("allow", "")
    except urllib.error.HTTPError as e:
        return e.code, (e.headers.get("allow", "") if e.headers else "")
    except Exception as e:
        return -1, str(e)[:60]


def _post_json(url: str, timeout: float = 10.0) -> tuple[int, str]:
    """POST 空 JSON 体探测路由行为（空体不构成合法 handoff，无派发副作用）。"""
    req = urllib.request.Request(url, data=b"{}", method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, body
    except Exception as e:  # noqa: BLE001
        return -1, str(e)[:120]


def _has_endpoint_hint(body: str) -> bool:
    try:
        data = json.loads(body or "")
    except Exception:
        return False
    return isinstance(data, dict) and all(
        k in data for k in ("available_endpoint", "retry_hint", "reason"))


def fetch_routes(port: int) -> dict[str, set[str]]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/openapi.json", timeout=20) as r:
            spec = json.loads(r.read().decode())
    except Exception:
        return {}
    out: dict[str, set[str]] = {}
    for path, ops in (spec.get("paths") or {}).items():
        if not path.startswith("/api"):
            continue
        out[path] = {m.upper() for m in ops if m in METHODS}
    return out


def _braces(text: str, start: int) -> int:
    depth, j = 0, start
    while j < len(text):
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return len(text) - 1


def parse_nginx(conf: str) -> tuple[list[dict], dict[str, int]]:
    try:
        text = open(conf, encoding="utf-8").read()
    except OSError:
        return [], {}

    upstreams: dict[str, int] = {}
    for m in re.finditer(r"upstream\s+([\w.-]+)\s*\{", text):
        name = m.group(1)
        body = text[m.end(): _braces(text, m.end() - 1)]
        sm = re.search(r"server\s+([\w.\-\[\]]+):(\d+)", body)
        if sm:
            upstreams[name] = int(sm.group(2))

    rules = []
    for m in re.finditer(r"location\s+(~\*|~|\^~|=)?\s*(\S+)\s*\{", text):
        mod = (m.group(1) or "").strip()
        pat = m.group(2)
        body = text[m.end(): _braces(text, m.end() - 1)]
        pm = re.search(r"proxy_pass\s+([^;]+);", body)
        if not pm:
            continue
        if mod == "=":
            kind = "exact"
        elif mod == "~":
            kind = "regex"
        elif mod == "~*":
            kind = "regex_ci"
        elif mod == "^~":
            kind = "prefix_noregex"
        else:
            kind = "prefix"
        rules.append({"pos": m.start(), "kind": kind, "pat": pat,
                      "proxy": pm.group(1).strip()})
    rules.sort(key=lambda r: r["pos"])
    return rules, upstreams


def port_of(target: str, ports: dict[str, int], upstreams: dict[str, int]) -> int:
    t = target.strip()
    m = re.search(r"://([\w.-]+)", t)
    name = m.group(1) if m else t.split("/")[0]
    if name in upstreams:
        return upstreams[name]
    role = UPSTREAM_ROLE.get(name)
    if role:
        return ports.get(role, -1)
    pm = re.search(r":(\d{2,5})", t)
    return int(pm.group(1)) if pm else -1


def pick(path: str, rules: list[dict], ports: dict[str, int],
         upstreams: dict[str, int]) -> tuple[int, str]:
    for r in rules:
        if r["kind"] == "exact" and path == r["pat"]:
            return port_of(r["proxy"], ports, upstreams), f"exact {r['pat']}"

    norx = None
    for r in rules:
        if r["kind"] == "prefix_noregex" and path.startswith(r["pat"]):
            if norx is None or len(r["pat"]) > len(norx["pat"]):
                norx = r
    if norx is not None:
        return port_of(norx["proxy"], ports, upstreams), f"^~ {norx['pat']}"

    for r in rules:
        if r["kind"] in ("regex", "regex_ci"):
            flags = re.IGNORECASE if r["kind"] == "regex_ci" else 0
            if re.search(r["pat"], path, flags):
                return port_of(r["proxy"], ports, upstreams), f"regex {r['pat']}"

    best = None
    for r in rules:
        if r["kind"] == "prefix" and path.startswith(r["pat"]):
            if best is None or len(r["pat"]) > len(best["pat"]):
                best = r
    if best is not None:
        return port_of(best["proxy"], ports, upstreams), f"prefix {best['pat']}"
    return -1, "无规则"


def concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--conf", default=os.environ.get("GRAPE_NGINX_CONF", DEFAULT_CONF))
    ap.add_argument("--public", default="", help="公网基址，附加全量可达性检查")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--warmup", action="store_true",
                    help="先预热重接口（worker 包 / 安装包），避免首次现场打包把探测拖成假红")
    args = ap.parse_args()

    ports = _ports()
    if args.warmup:
        heavy = ("/api/runtime/grape-worker.tar.gz", "/api/runtime/install/package")
        for role, port in ports.items():
            for hp in heavy:
                _http(f"http://127.0.0.1:{port}{hp}", "GET", timeout=60.0,
                      headers={"Range": "bytes=0-0"})
        print("[warmup] 已预热重接口（worker 包 / 安装包）")

    routes = {role: fetch_routes(port) for role, port in ports.items()}
    alive = {r: len(v) for r, v in routes.items()}
    rules, upstreams = parse_nginx(args.conf)

    port_role = {p: r for r, p in ports.items()}
    config_conflicts = []
    for name, port in (upstreams or {}).items():
        role = UPSTREAM_ROLE.get(name)
        if not role:
            continue
        prev = port_role.get(port)
        if prev and prev != role:
            config_conflicts.append({"kind": "config-mismatch", "port": port,
                                     "by_env": prev, "by_upstream": role, "upstream": name})
        else:
            port_role.setdefault(port, role)

    problems: list[dict] = []
    if not rules:
        problems.append({"kind": "no-nginx-conf",
                         "detail": f"未解析到规则（{args.conf} 不存在或为空）"})

    for role, rs in routes.items():
        if not rs:
            problems.append({"kind": "liveness",
                             "detail": f"{role} 进程未取到路由表（端口 {ports.get(role)} 未启动或不可达）",
                             "role": role, "port": ports.get(role)})

    all_paths = sorted({p for rs in routes.values() for p in rs})
    if not all_paths:
        problems.append({"kind": "liveness", "detail": "四进程路由表全为空，探针无法判定"})
    for path in CLAIM_ROUTES:
        target, why = pick(concrete(path), rules, ports, upstreams)
        if target == -1:
            problems.append({"kind": "claim-route-drift", "path": path,
                             "nginx_to": None, "role": "?", "expected_role": CLAIM_ROLE,
                             "why": why})
            continue
        role = port_role.get(target, "?")
        if role != CLAIM_ROLE and target != ports.get(CLAIM_ROLE):
            problems.append({"kind": "claim-route-drift", "path": path,
                             "nginx_to": target, "role": role,
                             "expected_role": CLAIM_ROLE, "why": why})
    probe_cache: dict[tuple[int, str], int] = {}

    def exists_on(port: int, path: str) -> int:
        key = (port, path)
        if key not in probe_cache:
            code, _ = _http(f"http://127.0.0.1:{port}{concrete(path)}", "GET",
                            timeout=30.0, headers={"Range": "bytes=0-0"})
            probe_cache[key] = code
        return probe_cache[key]

    for path in all_paths:
        target, why = pick(path, rules, ports, upstreams)
        if target == -1:
            problems.append({"kind": "no-rule", "path": path, "why": why})
            continue
        role = port_role.get(target, "?")
        owners = sorted(r for r, rs in routes.items() if path in rs)
        if owners:
            if role in owners:
                continue
            code = exists_on(target, path)
            if code == -1:
                problems.append({"kind": "unreachable", "path": path, "nginx_to": target,
                                 "role": role, "why": why})
            elif code == 404:
                problems.append({"kind": "drift", "path": path, "nginx_to": target,
                                 "role": role, "owners": owners, "why": why})
            continue

    public_problems = []
    if args.public:
        base = args.public.rstrip("/")
        for path in all_paths:
            methods = {m for rs in routes.values() if path in rs for m in rs[path]}
            if methods and "GET" not in methods:
                continue
            code, _ = _http(base + concrete(path), "GET", timeout=10,
                            headers={"Range": "bytes=0-0"})
            if code == 404:
                public_problems.append({"kind": "public-404", "path": path})

    # Issue #6986：POST /api/pipeline/handoff 不再允许裸 405。mgmt 必须反代 event
    # 并回传上游状态；代理不可用时必须是带可用端点提示的结构化 502/405。
    handoff_post: dict[str, int] = {}
    for role in ("mgmt", "event"):
        port = ports.get(role)
        if not port or not routes.get(role):
            continue
        code, text = _post_json(f"http://127.0.0.1:{port}/api/pipeline/handoff")
        handoff_post[role] = code
        if code == -1:
            continue  # 已由 liveness 报出
        if role == "mgmt" and code == 405:
            problems.append({"kind": "handoff-post-bare-405", "role": role,
                             "port": port, "status": code,
                             "detail": "mgmt 对 pipeline handoff 未反代 event，仍回裸 405"})
        elif code in (405, 502) and not _has_endpoint_hint(text):
            problems.append({"kind": "handoff-post-missing-hint", "role": role,
                             "port": port, "status": code,
                             "detail": "错误信封缺少 available_endpoint/retry_hint/reason"})

    problems.extend(config_conflicts)

    report = {
        "ports": ports,
        "upstreams": upstreams,
        "alive_routes": alive,
        "nginx_rules": len(rules),
        "checked_paths": len(all_paths),
        "handoff_post": handoff_post,
        "claim_asserts": len(CLAIM_ROUTES),
        "problems": problems,
        "public_problems": public_problems,
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print(f"进程路由量: {alive}   upstream: {upstreams or '(无)'}   "
              f"nginx 规则: {len(rules)}   受检路径: {len(all_paths)}   "
              f"v1 认领断言: {len(CLAIM_ROUTES)} 条 → {CLAIM_ROLE}")
        if not problems and not public_problems:
            print("RESULT: PASS —— nginx 分流与进程路由一致")
        for p in problems:
            print(f"  [{p['kind']}] {p}")
        for p in public_problems:
            print(f"  [公网404] {p}")

    return 1 if (problems or public_problems) else 0


if __name__ == "__main__":
    sys.exit(main())