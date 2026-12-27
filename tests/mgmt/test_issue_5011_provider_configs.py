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
    cur = conn.cursor()
    try:
        yield cur
    finally:
        cur.close()


def _patches(conn: sqlite3.Connection):
    from src.domains.mgmt.routes import settings
    return (
        patch("src.kernel.bulk_read.reader", lambda domain="": _reader_ctx(conn)),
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
        return settings.list_provider_configs(
            user={"id": 1, "username": "tester", "token_type": "admin"})


def test_provider_configs_with_uid_column():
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
    from fastapi.testclient import TestClient
    from src.api.deps import require_no_session_token
    from src.api.main import app
    from src.domains.mgmt.routes import settings

    conn = _build_conn(with_uid=True)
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
