"""Issue #5208：派发判定明细（逐引擎候选决策 + 原因码拆分 + 阈值单一来源）。

目标：把「为什么这台引擎没被派发选中」结构化暴露给三处消费方——
1. A2A 派发 / 建单被拒时的错误体（candidates[] + reason_code + thresholds）；
2. 场景编辑页引擎绑定处的门槛差距展示（同一读取入口）；
3. 排障日志。

约束（Spec Out of Scope）：**不改变派发选择算法本身**。本模块只做只读观测：
- 阈值全部来自 `health_scorer` 现有常量/环境变量，绝不在此另起一套；
- 判定规则与派发链路一致（可达性复用 `health.engine_health_ok`；健康分/连败复用
  `health_scorer.is_healthy` 的同一组阈值与 `_MIN_SAMPLES` 小样本豁免口径）。

原因码：
- `engine_offline`：心跳/可达性超时（status 非 online 或 last_seen 超阈值）；
- `engine_unhealthy`：health_score 低于派发阈值；
- `engine_failure_rate_exceeded`：连续失败数达到上限（failure_rate 具体值一并透出，
  当前派发门槛以 consecutive_failures 表达失败率风险）；
- `engine_missing`：绑定的引擎行已不存在；
- `eligible`：通过全部门槛。
"""

from src.kernel.config import log

REASON_OFFLINE = "engine_offline"
REASON_UNHEALTHY = "engine_unhealthy"
REASON_FAILURE_RATE = "engine_failure_rate_exceeded"
REASON_MISSING = "engine_missing"
REASON_ELIGIBLE = "eligible"
# Issue #6209：任务书仓内基线版本分叉（派发单/日志结构化原因码）。
REASON_SKILL_VERSION_FORK = "skill_version_fork"
REASON_SKILL_VERSION_ALIGNED = "skill_version_aligned"
REASON_SKILL_VERSION_BASELINE_UNAVAILABLE = "skill_version_baseline_unavailable"


def build_skill_version_fork_detail(check: dict | None) -> dict:
    """把任务书仓内基线比对结论压成派发单结构化明细（Issue #6209）。

    对齐既有 dispatch detail 口径：``reason_code`` + 两处版本 + 两处来源，
    供错误体/场景页/日志共用，不在调用点手写拼接。
    """
    check = check if isinstance(check, dict) else {}
    fork = bool(check.get("fork"))
    _available = bool(check.get("available"))
    # Issue #6209 review：分叉 → fork 原因码；不可用（无基线可比）不得标成
    # 「已对齐」——若派发单消费 reason_code 会误报为一致，需独立原因码。
    if fork:
        _reason_code = REASON_SKILL_VERSION_FORK
    elif not _available:
        _reason_code = REASON_SKILL_VERSION_BASELINE_UNAVAILABLE
    else:
        _reason_code = REASON_SKILL_VERSION_ALIGNED
    detail = {
        "reason_code": _reason_code,
        "fork": fork,
        "kind": str(check.get("kind") or "baseline_unavailable"),
        "available": _available,
        "package": str(check.get("package") or "unknown"),
        "baseline": str(check.get("baseline") or "unknown"),
        "source": str(check.get("source") or ""),
        "repo_key": str(check.get("repo_key") or ""),
        "branch": str(check.get("branch") or ""),
        "path": str(check.get("path") or ""),
        "reason": str(check.get("reason") or ""),
    }
    loc = f"{detail['repo_key'] or '-'}@{detail['branch'] or '-'}:{detail['path'] or '-'}"
    if fork:
        detail["summary"] = (
            f"技能版本分叉：物化快照 version={detail['package']}（来源=platform_registered）"
            f" 与任务书仓内基线 version={detail['baseline']}（来源={detail['source'] or 'taskbook_repo'} "
            f"{loc}）不一致，已阻断执行")
    elif detail["available"]:
        detail["summary"] = (
            f"技能版本一致：物化快照 version={detail['package']} 与任务书仓内基线 "
            f"version={detail['baseline']}（{loc}）一致")
    else:
        detail["summary"] = (
            f"任务书仓内基线不可用（{detail['reason'] or 'baseline_unavailable'}），"
            f"不阻断执行；物化快照 version={detail['package']}")
    return detail


def format_skill_version_fork_detail(check: dict | None) -> str:
    """任务书仓内基线比对单行文本（运行日志/来源行共用，Issue #6209）。"""
    d = build_skill_version_fork_detail(check)
    return (f"skill_version fork={int(d['fork'])} kind={d['kind']} "
            f"package={d['package']} baseline={d['baseline']} "
            f"source={d['source'] or '-'} "
            f"repo={d['repo_key'] or '-'} branch={d['branch'] or '-'} "
            f"path={d['path'] or '-'}")


_REASON_PRIORITY = (REASON_MISSING, REASON_OFFLINE, REASON_FAILURE_RATE, REASON_UNHEALTHY)


