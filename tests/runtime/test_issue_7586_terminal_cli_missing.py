"""Issue #7586：引擎 CLI 缺失终态识别与注册/调度状态收敛。

切片覆盖（与 docs/issue-7586/task.md 对应）：
- 解析器收敛：探针默认走 os_adapter.find_cli，systemd 窄 PATH 下 fallback 目录可命中；
- 终态分类：cli_missing 归因、终态窗口不按 300s 续期、终态审计幂等、恢复通知；
- 脱敏：credential 只出前缀+hash，任何分支无令牌明文；
- installed 收敛：engine_health_ok 远端分支增 installed，写入侧派生 offline；
- 软归档：僵尸 runtime 幂等 soft_archive，不 DELETE。
"""
import os
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.runtime.engine import backend_capability as bc
from src.domains.runtime.engine import os_adapter as oa


# ── 切片 1：解析器收敛 ────────────────────────────────────────────────

class TestEngineSearchPaths:
    @pytest.mark.parametrize("tail", [
        os.path.join(".local", "bin"),
        os.path.join(".npm-global", "bin"),
        os.path.join(".bun", "bin"),
    ])
    def test_home_fallback_dirs_present(self, tail):
        home = oa.home_dir()
        paths = oa.engine_search_paths("codex")
        assert os.path.join(home, tail, "codex") in paths

    def test_npm_global_prefix_bin_present(self, monkeypatch):
        # `npm prefix -g` 指出的 prefix 可能不在 ~/.npm-global（/usr/local、/opt/homebrew 等）
        monkeypatch.setenv("npm_config_prefix", "/opt/npm-prefix")
        assert os.path.join("/opt/npm-prefix", "bin", "codex") in oa.engine_search_paths("codex")

    def test_npm_global_prefix_from_probed_npm(self, monkeypatch):
        # 无 env 覆盖时取 npm 自报 prefix；进程内缓存一次结果
        monkeypatch.delenv("npm_config_prefix", raising=False)
        monkeypatch.delenv("NPM_CONFIG_PREFIX", raising=False)
        monkeypatch.setitem(oa._NPM_PREFIX_CACHE, "prefix", "/opt/probed-prefix")
        assert os.path.join("/opt/probed-prefix", "bin", "codex") in oa.engine_search_paths("codex")

    def test_usr_local_bin_present(self):
        assert os.path.join("/usr/local/bin", "codex") in oa.engine_search_paths("codex")

    def test_root_bun_bin_present(self):
        # 仅验证 root 身份按 HOME 解析出的 bun 候选位（运行时搜索路径，非内网资产/路径泄漏）；
        # 非 root 身份无权读取，候选位按 euid 条件加入。
        if not oa.is_windows() and hasattr(os, "geteuid") and os.geteuid() == 0:
            assert "/root/.bun/bin/codex" in oa.engine_search_paths("codex")
        else:
            assert "/root/.bun/bin/codex" not in oa.engine_search_paths("codex")

    def test_dedup(self):
        paths = oa.engine_search_paths("codex")
        assert len(paths) == len(set(paths))


class TestProbeResolver:
    def test_default_resolver_is_find_cli(self, monkeypatch):
        monkeypatch.setattr(oa, "find_cli", lambda cli: f"/fallback/{cli}")
        out = bc.probe_engine_capability("codex", force=True)
        assert out["status"] == bc.STATUS_AVAILABLE
        assert out["executable"] == "/fallback/codex"

    def test_find_cli_hits_usr_local_bin_on_narrow_path(self, monkeypatch):
        # systemd 窄 PATH：shutil.which 解析不到，CLI 实际位于 /usr/local/bin
        monkeypatch.setattr(os, "environ", {**os.environ, "PATH": "/usr/bin:/bin"})
        monkeypatch.setattr(oa.shutil, "which", lambda cli: None)
        real_isfile = os.path.isfile

        def fake_isfile(path):
            return path == "/usr/local/bin/codex" or real_isfile(path)

        monkeypatch.setattr(oa.os.path, "isfile", fake_isfile)
        monkeypatch.setattr(oa.os, "access", lambda p, m: True)
        assert oa.find_cli("codex") == "/usr/local/bin/codex"
        out = bc.probe_engine_capability("codex", force=True)
        assert out["status"] == bc.STATUS_AVAILABLE
        assert out["executable"] == "/usr/local/bin/codex"

    def test_gui_desktop_host_excluded(self, monkeypatch):
        # 桌面 GUI 宿主（codearts.exe 落桌面安装根）不得被 fallback 目录扫描放行
        monkeypatch.setattr(oa, "is_gui_desktop_host",
                            lambda cli, path: path == "/usr/local/bin/codearts")
        monkeypatch.setattr(oa.shutil, "which", lambda cli: None)

        def fake_isfile(path):
            # 只放行桌面宿主位，隔离本机 codearts 专属安装位的真实文件
            return path == "/usr/local/bin/codearts"

        monkeypatch.setattr(oa.os.path, "isfile", fake_isfile)
        assert oa.find_cli("codearts") == ""


