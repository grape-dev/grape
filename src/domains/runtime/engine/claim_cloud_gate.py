from __future__ import annotations

from src.kernel.config import log
from src.kernel.sandbox_states import TERMINAL_SANDBOX_STATES

SKIP_PROVIDER = "cloud_provider_unavailable"
SKIP_CAPACITY = "cloud_capacity_full"
SKIP_LLM = "cloud_llm_unavailable"


def _terminal_states() -> tuple:
    """云沙箱里「不再占用容量」的终态集合。

    这里原先写的是 `from src.kernel.sandbox_states import TERMINAL_STATES` —— 那个模块
    里的名字是 `TERMINAL_SANDBOX_STATES`，于是 ImportError 被 except 吞掉，**每次**都
    落到兜底元组 `("killed", "deleted", "expired", "failed", "tombstone")`。那五个词
    根本不在沙箱状态表里（`deleted`/`expired`/`failed`/`tombstone` 是任务/issue 的
    词表），真正会出现却没被算进去的是 `lost` / `stale` / `orphaned` / `setup_failed`。

    后果不是「少一条日志」：`_active_sandboxes` 用 `state NOT IN (终态)` 数活跃沙箱，
    于是一旦出现过一次 `lost` 或 `setup_failed`，那行就一直被算成活跃 —— 云 provider
    永久显示「满载」，派发被 `SKIP_CAPACITY` 挡掉，而实际上一个沙箱都没在跑。

    改成直接 import 常量，顺手去掉「静默降级到错词表」这条路。
    """
    return tuple(TERMINAL_SANDBOX_STATES)


def _active_sandboxes(cursor, provider_id: str) -> int:
    _term = _terminal_states()
    _ph = ",".join("?" for _ in _term) or "''"
    try:
        cursor.execute(
            f"SELECT COUNT(*) FROM grape_t_cloud_sandboxes "
            f"WHERE provider_id=? AND state NOT IN ({_ph})",
            (str(provider_id),) + tuple(_term))
        row = cursor.fetchone()
        return int(row[0] or 0) if row else 0
    except Exception as _e:
        log.debug(f"claim cloud gate: active sandbox count failed: {_e}")
        return 0


def cloud_claim_snapshot(cursor, runtime_id) -> dict | None:
    try:
        row = cursor.execute(
            "SELECT runtime_type, provider_id, engine_type, provider "
            "FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
    except Exception as _e:
        log.warning(f"claim cloud gate: runtime read failed {runtime_id}: {_e}")
        return None
    if not row:
        return None
    runtime_type = str(row[0] or "").strip().lower()
    if runtime_type != "cloud":
        return None
    provider_id = str(row[1] or "").strip()
    engine_type = str(row[2] or "").strip()
    snap = {"provider_id": provider_id, "engine_type": engine_type,
            "mode": "user", "max_sandboxes": 0, "active": 0,
            "provider_ok": False, "cache": {}}
    if not provider_id:
        return snap
    try:
        from src.domains.mgmt import public as _mp
        pcfg = _mp.sandbox_provider_by_id(provider_id) or {}
    except Exception as _e:
        log.warning(f"claim cloud gate: provider config read failed {provider_id}: {_e}")
        return snap
    if not pcfg:
        return snap
    snap["provider_ok"] = bool(int(pcfg.get("enabled") or 0))
    scope = str(pcfg.get("scope") or "").strip().lower()
    snap["mode"] = ("system" if scope == "global"
                    else ("repo" if scope == "repo" else "user"))
    try:
        snap["max_sandboxes"] = int(pcfg.get("max_sandboxes") or 0)
    except (TypeError, ValueError):
        snap["max_sandboxes"] = 0
    if snap["max_sandboxes"] > 0:
        snap["active"] = _active_sandboxes(cursor, provider_id)
    log.info(f"claim cloud gate snapshot provider={provider_id} ok={snap['provider_ok']} "
             f"mode={snap['mode']} max={snap['max_sandboxes']} active={snap['active']}")
    return snap


def cloud_skip_reason(snap: dict | None, row: dict) -> str:
    if not snap:
        return ""
    if not snap.get("provider_ok"):
        return SKIP_PROVIDER
    _max = int(snap.get("max_sandboxes") or 0)
    if _max > 0 and int(snap.get("active") or 0) >= _max:
        return SKIP_CAPACITY
    try:
        from src.domains.runtime.agents.llm_availability import llm_available_for_task
        ok, _reason, _source = llm_available_for_task(
            None,
            row.get("user_id") or 0,
            str(snap.get("engine_type") or ""),
            str(snap.get("mode") or "user"),
            str(row.get("repo_key") or ""),
            cache=snap.get("cache"))
    except Exception as _e:
        log.debug(f"claim cloud gate: llm availability check failed: {_e}")
        return ""
    if not ok:
        snap.setdefault("llm_reasons", {})[str(row.get("id") or "")] = _reason
        return SKIP_LLM
    return ""
