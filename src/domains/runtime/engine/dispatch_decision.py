
from src.kernel.config import log
from src.domains.runtime.engine.claim_predicate import (
    CLAIM_REJECT_ENGINE_SATURATED as REASON_DISPATCH_ENGINE_SATURATED,
    CLAIM_REJECT_EXECUTOR_UNVERIFIED as REASON_DISPATCH_EXECUTOR_UNVERIFIED,
    CLAIM_REJECT_WORKER_SATURATED as REASON_DISPATCH_WORKER_SATURATED,
    CLAIM_REJECT_PROVIDER_AT_CAPACITY as REASON_DISPATCH_PROVIDER_AT_CAPACITY,
)

REASON_OFFLINE = "engine_offline"
REASON_UNHEALTHY = "engine_unhealthy"
REASON_FAILURE_RATE = "engine_failure_rate_exceeded"
REASON_MISSING = "engine_missing"
REASON_ELIGIBLE = "eligible"
# Issue #6501：engine-status 的 dispatch_blocked 与认领链同尺子。执行器/并发/
# 容量三类原因码直接复用 claim_predicate 的 CLAIM_REJECT_* 常量（顶部 import
# 别名），此处不再重复字面量；其余为观测面独立的健康档原因码。
REASON_DISPATCH_LOW_SCORE = "low_score"
REASON_DISPATCH_CONSECUTIVE_FAILURES = "consecutive_failures"
REASON_DISPATCH_HEARTBEAT_LOST = "heartbeat_lost"
REASON_DISPATCH_HEALTH_UNAVAILABLE = "health_unavailable"
REASON_DISPATCH_ENGINE_MISSING = "engine_missing"
_REASON_PRIORITY = (REASON_MISSING, REASON_OFFLINE, REASON_FAILURE_RATE, REASON_UNHEALTHY)


def dispatch_thresholds() -> dict:
    from src.domains.runtime.engine import health_scorer as _hs
    return {
        "health_score": int(_hs._HEALTH_THRESHOLD),
        "max_consecutive_failures": int(_hs._MAX_CONSECUTIVE_FAILURES),
        "min_samples": int(_hs._MIN_SAMPLES),
        "heartbeat_stale_seconds": int(_hs._heartbeat_stale_threshold()),
        # 失败率当前不单独设硬阈值：风险经 consecutive_failures / 健康分折算，
        # 具体 failure_rate 值仍在 candidates[] 中透出（Spec 可追溯要求）。
        "failure_rate": None,
        "source": ("health_scorer._HEALTH_THRESHOLD/HEALTH_SCORE_THRESHOLD, "
                   "_MAX_CONSECUTIVE_FAILURES/HEALTH_MAX_CONSECUTIVE_FAILURES, "
                   "_MIN_SAMPLES/HEALTH_MIN_SAMPLES, "
                   "_HEARTBEAT_STALE_SECONDS/HEALTH_HEARTBEAT_STALE_SECONDS"),
    }


#: 扩展列片段与行→dict 映射的单一实现（CS1-14：单行/批量路径共用，
#: 加/改列只改这一处）。
_EXT_COLS = ("COALESCE(probe_status, ''), COALESCE(worker_version, ''), "
             "COALESCE(runtime_type, 'local'), COALESCE(runtime_info, ''), "
             "COALESCE(max_concurrent, 0), COALESCE(backend_status, '') ")


def _engine_row_to_dict(r) -> dict:
    """引擎行（7 基础列 + 6 扩展列）→ 判定用 dict（单行/批量共用）。"""
    return {
        "runtime_id": int(r[0]),
        "name": r[1] or "",
        "status": r[2] or "",
        "healthy": bool(r[3]),
        "installed": bool(r[4]),
        "credential_id": r[5] or 0,
        "last_seen_at": r[6] or "",
        "probe_status": r[7] or "",
        "worker_version": r[8] or "",
        "runtime_type": r[9] or "local",
        "runtime_info": r[10] or "",
        "max_concurrent": int(r[11] or 0),
        "backend_status": r[12] or "",
    }


