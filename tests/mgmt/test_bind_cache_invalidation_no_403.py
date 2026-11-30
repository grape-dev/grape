"""绑定 / 重新登录后 user_repos 缓存失效，不得把「成员资格」一起删掉。

现场（2026-11-28，uid=1）：OAuth 绑定（重新绑定）成功后 `_clear_user_repos_cache`
整表 `DELETE FROM user_repos WHERE user_id=?`。工作台 / 事件 / 流水线 / Agent 各端点的
权限闸 `check_repo_access` 以「user_repos 行存在」为成员事实 → 删除到 /repos/member
重建之间，该用户所有仓库一律 403 → 前端 dashboard 的 403 分支逐个切换下一仓库重试
（实测 6 秒内 40+ 个仓库）→ 用户看到「回工作台后项目不停刷新，最后报无权限」。

正确语义 = 缓存过期（synced_at 置 NULL），行保留：
- /repos/member 判过期即回源 VCS 刷新；
- 权限闸仍能看到旧行，不会把合法成员误判成无权限。
物理删除只保留给账号注销（purge=True）。

运行：python3 -m pytest tests/mgmt/test_bind_cache_invalidation_no_403.py -q
"""
import os
import sys

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)


def _seed(uid, repo_key="gitcode:org/keep-403"):
    from src.domains.mgmt.user import db as user_db
    from src.kernel.session_manager import db, db_lock

    user_db.clear_user_repos(uid)
    with db_lock:
        db.execute("INSERT OR REPLACE INTO managed_repos "
                   "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
                   (repo_key, "org", repo_key.split("/")[-1], repo_key.split(":", 1)[1]))
        db.commit()
    user_db.save_user_repos(uid, [{
        "full_name": repo_key.split(":", 1)[1], "owner": "org",
        "name": repo_key.split("/")[-1], "role": "Admin", "is_admin": True,
    }])
    user_db.mark_user_repo_join(uid, repo_key, is_join=True, is_admin=True)


def _cleanup(uid):
    from src.domains.mgmt.user import db as user_db
    from src.kernel.session_manager import db, db_lock
    user_db.clear_user_repos(uid)
    with db_lock:
        db.execute("DELETE FROM managed_repos WHERE repo_key LIKE 'gitcode:org/keep-403%'")
        db.commit()


def test_bind_invalidation_keeps_rows_and_access():
    """绑定后的缓存失效不能把成员判定打空：行还在、只是过期。"""
    from src.domains.mgmt.routes.grape_auth import _clear_user_repos_cache
    from src.domains.mgmt.user import db as user_db
    from src.api.deps import check_repo_access

    uid = 403001
    _seed(uid)
    try:
        _clear_user_repos_cache(uid)

        rows = user_db.get_user_repos(uid)
        assert rows, "失效不得删除缓存行——删除会让权限闸把全部仓库判 403"
        assert rows[0]["is_join"] is True, "失效不得丢 is_join"
        assert user_db.get_user_repos_synced_at(uid) == "", "失效后必须判过期以便回源刷新"

        # 关键回归：失效后工作台权限闸仍然放行
        check_repo_access({"id": uid, "auth_type": "jwt"}, "gitcode:org/keep-403")
    finally:
        _cleanup(uid)


def test_purge_still_physically_clears() -> None:
    """账号注销路径（purge=True）仍应物理清除，且必须已提交（跨连接可见）。

    单库/本域路由下 `_mg_db.cursor()` 委托进程主库（sqlite deferred 事务），DELETE 不 commit
    就留在未提交事务里，只能靠后续同连接的 commit 偶然兜底。因此断言另开一条连接回查：
    未提交时这里仍能看到行（本用例在「删了但不 commit」的实现上必红）。
    """
    import sqlite3

    from src.kernel import session_manager as _sm
    from src.domains.mgmt.routes.grape_auth import _clear_user_repos_cache
    from src.domains.mgmt.user import db as user_db

    uid = 403002
    _seed(uid)
    try:
        _clear_user_repos_cache(uid, purge=True)
        assert user_db.get_user_repos(uid) == []
        path = os.path.abspath(os.environ.get("DEVOPS_DB_PATH", _sm.default_db_path()))
        other = sqlite3.connect(path)
        try:
            left = other.execute(
                "SELECT COUNT(*) FROM user_repos WHERE user_id=?", (uid,)).fetchone()[0]
        finally:
            other.close()
        assert left == 0, "注销的物理清除必须已提交（第二条连接回查仍能看到行 = 未 commit）"
    finally:
        _cleanup(uid)


def test_source_guard_no_blanket_delete_in_bind_path():
    """源级守卫：绑定/登录共用的失效入口不得再出现整表 DELETE。"""
    import inspect
    from src.domains.mgmt.routes.grape_auth import _clear_user_repos_cache

    src = inspect.getsource(_clear_user_repos_cache)
    assert "DELETE FROM user_repos" not in src, \
        "绑定路径必须复用 invalidate_user_repos（置过期），不得整表删除"
    assert "invalidate_user_repos" in src


