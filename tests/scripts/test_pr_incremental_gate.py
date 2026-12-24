"""Issue #6882：PR 增量门禁——映射表与回落标注的守卫用例。

覆盖 Spec 增量增补（评论 id=210334823）的核对表关键分支：
- 始终必跑集不受域收敛影响（D6①：守卫面不收窄）；
- 变更路径→业务域映射；
- 无映射回落安全子集且显式标注「未覆盖域，存在漏检可能」（D6②，禁止静默通过）；
- 三类归因（新增失败 / 基线既有失败 / 资源不足 rc=2、oom-kill）；
- CLI 执行层（main 退出码 / 预算参数 / 已完成与未执行清单 / 归因可追溯）。

等价性（D6③）：ALWAYS_SET 是与核对表逐项对照的字面清单；另有从 Makefile
真实入口（lint 目标引用的守卫用例、DOMAINS 变量、test-js glob）机械派生的
对照用例，入口新增守卫目录/域而未登记时即变红。
"""
from __future__ import annotations

import fnmatch
import importlib.util
import itertools
import json
import re
import subprocess
import sys
from pathlib import Path

from src.domains.runtime.engine import incremental_gate as gate_mod
from src.domains.runtime.engine.incremental_gate import (
    ALWAYS_GUARD_PYTEST_TARGETS,
    FULL_FALLBACK_ANNOTATION,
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

_MAKEFILE = Path(__file__).resolve().parents[2] / "Makefile"


def _makefile_text() -> str:
    return _MAKEFILE.read_text(encoding="utf-8")


def _recipe(text: str, target: str) -> str:
    """取 Makefile 目标的 recipe 行（tab 缩进的续行块）。"""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith(f"{target}:"):
            recipe: list[str] = []
            for follow in lines[index + 1:]:
                if not follow.startswith("\t"):
                    break
                recipe.append(follow)
            return "\n".join(recipe)
    raise AssertionError(f"Makefile 缺少目标 {target}")


def _makefile_var(text: str, name: str) -> list[str]:
    match = re.search(rf"^{name}\s*[?:+]?=\s*(.+)$", text, re.MULTILINE)
    assert match, f"Makefile 缺少变量 {name}"
    return match.group(1).split()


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
        plan = plan_gate([path])
        assert plan.run_test_js is True
        assert plan.coverage_map[path] == "test-js", path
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
    # 回退并不消灭 uncovered_paths，必须显式标注它已被全量业务覆盖（不得静默）
    assert FULL_FALLBACK_ANNOTATION in plan.annotations
    assert UNCOVERED_ANNOTATION not in plan.annotations
    assert FULL_FALLBACK_ANNOTATION in render_conclusion(plan, {}, {})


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
    """make 出错退出码恰为 2：lint / test-js / deploy-preflight 守卫失败必须归失败
    （退出码 1），不得掩盖成资源不足（退出码 3）——QA Standards-1 回归守卫。"""
    assert classify_exit(2, batch_kind="make") == "fail"
    assert classify_exit(1, batch_kind="make") == "fail"
    assert classify_exit(137, batch_kind="make") == "resource"
    assert classify_exit(2, batch_kind="lint") == "fail"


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


def test_non_guard_test_file_changes_run_themselves():
    """根级/非域目录的 test_*.py（make test 会跑、但无域映射）→ 自身即最小执行目标，
    不得只标注不执行。"""
    for path in ("tests/test_takeover_flow.py",
                 "tests/test_issue_1211_pr_pending_merge.py",
                 "tests/e2e/test_ui_smoke.py"):
        plan = plan_gate([path])
        assert plan.uncovered_paths == [], path
        assert plan.self_test_targets == [path], path
        assert plan.coverage_map[path] == "自身执行"
        assert any(path in cmd for cmd in build_gate_commands(plan)), path
        assert UNCOVERED_ANNOTATION not in plan.annotations


def test_shared_test_support_files_stay_annotated_uncovered():
    """conftest / fakes 等共享支撑文件影响面不可枚举，仍按安全子集回落并标注。"""
    for path in ("tests/conftest.py", "tests/mock_db.py", "tests/issue_3713_fakes.py"):
        plan = plan_gate([path])
        assert plan.uncovered_paths == [path], path
        assert plan.self_test_targets == []
        assert UNCOVERED_ANNOTATION in plan.annotations


def test_guard_set_derived_from_makefile_lint_targets():
    """D6③ 等价性：make lint 目标引用的守卫用例文件被修改时，增量入口必须覆盖
    （自身执行或域），不得落成未覆盖域。"""
    recipe = _recipe(_makefile_text(), "lint")
    referenced = set(re.findall(r"(tests/[A-Za-z0-9_./-]+\.py)", recipe))
    assert referenced, "make lint 未解析到任何 tests/ 目标，派生失效"
    for target in referenced:
        assert plan_gate([target]).uncovered_paths == [], target


def test_business_domains_derived_from_makefile_domains_variable():
    """D6③ 等价性：Makefile DOMAINS 的每一域都必须有增量映射路径（守卫集或
    src 前缀映射），否则该域业务用例永不被增量入口执行。"""
    domains = _makefile_var(_makefile_text(), "DOMAINS")
    assert domains, "Makefile 未解析到 DOMAINS，派生失效"
    guards = set(plan_gate([]).guard_pytest_targets)
    for domain in domains:
        if f"tests/{domain}" in guards:
            continue
        probe = {"api": "src/api/routes.py", "kernel": "src/kernel/lock.py"}.get(
            domain, f"src/domains/{domain}/probe.py")
        assert f"tests/{domain}" in plan_gate([probe]).business_domains, domain


def test_all_js_case_files_covered_by_test_js_globs():
    """D6③ 等价性：tests/ 下每个 JS 用例都必须被 make test-js 的 glob 遍历，
    否则该类变更触发 make test-js 却静默漏跑（QA Spec-高）。"""
    repo = Path(__file__).resolve().parents[2]
    case_files = sorted(p.relative_to(repo).as_posix()
                        for p in repo.glob("tests/**/test_*.js"))
    assert case_files, "未找到任何 JS 用例文件，派生失效"
    globs = re.findall(r"(tests/[A-Za-z0-9_/]+)/test_\*\.js",
                       _recipe(_makefile_text(), "test-js"))
    assert globs, "Makefile test-js 未解析到 glob，派生失效"
    for rel in case_files:
        assert any(fnmatch.fnmatch(rel, f"{g}/test_*.js") for g in globs), rel


def test_test_js_globs_are_all_triggered_by_gate():
    """反向派生：make test-js 遍历的每个目录，变更时增量入口都必须触发它。"""
    globs = re.findall(r"(tests/[A-Za-z0-9_/]+)/test_\*\.js",
                       _recipe(_makefile_text(), "test-js"))
    assert globs
    for glob_dir in globs:
        assert plan_gate([f"{glob_dir}/test_probe.js"]).run_test_js is True, glob_dir


def test_render_conclusion_lists_executed_and_pending_domains():
    """验收 3：预算耗尽时摘要同时输出「按域已完成」与「未执行」。"""
    plan = plan_gate(["src/kernel/lock.py"])
    batches = {"executed": ["make lint", '"/usr/bin/python3" -m pytest -q tests/arch'],
               "resource_pending": [("make lint", ['"/usr/bin/python3" -m pytest -q tests/kernel'])]}
    text = render_conclusion(plan, {}, batches)
    assert "已完成（2）" in text
    assert "make lint" in text
    assert "tests/kernel" in text
    assert "未执行" in text


def test_to_test_evidence_record_compat():
    """归因 → TestEvidenceRecord 兼容 dict（评审侧 merge_report_section 渲染 seam）。"""
    plan = plan_gate(["src/kernel/lock.py"])
    attribution = attribute_failures(
        {"tests/kernel/test_new.py::test_new[param]"}, {"tests/kernel/test_old.py::test_old"})
    batches = {"executed": ["make lint"],
               "resource_pending": [("pytest tests/mgmt", ["pytest tests/api"])]}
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
    # 资源不足是批级信号，不得以 subset_of=added 混进用例归因
    assert "资源不足批次" not in names
    assert evidence["resource_batches"] == ["pytest tests/mgmt"]
    assert "make lint" in evidence["execution_log"]


# ---- CLI 执行层（验收 3：预算参数生效；验收 4：归因可追溯 / 退出码） ----

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pr_incremental_gate.py"
_spec = importlib.util.spec_from_file_location("pr_incremental_gate", _SCRIPT)
gate_cli = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
# dataclass 解析字符串注解时要能从 sys.modules 取回本模块
sys.modules[_spec.name] = gate_cli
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


def test_cli_make_batch_rc2_is_new_failure(tmp_path, monkeypatch):
    """make 批（test-js / deploy-preflight）rc=2 同样是构建错误 → 新增失败退 1，
    不得归资源不足退 3。"""
    for trigger, path in (("make test-js", "tests/js/test_x.js"),
                          ("make deploy-preflight", "deploy/nginx-grape.conf")):
        calls = []
        monkeypatch.setattr(gate_cli, "_run_batch",
                            _fake_batches(calls, {trigger: (2, "make: *** Error 2")}))
        out = tmp_path / "r.json"
        rc = gate_cli.main(["--files-from", _files_arg(tmp_path, [path]),
                            "--json-out", str(out)])
        assert rc == gate_cli.EXIT_NEW_FAILURE, trigger
        data = json.loads(out.read_text(encoding="utf-8"))
        assert any(f"{trigger}:rc=2" in f for f in data["attribution"]["new"]), trigger


def test_cli_budget_params_reach_runner_and_total_budget_registered_once(tmp_path, monkeypatch):
    """验收 3：--timeout-domain / --mem-limit-mb 传入批执行；总预算耗尽只登记一次
    resource（其后全部未执行批在同一 pending 清单，无逐批重复登记）。"""
    calls = []
    monkeypatch.setattr(gate_cli, "_run_batch", _fake_batches(calls, {}))
    ticks = itertools.chain([0.0, 0.0, 10.0], itertools.repeat(10.0))
    monkeypatch.setattr(gate_cli.time, "monotonic", lambda: next(ticks))
    out = tmp_path / "r.json"
    rc = gate_cli.main(["--files-from", _files_arg(tmp_path, ["src/kernel/x.py"]),
                        "--timeout-total", "5", "--timeout-domain", "30",
                        "--mem-limit-mb", "512", "--json-out", str(out)])
    assert rc == gate_cli.EXIT_RESOURCE
    assert len(calls) == 1
    lint_call = calls[0]
    assert lint_call[1] == 30 and lint_call[2] == 512
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["executed"] == ["make lint"]
    pending = data["resource_pending"]
    assert len(pending) == 1                            # 只登记一次
    assert pending[0]["batch"] not in data["executed"]
    assert pending[0]["pending"]
    assert "已完成（1）" in data["summary"]              # 摘要含已完成清单
    assert "未执行" in data["summary"]


def test_cli_single_domain_timeout_recorded_as_executed(tmp_path, monkeypatch):
    """单域超时：该批计入已执行；未执行清单只含收敛时仍未执行的批——登记时刻的
    remaining 快照会随后续批执行而失真（QA 复审：同一批同时出现在已完成与
    未执行两侧，11 条重叠）。"""
    calls = []

    def fake(command, timeout, mem_limit_mb):
        calls.append(command)
        if command == "make lint":
            raise subprocess.TimeoutExpired(command, timeout)
        return 0, ""

    monkeypatch.setattr(gate_cli, "_run_batch", fake)
    out = tmp_path / "r.json"
    rc = gate_cli.main(["--files-from", _files_arg(tmp_path, ["src/kernel/x.py"]),
                        "--timeout-domain", "30", "--json-out", str(out)])
    assert rc == gate_cli.EXIT_RESOURCE
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["executed"][0] == "make lint"
    assert data["resource_pending"][0]["batch"] == "make lint"
    executed = set(data["executed"])
    for entry in data["resource_pending"]:
        assert not (set(entry["pending"]) & executed)
        assert entry["batch"] not in entry["pending"]
    batches_registered = [p["batch"] for p in data["resource_pending"]]
    assert len(batches_registered) == len(set(batches_registered))


def test_cli_timeout_pending_reflects_only_never_executed_batches(tmp_path, monkeypatch):
    """QA 复审复现路径：单域超时后循环继续，其余批照常执行并通过——未执行清单
    必须为空（登记时刻快照会把这批已执行命令错误地列为未执行）。"""
    calls = []

    def fake(command, timeout, mem_limit_mb):
        calls.append(command)
        if command == "make lint" or command.endswith(" tests/arch"):
            raise subprocess.TimeoutExpired(command, timeout)
        return 0, ""

    monkeypatch.setattr(gate_cli, "_run_batch", fake)
    out = tmp_path / "r.json"
    rc = gate_cli.main(["--files-from", _files_arg(tmp_path, ["src/kernel/x.py"]),
                        "--timeout-domain", "30", "--json-out", str(out)])
    assert rc == gate_cli.EXIT_RESOURCE
    data = json.loads(out.read_text(encoding="utf-8"))
    assert len(calls) == len(data["commands"])        # 循环未被中断，全部批照常尝试
    executed = set(data["executed"])
    assert len(executed) == len(data["commands"])     # 含超时批（已尝试，计入已执行）
    for entry in data["resource_pending"]:
        assert entry["pending"] == []                 # 不含任何实际执行过的命令
        assert not (set(entry["pending"]) & executed)
    assert "未执行" in data["summary"]


def test_cli_empty_changeset_rejected(tmp_path, monkeypatch):
    """空变更集（--files-from 为空 / base 解析到与 head 同树）→ 显式失败退出，
    不得只跑守卫集、无未覆盖标注、退 0（D6② 禁止的空 diff 静默通过；守卫
    不能只拦 --base == --head 字面值）。"""
    monkeypatch.setattr(gate_cli, "_run_batch", _fake_batches([], {}))
    empty_files = tmp_path / "empty.txt"
    empty_files.write_text("", encoding="utf-8")
    for argv in (["--files-from", str(empty_files)],
                 ["--files-from", _files_arg(tmp_path, [])],
                 ["--base", "HEAD", "--head", "HEAD"]):
        for extra in ([], ["--dry-run"]):
            try:
                gate_cli.main(argv + extra)
                raised = False
            except SystemExit as exc:
                raised = exc.code != 0
            assert raised, argv + extra


def test_makefile_test_incremental_uses_test_python():
    """test-incremental 与其余 pytest 入口同为 $(TEST_PYTHON) 约定（QA 复审：
    曾用 $(PYTHON) 与 Makefile 自身约定不一致）。"""
    recipe = _recipe(_makefile_text(), "test-incremental")
    assert "$(TEST_PYTHON)" in recipe
    assert "$(PYTHON) scripts/pr_incremental_gate" not in recipe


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


def test_attribute_failures_two_use_case_classes():
    """用例级归因只有两类；资源不足按批计，只存在于执行层 batches（单一来源）。"""
    baseline = {"tests/kernel/test_a.py::test_a", "tests/kernel/test_b.py::test_b"}
    failures = {
        "tests/kernel/test_a.py::test_a",
        "tests/kernel/test_new.py::test_new",
    }
    result = attribute_failures(failures, baseline)
    assert result["baseline_existing"] == ["tests/kernel/test_a.py::test_a"]
    assert result["new"] == ["tests/kernel/test_new.py::test_new"]
    assert set(result) == {"new", "baseline_existing"}
