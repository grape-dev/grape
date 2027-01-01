
from src.kernel.config import log
from src.domains.runtime.engine.claim_predicate import (
    CLAIM_REJECT_ENGINE_SATURATED as REASON_DISPATCH_ENGINE_SATURATED,
    CLAIM_REJECT_EXECUTOR_UNVERIFIED as REASON_DISPATCH_EXECUTOR_UNVERIFIED,
    CLAIM_REJECT_WORKER_SATURATED as REASON_DISPATCH_WORKER_SATURATED,
    CLAIM_REJECT_PROVIDER_AT_CAPACITY as REASON_DISPATCH_PROVIDER_AT_CAPACITY,
    dispatch_block_presentation,
)

REASON_OFFLINE = "engine_offline"
REASON_UPGRADING = "upgrading"
REASON_UNHEALTHY = "engine_unhealthy"
REASON_FAILURE_RATE = "engine_failure_rate_exceeded"
REASON_MISSING = "engine_missing"
REASON_ELIGIBLE = "eligible"
REASON_DISPATCH_LOW_SCORE = "low_score"
REASON_DISPATCH_CONSECUTIVE_FAILURES = "consecutive_failures"
REASON_DISPATCH_HEARTBEAT_LOST = "heartbeat_lost"
REASON_DISPATCH_UPGRADING = "upgrading"
REASON_DISPATCH_HEALTH_UNAVAILABLE = "health_unavailable"
REASON_DISPATCH_ENGINE_MISSING = "engine_missing"
_REASON_PRIORITY = (REASON_MISSING, REASON_UPGRADING, REASON_OFFLINE, REASON_FAILURE_RATE, REASON_UNHEALTHY)


def dispatch_thresholds() -> dict:
    from src.domains.runtime.engine import health_scorer as _hs
    return {
        "health_score": int(_hs._HEALTH_THRESHOLD),
        "max_consecutive_failures": int(_hs._MAX_CONSECUTIVE_FAILURES),
        "min_samples": int(_hs._MIN_SAMPLES),
        "heartbeat_stale_seconds": int(_hs._heartbeat_stale_threshold()),
        "failure_rate": None,
        "source": ("health_scorer._HEALTH_THRESHOLD/HEALTH_SCORE_THRESHOLD, "
                   "_MAX_CONSECUTIVE_FAILURES/HEALTH_MAX_CONSECUTIVE_FAILURES, "
                   "_MIN_SAMPLES/HEALTH_MIN_SAMPLES, "
                   "_HEARTBEAT_STALE_SECONDS/HEALTH_HEARTBEAT_STALE_SECONDS"),
    }


_EXT_COLS = ("COALESCE(probe_status, ''), COALESCE(worker_version, ''), "
             "COALESCE(runtime_type, 'local'), COALESCE(runtime_info, ''), "
             "COALESCE(max_concurrent, 0), COALESCE(backend_status, '') ")


def _engine_row_to_dict(r) -> dict:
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
    try:
        from src.kernel.domain_db import cursor
        with cursor("runtime") as c:
            c.execute(
                "SELECT id, name, status, healthy, installed, credential_id, last_seen_at, "
                + _EXT_COLS + "FROM agent_runtimes WHERE id=?", (int(runtime_id),))
            r = c.fetchone()
    except Exception as e:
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
        except Exception as e2:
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
    failed = False
    err = ""
    if preloaded is not None:
        data = preloaded or {}
    else:
        try:
            from src.domains.runtime.engine.health_scorer import get_health_score
            data = get_health_score(runtime_id, allow_compute=allow_compute) or {}
        except Exception as e:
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
    except Exception as e:
        log.warning(f"dispatch_decision: worker busy batch read failed: {e}")
        return {}


