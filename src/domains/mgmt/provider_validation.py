"""Provider 凭据校验状态机（Worker-pull 延迟校验，文档 §10.22.0 / §10.23.5）。

背景：DevBox 凭据签发不再由 mgmt 直连沙箱平台探活（最后一处白名单已删除）。
签发只落库（``validation_status='pending'``）并立即入队 ``validate_cred``
job；Worker claim 后调用平台只读探活，回报 ok/invalid，服务端在此
推进状态机并决定 Provider 是否可参与任务派发。

状态：
  ``''``         legacy（未登记校验；存量 Provider 视为可用，不伪造「已校验」）
  ``pending``    已落库、等待 Worker 校验（无 Worker 时保持 pending + queued）
  ``validating`` 对外派生态：stored=pending 且存在 ``running`` 的校验 job
  ``valid``      平台只读调用成功
  ``invalid``    平台拒绝（401/403 等）：Provider 保持 disabled，不进 claim 候选

幂等：重复回报（同终态）不改状态、不重复审计；校验 job 本身在
``report_sandbox_probe_job`` 已是终态幂等，这里再兜一层。
"""
from __future__ import annotations

from collections.abc import Callable

from src.kernel.config import log

VALIDATION_UNSET = ""
VALIDATION_PENDING = "pending"
VALIDATION_VALIDATING = "validating"
VALIDATION_VALID = "valid"
VALIDATION_INVALID = "invalid"
#对外展示态（不落库）：存量 ``''`` 表示「未登记校验」，读侧映射为 unknown，
#绝不伪造成 valid（§10.22.0「DevBox 凭据来源抽象」旧数据口径）。
VALIDATION_UNKNOWN = "unknown"

ALL_STATUSES = (VALIDATION_UNSET, VALIDATION_PENDING, VALIDATION_VALIDATING,
                VALIDATION_VALID, VALIDATION_INVALID)
ALL_DISPLAY_STATUSES = (VALIDATION_UNKNOWN, VALIDATION_PENDING, VALIDATION_VALIDATING,
                        VALIDATION_VALID, VALIDATION_INVALID)
#阻断任务派发/非校验 job claim 的状态（validating 只在 running 时派生）。
BLOCKING_STATUSES = (VALIDATION_PENDING, VALIDATION_VALIDATING, VALIDATION_INVALID)
#允许 ``validate_cred`` job 被 claim 的状态。
VALIDATABLE_STATUSES = (VALIDATION_PENDING, VALIDATION_VALIDATING, VALIDATION_UNSET)

EFFECTIVE_BLOCKED_PENDING = "blocked_pending_validation"
EFFECTIVE_BLOCKED_INVALID = "blocked_invalid_credential"
REASON_PENDING = "CREDENTIAL_VALIDATION_PENDING"
REASON_INVALID = "CREDENTIAL_INVALID"

#平台无关的 invalid-cleanup 注册表：``{platform: handler}``。
#handler 契约（平台层实现，通用层只按 Provider 的 platform 查表调用）::
#handler(credential_id: int, *, reclaim: bool) -> dict | None
#- ``reclaim=False``：只探测该凭据在平台侧是否还有「需要回收的东西」，
#无 → ``None``；
#- ``reclaim=True``：尽力回收并返回结果对象（无档案 → ``None``）。
#未注册的 platform = no-op（Cube 等平台不受影响）。这样 provider_validation
#不感知任何平台私有概念，也不直读平台档案字段。
_CLEANUP_HANDLERS: dict[str, Callable[..., dict | None]] = {}


def register_cleanup_handler(platform: str, fn) -> None:
    """按平台注册 invalid-cleanup 处理器（幂等；重复注册后到者生效）。

    ``fn=None`` 用于注销（主要供测试隔离）；未知平台/空平台不注册。
    """
    plat = str(platform or "").strip().lower()
    if not plat:
        return
    if fn is None:
        _CLEANUP_HANDLERS.pop(plat, None)
        return
    _CLEANUP_HANDLERS[plat] = fn


def cleanup_handler(platform: str):
    """按平台取已注册的 cleanup 处理器；未知平台返回 None（no-op）。"""
    return _CLEANUP_HANDLERS.get(str(platform or "").strip().lower())


def normalize_status(raw) -> str:
    """任意 DB 值 → 已知状态；未知值按 legacy 处理（不误判为可用/不可用）。"""
    val = str(raw or "").strip().lower()
    return val if val in ALL_STATUSES else VALIDATION_UNSET


