"""Issue #6562：注册上报 → 落库 → claim 闸门的整条链路（真库，不是打桩）。

前面几套用例分别测生产者落盘、路由解析、闸门判定；这一套把它们串起来：
worker 注册载荷里的 `env_visibility` 经 `runtime_register` 写进 `agent_runtimes`，
再由 `service._env_visibility_allows` 按同一行判「能不能认领」。
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid

import pytest

import src.domains.runtime.engine.service as svc
from src.domains.runtime.routes.runtime import RuntimeRegBody, runtime_register
from src.kernel.session_manager import db, db_lock
from probe_state_support import FakeRequest, cleanup, now_iso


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


def _rid_for(cid: int, name: str) -> int:
    """注册会建/合并 runtime 行，行 id 不稳定：按凭据+名字取当前存活行。"""
    with db_lock:
        row = db.cursor().execute(
            "SELECT id FROM agent_runtimes WHERE credential_id=? AND lower(name)=lower(?) "
            "ORDER BY id DESC LIMIT 1", (cid, name)).fetchone()
    if not row:
        with db_lock:
            _all = db.cursor().execute(
                "SELECT id,name,credential_id,status,installed FROM agent_runtimes "
                "WHERE credential_id=? OR lower(name)=lower(?)", (cid, name)).fetchall()
            _cred = db.cursor().execute(
                "SELECT id,status FROM runtime_credentials WHERE id=?", (cid,)).fetchone()
        raise AssertionError(f"runtime {name} missing for credential {cid}; "
                             f"rows={_all}; credential={_cred}")
    return int(row[0])


def _mk_cred() -> int:
    """造凭据，**显式指定远离共享区间的高位 id**。

    全量跑时 sqlite 会复用被删凭据的 id，别的用例按固定 id / 短前缀名删凭据或引擎，
    会把本用例刚造的凭据连行一起删掉（实测 credential=None）。用 7000000+ 段避开
    共享数据库里所有固定 id（9731/9761/900001…）与按名字前缀清理的集合。
    """
    _attempts = []
    _retry_after = 0.0
    for _ in range(20):
        if _retry_after:
            # 退避必须在 db_lock 之外：持锁 sleep 会阻塞同进程其它线程/用例的落库。
            time.sleep(_retry_after)
            _retry_after = 0.0
        cid = 7_000_000 + int(uuid.uuid4().int % 900_000)
        with db_lock:
            try:
                db.cursor().execute(
                    "INSERT INTO runtime_credentials "
                    "(id, token_hash, name, device_name, scope, owner_name, status, last_seen_at) "
                    "VALUES (?,?,?,?, 'global', '', 'active', ?)",
                    (cid, f"h_{uuid.uuid4().hex[:10]}", f"cred-6562g-{cid}",
                     f"dev-6562-{cid}", now_iso()))
                db.commit()
                return cid
            except sqlite3.IntegrityError as exc:  # 只可能撞主键/唯一键
                db.rollback()
                _attempts.append(str(exc))
            except sqlite3.OperationalError as exc:  # 库忙/表被重命名：出锁后短暂退避
                db.rollback()
                _attempts.append(str(exc))
                _retry_after = 0.05
    raise RuntimeError(
        f"could not allocate test credential id after 20 attempts: {_attempts[-3:]}")


def _schema_ready() -> bool:
    needed = {"agent_runtimes", "runtime_credentials", "audit_logs", "managed_repos"}
    with db_lock:
        rows = db.cursor().execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?,?,?)",
            tuple(sorted(needed))).fetchall()
    return {r[0] for r in rows} == needed


@pytest.fixture()
def rt(monkeypatch):
    if not _schema_ready():
        pytest.fail("共享 session DB 被其它用例重建/缺表（managed_repos 等）；"
                    "本用例需要干净库，CI 的 #6562 套件串行执行时不受影响")
    monkeypatch.setattr(svc, "_env_vis_columns_missing", False, raising=False)
    cid = _mk_cred()
    name = f"dsh-6562-{uuid.uuid4().hex[:6]}"
    # 不预插 runtime：注册写入的行才是被测对象；预插行会被注册的合并逻辑当作重复行清掉
    try:
        yield cid, name
    finally:
        cleanup(cid)


def test_register_fail_blocks_broadcast_claim_but_not_bound(rt):
    cid, name = rt
    _register(cid, name, verdict="fail", at=time.time())
    rid = _rid_for(cid, name)

    verdict, probed_at, ev_json = _env_cols(rid)
    assert verdict == "fail"
    assert probed_at and "T" in probed_at
    assert json.loads(ev_json)["verdict"] == "fail"

    assert svc._env_visibility_allows(rid) is False
    # 定向/许可链认领不受闸门影响
    assert svc._env_visibility_allows(rid, bound=True) is True


def test_register_ok_clears_block(rt):
    cid, name = rt
    _register(cid, name, verdict="fail", at=time.time())
    assert svc._env_visibility_allows(_rid_for(cid, name)) is False
    _register(cid, name, verdict="ok", at=time.time())
    assert svc._env_visibility_allows(_rid_for(cid, name)) is True


def test_stale_probe_does_not_keep_blocking(rt):
    """超过 24h 的 fail 结论必须放行——否则被隔离的机器永远等不到恢复。"""
    cid, name = rt
    _register(cid, name, verdict="fail", at=time.time() - 48 * 3600)
    assert svc._env_visibility_allows(_rid_for(cid, name)) is True


def test_missing_at_falls_back_to_now_and_blocks(rt):
    cid, name = rt
    _register(cid, name, verdict="fail", at=None)
    # 没有探针时间 → 服务端按当前时间记账，仍应拦（不能因为缺字段就放行）
    assert svc._env_visibility_allows(_rid_for(cid, name)) is False