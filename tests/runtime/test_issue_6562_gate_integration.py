"""Issue #6562：注册上报 → 落库 → claim 闸门的整条链路（真库，不是打桩）。

前面几套用例分别测生产者落盘、路由解析、闸门判定；这一套把它们串起来：
worker 注册载荷里的 `env_visibility` 经 `runtime_register` 写进 `agent_runtimes`，
再由 `service._env_visibility_allows` 按同一行判「能不能认领」。
"""
from __future__ import annotations

import json
import time
import uuid

import pytest

import src.domains.runtime.engine.service as svc
from src.domains.runtime.routes.runtime import RuntimeRegBody, runtime_register
from src.kernel.session_manager import db, db_lock
from probe_state_support import FakeRequest, cleanup, insert_credential, insert_runtime


def _register(cid: int, name: str, *, verdict: str, at: float | None = None) -> None:
    ev = {"backend": "dsh", "verdict": verdict, "channel": "GRAPE_AUTH_FILE",
          "channel_ok": verdict == "ok", "ready": verdict == "ok"}
    if at is not None:
        ev["at"] = at
    # 每调用一台独立设备名：全量跑时若共用 device_name，注册会顶掉别的用例的 runtime 行
    body = RuntimeRegBody(device_name=f"dev-6562-{uuid.uuid4().hex[:6]}", runtimes=[{
        "name": name, "version": "w-test", "healthy": True, "installed": True,
        "env_visibility": ev,
    }])
    runtime_register(body, FakeRequest(), credential_id=cid)


def _env_cols(rid: int):
    with db_lock:
        return db.cursor().execute(
            "SELECT env_probe_verdict, env_probed_at, env_visibility "
            "FROM agent_runtimes WHERE id=?", (rid,)).fetchone()


def _rid_for(name: str) -> int:
    """注册会按设备重建 runtime 行，行 id 可能变；以 runtime name 定位当前行。"""
    with db_lock:
        row = db.cursor().execute(
            "SELECT id FROM agent_runtimes WHERE name=? ORDER BY id DESC LIMIT 1",
            (name,)).fetchone()
    assert row, f"runtime {name} not registered"
    return int(row[0])


@pytest.fixture()
def rt(monkeypatch):
    monkeypatch.setattr(svc, "_env_vis_columns_missing", False, raising=False)
    cid = insert_credential("cred-6562g")
    name = f"dsh-6562-{uuid.uuid4().hex[:6]}"
    rid = insert_runtime(cid, name)
    try:
        yield cid, rid, name
    finally:
        cleanup(cid)


def test_register_fail_blocks_broadcast_claim_but_not_bound(rt):
    cid, rid, name = rt
    _register(cid, name, verdict="fail", at=time.time())
    rid = _rid_for(name)

    verdict, probed_at, ev_json = _env_cols(rid)
    assert verdict == "fail"
    assert probed_at and "T" in probed_at
    assert json.loads(ev_json)["verdict"] == "fail"

    assert svc._env_visibility_allows(rid) is False
    # 定向/许可链认领不受闸门影响
    assert svc._env_visibility_allows(rid, bound=True) is True


def test_register_ok_clears_block(rt):
    cid, rid, name = rt
    _register(cid, name, verdict="fail", at=time.time())
    assert svc._env_visibility_allows(_rid_for(name)) is False
    _register(cid, name, verdict="ok", at=time.time())
    assert svc._env_visibility_allows(_rid_for(name)) is True


def test_stale_probe_does_not_keep_blocking(rt):
    """超过 24h 的 fail 结论必须放行——否则被隔离的机器永远等不到恢复。"""
    cid, rid, name = rt
    _register(cid, name, verdict="fail", at=time.time() - 48 * 3600)
    assert svc._env_visibility_allows(_rid_for(name)) is True


def test_missing_at_falls_back_to_now_and_blocks(rt):
    cid, rid, name = rt
    _register(cid, name, verdict="fail", at=None)
    # 没有探针时间 → 服务端按当前时间记账，仍应拦（不能因为缺字段就放行）
    assert svc._env_visibility_allows(_rid_for(name)) is False