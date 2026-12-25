
import pytest


def _classify(text: str) -> str:
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    return classify_qa_conclusion("completed", text)


@pytest.mark.parametrize("text", [
    "审查结论：通过；发现问题 0 项（Critical/Required）",
    "0 项（Critical）",
    "0 项（Required）",
    "0 items (Critical/Required)",
    "0 item (Critical)",
    "0 项（Critical，Required）",
])
def test_explicit_zero_bracket_axis_is_pass(text):
    assert _classify(text) == "pass"


@pytest.mark.parametrize("text", [
    "发现问题 2 项（Critical/Required）",
    "1 项（Critical）",
    "1 item (Required)",
])
def test_positive_bracket_count_is_fail(text):
    assert _classify(text) == "fail"


def test_zero_bracket_does_not_swallow_other_failure():
    assert _classify("0 项（Critical），但测试失败") == "fail"
    assert _classify("0 项（Required），存在阻塞问题") == "fail"


@pytest.mark.parametrize("text", [
    "Spec 0 项（Critical），失败",
    "Standards 0 项（Critical），失败",
    "规范 0 项（Critical），失败",
    "需求 0 项（Required），失败",
])
def test_axis_prefixed_zero_bracket_does_not_swallow_failure(text):
    assert _classify(text) == "fail"


def test_zero_bracket_summary_verdict_is_pass():
    from src.domains.runtime.qa_gate import _classify_qa_text
    assert _classify_qa_text("发现问题 0 项（Critical/Required）") == "pass"


@pytest.mark.parametrize("text", [
    "0 项（Critical），需修复 1 项",
    "0 项（Critical），无违规，需修复 1 项。审查通过。",
    "发现 0 项（Critical），存在违规",
    "0 项（Critical），未达到 100% 通过率",
    "0 项（Critical），部分用例通过",
    "0 items (Critical), failure detected",
    "0 项（Required），缺陷 2 项",
])
def test_zero_bracket_with_residual_hard_fail_is_fail(text):
    assert _classify(text) == "fail"


@pytest.mark.parametrize("text", [
    "2 items (Optional). 结论：通过",
    "1 item (Minor). 结论：通过",
    "3 items (Optional/Minor). 结论：通过",
    "2 项（Optional），结论：通过",
])
def test_bracket_optional_minor_is_suggestion_pass(text):
    assert _classify(text) == "pass"


@pytest.mark.parametrize("text", [
    "2 items (Optional). 存在违规",
    "1 item (Minor), 需修复",
])
def test_bracket_optional_minor_with_hard_fail_is_fail(text):
    assert _classify(text) == "fail"


def test_long_commit_subject_closed_bridge_is_pass():
    text = (
        "结论：通过。已由 commit 5dd7cdd9e1"
        "（fix: #6692 name and register linked-worktrees reason truncation bound）"
        "修复 3 项 Required。"
    )
    assert _classify(text) == "pass"


@pytest.mark.parametrize("text", [
    "0 项（Critical），无违规，需修复 2 项",
    "0 项（Critical），无违规，需修复 2 项。审查通过。",
    "0 项（Critical），no issues, 2 fixes remaining",
    "0 项（Critical），无违规，remaining 2 fixes",
    "0 项（Critical）需修复 2 项",
    "0 项（Required）需要修复 1 个",
    "0 项（Critical）待修复 3 条",
    "0 项（Critical）需修复 2 items",
    "0 项（Required）需要修复 1 fix",
    "0 项（Critical）待修复 3 issues",
    "0 项（Critical）需修复：2 项",
    "0 项（Critical）需修复: 2 项",
    "0 项（Critical）需修复:2项",
    "0 项（Required）需要修复：1 个",
])
def test_zero_bracket_negation_does_not_swallow_quantified_fix(text):
    assert _classify(text) == "fail"


@pytest.mark.parametrize("text", [
    "0 项（Critical），未闭环 2 项",
    "0 项（Critical），修复未完成",
    "0 项（Critical），2 项未修复",
    "0 项（Critical），未处理 2 项",
])
def test_zero_bracket_unresolved_residual_is_fail(text):
    assert _classify(text) == "fail"


@pytest.mark.parametrize("text", [
    "0 项（Critical），无未修复",
    "0 项（Critical），无未闭环项",
    "0 项（Critical），需修复 0 项。审查通过。",
])
def test_zero_bracket_zero_residual_is_pass(text):
    assert _classify(text) == "pass"


@pytest.mark.parametrize("text", [
    "Spec: 0 项需修复；结论：通过",
    "Spec 0 项需要修复；结论：通过",
    "Spec 0 项待修复；结论：通过",
    "0 项（Critical）需修复；结论：通过",
])
def test_zero_item_own_fix_verb_is_pass(text):
    assert _classify(text) == "pass"


@pytest.mark.parametrize("text", [
    "0 项（Critical），2 remaining fixes",
    "0 项（Critical），no issues, 2 left items",
])
def test_zero_bracket_english_n_remaining_fix_is_fail(text):
    assert _classify(text) == "fail"