def dispatch_thresholds() -> dict:
    """派发判定阈值的唯一读取入口（错误体与场景页共用，可追溯）。

    数值全部来自 `health_scorer`（env 可调），错误体携带 `threshold_source`
    回显来源，保证「页面看到的阈值」与「派发实际使用阈值」同源。
    """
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


def _load_engine_row(runtime_id: int) -> dict | None:
    """读取单个引擎行（存在性 + 可达性原始字段）。缺失返回 None。"""
    try:
        from src.kernel.domain_db import cursor
        with cursor("runtime") as c:
            c.execute(
                "SELECT id, name, status, healthy, installed, credential_id, last_seen_at, "
                "COALESCE(probe_status, '') "
                "FROM agent_runtimes WHERE id=?", (int(runtime_id),))
            r = c.fetchone()
    except Exception as e:  # noqa: BLE001
        log.warning(f"dispatch_decision: load engine row failed runtime={runtime_id}: {e}")
        return None
    if not r:
        return None
    return {
        "runtime_id": int(r[0]),
        "name": r[1] or "",
        "status": r[2] or "",
        "healthy": bool(r[3]),
        "installed": bool(r[4]),
        "credential_id": r[5] or 0,
        "last_seen_at": r[6] or "",
        "probe_status": r[7] or "",
    }


def _heartbeat_snapshot(row: dict, thresholds: dict) -> dict:
    """心跳快照：last_seen_at、距今秒数、阈值、是否超时。"""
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


def _health_snapshot(runtime_id: int, allow_compute: bool) -> dict:
    """只读健康快照（表即缓存；allow_compute=False 不触发现算落表副作用）。"""
    try:
        from src.domains.runtime.engine.health_scorer import get_health_score
        data = get_health_score(runtime_id, allow_compute=allow_compute) or {}
    except Exception as e:  # noqa: BLE001
        log.warning(f"dispatch_decision: health read failed runtime={runtime_id}: {e}")
        data = {}
    return {
        "health_score": data.get("health_score"),
        "total_tasks": data.get("total_tasks"),
        "failed_tasks": data.get("failed_tasks"),
        "failure_rate": data.get("failure_rate"),
        "consecutive_failures": data.get("consecutive_failures"),
        "last_failure_at": data.get("last_failure_at") or "",
        "heartbeat_alive": data.get("heartbeat_alive"),
    }


def evaluate_engine_dispatch(runtime_id: int, thresholds: dict | None = None,
                             allow_compute: bool = False) -> dict:
    """单引擎派发判定明细（只读，不改变派发结果）。

    返回 dict：
    - engine_id / name / eligible；
    - heartbeat {last_seen_at, age_seconds, timeout_seconds, overdue}；
    - reachable；health_score / failure_rate / consecutive_failures / total_tasks；
    - thresholds 快照；matched_rules[]（rule, actual, threshold, gap, unit）；
    - reason_codes[] 与 primary reason_code（空/eligible 表示通过）。
    """
    th = thresholds or dispatch_thresholds()
    rid = int(runtime_id or 0)
    row = _load_engine_row(rid) if rid else None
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
    }
    if not row:
        return base

    from src.domains.runtime.engine.health import engine_health_ok
    heartbeat = _heartbeat_snapshot(row, th)
    reachable = engine_health_ok(
        row.get("credential_id") or 0, row.get("status"), row.get("healthy"),
        row.get("installed"), row.get("last_seen_at"),
        stale_seconds=int(th.get("heartbeat_stale_seconds") or 0))
    health = _health_snapshot(rid, allow_compute)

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
    return base


def evaluate_dispatch_candidates(runtime_ids: list[int], thresholds: dict | None = None,
                                 allow_compute: bool = False) -> list[dict]:
    """批量逐引擎判定明细（保序、去重）。"""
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
    """把单个候选判定压成一行可读文本（错误体/页面共用措辞）。"""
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
    """构造派发失败明细（错误体主体）。

    - candidates：逐引擎判定；
    - reason_codes：去重原因码集合；all_offline：是否**全部**候选都仅因心跳离线；
    - summary：人话摘要——只有全部候选都离线时才出现「全部离线」。
    """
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
    """把失败明细压成错误体单行文本：摘要 + 逐引擎明细。"""
    summary = (detail or {}).get("summary") or fallback
    lines = (detail or {}).get("detail") or ""
    if lines:
        return f"{summary}；候选判定：{lines}"
    return summary


def scene_binding_runtime_ids(scene_id: str, agent_type: str, repo_key: str = "",
                              user_id: int = 0) -> tuple[list[int], str]:
    """解析场景节点绑定的运行时 id（uid 优先，与派发读侧同口径）。

    返回 (runtime_ids, binding_status)。
    """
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
    """场景派发失败明细（调用方在池解析返回 None 后使用）。"""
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