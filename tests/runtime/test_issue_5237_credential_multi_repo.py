"""Issue #5237：runtime_credentials 仓库作用域由「单仓绑定」扩展为「多仓绑定」。

覆盖组：
1) 绑定集合原语读写 + 主仓库同步 + 幂等（set_credential_repos / credential_repo_keys）；
2) 存量单仓凭据回填（迁移可重复执行，幂等且不留缺口）；
3) mgmt 可见性闭包越界判定（未绑定仓库 / 非项目成员不可见，仓库成员可见）；
4) runtime 可见性 SQL 集合化（credential_ids_visible 按绑定集合命中）；
5) 引擎派发候选按绑定集合解析（query_engines repo 作用域）；
6) 三作用域兼容（global/user 语义不变；repo→user 切换后集合清理）；
7) 认领候选（多仓 / 空集合 / 跨平台前缀）；
8) 创建 / PUT /repos 授权矩阵；
9) 设备视图/场景保存的绑定集合口径（QA 复现 #5237 回归）；
10) 派发/重派侧 scope 口径（绑定集合 ∪ 主仓库，与认领候选同尺）；
11) 探测侧与建单预检的归属判据（真实入口 + 绑定表读故障回退）；
12) selector 候选轨的归属判据（命中/排除/优先级，与认领同尺）。
"""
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
    """给调用方建一个已加入指定仓库的账号（授权校验读 user_repos）。

    返回可直接塞进 ``user`` dict 的 {id, username}；用 ``_PREFIX`` 便于用例清理。
    """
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
        db.commit()
    return {"id": uid, "username": username, "auth_type": "jwt", "org_id": ""}


def _mk_cred(name_suffix, scope="repo", owner_id="", owner_name="alice",
             repo_key="", status="active", platform="gitcode"):
    """直插一条凭据行，返回 id。"""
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


