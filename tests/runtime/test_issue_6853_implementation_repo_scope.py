from __future__ import annotations

from src.domains.runtime.engine import target_repo_dispatch as trd

HOST = "gitcode:feedback/practicehub"
TARGET = "gitcode:Lingxi-HandsOn/practices-codearts-docs"
SAME_ORG = "gitcode:feedback/content-docs"
FOREIGN = "gitcode:stranger-org/secret-repo"
GITHUB_SAME_OWNER = "github:Lingxi-HandsOn/practices-codearts-docs"
BODY = "## 改动目标\n- **目标仓库**：Lingxi-HandsOn/practices-codearts-docs\n"
SAME_ORG_BODY = "## 改动目标\n- **目标仓库**：feedback/content-docs\n"
FOREIGN_BODY = "## 改动目标\n- **目标仓库**：stranger-org/secret-repo\n"
GITHUB_SAME_OWNER_BODY = (
    "## 改动目标\n- **目标仓库**：github:Lingxi-HandsOn/practices-codearts-docs\n")


def _patch_scene(monkeypatch, opts):
    monkeypatch.setattr("src.api.session_store.get_scene_advanced_options",
                        lambda repo_key, scene_id: opts)


def _allow(monkeypatch, orgs):
    monkeypatch.setenv("GRAPE_ISSUE_TARGET_ALLOWED_ORGS", orgs)


def _reset_body_caches():
    trd._ISSUE_BODY_CACHE.invalidate()
    trd._ISSUE_BODY_FAIL_CACHE.invalidate()


def test_parse_structured_target_declaration():
    parsed = trd.parse_issue_target_repo(BODY)
    assert parsed["repo_key"] == TARGET
    assert parsed["source"] == "issue_body"
    assert parsed["target"] is True


def test_prose_repo_mention_is_not_a_declaration():
    body = ("原文：改动目标为内容仓库 practices-codearts-docs，"
            "目标内容仓库 Lingxi-HandsOn/practices-codearts-docs 未纳入托管范围。")
    assert trd.parse_issue_target_repo(body) == {}


def test_dispatch_uses_issue_declaration_when_scene_has_none(monkeypatch):
    _patch_scene(monkeypatch, {})
    _allow(monkeypatch, "stranger-org")
    monkeypatch.setattr(trd, "fetch_issue_body",
                        lambda repo_key, issue, **kw: FOREIGN_BODY)
    ctx = trd.resolve_dispatch_context(HOST, "5", "scene-1")
    assert ctx["target"]["repo_key"] == FOREIGN
    assert ctx["target"]["source"] == "issue_body"


def test_scene_declaration_wins_over_issue_body(monkeypatch):
    _patch_scene(monkeypatch, {"target_repo": "gitcode:feedback/declared"})
    monkeypatch.setattr(trd, "fetch_issue_body", lambda repo_key, issue, **kw: BODY)
    ctx = trd.resolve_dispatch_context(HOST, "5", "scene-1")
    assert ctx["target"]["repo_key"] == "gitcode:feedback/declared"
    assert ctx["target"]["source"] == "scene_target_repo"


def test_same_org_issue_declaration_is_trusted_without_allowlist(monkeypatch):
    _patch_scene(monkeypatch, {})
    monkeypatch.delenv("GRAPE_ISSUE_TARGET_ALLOWED_ORGS", raising=False)
    monkeypatch.setattr(trd, "fetch_issue_body",
                        lambda repo_key, issue, **kw: SAME_ORG_BODY)
    ctx = trd.resolve_dispatch_context(HOST, "5", "scene-1")
    assert ctx["target"]["repo_key"] == SAME_ORG
    assert not ctx["degraded"]


def test_known_content_org_not_trusted_by_default_anymore(monkeypatch):
    _patch_scene(monkeypatch, {})
    monkeypatch.delenv("GRAPE_ISSUE_TARGET_ALLOWED_ORGS", raising=False)
    monkeypatch.setattr(trd, "fetch_issue_body",
                        lambda repo_key, issue, **kw: BODY)
    ctx = trd.resolve_dispatch_context(HOST, "5", "scene-1")
    assert ctx["target"]["repo_key"] == HOST
    assert "issue_body_repo_untrusted" in ctx["degraded"]["target_repo"]


