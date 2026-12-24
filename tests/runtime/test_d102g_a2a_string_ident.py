import os
os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import inspect


def _valid_ident_rule():
    from src.domains.runtime.routes import webhook
    assert hasattr(webhook, "_is_valid_issue_number"), \
        "webhook.py 缺 _is_valid_issue_number（D102-G 未实施）"
    return webhook._is_valid_issue_number


def test_d102g_int_still_valid():
    fn = _valid_ident_rule()
    assert fn("123") and fn(123)
    assert fn("0")


def test_d102g_string_ident_valid():
    fn = _valid_ident_rule()
    assert fn("IKTREU") and fn("IKSZ3I")
    assert not fn("abc123")


def test_d102g_garbage_rejected():
    fn = _valid_ident_rule()
    assert not fn("")
    assert not fn("#1")
    assert not fn("fix the login bug")
    assert not fn("issue-123")
    assert not fn(None)
    assert not fn("x" * 64)


def test_d102g_a2a_endpoint_accepts_ident():
    src = inspect.getsource(__import__("src.domains.runtime.routes.webhook", fromlist=["x"]))
    assert src.count("_is_valid_issue_number") >= 2, \
        "webhook 两处 A2A 入口未全部切换新校验"


def test_d102g_resolve_card_id_accepts_ident():
    import inspect
    from src.domains.runtime.pipeline import event_pipeline
    src = inspect.getsource(event_pipeline.resolve_issue_card_id)
    assert "isdigit" not in src, \
        "resolve_issue_card_id 仍保留 isdigit 门槛（ident 被拒→GRAPE_ISSUE_ID 恒空）"