def display_status(raw) -> str:
    """DB 值 → 对外展示态：legacy ``''`` 映射为 ``unknown``（不伪造 valid）。

    ``unknown`` 不进 ``ALL_STATUSES``：它是读侧派生标签，不写回 DB，也不参与
    claim/派发闸门（存量 Provider 的可用性与历史行为一致）。
    """
    return normalize_status(raw) or VALIDATION_UNKNOWN


def block_state(status) -> tuple[str, str]:
    """(effective_state, reason_code)；不阻断返回 ("", "")。"""
    st = normalize_status(status)
    if st in (VALIDATION_PENDING, VALIDATION_VALIDATING):
        return EFFECTIVE_BLOCKED_PENDING, REASON_PENDING
    if st == VALIDATION_INVALID:
        return EFFECTIVE_BLOCKED_INVALID, REASON_INVALID
    return "", ""


def is_blocked_effective(effective_state) -> bool:
    return str(effective_state or "") in (EFFECTIVE_BLOCKED_PENDING,
                                          EFFECTIVE_BLOCKED_INVALID)


def read_states(provider_ids) -> dict[str, dict]:
    """批量读校验状态：``{provider_id: {validation_status, validation_error,
    validated_at, validation_job_active, effective_state, reason}}``。

    ``validating`` 不落库：仅当 Status=pending 且存在 running 校验 job 时派生，
    避免 Worker 丢租约后把状态永久钉在 validating。
    """
    ids = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not ids:
        return {}
    from src.kernel.db_registry import cursor_for

    from datetime import datetime, timezone

    ph = ",".join("?" * len(ids))
    now = datetime.now(timezone.utc).isoformat()
    with cursor_for("mgmt") as c:
        # [P0] running 必须带未过期租约才算活跃：Worker 崩溃/丢租约后 job 行仍是
        # running，旧口径把 validating 永久钉在页面上（并让 revalidate 永远 409）。
        c.execute(
            "SELECT p.id, p.validation_status, p.validation_error, p.validated_at, "
            "  (SELECT COUNT(1) FROM grape_t_sandbox_worker_jobs j "
            "    WHERE j.provider_id=p.id AND j.job_type='validate_cred' "
            "      AND j.status='running' AND j.lease_until<>'' AND j.lease_until > ?) "
            "    AS running_jobs "
            "FROM grape_t_sandbox_provider_config p WHERE p.id IN (" + ph + ")",
            (now,) + tuple(ids))
        rows = c.fetchall() or []
    out: dict[str, dict] = {}
    for pid, raw_status, raw_error, validated_at, running in rows:
        st = normalize_status(raw_status)
        running_n = int(running or 0)
        shown = VALIDATION_VALIDATING if (st == VALIDATION_PENDING and running_n > 0) else st
        effective, reason = block_state(shown)
        out[str(pid)] = {
            "validation_status": shown,
            # 展示态：legacy '' → 'unknown'（不伪造 valid；DB 值不变）。
            "validation_display": display_status(shown),
            "validation_error": str(raw_error or ""),
            "validated_at": str(validated_at or ""),
            "validation_job_active": running_n > 0,
            "effective_state": effective,
            "reason": reason,
        }
    return out


def provider_state(provider_id: str) -> dict:
    """单 Provider 校验状态（缺行 → legacy 空态）。"""
    pid = str(provider_id or "").strip()
    if not pid:
        return {}
    return read_states([pid]).get(pid) or {}


def _fingerprint_of(*values) -> str:
    """配置值 → 稳定短指纹（sha256 前 32 hex）。"""
    import hashlib

    raw = "\x1f".join(str(v or "") for v in values)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def config_fingerprint(provider_id: str, cursor=None) -> str:
    """Provider 接入配置指纹（platform/endpoint/key/extra/凭据）。

    入队时写进 job payload，回报时比对：配置已变的在途 job 结论不得落库。
    读不到行/读失败 → ""（调用方按「无指纹」处理，保持历史兼容）。
    """
    pid = str(provider_id or "").strip()
    if not pid:
        return ""
    from src.kernel.db_registry import cursor_for

    sql = ("SELECT platform, endpoint, api_key_enc, extra_config, runtime_credential_id "
           "FROM grape_t_sandbox_provider_config WHERE id=?")
    try:
        if cursor is not None:
            cursor.execute(sql, (pid,))
            row = cursor.fetchone()
        else:
            with cursor_for("mgmt") as c:
                c.execute(sql, (pid,))
                row = c.fetchone()
    except Exception as e:  # noqa: BLE001 - 指纹不可得不得阻断入队/回报
        log.warning(f"validate_cred: config fingerprint read failed provider={pid}: {e}")
        return ""
    return _fingerprint_of(*(row or ())) if row else ""