def test_purge_writes_through_mgmt_domain_connection(tmp_path, monkeypatch):
    """三库拆分拓扑下，注销的物理清除必须落在 mgmt 域连接上（A11）。

    `route_of("mgmt")=="domain"` 时主库 `db` 连的是本进程库、里面没有 user_repos：
    用 `db.execute("DELETE FROM user_repos ...")` 的实现在这里「no such table」被
    `_clear_user_repos_cache` 吞成 warning，注销流程表面成功、行实际残留。
    断言方式：把域连接换成一张临时 sqlite（autocommit，模拟 new_connection 契约），
    行必须真被删掉，且删除发生在 mgmt 域连接上。
    """
    import sqlite3

    from src.kernel import db_registry
    from src.domains.mgmt.user import db as user_db

    uid = 403003
    dom_path = tmp_path / "mgmt-domain.db"
    seed = sqlite3.connect(str(dom_path), isolation_level=None)
    seed.execute("CREATE TABLE user_repos (user_id INTEGER, repo_key TEXT, synced_at TEXT)")
    seed.execute("INSERT INTO user_repos (user_id, repo_key) VALUES (?, ?)",
                 (uid, "gitcode:org/keep-403"))
    seed.close()

    opened = []
    executed = []

    class _RecordingCursor:
        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, params=()):
            executed.append(sql)
            return self._cur.execute(sql, params)

        def __getattr__(self, item):
            return getattr(self._cur, item)

    class _RecordingConn:
        def __init__(self, path):
            self._conn = sqlite3.connect(path, isolation_level=None)

        def cursor(self, *a, **kw):
            return _RecordingCursor(self._conn.cursor(*a, **kw))

        def close(self):
            self._conn.close()

    def _new_conn(domain, autocommit=True):
        opened.append(domain)
        return _RecordingConn(dom_path)

    monkeypatch.setattr(db_registry, "route_of", lambda d: "domain")
    monkeypatch.setattr(db_registry, "new_connection", _new_conn)

    user_db.clear_user_repos(uid)

    left = sqlite3.connect(str(dom_path), isolation_level=None).execute(
        "SELECT COUNT(*) FROM user_repos WHERE user_id=?", (uid,)).fetchone()[0]
    assert left == 0, "注销（purge）的物理清除必须落在 mgmt 域连接，行不得残留"
    assert opened == ["mgmt"], f"清除必须经 mgmt 域连接执行，实际打开 {opened}"
    # MySQL 车道（仓库既有口径：translate_sql 穿透断言，见 tests/runtime/test_issue_376_*）
    from src.kernel.mysql_compat import translate_sql
    assert any("DELETE FROM user_repos" in s for s in executed), f"未执行清除语句: {executed}"
    for sql in executed:
        # 占位符 ? -> %s 是翻译层的既定改写，语义形态必须原样保留
        assert translate_sql(sql) == sql.replace("?", "%s"), \
            f"清除语句经 MySQL 翻译层被改写: {sql}"


def test_invalidate_update_passes_mysql_translation(tmp_path, monkeypatch):
    """绑定/登录主路径的 UPDATE ... SET synced_at=NULL 在 MySQL 车道原样穿透。"""
    import sqlite3

    from src.kernel import db_registry
    from src.domains.mgmt.user import db as user_db

    uid = 403004
    dom_path = tmp_path / "mgmt-domain.db"
    seed = sqlite3.connect(str(dom_path), isolation_level=None)
    seed.execute("CREATE TABLE user_repos (user_id INTEGER, repo_key TEXT, synced_at TEXT)")
    seed.execute("INSERT INTO user_repos (user_id, repo_key, synced_at) VALUES (?, ?, ?)",
                 (uid, "gitcode:org/keep-403", "2026-11-28 00:00:00"))
    seed.close()

    executed = []

    class _RecordingCursor:
        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, params=()):
            executed.append(sql)
            return self._cur.execute(sql, params)

        def __getattr__(self, item):
            return getattr(self._cur, item)

    class _RecordingConn:
        def __init__(self, path):
            self._conn = sqlite3.connect(path, isolation_level=None)

        def cursor(self, *a, **kw):
            return _RecordingCursor(self._conn.cursor(*a, **kw))

        def close(self):
            self._conn.close()

    monkeypatch.setattr(db_registry, "route_of", lambda d: "domain")
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda domain, autocommit=True: _RecordingConn(dom_path))

    from src.domains.mgmt.routes.grape_auth import _clear_user_repos_cache
    _clear_user_repos_cache(uid)

    from src.kernel.mysql_compat import translate_sql
    assert executed, "绑定失效未经 mgmt 域连接执行任何语句"
    for sql in executed:
        assert translate_sql(sql) == sql.replace("?", "%s"), \
            f"失效语句经 MySQL 翻译层被改写: {sql}"
    row = sqlite3.connect(str(dom_path), isolation_level=None).execute(
        "SELECT synced_at FROM user_repos WHERE user_id=?", (uid,)).fetchone()
    assert row is not None and row[0] is None, "绑定路径必须置 synced_at=NULL 而非删行"
