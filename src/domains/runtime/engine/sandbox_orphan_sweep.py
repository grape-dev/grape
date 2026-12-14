"""Issue #4809：云沙箱双向对账 sweeper（台账 ↔ 任务状态）。

由 ``cleanup.sweep_tasks_loop`` 每轮调用（15min 周期，兜底层）。修复两类孤儿：

A. **任务状态错位（task_state_desync）**
   沙箱台账已进入**异常**终态（killed / lost——沙箱确实死了但任务还在跑的真实信号），
   对应 ``agent_tasks`` 仍停在 dispatched/running —— 典型是 worker 已 ``kill``
   并上报 ``killed`` 但最终 ``fail/complete`` 回报丢失（silent timeout 现场）。sweeper
   收敛任务为 failed。``queued``（#4888 回队、runtime_id=0 待重新认领）不在判据内，
   决策层与写入层的状态集合都取 ``DESYNC_TASK_STATES``，避免把等重新调度的任务误收敛。

   仅 ``killed`` / ``lost`` 触发（``ABNORMAL_TERMINAL_SANDBOX_STATES``）：``stale`` 是
   「被同 task 新沙箱取代」的正常态，``kill_failed`` 只是杀箱待重试——按它们触发 desync
   会把重试后真实在跑的任务误杀（#4371 反向误判）。且同 task 存在更新 live 沙箱行时
   一律豁免（新箱在跑 = 任务活着）。

B. **孤儿沙箱（orphan_sandbox_running）**
   台账仍 live（creating/running），但任务**已终态或不存在**，且 ``last_refresh_at``
   超过窗口（双条件，见 ``kernel.sandbox_orphan.sandbox_orphan_reason``）→ 杀平台箱
   （幂等，失败下轮重试）+ 台账置非 live（归还 provider 槽位）。

``kill_failed`` 行每轮重试杀箱；仍失败计入 ``sandbox_slot_leaked``（不静默放手）。

真实在跑任务（task 非终态）在 B 中**直接豁免**（对齐 Issue #4371 反向误判风险）——等 task
侧 sweeper 先收敛状态，下一轮再按状态错位回收。

执行分段，远程调用只在锁外：

1. **读 + 决策**（只读游标）；
2. **杀箱**（``kill_fn``，无游标、无 db_lock —— 平台 HTTP 时长不进入持锁窗口）：每个待杀
   箱在 kill 前单独回读 ``state`` / ``last_refresh_at``，与决策快照不一致即放弃该箱——
   决策与本次 kill 之间 worker 可能已续租，刚续租的活箱被 kill 会销毁正在执行的任务环境
   （CS7-10）。逐箱复核而非批量预筛：批量结论会被前面箱的远程 kill 耗时拖旧；
3. **写入**（任务收敛 / 事件收敛 / 台账状态，单游标短事务，无远程调用）。续租放弃是
   **整项**跳过：同一决策项的任务/事件收敛与台账写共用复核结论，不能只门控台账写，
   否则已续租（worker 存活）的任务仍按过期快照被判 ``failed``（F1）。

持锁上限：任一次持锁的时长只随该段执行的 SQL 次数增长，不随远程杀箱耗时增长。非独立
DSN 部署（``SWEEPER_LOCK_MODE`` 默认 ``legacy``）下读段按查询逐次取 ``db_lock``、写段
单游标短事务、杀箱段不持 ``db_lock``（逐箱走 mgmt 连接），读段与杀箱段之间完全让出。

审计：任务收敛 / 台账回收 / 槽位泄漏都是系统自动写操作，与人工终态操作同口径在提交后
best-effort 落 ``mgmt.public.log_audit``（C3）；审计不可用只告警，不回滚已落库的对账。

段级失败（读、任务读、复核、写）计入返回值 ``failed`` 并单独计指标——对账自身失效必须
与「本轮无孤儿」可区分，否则兜底静默失效无人可见（CS3-02）。

设计约束：
- 同步函数（含 pymysql / 平台 SDK 调用），由调用方 ``to_thread`` 执行；
- 注入 ``cursor_factory`` / ``commit`` / ``kill_fn``，便于行为级单测与跨进程复用；
- 不跨库 JOIN（runtime 域单表查询）。
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.sandbox_orphan import (
    DESYNC_TASK_STATES,
    orphan_window_s,
    sandbox_orphan_reason,
    stale_running_orphan_reason,
    terminal_lookback_s,
)
from src.kernel.sandbox_states import (
    ABNORMAL_TERMINAL_SANDBOX_STATES,
    ACTIONABLE_TERMINAL_SANDBOX_STATES,
    KILL_RETRY_SANDBOX_STATES,
    LIVE_SANDBOX_STATES,
    RECLAIMABLE_SANDBOX_STATES,
)

_SANDBOX_COLUMNS = ("id", "sandbox_id", "task_id", "state",
                    "last_refresh_at", "provider_id", "created_at")
_TASK_COLUMNS = ("id", "status", "event_seq", "runtime_id")

_DESYNC_TXT = ("中断：沙箱已进入终态但任务未收敛（终态回报丢失，对账 sweeper 兜底回收）")
_IDLE_ORPHAN_TXT = ("中断：沙箱停止续租且任务长时间无执行消息（worker 失联/静默超时，"
                    "对账 sweeper 兜底回收）")

# 扫描行数上限：env ``CLOUD_SANDBOX_ORPHAN_MAX_ROWS`` 覆盖（默认 5000）。
# 上限约束的是单轮 SQL 规模，不是「能看到多少历史」：live 与终态分两条查询，
# 任一条都不会被另一类的历史行挤出窗口（终态行无删除路径、随任务量单调累积）。
# <undecided: 需要台账行增速与单轮扫描耗时实测来定标>（INSUFFICIENT DATA TO VERIFY，
# 登记于 docs/issue-4809/plan.md 待决策清单）。
_DEFAULT_MAX_ROWS = 5000

_LIVE_STATES = tuple(sorted(LIVE_SANDBOX_STATES))
_ACTIONABLE_TERMINAL_STATES = tuple(sorted(ACTIONABLE_TERMINAL_SANDBOX_STATES))

# 审计事件名（须与 ``mgmt.auth.audit.EVENT_TYPES`` 白名单一致：未登记的类型 log_audit
# 直接 return，审计会静默为零）。
AUDIT_TASK_DESYNC_CONVERGED = "task_state_desync_converged"
AUDIT_SANDBOX_ORPHAN_RECLAIMED = "sandbox_orphan_reclaimed"
AUDIT_SANDBOX_SLOT_LEAKED = "sandbox_slot_leaked"


def _iso_now(now: str = "") -> str:
    return now or datetime.now(timezone.utc).isoformat()


def _cutoff_iso(now_iso: str, lookback_s: int) -> str:
    """终态扫描的时间下界 ISO 串（``now_iso`` 解析失败按当前时间）。"""
    try:
        dt = datetime.fromisoformat(str(now_iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt - timedelta(seconds=max(1, int(lookback_s)))).isoformat()


def _max_rows() -> int:
    try:
        return max(1, int(os.environ.get("CLOUD_SANDBOX_ORPHAN_MAX_ROWS",
                                         str(_DEFAULT_MAX_ROWS))))
    except (TypeError, ValueError):
        return _DEFAULT_MAX_ROWS


def _placeholders(n: int) -> str:
    return ",".join(["?"] * int(n))


def _default_kill_fn(row: dict) -> bool:
    """best-effort 杀平台箱：按 provider_id 取解密配置 → normalize → build_provider → kill。

    必须复用 ``adapter.normalize_db_config`` 把原始 DB 形状（``endpoint`` + 嵌套
    ``extra_config``）规范化为 Provider 期望的 runtime config（``api_url`` + 展平字段），
    再经 ``build_provider`` 构造并**按其 kill_sandbox 返回值**判定（与
    ``cloud_worker._platform_kill`` 同口径）；不能直接调 ``adapter.kill_sandbox``——
    CubeSandboxAdapter.kill_sandbox 忽略 Provider 返回值恒 True，会把「平台箱仍存活」
    误记账为 killed（假回收、槽位继续被占、``slot_leaked`` 不增）。

    失败/配置缺失一律返回 False（上层计入 sandbox_slot_leaked 并下轮重试）。
    """
    provider_id = str(row.get("provider_id") or "")
    sandbox_id = str(row.get("sandbox_id") or "")
    if not provider_id or not sandbox_id:
        return False
    try:
        from src.domains.mgmt import public as _mg
        raw = _mg.sandbox_provider_kill_config(provider_id)
        if not raw:
            return False
        from src.domains.runtime.agents.sandbox.backends import get_adapter
        adapter = get_adapter(raw.get("platform") or "")
        if adapter is None:
            return False
        _db_row = {
            "platform": raw.get("platform", ""),
            "endpoint": raw.get("endpoint", ""),
            "api_key": raw.get("api_key", ""),
            "provider_id": raw.get("provider_id", provider_id),
            "extra_config": raw.get("extra_config") or {},
        }
        # 容量只沿用 provider 自己的配置；缺失时交给 adapter 默认，不在杀箱路径伪造。
        if raw.get("max_sandboxes") is not None:
            _db_row["max_sandboxes"] = raw["max_sandboxes"]
        cfg = adapter.normalize_db_config(_db_row)
        provider = adapter.build_provider(audit=None, credential=None, seccomp=None,
                                          alert_engine=None, config=dict(cfg))
        ok = bool(provider.kill_sandbox(sandbox_id))
        if not ok:
            log.warning(f"orphan sweep: kill sandbox {sandbox_id} returned failure")
        return ok
    except Exception as _e:  # noqa: BLE001 - 平台不可达不阻断 sweeper
        log.warning(f"orphan sweep: kill sandbox {sandbox_id} failed: {_e}")
        return False


def _fetch_rows(cursor_factory, sql: str, params=()) -> list[tuple]:
    with cursor_factory() as c:
        c.execute(sql, params)
        return list(c.fetchall() or [])


def _collect_rows(cursor_factory, max_rows: int, now_iso: str,
                  lookback_s: int) -> list[dict]:
    """两类行分开查：live 态全量（行数受并发箱数约束），终态按时间下界 + 上限。

    live 态按 ``created_at`` 升序——最老的 open 孤儿正是兜底要回收的对象，升序保证它
    永远不会被后来的行挤出窗口；终态按 ``last_refresh_at`` 降序——进入终态越近的行
    越可能对应仍非终态的任务，最新行优先入窗。
    """
    raw: list[tuple] = []
    raw.extend(_fetch_rows(
        cursor_factory,
        "SELECT id, sandbox_id, task_id, state, last_refresh_at, provider_id, created_at "
        "FROM grape_t_cloud_sandboxes "
        "WHERE task_id IS NOT NULL AND task_id <> '' "
        f"AND state IN ({_placeholders(len(_LIVE_STATES))}) "
        "ORDER BY created_at ASC LIMIT " + str(int(max_rows)),
        _LIVE_STATES))
    raw.extend(_fetch_rows(
        cursor_factory,
        "SELECT id, sandbox_id, task_id, state, last_refresh_at, provider_id, created_at "
        "FROM grape_t_cloud_sandboxes "
        "WHERE task_id IS NOT NULL AND task_id <> '' "
        f"AND state IN ({_placeholders(len(_ACTIONABLE_TERMINAL_STATES))}) "
        "AND COALESCE(last_refresh_at, '') >= ? "
        "ORDER BY last_refresh_at DESC LIMIT " + str(int(max_rows)),
        _ACTIONABLE_TERMINAL_STATES + (_cutoff_iso(now_iso, lookback_s),)))
    # 两条查询状态不相交、各自按 id 唯一，但台账 id 可能因两轮重叠出现同 id 两次时
    # 只保留首次（同轮内同一行不重复动作）。
    seen: set = set()
    out: list[dict] = []
    for r in raw:
        rec = dict(zip(_SANDBOX_COLUMNS, r))
        key = rec.get("id")
        if key in seen:
            continue
        seen.add(key)
        out.append(rec)
    return out


def _decide(rows: list[dict], tasks: dict, now_iso: str, window_s: int) -> list[dict]:
    """只读决策：返回 ``[{"kind","row","task_status","reason"}]``（不改任何状态）。"""
    # 同 task 存在 live（creating/running）沙箱行 = 新箱在跑、任务活着 → desync 一律
    # 豁免（旧异常终态行只是被取代的历史残留；新箱行由下方 B 判据独立评估）。
    live_box_tasks = {str(r.get("task_id") or "") for r in rows
                      if str(r.get("state") or "").strip().lower() in LIVE_SANDBOX_STATES
                      and r.get("task_id")}

    plan: list[dict] = []
    for r in rows:
        tid = str(r.get("task_id") or "")
        state = str(r.get("state") or "").strip().lower()
        tstatus = tasks.get(tid, {}).get("status", "")
        if state in ABNORMAL_TERMINAL_SANDBOX_STATES:
            # A. 沙箱「异常」终态（killed/lost——沙箱确实死了）但任务仍 dispatched/running
            #    → 状态错位。queued 是回队等待重新认领（runtime_id=0），旧沙箱行与它并存
            #    正常，不触发 desync（否则等重新调度的任务被误杀）。
            #    stale 是被新箱取代的正常态、kill_failed 只是杀箱待重试，均不触发 desync
            #    （误杀重试后真实在跑的任务，#4371 反向误判）；同 task 有新 live 箱也豁免。
            if (tid and tstatus in DESYNC_TASK_STATES
                    and tid not in live_box_tasks):
                plan.append({"kind": "desync", "row": r, "task_status": tstatus,
                             "reason": "sandbox_terminal_task_nonterminal"})
            continue
        if state in KILL_RETRY_SANDBOX_STATES:
            # 沙箱终态但 kill 未成功 → 下轮重试杀箱（槽位仍是泄漏证据）
            if str(r.get("sandbox_id") or ""):
                plan.append({"kind": "kill_retry", "row": r, "task_status": tstatus,
                             "reason": "kill_failed"})
            continue
        if state in LIVE_SANDBOX_STATES:
            reason = sandbox_orphan_reason(
                state=state, task_status=tstatus,
                last_refresh_at=r.get("last_refresh_at"), now_iso=now_iso,
                window_s=window_s)
            if reason:
                plan.append({"kind": "orphan", "row": r, "task_status": tstatus,
                             "reason": reason})
                continue
            # 任务仍 running 但 worker 已死（silent timeout 卡死现场）：沙箱与任务消息
            # 双双超窗才判死（#4371：真实在跑任务会持续续租 + 写消息，不会命中）。
            idle_reason = stale_running_orphan_reason(
                task_status=tstatus,
                last_refresh_at=r.get("last_refresh_at"),
                last_activity_at=tasks.get(tid, {}).get("last_activity_at", ""),
                now_iso=now_iso, window_s=window_s)
            if idle_reason:
                plan.append({"kind": "orphan_task", "row": r, "task_status": tstatus,
                             "reason": idle_reason})
    return plan


def _still_current(row: dict, cursor_factory) -> bool:
    """读回台账当前 ``state`` / ``last_refresh_at``，与决策快照是否一致。

    单行查询放在每个待杀箱的 kill 之前：批量复核的结论会在后续逐箱远程 kill 期间过期
    （排在后面的箱，「复核→杀箱」间隔 = 前面所有箱的 kill 耗时），刚续租的活箱仍会被
    销毁（CS7-10）。台账行已不存在（归档/删除）同样按快照过期处理。
    """
    raw = _fetch_rows(cursor_factory,
                      "SELECT state, last_refresh_at FROM grape_t_cloud_sandboxes "
                      "WHERE id=?", (row.get("id"),))
    if not raw:
        return False
    latest = (str(raw[0][0] or "").strip().lower(), str(raw[0][1] or ""))
    snapshot = (str(row.get("state") or "").strip().lower(),
                str(row.get("last_refresh_at") or ""))
    return latest == snapshot


def _kill_plan(plan: list[dict], kill_fn,
               cursor_factory) -> tuple[dict[int, bool | None], int, int]:
    """锁外杀箱：返回 ``({plan 下标: 是否真的销毁}, 复核放弃数, 复核读失败数)``。

    desync 不杀箱（任务收敛即可）。每箱 kill 前重读台账快照，已续租/已推进的行放弃
    本轮动作，记 ``None``（写段据此跳过整项的收敛与台账写，不计假回收）。

    复核读取失败只让**该箱**本轮不动（拿不到最新租约就不动手，宁可本轮漏收也不误杀），
    不中止整段：此前已杀成功的箱结果仍需进入写段落账，否则已销毁箱的台账停在 running，
    下一轮对已销毁箱重复杀箱会伪报 ``kill_failed`` + ``slot_leaked``（F2）。
    """
    out: dict[int, bool | None] = {}
    skipped = 0
    recheck_failures = 0
    for idx, item in enumerate(plan):
        if item["kind"] == "desync":
            continue
        row = item["row"]
        if not str(row.get("sandbox_id") or ""):
            out[idx] = False
            continue
        try:
            current = _still_current(row, cursor_factory)
        except Exception as _re:  # noqa: BLE001 - 单箱复核失败不中止整段
            log.warning(f"orphan sweep: recheck {row.get('sandbox_id')} failed: {_re}")
            out[idx] = None
            recheck_failures += 1
            continue
        if not current:
            out[idx] = None
            skipped += 1
            continue
        try:
            out[idx] = bool(kill_fn(row))
        except Exception as _ke:  # noqa: BLE001
            log.warning(f"orphan sweep: kill_fn raised for {row.get('sandbox_id')}: {_ke}")
            out[idx] = False
    return out, skipped, recheck_failures


def _write_audits(entries: list[tuple[str, dict]]) -> None:
    """提交后 best-effort 写审计行（C3）：系统自动收敛/回收与人工终态操作同口径可追溯。

    审计链不可用只告警——对账已经落库，为审计失败回滚会让僵尸箱继续占槽。
    """
    for event, detail in entries:
        try:
            from src.domains.mgmt import public as _mgmt
            _mgmt.log_audit(event, user_id="0", operator_id="0", detail=detail)
        except Exception as _e:  # noqa: BLE001 - 审计不得阻断对账
            log.warning(f"orphan sweep: audit {event} failed: {_e}")


def sweep_sandbox_orphans_once(*, cursor_factory, commit, kill_fn=None,
                               window_s: int | None = None, now: str = "",
                               max_rows: int | None = None,
                               lookback_s: int | None = None) -> dict:
    """执行一轮双向对账。

    返回 ``task_desync`` / ``orphan_sandbox`` / ``slot_leaked``（落库成功的动作计数）、
    ``renewed_skipped``（杀箱前复核发现已续租/已推进而放弃的行）、``failed``（段级失败次数，
    键为 ``sandbox_read`` / ``task_read`` / ``recheck`` / ``write``：非空即本轮对账未完整执行）。
    """
    from src.kernel import sandbox_orphan_metrics as _metrics

    stats = {"task_desync": 0, "orphan_sandbox": 0, "slot_leaked": 0,
             "renewed_skipped": 0, "failed": {}}
    rows: list[dict] = []
    plan: list[dict] = []
    kills: dict[int, bool] = {}
    audits: list[tuple[str, dict]] = []
    now_iso = _iso_now(now)
    _window = orphan_window_s() if window_s is None else int(window_s)
    _lookback = terminal_lookback_s() if lookback_s is None else int(lookback_s)
    if max_rows is None:
        max_rows = _max_rows()
    if kill_fn is None:
        kill_fn = _default_kill_fn

    def _finish() -> dict:
        # 轮次结果必落一行：连续失效与「本轮无孤儿」在返回值与日志上都可分（CS3-02）。
        log.info(f"orphan sweep: round rows={len(rows)} planned={len(plan)} "
                 f"killed={sum(1 for _v in kills.values() if _v)} "
                 f"renewed_skipped={stats['renewed_skipped']} "
                 f"failed={stats['failed'] or '-'} stats={stats}")
        return stats

    def _fail(segment: str, err) -> dict:
        stats["failed"][segment] = stats["failed"].get(segment, 0) + 1
        _metrics.record_sweep_failure(segment)
        log.warning(f"orphan sweep: {segment} segment failed: {err}")
        return _finish()

    # ── 段 1：读台账 + 任务/消息（只读） ───────────────────────────────
    try:
        rows = _collect_rows(cursor_factory, max_rows, now_iso, _lookback)
    except Exception as _e:  # noqa: BLE001 - 表缺失/读失败不阻断任务 sweeper 其它逻辑
        return _fail("sandbox_read", _e)
    if not rows:
        return _finish()

    task_ids = sorted({str(r.get("task_id") or "") for r in rows if r.get("task_id")})
    tasks: dict[str, dict] = {}
    if task_ids:
        ph = _placeholders(len(task_ids))
        try:
            traw = _fetch_rows(cursor_factory,
                               f"SELECT id, status, event_seq, runtime_id FROM agent_tasks "
                               f"WHERE id IN ({ph})", tuple(task_ids))
            tasks = {str(t[0]): {"status": str(t[1] or ""), "event_seq": t[2],
                                 "runtime_id": t[3] or 0,
                                 "last_activity_at": ""}
                     for t in traw}
            # 任务最近一次执行消息时间（判断 worker 是否还在产出——#4371 反误杀证据）
            mraw = _fetch_rows(cursor_factory,
                               f"SELECT task_id, MAX(created_at) FROM task_messages "
                               f"WHERE task_id IN ({ph}) GROUP BY task_id", tuple(task_ids))
            for _tid, _last in mraw:
                if str(_tid) in tasks:
                    tasks[str(_tid)]["last_activity_at"] = str(_last or "")
        except Exception as _e:  # noqa: BLE001
            return _fail("task_read", _e)

    plan = _decide(rows, tasks, now_iso, _window)
    if not plan:
        return _finish()

    # ── 段 2：杀箱（逐箱先复核续租，再远程 kill；无游标、不持 db_lock） ──
    try:
        kills, stats["renewed_skipped"], _recheck_failures = _kill_plan(
            plan, kill_fn, cursor_factory)
    except Exception as _e:  # noqa: BLE001 - 段级异常兜底，逐箱复核失败已在段内吸收
        return _fail("recheck", _e)
    if _recheck_failures:
        # 逐箱复核读失败：该箱不动，但已杀箱结果照常进入写段；失败仍需可见（CS3-02）。
        stats["failed"]["recheck"] = stats["failed"].get("recheck", 0) + _recheck_failures
        for _ in range(_recheck_failures):
            _metrics.record_sweep_failure("recheck")

    # ── 段 3：写入（单游标短事务，无远程调用） ─────────────────────────
    _reclaim_states = tuple(sorted(RECLAIMABLE_SANDBOX_STATES))
    _ph_state = _placeholders(len(_reclaim_states))
    try:
        with cursor_factory() as c:
            for idx, item in enumerate(plan):
                kind = item["kind"]
                row = item["row"]
                reason = item["reason"]
                _ok = kills.get(idx)
                if kind == "orphan_task" and _ok is None:
                    # 逐箱复核发现已续租/状态推进：worker 仍存活，任务收敛的前提（沙箱与
                    # 消息双双超窗）已不成立。整项跳过任务/事件收敛与台账写，否则按过期
                    # 快照把活任务判 failed（F1）。desync 无杀箱（kills 无此项），不门控。
                    continue
                if kind in ("desync", "orphan_task"):
                    tid = str(row.get("task_id") or "")
                    _txt = _DESYNC_TXT if kind == "desync" else _IDLE_ORPHAN_TXT
                    # 写入层与决策层同一状态集合（DESYNC_TASK_STATES）：读快照后任务若已被
                    # #4888 回队成 queued，这里命中 0 行，不把等重新调度的任务改写成 failed。
                    _ph_task = _placeholders(len(DESYNC_TASK_STATES))
                    c.execute(
                        "UPDATE agent_tasks SET status='failed', exit_code=-1, "
                        "completed_at=?, errors=?, result_text=? WHERE id=? "
                        f"AND status IN ({_ph_task})",
                        (now_iso, _txt, _txt, tid) + tuple(sorted(DESYNC_TASK_STATES)))
                    # 只有真的命中非终态行才算一次收敛（避免并发完成时假 desync 指标，I1）。
                    _changed = int(getattr(c, "rowcount", 0) or 0)
                    if _changed > 0:
                        # 事件收敛与任务收敛同一命中门控：任务命中 0 行（读快照后被 #4888
                        # 回队成 queued）时任务未被改写，事件也不得单侧置 failed，否则
                        # 任务/事件再次分叉，下游按事件终态把重派任务当已失败。
                        ev = tasks.get(tid, {}).get("event_seq")
                        if ev:
                            try:
                                c.execute(
                                    "UPDATE events SET status='failed', exit_code=-1, "
                                    "completed_at=?, result=? WHERE seq=? "
                                    "AND status IN ('pending','running')",
                                    (now_iso, _txt, ev))
                            except Exception as _ee:  # noqa: BLE001 - 事件表不影响任务收敛
                                log.warning(f"orphan sweep: event {ev} converge failed: {_ee}")
                        stats["task_desync"] += 1
                        _metrics.record_task_state_desync(reason)
                        audits.append((AUDIT_TASK_DESYNC_CONVERGED, {
                            "source": "sandbox_orphan_sweep",
                            "task_id": tid,
                            "event_seq": ev or 0,
                            "sandbox_row_id": row.get("id"),
                            "sandbox_id": str(row.get("sandbox_id") or ""),
                            "reason": reason,
                            "from": str(item["task_status"] or ""),
                            "to": "failed",
                        }))
                        # 收敛写必须归还任务占用的引擎槽与半开会话，否则引擎离线期间
                        # busy_slots/会话占位保持僵尸值（CS4-21；与 cleanup 同口径）。
                        rid = int(tasks.get(tid, {}).get("runtime_id") or 0)
                        if rid:
                            try:
                                from src.domains.runtime.engine.service import release_busy_slot
                                release_busy_slot(rid, cursor=c)
                            except Exception as _le:  # noqa: BLE001
                                log.warning(f"orphan sweep: release busy slot {tid} failed: {_le}")
                            try:
                                from src.domains.runtime.engine.session_guard import note_claim_outcome
                                note_claim_outcome(c, rid, "failed")
                            except Exception as _se:  # noqa: BLE001
                                log.warning(f"orphan sweep: note claim outcome {tid} failed: {_se}")
                    if kind == "desync":
                        continue
                    # orphan_task 继续走下方台账写（事件/任务与沙箱都要回收）

                if _ok is None:
                    # orphan / kill_retry 的单箱复核发现续租/状态推进：放弃本轮台账写。
                    continue

                _state_args = _reclaim_states
                _detail_base = {
                    "source": "sandbox_orphan_sweep",
                    "sandbox_row_id": row.get("id"),
                    "sandbox_id": str(row.get("sandbox_id") or ""),
                    "task_id": str(row.get("task_id") or ""),
                    "reason": reason,
                    "from": str(row.get("state") or ""),
                }
                if _ok:
                    c.execute(
                        "UPDATE grape_t_cloud_sandboxes SET state='killed', "
                        "last_refresh_at=?, last_error=? WHERE id=? "
                        f"AND state IN ({_ph_state})",
                        (now_iso, f"reclaimed by orphan sweep ({reason})",
                         row.get("id")) + _state_args)
                    if int(getattr(c, "rowcount", 0) or 0) > 0:
                        # 命中行才计回收：台账行被 worker 并发改状态时 UPDATE 命中 0 行，
                        # 计数与告警保持与 desync 同一门控（CS3-06）。
                        if kind in ("orphan", "orphan_task"):
                            stats["orphan_sandbox"] += 1
                            _metrics.record_orphan_sandbox_running(reason)
                        audits.append((AUDIT_SANDBOX_ORPHAN_RECLAIMED,
                                       {**_detail_base, "to": "killed"}))
                else:
                    # 杀失败：置 kill_failed（非 live → 归还槽位）+ 递增 attempts 下轮重试；
                    # 计入 sandbox_slot_leaked 暴露真实泄漏（不静默放手）。
                    # last_error 追加走应用层读-改-写：SQL 里 `||` 在 MySQL 是逻辑 OR，
                    # mysql_compat 不翻译「函数结果 || 占位符」，会静默把原因写成 0/1（B1）。
                    c.execute("SELECT last_error FROM grape_t_cloud_sandboxes WHERE id=?",
                              (row.get("id"),))
                    _prev = c.fetchone()
                    _prev_err = str((_prev[0] if _prev else "") or "")
                    _new_err = (_prev_err + f" kill failed: {reason}").strip()
                    c.execute(
                        "UPDATE grape_t_cloud_sandboxes SET state='kill_failed', "
                        "last_refresh_at=?, last_error=?, "
                        "kill_attempts=COALESCE(kill_attempts,0)+1 WHERE id=? "
                        f"AND state IN ({_ph_state})",
                        (now_iso, _new_err, row.get("id")) + _state_args)
                    if int(getattr(c, "rowcount", 0) or 0) > 0:
                        # 计数门控只看台账写是否命中（回收动作已落到该行）：
                        # 杀箱失败也把行推进到 kill_failed，同样是一次回收动作。
                        if kind in ("orphan", "orphan_task"):
                            stats["orphan_sandbox"] += 1
                            _metrics.record_orphan_sandbox_running(reason)
                        stats["slot_leaked"] += 1
                        _metrics.record_sandbox_slot_leaked("kill_failed")
                        # 只在「live → kill_failed」的跃迁留审计：kill_retry 行每轮重试同一
                        # 失败会按轮次重复落行，审计链会被单行刷屏（计数已单独暴露重试）。
                        if kind != "kill_retry":
                            audits.append((AUDIT_SANDBOX_SLOT_LEAKED,
                                           {**_detail_base, "to": "kill_failed"}))
            commit()
    except Exception as _e:  # noqa: BLE001 - 单轮失败不阻断循环
        return _fail("write", _e)

    _write_audits(audits)
    return _finish()
