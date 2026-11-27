"""Issue #2133：引擎恢复加回闭环 + spawn_failed 派单缺口 + 任务绑定对账。

在 PR !1202 建立的 spawn_failed 三态语义之上补齐闭环：

1. 认领闸门挡 spawn_failed：见 ``service._has_verified_executor``（状态驱动，
   探活恢复 ok 自动出黑名单）。
2. 时间窗兜底：连续 spawn_failed 达告警阈值（次数或时长）发强告警；超第二阈值
   标记 degraded（UI 高亮），**不自动摘除**（保留 PR !1202 不误摘除语义）。
3. 恢复加回：探活连续 M 次 ok + 心跳正常 → 自动按 ``scene_engine_detach_log``
   重建场景节点绑定并广播日志告知；前端一键加回走同一实现（manual）。
4. 加回时对账：已取消任务回写终态（completed_at + errors 留痕）；worker 从未
   收到的 dispatched 悬挂任务释放为 queued；busy_slots 收敛；全过程审计。

所有阈值走环境变量可调；所有写操作幂等（重复加回不重复加绑定/不重复回写）。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from src.kernel import db_registry
from src.kernel.config import log


# 强告警：连续 spawn_failed 次数或持续时长任一达到即告警（默认 10 次 / 10 分钟）
SPAWN_FAIL_WARN_STREAK = max(1, int(os.environ.get("RUNTIME_SPAWN_FAIL_WARN_STREAK", "10")))
SPAWN_FAIL_WARN_SECONDS = max(1, int(os.environ.get("RUNTIME_SPAWN_FAIL_WARN_SECONDS", "600")))
# degraded：持续 spawn_failed 超过该时长 → 标记 degraded（UI 高亮，不摘除）
SPAWN_FAIL_DEGRADE_SECONDS = max(1, int(os.environ.get("RUNTIME_SPAWN_FAIL_DEGRADE_SECONDS", "1800")))
# 恢复判定：连续探活 ok 次数
RECOVER_OK_STREAK = max(1, int(os.environ.get("RUNTIME_RECOVER_OK_STREAK", "3")))
# 悬挂释放宽限窗（QA 审查意见）：dispatch→running 上报的正常间隙内不释放悬挂绑定，
# 与 service.py 离线回收路径（#1071 P3 活性守卫）的 600s 窗口口径对齐（兼容长命令
# 慢启动）；0 = 关闭时效下限（仅保留 task_messages 活性守卫）。
RECOVERY_RELEASE_GRACE_SECONDS = max(0, int(os.environ.get("RUNTIME_RECOVERY_RELEASE_GRACE_SECONDS", "600")))

_WARN_HINT = (
    " | spawn_failed warning: consecutive failures reached the alarm window; "
    "engine is quarantined from claiming and will retry claiming automatically after an ok probe"
)
_DEGRADE_HINT = (
    " | spawn_failed degraded: resource exhaustion persisted beyond the degrade window; "
    "engine kept disabled for claiming (not detached); fix fd/memory limits and it recovers on ok probe"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ts(value: str) -> float | None:
    from src.domains.runtime.engine.health import parse_dt
    return parse_dt(value)


def _audit(c, runtime_id: int, runtime_name: str, kind: str, detail: dict) -> None:
    """写引擎生命周期审计（scene_row_id/node_tag 恒取列默认值，绑定明细在 detail JSON）。"""
    try:
        c.execute(
            "INSERT INTO grape_t_engine_lifecycle_audit "
            "(runtime_id, runtime_name, kind, scene_row_id, node_tag, detail, created_at) "
            "VALUES (?,?,?,0,'',?,?)",
            (runtime_id, runtime_name or "", kind,
             json.dumps(detail, ensure_ascii=False), _now_iso()))
    except Exception as e:
        log.warning(f"grape_t_engine_lifecycle_audit insert failed (runtime={runtime_id}, kind={kind}): {e}")


def _append_error(errors: str, note: str) -> str:
    if note in (errors or ""):
        return errors or ""
    return (errors or "") + note


def note_spawn_failed(c, runtime_id: int, probe_error: str = "", now_iso: str = "") -> dict:
    """心跳 spawn_failed 分支的时间窗兜底（调用于同事务内）。

    维护 spawn_fail_since / spawn_fail_warned_at / spawn_fail_degraded_at：
    - 首见 spawn_failed 记 since；
    - 连续次数达 WARN_STREAK 或持续时长达 WARN_SECONDS → 首次强告警 + 审计；
    - 持续时长达 DEGRADE_SECONDS → 首次标记 degraded + 审计（不摘除引擎）。
    同时清零 probe_ok_streak（连败链开始）。
    """
    now_iso = now_iso or _now_iso()
    row = c.execute(
        "SELECT name, probe_spawn_fail_count, spawn_fail_since, spawn_fail_warned_at, "
        "spawn_fail_degraded_at, probe_error FROM agent_runtimes WHERE id=?",
        (runtime_id,)).fetchone()
    if not row:
        return {}
    name, count, since, warned_at, degraded_at, stored_err = row
    count = int(count or 0)
    since = since or now_iso
    since_ts = _ts(since)
    now_ts = _ts(now_iso) or since_ts
    elapsed = max(0.0, (now_ts - since_ts)) if since_ts is not None else 0.0
    base_err = probe_error or stored_err or ""

    result = {"runtime_id": runtime_id, "count": count, "elapsed_sec": int(elapsed),
              "warned": bool(warned_at), "degraded": bool(degraded_at)}

    if not warned_at and (count >= SPAWN_FAIL_WARN_STREAK or elapsed >= SPAWN_FAIL_WARN_SECONDS):
        warned_at = now_iso
        base_err = _append_error(base_err, _WARN_HINT)
        result["warned"] = True
        log.warning(
            f"ENGINE_SPAWN_FAIL_ALARM: runtime={runtime_id} engine={name} "
            f"count={count}/{SPAWN_FAIL_WARN_STREAK} elapsed={int(elapsed)}s/"
            f"{SPAWN_FAIL_WARN_SECONDS}s — quarantined from claiming, no dispatch until ok probe")
        _audit(c, runtime_id, name, "spawn_fail_alarm",
               {"count": count, "elapsed_sec": int(elapsed),
                "warn_streak": SPAWN_FAIL_WARN_STREAK, "warn_seconds": SPAWN_FAIL_WARN_SECONDS})

    if not degraded_at and elapsed >= SPAWN_FAIL_DEGRADE_SECONDS:
        degraded_at = now_iso
        base_err = _append_error(base_err, _DEGRADE_HINT)
        result["degraded"] = True
        log.warning(
            f"ENGINE_SPAWN_FAIL_DEGRADED: runtime={runtime_id} engine={name} "
            f"elapsed={int(elapsed)}s >= {SPAWN_FAIL_DEGRADE_SECONDS}s — marked degraded "
            f"(UI highlighted; engine NOT detached)")
        _audit(c, runtime_id, name, "spawn_fail_degraded",
               {"count": count, "elapsed_sec": int(elapsed),
                "degrade_seconds": SPAWN_FAIL_DEGRADE_SECONDS})

    c.execute(
        "UPDATE agent_runtimes SET spawn_fail_since=?, spawn_fail_warned_at=?, "
        "spawn_fail_degraded_at=?, probe_ok_streak=0, probe_error=? WHERE id=?",
        (since, warned_at or "", degraded_at or "", base_err, runtime_id))
    return result


def note_probe_break(c, runtime_id: int) -> None:
    """非 spawn_failed 观测（fail/model_unreachable/skip/pending）断开时间窗链路。"""
    try:
        c.execute(
            "UPDATE agent_runtimes SET spawn_fail_since='', spawn_fail_warned_at='', "
            "spawn_fail_degraded_at='', probe_ok_streak=0 WHERE id=?",
            (runtime_id,))
    except Exception as e:
        log.warning(f"note_probe_break failed (runtime={runtime_id}): {e}")


def note_probe_ok(c, runtime_id: int, now_iso: str = "") -> dict:
    """探活 ok：清零 spawn_failed 时间窗、累计连续 ok，达 M 次触发自动加回。

    恢复判定口径 = 连续 RECOVER_OK_STREAK 次探活 ok + 心跳正常（本函数由心跳调用，
    天然满足）；且此前确有告警/降级/解绑事实才触发，避免无意义加回。
    """
    now_iso = now_iso or _now_iso()
    row = c.execute(
        "SELECT name, probe_ok_streak, spawn_fail_warned_at, spawn_fail_degraded_at, "
        "detached_from_scenes_at FROM agent_runtimes WHERE id=?",
        (runtime_id,)).fetchone()
    if not row:
        return {}
    name, streak, warned_at, degraded_at, detached = row
    streak = int(streak or 0) + 1
    # 存量库可能未写回 detached_from_scenes_at，但解绑审计仍在 → 也算待恢复事实
    try:
        has_detach = c.execute(
            "SELECT 1 FROM scene_engine_detach_log WHERE runtime_id=? "
            "AND (rebound_at='' OR rebound_at IS NULL) LIMIT 1",
            (runtime_id,)).fetchone() is not None
    except Exception:
        has_detach = False
    was_active = bool(warned_at) or bool(degraded_at) or bool(detached) or has_detach
    c.execute(
        "UPDATE agent_runtimes SET probe_ok_streak=?, spawn_fail_since='', "
        "spawn_fail_warned_at='', spawn_fail_degraded_at='' WHERE id=?",
        (streak, runtime_id))
    out = {"runtime_id": runtime_id, "ok_streak": streak, "recovered": False}
    if was_active and streak >= RECOVER_OK_STREAK:
        # force=True：告警/降级/解绑事实已确认，确保恢复动作必留审计（幂等）
        out.update(_recover_in_tx(c, runtime_id, "auto", force=True, now_iso=now_iso))
    return out


def _readd_scene_bindings(c, runtime_id: int, now_iso: str) -> list:
    """按解绑审计记录重建场景节点绑定（幂等：已绑不打重，处理后标 rebound）。"""
    added = []
    try:
        rows = c.execute(
            "SELECT id, scene_row_id, node_tag FROM scene_engine_detach_log "
            "WHERE runtime_id=? AND (rebound_at='' OR rebound_at IS NULL)",
            (runtime_id,)).fetchall()
    except Exception as e:
        log.warning(f"_readd_scene_bindings: query detach log failed "
                    f"{db_registry.conn_facts('runtime')} (runtime={runtime_id}): {e}")
        return added

    # SQL 在 mgmt public（本表归 mgmt）：两条拓扑同一句，调用方不再留兜底 SQL，
    # 也不再需要「lib 优先 / 本地兜底」两支。延迟 import 保持模块级不绑死两个大包。
    from src.domains.mgmt import public as _mgmt_scene

    # Issue #3909：本函数的游标 `c` 现在是 **runtime 域**游标（recover_engine 走
    # transaction_for("runtime")）。三库拓扑下它指向 runtime 库，拿来读写 mgmt 基表
    # devops_pipeline_scene 就是跨库误写（mgmt public 的 `_same_domain_*` 只按进程域
    # 判定，会把它当同库游标复用）→ 显式交 mgmt 自取连接；单库/测试拓扑同库，
    # 仍复用调用方游标以保住事务快照与提交责任（与原语义逐字一致）。
    #
    # 判据只取**配置口径**（route_of），绝不看连接探活：`uses_own_dsn` 内含
    # `domain_db() is not None`，mgmt 连接进 5s 退避或永久停用时返回 False，会把
    # runtime 域游标误交给 mgmt public（mgmt 进程内 `_same_domain_*` 恒判同域复用）
    # → 用 runtime 库连接读写 mgmt 基表。只有 runtime/mgmt 都走 local（单库/测试
    # 拓扑，同库）才复用调用方游标；任一走 domain / 配置缺失（DomainUnavailable）
    # 一律 fail-closed 到 mgmt 自取连接。
    try:
        _both_local = (db_registry.route_of("runtime") == "local"
                       and db_registry.route_of("mgmt") == "local")
    except db_registry.DomainUnavailable:
        _both_local = False
    _scn_c = c if _both_local else None

    for log_id, scene_row_id, node_tag in rows:
        try:
            srow = _mgmt_scene.scene_nodes_row_by_id_any(scene_row_id, _scn_c)
            if not srow:
                c.execute("UPDATE scene_engine_detach_log SET rebound_at=? WHERE id=?",
                          (now_iso, log_id))
                continue
            nodes = json.loads(srow[0] or "[]") if srow[0] else []
            if not isinstance(nodes, list):
                nodes = []
            matched = False
            for node in nodes:
                tag = node.get("tag") or node.get("id") or ""
                if tag != (node_tag or ""):
                    continue
                matched = True
                eids = node.get("engine_runtime_ids") or []
                if runtime_id not in eids:
                    eids.append(runtime_id)
                    node["engine_runtime_ids"] = eids
                    # P3-4b：场景节点写走 mgmt lib（幂等意图 + expected_hash 防并发覆盖）
                    from src.domains.runtime.engine.scene_nodes_write import (
                        write_scene_nodes as _wsn_rb, content_hash as _ch_rb)
                    _rc_rb = _wsn_rb(
                        json.dumps(nodes, ensure_ascii=False), scene_row_id,
                        _ch_rb(srow[0] or "") if srow[0] else "", _scn_c, now_iso, log)
                    if _rc_rb in ("mismatch", "failed"):
                        # 判失败不标 rebound，保留审计行等下一轮重建（与原异常路径同语义）
                        raise RuntimeError(f"scene nodes write {_rc_rb} (scene={scene_row_id})")
                    added.append({"scene_row_id": scene_row_id, "node_tag": node_tag,
                                  "rebound": True})
                else:
                    added.append({"scene_row_id": scene_row_id, "node_tag": node_tag,
                                  "rebound": False, "reason": "already_bound"})
                break
            if not matched:
                log.warning(f"_readd_scene_bindings: node_tag={node_tag} not found in scene {scene_row_id}")
            c.execute("UPDATE scene_engine_detach_log SET rebound_at=? WHERE id=?",
                      (now_iso, log_id))
        except Exception as e:
            log.warning(f"_readd_scene_bindings: scene={scene_row_id} failed: {e}")
    return added


def _reconcile_task_bindings(c, runtime_id: int, now_iso: str) -> dict:
    """加回时任务绑定对账（幂等）。

    - 已取消且未落终态时刻的任务 → 回写 completed_at + errors 审计留痕；
    - dispatched 但 started_at 为空（worker 从未收到的悬挂绑定）→ 释放回 queued 重派；
    - busy_slots 按真实 dispatched/running 收敛。
    """
    result = {"terminalized": [], "released": [], "busy_slots": 0}
    try:
        rows = c.execute(
            "SELECT id, errors FROM agent_tasks WHERE runtime_id=? AND status='cancelled' "
            "AND (completed_at IS NULL OR completed_at='')",
            (runtime_id,)).fetchall()
        for tid, errors in rows:
            note = (f" | reconciled by engine re-add at {now_iso}: cancelled task terminalized")
            c.execute(
                "UPDATE agent_tasks SET completed_at=?, errors=? WHERE id=? "
                "AND (completed_at IS NULL OR completed_at='')",
                (now_iso, _append_error(errors, note), tid))
            if c.rowcount:
                result["terminalized"].append(tid)
    except Exception as e:
        log.warning(f"_reconcile_task_bindings: terminalize failed (runtime={runtime_id}): {e}")

    try:
        # 悬挂释放守卫（QA 审查意见，与 service.py #1071 P3 活性守卫口径对齐）：
        # - worker 已产出消息的任务不释放（task_messages 有记录 = worker 确已收到
        #   并开工，仅 task_start/running 上报在途，释放会引发重复执行）；
        # - 时效下限：悬挂未满宽限窗不释放（手动一键加回在引擎健康、任务处于
        #   「派发→running 上报」间隙时的误释放窗口由 run_token 兜底降为重复执行，
        #   这里从源头收窄）。
        rows = c.execute(
            "SELECT id, created_at FROM agent_tasks WHERE runtime_id=? AND status='dispatched' "
            "AND (started_at IS NULL OR started_at='') "
            "AND NOT EXISTS (SELECT 1 FROM task_messages WHERE task_id=agent_tasks.id)",
            (runtime_id,)).fetchall()
        now_ts = _ts(now_iso)
        for tid, created_at in rows:
            if RECOVERY_RELEASE_GRACE_SECONDS > 0:
                created_ts = _ts(created_at) if created_at else None
                if created_ts is None or now_ts is None \
                        or now_ts - created_ts < RECOVERY_RELEASE_GRACE_SECONDS:
                    continue
            # Issue #3635：回收回 queued 同步刷新 900s 硬窗口计时基线。
            from src.domains.runtime.engine.service import _queued_baseline_set_fragment
            _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
            c.execute(
                "UPDATE agent_tasks SET status='queued', runtime_id=0, "
                "errors=?"
                f"{_qbs_sql} WHERE id=? AND status='dispatched'",
                (_append_error("", f" | released dangling binding by engine re-add at {now_iso}"))
                + _qbs_param + (tid,))
            if c.rowcount:
                result["released"].append(tid)
    except Exception as e:
        log.warning(f"_reconcile_task_bindings: release failed (runtime={runtime_id}): {e}")

    try:
        crow = c.execute(
            "SELECT COUNT(*) FROM agent_tasks WHERE runtime_id=? "
            "AND status IN ('dispatched','running')", (runtime_id,)).fetchone()
        result["busy_slots"] = int((crow[0] if crow else 0) or 0)
        c.execute("UPDATE agent_runtimes SET busy_slots=? WHERE id=?",
                  (result["busy_slots"], runtime_id))
    except Exception as e:
        log.warning(f"_reconcile_task_bindings: busy_slots reconcile failed (runtime={runtime_id}): {e}")
    return result


def _recover_in_tx(c, runtime_id: int, trigger: str, force: bool, now_iso: str = "") -> dict:
    now_iso = now_iso or _now_iso()
    row = c.execute(
        "SELECT name, detached_from_scenes_at, spawn_fail_degraded_at FROM agent_runtimes WHERE id=?",
        (runtime_id,)).fetchone()
    if not row:
        return {"recovered": False, "reason": "runtime_not_found"}
    name, detached, degraded = row
    bindings = _readd_scene_bindings(c, runtime_id, now_iso)
    reconciled = _reconcile_task_bindings(c, runtime_id, now_iso)
    c.execute(
        "UPDATE agent_runtimes SET detached_from_scenes_at='', spawn_fail_degraded_at='', "
        "spawn_fail_since='', spawn_fail_warned_at='' WHERE id=?",
        (runtime_id,))
    detail = {"trigger": trigger, "bindings": bindings,
              "terminalized": reconciled["terminalized"],
              "released": reconciled["released"], "busy_slots": reconciled["busy_slots"]}
    had_work = bool(bindings) or bool(detached) or bool(degraded) or force
    if had_work:
        _audit(c, runtime_id, name, "manual_readd" if trigger == "manual" else "recovered", detail)
        log.info(
            f"Engine recovery ({trigger}): runtime={runtime_id} engine={name} "
            f"bindings={len(bindings)} terminalized={len(reconciled['terminalized'])} "
            f"released={len(reconciled['released'])}")
    return {"recovered": True, "trigger": trigger, "bindings": bindings,
            "terminalized": reconciled["terminalized"],
            "released": reconciled["released"],
            "busy_slots": reconciled["busy_slots"]}


def recover_engine(runtime_id: int, trigger: str = "manual", force: bool = False) -> dict:
    """加回引擎场景绑定 + 任务绑定对账（供一键兜底端点调用，独立事务）。

    Issue #3909：本函数被 **mgmt 进程**（`routes/settings.py` 一键加回）调用，而它读写的
    `agent_runtimes` / `scene_engine_detach_log` / `agent_tasks` / `task_messages` 全归
    **runtime 域**。原实现 `with db_lock: db.cursor()` 直连进程主库，mgmt 进程即恒 1146。
    现在按域取事务（`db_registry.transaction_for("runtime")`：三库 → runtime 独立事务，
    单库/测试拓扑 → 主库 + 进程锁，零回归）。

    基线唯一真实缺陷是 `db.cursor()` 写在 `try` 之外（连接异常直接冒泡成 500）与跨库
    1146；基线异常路径本身返回 dict。本实现保留「显式失败原因」改进：域不可用或异常
    一律返回 `{"recovered": False, "reason": ..., "degraded": True, "bindings": [],
    "terminalized": [], "released": []}`，端点据此给出明确原因而不是无原因 503。
    """
    def _failed(reason: str) -> dict:
        return {"recovered": False, "reason": reason, "degraded": True,
                "bindings": [], "terminalized": [], "released": []}

    try:
        with db_registry.transaction_for("runtime") as c:
            return _recover_in_tx(c, runtime_id, trigger, force)
    except db_registry.DomainUnavailable as e:
        log.warning(
            f"recover_engine: runtime domain unavailable {db_registry.conn_facts('runtime')} "
            f"runtime={runtime_id} trigger={trigger}: {e}")
        return _failed("runtime_domain_unavailable")
    except Exception as e:
        log.warning(
            f"recover_engine failed {db_registry.conn_facts('runtime')} "
            f"runtime={runtime_id} trigger={trigger}: {e}")
        return _failed(f"error: {e}")
