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
    assert {"issue_opened", "issue_reopened", "issue_assigned", "issue_labeled"} <= (
        event_scope.LEDGER_EVENT_TYPES
    )


def test_routes_reuse_ledger_family_without_redefining():
    from src.domains.runtime.routes import events as events_route

    assert events_route._LEDGER_EVENT_TYPES is event_scope.LEDGER_EVENT_TYPES
    src = inspect.getsource(events_route)
    assert "_SELF_LOOP_EVENT_TYPES =" not in src
    assert "_LEDGER_EVENT_TYPES =" not in src
