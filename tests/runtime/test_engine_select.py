import datetime
import json
import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import engine_select as es


@pytest.fixture(autouse=True)
def _clean_tables(monkeypatch):
    monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/test%' OR repo_key LIKE 'gitcode:org/pipeline-test%' OR repo_key LIKE 'gitcode:owner/repo%' OR repo_key LIKE 'owner/repo%'")
        c.execute("DELETE FROM devops_agent_session")
        c.execute("DELETE FROM agent_runtimes")
        c.execute("DELETE FROM runtime_credentials")
        c.execute("DELETE FROM devops_pipeline_scene")
        c.execute("DELETE FROM unified_user_mapping")
        c.execute("DELETE FROM user_repos")
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks")
        c.execute("DELETE FROM events WHERE repo_key LIKE 'test_%' OR repo_key LIKE 'gitcode:test_%' OR repo_key LIKE 'gitcode:org/test%' OR repo_key LIKE 'gitcode:org/pipeline-test%' OR repo_key LIKE 'gitcode:owner/repo%' OR repo_key LIKE 'owner/repo%'")
        c.execute("DELETE FROM devops_agent_session")
        c.execute("DELETE FROM agent_runtimes")
        c.execute("DELETE FROM runtime_credentials")
        c.execute("DELETE FROM devops_pipeline_scene")
        c.execute("DELETE FROM unified_user_mapping")
        c.execute("DELETE FROM user_repos")
        db.commit()


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _mk_cred(name, scope="global", owner_id=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_id, owner_name, status) "
            "VALUES (?,?,?,?,?,?, 'active')",
            ("h" + name, name, "dev-" + name, scope, owner_id, "tester"))
        cid = c.lastrowid
        db.commit()
        return cid


def _mk_engine(name, *, credential_id, status="online", healthy=1, installed=1,
               scope="global", owner_id="", last_seen=None) -> int:
    ls = last_seen if last_seen is not None else _now()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, installed, last_seen_at, scope, owner_id) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (name, name, credential_id, status, healthy, installed, ls, scope, owner_id))
        rid = c.lastrowid
        c.execute(
            "INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?, 'all', 1)",
            (rid,))
        db.commit()
        return rid


def _mk_scene(scene_id, agent_type, engine_ids, scope="user", user_id=1, repo_key=""):
    with db_lock:
        c = db.cursor()
        try:
            c.execute("INSERT OR IGNORE INTO user_repos (user_id, repo_key, owner, name, is_join) VALUES (?, 'gitcode:owner/repo', 'owner', 'repo', 1)", (user_id,))
        except Exception:
            pass
        db.commit()
    nodes = [{"id": agent_type, "tag": agent_type, "skill": "test-skill",
              "mode": "emit", "next": "done", "handoff": "complete",
              "engine_runtime_ids": engine_ids}]
    from src.domains.mgmt.pipeline_config import create_custom_scene
    _rk = repo_key or "owner/repo"
    _rk = _rk.split(":")[-1] if ":" in _rk else _rk
    create_custom_scene(
        scene_id=scene_id, name=scene_id, description="",
        repo_key=_rk,
        nodes=nodes)


class TestPickEngine:
    def test_priority_repo_first(self):
        repo_cid = _mk_cred("c-repo", scope="repo", owner_id="owner/repo")
        repo_eng = _mk_engine("opencode-r", credential_id=repo_cid, scope="repo", owner_id="owner/repo")
        glob_eng = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        _mk_scene("test-pr", "vod", [glob_eng, repo_eng])
        assert es.pick_engine("owner/repo", "vod", scene_id="test-pr") == repo_eng

    def test_repo_offline_falls_to_global(self):
        repo_cid = _mk_cred("c-repo", scope="repo", owner_id="owner/repo")
        repo_eng = _mk_engine("opencode-r", credential_id=repo_cid, scope="repo", owner_id="owner/repo", status="offline")
        glob_eng = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        _mk_scene("test-ro", "vod", [glob_eng, repo_eng])
        assert es.pick_engine("owner/repo", "vod", scene_id="test-ro") == glob_eng

    def test_global_offline_falls_to_local(self):
        glob_eng = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"), status="offline")
        loc_eng = _mk_engine("opencode", credential_id=0)
        _mk_scene("test-gl", "coding", [glob_eng, loc_eng])
        assert es.pick_engine("owner/repo", "coding", scene_id="test-gl") == loc_eng

    def test_no_healthy_member_returns_none(self):
        glob_eng = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"), status="offline")
        _mk_scene("test-nh", "vod", [glob_eng])
        assert es.pick_engine("owner/repo", "vod", scene_id="test-nh") is None

    def test_fallback_runtime_id_when_no_scene(self):
        glob_eng = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        assert es.pick_engine("owner/repo", "vod", fallback_runtime_id=glob_eng) == glob_eng

    def test_empty_engine_ids_falls_back(self):
        _mk_scene("test-eb", "vod", [])
        assert es.pick_engine("owner/repo", "vod", fallback_runtime_id=999, scene_id="test-eb") == 999
        assert es.pick_engine("owner/repo", "vod", scene_id="test-eb") is None

    def test_no_scene_no_fallback_returns_none(self):
        assert es.pick_engine("owner/repo", "vod") is None