# ── 切片 2：终态分类 / 终态窗口 / 审计 / 脱敏 / 指标 ─────────────────

import hashlib
import logging
import uuid
from datetime import datetime, timedelta, timezone

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import backend_health as bh


@pytest.fixture(autouse=True)
def _reset_probe_dedupe():
    bh.reset_probe_warn_dedupe_for_tests()
    yield
    bh.reset_probe_warn_dedupe_for_tests()


def _insert_credential_with_uid():
    name = f"cred-7586-{uuid.uuid4().hex[:8]}"
    cred_uid = str(uuid.uuid4())
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, "
            "status, last_seen_at, credential_uid) "
            "VALUES (?, ?, ?, 'global', '', 'active', ?, ?)",
            (f"h_{name}", name, f"dev-{name}",
             datetime.now(timezone.utc).isoformat(), cred_uid))
        cid = c.lastrowid
        db.commit()
    return cid, cred_uid


def _insert_runtime_row(cid, name, host_name="host-7586"):
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, status, healthy, installed, "
            "scope, last_seen_at, probe_status, worker_version, host_name) "
            "VALUES (?, ?, 'online', 1, 1, 'global', ?, 'ok', 'w-7586', ?)",
            (cid, name, now, host_name))
        rid = c.lastrowid
        db.commit()
    return rid


def _cleanup_7586(cid):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM grape_t_worker_instances WHERE workdir LIKE '%7586%'")
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        c.execute("DELETE FROM grape_t_engine_lifecycle_audit WHERE runtime_name LIKE '%7586%'")
        db.commit()


def _insert_worker_instance(cred_uid, device_name):
    """登记一条 worker 实例租约（告警/审计的 instance_name 来源）。"""
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_worker_instances (credential_uid, instance_key, device_name, "
            "host_name, workdir, pid, first_seen_at, last_seen_at, lease_expires_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (cred_uid, f"key-7586-{device_name}", device_name, "host-7586",
             f"/work/7586-{device_name}", 4242, now, now,
             int(datetime.now(timezone.utc).timestamp()) + 900))
        db.commit()


