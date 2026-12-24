import asyncio

from src.kernel.audit import contexts, decorators
from src.kernel.audit.model import Actor


class _Writer:
    def __init__(self):
        self.events = []

    def write(self, event):
        self.events.append(event)


def test_issue_created_audit_written(monkeypatch):
    monkeypatch.setenv("GRAPE_AUDIT_ENABLED", "1")
    writer = _Writer()
    monkeypatch.setattr(decorators, "_WRITER", writer)
    monkeypatch.setattr(decorators, "_ACTOR_RESOLVER",
                        lambda scope: Actor(id="u1", type="user", username="u1"))
    monkeypatch.setattr(decorators, "_REPO_RESOLVER", lambda scope: "repo")
    monkeypatch.setattr(decorators, "_DOMAIN_RESOLVER", lambda scope: "runtime")

    from src.domains.mgmt.audit import bridge
    monkeypatch.setattr(bridge, "_STORE", writer)

    from src.domains.runtime.routes import issues
    monkeypatch.setattr(issues, "check_repo_write_access", lambda *a, **k: None)

    import src.api.org_context as oc
    monkeypatch.setattr(oc, "validate_org_scene_entry", lambda *a, **k: None)

    import src.domains.runtime.issues_center as ic

    async def fake_create(body, user):
        return {"ok": True, "issue_number": 999, "task_id": "t_test"}

    monkeypatch.setattr(ic, "create_task_via_issue", fake_create)

    request_id = "probe-issue-created-audit"
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/issues/miumiu_020523/CodeArts",
        "headers": [],
        "query_string": b"",
    }
    tok_rid = contexts.request_id_var.set(request_id)
    tok_scope = contexts.scope_var.set(scope)
    contexts.clear_explicit(request_id)
    try:
        result = asyncio.run(issues.create_issue(
            "miumiu_020523", "CodeArts",
            {"repo_key": "gitcode:miumiu_020523/CodeArts", "title": "probe"},
            {"id": "u1", "username": "u1"},
        ))
    finally:
        contexts.clear_explicit(request_id)
        contexts.scope_var.reset(tok_scope)
        contexts.request_id_var.reset(tok_rid)

    assert result["issue_number"] == 999
    assert len(writer.events) == 1
    event = writer.events[0]
    assert event.event_type == "issue_created"
    assert event.detail["issue_number"] == "999"
    assert event.detail["repo_key"] == "gitcode:miumiu_020523/CodeArts"
    assert event.detail["task_id"] == "t_test"
