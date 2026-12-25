"""security_rotation.plan — split module (facade: src.kernel.security_rotation)."""
from __future__ import annotations

import copy
import secrets
from datetime import datetime, timedelta

from .contract import DOMAINS, KID_PREFIXES, RotationError, _GENERATE_RETRIES, _iso, log
from .policy import _cleanup_pending_state, _clear_pending, _collect_known_secrets, _parse_rotation_policy, _pending_since_iso, _read_domain_state, _rotation_armed, _secret_keys_raw, _set_pending, _write_domain_fields


def _generate_kid(domain: str, now: datetime, reserved: set[str]) -> str:
    prefix = KID_PREFIXES[domain]
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    for _ in range(_GENERATE_RETRIES):
        kid = f"{prefix}{stamp}{secrets.token_hex(4)}"
        if kid not in reserved:
            return kid
    raise RotationError(f"{domain} 无法生成唯一 kid（重试 {_GENERATE_RETRIES} 次仍冲突）")


def _generate_secret(known: set[str]) -> str:
    for _ in range(_GENERATE_RETRIES):
        candidate = secrets.token_urlsafe(32)
        if not isinstance(candidate, str):
            continue
        if len(candidate) >= 32 and candidate not in known:
            return candidate
    raise RotationError(
        f"无法生成与现有密钥不重复的随机 secret（重试 {_GENERATE_RETRIES} 次；"
        "请检查 secrets.token_urlsafe 是否被替换或现有池异常）")


def _plan_rotate_block(cfg: dict, block: dict, domain: str, now: datetime,
                       policy_domain: dict, *, known: set[str] | None = None) -> dict:
    grace_err = (policy_domain or {}).get("grace_ttl_error") or ""
    if grace_err:
        raise RotationError(grace_err)
    state = _read_domain_state(block, domain)
    if state is None:
        raise RotationError(
            f"{domain} 未配置 config 轮换池（{domain}.secret_keys）："
            "env 回退域不自动转池，手动轮换也要求先配置轮换池")
    if known is None:
        known = _collect_known_secrets(cfg)
    pool, current, retire = state["pool"], state["current"], state["retire"]
    _pending_kid = (state.get("pending") or {}).get("kid")
    if (isinstance(_pending_kid, str) and _pending_kid
            and _pending_kid != current and _pending_kid in pool):
        # 单机原子轮换清理遗留 pending：staged kid 从未签发，直接移除避免孤儿
        pool.pop(_pending_kid, None)
        retire.pop(_pending_kid, None)
    new_kid = _generate_kid(domain, now, set(pool) | set(retire))
    new_secret = _generate_secret(known)
    grace_seconds = policy_domain["grace_seconds"]
    new_retire_at = now + timedelta(seconds=grace_seconds)
    old_retire_at = retire.get(current)
    if old_retire_at is None or old_retire_at < new_retire_at:
        retire[current] = new_retire_at
    pool[new_kid] = new_secret
    _write_domain_fields(block, pool, new_kid, retire)
    block["last_rotated_at"] = _iso(now)
    _clear_pending(block)  # 原子轮换完成，清理任何遗留 pending
    interval_seconds = policy_domain["interval_seconds"]
    return {
        "old_kid": current,
        "new_kid": new_kid,
        "kid_current": new_kid,
        "last_rotated_at": _iso(now),
        "retire_after": {kid: _iso(dt) for kid, dt in retire.items()},
        "next_rotation_at": _iso(now + timedelta(seconds=interval_seconds)),
        "action": "rotated",
        "changed": True,
        "rotated": True,
        "staged": False,
        "finalized": False,
        "baseline": False,
        "pruned": [],
        "pending": False,
        "pending_kid": None,
        "pending_since": None,
        "skipped_reason": None,
    }


def _apply_prune(block: dict, domain: str, state: dict, now: datetime) -> list[str]:
    pool, current, retire = state["pool"], state["current"], state["retire"]
    retirable = sorted(
        kid for kid in pool
        if kid != current and kid in retire and retire[kid] <= now)
    if not retirable:
        return []
    for kid in retirable:
        pool.pop(kid, None)
        retire.pop(kid, None)
    if current not in pool:
        raise RotationError(f"{domain} 内部错误：prune 后 current kid 不在池中")
    _write_domain_fields(block, pool, current, retire)
    return retirable