class TestResolveDefaultEngine:
    def test_repo_engine_preferred(self):
        repo_cid = _mk_cred("c-repo", scope="repo", owner_id="owner/repo")
        repo_eng = _mk_engine("opencode-r", credential_id=repo_cid, scope="repo", owner_id="owner/repo")
        glob_eng = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        assert es.resolve_default_engine("owner/repo") == repo_eng

    def test_only_global(self):
        glob_eng = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        assert es.resolve_default_engine("owner/repo") == glob_eng

    def test_only_local_healthy(self):
        loc_eng = _mk_engine("opencode", credential_id=0)
        assert es.resolve_default_engine("owner/repo") == loc_eng

    def test_local_unhealthy_not_selected(self):
        _mk_engine("opencode-l", credential_id=0, healthy=0)
        assert es.resolve_default_engine("owner/repo") is None


class TestResolveLocalEngine:
    def setup_method(self):
        es._resolve_local_cache.clear()

    def test_resolve_local_engine_returns_healthy_local(self):
        loc_eng = _mk_engine("opencode", credential_id=0)
        assert es.resolve_local_engine() == loc_eng

    def test_resolve_local_engine_ignores_unhealthy_and_falls_back_global(self):
        _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        _mk_engine("opencode", credential_id=0, healthy=0)
        assert es.resolve_local_engine() is not None
        assert es.resolve_local_engine() != 0


class TestQueryEngines:
    def test_query_scopes(self):
        repo_cid = _mk_cred("c-repo", scope="repo", owner_id="owner/repo")
        _mk_engine("opencode-r", credential_id=repo_cid, scope="repo", owner_id="owner/repo")
        _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        _mk_engine("opencode", credential_id=0)
        assert len(es.query_engines("owner/repo", "repo")) == 1
        assert len(es.query_engines("owner/repo", "global")) == 1
        assert len(es.query_engines("owner/repo", "local")) == 1

    def test_query_scene_tags_default(self):
        _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        result = es.query_engines("owner/repo", "global")
        assert len(result) == 1
        assert result[0]["scene_tags"] == ["default"]

    def test_query_scene_tags_custom(self):
        glob_eng = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_runtimes SET scene_tags=? WHERE id=?", ('["iac","cloud-native"]', glob_eng))
            db.commit()
        result = es.query_engines("owner/repo", "global")
        assert len(result) == 1
        assert result[0]["scene_tags"] == ["iac", "cloud-native"]


class TestScenePoolEngineIds:
    def test_non_empty_ids(self):
        glob_eng = _mk_engine("opencode-g", credential_id=_mk_cred("c-g"))
        _mk_scene("test-pe", "vod", [glob_eng])
        result = es.get_scene_pool_engine_ids("test-pe", "vod", repo_key="owner/repo", user_id=1)
        assert json.loads(result) == [glob_eng]

    def test_empty_ids_returns_empty(self):
        _mk_scene("test-pe2", "vod", [])
        assert es.get_scene_pool_engine_ids("test-pe2", "vod", repo_key="owner/repo", user_id=1) == ""

    def test_no_scene_returns_empty(self):
        assert es.get_scene_pool_engine_ids("nonexistent", "vod", repo_key="owner/repo", user_id=1) == ""