def _row_full(rid):
    # 当前 DDL 无 health 列（apply_runtime_state 内部走降级 UPDATE），只断言落库主语义
    with db_lock:
        row = db.cursor().execute(
            "SELECT installed, healthy, status, circuit_open_until, last_seen_at "
            "FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
    keys = ("installed", "healthy", "status", "circuit_open_until", "last_seen_at")
    return dict(zip(keys, row)) if row else {}


def _audit_kinds(rid):
    with db_lock:
        rows = db.cursor().execute(
            "SELECT kind, detail FROM grape_t_engine_lifecycle_audit "
            "WHERE runtime_id=? ORDER BY id", (rid,)).fetchall()
    return rows


class TestClassifyCliMissing:
    def test_missing_cli_forms(self):
        assert bh.classify_probe_failure_reason("codex CLI not found in PATH") == "cli_missing"
        assert bh.classify_probe_failure_reason("not installed") == "cli_missing"
        assert bh.classify_probe_failure_reason("opencode: command not found") == "cli_missing"

    def test_transient_stays_untagged(self):
        assert bh.classify_probe_failure_reason("No space left on device") == "enospc"
        assert bh.classify_probe_failure_reason("model timeout") == "other"


class TestMaskCredential:
    def test_mask_format(self):
        uid = "01234567-89ab-cdef-0123-456789abcdef"
        masked = bh._mask_credential(uid)
        digest = hashlib.sha256(uid.encode()).hexdigest()[:8]
        assert masked == f"01234567:{digest}"
        assert uid not in masked

    def test_mask_empty(self):
        assert bh._mask_credential("") == ""


class TestTerminalUnavailable:
    def _observe(self, rid, reason, checked_at=""):
        with db_lock:
            c = db.cursor()
            out = bh.observe_capability(c, rid, bh.STATUS_UNAVAILABLE, reason,
                                        checked_at or datetime.now(timezone.utc).isoformat())
            db.commit()
        return out

    def _row(self, rid):
        with db_lock:
            return db.cursor().execute(
                "SELECT backend_status, backend_reason, healthy, circuit_open_until "
                "FROM agent_runtimes WHERE id=?", (rid,)).fetchone()

    def test_terminal_window_not_renewed_and_single_audit(self, caplog):
        cid, cred_uid = _insert_credential_with_uid()
        name = f"codex-7586-{uuid.uuid4().hex[:6]}"
        rid = _insert_runtime_row(cid, name)
        _insert_worker_instance(cred_uid, "worker-7586-a")
        try:
            with caplog.at_level(logging.WARNING, logger="devops-bot"):
                self._observe(rid, f"{name} CLI not found in PATH")
            bstatus, reason, healthy, until = self._row(rid)
            assert bstatus == "unavailable" and healthy == 0
            until_ts = bh._ts(until)
            now_ts = datetime.now(timezone.utc).timestamp()
            assert 3500 < until_ts - now_ts <= 3600, "终态窗口应为 3600s 而非 300s"

            # 终态存续期内重复观测：熔断不续期、审计不加行、告警被折叠
            later = (datetime.now(timezone.utc) + timedelta(seconds=300)).isoformat()
            self._observe(rid, f"{name} CLI not found in PATH", checked_at=later)
            _b, _r, _h, until2 = self._row(rid)
            assert until2 == until, "终态期内 circuit_open_until 不得按 300s 续期"
            terminal = [k for k, _ in _audit_kinds(rid) if k == "backend_unavailable_terminal"]
            assert len(terminal) == 1
            full = [r for r in caplog.records
                    if "ENGINE_BACKEND_UNAVAILABLE" in r.getMessage()
                    and "SUPPRESSED" not in r.getMessage()]
            assert len(full) == 1, "同 host+engine+reason 终态告警窗口内只完整输出一次"

            detail = [d for k, d in _audit_kinds(rid) if k == "backend_unavailable_terminal"][0]
            assert '"host_name": "host-7586"' in detail
            assert '"instance_name": "worker-7586-a"' in detail
            assert "credential" in detail and cred_uid[:8] in detail
            full_warn = [r.getMessage() for r in caplog.records
                         if "ENGINE_BACKEND_UNAVAILABLE" in r.getMessage()
                         and "instance_name=worker-7586-a" in r.getMessage()]
            assert full_warn, "完整告警行必须带 worker 实例名，不能恒为空"
        finally:
            _cleanup_7586(cid)

    def test_recovery_after_cli_installed(self):
        cid, _uid = _insert_credential_with_uid()
        name = f"dsh-7586-{uuid.uuid4().hex[:6]}"
        rid = _insert_runtime_row(cid, name)
        try:
            self._observe(rid, f"{name} CLI not found in PATH")
            self._observe(rid, "", checked_at="") if False else None
            with db_lock:
                c = db.cursor()
                bh.observe_capability(c, rid, bh.STATUS_AVAILABLE, "",
                                      datetime.now(timezone.utc).isoformat())
                db.commit()
            bstatus, _r, _h, until = self._row(rid)
            assert bstatus == "available" and until == ""
            assert bh.claim_allowed(rid) is True, "恢复后必须重新可认领"
            kinds = [k for k, _ in _audit_kinds(rid)]
            assert "backend_recovered" in kinds
        finally:
            _cleanup_7586(cid)

    def test_terminal_entered_from_transient_window_and_expiry_not_reaudited(self):
        cid, _uid = _insert_credential_with_uid()
        name = f"vim-7586-{uuid.uuid4().hex[:6]}"
        rid = _insert_runtime_row(cid, name)
        try:
            # 先开瞬时窗口，再在窗口未到期时进入终态：必须立刻切终态窗口并写一次审计
            self._observe(rid, "spawn pipe broken (transient)")
            self._observe(rid, f"{name} CLI not found in PATH")
            assert len([k for k, _ in _audit_kinds(rid)
                        if k == "backend_unavailable_terminal"]) == 1
            # 终态窗口到期后重开只刷新 circuit，不再重复写审计
            past = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE agent_runtimes SET circuit_open_until=? WHERE id=?",
                          (past, rid))
                db.commit()
            self._observe(rid, f"{name} CLI not found in PATH")
            assert len([k for k, _ in _audit_kinds(rid)
                        if k == "backend_unavailable_terminal"]) == 1
            _b, _r, _h, until = self._row(rid)
            assert bh._ts(until) > datetime.now(timezone.utc).timestamp()
        finally:
            _cleanup_7586(cid)


    def test_transient_unavailable_keeps_short_window(self):
        cid, _uid = _insert_credential_with_uid()
        name = f"hermes-7586-{uuid.uuid4().hex[:6]}"
        rid = _insert_runtime_row(cid, name)
        try:
            self._observe(rid, "spawn pipe broken (transient)")
            _b, _r, _h, until = self._row(rid)
            until_ts = bh._ts(until)
            now_ts = datetime.now(timezone.utc).timestamp()
            assert 0 < until_ts - now_ts <= 300, "非终态不可用保持 300s 瞬时窗口"
            kinds = [k for k, _ in _audit_kinds(rid)]
            assert "backend_unavailable_terminal" not in kinds
            assert "backend_unavailable" in kinds
        finally:
            _cleanup_7586(cid)

    def test_metrics_snapshot_splits_cli_missing(self):
        cid, _uid = _insert_credential_with_uid()
        name = f"cursor-7586-{uuid.uuid4().hex[:6]}"
        rid = _insert_runtime_row(cid, name)
        try:
            self._observe(rid, f"{name} CLI not found in PATH")
            snap = bh.probe_failure_metrics_snapshot()
            counts = snap["probe_failure_reason_counts"]
            assert '"cli_missing"' in counts
        finally:
            _cleanup_7586(cid)


