import pytest
from fastapi import HTTPException

from src.kernel.session_manager import db, db_lock
from src.domains.runtime import public as rtp
from src.domains.runtime.migrations.credential_multi_repo_bindings import (
    ensure_credential_repo_bindings,
    verify_credential_repo_bindings,
)
from src.domains.mgmt.routes.settings import (
    _make_visible_credential_fn,
    change_credential_scope,
    create_runtime_credential,
    update_credential_repos,
    CredScopeBody,
    CredReposBody,
    RuntimeCredBody,
)
from src.domains.runtime.engine.engine_select import query_engines
from src.domains.runtime.engine.service import (
    _claim_candidate_sql,
    _claim_candidates_fifo,
    _claim_repo_match,
    _claim_repo_set,
    _credential_repo_keys_locked,
    _engine_scope_ok,
)


_PREFIX = "t5237-"


@pytest.fixture(autouse=True)
def _clean_rows():
    def _purge():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (_PREFIX + "%",))
            c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", ("t5237-%",))
            c.execute(
                "DELETE FROM grape_t_runtime_credential_repos WHERE credential_id IN "
                "(SELECT id FROM runtime_credentials WHERE name LIKE ?)", (_PREFIX + "%",)
            )
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE ?", (_PREFIX + "%",))
            c.execute("DELETE FROM user_repos WHERE user_id IN "
                      "(SELECT id FROM grape_accounts WHERE username LIKE ?)", (_PREFIX + "%",))
            c.execute("DELETE FROM grape_accounts WHERE username LIKE ?", (_PREFIX + "%",))
            db.commit()

    _purge()
    yield
    _purge()


def _seed_user(username_suffix, repos):
    uid = _PREFIX + "u-" + username_suffix
    username = _PREFIX + username_suffix
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO grape_accounts "
            "(id, username, email, password_hash, status) VALUES (?,?,?,?,1)",
            (uid, username, username + "@example.test", ""),
        )
        c.execute("DELETE FROM user_repos WHERE user_id=?", (uid,))
        for repo in repos:
            key = repo if ":" in repo else "gitcode:" + repo
            c.execute("INSERT INTO user_repos (user_id, repo_key, is_join) VALUES (?,?,1)",
                      (uid, key))
            full = key.split(":", 1)[-1]
            owner, name = full.split("/", 1)
            c.execute("INSERT OR IGNORE INTO managed_repos "
                      "(repo_key, repo_owner, repo_name, full_name, org_id) VALUES (?,?,?,?,'')",
                      (key, owner, name, full))
        db.commit()
    return {"id": uid, "username": username, "auth_type": "jwt", "org_id": ""}


def _mk_cred(name_suffix, scope="repo", owner_id="", owner_name="alice",
             repo_key="", status="active", platform="gitcode"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(name, device_name, scope, owner_id, owner_name, repo_key, token_hash, "
            "cred_type, platform, status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (_PREFIX + name_suffix, "dev-" + name_suffix, scope, owner_id, owner_name,
             repo_key, "h" + name_suffix, "pat", platform, status),
        )
        cid = int(c.lastrowid)
        db.commit()
    return cid


def _mk_engine(name_suffix, credential_id, tags=("chat",)):
    import datetime as _dt
    _fresh = _dt.datetime.now(_dt.timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, status, credential_id, healthy, installed, last_seen_at) "
            "VALUES (?,?,?,?,?,?)",
            (_PREFIX + name_suffix, "online", int(credential_id), 1, 1, _fresh),
        )
        rid = int(c.lastrowid)
        for t in tags:
            c.execute("INSERT OR IGNORE INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,1)",
                      (rid, t))
        db.commit()
    return rid


def _cred_row(cid):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT repo_key, owner_id, scope FROM runtime_credentials WHERE id=?", (cid,))
        return c.fetchone()


