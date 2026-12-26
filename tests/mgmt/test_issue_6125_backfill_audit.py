import logging


def test_audit_event_type_registered():
    from src.domains.mgmt.auth.audit import EVENT_TYPES

    assert "issue_user_id_backfill" in EVENT_TYPES


def test_backfill_from_pending_writes_batch_audit(monkeypatch):
    from src.domains.mgmt.user import attribution_pending as ap

    calls = {}

    def fake_log_audit(event_type, user_id=0, operator_id=0, ip="", detail=None):
        calls["event_type"] = event_type
        calls["user_id"] = user_id
        calls["detail"] = detail or {}

    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.public as rt_public

    monkeypatch.setattr(mgmt_public, "log_audit", fake_log_audit)
    monkeypatch.setattr(
        rt_public, "backfill_issue_user_id_by_login",
        lambda repo_key, login, uid, limit: 3, raising=False,
    )
    monkeypatch.setattr(ap, "unclaimed_rows", lambda prov, login, limit: [{"repo_key": "gitcode/o/r"}])
    monkeypatch.setattr(ap, "_mark_backfilled", lambda *a, **k: None)

    total = ap.backfill_from_pending("u-1", "gitcode", "alice")
    assert total == 3
    assert calls["event_type"] == "issue_user_id_backfill"
    assert str(calls["user_id"]) == "u-1"
    d = calls["detail"]
    assert d["provider"] == "gitcode"
    assert d["login"] == "alice"
    assert d["updated"] == 3
    assert d["repos"] == ["gitcode/o/r"]


def test_audit_failure_is_error_not_silent(monkeypatch, caplog):
    from src.domains.mgmt.user import attribution_pending as ap
    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.public as rt_public

    def boom(*a, **k):
        raise RuntimeError("audit db down")

    monkeypatch.setattr(mgmt_public, "log_audit", boom)
    monkeypatch.setattr(
        rt_public, "backfill_issue_user_id_by_login",
        lambda repo_key, login, uid, limit: 2, raising=False,
    )
    monkeypatch.setattr(ap, "unclaimed_rows", lambda prov, login, limit: [{"repo_key": "gitcode/o/r"}])
    monkeypatch.setattr(ap, "_mark_backfilled", lambda *a, **k: None)

    with caplog.at_level(logging.ERROR):
        ap.backfill_from_pending("u-2", "gitcode", "bob")
    assert any("audit failed" in r.message.lower() for r in caplog.records)
