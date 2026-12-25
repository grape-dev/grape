from __future__ import annotations

import inspect
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest


def _sql_literals(src: str) -> list[str]:
    return re.findall(
        r'f?"([^"\n]*(?:SELECT|UPDATE|DELETE|INSERT)\s+[A-Za-z_][^"\n]*)"',
        src, re.IGNORECASE)



def _iso(seconds_ago: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _row(rid="r1", task_id="", last_refresh_at="", sandbox_id="sbx-1", state="running"):
    return {"id": rid, "task_id": task_id, "last_refresh_at": last_refresh_at,
            "sandbox_id": sandbox_id, "created_at": _iso(60), "state": state}


def _patch_status_map(monkeypatch, mapping):
    import src.domains.runtime.public as rt_public
    monkeypatch.setattr(rt_public, "_task_status_map", lambda ids: dict(mapping))



def test_ac5_three_state_window_boundary(monkeypatch):
    import src.domains.runtime.public as rt_public

    _patch_status_map(monkeypatch, {"t_live": "running", "t_done": "completed"})
    rows = [
        _row("a", task_id="t_live", last_refresh_at=_iso(9000)),
        _row("b", task_id="t_done", last_refresh_at=_iso(1700)),
        _row("c", task_id="t_done", last_refresh_at=_iso(1900)),
        _row("d", task_id="", last_refresh_at=_iso(100)),
    ]
    live, stale = rt_public._partition_sandbox_rows(rows, 1800)
    assert [r["id"] for r in live] == ["a", "d"]
    assert sorted(r["id"] for r, _ in stale) == ["b", "c"]

    live2, stale2 = rt_public._partition_sandbox_rows(rows, 300)
    assert [r["id"] for r in live2] == ["a", "d"]
    assert sorted(r["id"] for r, _ in stale2) == ["b", "c"]


def test_ac3_stale_task_row_is_not_live(monkeypatch):
    import src.domains.runtime.public as rt_public

    _patch_status_map(monkeypatch, {"t_term": "timeout_failed"})
    live, stale = rt_public._partition_sandbox_rows(
        [_row("x", task_id="t_term", last_refresh_at=_iso(10))], 1800)
    assert live == []
    assert len(stale) == 1 and "terminal" in stale[0][1]


def test_ac3_missing_task_row_falls_back_to_window(monkeypatch):
    import src.domains.runtime.public as rt_public

    _patch_status_map(monkeypatch, {})
    live, stale = rt_public._partition_sandbox_rows(
        [_row("fresh", task_id="t_gone", last_refresh_at=_iso(60)),
         _row("old", task_id="t_gone", last_refresh_at=_iso(7200))], 1800)
    assert [r["id"] for r in live] == ["fresh"]
    assert [r["id"] for r, _ in stale] == ["old"]


def test_ac5_empty_or_malformed_last_refresh_is_stale(monkeypatch):
    import src.domains.runtime.public as rt_public

    _patch_status_map(monkeypatch, {})
    live, stale = rt_public._partition_sandbox_rows(
        [_row("empty", last_refresh_at=""),
         _row("bad", last_refresh_at="2026/11/26 10:00"),
         _row("ok", last_refresh_at=_iso(5))], 1800)
    assert [r["id"] for r in live] == ["ok"]
    _reasons = {r["id"]: why for r, why in stale}
    assert "empty" in _reasons["empty"]
    assert "malformed" in _reasons["bad"]


def test_ac5_pure_predicate_has_no_sql_join(monkeypatch):
    import src.domains.runtime.public as rt_public

    _src = inspect.getsource(rt_public._partition_sandbox_rows)
    assert not any("JOIN" in q.upper() for q in _sql_literals(_src))
    assert "mgmt" not in _src
    _status_sql = _sql_literals(inspect.getsource(rt_public._task_status_map))
    assert _status_sql, "任务终态必须走一条单域查询"
    assert "agent_tasks" in " ".join(_status_sql)
    assert not any("JOIN" in q.upper() for q in _status_sql)
    assert not any("mgmt" in q.lower() for q in _status_sql)


def test_ac5_active_count_keeps_empty_semantics(monkeypatch):
    import src.domains.runtime.public as rt_public

    assert rt_public.cloud_sandboxes_active_count([]) == 0
    assert rt_public.cloud_sandboxes_active_count(None) == 0


def test_active_window_env_override(monkeypatch):
    import src.domains.runtime.public as rt_public

    monkeypatch.setenv("CLOUD_SANDBOX_ACTIVE_WINDOW_S", "300")
    assert rt_public._active_window_s() == 300
    monkeypatch.setenv("CLOUD_SANDBOX_ACTIVE_WINDOW_S", "bogus")
    assert rt_public._active_window_s() == 1800



class _FakeCursor:
    def __init__(self, log):
        self.log = log
        self.rowcount = 1

    def execute(self, sql, params=()):
        self.log.append((" ".join(sql.split()), params))

    def fetchall(self):
        return []

    def close(self):
        pass


class _FakeCursorCtx:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return _FakeCursor(self.log)

    def __exit__(self, *a):
        return False


def _patch_reconcile_env(monkeypatch, rows, status=None):
    import src.kernel.db_registry as db_registry
    import src.domains.runtime.public as rt_public

    log: list = []
    monkeypatch.setattr(rt_public, "_fetch_sandbox_table",
                        lambda sql, params=(): (rows, "runtime"))
    _patch_status_map(monkeypatch, status or {})
    monkeypatch.setattr(db_registry, "cursor_for",
                        lambda dom, write=False: _FakeCursorCtx(log))
    return log


def test_ac9_reconcile_marks_stale_without_deleting(monkeypatch):
    rows = [("r1", "sbx-1", "t1", _iso(9000), _iso(9000)),
            ("r2", "sbx-2", "", _iso(5), _iso(5))]
    log = _patch_reconcile_env(monkeypatch, rows, {"t1": "completed"})

    import src.domains.runtime.public as rt_public
    out = rt_public.reconcile_stale_cloud_sandboxes(["p1"])

    assert out["scanned"] == 2
    assert out["stale"] == 1
    assert out["updated"] == 1
    assert out["reasons"].get("task_terminal") == 1
    sqls = [s for s, _ in log]
    assert sqls, "必须落一条 UPDATE"
    assert all(s.upper().startswith("UPDATE") for s in sqls)
    assert not any("DELETE" in s.upper() for s in sqls), "不删台账行"
    assert "'stale'" in sqls[0]
    _params = log[0][1]
    assert "stale: " in _params[0] and len(_params[0]) <= 200
    assert _params[1] == "r1"


def test_ac9_reconcile_second_run_is_noop(monkeypatch):
    import src.domains.runtime.public as rt_public

    rows = [("r1", "sbx-1", "t1", _iso(9000), _iso(9000))]
    log = _patch_reconcile_env(monkeypatch, rows, {"t1": "failed"})
    first = rt_public.reconcile_stale_cloud_sandboxes(["p1"])
    assert first["updated"] == 1

    monkeypatch.setattr(rt_public, "_fetch_sandbox_table",
                        lambda sql, params=(): ([], "runtime"))
    second = rt_public.reconcile_stale_cloud_sandboxes(["p1"])
    assert second == {"scanned": 0, "stale": 0, "updated": 0, "reasons": {}}


def test_qa_info_reconcile_empty_pids_is_noop(monkeypatch):
    import src.domains.runtime.public as rt_public

    scanned = []

    def _boom(sql, params=()):
        scanned.append(sql)
        raise AssertionError("empty pids must not reach any table scan")

    monkeypatch.setattr(rt_public, "_fetch_sandbox_table", _boom)
    out = rt_public.reconcile_stale_cloud_sandboxes([])
    assert out == {"scanned": 0, "stale": 0, "updated": 0, "reasons": {}}
    assert scanned == []

    monkeypatch.setattr(rt_public, "_fetch_sandbox_table",
                        lambda sql, params=(): ([], "runtime"))
    out_none = rt_public.reconcile_stale_cloud_sandboxes(None)
    assert out_none == {"scanned": 0, "stale": 0, "updated": 0, "reasons": {}}


def test_ac9_reconcile_does_not_touch_platform(monkeypatch):
    import src.domains.runtime.public as rt_public

    src = inspect.getsource(rt_public.reconcile_stale_cloud_sandboxes)
    assert "cubesandbox" not in src
    assert "Sandbox." not in src and "connect(" not in src
    _sql = _sql_literals(src)
    assert _sql, "reconcile 必须有 SQL"
    assert all(q.strip().upper().startswith("UPDATE") for q in _sql), "只 UPDATE 台账"
    assert not any("DELETE" in q.upper() for q in _sql), "不删台账行"



def _patch_kill_failed_write(monkeypatch, results):
    import src.domains.runtime.routes.runtime as rt

    writes = []

    def fake(domain, sandbox_id, now_iso, error=""):
        writes.append(domain)
        return results.pop(0) if results else 0

    monkeypatch.setattr(rt, "_mark_sandbox_kill_failed_on_domain", fake)
    return writes


class _FailingProvider:

    def kill_sandbox(self, sandbox_id):
        return False


class _OkProvider:
    def kill_sandbox(self, sandbox_id):
        return True


def _patch_kill_env2(monkeypatch, provider, hit_domain="runtime"):
    import src.domains.runtime.routes.runtime as rt
    from src.domains.runtime.agents.sandbox import backends as _bk

    monkeypatch.setattr(
        rt, "_fetch_across_domains_with_hit",
        lambda sql, params=(), domains=("runtime", "mgmt"):
            ([("prov", "running", "", None)], hit_domain))
    monkeypatch.setattr(_bk, "default_registry",
                        lambda: {"prov": lambda *a, **kw: provider})


def test_ac6_kill_failed_writes_state_and_attempts(monkeypatch):
    import src.kernel.db_registry as db_registry
    import src.domains.runtime.routes.runtime as rt

    log: list = []
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _FakeConn(log))
    n = rt._mark_sandbox_kill_failed_on_domain("runtime", "sbx-9", _iso(0), "boom")
    assert n == 1
    sql, params = log[0]
    assert "state='kill_failed'" in sql
    assert "kill_attempts=COALESCE(kill_attempts,0)+1" in sql
    assert "last_refresh_at" in sql
    assert params[3] == "sbx-9"