def test_set_repo_keys_syncs_primary_and_is_idempotent():
    cid = _mk_cred("prim", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")

    keys = rtp.set_credential_repos(cid, ["acme/a", " acme/b ", "", "acme/a"], scope="repo")
    assert keys == ["gitcode:acme/a", "gitcode:acme/b"]
    assert rtp.credential_repo_keys(cid) == ["gitcode:acme/a", "gitcode:acme/b"]

    row = _cred_row(cid)
    assert row[0] == "gitcode:acme/a"
    assert row[1] == "gitcode:acme/a"

    again = rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    assert again == keys
    assert rtp.credential_repo_keys(cid) == keys


def test_credential_repo_map_returns_full_set():
    cid_a = _mk_cred("map-a", repo_key="gitcode:acme/a", owner_id="acme/a")
    cid_b = _mk_cred("map-b", repo_key="gitcode:acme/x", owner_id="acme/x")
    rtp.set_credential_repos(cid_a, ["acme/a", "acme/b"], scope="repo")
    rtp.set_credential_repos(cid_b, ["acme/x"], scope="repo")

    m = rtp.credential_repo_map([cid_a, cid_b])
    assert m[cid_a] == ["gitcode:acme/a", "gitcode:acme/b"]
    assert m[cid_b] == ["gitcode:acme/x"]


def test_backfill_covers_legacy_single_repo_and_is_idempotent():
    cid = _mk_cred("legacy", scope="repo", owner_id="acme/legacy",
                   repo_key="gitcode:acme/legacy")
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_runtime_credential_repos WHERE credential_id=?", (cid,))
        db.commit()
    assert rtp.credential_repo_keys(cid) == ["gitcode:acme/legacy"]

    ensure_credential_repo_bindings()
    verify_credential_repo_bindings()
    with db_lock:
        c = db.cursor()
        n1 = c.execute("SELECT COUNT(*) FROM grape_t_runtime_credential_repos WHERE credential_id=?",
                       (cid,)).fetchone()[0]
    assert int(n1) == 1

    ensure_credential_repo_bindings()
    verify_credential_repo_bindings()
    with db_lock:
        c = db.cursor()
        n2 = c.execute("SELECT COUNT(*) FROM grape_t_runtime_credential_repos WHERE credential_id=?",
                       (cid,)).fetchone()[0]
    assert int(n2) == 1


def test_visible_credential_multi_repo_member_and_outsider():
    cid = _mk_cred("vis", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a",
                   owner_name="alice")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    keys = rtp.credential_repo_keys(cid)

    member_ab = _make_visible_credential_fn("alice", {"acme/a", "acme/b"})
    assert member_ab(cid, "repo", "alice", "acme/a", "acme/a", keys) is True

    member_b = _make_visible_credential_fn("bob", {"acme/b"})
    assert member_b(cid, "repo", "alice", "acme/a", "acme/a", keys) is True

    outsider = _make_visible_credential_fn("carol", {"acme/c"})
    assert outsider(cid, "repo", "alice", "acme/a", "acme/a", keys) is False

    filter_c = _make_visible_credential_fn("bob", {"acme/c"}, repo_filter="acme/c")
    assert filter_c(cid, "repo", "alice", "acme/a", "acme/a", keys) is False
    filter_b = _make_visible_credential_fn("bob", {"acme/b"}, repo_filter="acme/b")
    assert filter_b(cid, "repo", "alice", "acme/a", "acme/a", keys) is True


def test_credential_ids_visible_by_bound_repo_set():
    cid = _mk_cred("sql", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")

    assert cid in rtp.credential_ids_visible(repo_keys=["gitcode:acme/b"])
    assert cid in rtp.credential_ids_visible(repo_keys=["acme/b"])
    assert cid not in rtp.credential_ids_visible(repo_keys=["gitcode:acme/c"])


def test_query_engines_repo_scope_resolves_bound_set():
    cid = _mk_cred("eng", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("eng", cid)

    ids_a = [e["runtime_id"] for e in query_engines("acme/a", "repo")]
    ids_b = [e["runtime_id"] for e in query_engines("acme/b", "repo")]
    ids_c = [e["runtime_id"] for e in query_engines("acme/c", "repo")]
    assert rid in ids_a
    assert rid in ids_b
    assert rid not in ids_c


def test_scope_change_to_repo_multi_then_user_clears_bindings():
    user = _seed_user("alice", ["acme/a", "acme/b"])
    cid = _mk_cred("scope", scope="user", owner_id="", owner_name=user["username"])

    change_credential_scope(
        str(cid), CredScopeBody(scope="repo", repo_key="acme/a",
                                repo_keys=["acme/a", "acme/b"]), user=user)
    assert rtp.credential_repo_keys(cid) == ["gitcode:acme/a", "gitcode:acme/b"]
    assert _cred_row(cid)[0] == "gitcode:acme/a"

    change_credential_scope(str(cid), CredScopeBody(scope="user"), user=user)
    assert rtp.credential_repo_keys(cid) == []
    row = _cred_row(cid)
    assert row[2] == "user"

    vis = _make_visible_credential_fn(user["username"], set())
    assert vis(cid, "user", user["username"], "", "") is True
    assert vis(cid, "user", "bob", "", "") is False


def test_non_repo_scope_rejects_repo_keys_and_leaves_no_bindings():
    user = _seed_user("privacy-owner", ["acme/a"])
    cid = _mk_cred("privacy", scope="user", owner_id="", owner_name=user["username"])

    with pytest.raises(HTTPException) as ei:
        change_credential_scope(
            str(cid), CredScopeBody(scope="user", repo_key="acme/x"), user=user)
    assert ei.value.status_code == 400
    assert ei.value.detail.get("error_code") == "repo_key_not_allowed"
    assert rtp.credential_repo_keys(cid) == []

    assert rtp.set_credential_repos(cid, ["acme/x"], scope="user") == []
    assert rtp.credential_repo_keys(cid) == []

    vis = _make_visible_credential_fn(user["username"], set())
    assert vis(cid, "user", user["username"], "", "") is True
    assert vis(cid, "user", "bob", "", "") is False
    assert cid not in rtp.credential_ids_visible(
        uname="bob", repo_keys=["gitcode:acme/x"])


def test_global_scope_unaffected_by_bindings():
    cid = _mk_cred("glob", scope="global", owner_id="", owner_name="")
    vis = _make_visible_credential_fn("anyone", set(), repo_filter="acme/z")
    assert vis(cid, "global", "", "", "") is True
    assert rtp.credential_repo_keys(cid) == []


def _mk_task(suffix, repo_key, event_seq):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", ("t5237-" + suffix,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, "
            "agent_type, pool_tag, status, prompt, created_at) "
            "VALUES (?,?,0,?,?,?,?,'queued','x', datetime('now'))",
            ("t5237-" + suffix, "sess-5237-" + suffix, event_seq, repo_key,
             "coding", "coding"),
        )
        db.commit()


def test_claim_repo_set_and_match_cover_all_platforms():
    repos = _claim_repo_set("acme/a", ("gitcode:acme/b", "acme/a"))
    assert repos == ["acme/a", "acme/b"]

    ph, args = _claim_repo_match(repos)
    assert ph == ",".join(["?"] * len(args))
    for rk in ("acme/a", "acme/b", "gitcode:acme/a", "gitee:acme/b",
               "github:acme/a", "gitlab:acme/b"):
        assert rk in args

    assert _claim_repo_match([]) == ("NULL", ())


def test_claim_candidate_sql_multi_repo_and_empty_set_is_safe():
    _mk_task("bound-a", "gitcode:acme/a", 952301)
    _mk_task("bound-b", "gitee:acme/b", 952302)
    _mk_task("other", "gitcode:acme/c", 952303)

    with db_lock:
        c = db.cursor()
        sql, params = _claim_candidate_sql(
            "coding", "repo", "acme/a", "alice", c, "", "", 10,
            repos=("gitcode:acme/b",))
        rows = [r[0] for r in (c.execute(sql, tuple(params)).fetchall() or [])]
        assert "t5237-bound-a" in rows
        assert "t5237-bound-b" in rows
        assert "t5237-other" not in rows

        sql_empty, params_empty = _claim_candidate_sql(
            "coding", "repo", "", "alice", c, "", "", 10, repos=())
        assert "IN (NULL)" in sql_empty
        assert c.execute(sql_empty, tuple(params_empty)).fetchall() == []


def test_claim_candidates_fifo_multi_repo_and_empty_set_is_safe():
    _mk_task("fifo-a", "gitcode:acme/a", 952311)
    _mk_task("fifo-b", "gitcode:acme/b", 952312)
    _mk_task("fifo-c", "gitcode:acme/c", 952313)

    with db_lock:
        c = db.cursor()
        got = _claim_candidates_fifo(
            c, "coding", "repo", "acme/a", "alice", "", 10,
            repos=("gitcode:acme/b",))
    assert "t5237-fifo-a" in got
    assert "t5237-fifo-b" in got
    assert "t5237-fifo-c" not in got

    with db_lock:
        c = db.cursor()
        assert _claim_candidates_fifo(c, "coding", "repo", "", "alice", "", 10,
                                      repos=()) == []


def test_engine_scope_ok_matches_claim_repo_set():
    cid_key = _mk_cred("scope-key", scope="repo", owner_id="", owner_name="alice",
                       repo_key="gitcode:acme/a")
    rid_key = _mk_engine("scope-key", cid_key, tags=("coding",))
    cid_bound = _mk_cred("scope-bound", scope="repo", owner_id="", owner_name="alice")
    rid_bound = _mk_engine("scope-bound", cid_bound, tags=("coding",))
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_runtime_credential_repos "
            "(id, credential_id, repo_key, seq) VALUES (?,?,?,0)",
            (_PREFIX + "bind-scope", cid_bound, "gitcode:acme/b"))
        db.commit()

    with db_lock:
        c = db.cursor()
        assert _engine_scope_ok(c, rid_key, repo_key="gitcode:acme/a") is True
        assert _engine_scope_ok(c, rid_bound, repo_key="acme/b") is True
        assert _engine_scope_ok(c, rid_key, repo_key="acme/other") is False


def test_credential_repo_keys_locked_degrades_on_mysql_error():
    _perr = pytest.importorskip("pymysql.err")
    from src.kernel.db_errors import DB_ERRORS

    if _perr.MySQLError not in DB_ERRORS:
        pytest.skip("pymysql driver not part of DB_ERRORS in this environment")

    class _BoomCursor:
        def execute(self, *a, **k):
            raise _perr.OperationalError(
                1146,
                "Table 'grape_runtime.grape_t_runtime_credential_repos' doesn't exist")

    assert _credential_repo_keys_locked(_BoomCursor(), 1) == []


def test_create_repo_credential_with_repo_keys(monkeypatch):
    user = _seed_user("creator", ["acme/a", "acme/b"])
    monkeypatch.setattr("src.kernel.worker_package.ensure_package_ready",
                        lambda *a, **k: None)
    resp = create_runtime_credential(
        RuntimeCredBody(name=_PREFIX + "create-multi", scope="repo",
                        repo_keys=["acme/a", "acme/b"]),
        user=user)
    cid = int(resp["id"])
    assert rtp.credential_repo_keys(cid) == ["gitcode:acme/a", "gitcode:acme/b"]
    assert _cred_row(cid)[0] == "gitcode:acme/a"


def test_create_repo_credential_rejects_invisible_repo(monkeypatch):
    user = _seed_user("creator-nope", ["acme/a"])
    monkeypatch.setattr("src.kernel.worker_package.ensure_package_ready",
                        lambda *a, **k: None)
    with pytest.raises(HTTPException) as ei:
        create_runtime_credential(
            RuntimeCredBody(name=_PREFIX + "create-nope", scope="repo",
                            repo_keys=["acme/a", "acme/other-org"]),
            user=user)
    assert ei.value.status_code == 403
    with db_lock:
        c = db.cursor()
        n = c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE name=?",
                      (_PREFIX + "create-nope",)).fetchone()[0]
    assert int(n) == 0


