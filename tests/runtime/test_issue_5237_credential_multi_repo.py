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

from src.kernel.session_manager import db, db_lock
from src.domains.runtime import public as rtp
from src.domains.runtime.migrations.credential_multi_repo_bindings import (
    ensure_credential_repo_bindings,
    verify_credential_repo_bindings,
)
from src.domains.mgmt.routes.settings import (
    _make_visible_credential_fn,
    change_credential_scope,
    CredScopeBody,
)
from src.domains.runtime.engine.engine_select import query_engines


_PREFIX = "t5237-"


@pytest.fixture(autouse=True)
def _clean_rows():
    def _purge():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (_PREFIX + "%",))
            c.execute(
                "DELETE FROM runtime_credential_repos WHERE credential_id IN "
                "(SELECT id FROM runtime_credentials WHERE name LIKE ?)", (_PREFIX + "%",)
            )
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE ?", (_PREFIX + "%",))
            db.commit()

    _purge()
    yield
    _purge()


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
        c.execute("DELETE FROM runtime_credential_repos WHERE credential_id=?", (cid,))
        db.commit()
    assert rtp.credential_repo_keys(cid) == ["gitcode:acme/legacy"]

    ensure_credential_repo_bindings()
    verify_credential_repo_bindings()
    with db_lock:
        c = db.cursor()
        n1 = c.execute("SELECT COUNT(*) FROM runtime_credential_repos WHERE credential_id=?",
                       (cid,)).fetchone()[0]
    assert int(n1) == 1

    # 重复执行：幂等（不重复插行），后置校验仍通过
    ensure_credential_repo_bindings()
    verify_credential_repo_bindings()
    with db_lock:
        c = db.cursor()
        n2 = c.execute("SELECT COUNT(*) FROM runtime_credential_repos WHERE credential_id=?",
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
    cid = _mk_cred("scope", scope="user", owner_id="", owner_name="alice")
    user = {"id": 900001, "username": "alice", "auth_type": "jwt", "org_id": "0"}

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

    vis = _make_visible_credential_fn("alice", set())
    assert vis(cid, "user", "alice", "", "") is True
    assert vis(cid, "user", "bob", "", "") is False


def test_global_scope_unaffected_by_bindings():
    cid = _mk_cred("glob", scope="global", owner_id="", owner_name="")
    vis = _make_visible_credential_fn("anyone", set(), repo_filter="acme/z")
    assert vis(cid, "global", "", "", "") is True
    assert rtp.credential_repo_keys(cid) == []