class _FakeConn:
    def __init__(self, log):
        self.log = log

    def cursor(self):
        return _FakeCursor(self.log)

    def close(self):
        pass


def test_ac6_kill_endpoint_persists_failed_attempt(monkeypatch):
    import src.domains.runtime.routes.runtime as rt

    _patch_kill_env2(monkeypatch, _FailingProvider(), "mgmt")
    writes = _patch_kill_failed_write(monkeypatch, [1])

    out = rt.runtime_kill_cloud_sandbox("sbx-1", user={"auth_type": "api_key", "id": "1"})
    assert out["status"] == "kill_failed"
    assert out["kill_attempts_updated"] is True
    assert writes == ["runtime"], "写侧只落 runtime owner 域，不跟随读命中域(mgmt)"


def test_ac6_kill_failed_writeback_runtime_only(monkeypatch):
    import src.domains.runtime.routes.runtime as rt

    _patch_kill_env2(monkeypatch, _FailingProvider(), "runtime")
    writes = _patch_kill_failed_write(monkeypatch, [1])

    out = rt.runtime_kill_cloud_sandbox("sbx-1", user={"auth_type": "api_key", "id": "1"})
    assert out["status"] == "kill_failed"
    assert writes == ["runtime"], "写侧单域，不复现 #3527 双域写回退"


def test_ac6_kill_failed_does_not_block_revoke(monkeypatch):
    import src.domains.runtime.public as rt_public

    _code = "\n".join(ln.split("#", 1)[0] for ln in inspect.getsource(
        rt_public._cloud_sandbox_open_rows).splitlines())
    assert "creating" in _code and "running" in _code
    assert "kill_failed" not in _code
    assert "stale" not in _code


def test_ac7_kill_success_path_unchanged(monkeypatch):
    import src.domains.runtime.routes.runtime as rt

    _patch_kill_env2(monkeypatch, _OkProvider(), "runtime")
    monkeypatch.setattr(rt, "_mark_sandbox_killed_on_domain",
                        lambda domain, sid, now: 1)
    writes = _patch_kill_failed_write(monkeypatch, [1])

    out = rt.runtime_kill_cloud_sandbox("sbx-1", user={"auth_type": "api_key", "id": "1"})
    assert out == {"status": "killed"}
    assert writes == []



def test_ac2_egress_branch_reports_killed_with_sandbox_id():
    from src.domains.runtime.engine import cloud_worker as cw

    src = inspect.getsource(cw._cloud_execute_task)
    start = src.index("egress reachability check FAILED")
    end = src.index('"_error": "egress_blocked"')
    branch = src[start:end + 120]
    assert "_egress_sid" in branch, "kill 前必须先取真实 sandbox_id"
    assert "asyncio.shield(client.report_sandbox_status(" in branch
    assert 'state="killed"' in branch
    assert "sandbox_id=_egress_sid" in branch
    assert '"_error": "egress_blocked", "detail": _pe_msg, "sandbox_id": ""' not in src
    assert '"sandbox_id": _egress_sid' in src[end:end + 300]


def test_ac2_egress_report_failure_is_not_fatal():
    from src.domains.runtime.engine import cloud_worker as cw

    src = inspect.getsource(cw._cloud_execute_task)
    start = src.index("egress reachability check FAILED")
    end = src.index('"_error": "egress_blocked"')
    branch = src[start:end]
    assert "except (Exception, asyncio.CancelledError)" in branch, "上报失败必须被吞掉"
    assert "state report failed" in branch