def validate_cred_payload(provider_id: str, credential_id: int = 0, cursor=None) -> dict:
    """validate_cred job payload（含 config fingerprint，单一构造口径）。"""
    pid = str(provider_id or "").strip()
    return {"provider_id": pid, "credential_id": int(credential_id or 0),
            "config_fingerprint": config_fingerprint(pid, cursor=cursor)}


def invalidate_stale_jobs(provider_id: str, fingerprint: str) -> int:
    """作废指纹不一致的在途 validate_cred job（配置已变，旧结论不得落库）。

    queued 直接 cancelled；running 也置 cancelled——Worker 迟到的回报在 report 侧
    已是终态幂等（不重复计数），Provider 互斥随之解除，新指纹 job 可立即被领取。
    返回作废条数。
    """
    import json as _json
    from datetime import datetime, timezone

    from src.kernel.db_registry import cursor_for

    pid = str(provider_id or "").strip()
    if not pid:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    n = 0
    with cursor_for("mgmt", write=True) as c:
        c.execute("SELECT id, payload_json, status FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type='validate_cred' "
                  "AND status IN ('queued','running')", (pid,))
        for jid, raw, status in (c.fetchall() or []):
            try:
                payload = _json.loads(raw or "{}")
            except Exception:  # noqa: BLE001 - 脏 payload 视为指纹不一致
                payload = {}
            old_fp = str((payload or {}).get("config_fingerprint") or "")
            if old_fp and old_fp == str(fingerprint or ""):
                continue
            c.execute(
                "UPDATE grape_t_sandbox_worker_jobs SET status='cancelled', claimed_by='', "
                "claim_credential_id=0, lease_until='', finished_at=?, updated_at=?, "
                "error=? WHERE id=? AND status=?",
                (now, now,
                 "config changed while job was in flight; re-queued with new fingerprint",
                 jid, status))
            n += int(c.rowcount or 0)
    if n:
        log.info(f"[validate_cred] cancelled {n} stale job(s) provider={pid} "
                 f"fingerprint={str(fingerprint or '')[:12]}")
    return n


def reusable_validation_job(provider_id: str, fingerprint: str) -> str:
    """可复用的在途 validate_cred job id（同指纹；running 需租约未过期）；无 → ""。"""
    import json as _json
    from datetime import datetime, timezone

    from src.kernel.db_registry import cursor_for

    pid = str(provider_id or "").strip()
    fp = str(fingerprint or "")
    if not pid or not fp:
        return ""
    now = datetime.now(timezone.utc).isoformat()
    with cursor_for("mgmt") as c:
        c.execute("SELECT id, payload_json, status, lease_until "
                  "FROM grape_t_sandbox_worker_jobs WHERE provider_id=? "
                  "AND job_type='validate_cred' AND status IN ('queued','running') "
                  "ORDER BY created_at DESC", (pid,))
        for jid, raw, status, lease in (c.fetchall() or []):
            if str(status) == "running" and (not lease or str(lease) <= now):
                continue  # 租约已过期：不挡新 job
            try:
                payload = _json.loads(raw or "{}")
            except Exception:  # noqa: BLE001
                payload = {}
            if str((payload or {}).get("config_fingerprint") or "") == fp:
                return str(jid)
    return ""