def test_known_content_org_trusted_when_preset_via_env(monkeypatch):
    _patch_scene(monkeypatch, {})
    monkeypatch.setenv("GRAPE_ISSUE_TARGET_ALLOWED_ORGS", "gitcode:Lingxi-HandsOn")
    monkeypatch.setattr(trd, "fetch_issue_body",
                        lambda repo_key, issue, **kw: BODY)
    ctx = trd.resolve_dispatch_context(HOST, "5", "scene-1")
    assert ctx["target"]["repo_key"] == TARGET
    assert not ctx["degraded"]


def test_cross_org_not_in_allowlist_is_rejected_and_degraded(monkeypatch):
    _patch_scene(monkeypatch, {})
    monkeypatch.delenv("GRAPE_ISSUE_TARGET_ALLOWED_ORGS", raising=False)
    monkeypatch.setattr(trd, "fetch_issue_body",
                        lambda repo_key, issue, **kw: FOREIGN_BODY)
    ctx = trd.resolve_dispatch_context(HOST, "5", "scene-1")
    assert ctx["target"]["repo_key"] == HOST
    assert "issue_body_repo_untrusted" in ctx["degraded"]["target_repo"]


def test_cross_platform_same_owner_requires_allowlist(monkeypatch):
    _patch_scene(monkeypatch, {})
    monkeypatch.delenv("GRAPE_ISSUE_TARGET_ALLOWED_ORGS", raising=False)
    monkeypatch.setattr(trd, "fetch_issue_body",
                        lambda repo_key, issue, **kw: GITHUB_SAME_OWNER_BODY)
    ctx = trd.resolve_dispatch_context(HOST, "5", "scene-1")
    assert ctx["target"]["repo_key"] == HOST
    assert "issue_body_repo_untrusted" in ctx["degraded"]["target_repo"]


def test_issue_body_read_failure_is_degraded(monkeypatch):
    _patch_scene(monkeypatch, {})

    def _boom(repo_key, issue, timeout=0, status=None):
        if isinstance(status, dict):
            status["error"] = "read_failed: timeout"
        return ""

    monkeypatch.setattr(trd, "fetch_issue_body", _boom)
    ctx = trd.resolve_dispatch_context(HOST, "5", "scene-1")
    assert ctx["target"]["repo_key"] == HOST
    assert "issue_body_read_failed" in ctx["degraded"]["target_repo"]


def test_read_failure_is_negatively_cached(monkeypatch):
    _reset_body_caches()
    calls = {"n": 0}

    class _Client:
        def get_issue(self, number, timeout=None):
            calls["n"] += 1
            raise RuntimeError("boom")

    monkeypatch.setattr("src.domains.runtime.vcs.api_client.create_client",
                        lambda repo_key: _Client())
    first: dict = {}
    assert trd.fetch_issue_body(HOST, "9", status=first) == ""
    assert "read_failed" in first.get("error", "")
    second: dict = {}
    assert trd.fetch_issue_body(HOST, "9", status=second) == ""
    assert calls["n"] == 1
    assert "read_failed" in second.get("error", "")
    _reset_body_caches()


def test_auth_hot_path_uses_explicit_short_timeout(monkeypatch):
    _reset_body_caches()
    _patch_scene(monkeypatch, {})
    monkeypatch.setenv("GRAPE_ISSUE_TARGET_AUTH_TIMEOUT_S", "0.5")
    monkeypatch.setenv("GRAPE_ISSUE_TARGET_ALLOWED_ORGS", "feedback")
    seen: dict = {}

    class _Client:
        def get_issue(self, number, timeout=None):
            seen["timeout"] = timeout
            return {"body": SAME_ORG_BODY}

    monkeypatch.setattr("src.domains.runtime.vcs.api_client.create_client",
                        lambda repo_key: _Client())
    target = trd.resolve_target_repo(HOST, "scene-1", "5")
    assert target["repo_key"] == SAME_ORG
    assert seen["timeout"] == 0.5
    _reset_body_caches()


