from __future__ import annotations

import hashlib as _hashlib
import time

from src.kernel.config import log

# 管理仓扫描分页批大小（分页游标分批读取，固定命名常量；rationale 见 docs/issue-8322/spec.md「数值出处」）。
_PAGED_SCAN_SIZE = 200


def _record_outcome(provider: str, outcome: str) -> None:
    from src.domains.mgmt.user.webhook_alignment import _record_outcome as _rec
    _rec(provider, outcome)


def _paged_scan(sql: str, params: tuple = (), page_size: int = _PAGED_SCAN_SIZE) -> list[tuple]:
    from src.domains.mgmt.user.db import db, db_lock

    out: list[tuple] = []
    last_key = ""
    while True:
        _sql = sql + (" AND repo_key > ?" if last_key else "") + " ORDER BY repo_key LIMIT ?"
        _args = tuple(params) + ((last_key, page_size) if last_key else (page_size,))
        with db_lock:
            c = db.cursor()
            c.execute(_sql, _args)
            page: list[tuple] = []
            while True:
                row = c.fetchone()
                if not row:
                    break
                page.append(tuple(row))
        if not page:
            break
        out.extend(page)
        last_key = str(page[-1][0] or "")
        if len(page) < page_size or not last_key:
            break
    return out


# webhook 对齐 per-repo 租约与冷却：固定命名常量（项目设计记录 rationale 见 docs/issue-8322/spec.md「数值出处」）。
ALIGN_LEASE_TTL_SECONDS = 300
ALIGN_COOLDOWN_TTL_SECONDS = 900


def _align_lease_ttl() -> int:
    return ALIGN_LEASE_TTL_SECONDS


def _align_cooldown_ttl() -> int:
    return ALIGN_COOLDOWN_TTL_SECONDS


def _provider_of_repo_key(repo_key: str) -> str:
    _rk = str(repo_key or "")
    return _rk.split(":", 1)[0] if ":" in _rk else ""


def _align_key_hash(repo_key: str) -> str:
    return _hashlib.sha256(str(repo_key or "").encode("utf-8")).hexdigest()[:24]


def webhook_align_lease_key(repo_key: str) -> str:
    return f"webhook_align:lease:{_align_key_hash(repo_key)}"


def webhook_align_cooldown_key(repo_key: str) -> str:
    return f"webhook_align:cooldown:{_align_key_hash(repo_key)}"


def _cooldown_active(repo_key: str) -> bool:
    if _align_cooldown_ttl() <= 0:
        return False
    try:
        _key = webhook_align_cooldown_key(repo_key)
        from src.domains.runtime.public import lock_lease_status_any
        row = lock_lease_status_any(_key)
        if not row:
            return False
        expires = (int(row.get("expires_at") or 0) if isinstance(row, dict)
                   else int(row[1] if len(row) > 1 else 0))
        return expires > int(time.time())
    except Exception as exc:
        log.warning(f"webhook alignment: cooldown query failed ({repo_key}): "
                    f"{type(exc).__name__}: {exc}")
        _record_outcome(_provider_of_repo_key(repo_key), "cooldown_query_error")
        return False


def _acquire_align_lease(repo_key: str) -> bool:
    _ttl = _align_lease_ttl()
    if _ttl <= 0:
        return True
    try:
        from src.kernel.lock import acquire_lock
        return bool(acquire_lock(webhook_align_lease_key(repo_key), ttl=_ttl))
    except Exception as exc:
        log.warning(f"webhook alignment: lease acquire failed ({repo_key}): "
                    f"{type(exc).__name__}: {exc}")
        _record_outcome(_provider_of_repo_key(repo_key), "lease_degraded")
        return False


def _renew_align_lease(repo_key: str) -> None:
    _ttl = _align_lease_ttl()
    if _ttl <= 0:
        return
    try:
        from src.kernel.lock import renew_lock
        renew_lock(webhook_align_lease_key(repo_key), ttl=_ttl)
    except Exception as exc:
        log.warning(f"webhook alignment: lease renew failed ({repo_key}): "
                    f"{type(exc).__name__}: {exc}")
        _record_outcome(_provider_of_repo_key(repo_key), "lease_degraded")


def _release_align_lease(repo_key: str) -> None:
    if _align_lease_ttl() <= 0:
        return
    try:
        from src.kernel.lock import release_lock
        release_lock(webhook_align_lease_key(repo_key))
    except Exception as exc:
        log.warning(f"webhook alignment: lease release failed ({repo_key}): "
                    f"{type(exc).__name__}: {exc}")


def _set_align_cooldown(repo_key: str, ttl: int | None = None) -> None:
    _ttl = int(ttl if ttl is not None else _align_cooldown_ttl())
    if _ttl <= 0:
        return
    try:
        from src.kernel.lock import acquire_lock
        acquire_lock(webhook_align_cooldown_key(repo_key), ttl=_ttl)
    except Exception as exc:
        log.warning(f"webhook alignment: cooldown set failed ({repo_key}): "
                    f"{type(exc).__name__}: {exc}")
        _record_outcome(_provider_of_repo_key(repo_key), "cooldown_set_failed")


