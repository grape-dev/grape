"""fix 2：rta_ 沙箱凭据模板列表 BOLA（settings.py GET /sandbox-templates）。

审查结论（P0）：cloud_worker 分支把 `?provider_id=` 当作普通过滤条件，未与
`provider_ids_by_credential(凭据)` 求交——任一 rta_ 凭据都能列举同平台其他
Provider 的模板；同时查询用 `SELECT t.*`，把内部列整行下发。

本文件看护：
1. 自己的 Provider → 200，且只返回自己的模板；
2. 别人的 Provider → 403 PROVIDER_NOT_VISIBLE（不泄露模板内容）；
3. 不存在的 Provider → 404 PROVIDER_NOT_FOUND；
4. 不带 provider_id → 只返回自己 Provider 的模板（不越界）；
5. 显式列：响应行不含模板内部列（last_check_error / visibility / missing_since 等）。
"""
import hashlib
import os
import secrets
import uuid
from datetime import datetime, timezone

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.kernel.sandbox_uid import new_row_uid as _uid

MARK = "tbola"
NOW = datetime.now(timezone.utc).isoformat()


def _mk_transport_cred(token: str, name: str) -> int:
    """runtime_credentials 行（rta_ 凭据的 scope 查询按 token_hash 命中）。"""
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM runtime_credentials WHERE name=?", (name,))
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, device_name, scope, owner_name, status) "
            "VALUES (?,?,?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), name, f"{MARK}-host",
             "user", f"{MARK}_owner", "active"))
        db.commit()
        c.execute("SELECT id FROM runtime_credentials WHERE name=?", (name,))
        return int(c.fetchone()[0])


def _mk_provider(cred_id: int, platform: str) -> str:
    pid = _uid()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, platform, endpoint, api_key_enc, extra_config, enabled, max_sandboxes, "
            " runtime_credential_id, updated_by) VALUES (?,?,?,?,?,?,?,?,?)",
            (pid, platform, "http://sandbox.invalid", "", "{}", 1, 10, cred_id, MARK))
        # 新模型权威绑定：provider_workers primary（BOLA 求交用的就是这张表）。
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) "
            "VALUES (?,?,?,?,?)", (pid, cred_id, "primary", MARK, NOW))
        db.commit()
    return pid


def _mk_template(provider_id: str, template_id: str) -> str:
    row_id = _uid()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_templates "
            "(id, name, provider_id, template_id, alias, description, engines, preinstalled, "
            " disk_size_mb, enabled, created_at, updated_at, created_by, updated_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (row_id, f"{template_id}-name", provider_id, template_id, "", "", "[]", "{}",
             0, 1, NOW, NOW, MARK, MARK))
        db.commit()
    return row_id


@pytest.fixture(scope="module")
def sandbox():
    token_a = "rta_" + secrets.token_urlsafe(24)
    token_b = "rta_" + secrets.token_urlsafe(24)
    cid_a = _mk_transport_cred(token_a, f"{MARK}-cred-a")
    cid_b = _mk_transport_cred(token_b, f"{MARK}-cred-b")
    pid_a = _mk_provider(cid_a, "cube")
    pid_b = _mk_provider(cid_b, "cube")
    _mk_template(pid_a, f"{MARK}-tid-a")
    _mk_template(pid_b, f"{MARK}-tid-b")
    client = TestClient(app)
    try:
        yield {"client": client, "token_a": token_a, "pid_a": pid_a, "pid_b": pid_b}
    finally:
        with db_lock:
            c = db.cursor()
            for pid in (pid_a, pid_b):
                c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
                c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            c.execute("DELETE FROM runtime_credentials WHERE name IN (?, ?)",
                      (f"{MARK}-cred-a", f"{MARK}-cred-b"))
            db.commit()


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def test_own_provider_is_allowed_and_scoped(sandbox):
    r = sandbox["client"].get(
        "/api/settings/sandbox-templates", params={"provider_id": sandbox["pid_a"]},
        headers=_h(sandbox["token_a"]))
    assert r.status_code == 200, r.text
    rows = r.json().get("templates") or r.json().get("items") or []
    assert rows, r.text
    assert {str(x.get("provider_id")) for x in rows} == {sandbox["pid_a"]}


def test_cross_credential_provider_is_denied(sandbox):
    """别人的 Provider → 403，且响应里不得出现对方模板。"""
    r = sandbox["client"].get(
        "/api/settings/sandbox-templates", params={"provider_id": sandbox["pid_b"]},
        headers=_h(sandbox["token_a"]))
    assert r.status_code == 403, r.text
    body = r.json()
    detail = body.get("detail") or {}
    assert "PROVIDER_NOT_VISIBLE" in str(detail), body
    assert f"{MARK}-tid-b" not in r.text


def test_unknown_provider_is_404(sandbox):
    r = sandbox["client"].get(
        "/api/settings/sandbox-templates", params={"provider_id": "no-such-provider-bola"},
        headers=_h(sandbox["token_a"]))
    assert r.status_code == 404, r.text
    assert "PROVIDER_NOT_FOUND" in r.text


def test_unfiltered_list_does_not_leak_other_credential(sandbox):
    """不带 provider_id：只返回自己名下 Provider 的模板（旧实现按 platform JOIN 会串）。"""
    r = sandbox["client"].get("/api/settings/sandbox-templates",
                              headers=_h(sandbox["token_a"]))
    assert r.status_code == 200, r.text
    assert sandbox["pid_b"] not in r.text
    assert f"{MARK}-tid-b" not in r.text


def test_explicit_columns_no_internal_fields(sandbox):
    """显式列：不整行下发内部列（SELECT t.* 的回归锚点）。"""
    r = sandbox["client"].get(
        "/api/settings/sandbox-templates", params={"provider_id": sandbox["pid_a"]},
        headers=_h(sandbox["token_a"]))
    assert r.status_code == 200, r.text
    rows = r.json().get("templates") or []
    assert rows, r.text
    row = rows[0]
    for leaked in ("visibility", "last_check_error", "missing_since", "source_checked_at"):
        assert leaked not in row, f"内部列 {leaked} 不得下发: {row}"
    # Worker 注册消费的必要字段仍在
    for need in ("id", "template_id", "provider_id", "name", "engines", "preinstalled",
                 "disk_size_mb", "template_uid"):
        assert need in row, f"缺少 Worker 注册所需字段 {need}: {row}"