def _load_engine_row(runtime_id: int) -> tuple[dict | None, bool]:
    """读取单个引擎行（存在性 + 可达性 + 认领链所需字段）。

    返回 ``(row, query_failed)``：``query_failed=True`` 表示库查询异常（不等于
    引擎不存在），供 engine-status 区分 ``health_unavailable`` 与 ``engine_missing``。
    老库缺 probe_status/worker_version/runtime_type/runtime_info/max_concurrent 列时
    回退最小列集，保持既有判定不回归。
    """
    try:
        from src.kernel.domain_db import cursor
        with cursor("runtime") as c:
            c.execute(
                "SELECT id, name, status, healthy, installed, credential_id, last_seen_at, "
                + _EXT_COLS + "FROM agent_runtimes WHERE id=?", (int(runtime_id),))
            r = c.fetchone()
    except Exception as e:  # noqa: BLE001
        log.warning(f"dispatch_decision: load engine row failed runtime={runtime_id}: {e}")
        try:
            from src.kernel.domain_db import cursor
            with cursor("runtime") as c:
                c.execute(
                    "SELECT id, name, status, healthy, installed, credential_id, last_seen_at "
                    "FROM agent_runtimes WHERE id=?", (int(runtime_id),))
                r = c.fetchone()
            if r is not None:
                r = tuple(r) + ("", "", "local", "", 0, "")
        except Exception as e2:  # noqa: BLE001
            log.warning(f"dispatch_decision: load engine row fallback failed runtime={runtime_id}: {e2}")
            return None, True
    if not r:
        return None, False
    return _engine_row_to_dict(r), False


def _heartbeat_snapshot(row: dict, thresholds: dict) -> dict:
    import time as _time
    from src.domains.runtime.engine.health import parse_dt
    timeout = int(thresholds.get("heartbeat_stale_seconds") or 0)
    ts = parse_dt(row.get("last_seen_at") or "")
    age = None
    if ts is not None:
        age = max(0, int(_time.time() - ts))
    overdue = None if age is None else bool(age > timeout)
    return {
        "last_seen_at": row.get("last_seen_at") or "",
        "age_seconds": age,
        "timeout_seconds": timeout,
        "overdue": overdue,
    }


def _health_snapshot(runtime_id: int, allow_compute: bool,
                    preloaded: dict | None = None) -> dict:
    """只读健康快照（表即缓存；allow_compute=False 不触发现算落表副作用）。

    ``preloaded``：调用方已取到的该引擎健康档（machine-health 批量路径复用
    概览行，避免逐引擎再查一次）；传入时不再访问 health_scorer。
    """
    failed = False
    err = ""
    if preloaded is not None:
        data = preloaded or {}
    else:
        try:
            from src.domains.runtime.engine.health_scorer import get_health_score
            data = get_health_score(runtime_id, allow_compute=allow_compute) or {}
        except Exception as e:  # noqa: BLE001
            log.warning(f"dispatch_decision: health read failed runtime={runtime_id}: {e}")
            data = {}
            failed = True
            err = f"{type(e).__name__}: {e}"
    return {
        "health_score": data.get("health_score"),
        "total_tasks": data.get("total_tasks"),
        "failed_tasks": data.get("failed_tasks"),
        "failure_rate": data.get("failure_rate"),
        "consecutive_failures": data.get("consecutive_failures"),
        "last_failure_at": data.get("last_failure_at") or "",
        "heartbeat_alive": data.get("heartbeat_alive"),
        "health_abnormal": bool(data.get("health_abnormal")),
        "health_reason": str(data.get("health_reason") or ""),
        "health_unavailable": failed,
        "health_error": err,
    }


def _worker_task_busy(credential_id: int) -> dict | None:
    """worker（凭据）总并发占用（Issue #6734，与认领链同尺子）。

    规则唯一真源在 ``worker_capacity.worker_verdict``（service 认领链同调）：按
    ``runtime_credentials.max_concurrent`` 与 ``agent_tasks`` 真实 active 合计（同
    ``credential_id`` 下全部引擎）判定。``credential_id=0``（本机直连）/ 上限列缺失
    （未迁移老库）/ 凭据行缺失 → None（不限额，存量行为不变）；上限已配置但计数不可读
    → 判阻断。``count_when_unlimited=True`` 让未配置上限时仍带出 active 供观测面展示。
    """
    cid = int(credential_id or 0)
    if cid <= 0:
        return None
    from src.domains.runtime.engine.worker_capacity import worker_verdict
    try:
        from src.kernel.domain_db import cursor
        with cursor("runtime") as c:
            return worker_verdict(c, cid, count_when_unlimited=True)
    except Exception as e:  # noqa: BLE001
        log.warning(f"dispatch_decision: worker busy read failed cred={cid}: {e}")
        return None


def _worker_task_busy_batch(credential_ids) -> dict:
    """批量 worker 占用（machine-health 用）：规则真源 ``worker_capacity.worker_verdicts``。

    返回 ``{credential_id: {active, max_concurrent, blocked[, query_failed]}}``；
    列缺失（未迁移老库）→ 空 dict（不限额）。计数失败按配置态判阻断。
    """
    from src.domains.runtime.engine.worker_capacity import worker_verdicts
    try:
        from src.kernel.domain_db import cursor
        with cursor("runtime") as c:
            return worker_verdicts(c, credential_ids)
    except Exception as e:  # noqa: BLE001
        log.warning(f"dispatch_decision: worker busy batch read failed: {e}")
        return {}


