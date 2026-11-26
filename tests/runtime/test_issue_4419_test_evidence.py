"""Issue #4419：PR / QA 测试统计从同一证据生成（回归测试）。

覆盖验收：
- 案例统一 21 / 9 / 12；
- 2 个 checkout 回归是新增 12 的子集，不二次相加；
- 方法数与参数组合数分列；
- PR 与 QA 共用同一证据，差异给出提示；
- 无可靠基线时输出「无法确认新增数」，不生成推测数字。
"""
import json
import os
import subprocess
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.engine.test_evidence import (  # noqa: E402
    BASELINE_CONFIRMED,
    BASELINE_UNCONFIRMED,
    build_evidence,
    diff_evidence,
    merge_report_section,
    parse_evidence,
    parse_test_ids,
    record_from_dict,
    render_report_section,
    render_summary,
)

_EXISTING = [
    "tests/test_order.py::OrderTests::test_create",
    "tests/test_order.py::OrderTests::test_cancel",
    "tests/test_order.py::OrderTests::test_query",
    "tests/test_order.py::OrderTests::test_refund",
    "tests/test_order.py::OrderTests::test_status",
    "tests/test_cli.py::CliTests::test_help",
    "tests/test_cli.py::CliTests::test_version",
    "tests/test_cli.py::CliTests::test_config",
    "tests/test_cli.py::CliTests::test_dispatch",
]


def _added_order_cli():
    return [
        f"tests/test_order.py::OrderTests::test_new_order_{i}" for i in range(6)
    ] + [
        f"tests/test_cli.py::CliTests::test_new_cli_{i}" for i in range(4)
    ]


def _added_checkout():
    return [
        "tests/test_checkout.py::CheckoutRegression::test_checkout_order",
        "tests/test_checkout.py::CheckoutRegression::test_checkout_cli",
    ]


_CATEGORY_RULES = [
    {"name": "checkout 回归", "pattern": "checkout"},
    {"name": "订单 / CLI", "pattern": "order|cli"},
]


def _case_discovery():
    return "\n".join(_EXISTING + _added_order_cli() + _added_checkout()) + "\n"


def _case_baseline():
    return "\n".join(_EXISTING) + "\n"


def test_acceptance_case_is_21_9_12():
    record = build_evidence(
        _case_discovery(),
        baseline=_case_baseline(),
        commit_sha="abc123",
        execution_log="https://ci.example/run/1",
        category_rules=_CATEGORY_RULES,
    )
    assert record.baseline_status == BASELINE_CONFIRMED
    assert record.total == 21
    assert record.method_count == 21
    assert record.existing == 9
    assert record.added == 12
    assert record.total == record.existing + record.added


def test_checkout_regression_is_subset_of_added_not_double_counted():
    record = build_evidence(
        _case_discovery(),
        baseline=_case_baseline(),
        commit_sha="abc123",
        execution_log="log",
        category_rules=_CATEGORY_RULES,
    )
    cats = {c.name: c for c in record.categories}
    assert cats["checkout 回归"].count == 2
    assert cats["订单 / CLI"].count == 10
    # 子集之和 = 新增数，但仍是新增数的子集，不能二次相加成 24
    assert sum(c.count for c in record.categories) == record.added == 12
    assert all(c.subset_of == "added" for c in record.categories)

    text = render_summary(record, audience="pr")
    assert "新增方法: 12" in text
    assert "checkout 回归: 2" in text
    assert "不二次相加" in text
    assert "14" not in text


def test_method_and_param_combo_are_separated():
    discovery = "\n".join([
        "tests/test_x.py::TestX::test_a",
        "tests/test_x.py::TestX::test_b[1]",
        "tests/test_x.py::TestX::test_b[2]",
        "tests/test_x.py::TestX::test_b[3]",
    ])
    baseline = "tests/test_x.py::TestX::test_a\n"
    record = build_evidence(discovery, baseline=baseline, source="pytest")
    assert record.method_count == 2
    assert record.param_combo_count == 3
    assert record.case_count == 4
    assert record.existing == 1
    assert record.added == 1

    text = render_summary(record, audience="qa")
    assert "测试方法总数: 2" in text
    assert "参数组合: 3" in text
    assert "不并入方法数" in text