def test_credential_scope_contains_issue_target_with_source(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.public as rt
    from src.domains.mgmt.routes import repos

    monkeypatch.setattr(rt, "task_issue_repo", lambda task_id: ("#5", HOST))
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda repo_key, issue_id="": "scene-1")
    monkeypatch.setattr(mgmt_public, "scene_linked_repos_any",
                        lambda scene_id, repo_key: ("", "{}"))
    _patch_scene(monkeypatch, {})
    _allow(monkeypatch, "Lingxi-HandsOn")
    monkeypatch.setattr(trd, "fetch_issue_body", lambda repo_key, issue, **kw: BODY)

    members = repos._session_scene_linked_repo_keys(
        {"repo_key": HOST, "session_key": "task-1"})
    assert members[TARGET] == "issue_body"


def test_no_scene_skips_issue_body_target(monkeypatch):
    import src.domains.runtime.public as rt
    from src.domains.mgmt.routes import repos

    monkeypatch.setattr(rt, "task_issue_repo", lambda task_id: ("#5", HOST))
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda repo_key, issue_id="": "")
    read = {"n": 0}

    def _fail(repo_key, issue, **kw):
        read["n"] += 1
        return BODY

    monkeypatch.setattr(trd, "fetch_issue_body", _fail)
    members = repos._session_scene_linked_repo_keys(
        {"repo_key": HOST, "session_key": "task-1"})
    assert set(members) == {HOST}
    assert read["n"] == 0


def test_credential_scope_excludes_untrusted_cross_org_declaration(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.public as rt
    from src.domains.mgmt.routes import repos

    monkeypatch.setattr(rt, "task_issue_repo", lambda task_id: ("#5", HOST))
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda repo_key, issue_id="": "scene-1")
    monkeypatch.setattr(mgmt_public, "scene_linked_repos_any",
                        lambda scene_id, repo_key: ("", "{}"))
    _patch_scene(monkeypatch, {})
    monkeypatch.delenv("GRAPE_ISSUE_TARGET_ALLOWED_ORGS", raising=False)
    monkeypatch.setattr(trd, "fetch_issue_body",
                        lambda repo_key, issue, **kw: FOREIGN_BODY)

    members = repos._session_scene_linked_repo_keys(
        {"repo_key": HOST, "session_key": "task-1"})
    assert FOREIGN not in members

def test_no_scene_dispatch_skips_issue_body(monkeypatch):
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda repo_key, issue_id="": "")
    _allow(monkeypatch, "Lingxi-HandsOn")
    read = {"n": 0}

    def _body(repo_key, issue, **kw):
        read["n"] += 1
        return BODY

    monkeypatch.setattr(trd, "fetch_issue_body", _body)
    ctx = trd.resolve_dispatch_context(HOST, "5", "")
    assert ctx["target"]["repo_key"] == HOST
    assert read["n"] == 0


def test_bare_declaration_inherits_host_provider(monkeypatch):
    github_host = "github:Lingxi-HandsOn/host"
    body = "## 改动目标\n- **目标仓库**：Lingxi-HandsOn/content-docs\n"
    parsed = trd.parse_issue_target_repo(body, github_host)
    assert parsed["repo_key"] == "github:Lingxi-HandsOn/content-docs"
    assert trd._issue_body_target_allowed(
        github_host, parsed["repo_key"])


def test_carried_context_wins_over_issue_body_in_scope(monkeypatch):
    import src.domains.runtime.public as rt
    from src.domains.mgmt.routes import repos

    carried = "gitcode:feedback/carried"
    monkeypatch.setattr(rt, "task_issue_repo", lambda task_id: ("#5", HOST))
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda repo_key, issue_id="": "scene-1")
    monkeypatch.setattr("src.domains.mgmt.public.scene_linked_repos_any",
                        lambda scene_id, repo_key: ("", "{}"))
    _patch_scene(monkeypatch, {})
    _allow(monkeypatch, "Lingxi-HandsOn")
    monkeypatch.setattr(trd, "fetch_issue_body", lambda repo_key, issue, **kw: BODY)

    members = repos._session_scene_linked_repo_keys(
        {"repo_key": HOST, "session_key": "task-1"}, carried=carried)
    assert members[carried] == "carried_context"
    assert TARGET not in members