def _engine_task_busy(runtime_id: int, max_concurrent: int) -> dict:
    """单引擎并发占用（agent_tasks 真实 running/dispatched 数为唯一事实源）。

    与 local_claimer._engine_busy 同口径：统计口径查询失败时认领侧按「忙」跳过，
    观测面必须同样判为阻断——否则库抖动期间徽章显示可派发、任务实际无人认领。
    """
    mc = int(max_concurrent or 0)
    try:
        from src.kernel.domain_db import cursor
        with cursor("runtime") as c:
            c.execute(
                "SELECT COUNT(*) FROM agent_tasks WHERE runtime_id=? "
                "AND status IN ('running','dispatched','pending_self_report')",
                (int(runtime_id),))
            active = int(c.fetchone()[0] or 0)
    except Exception as e:  # noqa: BLE001
        log.warning(f"dispatch_decision: engine busy count failed runtime={runtime_id}: {e}")
        return {"active": None, "max_concurrent": mc, "query_failed": True,
                "blocked": True}
    return {"active": active, "max_concurrent": mc,
            "blocked": bool(mc > 0 and active >= mc)}


def evaluate_engine_dispatch(runtime_id: int, thresholds: dict | None = None,
                             allow_compute: bool = False,
                             provider_capacity_reader=None) -> dict:
    """单引擎派发判定明细（只读，不改变派发结果）。

    返回 dict：
    - engine_id / name / eligible；
    - heartbeat {last_seen_at, age_seconds, timeout_seconds, overdue}；
    - reachable；health_score / failure_rate / consecutive_failures / total_tasks；
    - thresholds 快照；matched_rules[]（rule, actual, threshold, gap, unit)；
    - reason_codes[] 与 primary reason_code（空/eligible 表示通过）。

    Issue #6501：另返回 ``dispatch_blocked`` / ``dispatch_block_reason`` /
    ``dispatch_block_detail``——与认领链同尺子的「引擎侧是否接活」。既有
    eligible/reason_code 口径保持不变（只做观测面增补，不改真派发行为）。

    ``provider_capacity_reader``：provider 容量的唯一来源，由 API 进程侧调用方
    注入（签名 ``(specs: [(rid, runtime_type, runtime_info)]) -> {rid: dict | None}``，
    dict 带 ``active`` / ``max_sandboxes`` / ``provider_uid``）。engine 模块自身零
    mgmt 读（worker 进程不持 mgmt 游标）；未注入时该维不评估——健康档/并发/
    执行器判定照常，认领链容量闸不受影响。
    """
    th = thresholds or dispatch_thresholds()
    rid = int(runtime_id or 0)
    row, query_failed = _load_engine_row(rid) if rid else (None, False)
    if not row:
        return _dispatch_verdict(rid, None, query_failed, th, None)
    health = _health_snapshot(rid, allow_compute)

    def _cap_fn(_rid, _rtype, _rinfo):
        caps = provider_capacity_reader([(_rid, _rtype, _rinfo)]) or {}
        return caps.get(_rid)

    return _dispatch_verdict(rid, row, query_failed, th, health,
                             busy_fn=_engine_task_busy, worker_fn=_worker_task_busy,
                             cap_fn=_cap_fn if provider_capacity_reader else None)


