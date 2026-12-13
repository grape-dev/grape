"""Issue #5237：runtime_credentials 仓库作用域由「单仓绑定」扩展为「多仓绑定」。

覆盖六组：
1) 绑定集合原语读写 + 主仓库同步 + 幂等（set_credential_repos / credential_repo_keys）；
2) 存量单仓凭据回填（迁移可重复执行，幂等且不留缺口）；
3) mgmt 可见性闭包越界判定（未绑定仓库 / 非项目成员不可见，仓库成员可见）；
4) runtime 可见性 SQL 集合化（credential_ids_visible 按绑定集合命中）；
5) 引擎派发候选按绑定集合解析（query_engines repo 作用域）；
6) 三作用域兼容（global/user 语义不变；repo→user 切换后集合清理）。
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
            full = key.split(":", 1)[-1]
            owner, name = full.split("/", 1)
            c.execute("INSERT OR IGNORE INTO managed_repos "
                      "(repo_key, repo_owner, repo_name, full_name, org_id) VALUES (?,?,?,?,'')",
                      (key, owner, name, full))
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


def _mk_engine(name_suffix, credential_id):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (name, status, credential_id, healthy, installed) "
            "VALUES (?,?,?,?,?)",
            (_PREFIX + name_suffix, "online", int(credential_id), 1, 1),
        )
        rid = int(c.lastrowid)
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
