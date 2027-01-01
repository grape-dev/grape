import datetime
import json

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import engine_select as es
from src.domains.runtime.engine import service as svc
from src.domains.runtime.engine import repo_dispatch_policy as policy

_REAL_PROBE_REPO_PRIVACY = policy._probe_repo_privacy


PRIV_REPO = "7926priv/repo"
PUB_REPO = "7926pub/repo"
UNKNOWN_REPO = "7926unknown/repo"


def _privacy_payload(repo):
    if "7926priv" in str(repo):
        return {"private": True}
    if "7926pub" in str(repo):
        return {"private": False}
    if "7926unknown" in str(repo):
        raise RuntimeError("vcs unavailable")
    if "7926err" in str(repo):
        return {"error": "HTTP 500"}
    if "7926empty" in str(repo):
        return {}
    if "7926vispriv" in str(repo):
        return {"visibility": "private"}
    if "7926internal" in str(repo):
        return {"visibility": "internal"}
    return {"visibility": "public"}


@pytest.fixture
def privacy_stub(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    monkeypatch.setattr(mgmt_public, "repo_token_with_refresh",
                        lambda rk: "" if "7926notoken" in str(rk) else "tok-7926")

    def _fake_repo_info(self, timeout=5):
        return _privacy_payload(f"{self.owner}/{self.repo}")

    monkeypatch.setattr(
        "src.domains.runtime.vcs.api_client.VcsApiClient.get_repo_info",
        _fake_repo_info)
    policy.clear_privacy_cache()


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
    # Test-only explicit config for deterministic caching behavior; production
    # requires these env vars (unset => cache disabled, see pending-values.md).
    monkeypatch.setenv("GRAPE_REPO_PRIVACY_TTL_SECONDS", "60")
    monkeypatch.setenv("GRAPE_REPO_PRIVACY_NEGATIVE_TTL_SECONDS", "5")
    monkeypatch.setenv("GRAPE_REPO_PRIVACY_CACHE_MAX", "4096")
    monkeypatch.setenv("GRAPE_REPO_PRIVACY_PROBE_TIMEOUT_SECONDS", "5")
    monkeypatch.setattr(policy, "_probe_repo_privacy", _REAL_PROBE_REPO_PRIVACY)
    policy.clear_privacy_cache()
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "devops_agent_session", "agent_runtimes",
                  "runtime_credentials", "devops_pipeline_scene", "user_repos",
                  "engine_capabilities", "task_messages"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE '%7926priv/%' "
                          f"OR repo_key LIKE '%7926pub/%' OR repo_key LIKE '%7926unknown/%'")
            except Exception:
                pass
        try:
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'p7926-%'")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'p7926-%'")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key LIKE '%7926%'")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id NOT IN "
                      "(SELECT id FROM agent_runtimes)")
        except Exception:
            pass
        db.commit()
    yield
    policy.clear_privacy_cache()
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "devops_agent_session", "agent_runtimes",
                  "runtime_credentials", "devops_pipeline_scene", "user_repos",
                  "engine_capabilities", "task_messages"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE '%7926priv/%' "
                          f"OR repo_key LIKE '%7926pub/%' OR repo_key LIKE '%7926unknown/%'")
            except Exception:
                pass
        try:
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'p7926-%'")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'p7926-%'")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key LIKE '%7926%'")
        except Exception:
            pass
        try:
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id NOT IN "
                      "(SELECT id FROM agent_runtimes)")
        except Exception:
            pass
        db.commit()


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _mk_cred(name, scope="global", owner_id="", owner_name="tester"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, "
            "owner_id, owner_name, status) VALUES (?,?,?,?,?,?, 'active')",
            ("p7926h" + name, name, "dev-" + name, scope, owner_id, owner_name))
        cid = c.lastrowid
        db.commit()
        return cid


def _mk_engine(name, *, credential_id, scope="global", owner_id="", status="online",
               healthy=1, installed=1, tag="all"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, "
            "installed, last_seen_at, scope, owner_id) VALUES (?,?,?,?,?,?,?,?,?)",
            (name, name, credential_id, status, healthy, installed, _now(), scope, owner_id))
        rid = c.lastrowid
        c.execute(
            "INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, ?, 1)",
            (rid, tag))
        db.commit()
        return rid


def _mk_scene(scene_id, agent_type, engine_ids, repo_key, selector=None):
    node = {"id": agent_type, "tag": agent_type, "skill": "test-skill",
            "mode": "emit", "next": "done", "handoff": "complete",
            "engine_runtime_ids": engine_ids}
    if selector is not None:
        node.pop("engine_runtime_ids", None)
        node["engine_selector"] = selector
    from src.domains.mgmt.pipeline_config import create_custom_scene
    create_custom_scene(scene_id=scene_id, name=scene_id, description="",
                        repo_key=repo_key, nodes=[node])


def test_privacy_source_real_vcs_visibility_and_fail_closed(privacy_stub):
    assert policy.repo_privacy_state(PUB_REPO) is False
    assert policy.repo_is_private(PUB_REPO) is False
    assert policy.repo_privacy_state(PRIV_REPO) is True
    assert policy.repo_is_private(PRIV_REPO) is True
    assert policy.repo_is_private("7926vispriv/repo") is True
    assert policy.repo_is_private("7926internal/repo") is True
    assert policy.repo_is_private("7926unknown/repo") is True
    assert policy.repo_is_private("7926err/repo") is True
    assert policy.repo_is_private("7926empty/repo") is True
    assert policy.repo_is_private("7926notoken/repo") is True


def test_privacy_cache_and_clear(privacy_stub, monkeypatch):
    calls = []

    def _counting(self, timeout=5):
        calls.append(1)
        return {"private": False}

    monkeypatch.setattr(
        "src.domains.runtime.vcs.api_client.VcsApiClient.get_repo_info", _counting)
    policy.clear_privacy_cache()
    assert policy.repo_is_private(PUB_REPO) is False
    assert policy.repo_is_private(PUB_REPO) is False
    assert len(calls) == 1
    policy.clear_privacy_cache()
    assert policy.repo_is_private(PUB_REPO) is False
    assert len(calls) == 2


def test_private_repo_unbound_pool_fail_closed(privacy_stub):
    _mk_scene("s7926-unbound", "coding", [], PRIV_REPO)
    out = {}
    assert es.get_scene_pool_engine_ids("s7926-unbound", "coding", repo_key=PRIV_REPO,
                                       user_id=1, source_out=out) is None
    assert out.get("private_repo_reason") == "private_repo_unbound_engine"


def test_private_repo_bound_excludes_public_worker(privacy_stub):
    public_eng = _mk_engine("p7926-public", credential_id=_mk_cred("pub"))
    owner_cred = _mk_cred("own", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-ded", credential_id=owner_cred, scope="user", owner_id="1")
    _mk_scene("s7926-mix", "coding", [public_eng, dedicated], PRIV_REPO)
    pool = es.get_scene_pool_engine_ids("s7926-mix", "coding", repo_key=PRIV_REPO, user_id=1)
    assert json.loads(pool) == [dedicated]

    _mk_scene("s7926-pubonly", "coding", [public_eng], PRIV_REPO)
    assert es.get_scene_pool_engine_ids("s7926-pubonly", "coding",
                                       repo_key=PRIV_REPO, user_id=1) is None


def test_private_repo_pick_engine_no_public_fallback(privacy_stub):
    public_eng = _mk_engine("p7926-pubfb", credential_id=_mk_cred("pubfb"))
    _mk_scene("s7926-pfb", "coding", [], PRIV_REPO)
    assert es.pick_engine(PRIV_REPO, "coding", fallback_runtime_id=public_eng,
                          scene_id="s7926-pfb", user_id=1) is None
    _mk_scene("s7926-pubonly2", "coding", [public_eng], PRIV_REPO)
    assert es.pick_engine(PRIV_REPO, "coding", fallback_runtime_id=public_eng,
                          scene_id="s7926-pubonly2", user_id=1) is None
    assert es.pick_engine(PUB_REPO, "coding", fallback_runtime_id=public_eng,
                          scene_id="s7926-pubonly2", user_id=1) == public_eng
    assert es.pick_engine(UNKNOWN_REPO, "coding", fallback_runtime_id=public_eng,
                          scene_id="s7926-pubonly2", user_id=1) is None


def test_private_repo_selector_rejects_public_worker(privacy_stub):
    public_eng = _mk_engine("p7926-selpub", credential_id=_mk_cred("selpub"))
    owner_cred = _mk_cred("selown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-selded", credential_id=owner_cred, scope="user", owner_id="1")
    from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags
    with db_lock:
        c = db.cursor()
        for rid, scope in ((public_eng, "global"), (dedicated, "user")):
            sync_derived_agent_tags(c, rid, "opencode", scope, "[]")
        db.commit()
    sel = {"tags": ["engine:opencode"]}
    matched, dropped = es.selector_candidate_engines(
        sel, "coding", repo_key=PRIV_REPO, user_id=1)
    assert [m["runtime_id"] for m in matched] == [dedicated]
    assert any(d["reason"] == "private_repo_public_worker_forbidden" for d in dropped)

    sel_only_pub = {"tags": ["scope:global"]}
    reason = es.selector_enqueue_failure_reason(
        sel_only_pub, "coding", repo_key=PRIV_REPO, user_id=1)
    assert "private_repo_public_worker_forbidden" in reason


def test_private_repo_legacy_selector_dispatch_uses_dedicated(privacy_stub):
    public_eng = _mk_engine("p7926-legpub", credential_id=_mk_cred("legpub"))
    owner_cred = _mk_cred("legown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-legded", credential_id=owner_cred, scope="user", owner_id="1")
    from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags
    with db_lock:
        c = db.cursor()
        for rid, scope in ((public_eng, "global"), (dedicated, "user")):
            sync_derived_agent_tags(c, rid, "opencode", scope, "[]")
        db.commit()
    _mk_scene("s7926-legsel", "coding", [], PRIV_REPO,
              selector={"tags": ["engine:opencode"]})
    assert es.pick_engine(PRIV_REPO, "coding", scene_id="s7926-legsel",
                          user_id=1) == dedicated
    _mk_scene("s7926-legselpub", "coding", [], PRIV_REPO,
              selector={"tags": ["scope:global"]})
    assert es.pick_engine(PRIV_REPO, "coding", scene_id="s7926-legselpub",
                          user_id=1) is None


def test_private_repo_directive_and_claim_reject_public_worker(privacy_stub):
    public_eng = _mk_engine("p7926-dirpub", credential_id=_mk_cred("dirpub"))
    d = es.resolve_directive_engine({"runtime_id": public_eng}, PRIV_REPO, "coding",
                                    user_id=1)
    assert d["hit"] is False
    assert d["reason"] == "private_repo_public_worker_forbidden"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, pool_engine_ids, pool_tag, "
            "agent_session_id, issue_session_id, created_at, agent_type, repo_key, user_id, prompt) "
            "VALUES ('t7926-a', 'queued', 0, '[%d]', 'coding', 's1', 'is1', ?, 'coding', ?, 1, 'p')"
            % public_eng, (_now(), PRIV_REPO))
        c.execute("INSERT INTO engine_capabilities (runtime_id, tag, enabled) "
                  "VALUES (?, 'coding', 1)", (public_eng,))
        db.commit()
    assert svc.claim_by_tag("coding", public_eng) is None
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id='t7926-a'").fetchone()
    assert row[0] == "queued"