def _dispatch_verdict(rid: int, row: dict | None, query_failed: bool,
                      th: dict, health: dict | None, busy_fn=None, *,
                      worker_fn=None, cap_fn=None) -> dict:
    """判定本体（纯计算 + 经 ``busy_fn``/``worker_fn``/``cap_fn`` 取外部事实，无 mgmt 读）。

    ``busy_fn(runtime_id, max_concurrent) -> dict``、
    ``worker_fn(credential_id) -> dict | None``（worker 维度 active/max，Issue #6734）与
    ``cap_fn(runtime_id, runtime_type, runtime_info) -> dict | None`` 均为惰性调用：只在
    健康档/执行器闸全部通过后才取值（成本从低到高，QA R4）；批量路径传入查表闭包
    （零查询）。
    ``row`` 为 None 时按 engine_missing / health_unavailable 收口（``health`` 不消费）。
    """
    heartbeat = {"last_seen_at": "", "age_seconds": None,
                 "timeout_seconds": int(th.get("heartbeat_stale_seconds") or 0),
                 "overdue": None}
    base = {
        "engine_id": rid,
        "name": "",
        "eligible": False,
        "reachable": False,
        "heartbeat": heartbeat,
        "health_score": None,
        "health_threshold": th.get("health_score"),
        "failure_rate": None,
        "failure_rate_threshold": th.get("failure_rate"),
        "consecutive_failures": None,
        "consecutive_threshold": th.get("max_consecutive_failures"),
        "min_samples": th.get("min_samples"),
        "total_tasks": None,
        "matched_rules": [],
        "reason_codes": [],
        "reason_code": REASON_MISSING,
        "thresholds": th,
        "threshold_source": th.get("source"),
        "dispatch_blocked": False,
        "dispatch_block_reason": "",
        "dispatch_block_detail": {},
        # Issue #6734：worker（凭据）维度 active/max；无 worker（本机直连 credential_id=0）
        # 或未配置时为 None/0。
        "worker_active": None,
        "worker_max_concurrent": 0,
    }
    if not row:
        base["dispatch_blocked"] = True
        if query_failed:
            base["dispatch_block_reason"] = REASON_DISPATCH_HEALTH_UNAVAILABLE
            base["dispatch_block_detail"] = {"runtime_id": rid, "query_failed": True}
        else:
            base["dispatch_block_reason"] = REASON_DISPATCH_ENGINE_MISSING
            base["dispatch_block_detail"] = {"runtime_id": rid}
        return base

    from src.domains.runtime.engine.health import engine_health_ok
    heartbeat = _heartbeat_snapshot(row, th)
    reachable = engine_health_ok(
        row.get("credential_id") or 0, row.get("status"), row.get("healthy"),
        row.get("installed"), row.get("last_seen_at"),
        stale_seconds=int(th.get("heartbeat_stale_seconds") or 0))

    base.update({
        "name": row.get("name") or f"引擎#{rid}",
        "reachable": bool(reachable),
        "heartbeat": heartbeat,
        "health_score": health["health_score"],
        "failure_rate": health["failure_rate"],
        "consecutive_failures": health["consecutive_failures"],
        "total_tasks": health["total_tasks"],
        "last_failure_at": health["last_failure_at"],
    })

    reasons = []
    rules = []
    if not reachable:
        reasons.append(REASON_OFFLINE)
        rules.append({
            "rule": "heartbeat", "actual": heartbeat["age_seconds"],
            "threshold": heartbeat["timeout_seconds"],
            "gap": (None if heartbeat["age_seconds"] is None
                    else heartbeat["age_seconds"] - heartbeat["timeout_seconds"]),
            "unit": "seconds",
        })
    else:
        total = health["total_tasks"]
        cf = health["consecutive_failures"]
        score = health["health_score"]
        min_samples = int(th.get("min_samples") or 0)
        max_cf = int(th.get("max_consecutive_failures") or 0)
        cf_applicable = total is None or int(total) >= min_samples
        # 口径与 health_scorer.is_healthy 一致：全量样本下连败超限直接拒派；
        # 小样本豁免连败（#439），不在此误报。
        if cf is not None and cf_applicable and int(cf) >= max_cf:
            reasons.append(REASON_FAILURE_RATE)
            rules.append({
                "rule": "consecutive_failures", "actual": int(cf),
                "threshold": max_cf, "gap": int(cf) - max_cf, "unit": "times",
            })
        elif score is not None and int(score) < int(th.get("health_score") or 0):
            reasons.append(REASON_UNHEALTHY)
            rules.append({
                "rule": "health_score", "actual": int(score),
                "threshold": int(th.get("health_score") or 0),
                "gap": int(score) - int(th.get("health_score") or 0), "unit": "points",
            })

    base["reason_codes"] = reasons
    base["matched_rules"] = rules
    if not reasons:
        base["eligible"] = True
        base["reason_code"] = REASON_ELIGIBLE
    else:
        primary = next((c for c in _REASON_PRIORITY if c in reasons), reasons[0])
        base["reason_code"] = primary

    # Issue #6501：认领链同尺子的统一阻断判定。顺序对齐池认领
    # claim_by_tag 的实际拦截顺序：健康数据不可用/心跳 → 健康档（连败/低分）
    # → 执行器未验证 → 并发满 → provider 容量。健康档先于执行器，保证健康与
    # 执行器同时不满足时，徽章原因与 claim_by_tag 的实际拒绝原因一致。
    from src.domains.runtime.engine.claim_predicate import has_verified_executor
    dispatch_reason = ""
    block_detail: dict = {}
    if health["health_unavailable"]:
        dispatch_reason = REASON_DISPATCH_HEALTH_UNAVAILABLE
        block_detail = {"runtime_id": rid, "health_error": health["health_error"]}
    elif not reachable:
        dispatch_reason = REASON_DISPATCH_HEARTBEAT_LOST
        block_detail = {"runtime_id": rid, "heartbeat": heartbeat,
                        "engine_state": row.get("status") or ""}
    elif REASON_FAILURE_RATE in reasons:
        _r = rules[0] if rules else {}
        dispatch_reason = REASON_DISPATCH_CONSECUTIVE_FAILURES
        block_detail = {"runtime_id": rid, "consecutive_failures": _r.get("actual"),
                        "threshold": _r.get("threshold"), "gap": _r.get("gap"),
                        "failure_rate": health["failure_rate"]}
    elif REASON_UNHEALTHY in reasons:
        _r = rules[0] if rules else {}
        dispatch_reason = REASON_DISPATCH_LOW_SCORE
        block_detail = {"runtime_id": rid, "health_score": _r.get("actual"),
                        "threshold": _r.get("threshold"), "gap": _r.get("gap")}
    elif not has_verified_executor(
            row.get("probe_status") or "", row.get("worker_version") or "",
            credential_id=row.get("credential_id") or 0,
            installed=row.get("installed"), healthy=row.get("healthy"),
            backend_status=row.get("backend_status") or "",
            status=row.get("status") or "", last_seen_at=row.get("last_seen_at")):
        dispatch_reason = REASON_DISPATCH_EXECUTOR_UNVERIFIED
        block_detail = {
            "runtime_id": rid,
            "probe_status": row.get("probe_status") or "",
            "worker_version": row.get("worker_version") or "",
            "backend_status": row.get("backend_status") or "",
        }
    else:
        busy = busy_fn(rid, row.get("max_concurrent") or 0) if busy_fn else None
        if busy and busy.get("blocked"):
            dispatch_reason = REASON_DISPATCH_ENGINE_SATURATED
            block_detail = dict(busy, runtime_id=rid)
        else:
            # Issue #6734：引擎有空槽后，再看同凭据下全部引擎合计是否已到 worker 上限。
            worker = (worker_fn(row.get("credential_id") or 0)
                      if worker_fn else None)
            if worker:
                base["worker_active"] = worker.get("active")
                base["worker_max_concurrent"] = worker.get("max_concurrent") or 0
            if worker and worker.get("blocked"):
                dispatch_reason = REASON_DISPATCH_WORKER_SATURATED
                block_detail = dict(worker, runtime_id=rid)
            else:
                cap = (cap_fn(rid, row.get("runtime_type") or "",
                             row.get("runtime_info") or "") if cap_fn else None)
                if cap:
                    dispatch_reason = REASON_DISPATCH_PROVIDER_AT_CAPACITY
                    block_detail = dict(cap, runtime_id=rid)
    if dispatch_reason:
        block_detail["reason"] = dispatch_reason
        base["dispatch_blocked"] = True
        base["dispatch_block_reason"] = dispatch_reason
        base["dispatch_block_detail"] = block_detail
    return base