class TestRepoUserIdIssueCreator:

    REPO = "multiuser/demo"
    GITCODE_REPO = "gitcode:multiuser/demo"
    _TEST_GRAPE_USERS = []

    def _seed(self, users, mapping=None):
        with db_lock:
            c = db.cursor()
            for uid in users:
                c.execute(
                    "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_join) "
                    "VALUES (?, ?, 'multiuser', 'demo', 1)",
                    (uid, self.GITCODE_REPO))
            if mapping:
                for uid, gcu in mapping:
                    c.execute(
                        "INSERT OR REPLACE INTO unified_user_mapping (user_id, gitcode_user) "
                        "VALUES (?, ?)",
                        (uid, gcu))
            db.commit()

    def _seed_grape_account(self, username, *, external_login="", external_id="", status=1):
        with db_lock:
            c = db.cursor()
            uid = str(__import__("uuid").uuid4())
            c.execute("INSERT INTO grape_accounts (id, username, password_hash, status) VALUES (?,?,?,?)",
                      (uid, username, "x-test-only", status))
            c.execute("INSERT INTO external_identities "
                      "(grape_user_id, provider, external_id, external_login, status) "
                      "VALUES (?, 'gitcode', ?, ?, 1)",
                      (uid, external_id or f"syn-{username}", external_login))
            db.commit()
            self._TEST_GRAPE_USERS.append((uid, username))
            return uid

    def _cleanup_test_users(self):
        with db_lock:
            c = db.cursor()
            for uid, username in self._TEST_GRAPE_USERS:
                c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (uid,))
                c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
            db.commit()
            self._TEST_GRAPE_USERS.clear()

    def setup_method(self):
        self._TEST_GRAPE_USERS.clear()

    def teardown_method(self):
        self._cleanup_test_users()

    def test_issue_creator_resolved_to_mapping(self):
        self._seed(users=[100, 501], mapping=[(501, "creator_alice")])
        assert str(es._repo_user_id(self.REPO, issue_creator="creator_alice")) == str(501)

    def test_unknown_issue_creator_returns_zero(self):
        self._seed(users=[100, 200])
        assert es._repo_user_id(self.REPO, issue_creator="ghost_user") == 0

    def test_empty_issue_creator_falls_back(self):
        self._seed(users=[100, 200])
        assert str(es._repo_user_id(self.REPO, issue_creator="")) == str(100)

    def test_no_issue_creator_arg_falls_back(self):
        self._seed(users=[100, 200])
        assert str(es._repo_user_id(self.REPO)) == str(100)

    def test_issue_creator_resolved_via_external_login(self):
        uid = self._seed_grape_account("dev_bob", external_login="dev_bob")
        self._seed(users=[uid, 999], mapping=None)
        assert es._repo_user_id(self.REPO, issue_creator="dev_bob") == uid
        assert es._repo_user_id(self.REPO, issue_creator="DEV_BOB") == uid

    def test_issue_creator_resolved_via_external_id(self):
        uid = self._seed_grape_account("dev_charlie", external_login="charlie",
                                       external_id="424242")
        self._seed(users=[uid, 888], mapping=None)
        assert es._repo_user_id(self.REPO, issue_creator="424242") == uid

    def test_registered_creator_wins_over_earliest_join_user(self):
        early = self._seed_grape_account("early_joiner", external_login="early_joiner")
        creator = self._seed_grape_account("dev_dave", external_login="dev_dave")
        self._seed(users=[early, creator], mapping=None)
        assert es._repo_user_id(self.REPO, issue_creator="dev_dave") == creator, \
            "应按 Issue 创建者解析，而不是落到最早加入的用户"

    def test_unregistered_creator_does_not_steal_other_user(self):
        alice_uid = self._seed_grape_account("real_alice", external_login="real_alice")
        bob_uid = self._seed_grape_account("real_bob", external_login="real_bob")
        self._seed(users=[alice_uid, bob_uid], mapping=None)
        assert es._repo_user_id(self.REPO, issue_creator="unknown_dev") == 0

    def test_mapping_takes_priority_over_user_accounts(self):
        uid = self._seed_grape_account("dev_eve", external_login="dev_eve")
        self._seed(users=[uid], mapping=[(uid, "eve_gitcode")])
        assert es._repo_user_id(self.REPO, issue_creator="eve_gitcode") == uid