def test_update_credential_repos_auth_matrix():
    owner = _seed_user("owner", ["acme/a", "acme/b"])
    outsider = _seed_user("outsider", ["acme/c"])
    cid = _mk_cred("repos-owner", scope="repo", owner_id="acme/a",
                   repo_key="gitcode:acme/a", owner_name=owner["username"])
    rtp.set_credential_repos(cid, ["acme/a"], scope="repo")

    def _call(user, keys):
        return update_credential_repos(str(cid), CredReposBody(repo_keys=keys), user=user)

    with pytest.raises(HTTPException) as ei:
        _call(owner, [])
    assert ei.value.status_code == 400

    with pytest.raises(HTTPException) as ei:
        _call(outsider, ["acme/c"])
    assert ei.value.status_code == 403

    with pytest.raises(HTTPException) as ei:
        _call(owner, ["acme/a", "acme/other-org"])
    assert ei.value.status_code == 403

    # 成功：全量替换；未显式指定主仓时保留原主仓（仍在集合），不依赖输入顺序
    out = _call(owner, ["acme/b", "acme/a"])
    assert out["repo_key"] == "gitcode:acme/a"
    assert out["repo_keys"] == ["gitcode:acme/a", "gitcode:acme/b"]
    assert _cred_row(cid)[0] == "gitcode:acme/a"


