from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_BASELINE_PATH = os.path.join(_REPO_ROOT, "contracts", "openapi_baseline.json")

_GATEWAY_TEMPLATES = (
    "deploy/nginx-grape-cluster.conf",
    "deploy/nginx-grape-four-process.conf",
    "deploy/nginx-grape-compose.conf",
)

_RUNS_ROUTE = ("/api/runs/{run_id}", "GET")

_DP_MODULE = None


def _deploy_preflight():
    global _DP_MODULE
    if _DP_MODULE is None:
        expected = os.path.realpath(
            os.path.join(_REPO_ROOT, "scripts", "deploy_preflight.py"))
        cached = sys.modules.get("deploy_preflight")
        if cached is not None and os.path.realpath(
                getattr(cached, "__file__", "") or "") == expected:
            _DP_MODULE = cached
            return _DP_MODULE
        spec = importlib.util.spec_from_file_location("deploy_preflight", expected)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["deploy_preflight"] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop("deploy_preflight", None)
            raise
        _DP_MODULE = mod
    return _DP_MODULE


_WORKER_ROUTES_TPL = (
    "import json,sys;"
    "from importlib import import_module;"
    "from src.api.openapi import _registered_pairs;"
    "m=import_module(sys.argv[1]);"
    "print(json.dumps(sorted(_registered_pairs(m.app))))"
)


def _baseline() -> dict:
    with open(_BASELINE_PATH, encoding="utf-8") as f:
        return json.load(f)


def _baseline_groups() -> set:
    return set(_baseline().get("groups") or [])


def _missing_groups(merged: dict) -> set:
    from src.api.openapi import contract_command_groups

    return _baseline_groups() - contract_command_groups(merged)


@pytest.fixture(scope="module")
def merged_contract():
    from src.api import openapi_merge

    mp = pytest.MonkeyPatch()
    mp.setattr(openapi_merge, "_ROLE", "mgmt")
    try:
        from src.api.grape_server import app as mgmt_app

        return openapi_merge.compose_contract(mgmt_app)
    finally:
        mp.undo()


@pytest.fixture(scope="module")
def worker_route_pairs():
    return _mounted_pairs_of_worker()