def test_private_repo_claim_entry_rejects_public_allows_dedicated(privacy_stub, monkeypatch):
    public_eng = _mk_engine("p7926-clm-public", credential_id=_mk_cred("clmpub"),
                            tag="coding")
    owner_cred = _mk_cred("clmown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-clm-ded", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="coding")
    _mk_scene("s7926-claim", "coding", [dedicated], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda *a, **k: "s7926-claim")
    task_id = "t7926-claim"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, pool_engine_ids, "
            "pool_agent_type, pool_tag, agent_session_id, issue_session_id, created_at, "
            "event_seq, agent_type, repo_key, user_id, prompt) "
            "VALUES (?, 'queued', 0, ?, 'coding', 'coding', 's1', 'is1', ?, 901, "
            "'coding', ?, 1, 'p')",
            (task_id, json.dumps([public_eng, dedicated]), _now(), PRIV_REPO))
        db.commit()
    assert svc.claim(public_eng, expected_task_id=task_id, expected_event_seq=901) is None
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    assert row[0] == "queued"
    claimed = svc.claim(dedicated, expected_task_id=task_id, expected_event_seq=901)
    assert claimed is not None and claimed["id"] == task_id


def test_private_repo_redispatch_snapshot_pool_filters_unauthorized(privacy_stub, monkeypatch):
    from src.domains.runtime.routes.events import _redispatch_pool_columns
    public_eng = _mk_engine("p7926-rpub", credential_id=_mk_cred("rpub"), tag="coding")
    local_eng = _mk_engine("p7926-rlocal", credential_id=0, tag="coding")
    owner_cred = _mk_cred("rown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-rded", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="coding")
    _mk_scene("s7926-rsnap", "coding", [dedicated], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-rsnap", 1))

    def _scene_read_back(*a, **k):
        raise RuntimeError("scene read back")

    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.get_scene_engine_selector",
        _scene_read_back)
    old = {"repo_key": PRIV_REPO, "issue_id": "#7926", "agent_type": "coding",
           "pool_engine_ids": json.dumps([public_eng, local_eng, dedicated]),
           "pool_selector": ""}
    ids, _uids, sel, scene_id, uid, auth = _redispatch_pool_columns(old)
    assert json.loads(ids) == [dedicated]
    old_public = dict(old, pool_engine_ids=json.dumps([public_eng, local_eng]))
    ids2, _u2, _sel2, _sid2, _uid2, _auth2 = _redispatch_pool_columns(old_public)
    assert ids2 is None
    old_pub = dict(old, repo_key=PUB_REPO,
                   pool_engine_ids=json.dumps([public_eng, local_eng, dedicated]))
    ids3, _u3, _sel3, _sid3, _uid3, _auth3 = _redispatch_pool_columns(old_pub)
    assert json.loads(ids3) == [public_eng, local_eng, dedicated]

def test_private_repo_redispatch_running_plugin_filters_pool_and_local(privacy_stub, monkeypatch):
    from types import SimpleNamespace
    from src.domains.runtime.pipeline.redispatch_flow import (
        _redispatch_running_plugin_switch,
    )
    public_eng = _mk_engine("p7926-rpp", credential_id=_mk_cred("rpp"), tag="coding")
    local_eng = _mk_engine("p7926-rpl", credential_id=0, tag="coding")
    owner_cred = _mk_cred("rpo", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-rpd", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="coding")
    _mk_scene("s7926-rp-loop", "coding", [dedicated], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-rp-loop", 1))

    def _mk_task(tid, pool_ids, rid):
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO agent_tasks (id, status, runtime_id, pool_tag, pool_engine_ids, "
                "pool_selector, repo_key, user_id, agent_type, created_at, agent_session_id, "
                "issue_session_id, prompt) "
                "VALUES (?, 'running', ?, 'coding', ?, '', ?, 1, 'coding', ?, 's1', 'is1', 'p')",
                (tid, rid, json.dumps(pool_ids), PRIV_REPO, _now()))
            db.commit()

    _mk_task("t7926-rp-pub", [public_eng, local_eng], public_eng)
    state = SimpleNamespace(_is_plugin=True, task_id="t7926-rp-pub", seq=79261,
                            db=db, db_lock=db_lock, refresh_binding=False,
                            _effective_engine_id=0)
    _redispatch_running_plugin_switch(state)
    with db_lock:
        row = db.cursor().execute(
            "SELECT runtime_id FROM agent_tasks WHERE id='t7926-rp-pub'").fetchone()
    assert row[0] == 0

    _mk_task("t7926-rp-ded", [public_eng, local_eng, dedicated], public_eng)
    state = SimpleNamespace(_is_plugin=True, task_id="t7926-rp-ded", seq=79262,
                            db=db, db_lock=db_lock, refresh_binding=False,
                            _effective_engine_id=0)
    _redispatch_running_plugin_switch(state)
    with db_lock:
        row = db.cursor().execute(
            "SELECT runtime_id FROM agent_tasks WHERE id='t7926-rp-ded'").fetchone()
    assert row[0] == dedicated


def test_privacy_unknown_negative_cached(privacy_stub, monkeypatch):
    calls = []

    def _probe_fail(self, timeout=5):
        calls.append(1)
        raise RuntimeError("vcs down")

    monkeypatch.setattr(
        "src.domains.runtime.vcs.api_client.VcsApiClient.get_repo_info", _probe_fail)
    policy.clear_privacy_cache()
    assert policy.repo_is_private("7926unknown/repo") is True
    assert policy.repo_is_private("7926unknown/repo") is True
    assert len(calls) == 1


def test_private_repo_local_only_redispatch_rejects_unauthorized_original_engine(privacy_stub):
    from types import SimpleNamespace
    from src.domains.runtime.pipeline.redispatch_flow import (
        _redispatch_local_only_prepare,
    )
    public_eng = _mk_engine("p7926-lo-pub", credential_id=_mk_cred("lobpub"),
                            tag="coding")
    old = {"id": "t7926-lo", "runtime_id": public_eng, "repo_key": PRIV_REPO,
           "user_id": 1, "status": "running", "agent_type": "coding",
           "issue_id": "#7926", "skill": "s", "skill_id": 0, "prompt": "p",
           "account": "", "event_type": "issue_opened"}
    state = SimpleNamespace(
        seq=79261, local_only=True, task_id="t7926-lo",
        evt={"repo_key": PRIV_REPO, "issue_id": "#7926",
             "agent_type": "coding", "payload": {}},
        refresh_binding=False, db_lock=db_lock, db=db,
        get_task=lambda tid: dict(old), user={"username": "tester"},
        _evt_row_type="", _orig_rid=0,
    )
    with pytest.raises(Exception) as exc:
        _redispatch_local_only_prepare(state)
    assert getattr(exc.value, "status_code", 0) == 409
    assert "private_repo_public_worker_forbidden" in str(
        getattr(exc.value, "detail", exc.value))


def test_private_repo_recommend_broadcast_filters_public_and_keeps_dedicated(privacy_stub):
    from src.domains.runtime.pipeline.event_pipeline import (
        _recommend_broadcast_pool_ids,
    )
    public_eng = _mk_engine("p7926-rec-pub", credential_id=_mk_cred("recpub"))
    owner_cred = _mk_cred("recown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated_opencode = _mk_engine("p7926-rec-ded-oc", credential_id=owner_cred,
                                    scope="user", owner_id="1")
    dedicated_work = _mk_engine("workagent-7926", credential_id=owner_cred,
                                scope="user", owner_id="1")
    unbound_authorized = _mk_engine("p7926-rec-unbound", credential_id=owner_cred,
                                    scope="user", owner_id="1")
    allowed, reason, dropped = _recommend_broadcast_pool_ids(
        PRIV_REPO, json.dumps([dedicated_work, dedicated_opencode]),
        [public_eng, unbound_authorized], user_id=1)
    assert set(allowed) == {dedicated_opencode, dedicated_work}
    assert public_eng not in allowed
    assert unbound_authorized not in allowed
    assert reason == ""
    assert dropped == []

    allowed2, reason2, dropped2 = _recommend_broadcast_pool_ids(
        PRIV_REPO, json.dumps([public_eng]), [dedicated_opencode], user_id=1)
    assert allowed2 == []
    assert reason2 == "private_repo_public_worker_forbidden"
    assert any(d["runtime_id"] == public_eng for d in dropped2)

    allowed3, reason3, _ = _recommend_broadcast_pool_ids(
        PRIV_REPO, None, [dedicated_opencode], user_id=1)
    assert allowed3 == []
    assert reason3 == "private_repo_unbound_engine"


def test_private_repo_plugin_pick_engine_requires_dedicated(privacy_stub, monkeypatch):
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline.is_plugin_mode", lambda: True)
    public_eng = _mk_engine("p7926-plug-pub", credential_id=_mk_cred("plugpub"))
    _mk_scene("s7926-plug-pubonly", "coding", [public_eng], PRIV_REPO)
    assert es.pick_engine(PRIV_REPO, "coding", scene_id="s7926-plug-pubonly",
                          user_id=1) is None

    owner_cred = _mk_cred("plugown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-plug-ded", credential_id=owner_cred,
                           scope="user", owner_id="1")
    _mk_scene("s7926-plug-mixed", "coding", [public_eng, dedicated], PRIV_REPO)
    assert es.pick_engine(PRIV_REPO, "coding", scene_id="s7926-plug-mixed",
                          user_id=1) == 0
    _mk_scene("s7926-plug-unbound", "coding", [], PRIV_REPO)
    assert es.pick_engine(PRIV_REPO, "coding", scene_id="s7926-plug-unbound",
                          user_id=1) is None


def test_autopilot_task_pool_filters_public_workers(privacy_stub):
    public_cred = _mk_cred("apub")
    owner_cred = _mk_cred("aown", scope="user", owner_id="1", owner_name="7926priv")
    public_eng = _mk_engine("p7926-ap-pub", credential_id=public_cred, tag="coding")
    dedicated = _mk_engine("p7926-ap-ded", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="coding")
    _mk_scene("s7926-ap-mix", "coding", [public_eng, dedicated], PRIV_REPO)
    ids, reason, _ = es.private_repo_scene_pool_ids(
        "s7926-ap-mix", "coding", PRIV_REPO, user_id=1)
    assert ids == [dedicated]
    assert reason == ""
    _mk_scene("s7926-ap-pubonly", "coding", [public_eng], PRIV_REPO)
    ids2, reason2, _ = es.private_repo_scene_pool_ids(
        "s7926-ap-pubonly", "coding", PRIV_REPO, user_id=1)
    assert ids2 == []
    assert reason2 == "private_repo_public_worker_forbidden"
    _mk_scene("s7926-ap-unbound", "coding", [], PRIV_REPO)
    ids3, reason3, _ = es.private_repo_scene_pool_ids(
        "s7926-ap-unbound", "coding", PRIV_REPO, user_id=1)
    assert ids3 == []
    assert reason3 == "private_repo_unbound_engine"


def test_private_repo_session_default_engine_fail_closed(privacy_stub, monkeypatch):
    from src.api import session_store
    public_eng = _mk_engine("p7926-sess-pub", credential_id=_mk_cred("sesspub"),
                            tag="coding")
    _mk_scene("s7926-sess-pub", "coding", [public_eng], PRIV_REPO)
    monkeypatch.setattr(session_store, "get_issue_scene",
                        lambda rk, issue: ("s7926-sess-pub", 1))
    import src.domains.mgmt.user.db as user_db
    monkeypatch.setattr(user_db, "get_runtime_id_by_name",
                        lambda backend: public_eng)
    monkeypatch.setattr(user_db, "ensure_default_backend",
                        lambda backend: public_eng)
    session_store.get_or_create_agent_session(PRIV_REPO, "coding", "opencode")
    with db_lock:
        row = db.cursor().execute(
            "SELECT runtime_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
            (PRIV_REPO, "coding")).fetchone()
    assert row and (row[0] or 0) == 0

    owner_cred = _mk_cred("sessown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-sess-ded", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="coding")
    _mk_scene("s7926-sess-ded", "coding", [dedicated], PRIV_REPO)
    monkeypatch.setattr(session_store, "get_issue_scene",
                        lambda rk, issue: ("s7926-sess-ded", 1))
    with db_lock:
        db.cursor().execute(
            "DELETE FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
            (PRIV_REPO, "coding"))
        db.commit()
    session_store.get_or_create_agent_session(PRIV_REPO, "coding", "opencode")
    with db_lock:
        row = db.cursor().execute(
            "SELECT runtime_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
            (PRIV_REPO, "coding")).fetchone()
    assert row and row[0] == dedicated

def test_private_repo_unavailable_reason_codes(privacy_stub):
    owner_cred = _mk_cred("offown", scope="user", owner_id="1", owner_name="7926priv")
    offline_eng = _mk_engine("p7926-offline", credential_id=owner_cred, scope="user",
                             owner_id="1", status="offline")
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) "
            "VALUES (?, 'label:p7926off', 1)", (offline_eng,))
        db.commit()
    reason = es.selector_enqueue_failure_reason(
        {"tags": ["label:p7926off"]}, "coding", repo_key=PRIV_REPO, user_id=1)
    assert "private_repo_dedicated_unavailable" in reason
    _mk_scene("s7926-offline", "coding", [offline_eng], PRIV_REPO)
    diag = es.scene_binding_stage("s7926-offline", "coding", repo_key=PRIV_REPO,
                                  user_id=1)
    assert diag["stage"] == "all_offline"
    assert diag["reason_code"] == "private_repo_dedicated_unavailable"
    msg = es.scene_dispatch_failure_reason("s7926-offline", "coding", repo_key=PRIV_REPO,
                                           user_id=1)
    assert "private_repo_dedicated_unavailable" in msg