def _load_engine_rows(runtime_ids: list) -> tuple[dict, dict]:
    """批量读取引擎行（一次查询；缺列回退口径与 ``_load_engine_row`` 一致）。

    返回 ``(rows_map, failed_map)``：``failed_map`` 只在整批查询失败（含回退
    失败）时把全部 rid 标 True；查询成功时缺席引擎即 engine_missing。
    """
    rids = sorted({int(r) for r in runtime_ids or [] if r})
    if not rids:
        return {}, {}
    ph = ",".join(["?"] * len(rids))
    try:
        from src.kernel.domain_db import cursor
        with cursor("runtime") as c:
            c.execute(
                "SELECT id, name, status, healthy, installed, credential_id, last_seen_at, "
                + _EXT_COLS + f"FROM agent_runtimes WHERE id IN ({ph})", tuple(rids))
            raw = c.fetchall() or []
    except Exception as e:  # noqa: BLE001
        log.warning(f"dispatch_decision: load engine rows failed rids={rids}: {e}")
        try:
            from src.kernel.domain_db import cursor
            with cursor("runtime") as c:
                c.execute(
                    "SELECT id, name, status, healthy, installed, credential_id, "
                    f"last_seen_at FROM agent_runtimes WHERE id IN ({ph})", tuple(rids))
                raw = [(tuple(r) + ("", "", "local", "", 0, "")) for r in (c.fetchall() or [])]
        except Exception as e2:  # noqa: BLE001
            log.warning(f"dispatch_decision: load engine rows fallback failed: {e2}")
            return {}, {rid: True for rid in rids}
    return {int(r[0]): _engine_row_to_dict(r) for r in raw}, {}


