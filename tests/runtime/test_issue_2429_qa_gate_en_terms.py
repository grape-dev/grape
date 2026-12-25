
SEQ_71902 = (
    "复审通过，无 Critical/Required，PR #181 已自动合入 arch-weekly-11"
    "（merge sha 16ca6a73c）；上轮 2 条 Required 均已闭环，"
    "真跑 4 passed / 0 skipped，违规样本 2/2+2/2 会红。"
)


def _classify(text: str) -> str:
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    return classify_qa_conclusion("completed", text)


def test_seq_71902_is_pass():
    assert _classify(SEQ_71902) == "pass"


def test_closed_quantifier_context_is_pass():
    assert _classify("N 条 Required 均已闭环") == "pass"
    assert _classify("上轮 2 条 Critical 已全部修复") == "pass"
    assert _classify("本轮 1 项 Required 已处理") == "pass"
    assert _classify("Critical 1 项，Required 2 项，均已在上一轮闭环") == "pass"
    assert _classify("已修复 2 条 Critical") == "pass"


def test_negated_unresolved_is_not_fail():
    assert _classify("无未处理项，结论通过") == "pass"
    assert _classify("无未闭环项") != "fail"
    assert _classify("没有未修复的问题") != "fail"
    assert _classify("均已修复，无未修复") != "fail"


def test_negated_unresolved_with_en_noun_is_not_fail():
    assert _classify("无 Critical 未闭环") == "pass"
    assert _classify("无 Critical 未修复") == "pass"
    assert _classify("无任何 Critical 未闭环") == "pass"
    assert _classify("没有 Required 未处理") == "pass"
    assert _classify("未发现 Required 未修复") == "pass"
    assert _classify("无 Critical 未闭环项") == "pass"
    assert _classify("无 Critical，2 条 Required 未修复") == "fail"
    assert _classify("无未修复的问题，但有 1 条 Critical 未处理") == "fail"


def test_unresolved_quantifier_context_is_fail():
    assert _classify("上轮 2 条 Required 未修复") == "fail"
    assert _classify("有 1 条 Critical 未闭环") == "fail"
    assert _classify("复审通过，但仍有 1 条 Critical 未处理") == "fail"


def test_negation_at_all_positions_is_pass():
    assert _classify("无 Critical/Required") == "pass"
    assert _classify("无 Critical，也无 Required") == "pass"
    assert _classify("no Critical, no Required") == "pass"


def test_explicit_pass_does_not_hide_real_failure():
    assert _classify("Critical: 1 个未修复") == "fail"
    assert _classify("required fixes: 3") == "fail"
    assert _classify("复审通过，required fixes: 2") == "fail"
    assert _classify("Critical 1 项需修复，Required 2 项均已闭环") == "fail"
    assert _classify("已修复 2 条 Critical，但 3 条 Required 未修复") == "fail"


def test_numeric_zero_has_word_boundary():
    assert _classify("20 failures") == "fail"
    assert _classify("10 problems") != "pass"
    assert _classify("10 critical issues remain") == "fail"
    assert _classify("0 failures") == "pass"
    assert _classify("未通过 0 项") == "pass"



def test_in_progress_is_not_closed():
    assert _classify("Critical 2 项，均已在修复中") == "fail"
    assert _classify("Required 1 项已在处理中") == "fail"
    assert _classify("Critical 1 项，Required 1 项，两项均已在整改中") == "fail"


def test_partial_fix_is_not_closed():
    assert _classify("Required 2 项，已修复 1 项") == "fail"
    assert _classify("Critical 3 项，已修复 2 项") == "fail"
    assert _classify("Critical 2 项，已修复 2 项") == "pass"


def test_partial_scope_marker_blocks_shared_exemption():
    assert _classify("Critical 1 项，Required 2 项，只有后者已闭环") == "fail"
    assert _classify("Critical 1 项，Required 2 项，其中 1 条 Critical 已闭环") == "fail"
    assert _classify("Critical 1 项，Required 2 项，均已闭环") == "pass"


def test_zero_residue_variants_are_not_fail():
    assert _classify("未修复 0 项") == "pass"
    assert _classify("0 项未修复") == "pass"
    assert _classify("尚未修复：0 项") == "pass"
    assert _classify("未处理 0 项，结论通过") == "pass"
    assert _classify("0 条 Required 未闭环") == "pass"
    assert _classify("0 条 Critical 未修复，结论通过") == "pass"


def test_in_progress_without_quantity_is_not_closed():
    assert _classify("Required 多项已在修复中") == "fail"
    assert _classify("上轮 Required 均已在处理中") == "fail"
    assert _classify("Critical 已在修复阶段") == "fail"
    assert _classify("Required 若干已在修复中") == "fail"


def test_closed_without_progress_tail_still_passes():
    assert _classify("Critical 多项已闭环") == "pass"
    assert _classify("上轮 Required 均已在上一轮闭环") == "pass"
    assert _classify("N 条 Required 均已闭环") == "pass"


def test_unresolved_items_still_fail_after_reconciliation():
    assert _classify("Critical 2 项未修复") == "fail"
    assert _classify("有 1 条 Critical 未闭环，另有 2 条 Required 待修复") == "fail"
    assert _classify("20 failures / 20 条阻塞") == "fail"


def test_gate_prefers_explicit_issue_chain(monkeypatch):
    from src.domains.runtime import qa_gate
    from src.api import git_repo_api

    captured = {}

    def _fake_collect(repo_key, nums):
        captured["nums"] = list(nums)
        return {"failures": [], "policy_blocks": []}

    monkeypatch.setattr(qa_gate, "collect_qa_gate_blockers", _fake_collect)
    detail = {
        "number": 183,
        "body": "口径同 Issue #214 + PR #178，本 PR 不实现 #214。",
        "issues": [{"number": 1739}],
    }
    git_repo_api._pre_merge_qa_gate(
        "grape-dev", "grape-test", 183, "gitcode", "tok", "gitcode:grape-dev/grape-test",
        pr_detail=detail, detail_loaded=True)
    assert captured["nums"] == [1739]