# ── 切片 3：installed=false 收敛到 engine_health_ok 单点 ─────────────

from src.domains.runtime.engine import health as rh


class TestEngineHealthOkInstalled:
    def test_remote_installed_false_denied(self):
        fresh = datetime.now(timezone.utc).isoformat()
        assert rh.engine_health_ok(5, "online", 1, 0, fresh) is False
        assert rh.engine_health_ok(5, "online", 1, 1, fresh) is True
        # 旧库/缺列 fail-open：None 视同已安装，与本地分支同尺
        assert rh.engine_health_ok(5, "online", 1, None, fresh) is True

    def test_local_branch_unchanged(self):
        assert rh.engine_health_ok(0, "online", 1, 0, "") is False
        assert rh.engine_health_ok(0, "online", 1, 1, "") is True

    def test_shadow_counter_counts_denials(self):
        from src.domains.insight.observability import (
            ENGINE_INSTALL_DENIED, ENGINE_INSTALL_DENIED_METRIC)
        # 生产可观测：Counter 注册在 insight registry 上（/metrics 出口），不是进程内私有计数
        assert ENGINE_INSTALL_DENIED_METRIC == "grape_engine_install_denied_total"
        before = ENGINE_INSTALL_DENIED._value.get()
        fresh = datetime.now(timezone.utc).isoformat()
        rh.engine_health_ok(5, "online", 1, 0, fresh)
        rh.engine_health_ok(5, "online", 1, 0, fresh)
        assert ENGINE_INSTALL_DENIED._value.get() - before == 2
        rh.engine_health_ok(5, "online", 1, 1, fresh)
        assert ENGINE_INSTALL_DENIED._value.get() - before == 2, "放行的引擎不得计入拒绝数"


