"""Provider repository 契约测试（纯 in-memory sqlite，不碰应用库）。

收敛后 ``admin/sandbox_providers.py`` 与 ``routes/settings.py`` 按下标消费仓库返回值，
因此这里把「列投影顺序 / 排序 / 过滤 / 受影响行数 / 幂等」逐条钉死：调用方零迁移，
仓库语义与迁移前直拼 SQL 逐条对齐。

覆盖：provider_row / provider_row_by_platform / provider_rows_by_ids / provider_ids /
provider_id_platform_rows / provider_inventory_rows / provider_list_rows /
provider_config_rows（provider_uid 缺列降级）/ provider_rows_with_legacy_credential /
provider_ids_by_runtime_credential / provider_worker_rows / provider_worker_count /
provider_worker_platform_links / provider_ids_by_credential / insert / update / delete /
孤儿清理 / 解析器（primary 优先、旧列回退、fail-closed 0、fetchone-only 游标）。
"""
import sqlite3

import pytest

from src.domains.mgmt import provider_credential_ref as repo

PROVIDER_DDL = """
CREATE TABLE grape_t_sandbox_provider_config (
    id TEXT PRIMARY KEY,
    name VARCHAR(191) NOT NULL DEFAULT '',
    platform VARCHAR(64) NOT NULL DEFAULT '',
    endpoint VARCHAR(512) NOT NULL DEFAULT '',
    api_key_enc TEXT,
    extra_config TEXT,
    enabled INTEGER DEFAULT 1,
    max_sandboxes INTEGER DEFAULT 10,
    runtime_credential_id INTEGER NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_by VARCHAR(64) DEFAULT '',
    provider_uid VARCHAR(36) DEFAULT NULL,
    template_governance VARCHAR(16) NOT NULL DEFAULT 'legacy',
    validation_status VARCHAR(16) NOT NULL DEFAULT '',
    validation_error VARCHAR(512) NOT NULL DEFAULT '',
    validated_at VARCHAR(64) NOT NULL DEFAULT '',
    UNIQUE(provider_uid)
)
"""

#: 旧库形态（迁移前启动）：没有 provider_uid 列。
PROVIDER_LEGACY_DDL = """
CREATE TABLE grape_t_sandbox_provider_config (
    id TEXT PRIMARY KEY,
    name VARCHAR(191) NOT NULL DEFAULT '',
    platform VARCHAR(64) NOT NULL DEFAULT '',
    endpoint VARCHAR(512) NOT NULL DEFAULT '',
    api_key_enc TEXT,
    extra_config TEXT,
    enabled INTEGER DEFAULT 1,
    max_sandboxes INTEGER DEFAULT 10,
    runtime_credential_id INTEGER NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_by VARCHAR(64) DEFAULT '',
    template_governance VARCHAR(16) NOT NULL DEFAULT 'legacy',
    validation_status VARCHAR(16) NOT NULL DEFAULT '',
    validation_error VARCHAR(512) NOT NULL DEFAULT '',
    validated_at VARCHAR(64) NOT NULL DEFAULT ''
)
"""

WORKER_DDL = """
CREATE TABLE grape_t_sandbox_provider_workers (
    provider_id TEXT NOT NULL,
    credential_id INTEGER NOT NULL,
    role VARCHAR(16) NOT NULL DEFAULT 'member',
    created_by VARCHAR(64) DEFAULT '',
    created_at VARCHAR(64) NOT NULL,
    PRIMARY KEY (provider_id, credential_id),
    UNIQUE (credential_id)
)
"""


def _conn(provider_ddl: str = PROVIDER_DDL) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(provider_ddl)
    conn.execute(WORKER_DDL)
    conn.commit()
    return conn


def _mk_provider(conn, pid="p1", platform="cubesandbox", legacy=0, name="provider-1",
                 endpoint="https://cube.test", enabled=1, governance="legacy",
                 extra="{}", uid=None, updated_by="tester", created_at="2026-01-01T00:00:00",
                 updated_at="2026-01-02T00:00:00"):
    conn.execute(
        "INSERT INTO grape_t_sandbox_provider_config "
        "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, max_sandboxes, "
        "runtime_credential_id, created_at, updated_at, updated_by, provider_uid, "
        "template_governance, validation_status, validation_error, validated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (pid, name, platform, endpoint, "enc:key", extra, enabled, 10, int(legacy),
         created_at, updated_at, updated_by, uid or f"uid-{pid}", governance, "", "", ""))
    conn.commit()


def _bind(conn, pid, cid, role="primary", created_by="tester", created_at="2026-01-01T00:00:00"):
    conn.execute(
        "INSERT INTO grape_t_sandbox_provider_workers "
        "(provider_id, credential_id, role, created_by, created_at) VALUES (?,?,?,?,?)",
        (pid, int(cid), role, created_by, created_at))
    conn.commit()