def note_job_terminal_failure(c, provider_id: str, *, error: str = "",
                              now: str = "", attempts: int = 0,
                              fingerprint: str = "") -> bool:
    """validate_cred 终态失败（dead_letter / 不可重试 failed）→ Provider 落可见错误态。

    保持 pending 会让页面永远「待校验」且无人知道 job 已经死掉；这里落 ``invalid``
    + 可见原因（fail-closed，claim 闸门按 invalid 阻断），redrive 校验通过后自动
    回到 valid。``valid``/``invalid`` 不重复改写（幂等，不覆盖已成立的结论）。
    调用方传入当前写事务的游标，与 job 终态同一提交边界。

    [P1] 指纹比对：job 在途期间 Provider 配置可能已换 key/endpoint；旧 job 的
    终态失败不能把「新配置」标成 invalid（那是没被校验过的新配置，标死等于
    永久停摆）。job 带指纹且与当前配置不一致 → 忽略，返回 False。
    """
    pid = str(provider_id or "").strip()
    if not pid:
        return False
    from datetime import datetime, timezone

    if fingerprint:
        _current_fp = config_fingerprint(pid, cursor=c)
        if _current_fp and str(fingerprint) != _current_fp:
            log.warning(f"[validate_cred] stale terminal failure ignored provider={pid} "
                        f"(config changed, job fingerprint mismatch)")
            return False

    _now = str(now or datetime.now(timezone.utc).isoformat())
    _why = f"validate_cred job dead_letter after {int(attempts or 0)} attempts" \
        if attempts else "validate_cred job terminal failure"
    note = f"{_why}: {str(error or '')}"[:512]
    c.execute(
        "UPDATE grape_t_sandbox_provider_config SET validation_status=?, "
        "validation_error=?, validated_at='', updated_at=? "
        "WHERE id=? AND COALESCE(validation_status,'') NOT IN (?, ?)",
        (VALIDATION_INVALID, note, _now, pid, VALIDATION_VALID, VALIDATION_INVALID))
    return int(getattr(c, "rowcount", 0) or 0) > 0


def reset_pending(provider_id: str, error: str = "") -> bool:
    """把 Provider 重置为 pending（重新校验入口）；返回是否发生状态变更。"""
    from datetime import datetime, timezone
    from src.kernel.db_registry import cursor_for

    pid = str(provider_id or "").strip()
    if not pid:
        return False
    now = datetime.now(timezone.utc).isoformat()
    with cursor_for("mgmt", write=True) as c:
        c.execute(
            "UPDATE grape_t_sandbox_provider_config SET validation_status=?, "
            "validation_error=?, validated_at='', updated_at=? "
            "WHERE id=? AND COALESCE(validation_status,'')<>?",
            (VALIDATION_PENDING, str(error or "")[:512], now, pid, VALIDATION_PENDING))
        changed = int(c.rowcount or 0) > 0
    return changed


def mark_credential_ref_invalid(provider_id: str, error: str = "",
                                source: str = "") -> bool:
    """凭据引用失效（悬空 credential / 无 API key）：只写 ``validation_status='invalid'``。

    与 :func:`apply_result` 的区别——这是「拿不到凭据」的配置态，不是平台拒绝：
    - **不动 enabled**：既有任务不被掐断（enabled 语义是"是否参与派发"，由派发侧
      按 validation 状态闸门判定，认证失败不等于立刻关闸）；
    - **不回收平台侧凭据**：没有新结论可回收，误删会扩大故障面；
    - 只清 ``validated_at`` 并留 ``validation_error`` 供页面显示原因。

    幂等：已是 invalid 时不再写行，返回 False。
    """
    from datetime import datetime, timezone
    from src.kernel.db_registry import cursor_for

    pid = str(provider_id or "").strip()
    if not pid:
        return False
    now = datetime.now(timezone.utc).isoformat()
    err = str(error or "")[:512]
    with cursor_for("mgmt", write=True) as c:
        c.execute(
            "UPDATE grape_t_sandbox_provider_config SET validation_status=?, "
            "validation_error=?, validated_at='', updated_at=? "
            "WHERE id=? AND COALESCE(validation_status,'')<>?",
            (VALIDATION_INVALID, err, now, pid, VALIDATION_INVALID))
        changed = int(c.rowcount or 0) > 0
    if changed:
        log.warning(f"validate_cred: credential ref invalid provider={pid} "
                    f"(source={source or 'revalidate'}): {err}")
    return changed


def _record_validation_metric(platform, *, ok: bool, reason: str = "",
                              error: str = "") -> None:
    """A13：Provider 凭据校验结论 → Prometheus（platform/result/reason 三维）。

    收集器唯一定义在 ``src.kernel.sandbox_worker_metrics``，由 observability 注册；
    未安装时该调用是 no-op。``reason`` 用固定枚举（not_found/config_changed/
    idempotent/stale_result/other），其余走 kernel ``normalize_reason`` 归一——
    错误原文、URL、状态码一律不进标签（无界基数）。
    """
    try:
        from src.kernel.sandbox_worker_metrics import record_provider_check

        record_provider_check(platform, ok=ok, reason=reason, error=error)
    except Exception as e:  # noqa: BLE001 - 埋点失败不得改变校验结论
        log.debug(f"credential validation metric skipped: {type(e).__name__}: {e}")