def _engine_task_busy(runtime_id: int, max_concurrent: int) -> dict:
    mc = int(max_concurrent or 0)
    try:
        from src.kernel.domain_db import cursor
        with cursor("runtime") as c:
            c.execute(
                "SELECT COUNT(*) FROM agent_tasks WHERE runtime_id=? "
                "AND status IN ('running','dispatched','pending_self_report')",
                (int(runtime_id),))
            active = int(c.fetchone()[0] or 0)
    except Exception as e:
        log.warning(f"dispatch_decision: engine busy count failed runtime={runtime_id}: {e}")
        return {"active": None, "max_concurrent": mc, "query_failed": True,
                "blocked": True}
    return {"active": active, "max_concurrent": mc,
            "blocked": bool(mc > 0 and active >= mc)}


def evaluate_engine_dispatch(runtime_id: int, thresholds: dict | None = None,
                             allow_compute: bool = False,
                             provider_capacity_reader=None) -> dict:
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
    ``worker_fn(credential_id) -> dict | None``（worker 维度 active/max，Issue ）与
    ``cap_fn(runtime_id, runtime_type, runtime_info) -> dict | None`` 均为惰性调用：只在
    健康档/执行器闸全部通过后才取值（成本从低到高）；批量路径传入查表闭包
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
        "dispatch_block_label_key": "",
        "dispatch_block_detail_key": "",
        "dispatch_block_detail_params": {},
        # worker（凭据）维度 active/max；无 worker（本机直连 credential_id=0）
        # 或未配置时为 None/0。
        "worker_active": None,
        "worker_max_concurrent": 0,
    }
    if not row:
        if query_failed:
            _mark_dispatch_block(base, REASON_DISPATCH_HEALTH_UNAVAILABLE,
                                 {"runtime_id": rid, "query_failed": True})
        else:
            _mark_dispatch_block(base, REASON_DISPATCH_ENGINE_MISSING,
                                 {"runtime_id": rid})
        return base

    from src.domains.runtime.engine.health import engine_claimable_ok, upgrading_claim_block_reason
    heartbeat = _heartbeat_snapshot(row, th)
    _stale = int(th.get("heartbeat_stale_seconds") or 0)
    _upgrading_block = upgrading_claim_block_reason(
        row.get("status"), row.get("last_seen_at"), stale_seconds=_stale)
    reachable = engine_claimable_ok(
        row.get("credential_id") or 0, row.get("status"), row.get("healthy"),
        row.get("installed"), row.get("last_seen_at"),
        stale_seconds=_stale)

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
    if _upgrading_block == REASON_UPGRADING:
        reasons.append(REASON_UPGRADING)
        rules.append({"rule": "upgrading", "actual": row.get("status") or "",
                      "threshold": REASON_UPGRADING})
    elif not reachable:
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

    from src.domains.runtime.engine.claim_predicate import has_verified_executor
    dispatch_reason = ""
    block_detail: dict = {}
    if health["health_unavailable"]:
        dispatch_reason = REASON_DISPATCH_HEALTH_UNAVAILABLE
        block_detail = {"runtime_id": rid, "health_error": health["health_error"]}
    elif _upgrading_block == REASON_UPGRADING:
        dispatch_reason = REASON_DISPATCH_UPGRADING
        block_detail = {"runtime_id": rid, "engine_state": row.get("status") or "",
                        "upgrading_block_reason": _upgrading_block}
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
            # ：引擎有空槽后，再看同凭据下全部引擎合计是否已到 worker 上限。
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
        _mark_dispatch_block(base, dispatch_reason, block_detail)
    return base


def _mark_dispatch_block(base: dict, reason: str, detail: dict) -> None:
    pres = dispatch_block_presentation(reason, detail)
    base["dispatch_blocked"] = True
    base["dispatch_block_reason"] = reason
    base["dispatch_block_detail"] = detail
    base["dispatch_block_label_key"] = pres["label_key"]
    base["dispatch_block_detail_key"] = pres["detail_key"]
    base["dispatch_block_detail_params"] = pres["detail_params"]