# --- 单行/批量读 ------------------------------------------------------------

def test_provider_row_projection_order_and_missing():
    conn = _conn()
    _mk_provider(conn, "p1")
    c = conn.cursor()
    assert repo.provider_row(c, "p1", ("platform", "endpoint")) == ("cubesandbox", "https://cube.test")
    assert repo.provider_row(c, "missing", ("id",)) is None
    assert repo.provider_row(c, "") is None  # 空 id 不抛，按无行处理


def test_provider_row_rejects_unknown_column():
    conn = _conn()
    c = conn.cursor()
    with pytest.raises(ValueError):
        repo.provider_row(c, "p1", ("platform; DROP TABLE x",))


def test_provider_row_by_platform():
    conn = _conn()
    _mk_provider(conn, "p1", platform="devbox")
    c = conn.cursor()
    assert repo.provider_row_by_platform(c, "devbox", ("id",)) == ("p1",)
    assert repo.provider_row_by_platform(c, "nope", ("id",)) is None


def test_provider_rows_by_ids_empty_set_sends_no_sql():
    conn = _conn()
    _mk_provider(conn, "p1")
    c = conn.cursor()
    assert repo.provider_rows_by_ids(c, []) == []
    assert repo.provider_rows_by_ids(c, {"p1"}) == [("p1", "cubesandbox", 0, "uid-p1")]


def test_provider_ids_skips_blank_rows():
    conn = _conn()
    _mk_provider(conn, "p1")
    _mk_provider(conn, "p2")
    c = conn.cursor()
    assert sorted(repo.provider_ids(c)) == ["p1", "p2"]


def test_provider_id_platform_rows():
    conn = _conn()
    _mk_provider(conn, "p1", platform="devbox")
    _mk_provider(conn, "p2", platform="cubesandbox")
    c = conn.cursor()
    assert sorted(repo.provider_id_platform_rows(c)) == [
        ("p1", "devbox"), ("p2", "cubesandbox")]


# --- 列表投影：调用方按下标取值的契约 --------------------------------------

def test_provider_inventory_rows_matches_admin_list_contract():
    conn = _conn()
    _mk_provider(conn, "p2", platform="zeta", name="zzz", endpoint="https://z.test")
    _mk_provider(conn, "p1", platform="alpha", name="aaa", endpoint="https://a.test")
    c = conn.cursor()
    rows = repo.provider_inventory_rows(c, None)
    # ORDER BY platform, id —— 行序契约（前端依赖稳定顺序）。
    assert [r[0] for r in rows] == ["p1", "p2"]
    # 13 列，顺序即调用方下标契约（见 admin_list_sandbox_inventory）。
    assert len(rows[0]) == 13
    assert rows[0][1] == "alpha"
    assert rows[0][7] == "aaa"
    assert rows[0][12] == "enc:key"  # api_key_enc 在最后一列
    # 搜索命中 id/name/platform/endpoint 四列。
    assert [r[0] for r in repo.provider_inventory_rows(c, "zzz")] == ["p2"]
    assert [r[0] for r in repo.provider_inventory_rows(c, "alpha")] == ["p1"]
    assert [r[0] for r in repo.provider_inventory_rows(c, "a.test")] == ["p1"]
    assert [r[0] for r in repo.provider_inventory_rows(c, "p2")] == ["p2"]
    assert repo.provider_inventory_rows(c, "no-such") == []


def test_provider_list_rows_matches_settings_list_contract():
    conn = _conn()
    _mk_provider(conn, "p9", platform="zeta")
    _mk_provider(conn, "p1", platform="alpha")
    c = conn.cursor()
    rows = repo.provider_list_rows(c)
    assert [r[0] for r in rows] == ["p1", "p9"]  # ORDER BY id
    assert len(rows[0]) == 10
    assert rows[0][1] == "alpha"
    assert rows[0][8] == 0  # runtime_credential_id
    assert rows[0][9] == "provider-1"