class TestHasVerifiedExecutorInstalledConvergence:
    def test_remote_installed_false_denied_from_fresh_row(self):
        # R1：生产认领链传 status/last_seen_at → 只消费 engine_health_ok，远端
        # installed=0 即时拒绝，不被健康分 30s TTL 缓存放过；NULL 仍 fail-open。
        from src.domains.runtime.engine.service import _has_verified_executor
        fresh = datetime.now(timezone.utc).isoformat()
        assert _has_verified_executor(
            "ok", "w-7586", credential_id=9, installed=0, healthy=1,
            status="online", last_seen_at=fresh) is False
        assert _has_verified_executor(
            "ok", "w-7586", credential_id=9, installed=None, healthy=1,
            status="online", last_seen_at=fresh) is True


class TestRegisterHeartbeatInstalledConvergence:
    def test_register_installed_false_derives_offline(self):
        import asyncio  # noqa: F401
        from probe_state_support import FakeRequest
        from src.domains.runtime.routes.runtime import RuntimeRegBody, runtime_register
        cid, _uid = _insert_credential_with_uid()
        name = f"atomcode-7586-{uuid.uuid4().hex[:6]}"
        rid = _insert_runtime_row(cid, name)
        try:
            _row_before = _row_full(rid)
            body = RuntimeRegBody(device_name="d-7586", runtimes=[{
                "name": name, "version": "", "healthy": False, "installed": False,
                "cli_path": "",
                "backend_capability": {"status": "unavailable",
                                       "reason": f"{name} CLI not found in PATH",
                                       "checked_at": datetime.now(timezone.utc).isoformat()},
            }])
            resp = runtime_register(body, FakeRequest(), credential_id=cid)
            assert resp["runtimes"] == []
            row = _row_full(rid)
            assert row["installed"] == 0 and row["healthy"] == 0
            assert row["status"] == "offline", "register installed=false 必须派生 offline"
            assert row["circuit_open_until"], "缺 CLI 必须立即熔断（不进候选池）"
            assert row["last_seen_at"] == _row_before["last_seen_at"], (
                "register installed=false 不得清空 last_seen_at——否则下一轮 reap 会把仍在"
                "周期注册的 worker 当从未心跳的僵尸解绑并软归档")
        finally:
            _cleanup_7586(cid)

    def test_heartbeat_probe_ok_installed_false_keeps_offline(self):
        import asyncio
        from probe_state_support import FakeRequest
        from src.domains.runtime.routes.runtime import HeartbeatBody, runtime_heartbeat
        cid, _uid = _insert_credential_with_uid()
        name = f"hwcloud-7586-{uuid.uuid4().hex[:6]}"
        rid = _insert_runtime_row(cid, name)
        try:
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE agent_runtimes SET installed=0, healthy=0, "
                          "status='offline' WHERE id=?", (rid,))
                db.commit()
            # 心跳批量 online 更新不得点亮 installed=false 的行
            ok = {name: {"status": "ok", "latency": 1.0,
                         "last_probe": "2026-12-19T10:00:01+00:00",
                         "error": "", "backend_status": "available"}}
            asyncio.run(runtime_heartbeat(
                HeartbeatBody(runtime_ids=[rid], probe_results=ok),
                FakeRequest(), credential_id=cid))
            row = _row_full(rid)
            assert row["healthy"] == 0, "installed=false 探活 ok 不得复活 healthy"
            assert row["status"] == "offline", "installed=false 不得被心跳点亮 online"
        finally:
            _cleanup_7586(cid)


# ── 切片 4：僵尸软归档幂等 + 列表 install_state ──────────────────────