def _load_engine_rows(runtime_ids: list) -> tuple[dict, dict]:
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
    except Exception as e:
        log.warning(f"dispatch_decision: load engine rows failed rids={rids}: {e}")
        try:
            from src.kernel.domain_db import cursor
            with cursor("runtime") as c:
                c.execute(
                    "SELECT id, name, status, healthy, installed, credential_id, "
                    f"last_seen_at FROM agent_runtimes WHERE id IN ({ph})", tuple(rids))
                raw = [(tuple(r) + ("", "", "local", "", 0, "")) for r in (c.fetchall() or [])]
        except Exception as e2:
            log.warning(f"dispatch_decision: load engine rows fallback failed: {e2}")
            return {}, {rid: True for rid in rids}
    return {int(r[0]): _engine_row_to_dict(r) for r in raw}, {}


def _engine_task_busy_batch(rows_map: dict) -> dict:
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
    except Exception as e:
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
    # ：worker 维度按凭据批量取（一次上限 + 一次分组计数）。
    worker_map = _worker_task_busy_batch(
        {row.get("credential_id") for row in rows_map.values() if row})
    caps_map: dict = {}
    if provider_capacity_reader:
        specs = [(rid, row.get("runtime_type") or "", row.get("runtime_info") or "")
                 for rid, row in rows_map.items()]
        try:
            caps_map = provider_capacity_reader(specs) or {}
        except Exception as e:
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
                                 allow_compute: bool = False,
                                 provider_capacity_reader=None) -> list[dict]:
    th = thresholds or dispatch_thresholds()
    rids, seen = [], set()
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
    verdicts = evaluate_engine_dispatch_batch(
        rids, thresholds=th, allow_compute=allow_compute,
        provider_capacity_reader=provider_capacity_reader)
    return [verdicts[rid] for rid in rids]


def select_dispatchable_candidate(runtime_ids: list[int],
                                  thresholds: dict | None = None,
                                  allow_compute: bool = False,
                                  provider_capacity_reader=None) -> dict:
    """按统一派发判定选取首个可派引擎（保持候选顺序，Issue #7826）。

    手工重派等非认领链选机必须与认领链/engine-status 同尺子：复用
    ``evaluate_engine_dispatch`` 的 ``dispatch_blocked``（健康分/连败/心跳/执行器/
    并发/worker 上限/provider 容量）。无可用候选时返回原因码与逐候选排除明细，
    调用方据此回执或记录，不再静默选中已屏蔽 worker。
    """
    th = thresholds or dispatch_thresholds()
    candidates = evaluate_dispatch_candidates(
        runtime_ids, thresholds=th, allow_compute=allow_compute,
        provider_capacity_reader=provider_capacity_reader)
    selected = None
    blocked, codes = [], []
    for c in candidates:
        if not c.get("dispatch_blocked"):
            if selected is None:
                selected = c
            continue
        reason = (c.get("dispatch_block_reason") or c.get("reason_code") or "")
        if reason and reason not in codes:
            codes.append(reason)
        blocked.append({
            "runtime_id": c.get("engine_id"),
            "name": c.get("name") or "",
            "reason_code": reason,
            "health_score": c.get("health_score"),
            "health_threshold": c.get("health_threshold"),
            "detail": c.get("dispatch_block_detail") or {},
        })
    if selected is not None:
        return {
            "runtime_id": int(selected.get("engine_id") or 0),
            "reason_code": "eligible",
            "reason_codes": [],
            "blocked": blocked,
            "candidates": [_candidate_summary(c) for c in candidates],
        }
    if not candidates:
        return {
            "runtime_id": 0,
            "reason_code": "no_candidates",
            "reason_codes": [],
            "blocked": [],
            "candidates": [],
        }
    return {
        "runtime_id": 0,
        "reason_code": codes[0] if codes else "dispatch_blocked",
        "reason_codes": codes,
        "blocked": blocked,
        "candidates": [_candidate_summary(c) for c in candidates],
    }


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


ERROR_CODE_ENGINE_UNAVAILABLE = "engine_unavailable"


def _candidate_summary(candidate: dict) -> dict:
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
    except Exception as e:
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
        except Exception as e:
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