def _plan_rotate_for_cfg(cfg: dict, domain: str, now: datetime,
                         policy: dict) -> tuple[dict, dict]:
    work = copy.deepcopy(cfg)
    block = work.get(domain)
    if block is None:
        raise RotationError(
            f"{domain} 未配置 config 轮换池（{domain}.secret_keys）："
            "env 回退域不自动转池，手动轮换也要求先配置轮换池")
    if not isinstance(block, dict):
        raise RotationError(f"{domain} 配置块必须是对象")
    info = _plan_rotate_block(work, block, domain, now, policy["domains"][domain])
    _validate_write_config(work, [domain])
    return work, info


def _plan_prune_for_cfg(cfg: dict, domain: str, now: datetime) -> tuple[dict, dict]:
    work = copy.deepcopy(cfg)
    block = work.get(domain)
    base = {"domain": domain, "action": "skipped", "changed": False, "pruned": [],
            "kept": [], "kid_current": "", "retire_after": {}}
    if block is None:
        base["skipped_reason"] = "pool_not_configured"
        return work, base
    if not isinstance(block, dict):
        raise RotationError(f"{domain} 配置块必须是对象")
    raw = block.get("secret_keys")
    if raw is not None and not isinstance(raw, str):
        raise RotationError(f"{domain}.secret_keys 必须是字符串")
    if raw is None or not raw.strip():
        base["skipped_reason"] = "pool_not_configured"
        return work, base
    state = _read_domain_state(block, domain)
    if state is None:
        base["skipped_reason"] = "pool_not_configured"
        return work, base
    pruned = _apply_prune(block, domain, state, now)
    if pruned:
        _validate_write_config(work, [domain])
    retire = state["retire"]
    return work, {
        "domain": domain,
        "action": "pruned" if pruned else "noop",
        "changed": bool(pruned),
        "pruned": pruned,
        "kept": list(state["pool"].keys()),
        "kid_current": state["current"],
        "retire_after": {kid: _iso(dt) for kid, dt in retire.items()},
        "skipped_reason": None,
    }


def _plan_auto_domain(cfg: dict, domain: str, now: datetime,
                      policy_domain: dict) -> dict:
    block = cfg.get(domain)
    if not isinstance(block, dict):
        raise RotationError(f"{domain} 配置块必须是对象")
    state = _read_domain_state(block, domain)
    if state is None:
        raise RotationError(f"{domain} 未配置 config 轮换池（{domain}.secret_keys）")
    known = _collect_known_secrets(cfg)
    interval_seconds = policy_domain["interval_seconds"]
    last = state["last"]
    rotated = False
    baseline = False
    old_kid = None
    new_kid = None
    pruned: list[str] = []
    if last is None:
        baseline = True
        pruned = _apply_prune(block, domain, state, now)
        block["last_rotated_at"] = _iso(now)
        changed = True
    elif now >= last + timedelta(seconds=interval_seconds):
        info = _plan_rotate_block(
            cfg, block, domain, now, policy_domain, known=known)
        rotated = True
        old_kid = info["old_kid"]
        new_kid = info["new_kid"]
        state2 = _read_domain_state(block, domain)
        pruned = _apply_prune(block, domain, state2, now)
        changed = True
    else:
        pruned = _apply_prune(block, domain, state, now)
        changed = bool(pruned)
    final_state = _read_domain_state(block, domain)
    final_last = final_state["last"]
    next_at = (_iso(final_last + timedelta(seconds=interval_seconds))
               if final_last is not None else None)
    action = ("rotated" if rotated else "baseline" if baseline
              else "pruned" if pruned else "noop")
    return {
        "domain": domain,
        "action": action,
        "changed": changed,
        "rotated": rotated,
        "baseline": baseline,
        "staged": False,
        "finalized": False,
        "pending": False,
        "pending_kid": None,
        "pending_since": None,
        "pruned": pruned,
        "old_kid": old_kid,
        "new_kid": new_kid,
        "kid_current": final_state["current"],
        "last_rotated_at": _iso(final_last) if final_last is not None else None,
        "retire_after": {kid: _iso(dt) for kid, dt in final_state["retire"].items()},
        "next_rotation_at": next_at,
    }


