"""Issue #4807：本机无引擎时隐藏本机直连 Worker 设备卡片，新增引擎后同一卡片恢复。

验收覆盖：
1. 仅有未安装（installed=0）本机 runtime 行 → Worker 设备列表不出现 credential_id=0 卡片。
2. 引擎被重新探测（installed=1）→ 同一设备卡片恢复、引擎在线，且复用原 runtime 行
   （不新增行、不产生重复设备）。
3. 凭据类 worker 设备（active、无引擎）行为不受影响。
4. 手动刷新持久化完整探测快照（含未安装引擎），使已卸载引擎 installed 回落 0。
5. 本机发现引擎但引擎离线（installed=1、healthy=0）→ 引擎卡片与 Worker 设备卡片都不隐藏。
6. 10 分钟本机探测循环（`api/server_tasks.probe_local_runtimes_once`）与手动刷新同口径：
   完整快照（含未安装引擎）落库，返回值只计已安装引擎。
"""
import hashlib
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_4807.db"))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
    os.environ.pop(_k, None)

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

_HOST = "t4807-host"
_ENGINE = "t4807-opencode"
_CRED = "t4807-worker"


def _user():
    return {"id": 4807, "username": "t4807", "auth_type": "jwt", "org_id": ""}


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't4807-%'")
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 't4807-%'")
        db.commit()


def _mk_local_engine(installed=1, healthy=1):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes (credential_id, name, display_name, installed, healthy, "
            "scope, owner_id, org_id, status, host_name) "
            "VALUES (0,?,?,?,?,'global','',0,'online',?)",
            (_ENGINE, _ENGINE, installed, healthy, _HOST))
        db.commit()
        return c.lastrowid


def _mk_credential_device():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
            "VALUES (?,?,?,?,?, 'active')",
            (hashlib.sha256(_CRED.encode()).hexdigest(), _CRED, _CRED, "global", "t4807"))
        db.commit()


def _devices_with_engine(payload, engine=_ENGINE):
    """仅取承载本用例引擎的设备（测试库与其他用例共享，避免受存量行影响）。"""
    return [d for d in payload["devices"]
            if any((r.get("name") or "") == engine for r in d.get("runtimes", []))]


def test_local_device_hidden_when_no_installed_engine():
    _clean()
    _mk_local_engine(installed=0, healthy=0)
    from src.domains.mgmt.routes.settings import get_runtime_devices

    payload = get_runtime_devices(user=_user(), page=1, page_size=100)
    assert _devices_with_engine(payload) == [], payload


def test_local_device_recovers_without_duplicate_after_engine_discovered():
    _clean()
    rid = _mk_local_engine(installed=0, healthy=0)
    from src.domains.mgmt.routes.settings import get_runtime_devices
    from src.domains.mgmt.user import db as user_db

    assert _devices_with_engine(get_runtime_devices(user=_user(), page=1, page_size=100)) == []

    user_db.save_agent_runtimes([{
        "name": _ENGINE, "installed": True, "healthy": True, "version": "1.0.0",
        "cli_path": "/usr/bin/opencode", "probe_status": "ok", "probe_latency": 1,
        "local_skills": [], "local_skills_detail": [],
    }], host_name=_HOST)

    local = _devices_with_engine(get_runtime_devices(user=_user(), page=1, page_size=100))
    assert len(local) == 1, local
    assert local[0]["credential_id"] == 0, local[0]
    runtime = next(r for r in local[0]["runtimes"] if r["name"] == _ENGINE)
    assert runtime["id"] == rid, runtime
    assert runtime["health"] == "online", runtime


def test_local_device_visible_when_installed_but_offline():
    """过滤口径是 installed 而非在线态：有引擎但探活暂时失败仍展示。"""
    _clean()
    _mk_local_engine(installed=1, healthy=0)
    from src.domains.mgmt.routes.settings import get_runtime_devices

    local = _devices_with_engine(get_runtime_devices(user=_user(), page=1, page_size=100))
    assert len(local) == 1, local
    runtime = next(r for r in local[0]["runtimes"] if r["name"] == _ENGINE)
    assert runtime["health"] == "offline", runtime