def _engine_task_busy_batch(rows_map: dict) -> dict:
    """批量在跑计数（一次分组查询；失败口径与 ``_engine_task_busy`` 一致——
    计数不可读一律判阻断，防库抖动期间徽章显示可派发）。"""
    if not rows_map:
        return {}
    fail_form = {rid: {"active": None, "max_concurrent": int(row.get("max_concurrent") or 0),
                       "query_failed": True, "blocked": True}
                 for rid, row in rows_map.items()}
    rids = list(rows_map)
    ph = ",".join(["?"] * len(rids))
    try:
        from src.kernel.domain_db import cursor
        with cursor("runtime") as c:
            c.execute(
                "SELECT runtime_id, COUNT(*) FROM agent_tasks WHERE runtime_id "
                f"IN ({ph}) AND status IN ('running','dispatched','pending_self_report') "
                "GROUP BY runtime_id", tuple(rids))
            counts = {int(r[0]): int(r[1] or 0) for r in (c.fetchall() or [])}
    except Exception as e:  # noqa: BLE001
        log.warning(f"dispatch_decision: engine busy batch count failed: {e}")
        return fail_form
    return {rid: {"active": counts.get(rid, 0),
                  "max_concurrent": int(row.get("max_concurrent") or 0),
                  "blocked": bool(int(row.get("max_concurrent") or 0) > 0
                                   and counts.get(rid, 0) >= int(row.get("max_concurrent") or 0))}
            for rid, row in rows_map.items()}


def evaluate_engine_dispatch_batch(runtime_ids: list, thresholds: dict | None = None,
                                    allow_compute: bool = False,
                                    provider_capacity_reader=None,
                                    health_rows: dict | None = None) -> dict:
    """批量派发判定（machine-health 用）：一次取全部引擎行、一次分组在跑计数。

    每引擎 verdict 与单引擎路径共用 ``_dispatch_verdict``；provider 容量经
    注入的 ``provider_capacity_reader``（调用方按 distinct provider 自行批量化）。
    ``health_rows``：调用方已取到的 ``{rid: 健康档}``（machine-health 概览行
    复用，批量路径不再逐引擎 SELECT——CS4-02）；缺省时逐引擎取。
    返回 ``{runtime_id: verdict}``。
    """
    th = thresholds or dispatch_thresholds()
    seen, rids = set(), []
    for rid in runtime_ids or []:
        try:
            _rid = int(rid)
        except (TypeError, ValueError) as _re:
            log.debug(f"dispatch decision: skip non-numeric runtime id {rid!r}: {_re}")
            continue
        if not _rid or _rid in seen:
            continue
        seen.add(_rid)
        rids.append(_rid)
    rows_map, failed_map = _load_engine_rows(rids)
    busy_map = _engine_task_busy_batch(rows_map)
    # Issue #6734：worker 维度按凭据批量取（一次上限 + 一次分组计数）。
    worker_map = _worker_task_busy_batch(
        {row.get("credential_id") for row in rows_map.values() if row})
    caps_map: dict = {}
    if provider_capacity_reader:
        specs = [(rid, row.get("runtime_type") or "", row.get("runtime_info") or "")
                 for rid, row in rows_map.items()]
        try:
            caps_map = provider_capacity_reader(specs) or {}
        except Exception as e:  # noqa: BLE001 - 容量不可读 fail-open（同认领闸）
            log.warning(f"dispatch_decision: batch provider capacity failed: {e}")
    out = {}
    for rid in rids:
        row = rows_map.get(rid)
        if not row:
            out[rid] = _dispatch_verdict(rid, None, failed_map.get(rid, False),
                                          th, None)
            continue
        health = _health_snapshot(
            rid, allow_compute,
            preloaded=health_rows.get(rid) if health_rows is not None else None)
        _busy = busy_map.get(rid)
        _worker = worker_map.get(int(row.get("credential_id") or 0))
        _cap = caps_map.get(rid)
        out[rid] = _dispatch_verdict(rid, row, False, th, health,
                                     busy_fn=(lambda *a, _b=_busy: _b),
                                     worker_fn=(lambda *a, _w=_worker: _w),
                                     cap_fn=(lambda *a, _c=_cap: _c))
    return out

def evaluate_dispatch_candidates(runtime_ids: list[int], thresholds: dict | None = None,
                                 allow_compute: bool = False) -> list[dict]:
    th = thresholds or dispatch_thresholds()
    out, seen = [], set()
    for rid in runtime_ids or []:
        try:
            _rid = int(rid)
        except (TypeError, ValueError) as _re:
            log.debug(f"dispatch decision: skip non-numeric runtime id {rid!r}: {_re}")
            continue
        if not _rid or _rid in seen:
            continue
        seen.add(_rid)
        out.append(evaluate_engine_dispatch(_rid, thresholds=th,
                                            allow_compute=allow_compute))
    return out