# ── 1. 集合原语 ─────────────────────────────────────────────────────────────
def test_set_repo_keys_syncs_primary_and_is_idempotent():
    cid = _mk_cred("prim", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")

    keys = rtp.set_credential_repos(cid, ["acme/a", " acme/b ", "", "acme/a"], scope="repo")
    assert keys == ["gitcode:acme/a", "gitcode:acme/b"]
    assert rtp.credential_repo_keys(cid) == ["gitcode:acme/a", "gitcode:acme/b"]

    row = _cred_row(cid)
    # 主仓库 = 集合首个，repo_key / owner_id 双列同步，单值消费方（引擎注册/场景同步）不分叉
    assert row[0] == "gitcode:acme/a"
    assert row[1] == "gitcode:acme/a"

    # 幂等：重复写入不产生重复绑定行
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


# ── 2. 存量回填 ─────────────────────────────────────────────────────────────
def test_backfill_covers_legacy_single_repo_and_is_idempotent():
    cid = _mk_cred("legacy", scope="repo", owner_id="acme/legacy",
                   repo_key="gitcode:acme/legacy")
    # 模拟迁移前：绑定表无行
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

    # 重复执行：幂等（不重复插行），后置校验仍通过
    ensure_credential_repo_bindings()
    verify_credential_repo_bindings()
    with db_lock:
        c = db.cursor()
        n2 = c.execute("SELECT COUNT(*) FROM grape_t_runtime_credential_repos WHERE credential_id=?",
                       (cid,)).fetchone()[0]
    assert int(n2) == 1


# ── 3. mgmt 可见性闭包 ──────────────────────────────────────────────────────
def test_visible_credential_multi_repo_member_and_outsider():
    cid = _mk_cred("vis", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a",
                   owner_name="alice")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    keys = rtp.credential_repo_keys(cid)

    member_ab = _make_visible_credential_fn("alice", {"acme/a", "acme/b"})
    assert member_ab(cid, "repo", "alice", "acme/a", "acme/a", keys) is True

    # 只加入 acme/b 的成员也可用（绑定集合任一仓命中）
    member_b = _make_visible_credential_fn("bob", {"acme/b"})
    assert member_b(cid, "repo", "alice", "acme/a", "acme/a", keys) is True

    # 未绑定仓库 + 非项目成员 → 不可见（不退化为全局可见）
    outsider = _make_visible_credential_fn("carol", {"acme/c"})
    assert outsider(cid, "repo", "alice", "acme/a", "acme/a", keys) is False

    # 当前仓库过滤（Issue #277）：只用 acme/c 过滤时不可见
    filter_c = _make_visible_credential_fn("bob", {"acme/c"}, repo_filter="acme/c")
    assert filter_c(cid, "repo", "alice", "acme/a", "acme/a", keys) is False
    filter_b = _make_visible_credential_fn("bob", {"acme/b"}, repo_filter="acme/b")
    assert filter_b(cid, "repo", "alice", "acme/a", "acme/a", keys) is True


# ── 4. runtime 可见性 SQL ───────────────────────────────────────────────────
def test_credential_ids_visible_by_bound_repo_set():
    cid = _mk_cred("sql", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")

    assert cid in rtp.credential_ids_visible(repo_keys=["gitcode:acme/b"])
    assert cid in rtp.credential_ids_visible(repo_keys=["acme/b"])
    assert cid not in rtp.credential_ids_visible(repo_keys=["gitcode:acme/c"])


# ── 5. 引擎派发候选 ─────────────────────────────────────────────────────────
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


# ── 6. 三作用域兼容 ─────────────────────────────────────────────────────────
def test_scope_change_to_repo_multi_then_user_clears_bindings():
    user = _seed_user("alice", ["acme/a", "acme/b"])
    cid = _mk_cred("scope", scope="user", owner_id="", owner_name=user["username"])

    change_credential_scope(
        str(cid), CredScopeBody(scope="repo", repo_key="acme/a",
                                repo_keys=["acme/a", "acme/b"]), user=user)
    assert rtp.credential_repo_keys(cid) == ["gitcode:acme/a", "gitcode:acme/b"]
    assert _cred_row(cid)[0] == "gitcode:acme/a"

    # 切回 user：绑定行清理，语义回到「个人凭据只本人可见」
    change_credential_scope(str(cid), CredScopeBody(scope="user"), user=user)
    assert rtp.credential_repo_keys(cid) == []
    row = _cred_row(cid)
    assert row[2] == "user"

    vis = _make_visible_credential_fn(user["username"], set())
    assert vis(cid, "user", user["username"], "", "") is True
    assert vis(cid, "user", "bob", "", "") is False


def test_non_repo_scope_rejects_repo_keys_and_leaves_no_bindings():
    """A9：非 repo 作用域传 repo_key 不得写出绑定行，也不能让非成员可见。"""
    user = _seed_user("privacy-owner", ["acme/a"])
    cid = _mk_cred("privacy", scope="user", owner_id="", owner_name=user["username"])

    # 入口拒绝：user scope 携带 repo_key → 明确 400，不落任何绑定
    with pytest.raises(HTTPException) as ei:
        change_credential_scope(
            str(cid), CredScopeBody(scope="user", repo_key="acme/x"), user=user)
    assert ei.value.status_code == 400
    assert ei.value.detail.get("error_code") == "repo_key_not_allowed"
    assert rtp.credential_repo_keys(cid) == []

    # 原语兜底：非 repo 作用域即便给了 keys 也只清空、不插绑定行
    assert rtp.set_credential_repos(cid, ["acme/x"], scope="user") == []
    assert rtp.credential_repo_keys(cid) == []

    vis = _make_visible_credential_fn(user["username"], set())
    assert vis(cid, "user", user["username"], "", "") is True
    assert vis(cid, "user", "bob", "", "") is False
    # 非成员按该绑定仓查询也看不到（绑定表分支须收敛到 repo scope）
    assert cid not in rtp.credential_ids_visible(
        uname="bob", repo_keys=["gitcode:acme/x"])


def test_global_scope_unaffected_by_bindings():
    cid = _mk_cred("glob", scope="global", owner_id="", owner_name="")
    vis = _make_visible_credential_fn("anyone", set(), repo_filter="acme/z")
    assert vis(cid, "global", "", "", "") is True
    assert rtp.credential_repo_keys(cid) == []


# ── 7. 认领候选（多仓 / 空集合 / 跨平台前缀）────────────────────────────────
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
    # repo_key_candidates 覆盖全部平台卡 provider（gitee/gitlab 不再被硬编码漏掉）
    for rk in ("acme/a", "acme/b", "gitcode:acme/a", "gitee:acme/b",
               "github:acme/a", "gitlab:acme/b"):
        assert rk in args

    # 空集合收敛为 IN (NULL) 恒假（不再生成 AND () 语法错误）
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
        # 主仓库 + 绑定仓（含 gitee 前缀）都可认领，非绑定仓不可
        assert "t5237-bound-a" in rows
        assert "t5237-bound-b" in rows
        assert "t5237-other" not in rows

        # 空仓库集合：SQL 合法且恒假，不抛语法错误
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
        # 空集合必须返回空列表而非抛异常
        assert _claim_candidates_fifo(c, "coding", "repo", "", "alice", "", 10,
                                      repos=()) == []


def test_engine_scope_ok_matches_claim_repo_set():
    """owner_id 为空但 repo_key/绑定仓有值的存量行：放行面与认领同源放行。

    认领侧候选 = owner_id ∪ 主仓库 repo_key ∪ 绑定集合（_claim_repo_set），这些行
    认领侧可正常认领；_engine_scope_ok 若只看 owner 会把它们误判 scope_mismatch。
    """
    # 1) owner 空、主仓库 repo_key 有值
    cid_key = _mk_cred("scope-key", scope="repo", owner_id="", owner_name="alice",
                       repo_key="gitcode:acme/a")
    rid_key = _mk_engine("scope-key", cid_key, tags=("coding",))
    # 2) owner/repo_key 都空，仅绑定表有值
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
    """MySQL 拓扑下绑定表读失败（1146 缺表等）须与 sqlite 同口径降级为空集合。

    只捕 sqlite3.DatabaseError 时 pymysql 异常会冒泡到 ``_engine_scope_ok`` 外层
    ``except Exception: return True``——repo scope 故障期从「候选不匹配即拒绝」
    退化为「一律放行」。
    """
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


# ── 8. 创建 / PUT /repos 授权矩阵 ──────────────────────────────────────────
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

    # 空集合拒绝
    with pytest.raises(HTTPException) as ei:
        _call(owner, [])
    assert ei.value.status_code == 400

    # 非 owner 拒绝
    with pytest.raises(HTTPException) as ei:
        _call(outsider, ["acme/c"])
    assert ei.value.status_code == 403

    # owner 但目标仓不在其可见集合内 → 403
    with pytest.raises(HTTPException) as ei:
        _call(owner, ["acme/a", "acme/other-org"])
    assert ei.value.status_code == 403

    # 成功：全量替换，集合首个为主仓库
    out = _call(owner, ["acme/b", "acme/a"])
    assert out["repo_key"] == "acme/b"
    assert out["repo_keys"] == ["acme/b", "acme/a"]
    assert _cred_row(cid)[0] == "gitcode:acme/b"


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


# ---- 可见性口径对齐（「能否打开仓库」= user_repos 行存在，不看 is_join）----

def _seed_user_row_join(uid, repo, is_join):
    """补一条 user_repos 行，join 值由参数控制（模拟 /repos/sync 写入的未 join 缓存行）。"""
    key = repo if ":" in repo else "gitcode:" + repo
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join) VALUES (?,?,?)",
                  (uid, key, int(is_join)))
        db.commit()