def _run_cleanup(platform: str, credential_id: int, *, reclaim: bool) -> dict | None:
    """调用已注册的平台 cleanup 处理器；未知平台 no-op，异常只留痕不落库。"""
    handler = cleanup_handler(platform)
    cid = int(credential_id or 0)
    if handler is None or cid <= 0:
        return None
    try:
        return handler(cid, reclaim=reclaim)
    except Exception as e:  # noqa: BLE001 - 回收失败不得回滚校验结论
        log.warning(f"validate_cred: cleanup handler failed platform={platform!r} "
                    f"credential={cid}: {e}")
        return None


def _cleanup_pending(platform: str, credential_id: int) -> bool:
    """平台侧是否还有待回收凭据（handler 探测口径；未知平台恒 False）。"""
    return _run_cleanup(platform, credential_id, reclaim=False) is not None


def apply_result(provider_id: str, *, ok: bool, error: str = "",
                 source: str = "worker", actor: str = "",
                 reclaim: bool = False, fingerprint: str = "") -> dict:
    """应用校验结论：ok → valid/enabled；invalid → invalid/disabled（默认保留平台凭据）。

    [P1-2] invalid **默认不永久删**平台侧凭据：invalid 可能只是探活抖动/平台临时
    故障；直接删凭据会造成「凭据已不存在、档案仍指向它」的错位，让
    「revoke 成功 + mint 失败」后的下一次 reissue 再删一次（404）而判失败 →
    409 ``reissue_requires_revoke`` 永久堵死重试。因此默认只落 invalid 状态，
    把回收留给显式吊销/换发（用户/管理员动作）；确需「校验失败即回收」的调用方
    必须显式传 ``reclaim=True``。

    平台差异全部下沉到 :func:`register_cleanup_handler` 注册表：本函数只按
    Provider 的 ``platform`` 查表，未知平台 no-op（Cube 等不受影响）。

    幂等：目标状态已成立时不改行、不重复审计；返回 ``idempotent=True``。
    """
    from datetime import datetime, timezone
    from src.kernel.db_registry import cursor_for

    pid = str(provider_id or "").strip()
    target = VALIDATION_VALID if ok else VALIDATION_INVALID
    if not pid:
        # A13：参数校验失败也是一次「结论被拒」；platform 未知，reason 归 other。
        _record_validation_metric("", ok=False, reason="other")
        return {"provider_id": "", "status": "", "applied": False,
                "error": "provider_id required"}
    now = datetime.now(timezone.utc).isoformat()
    _err = "" if ok else str(error or "")[:512]
    with cursor_for("mgmt", write=True) as c:
        c.execute(
            "SELECT validation_status, enabled, runtime_credential_id, platform, "
            "endpoint, api_key_enc, extra_config "
            "FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        row = c.fetchone()
        if not row:
            _record_validation_metric("", ok=False, reason="not_found")
            return {"provider_id": pid, "status": "", "applied": False,
                    "error": "provider not found"}
        # [P0] 配置在 job 在途期间已变：旧 job 的结论不能背书新配置（新 key/endpoint
        # 未经探活就被标 valid = 假绿）。指纹不一致一律丢弃。
        current_fp = _fingerprint_of(row[3], row[4], row[5], row[6], row[2])
        if fingerprint and str(fingerprint) != current_fp:
            log.warning(f"validate_cred: stale result ignored provider={pid} "
                        f"(config changed, source={source})")
            _record_validation_metric(row[3], ok=False, reason="config_changed")
            return {"provider_id": pid, "status": normalize_status(row[0]),
                    "applied": False, "stale": True, "reason": "config_changed",
                    "credential_id": int(row[2] or 0)}
        current = normalize_status(row[0])
        if current == target:
            # 幂等回放必须返回与首次一致的契约面（additive）：调用方/UI 用
            # relay_key_retained 说明「平台档案仍在」，缺字段会被读成已回收。
            # 判据与 applied 分支同源（invalid + 有可清理档案 + 未要求 reclaim）；
            # reclaim 只在首次生效，回放不重复触碰平台。
            _cred = int(row[2] or 0)
            _plat = str(row[3] or "")
            _retained = bool((not ok) and _cleanup_pending(_plat, _cred)
                             and not reclaim)
            _record_validation_metric(_plat, ok=ok, reason="idempotent")
            return {"provider_id": pid, "status": target, "applied": False,
                    "idempotent": True,
                    "credential_id": _cred,
                    "relay_cleanup": None,
                    "relay_key_retained": _retained,
                    "enabled_untouched": True,
                    "error": _err}
        if current == VALIDATION_VALID and target == VALIDATION_INVALID:
            # 迟到的 invalid 不得把已通过校验的 Provider 降级（旧 job 迟到回报）；
            # 真正的失效走 revalidate：先把状态重置为 pending，再入队新 job。
            log.warning(f"validate_cred: stale invalid ignored provider={pid} "
                        f"(current=valid, source={source})")
            _record_validation_metric(row[3], ok=False, reason="stale_result")
            return {"provider_id": pid, "status": VALIDATION_VALID,
                    "applied": False, "stale": True,
                    "credential_id": int(row[2] or 0)}
        # [P0] enabled 与 validation_status 解耦：派发闸门由 validation_status /
        # claim_eligibility 判定，校验结论不再改写管理员显式设定的 enabled 开关
        # （旧实现 invalid 顺手 enabled=0、valid 又强行拉回 1，会覆盖人工下架）。
        c.execute(
            "UPDATE grape_t_sandbox_provider_config SET validation_status=?, "
            "validation_error=?, validated_at=?, updated_at=? "
            "WHERE id=? AND COALESCE(validation_status,'')<>?",
            (target, _err, now, now, pid, target))
        applied = int(c.rowcount or 0) > 0

    credential_id = int(row[2] or 0)
    platform = str(row[3] or "")
    # A13：结论到达即计数（applied=False 也记：结论有效但状态已成立/被并发改写，
    # 用 reason=idempotent/stale_result 区分，不混进「平台校验失败」）。
    _record_validation_metric(platform, ok=ok, error=_err)
    relay_cleanup = None
    relay_key_retained = False
    # invalid 的清理动作按 Provider 平台路由到注册表：未知平台（如 Cube）no-op，
    # 通用状态机不读任何平台档案字段。返回字段名沿用历史契约（调用方/测试依赖）。
    if not ok and _cleanup_pending(platform, credential_id):
        if reclaim:
            relay_cleanup = _run_cleanup(platform, credential_id, reclaim=True)
            if relay_cleanup is not None:
                log.warning(
                    f"validate_cred: invalid credential provider={pid} "
                    f"credential={credential_id} platform={platform or '-'} "
                    f"cleanup="
                    f"{relay_cleanup.get('status') if isinstance(relay_cleanup, dict) else relay_cleanup}")
            else:
                log.warning(
                    f"validate_cred: invalid credential provider={pid} "
                    f"credential={credential_id} platform={platform or '-'} "
                    f"cleanup=unavailable")
        else:
            # [P1-2] 默认保留：平台档案交给显式吊销/换发做幂等删除。
            relay_key_retained = True
            log.warning(
                f"validate_cred: invalid credential provider={pid} "
                f"credential={credential_id} platform={platform or '-'} "
                f"cleanup=retained (explicit revoke/reissue will reclaim)")

    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit(
            "sandbox_credential_validated" if ok else "sandbox_credential_validation_failed",
            operator_id=str(actor or source)[:64],
            detail={"provider_id": pid, "credential_id": credential_id,
                    "validation_status": target, "source": str(source or "")[:32],
                    "error": _err[:200],
                    "relay_key_retained": relay_key_retained,
                    "relay_cleanup": (relay_cleanup.get("status")
                                      if isinstance(relay_cleanup, dict) else "")})
    except Exception as e:  # noqa: BLE001 - 审计失败不影响校验结论
        log.warning(f"validate_cred audit failed provider={pid}: {e}")

    log.info(f"[credential-validation] provider={pid} status={target} "
             f"source={source or '-'} applied={applied}")
    return {"provider_id": pid, "status": target, "applied": applied,
            "credential_id": credential_id, "relay_cleanup": relay_cleanup,
            "relay_key_retained": relay_key_retained,
            "enabled_untouched": True,
            "error": _err}