def test_update_credential_repos_requires_repo_scope_and_active():
    owner = _seed_user("owner2", ["acme/a"])
    user_cid = _mk_cred("repos-user", scope="user", owner_id="", owner_name=owner["username"])
    revoked_cid = _mk_cred("repos-revoked", scope="repo", owner_id="acme/a",
                           repo_key="gitcode:acme/a", owner_name=owner["username"],
                           status="revoked")

    with pytest.raises(HTTPException) as ei:
        update_credential_repos(str(user_cid), CredReposBody(repo_keys=["acme/a"]),
                                user=owner)
    assert ei.value.status_code == 400

    with pytest.raises(HTTPException) as ei:
        update_credential_repos(str(revoked_cid), CredReposBody(repo_keys=["acme/a"]),
                                user=owner)
    assert ei.value.status_code == 400



def _seed_user_row_join(uid, repo, is_join):
    key = repo if ":" in repo else "gitcode:" + repo
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join) VALUES (?,?,?)",
                  (uid, key, int(is_join)))
        db.commit()


def test_repo_visible_but_not_joined_is_bindable():
    user = _seed_user("bind-nj", ["acme/own"])
    _seed_user_row_join(user["id"], "acme/other", is_join=0)
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR IGNORE INTO managed_repos "
                  "(repo_key, repo_owner, repo_name, full_name, org_id) VALUES (?,?,?,?,'')",
                  ("gitcode:acme/other", "acme", "other", "acme/other"))
        db.commit()
    cid = _mk_cred("nj", scope="user", owner_name=user["username"])

    out = change_credential_scope(str(cid), CredScopeBody(scope="repo", repo_key="acme/other"), user=user)
    assert out["scope"] == "repo"
    assert out["repo_keys"] == ["gitcode:acme/other"]


