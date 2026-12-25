"""Issue #5334：QA 门禁「0 Required」被判 fail，与「Required 0」放行不一致。

复现：seq=156446 的复审结论语义为通过，但同段「Required/Optional 全部闭合」
的「闭合」不在闭环动词集合，残留裸 required 命中英文失败词，合入被 409 阻断。
"""

import pytest

# seq=156446 原文样本（真实误判输入）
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
    # 标识符内数字（PR/Issue 编号）不得被当作前置项数（#5334 回归）
    "复审通过：PR #2815 Required 0 / Optional 0",
    "PR #618 Required 0 项，Optional 0 项，可合入。",
    "结论：通过（PR #618 Required 0）",
    "0 Required",
    "Required 0",
    "必修改 0 项",
    "０ Required",          # 全角数字
    "Required：０",          # 全角数字 + 全角冒号
    "必修改：０项",           # 全角数字 + 全角冒号 + 量词
    "必修改 0 项，结论通过",
    "上轮 Required/Optional 全部闭合",
])
def test_zero_required_is_pass(text):
    assert _classify(text) == "pass"


def test_identifier_digits_not_counted_as_leading_qty():
    """#编号 内的数字不计入项数，只按关键词后的真实数量计数。"""
    from src.domains.runtime.qa_gate import _qa_unresolved_items
    assert _qa_unresolved_items("PR #2815 Required 2") == 2
    assert _qa_unresolved_items("Issue #618 Required 1 项") == 1
    # 中文前导计数仍需识别
    assert _qa_unresolved_items("共20 Required") == 20


@pytest.mark.parametrize("text", [
    "1 Required",
    "Required 2",
    "必修改 1 项",
    "必修改：２项",           # 全角数字
])
def test_positive_required_is_fail(text):
    assert _classify(text) == "fail"


def test_zero_required_with_other_blocking_signal_is_fail():
    """计数=0 只是放行条件之一：同段仍有失败信号时不得放行。"""
    assert _classify("必修改 0 项，但测试失败") == "fail"
    assert _classify("0 Required，存在阻塞问题") == "fail"


def test_unparseable_required_count_stays_fail():
    """无法解析计数时保守 fail，不能静默放行。"""
    assert _classify("必修改数量待定") == "fail"
    assert _classify("Required 若干未修复") == "fail"


def test_gate_reason_keeps_original_conclusion(monkeypatch):
    """qa_gate_check 判 fail 时 reason 保留原始结论摘录。"""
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