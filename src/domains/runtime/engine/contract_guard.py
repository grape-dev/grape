import json
import os
import sys
import time
import urllib.request

# 同口径说明（QA 复审④）：REQUIRED_PATH_PREFIXES/DEFAULT_MIN_ENDPOINTS 为六组前缀与
# 基线的权威定义，测试侧一律 import 不重复定义；<version>:<source> 缓存 key、
# 缓存读取（_cache_version_key/load_cached_contract）与拉取优先级（CONTRACT_FETCH_PATHS，
# 镜像 grape-cli contracts._CONTRACT_PATHS）与 CLI 侧为自包含双实现——CLI 改缓存
# 命名/路径会静默漂移，口径由 tests/test_issue_1616_contract_guard.py::
# 六组必备业务 path 前缀（Issue #1616 Spec 验收口径）

REQUIRED_PATH_PREFIXES = (
    "/api/git-repo/",
    "/api/issues",
    "/api/scenes",
    "/api/a2a",
    "/api/knowledge",
    "/api/repos",
)

# 全量契约端点基线（2026-11 实测 261；runtime-only 退化形态约 54）
DEFAULT_MIN_ENDPOINTS = 261

# CLI 拉取契约的优先路径（与 grape-cli contracts._CONTRACT_PATHS 一致：
# /static/openapi.json 公开无鉴权优先，/openapi.json 兼容兜底）
CONTRACT_FETCH_PATHS = ("/static/openapi.json", "/openapi.json")

GUARD_DISABLE_ENV = "GRAPE_CONTRACT_GUARD_DISABLED"
MIN_ENDPOINTS_ENV = "GRAPE_CONTRACT_MIN_ENDPOINTS"
CONFIG_DIR_ENV = "GRAPE_CONFIG_DIR"
FETCH_TIMEOUT_ENV = "GRAPE_CONTRACT_FETCH_TIMEOUT"

# Issue #2085：guard 失败信号外发口径（权威定义，测试 import 不重复）。
# - degraded：检出 CLI 缓存退化/缺失（即便随后重建成功也计——退化本身是事件）；
# - rebuild_failed：从主控重建缓存失败（warn-only，worker 继续带退化契约跑）。
# 与 src/observability.CONTRACT_GUARD_OUTCOMES 为自包含双实现（本模块不 import
# src.observability——worker 包闭包内没有它），口径由漂移看护测试锁定。
ALERT_OUTCOMES = ("degraded", "rebuild_failed")

ALERT_SIGNAL_PATH = "/api/runtime/contract-guard/signal"

# 上报失败（死地址/无 token）的本地兜底落点：cache_dir 内追加写 JSONL，
# 值守可从此文件发现「上报链路自身不可用」的 worker（恰逢死地址的场景）。
ALERT_FALLBACK_FILE = "contract-guard-alerts.jsonl"

# 重建拉取超时（秒）：启动链路调用，双路径最坏 2×timeout，取小值避免拖慢 worker 启动
FETCH_TIMEOUT_S = 8.0


def fetch_timeout() -> float:
    raw = (os.environ.get(FETCH_TIMEOUT_ENV) or "").strip()
    try:
        return float(raw) if raw else FETCH_TIMEOUT_S
    except ValueError:
        return FETCH_TIMEOUT_S


def min_endpoints() -> int:
    raw = (os.environ.get(MIN_ENDPOINTS_ENV) or "").strip()
    try:
        return int(raw) if raw else DEFAULT_MIN_ENDPOINTS
    except ValueError:
        return DEFAULT_MIN_ENDPOINTS


def contract_issues(schema: dict | None, floor: int | None = None) -> list[str]:
    floor = min_endpoints() if floor is None else floor
    if not isinstance(schema, dict):
        return ["contract is not an object"]
    paths = schema.get("paths")
    if not isinstance(paths, dict):
        return ["contract has no paths"]
    issues: list[str] = []
    if len(paths) < floor:
        issues.append(f"endpoint count {len(paths)} < full baseline {floor} (runtime-only degradation?)")
    for prefix in REQUIRED_PATH_PREFIXES:
        if not any(str(p).startswith(prefix) for p in paths):
            issues.append(f"missing business path prefix: {prefix}")
    return issues