def test_ac8_flow_control_delegates_to_shared_predicate(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.public as rt_public
    import types

    from src.domains.runtime.routes import runtime as rt

    monkeypatch.setattr(mgmt_public, "sandbox_provider_owned_by", lambda *a, **k: True)
    monkeypatch.setattr(mgmt_public, "sandbox_provider_capacity_config",
                        lambda pid: {"max": 10, "enabled": True, "configured": True})
    monkeypatch.setattr(rt_public, "cloud_sandboxes_active_count", lambda pids: 2)
    monkeypatch.setattr(rt_public, "cloud_sandboxes_capacity_count", lambda pids, exclude_task_ids=(): 2)

    out = rt.runtime_provider_active_sandboxes("p1", cred=types.SimpleNamespace(id=1))
    assert out["active_count"] == 2 and out["max_sandboxes"] == 10
    assert out["at_capacity"] is False
    assert out["recent_capacity_rejections"] == 0
    assert "reject_window_sec" in out


def test_ac8_count_failure_does_not_block_build(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.public as rt_public
    import types

    from src.domains.runtime.routes import runtime as rt

    monkeypatch.setattr(mgmt_public, "sandbox_provider_owned_by", lambda *a, **k: True)
    monkeypatch.setattr(mgmt_public, "sandbox_provider_capacity_config",
                        lambda pid: {"max": 10, "enabled": True, "configured": True})

    def _boom(pids, exclude_task_ids=()):
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(rt_public, "cloud_sandboxes_active_count", _boom)
    monkeypatch.setattr(rt_public, "cloud_sandboxes_capacity_count", _boom)
    out = rt.runtime_provider_active_sandboxes("p1", cred=types.SimpleNamespace(id=1))
    assert out["active_count"] == 0


def test_ac8_list_has_no_write_side_effect(monkeypatch):
    import src.domains.runtime.public as rt_public
    import src.domains.runtime.routes.runtime as rt

    called = []
    monkeypatch.setattr(rt_public, "reconcile_stale_cloud_sandboxes",
                        lambda pids=None: called.append(pids) or {"updated": 0})
    monkeypatch.setattr(rt, "_fetch_across_domains",
                        lambda sql, params=(), domains=("runtime", "mgmt"):
                        [(0,)] if "COUNT(*)" in sql else [])

    rt.runtime_list_cloud_sandboxes(user={"auth_type": "api_key", "id": "1"})
    rt.runtime_list_cloud_sandboxes(provider_id="p9",
                                    user={"auth_type": "api_key", "id": "1"})
    assert called == [], "列表读路径不得触发 reconcile 写副作用"


def test_ac8_list_survives_reconcile_failure(monkeypatch):
    import src.domains.runtime.public as rt_public
    import src.domains.runtime.routes.runtime as rt

    def _boom(pids=None):
        raise RuntimeError("db down")

    monkeypatch.setattr(rt_public, "reconcile_stale_cloud_sandboxes", _boom)
    monkeypatch.setattr(rt, "_fetch_across_domains",
                        lambda sql, params=(), domains=("runtime", "mgmt"):
                        [(0,)] if "COUNT(*)" in sql else [])
    out = rt.runtime_list_cloud_sandboxes(user={"auth_type": "api_key", "id": "1"})
    assert out["total"] == 0



def test_sc4_revoke_gate_reconciles_before_counting():
    from src.domains.mgmt.routes import settings as st

    src = inspect.getsource(st._revoke_runtime_credential_impl)
    _code = [ln.split("#", 1)[0] for ln in src.splitlines()]
    _calls = [ln for ln in _code if "_rt_cnt." in ln]
    assert _calls, "门禁必须经 runtime public"
    _joined = "\n".join(_calls)
    assert _joined.index("reconcile_stale_cloud_sandboxes") < _joined.index(
        "cloud_sandboxes_active_count"), "先清扫后计数"
    assert "except Exception as _gate_e" in src, "保留 fail-open（捕获不重抛）"
    assert "fail-open" in src, "fail-open 取舍需留痕注释"
    assert "ledger unreadable" in src, "表/拓扑不可读成因需 WARNING 级留痕"
    _gate_lines = [ln for ln in src.splitlines() if "raise" in ln
                   and "_gate_e" in ln]
    assert not _gate_lines, "fail-open 不得重抛门禁异常"
    assert "活跃沙箱" in src


def test_a9_owner_check_precedes_tenant_writes():
    from src.domains.mgmt.routes import settings as st

    src = inspect.getsource(st._revoke_runtime_credential_impl)
    _code = [ln.split("#", 1)[0] for ln in src.splitlines()]
    _joined = "\n".join(_code)
    _owner_at = _joined.index("仅凭据 owner 可吊销")
    _reconcile_at = _joined.index("reconcile_stale_cloud_sandboxes(")
    _audit_at = _joined.index("log_audit(")
    assert _owner_at < _reconcile_at, "owner 403 必须先于台账 stale 写（reconcile）"
    assert _owner_at < _audit_at, "owner 403 必须先于强制吊销审计写（log_audit）"
    assert src.count("仅凭据 owner 可吊销") == 1, "owner 校验只应存在一处"


def _write_cache(path, payload):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f)


def _cache_path(monkeypatch, tmp_path):
    from src.domains.runtime.engine import cloud_worker as cw

    p = tmp_path / "probe-state.json"
    monkeypatch.setattr(cw, "_probe_state_json_path", lambda: str(p))
    return p


def test_ac13_cache_written_with_worker_version(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    src = inspect.getsource(cw.main)
    assert "_probe_cache_write_version(_cur_ver)" in src, "写段必须经空版本保护落版本键"
    assert '"worker_version": _write_ver' in src, "写段必须落版本键"
    assert "_current_worker_version()" in src


def test_ac13_missing_version_key_invalidates_cache(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    p = _cache_path(monkeypatch, tmp_path)
    _write_cache(p, {"templates": {"tpl-a": {"engines": ["hermes"],
                                             "probed_at": _iso(10), "ok": True}}})
    cache, reason, pruned = cw._load_probe_cache("h-abcdef123456")
    assert cache == {}
    assert "missing" in reason
    assert pruned == 0


def test_ac14_version_mismatch_invalidates_and_logs_old_new(tmp_path, monkeypatch, caplog):
    from src.domains.runtime.engine import cloud_worker as cw

    p = _cache_path(monkeypatch, tmp_path)
    _write_cache(p, {"worker_version": "h-old111111111",
                     "templates": {"tpl-a": {"engines": ["hermes"],
                                             "probed_at": _iso(10), "ok": True}}})
    cache, reason, _ = cw._load_probe_cache("h-new222222222")
    assert cache == {}
    assert "old=h-old111111111" in reason and "new=h-new222222222" in reason


def test_ac14_same_version_keeps_cache(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    p = _cache_path(monkeypatch, tmp_path)
    _write_cache(p, {"worker_version": "h-abc123456789",
                     "templates": {"tpl-a": {"engines": ["hermes"],
                                             "probed_at": _iso(10), "ok": True}}})
    cache, reason, _ = cw._load_probe_cache("h-abc123456789")
    assert reason == ""
    assert "tpl-a" in cache


def test_ac14_empty_local_version_does_not_invalidate(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    p = _cache_path(monkeypatch, tmp_path)
    _write_cache(p, {"worker_version": "h-abc123456789",
                     "templates": {"tpl-a": {"engines": [], "probed_at": _iso(10), "ok": True}}})
    cache, reason, _ = cw._load_probe_cache("")
    assert reason == ""
    assert "tpl-a" in cache


def test_ac14_version_helpers_reuse_agent_single_source():
    from src.domains.runtime.engine import cloud_worker as cw

    src = inspect.getsource(cw._current_worker_version)
    assert "from src.domains.runtime.engine.agent import _read_local_worker_version" in src
    assert "normalize_worker_version" in src
    assert "worker.version" not in src
    assert "manifest" not in src.lower()


def test_ac15_ttl_prunes_only_expired_entries(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    p = _cache_path(monkeypatch, tmp_path)
    monkeypatch.setenv("PROBE_CACHE_TTL", "600")
    _write_cache(p, {"worker_version": "h-abc123456789", "templates": {
        "fresh": {"engines": ["hermes"], "probed_at": _iso(60), "ok": True},
        "stale": {"engines": ["opencode"], "probed_at": _iso(3600), "ok": True},
        "garbage": {"engines": [], "probed_at": "not-a-time", "ok": True},
        "noprobe": {"engines": [], "ok": True},
    }})
    cache, reason, pruned = cw._load_probe_cache("h-abc123456789")
    assert reason == ""
    assert list(cache) == ["fresh"]
    assert pruned == 3


def test_ac15_ttl_env_default(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    monkeypatch.delenv("PROBE_CACHE_TTL", raising=False)
    assert cw._probe_cache_ttl() == cw.PROBE_CACHE_TTL_DEFAULT == 86400
    monkeypatch.setenv("PROBE_CACHE_TTL", "junk")
    assert cw._probe_cache_ttl() == 86400


def test_ac15_missing_cache_file_is_empty_and_silent(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    monkeypatch.setattr(cw, "_probe_state_json_path",
                        lambda: str(tmp_path / "does-not-exist.json"))
    assert cw._load_probe_cache("h-abc123456789") == ({}, "", 0)


def test_ac11_startup_does_not_block_on_probe():
    from src.domains.runtime.engine import cloud_worker as cw

    src = inspect.getsource(cw.main)
    assert "_probe_fail_count = await _report_providers_once()" not in src, \
        "启动关键路径不得同步 await 探测批"
    assert "_probe_fail_count = 0" in src
    assert src.index("create_task(_probe_retry_loop())") < src.index("await _cloud_run_loop(")


def test_ac11_retry_loop_first_round_runs_immediately():
    from src.domains.runtime.engine import cloud_worker as cw

    src = inspect.getsource(cw.main)
    _loop = src[src.index("async def _probe_retry_loop():"):]
    _loop = _loop[:_loop.index("create_task(_probe_retry_loop())")]
    _hit = _loop.index("_first_round = False")
    assert _loop.index("if not _first_round:") < _hit < _loop.index(
        "_pending = await _report_providers_once()")
    assert _loop.index("await asyncio.sleep(_backoff)") > _loop.index("if not _first_round:")


def test_ac12_probe_once_is_serialised_by_lock():
    from src.domains.runtime.engine import cloud_worker as cw

    src = inspect.getsource(cw.main)
    assert "_probe_once_lock = asyncio.Lock()" in src
    _fn = src[src.index("async def _report_providers_once() -> int:"):]
    _fn = _fn[:_fn.index("async def _report_providers_once_locked() -> int:")]
    assert "async with _probe_once_lock:" in _fn



def _fresh_ledger(monkeypatch, tmp_path):
    from src.domains.runtime.agents.sandbox import ledger as L

    monkeypatch.setenv("CLOUD_WORKER_CREDENTIAL_UID", "abcdef1234567890")
    monkeypatch.setattr(L, "state_dir", lambda: str(tmp_path))
    L.reset_ledger_singleton()
    lg = L.get_ledger()
    assert lg is not None
    return lg


def _expire(lg, sid):
    rec = lg.get(sandbox_id=sid)
    assert rec is not None
    lg._update(rec, lease_expires_at=time.time() - 10000)



def test_ac19_bad_lines_are_skipped_not_fatal(tmp_path):
    from src.domains.runtime.agents.sandbox.ledger import SandboxLedger

    p = tmp_path / "s.jsonl"
    good = json.dumps({"row": "r-good", "sandbox_id": "sbx-1", "state": "running",
                       "created_at": 1.0, "purpose": "task", "owner": "me"}, sort_keys=True)
    p.write_text("\n".join([
        good,
        "{not json at all",
        "",
        json.dumps({"no_row": True}),
        json.dumps({"row": "r-good", "sandbox_id": "sbx-1", "state": "killed",
                    "created_at": 1.0, "purpose": "task", "owner": "me"}, sort_keys=True),
    ]), encoding="utf-8")
    lg = SandboxLedger(str(p))
    rows = lg.rows()
    assert [r["row"] for r in rows] == ["r-good"]
    assert rows[0]["state"] == "killed", "同一 row 取最后一行（last-write-wins）"


def test_ac20_append_only_never_rewrites_in_place(tmp_path):
    from src.domains.runtime.agents.sandbox.ledger import SandboxLedger

    p = tmp_path / "s.jsonl"
    lg = SandboxLedger(str(p))
    rec = lg.create(purpose="task", task_id="t1")
    lg.bind(rec["row"], "sbx-1")
    lg.renew("sbx-1")
    lg.set_state("sbx-1", "killed")
    lines = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln]
    assert len(lines) == 4, "每次状态推进各追加一行"
    assert [ln["state"] for ln in lines] == ["creating", "running", "running", "killed"]
    assert lg.get("sbx-1")["state"] == "killed"


def test_ac20_compaction_uses_atomic_replace_and_keeps_latest(tmp_path, monkeypatch):
    from src.domains.runtime.agents.sandbox.ledger import SandboxLedger

    p = tmp_path / "s.jsonl"
    lg = SandboxLedger(str(p))
    rec = lg.create(purpose="task", task_id="t1")
    lg.bind(rec["row"], "sbx-1")
    for _ in range(5):
        lg.renew("sbx-1")
    _calls = []
    _real_replace = os.replace

    def _spy(src, dst):
        _calls.append((src, dst))
        return _real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _spy)
    assert lg.compact() is True
    assert _calls and _calls[0][1] == str(p)
    assert str(_calls[0][0]).startswith(str(p) + ".tmp")
    lines = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln]
    assert len(lines) == 1
    assert lines[0]["state"] == "running"
    assert not list(tmp_path.glob("*.tmp*")), "临时文件不得残留"


def test_ac20_concurrent_writers_do_not_corrupt(tmp_path):
    from src.domains.runtime.agents.sandbox.ledger import SandboxLedger

    lg = SandboxLedger(str(tmp_path / "s.jsonl"))

    def _work(i):
        for j in range(10):
            rec = lg.create(purpose="probe", task_id=f"p{i}-{j}")
            lg.bind(rec["row"], f"sbx-{i}-{j}")
            lg.renew(f"sbx-{i}-{j}")

    _ts = [threading.Thread(target=_work, args=(i,)) for i in range(4)]
    for t in _ts:
        t.start()
    for t in _ts:
        t.join()
    raw = (tmp_path / "s.jsonl").read_text(encoding="utf-8").splitlines()
    assert all(json.loads(ln) for ln in raw if ln), "每一行都必须是完整 JSON"
    assert len(lg.by_sandbox_id()) == 40


def test_ac19_no_instance_anchor_means_no_ledger(monkeypatch):
    from src.domains.runtime.agents.sandbox import ledger as L

    monkeypatch.delenv("CLOUD_WORKER_CREDENTIAL_UID", raising=False)
    L.reset_ledger_singleton()
    assert L.get_ledger() is None
    assert L.owner_tag() == "server"



def test_ac21_create_sets_metadata_and_ttl_derived_timeout():
    from src.domains.runtime.agents.sandbox.backends import cubesandbox as cs

    src = inspect.getsource(cs.CubeSandboxInstance._do_create)
    for _k in ("grape_owner", "grape_purpose", "grape_task", "grape_row"):
        assert _k in src, f"metadata 缺 {_k}"
    assert "metadata=_metadata" in src, "metadata 必须真传给 Sandbox.create"
    assert "timeout=int(self._config.get(\"timeout\") or (_ttl + 60))" in src
    assert src.index("_lg.create(") < src.index("sb = Sandbox.create(")
    assert "PROBE_TTL" in src and "TASK_TTL" in src


def test_ac21_owner_tag_never_empty():
    from src.domains.runtime.agents.sandbox import ledger as L

    assert L.owner_tag() in ("server",) or len(L.owner_tag()) == 8


def test_ac21_probe_purpose_plumbs_through_provider():
    from src.domains.runtime.agents.sandbox.backends import cubesandbox as cs
    from src.domains.runtime.engine import cloud_worker as cw

    assert 'purpose="probe"' in inspect.getsource(cw.main)
    assert 'purpose=kwargs.get("purpose", "task")' in inspect.getsource(
        cs.CubeSandboxProvider.create_sandbox)



def test_ac26_refresh_loop_renews_lease_and_ledger():
    from src.domains.runtime.agents import executor as ex

    src = inspect.getsource(ex._run_cloud_sandbox)
    assert "sandbox.refresh(duration=_lease_ttl)" in src
    assert "_lease_ttl = _lease_env_int(\"CLOUD_WORKER_SANDBOX_LEASE_TTL\", 900)" in src
    assert "_refresh_period = _lease_env_int(\"CLOUD_WORKER_SANDBOX_REFRESH_INTERVAL\", 180)" in src
    assert "_lg.renew(_sb_sid, ttl=_lease_ttl)" in src


def test_ac26_hard_deadline_defaults_to_4h_and_kills():
    from src.domains.runtime.agents import executor as ex

    src = inspect.getsource(ex._run_cloud_sandbox)
    assert '"CLOUD_WORKER_SANDBOX_MAX_LIFETIME", 14400' in src
    _loop = src[src.index("def _refresh_loop():"):]
    assert "sandbox.kill()" in _loop[:_loop.index("def _refresh_thread") if "def _refresh_thread" in _loop else 4000]


def test_ac28_hard_deadline_fails_task_with_explicit_error():
    from src.domains.runtime.agents import executor as ex

    src = inspect.getsource(ex._run_cloud_sandbox)
    assert "lease hard deadline exceeded" in src
    assert '"exit_code": -1' in src


def test_ac28_refresh_failure_does_not_kill_task():
    from src.domains.runtime.agents import executor as ex

    _code = "\n".join(ln.split("#", 1)[0] for ln in inspect.getsource(
        ex._run_cloud_sandbox).splitlines())
    _idx = _code.index("cloud sandbox refresh failed")
    _ctx = _code[max(0, _idx - 500):_idx]
    assert "log.warning" in _ctx
    assert "raise" not in _ctx.split("try:")[-1]



def _sweep_env(monkeypatch, cfgs=None):
    from src.domains.runtime.engine import cloud_worker as cw

    calls = []

    def _fake_kill(pcfg, sid):
        calls.append(sid)
        return True, ""

    monkeypatch.setattr(cw, "_platform_kill", _fake_kill)
    monkeypatch.setattr(cw, "_ACTIVE_TASK_IDS", set())
    cw._SWEEP_RETRY_AFTER.clear()
    return calls


_PCFG = {"1": {"provider_id": 1, "platform": "cubesandbox", "api_url": "http://x",
               "api_key": "k"}}


@pytest.mark.asyncio
async def test_ac24_sweep_kills_expired_own_task_box(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    lg = _fresh_ledger(monkeypatch, tmp_path)
    calls = _sweep_env(monkeypatch)
    rec = lg.create(purpose="task", task_id="t1", provider_id="1")
    lg.bind(rec["row"], "sbx-1")
    _expire(lg, "sbx-1")

    stats = await cw._sandbox_sweep_once(_PCFG)
    assert calls == ["sbx-1"]
    assert stats["killed"] == 1
    assert lg.get("sbx-1")["state"] == "killed", "终态离开待办"


@pytest.mark.asyncio
async def test_ac24_sweep_leaves_live_lease_alone(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    lg = _fresh_ledger(monkeypatch, tmp_path)
    calls = _sweep_env(monkeypatch)
    rec = lg.create(purpose="task", task_id="t1", provider_id="1")
    lg.bind(rec["row"], "sbx-1")

    stats = await cw._sandbox_sweep_once(_PCFG)
    assert calls == []
    assert stats["candidates"] == 0


@pytest.mark.asyncio
async def test_ac25_sweep_skips_active_task_boxes(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    lg = _fresh_ledger(monkeypatch, tmp_path)
    calls = _sweep_env(monkeypatch)
    rec = lg.create(purpose="task", task_id="t-running", provider_id="1")
    lg.bind(rec["row"], "sbx-live")
    _expire(lg, "sbx-live")
    monkeypatch.setattr(cw, "_ACTIVE_TASK_IDS", {"t-running"})

    stats = await cw._sandbox_sweep_once(_PCFG)
    assert calls == []
    assert stats["skipped_active"] == 1


@pytest.mark.asyncio
async def test_ac24_sweep_ignores_other_owners_boxes(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    lg = _fresh_ledger(monkeypatch, tmp_path)
    calls = _sweep_env(monkeypatch)
    rec = lg.create(purpose="task", owner="server", provider_id="1")
    lg.bind(rec["row"], "sbx-server")
    _expire(lg, "sbx-server")

    await cw._sandbox_sweep_once(_PCFG)
    assert calls == []


@pytest.mark.asyncio
async def test_ac24_sweep_never_touches_unknown_platform_boxes(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    _fresh_ledger(monkeypatch, tmp_path)
    calls = _sweep_env(monkeypatch)
    stats = await cw._sandbox_sweep_once(_PCFG)
    assert calls == []
    assert stats["candidates"] == 0


@pytest.mark.asyncio
async def test_ac29_kill_failure_stays_pending_and_retries(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    lg = _fresh_ledger(monkeypatch, tmp_path)
    _sweep_env(monkeypatch)
    monkeypatch.setattr(cw, "_platform_kill",
                        lambda pcfg, sid: (False, "platform 500"))
    rec = lg.create(purpose="task", task_id="t1", provider_id="1")
    lg.bind(rec["row"], "sbx-1")
    _expire(lg, "sbx-1")

    stats = await cw._sandbox_sweep_once(_PCFG)
    assert stats["kill_failed"] == 1
    row = lg.get("sbx-1")
    assert row["state"] == "kill_failed"
    assert int(row["kill_attempts"]) == 1
    assert "sweep kill failed" in row["last_error"]

    ok_calls = []
    monkeypatch.setattr(cw, "_platform_kill",
                        lambda pcfg, sid: (ok_calls.append(sid) or (True, "")))
    _expire(lg, "sbx-1")
    stats2 = await cw._sandbox_sweep_once(_PCFG)
    assert ok_calls == ["sbx-1"]
    assert stats2["killed"] == 1
    assert lg.get("sbx-1")["state"] == "killed"


@pytest.mark.asyncio
async def test_ac29_resource_busy_backs_off(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    lg = _fresh_ledger(monkeypatch, tmp_path)
    _sweep_env(monkeypatch)
    calls = []
    monkeypatch.setattr(cw, "_platform_kill",
                        lambda pcfg, sid: (calls.append(sid) or (False, "130597 no more resource")))
    rec = lg.create(purpose="task", task_id="t1", provider_id="1")
    lg.bind(rec["row"], "sbx-1")
    _expire(lg, "sbx-1")

    await cw._sandbox_sweep_once(_PCFG)
    assert calls == ["sbx-1"]
    assert cw._SWEEP_RETRY_AFTER.get("sbx-1", 0) > time.time()

    stats = await cw._sandbox_sweep_once(_PCFG)
    assert calls == ["sbx-1"], "退避期内不得再次硬顶平台"
    assert stats["skipped_backoff"] == 1


@pytest.mark.asyncio
async def test_ac19_creating_row_without_id_becomes_lost(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    lg = _fresh_ledger(monkeypatch, tmp_path)
    monkeypatch.setattr(cw, "_sweep_bind_creating_rows", _async_zero)
    rec = lg.create(purpose="task", task_id="t1", provider_id="1")
    lg._update(lg.get(row=rec["row"]), created_at=time.time() - 600)

    stats = await cw._sandbox_sweep_once(_PCFG)
    assert stats["lost"] == 1
    assert lg.get(row=rec["row"])["state"] == "lost"


async def _async_zero(*a, **k):
    return 0



@pytest.mark.asyncio
async def test_ac25_startup_reconcile_reports_but_never_kills(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw
    from src.domains.runtime.agents.sandbox import ledger as L

    _fresh_ledger(monkeypatch, tmp_path)
    killed = []
    monkeypatch.setattr(cw, "_platform_kill", lambda *a: killed.append(a) or (True, ""))
    monkeypatch.setattr(cw, "_platform_adapter_for", lambda cfg: _FakeAdapter())

    out = await cw._reconcile_sandboxes_on_startup(_PCFG)
    assert killed == [], "对账不得杀箱"
    assert out["platform_only_by_purpose"]["probe"] == 2
    assert out["platform_only_by_purpose"]["server"] == 1
    assert out["platform_only_mine"] == 2


@pytest.mark.asyncio
async def test_ac25_reconcile_marks_ledger_only_rows_lost(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    lg = _fresh_ledger(monkeypatch, tmp_path)
    monkeypatch.setattr(cw, "_platform_adapter_for",
                        lambda cfg: _FakeAdapter(items=False))
    rec = lg.create(purpose="task", task_id="t1", provider_id="1")
    lg.bind(rec["row"], "sbx-gone")

    out = await cw._reconcile_sandboxes_on_startup(_PCFG)
    assert out["ledger_only_lost"] == 1
    assert lg.get("sbx-gone")["state"] == "lost"


class _FakeAdapter:

    def __init__(self, items=True):
        self._items = items

    def list_sandboxes(self, cfg):
        if not self._items:
            return []
        return [
            {"sandbox_id": "p1", "state": "running",
             "metadata": {"grape_owner": "abcdef12", "grape_purpose": "probe"}},
            {"sandbox_id": "p2", "state": "running",
             "metadata": {"grape_owner": "abcdef12", "grape_purpose": "probe"}},
            {"sandbox_id": "s1", "state": "running",
             "metadata": {"grape_owner": "server", "grape_purpose": "task"}},
        ]

    def sandbox_metadata(self, cfg, sid):
        return {}


@pytest.mark.asyncio
async def test_ac30_sweep_loop_interval_bounds(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    src = inspect.getsource(cw._sandbox_sweep_loop)
    assert 'os.environ.get("CLOUD_WORKER_SWEEP_INTERVAL", "60")' in src
    assert "max(10, int(" in src



_FE_ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "src", "api", "frontend")
_VIEW = os.path.join(_FE_ROOT, "app", "src", "views", "RuntimesView.vue")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_ac31_revoke_409_offers_forced_path():
    src = _read(_VIEW)
    _fn = src[src.index("function doRevokeCredential("):]
    _fn = _fn[:_fn.index("function escapeHtml(")]
    assert "status === 409" in _fn
    assert "!force" in _fn, "强制重发不得无限递归"
    assert "doRevokeCredential(cid, true)" in _fn
    assert "'?confirm=true'" in _fn, "强制标记走 query string（API.post 无 params 参数）"
    assert "credential.toast_revoke_forced" in _fn
    assert "revoke_blocked_title" in _fn and "revoke_blocked_body" in _fn


def test_ac31_revoke_409_message_is_escaped():
    src = _read(_VIEW)
    assert "escapeHtml(msg)" in src
    _esc = src[src.index("function escapeHtml("):][:400]
    assert "&amp;" in _esc and "&lt;" in _esc and "&gt;" in _esc


def test_ac31_plain_revoke_still_reported_on_other_errors():
    src = _read(_VIEW)
    _fn = src[src.index("function doRevokeCredential("):]
    _fn = _fn[:_fn.index("function escapeHtml(")]
    assert "credential.toast_revoke_failed" in _fn


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_ac31_three_locale_keys_present(lang):
    p = os.path.join(_FE_ROOT, "shell", "locales", lang, "runtimes.json")
    d = json.loads(_read(p))
    cred = d["credential"]
    for _k in ("revoke_blocked_title", "revoke_blocked_body", "toast_revoke_forced"):
        assert cred.get(_k), f"{lang} 缺 credential.{_k}"
    assert "{{msg}}" in cred["revoke_blocked_body"]


def test_ac31_server_accepts_confirm_and_logs_forced_revoke():
    from src.domains.mgmt.routes import settings as st

    sig = inspect.signature(st.revoke_runtime_credential)
    assert "confirm" in sig.parameters
    src = inspect.getsource(st._revoke_runtime_credential_impl)
    assert "_active > 0 and not confirm" in src
    assert "_active > 0 and confirm" in src
    assert "FORCED with" in src
    assert "runtime_credential_force_revoke" in src, "强制吊销必须写审计事件"
    assert "log_audit" in src, "必须调 mgmt 审计通道 log_audit"
    assert "active_sandboxes" in src, "审计 detail 记活跃箱数量"



def test_qa_r1_refresh_duration_reaches_platform_sdk():
    from src.domains.runtime.agents.sandbox.backends import cubesandbox as cs

    class _Sdk:
        def __init__(self):
            self.timeout = None

        def set_timeout(self, t):
            self.timeout = t

    inst = cs.CubeSandboxInstance(issue_id="i", repo_key="r", user_id=0,
                                  config={"timeout": 3600})
    sdk = _Sdk()
    inst._sandbox = sdk
    inst._sandbox_id = "sbx-r1"
    inst.refresh(duration=900)
    assert sdk.timeout == 900, "租约 duration 被丢弃，平台仍按建箱 timeout 顶回"

    inst._do_refresh()
    assert sdk.timeout == 3600, "未下传 duration 时应回落配置 timeout"


def test_qa_r1_devbox_refresh_forwards_duration():
    from src.domains.runtime.agents.sandbox.backends import devbox as db

    inst = db.DevBoxSandbox(issue_id="i", repo_key="r", user_id=0)
    calls = []

    class _Sdk:
        def refresh(self, duration=300):
            calls.append(duration)

    inst._sandbox = _Sdk()
    inst.refresh(duration=900)
    assert calls == [900]


def test_qa_o3_baseline_kill_closes_ledger_row(tmp_path, monkeypatch):
    from src.domains.runtime.agents.sandbox.backends import cubesandbox as cs

    lg = _fresh_ledger(monkeypatch, tmp_path)
    rec = lg.create(purpose="probe", provider_id="1")
    lg.bind(rec["row"], "sbx-o3")

    class _Sdk:
        def kill(self):
            return None

    inst = cs.CubeSandboxInstance(issue_id="i", repo_key="r", user_id=0, config={},
                                  purpose="probe")
    inst._sandbox = _Sdk()
    inst._sandbox_id = "sbx-o3"
    assert inst.kill() is True
    assert lg.get("sbx-o3")["state"] == "killed"


class _ListFailingAdapter:

    def list_sandboxes(self, cfg):
        raise RuntimeError("platform unreachable")

    def sandbox_metadata(self, cfg, sid):
        raise RuntimeError("platform unreachable")


@pytest.mark.asyncio
async def test_qa_r2_reconcile_skips_lost_when_platform_list_fails(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    lg = _fresh_ledger(monkeypatch, tmp_path)
    monkeypatch.setattr(cw, "_platform_adapter_for", lambda cfg: _ListFailingAdapter())
    rec = lg.create(purpose="task", task_id="t1", provider_id="1")
    lg.bind(rec["row"], "sbx-gone")
    before = lg.get("sbx-gone")

    out = await cw._reconcile_sandboxes_on_startup(_PCFG)
    assert out["ledger_only_lost"] == 0
    assert out["platform_errors"], "平台异常必须留痕"
    after = lg.get("sbx-gone")
    assert after["state"] == before["state"] == "running"
    assert after.get("last_error") == before.get("last_error")


class _ListUnsupportedAdapter:

    def list_sandboxes(self, cfg):
        return None

    def sandbox_metadata(self, cfg, sid):
        return {}


@pytest.mark.asyncio
async def test_qa_r3_reconcile_treats_none_list_as_unsupported_not_empty(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    lg = _fresh_ledger(monkeypatch, tmp_path)
    monkeypatch.setattr(cw, "_platform_adapter_for", lambda cfg: _ListUnsupportedAdapter())
    rec = lg.create(purpose="task", task_id="t1", provider_id="1")
    lg.bind(rec["row"], "sbx-gone")
    before = lg.get("sbx-gone")

    out = await cw._reconcile_sandboxes_on_startup(_PCFG)
    assert out["ledger_only_lost"] == 0
    assert out["platform_unsupported"] == ["1"], "None 必须按 unsupported 留痕"
    assert out["platform_errors"] == [], "None 不是异常，不进 platform_errors"
    after = lg.get("sbx-gone")
    assert after["state"] == before["state"] == "running"
    assert after.get("last_error") == before.get("last_error")


@pytest.mark.asyncio
async def test_qa_r3_reconcile_none_and_listed_providers_are_isolated(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    lg = _fresh_ledger(monkeypatch, tmp_path)

    def _pick(cfg):
        return (_ListUnsupportedAdapter() if str(cfg.get("provider_id")) == "1"
                else _FakeAdapter(items=False))

    monkeypatch.setattr(cw, "_platform_adapter_for", _pick)
    r_unsupported = lg.create(purpose="task", task_id="t1", provider_id="1")
    lg.bind(r_unsupported["row"], "sbx-none")
    r_listed = lg.create(purpose="task", task_id="t2", provider_id="2")
    lg.bind(r_listed["row"], "sbx-really-gone")

    _pcfg = {"1": dict(_PCFG["1"]),
             "2": {**_PCFG["1"], "provider_id": 2}}
    out = await cw._reconcile_sandboxes_on_startup(_pcfg)
    assert out["ledger_only_lost"] == 1, "只有真实清点过的 provider 才做 lost 判定"
    assert lg.get("sbx-none")["state"] == "running"
    assert lg.get("sbx-really-gone")["state"] == "lost"
    assert out["platform_unsupported"] == ["1"]


class _MdlessAdapter:

    def list_sandboxes(self, cfg):
        return [{"sandbox_id": "u1", "state": "running", "metadata": {}}]

    def sandbox_metadata(self, cfg, sid):
        return {}


@pytest.mark.asyncio
async def test_qa_o4_reconcile_reports_unknown_owner_bucket(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    _fresh_ledger(monkeypatch, tmp_path)
    monkeypatch.setattr(cw, "_platform_adapter_for", lambda cfg: _MdlessAdapter())

    out = await cw._reconcile_sandboxes_on_startup(_PCFG)
    assert out["platform_only_by_purpose"].get("unknown") == 1
    assert out["platform_only_by_purpose"].get("other_owner", 0) == 0


@pytest.mark.asyncio
async def test_qa_o2_reconcile_metadata_budget_caps_startup_latency(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    _fresh_ledger(monkeypatch, tmp_path)
    monkeypatch.setenv("CLOUD_WORKER_RECONCILE_BUDGET_S", "0")
    monkeypatch.setattr(cw, "_platform_adapter_for", lambda cfg: _MdlessAdapter())

    out = await cw._reconcile_sandboxes_on_startup(_PCFG)
    assert out["metadata_budget_exceeded"] is True
    assert out["platform_only_by_purpose"].get("unknown", 0) == 0


def test_qa_o1_empty_version_write_keeps_old_key(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    p = tmp_path / "probe-state.json"
    p.write_text(json.dumps({"worker_version": "h-old1234567",
                             "templates": {"tpl-a": {"engines": [], "probed_at": _iso(10),
                                                     "ok": True}}}))
    monkeypatch.setattr(cw, "_probe_state_json_path", lambda: str(p))

    assert cw._probe_cache_write_version("") == "h-old1234567"
    assert cw._probe_cache_write_version("h-new7654321") == "h-new7654321"


@pytest.mark.parametrize("conf_timeout,expected", [
    (None, 960),
    ({"timeout": 1800}, 1800),
])
def test_qa_info_create_log_prints_effective_timeout(tmp_path, monkeypatch, caplog, conf_timeout, expected):
    import logging as _logging
    from src.domains.runtime.agents.sandbox.backends import cubesandbox as cs

    _fresh_ledger(monkeypatch, tmp_path)
    inst = cs.CubeSandboxInstance(issue_id="i", repo_key="r", user_id=0,
                                  config={"template_id": "tpl-x", **(conf_timeout or {})},
                                  purpose="task")
    created = {}

    class _FakeSb:
        sandbox_id = "sbx-eff-1"

    def _fake_create(template=None, envs=None, config=None, network=None, metadata=None, **kw):
        created["timeout"] = int(config.timeout)
        return _FakeSb()

    import sys as _sys
    import types as _types
    _fake_sdk = _types.ModuleType("cubesandbox")
    _fake_sdk.Sandbox = type("S", (), {"create": staticmethod(_fake_create)})
    _fake_sdk.Config = lambda **kw: _types.SimpleNamespace(**kw)
    monkeypatch.setitem(_sys.modules, "cubesandbox", _fake_sdk)
    monkeypatch.setattr(inst, "_build_egress_network", lambda: None)

    with caplog.at_level(_logging.INFO, logger="devops-bot"):
        assert inst._do_create() == "sbx-eff-1"
    assert created["timeout"] == expected
    line = [r.message for r in caplog.records if "sandbox created" in r.message]
    assert line and f"timeout={expected}s" in line[0], \
        f"日志必须打实际生效 timeout={expected}s，实际：{line}"



def _pcfg(pid, platform="cubesandbox"):
    return {"provider_id": pid, "platform": platform,
            "api_url": f"http://{platform}-{pid}", "api_key": "k"}


def test_qa_info_sweep_backoff_table_evicts_expired_first(monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    monkeypatch.setattr(cw, "_SWEEP_RETRY_AFTER", {}, raising=False)
    monkeypatch.setattr(cw, "_SWEEP_RETRY_AFTER_MAX", 3, raising=False)
    now = time.time()
    cw._put_sweep_backoff("expired-1", now - 10, now)
    cw._put_sweep_backoff("expired-2", now - 5, now)
    cw._put_sweep_backoff("live-oldest", now + 10, now)
    cw._put_sweep_backoff("live-newer", now + 60, now)

    assert cw._SWEEP_RETRY_AFTER == {"live-oldest": now + 10, "live-newer": now + 60}, \
        "到期条目必须先被清掉，活跃退避保留"


def test_qa_info_sweep_backoff_table_evicts_oldest_when_all_live(monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    monkeypatch.setattr(cw, "_SWEEP_RETRY_AFTER", {}, raising=False)
    monkeypatch.setattr(cw, "_SWEEP_RETRY_AFTER_MAX", 3, raising=False)
    now = time.time()
    for i, at in enumerate([now + 1, now + 2, now + 3, now + 4]):
        cw._put_sweep_backoff(f"sbx-{i}", at, now)
        assert len(cw._SWEEP_RETRY_AFTER) <= 3

    assert "sbx-0" not in cw._SWEEP_RETRY_AFTER, "最旧的退避条目被淘汰"
    assert set(cw._SWEEP_RETRY_AFTER) == {"sbx-1", "sbx-2", "sbx-3"}


def test_qa_info_sweep_backoff_max_default_is_bounded():
    from src.domains.runtime.engine import cloud_worker as cw

    assert isinstance(cw._SWEEP_RETRY_AFTER_MAX, int)
    assert 0 < cw._SWEEP_RETRY_AFTER_MAX <= 100000


def test_qa_info_pcfg_provider_id_hit():
    from src.domains.runtime.engine import cloud_worker as cw

    cfgs = {"a": _pcfg(1), "b": _pcfg(2)}
    assert cw._pcfg_for_ledger_row(cfgs, {"provider_id": "2"}) is cfgs["b"]
    assert cw._pcfg_for_ledger_row(cfgs, {"provider_id": 1}) is cfgs["a"], \
        "账本里的 provider_id 是字符串，配置里可能是 int，比较须归一"


def test_qa_info_pcfg_platform_unique_hit():
    from src.domains.runtime.engine import cloud_worker as cw

    cfgs = {"a": _pcfg(1, "cubesandbox"), "b": _pcfg(2, "otherplat")}
    assert cw._pcfg_for_ledger_row(cfgs, {"provider_id": "", "platform": "otherplat"}) is cfgs["b"]


def test_qa_info_pcfg_platform_ambiguous_returns_none():
    from src.domains.runtime.engine import cloud_worker as cw

    cfgs = {"a": _pcfg(1, "cubesandbox"), "b": _pcfg(2, "cubesandbox")}
    assert cw._pcfg_for_ledger_row(cfgs, {"provider_id": "", "platform": "cubesandbox"}) is None
    assert cw._pcfg_for_ledger_row(cfgs, {"provider_id": 9, "platform": "cubesandbox"}) is None, \
        "provider_id 未命中且平台不唯一 → 仍不得猜测"
    assert cw._pcfg_for_ledger_row(cfgs, {"provider_id": "", "platform": "nope"}) is None


def test_qa_info_pcfg_single_config_fallback():
    from src.domains.runtime.engine import cloud_worker as cw

    one = {"only": _pcfg(7, "cubesandbox")}
    assert cw._pcfg_for_ledger_row(one, {"provider_id": "", "platform": ""}) is one["only"]
    assert cw._pcfg_for_ledger_row(one, {"platform": "not-configured"}) is one["only"]
    assert cw._pcfg_for_ledger_row({}, {"platform": "x"}) is None


@pytest.mark.asyncio
async def test_qa_info_sweep_ambiguous_platform_reports_only(tmp_path, monkeypatch):
    from src.domains.runtime.engine import cloud_worker as cw

    lg = _fresh_ledger(monkeypatch, tmp_path)
    calls = _sweep_env(monkeypatch)
    rec = lg.create(purpose="task", task_id="t1", platform="cubesandbox")
    lg.bind(rec["row"], "sbx-amb")
    _expire(lg, "sbx-amb")

    stats = await cw._sandbox_sweep_once({"a": _pcfg(1), "b": _pcfg(2)})
    assert calls == [], "配置不唯一时不得对平台发 kill"
    assert stats["candidates"] == 1
    assert stats["killed"] == 0
    assert lg.get("sbx-amb")["state"] == "running", "行留在待办里，等人工/后续配置澄清"

def test_ledger_max_rows_env_overridable(monkeypatch):
    import importlib
    from src.domains.runtime.agents.sandbox import ledger as _lg
    monkeypatch.delenv("CLOUD_WORKER_LEDGER_MAX_ROWS", raising=False)
    assert _lg.MAX_ROWS == 1000, "临时默认应为 1000"
    monkeypatch.setenv("CLOUD_WORKER_LEDGER_MAX_ROWS", "50")
    _lg2 = importlib.reload(_lg)
    assert _lg2.MAX_ROWS == 50, "env 应可覆盖临时默认"
    monkeypatch.setenv("CLOUD_WORKER_LEDGER_MAX_ROWS", "bad")
    _lg3 = importlib.reload(_lg)
    assert _lg3.MAX_ROWS == 1000, "脏值应回落默认 1000"
    importlib.reload(_lg)


def test_probe_retry_base_backoff_env_sourced():
    import inspect
    from src.domains.runtime.engine import cloud_worker as cw
    src = inspect.getsource(cw)
    assert 'PROBE_RETRY_BASE_BACKOFF_S' in src, "起始退避应 env 化"
    assert 'PROBE_RETRY_BASE_BACKOFF_S", "120"' in src, "env 缺省应为 120"
    import re as _re
    primary = _re.search(r'_backoff = max\(1, int\(os\.environ\.get\("PROBE_RETRY_BASE_BACKOFF_S"', src)
    assert primary, "起始退避主路径应从 env 取值"