def _structured_upstream_status(exc) -> int:
    from src.domains.mgmt.vcs.base import structured_http_status
    return structured_http_status(exc)


def _owner_facts_from_maps(repo_key: str, host_uid: str, org_id: str, *,
                           owner_info: dict | None = None,
                           mapped_ids: list[str] | None = None) -> dict:
    if host_uid in ("", "0", "None"):
        host_uid = ""
    effective = host_uid
    if not effective and org_id and owner_info:
        if owner_info.get("is_personal") and owner_info.get("owner_id"):
            effective = str(owner_info["owner_id"])
    mapped = [str(x) for x in (mapped_ids or []) if x]
    cross_org = bool(org_id and mapped and org_id not in mapped)
    if org_id and owner_info and not cross_org:
        _org_owner = str(owner_info.get("org_repo_owner") or "").strip().lower()
        _org_repo = str(owner_info.get("org_repo_name") or "").strip().lower()
        _org_key = str(owner_info.get("org_repo_key") or "").strip().lower()
        try:
            from src.kernel.repo_key import parse_repo_key
            _p, _o, _r = parse_repo_key(repo_key)
        except Exception:
            _p, _o, _r = "", "", ""
        if (_org_owner or _org_repo) and (
                _org_owner != str(_o or "").lower()
                or _org_repo != str(_r or "").lower()):
            cross_org = True
        elif _org_key and str(repo_key or "").lower() != _org_key:
            cross_org = True
    return {"owner_known": bool(effective), "effective_host_user_id": effective,
            "cross_org": cross_org}


def _org_member_ok(uid: str, org_id: str, owner_info: dict | None, *,
                   member_pairs: set[tuple[str, str]] | None = None) -> bool:
    if not uid or not org_id:
        return True
    if owner_info and owner_info.get("is_personal") \
            and str(owner_info.get("owner_id") or "") == uid:
        return True
    if member_pairs is not None:
        return (org_id, uid) in member_pairs
    from src.domains.mgmt.user import org_db as _odb
    return bool(_odb.call_with_strict(_odb.get_member_role, uid, org_id))


def _org_membership_lookup_failed(facts: dict, org_id: str,
                                  owner_info: dict | None, *,
                                  repo_key: str = "",
                                  member_pairs: set[tuple[str, str]] | None = None
                                  ) -> bool:
    if facts.get("lookup_failed") or not facts.get("owner_known") \
            or facts.get("cross_org") or not org_id:
        return False
    try:
        if not _org_member_ok(
                facts["effective_host_user_id"], org_id, owner_info,
                member_pairs=member_pairs):
            facts["cross_org"] = True
        return False
    except Exception as exc:
        log.warning(f"webhook alignment: org membership lookup failed "
                    f"({repo_key}): {exc}")
        return True


def _row_owner_facts(row: dict) -> dict:
    repo_key = str(row.get("repo_key") or "")
    host_uid = str(row.get("host_user_id") or "")
    if host_uid in ("", "0", "None"):
        host_uid = ""
    org_id = str(row.get("org_id") or "")
    info = {}
    lookup_failed = False
    if not host_uid and org_id:
        try:
            from src.domains.mgmt.user import org_db as _odb
            info = _odb.call_with_strict(_odb.get_org_owner_info, org_id) or {}
        except Exception as exc:
            lookup_failed = True
            log.warning(f"webhook alignment: org owner lookup failed ({repo_key}): {exc}")
    mapped = []
    if org_id:
        try:
            from src.domains.mgmt.user import org_db as _odb
            mapped = _odb.call_with_strict(
                _odb.get_org_ids_by_repo_key, repo_key) or []
        except Exception as exc:
            lookup_failed = True
            log.warning(f"webhook alignment: org lookup failed ({repo_key}): {exc}")
    facts = _owner_facts_from_maps(repo_key, host_uid, org_id,
                                   owner_info=info, mapped_ids=mapped)
    if _org_membership_lookup_failed(facts, org_id, info, repo_key=repo_key):
        lookup_failed = True
    facts["lookup_failed"] = lookup_failed
    return facts


