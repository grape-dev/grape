"""Issue #7540 item 16: create responses expose a numeric comment id via note_id.

When the provider returns only a hexadecimal id, the create path must fall
back to the numeric id recovered by the readback step and expose it via
``note_id``. The ``id`` field retains its original (hex string) form for
backward compatibility (A14 B1).
"""
from src.api import git_repo_api as gra

HEX_ID = "ab" * 20
NUM_ID = 4242
USER = {"username": "u", "agent_type": "coding", "session_key": "s7540"}


def _patch_vcs(monkeypatch, handler):
    monkeypatch.setattr(gra, "_vcs_req", handler)
    monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound", lambda *a, **k: True)


def test_issue_comment_create_falls_back_to_readback_numeric_id(monkeypatch):
    def _vcs(provider, method, url, token, body=None):
        path = url.split("?", 1)[0]
        if method == "POST" and path.endswith("/issues/5/comments"):
            return {"id": HEX_ID, "body": "x"}
        if method == "GET" and path.endswith(f"/issues/comments/{HEX_ID}"):
            return {"id": NUM_ID, "body": "x"}
        if method == "GET" and path.endswith("/issues/5/comments"):
            return [{"id": NUM_ID, "id_hex": HEX_ID, "body": "x"}]
        return {"ok": True}

    _patch_vcs(monkeypatch, _vcs)
    created = gra.create_issue_comment(
        "o", "hello", 5, gra.CommentBody(body="x"), user=USER, p="gitcode")
    assert created["id"] == HEX_ID  # A14 B1: id retains original hex form
    assert created["note_id"] == NUM_ID and isinstance(created["note_id"], int)
    assert created["id_hex"] == HEX_ID


def test_pull_comment_create_normalizes_numeric_id(monkeypatch):
    def _vcs(provider, method, url, token, body=None):
        path = url.split("?", 1)[0]
        if method == "POST" and path.endswith("/pulls/9/comments"):
            return {"id": HEX_ID, "note_id": NUM_ID, "body": "x"}
        if method == "GET" and path.endswith(f"/pulls/comments/{NUM_ID}"):
            return {"id": NUM_ID, "body": "x"}
        return {"ok": True}

    _patch_vcs(monkeypatch, _vcs)
    created = gra.create_pull_comment(
        "o", "hello", 9, gra.CommentBody(body="x"), user=USER, p="gitcode")
    assert created["id"] == HEX_ID  # A14 B1: id retains original hex form
    assert created["note_id"] == NUM_ID
    assert created["id_hex"] == HEX_ID


def test_normalize_comment_id_rejects_non_positive_and_hex():
    from src.domains.runtime.vcs.comment_id import normalize_comment_id

    assert normalize_comment_id({"id": HEX_ID, "note_id": NUM_ID}) == NUM_ID
    for bad in (None, True, 0, -1, "0", "abc", HEX_ID):
        assert normalize_comment_id(bad) is None