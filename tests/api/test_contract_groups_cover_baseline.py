"""Issue #5182 A2：四进程 runs 组端到端门禁（契约覆盖 + 挂载面 + 网关映射）。

背景：`runs` 路由曾只挂 legacy 单进程 `src/api/main.py`，而四进程合并契约经
`openapi_merge.compose_contract` 聚合 mgmt + event/worker/insight + legacy 片段。
基线 `contracts/openapi_baseline.json` 含 34 组（含 `runs`），于是「仅 legacy 存在」
的路由族会让合并结果恒缺组、部署后契约恒降级（fail-open 静默）。

本用例走**生产合并口径**（`compose_contract`，非 legacy 全量渲染
`scripts/check-openapi-endpoints.build_current_contract`），断言四层，任一失效即红：

1. **生产门禁**：合并结果必须过 `enforce_contract_integrity`（组双向钉死 + 端点数与
   基线精确相等）——端点数漂移时用例变红，杜绝「CI 绿、部署降级」；
2. **组覆盖**：基线 groups ⊆ 合并契约的命令组；
3. **挂载面**：worker 进程**真实路由表**（`app.routes` → `_registered_pairs`）必须含
   `/api/runs/{run_id}`。注意：渲染结果不可用于此断言——`openapi.py` 的合并白名单
   （`_merge_router`）在**每次** `custom_openapi` 渲染里无条件并入 runs schema，连
   worker 自身 spec 都会被补齐，对「忘记 include_router」完全不敏感；
4. **网关映射**：在用网关模板的 `/api/runs/` location 必须反代 worker——四进程基线
   `nginx-grape-cluster.conf` 漏映射时该拓扑 `/api/runs/<hex>` 仍裸 404。解析复用
   `deploy_preflight` 的 nginx 解析器（先剥注释）：整块 `# location /api/runs/` 注释
   禁用映射时必须判缺（QA 复审 O2——纯文本匹配会被注释文本绕过，门禁假绿）。

负控：按同一装配口径构造**不含 runs 挂载的 app**（runtime + tasks router，无 runs），
同一判据必须报缺挂载——保证「下次只挂 legacy / 忘挂 worker」能被拦住。
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_BASELINE_PATH = os.path.join(_REPO_ROOT, "contracts", "openapi_baseline.json")

# 在用网关模板（deploy/README.md 表格）：`nginx-grape.conf` 为已废弃三进程布局，不纳入。
_GATEWAY_TEMPLATES = (
    "deploy/nginx-grape-cluster.conf",      # 四进程同机部署（基线）
    "deploy/nginx-grape-four-process.conf",  # 四进程 + 443
    "deploy/nginx-grape-compose.conf",       # 容器编排内网
)

_RUNS_ROUTE = ("/api/runs/{run_id}", "GET")

_DP_MODULE = None


def _deploy_preflight():
    """加载 scripts/deploy_preflight.py（网关解析单一事实源，注释感知）。

    不复制解析逻辑：O2 的「整块注释绕过」只有在门禁与预检共用同一解析器时才不会
    分叉。先注册 sys.modules 再 exec——模块内 @dataclass 装饰器按 cls.__module__
    回查 sys.modules，不注册会在模块创建期即崩（NoneType.__dict__）；与
    tests/test_deploy_preflight_upstream.py 的加载方式同模式，可跨文件复用同一实例。
    """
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


# 真实路由表探针：渲染口径（custom_openapi）会被 openapi.py 的合并白名单无条件补齐
# runs schema，不能用于挂载断言；app.routes 才是 worker 实际挂载面。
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
    """真实合并契约（mgmt + 三 peer 子进程渲染 + legacy 片段）。约 25s，模块级复用。"""
    from src.api import openapi_merge

    # CI 若带 GRAPE_PROCESS_ROLE=worker/event/insight，compose_contract 会短路成自身 spec；
    # 本门禁必须走 mgmt 合并路径，显式以 mgmt 口径渲染。用 MonkeyPatch 而非直写模块全局，
    # 避免 xdist 并发下全局泄漏（QA 复审 Nit）。
    mp = pytest.MonkeyPatch()
    mp.setattr(openapi_merge, "_ROLE", "mgmt")
    try:
        from src.api.grape_server import app as mgmt_app

        return openapi_merge.compose_contract(mgmt_app)
    finally:
        mp.undo()


@pytest.fixture(scope="module")
def worker_route_pairs():
    """worker 进程真实路由表（子进程装配，避免与 mgmt app 在同进程串味）。"""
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
    """挂载判据：路由表里没有 GET /api/runs/{run_id} 即判缺挂载。"""
    return _RUNS_ROUTE not in {(str(p), str(m).upper()) for p, m in pairs}


def test_merged_contract_passes_production_gate(merged_contract):
    """生产门禁口径：合并结果必须过 `enforce_contract_integrity`（端点数精确相等）。"""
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
    """挂载级断言：worker 真实路由表必须含 GET /api/runs/{run_id}。

    渲染口径（`render_peer_spec`）被合并白名单无条件补齐 runs schema，删掉
    `app.include_router(runs.router)` 后仍然「有 runs」，挡不住原始故障；路由表是
    唯一挂载面证据。
    """
    assert not _missing_runs_mount(worker_route_pairs), (
        "worker 进程未挂载 runs 路由（src/api/grape_worker_server.py 缺 "
        "`app.include_router(runs.router)`）——四进程部署 /api/runs/<id> 将裸 404"
    )


def test_mount_gate_negative_control_assembly_without_runs():
    """负控：按 worker 装配口径构造**不含 runs 挂载**的 app，同一判据必须报缺。"""
    from fastapi import FastAPI

    from src.api.openapi import _registered_pairs
    from src.domains.runtime.routes import runtime, tasks

    app = FastAPI()
    app.include_router(runtime.router)
    app.include_router(tasks.router)  # 与 worker 同口径，仅缺 runs
    assert _missing_runs_mount(_registered_pairs(app)), (
        "负控失效：无 runs 挂载的装配未被判缺——挂载断言无法拦住「忘挂 worker」回归"
    )


@pytest.mark.parametrize("rel", _GATEWAY_TEMPLATES)
def test_gateway_template_routes_runs_to_worker(rel):
    """在用网关模板必须把 `/api/runs/` 反代到 worker（漏改一份 = 该拓扑裸 404）。

    解析走 `deploy_preflight.parse_locations`（先剥注释）：整块 `# location …`
    注释掉的映射必须判缺（QA 复审 O2——纯文本 `"location /api/runs/" in conf` 会被
    注释文本绕过，nginx 实际已无映射而门禁仍绿）。
    """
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
    """在用网关模板必须把 `/api/tasks/` 整体反代 worker。

    前缀位置不能按「已存在端点枚举」写正则：worker 的 tasks 路由集随功能增长
    （commit-binding、preflight、{task_id}/token/renew 都是后加的），枚举漏一个
    就落到兜底 `/` → mgmt（无该路由）→ 网关层裸 404，而契约门禁仍绿。
    mgmt 自身不含任何 /api/tasks 路径，故整段前缀归 worker 是唯一不漂移的写法。
    """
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
    """O2 敏感性负控：把整块 location 注释禁用后，同一解析判据必须判缺。

    复刻 QA 复审指出的绕过路径：`# location /api/runs/ { proxy_pass …worker…; }`
    文本原样在场、nginx 已不生效——旧纯文本断言对此假绿，新解析断言必须变红。
    """
    conf = (
        "upstream grape_worker { server 127.0.0.1:38083; }\n"
        "server {\n"
        "    location /api/runtime/ { proxy_pass http://grape_worker; }\n"
        "    # location /api/runs/ { proxy_pass http://grape_worker; }\n"
        "    location / { proxy_pass http://127.0.0.1:38081; }\n"
        "}\n"
    )
    dp = _deploy_preflight()
    assert "location /api/runs/" in conf  # 旧断言口径（文本包含）确实会被绕过
    runs_locs = [
        loc for loc in dp.parse_locations(conf)
        if dp._normalized_pattern(loc).startswith("/api/runs")
    ]
    assert not runs_locs, "整块注释掉的 /api/runs/ location 必须判为不在场"


# ---------------------------------------------------------------- I-2：门禁对挂载面敏感

def _synthetic_compose(monkeypatch, peer_specs: list[dict]) -> dict:
    """按生产口径装配一份小规模合并契约（不启动真实 app、不起子进程）。"""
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
    """I-2 敏感性：worker 真实路由表没有 /api/runs 时，合并契约必须剔除该组。

    修复前：白名单只并 schema，删掉 worker 的 include_router 后合并契约仍然完整，
    生产门禁（端点数精确相等）不报警，只有单元测试能拦。
    """
    from src.api.openapi import ContractDegradedError, enforce_contract_integrity

    from src.api import openapi_merge

    # 装配顺序同 ENTRY_MODULES：event / worker / insight
    peers = [
        {"paths": {}, "x-routes": [["/api/a2a/dispatch", "POST"]]},    # event
        {"paths": {}, "x-routes": [["/api/runtime/health", "GET"]]},   # worker：没挂 runs
        {"paths": {}, "x-routes": [["/api/obs/metrics", "GET"]]},      # insight
    ]
    merged = _synthetic_compose(monkeypatch, peers)
    assert "/api/runs/{run_id}" not in (merged.get("paths") or {})
    assert merged["info"][openapi_merge.X_MOUNT_MISSING] == ["/api/runs -> worker"]
    with pytest.raises(ContractDegradedError) as exc:
        enforce_contract_integrity(merged)
    assert "runs" in str(exc.value)


def test_merge_keeps_whitelisted_group_when_peer_routes_are_unknown(monkeypatch):
    """fail-open 口径：peer 没带回路由表（旧版本 peer / 测试替身）时不剔除。

    校验缺失不等于缺挂载——不能因为拿不到路由表就把契约判降级。
    """
    from src.api import openapi_merge

    merged = _synthetic_compose(monkeypatch, [{"paths": {}}, {"paths": {}}, {"paths": {}}])
    assert "/api/runs/{run_id}" in (merged.get("paths") or {})
    assert openapi_merge.X_MOUNT_MISSING not in (merged.get("info") or {})


# ------------------------------------------------- M-1：白名单前缀映射单一事实源

def test_side_process_whitelist_has_single_source():
    """M-1（A8）：合并白名单「前缀 → 属主进程」只允许存在一份清单。

    历史口径把同一组前缀在两处各写一份：`openapi.py` 的合并（补 schema）与
    `openapi_merge.py` 的挂载面剔除。两份清单漂移时，新路由族的合并侧照常补 schema、
    剔除侧不认识该前缀 → 属主进程漏挂载也不会让端点数偏离基线 → 回到 Issue #5182 的
    「CI 绿、部署降级」。本用例钉死三件事：剔除侧不再有第二份清单、两侧投影相等、
    每条目的前缀真在该路由模块上（前缀/模块错配同样让门禁失效）。
    """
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
    """剔除侧必须跟着共享常量走（不是自己那份快照）。

    把共享常量里 `/api/a2a` 的属主改成 `insight`（该进程路由表没有 a2a）后，同一份
    合并结果必须被剔除并报 `/api/a2a -> insight`；未列入常量的 `/api/runtime` 不动。
    """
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
    """I-1：peer **明确回报空路由表**（`x-routes=[]`）必须按缺挂载剔除。

    「没回报路由表」是拿不到证据（保持 fail-open），「回报空表」是属主进程确实什么都没
    挂的证据——两者混为一类（`if not pairs: continue`）会让剔除对该 role 静默失效。
    """
    from src.api import openapi_merge

    merged = _synthetic_compose(monkeypatch, [
        {"paths": {}, "x-routes": []},   # event
        {"paths": {}, "x-routes": []},   # worker
        {"paths": {}, "x-routes": []},   # insight
    ])
    assert "/api/runs/{run_id}" not in (merged.get("paths") or {}), (
        "peer 回报空路由表时白名单路径必须剔除（否则挂载面门禁对该进程静默失效）"
    )
    assert merged["info"][openapi_merge.X_MOUNT_MISSING] == ["/api/runs -> worker"]

    # 反证另一半：role 根本不在 routes_by_role 里（没带回 x-routes）时不剔除。
    merged_unknown = {"paths": {"/api/runs/{run_id}": {"get": {}}}}
    assert openapi_merge._prune_unmounted_whitelisted_paths(
        merged_unknown, {"worker": None}) == []