def _owner_mode_rows(providers: set[str] | None = None) -> list[dict]:
    from src.domains.mgmt.user import webhook_alignment as _wa
    from src.domains.mgmt.user.repo_manager import (
        get_hosting_provider_config,
        owner_webhook_mode,
        resolve_use_path_b,
    )
    from src.domains.mgmt.user.host_status import TERMINAL
    from src.kernel.repo_key import parse_repo_key

    _terminal_ph = ",".join("?" for _ in TERMINAL)
    raw = _paged_scan(
        "SELECT repo_key, webhook_id, host_status, "
        "COALESCE(host_user_id, ''), COALESCE(org_id, '') "
        "FROM managed_repos "
        "WHERE (COALESCE(webhook_id, 0) > 0 OR COALESCE(host_status, '') = ?) "
        "AND COALESCE(host_status, '') NOT IN (" + _terminal_ph + ") "
        "AND COALESCE(webhook_secret, '') = ''",
        (_wa.PENDING_STATUS, *TERMINAL))
    _parsed: list[tuple] = []
    for item in raw:
        repo_key, hook_id, host_status = item[0], item[1], item[2]
        host_uid = item[3] if len(item) > 3 else ""
        org_id = item[4] if len(item) > 4 else ""
        try:
            provider, owner, repo = parse_repo_key(repo_key)
        except Exception as e:
            log.warning(f"webhook alignment: parse repo_key failed ({repo_key}): {e}")
            continue
        if providers and provider not in providers:
            continue
        _parsed.append((repo_key, int(hook_id or 0), str(host_status or ""),
                        str(host_uid or ""), str(org_id or ""),
                        provider, owner, repo))
    _org_ids = sorted({p[4] for p in _parsed if p[4]})
    _repo_keys = sorted({p[0] for p in _parsed if p[0]})
    _org_info_map = {}
    _org_map = {}
    _owner_prefetch_failed = False
    _member_pairs: set[tuple[str, str]] = set()
    _member_prefetch_failed = False
    if _org_ids:
        try:
            from src.domains.mgmt.user import org_db as _org_db
            if callable(getattr(_org_db, "get_org_owner_info_map", None)):
                _org_info_map = _org_db.call_with_strict(
                    _org_db.get_org_owner_info_map, _org_ids) or {}
        except Exception as exc:
            log.warning(f"webhook alignment: org owner prefetch failed "
                        f"(skip affected personal-org repos): {exc}")
            _org_info_map = {}
            _owner_prefetch_failed = True
    if _repo_keys:
        try:
            from src.domains.mgmt.user import org_db as _org_db
            if callable(getattr(_org_db, "get_org_ids_by_repo_keys", None)):
                _org_map = _org_db.call_with_strict(
                    _org_db.get_org_ids_by_repo_keys, _repo_keys) or {}
        except Exception as exc:
            log.warning(f"webhook alignment: org mapping prefetch failed, "
                        f"skip batch: {exc}")
            return []
    _member_org_ids: set[str] = set()
    _member_uids: set[str] = set()
    for (_rk, _hid, _hs, _hu, _oid, *_rest) in _parsed:
        if not _oid:
            continue
        _eff = _hu
        if not _eff and not _owner_prefetch_failed:
            _info = _org_info_map.get(_oid) or {}
            if _info.get("is_personal") and _info.get("owner_id"):
                _eff = str(_info["owner_id"])
        if _eff and _eff not in ("0", "None"):
            _member_org_ids.add(_oid)
            _member_uids.add(_eff)
    if _member_org_ids and _member_uids:
        try:
            from src.domains.mgmt.user import org_db as _org_db
            if callable(getattr(_org_db, "get_org_member_pairs_map", None)):
                _member_pairs = _org_db.call_with_strict(
                    _org_db.get_org_member_pairs_map,
                    sorted(_member_org_ids), sorted(_member_uids)) or set()
            else:
                _member_prefetch_failed = True
        except Exception as exc:
            log.warning(f"webhook alignment: org member prefetch failed "
                        f"(skip affected org repos): {exc}")
            _member_prefetch_failed = True
    rows: list[dict] = []
    for (repo_key, hook_id, host_status, host_uid, org_id,
         provider, owner, repo) in _parsed:
        facts = _owner_facts_from_maps(
            repo_key, host_uid, org_id,
            owner_info=_org_info_map.get(org_id) if org_id else None,
            mapped_ids=_org_map.get(repo_key))
        if _owner_prefetch_failed and not host_uid and org_id:
            facts["lookup_failed"] = True
        if not facts.get("lookup_failed") and facts.get("owner_known") \
                and not facts.get("cross_org") and org_id:
            _info = _org_info_map.get(org_id) if org_id else None
            if _member_prefetch_failed:
                _personal_ok = bool(
                    _info and _info.get("is_personal")
                    and str(_info.get("owner_id") or "")
                    == str(facts["effective_host_user_id"]))
                if not _personal_ok:
                    facts["lookup_failed"] = True
            elif _org_membership_lookup_failed(
                    facts, org_id, _info, repo_key=repo_key,
                    member_pairs=_member_pairs):
                facts["lookup_failed"] = True
        if facts.get("lookup_failed"):
            log.warning(f"webhook alignment: {repo_key} "
                        f"skipped_reason=ownership_unknown")
        else:
            if facts["cross_org"]:
                log.info(f"webhook alignment: skip {repo_key} skipped_reason=cross_org")
                continue
            if not facts["owner_known"]:
                log.debug(f"webhook alignment: skip {repo_key} skipped_reason=unowned")
                continue
        try:
            cfg = get_hosting_provider_config(provider)
        except Exception as e:
            log.warning(f"webhook alignment: provider config failed ({provider}): {e}")
            continue
        if not owner_webhook_mode(cfg, resolve_use_path_b(cfg, cfg.get("bot_token") or "")):
            continue
        rows.append({"repo_key": repo_key, "provider": provider, "owner": owner,
                     "repo": repo, "hook_id": hook_id, "cfg": cfg,
                     "host_user_id": str(facts.get("effective_host_user_id") or ""),
                     "org_id": org_id, "host_status": host_status,
                     "_owner_facts": facts})
    return rows