def test_private_repo_mixed_dropped_reason_prefers_unavailable(privacy_stub):
    public_eng = _mk_engine("p7926-mix-pub", credential_id=_mk_cred("mixpub"))
    owner_cred = _mk_cred("mixown", scope="user", owner_id="1", owner_name="7926priv")
    offline_ded = _mk_engine("p7926-mix-off", credential_id=owner_cred, scope="user",
                             owner_id="1", status="offline")
    for rid in (public_eng, offline_ded):
        with db_lock:
            c = db.cursor()
            c.execute("INSERT OR IGNORE INTO engine_capabilities "
                      "(runtime_id, tag, enabled) VALUES (?, 'label:p7926mix', 1)", (rid,))
            db.commit()
    reason = es.selector_enqueue_failure_reason(
        {"tags": ["label:p7926mix"]}, "coding", repo_key=PRIV_REPO, user_id=1)
    assert "private_repo_dedicated_unavailable" in reason
    assert "private_repo_public_worker_forbidden" not in reason
    assert policy.private_repo_dropped_reason([
        {"reason": "private_repo_public_worker_forbidden"},
        {"reason": "offline"},
    ]) == "private_repo_dedicated_unavailable"
    assert policy.private_repo_dropped_reason([]) == "private_repo_unbound_engine"
    ids, guard_reason, dropped = policy.private_repo_guard_ids(
        [999999], PRIV_REPO, user_id=1)
    assert ids == []
    assert guard_reason == "private_repo_dedicated_unavailable"
    assert dropped and dropped[0]["reason"] == "private_repo_dedicated_unavailable"


def test_private_repo_failure_reason_query_error_is_unavailable(privacy_stub, monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(es, "get_scene_engine_selector", _boom)
    assert es.private_repo_failure_reason(
        "s7926-query-err", "coding", repo_key=PRIV_REPO, user_id=1
    ) == "private_repo_dedicated_unavailable"


def test_private_repo_loop_binding_required_for_directive_local_only_and_claim(privacy_stub, monkeypatch):
    owner_cred = _mk_cred("loopown", scope="user", owner_id="1", owner_name="7926priv")
    bound_eng = _mk_engine("p7926-loop-bound", credential_id=owner_cred,
                           scope="user", owner_id="1", tag="coding")
    unbound_eng = _mk_engine("p7926-loop-unbound", credential_id=owner_cred,
                             scope="user", owner_id="1", tag="coding")
    _mk_scene("s7926-loop", "coding", [bound_eng], PRIV_REPO)
    _mk_scene("s7926-loop-empty", "coding", [], PRIV_REPO)

    hit = es.resolve_directive_engine(
        {"runtime_id": bound_eng}, PRIV_REPO, "coding", user_id=1,
        scene_id="s7926-loop")
    assert hit["hit"] is True and hit["runtime_id"] == bound_eng
    miss = es.resolve_directive_engine(
        {"runtime_id": unbound_eng}, PRIV_REPO, "coding", user_id=1,
        scene_id="s7926-loop")
    assert miss["hit"] is False
    assert miss["reason"] == "private_repo_unbound_engine"
    miss_empty = es.resolve_directive_engine(
        {"runtime_id": unbound_eng}, PRIV_REPO, "coding", user_id=1,
        scene_id="s7926-loop-empty")
    assert miss_empty["hit"] is False
    assert miss_empty["reason"] == "private_repo_unbound_engine"

    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-loop", 1))
    from types import SimpleNamespace
    from src.domains.runtime.pipeline.redispatch_flow import (
        _redispatch_local_only_prepare,
    )
    old = {"id": "t7926-loop-lo", "runtime_id": unbound_eng, "repo_key": PRIV_REPO,
           "user_id": 1, "status": "running", "agent_type": "coding",
           "issue_id": "#7926", "skill": "s", "skill_id": 0, "prompt": "p",
           "account": "", "event_type": "issue_opened"}
    state = SimpleNamespace(
        seq=79262, local_only=True, task_id="t7926-loop-lo",
        evt={"repo_key": PRIV_REPO, "issue_id": "#7926",
             "agent_type": "coding", "payload": {}},
        refresh_binding=False, db_lock=db_lock, db=db,
        get_task=lambda tid: dict(old), user={"username": "tester"},
        _evt_row_type="", _orig_rid=0,
    )
    with pytest.raises(Exception) as exc:
        _redispatch_local_only_prepare(state)
    assert getattr(exc.value, "status_code", 0) == 409
    assert "private_repo_unbound_engine" in str(getattr(exc.value, "detail", exc.value))

    from src.domains.runtime.event_store import append_event
    seq = append_event(
        repo_key=PRIV_REPO, event_type="a2a_event", title="loop claim",
        issue_id="#7926", source="a2a", agent_type="coding", actor="tester",
        summary="loop claim", payload={}, status="pending", scene_id="s7926-loop")
    task_id = "t7926-loop-claim"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, pool_engine_ids, "
            "pool_agent_type, pool_tag, agent_session_id, issue_session_id, "
            "created_at, event_seq, agent_type, repo_key, user_id, prompt) "
            "VALUES (?, 'queued', ?, '', 'coding', 'coding', 's1', 'is1', ?, ?, "
            "'coding', ?, 1, 'p')",
            (task_id, unbound_eng, _now(), seq, PRIV_REPO))
        db.commit()
    assert svc.claim(unbound_eng, expected_task_id=task_id,
                     expected_event_seq=seq) is None
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    assert row[0] == "queued"


def test_private_repo_a2a_direct_fallback_blocked(privacy_stub, monkeypatch):
    owner_cred = _mk_cred("a2adown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-a2a-ded", credential_id=owner_cred,
                           scope="user", owner_id="1", tag="qa")
    _mk_scene("s7926-a2a", "qa", [dedicated], PRIV_REPO)
    from src.domains.runtime.event_store import append_event
    seq = append_event(
        repo_key=PRIV_REPO, event_type="a2a_event", title="A2A qa",
        issue_id="#7926", source="a2a", agent_type="qa", actor="tester",
        summary="a2a", payload={"issue_number": "7926", "repository": PRIV_REPO},
        status="pending")
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.pick_engine",
                        lambda *a, **k: dedicated)
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.engine_name",
                        lambda rid: "opencode")
    monkeypatch.setattr("src.domains.runtime.engine.service.runtime_execution_kind",
                        lambda *a, **k: "direct")
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode",
                        lambda: False)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-a2a", 1))
    started = []
    monkeypatch.setattr("src.domains.runtime.engine.direct_executor.start_direct_agent",
                        lambda *a, **k: started.append((a, k)))
    import src.domains.runtime.a2a_dispatch as a2ad
    res = a2ad.run_a2a_dispatch(
        PRIV_REPO, seq, "qa",
        {"type": "a2a_event", "issue_id": "#7926", "payload": {"issue_number": "7926"}},
        skill_name="qa", issue_number="7926", repository=PRIV_REPO,
        queue_explicit=True,
    )
    assert res.get("status") == "failed", res
    assert res.get("error_code") == "private_repo_dedicated_unavailable"
    assert started == []
    with db_lock:
        row = db.cursor().execute(
            "SELECT status, result FROM events WHERE seq=?", (seq,)).fetchone()
    assert row and row[0] == "failed"
    assert "private_repo_dedicated_unavailable" in (row[1] or "")


