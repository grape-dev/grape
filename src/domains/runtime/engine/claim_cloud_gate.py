"""云沙箱 provider 的 claim 前置门：不可执行的任务不消费（2026-12-23 用户裁定）。

约束（只对 ``runtime_type='cloud'`` 的 runtime 生效，local/bwrap 完全不受影响）：

1. Provider 不存在 / 未启用 → 不 claim；
2. Provider 并发沙箱已满（``max_sandboxes``）→ 不 claim（等容量释放，不烧 attempts）；
3. 该任务没有可用 LLM 凭据（system/user/repo 按 provider scope 判定）→ 不 claim，
   写结构化 ``blocked_reason``（配置恢复后下一轮自动可领，无需人工重置）。

设计边界：
- 判定只读，不改任务；本模块不写库（``blocked_reason`` 由调用方在锁外写）。
- 判定结果按「一轮 claim」缓存：同一 (engine, mode, user, repo) 只查一次库。
- 任何异常 → 返回 None（fail-open，回落既有行为），门本身不得阻断正常认领。
"""
from __future__ import annotations

from src.kernel.config import log

SKIP_PROVIDER = "cloud_provider_unavailable"
SKIP_CAPACITY = "cloud_capacity_full"
SKIP_LLM = "cloud_llm_unavailable"

# 沙箱终态：这些行不再占容量（与 sandbox 台账词表同源，缺失回退字面量集合）。
_TERMINAL_FALLBACK = ("killed", "deleted", "expired", "failed", "tombstone")


def _terminal_states() -> tuple:
    try:
        from src.kernel.sandbox_states import TERMINAL_STATES
        return tuple(TERMINAL_STATES)
    except Exception:
        return _TERMINAL_FALLBACK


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
    """云 runtime 的门禁快照；local runtime 返回 None（不受约束）。"""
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
    """单候选的门禁判定：空串=可认领；非空=跳过原因（不消费任务）。"""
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