def candidate_line(candidate: dict) -> str:
    name = candidate.get("name") or f"引擎#{candidate.get('engine_id')}"
    hb = candidate.get("heartbeat") or {}
    parts = [f"{name}(id={candidate.get('engine_id')})"]
    if hb.get("overdue") is False:
        parts.append(f"heartbeat=alive(last_seen_at={hb.get('last_seen_at') or '-'})")
    elif hb.get("overdue") is True:
        parts.append(f"heartbeat=overdue(last_seen_at={hb.get('last_seen_at') or '-'}, "
                     f"age={hb.get('age_seconds')}s>{hb.get('timeout_seconds')}s)")
    else:
        parts.append(f"heartbeat=unknown(last_seen_at={hb.get('last_seen_at') or '-'})")
    if candidate.get("health_score") is not None:
        parts.append(f"health_score={candidate.get('health_score')}"
                     f"(threshold={candidate.get('health_threshold')})")
    if candidate.get("failure_rate") is not None:
        parts.append(f"failure_rate={candidate.get('failure_rate')}")
    if candidate.get("consecutive_failures") is not None:
        parts.append(f"consecutive_failures={candidate.get('consecutive_failures')}"
                     f"(threshold={candidate.get('consecutive_threshold')})")
    rules = candidate.get("matched_rules") or []
    if rules:
        rule_txt = ", ".join(
            f"{r.get('rule')}:{r.get('actual')} vs {r.get('threshold')}"
            f"(gap={r.get('gap')})" for r in rules)
        parts.append(f"matched=[{rule_txt}]")
    parts.append(f"reason={candidate.get('reason_code')}")
    return " ".join(parts)


def build_dispatch_failure_detail(runtime_ids: list[int], scene_id: str = "",
                                  agent_type: str = "", thresholds: dict | None = None,
                                  allow_compute: bool = False) -> dict:
    th = thresholds or dispatch_thresholds()
    candidates = evaluate_dispatch_candidates(runtime_ids, thresholds=th,
                                              allow_compute=allow_compute)
    codes = []
    for c in candidates:
        for code in c.get("reason_codes") or []:
            if code not in codes:
                codes.append(code)
    if not candidates:
        reason_code = "no_candidates"
        summary = (f"场景未绑定可用候选引擎（scene={scene_id}, agent={agent_type}）")
        all_offline = False
    elif all(c.get("reason_codes") == [REASON_OFFLINE] for c in candidates):
        reason_code = REASON_OFFLINE
        all_offline = True
        summary = (f"场景绑定的 {len(candidates)} 台引擎全部离线（心跳/可达性超时），"
                   f"任务无法派发（scene={scene_id}, agent={agent_type}）")
    elif codes:
        reason_code = next((c for c in _REASON_PRIORITY if c in codes), codes[0])
        all_offline = False
        _labels = {
            REASON_OFFLINE: "离线",
            REASON_UNHEALTHY: "健康分不足",
            REASON_FAILURE_RATE: "失败率/连败超阈值",
            REASON_MISSING: "引擎不存在",
        }
        _text = "、".join(_labels.get(c, c) for c in codes)
        summary = (f"场景绑定的 {len(candidates)} 台引擎均未满足派发门槛（原因：{_text}），"
                   f"任务无法派发（scene={scene_id}, agent={agent_type}）")
    else:
        # 全部候选心跳/健康分均达标却仍被拒：真实拦截来自下游派发门槛
        # （角色能力匹配 / 后端健康态熔断等），据实说明，绝不误报「全部离线/门槛不足」。
        reason_code = REASON_ELIGIBLE
        all_offline = False
        summary = (f"场景绑定的 {len(candidates)} 台引擎心跳/健康分均达标，未被心跳/健康分/"
                   f"失败率门槛拒绝；派发失败来自下游门槛（如角色能力不匹配或后端熔断），"
                   f"请结合各候选的角色标签与后端健康态排查"
                   f"（scene={scene_id}, agent={agent_type}）")
    lines = [candidate_line(c) for c in candidates]
    return {
        "scene_id": scene_id,
        "agent_type": agent_type,
        "reason_code": reason_code,
        "reason_codes": codes,
        "all_offline": all_offline,
        "summary": summary,
        "candidates": candidates,
        "thresholds": th,
        "threshold_source": th.get("source"),
        "detail": "\n".join(lines),
    }


def format_dispatch_failure_reason(detail: dict, fallback: str = "") -> str:
    summary = (detail or {}).get("summary") or fallback
    lines = (detail or {}).get("detail") or ""
    if lines:
        return f"{summary}；候选判定：{lines}"
    return summary


