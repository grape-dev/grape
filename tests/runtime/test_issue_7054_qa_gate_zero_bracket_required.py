"""Issue #7054：QA gate 将「0 项（Critical/Required）」误判为 fail 并拦截合入。

复现：seq=259873 的 QA 结论文本「审查结论：通过；发现问题 0 项（Critical/Required）」
被判 fail。根因是轴名被全角括号包裹，既有否定语境与项数汇总都识别不到，
括号内的 critical|required 残留为裸词命中英文失败词。

覆盖：
- 「0 项（Critical/Required）」等显式零项（全角/半角括号、中英文量词）判 pass；
- 「N 项（…）」N > 0 仍判 fail，只放行显式零项；
- 零项之外仍有失败语义时不得被吞成通过。
"""

import pytest


def _classify(text: str) -> str:
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    return classify_qa_conclusion("completed", text)


@pytest.mark.parametrize("text", [
    # seq=259873 原文形态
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
    """零项只是放行条件之一：同段仍有失败语义时不得放行。"""
    assert _classify("0 项（Critical），但测试失败") == "fail"
    assert _classify("0 项（Required），存在阻塞问题") == "fail"


@pytest.mark.parametrize("text", [
    "Spec 0 项（Critical），失败",
    "Standards 0 项（Critical），失败",
    "规范 0 项（Critical），失败",
    "需求 0 项（Required），失败",
])
def test_axis_prefixed_zero_bracket_does_not_swallow_failure(text):
    """轴名前缀的零项与括号计数区间重叠，剔除时不得吞掉段外失败语。"""
    assert _classify(text) == "fail"


def test_zero_bracket_summary_verdict_is_pass():
    from src.domains.runtime.qa_gate import _classify_qa_text
    assert _classify_qa_text("发现问题 0 项（Critical/Required）") == "pass"


# Issue #7054 CS3-08 (Critical): zero-item removal must also check summary
# hard keywords and unmet/partial-pass patterns, not just _qa_fail_hits.
# C1 round-16: 否定剔除不得跨子句连吃定量正项。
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
    """零项剔除后残留的硬失败/未达标/部分通过语义不得被吞成通过。"""
    assert _classify(text) == "fail"


# Issue #7054 R2: _QA_BRACKET_COUNT_RE 把 N items (Optional|Minor) 当正项，
# 但 _QA_SUMMARY_SUGGEST_RE 不含英文 optional/minor → 误判 fail。
@pytest.mark.parametrize("text", [
    "2 items (Optional). 结论：通过",
    "1 item (Minor). 结论：通过",
    "3 items (Optional/Minor). 结论：通过",
    "2 项（Optional），结论：通过",
])
def test_bracket_optional_minor_is_suggestion_pass(text):
    """括号内 Optional/Minor 是建议项，有显式通过结论时放行。"""
    assert _classify(text) == "pass"


@pytest.mark.parametrize("text", [
    "2 items (Optional). 存在违规",
    "1 item (Minor), 需修复",
])
def test_bracket_optional_minor_with_hard_fail_is_fail(text):
    """Optional/Minor 建议项但有硬失败语义时仍判 fail。"""
    assert _classify(text) == "fail"


# Issue #6939/#6909 (B2 Critical): _QA_CLOSED_BRIDGE_PAT 上限 {0,60}? 过短，
# 含完整 commit subject 的闭环承接语超出 60 字符被截断，导致合法闭环句漏判 fail。
# 放大至 {0,240}? 后须回归验证长 commit subject 仍能正确识别为 pass。
def test_long_commit_subject_closed_bridge_is_pass():
    """含完整 commit subject（超 60 字符）的闭环承接语应判 pass，不因上限截断漏判。"""
    text = (
        "结论：通过。已由 commit 5dd7cdd9e1"
        "（fix: #6692 name and register linked-worktrees reason truncation bound）"
        "修复 3 项 Required。"
    )
    assert _classify(text) == "pass"


# Issue #6692 R2 (Critical): 零项残留复核的否定剔除必须按子句边界限幅。
# 「无违规，需修复 N 项」里的否定语境不得跨逗号吞掉后续定量残项。
@pytest.mark.parametrize("text", [
    "0 项（Critical），无违规，需修复 2 项",
    "0 项（Critical），无违规，需修复 2 项。审查通过。",
    "0 项（Critical），no issues, 2 fixes remaining",
    "0 项（Critical），无违规，remaining 2 fixes",
    # Issue #7054 A14: 零项修复谓语后紧跟正项计数时，谓语属正项锚点，
    # 不得被 _QA_ZERO_FIX_TAIL_RE 吞入零项段——否则正项计数失去谓语漏判。
    "0 项（Critical）需修复 2 项",
    "0 项（Required）需要修复 1 个",
    "0 项（Critical）待修复 3 条",
    # A14 English counting: _QA_POSITIVE_COUNT_FOLLOW_RE must also match
    # English items/issues/fixes, not only Chinese 项/个/条.
    "0 项（Critical）需修复 2 items",
    "0 项（Required）需要修复 1 fix",
    "0 项（Critical）待修复 3 issues",
    # A14 colon forms: full-width/half-width colon between fix verb and count
    # must not let _QA_ZERO_FIX_TAIL_RE swallow the verb as zero-residual.
    "0 项（Critical）需修复：2 项",
    "0 项（Critical）需修复: 2 项",
    "0 项（Critical）需修复:2项",
    "0 项（Required）需要修复：1 个",
])
def test_zero_bracket_negation_does_not_swallow_quantified_fix(text):
    assert _classify(text) == "fail"


# Issue #6692 R2 (Required): 零项残段存在反向未闭环语义时不得早退判 pass。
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


# Issue #6692 C2: 零项计数段自带修复谓语（「0 项需修复」）属零残留语义，
# 须随零项段剔除，否则残段命中硬失败词把真通过判成 fail（base 本判 pass）。
@pytest.mark.parametrize("text", [
    "Spec: 0 项需修复；结论：通过",
    "Spec 0 项需要修复；结论：通过",
    "Spec 0 项待修复；结论：通过",
    "0 项（Critical）需修复；结论：通过",
])
def test_zero_item_own_fix_verb_is_pass(text):
    assert _classify(text) == "pass"


# Issue #6692 R1: 英文「N remaining fixes」语序同样属定量残项，否定剔除前须判 fail。
@pytest.mark.parametrize("text", [
    "0 项（Critical），2 remaining fixes",
    "0 项（Critical），no issues, 2 left items",
])
def test_zero_bracket_english_n_remaining_fix_is_fail(text):
    assert _classify(text) == "fail"