def test_offline_engine_keeps_engine_card_and_device_card():
    """用户补充口径：本机发现引擎但引擎离线（installed=1、healthy=0）时，
    引擎卡片与 Worker 设备卡片都必须保留——隐藏判据只看 installed，不看在线态。"""
    _clean()
    _mk_local_engine(installed=1, healthy=0)
    from src.domains.mgmt.routes.settings import get_agent_runtimes, get_runtime_devices

    engines_payload = get_agent_runtimes(user=_user(), page=1, page_size=100)
    engines = engines_payload["runtimes"] if isinstance(engines_payload, dict) else engines_payload
    row = next((r for r in engines if (r.get("name") or "").lower() == _ENGINE), None)
    assert row is not None, engines
    assert row["health"] == "offline", row
    assert row["installed"] is True, row

    local = _devices_with_engine(get_runtime_devices(user=_user(), page=1, page_size=100))
    assert len(local) == 1, local
    runtime = next(r for r in local[0]["runtimes"] if r["name"] == _ENGINE)
    assert runtime["installed"] is True and runtime["health"] == "offline", runtime


def test_credential_device_unaffected_without_engines():
    _clean()
    _mk_credential_device()
    from src.domains.mgmt.routes.settings import get_runtime_devices

    payload = get_runtime_devices(user=_user(), page=1, page_size=100)
    names = {d["name"] for d in payload["devices"]}
    assert _CRED in names, names
    assert _devices_with_engine(payload) == [], payload


def test_refresh_persists_full_snapshot_including_uninstalled(monkeypatch):
    _clean()
    import src.domains.runtime.public as runtime_public
    from src.domains.mgmt.user import db as user_db
    from src.domains.mgmt.routes import settings as settings_routes

    monkeypatch.setattr(runtime_public, "discover_runtimes",
                        lambda: [{"name": _ENGINE, "installed": False}])
    monkeypatch.setattr(runtime_public, "probe_local_engines",
                        lambda discovered: [{"name": _ENGINE, "installed": False,
                                             "healthy": False, "probe_status": "failed"}])
    monkeypatch.setattr(runtime_public, "scan_local_skills_with_detail", lambda name: [])
    captured = {}
    monkeypatch.setattr(user_db, "save_agent_runtimes",
                        lambda agents, host_name="": captured.update(agents=agents, host=host_name))

    out = settings_routes.refresh_agent_runtimes(user=_user())
    assert out == {"runtimes": []}, out
    assert captured["agents"] == [{"name": _ENGINE, "installed": False,
                                   "healthy": False, "probe_status": "failed"}], captured


def test_probe_loop_shares_refresh_persist_path(monkeypatch):
    """10 分钟周期探测循环与手动刷新共用落库口径（Issue #4807 复审 Optional）。

    循环此前用另一份「探测 → 扫描 → 落库」代码，两处口径已分叉一次；本用例把循环
    执行体 ``probe_local_runtimes_once`` 直接固化在同一组断言上：完整快照（含未安装
    引擎）落库，返回值只计已安装引擎。
    """
    _clean()
    import src.domains.runtime.public as runtime_public
    from src.domains.mgmt.user import db as user_db
    from src.api.server_tasks import probe_local_runtimes_once

    monkeypatch.setattr(runtime_public, "discover_runtimes",
                        lambda: [{"name": _ENGINE, "installed": True},
                                 {"name": _ENGINE + "-gone", "installed": False}])
    monkeypatch.setattr(runtime_public, "probe_local_engines",
                        lambda discovered: [{"name": _ENGINE, "installed": True,
                                             "healthy": True, "probe_status": "ok"},
                                            {"name": _ENGINE + "-gone", "installed": False,
                                             "healthy": False, "probe_status": "missing"}])
    monkeypatch.setattr(runtime_public, "scan_local_skills_with_detail",
                        lambda name: [{"name": "t4807-skill"}])
    captured = {}
    monkeypatch.setattr(user_db, "save_agent_runtimes",
                        lambda agents, host_name="": captured.update(agents=agents, host=host_name))

    assert probe_local_runtimes_once() == 1
    assert [a["name"] for a in captured["agents"]] == [_ENGINE, _ENGINE + "-gone"], captured
    # 未安装引擎同样进快照（installed 才能回落 0），但不扫描技能、不新增 runtime 行
    uninstalled = captured["agents"][1]
    assert uninstalled["installed"] is False, uninstalled
    assert "local_skills_detail" not in uninstalled, uninstalled
    assert captured["agents"][0]["local_skills_detail"] == [{"name": "t4807-skill"}], captured
    assert captured["host"], captured