def test_repo_visible_but_not_joined_is_bindable():
    """user_repos 有行、is_join=0（= 侧边栏可见、能打开的仓）→ 绑定应放行。

    此前 _assert_caller_owns_repos 走 user_repo_keys_by_username（is_join=1），
    对这类仓 403——绑定门禁严于打开仓库口径，见 get_managed_repos（行存在即可）。
    """
    user = _seed_user("bind-nj", ["acme/own"])
    # acme/other：列表可见（有行）但未 join（is_join=0）
    _seed_user_row_join(user["id"], "acme/other", is_join=0)
    cid = _mk_cred("nj", scope="user", owner_name=user["username"])

    out = change_credential_scope(str(cid), CredScopeBody(scope="repo", repo_key="acme/other"), user=user)
    assert out["scope"] == "repo"
    assert out["repo_keys"] == ["acme/other"]


def test_repo_without_any_row_is_still_rejected():
    """user_repos 无行（用户从没在 VCS 侧见过该仓）→ 仍 403。"""
    user = _seed_user("bind-no-row", ["acme/own"])
    cid = _mk_cred("no-row", scope="user", owner_name=user["username"])
    with pytest.raises(HTTPException) as ei:
        change_credential_scope(str(cid), CredScopeBody(scope="repo", repo_key="acme/ghost"), user=user)
    assert ei.value.status_code == 403