def cache_dir(config_dir: str | os.PathLike | None = None):
    import pathlib
    if config_dir:
        return pathlib.Path(config_dir)
    override = (os.environ.get(CONFIG_DIR_ENV) or "").strip()
    if override:
        return pathlib.Path(override)
    return pathlib.Path.home() / ".grape"


def _cache_version_key(name: str) -> tuple:
    stem = name[len("openapi-"):]
    if stem.endswith(".json"):
        stem = stem[:-len(".json")]
    parts = stem.split(".")
    if parts and all(p.isdigit() for p in parts):
        return tuple(int(p) for p in parts)
    return (0,)


def load_cached_contract(config_dir: str | os.PathLike | None = None) -> dict | None:
    d = cache_dir(config_dir)
    try:
        candidates = sorted(d.glob("openapi-*.json"),
                            key=lambda p: _cache_version_key(p.name), reverse=True)
    except Exception:
        return None
    for f in candidates:
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
    return None


def resolve_base_url(config_dir: str | os.PathLike | None = None) -> str:
    for env in ("GRAPE_SERVER_URL", "GRAPE_BASE_URL"):
        v = (os.environ.get(env) or "").strip()
        if v:
            return v.rstrip("/")
    try:
        cfg_file = cache_dir(config_dir) / "config.json"
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        v = str(cfg.get("base_url") or "").strip()
        if v:
            return v.rstrip("/")
    except Exception:
        pass
    return ""


def worker_server_url(config_dir: str | os.PathLike | None = None) -> str:
    v = (os.environ.get("RUNTIME_SERVER_URL") or "").strip()
    if v:
        return v.rstrip("/")
    return resolve_base_url(config_dir)


def http_alert_sink(base_url: str | None = None, token: str | None = None,
                    config_dir: str | os.PathLike | None = None,
                    timeout: float | None = None):
    if timeout is None:
        timeout = fetch_timeout()
    if token is None:
        token = (os.environ.get("RUNTIME_TOKEN") or "").strip()

    def _sink(signal: dict) -> bool:
        import socket
        payload = dict(signal)
        payload.setdefault("host", socket.gethostname())
        payload.setdefault("pid", os.getpid())
        payload.setdefault("ts", time.time())
        url = (base_url if base_url is not None else worker_server_url(config_dir)).rstrip("/")
        ok = False
        if url and token:
            try:
                req = urllib.request.Request(
                    f"{url}{ALERT_SIGNAL_PATH}",
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Authorization": f"Bearer {token}",
                             "Content-Type": "application/json"},
                    method="POST")
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    status = getattr(resp, "status", None)
                    if status is None:
                        status = resp.getcode()
                    ok = status is not None and 200 <= status < 300
            except Exception:
                ok = False
        if not ok:
            try:
                d = cache_dir(config_dir)
                d.mkdir(parents=True, exist_ok=True)
                line = dict(payload)
                line["fallback"] = "alert-sink-unreachable"
                with open(d / ALERT_FALLBACK_FILE, "a", encoding="utf-8") as f:
                    f.write(json.dumps(line, ensure_ascii=False) + "\n")
            except Exception:
                pass
        return ok

    return _sink


def fetch_full_contract(base_url: str, timeout: float | None = None,
                        fetch_paths: tuple = CONTRACT_FETCH_PATHS) -> dict:
    if timeout is None:
        timeout = fetch_timeout()
    if not base_url:
        raise OSError("no base_url resolved (set GRAPE_SERVER_URL or ~/.grape/config.json)")
    last_err: Exception | None = None
    for path in fetch_paths:
        url = f"{base_url}{path}"
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and isinstance(data.get("paths"), dict):
                return data
            last_err = OSError(f"contract malformed (missing paths): {path}")
        except Exception as e:
            last_err = e
    raise OSError(f"contract unreachable from any of {list(fetch_paths)} ({last_err})")


