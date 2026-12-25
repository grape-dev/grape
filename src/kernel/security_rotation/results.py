"""security_rotation.results — split module (facade: src.kernel.security_rotation)."""
from __future__ import annotations

from datetime import datetime

from .contract import DOMAINS, _iso
from .plan import _base_domain_info
from .shared import _no_leader_meta


def _rotate_result(path: str, domain: str, now: datetime, dry_run: bool,
                   info: dict, *, applied: bool, backup_path: str | None,
                   reload_error: str, mode: str | None = None,
                   leader: dict | None = None,
                   propagation_seconds: float | None = None) -> dict:
    info = info or {}
    rotated = bool(info.get("rotated"))
    changed = bool(info.get("changed", rotated))
    leader_meta = leader if leader is not None else _no_leader_meta()
    return {
        "ok": True,
        "domain": domain,
        "config_path": path,
        "now": _iso(now),
        "mode": mode,
        "propagation_seconds": propagation_seconds,
        "dry_run": bool(dry_run),
        "changed": changed,
        "applied": bool(applied),
        "action": info.get("action") or ("rotated" if rotated else "noop"),
        "rotated": rotated,
        "staged": bool(info.get("staged")),
        "finalized": bool(info.get("finalized")),
        "pending": bool(info.get("pending")),
        "old_kid": info.get("old_kid"),
        "new_kid": info.get("new_kid"),
        "kid_current": info.get("kid_current") or "",
        "new_kid_current": info.get("kid_current") or "",
        "last_rotated_at": info.get("last_rotated_at"),
        "retire_after": dict(info.get("retire_after") or {}),
        "next_rotation_at": info.get("next_rotation_at"),
        "pending_kid": info.get("pending_kid"),
        "pending_since": info.get("pending_since"),
        "skipped_reason": info.get("skipped_reason"),
        "leader": leader_meta,
        "leader_required": bool(leader_meta.get("required")),
        "leader_acquired": bool(leader_meta.get("acquired")),
        "backup_path": backup_path,
        "reload_error": reload_error,
    }


def _prune_result(path: str, domain: str, now: datetime, dry_run: bool,
                  info: dict, *, applied: bool, backup_path: str | None,
                  reload_error: str, mode: str | None = None,
                  leader: dict | None = None,
                  propagation_seconds: float | None = None) -> dict:
    info = info or {}
    leader_meta = leader if leader is not None else _no_leader_meta()
    return {
        "ok": True,
        "domain": domain,
        "config_path": path,
        "now": _iso(now),
        "mode": mode,
        "propagation_seconds": propagation_seconds,
        "dry_run": bool(dry_run),
        "changed": bool(info.get("changed")),
        "applied": bool(applied),
        "action": info.get("action") or "noop",
        "pruned": list(info.get("pruned") or []),
        "kept": list(info.get("kept") or []),
        "kid_current": info.get("kid_current") or "",
        "retire_after": dict(info.get("retire_after") or {}),
        "pending": bool(info.get("pending")),
        "pending_kid": info.get("pending_kid"),
        "pending_since": info.get("pending_since"),
        "skipped_reason": info.get("skipped_reason"),
        "leader": leader_meta,
        "leader_required": bool(leader_meta.get("required")),
        "leader_acquired": bool(leader_meta.get("acquired")),
        "backup_path": backup_path,
        "reload_error": reload_error,
    }


def _run_due_result(path: str, now: datetime, dry_run: bool, details: dict,
                    changed: bool, config_exists: bool, *, applied: bool = False,
                    backup_path: str | None = None, reload_error: str = "",
                    mode: str | None = None,
                    propagation_seconds: float | None = None,
                    leader: dict | None = None) -> dict:
    for domain in DOMAINS:
        if not isinstance(details.get(domain), dict):
            details[domain] = _base_domain_info(domain)
        detail = details[domain]
        for key, default in (("staged", False), ("finalized", False),
                             ("pending", False), ("pending_kid", None),
                             ("pending_since", None), ("changed", False),
                             ("rotated", False), ("baseline", False),
                             ("pruned", [])):
            detail.setdefault(key, default)
    rotated = [d for d in DOMAINS if details.get(d, {}).get("rotated")]
    baselined = [d for d in DOMAINS if details.get(d, {}).get("baseline")]
    staged = [d for d in DOMAINS if details.get(d, {}).get("staged")]
    finalized = [d for d in DOMAINS if details.get(d, {}).get("finalized")]
    pruned = {d: details[d]["pruned"] for d in DOMAINS
              if details.get(d, {}).get("pruned")}
    skipped = {d: details[d]["skipped_reason"] for d in DOMAINS
               if details.get(d, {}).get("action") == "skipped"}
    pending = {
        d: {"kid": details[d].get("pending_kid"),
            "since": details[d].get("pending_since")}
        for d in DOMAINS if details.get(d, {}).get("pending")
    }
    changed_domains = [d for d in DOMAINS if details.get(d, {}).get("changed")]
    leader_meta = leader if leader is not None else _no_leader_meta()
    return {
        "ok": True,
        "config_path": path,
        "config_exists": bool(config_exists),
        "now": _iso(now),
        "mode": mode,
        "propagation_seconds": propagation_seconds,
        "dry_run": bool(dry_run),
        "changed": bool(changed),
        "applied": bool(applied),
        "rotated": rotated,
        "baselined": baselined,
        "staged": staged,
        "finalized": finalized,
        "pending": pending,
        "pruned": pruned,
        "skipped": skipped,
        "changed_domains": changed_domains,
        "leader": leader_meta,
        "leader_required": bool(leader_meta.get("required")),
        "leader_acquired": bool(leader_meta.get("acquired")),
        "domains": details,
        "backup_path": backup_path,
        "reload_error": reload_error,
    }
