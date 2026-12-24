"""Issue #7436：QA 复审「缺陷 N→0」箭头收敛结论被判 fail，误阻 PR 合入。

复现：seq=281387 的复审结论「复审通过：第 2 轮 / 缺陷 4→0（Required 2→0，
Optional 2→0）」被判 fail（hit_terms=未闭环），`pulls merge` 返回 409。根因是项数
对账把箭头左端的历史发现数当成剩余项数。

覆盖：
- 箭头右端为 0 的收敛形态归一为零值，seq=281387 原文判 pass 且无未闭环必修项；
- 既有零值写法仍判 pass；
- 箭头右端 > 0 与同句残留仍判 fail，不被「复审通过」措辞吞掉。
"""

import pytest

SEQ_281387 = "复审通过：第 2 轮 / 缺陷 4→0（Required 2→0，Optional 2→0）"


def _classify(text: str) -> str:
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    return classify_qa_conclusion("completed", text)


def test_seq_281387_arrow_convergence_is_pass():
    from src.domains.runtime.qa_gate import _classify_qa_text_detail, evaluate_qa_conclusion
    assert _classify_qa_text_detail(SEQ_281387) == ("pass", [])
    result = evaluate_qa_conclusion("completed", SEQ_281387)
    assert result["verdict"] == "pass"
    assert result["mustfix_unresolved"] == 0


@pytest.mark.parametrize("text", [
    "缺陷 0 项（Required 0，Optional 0）",
    "缺陷 4→0（Required 2→0，Optional 2→0）",
    "Spec 4 项→0 项，结论：通过",
    # 建议轴残项（Optional）属建议/低判断项，不单独构成失败。
    "复审通过：第 2 轮 / 缺陷 0 项（Required 0，Optional 2→1）",
])
def test_zero_arrow_and_equivalent_zero_form_pass(text):
    assert _classify(text) == "pass"


@pytest.mark.parametrize("text", [
    "缺陷 4→2",
    "Required 2→1",
    "复审通过，但仍有 2 项未闭环",
    "复审通过：缺陷 4→2（Required 2→1，Optional 2→1）",
    # 清零前左端为 0 的箭头：右端 > 0 仍是残留，零值否定剔除不得吞掉。
    "缺陷 0→3",
    "Required 0→3",
    "缺陷 0 项→3 项",
    # 某轴收敛到零只豁免它自己的项，另一轴右端 > 0 仍是残留。
    "Standards 3 项→0 项，Spec 2→1",
    "复审通过：第 2 轮 / Standards 3 项→0 项 / Spec 2→1",
])
def test_arrow_residual_is_fail(text):
    assert _classify(text) == "fail"


def test_cross_axis_zero_span_does_not_exempt_remaining_arrow():
    from src.domains.runtime.qa_gate import _classify_qa_text_detail, evaluate_qa_conclusion
    text = "Standards 3 项→0 项，Spec 2→1"
    assert _classify_qa_text_detail(text)[0] == "fail"
    assert evaluate_qa_conclusion("completed", text)["verdict"] == "fail"


def test_explicit_verdict_marker_still_wins():
    assert _classify(SEQ_281387 + " verdict=PASS") == "pass"