def _contract_source(schema: dict) -> str:
    return str((schema.get("info") or {}).get("x-contract-source") or "")


def _contract_cache_key(schema: dict) -> str:
    ver = str((schema.get("info") or {}).get("version") or "unknown")
    src = _contract_source(schema) or "unknown"
    return f"{ver}:{src}"


def _write_cache_slot(config_dir: str | os.PathLike | None, schema: dict) -> str:
    src = _contract_source(schema)
    if src == "runtime":
        raise ValueError(
            f"refuse {src} contract in CLI full-contract slot ({_contract_cache_key(schema)})")
    ver = str((schema.get("info") or {}).get("version") or "unknown")
    d = cache_dir(config_dir)
    d.mkdir(parents=True, exist_ok=True)
    target = d / f"openapi-{ver}.json"
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, target)
    return target.name


def rebuild_contract_cache(config_dir: str | os.PathLike | None, base_url: str,
                           timeout: float | None = None, fetch=None) -> tuple[bool, str]:
    try:
        schema = fetch(base_url) if fetch is not None else fetch_full_contract(base_url, timeout=timeout)
    except Exception as e:
        return False, f"fetch failed: {e}"
    issues = contract_issues(schema)
    if issues:
        return False, f"fetched contract unhealthy: {'; '.join(issues)}"
    try:
        name = _write_cache_slot(config_dir, schema)
        return True, f"rebuilt {name} [{_contract_cache_key(schema)}] ({len(schema['paths'])} paths)"
    except Exception as e:
        return False, f"cache write failed: {e}"


def run_startup_check(config_dir: str | os.PathLike | None = None,
                      base_url: str | None = None,
                      fetch=None,
                      log=None,
                      alert_sink=None) -> dict:
    say = log or (lambda msg: None)

    def _emit(signal: dict) -> None:
        if alert_sink is None:
            return
        try:
            delivered = alert_sink(signal)
        except Exception as e:
            say(f"contract guard: alert sink error ({e}) — signal dropped, startup continues")
            return
        if delivered is False:
            say(f"contract guard: alert signal fell back to local {ALERT_FALLBACK_FILE} "
                f"(master unreachable or not authenticated)")

    cached = load_cached_contract(config_dir)
    issues = contract_issues(cached)
    if not issues:
        ver = str((cached.get("info") or {}).get("version") or "unknown")
        return {"status": "ok", "action": "none", "detail": f"cache healthy (v{ver}, {len(cached['paths'])} paths)"}
    reason = "; ".join(issues) if issues else "cache missing"
    say(f"contract guard: CLI contract cache degraded ({reason}) — rebuilding from server")
    _emit({"outcome": "degraded", "detail": reason})
    url = base_url if base_url is not None else resolve_base_url(config_dir)
    ok, detail = rebuild_contract_cache(config_dir, url, timeout=fetch_timeout(), fetch=fetch)
    if not ok:
        say(f"contract guard: rebuild failed ({detail}) — worker continues with degraded contract")
        _emit({"outcome": "rebuild_failed", "detail": detail})
        return {"status": "failed", "action": "rebuild", "detail": detail}
    say(f"contract guard: {detail}")
    return {"status": "rebuilt", "action": "rebuild", "detail": detail}


def main(argv: list[str] | None = None) -> int:
    argv = [a for a in (sys.argv[1:] if argv is None else argv) if a not in ("--preflight", "-q")]
    if (os.environ.get(GUARD_DISABLE_ENV) or "").strip().lower() in ("1", "true", "yes"):
        return 0

    def _log(msg: str):
        print(f"[start-worker] {msg}", file=sys.stderr)

    # Issue #2085：preflight 链路同样外发失败信号（运行时 env 已由启动脚本 source，
    # RUNTIME_TOKEN/RUNTIME_SERVER_URL 可用；上报失败由 http_alert_sink 落本地兜底）。
    result = run_startup_check(log=_log, alert_sink=http_alert_sink())
    if result.get("status") in ("ok", "rebuilt"):
        return 0
    _log(f"WARN: {result.get('detail')} (non-blocking; agent startup re-checks in-process)")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
