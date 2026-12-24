# -*- coding: utf-8 -*-
"""Issue #4951：PR 正文提及无关 #N 不得静默越界关联，也不得进入合入关闭集合。"""
from __future__ import annotations

from src.domains.runtime import pr_issue_auto_close as pac

RK = "gitcode:test/i4951"


def _clean():
    with pac.db_lock:
        c = pac.db.cursor()
        c.execute("DELETE FROM grape_t_pr_issue_auto_close WHERE repo_key=?", (RK,))
        pac.db.commit()


def _patch_create(monkeypatch, response):
    import src.domains.runtime.qa_gate as qg
    from src.api import git_repo_api as api

    captured = {}

    def _fake_req(provider, method, url, token, body=None):
        captured["payload"] = body
        return response

    monkeypatch.setattr(api, "_vcs_req", _fake_req)
    monkeypatch.setattr(api, "_repo_token", lambda owner, repo, user, provider: "tok")
    monkeypatch.setattr(api, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(api, "_release_guard_reject", lambda *a, **k: None)
    monkeypatch.setattr(qg, "collect_qa_failures", lambda repo_key, related: [])
    return api, captured


def _pending(pr_number):
    with pac.db_lock:
        c = pac.db.cursor()
        c.execute(
            "SELECT issue_number FROM grape_t_pr_issue_auto_close "
            "WHERE repo_key=? AND pr_number=? ORDER BY issue_number", (RK, pr_number))
        return [row[0] for row in c.fetchall()]


def test_unexpected_e2e_issues_are_reported(monkeypatch):
    _clean()
    api, _ = _patch_create(monkeypatch, {
        "number": 8, "e2e_issues": [
            {"issue_num": "issue325", "issue_link": "https://gitcode.com/o/r/issues/325"},
            {"issue_num": "issue324", "issue_link": "https://gitcode.com/o/r/issues/324"},
        ]})
    body = api.PRCreateBody(
        title="feat: #325", head="feat/x", base="weekly-mys",
        body="实现需求，另见另一在途需求", related_issue_nums=[325])
    resp = api.create_pull(owner="test", repo="i4951", body=body,
                           user={"id": "u", "username": "bot"}, p="gitcode")
    assert resp["unexpected_related_issues"] == [324]
    _clean()


def test_close_scope_keeps_explicit_related_only(monkeypatch):
    _clean()
    api, captured = _patch_create(monkeypatch, {"number": 8})
    body = api.PRCreateBody(
        title="feat: #325", head="feat/x", base="weekly-mys",
        body="实现需求，正文顺带提到 #324", related_issue_nums=[325],
        auto_close_issues=True)
    api.create_pull(owner="test", repo="i4951", body=body,
                    user={"id": "u", "username": "bot"}, p="gitcode")
    # 关联全集仍含正文提及，但关闭集合只登记显式关联。
    assert captured["payload"]["inner_issue_nums"] == "test/i4951#325"
    assert captured["payload"]["close_related_issue"] is False
    assert _pending(8) == ["325"]
    _clean()


def test_close_scope_uses_declarative_body_refs(monkeypatch):
    _clean()
    api, _captured = _patch_create(monkeypatch, {"number": 8})
    body = api.PRCreateBody(
        title="feat", head="feat/x", base="weekly-mys",
        body="背景见 #99\nCloses #55", auto_close_issues=True)
    api.create_pull(owner="test", repo="i4951", body=body,
                    user={"id": "u", "username": "bot"}, p="gitcode")
    assert _pending(8) == ["55"]
    _clean()


def test_github_closes_only_explicit_scope(monkeypatch):
    _clean()
    api, captured = _patch_create(monkeypatch, {"number": 8})
    body = api.PRCreateBody(
        title="feat", head="feat/x", base="weekly-mys",
        body="背景见 #99", related_issue_nums=[55])
    api.create_pull(owner="test", repo="i4951", body=body,
                    user={"id": "u", "username": "bot"}, p="github")
    text = captured["payload"]["body"]
    assert "Closes #55" in text
    assert "#99" in text and "Closes #99" not in text
    _clean()