def test_missing_baseline_marks_unconfirmed_without_guessing():
    record = build_evidence(_case_discovery(), baseline=None, commit_sha="sha")
    assert record.baseline_status == BASELINE_UNCONFIRMED
    assert record.existing is None
    assert record.added is None
    assert record.total == 21

    text = render_summary(record)
    assert "无法确认新增数" in text
    assert "不生成推测数字" in text
    assert "新增方法:" not in text


def test_pr_and_qa_share_record_and_render_same_stats():
    record = build_evidence(
        _case_discovery(), baseline=_case_baseline(),
        commit_sha="abc123", execution_log="log", category_rules=_CATEGORY_RULES)
    pr_text = render_summary(record, audience="pr")
    qa_text = render_summary(record, audience="qa")
    # 除标题标签外，统计正文完全一致
    pr_body = "\n".join(pr_text.splitlines()[1:])
    qa_body = "\n".join(qa_text.splitlines()[1:])
    assert pr_body == qa_body
    assert diff_evidence(record, record) == []


def test_diff_detects_discrepancy_and_renders_notice():
    pr = build_evidence(
        _case_discovery(), baseline=_case_baseline(), commit_sha="abc123",
        execution_log="log", category_rules=_CATEGORY_RULES)
    # QA 少了 2 个方法（模拟把 checkout 回归二次相加 / 统计口径漂移）
    qa_discovery = "\n".join([x for x in (_EXISTING + _added_order_cli())])
    qa = build_evidence(
        qa_discovery, baseline=_case_baseline(), commit_sha="abc123",
        execution_log="log", category_rules=_CATEGORY_RULES)
    diffs = diff_evidence(pr, qa)
    assert any("新增方法数" in d for d in diffs)
    assert diff_evidence(pr, qa)

    text = render_summary(pr, counterpart=qa)
    assert "一致性差异" in text
    assert "新增方法数不一致" in text


def test_diff_detects_commit_and_log_binding_mismatch():
    pr = build_evidence(_case_discovery(), baseline=_case_baseline(),
                        commit_sha="aaa", execution_log="log-a")
    qa = build_evidence(_case_discovery(), baseline=_case_baseline(),
                        commit_sha="bbb", execution_log="log-b")
    diffs = diff_evidence(pr, qa)
    assert any("提交 SHA" in d for d in diffs)
    assert any("执行日志" in d for d in diffs)


def test_parse_unittest_verbose_output():
    text = "\n".join([
        "test_create (tests.test_order.OrderTests.test_create) ... ok",
        "test_cancel (tests.test_order.OrderTests) ... ok",
        "test_help (tests.test_cli.CliTests.test_help) ... skipped 'no cli'",
        "Ran 3 tests in 0.012s",
        "OK",
    ])
    ids = parse_test_ids(text, source="unittest")
    assert ids == [
        "tests.test_order.OrderTests.test_create",
        "tests.test_order.OrderTests.test_cancel",
        "tests.test_cli.CliTests.test_help",
    ]


def test_parse_pytest_collect_and_verbose_output():
    text = "\n".join([
        "tests/test_a.py::test_one",
        "tests/test_a.py::TestB::test_two[1]",
        "tests/test_a.py::TestB::test_two[2] PASSED [100%]",
        "2 tests collected in 0.01s",
    ])
    ids = parse_test_ids(text, source="pytest")
    assert ids == [
        "tests/test_a.py::test_one",
        "tests/test_a.py::TestB::test_two[1]",
        "tests/test_a.py::TestB::test_two[2]",
    ]


