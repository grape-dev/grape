"""云沙箱 provider 容量闸（Issue #4814）。

背景（2026-11-27 现场）：云引擎的**认领准入**只看本引擎 `max_concurrent`（默认 20），
不看 provider 的 `max_sandboxes`；同 provider 下 `max_concurrent=20` / `max_sandboxes=1`
完全脱钩。任务一旦被认领就写死 `runtime_id`，直到执行层
`cloud_worker` 才第一次读 provider 容量 → 满则 `requeue` + `{"_error": "throttled"}`
→ `agent.py` 按失败上报 → 事件表留下 `result='throttled'` 的 failed，而任务本来
可以被池内其它有容量的引擎领走。

本模块把容量判定前移到认领准入：

- ``claim_capacity_block()``：纯判定入口（可注入读取器，单测零 DB）；
  非 cloud 引擎 / 无 provider 锚 / provider 配置缺行 / 计数异常 → **fail-open**
  （`(False, "")`，不抛错）——容量读不到时宁可派出去由执行层兜底，也不卡死整池。
- 活跃计数复用 ``runtime.public.cloud_sandboxes_active_count`` 的**活性三态判据**
  （``state ∈ {creating, running}`` + 任务终态/last_refresh_at TTL），与吊销门禁、
  流控、列表同源，不复制 SQL。僵尸 ``creating`` 行因此不会永久占满 active 计数。
- ``apply_cloud_max_concurrent()`` / ``reconcile_cloud_max_concurrent()``：Issue #4814 B
  ——云引擎 ``max_concurrent`` 由 provider ``max_sandboxes`` 派生（取 ``min``，只向下收敛）。
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable

from src.kernel.config import log

#: claim 拒绝原因（并入 ``_claim_reject_reason`` / ``claim_metrics`` 的固定枚举）
CLAIM_REASON = "sandbox_capacity"

#: 参与容量计数的沙箱状态
ACTIVE_STATES = ("creating", "running")

#: 进程内容量拒绝计数（最近 N 条/窗口），供看板与排障读取；重启即清零（非持久指标，
#: 持久口径看 Prometheus ``grape_claim_rejected_total{reason="sandbox_capacity"}``）。
#: 数值出处（Issue #4888 审查 F2 终裁，2026-12-02）：**仅 env 驱动，无硬默认**——
#: 窗口值尚无 ``grape_claim_rejected_total`` 到达率测量支撑（QA 五源闸门），设默认
#: 即伪造观测口径。env 未设（GRAPE_SANDBOX_REJECT_WINDOW_S）时窗口未配置：裁剪/汇总
#: 侧见 ``window_sec=0``（数据保留在进程内但不按窗口裁），读侧据 0 判「窗口未配置」。
#: 设定值下限 60s（防误配 0/negative 把计数窗口关死）。决策项登记：待
#: ``grape_claim_rejected_total`` 真实到达率与陈旧容忍度测量后再定推荐值。
#: 60s 下限（I3 注）：防误配守卫（挡 0/negative 把窗口配死），不承载观测语义。
_REJECT_WINDOW_ENV = os.environ.get("GRAPE_SANDBOX_REJECT_WINDOW_S", "")
try:
    _REJECT_WINDOW_S = (max(60.0, float(_REJECT_WINDOW_ENV))
                        if str(_REJECT_WINDOW_ENV).strip() else 0.0)
except (TypeError, ValueError):
    # CS3-08（QA 双轨第 9 轮 Suggestion）：坏 env 值（如 "300s"）不得炸模块 import
    # ——本模块被 service/路由链 import，炸了会拖挂整个启动。按「窗口未配置」降级
    # （0.0，env-only 无硬默认的 F2 终裁口径），运维在拒绝日志里可见异常值。
    _REJECT_WINDOW_S = 0.0
_reject_log: dict = {"total": 0, "by_provider": {}, "last_ts": 0.0, "last_detail": ""}
_reject_lock = threading.Lock()


def _as_bool_max(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def provider_id_of(runtime_info: Any) -> str:
    """从 ``agent_runtimes.runtime_info`` 取 provider_id（空/坏 JSON → ""）。

    解析单点在 ``runtime.public.runtime_info_provider_id``（容量快照/在途占位同源）。
    """
    from src.domains.runtime import public as _rt_public
    return _rt_public.runtime_info_provider_id(runtime_info)


def effective_max(max_sandboxes: Any) -> int:
    """provider max_sandboxes 归一：脏值/缺失按 worker 预检同一兜底（不视为恒满）。"""
    from src.domains.runtime.engine.sandbox_setup_retry import precheck_effective_max
    return precheck_effective_max(max_sandboxes)


def provider_max_sandboxes(provider_id: str) -> int:
    """provider 允许的最大沙箱数（mgmt 域 public；缺行返回 0）。"""
    from src.domains.mgmt import public as _mgmt_public
    return _as_bool_max(_mgmt_public.sandbox_provider_max_sandboxes(provider_id))


def provider_active_count(provider_id: str) -> int:
    """provider 下占用容量的沙箱数（台账活性三态 + 在途认领占位，Issue #4814）。

    - 台账活跃：``runtime.public.cloud_sandboxes_active_count`` 的活性三态判据
      （含僵尸 TTL），与吊销门禁/流控/列表同源，不复制 SQL；
    - 在途认领：``runtime.public.cloud_sandbox_inflight_claims`` —— 已认领
      （``agent_tasks.status ∈ {dispatched,running}``）但台账尚无行的占位。
      否则同一 provider 的第二个引擎在「认领→建箱」窗口内仍读到旧 active 并认领，
      后到者被执行层 throttle 判 failed（provider max=1、双云引擎的现场症状）。
    """
    from src.domains.runtime import public as _rt_public
    return _as_bool_max(_rt_public.cloud_sandboxes_capacity_count([provider_id]))


def claim_capacity_block(runtime_id: int, runtime_type: Any, runtime_info: Any,
                         max_reader: Callable[[str], Any] | None = None,
                         active_reader: Callable[[str], Any] | None = None) -> tuple[bool, str]:
    """认领准入容量判定。返回 ``(blocked, detail)``。

    fail-open 全覆盖：任何读取异常、配置缺行、provider 锚缺失都返回 ``(False, "")``，
    绝不抛错（认领路径不允许因容量查询把整池卡死）。
    """
    if str(runtime_type or "").strip().lower() != "cloud":
        return False, ""
    provider_id = provider_id_of(runtime_info)
    if not provider_id:
        # 老引擎行/未上报 provider 锚 → 无容量口径可比，fail-open
        return False, ""
    try:
        raw_max = (max_reader or provider_max_sandboxes)(provider_id)
    except Exception as _e:  # noqa: BLE001 - 容量不可读必须 fail-open
        log.warning(f"claim capacity: read max_sandboxes failed for provider {provider_id}: {_e}")
        return False, ""
    if _as_bool_max(raw_max) <= 0:
        # 配置缺行 / max=0（未配置）→ fail-open，不把「没配置」当「恒满」
        return False, ""
    max_sandboxes = effective_max(raw_max)
    try:
        active = _as_bool_max((active_reader or provider_active_count)(provider_id))
    except Exception as _e:  # noqa: BLE001 - 计数失败必须 fail-open
        log.warning(f"claim capacity: count active sandboxes failed for provider {provider_id}: {_e}")
        return False, ""
    if active < max_sandboxes:
        return False, ""
    return True, f"provider_id={provider_id} active={active}/{max_sandboxes}"


def note_capacity_rejection(provider_id: str, runtime_id: int = 0, detail: str = "") -> None:
    """记一次容量拒绝（进程内滚动计数；供 ``/provider-capacity`` 与排障读取）。

    ``_REJECT_WINDOW_S=0``（env 未设=窗口未配置，QA F2 终裁）时只累计 ``total``
    与 ``last_*``，不做 per-provider 窗口计数（无窗口却报"最近 N 秒"即伪造口径）。
    """
    now = time.time()
    with _reject_lock:
        _reject_log["total"] = int(_reject_log.get("total") or 0) + 1
        _reject_log["last_ts"] = now
        _reject_log["last_detail"] = f"runtime={runtime_id} {detail}".strip()
        if _REJECT_WINDOW_S <= 0:
            return  # 窗口未配置：不落 per-provider 窗口计数
        by_p = _reject_log.setdefault("by_provider", {})
        ent = by_p.get(provider_id) or {"count": 0, "ts": 0.0}
        if now - float(ent.get("ts") or 0.0) > _REJECT_WINDOW_S:
            ent = {"count": 0, "ts": now}
        ent["count"] = int(ent.get("count") or 0) + 1
        ent["ts"] = now
        by_p[provider_id] = ent
        if len(by_p) > 500:  # 防泄漏：超窗口条目剪枝
            for k in [k for k, v in by_p.items()
                      if now - float((v or {}).get("ts") or 0.0) > _REJECT_WINDOW_S]:
                by_p.pop(k, None)


def recent_rejections(provider_id: str = "") -> dict:
    """容量拒绝计数（``provider_id`` 为空返回汇总；窗口见 ``window_sec``）。

    ``window_sec=0`` = 窗口未配置（env ``GRAPE_SANDBOX_REJECT_WINDOW_S`` 未设，
    QA F2 终裁：无到达率测量不设硬默认）→ ``recent``/``by_provider`` 恒 0，读侧
    据 ``window_sec`` 判别「未配置」而非「零拒绝」；``total``/``last_*`` 仍如实
    累计（持久口径看 Prometheus ``grape_claim_rejected_total``）。
    """
    now = time.time()
    with _reject_lock:
        by_p = dict(_reject_log.get("by_provider") or {})
        last_ts = float(_reject_log.get("last_ts") or 0.0)
        total = int(_reject_log.get("total") or 0)
        last_detail = str(_reject_log.get("last_detail") or "")
    if _REJECT_WINDOW_S <= 0:
        out = {"total": total, "window_sec": 0, "last_detail": last_detail,
               "last_ts": last_ts, "by_provider": {}}
        if provider_id:
            out["provider_id"] = provider_id
            out["recent"] = 0
        return out
    # 窗口外没有新的拒绝 → total 归零（重启/静默后不再展示陈旧的累计值）
    _fresh_total = total if now - last_ts <= _REJECT_WINDOW_S else 0
    if provider_id:
        ent = by_p.get(provider_id) or {}
        fresh = now - float(ent.get("ts") or 0.0) <= _REJECT_WINDOW_S
        return {"provider_id": provider_id, "window_sec": _REJECT_WINDOW_S,
                "recent": int(ent.get("count") or 0) if fresh else 0}
    return {"total": _fresh_total, "window_sec": _REJECT_WINDOW_S,
            "last_detail": last_detail,
            "by_provider": {k: int((v or {}).get("count") or 0)
                            for k, v in by_p.items()
                            if now - float((v or {}).get("ts") or 0.0) <= _REJECT_WINDOW_S}}


def reset_rejections() -> None:
    """清空进程内计数（单测隔离用）。"""
    with _reject_lock:
        _reject_log["total"] = 0
        _reject_log["by_provider"] = {}
        _reject_log["last_ts"] = 0.0
        _reject_log["last_detail"] = ""


# ===== B：云引擎 max_concurrent 由 provider max_sandboxes 派生 =====

#: ``agent_runtimes.max_concurrent_source`` 取值：人工设置 vs 系统派生
SOURCE_MANUAL = "manual"
SOURCE_DERIVED = "derived"


def resolve_max_concurrent(provider_id: str, current_max: Any, source: Any = "",
                           base_max: Any = 0,
                           max_reader: Callable[[str], Any] | None = None
                           ) -> tuple[int, str, int] | None:
    """返回应收敛到的 ``(target, target_source, target_base)``；无需改动返回 None。

    来源标记（Issue #4814 Required-2）解决「只向下收敛 + 不记来源」的永久锁死：
    provider ``max_sandboxes`` 从 1 调回 5 后，被改写成 1 的引擎无法区分
    「用户配的 1」与「容量闸改的 1」。现在：

    - ``manual``：人工（``PUT /runtimes/{id}/max-concurrent``）显式设置 → **永不自动改写**；
    - ``derived``：由 provider 派生过，值取 ``min(base, provider_max)``——provider 扩容时
      按派生前基线 ``base`` 回弹（1 → 5），不会被锁在最低水位；
    - ``''``（历史行）：视为人工值，只有首次派生时把当前值记为 ``base`` 并标 ``derived``，
      首个派生窗口仍是 ``min(现值, provider_max)``（不放大既有配置）。

    provider 配置缺行 / ``max<=0`` / 读取异常 → None（不改动，fail-open）。
    """
    try:
        raw_max = _as_bool_max((max_reader or provider_max_sandboxes)(provider_id))
    except Exception as _e:  # noqa: BLE001 - 派生失败不改动
        log.warning(f"claim capacity: derive max_concurrent failed for provider {provider_id}: {_e}")
        return None
    if raw_max <= 0:
        return None
    provider_max = effective_max(raw_max)
    cur = _as_bool_max(current_max)
    base = _as_bool_max(base_max)
    src = str(source or "").strip().lower()

    # 数值出处（Issue #4888 审查 F2 终裁，2026-12-02）：原硬上限 100 无出处——
    # provider 配置 max_sandboxes>100 时派生并发被静默截断，容量闸与 provider 配置
    # 分叉。改为**以 provider 配置为唯一上限**：派生值永不超过本 provider 的
    # max_sandboxes（这正是容量语义），不再额外叠加无出处的全局帽子；下限 1
    # 保留（0 并发=禁用语义走 provider 配置 disabled，不在派生层伪造）。
    def _clamp(v: int) -> int:
        return max(1, min(provider_max, int(v)))

    if src == SOURCE_MANUAL:
        return None
    if src == SOURCE_DERIVED:
        # 回弹口径：base 是用户基线，provider 容量在其下波动时按 min(base, provider_max)
        _base = base if base > 0 else max(cur, provider_max)
        target = _clamp(min(_base, provider_max))
        if cur == target and base == _base:
            return None
        return target, SOURCE_DERIVED, _base
    # 历史行（未标记来源）：按「现值即基线」首次派生，永不放大既有配置
    _base = cur if cur > 0 else provider_max
    target = _clamp(min(_base, provider_max))
    if cur == target:
        return None
    return target, SOURCE_DERIVED, _base


def derived_max_concurrent(provider_id: str, current_max: Any,
                           max_reader: Callable[[str], Any] | None = None) -> int | None:
    """返回该云引擎应收敛到的 ``max_concurrent``；无需调整返回 None。

    兼容入口（不读来源列）：等价 ``resolve_max_concurrent(...)[0]``，口径
    ``min(现值, max_sandboxes)``——只向下收敛。带来源/基线回弹的判定见
    ``resolve_max_concurrent``。
    """
    res = resolve_max_concurrent(provider_id, current_max, max_reader=max_reader)
    return None if res is None else int(res[0])


def _max_concurrent_columns(cursor) -> tuple[bool, bool]:
    """探测 ``max_concurrent_source`` / ``max_concurrent_base`` 两列是否已补齐。

    迁移未执行（老库）时派生逻辑降级为旧的「只向下收敛」语义且**不写来源列**，
    避免 UPDATE 撞 1054 Unknown column 拖挂注册主链路。
    """
    try:
        from src.kernel.ddl_safety import table_columns
        cols = set(table_columns(cursor, "agent_runtimes") or [])
    except Exception:  # noqa: BLE001 - 探列失败按「无列」处理（降级老语义）
        return False, False
    return ("max_concurrent_source" in cols), ("max_concurrent_base" in cols)


def apply_cloud_max_concurrent(cursor, runtime_id: int, runtime_type: Any, runtime_info: Any,
                               max_reader: Callable[[str], Any] | None = None) -> int | None:
    """注册路径收敛：云引擎行 ``max_concurrent`` → 派生值。返回新值（未调整返回 None）。"""
    if str(runtime_type or "").strip().lower() != "cloud":
        return None
    provider_id = provider_id_of(runtime_info)
    if not provider_id:
        return None
    has_source, has_base = _max_concurrent_columns(cursor)
    sql = "SELECT COALESCE(max_concurrent,0)"
    if has_source:
        sql += ", COALESCE(max_concurrent_source,'')"
    if has_base:
        sql += ", COALESCE(max_concurrent_base,0)"
    sql += " FROM agent_runtimes WHERE id=?"
    try:
        row = cursor.execute(sql, (runtime_id,)).fetchone()
    except Exception:
        return None
    cur = (row[0] if row else 0) or 0
    source = row[1] if (row and has_source) else ""
    base = row[2] if (row and has_base) else 0
    if not has_source:
        # 老库未补列：沿用旧语义（只向下收敛，不写来源）
        target = derived_max_concurrent(provider_id, cur, max_reader=max_reader)
        if target is None:
            return None
        try:
            cursor.execute("UPDATE agent_runtimes SET max_concurrent=? WHERE id=?",
                           (target, runtime_id))
        except Exception as _e:  # noqa: BLE001
            log.warning(f"claim capacity: apply max_concurrent failed for runtime {runtime_id}: {_e}")
            return None
        log.info(f"claim capacity: runtime {runtime_id} max_concurrent {cur} -> {target} "
                 f"(provider {provider_id} max_sandboxes；来源列未迁移，按 legacy 收敛)")
        return target
    res = resolve_max_concurrent(provider_id, cur, source=source, base_max=base,
                                 max_reader=max_reader)
    if res is None:
        return None
    target, target_source, target_base = res
    try:
        if has_base:
            cursor.execute(
                "UPDATE agent_runtimes SET max_concurrent=?, max_concurrent_source=?, "
                "max_concurrent_base=? WHERE id=?", (target, target_source, target_base, runtime_id))
        else:
            cursor.execute(
                "UPDATE agent_runtimes SET max_concurrent=?, max_concurrent_source=? WHERE id=?",
                (target, target_source, runtime_id))
    except Exception as _e:  # noqa: BLE001 - 收敛失败不影响注册主链路
        log.warning(f"claim capacity: apply max_concurrent failed for runtime {runtime_id}: {_e}")
        return None
    log.info(f"claim capacity: runtime {runtime_id} max_concurrent {cur} -> {target} "
             f"(source={target_source}, base={target_base}, provider {provider_id} max_sandboxes)")
    return target


_RECONCILE_INTERVAL_S = 600.0
_last_reconcile_ts = 0.0


def reconcile_cloud_max_concurrent(force: bool = False,
                                   max_reader: Callable[[str], Any] | None = None) -> dict:
    """存量校正（B 的启动期/周期校验）：扫 ``runtime_type='cloud'`` 行收敛 max_concurrent。

    由探活循环每 10 分钟触发一次（``SANDBOX_CAPACITY_RECONCILE_S`` 可调），
    进程启动后第一轮必跑（= 启动期校验）。返回 ``{"scanned": N, "updated": M}``。
    """
    global _last_reconcile_ts
    now = time.time()
    try:
        interval = float(os.environ.get("SANDBOX_CAPACITY_RECONCILE_S", "") or _RECONCILE_INTERVAL_S)
    except (TypeError, ValueError):
        interval = _RECONCILE_INTERVAL_S
    if not force and (_last_reconcile_ts + max(60.0, interval)) > now:
        return {"scanned": 0, "updated": 0, "skipped": True}
    _last_reconcile_ts = now
    updated = 0
    scanned = 0
    # CS7-02（QA 双轨第 9 轮 Required）：原实现由调用方 `with db_lock:` 包住整个
    # reconcile——批量扫描 + 逐行收敛（含 mgmt 域 provider 配置跨域读 + UPDATE）
    # 全在进程锁内，mgmt 慢即长期持锁拖住 claim/complete 热路径。改为：批量扫描与
    # 逐行读写各走 cursor_for("runtime") 短临界区；provider 配置在**锁外**按
    # provider 读一次缓存（同 provider 多引擎只读一次），apply 的 max_reader 只做
    # 缓存命中，短临界区内无跨域 IO。写回逐行 write=True 即时提交，不再整轮后补 commit。
    from src.kernel.db_registry import cursor_for as _cursor_for
    try:
        with _cursor_for("runtime") as _c:
            rows = _c.execute(
                "SELECT id, runtime_type, runtime_info FROM agent_runtimes "
                "WHERE runtime_type='cloud'").fetchall()
    except Exception as _e:  # noqa: BLE001 - 老库缺列/查询失败 → 跳过本轮
        log.warning(f"claim capacity: reconcile scan failed: {_e}")
        return {"scanned": 0, "updated": 0, "error": str(_e)[:200]}
    provider_max_cache: dict = {}
    for rid, rtype, rinfo in rows or []:
        scanned += 1
        provider_id = provider_id_of(rinfo)
        if not provider_id:
            continue  # 老引擎行/无 provider 锚 → 无容量口径（apply 同判，跳过）
        if provider_id not in provider_max_cache:
            try:
                provider_max_cache[provider_id] = _as_bool_max(
                    (max_reader or provider_max_sandboxes)(provider_id))
            except Exception as _e:  # noqa: BLE001 - 配置读失败 → 本轮跳过该 provider
                log.warning(f"claim capacity: reconcile read max_sandboxes failed "
                            f"for provider {provider_id}: {_e}")
                provider_max_cache[provider_id] = None
        _cached_max = provider_max_cache[provider_id]
        if _cached_max is None:
            continue
        try:
            with _cursor_for("runtime", write=True) as _c:
                if apply_cloud_max_concurrent(
                        _c, rid, rtype, rinfo,
                        max_reader=lambda _pid, _v=_cached_max: _v) is not None:
                    updated += 1
        except Exception as _e:  # noqa: BLE001 - 单行失败不阻塞整轮
            log.warning(f"claim capacity: reconcile row {rid} failed: {_e}")
    return {"scanned": scanned, "updated": updated}
