import inspect

from src.domains.runtime.routes import issues as I
def test_pr_card_events_count_is_precomputed():
    src = inspect.getsource(I._query_pr_subscription_events)
    assert "sum(1 for r in rows if" not in src, \
        "events_count 不得在卡片循环里重扫全部行（O(n²)：452 张卡 × 5453 行）"
    assert '_pr_counts.get(str(pr_num), 0)' in src
    assert "if not pr_num:" in src, "0 号行（#pr_0_*/#pr_000_*）必须按旧口径整行丢弃，不得生成 0 号卡片"
    assert '_pr_counts[parts[0]] = _pr_counts.get(parts[0], 0) + 1' in src


def test_issue_events_endpoint_narrows_by_number():
    src = inspect.getsource(I.get_issue_events)
    assert "_group_events_by_issue(repo_keys, numbers=_nums)" in src, \
        "/events 必须先归一编号并按编号收窄（整仓扫描 24k 行 ≈ 1.1s）"
    assert "_group_events_by_issue(repo_keys)\n" not in src, "不得再有无条件全仓扫描"


def test_old_and_new_pr_count_agree():
    rows = [(1, "#pr_10_a"), (2, "#pr_10_b"), (3, "#pr_11_a"), (4, "#pr_10_c"), (5, ""),
            (6, "#pr_x_a"), (7, "#pr_007_x"), (8, "#pr_7_a"),
            (9, "#pr_0_a"), (10, "#pr_000_b")]
    pr_nums = [0, 7, 10, 11]
    counts = {}
    for r in rows:
        if not r[1]:
            continue
        parts = r[1].replace("#pr_", "").split("_", 1)
        if not (parts and parts[0].isdigit()):
            continue
        if not int(parts[0]):
            continue
        counts[parts[0]] = counts.get(parts[0], 0) + 1
    for pr_num in pr_nums:
        old = sum(1 for r in rows if r[1] and r[1].replace("#pr_", "").split("_", 1)[0] == str(pr_num))
        if pr_num == 0:
            assert str(pr_num) not in counts, "新实现不得保留 0 号行（#pr_0_*/#pr_000_*）"
            continue
        assert old == counts.get(str(pr_num), 0), f"卡片 {pr_num} 的计数口径与旧实现不一致"
