"""Issue #6882：PR 增量门禁——映射表与回落标注的守卫用例。

覆盖 Spec 增量增补（评论 id=210334823）的核对表关键分支：
- 始终必跑集不受域收敛影响（D6①：守卫面不收窄）；
- 变更路径→业务域映射；
- 无映射回落安全子集且显式标注「未覆盖域，存在漏检可能」（D6②，禁止静默通过）；
- 三类归因（新增失败 / 基线既有失败 / 资源不足 rc=2、oom-kill）。
"""
from __future__ import annotations

from src.domains.runtime.engine.incremental_gate import (
    ALWAYS_GUARD_PYTEST_TARGETS,
    attribute_failures,
    build_gate_commands,
    classify_exit,
    plan_gate,
    render_conclusion,
    UNCOVERED_ANNOTATION,
)

ALWAYS_SET = {
    "tests/arch",
    "tests/contracts",
    "tests/architecture",
    "tests/engine_contract",
    "tests/sandbox_contract",
    "tests/scripts",
    "tests/test_import_symbol_integrity.py",
    "tests/test_no_conflict_markers.py",
    "tests/test_issue_2085_contract_guard_alert.py",
}


def _guards(plan) -> set[str]:
    return set(plan.guard_pytest_targets)


def test_always_guard_set_matches_checklist():
    """D6①：守卫集与核对表逐项一致——增量入口不降低约束面。"""
    assert _guards(plan_gate([])) == ALWAYS_SET
    assert _guards(plan_gate(["src/kernel/foo.py"])) == ALWAYS_SET


def test_always_guard_set_covers_non_seven_domain_dirs():
    """DOMAINS=arch contracts kernel insight api mgmt runtime 不是全覆盖依据：
    architecture/engine_contract/sandbox_contract/scripts 与根级守卫必须进始终必跑集。"""
    for target in ("tests/architecture", "tests/engine_contract",
                   "tests/sandbox_contract", "tests/scripts"):
        assert target in ALWAYS_SET
    for guard in ("tests/test_import_symbol_integrity.py",
                  "tests/test_no_conflict_markers.py",
                  "tests/test_issue_2085_contract_guard_alert.py"):
        assert guard in ALWAYS_SET


def test_lint_always_runs_regardless_of_domain_convergence():
    for changed in ([], ["src/kernel/foo.py"], ["docs/README.md"]):
        commands = build_gate_commands(plan_gate(changed))
        assert commands[0] == "make lint"


def test_src_prefix_maps_to_business_domain():
    cases = {
        "src/kernel/lock.py": "tests/kernel",
        "src/domains/mgmt/auth.py": "tests/mgmt",
        "src/domains/runtime/engine/agent.py": "tests/runtime",
        "src/domains/insight/metrics.py": "tests/insight",
        "src/api/routes.py": "tests/api",
    }
    for path, domain in cases.items():
        plan = plan_gate([path])
        assert plan.business_domains == [domain], path
        assert plan.uncovered_paths == []
        assert UNCOVERED_ANNOTATION not in plan.annotations


def test_contracts_domain_maps_to_guard_overlap_not_uncovered():
    plan = plan_gate(["src/domains/contracts/deprecation.py"])
    assert plan.uncovered_paths == []
    assert plan.business_domains == []


def test_tests_dir_maps_to_same_domain():
    for domain in ("kernel", "mgmt", "runtime", "insight", "api", "deploy"):
        plan = plan_gate([f"tests/{domain}/test_x.py"])
        assert plan.business_domains == [f"tests/{domain}"]


def test_build_and_tooling_changes_map_to_scripts_guard_not_uncovered():
    for path in ("Makefile", "scripts/check_f811.py", "pyproject.toml", "pytest.ini"):
        plan = plan_gate([path])
        assert plan.uncovered_paths == []
        assert plan.business_domains == []


def test_deploy_changes_trigger_deploy_domain_and_preflight():
    plan = plan_gate(["deploy/nginx-grape.conf"])
    assert plan.business_domains == ["tests/deploy"]
    assert "tests/contracts/test_deploy_contract.py" in plan.guard_pytest_targets
    assert plan.run_deploy_preflight is True


def test_js_changes_trigger_test_js():
    for path in ("tests/js/test_x.js", "tests/api/js/test_chat.js"):
        assert plan_gate([path]).run_test_js is True
    assert plan_gate(["src/kernel/foo.py"]).run_test_js is False


def test_api_static_asset_triggers_test_js():
    assert plan_gate(["src/api/static/app.js"]).run_test_js is True


def test_unmapped_path_falls_back_to_safe_subset_with_annotation():
    for path in ("docs/README.md", "configs/default-scene.json", "unknown/file.bin"):
        plan = plan_gate([path])
        assert plan.business_domains == []
        assert plan.uncovered_paths == [path]
        assert _guards(plan) == ALWAYS_SET
        assert UNCOVERED_ANNOTATION in plan.annotations
        assert "未覆盖域" in UNCOVERED_ANNOTATION


def test_unmapped_path_full_business_fallback_option():
    plan = plan_gate(["docs/README.md"], full_business_fallback=True)
    assert "tests/kernel" in plan.business_domains
    assert "tests/mgmt" in plan.business_domains
    assert plan.uncovered_paths == ["docs/README.md"]


def test_mixed_changes_domain_convergence_keeps_guards():
    plan = plan_gate(["src/kernel/lock.py", "src/domains/insight/obs.py", "docs/x.md"])
    assert plan.business_domains == ["tests/kernel", "tests/insight"]
    assert _guards(plan) == ALWAYS_SET
    assert UNCOVERED_ANNOTATION in plan.annotations


def test_render_conclusion_lists_guard_set_and_mapping():
    plan = plan_gate(["src/kernel/lock.py", "docs/x.md"])
    text = render_conclusion(plan, {}, {})
    assert "make lint" in text
    assert "tests/kernel" in text
    assert UNCOVERED_ANNOTATION in text


def test_classify_exit_resource_insufficiency():
    assert classify_exit(0) == "pass"
    assert classify_exit(1) == "fail"
    assert classify_exit(2) == "resource"          # pytest rc=2（内部/收集错误）
    assert classify_exit(-9) == "resource"          # oom-kill（SIGKILL）
    assert classify_exit(-137) == "resource"       # 128+9
    assert classify_exit(-11) == "fail"


def test_attribute_failures_three_classes():
    baseline = {"tests/kernel/test_a.py::test_a", "tests/kernel/test_b.py::test_b"}
    failures = {
        "tests/kernel/test_a.py::test_a",
        "tests/kernel/test_new.py::test_new",
    }
    result = attribute_failures(failures, baseline)
    assert result["baseline_existing"] == ["tests/kernel/test_a.py::test_a"]
    assert result["new"] == ["tests/kernel/test_new.py::test_new"]
    assert result["resource_batches"] == []
