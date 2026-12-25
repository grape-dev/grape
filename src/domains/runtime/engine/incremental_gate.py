"""PR 增量门禁——纯逻辑层（Issue #6882）。

职责（与执行入口 ``scripts/pr_incremental_gate.py`` 分工）：
- 变更文件 → 业务域映射（复用 Makefile test-domains 分域目录）；
- 始终必跑守卫集组装（不受域收敛影响，D6①：增量入口执行与全量入口同一组守卫）；
- 无映射回落安全子集并显式标注「未覆盖域，存在漏检可能」（D6②，禁止静默通过）；
- 退出码分类（资源不足 = rc=2 / 被信号杀死 / oom-kill）与失败归因（新增 / 基线既有）；
- 结论渲染（评审侧材料 / QA 报告可直接引用）。

设计依据：Issue #6882 Spec（评论 id=210331416）+ D6 增量增补核对表（id=210334823）。
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Iterable

__all__ = [
    "ALWAYS_GUARD_PYTEST_TARGETS",
    "UNCOVERED_ANNOTATION",
    "FULL_FALLBACK_ANNOTATION",
    "GATE_LINT_COMMAND",
    "GatePlan",
    "PathMapping",
    "plan_gate",
    "build_gate_commands",
    "classify_exit",
    "attribute_failures",
    "render_conclusion",
    "to_test_evidence",
]

#: 始终必跑守卫集（不受域收敛影响）。旧入口 DOMAINS=arch contracts kernel insight api
#: mgmt runtime 的 7 域清单**不是**全覆盖依据——architecture/engine_contract/
#: sandbox_contract/scripts 目录与根级守卫必须在此逐项在场，缺一即降低约束面。
ALWAYS_GUARD_PYTEST_TARGETS: tuple[str, ...] = (
    "tests/arch",
    "tests/contracts",
    "tests/architecture",
    "tests/engine_contract",
    "tests/sandbox_contract",
    "tests/scripts",
    "tests/test_import_symbol_integrity.py",
    "tests/test_no_conflict_markers.py",
    "tests/test_issue_2085_contract_guard_alert.py",
)

#: make lint 原样调用（含 7 个守卫 pytest、F811/异步阻塞/db_lock ratchet、
#: arch ratchet 基线校验等全部守卫项）——增量入口不得拆减。
GATE_LINT_COMMAND = "make lint"

UNCOVERED_ANNOTATION = "未覆盖域，存在漏检可能"

#: 全量业务回退时未映射路径仍存于 uncovered_paths，必须说明其已被回退覆盖，
#: 否则「有未覆盖路径却不标注」与安全子集回落语义不一致。
FULL_FALLBACK_ANNOTATION = "未映射路径已由全量业务回退覆盖（--full-business-fallback）"

#: 变更路径前缀 → 业务域（tests/ 目录）。tests/<domain> 同域收敛也走这张表的反查。
_PATH_DOMAIN_RULES: tuple[tuple[str, str], ...] = (
    ("src/domains/mgmt/", "tests/mgmt"),
    ("src/domains/runtime/", "tests/runtime"),
    ("src/domains/insight/", "tests/insight"),
    ("src/kernel/", "tests/kernel"),
    ("src/api/", "tests/api"),
    ("tests/deploy/", "tests/deploy"),
    ("tests/kernel/", "tests/kernel"),
    ("tests/mgmt/", "tests/mgmt"),
    ("tests/runtime/", "tests/runtime"),
    ("tests/insight/", "tests/insight"),
    ("tests/api/", "tests/api"),
)

#: 构建/工具链变更 → tests/scripts + lint + 全量守卫集（守卫集已含 tests/scripts 与
#: lint，映射命中即可，不属「未覆盖」）。
_TOOLING_PATHS = frozenset({"Makefile", "pyproject.toml", "pytest.ini"})

#: deploy 变更追加的部署契约守卫（并入守卫集，不属业务域收敛）。
_DEPLOY_CONTRACT_GUARD = "tests/contracts/test_deploy_contract.py"

#: 前端/静态资源后缀——命中即触发 make test-js。
_STATIC_ASSET_SUFFIXES = (".js", ".css", ".html")

_TESTJS_TRIGGERS = ("tests/js/", "tests/api/js/")


@dataclass
class PathMapping:
    """单条变更路径的映射结论：业务域 + 自执行目标 + 未映射/触发标记。"""

    domains: list[str] = field(default_factory=list)
    uncovered: bool = False
    test_js: bool = False
    deploy_preflight: bool = False
    self_test_targets: list[str] = field(default_factory=list)


@dataclass
class GatePlan:
    """增量门禁执行计划（纯数据，可 JSON 序列化核对）。"""

    guard_pytest_targets: list[str] = field(default_factory=list)
    business_domains: list[str] = field(default_factory=list)
    self_test_targets: list[str] = field(default_factory=list)
    run_lint: bool = True
    run_test_js: bool = False
    run_deploy_preflight: bool = False
    uncovered_paths: list[str] = field(default_factory=list)
    full_business_fallback: bool = False
    annotations: list[str] = field(default_factory=list)
    coverage_map: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "guard_pytest_targets": list(self.guard_pytest_targets),
            "business_domains": list(self.business_domains),
            "self_test_targets": list(self.self_test_targets),
            "run_lint": self.run_lint,
            "run_test_js": self.run_test_js,
            "run_deploy_preflight": self.run_deploy_preflight,
            "uncovered_paths": list(self.uncovered_paths),
            "full_business_fallback": self.full_business_fallback,
            "annotations": list(self.annotations),
            "coverage_map": dict(self.coverage_map),
        }


def _is_test_module(path: str) -> bool:
    """``tests/`` 下的 ``test_*.py`` 是可独立执行的 pytest 目标（根级与任意子目录）。"""
    if not path.startswith("tests/") or not path.endswith(".py"):
        return False
    return path.rsplit("/", 1)[-1].startswith("test_")


def _map_one(path: str) -> PathMapping:
    """单条变更路径 → 域映射结论（PathMapping，见字段）。"""
    if any(path == target or path.startswith(target + "/")
           for target in ALWAYS_GUARD_PYTEST_TARGETS):
        return PathMapping([])          # 守卫集自身目录/文件——守卫集已含，不属「未覆盖」
    if path.startswith("deploy/"):
        return PathMapping(["tests/deploy"], deploy_preflight=True)
    if path in _TOOLING_PATHS or path.startswith("scripts/"):
        return PathMapping([])
    if path.startswith(_TESTJS_TRIGGERS):
        return PathMapping([], test_js=True)
    if path.startswith("src/api/") and path.endswith(_STATIC_ASSET_SUFFIXES):
        return PathMapping(["tests/api"], test_js=True)  # 域命中 + 静态资源触发 test-js
    for prefix, domain in _PATH_DOMAIN_RULES:
        if path.startswith(prefix):
            return PathMapping([domain])
    if path.startswith("src/domains/contracts/"):
        return PathMapping([])          # 守卫集已含 tests/contracts
    if _is_test_module(path):
        # 域目录外的测试文件（根级 45 个 test_*.py、tests/e2e 等）自身即最小执行目标：
        # 相对 make test 全量只收敛到自身，不产生「变更了却完全不执行」的静默面。
        return PathMapping([], self_test_targets=[path])
    return PathMapping([], uncovered=True)  # 无映射（docs/、configs/、共享支撑文件）


_FULL_BUSINESS_DOMAINS = (
    "tests/kernel", "tests/mgmt", "tests/runtime", "tests/insight", "tests/api",
)


def _dedupe(items: Iterable[str]) -> list[str]:
    """保序去重（tests/contracts 双路径命中时只留一次）。"""
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def plan_gate(changed_paths: Iterable[str] | None, *,
              full_business_fallback: bool = False) -> GatePlan:
    """变更清单 → 门禁执行计划。

    - 守卫集始终全量（D6①）；域收敛只作用于业务用例。
    - 无映射路径落入 uncovered_paths，结论标注「未覆盖域，存在漏检可能」（D6②）；
      ``full_business_fallback=True`` 时改为执行全部业务域（显式选项，非静默）。
    """
    plan = GatePlan(
        guard_pytest_targets=list(ALWAYS_GUARD_PYTEST_TARGETS),
        full_business_fallback=full_business_fallback,
    )
    domains: list[str] = []
    self_targets: list[str] = []
    for path in changed_paths or []:
        mapping = _map_one(path)
        if mapping.uncovered:
            plan.uncovered_paths.append(path)
            plan.coverage_map[path] = "安全子集（无域映射）"
        elif mapping.self_test_targets:
            self_targets.extend(mapping.self_test_targets)
            plan.coverage_map[path] = "自身执行"
        else:
            # 标注必须说出真实执行路径（test-js / preflight 不是守卫集）
            labels = list(mapping.domains)
            if mapping.test_js:
                labels.append("test-js")
            if mapping.deploy_preflight:
                labels.append("deploy-preflight")
            plan.coverage_map[path] = ",".join(labels) if labels else "守卫集（始终必跑）"
        domains.extend(mapping.domains)
        plan.run_test_js = plan.run_test_js or mapping.test_js
        plan.run_deploy_preflight = plan.run_deploy_preflight or mapping.deploy_preflight
    if plan.uncovered_paths:
        if full_business_fallback:
            domains.extend(_FULL_BUSINESS_DOMAINS)
            plan.annotations.append(FULL_FALLBACK_ANNOTATION)
        else:
            plan.annotations.append(UNCOVERED_ANNOTATION)
    plan.business_domains = _dedupe(domains)
    plan.self_test_targets = _dedupe(self_targets)
    if plan.run_deploy_preflight and _DEPLOY_CONTRACT_GUARD not in plan.guard_pytest_targets:
        plan.guard_pytest_targets.append(_DEPLOY_CONTRACT_GUARD)
    return plan


def build_gate_commands(plan: GatePlan) -> list[str]:
    """计划 → 有序命令清单（lint 最先；守卫集与业务域分批；test-js / preflight 按需）。

    pytest 一律 ``<当前解释器> -m pytest``（与 Makefile 的 ``$(TEST_PYTHON)`` 同约定，
    不依赖 PATH 上的裸 pytest）。供 ``--dry-run`` 与评审材料展示。
    """
    commands: list[str] = []
    if plan.run_lint:
        commands.append(GATE_LINT_COMMAND)
    pytest_cmd = f'"{sys.executable}" -m pytest -q'
    targets: list[str] = []
    for target in (*plan.guard_pytest_targets, *plan.business_domains,
                   *plan.self_test_targets):
        if target not in targets:
            targets.append(target)
    for target in targets:
        commands.append(f"{pytest_cmd} {target}")
    if plan.run_test_js:
        commands.append("make test-js")
    if plan.run_deploy_preflight:
        commands.append("make deploy-preflight")
    return commands


#: SIGKILL 面：直接负值（-9）与 shell=True 下 make/pytest 返回的 128+9=137（及 -137）。
_OOM_SIGKILL_RCS = frozenset({-9, 137, -137})


def classify_exit(rc: int, *, batch_kind: str = "pytest") -> str:
    """批退出码 → 结论类型（pass / fail / resource）。

    rc=2 语义随批类型不同：pytest 批 rc=2 是内部/收集错误（资源面）；make 批
    rc=2 是构建/守卫错误（失败）——make 出错退出码恰为 2，归成资源不足会把
    lint 守卫失败掩盖成退出码 3。被 SIGKILL 杀死（oom-kill）无论正负信号面
    均属资源不足。
    """
    if rc == 0:
        return "pass"
    if rc in _OOM_SIGKILL_RCS:
        return "resource"
    if batch_kind == "pytest" and rc == 2:
        return "resource"
    return "fail"


def attribute_failures(failures: Iterable[str] | None,
                       baseline: Iterable[str] | None) -> dict:
    """失败用例集合 → 用例级归因（新增 / 基线既有）。

    资源不足只存在于执行层的 ``batches``（单一来源）：它按批计、不是用例 id，
    混进用例归因会让「新增失败数」被批名污染。
    """
    baseline_set = set(baseline or [])
    failures_set = set(failures or [])
    return {
        "new": sorted(failures_set - baseline_set),
        "baseline_existing": sorted(failures_set & baseline_set),
    }


def _render_execution_progress(batches: dict) -> list[str]:
    """按批（域）已完成 / 未执行清单——预算耗尽时验收要求同时列出两侧，
    未执行段即使为空也必须显式输出（与已完成互斥，不得隐去）。"""
    executed = list(batches.get("executed") or [])
    pending = list(batches.get("resource_pending") or [])
    lines = ["\n### 执行进度（按批/域）"]
    if executed:
        lines.append(f"- 已完成（{len(executed)}）：")
        lines.extend(f"  - {c}" for c in executed)
    else:
        lines.append("- 已完成：无")
    if pending:
        for batch, _ in pending:
            lines.append(f"- 资源不足批：{batch}")
        remaining: list[str] = []
        for _, batch_remaining in pending:
            remaining.extend(c for c in batch_remaining if c not in remaining)
        if remaining:
            lines.append("  - 未执行：")
            lines.extend(f"    - {c}" for c in remaining)
        else:
            lines.append("  - 未执行：无")
    else:
        lines.append("- 未执行：无")
    return lines


def render_conclusion(plan: GatePlan, attribution: dict, batches: dict) -> str:
    """结论人读摘要：约束集 + 覆盖映射 + 执行进度 + 归因 + 未覆盖标注。"""
    lines = ["## PR 增量门禁结论（Issue #6882）"]
    lines.append("\n### 始终必跑守卫集（不受域收敛影响）")
    lines.append(f"- {GATE_LINT_COMMAND}")
    for target in plan.guard_pytest_targets:
        lines.append(f"- pytest {target}")
    if plan.business_domains:
        lines.append("\n### 变更域收敛（仅业务用例）")
        lines.append(", ".join(plan.business_domains))
    if plan.self_test_targets:
        lines.append("\n### 变更测试文件自执行")
        lines.extend(f"- pytest {t}" for t in plan.self_test_targets)
    if plan.run_test_js:
        lines.append("\n- make test-js（前端/静态资源变更触发）")
    if plan.run_deploy_preflight:
        lines.append("\n- make deploy-preflight（deploy 变更触发）")
    lines.append("\n### 覆盖映射")
    for path, mapped in plan.coverage_map.items():
        lines.append(f"- {path} → {mapped}")
    lines.extend(_render_execution_progress(batches))
    lines.append("\n### 归因")
    lines.append(f"- 新增失败（{len(attribution.get('new') or [])}）：")
    lines.extend(f"  - {t}" for t in attribution.get("new") or [])
    lines.append(f"- 基线既有失败（{len(attribution.get('baseline_existing') or [])}）：")
    lines.extend(f"  - {t}" for t in attribution.get("baseline_existing") or [])
    resource = [b for b, _ in (batches.get("resource_pending") or [])]
    lines.append(f"- 资源不足批次（rc=2 / oom-kill / 预算耗尽，{len(resource)}）：")
    lines.extend(f"  - {b}" for b in resource)
    lines.extend(f"- {a}" for a in plan.annotations)
    if not plan.uncovered_paths:
        lines.append("\n- 未覆盖域：无")
    return "\n".join(lines)


def to_test_evidence(plan: GatePlan, attribution: dict, batches: dict, *,
                     commit_sha: str = "", generated_at: str = "",
                     baseline_confirmed: bool = False) -> dict:
    """归因结论 → ``TestEvidenceRecord.to_dict()`` 兼容 dict（plan.md 评审侧衔接）。

    categories 只放用例级归因（新增 / 基线既有）；资源不足是批级信号，放独立
    ``resource_batches`` 键，不进 categories——否则会以 ``subset_of=added`` 混入
    新增失败统计。execution_log 携带 render_conclusion 全文，供既有 PR 描述 /
    QA 报告渲染 seam（merge_report_section）直接引用。
    """
    new_ids = sorted(attribution.get("new") or [])
    existing_ids = sorted(attribution.get("baseline_existing") or [])
    resource = [b for b, _ in (batches.get("resource_pending") or [])]
    categories = [
        {"name": "新增失败", "count": len(new_ids),
         "method_ids": new_ids, "subset_of": "added"},
        {"name": "基线既有失败", "count": len(existing_ids),
         "method_ids": existing_ids, "subset_of": "existing"},
    ]
    total = len(new_ids) + len(existing_ids)
    return {
        "commit_sha": commit_sha,
        "execution_log": render_conclusion(plan, attribution, batches),
        "source": "incremental_gate",
        "generated_at": generated_at,
        "baseline_status": "confirmed" if baseline_confirmed else "unconfirmed",
        "total": total,
        "resource_batches": resource,
        "executed": list(batches.get("executed") or []),
        "case_count": total,
        "existing": len(existing_ids),
        "added": len(new_ids),
        "method_count": total,
        "param_combo_count": sum(1 for t in new_ids + existing_ids if "[" in t),
        "categories": categories,
    }