def _plan_run_due(cfg: dict, now: datetime) -> tuple[dict, dict, bool]:
    policy = _parse_rotation_policy(cfg)
    details: dict[str, dict] = {}
    if not policy["enabled"]:
        for domain in DOMAINS:
            details[domain] = {
                "domain": domain, "action": "skipped", "changed": False,
                "skipped_reason": "global_disabled",
            }
        return policy, details, False
    any_change = False
    for domain in DOMAINS:
        dp = policy["domains"][domain]
        if not dp["enabled"]:
            details[domain] = {
                "domain": domain, "action": "skipped", "changed": False,
                "skipped_reason": "domain_disabled",
            }
            continue
        if not _secret_keys_raw(cfg, domain):
            details[domain] = {
                "domain": domain, "action": "skipped", "changed": False,
                "skipped_reason": "pool_not_configured",
            }
            continue
        info = _plan_auto_domain(cfg, domain, now, dp)
        details[domain] = info
        if info["changed"]:
            any_change = True
    return policy, details, any_change


def _validate_write_config(cfg: dict, modified_domains: list[str]) -> None:
    """写入前校验：策略结构合法 + 被修改域池/current/运行态时间全部可解析。"""
    _parse_rotation_policy(cfg)
    for domain in modified_domains:
        block = cfg.get(domain)
        if not isinstance(block, dict):
            raise RotationError(f"{domain} 配置块必须是对象")
        state = _read_domain_state(block, domain)
        if state is None:
            raise RotationError(f"{domain} 密钥池缺失（secret_keys 为空）")
        if state["pending"]["invalid"]:
            raise RotationError(state["pending"]["error"] or f"{domain} pending 状态非法")


def _base_domain_info(domain: str, action: str = "noop", **kwargs) -> dict:
    info = {
        "domain": domain,
        "action": action,
        "changed": False,
        "staged": False,
        "finalized": False,
        "rotated": False,
        "baseline": False,
        "pruned": [],
        "orphans": [],
        "old_kid": None,
        "new_kid": None,
        "kid_current": "",
        "last_rotated_at": None,
        "retire_after": {},
        "next_rotation_at": None,
        "pending": False,
        "pending_kid": None,
        "pending_since": None,
        "skipped_reason": None,
        "applied": False,
        "backup_path": None,
        "reload_error": "",
    }
    info.update(kwargs)
    return info


def _pending_is_due(pending: dict, now: datetime, propagation_seconds: float) -> bool:
    if pending.get("since") is None:
        return False
    return pending["since"] + timedelta(seconds=float(propagation_seconds)) <= now


def _shared_pending_info(domain: str, state: dict, pending: dict) -> dict:
    last = state["last"]
    return _base_domain_info(
        domain,
        action="pending",
        old_kid=state["current"],
        new_kid=pending["kid"],
        kid_current=state["current"],
        last_rotated_at=_iso(last) if last is not None else None,
        retire_after={kid: _iso(dt) for kid, dt in state["retire"].items()},
        pending=True,
        pending_kid=pending["kid"],
        pending_since=_pending_since_iso(pending),
    )


def _shared_plan_baseline(work: dict, domain: str, block: dict, state: dict,
                          now: datetime, policy: dict) -> dict:
    dp = policy["domains"][domain]
    pruned = _apply_prune(block, domain, state, now)
    block["last_rotated_at"] = _iso(now)
    final_state = _read_domain_state(block, domain)
    assert final_state is not None
    return _base_domain_info(
        domain,
        action="baseline",
        changed=True,
        baseline=True,
        pruned=pruned,
        kid_current=final_state["current"],
        last_rotated_at=_iso(now),
        retire_after={kid: _iso(dt) for kid, dt in final_state["retire"].items()},
        next_rotation_at=_iso(now + timedelta(seconds=dp["interval_seconds"])),
    )


