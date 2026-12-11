"""machine-health 派发判定的 API 进程侧 glue（Issue #6501 F1 整改）。

engine 模块（``dispatch_decision``）不再持有任何 mgmt 读——provider 容量事实
（mgmt 配置 + provider_uid + runtime 容量口径）统一在本层取，经
``provider_capacity_reader`` 注入判定入口。worker 进程侧不注入即零 mgmt 依赖；
本模块被 API 路由（mgmt/event 进程）与 runtime 进程的 machine-health
路由（``runtime.py``）共同加载——加载方所在进程必须配置
``GRAPE_DSN_MGMT``，否则容量维度按 fail-open 静默缺省。
"""
from __future__ import annotations

from src.kernel.config import log


def machine_health_capacity_reader(specs: list) -> dict:
    """provider 容量批量读取（判定入口的 ``provider_capacity_reader`` 实现）。

    ``specs``：``[(rid, runtime_type, runtime_info)]``；返回 ``{rid: cap | None}``，
    ``cap = {"active", "max_sandboxes", "provider_uid"}``（仅阻断条目）。

    容量口径与认领链同源：``sandbox_provider_capacity_snapshot``（mgmt 域配置行
    一次性批量 + 台账活性/在途占位计数）；provider_uid 经 mgmt public
    （mgmt 进程内为本地读，终身稳定键跨进程 payload 统一键）。配置缺行/未启用
    → 条目缺省 → fail-open（与认领闸同口径，不把「没配置」当「恒满」）。
    """
    out = {int(rid): None for rid, _, _ in (specs or [])}
    try:
        from src.domains.runtime.engine.sandbox_capacity import provider_id_of
        from src.domains.runtime.public import sandbox_provider_capacity_snapshot
    except Exception as _ie:  # noqa: BLE001 - 读入口缺失按无容量处理
        log.warning(f"machine-health: capacity reader import failed: {_ie}")
        return out
    _pid_by_rid: dict[int, str] = {}
    for rid, rtype, rinfo in (specs or []):
        if str(rtype or "").strip().lower() != "cloud":
            continue
        pid = provider_id_of(rinfo)
        if pid:
            _pid_by_rid[int(rid)] = str(pid)
    if not _pid_by_rid:
        return out
    try:
        _pids = sorted(set(_pid_by_rid.values()))
        snap = {str(r.get("provider_id")): r
                for r in sandbox_provider_capacity_snapshot(_pids)}
    except Exception as _e:  # noqa: BLE001 - 快照不可读 fail-open
        log.warning(f"machine-health: provider capacity snapshot failed: {_e}")
        return out
    _uid: dict[str, str] = {}
    try:
        from src.domains.mgmt.public import sandbox_provider_uid
        for pid in _pids:
            if snap.get(pid, {}).get("at_capacity"):
                _uid[pid] = sandbox_provider_uid(pid)
    except Exception as _ue:  # noqa: BLE001 - uid 解析失败不阻断容量判定
        log.warning(f"machine-health: provider uid lookup failed: {_ue}")
    for rid, pid in _pid_by_rid.items():
        row = snap.get(pid)
        if not row or not row.get("at_capacity"):
            continue
        out[rid] = {
            "active": int(row.get("active") or 0),
            "max_sandboxes": int(row.get("max") or 0),
            "provider_uid": str(_uid.get(pid) or ""),
        }
    return out