def test_private_repo_autopilot_direct_fallback_blocked(privacy_stub, monkeypatch, tmp_path):
    from src.domains.runtime.engine import scheduler
    owner_cred = _mk_cred("apdirect", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-ap-direct-ded", credential_id=owner_cred,
                           scope="user", owner_id="1", tag="coding")
    _mk_scene("s7926-ap-direct", "issue", [dedicated], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda *a, **k: "s7926-ap-direct")
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.pick_engine",
                        lambda *a, **k: dedicated)
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.engine_name",
                        lambda rid: "opencode")
    monkeypatch.setattr("src.domains.runtime.engine.instances.runtime_instance_name",
                        lambda rid: "inst-1")
    monkeypatch.setattr("src.domains.runtime.engine.service.runtime_execution_kind",
                        lambda *a, **k: "direct")
    executed = []
    monkeypatch.setattr(scheduler, "_execute_autopilot_direct",
                        lambda *a, **k: executed.append("direct"))
    monkeypatch.setattr(scheduler, "_execute_autopilot_remote",
                        lambda *a, **k: executed.append("remote"))
    results = []
    monkeypatch.setattr(
        scheduler, "_update_execution_result",
        lambda exec_id, status, **kw: results.append((exec_id, status, kw)))
    task = {"id": 7926, "skill_name": "coding-skill", "created_by": 1,
            "engine_runtime_ids": ""}
    scheduler._execute_autopilot_agent(PRIV_REPO, task, 794026)
    assert executed == []
    assert results and results[-1][1] == "failed"
    assert results[-1][2].get("error_code") == "PRIVATE_REPO_NO_DEDICATED_ENGINE"
    assert "private_repo_dedicated_unavailable" in results[-1][2].get("error", "")


def test_private_repo_vod_direct_fallback_blocked(privacy_stub, monkeypatch):
    import asyncio
    from src.domains.runtime.im import vod_handler_async as vod
    owner_cred = _mk_cred("voddirect", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-vod-direct-ded", credential_id=owner_cred,
                           scope="user", owner_id="1", tag="vod")
    _mk_scene("s7926-vod", "vod", [dedicated], PRIV_REPO)
    _tok = type("_Tok", (), {"token": "tk_fake", "level": "bot"})()
    monkeypatch.setattr("src.kernel.token_service.resolve_repo_token",
                        lambda rk: _tok)
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.pick_engine",
                        lambda *a, **k: dedicated)
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.engine_name",
                        lambda rid: "opencode")
    monkeypatch.setattr(vod, "runtime_execution_kind", lambda *a, **k: "direct")
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-vod", 1))
    monkeypatch.setattr(vod, "WORKSPACE_DIR", "/tmp/opencode")
    consumed = []

    async def _fake_consume(*a, **k):
        consumed.append(1)
        yield ("done", {"exit_code": 0, "text": "LOCAL", "oc_session_id": "s"})

    monkeypatch.setattr(vod, "consume_stream_async", _fake_consume)
    agent_session = {"backend": "opencode", "skill": "vod", "skill_id": 0,
                     "repo_gitcode_token": ""}
    conv = {"id": 0, "runtime_session_id": ""}
    evt = {"type": "vod_signal", "issue_id": "#7926",
           "payload": {"im_chat_id": "chat_v1"}}
    reply = asyncio.run(vod._execute_vod_agent(PRIV_REPO, agent_session, conv, evt))
    assert "private_repo_dedicated_unavailable" in reply
    assert "禁止降级本机直跑" in reply
    assert consumed == []


def test_private_repo_real_query_exception_reports_unavailable(privacy_stub, monkeypatch):
    _mk_scene("s7926-qerr", "coding", [], PRIV_REPO)
    import src.domains.mgmt.pipeline_config as pc

    def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(pc, "get_pipeline_config", _boom)
    diag = es.scene_binding_stage("s7926-qerr", "coding", repo_key=PRIV_REPO,
                                  user_id=1)
    assert diag["stage"] == "query_failed"
    assert diag["reason_code"] == "private_repo_dedicated_unavailable"
    assert es.private_repo_failure_reason(
        "s7926-qerr", "coding", repo_key=PRIV_REPO,
        user_id=1) == "private_repo_dedicated_unavailable"
    ids, reason, _ = es.private_repo_scene_pool_ids(
        "s7926-qerr", "coding", PRIV_REPO, user_id=1)
    assert ids == []
    assert reason == "private_repo_dedicated_unavailable"
    out = {}
    assert es.get_scene_pool_engine_ids(
        "s7926-qerr", "coding", repo_key=PRIV_REPO, user_id=1,
        source_out=out) is None
    assert out.get("private_repo_reason") == "private_repo_dedicated_unavailable"
    msg = es.scene_dispatch_failure_reason(
        "s7926-qerr", "coding", repo_key=PRIV_REPO, user_id=1)
    assert "stage=query_failed" in msg
    assert "private_repo_dedicated_unavailable" in msg


def test_private_repo_chat_direct_blocked(privacy_stub, monkeypatch):
    from src.domains.runtime.routes import chat as chat_route
    owner_cred = _mk_cred("chatown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-chat-ded", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="chat")
    local_eng = _mk_engine("p7926-chat-local", credential_id=0, scope="global",
                           owner_id="", tag="chat")
    public_cred = _mk_cred("chatpub")
    public_eng = _mk_engine("p7926-chat-pub", credential_id=public_cred, scope="global",
                            owner_id="", tag="chat")
    _mk_scene("s7926-chat", "chat", [dedicated], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda *a, **k: "s7926-chat")
    creds = {dedicated: owner_cred, local_eng: 0, public_eng: public_cred}
    monkeypatch.setattr(svc, "runtime_credential_id",
                        lambda rid=None: creds.get(rid, 0))
    monkeypatch.setattr(svc, "_remote_runtime_ready", lambda rid: True)
    monkeypatch.setattr(svc, "chat_target_claimable_reason", lambda rid: "")

    def _cfg(rid):
        return {"bound": True, "backend": "opencode", "runtime_id": rid, "reason": ""}

    user = {"id": 1, "username": "u"}
    monkeypatch.setattr(svc, "runtime_execution_kind", lambda *a, **k: "direct")
    direct = chat_route._resolve_chat_dispatch_target(_cfg(local_eng), user, PRIV_REPO)
    assert direct.rejected
    assert direct.error_code == "PRIVATE_REPO_NO_DEDICATED_ENGINE"
    assert direct.reason.startswith("private_repo_")
    monkeypatch.setattr(svc, "runtime_execution_kind", lambda *a, **k: "remote")
    allowed = chat_route._resolve_chat_dispatch_target(_cfg(dedicated), user, PRIV_REPO)
    assert not allowed.rejected
    assert allowed.runtime_id == dedicated
    assert allowed.kind == "remote"
    public = chat_route._resolve_chat_dispatch_target(_cfg(public_eng), user, PRIV_REPO)
    assert public.rejected
    assert public.reason == "private_repo_public_worker_forbidden"


def test_private_repo_im_chat_direct_fails_closed(privacy_stub, monkeypatch, tmp_path):
    import asyncio
    from src.domains.runtime.im import handler_async as im
    from src.domains.runtime.engine import engine_select
    owner_cred = _mk_cred("imown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-im-ded", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="chat")
    local_eng = _mk_engine("p7926-im-local", credential_id=0, scope="global",
                           owner_id="", tag="chat")
    _mk_scene("s7926-im", "chat", [dedicated], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda *a, **k: "s7926-im")
    monkeypatch.setattr(im, "get_user_id_by_app_id", lambda *a, **k: 1)
    monkeypatch.setattr(engine_select, "resolve_local_engine", lambda *a, **k: local_eng)
    monkeypatch.setattr(engine_select, "engine_name", lambda rid: "opencode")
    monkeypatch.setattr(im, "runtime_execution_kind", lambda *a, **k: "direct")
    monkeypatch.setattr(im, "_build_feishu_chat_prompt", lambda *a, **k: "prompt")
    monkeypatch.setattr("src.kernel.repo_key.workspace_repo_dir", lambda rk: str(tmp_path))
    monkeypatch.setattr("src.kernel.session_manager.add_message", lambda *a, **k: None)
    monkeypatch.setattr("src.kernel.session_manager.mark_task_processing_by_conversation",
                        lambda *a, **k: None)
    monkeypatch.setattr("src.api.deps.get_user_token_for_repo", lambda *a, **k: "")
    monkeypatch.setattr("src.domains.mgmt.public.get_grape_account_by_id",
                        lambda uid: {"username": "u"})
    monkeypatch.setattr(im, "update_session", lambda *a, **k: None)
    monkeypatch.setattr(im, "update_conversation", lambda *a, **k: None)
    consumed = []

    async def _fake_consume(*a, **k):
        consumed.append(1)
        yield ("done", {"text": "x", "exit_code": 0})

    monkeypatch.setattr(im, "consume_stream_async", _fake_consume)
    replies = []

    class _Egress:
        async def add_reaction(self, *a, **k):
            return None

        async def send_card_to_chat(self, ctx, chat_id, text, **kw):
            replies.append(text)

        async def reply_text(self, ctx, msg_id, text, **kw):
            replies.append(text)

        async def get_user_name(self, *a, **k):
            return ""

    ctx = type("Ctx", (), {"app_id": "app", "name": "feishu"})()
    parsed = {"sender_id": "s", "sender_open_id": "", "channel_type": "feishu",
              "message_type": "text"}
    conv = {"id": "c1", "runtime_session_id": ""}
    asyncio.run(im._process_chat_inner_async(
        ctx, _Egress(), parsed, "hi", PRIV_REPO, "7926priv/repo",
        "m1", "chat1", "sess1", [], "", "", False,
        bind_account="", exec_account="u", conv_id="", conv=conv,
        image_description="", repo_lock=None))
    assert consumed == []
    assert replies
    assert "private_repo_" in replies[0]


def test_synthetic_chat_repo_key_is_not_private(privacy_stub):
    assert policy.repo_is_private("chat:123") is False
    assert policy.repo_is_private("chat:123:alice") is False
    assert policy._is_synthetic_repo_key("chat:owner/repo") is False
    assert policy._is_synthetic_repo_key("chat:123:alice/evil") is False