def _shared_plan_prune_state(work: dict, domain: str, block: dict, state: dict,
                             now: datetime, policy: dict) -> dict:
    dp = policy["domains"][domain]
    pruned = _apply_prune(block, domain, state, now)
    final_state = _read_domain_state(block, domain)
    assert final_state is not None
    pending = state["pending"]
    last = final_state["last"]
    return _base_domain_info(
        domain,
        action="pruned" if pruned else "noop",
        changed=bool(pruned),
        pruned=pruned,
        kept=list(final_state["pool"].keys()),
        kid_current=final_state["current"],
        last_rotated_at=_iso(last) if last is not None else None,
        retire_after={kid: _iso(dt) for kid, dt in final_state["retire"].items()},
        next_rotation_at=(_iso(last + timedelta(seconds=dp["interval_seconds"]))
                          if last is not None else None),
        pending=bool(pending["kid"]),
        pending_kid=pending["kid"],
        pending_since=_pending_since_iso(pending),
    )


def _shared_plan_stage(work: dict, domain: str, block: dict, state: dict,
                       now: datetime, policy: dict) -> dict:
    dp = policy["domains"][domain]
    grace_err = (dp or {}).get("grace_ttl_error") or ""
    if grace_err:
        raise RotationError(grace_err)
    known = _collect_known_secrets(work)
    pool, current, retire = state["pool"], state["current"], state["retire"]
    new_kid = _generate_kid(domain, now, set(pool) | set(retire))
    new_secret = _generate_secret(known)
    pool[new_kid] = new_secret
    _write_domain_fields(block, pool, current, retire,
                         touch_retire=bool(retire) or "retire_after" in block)
    _set_pending(block, new_kid, now, current)
    last = state["last"]
    return _base_domain_info(
        domain,
        action="staged",
        changed=True,
        staged=True,
        old_kid=current,
        new_kid=new_kid,
        kid_current=current,
        last_rotated_at=_iso(last) if last is not None else None,
        retire_after={kid: _iso(dt) for kid, dt in retire.items()},
        next_rotation_at=(_iso(last + timedelta(seconds=dp["interval_seconds"]))
                          if last is not None else None),
        pending=True,
        pending_kid=new_kid,
        pending_since=_iso(now),
    )


def _shared_plan_finalize(work: dict, domain: str, block: dict, state: dict,
                          finalize_at: datetime, policy: dict) -> dict:
    dp = policy["domains"][domain]
    pending = state["pending"]
    pending_kid = pending["kid"]
    old_current = state["current"]
    if not pending_kid:
        raise RotationError(f"{domain} pending_kid 缺失，无法 finalize")
    pool, retire = state["pool"], state["retire"]
    new_retire_at = finalize_at + timedelta(seconds=dp["grace_seconds"])
    existing = retire.get(old_current)
    if existing is None or existing < new_retire_at:
        retire[old_current] = new_retire_at
    _write_domain_fields(block, pool, pending_kid, retire)
    block["last_rotated_at"] = _iso(finalize_at)
    _clear_pending(block)
    state2 = _read_domain_state(block, domain)
    assert state2 is not None
    pruned = _apply_prune(block, domain, state2, finalize_at)
    final_state = _read_domain_state(block, domain)
    assert final_state is not None
    return _base_domain_info(
        domain,
        action="rotated",
        changed=True,
        finalized=True,
        rotated=True,
        old_kid=old_current,
        new_kid=pending_kid,
        kid_current=final_state["current"],
        last_rotated_at=_iso(finalize_at),
        retire_after={kid: _iso(dt) for kid, dt in final_state["retire"].items()},
        next_rotation_at=_iso(finalize_at + timedelta(seconds=dp["interval_seconds"])),
        pruned=pruned,
    )


