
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
    "复审通过：第 2 轮 / 缺陷 0 项（Required 0，Optional 2→1）",
])
def test_zero_arrow_and_equivalent_zero_form_pass(text):
    assert _classify(text) == "pass"


@pytest.mark.parametrize("text", [
    "缺陷 4→2",
    "Required 2→1",
    "复审通过，但仍有 2 项未闭环",
    "复审通过：缺陷 4→2（Required 2→1，Optional 2→1）",
    "缺陷 0→3",
    "Required 0→3",
    "缺陷 0 项→3 项",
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
