"""对外 OpenAPI 契约聚合（4 进程拆分后的单一事实源）。

背景（2026-11-10 事故）：arch 四进程拆分后，tasks / patrol / pipeline-handoff 等路由
迁到 worker / insight 进程，而 `src/api/server_tasks.py` 的契约落盘只在**当前进程**里
渲染（mgmt），于是 /static/openapi.json 丢了 7 条路径 → 契约驱动的 `grape` CLI
没有 `tasks` 命令组，`grape tasks complete` 不可用。

做法：契约 owner（mgmt）在落盘阶段把另外三个进程的 spec 拉出来合并——
不改变任何路由归属，只补齐对外契约。合并失败时降级为自身 spec（并告警），不影响启动。

Issue #4326（四进程 mgmt 契约缺 tasks/plugin/plugins/sandbox 四组）：
1. 完整性门禁**上移到合并后**——逐进程渲染（自身 + peer 局部渲染）一律
   `check_baseline=False`。四进程拓扑下没有任何单进程含全量组，逐进程校验必然
   degraded，导致 `merge_specs` 根本走不到、`render_peer_spec` 恒 None。
2. 合并源 = 四进程入口 spec + legacy 单进程入口专属路由片段（plugin/plugins/sandbox
   三组只注册在 `src/api/main.py`），合并后重算 `x-groups` / `x-endpoint-count`。
3. dump 失败 **fail-open**：仍落盘并在契约根标 `x-contract-missing-groups`；
   `_DUMPED` 不因失败永久锁存，调用方可按 `ContractDumpResult.complete` 重试。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass

log = logging.getLogger(__name__)

# 合并后的对外契约版本（bump 触发 CLI 自动刷新契约）。
# Issue #2784：改为单一来源——本文件此前写死 2.2.2，与各进程入口的 2.2.0 漂移，
# 且 2.2.2 相对现网 2.2.0 本身就是跳版。
from src.api.contract_versioning import CONTRACT_VERSION  # noqa: F401  (re-export 供既有调用方)

ENTRY_MODULES = {
    "mgmt": "src.api.grape_server",
    "event": "src.api.grape_event_server",
    "worker": "src.api.grape_worker_server",
    "insight": "src.api.grape_insight_server",
}

_ROLE = (os.environ.get("GRAPE_PROCESS_ROLE") or "").strip().lower()
# `single` 是 deploy/Dockerfile 单容器 main:app 的角色：它没有 peer，自己就是 legacy 全集。
# `server` 是 deploy/docker-compose.yml 与 systemd 单元给 mgmt 进程用的部署角色，入口模块
# 仍是 `src.api.grape_server`。两者都必须像无角色的 main:app 一样合并四进程契约；
# 其余四进程角色才只出本进程 spec。
_MERGE_ROLES = ("", "mgmt", "server", "single")

# Issue #4326：peer 是**局部渲染**（只出本进程 spec），不得校验全局基线——
# 否则 worker/event/insight 单进程同样缺组 → custom_openapi 必抛 → peers 恒空。
_RENDER_TPL = (
    "import json,sys;"
    "from importlib import import_module;"
    "from src.api.openapi import custom_openapi, _registered_pairs;"
    "m=import_module(sys.argv[1]);"
    "s=custom_openapi(m.app, check_baseline=False);"
    "s['x-routes']=sorted(_registered_pairs(m.app));"
    "print(json.dumps(s, ensure_ascii=False))"
)

# 契约根上的降级标注（Issue #4326：fail-open 落盘时供运维/CLI 直接读取）。
X_CONTRACT_COMPLETE = "x-contract-complete"
X_MISSING_GROUPS = "x-contract-missing-groups"
X_MISSING_OPERATIONS = "x-contract-missing-operations"
X_DEGRADED_REASON = "x-contract-degraded-reason"

# Issue #5182（I-2）：合并白名单只给各 peer「补 schema」，因此 peer 进程漏挂载
# 时合并契约仍然完整、生产门禁（endpoint_count 精确相等）对真实挂载面不敏感。
# 这里按 peer 的子进程路由表（`_RENDER_TPL` 带回的 `x-routes`）校验白名单前缀：
# 某前缀在本进程路由表里一条都没有 → 该前缀下的 path 整组从合并结果剔除，
# 端点数随即偏离基线，enforce_contract_integrity 自然拦下。peer 未带回路由表
# （旧版本 peer / 测试替身）时不做剔除，保持既有 fail-open 行为。
X_MOUNT_MISSING = "x-contract-mount-missing"
X_ROUTES_PROBE = "x-routes"


def _whitelist_prefix_role() -> tuple[tuple[str, str], ...]:
    """白名单「前缀 → 属主进程」的**唯一来源**（Issue #5182 QA 复审 M-1 / A8）。

    取自 `src.api.openapi.SIDE_PROCESS_CONTRACT_GROUPS`——契约合并（openapi）与挂载面
    剔除（本模块）消费同一常量，本模块不得再维护第二份前缀清单：两处清单漂移时，
    新路由族的合并侧照常补 schema、剔除侧不认识该前缀，属主进程漏挂载也不会让端点数
    偏离基线，本次刚建立的挂载面敏感门禁对该族静默失效。

    延迟 import：`openapi` 在渲染/合并路径上按需 import 本模块，模块级反向 import 会造环。
    """
    from src.api.openapi import SIDE_PROCESS_CONTRACT_GROUPS

    return tuple((prefix, role) for prefix, role, _module in SIDE_PROCESS_CONTRACT_GROUPS)


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def render_peer_spec(module: str, timeout: float = 120.0) -> dict | None:
    """在子进程里渲染某个入口模块的对外 spec（避免把其它 app 拉进本进程）。

    局部渲染不校验全局基线（`check_baseline=False`，见 `_RENDER_TPL`）。
    """
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _RENDER_TPL, module],
            cwd=_repo_root(),
            capture_output=True,
            timeout=timeout,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
    except subprocess.TimeoutExpired:
        log.warning("OpenAPI merge: render %s timeout %.0fs", module, timeout)
        return None
    if proc.returncode != 0:
        tail = (proc.stderr or b"")[-400:].decode(errors="replace")
        log.warning("OpenAPI merge: render %s failed rc=%s: %s", module, proc.returncode, tail)
        return None
    try:
        return json.loads(proc.stdout.decode() or "{}")
    except Exception as e:
        log.warning("OpenAPI merge: parse %s spec failed: %s", module, e)
        return None


def merge_specs(own: dict, peers: list[dict], version: str = CONTRACT_VERSION) -> dict:
    """把多份 spec 合并成一份：paths 按 (path, method) 去重，components/tags 并集。"""
    merged = json.loads(json.dumps(own))  # deep copy，避免改到 app.openapi_schema
    merged.setdefault("paths", {})
    merged.setdefault("components", {})
    merged.setdefault("tags", [])

    _own_tag_names = {t.get("name") for t in merged["tags"] if isinstance(t, dict)}
    for spec in peers:
        if not isinstance(spec, dict):
            continue
        for path, ops in (spec.get("paths") or {}).items():
            if not isinstance(ops, dict):
                continue
            dst = merged["paths"].setdefault(path, {})
            for method, op in ops.items():
                if method in dst:
                    continue  # 同 path+method 以本进程为准（避免覆盖已渲染的 operationId/security）
                dst[method] = op
        for section, items in (spec.get("components") or {}).items():
            if isinstance(items, dict):
                bucket = merged["components"].setdefault(section, {})
                for name, val in items.items():
                    bucket.setdefault(name, val)
        for tag in spec.get("tags") or []:
            if isinstance(tag, dict) and tag.get("name") not in _own_tag_names:
                merged["tags"].append(tag)
                _own_tag_names.add(tag.get("name"))

    info = merged.setdefault("info", {})
    info["version"] = version
    merged.setdefault("openapi", own.get("openapi", "3.1.0"))
    return merged


@dataclass(frozen=True)
class ContractDumpResult:
    """一次契约落盘的结构化结果（Issue #4326：调用方据此决定是否后台重试）。

    - `paths`：实际写入的 path 数（写入被防缩水守卫拒绝时为 0）；
    - `complete`：合并后契约通过完整性门禁**且**已落盘（= 可锁存 `_DUMPED`）；
    - `skipped`：进程内已成功落盘过（幂等短路）；
    - `missing_groups` / `missing_operations`：降级时门禁报告的缺失面；
    - `endpoint_count` / `baseline_endpoint_count`：当前契约与基线端点数量。
    """

    paths: int = 0
    complete: bool = False
    skipped: bool = False
    missing_groups: tuple[str, ...] = ()
    missing_operations: int = 0
    endpoint_count: int = 0
    baseline_endpoint_count: int = 0
    error: str = ""


_DUMPED = False


def _prune_unmounted_whitelisted_paths(merged: dict,
                                       routes_by_role: dict[str, list]) -> list[str]:
    """剔除「白名单补进合并契约、但属主 peer 进程并未挂载」的 path。

    返回被剔除的 `<prefix> -> <role>` 清单（空 = 白名单四组全部在场）。
    `routes_by_role` 缺某 role（peer 没带回 `x-routes`）时跳过该校验：旧版本 peer
    或测试替身无从判定，保持既有 fail-open 行为，不因校验缺失而误降级。

    「没回报」与「明确回报空路由表」是两件事（QA 复审 I-1）：前者是拿不到证据，
    后者是属主进程**确实什么都没有挂**的证据——后者必须按缺挂载剔除，否则路由表为空
    时剔除对该 role 静默失效，白名单前缀照样留在合并契约里。

    生效路径（QA 复审 I-2）：本剔除只作用于 `compose_contract` 产出的**落盘合并契约**。
    mgmt 进程自身的 `/openapi.json` 走 `custom_openapi` + `own_process_contract_gate`
    （宽松口径：只比缺失组/缺失操作），对挂载面不敏感；判断"线上契约是否降级"以落盘
    合并契约（`/static/openapi.json` 与 `build_contract`）为准。
    """
    missing: list[str] = []
    paths = merged.get("paths")
    if not isinstance(paths, dict):
        return missing
    for prefix, role in _whitelist_prefix_role():
        pairs = routes_by_role.get(role)
        if pairs is None:
            # 拿不到路由表（旧版本 peer / 测试替身）→ 不判降级，保持 fail-open。
            continue
        if any(str(_p).startswith(prefix) for _p, *_rest in pairs):
            continue
        victims = [p for p in paths if p.startswith(prefix)]
        for p in victims:
            paths.pop(p, None)
        if victims:
            missing.append(f"{prefix} -> {role}")
    return missing


def compose_contract(own_app) -> dict:
    """构造对外契约（无门禁）：`_MERGE_ROLES` 内角色合并四进程 + legacy 补齐，其余只返回自身 spec。

    Issue #4326：自身渲染与 peer 渲染都传 `check_baseline=False`（合并前不做门禁），
    合并后由 `build_contract` / `dump_contract` 对**合并结果**执行完整性校验。
    """
    from src.api.openapi import attach_contract_meta, custom_openapi, legacy_only_contract_spec

    own = custom_openapi(own_app, check_baseline=False)
    if _ROLE not in _MERGE_ROLES:
        return own

    sources: list[dict] = []
    routes_by_role: dict[str, list] = {}
    for role, module in ENTRY_MODULES.items():
        if role == "mgmt":
            continue
        spec = render_peer_spec(module)
        if not spec:
            continue
        pairs = spec.pop(X_ROUTES_PROBE, None)
        if isinstance(pairs, list):
            routes_by_role[role] = pairs
        sources.append(spec)
    if not sources:
        log.warning("OpenAPI merge: no peer specs collected, publishing own spec only")

    legacy = legacy_only_contract_spec()
    if legacy.get("paths"):
        sources.append(legacy)
    else:
        log.warning("OpenAPI merge: legacy-only spec empty (plugin/plugins/sandbox 组可能缺失)")

    merged = merge_specs(own, sources, version=CONTRACT_VERSION)
    # Issue #5182（I-2）：白名单只并 schema，删掉 peer 的 include_router 后合并契约仍然
    # 「完整」。这里按 peer 真实路由表剔除未挂载的白名单组，端点数随即偏离基线，
    # 生产门禁（enforce_contract_integrity）重新对挂载面敏感。
    missing_mounts = _prune_unmounted_whitelisted_paths(merged, routes_by_role)
    if missing_mounts:
        merged.setdefault("info", {})[X_MOUNT_MISSING] = missing_mounts
        log.error(
            "OpenAPI merge: whitelisted groups not mounted on the owning process: %s "
            "(paths pruned; contract will be reported degraded)",
            ", ".join(missing_mounts))
    # Issue #4326：x-groups / x-endpoint-count 必须按**合并结果**重算——否则落盘契约的
    # x-groups 会停在 mgmt 单进程的 28 组（症状之一：CLI 读到的组清单不含 tasks 等）。
    attach_contract_meta(merged)
    # Issue #4326：mgmt 的 /openapi.json 与 /static/openapi.json 同源（同一份合并契约）。
    # 只是 schema 合并，不注册任何真实路由（口径同 openapi._side_process_openapi_paths）。
    # 复审修复：合并结果**不得**反写 `own_app.openapi_schema` —— own 源正是
    # `custom_openapi(own_app, check_baseline=False)` 的缓存，反写会让合并结果（含降级
    # preserve 回流的磁盘旧 path）成为下一轮合并源：端点数恒 > 基线 → 门禁永假 → 重试
    # 自锁，且已删端点被固化进对外契约。改存独立字段，由 `dump_contract` 在门禁通过后
    # 统一回写 `/openapi.json` 的对外 schema。
    try:
        own_app._merged_public_contract = merged
    except AttributeError:  # 测试替身等不支持属性赋值
        pass
    return merged


def build_contract(own_app, check_baseline: bool = True) -> dict:
    """契约聚合入口：合并（含 legacy 补齐）→ **合并后**完整性门禁。

    `check_baseline=True`（默认）时对合并结果跑严格门禁，任一偏离基线即抛
    `ContractDegradedError`；`False` 只做合并（供测试/调试验证合并面）。
    落盘路径 `dump_contract` 走 `compose_contract` + 同一门禁，以便捕获降级后 fail-open。
    """
    schema = compose_contract(own_app)
    if check_baseline:
        from src.api.openapi import enforce_contract_integrity

        enforce_contract_integrity(schema)
    return schema


def _preserve_disk_only_paths(schema: dict) -> int:
    """把磁盘上已有、本轮合并缺失的 path 补回 schema（防降级时把全量契约写小）。

    仅在合并结果降级时调用：正常合并已与基线精确一致，磁盘上的多余 path 属已删除端点，
    应随新契约刷新掉。
    """
    try:
        from src.kernel.help_page_gen import OPENAPI_STATIC_PATH

        if not OPENAPI_STATIC_PATH.exists():
            return 0
        disk = json.loads(OPENAPI_STATIC_PATH.read_text(encoding="utf-8"))
    except Exception as e:  # 磁盘契约缺失/损坏 → 无对照物，正常写入
        log.warning("OpenAPI merge: preserve disk-only paths skipped: %s", e)
        return 0
    added = 0
    for _path, _ops in (disk.get("paths") or {}).items():
        if _path not in (schema.get("paths") or {}):
            schema.setdefault("paths", {})[_path] = _ops
            added += 1
    return added


def _annotate_contract(schema: dict, *, complete: bool, report: dict | None,
                       error: str = "") -> None:
    """契约根写入/清理降级标注（Issue #4326）。"""
    if complete:
        for key in (X_MISSING_GROUPS, X_MISSING_OPERATIONS, X_DEGRADED_REASON):
            schema.pop(key, None)
        schema[X_CONTRACT_COMPLETE] = True
        return
    missing = tuple((report or {}).get("missing_groups") or ())
    schema[X_MISSING_GROUPS] = list(missing)
    schema[X_MISSING_OPERATIONS] = len((report or {}).get("missing_operations") or ())
    schema[X_CONTRACT_COMPLETE] = False
    if error:
        schema[X_DEGRADED_REASON] = error


