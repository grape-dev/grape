"""Issue 端点固定成本回归守卫（2026-12-01 端点 2 秒延迟）。

1. PR 伪卡片的 events_count 原来在「每张卡」里重扫全部 PR 事件做 replace+split
   （452 张 × 5453 行 ≈ 1 秒纯 CPU）。现在一次遍历预统计。
2. GET /{owner}/{repo}/{number}/events 原来整仓扫描（24272 行 ≈ 1.1s）再只返回一个
   issue 的事件。现在先归一编号并按编号收窄。
"""
import inspect

from src.domains.runtime.routes import issues as I
def test_pr_card_events_count_is_precomputed():
    """形状守卫：卡片循环里不得再出现「每卡扫全表」的 sum(...) 计数。"""
    src = inspect.getsource(I._query_pr_subscription_events)
    assert "sum(1 for r in rows if" not in src, \
        "events_count 不得在卡片循环里重扫全部行（O(n²)：452 张卡 × 5453 行）"
    assert '_pr_counts.get(str(pr_num), 0)' in src
    assert '_pr_counts[parts[0]] = _pr_counts.get(parts[0], 0) + 1' in src


def test_issue_events_endpoint_narrows_by_number():
    """形状守卫：单 issue 的事件列表不得做全仓扫描。"""
    src = inspect.getsource(I.get_issue_events)
    assert "_group_events_by_issue(repo_keys, numbers=_nums)" in src, \
        "/events 必须先归一编号并按编号收窄（整仓扫描 24k 行 ≈ 1.1s）"
    assert "_group_events_by_issue(repo_keys)\n" not in src, "不得再有无条件全仓扫描"


def test_old_and_new_pr_count_agree():
    """旧口径与新口径在同一批行上逐卡比对（纯 Python 等价性）。

    含前导零行 `#pr_007_x`：旧表达式按原始字符串比较，卡片 7 **不**把它算进去；
    新实现按原始串计数、按 str(pr_num) 取值，口径相同（架构审查 I1 指出的差异点）。
    """
    rows = [(1, "#pr_10_a"), (2, "#pr_10_b"), (3, "#pr_11_a"), (4, "#pr_10_c"), (5, ""),
            (6, "#pr_x_a"), (7, "#pr_007_x"), (8, "#pr_7_a")]
    pr_nums = [7, 10, 11]
    counts = {}
    for r in rows:
        if not r[1]:
            continue
        parts = r[1].replace("#pr_", "").split("_", 1)
        if not (parts and parts[0].isdigit()):
            continue
        counts[parts[0]] = counts.get(parts[0], 0) + 1
    for pr_num in pr_nums:
        old = sum(1 for r in rows if r[1] and r[1].replace("#pr_", "").split("_", 1)[0] == str(pr_num))
        assert old == counts.get(str(pr_num), 0), f"卡片 {pr_num} 的计数口径与旧实现不一致"