#: engine_unavailable 失败快照错误码（errors 列结构化首项与普通文本共用）。
ERROR_CODE_ENGINE_UNAVAILABLE = "engine_unavailable"


def _candidate_summary(candidate: dict) -> dict:
    """候选判定明细压缩为可归档字段（保留 runtime 与排除原因，Issue #6475）。"""
    return {
        "runtime_id": candidate.get("engine_id"),
        "name": candidate.get("name") or "",
        "reason_code": candidate.get("reason_code") or "",
        "reason_codes": list(candidate.get("reason_codes") or []),
        "heartbeat": {
            "last_seen_at": (candidate.get("heartbeat") or {}).get("last_seen_at") or "",
            "age_seconds": (candidate.get("heartbeat") or {}).get("age_seconds"),
            "overdue": (candidate.get("heartbeat") or {}).get("overdue"),
        },
        "health_score": candidate.get("health_score"),
        "health_threshold": candidate.get("health_threshold"),
        "failure_rate": candidate.get("failure_rate"),
        "consecutive_failures": candidate.get("consecutive_failures"),
        "matched_rules": list(candidate.get("matched_rules") or []),
    }


def build_engine_unavailable_errors(detail: dict | None,
                                    fallback: str = "") -> str:
    """把派发失败明细序列化为错误快照的 ``errors`` 列（Issue #6475）。

    产出 JSON 列表：``[summary, structured]``。``summary`` 供人读，``structured``
    带 ``reason_code``/``reason_codes`` 与逐候选 runtime + 排除原因——失败快照
    不再只落一句笼统的「无可用引擎」，误判时可据 errors 直接定位候选与门槛。
    无明细时回退历史单行文案，保持存量消费方兼容。
    """
    import json as _json
    d = detail if isinstance(detail, dict) else {}
    summary = d.get("summary") or fallback or (
        "无可用引擎（engine_unavailable），请配置仓库/全局/本机引擎")
    structured = {
        "error_code": ERROR_CODE_ENGINE_UNAVAILABLE,
        "reason_code": d.get("reason_code") or ERROR_CODE_ENGINE_UNAVAILABLE,
        "reason_codes": list(d.get("reason_codes") or []),
        "all_offline": bool(d.get("all_offline")),
        "scene_id": d.get("scene_id") or "",
        "agent_type": d.get("agent_type") or "",
        "candidates": [_candidate_summary(c) for c in (d.get("candidates") or [])],
        "thresholds": d.get("thresholds"),
    }
    return _json.dumps([summary, structured], ensure_ascii=False)


def scene_binding_runtime_ids(scene_id: str, agent_type: str, repo_key: str = "",
                              user_id: int = 0) -> tuple[list[int], str]:
    try:
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        binding = get_scene_engine_binding(scene_id, agent_type, repo_key=repo_key,
                                           user_id=user_id) or {}
    except Exception as e:  # noqa: BLE001
        log.warning(f"dispatch_decision: scene binding lookup failed scene={scene_id}: {e}")
        return [], "query_failed"
    status = binding.get("status") or ""
    ids = []
    for x in binding.get("engine_ids") or []:
        try:
            _x = int(x)
        except (TypeError, ValueError) as _xe:
            log.debug(f"dispatch decision: skip non-numeric engine id {x!r}: {_xe}")
            continue
        if _x:
            ids.append(_x)
    uids = binding.get("engine_uids") or []
    if uids:
        try:
            from src.domains.runtime.public import runtime_ids_by_engine_uids
            ids = [int(x) for x in (runtime_ids_by_engine_uids(list(uids)) or []) if int(x)]
        except Exception as e:  # noqa: BLE001
            log.warning(f"dispatch_decision: resolve uids failed scene={scene_id}: {e}")
    return ids, status


def scene_dispatch_failure_detail(scene_id: str, agent_type: str, repo_key: str = "",
                                  user_id: int = 0) -> dict:
    ids, status = scene_binding_runtime_ids(scene_id, agent_type, repo_key=repo_key,
                                            user_id=user_id)
    if status in ("no_scene", "no_node", "unbound"):
        return {
            "scene_id": scene_id, "agent_type": agent_type,
            "reason_code": "no_candidates", "reason_codes": [],
            "all_offline": False,
            "summary": (f"场景未绑定引擎（scene={scene_id}, agent={agent_type}），"
                        f"请在场景中为该 Agent 配置引擎"),
            "candidates": [], "thresholds": dispatch_thresholds(),
            "threshold_source": dispatch_thresholds().get("source"), "detail": "",
            "binding_status": status,
        }
    detail = build_dispatch_failure_detail(ids, scene_id=scene_id, agent_type=agent_type)
    detail["binding_status"] = status
    return detail