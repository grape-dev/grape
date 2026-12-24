"""Issue #5011 端点级回归：GET /api/settings/sandbox-provider-configs。

缺陷：list_provider_configs() 的 SELECT 输出 9 列（provider_uid 下标 8），
响应组装却读 r[9] → 任意非空结果必 IndexError（HTTP 500）。
修复契约：
- N1 含 provider_uid 列的库：端点不塌，configs[] 非空，provider_uid 取自该列（下标 8）；
- N2 对外语义 provider == platform 不变；
- N3 旧库缺 provider_uid 列（迁移前启动）：不得变成 SQL 1146/no such column，
  provider_uid 降级为空串且仍返回 200。

全部用内存 sqlite 建表 + patch 读通道，不触碰真实库。
"""
import contextlib
import sqlite3
from unittest.mock import patch

_TABLE = "grape_t_sandbox_provider_config"
_PROVIDER_UID = "ad91a818-739b-4aa7-ac32-5e51793effa2"
_CRED_ID = 1000677

_BASE_COLS_SQL = """
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform VARCHAR(64) NOT NULL DEFAULT '',
    endpoint VARCHAR(512) NOT NULL DEFAULT '',
    api_key_enc TEXT,
    extra_config TEXT,
    enabled INTEGER DEFAULT 1,
    max_sandboxes INTEGER DEFAULT 10,
    runtime_credential_id INTEGER NOT NULL DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_by VARCHAR(64) DEFAULT ''
"""


def _build_conn(with_uid: bool) -> sqlite3.Connection:
    """内存 sqlite：with_uid=False 模拟缺 provider_uid 的存量旧库。"""
    # check_same_thread=False：TestClient 的同步端点跑在 worker 线程
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    uid_col = ", provider_uid VARCHAR(36) DEFAULT ''" if with_uid else ""
    conn.execute(f"CREATE TABLE {_TABLE} ({_BASE_COLS_SQL}{uid_col})")
    cols = ["platform", "endpoint", "api_key_enc", "extra_config", "enabled",
            "runtime_credential_id"]
    vals = ["huawei", "https://sandbox.example.com", "enc-key",
            '{"region": "cn-north-4"}', 1, _CRED_ID]
    if with_uid:
        cols.append("provider_uid")
        vals.append(_PROVIDER_UID)
    conn.execute(
        f"INSERT INTO {_TABLE} ({', '.join(cols)}) VALUES ({', '.join('?' * len(vals))})",
        vals,
    )
    conn.commit()
    return conn


@contextlib.contextmanager
def _reader_ctx(conn: sqlite3.Connection):
    """替代 src.kernel.bulk_read.reader 的读游标上下文。"""
    cur = conn.cursor()
    try:
        yield cur
    finally:
        cur.close()


def _patches(conn: sqlite3.Connection):
    from src.domains.mgmt.routes import settings
    return (
        patch("src.kernel.bulk_read.reader", lambda domain="": _reader_ctx(conn)),
        # Provider→凭据解析已收口到 provider_credential_ref，它自己取 mgmt 连接
        # （不经 bulk_read），内存 sqlite 替身插不进去。本用例只验展示契约，按
        # 「无 primary 映射 → 回退 provider_config.runtime_credential_id」的既定
        # 解析结果固定（与真实库上该行没有 provider_workers 映射时一致）。
        patch.object(settings, "_sb_provider_credential_ids",
                     lambda pids, cursor=None: {str(p): _CRED_ID
                                                for p in (pids or [])}),
        patch.object(settings, "_sb_cred_brief_map",
                     lambda: {_CRED_ID: ("88-sandbox", "global", "", "", "")}),
    )


@contextlib.contextmanager
def _patched(conn: sqlite3.Connection):
    with contextlib.ExitStack() as st:
        for p in _patches(conn):
            st.enter_context(p)
        yield


def _call_endpoint(conn: sqlite3.Connection) -> dict:
    from src.domains.mgmt.routes import settings
    with _patched(conn):
        # 平台管理员判据已收窄为认证依赖回填的 token_type=admin /
        # is_platform_admin（不再接受 role 自报，见 settings._is_platform_admin）；
        # 用当前契约形状的身份，才测得到「管理员全量可见」这一条。
        return settings.list_provider_configs(
            user={"id": 1, "username": "tester", "token_type": "admin"})


def test_provider_configs_with_uid_column():
    """N1/N2：9 列结果读取不越界，provider_uid 取第 9 列（下标 8），provider == platform。"""
    conn = _build_conn(with_uid=True)
    try:
        out = _call_endpoint(conn)
    finally:
        conn.close()
    configs = out["configs"]
    assert len(configs) == 1, configs
    cfg = configs[0]
    assert cfg["provider_uid"] == _PROVIDER_UID
    assert cfg["provider"] == "huawei"
    assert cfg["name"] == "88-sandbox"
    assert cfg["runtime_credential_id"] == _CRED_ID
    assert cfg["api_key"] == "***"
    assert cfg["extra_config"] == {"region": "cn-north-4"}


def test_provider_configs_legacy_db_without_uid_column():
    """N3：旧库缺 provider_uid 列 → 降级空串，不得抛 no such column / IndexError。"""
    conn = _build_conn(with_uid=False)
    try:
        out = _call_endpoint(conn)
    finally:
        conn.close()
    configs = out["configs"]
    assert len(configs) == 1, configs
    assert configs[0]["provider_uid"] == ""
    assert configs[0]["provider"] == "huawei"


def test_provider_configs_http_200_with_uid():
    """端点级：真实路由 + 依赖注入下返回 200 且 configs[] 非空。"""
    from fastapi.testclient import TestClient
    from src.api.deps import require_no_session_token
    from src.api.main import app
    from src.domains.mgmt.routes import settings

    conn = _build_conn(with_uid=True)
    # 同 _call_endpoint：平台管理员判据只认认证回填的 token_type=admin。
    app.dependency_overrides[require_no_session_token] = (
        lambda: {"id": 1, "username": "tester", "token_type": "admin"})
    try:
        with _patched(conn):
            resp = TestClient(app).get("/api/settings/sandbox-provider-configs")
    finally:
        app.dependency_overrides.pop(require_no_session_token, None)
        conn.close()
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["configs"], body
    assert body["configs"][0]["provider_uid"] == _PROVIDER_UID
    assert body["configs"][0]["provider"] == "huawei"
