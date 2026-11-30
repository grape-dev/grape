"""Issue #4486: an unresolved issue owner must never be stored as 0.

Background (production incident): ``issue_state.scene_user_id`` was written as 0
by two paths — switching an issue to another scene on hand-off without
backfilling the owner, and issues opened by a bot/external account whose login
has no platform mapping. Every task dispatched afterwards inherits
``agent_tasks.user_id = 0``; a scene node bound to a ``scope=user`` engine can
then never claim it (the claim requires ``t.user_id = <engine owner id>``), and
the task sits in ``queued`` until the stale sweeper fails it, with no log line.

The tests below pin the contract of the shared resolver and of the two call
sites that used to coerce the owner id with ``int()`` / ``or 0``.
"""

from src.domains.runtime import scene_owner_uid as sou

REPO = "gitcode:example-org/demo-scene"


def _patch_mgmt(monkeypatch, *, logins=None, accounts=None, created_by="", scene_uid=""):
    """Patch the mgmt-domain primitives the resolver reads through."""
    from src.domains.mgmt import public as mg_pub

    logins = logins or {}
    accounts = accounts or {}
    monkeypatch.setattr(mg_pub, "resolve_user_id_by_platform_login",
                        lambda provider, login: logins.get(login, ""), raising=True)
    monkeypatch.setattr(mg_pub, "account_id_by_username_ci_any",
                        lambda name: accounts.get(name, ""), raising=True)
    monkeypatch.setattr(mg_pub, "scene_created_by_any",
                        lambda scene_id, repo_key="": created_by, raising=True)
    monkeypatch.setattr(mg_pub, "scene_owner_uid_any",
                        lambda scene_id, repo_key="": scene_uid, raising=True)


def test_unresolvable_owner_returns_empty_not_zero(monkeypatch):
    _patch_mgmt(monkeypatch, created_by="", scene_uid="0")
    assert sou.resolve_scene_owner_uid(REPO, "scene-a", candidates=("ghost_bot",)) == ""


def test_preferred_uid_wins(monkeypatch):
    _patch_mgmt(monkeypatch, logins={"someone": "11"}, created_by="owner")
    got = sou.resolve_scene_owner_uid(REPO, "scene-a", candidates=("someone",),
                                      preferred_uid="22")
    assert got == "22"


def test_creator_login_resolves_before_scene_creator(monkeypatch):
    _patch_mgmt(monkeypatch, logins={"reporter": "7"},
                accounts={"scene-owner": "9"})
    assert sou.resolve_scene_owner_uid(REPO, "scene-a", candidates=("reporter",)) == "7"


def test_falls_back_to_scene_creator_when_login_unmapped(monkeypatch):
    # A bot opens the issue: no external identity, so the scene creator owns it.
    _patch_mgmt(monkeypatch, logins={}, accounts={"scene-owner": "9"},
                created_by="scene-owner")
    assert sou.resolve_scene_owner_uid(REPO, "scene-a", candidates=("issue_bot",)) == "9"


def test_falls_back_to_scene_row_user_id(monkeypatch):
    # Scene row carries the owning account directly (user-scoped scene).
    _patch_mgmt(monkeypatch, created_by="unregistered-template-author",
                accounts={}, scene_uid="a1b2c3d4-0000-4000-8000-000000000001")
    got = sou.resolve_scene_owner_uid(REPO, "scene-a", candidates=("issue_bot",))
    assert got == "a1b2c3d4-0000-4000-8000-000000000001"


def test_zero_valued_candidates_are_ignored(monkeypatch):
    """A caller passing "0"/0 must not short-circuit the fallback chain."""
    _patch_mgmt(monkeypatch, logins={"0": "should-not-be-used"},
                accounts={"scene-owner": "9"}, created_by="scene-owner")
    assert sou.resolve_scene_owner_uid(REPO, "scene-a", candidates=(0, "0", ""),
                                      preferred_uid=0) == "9"


def test_set_issue_scene_accepts_uuid_without_int_coercion(monkeypatch):
    """The write path must pass a UUID account id through untouched."""
    from src.api import session_store

    captured = {}
    monkeypatch.setattr(session_store, "_sync_issue_fields",
                        lambda repo_key, issue_id, fields, ensure_row=True:
                        captured.update(fields) or True, raising=True)

    uuid_uid = "9f1c2a44-1234-4c56-8d90-abcdef012345"
    session_store.set_issue_scene(REPO, "#101", "scene-a", scene_user_id=uuid_uid)
    assert captured["scene_user_id"] == uuid_uid

    captured.clear()
    session_store.set_issue_scene(REPO, "#101", "scene-b", scene_user_id=None)
    assert "scene_user_id" not in captured  # None must preserve the stored value


def test_pr_merged_sre_retry_keeps_uuid_scene_uid(monkeypatch):
    """int() on a UUID used to raise and drop the whole retry chain."""
    from src.domains.runtime import pr_merged_sre_retry as r

    uuid_uid = "9f1c2a44-1234-4c56-8d90-abcdef012345"
    params = r._normalize_params(REPO, 1, "sre", "hermes", "skill", 2, "/tmp/s",
                                 {"type": "pull_request_merged"}, "#101", 0,
                                 "scene-a", uuid_uid)
    assert params["scene_uid"] == uuid_uid


def test_pr_merged_sre_retry_backfills_unresolved_uid(monkeypatch):
    from src.domains.runtime import pr_merged_sre_retry as r

    monkeypatch.setattr(sou, "resolve_scene_owner_uid",
                        lambda repo, scene, candidates=(), preferred_uid=None: "9",
                        raising=True)
    params = r._normalize_params(REPO, 1, "sre", "hermes", "skill", 2, "/tmp/s",
                                 {"type": "pull_request_merged"}, "#101", 0,
                                 "scene-a", 0)
    assert params["scene_uid"] == "9"


def test_dispatch_falls_back_to_scene_owner_for_legacy_zero(monkeypatch):
    """Issues already stored with scene_user_id=0 still get a real owner."""
    from src.domains.runtime.engine import engine_select as es
    from src.domains.runtime.pipeline import event_pipeline as ep

    monkeypatch.setattr(ep, "_get_issue_owner_id", lambda repo, iid: "", raising=True)
    monkeypatch.setattr(es, "_repo_user_id",
                        lambda repo, issue_creator="": 0, raising=True)
    monkeypatch.setattr(sou, "resolve_scene_owner_uid",
                        lambda repo, scene, candidates=(), preferred_uid=None: "9",
                        raising=True)
    assert ep._scene_user_id(REPO, "#101", "issue_bot", scene_id="scene-a") == "9"


def test_dispatch_keeps_zero_only_when_nothing_resolves(monkeypatch):
    """Documented residual: unresolvable everywhere still yields 0 (fail visible upstream)."""
    from src.domains.runtime.engine import engine_select as es
    from src.domains.runtime.pipeline import event_pipeline as ep

    monkeypatch.setattr(ep, "_get_issue_owner_id", lambda repo, iid: "", raising=True)
    monkeypatch.setattr(es, "_repo_user_id",
                        lambda repo, issue_creator="": 0, raising=True)
    monkeypatch.setattr(sou, "resolve_scene_owner_uid",
                        lambda repo, scene, candidates=(), preferred_uid=None: "",
                        raising=True)
    assert ep._scene_user_id(REPO, "#101", "issue_bot", scene_id="scene-a") == 0