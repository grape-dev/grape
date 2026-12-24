from __future__ import annotations

from src.domains.runtime.engine import takeover as svc

TOTAL_MESSAGES = 500
MESSAGE_PAD = 180


def _make_messages(total: int = TOTAL_MESSAGES) -> list[dict]:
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

    assert head == messages[:len(head)]
    assert tail == messages[-len(tail):]
    assert len(head) + len(tail) < len(messages)
    assert len(head) - 1 < len(messages) - len(tail), "头段末尾必须位于尾段起点之前"
    derived_tail_window = len(tail)
    assert derived_tail_window > 0
    assert tail == messages[-derived_tail_window:]


def test_tail_window_keeps_latest_for_resume() -> None:
    messages = _make_messages()
    selected, _meta = svc._select_history(messages)

    injected = [m for m in selected if m.get("type") != "gap"]
    assert injected[-1] == messages[-1]
    gap = next(m for m in selected if m.get("type") == "gap")
    assert "省略" in str(gap.get("content") or "")


def test_short_session_not_truncated() -> None:
    messages = _make_messages(total=120)
    selected, meta = svc._select_history(messages)

    assert meta["truncated"] is False
    assert selected == messages