class TestSoftArchiveZombie:
    def test_soft_archive_idempotent_and_no_delete(self):
        from src.domains.runtime.engine import engine_select as es
        cid, _uid = _insert_credential_with_uid()
        name = f"codex-zombie-7586-{uuid.uuid4().hex[:6]}"
        rid = _insert_runtime_row(cid, name)
        try:
            with db_lock:
                c = db.cursor()
                es.soft_archive_zombie_runtime(c, rid, name)
                es.soft_archive_zombie_runtime(c, rid, name)   # 重入：不得产生新审计行
                db.commit()
            row = _row_full(rid)
            assert row["status"] == "offline"
            with db_lock:
                detached = db.cursor().execute(
                    "SELECT detached_from_scenes_at FROM agent_runtimes WHERE id=?",
                    (rid,)).fetchone()[0]
            assert detached, "软归档必须置 detached_from_scenes_at 幂等闸"
            kinds = [k for k, _ in _audit_kinds(rid)]
            assert kinds.count("soft_archive") == 1, "二次调用不得产生新审计行"
            with db_lock:
                still = db.cursor().execute(
                    "SELECT COUNT(*) FROM agent_runtimes WHERE id=?", (rid,)).fetchone()[0]
            assert still == 1, "软归档不 DELETE"
        finally:
            _cleanup_7586(cid)


class TestRuntimeListInstallState:
    def test_get_runtimes_marks_missing(self):
        from src.domains.contracts.local.runtime_local import RuntimeServiceLocal
        cid, _uid = _insert_credential_with_uid()
        miss = f"codex-missing-7586-{uuid.uuid4().hex[:6]}"
        ok = f"codex-ok-7586-{uuid.uuid4().hex[:6]}"
        rid_m = _insert_runtime_row(cid, miss)
        rid_o = _insert_runtime_row(cid, ok)
        legacy = f"codex-legacy-7586-{uuid.uuid4().hex[:6]}"
        rid_n = _insert_runtime_row(cid, legacy)
        try:
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE agent_runtimes SET installed=0, backend_reason=? "
                          "WHERE id=?", ("codex CLI not found in PATH", rid_m))
                c.execute("UPDATE agent_runtimes SET installed=NULL WHERE id=?", (rid_n,))
                db.commit()
            rows = {r["id"]: r for r in RuntimeServiceLocal().get_runtimes()}
            assert rows[rid_m]["install_state"] == "missing"
            assert rows[rid_m]["reason"] == "codex CLI not found in PATH"
            assert rows[rid_o]["install_state"] == "installed"
            # NULL installed（旧库/缺列）与 engine_health_ok 同一 fail-open 口径
            assert rows[rid_n]["install_state"] == "installed"
        finally:
            _cleanup_7586(cid)


class TestAgentRuntimesApiInstallState:
    """UI 实际消费的 /api/settings/agent-runtimes 必须带 install_state/reason。"""

    def test_endpoint_derives_install_state_and_reason(self):
        from src.domains.mgmt.routes.settings import get_agent_runtimes
        cid, _uid = _insert_credential_with_uid()
        miss = f"codex-missing-api-7586-{uuid.uuid4().hex[:6]}"
        legacy = f"codex-legacy-api-7586-{uuid.uuid4().hex[:6]}"
        rid_m = _insert_runtime_row(cid, miss)
        rid_n = _insert_runtime_row(cid, legacy)
        try:
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE agent_runtimes SET installed=0, backend_reason=? WHERE id=?",
                          ("codex CLI not found in PATH", rid_m))
                c.execute("UPDATE agent_runtimes SET installed=NULL WHERE id=?", (rid_n,))
                db.commit()
            resp = get_agent_runtimes(user={"id": "", "username": "", "auth_type": "jwt",
                                            "org_id": ""})
            rows = {r["id"]: r for r in resp["runtimes"]}
            assert rows[rid_m]["install_state"] == "missing"
            assert rows[rid_m]["reason"] == "codex CLI not found in PATH"
            assert rows[rid_m]["installed"] is False
            # NULL installed 与 engine_health_ok 同一 fail-open 口径（列表不得报未安装）
            assert rows[rid_n]["install_state"] == "installed"
            assert rows[rid_n]["installed"] is True
        finally:
            _cleanup_7586(cid)