def _shared_plan(work: dict, domain: str, now: datetime, policy: dict,
                 op: str) -> tuple[str, dict, str | None]:
    """shared 域计划：返回 (kind, info, pending_error)。

    kind: stage（已写 pending 待 finalize）/ done / pending / pending_invalid。
    op: auto / rotate / prune。
    """
    dp = policy["domains"][domain]
    block = work.get(domain)
    if op == "auto":
        if not policy["enabled"]:
            return "done", _base_domain_info(
                domain, action="skipped", skipped_reason="global_disabled"), None
        if not dp["enabled"]:
            return "done", _base_domain_info(
                domain, action="skipped", skipped_reason="domain_disabled"), None
    if block is None:
        if op == "rotate":
            raise RotationError(
                f"{domain} 未配置 config 轮换池（{domain}.secret_keys）："
                "env 回退域不自动转池，手动轮换也要求先配置轮换池")
        return "done", _base_domain_info(
            domain, action="skipped", skipped_reason="pool_not_configured"), None
    if not isinstance(block, dict):
        raise RotationError(f"{domain} 配置块必须是对象")
    raw = block.get("secret_keys")
    if raw is not None and not isinstance(raw, str):
        raise RotationError(f"{domain}.secret_keys 必须是字符串")
    if raw is None or not raw.strip():
        if op == "rotate":
            raise RotationError(
                f"{domain} 未配置 config 轮换池（{domain}.secret_keys）："
                "env 回退域不自动转池，手动轮换也要求先配置轮换池")
        return "done", _base_domain_info(
            domain, action="skipped", skipped_reason="pool_not_configured"), None
    state = _read_domain_state(block, domain)
    if state is None:
        raise RotationError(f"{domain} 未配置 config 轮换池（{domain}.secret_keys）")
    pending = state["pending"]
    if pending["invalid"]:
        orphans = _cleanup_pending_state(block, domain, state)
        err = pending["error"] or f"{domain} pending 状态非法"
        if orphans:
            err = f"{err}；已清理孤儿 key：{','.join(orphans)}"
            log.warning(
                f"security rotation: {domain} pending 非法，已清理孤儿 key：{','.join(orphans)}")
        info = _base_domain_info(
            domain, action="error", pending_kid=pending["kid"],
            pending_since=_pending_since_iso(pending), orphans=orphans)
        return "pending_invalid", info, err
    if op == "prune":
        return "done", _shared_plan_prune_state(work, domain, block, state, now, policy), None
    if pending["kid"] is not None:
        if _pending_is_due(pending, now, policy["propagation_seconds"]):
            info = _shared_plan_finalize(work, domain, block, state, now, policy)
            return "done", info, None
        info = _shared_pending_info(domain, state, pending)
        info["next_rotation_at"] = (
            _iso(state["last"] + timedelta(seconds=dp["interval_seconds"]))
            if state["last"] is not None else None)
        return "pending", info, None
    if op == "rotate":
        return "stage", _shared_plan_stage(work, domain, block, state, now, policy), None
    last = state["last"]
    if last is None:
        return "done", _shared_plan_baseline(work, domain, block, state, now, policy), None
    if now >= last + timedelta(seconds=dp["interval_seconds"]):
        return "stage", _shared_plan_stage(work, domain, block, state, now, policy), None
    return "done", _shared_plan_prune_state(work, domain, block, state, now, policy), None


