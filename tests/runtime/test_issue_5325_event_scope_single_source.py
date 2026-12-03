"""Issue #5325 QA：自循环事件集合单一事实源防漂移断言。

背景：``src/kernel/self_loop_guard.py`` 与本分支新增的 ``src/kernel/event_scope.py``
曾各自定义同名 ``SELF_LOOP_EVENT_TYPES`` 且成员不同（4 类 vs 8 类），
pipeline/token_resolver 用前者、routes/events.py 用后者，扩一处就漏另一处。

本用例锁定集合关系，防止再次漂移：
1. 评论族只有 self_loop_guard 一处定义，event_scope 只是复用同一对象；
2. 自循环拦截集合 = 评论族 ∪ 状态变更族（4 类），issue_opened 不在其中；
3. 台账/受控清除事件族显式另命名（LEDGER_EVENT_TYPES），是拦截集合的超集；
4. routes 只引用 LEDGER_EVENT_TYPES，不再自行定义同名集合。
"""
import inspect

from src.kernel import event_scope, self_loop_guard


def test_comment_family_has_single_definition():
    assert event_scope.COMMENT_EVENT_TYPES is self_loop_guard.COMMENT_EVENT_TYPES
    assert event_scope.SELF_LOOP_EVENT_TYPES is self_loop_guard.SELF_LOOP_EVENT_TYPES


def test_self_loop_set_is_comment_family_plus_status_change():
    assert self_loop_guard.SELF_LOOP_EVENT_TYPES == frozenset(
        {"issue_comment", "note_hook_pr", "issue_updated", "issue_closed"}
    )
    assert self_loop_guard.COMMENT_EVENT_TYPES <= self_loop_guard.SELF_LOOP_EVENT_TYPES
    assert "issue_opened" not in self_loop_guard.SELF_LOOP_EVENT_TYPES


def test_ledger_family_is_named_separately_and_superset():
    assert event_scope.LEDGER_EVENT_TYPES == (
        event_scope.SELF_LOOP_EVENT_TYPES
        | frozenset(event_scope.OUTBOUND_ISSUE_EVENT_TYPES)
    )
    assert event_scope.SELF_LOOP_EVENT_TYPES <= event_scope.LEDGER_EVENT_TYPES
    # 台账族额外覆盖 bot 可代发的 issue 建单/重开/指派/标签回声
    assert {"issue_opened", "issue_reopened", "issue_assigned", "issue_labeled"} <= (
        event_scope.LEDGER_EVENT_TYPES
    )


def test_routes_reuse_ledger_family_without_redefining():
    from src.domains.runtime.routes import events as events_route

    assert events_route._LEDGER_EVENT_TYPES is event_scope.LEDGER_EVENT_TYPES
    src = inspect.getsource(events_route)
    assert "_SELF_LOOP_EVENT_TYPES =" not in src
    assert "_LEDGER_EVENT_TYPES =" not in src