"""[旧 valid 失效] DevBox Provider 改 api_key/endpoint 后必须重新校验。

缺口：Provider 已是 ``valid`` 时改接入配置，状态机仍停在 valid，任务派发/claim
继续放行 —— 旧 Key 的校验结论被用来背书新 Key。

本文件看护三条写入口（settings PUT / admin PUT+POST / runtime worker 重报的
mgmt public update_sandbox_provider）：
1. DevBox 改 api_key → ``pending`` + validate_cred ``queued``，旧 valid/error/
   validated_at 全部失效；
2. DevBox 改 endpoint 同样；
3. Cube（非 DevBox）改 key → 校验状态与 job 完全不变（行为不变）；
4. 无 Worker → 保持 pending + job queued（不直连平台、不伪造 valid）；
5. runtime worker 重报路径同样重置；
6. admin 新建 DevBox Provider 从 pending 起步。
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import uuid
from datetime import datetime, timezone

# 测试用合成密钥（32 bytes，非真实 secret；同 tests/mgmt/test_install_pool.py 口径）
os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      base64.urlsafe_b64encode(bytes(range(32))).decode())

import pytest

from src.kernel.session_manager import db, db_lock


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mk_provider(*, platform: str = "devbox", validation_status: str = "valid",
                 endpoint: str = "https://old.example", api_key_enc: str = "enc:old",
                 validation_error: str = "", with_worker: bool = False):
    pid = f"pcr-{uuid.uuid4().hex[:12]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            # 被测对象是 admin 管理的 global Provider：凭据 scope 必须是 global，
            # 否则归属闸会按 user Provider 拒绝 admin 写入口（那是另一条安全边界）。
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, owner_name, credential_uid, scope) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", f"cred-{uuid.uuid4().hex[:8]}", "sandbox",
             platform, "active", "pcr-owner", str(uuid.uuid4()), "global"))
        cid = int(c.lastrowid)
        now = _now()
        validated_at = now if validation_status == "valid" else ""
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
            "created_at, updated_at, updated_by, validation_status, validation_error, "
            "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "pcr-test", platform, endpoint, api_key_enc, "{}", 1, 10, cid,
             str(uuid.uuid4()), "review", now, now, "pcr-owner", validation_status,
             validation_error or ("" if validation_status == "valid" else "old error"),
             validated_at))
        if with_worker:
            c.execute(
                "INSERT INTO grape_t_sandbox_provider_workers "
                "(provider_id, credential_id, role, created_by, created_at) "
                "VALUES (?,?,?,?,?)", (pid, cid, "primary", "tester", now))
        db.commit()
    return pid, cid


def _cleanup(pid: str, cid: int) -> None:
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        c.execute("DELETE FROM audit_logs WHERE detail LIKE ?", (f"%{pid}%",))
        db.commit()


def _row(pid: str):
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT validation_status, validation_error, validated_at, enabled, endpoint "
            "FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        return c.fetchone()


def _validate_jobs(pid: str):
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, status, job_type, payload_json, claimed_by "
            "FROM grape_t_sandbox_worker_jobs "
            "WHERE provider_id=? AND job_type='validate_cred'", (pid,))
        return c.fetchall()


def _worker_count(pid: str) -> int:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_workers "
                  "WHERE provider_id=?", (pid,))
        return int(c.fetchone()[0] or 0)


def _user() -> dict:
    # is_admin 让 settings 的 owner 判定直接放行（本用例只关注校验状态机）。
    return {"id": 9971, "username": "pcr-owner", "is_admin": 1}


def _admin() -> dict:
    return {"id": 9, "username": "console-admin"}


@pytest.fixture()
def devbox_provider():
    pid, cid = _mk_provider(validation_error="stale valid error")
    try:
        yield pid, cid
    finally:
        _cleanup(pid, cid)


@pytest.fixture()
def cube_provider():
    pid, cid = _mk_provider(platform="cubesandbox", endpoint="https://cube.example")
    try:
        yield pid, cid
    finally:
        _cleanup(pid, cid)


@pytest.fixture()
def devbox_enabled():
    """清空显式下架环境变量并重载平台注册表（同 test_devbox_no_manual_key_guard）。"""
    from src.domains.runtime.agents.sandbox import backends as _b
    orig = os.environ.get("GRAPESANDBOX_DISABLED_PLATFORMS")
    os.environ["GRAPESANDBOX_DISABLED_PLATFORMS"] = ""
    _b.reload_registries()
    yield
    if orig is None:
        os.environ.pop("GRAPESANDBOX_DISABLED_PLATFORMS", None)
    else:
        os.environ["GRAPESANDBOX_DISABLED_PLATFORMS"] = orig
    _b.reload_registries()


def _assert_pending_queued(pid: str, *, payload_cred: int):
    row = _row(pid)
    assert row[0] == "pending", row
    assert row[1] == "", "old validation_error must be cleared"
    assert not row[2], "old validated_at must be cleared"
    assert int(row[3]) == 1, "enabled must stay untouched"
    jobs = _validate_jobs(pid)
    assert len(jobs) == 1, jobs
    assert jobs[0][1] == "queued" and jobs[0][2] == "validate_cred"
    payload = json.loads(jobs[0][3] or "{}")
    assert payload.get("provider_id") == pid
    assert int(payload.get("credential_id") or 0) == payload_cred
    return jobs[0]


# ── 1. settings：改 key ───────────────────────────────────────────────────

def test_settings_devbox_key_change_invalidates_old_valid(devbox_provider):
    from src.domains.mgmt.routes.settings import update_sandbox_provider
    pid, cid = devbox_provider
    assert _row(pid)[0] == "valid"
    update_sandbox_provider(
        pid, {"endpoint": "https://old.example", "api_key": "sk-new"},
        user=_user())
    _assert_pending_queued(pid, payload_cred=cid)
    from src.domains.mgmt.provider_validation import provider_state
    st = provider_state(pid)
    assert st["validation_status"] == "pending"
    assert st["validation_display"] == "pending"


# ── 2. settings：改 endpoint ─────────────────────────────────────────────

def test_settings_devbox_endpoint_change_invalidates_old_valid(devbox_provider):
    from src.domains.mgmt.routes.settings import update_sandbox_provider
    pid, cid = devbox_provider
    update_sandbox_provider(
        pid, {"endpoint": "https://new.example"}, user=_user())
    row = _row(pid)
    assert row[4] == "https://new.example"
    _assert_pending_queued(pid, payload_cred=cid)


# ── 3. Cube：改 key 行为不变 ─────────────────────────────────────────────

def test_cube_key_change_keeps_validation_state(cube_provider):
    from src.domains.mgmt.routes.settings import update_sandbox_provider
    pid, _cid = cube_provider
    update_sandbox_provider(
        pid, {"endpoint": "https://cube.example", "api_key": "sk-cube-new"},
        user=_user())
    row = _row(pid)
    assert row[0] == "valid", "Cube must not be forced into validation"
    assert int(row[3]) == 1
    assert _validate_jobs(pid) == [], "Cube change must not enqueue validate_cred"


# ── 4. 无 Worker：pending + queued，不伪造 valid ──────────────────────────

def test_devbox_change_without_worker_stays_pending_queued(devbox_provider):
    from src.domains.mgmt.routes.settings import update_sandbox_provider
    pid, cid = devbox_provider
    assert _worker_count(pid) == 0, "fixture must not bind any Worker"
    update_sandbox_provider(
        pid, {"endpoint": "https://old.example", "api_key": "sk-new"},
        user=_user())
    job = _assert_pending_queued(pid, payload_cred=cid)
    assert not job[4], "no Worker may claim the job (stays queued)"


# ── 5. admin PUT：同样重置并入队 ─────────────────────────────────────────

def test_admin_update_devbox_key_change_invalidates_old_valid(devbox_provider, monkeypatch):
    from src.domains.mgmt.admin import sandbox_providers as sp
    from src.domains.mgmt.admin.sandbox_providers import (
        ProviderUpdateBody,
        admin_update_provider,
    )
    # 本用例验证的是「admin 改 key 会把旧 valid 重置为 pending 并入队」的状态机；
    # admin 可见性闸门（_provider_visible_in_admin）的 fail-closed 判定由 vis 子任务
    # 单独修正，这里按单测边界隔离它，不对 404 语义做任何断言。
    monkeypatch.setattr(
        "src.domains.mgmt.admin.global_workers_support._require_global_provider",
        lambda *_a, **_k: None)
    pid, cid = devbox_provider
    admin_update_provider(pid, ProviderUpdateBody(api_key="sk-admin-new"), admin=_admin())
    _assert_pending_queued(pid, payload_cred=cid)


# ── 6. admin POST：新建 DevBox Provider 从 pending 起步 ──────────────────

def test_admin_create_devbox_provider_starts_pending(devbox_enabled):
    from src.domains.mgmt.admin.sandbox_providers import (
        ProviderCreateBody,
        admin_create_provider,
    )
    out = admin_create_provider(
        ProviderCreateBody(name=f"pcr-create-{uuid.uuid4().hex[:6]}",
                           platform="devbox", endpoint="https://devbox-create.example",
                           api_key="sk-create", extra_config={}, max_sandboxes=10),
        admin=_admin())
    pid = out["provider_id"]
    try:
        _assert_pending_queued(pid, payload_cred=0)
    finally:
        _cleanup(pid, 0)


# ── 7. runtime worker 重报路径（mgmt public 原语）───────────────────────

def test_worker_reported_connection_change_requeues_validation(devbox_provider, monkeypatch):
    """worker 重报新 endpoint/key 走同一 public 原语，也必须让旧 valid 失效。"""
    from src.domains.mgmt import public as mg
    from src.kernel import db_registry
    from src.kernel.crypto import encrypt

    pid, cid = devbox_provider

    class _Cur:
        # mgmt public 的 SQL 是 %s（MySQL 口径）；sqlite 测试库转成 ?。
        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, params=()):
            return self._cur.execute(sql.replace("%s", "?"), params)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    @contextlib.contextmanager
    def _mgmt_cursor(*_a, **_kw):
        with db_lock:
            yield _Cur(db.cursor())

    monkeypatch.setattr(db_registry, "cursor", _mgmt_cursor)
    n = mg.update_sandbox_provider(
        pid, "https://new.example", encrypt("sk-worker-new"), "{}", "sandbox-worker")
    assert n == 1
    _assert_pending_queued(pid, payload_cred=cid)
    assert _row(pid)[4] == "https://new.example"


def test_worker_report_same_config_does_not_reset(devbox_provider, monkeypatch):
    """幂等回归：worker 只补报模板（endpoint/key 未变）不得把 valid 打回 pending。"""
    from src.domains.mgmt import public as mg
    from src.kernel import db_registry

    pid, _cid = devbox_provider

    class _Cur:
        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, params=()):
            return self._cur.execute(sql.replace("%s", "?"), params)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    @contextlib.contextmanager
    def _mgmt_cursor(*_a, **_kw):
        with db_lock:
            yield _Cur(db.cursor())

    monkeypatch.setattr(db_registry, "cursor", _mgmt_cursor)
    n = mg.update_sandbox_provider(
        pid, "https://old.example", "enc:old", "{}", "sandbox-worker")
    assert n == 1
    row = _row(pid)
    assert row[0] == "valid", "same connection config must not invalidate validation"
    assert _validate_jobs(pid) == []