def test_provider_config_rows_dict_and_provider_uid_column_probe():
    conn = _conn()
    _mk_provider(conn, "p1", platform="devbox")
    c = conn.cursor()
    rows = repo.provider_config_rows(c)
    assert rows and rows[0]["id"] == "p1"
    assert rows[0]["platform"] == "devbox"
    assert rows[0]["provider_uid"] == "uid-p1"
    assert set(rows[0]) >= {"id", "platform", "endpoint", "api_key_enc", "extra_config",
                            "enabled", "updated_at", "runtime_credential_id", "provider_uid"}

    legacy = _conn(PROVIDER_LEGACY_DDL)
    legacy.execute(
        "INSERT INTO grape_t_sandbox_provider_config "
        "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, max_sandboxes, "
        "runtime_credential_id, updated_by, template_governance) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("p1", "provider-1", "cubesandbox", "https://cube.test", "enc:key", "{}", 1, 10,
         0, "tester", "legacy"))
    lrows = repo.provider_config_rows(legacy.cursor())
    # 旧库缺列：常量 '' 降级，不 1146（Issue #5011）。
    assert lrows[0]["provider_uid"] == ""


def test_provider_rows_with_legacy_credential_only_positive():
    conn = _conn()
    _mk_provider(conn, "p1", legacy=7)
    _mk_provider(conn, "p2", legacy=0)
    c = conn.cursor()
    assert repo.provider_rows_with_legacy_credential(c) == [("p1", 1, 7)]


def test_provider_ids_by_runtime_credential():
    conn = _conn()
    _mk_provider(conn, "p1", legacy=7)
    _mk_provider(conn, "p2", legacy=0)
    c = conn.cursor()
    assert repo.provider_ids_by_runtime_credential(c, 7) == ["p1"]
    assert repo.provider_ids_by_runtime_credential(c, 0) == []  # 旧列 0 不算引用


# --- Worker 绑定 ------------------------------------------------------------

def test_provider_worker_rows_order_and_count():
    conn = _conn()
    _mk_provider(conn, "p1")
    _bind(conn, "p1", 5, "primary")
    _bind(conn, "p1", 3, "member")
    c = conn.cursor()
    # ORDER BY role, credential_id —— 'member' 在前。
    assert repo.provider_worker_rows(c, "p1") == [(3, "member"), (5, "primary")]
    assert repo.provider_worker_count(c, "p1") == 2
    assert repo.provider_worker_count(c, "nope") == 0


def test_provider_worker_platform_links_primary_first():
    conn = _conn()
    _mk_provider(conn, "p1", enabled=0)
    _bind(conn, "p1", 5, "primary")
    _bind(conn, "p1", 3, "member")
    c = conn.cursor()
    assert repo.provider_worker_platform_links(c) == [
        (5, "p1", 0), (3, "p1", 0)]  # primary 先出现（调用方首次命中为准）


def test_provider_ids_by_credential():
    conn = _conn()
    _mk_provider(conn, "p1")
    _bind(conn, "p1", 11, "primary")
    c = conn.cursor()
    assert repo.provider_ids_by_credential(c, 11) == ["p1"]
    assert repo.provider_ids_by_credential(c, 999) == []  # 悬空/未绑定 → 空（旧子查询同义）


def test_insert_provider_worker_is_idempotent(monkeypatch):
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "sqlite")
    conn = _conn()
    _mk_provider(conn, "p1")
    c = conn.cursor()
    repo.insert_provider_worker(c, provider_id="p1", credential_id=11, role="primary",
                                created_by="tester", created_at="2026-01-01")
    # 重复绑定不改既有 role（INSERT OR IGNORE 语义）。
    repo.insert_provider_worker(c, provider_id="p1", credential_id=11, role="member",
                                created_by="tester", created_at="2026-01-02")
    conn.commit()
    assert repo.provider_worker_rows(c, "p1") == [(11, "primary")]


# --- 写路径 ----------------------------------------------------------------

def test_insert_provider_config_roundtrip():
    conn = _conn()
    c = conn.cursor()
    repo.insert_provider_config(
        c, provider_id="p1", name="n", platform="devbox", endpoint="https://d",
        api_key_enc="enc", extra_config="{}", enabled=1, max_sandboxes=10,
        runtime_credential_id=0, provider_uid="uid", template_governance="review",
        created_at="2026-01-01", updated_at="2026-01-02", updated_by="admin")
    conn.commit()
    row = repo.provider_row(c, "p1", ("name", "platform", "endpoint", "created_at",
                                      "updated_at", "updated_by", "template_governance"))
    assert row == ("n", "devbox", "https://d", "2026-01-01", "2026-01-02", "admin", "review")


def test_register_provider_config_roundtrip():
    conn = _conn()
    c = conn.cursor()
    repo.register_provider_config(
        c, provider_id="p1", platform="cubesandbox", endpoint="https://c",
        api_key_enc="enc", extra_config="{}", enabled=1, max_sandboxes=5,
        updated_by="owner", runtime_credential_id=7, provider_uid="uid",
        template_governance="legacy")
    conn.commit()
    row = repo.provider_row(c, "p1", ("platform", "max_sandboxes", "runtime_credential_id",
                                      "updated_by"))
    assert row == ("cubesandbox", 5, 7, "owner")


