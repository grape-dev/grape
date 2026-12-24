
import pytest

SEQ_156446 = (
    "PR #618 复审结论：通过（0 Required）；上轮 Required/Optional 全部闭合；"
    "门禁全绿…无阻塞问题。"
)


def _classify(text: str) -> str:
    from src.domains.runtime.qa_gate import classify_qa_conclusion
    return classify_qa_conclusion("completed", text)


def test_seq_156446_is_pass():
    assert _classify(SEQ_156446) == "pass"


@pytest.mark.parametrize("text", [
    "复审通过：PR #2815 Required 0 / Optional 0",
    "PR #618 Required 0 项，Optional 0 项，可合入。",
    "结论：通过（PR #618 Required 0）",
    "0 Required",
    "Required 0",
    "必修改 0 项",
    "０ Required",
    "Required：０",
    "必修改：０项",
    "必修改 0 项，结论通过",
    "上轮 Required/Optional 全部闭合",
])
def test_zero_required_is_pass(text):
    assert _classify(text) == "pass"


def test_identifier_digits_not_counted_as_leading_qty():
    from src.domains.runtime.qa_gate import _qa_unresolved_items
    assert _qa_unresolved_items("PR #2815 Required 2") == 2
    assert _qa_unresolved_items("Issue #618 Required 1 项") == 1
    assert _qa_unresolved_items("共20 Required") == 20


@pytest.mark.parametrize("text", [
    "1 Required",
    "Required 2",
    "必修改 1 项",
    "必修改：２项",
])
def test_positive_required_is_fail(text):
    assert _classify(text) == "fail"


def test_zero_required_with_other_blocking_signal_is_fail():
    assert _classify("必修改 0 项，但测试失败") == "fail"
    assert _classify("0 Required，存在阻塞问题") == "fail"


def test_unparseable_required_count_stays_fail():
    assert _classify("必修改数量待定") == "fail"
    assert _classify("Required 若干未修复") == "fail"


def test_gate_reason_keeps_original_conclusion(monkeypatch):
    from src.domains.runtime import qa_gate

    monkeypatch.setattr(qa_gate, "pipeline_has_qa_node", lambda *a, **k: True)
    monkeypatch.setattr(qa_gate, "latest_qa_event", lambda *a, **k: {
        "seq": 156446,
        "status": "completed",
        "result": "1 Required 未修复，存在阻塞问题。",
        "summary": "",
        "structured": None,
    })

    info = qa_gate.qa_gate_check("gitcode:org/issue5334", 5334)

    assert info["blocked"] is True
    assert info["conclusion"] == "fail"
    assert "1 Required 未修复" in info["reason"]