def test_repo_without_any_row_is_still_rejected():
    user = _seed_user("bind-no-row", ["acme/own"])
    cid = _mk_cred("no-row", scope="user", owner_name=user["username"])
    with pytest.raises(HTTPException) as ei:
        change_credential_scope(str(cid), CredScopeBody(scope="repo", repo_key="acme/ghost"), user=user)
    assert ei.value.status_code == 403


def test_query_engines_empty_repo_includes_visible_not_joined():
    user = _seed_user("sel-nj", ["acme/own"])
    _seed_user_row_join(user["id"], "acme/other", is_join=0)
    cid = _mk_cred("sel-nj", scope="repo", owner_id="acme/other",
                   repo_key="gitcode:acme/other", owner_name=user["username"])
    rtp.set_credential_repos(cid, ["acme/other"], scope="repo")
    rid = _mk_engine("sel-nj", cid)

    ids = [e["runtime_id"] for e in query_engines(
        "", "repo", username=user["username"], user_id=user["id"])]
    assert rid in ids, "可见未 join 仓的引擎应进空 repo_key 候选"


def test_query_engines_empty_repo_still_excludes_strangers():
    user = _seed_user("sel-no", ["acme/own"])
    stranger = _seed_user("sel-str", ["acme/x"])
    cid = _mk_cred("sel-str", scope="repo", owner_id="acme/x",
                   repo_key="gitcode:acme/x", owner_name=stranger["username"])
    rtp.set_credential_repos(cid, ["acme/x"], scope="repo")
    rid = _mk_engine("sel-str", cid)

    ids = [e["runtime_id"] for e in query_engines(
        "", "repo", username=user["username"], user_id=user["id"])]
    assert rid not in ids, "不可见仓的引擎仍不得进候选"


def test_chat_default_via_resolve_chat_engine_visible_not_joined():
    user = _seed_user("chat-nj", ["acme/own"])
    _seed_user_row_join(user["id"], "acme/other", is_join=0)
    cid = _mk_cred("chat-nj", scope="repo", owner_id="acme/other",
                   repo_key="gitcode:acme/other", owner_name=user["username"])
    rtp.set_credential_repos(cid, ["acme/other"], scope="repo")
    rid = _mk_engine("chat-nj", cid)

    from src.domains.runtime.engine.engine_select import resolve_chat_engine
    got = resolve_chat_engine(user["id"], user["username"], "", "chat")
    assert got == rid, "空 repo_key 经 chat 真实入口应选中可见未 join 仓的引擎"


