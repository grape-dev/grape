"""Issue #6882：PR 增量门禁——映射表与回落标注的守卫用例。

覆盖 Spec 增量增补（评论 id=210334823）的核对表关键分支：
- 始终必跑集不受域收敛影响（D6①：守卫面不收窄）；
- 变更路径→业务域映射；
- 无映射回落安全子集且显式标注「未覆盖域，存在漏检可能」（D6②，禁止静默通过）；
- 三类归因（新增失败 / 基线既有失败 / 资源不足 rc=2、oom-kill）；
- CLI 执行层（main 退出码 / 预算参数 / 归因可追溯，验收 3、4）。

ALWAYS_SET 用字面清单对照模块常量——字面即守卫点：模块常量被改动而核对表
未跟随时，此处必须变红。
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from src.domains.runtime.engine.incremental_gate import (
    ALWAYS_GUARD_PYTEST_TARGETS,
    attribute_failures,
    build_gate_commands,
    classify_exit,
    plan_gate,
    render_conclusion,
    to_test_evidence,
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
    assert classify_exit(2) == "resource"          # pytest 批 rc=2（内部/收集错误）
    assert classify_exit(-9) == "resource"          # oom-kill（SIGKILL）
    assert classify_exit(-137) == "resource"       # 128+9 负值面
    assert classify_exit(137) == "resource"        # shell=True 实际返回的 128+9
    assert classify_exit(-11) == "fail"


def test_classify_exit_make_rc2_is_failure_not_resource():
    """make 出错退出码恰为 2：lint 守卫失败必须归失败（退出码 1），不得掩盖成
    资源不足（退出码 3）——QA Standards-1 回归守卫。"""
    assert classify_exit(2, batch_kind="lint") == "fail"
    assert classify_exit(1, batch_kind="lint") == "fail"
    assert classify_exit(137, batch_kind="lint") == "resource"


def test_build_commands_use_interpreter_pytest_convention():
    """pytest 走当前解释器 -m pytest（与 Makefile $(TEST_PYTHON) 同约定），不依赖裸 pytest。"""
    commands = build_gate_commands(plan_gate(["src/kernel/foo.py"]))
    pytest_cmds = [c for c in commands if "pytest" in c]
    assert pytest_cmds
    assert all("-m pytest" in c for c in pytest_cmds)
    assert not any(c.startswith("pytest ") for c in commands)


def test_guard_test_paths_change_not_uncovered():
    """tests/arch|scripts 等守卫目录/根级守卫文件自身变更 → 守卫集已含，不得误标 uncovered。"""
    for path in ("tests/arch/test_x.py", "tests/scripts/test_y.py",
                 "tests/architecture/conftest.py",
                 "tests/test_import_symbol_integrity.py",
                 "tests/test_no_conflict_markers.py"):
        plan = plan_gate([path])
        assert plan.uncovered_paths == [], path
        assert plan.business_domains == [], path
        assert plan.coverage_map[path] == "守卫集（始终必跑）"


def test_to_test_evidence_record_compat():
    """归因 → TestEvidenceRecord 兼容 dict（评审侧 merge_report_section 渲染 seam）。"""
    plan = plan_gate(["src/kernel/lock.py"])
    attribution = attribute_failures(
        {"tests/kernel/test_new.py::test_new[param]"}, {"tests/kernel/test_old.py::test_old"})
    batches = {"resource_pending": [("pytest tests/mgmt", ["pytest tests/api"])]}
    evidence = to_test_evidence(plan, attribution, batches,
                                commit_sha="abc1234", baseline_confirmed=True)
    assert evidence["commit_sha"] == "abc1234"
    assert evidence["baseline_status"] == "confirmed"
    assert evidence["source"] == "incremental_gate"
    assert evidence["added"] == 1
    assert evidence["existing"] == 0
    assert evidence["param_combo_count"] == 1
    names = {c["name"]: c for c in evidence["categories"]}
    assert names["新增失败"]["method_ids"] == ["tests/kernel/test_new.py::test_new[param]"]
    assert names["资源不足批次"]["method_ids"] == ["pytest tests/mgmt"]
    assert "make lint" in evidence["execution_log"]


# ---- CLI 执行层（验收 3：预算参数生效；验收 4：归因可追溯 / 退出码） ----

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pr_incremental_gate.py"
_spec = importlib.util.spec_from_file_location("pr_incremental_gate", _SCRIPT)
gate_cli = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(gate_cli)


def _files_arg(tmp_path, paths):
    files = tmp_path / "changed.txt"
    files.write_text("\n".join(paths), encoding="utf-8")
    return str(files)


def _fake_batches(calls, results):
    """results: {命令子串: (rc, log)}；未命中默认 (0, '')。按序记录调用参数。"""
    def fake(command, timeout, mem_limit_mb):
        calls.append((command, timeout, mem_limit_mb))
        for needle, (rc, log) in results.items():
            if needle in command:
                return rc, log
        return 0, ""
    return fake


def test_cli_lint_rc2_exits_new_failure_not_resource(tmp_path, monkeypatch):
    """lint 批 make rc=2 → 新增失败 → 退出码 1（不得归资源不足退 3）。"""
    calls = []
    monkeypatch.setattr(gate_cli, "_run_batch",
                        _fake_batches(calls, {"make lint": (2, "make: *** Error 2")}))
    out = tmp_path / "result.json"
    rc = gate_cli.main(["--files-from", _files_arg(tmp_path, ["src/kernel/x.py"]),
                        "--json-out", str(out)])
    assert rc == gate_cli.EXIT_NEW_FAILURE
    data = json.loads(out.read_text(encoding="utf-8"))
    assert any("make lint:rc=2" in f for f in data["attribution"]["new"])


def test_cli_oom_kill_137_exits_resource(tmp_path, monkeypatch):
    """pytest 批被 SIGKILL（shell 返回 137）→ 资源不足 → 退出码 3。"""
    calls = []
    monkeypatch.setattr(gate_cli, "_run_batch",
                        _fake_batches(calls, {"-m pytest": (137, "Killed")}))
    rc = gate_cli.main(["--files-from", _files_arg(tmp_path, ["src/kernel/x.py"])])
    assert rc == gate_cli.EXIT_RESOURCE


def test_cli_budget_params_reach_runner_and_timeout_total(tmp_path, monkeypatch):
    """验收 3：--timeout-domain / --mem-limit-mb 传入批执行；总预算耗尽只登记一次
    resource（pending 清单含全部未执行批，无逐批重复登记）。"""
    calls = []
    monkeypatch.setattr(gate_cli, "_run_batch", _fake_batches(calls, {}))
    rc = gate_cli.main(["--files-from", _files_arg(tmp_path, ["src/kernel/x.py"]),
                        "--timeout-total", "0", "--timeout-domain", "30",
                        "--mem-limit-mb", "512", "--json-out", str(tmp_path / "r.json")])
    assert rc == gate_cli.EXIT_RESOURCE
    lint_call = calls[0]
    assert lint_call[1] == 30 and lint_call[2] == 512
    data = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    pending = data["resource_pending"]
    batches_registered = [p["batch"] for p in pending]
    assert len(batches_registered) == len(set(batches_registered))  # 无重复登记
    executed_after = set(data["executed"])
    assert all(p["batch"] not in executed_after for p in pending)


def test_cli_pass_and_traceable_attribution(tmp_path, monkeypatch):
    """验收 4：全通过 → 0；失败用例 id 端到端可追溯（attribution/json）。"""
    calls = []
    log = "FAILED tests/kernel/test_lock.py::test_lock - assert 0\n"
    monkeypatch.setattr(gate_cli, "_run_batch",
                        _fake_batches(calls, {"tests/kernel": (1, log)}))
    out = tmp_path / "r.json"
    rc = gate_cli.main(["--files-from", _files_arg(tmp_path, ["src/kernel/lock.py"]),
                        "--json-out", str(out)])
    assert rc == gate_cli.EXIT_NEW_FAILURE
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["attribution"]["new"] == ["tests/kernel/test_lock.py::test_lock"]
    assert data["test_evidence"]["added"] == 1
    assert data["test_evidence"]["categories"][0]["method_ids"] == \
        ["tests/kernel/test_lock.py::test_lock"]


def test_cli_unparsable_failure_batch_not_silently_passes(tmp_path, monkeypatch):
    """rc!=0 且日志无 FAILED 行 → 批级失败留痕，不得静默退出 0。"""
    calls = []
    monkeypatch.setattr(gate_cli, "_run_batch",
                        _fake_batches(calls, {"tests/kernel": (1, "boom")}))
    rc = gate_cli.main(["--files-from", _files_arg(tmp_path, ["src/kernel/lock.py"])])
    assert rc == gate_cli.EXIT_NEW_FAILURE


def test_cli_base_equals_head_rejected(tmp_path, capsys, monkeypatch):
    calls = []
    monkeypatch.setattr(gate_cli, "_run_batch", _fake_batches(calls, {}))
    try:
        gate_cli.main(["--base", "HEAD", "--head", "HEAD"])
        raised = False
    except SystemExit as exc:
        raised = exc.code != 0
    assert raised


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