def test_private_repo_claim_without_pool_resolves_task_loop_scene(privacy_stub, monkeypatch):
    owner_cred = _mk_cred("cnoown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-cno-ded", credential_id=owner_cred,
                           scope="user", owner_id="1", tag="chat")
    public_eng = _mk_engine("p7926-cno-pub", credential_id=_mk_cred("cnopub"),
                            tag="chat")
    _mk_scene("s7926-cno", "chat", [dedicated], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-cno", 1))
    task_id = "t7926-cno"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, pool_engine_ids, "
            "pool_agent_type, pool_tag, agent_session_id, issue_session_id, created_at, "
            "event_seq, agent_type, repo_key, issue_id, user_id, prompt) "
            "VALUES (?, 'queued', ?, '', 'chat', 'chat', 'chat:1', 'is1', ?, NULL, "
            "'chat', ?, '#7926', 1, 'p')",
            (task_id, dedicated, _now(), PRIV_REPO))
        db.commit()
    assert svc.claim(public_eng) is None
    claimed = svc.claim(dedicated)
    assert claimed is not None and claimed["id"] == task_id
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    assert row[0] == "running"


def test_private_repo_im_offline_fallback_revalidates_loop(privacy_stub, monkeypatch, tmp_path):
    import asyncio
    from src.domains.runtime.im import handler_async as im
    from src.domains.runtime.engine import engine_select
    from src.domains.runtime.engine import service as svc_mod
    owner_cred = _mk_cred("imfown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-imf-ded", credential_id=owner_cred,
                           scope="user", owner_id="1", tag="chat")
    public_cred = _mk_cred("imfpub")
    public_eng = _mk_engine("p7926-imf-pub", credential_id=public_cred,
                            scope="global", owner_id="", tag="chat")
    _mk_scene("s7926-imf", "chat", [dedicated], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-imf", 1))
    monkeypatch.setattr(im, "get_user_id_by_app_id", lambda *a, **k: 1)
    monkeypatch.setattr("src.kernel.session_manager.get_chat_config",
                        lambda *a, **k: {"runtime_id": dedicated, "backend": "opencode"})
    monkeypatch.setattr(engine_select, "engine_name", lambda rid: "opencode")
    monkeypatch.setattr(im, "runtime_execution_kind", lambda *a, **k: "remote")
    monkeypatch.setattr(im, "_build_feishu_chat_prompt", lambda *a, **k: "prompt")
    monkeypatch.setattr("src.kernel.repo_key.workspace_repo_dir", lambda rk: str(tmp_path))
    monkeypatch.setattr("src.kernel.session_manager.add_message", lambda *a, **k: None)
    monkeypatch.setattr("src.kernel.session_manager.mark_task_processing_by_conversation",
                        lambda *a, **k: None)
    monkeypatch.setattr("src.api.deps.get_user_token_for_repo", lambda *a, **k: "")
    monkeypatch.setattr("src.domains.mgmt.public.get_grape_account_by_id",
                        lambda uid: {"username": "u"})
    monkeypatch.setattr(im, "update_session", lambda *a, **k: None)
    monkeypatch.setattr(im, "update_conversation", lambda *a, **k: None)
    creds = {dedicated: owner_cred, public_eng: public_cred}
    monkeypatch.setattr(svc_mod, "runtime_credential_id",
                        lambda rid=None: creds.get(rid, 0))
    monkeypatch.setattr(svc_mod, "_remote_runtime_ready",
                        lambda rid: int(rid or 0) == public_eng)
    monkeypatch.setattr("src.kernel.session_manager._resolve_chat_runtime_id",
                        lambda backend: public_eng)
    enqueued = []
    monkeypatch.setattr(svc_mod, "enqueue_task",
                        lambda *a, **k: enqueued.append(k) or "t1")
    replies = []

    class _Egress:
        async def add_reaction(self, *a, **k):
            return None

        async def send_card_to_chat(self, ctx, chat_id, text, **kw):
            replies.append(text)

        async def reply_text(self, ctx, msg_id, text, **kw):
            replies.append(text)

        async def get_user_name(self, *a, **k):
            return ""

    ctx = type("Ctx", (), {"app_id": "app", "name": "feishu"})()
    parsed = {"sender_id": "s", "sender_open_id": "", "channel_type": "feishu",
              "message_type": "text"}
    conv = {"id": "c1", "runtime_session_id": "", "issue_number": 7926}
    asyncio.run(im._process_chat_inner_async(
        ctx, _Egress(), parsed, "hi", PRIV_REPO, "7926priv/repo",
        "m1", "chat1", "sess1", [], "", "", False,
        bind_account="", exec_account="u", conv_id="", conv=conv,
        image_description="", repo_lock=None))
    assert enqueued == []
    assert replies
    assert "private_repo_public_worker_forbidden" in replies[0]


def test_private_repo_chat_enqueue_keeps_repo_key_and_claim_checks_privacy(privacy_stub, monkeypatch, tmp_path):
    from src.domains.runtime.routes import chat as chat_route
    public_cred = _mk_cred("enqpub")
    public_eng = _mk_engine("p7926-enq-pub", credential_id=public_cred, tag="chat")
    owner_cred = _mk_cred("enqown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-enq-ded", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="chat")
    _mk_scene("s7926-enq", "chat", [dedicated], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda *a, **k: "s7926-enq")
    monkeypatch.setattr(chat_route, "_get_chat_config",
                        lambda uid: {"bound": True, "backend": "opencode",
                                     "runtime_id": dedicated, "reason": ""})
    monkeypatch.setattr(chat_route, "_resolve_chat_dispatch_target",
                        lambda cfg, user, repo_key, issue_id="": chat_route.ChatDispatchTarget(
                            backend="opencode", runtime_id=dedicated, kind="remote"))
    monkeypatch.setattr(chat_route, "get_conversation",
                        lambda cid: {"issue_number": 7926, "issue_id": ""})
    monkeypatch.setattr(chat_route, "get_messages", lambda *a, **k: [])
    monkeypatch.setattr(chat_route, "_get_acc", lambda *a, **k: {})
    monkeypatch.setattr(chat_route, "_engine_aware_session_gate",
                        lambda cfg, sid: (sid or "", False))
    monkeypatch.setattr(chat_route, "_build_chat_prompt_for",
                        lambda *a, **k: ("prompt", ""))
    monkeypatch.setattr(chat_route, "_get_chat_cwd", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(chat_route, "chat_session_env_extra", lambda *a, **k: {})
    monkeypatch.setattr(chat_route, "resolve_task_server_env", lambda *a, **k: {})
    monkeypatch.setattr("src.api.session_store.get_or_create_agent_session",
                        lambda *a, **k: {"id": "s-enq", "runtime_session_id": ""})
    enqueued = []
    monkeypatch.setattr(svc, "enqueue_task",
                        lambda *a, **k: enqueued.append(k) or "t7926-enq")
    result = chat_route._enqueue_chat(
        {"id": 1, "username": "u"}, "c-enq", "hi", PRIV_REPO, "chat", 0, "")
    assert result.get("task_id") == "t7926-enq"
    assert enqueued and enqueued[0]["repo_key"] == PRIV_REPO
    assert enqueued[0]["issue_id"] == "7926"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, pool_engine_ids, "
            "pool_agent_type, pool_tag, agent_session_id, issue_session_id, "
            "created_at, event_seq, agent_type, repo_key, user_id, prompt) "
            "VALUES ('t7926-enq', 'queued', 0, ?, 'chat', 'chat', 's-enq', "
            "'is-enq', ?, NULL, 'chat', ?, 1, 'p')",
            (enqueued[0]["pool_engine_ids"], _now(), enqueued[0]["repo_key"]))
        db.commit()
    assert svc._claim_private_repo_preflight(public_eng, ["t7926-enq"])[
        "t7926-enq"] == "private_repo_public_worker_forbidden"
    assert svc._claim_private_repo_preflight(dedicated, ["t7926-enq"])[
        "t7926-enq"] == ""


def test_private_repo_claim_pool_validates_current_loop_binding(privacy_stub, monkeypatch):
    owner_cred = _mk_cred("cloop", scope="user", owner_id="1", owner_name="7926priv")
    bound_eng = _mk_engine("p7926-cloop-bound", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="chat")
    unbound_eng = _mk_engine("p7926-cloop-unbound", credential_id=owner_cred, scope="user",
                             owner_id="1", tag="chat")
    _mk_scene("s7926-cloop", "chat", [bound_eng], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-cloop", 1))
    task_id = "t7926-cloop"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, pool_engine_ids, "
            "pool_agent_type, pool_tag, agent_session_id, issue_session_id, "
            "created_at, event_seq, agent_type, repo_key, issue_id, user_id, prompt) "
            "VALUES (?, 'queued', 0, ?, 'chat', 'chat', 's-cloop', 'is-cloop', ?, "
            "NULL, 'chat', ?, '#7926', 1, 'p')",
            (task_id, json.dumps([bound_eng, unbound_eng]), _now(), PRIV_REPO))
        db.commit()
    assert svc.claim(unbound_eng) is None
    with db_lock:
        row = db.cursor().execute(
            "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    assert row[0] == "queued"
    claimed = svc.claim(bound_eng)
    assert claimed is not None and claimed["id"] == task_id


def test_private_repo_claim_scene_error_reports_unavailable(privacy_stub, monkeypatch):
    owner_cred = _mk_cred("cerr", scope="user", owner_id="1", owner_name="7926priv")
    engine = _mk_engine("p7926-cerr-ded", credential_id=owner_cred, scope="user",
                        owner_id="1", tag="chat")

    def _boom(*a, **k):
        raise RuntimeError("scene db down")

    monkeypatch.setattr("src.api.session_store.get_issue_scene", _boom)
    task_id = "t7926-cerr"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, status, runtime_id, pool_engine_ids, "
            "pool_agent_type, pool_tag, agent_session_id, issue_session_id, "
            "created_at, event_seq, agent_type, repo_key, issue_id, user_id, prompt) "
            "VALUES (?, 'queued', 0, ?, 'chat', 'chat', 's-cerr', 'is-cerr', ?, "
            "NULL, 'chat', ?, '#7926', 1, 'p')",
            (task_id, json.dumps([engine]), _now(), PRIV_REPO))
        db.commit()
    assert svc._claim_private_repo_preflight(engine, [task_id])[
        task_id] == "private_repo_dedicated_unavailable"


def test_private_repo_local_only_scene_error_reports_unavailable(privacy_stub, monkeypatch):
    from types import SimpleNamespace
    from src.domains.runtime.pipeline.redispatch_flow import (
        _redispatch_local_only_prepare,
    )
    owner_cred = _mk_cred("loerr", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-loerr-ded", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="coding")

    def _boom(*a, **k):
        raise RuntimeError("scene db down")

    monkeypatch.setattr("src.api.session_store.get_issue_scene", _boom)
    old = {"id": "t7926-loerr", "runtime_id": dedicated, "repo_key": PRIV_REPO,
           "user_id": 1, "status": "running", "agent_type": "coding",
           "issue_id": "#7926", "skill": "s", "skill_id": 0, "prompt": "p",
           "account": "", "event_type": "issue_opened"}
    state = SimpleNamespace(
        seq=79263, local_only=True, task_id="t7926-loerr",
        evt={"repo_key": PRIV_REPO, "issue_id": "#7926",
             "agent_type": "coding", "payload": {}},
        refresh_binding=False, db_lock=db_lock, db=db,
        get_task=lambda tid: dict(old), user={"username": "tester"},
        _evt_row_type="", _orig_rid=0,
    )
    with pytest.raises(Exception) as exc:
        _redispatch_local_only_prepare(state)
    assert getattr(exc.value, "status_code", 0) == 409
    assert "private_repo_dedicated_unavailable" in str(
        getattr(exc.value, "detail", exc.value))


def test_chat_prefix_repo_path_is_probed_not_synthetic(privacy_stub, monkeypatch):
    probed = []
    monkeypatch.setattr(policy, "_probe_repo_privacy",
                        lambda rk: probed.append(rk) or True)
    policy.clear_privacy_cache()
    assert policy.repo_is_private("chat:owner/repo") is True
    assert "chat:owner/repo" in probed


def test_chat_config_unbound_private_repo_reports_private_reason(privacy_stub):
    from src.domains.runtime.routes import chat as chat_route
    target = chat_route._resolve_chat_dispatch_target(
        {"bound": False, "backend": "", "reason": "unbound"},
        {"id": 1, "username": "u"}, PRIV_REPO)
    assert target.rejected
    assert target.error_code == "PRIVATE_REPO_NO_DEDICATED_ENGINE"
    assert target.reason == "private_repo_unbound_engine"


def test_private_repo_selector_zero_hit_fails_closed_on_query_error(privacy_stub, monkeypatch):
    from src.domains.runtime.routes import events as events_route
    from src.domains.runtime.engine import engine_select

    def _boom(*args, **kwargs):
        raise RuntimeError("selector query down")

    monkeypatch.setattr(engine_select, "selector_enqueue_failure_reason", _boom)
    reason = events_route._redispatch_selector_zero_hit(
        json.dumps({"tags": ["scope:global"]}), "qa", repo_key=PRIV_REPO)
    assert reason and "private_repo_dedicated_unavailable" in reason
    parse_reason = events_route._redispatch_selector_zero_hit(
        "not-json", "qa", repo_key=PRIV_REPO)
    assert parse_reason and "private_repo_dedicated_unavailable" in parse_reason


def test_sre_retry_selector_node_picks_private_engine(privacy_stub, monkeypatch):
    import src.domains.runtime.pr_merged_sre_retry as R

    PRIV_ENGINE_ID = 9001
    PUB_ENGINE_ID = 9002

    monkeypatch.setattr(es, "get_scene_engine_selector",
                        lambda sid, at, repo_key="", user_id=0, **kw: {"tags": ["scope:repo"]})
    monkeypatch.setattr(es, "selector_candidate_engines",
                        lambda sel, at, repo_key="", user_id=0, scene_id="", enforce_loop=False, **kw:
                            ([{"runtime_id": PRIV_ENGINE_ID, "name": "priv-eng"}], []))
    monkeypatch.setattr(es, "private_repo_scene_pool_ids",
                        lambda sid, at, rk, user_id=0, **kw: ([PRIV_ENGINE_ID], "", []))
    monkeypatch.setattr(es, "pick_engine",
                        lambda rk, at, fallback_runtime_id=0, scene_id="", user_id=0, **kw: PRIV_ENGINE_ID)
    monkeypatch.setattr(es, "get_scene_pool_engine_ids",
                        lambda *a, **kw: None)

    p = {"scene_id": "7926-sre-sel", "agent_type": "sre",
         "repo_key": PRIV_REPO, "scene_uid": 0, "runtime_id": 0, "seq": 1}
    engine_id, pool = R._pick_ready_engine(p)
    assert engine_id == PRIV_ENGINE_ID, f"expected private engine {PRIV_ENGINE_ID}, got {engine_id}"
    assert json.dumps(PRIV_ENGINE_ID) in (pool or ""), f"pool should contain private engine: {pool}"
    assert str(PUB_ENGINE_ID) not in (pool or ""), "public engine must be excluded from private repo pool"


def test_sre_retry_selector_node_zero_hit_returns_none(privacy_stub, monkeypatch):
    import src.domains.runtime.pr_merged_sre_retry as R

    monkeypatch.setattr(es, "get_scene_engine_selector",
                        lambda sid, at, repo_key="", user_id=0, **kw: {"tags": ["scope:repo"]})
    monkeypatch.setattr(es, "selector_candidate_engines",
                        lambda sel, at, repo_key="", user_id=0, scene_id="", enforce_loop=False, **kw:
                            ([], [{"runtime_id": 1, "name": "x", "reason": "offline"}]))
    monkeypatch.setattr(es, "private_repo_scene_pool_ids",
                        lambda sid, at, rk, user_id=0, **kw: ([], "private_repo_unbound_engine", []))
    monkeypatch.setattr(es, "pick_engine", lambda *a, **kw: 1)

    p = {"scene_id": "7926-sre-sel0", "agent_type": "sre",
         "repo_key": PRIV_REPO, "scene_uid": 0, "runtime_id": 0, "seq": 2}
    engine_id, pool = R._pick_ready_engine(p)
    assert engine_id is None and pool is None, "zero-hit selector must fail-closed"


def test_sre_retry_public_repo_selector_node(privacy_stub, monkeypatch):
    import src.domains.runtime.pr_merged_sre_retry as R

    PUB_SEL_ENGINE = 9101

    monkeypatch.setattr(es, "get_scene_engine_selector",
                        lambda sid, at, repo_key="", user_id=0, **kw: {"tags": ["scope:global"]})
    monkeypatch.setattr(es, "selector_candidate_engines",
                        lambda sel, at, repo_key="", user_id=0, scene_id="", enforce_loop=False, **kw:
                            ([{"runtime_id": PUB_SEL_ENGINE, "name": "pub-sel-eng"}], []))
    monkeypatch.setattr(es, "pick_engine",
                        lambda rk, at, fallback_runtime_id=0, scene_id="", user_id=0, **kw: PUB_SEL_ENGINE)
    monkeypatch.setattr(es, "get_scene_pool_engine_ids",
                        lambda *a, **kw: None)

    p = {"scene_id": "7926-sre-pubsel", "agent_type": "sre",
         "repo_key": PUB_REPO, "scene_uid": 0, "runtime_id": 0, "seq": 3}
    engine_id, pool = R._pick_ready_engine(p)
    assert engine_id == PUB_SEL_ENGINE, f"public repo selector engine expected, got {engine_id}"
    assert json.dumps(PUB_SEL_ENGINE) in (pool or ""), f"pool should contain selector engine: {pool}"


def _mk_event(seq, repo_key, issue_id, agent_type, event_type="issue_opened"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (seq, repo_key, issue_id, agent_type, event_type, "
            "title, result, status, payload, source, actor, scene_id, summary) "
            "VALUES (?,?,?,?,?,  '', '', 'pending', '{}', 'gitcode', '', '', '')",
            (seq, repo_key, issue_id, agent_type, event_type))
        db.commit()


def _mk_task_full(tid, seq, repo_key, agent_type, issue_id, runtime_id, status,
                  pool_tag="", pool_engine_ids="", pool_selector="",
                  user_id=1, skill="s", prompt="p"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, event_seq, status, runtime_id, repo_key, "
            "agent_type, issue_id, user_id, skill, skill_id, prompt, account, "
            "created_at, agent_session_id, issue_session_id, "
            "pool_tag, pool_engine_ids, pool_selector) "
            "VALUES (?,?,?,?,?,?, ?,?,?,?,?, '', ?, 's1', 'is1', ?, ?, ?)",
            (tid, seq, status, runtime_id, repo_key,
             agent_type, issue_id, user_id, skill, 0, prompt,
             _now(), pool_tag, pool_engine_ids, pool_selector))
        db.commit()


def test_real_local_only_redispatch_rejects_public_runtime(privacy_stub, monkeypatch):
    from src.domains.runtime.routes.events import _redispatch_event, HTTPException
    public_eng = _mk_engine("p7926-lo-rpub", credential_id=_mk_cred("p7926-lorpub"), tag="coding")
    _mk_scene("s7926-lo-real", "coding", [], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-lo-real", 1))
    _seq = 792601
    _mk_event(_seq, PRIV_REPO, "#7926", "coding")
    _mk_task_full("t7926-lo-real", _seq, PRIV_REPO, "coding", "#7926",
                  public_eng, "running")
    _pub_cid = _mk_cred("p7926-lorpub2")
    monkeypatch.setattr("src.domains.runtime.engine.service.runtime_credential_id",
                        lambda rid: _pub_cid if rid == public_eng else 0)
    monkeypatch.setattr("src.domains.runtime.engine.service._remote_runtime_ready",
                        lambda rid: True)
    with pytest.raises(HTTPException) as exc:
        _redispatch_event(seq=_seq, local_only=True, user={"username": "tester", "auth_type": "session_token"})
    assert exc.value.status_code == 409
    detail = exc.value.detail
    assert "private_repo" in str(detail.get("error_code", ""))


def test_real_local_only_redispatch_rejects_local_runtime(privacy_stub, monkeypatch):
    from src.domains.runtime.routes.events import _redispatch_event, HTTPException
    local_eng = _mk_engine("p7926-lo-rloc", credential_id=0, tag="coding")
    _mk_scene("s7926-lo-loc", "coding", [], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-lo-loc", 1))
    _seq = 792602
    _mk_event(_seq, PRIV_REPO, "#7926", "coding")
    _mk_task_full("t7926-lo-loc", _seq, PRIV_REPO, "coding", "#7926",
                  local_eng, "running")
    with pytest.raises(HTTPException) as exc:
        _redispatch_event(seq=_seq, local_only=True, user={"username": "tester", "auth_type": "session_token"})
    assert exc.value.status_code == 409
    detail = exc.value.detail
    assert "private_repo" in str(detail.get("error_code", ""))


def test_real_local_only_redispatch_scene_error(privacy_stub, monkeypatch):
    from src.domains.runtime.routes.events import _redispatch_event, HTTPException
    owner_cred = _mk_cred("losc", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-lo-scded", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="coding")
    def _boom(*a, **k):
        raise RuntimeError("scene db down")
    monkeypatch.setattr("src.api.session_store.get_issue_scene", _boom)
    _seq = 792603
    _mk_event(_seq, PRIV_REPO, "#7926", "coding")
    _mk_task_full("t7926-lo-sc", _seq, PRIV_REPO, "coding", "#7926",
                  dedicated, "running")
    with pytest.raises(HTTPException) as exc:
        _redispatch_event(seq=_seq, local_only=True, user={"username": "tester", "auth_type": "session_token"})
    assert exc.value.status_code == 409
    detail = exc.value.detail
    assert "private_repo" in str(detail.get("error_code", ""))


def test_real_queued_redispatch_no_public_worker(privacy_stub, monkeypatch):
    from src.domains.runtime.routes.events import _redispatch_event, HTTPException
    public_eng = _mk_engine("p7926-q-rpub", credential_id=_mk_cred("p7926-qrpub"), tag="coding")
    local_eng = _mk_engine("p7926-q-rloc", credential_id=0, tag="coding")
    _mk_scene("s7926-q-real", "coding", [], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-q-real", 1))
    _seq = 792604
    _mk_event(_seq, PRIV_REPO, "#7926", "coding")
    _mk_task_full("t7926-q-real", _seq, PRIV_REPO, "coding", "#7926",
                  public_eng, "queued", pool_tag="coding",
                  pool_engine_ids=json.dumps([public_eng, local_eng]))
    monkeypatch.setattr(es, "pick_engine", lambda *a, **kw: 0)
    with pytest.raises(HTTPException) as exc:
        _redispatch_event(seq=_seq, local_only=False,
                          user={"username": "tester", "auth_type": "session_token"})
    assert exc.value.status_code == 409
    with db_lock:
        row = db.cursor().execute(
            "SELECT runtime_id, status FROM agent_tasks WHERE id='t7926-q-real'").fetchone()
    assert row[0] == public_eng
    assert row[1] == "queued"


def test_real_running_plugin_redispatch_no_public_worker(privacy_stub, monkeypatch):
    from src.domains.runtime.routes.events import _redispatch_event, HTTPException
    public_eng = _mk_engine("p7926-rp-rpub", credential_id=_mk_cred("p7926-rprpub"), tag="coding")
    local_eng = _mk_engine("p7926-rp-rloc", credential_id=0, tag="coding")
    _mk_scene("s7926-rp-real", "coding", [], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-rp-real", 1))
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode",
                        lambda: True)
    _seq = 792605
    _mk_event(_seq, PRIV_REPO, "#7926", "coding")
    _mk_task_full("t7926-rp-real", _seq, PRIV_REPO, "coding", "#7926",
                  public_eng, "running", pool_tag="coding",
                  pool_engine_ids=json.dumps([public_eng, local_eng]))
    result = _redispatch_event(seq=_seq, local_only=False,
                               user={"username": "tester", "auth_type": "session_token"})
    with db_lock:
        row = db.cursor().execute(
            "SELECT runtime_id FROM agent_tasks WHERE id='t7926-rp-real'").fetchone()
    assert row[0] == 0


def test_real_queued_plugin_redispatch_empty_pool_fails_closed(privacy_stub, monkeypatch):
    from src.domains.runtime.routes.events import _redispatch_event, HTTPException
    public_eng = _mk_engine("p7926-qe-pub", credential_id=_mk_cred("p7926-qepub"), tag="coding")
    _mk_scene("s7926-qe-empty", "coding", [], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-qe-empty", 1))
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode",
                        lambda: True)
    _seq = 792611
    _mk_event(_seq, PRIV_REPO, "#7926", "coding")
    _mk_task_full("t7926-qe-empty", _seq, PRIV_REPO, "coding", "#7926",
                  public_eng, "queued", pool_tag="coding", pool_engine_ids="")
    with pytest.raises(HTTPException) as exc:
        _redispatch_event(seq=_seq, local_only=False,
                          user={"username": "tester", "auth_type": "session_token"})
    assert exc.value.status_code == 409
    detail = getattr(exc.value, "detail", {}) or {}
    assert "private_repo_unbound_engine" in str(detail)
    with db_lock:
        row = db.cursor().execute(
            "SELECT runtime_id, status FROM agent_tasks WHERE id='t7926-qe-empty'").fetchone()
    assert row[0] == public_eng and row[1] == "queued"


def test_stage_dispatch_4_direct_private_unbound_fails_with_reason(privacy_stub, monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    public_eng = _mk_engine("p7926-d4-pub", credential_id=_mk_cred("d4pub"), tag="coding")
    _mk_scene("s7926-d4-empty", "coding", [], PRIV_REPO)
    fails = []
    created = []
    monkeypatch.setattr(ep, "_create_failed_task", lambda *a, **k: created.append((a, k)))
    monkeypatch.setattr(ep, "_fail_event", lambda seq, msg, *a, **k: fails.append((seq, msg)))
    ret = ep._stage_dispatch_4(
        repo_key=PRIV_REPO, seq=792609, agent_type="coding",
        evt={"repo_key": PRIV_REPO, "issue_id": "#7926", "agent_type": "coding", "payload": {}},
        engine_id=0, backend="opencode", skill_name="coding", skill_id=0, skill_path="",
        issue_id="#7926", runtime_id=0, _pool_engine_ids="", _pool_source="scene",
        _issue_scene="s7926-d4-empty", _issue_scene_uid=1, result={},
        _is_scene_recommend=False, _pool_selector="")
    assert isinstance(ret, tuple) and ret[0] == ep._PIPELINE_STOP
    assert fails and "private_repo_unbound_engine" in fails[-1][1]
    assert created
    assert public_eng  # public engine exists but must never be selected


def test_private_repo_selector_redispatch_scene_zero_hit(privacy_stub):
    from src.domains.runtime.routes.events import _redispatch_selector_zero_hit
    public_eng = _mk_engine("p7926-rs-pub", credential_id=_mk_cred("p7926-rspub"))
    owner_cred = _mk_cred("rsown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-rs-ded", credential_id=owner_cred, scope="user", owner_id="1")
    from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags
    with db_lock:
        c = db.cursor()
        for rid, scope in ((public_eng, "global"), (dedicated, "user")):
            sync_derived_agent_tags(c, rid, "opencode", scope, "[]")
        db.commit()
    _mk_scene("s7926-rs-sel", "coding", [], PRIV_REPO,
              selector={"tags": ["engine:opencode"]})
    sel = json.dumps({"tags": ["engine:opencode"]})
    assert _redispatch_selector_zero_hit(
        sel, "coding", repo_key=PRIV_REPO, user_id=1,
        scene_id="s7926-rs-sel") == ""
    without_scene = _redispatch_selector_zero_hit(
        sel, "coding", repo_key=PRIV_REPO, user_id=1)
    assert without_scene and "private_repo" in without_scene


def test_private_repo_selector_redispatch_dedicated_e2e(privacy_stub, monkeypatch):
    from src.domains.runtime.routes import events as ev
    import src.domains.runtime.engine.service as svc
    import src.domains.runtime.pipeline.event_pipeline as epl
    public_eng = _mk_engine("p7926-rd-e2e-pub", credential_id=_mk_cred("p7926-rde2epub"))
    owner_cred = _mk_cred("rde2eown", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-rd-e2e-ded", credential_id=owner_cred, scope="user", owner_id="1")
    from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags
    with db_lock:
        c = db.cursor()
        for rid, scope in ((public_eng, "global"), (dedicated, "user")):
            sync_derived_agent_tags(c, rid, "opencode", scope, "[]")
        db.commit()
    sel = {"tags": ["engine:opencode"]}
    _mk_scene("s7926-rd-e2e-sel", "coding", [], PRIV_REPO, selector=sel)
    _seq = 792613
    _mk_event(_seq, PRIV_REPO, "#7926", "coding")
    _mk_task_full("t7926-rd-e2e", _seq, PRIV_REPO, "coding", "#7926", dedicated,
                  "failed", pool_tag="coding", pool_selector=json.dumps(sel))
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-rd-e2e-sel", 1))
    monkeypatch.setattr(epl, "is_plugin_mode", lambda: True)
    monkeypatch.setattr(epl, "build_task_env", lambda **k: {})
    monkeypatch.setattr(epl, "get_agent_workdir", lambda *a, **k: "/tmp/w")
    monkeypatch.setattr("src.domains.runtime.event_store.reset_event_terminal",
                        lambda *a, **k: None)
    monkeypatch.setattr(svc, "reissue_task_session_token",
                        lambda *a, **k: {"token": "tk", "snapshot": "s", "reason": ""})
    monkeypatch.setattr(ev, "_mark_reissue_success", lambda *a, **k: None)
    monkeypatch.setattr(ev, "_enqueue_task_verified", lambda seq, **kw: "t7926-rd-e2e-new")
    monkeypatch.setattr("src.domains.mgmt.public.get_meta_value", lambda k: "")
    monkeypatch.setattr("src.domains.mgmt.public.set_meta_value", lambda k, v: None)
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda *a, **k: None)
    monkeypatch.setattr("src.api.deps.check_repo_write_access", lambda *a, **k: None)
    monkeypatch.setattr(ev, "_resolve_scene_skill_binding",
                        lambda *a, **k: ("", 0, "s7926-rd-e2e-sel", 0))
    monkeypatch.setattr(ev, "_refresh_task_binding",
                        lambda old, evt, rb: (old, {"binding_source": "original_payload"}))
    res = ev.redispatch_event(_seq, refresh_binding=False,
                              user={"username": "tester"})
    assert res is not None
    assert public_eng != dedicated


def test_stage_dispatch_4_direct_private_dedicated_pool_selects_member(privacy_stub, monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    owner_cred = _mk_cred("d4ded", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-d4-ded", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="coding")
    _mk_scene("s7926-d4-dedsc", "coding", [dedicated], PRIV_REPO)
    enq = []
    fails = []
    monkeypatch.setattr(ep, "_enqueue_pipeline_task", lambda *a, **k: enq.append((a, k)))
    monkeypatch.setattr(ep, "_fail_event", lambda *a, **k: fails.append((a, k)))
    monkeypatch.setattr(ep, "_local_engine_hidden_5294", lambda *a, **k: False)
    monkeypatch.setattr(ep, "_auto_pick_excl_local_sql_5294", lambda *a, **k: "")
    monkeypatch.setattr(ep, "_reconcile_scene_plugin_declarations", lambda *a, **k: {})
    ret = ep._stage_dispatch_4(
        repo_key=PRIV_REPO, seq=792612, agent_type="coding",
        evt={"repo_key": PRIV_REPO, "issue_id": "#7926", "agent_type": "coding", "payload": {}},
        engine_id=0, backend="opencode", skill_name="coding", skill_id=0, skill_path="",
        issue_id="#7926", runtime_id=0, _pool_engine_ids=json.dumps([dedicated]),
        _pool_source="scene", _issue_scene="s7926-d4-dedsc", _issue_scene_uid=1,
        result={}, _is_scene_recommend=False, _pool_selector="")
    assert not fails
    assert enq and enq[0][0][8] == dedicated
    assert isinstance(ret, tuple)


def test_stage_dispatch_3_recommend_private_empty_pool_fails_with_reason(privacy_stub, monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    public_eng = _mk_engine("p7926-rec3-pub", credential_id=_mk_cred("rec3pub"), tag="coding")
    _mk_scene("s7926-rec3-empty", "coding", [], PRIV_REPO)
    fails = []
    created = []
    monkeypatch.setattr(ep, "_create_failed_task", lambda *a, **k: created.append((a, k)))
    monkeypatch.setattr(ep, "_fail_event", lambda seq, msg, *a, **k: fails.append((seq, msg)))
    monkeypatch.setattr(ep, "_scene_pool_gate",
                        lambda *a, **k: ("pool", {"pool_engine_ids": "", "pool_engine_source": "", "pool_explicit": 0}, None))
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.pick_engine",
                        lambda *a, **k: 0)
    monkeypatch.setattr(ep, "is_plugin_mode", lambda: True)
    monkeypatch.setattr("src.domains.runtime.engine.service.get_execution_mode",
                        lambda: "plugin")
    monkeypatch.setattr(ep, "_local_engine_hidden_5294", lambda *a, **k: False)
    monkeypatch.setattr(ep, "_auto_pick_excl_local_sql_5294", lambda *a, **k: "")
    ret = ep._stage_dispatch_3(
        repo_key=PRIV_REPO, seq=792610, agent_type="coding", event_type="issue_opened",
        evt={"repo_key": PRIV_REPO, "issue_id": "#7926", "agent_type": "coding", "payload": {}},
        payload={}, engine_id=0, runtime_id=0, issue_id="#7926", backend="opencode",
        skill_name="coding", skill_id=0, skill_path="",
        _issue_scene="s7926-rec3-empty", _issue_scene_uid=1, _is_scene_recommend=True,
        _pool_engine_ids="", _pool_selector="", result={})
    assert isinstance(ret, tuple) and ret[0] == ep._PIPELINE_STOP
    assert fails and "private_repo_unbound_engine" in fails[-1][1]
    assert created
    assert public_eng


def test_real_running_plugin_redispatch_empty_pool_fails_closed(privacy_stub, monkeypatch):
    from src.domains.runtime.routes.events import _redispatch_event, HTTPException
    public_eng = _mk_engine("p7926-rp-empt", credential_id=_mk_cred("p7926-rpempt"), tag="coding")
    _mk_scene("s7926-rp-empty", "coding", [], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-rp-empty", 1))
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode",
                        lambda: True)
    _seq = 792608
    _mk_event(_seq, PRIV_REPO, "#7926", "coding")
    _mk_task_full("t7926-rp-empty", _seq, PRIV_REPO, "coding", "#7926",
                  public_eng, "running", pool_tag="coding", pool_engine_ids="")
    with pytest.raises(HTTPException) as exc:
        _redispatch_event(seq=_seq, local_only=False,
                          user={"username": "tester", "auth_type": "session_token"})
    assert exc.value.status_code == 409
    detail = getattr(exc.value, "detail", {}) or {}
    assert detail.get("error_code") or detail.get("reason_code")
    with db_lock:
        row = db.cursor().execute(
            "SELECT runtime_id FROM agent_tasks WHERE id='t7926-rp-empty'").fetchone()
    assert row is not None


def test_real_running_plugin_redispatch_dedicated_succeeds(privacy_stub, monkeypatch):
    from src.domains.runtime.routes.events import _redispatch_event, HTTPException
    public_eng = _mk_engine("p7926-rd-rpub", credential_id=_mk_cred("p7926-rdrpub"), tag="coding")
    owner_cred = _mk_cred("rded", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-rd-ded", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="coding")
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE agent_runtimes SET probe_status='ok', worker_version='1.0.0', "
            "max_concurrent=4, busy_slots=0 WHERE id=?", (dedicated,))
        db.commit()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO runtime_health_scores (runtime_id, health_score, total_tasks, "
            "failed_tasks, completed_tasks, consecutive_failures, failure_rate, last_status, "
            "window_days, updated_at, failed_tasks_effective, last_failure_at, zero_delivery_tasks) "
            "VALUES (?, 90, 10, 0, 10, 0, 0.0, 'completed', 7, ?, 0, '', 0)",
            (dedicated, _now()))
        db.commit()
    _mk_scene("s7926-rd-real", "coding", [dedicated], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-rd-real", 1))
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode",
                        lambda: True)
    _seq = 792606
    _mk_event(_seq, PRIV_REPO, "#7926", "coding")
    _mk_task_full("t7926-rd-real", _seq, PRIV_REPO, "coding", "#7926",
                  public_eng, "running", pool_tag="coding",
                  pool_engine_ids=json.dumps([public_eng, dedicated]))
    result = _redispatch_event(seq=_seq, local_only=False,
                               user={"username": "tester", "auth_type": "session_token"})
    with db_lock:
        row = db.cursor().execute(
            "SELECT runtime_id FROM agent_tasks WHERE id='t7926-rd-real'").fetchone()
    assert row[0] == dedicated


def test_real_local_only_redispatch_dedicated_succeeds(privacy_stub, monkeypatch):
    from src.domains.runtime.routes.events import _redispatch_event, HTTPException
    owner_cred = _mk_cred("loded", scope="user", owner_id="1", owner_name="7926priv")
    dedicated = _mk_engine("p7926-lo-ded", credential_id=owner_cred, scope="user",
                           owner_id="1", tag="coding")
    _mk_scene("s7926-lo-dedsc", "coding", [dedicated], PRIV_REPO)
    monkeypatch.setattr("src.api.session_store.get_issue_scene",
                        lambda rk, issue: ("s7926-lo-dedsc", 1))
    monkeypatch.setattr("src.domains.runtime.engine.service.runtime_credential_id",
                        lambda rid: owner_cred if rid == dedicated else 0)
    monkeypatch.setattr("src.domains.runtime.engine.service._remote_runtime_ready",
                        lambda rid: True)
    _seq = 792607
    _mk_event(_seq, PRIV_REPO, "#7926", "coding")
    _mk_task_full("t7926-lo-ded", _seq, PRIV_REPO, "coding", "#7926",
                  dedicated, "running")
    result = _redispatch_event(seq=_seq, local_only=True,
                               user={"username": "tester", "auth_type": "session_token"})
    assert result is not None


def test_private_repo_dispatch_guard_metrics_increment(privacy_stub, monkeypatch):
    if policy._dispatch_guard_total is None:
        pytest.skip("prometheus_client unavailable")
    counter = policy._dispatch_guard_total
    def _value(reason):
        return counter.labels(action="reject", reason=reason)._value.get()
    before_unavailable = _value(policy.REASON_PRIVATE_REPO_UNAVAILABLE)
    assert policy._member_private_repo_auth_reason({}, PRIV_REPO) == policy.REASON_PRIVATE_REPO_UNAVAILABLE
    assert _value(policy.REASON_PRIVATE_REPO_UNAVAILABLE) == before_unavailable + 1
    before_public = _value(policy.REASON_PRIVATE_REPO_PUBLIC_WORKER)
    assert policy._member_private_repo_auth_reason(
        {"runtime_id": -1, "scope": "global"}, PRIV_REPO) == policy.REASON_PRIVATE_REPO_PUBLIC_WORKER
    assert _value(policy.REASON_PRIVATE_REPO_PUBLIC_WORKER) == before_public + 1
    before_unbound = _value(policy.REASON_PRIVATE_REPO_UNBOUND)
    monkeypatch.setattr(policy, "_member_repo_scope_authorized", lambda *a, **k: True)
    monkeypatch.setattr(es, "private_repo_loop_allows", lambda *a, **k: False)
    assert policy._member_private_repo_auth_reason(
        {"runtime_id": -1, "scope": "global"}, PRIV_REPO,
        enforce_loop=True, scene_id="s7926-metrics") == policy.REASON_PRIVATE_REPO_UNBOUND
    assert _value(policy.REASON_PRIVATE_REPO_UNBOUND) == before_unbound + 1


def test_privacy_policy_env_overrides(monkeypatch, privacy_stub):
    for var in ("GRAPE_REPO_PRIVACY_TTL_SECONDS",
                "GRAPE_REPO_PRIVACY_NEGATIVE_TTL_SECONDS",
                "GRAPE_REPO_PRIVACY_CACHE_MAX",
                "GRAPE_REPO_PRIVACY_PROBE_TIMEOUT_SECONDS"):
        monkeypatch.delenv(var, raising=False)
    assert policy._privacy_ttl() is None
    assert policy._privacy_negative_ttl() is None
    assert policy._privacy_cache_max() is None
    assert policy._privacy_probe_timeout() is None
    monkeypatch.setenv("GRAPE_REPO_PRIVACY_TTL_SECONDS", "12.5")
    monkeypatch.setenv("GRAPE_REPO_PRIVACY_NEGATIVE_TTL_SECONDS", "2.5")
    monkeypatch.setenv("GRAPE_REPO_PRIVACY_CACHE_MAX", "64")
    monkeypatch.setenv("GRAPE_REPO_PRIVACY_PROBE_TIMEOUT_SECONDS", "9")
    assert policy._privacy_ttl() == 12.5
    assert policy._privacy_negative_ttl() == 2.5
    assert policy._privacy_cache_max() == 64
    assert policy._privacy_probe_timeout() == 9
    monkeypatch.setenv("GRAPE_REPO_PRIVACY_TTL_SECONDS", "bad")
    assert policy._privacy_ttl() is None
    monkeypatch.setenv("GRAPE_REPO_PRIVACY_PROBE_TIMEOUT_SECONDS", "0")
    assert policy._privacy_probe_timeout() is None


def test_issue_type_max_len_env_override(monkeypatch):
    from src.domains.runtime.vcs import issue_create_fields as f
    monkeypatch.delenv("GRAPE_ISSUE_TYPE_MAX_LEN", raising=False)
    assert f._issue_type_max_len() is None
    # unset => no client-side max invented while vendor docs are pending
    assert f.normalize_issue_type("x" * 500) == "x" * 500
    monkeypatch.setenv("GRAPE_ISSUE_TYPE_MAX_LEN", "64")
    assert f._issue_type_max_len() == 64
    with pytest.raises(f.IssueFieldError):
        f.normalize_issue_type("x" * 65)
    monkeypatch.setenv("GRAPE_ISSUE_TYPE_MAX_LEN", "bad")
    assert f._issue_type_max_len() is None