def test_record_json_round_trip():
    record = build_evidence(
        _case_discovery(), baseline=_case_baseline(),
        commit_sha="sha", execution_log="log", category_rules=_CATEGORY_RULES)
    restored = record_from_dict(json.loads(json.dumps(record.to_dict())))
    assert restored.total == record.total
    assert restored.existing == record.existing
    assert restored.added == record.added
    assert [(c.name, c.count) for c in restored.categories] == \
        [(c.name, c.count) for c in record.categories]
    assert diff_evidence(record, restored) == []


def test_cli_collect_render_and_check(tmp_path):
    script = os.path.join(ROOT, "scripts", "test_evidence.py")
    discovery = tmp_path / "discovery.txt"
    baseline = tmp_path / "baseline.txt"
    evidence = tmp_path / "evidence.json"
    discovery.write_text(_case_discovery(), encoding="utf-8")
    baseline.write_text(_case_baseline(), encoding="utf-8")

    collect = subprocess.run(
        [sys.executable, script, "collect", "--discovery", str(discovery),
         "--baseline", str(baseline), "--commit", "sha", "--log", "log",
         "--category", "checkout 回归=checkout", "--category", "订单 / CLI=order|cli",
         "--out", str(evidence)],
        capture_output=True, text=True,
    )
    assert collect.returncode == 0, collect.stderr
    data = json.loads(evidence.read_text(encoding="utf-8"))
    assert (data["total"], data["existing"], data["added"]) == (21, 9, 12)

    render = subprocess.run(
        [sys.executable, script, "render", "--evidence", str(evidence),
         "--audience", "pr"],
        capture_output=True, text=True,
    )
    assert render.returncode == 0, render.stderr
    assert "新增方法: 12" in render.stdout

    check = subprocess.run(
        [sys.executable, script, "check", "--pr", str(evidence), "--qa", str(evidence)],
        capture_output=True, text=True,
    )
    assert check.returncode == 0
    assert "一致" in check.stdout

def test_category_classification_is_rule_order_independent():
    """规则乱序（order|cli 排在 checkout 之前）不得改变归类与计数。"""
    records = []
    for rules in (_CATEGORY_RULES, list(reversed(_CATEGORY_RULES))):
        record = build_evidence(
            _case_discovery(), baseline=_case_baseline(), commit_sha="abc123",
            execution_log="log", category_rules=rules)
        cats = {c.name: c.count for c in record.categories}
        assert cats["checkout 回归"] == 2
        assert cats["订单 / CLI"] == 10
        assert sum(cats.values()) == record.added == 12
        records.append(cats)
    assert records[0] == records[1]


def test_parse_evidence_accepts_dict_json_but_not_file_path(tmp_path):
    record = build_evidence(
        _case_discovery(), baseline=_case_baseline(), commit_sha="abc123",
        execution_log="log", category_rules=_CATEGORY_RULES)
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text(json.dumps(record.to_dict()), encoding="utf-8")

    assert parse_evidence(record.to_dict()).total == 21
    assert parse_evidence(json.dumps(record.to_dict())).added == 12
    # 报告链路只接受内存数据，不接受请求方提供的任意路径读取本地文件
    assert parse_evidence(str(evidence_path)) is None
    assert parse_evidence("not-json") is None


def test_merge_report_section_is_idempotent():
    record = build_evidence(
        _case_discovery(), baseline=_case_baseline(), commit_sha="abc123",
        execution_log="log", category_rules=_CATEGORY_RULES)
    section = render_report_section(record, audience="pr")
    once = merge_report_section("## 测试\n- 11 passed", section)
    twice = merge_report_section(once, section)
    assert once.count("## 测试证据（PR 描述）") == 1
    assert twice == once


def _evidence_dict():
    return build_evidence(
        _case_discovery(), baseline=_case_baseline(), commit_sha="abc123",
        execution_log="log", category_rules=_CATEGORY_RULES).to_dict()


