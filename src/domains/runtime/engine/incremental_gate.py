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

from dataclasses import dataclass, field

__all__ = [
    "ALWAYS_GUARD_PYTEST_TARGETS",
    "UNCOVERED_ANNOTATION",
    "GATE_LINT_COMMAND",
    "GatePlan",
    "plan_gate",
    "build_gate_commands",
    "classify_exit",
    "attribute_failures",
    "render_conclusion",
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
class GatePlan:
    """增量门禁执行计划（纯数据，可 JSON 序列化核对）。"""

    guard_pytest_targets: list[str] = field(default_factory=list)
    business_domains: list[str] = field(default_factory=list)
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
            "run_lint": self.run_lint,
            "run_test_js": self.run_test_js,
            "run_deploy_preflight": self.run_deploy_preflight,
            "uncovered_paths": list(self.uncovered_paths),
            "full_business_fallback": self.full_business_fallback,
            "annotations": list(self.annotations),
            "coverage_map": dict(self.coverage_map),
        }


def _map_one(path: str) -> tuple[list[str], bool, bool, bool]:
    """单条变更路径 → (业务域, 是否未映射, 触发 test-js, 触发 deploy-preflight)。"""
    if path.startswith("deploy/"):
        return ["tests/deploy"], False, False, True
    if path in _TOOLING_PATHS or path.startswith("scripts/"):
        return [], False, False, False
    if path.startswith(_TESTJS_TRIGGERS):
        return [], False, True, False
    if path.startswith("src/api/") and path.endswith(_STATIC_ASSET_SUFFIXES):
        return ["tests/api"], False, True, False  # 域命中 + 静态资源触发 test-js
    for prefix, domain in _PATH_DOMAIN_RULES:
        if path.startswith(prefix):
            return [domain], False, False, False
    if path.startswith("src/domains/contracts/"):
        return [], False, False, False  # 守卫集已含 tests/contracts
    return [], True, False, False  # 无映射（docs/、configs/、未知路径）


_FULL_BUSINESS_DOMAINS = (
    "tests/kernel", "tests/mgmt", "tests/runtime", "tests/insight", "tests/api",
)


def plan_gate(changed_paths, *, full_business_fallback: bool = False) -> GatePlan:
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
    for path in changed_paths or []:
        mapped, uncovered, test_js, deploy_preflight = _map_one(path)
        if uncovered:
            plan.uncovered_paths.append(path)
            plan.coverage_map[path] = "安全子集（无域映射）"
        else:
            plan.coverage_map[path] = ",".join(mapped) if mapped else "守卫集（始终必跑）"
        domains.extend(mapped)
        plan.run_test_js = plan.run_test_js or test_js
        plan.run_deploy_preflight = plan.run_deploy_preflight or deploy_preflight
    if plan.uncovered_paths:
        if full_business_fallback:
            domains.extend(_FULL_BUSINESS_DOMAINS)
        else:
            plan.annotations.append(UNCOVERED_ANNOTATION)
    # 去重保序（tests/contracts 双路径时只留一次）
    seen: set[str] = set()
    for domain in domains:
        if domain not in seen:
            seen.add(domain)
            plan.business_domains.append(domain)
    if plan.run_deploy_preflight and _DEPLOY_CONTRACT_GUARD not in plan.guard_pytest_targets:
        plan.guard_pytest_targets.append(_DEPLOY_CONTRACT_GUARD)
    return plan


def build_gate_commands(plan: GatePlan) -> list[str]:
    """计划 → 有序命令清单（lint 最先；守卫集与业务域分批；test-js / preflight 按需）。

    供 ``--dry-run`` 与评审材料展示「本次执行的约束集/守卫集与覆盖映射」。
    """
    commands: list[str] = []
    if plan.run_lint:
        commands.append(GATE_LINT_COMMAND)
    targets = list(plan.guard_pytest_targets)
    targets.extend(d for d in plan.business_domains if d not in plan.guard_pytest_targets)
    for target in targets:
        commands.append(f"pytest -q {target}")
    if plan.run_test_js:
        commands.append("make test-js")
    if plan.run_deploy_preflight:
        commands.append("make deploy-preflight")
    return commands


def classify_exit(rc: int) -> str:
    """批退出码 → 结论类型（pass / fail / resource）。

    rc=2 为 pytest 内部/收集错误；-9/-137 是 oom-kill 的典型信号面。其他负值
    （段错误等崩溃）按失败处理。资源不足独立于测试失败，避免误判 PR 质量。
    """
    if rc == 0:
        return "pass"
    if rc == 2 or rc in (-9, -137):
        return "resource"
    return "fail"


def attribute_failures(failures, baseline) -> dict:
    """失败用例集合 → 三类归因（新增 / 基线既有 / 资源不足批次由执行层追加）。"""
    baseline_set = set(baseline or [])
    failures_set = set(failures or [])
    return {
        "new": sorted(failures_set - baseline_set),
        "baseline_existing": sorted(failures_set & baseline_set),
        "resource_batches": [],
    }


def render_conclusion(plan: GatePlan, attribution: dict, batches: dict) -> str:
    """结论人读摘要：约束集 + 覆盖映射 + 三类归因 + 未覆盖标注。"""
    lines = ["## PR 增量门禁结论（Issue #6882）"]
    lines.append("\n### 始终必跑守卫集（不受域收敛影响）")
    lines.append(f"- {GATE_LINT_COMMAND}")
    for target in plan.guard_pytest_targets:
        lines.append(f"- pytest {target}")
    if plan.business_domains:
        lines.append("\n### 变更域收敛（仅业务用例）")
        lines.append(", ".join(plan.business_domains))
    if plan.run_test_js:
        lines.append("\n- make test-js（前端/静态资源变更触发）")
    if plan.run_deploy_preflight:
        lines.append("\n- make deploy-preflight（deploy 变更触发）")
    lines.append("\n### 覆盖映射")
    for path, mapped in plan.coverage_map.items():
        lines.append(f"- {path} → {mapped}")
    lines.append("\n### 归因")
    lines.append(f"- 新增失败（{len(attribution.get('new') or [])}）：")
    lines.extend(f"  - {t}" for t in attribution.get("new") or [])
    lines.append(f"- 基线既有失败（{len(attribution.get('baseline_existing') or [])}）：")
    lines.extend(f"  - {t}" for t in attribution.get("baseline_existing") or [])
    resource = attribution.get("resource_batches") or []
    lines.append(f"- 资源不足批次（rc=2 / oom-kill / 预算耗尽，{len(resource)}）：")
    lines.extend(f"  - {b}（未执行：{','.join(pending)}）"
                  for b, pending in (batches.get("resource_pending") or []))
    lines.extend(f"- {a}" for a in plan.annotations)
    if not plan.uncovered_paths:
        lines.append("\n- 未覆盖域：无")
    return "\n".join(lines)