def _shared_finalize_after_stage(work: dict, domain: str, finalize_at: datetime,
                                 policy: dict, *,
                                 expected_kid: str | None = None
                                 ) -> tuple[str, dict | None, str | None]:
    """阶段2：重读校验 pending；返回 (kind, info, error)，kind=finalize/pending_invalid/missing。

    校验失败时清理孤儿 staged key（pending_kid 与本次 expected_kid，非 current），
    pending_invalid 由调用方写回清理结果后报错；不切换 current。
    """
    block = work.get(domain)
    if not isinstance(block, dict):
        return "missing", None, f"{domain} 配置块已消失，无法 finalize"
    state = _read_domain_state(block, domain)
    if state is None:
        return "missing", None, f"{domain} 密钥池已消失，无法 finalize"
    pending = state["pending"]
    if pending["invalid"]:
        orphans = _cleanup_pending_state(
            block, domain, state, extra_kids=(expected_kid,))
        err = pending["error"] or f"{domain} pending 状态非法"
        if orphans:
            err = f"{err}；已清理孤儿 key：{','.join(orphans)}"
            log.warning(
                f"security rotation: {domain} finalize 前 pending 非法，"
                f"已清理孤儿 key：{','.join(orphans)}")
        return "pending_invalid", None, err
    if pending["kid"] is None:
        if expected_kid and expected_kid in state["pool"] and expected_kid != state["current"]:
            orphans = _cleanup_pending_state(
                block, domain, state, extra_kids=(expected_kid,))
            err = (f"{domain} pending 已消失（pending_kid 缺失），拒绝切换；"
                   f"已清理孤儿 key：{','.join(orphans)}")
            log.warning(
                f"security rotation: {domain} pending 丢失，已清理孤儿 key：{','.join(orphans)}")
            return "pending_invalid", None, err
        return "missing", None, f"{domain} pending 已消失（pending_kid 缺失），拒绝切换"
    if expected_kid is not None and pending["kid"] != expected_kid:
        orphans = _cleanup_pending_state(
            block, domain, state, extra_kids=(expected_kid,))
        err = (f"{domain} pending_kid 与本次 stage 不一致（期望 {expected_kid!r}，"
               f"实际 {pending['kid']!r}），拒绝切换")
        if orphans:
            err = f"{err}；已清理孤儿 key：{','.join(orphans)}"
            log.warning(
                f"security rotation: {domain} pending_kid 不一致，"
                f"已清理孤儿 key：{','.join(orphans)}")
        return "pending_invalid", None, err
    info = _shared_plan_finalize(work, domain, block, state, finalize_at, policy)
    return "finalize", info, None


def _combine_stage_finalize(stage: dict, final: dict, *, dry_run: bool) -> dict:
    info = dict(final)
    info["action"] = "rotated"
    info["changed"] = True
    info["staged"] = True
    info["finalized"] = True
    info["rotated"] = True
    info["old_kid"] = final.get("old_kid") or stage.get("old_kid")
    info["new_kid"] = final.get("new_kid") or stage.get("new_kid")
    if dry_run:
        info["pending"] = False
        info["pending_kid"] = stage.get("new_kid")
        info["pending_since"] = stage.get("pending_since")
    else:
        info["pending"] = False
        info["pending_kid"] = None
        info["pending_since"] = None
    return info


def _shared_auto_has_work(cfg: dict, policy: dict, now: datetime) -> bool:
    """shared 自动运行是否需要写配置（基线/轮换/恢复/prune）；只读预检。"""
    if not _rotation_armed(policy):
        return False
    for domain in DOMAINS:
        dp = policy["domains"][domain]
        if not dp["enabled"]:
            continue
        if not _secret_keys_raw(cfg, domain):
            continue
        block = cfg.get(domain)
        if not isinstance(block, dict):
            raise RotationError(f"{domain} 配置块必须是对象")
        state = _read_domain_state(block, domain)
        if state is None:
            continue
        if state["pending"]["kid"] is not None or state["pending"]["invalid"]:
            return True
        if state["last"] is None:
            return True
        if now >= state["last"] + timedelta(seconds=dp["interval_seconds"]):
            return True
        retire = state["retire"]
        if any(kid != state["current"] and kid in retire and retire[kid] <= now
               for kid in state["pool"]):
            return True
    return False


def _shared_leader_skip_details(cfg: dict, policy: dict) -> dict:
    details: dict[str, dict] = {}
    for domain in DOMAINS:
        dp = policy["domains"][domain]
        if not dp["enabled"]:
            reason = "domain_disabled"
        elif not _secret_keys_raw(cfg, domain):
            reason = "pool_not_configured"
        else:
            reason = "leader_unavailable"
        details[domain] = _base_domain_info(
            domain, action="skipped", skipped_reason=reason, staged=False,
            finalized=False, rotated=False)
    return details