def _stats_lines(text):
    keys = ("- 提交 SHA", "- 执行日志", "- 基线状态", "- 测试方法总数",
            "- 原有方法", "- 新增方法", "- 参数组合", "- 类别子集")
    return [line for line in text.splitlines() if line.startswith(keys)]


def test_create_pull_renders_pr_description_from_test_evidence():
    """PR 描述生成入口（create_pull）必须消费共享证据记录。"""
    from unittest.mock import patch as _patch
    from src.api import git_repo_api

    captured = {}

    def _fake_vcs_req(provider, method, url, token, body=None):
        captured["payload"] = body
        return {"number": 2275, "html_url": "https://example/2275"}

    with _patch.object(git_repo_api, "_vcs_req", _fake_vcs_req), \
            _patch.object(git_repo_api, "_repo_token", lambda *a, **k: "tok"), \
            _patch.object(git_repo_api, "_provider", "gitcode"):
        git_repo_api.create_pull(
            "grape-dev", "grape",
            git_repo_api.PRCreateBody(
                title="feat: #4419 test", head="feat/issue-4419", base="weekly-mys",
                body="## 概述\n\n手写测试段", test_evidence=_evidence_dict()),
            user={"id": 1, "username": "tester", "auth_type": "session_token"},
            p="gitcode")

    pr_body = captured["payload"]["body"]
    assert "## 测试证据（PR 描述）" in pr_body
    assert "测试方法总数: 21" in pr_body
    assert "原有方法: 9" in pr_body
    assert "新增方法: 12" in pr_body
    assert "checkout 回归: 2" in pr_body


def test_qa_report_comment_and_pr_description_share_same_stats():
    """PR 描述与 QA 报告（_post_result_to_pr）从同一证据渲染，统计一致。"""
    from unittest.mock import patch as _patch
    from src.domains.runtime.pipeline import event_pipeline as ep

    evidence = _evidence_dict()
    captured = {}

    class _FakeClient:
        owner = "grape-dev"
        repo = "grape"
        _project_path = "grape-dev/grape"

        def _platform_card(self):
            return None

        def _request(self, method, path, body=None):
            captured["body"] = body
            return {"id": 1}

    result_text = json.dumps({
        "conclusion": "审查通过，建议合入",
        "test_evidence": evidence,
    }, ensure_ascii=False)

    with _patch("src.domains.runtime.vcs.api_client.create_client",
                return_value=_FakeClient()), \
            _patch("src.kernel.token_service.get_bot_identity_token",
                   return_value=""), \
            _patch("src.domains.runtime.pipeline.event_pipeline._ledger_record_comment"):
        ep._post_result_to_pr("grape-dev/grape", "2275", result_text, "tok", "qa",
                              repo_key="gitcode:grape-dev/grape", agent_result=False)

    qa_comment = captured["body"]["body"]
    assert "## 测试证据（QA 报告）" in qa_comment
    assert "新增方法: 12" in qa_comment

    pr_section = render_report_section(evidence, audience="pr")
    qa_section = render_report_section(evidence, audience="qa")
    pr_lines = _stats_lines(pr_section)
    assert pr_lines == _stats_lines(qa_section)
    assert pr_lines == _stats_lines(qa_comment)


def test_evidence_only_output_passes_parse_gate():
    """#4419 验收真缺陷回归：仅带 test_evidence 的产出块此前被
    parse_agent_output_json 的 _KNOWN_OUTPUT_FIELDS gate 静默丢弃（返回 None），
    QA/PR 回帖不渲染且无提示。修复后 gate 认识 test_evidence。"""
    from src.domains.runtime.event_store import parse_agent_output_json

    ev = {"test_evidence": {"total": 12, "passed": 9, "failed": 3, "new": 2}}
    text = "```json\n" + json.dumps(ev, ensure_ascii=False) + "\n```"
    parsed = parse_agent_output_json(text)
    assert isinstance(parsed, dict) and parsed.get("test_evidence") == ev["test_evidence"]