def test_query_engines_empty_repo_includes_visible_not_joined():
    """空 repo_key 回退：候选=用户可见仓（行存在）上的引擎，不看 is_join。

    空仓上下文（个人工作台 chat/场景复制）下，用户自己凭据绑在「可见但未 join」
    仓的引擎应进候选；此前 user_repo_keys_by_username（is_join=1）口径把它漏掉。
    user_id 直传（真实入口 resolve_chat_engine 的 repo 档已带 user_id）；可见集合走行存在口径。
    """
    # 用户有 acme/own（is_join=1）与 acme/other（行存在、is_join=0）
    user = _seed_user("sel-nj", ["acme/own"])
    _seed_user_row_join(user["id"], "acme/other", is_join=0)
    # 凭据绑在 acme/other（绑定门禁对齐后可行），引擎行挂该凭据
    cid = _mk_cred("sel-nj", scope="repo", owner_id="acme/other",
                   repo_key="gitcode:acme/other", owner_name=user["username"])
    rtp.set_credential_repos(cid, ["acme/other"], scope="repo")
    rid = _mk_engine("sel-nj", cid)

    ids = [e["runtime_id"] for e in query_engines(
        "", "repo", username=user["username"], user_id=user["id"])]
    assert rid in ids, "可见未 join 仓的引擎应进空 repo_key 候选"


def test_query_engines_empty_repo_still_excludes_strangers():
    """空 repo_key 回退仍排除用户从未见过的仓（无 user_repos 行）——fail-closed 不变。"""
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
    """QA C1 回归：经真实入口 resolve_chat_engine（空 repo_key）——可见未 join 仓的
    仓库级引擎应被选中（而非落全局档）。改动前 repo 档不带 user_id，候选恒空。"""
    user = _seed_user("chat-nj", ["acme/own"])
    _seed_user_row_join(user["id"], "acme/other", is_join=0)
    cid = _mk_cred("chat-nj", scope="repo", owner_id="acme/other",
                   repo_key="gitcode:acme/other", owner_name=user["username"])
    rtp.set_credential_repos(cid, ["acme/other"], scope="repo")
    rid = _mk_engine("chat-nj", cid)

    from src.domains.runtime.engine.engine_select import resolve_chat_engine
    got = resolve_chat_engine(user["id"], user["username"], "", "chat")
    assert got == rid, "空 repo_key 经 chat 真实入口应选中可见未 join 仓的引擎"


# ── 9. 设备视图/场景保存的绑定集合口径（QA 复现 #5237 回归）──────────────────
def test_runtime_devices_output_carries_full_repo_keys():
    """设备端点输出的设备 dict 必须带 repo_keys（完整绑定集合）——前端卡片芯片与
    作用域弹窗依赖该字段；漏发会把多仓凭据退显成主仓库单值。"""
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
    assert dev["repo_keys"] == ["acme/a", "acme/b"], "设备输出必须携带完整绑定集合"