def _mounted_pairs_of_worker() -> set[tuple[str, str]]:
    proc = subprocess.run(
        [sys.executable, "-c", _WORKER_ROUTES_TPL, "src.api.grape_worker_server"],
        cwd=_REPO_ROOT,
        capture_output=True,
        timeout=120,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    assert proc.returncode == 0, (
        "worker 进程装配失败，无法断言挂载面（fail-closed）："
        + (proc.stderr or b"").decode(errors="replace")[-800:]
    )
    return {(str(p), str(m).upper()) for p, m in json.loads(proc.stdout or "[]")}


def _missing_runs_mount(pairs) -> bool:
    return _RUNS_ROUTE not in {(str(p), str(m).upper()) for p, m in pairs}


def test_merged_contract_passes_production_gate(merged_contract):
    from src.api.openapi import enforce_contract_integrity

    report = enforce_contract_integrity(merged_contract)
    assert report["complete"], report
    assert report["endpoint_count"] == _baseline()["endpoint_count"], (
        "合并契约端点数与基线不一致——有意增删端点须走 "
        "`scripts/regenerate_openapi.py --update-baseline --reason`，否则部署仍降级"
    )


def test_merged_contract_covers_all_baseline_groups(merged_contract):
    missing = _missing_groups(merged_contract)
    assert not missing, (
        f"四进程合并契约缺基线组 {sorted(missing)}——"
        "新增对外路由族只挂 legacy 时，四进程部署会契约降级（Issue #5182）"
    )


def test_merged_contract_contains_runs_status_path(merged_contract):
    assert "/api/runs/{run_id}" in (merged_contract.get("paths") or {}), (
        "合并契约缺 /api/runs/{run_id}——worker 未挂载 runs 或 openapi 合并白名单漏补"
    )


def test_worker_process_mounts_runs_router(worker_route_pairs):
    assert not _missing_runs_mount(worker_route_pairs), (
        "worker 进程未挂载 runs 路由（src/api/grape_worker_server.py 缺 "
        "`app.include_router(runs.router)`）——四进程部署 /api/runs/<id> 将裸 404"
    )


def test_mount_gate_negative_control_assembly_without_runs():
    from fastapi import FastAPI

    from src.api.openapi import _registered_pairs
    from src.domains.runtime.routes import runtime, tasks

    app = FastAPI()
    app.include_router(runtime.router)
    app.include_router(tasks.router)
    assert _missing_runs_mount(_registered_pairs(app)), (
        "负控失效：无 runs 挂载的装配未被判缺——挂载断言无法拦住「忘挂 worker」回归"
    )


@pytest.mark.parametrize("rel", _GATEWAY_TEMPLATES)
def test_gateway_template_routes_runs_to_worker(rel):
    with open(os.path.join(_REPO_ROOT, rel), encoding="utf-8") as f:
        conf = f.read()
    dp = _deploy_preflight()
    runs_locs = [
        loc for loc in dp.parse_locations(conf)
        if dp._normalized_pattern(loc).startswith("/api/runs")
    ]
    assert runs_locs, (
        f"{rel} 缺生效的 `location /api/runs/`——/api/runs/<id> 会落兜底 location / "
        "到 mgmt 裸 404（整块注释掉的 location 不算在场）"
    )
    for loc in runs_locs:
        assert loc.proxies, f"{rel} 的 {loc.pattern} location 缺 proxy_pass"
        upstreams = [raw for raw, _line in loc.proxies]
        assert any("worker" in raw.lower() for raw in upstreams), (
            f"{rel} 的 /api/runs/ proxy_pass 未指向 worker：{upstreams}"
        )


@pytest.mark.parametrize("rel", _GATEWAY_TEMPLATES)
def test_gateway_template_routes_tasks_to_worker(rel):
    with open(os.path.join(_REPO_ROOT, rel), encoding="utf-8") as f:
        conf = f.read()
    dp = _deploy_preflight()
    task_locs = [
        loc for loc in dp.parse_locations(conf)
        if dp._normalized_pattern(loc).startswith("/api/tasks")
    ]
    assert task_locs, (
        f"{rel} 缺生效的 `/api/tasks/` 映射——worker 域端点（commit-binding 等）会落兜底 "
        "location / 到 mgmt 裸 404"
    )
    assert any(
        dp._normalized_pattern(loc) == "/api/tasks/" for loc in task_locs
    ), f"{rel} 的 /api/tasks 映射仍是端点枚举正则：{[loc.pattern for loc in task_locs]}"
    for loc in task_locs:
        assert loc.proxies, f"{rel} 的 {loc.pattern} location 缺 proxy_pass"
        upstreams = [raw for raw, _line in loc.proxies]
        assert any("worker" in raw.lower() for raw in upstreams), (
            f"{rel} 的 /api/tasks/ proxy_pass 未指向 worker：{upstreams}"
        )


def test_gateway_gate_rejects_commented_out_runs_mapping():
    conf = (
        "upstream grape_worker { server 127.0.0.1:38083; }\n"
        "server {\n"
        "    location /api/runtime/ { proxy_pass http://grape_worker; }\n"
        "    # location /api/runs/ { proxy_pass http://grape_worker; }\n"
        "    location / { proxy_pass http://127.0.0.1:38081; }\n"
        "}\n"
    )
    dp = _deploy_preflight()
    assert "location /api/runs/" in conf
    runs_locs = [
        loc for loc in dp.parse_locations(conf)
        if dp._normalized_pattern(loc).startswith("/api/runs")
    ]
    assert not runs_locs, "整块注释掉的 /api/runs/ location 必须判为不在场"



def _synthetic_compose(monkeypatch, peer_specs: list[dict]) -> dict:
    from src.api import openapi, openapi_merge

    own = {"paths": {"/api/runs/{run_id}": {"get": {"operationId": "runs_status"}}}}
    monkeypatch.setattr(openapi_merge, "_ROLE", "mgmt")
    monkeypatch.setattr(
        openapi, "custom_openapi",
        lambda app, check_baseline=True: json.loads(json.dumps(own)))
    monkeypatch.setattr(
        openapi, "legacy_only_contract_spec", lambda: {"paths": {}})
    specs = [json.loads(json.dumps(s)) for s in peer_specs]
    monkeypatch.setattr(
        openapi_merge, "render_peer_spec", lambda module, timeout=120.0: specs.pop(0))

    class _App:
        openapi_schema = None

    return openapi_merge.compose_contract(_App())


def test_merged_contract_prunes_whitelisted_group_the_peer_does_not_mount(monkeypatch):
    from src.api.openapi import ContractDegradedError, enforce_contract_integrity

    from src.api import openapi_merge

    peers = [
        {"paths": {}, "x-routes": [["/api/a2a/dispatch", "POST"]]},
        {"paths": {}, "x-routes": [["/api/runtime/health", "GET"]]},
        {"paths": {}, "x-routes": [["/api/obs/metrics", "GET"]]},
    ]
    merged = _synthetic_compose(monkeypatch, peers)
    assert "/api/runs/{run_id}" not in (merged.get("paths") or {})
    assert merged["info"][openapi_merge.X_MOUNT_MISSING] == ["/api/runs -> worker"]
    with pytest.raises(ContractDegradedError) as exc:
        enforce_contract_integrity(merged)
    assert "runs" in str(exc.value)


def test_merge_keeps_whitelisted_group_when_peer_routes_are_unknown(monkeypatch):
    from src.api import openapi_merge

    merged = _synthetic_compose(monkeypatch, [{"paths": {}}, {"paths": {}}, {"paths": {}}])
    assert "/api/runs/{run_id}" in (merged.get("paths") or {})
    assert openapi_merge.X_MOUNT_MISSING not in (merged.get("info") or {})



def test_side_process_whitelist_has_single_source():
    import importlib

    from src.api import openapi, openapi_merge

    with open(os.path.join(_REPO_ROOT, "src", "api", "openapi_merge.py"),
              encoding="utf-8") as f:
        merge_src = f.read()
    assert "from src.api.openapi import SIDE_PROCESS_CONTRACT_GROUPS" in merge_src, (
        "openapi_merge 必须消费 openapi.SIDE_PROCESS_CONTRACT_GROUPS（单一事实源）"
    )
    assert "_WHITELIST_PREFIX_ROLE" not in merge_src, (
        "openapi_merge 又自建了一份前缀清单——剔除侧与合并侧会漂移（Issue #5182 M-1）"
    )
    assert openapi_merge._whitelist_prefix_role() == tuple(
        (p, r) for p, r, _m in openapi.SIDE_PROCESS_CONTRACT_GROUPS
    ), "剔除侧读到的（前缀 → 属主）与 openapi 的合并清单不一致"

    assert openapi.SIDE_PROCESS_CONTRACT_GROUPS, "白名单不得为空（四进程合并依赖它）"
    for prefix, role, module in openapi.SIDE_PROCESS_CONTRACT_GROUPS:
        assert role in openapi_merge.ENTRY_MODULES and role != "mgmt", (
            f"白名单条目 {prefix} 的属主 {role} 不是侧进程（ENTRY_MODULES 里没有）"
        )
        router = importlib.import_module(module).router
        assert any(str(getattr(route, "path", "")).startswith(prefix)
                   for route in router.routes), (
            f"{module} 没有 {prefix} 前缀的路由——白名单条目与路由模块错配，"
            "合并补 schema 会补空、剔除侧会认错属主"
        )


def test_prune_follows_shared_whitelist_constant(monkeypatch):
    from src.api import openapi as openapi_mod
    from src.api import openapi_merge

    assert getattr(openapi_mod, "SIDE_PROCESS_CONTRACT_GROUPS", None), (
        "openapi 必须导出侧进程白名单常量（单一事实源），剔除侧不得自建清单"
    )
    monkeypatch.setattr(
        openapi_mod, "SIDE_PROCESS_CONTRACT_GROUPS",
        (("/api/a2a", "insight", "src.domains.runtime.routes.webhook"),))
    merged = {"paths": {
        "/api/a2a/dispatch": {"post": {}},
        "/api/runtime/health": {"get": {}},
    }}
    routes_by_role = {
        "insight": [("/api/obs/overview", "GET")],
        "worker": [("/api/runtime/health", "GET")],
    }
    missing = openapi_merge._prune_unmounted_whitelisted_paths(merged, routes_by_role)
    assert missing == ["/api/a2a -> insight"], missing
    assert "/api/a2a/dispatch" not in merged["paths"]
    assert "/api/runtime/health" in merged["paths"], (
        "未列入白名单常量的前缀不得被剔除"
    )


def test_prune_treats_empty_peer_route_table_as_unmounted(monkeypatch):
    from src.api import openapi_merge

    merged = _synthetic_compose(monkeypatch, [
        {"paths": {}, "x-routes": []},
        {"paths": {}, "x-routes": []},
        {"paths": {}, "x-routes": []},
    ])
    assert "/api/runs/{run_id}" not in (merged.get("paths") or {}), (
        "peer 回报空路由表时白名单路径必须剔除（否则挂载面门禁对该进程静默失效）"
    )
    assert merged["info"][openapi_merge.X_MOUNT_MISSING] == ["/api/runs -> worker"]

    merged_unknown = {"paths": {"/api/runs/{run_id}": {"get": {}}}}
    assert openapi_merge._prune_unmounted_whitelisted_paths(
        merged_unknown, {"worker": None}) == []