def test_runtime_devices_output_carries_full_repo_keys():
    from src.domains.mgmt.routes.settings import _build_cred_map, _build_runtime_devices
    import time as _time

    cid = _mk_cred("dev-out", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    _mk_engine("dev-out", cid)

    cred_map = _build_cred_map(db, db_lock)
    devices = _build_runtime_devices(db, db_lock, cred_map,
                                      _make_visible_credential_fn("alice", {"acme/a", "acme/b"}),
                                      set(), [], _time.time())
    dev = next(d for d in devices if d["name"].endswith("dev-out"))
    assert dev["repo_keys"] == ["gitcode:acme/a", "gitcode:acme/b"], "设备输出必须携带完整绑定集合"


def test_runtime_devices_dedupe_repo_keys_after_prefix_normalization():
    from src.domains.mgmt.routes.settings import _build_cred_map, _build_runtime_devices
    from src.kernel.id_gen import uuid7_str
    import time as _time

    cid = _mk_cred("dev-dup", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    with db_lock:
        c = db.cursor()
        for _seq, _key in enumerate(["gitcode:acme/a", "gitcode:acme/b"]):
            c.execute(
                "INSERT INTO grape_t_runtime_credential_repos (id, credential_id, repo_key, seq) "
                "VALUES (?,?,?,?)", (uuid7_str(), cid, _key, _seq))
        db.commit()
    _mk_engine("dev-dup", cid)

    cred_map = _build_cred_map(db, db_lock)
    devices = _build_runtime_devices(db, db_lock, cred_map,
                                      _make_visible_credential_fn("alice", {"acme/a", "acme/b"}),
                                      set(), [], _time.time())
    dev = next(d for d in devices if d["name"].endswith("dev-dup"))
    assert dev["repo_keys"] == ["gitcode:acme/a", "gitcode:acme/b"], "归一化后同一仓库不得重复输出"


def test_scene_engine_validation_accepts_bound_repo():
    from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids

    cid = _mk_cred("scn-ok", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("scn-ok", cid, tags=("chat",))

    nodes = [{"id": "chat", "tag": "chat", "engine_runtime_ids": [rid]}]
    _validate_scene_engine_ids(nodes, "gitcode:acme/b")


def test_scene_engine_validation_falls_back_to_primary_on_read_failure(monkeypatch):
    import sqlite3 as _sqlite3

    from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids

    cid = _mk_cred("scn-fail", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("scn-fail", cid, tags=("chat",))

    def _boom(_cid):
        raise _sqlite3.OperationalError("bindings unavailable")

    monkeypatch.setattr(rtp, "credential_repo_set", _boom)

    nodes = [{"id": "chat", "tag": "chat", "engine_runtime_ids": [rid]}]
    _validate_scene_engine_ids(nodes, "gitcode:acme/a")
    with pytest.raises(HTTPException) as ei:
        _validate_scene_engine_ids(nodes, "gitcode:acme/b")
    assert ei.value.status_code == 400
    assert "acme/a" in str(ei.value.detail.get("message", ""))


def test_scene_engine_validation_still_rejects_unbound_repo():
    from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids

    cid = _mk_cred("scn-no", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("scn-no", cid, tags=("chat",))

    nodes = [{"id": "chat", "tag": "chat", "engine_runtime_ids": [rid]}]
    with pytest.raises(HTTPException) as ei:
        _validate_scene_engine_ids(nodes, "gitcode:acme/c")
    assert ei.value.status_code == 400
    assert "acme/a, acme/b" in str(ei.value.detail.get("message", ""))


def test_dispatch_scope_ok_accepts_bound_repo():
    from src.domains.runtime.engine.service import _engine_scope_ok

    cid = _mk_cred("dscope-ok", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("dscope-ok", cid, tags=("chat",))

    with db_lock:
        c = db.cursor()
        assert _engine_scope_ok(c, rid, repo_key="gitcode:acme/b") is True
        assert _engine_scope_ok(c, rid, repo_key="acme/b") is True
        assert _engine_scope_ok(c, rid, repo_key="gitcode:acme/a") is True


def test_dispatch_scope_ok_still_rejects_unbound_repo():
    from src.domains.runtime.engine.service import _engine_scope_ok

    cid = _mk_cred("dscope-no", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a"], scope="repo")
    rid = _mk_engine("dscope-no", cid, tags=("chat",))

    with db_lock:
        c = db.cursor()
        assert _engine_scope_ok(c, rid, repo_key="gitcode:acme/c") is False


def test_dispatch_scope_ok_empty_owner_set_excludes_all():
    from src.domains.runtime.engine.service import _engine_scope_ok

    cid = _mk_cred("dscope-empty", scope="repo", owner_id="", repo_key="")
    rid = _mk_engine("dscope-empty", cid, tags=("chat",))

    with db_lock:
        c = db.cursor()
        assert _engine_scope_ok(c, rid, repo_key="gitcode:acme/x") is False


def test_dispatch_scope_ok_empty_owner_still_uses_binding_set():
    from src.domains.runtime.engine.service import _engine_scope_ok

    cid = _mk_cred("dscope-bound", scope="repo", owner_id="", repo_key="")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE runtime_credentials SET owner_id='', repo_key='' WHERE id=?", (cid,))
        db.commit()
    rid = _mk_engine("dscope-bound", cid, tags=("chat",))

    with db_lock:
        c = db.cursor()
        assert _engine_scope_ok(c, rid, repo_key="gitcode:acme/a") is True
        assert _engine_scope_ok(c, rid, repo_key="gitcode:acme/c") is False


def test_queue_starve_scope_covers_binding_set():
    from src.domains.runtime.engine.queue_starve import _scope_covers

    def _resolver(cid):
        return {"acme/a", "acme/b"} if cid == 7 else []

    assert _scope_covers("repo", "gitcode:acme/a", "", "gitcode:acme/b", 0,
                         None, cred_id=7, repo_keys_resolver=_resolver) is True
    assert _scope_covers("repo", "gitcode:acme/a", "", "acme/a", 0,
                         None, cred_id=7, repo_keys_resolver=_resolver) is True
    assert _scope_covers("repo", "gitcode:acme/a", "", "gitcode:acme/c", 0,
                         None, cred_id=7, repo_keys_resolver=_resolver) is False
    assert _scope_covers("repo", "gitcode:acme/a", "", "gitcode:acme/b", 0,
                         None) is False
    assert _scope_covers("repo", "", "", "gitcode:acme/b", 0, None) is False
    assert _scope_covers("repo", "gitcode:acme/a", "", "", 0, None) is False


def test_queue_starve_scope_covers_empty_owner_uses_binding_set():
    from src.domains.runtime.engine.queue_starve import _scope_covers

    def _resolver(cid):
        return {"acme/a", "acme/b"} if cid == 9 else []

    assert _scope_covers("repo", "", "", "gitcode:acme/b", 0,
                         None, cred_id=9, repo_keys_resolver=_resolver) is True
    assert _scope_covers("repo", "", "", "gitcode:acme/a", 0,
                         None, cred_id=9, repo_keys_resolver=_resolver) is True
    assert _scope_covers("repo", "", "", "gitcode:other/c", 0,
                         None, cred_id=9, repo_keys_resolver=_resolver) is False
    assert _scope_covers("repo", "", "", "gitcode:acme/b", 0,
                         None, cred_id=10, repo_keys_resolver=_resolver) is False


def test_queue_starve_scope_covers_binding_read_failure_falls_back_to_primary():
    import sqlite3 as _sqlite3

    from src.domains.runtime.engine.queue_starve import _scope_covers

    def _boom(_cid):
        raise _sqlite3.OperationalError("bindings unavailable")

    assert _scope_covers("repo", "gitcode:acme/a", "", "gitcode:acme/a", 0,
                         None, cred_id=9, repo_keys_resolver=_boom) is True
    assert _scope_covers("repo", "gitcode:acme/a", "", "gitcode:acme/b", 0,
                         None, cred_id=9, repo_keys_resolver=_boom) is False




def test_probe_claim_candidates_covers_bound_secondary_repo():
    from src.domains.runtime.engine import queue_starve as qs

    tag = "t5237probe"
    cid = _mk_cred("probe-ok", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("probe-ok", cid, tags=(tag,))

    with db_lock:
        c = db.cursor()
        bound = qs.probe_claim_candidates(
            c, pool_tag=tag, repo_key="gitcode:acme/b", engine_ids=[rid])
        unbound = qs.probe_claim_candidates(
            c, pool_tag=tag, repo_key="gitcode:acme/c", engine_ids=[rid])

    assert bound.reason_code != qs.REASON_NO_SCOPE_COVERAGE
    assert bound.scope_engines >= 1
    assert unbound.reason_code == qs.REASON_NO_SCOPE_COVERAGE
    assert unbound.structural is True


def test_probe_claim_candidates_covers_empty_owner_binding_set():
    from src.domains.runtime.engine import queue_starve as qs

    tag = "t5237probeownerless"
    cid = _mk_cred("probe-ownerless", scope="repo", owner_id="", repo_key="")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE runtime_credentials SET owner_id='', repo_key='' WHERE id=?", (cid,))
        db.commit()
    rid = _mk_engine("probe-ownerless", cid, tags=(tag,))

    with db_lock:
        c = db.cursor()
        bound = qs.probe_claim_candidates(
            c, pool_tag=tag, repo_key="gitcode:acme/b", engine_ids=[rid])
        unbound = qs.probe_claim_candidates(
            c, pool_tag=tag, repo_key="gitcode:acme/c", engine_ids=[rid])

    assert bound.reason_code != qs.REASON_NO_SCOPE_COVERAGE, bound.as_dict()
    assert bound.scope_engines >= 1
    assert unbound.reason_code == qs.REASON_NO_SCOPE_COVERAGE
    assert unbound.structural is True


def test_scene_precheck_ownership_uses_binding_set():
    from src.domains.runtime.scene_precheck import _lookup_engine_rows, _ownership_problem

    cid = _mk_cred("pre-ok", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("pre-ok", cid, tags=("chat",))
    rows = list(_lookup_engine_rows([rid]).values())

    assert _ownership_problem(rows, "gitcode:acme/b", set(), set()) is None
    assert _ownership_problem(rows, "gitcode:acme/a", set(), set()) is None
    got = _ownership_problem(rows, "gitcode:acme/c", set(), set())
    assert got is not None and got["reason"] == "repo" and got["engine_id"] == rid


def test_selector_candidates_hit_bound_secondary_repo():
    from src.domains.runtime.engine.engine_select import selector_candidate_engines

    tag = "t5237sel"
    cid = _mk_cred("sel-scope", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("sel-scope", cid, tags=("chat", tag))

    matched_b, _ = selector_candidate_engines({"tags": [tag]}, "chat",
                                              repo_key="gitcode:acme/b", user_id=0)
    assert rid in [m["runtime_id"] for m in matched_b], "绑定次仓的引擎应算 selector 命中"

    matched_c, dropped_c = selector_candidate_engines({"tags": [tag]}, "chat",
                                                      repo_key="gitcode:acme/c", user_id=0)
    assert rid not in [m["runtime_id"] for m in matched_c]
    assert (rid, "scope") in [(d["runtime_id"], d["reason"]) for d in dropped_c]


def test_selector_candidates_fall_back_to_primary_on_read_failure(monkeypatch):
    import sqlite3 as _sqlite3

    from src.domains.runtime.engine.engine_select import selector_candidate_engines

    tag = "t5237selfail"
    cid = _mk_cred("sel-fail", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("sel-fail", cid, tags=("chat", tag))

    def _boom(_cid):
        raise _sqlite3.OperationalError("bindings unavailable")

    monkeypatch.setattr(rtp, "credential_repo_set", _boom)

    matched_a, _ = selector_candidate_engines({"tags": [tag]}, "chat",
                                              repo_key="gitcode:acme/a", user_id=0)
    assert rid in [m["runtime_id"] for m in matched_a]

    matched_b, dropped_b = selector_candidate_engines({"tags": [tag]}, "chat",
                                                      repo_key="gitcode:acme/b", user_id=0)
    assert rid not in [m["runtime_id"] for m in matched_b]
    assert (rid, "scope") in [(d["runtime_id"], d["reason"]) for d in dropped_b]


def test_default_priority_stays_repo_tier_in_bound_secondary_repo():
    from src.domains.runtime.engine.engine_select import (
        _default_priority,
        _PRIO_GLOBAL,
        _PRIO_REPO,
    )

    cid = _mk_cred("prio", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("prio", cid, tags=("chat",))

    assert _default_priority(rid, "acme/a", {}) == _PRIO_REPO
    assert _default_priority(rid, "acme/b", {}) == _PRIO_REPO
    assert _default_priority(rid, "acme/c", {}) == _PRIO_GLOBAL


def test_member_scope_and_priority_share_binding_set_in_pick_chain():
    from src.domains.runtime.engine.engine_select import (
        _engines_by_ids,
        _member_scope,
        _PRIO_GLOBAL,
        _PRIO_REPO,
        load_engine_selection,
    )

    cid = _mk_cred("pick-scope", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("pick-scope", cid, tags=("chat",))
    cfg = load_engine_selection()
    repo_sets: dict = {}

    for repo in ("acme/a", "acme/b"):
        m = _engines_by_ids([rid], repo, cfg, repo_sets)[0]
        assert m["scope"] == "repo", f"{repo} 档位应读凭据行而非滞后的镜像列"
        assert _member_scope(m, repo, repo_sets) == "repo", f"{repo} 应判 repo 档"
        assert m["priority"] == _PRIO_REPO

    m = _engines_by_ids([rid], "acme/c", cfg, repo_sets)[0]
    assert _member_scope(m, "acme/c", repo_sets) == "global"
    assert m["priority"] == _PRIO_GLOBAL


def test_selector_repo_sets_shared_across_calls(monkeypatch):
    from src.domains.runtime.engine.engine_select import selector_candidate_engines

    calls = []

    tag = "t5237shared"
    cid = _mk_cred("sel-share", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("sel-share", cid, tags=("chat", tag))

    _orig = rtp.credential_repo_set
    monkeypatch.setattr(rtp, "credential_repo_set",
                        lambda c: calls.append(c) or _orig(c))

    repo_sets: dict = {}
    for _ in range(3):
        matched, _ = selector_candidate_engines({"tags": [tag]}, "chat",
                                                 repo_key="gitcode:acme/b", user_id=0,
                                                 repo_sets=repo_sets)
        assert rid in [m["runtime_id"] for m in matched]
    assert calls == [cid], "同一凭据的绑定集合在轮内只读一次"


def test_selector_repo_sets_not_presolved_without_repo_key(monkeypatch):
    from src.domains.runtime.engine.engine_select import selector_candidate_engines

    calls = []
    _orig = rtp.credential_repo_set
    monkeypatch.setattr(rtp, "credential_repo_set",
                        lambda c: calls.append(c) or _orig(c))

    tag = "t5237nork"
    cid = _mk_cred("sel-nork", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a"], scope="repo")
    _mk_engine("sel-nork", cid, tags=("chat", tag))

    matched, _ = selector_candidate_engines({"tags": [tag]}, "chat",
                                             repo_key="", user_id=0)
    assert calls == [], "空 repo_key 不预解归属集合"