def test_runtime_devices_dedupe_repo_keys_after_prefix_normalization():
    """存量形状：绑定行带平台前缀、主仓库是裸名，剥前缀后指向同一仓库——设备行只出现一次。"""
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
    assert dev["repo_keys"] == ["acme/a", "acme/b"], "归一化后同一仓库不得重复输出"


def test_scene_engine_validation_accepts_bound_repo():
    """场景保存的引擎归属门禁按绑定集合判定：引擎凭据主仓库=acme/a、
    绑定含 acme/b → 在 acme/b 的场景保存应放行（与列表/派发口径一致）。"""
    from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids

    cid = _mk_cred("scn-ok", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("scn-ok", cid, tags=("chat",))

    nodes = [{"id": "chat", "tag": "chat", "engine_runtime_ids": [rid]}]
    _validate_scene_engine_ids(nodes, "gitcode:acme/b")  # 不抛 = 放行


def test_scene_engine_validation_falls_back_to_primary_on_read_failure(monkeypatch):
    """绑定集合读故障 → 回退主仓库单值（fail-closed 面不变）：主仓保存放行、
    次仓保存仍 400，且库故障不得升级成 500。"""
    import sqlite3 as _sqlite3

    from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids

    cid = _mk_cred("scn-fail", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("scn-fail", cid, tags=("chat",))

    def _boom(_cid):
        raise _sqlite3.OperationalError("bindings unavailable")

    monkeypatch.setattr(rtp, "credential_repo_set", _boom)

    nodes = [{"id": "chat", "tag": "chat", "engine_runtime_ids": [rid]}]
    _validate_scene_engine_ids(nodes, "gitcode:acme/a")  # 主仓库仍放行
    with pytest.raises(HTTPException) as ei:
        _validate_scene_engine_ids(nodes, "gitcode:acme/b")
    assert ei.value.status_code == 400
    # 400 文案给出回退判据实际使用的仓库名（主仓库），不是一个空集合
    assert "acme/a" in str(ei.value.detail.get("message", ""))


def test_scene_engine_validation_still_rejects_unbound_repo():
    """越权面不变：引擎凭据只绑 acme/a、acme/b，在 acme/c 的场景保存仍 400。"""
    from src.domains.mgmt.routes.scenes import _validate_scene_engine_ids

    cid = _mk_cred("scn-no", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("scn-no", cid, tags=("chat",))

    nodes = [{"id": "chat", "tag": "chat", "engine_runtime_ids": [rid]}]
    with pytest.raises(HTTPException) as ei:
        _validate_scene_engine_ids(nodes, "gitcode:acme/c")
    assert ei.value.status_code == 400
    # 400 文案列出完整归属集合，而非主仓库单值（否则用户看不到引擎真实绑定的仓库）
    assert "acme/a, acme/b" in str(ei.value.detail.get("message", ""))


# ── 10. 派发/重派侧 scope 口径（绑定集合 ∪ 主仓库，与认领候选同尺） ───────────
def test_dispatch_scope_ok_accepts_bound_repo():
    """判死归因/可达性唯一真源 _engine_scope_ok 按绑定集合判定：引擎凭据主仓库
    =acme/a、绑定含 acme/b → acme/b 的任务派发不被误判 scope_mismatch。"""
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
    """越权面不变：引擎凭据只绑 acme/a，acme/c 的任务派发仍判 scope 不匹配。"""
    from src.domains.runtime.engine.service import _engine_scope_ok

    cid = _mk_cred("dscope-no", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a"], scope="repo")
    rid = _mk_engine("dscope-no", cid, tags=("chat",))

    with db_lock:
        c = db.cursor()
        assert _engine_scope_ok(c, rid, repo_key="gitcode:acme/c") is False


def test_dispatch_scope_ok_empty_owner_set_excludes_all():
    """owner_id 为空且无绑定的空归属集合按排除判定：派发/认领同尺，不 fail-open。"""
    from src.domains.runtime.engine.service import _engine_scope_ok

    cid = _mk_cred("dscope-empty", scope="repo", owner_id="", repo_key="")
    rid = _mk_engine("dscope-empty", cid, tags=("chat",))

    with db_lock:
        c = db.cursor()
        assert _engine_scope_ok(c, rid, repo_key="gitcode:acme/x") is False


def test_dispatch_scope_ok_empty_owner_still_uses_binding_set():
    """owner_id 为空但绑定表非空：仍按绑定集合判定，绑定仓放行、未绑定仓排除。"""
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
    """饥饿探测（900s 安全网/sweeper 的有无候选判定）同口径：绑定集合内
    次仓覆盖；未绑定仓不覆盖；集合解析失败回退主仓库单值。"""
    from src.domains.runtime.engine.queue_starve import _scope_covers

    def _resolver(cid):
        return {"acme/a", "acme/b"} if cid == 7 else []

    # 绑定集合命中：主仓 acme/a，次仓 acme/b 均覆盖
    assert _scope_covers("repo", "gitcode:acme/a", "", "gitcode:acme/b", 0,
                         None, cred_id=7, repo_keys_resolver=_resolver) is True
    assert _scope_covers("repo", "gitcode:acme/a", "", "acme/a", 0,
                         None, cred_id=7, repo_keys_resolver=_resolver) is True
    # 未绑定仓不覆盖
    assert _scope_covers("repo", "gitcode:acme/a", "", "gitcode:acme/c", 0,
                         None, cred_id=7, repo_keys_resolver=_resolver) is False
    # 无解析器（集合读失败等价）→ 回退主仓库单值
    assert _scope_covers("repo", "gitcode:acme/a", "", "gitcode:acme/b", 0,
                         None) is False
    # 空 owner / 空 repo_key 维持原行为
    assert _scope_covers("repo", "", "", "gitcode:acme/b", 0, None) is False
    assert _scope_covers("repo", "gitcode:acme/a", "", "", 0, None) is False


def test_queue_starve_scope_covers_empty_owner_uses_binding_set():
    """owner_id 空 + 绑定集合非空：入队防饿死闸与派发判官同尺。

    派发侧 `_engine_scope_ok` 已按绑定集合放行，入队闸若仍 `if not owner_id: return
    False` 会把同一状态判 no_scope_coverage——派发放行、入队拦死。
    """
    from src.domains.runtime.engine.queue_starve import _scope_covers

    def _resolver(cid):
        return {"acme/a", "acme/b"} if cid == 9 else []

    assert _scope_covers("repo", "", "", "gitcode:acme/b", 0,
                         None, cred_id=9, repo_keys_resolver=_resolver) is True
    assert _scope_covers("repo", "", "", "gitcode:acme/a", 0,
                         None, cred_id=9, repo_keys_resolver=_resolver) is True
    assert _scope_covers("repo", "", "", "gitcode:other/c", 0,
                         None, cred_id=9, repo_keys_resolver=_resolver) is False
    # 空归属集合（owner 空且无绑定）→ 排除，不 fail-open
    assert _scope_covers("repo", "", "", "gitcode:acme/b", 0,
                         None, cred_id=10, repo_keys_resolver=_resolver) is False


def test_queue_starve_scope_covers_binding_read_failure_falls_back_to_primary():
    """绑定表读故障回退主仓库单值（fail-open）：主仓仍覆盖，次仓不被放宽。"""
    import sqlite3 as _sqlite3

    from src.domains.runtime.engine.queue_starve import _scope_covers

    def _boom(_cid):
        raise _sqlite3.OperationalError("bindings unavailable")

    assert _scope_covers("repo", "gitcode:acme/a", "", "gitcode:acme/a", 0,
                         None, cred_id=9, repo_keys_resolver=_boom) is True
    assert _scope_covers("repo", "gitcode:acme/a", "", "gitcode:acme/b", 0,
                         None, cred_id=9, repo_keys_resolver=_boom) is False


# ── 11. 探测侧与建单预检的归属判据（真实入口 + 绑定表读故障回退）────────────────


def test_probe_claim_candidates_covers_bound_secondary_repo():
    """探测真实入口（900s 安全网 / queued sweeper 的有无候选判定）按绑定集合判覆盖：
    引擎凭据主仓=acme/a、绑定含 acme/b → 次仓探测有 scope 覆盖（不判结构性饥饿）；
    未绑定仓仍判死。用专属 pool_tag 隔离共享测试库其它引擎。"""
    from src.domains.runtime.engine import queue_starve as qs

    tag = "t5237probe"
    cid = _mk_cred("probe-ok", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("probe-ok", cid, tags=(tag,))

    with db_lock:
        c = db.cursor()
        # 显式引擎集合：同进程共享库中 tag='all' 的全局引擎命中任意 pool_tag，
        # 不隔离会让未绑定仓被误判为有覆盖。
        bound = qs.probe_claim_candidates(
            c, pool_tag=tag, repo_key="gitcode:acme/b", engine_ids=[rid])
        unbound = qs.probe_claim_candidates(
            c, pool_tag=tag, repo_key="gitcode:acme/c", engine_ids=[rid])

    assert bound.reason_code != qs.REASON_NO_SCOPE_COVERAGE
    assert bound.scope_engines >= 1
    assert unbound.reason_code == qs.REASON_NO_SCOPE_COVERAGE
    assert unbound.structural is True


def test_probe_claim_candidates_covers_empty_owner_binding_set():
    """owner_id 清空 + 绑定表非空：真实探测入口不得判 no_scope_coverage。

    这是派发判官已放行（`test_dispatch_scope_ok_empty_owner_still_uses_binding_set`）
    却可能被入队闸拦下的数据态；探活/入队闸必须与派发同尺。
    """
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
    """建单预检的 repo 档归属按绑定集合判：绑定次仓的引擎放行、未绑定仓仍拦，
    否则次仓「保存放行 → 建单被拒」。"""
    from src.domains.runtime.scene_precheck import _lookup_engine_rows, _ownership_problem

    cid = _mk_cred("pre-ok", scope="repo", owner_id="acme/a", repo_key="gitcode:acme/a")
    rtp.set_credential_repos(cid, ["acme/a", "acme/b"], scope="repo")
    rid = _mk_engine("pre-ok", cid, tags=("chat",))
    rows = list(_lookup_engine_rows([rid]).values())

    assert _ownership_problem(rows, "gitcode:acme/b", set(), set()) is None
    assert _ownership_problem(rows, "gitcode:acme/a", set(), set()) is None
    got = _ownership_problem(rows, "gitcode:acme/c", set(), set())
    assert got is not None and got["reason"] == "repo" and got["engine_id"] == rid


# ── 12. selector 候选轨 scope 口径（与认领/派发/保存同一归属集合）────────────────
def test_selector_candidates_hit_bound_secondary_repo():
    """selector 轨候选门禁按归属集合判：多仓凭据的引擎在绑定次仓算命中、未绑定仓
    按 scope 排除——只比主仓库会让次仓 selector 场景零命中、入队前 fail-closed。"""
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
    """绑定表读故障 → 回退主仓库单值（与保存/派发同口径）：主仓命中不变，
    次仓不被放宽成命中，库故障不得升级成异常。"""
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
    """默认优先级同归属集合：绑定次仓里该引擎仍是仓库级（10），不落全局档 50。"""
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
    """选择链档位与优先级同尺：多仓凭据的引擎在绑定次仓是 repo 档（priority=10），
    未绑定仓才是 global——档位只比主仓库会让次仓在档位循环里被跳过、掉进全局兜底。"""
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
    """调用方传入的归属集合缓存跨调用复用：绑定集合读取按凭据只发生一次，
    后续调用命中缓存（锁内只查表——逐任务扫描的轮级缓存契约）。"""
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
    """repo_key 为空时预解跳过（scope 档判定不消费集合），不产生绑定表读取。"""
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
