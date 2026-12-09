"""Issue #6060：takeover-context 在消息数 > 200 时的尾窗截断回归。

场景 rtc19 / 7ac1b716。断言（以实际注入反推尾窗口径，Spec 决策 B）：

1. 尾窗截断生效（消息数 > 200 时 truncated=True，注入条数 < 总条数）；
2. 注入消息数 == 反推出的尾窗大小（尾段为原会话的连续后缀，且等长）；
3. 边界完整：注入的每条消息与原会话对应消息逐字段相等，无半条/错位；
4. 顺序一致：头段是原会话前缀、尾段是原会话后缀，头尾不重叠，中间仅一条
   gap 标记；
5. 截断后可继续接管：最近一条消息（尾部进展）必定在注入结果中。
"""
from __future__ import annotations

from src.domains.runtime.engine import takeover as svc

TOTAL_MESSAGES = 500
MESSAGE_PAD = 180


def _make_messages(total: int = TOTAL_MESSAGES) -> list[dict]:
    """构造 total 条可辨识、等长的日志消息（> 200，且总字符超预算触发截断）。"""
    messages: list[dict] = []
    for i in range(total):
        content = f"MSG-{i:04d}-" + ("x" * MESSAGE_PAD)
        messages.append({
            "type": "tool_use" if i % 3 == 0 else "text",
            "tool": "bash" if i % 3 == 0 else "",
            "content": content,
            "output": "",
            "actor": "agent",
        })
    return messages


def test_tail_window_truncates_long_session() -> None:
    messages = _make_messages()
    selected, meta = svc._select_history(messages)

    assert meta["total_items"] == TOTAL_MESSAGES
    assert meta["truncated"] is True
    assert 0 < meta["included_items"] < TOTAL_MESSAGES
    assert meta["omitted_items"] == TOTAL_MESSAGES - meta["included_items"]
    # 注入消息数（不含 gap 标记）== 反推的尾窗大小，且不超条数上限
    injected = [m for m in selected if m.get("type") != "gap"]
    assert len(injected) == meta["included_items"]
    assert len(injected) <= svc.HISTORY_MAX_ITEMS


def test_tail_window_boundary_and_order() -> None:
    messages = _make_messages()
    selected, _meta = svc._select_history(messages)

    gap_positions = [i for i, m in enumerate(selected) if m.get("type") == "gap"]
    assert len(gap_positions) == 1, "截断必须只插入一条 gap 标记"
    gap = gap_positions[0]
    head, tail = selected[:gap], selected[gap + 1:]

    # 头段 = 原会话前缀；尾段 = 原会话连续后缀；顺序逐条一致
    assert head == messages[:len(head)]
    assert tail == messages[-len(tail):]
    # 边界完整：头尾不重叠，中间存在被省略的整条消息（无半条/错位）
    assert len(head) + len(tail) < len(messages)
    assert len(head) - 1 < len(messages) - len(tail), "头段末尾必须位于尾段起点之前"
    # 反推尾窗大小 == 实际注入尾段条数（Spec 决策 B：以导出为准）
    derived_tail_window = len(tail)
    assert derived_tail_window > 0
    assert tail == messages[-derived_tail_window:]


def test_tail_window_keeps_latest_for_resume() -> None:
    messages = _make_messages()
    selected, _meta = svc._select_history(messages)

    injected = [m for m in selected if m.get("type") != "gap"]
    # 最近一条进展必须在注入结果里，接管可据此继续
    assert injected[-1] == messages[-1]
    # gap 标记必须携带省略条数，便于模型知道前面还有历史
    gap = next(m for m in selected if m.get("type") == "gap")
    assert "省略" in str(gap.get("content") or "")


def test_short_session_not_truncated() -> None:
    messages = _make_messages(total=120)
    selected, meta = svc._select_history(messages)

    assert meta["truncated"] is False
    assert selected == messages