def dump_contract(app) -> ContractDumpResult:
    """落盘对外契约（幂等 + fail-open）。

    历史（Issue #4326）：合并结果未过门禁就整段抛错、`_dump_contract_bg` 只打 WARNING，
    导致 `/static/openapi.json` 永久停在旧版本。现在：

    1. 合并 → **合并后**严格门禁；
    2. 门禁不过（peer 暂不可达 / 组缺失 / 基线基础设施错误）→ fail-open：契约根标
       `x-contract-missing-groups` 等标注后**照常落盘**，`_DUMPED` 不置位（保留重试）；
    3. 完整且落盘成功 → 清标注、锁存 `_DUMPED`。
    """
    global _DUMPED
    if _DUMPED:
        return ContractDumpResult(skipped=True, complete=True)

    from src.api.openapi import ContractDegradedError, enforce_contract_integrity
    from src.kernel.help_page_gen import write_openapi_contract

    schema = compose_contract(app)

    report: dict | None = None
    gate_complete = False
    error = ""
    try:
        report = enforce_contract_integrity(schema)
        gate_complete = True
    except ContractDegradedError as e:
        report = getattr(e, "report", None) or {}
        error = str(e)
        log.warning("OpenAPI: contract dump degraded (fail-open): %s", e)
    except Exception as e:  # 基线缺失/损坏等基础设施错误
        error = f"contract integrity check error: {e}"
        log.warning("OpenAPI: contract dump degraded (gate error, fail-open): %s", e)

    # 复审修复：降级轮的 preserve / 标注只作用于**落盘专用深拷贝**，磁盘旧 path 不得
    # 进入合并结果或 `app.openapi_schema`（否则回流为下一轮 own 源）。门禁通过时才
    # 把合并结果回写对外 schema，保证 `/openapi.json` 与落盘契约同源且必然过门禁。
    if not gate_complete:
        disk_schema = json.loads(json.dumps(schema))
        # 降级时保留磁盘既有 path：本次合并缺失的多为其它进程暂时不可达的运维端点，
        # 不能因一次降级把全量契约写小（Issue #1931 防缩水）。
        added = _preserve_disk_only_paths(disk_schema)
        if added:
            log.warning("OpenAPI: contract dump preserved %d disk-only path(s)", added)
        _annotate_contract(disk_schema, complete=False, report=report, error=error)
        # preserve 之后按实际 paths 重算 x-endpoint-count / x-groups（否则契约根元信息失真）。
        from src.api.openapi import attach_contract_meta as _attach_meta
        _attach_meta(disk_schema)
        n = len(disk_schema.get("paths") or {})
        written = write_openapi_contract(disk_schema, allow_partial=False)
        schema_for_log = disk_schema
    else:
        _annotate_contract(schema, complete=True, report=report)
        try:
            app.openapi_schema = schema       # 仅 gate_complete 回写：两边同源且必然过门禁
            app._contract_baseline_ok = True  # 免去 /openapi.json 首次请求重复校验
        except AttributeError:  # 测试替身等不支持属性赋值
            pass
        n = len(schema.get("paths") or {})
        # 完整契约允许收缩（磁盘上的已删端点应刷新掉）。
        written = write_openapi_contract(schema, allow_partial=True)
        schema_for_log = schema
    complete = gate_complete and bool(written)
    missing_groups = tuple((report or {}).get("missing_groups") or ())
    result = ContractDumpResult(
        paths=int(written or 0),
        complete=complete,
        missing_groups=missing_groups,
        missing_operations=len((report or {}).get("missing_operations") or ()),
        endpoint_count=int((report or {}).get("endpoint_count") or n),
        baseline_endpoint_count=int((report or {}).get("baseline_endpoint_count") or 0),
        error=error,
    )
    if complete:
        _DUMPED = True
        log.info("OpenAPI: contract dumped (%d paths, version=%s) -> /static/openapi.json",
                 written, schema_for_log.get("info", {}).get("version"))
    elif written:
        log.warning(
            "OpenAPI: contract dumped DEGRADED (%d paths, missing groups=%s) "
            "-> /static/openapi.json（保留重试，未锁存）", written, list(missing_groups))
    else:
        log.warning(
            "OpenAPI: contract write refused (%d paths in schema, missing groups=%s) — "
            "kept previous /static/openapi.json（保留重试，未锁存）", n, list(missing_groups))
    return result