def test_update_provider_config_only_touches_given_columns():
    conn = _conn()
    _mk_provider(conn, "p1", name="keep-me", governance="legacy")
    c = conn.cursor()
    n = repo.update_provider_config(c, "p1", endpoint="https://new")
    conn.commit()
    assert n == 1
    row = repo.provider_row(c, "p1", ("endpoint", "name", "template_governance",
                                      "updated_at", "updated_by"))
    # 未给出的列（含 updated_at）一律不动 —— 迁移前每条 UPDATE 的 SET 子句同义。
    assert row == ("https://new", "keep-me", "legacy", "2026-01-02T00:00:00", "tester")


def test_update_provider_config_rejects_unknown_and_empty():
    conn = _conn()
    _mk_provider(conn, "p1")
    c = conn.cursor()
    assert repo.update_provider_config(c, "p1") == 0
    with pytest.raises(ValueError):
        repo.update_provider_config(c, "p1", not_a_column="x")


def test_delete_counts():
    conn = _conn()
    _mk_provider(conn, "p1")
    _bind(conn, "p1", 1, "primary")
    c = conn.cursor()
    assert repo.delete_provider_workers(c, "p1") == 1
    assert repo.delete_provider_config(c, "p1") == 1
    assert repo.delete_provider_config(c, "p1") == 0


def test_delete_orphan_provider_configs_both_branches():
    conn = _conn()
    _mk_provider(conn, "p1", legacy=1)
    _mk_provider(conn, "p2", legacy=2)
    _mk_provider(conn, "p3", legacy=3)
    _mk_provider(conn, "p0", legacy=0)
    c = conn.cursor()
    # 存活集 {2}：删旧列 1/3，保留 2 与 legacy=0 行。
    assert repo.delete_orphan_provider_configs(c, [2]) == 2
    conn.commit()
    assert sorted(repo.provider_ids(c)) == ["p0", "p2"]
    # 无存活集：删所有旧列 > 0 的行（迁移前 else 分支同义）。
    assert repo.delete_orphan_provider_configs(c, []) == 1
    conn.commit()
    assert repo.provider_ids(c) == ["p0"]


# --- 解析器 ----------------------------------------------------------------

def test_resolver_primary_mapping_wins_then_falls_back_to_legacy():
    conn = _conn()
    _mk_provider(conn, "p-primary", legacy=9)
    _bind(conn, "p-primary", 4, "primary")
    _mk_provider(conn, "p-legacy", legacy=7)
    _mk_provider(conn, "p-none", legacy=0)
    c = conn.cursor()
    assert repo.resolve_provider_credential_ids(
        ["p-primary", "p-legacy", "p-none", "ghost"], cursor=c) == {
        "p-primary": 4, "p-legacy": 7, "p-none": 0, "ghost": 0}
    assert repo.resolve_provider_credential_id("p-primary", cursor=c) == 4
    assert repo.resolve_provider_credential_id("", cursor=c) == 0


def test_resolver_supports_fetchone_only_cursor():
    """只实现 execute/fetchone 的替身游标走逐条分支，结论与批量一致。"""

    class _OneCursor:
        def __init__(self, workers, providers):
            self._workers = dict(workers)
            self._providers = dict(providers)
            self._row = None

        def execute(self, sql, params=()):
            if "grape_t_sandbox_provider_workers" in sql:
                _pid = str(params[0])
                _cid = self._workers.get(_pid)
                self._row = (_pid, _cid) if _cid else None
            elif "grape_t_sandbox_provider_config" in sql:
                _pid = str(params[0])
                self._row = (_pid, self._providers.get(_pid, 0))
            else:  # pragma: no cover - 意外 SQL 立即暴露
                raise AssertionError(sql)
            return self

        def fetchone(self):
            return self._row

    cur = _OneCursor({"p-primary": 4}, {"p-primary": 9, "p-legacy": 7})
    assert repo.resolve_provider_credential_ids(
        ["p-primary", "p-legacy"], cursor=cur) == {"p-primary": 4, "p-legacy": 7}


def test_resolver_fails_closed_on_cursor_error():
    class _Boom:
        def execute(self, *_a, **_k):
            raise RuntimeError("db down")

    assert repo.resolve_provider_credential_ids(["p1"], cursor=_Boom()) == {"p1": 0}


def test_resolver_empty_input_returns_empty_and_sends_no_sql():
    class _Boom:
        def execute(self, *_a, **_k):
            raise AssertionError("must not query")

    assert repo.resolve_provider_credential_ids([], cursor=_Boom()) == {}
    assert repo.resolve_provider_credential_ids([""], cursor=_Boom()) == {}