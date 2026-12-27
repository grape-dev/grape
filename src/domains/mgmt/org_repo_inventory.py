from __future__ import annotations

import math
import os
import threading
from datetime import datetime, timezone

from src.domains.mgmt.user.org_db import db as org_db
from src.domains.mgmt.user.org_db import db_lock as org_db_lock
from src.domains.mgmt.user.org_db import get_org, is_org_personal
from src.kernel.config import log
from src.kernel.repo_key import parse_repo_key, to_repo_key

SYNC_TABLE = "grape_t_org_repo_sync"

STATUS_NONE = "none"
STATUS_OK = "ok"
STATUS_PARTIAL = "partial"
STATUS_TRUNCATED = "truncated"
STATUS_EMPTY = "empty"
STATUS_PERMISSION_DENIED = "permission_denied"
STATUS_NAMESPACE_UNRESOLVED = "namespace_unresolved"
STATUS_UNSUPPORTED = "unsupported_provider"
STATUS_MISSING_CREDENTIAL = "missing_credential"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

_FRESH_STATUSES = frozenset({STATUS_OK, STATUS_TRUNCATED, STATUS_EMPTY})

_BACKOFF_STATUSES = frozenset({
    STATUS_PARTIAL, STATUS_PERMISSION_DENIED, STATUS_FAILED,
    STATUS_MISSING_CREDENTIAL, STATUS_NAMESPACE_UNRESOLVED,
})

REASON_PAGE_LIMIT = "PAGE_LIMIT_TRUNCATED"
REASON_PAGE_SIZE_MISMATCH = "PAGE_SIZE_MISMATCH"
REASON_ORG_NAMESPACE_EMPTY = "ORG_NAMESPACE_EMPTY"
REASON_ORG_NAMESPACE_UNRESOLVED = "ORG_NAMESPACE_UNRESOLVED"
REASON_ORG_NAMESPACE_NOT_ORG = "ORG_NAMESPACE_NOT_ORG"
REASON_UPSTREAM_403 = "UPSTREAM_403"
REASON_UPSTREAM_404 = "UPSTREAM_404"
REASON_UPSTREAM_ERROR = "UPSTREAM_ERROR"
REASON_UNSUPPORTED_PROVIDER = "UNSUPPORTED_PROVIDER"
REASON_MISSING_CREDENTIAL = "MISSING_CREDENTIAL"
REASON_ORG_PERSONAL = "ORG_PERSONAL"
REASON_ORG_NOT_FOUND = "ORG_NOT_FOUND"

_DEFAULT_PAGE_SIZE = 100
_DEFAULT_MAX_PAGES = 40
_DEFAULT_TTL_SECONDS = 6 * 3600
_DEFAULT_FAILURE_BACKOFF_SECONDS = 300

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
_INFLIGHT: set[str] = set()
_INFLIGHT_GUARD = threading.Lock()
_ENSURED_DB_KEYS: set[tuple] = set()
_ENSURE_LOCK = threading.Lock()



def _env_int(name: str, default: int, *, low: int, high: int) -> int:
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if value < low:
        return low
    return min(value, high)


def page_size() -> int:
    return _env_int("ORG_REPO_INVENTORY_PAGE_SIZE", _DEFAULT_PAGE_SIZE, low=1, high=100)


def max_pages() -> int:
    return _env_int("ORG_REPO_INVENTORY_MAX_PAGES", _DEFAULT_MAX_PAGES, low=1, high=200)


def ttl_seconds() -> int:
    return _env_int("ORG_REPO_INVENTORY_TTL_SECONDS", _DEFAULT_TTL_SECONDS,
                    low=0, high=7 * 24 * 3600)


def failure_backoff_seconds() -> int:
    return _env_int("ORG_REPO_INVENTORY_FAILURE_BACKOFF_SECONDS",
                    _DEFAULT_FAILURE_BACKOFF_SECONDS, low=0, high=7 * 24 * 3600)


def _env_float(name: str, default: float, *, low: float, high: float) -> float:
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    if value < low:
        return low
    return min(value, high)


def lock_timeout_seconds() -> float:
    return _env_float("ORG_REPO_INVENTORY_LOCK_TIMEOUT_SECONDS", 1.0, low=0.1, high=60.0)


def backfill_limit() -> int:
    return _env_int("ORG_REPO_INVENTORY_BACKFILL_LIMIT", 3, low=1, high=50)


def backfill_min_age_seconds() -> int:
    return _env_int("ORG_REPO_INVENTORY_BACKFILL_MIN_AGE_SECONDS", 600,
                    low=0, high=7 * 24 * 3600)



def _org_lock(org_id: str) -> threading.Lock:
    key = str(org_id)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


def _try_begin(org_id: str) -> bool:
    key = str(org_id)
    with _INFLIGHT_GUARD:
        if key in _INFLIGHT:
            return False
        _INFLIGHT.add(key)
        return True


def _end(org_id: str) -> None:
    with _INFLIGHT_GUARD:
        _INFLIGHT.discard(str(org_id))


def is_syncing(org_id: str) -> bool:
    with _INFLIGHT_GUARD:
        return str(org_id) in _INFLIGHT


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")



def _db_identity() -> tuple:
    return (
        os.environ.get("DEVOPS_DB_PATH", ""),
        os.environ.get("GRAPE_DSN_MGMT", ""),
        os.environ.get("DEVOPS_DB_BACKEND", ""),
    )


def ensure_sync_table() -> None:
    key = _db_identity()
    if key in _ENSURED_DB_KEYS:
        return
    try:
        from src.kernel import table_ownership as _own

        if _own.should_skip(SYNC_TABLE):
            _ENSURED_DB_KEYS.add(key)
            return
    except Exception as exc:
        log.debug(f"org_repo_inventory ownership guard unavailable: {exc}")
    from src.domains.mgmt.migrations.org_repo_sync_table import (
        ensure_org_repo_sync_table,
    )

    with _ENSURE_LOCK:
        if key in _ENSURED_DB_KEYS:
            return
        ensure_org_repo_sync_table()
        _ENSURED_DB_KEYS.add(key)


def _row_to_state(row, cols) -> dict:
    data = dict(zip(cols, row))
    return {
        "org_id": str(data.get("org_id") or ""),
        "provider": str(data.get("provider") or ""),
        "namespace_owner": str(data.get("namespace_owner") or ""),
        "status": str(data.get("status") or STATUS_NONE),
        "reason_code": str(data.get("reason_code") or ""),
        "reason": str(data.get("reason") or ""),
        "fetched": int(data.get("fetched") or 0),
        "merged": int(data.get("merged") or 0),
        "created": int(data.get("created") or 0),
        "pages": int(data.get("pages") or 0),
        "truncated": bool(int(data.get("truncated") or 0)),
        "synced_at": str(data.get("synced_at") or ""),
        "last_error": str(data.get("last_error") or ""),
        "updated_at": str(data.get("updated_at") or ""),
    }


def get_sync_state(org_id: str) -> dict:
    ensure_sync_table()
    with org_db_lock:
        c = org_db.cursor()
        c.execute(
            "SELECT org_id, provider, namespace_owner, status, reason_code, reason, "
            "fetched, merged, created, pages, truncated, synced_at, last_error, updated_at "
            f"FROM {SYNC_TABLE} WHERE org_id=?",
            (str(org_id),),
        )
        row = c.fetchone()
        if not row:
            return {}
        cols = [d[0] for d in c.description]
    return _row_to_state(row, cols)


def _write_sync_state(org_id: str, **fields) -> dict:
    ensure_sync_table()
    allowed = ("provider", "namespace_owner", "status", "reason_code", "reason",
               "fetched", "merged", "created", "pages", "truncated", "synced_at",
               "last_error")
    values = {k: v for k, v in fields.items() if k in allowed}
    with org_db_lock:
        c = org_db.cursor()
        row = c.execute(
            f"SELECT org_id FROM {SYNC_TABLE} WHERE org_id=?", (str(org_id),),
        ).fetchone()
        if row is None:
            cols = ["org_id"] + list(values.keys())
            placeholders = ", ".join("?" * len(cols))
            c.execute(
                f"INSERT INTO {SYNC_TABLE} ({', '.join(cols)}) VALUES ({placeholders})",
                (str(org_id), *values.values()),
            )
        else:
            if values:
                assignments = ", ".join(f"{k}=?" for k in values)
                c.execute(
                    f"UPDATE {SYNC_TABLE} SET {assignments}, updated_at=datetime('now') "
                    "WHERE org_id=?",
                    (*values.values(), str(org_id)),
                )
        org_db.commit()
    return get_sync_state(org_id)


def _is_fresh(state: dict, *, ttl: "int | None" = None) -> bool:
    if not state:
        return False
    status = str(state.get("status") or STATUS_NONE)
    if status == STATUS_EMPTY:
        status = STATUS_OK
    if status not in _FRESH_STATUSES:
        return False
    synced_at = str(state.get("synced_at") or "")
    if not synced_at:
        return False
    window = ttl_seconds() if ttl is None else max(0, int(ttl))
    if window <= 0:
        return False
    try:
        stamp = datetime.fromisoformat(synced_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - stamp).total_seconds()
    return age <= window


def _in_backoff(state: dict) -> bool:
    if not state or str(state.get("status") or "") not in _BACKOFF_STATUSES:
        return False
    updated_at = str(state.get("updated_at") or "")
    if not updated_at:
        return False
    window = failure_backoff_seconds()
    if window <= 0:
        return False
    try:
        stamp = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds() < window



def _owner_account(org: dict) -> tuple[str, str, str]:
    owner_id = str(org.get("owner_id") or "").strip()
    username = f"user-{owner_id}" if owner_id else ""
    login_provider = ""
    try:
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id

        account = get_grape_account_by_id(owner_id) or {}
        username = str(account.get("username") or username)
        login_provider = str(account.get("login_provider") or "")
    except Exception as exc:
        log.debug(f"org_repo_inventory account lookup failed org={org.get('id')}: {exc}")
    return owner_id, username, login_provider


def resolve_provider(org: dict) -> str:
    configured = str(org.get("org_repo_provider") or "").strip().lower()
    if configured:
        return configured
    provider, _owner, _repo = parse_repo_key(str(org.get("org_repo_key") or ""))
    return str(provider or "").strip().lower()


def resolve_namespace(org: dict, provider: str, token: str) -> tuple[str, str, str]:
    configured = str(org.get("org_repo_owner") or "").strip()
    if configured:
        return configured, "", ""
    _provider, owner, _repo = parse_repo_key(str(org.get("org_repo_key") or ""))
    owner = str(owner or "").strip()
    if owner:
        return owner, "", ""
    slug = str(org.get("slug") or "").strip().lower()
    if slug and token and provider:
        try:
            from src.domains.mgmt.user.namespaces import list_org_namespaces

            for ref in list_org_namespaces(provider, token) or []:
                path = str(getattr(ref, "path", "") or "").strip()
                name = str(getattr(ref, "name", "") or "").strip()
                if path and (path.lower() == slug or name.lower() == slug):
                    return path, "", ""
        except Exception as exc:
            log.warning(
                f"org_repo_inventory namespace lookup failed org={org.get('id')}: {exc}")
    return "", REASON_ORG_NAMESPACE_UNRESOLVED, (
        "无法确定该组织对应的 VCS 组织命名空间：请先在组织设置里绑定一个组织仓库"
        "（或指定组织空间），再重新同步组织仓库清单。"
    )


def _resolve_token(org: dict, provider: str) -> tuple[str, str, str]:
    if not provider:
        return "", REASON_MISSING_CREDENTIAL, (
            "无法确定组织所用的代码平台：请在组织设置里指定组织仓库平台后重试。")
    _uid, username, _login_provider = _owner_account(org)
    try:
        from src.api.deps import get_user_token_for

        token = get_user_token_for(username, user_id=_uid, provider=provider) or ""
    except Exception as exc:
        log.warning(f"org_repo_inventory token lookup failed org={org.get('id')}: {exc}")
        token = ""
    if token:
        return token, "", ""
    return "", REASON_MISSING_CREDENTIAL, (
        f"组织 {provider} 凭据不可用（组织所有者未绑定或凭据已过期）："
        "请让组织所有者重新绑定代码平台账号后重试，否则无法枚举组织下全部仓库。")



def _reason_for_upstream(exc: Exception) -> tuple[str, str, str]:
    code = 0
    try:
        code = int(getattr(exc, "status_code", 0) or 0)
    except (TypeError, ValueError):
        code = 0
    if code == 403:
        return (STATUS_PERMISSION_DENIED, REASON_UPSTREAM_403,
                "代码平台拒绝访问该组织仓库列表（403）：当前凭据在组织中权限不足"
                "（需要组织成员/管理员）。请在平台上确认权限后重新同步。")
    if code == 404:
        return (STATUS_NAMESPACE_UNRESOLVED, REASON_UPSTREAM_404,
                "代码平台返回 404：该组织命名空间不存在或当前凭据不可见。"
                "请确认组织名称/载体空间配置后重新同步。")
    if code == 401:
        return (STATUS_MISSING_CREDENTIAL, REASON_MISSING_CREDENTIAL,
                "代码平台凭据已失效（401）：请让组织所有者重新绑定账号后重新同步。")
    text = str(exc)[:300]
    return (STATUS_FAILED, REASON_UPSTREAM_ERROR,
            f"拉取组织仓库列表失败：{text or '上游异常'}")


def discover_org_repos(provider: str, owner: str, token: str, *,
                       page_size_override: "int | None" = None,
                       max_pages_override: "int | None" = None) -> dict:
    from src.domains.mgmt.vcs import create_provider

    size = max(1, min(int(page_size_override or page_size()), 100))
    pages_limit = max(1, int(max_pages_override or max_pages()))
    result = {"status": STATUS_FAILED, "reason_code": "", "reason": "",
              "repos": [], "pages": 0, "fetched": 0, "truncated": False, "error": ""}
    try:
        port = create_provider(provider)
    except Exception as exc:
        result.update(status=STATUS_UNSUPPORTED, reason_code=REASON_UNSUPPORTED_PROVIDER,
                      reason=f"暂不支持枚举 {provider or '未知'} 平台的组织仓库：{exc}",
                      error=str(exc))
        return result

    repos: list[dict] = []
    seen: set[str] = set()
    truncated = False
    pages = 0
    total_reported = 0
    failed: "tuple[str, str, str] | None" = None
    for page in range(1, pages_limit + 1):
        try:
            payload = port.list_namespace_repos(token, owner, page=page, per_page=size)
        except Exception as exc:
            failed = _reason_for_upstream(exc)
            break
        if isinstance(payload, dict) and payload.get("error"):
            code = str(payload.get("error") or "")
            if code == "unsupported_provider":
                result.update(
                    status=STATUS_UNSUPPORTED,
                    reason_code=REASON_UNSUPPORTED_PROVIDER,
                    reason=f"暂不支持枚举 {provider} 平台的组织仓库（该平台未提供命名空间"
                           "仓库清单端口）。",
                    error=code, pages=pages, fetched=len(repos))
                return result
            failed = (STATUS_FAILED, REASON_UPSTREAM_ERROR,
                      f"拉取组织仓库列表失败：{code}")
            break
        items = list((payload or {}).get("items") or [])
        pages = page
        try:
            payload_total = int((payload or {}).get("total") or 0)
        except (TypeError, ValueError):
            payload_total = 0
        if payload_total > total_reported:
            total_reported = payload_total
        new_count = 0
        for item in items:
            full_name = str((item or {}).get("full_name") or "").strip()
            if not full_name or "/" not in full_name:
                path = str((item or {}).get("path") or (item or {}).get("name") or "").strip()
                if not path:
                    continue
                full_name = f"{owner}/{path}"
            repo_key = str((item or {}).get("repo_key") or "").strip() or to_repo_key(
                full_name, provider=provider)
            if not repo_key or repo_key in seen:
                continue
            seen.add(repo_key)
            new_count += 1
            repos.append({
                "repo_key": repo_key,
                "full_name": full_name,
                "name": full_name.split("/", 1)[1] if "/" in full_name else full_name,
                "private": bool((item or {}).get("private"))
                or str((item or {}).get("visibility") or "").strip().lower() == "private",
            })
        if total_reported and len(repos) >= total_reported:
            break
        if not items:
            break
        if len(items) < size:
            if total_reported and len(repos) < total_reported and new_count:
                continue
            break
        if page == pages_limit:
            truncated = True
    total = {"status": STATUS_OK, "reason_code": "", "reason": "",
             "repos": repos, "pages": pages, "fetched": len(repos),
             "truncated": truncated, "error": ""}
    if failed is not None:
        status, reason_code, reason = failed
        if repos:
            total.update(status=STATUS_PARTIAL, reason_code=reason_code,
                         reason=f"已同步 {len(repos)} 个仓库，但拉取未完成：{reason}",
                         error=reason)
        else:
            total.update(status=status, reason_code=reason_code, reason=reason,
                         error=reason)
        return total
    if truncated:
        total.update(
            status=STATUS_TRUNCATED,
            reason_code=REASON_PAGE_LIMIT,
            reason=f"组织仓库数超过分页上限（{pages_limit} 页 × {size} 条），"
                   "清单可能不完整：请提高 ORG_REPO_INVENTORY_MAX_PAGES 后重新同步。")
    elif total_reported and len(repos) < total_reported:
        total.update(
            status=STATUS_PARTIAL,
            reason_code=REASON_PAGE_SIZE_MISMATCH,
            truncated=True,
            reason=(f"上游报告共 {total_reported} 个仓库，本次仅取到 {len(repos)} 个："
                    "上游可能钳制了页大小或分页提前结束，清单不完整。"
                    "请稍后重新同步；必要时调小 ORG_REPO_INVENTORY_PAGE_SIZE。"))
    elif not repos:
        total.update(status=STATUS_EMPTY, reason_code=REASON_ORG_NAMESPACE_EMPTY,
                     reason="同步成功，但该组织命名空间下没有当前凭据可见的仓库"
                            "（若确认平台上有仓库，请检查凭据权限后重新同步）。")
    return total



def _empty_state(org_id: str) -> dict:
    return {
        "org_id": str(org_id), "provider": "", "namespace_owner": "",
        "status": STATUS_NONE, "reason_code": "", "reason": "",
        "fetched": 0, "merged": 0, "created": 0, "pages": 0, "truncated": False,
        "synced_at": "", "last_error": "", "updated_at": "",
    }


def sync_org_inventory(org_id: str, *, actor_id: str = "", trigger: str = "manual",
                       force: bool = False) -> dict:
    org = get_org(org_id)
    if not org:
        state = _write_sync_state(
            org_id, status=STATUS_FAILED, reason_code=REASON_ORG_NOT_FOUND,
            reason="组织不存在")
        return {**state, "cached": False, "busy": False, "synced": False}
    if is_org_personal(org_id):
        state = _write_sync_state(
            org_id, status=STATUS_SKIPPED, reason_code=REASON_ORG_PERSONAL,
            reason="个人空间不做组织仓库枚举")
        return {**state, "cached": False, "busy": False, "synced": False}

    current = get_sync_state(org_id)
    if not force and _is_fresh(current):
        return {**current, "cached": True, "busy": False, "synced": False}
    if not force and _in_backoff(current):
        return {**current, "cached": True, "busy": False, "synced": False,
                "backoff": True}

    if not _try_begin(org_id):
        return {**(current or _empty_state(org_id)), "cached": bool(current),
                "busy": True, "synced": False}
    lock = _org_lock(org_id)
    acquired = lock.acquire(timeout=lock_timeout_seconds())
    if not acquired:
        _end(org_id)
        return {**(current or _empty_state(org_id)), "cached": bool(current),
                "busy": True, "synced": False}
    try:
        provider = resolve_provider(org)
        token, reason_code, reason = _resolve_token(org, provider)
        if not token:
            owner = str(org.get("org_repo_owner") or "").strip()
            state = _write_sync_state(
                org_id, provider=provider, namespace_owner=owner,
                status=STATUS_MISSING_CREDENTIAL, reason_code=reason_code,
                reason=reason, last_error=reason)
            log.warning(f"org_repo_inventory sync skipped org={org_id}: {reason_code}")
            return {**state, "cached": False, "busy": False, "synced": False}

        namespace, ns_code, ns_reason = resolve_namespace(org, provider, token)
        if not namespace:
            state = _write_sync_state(
                org_id, provider=provider, status=STATUS_NAMESPACE_UNRESOLVED,
                reason_code=ns_code, reason=ns_reason, last_error=ns_reason)
            log.warning(f"org_repo_inventory namespace unresolved org={org_id}: {ns_code}")
            return {**state, "cached": False, "busy": False, "synced": False}

        discovery = discover_org_repos(provider, namespace, token)
        merged = {"created": 0, "existing": 0, "total": 0}
        if discovery.get("repos"):
            from src.domains.mgmt.org_repo_map import ensure_repo_entries

            merged = ensure_repo_entries(org_id, discovery.get("repos") or [])
        status = str(discovery.get("status") or STATUS_FAILED)
        success = status in (STATUS_OK, STATUS_TRUNCATED, STATUS_EMPTY, STATUS_PARTIAL)
        fields: dict = {
            "provider": provider,
            "namespace_owner": namespace,
            "status": status,
            "reason_code": str(discovery.get("reason_code") or ""),
            "reason": str(discovery.get("reason") or ""),
            "last_error": str(discovery.get("error") or ""),
        }
        if success:
            fields.update(
                fetched=int(discovery.get("fetched") or 0),
                merged=int(merged.get("total") or 0),
                created=int(merged.get("created") or 0),
                pages=int(discovery.get("pages") or 0),
                truncated=1 if discovery.get("truncated") else 0,
                synced_at=_utc_now(),
            )
        state = _write_sync_state(org_id, **fields)
        log.info(
            f"org_repo_inventory synced org={org_id} trigger={trigger} actor={actor_id} "
            f"status={status} fetched={discovery.get('fetched')} "
            f"merged={merged.get('total')} created={merged.get('created')} "
            f"truncated={discovery.get('truncated')}")
        return {**state, "cached": False, "busy": False, "synced": True}
    except Exception as exc:
        message = str(exc)[:500]
        log.warning(f"org_repo_inventory sync failed org={org_id}: {message}")
        try:
            state = _write_sync_state(
                org_id, status=STATUS_FAILED, reason_code=REASON_UPSTREAM_ERROR,
                reason=f"同步组织仓库清单失败：{message}", last_error=message)
        except Exception:
            state = _empty_state(org_id)
            state.update(status=STATUS_FAILED, reason_code=REASON_UPSTREAM_ERROR,
                         reason=f"同步组织仓库清单失败：{message}")
        return {**state, "cached": False, "busy": False, "synced": False}
    finally:
        if acquired:
            lock.release()
        _end(org_id)


def schedule_inventory_sync(org_id: str, *, actor_id: str = "",
                            trigger: str = "auto", delay: float = 0.0) -> None:
    def _run():
        if delay:
            import time as _time

            _time.sleep(max(0.0, float(delay)))
        try:
            sync_org_inventory(org_id, actor_id=actor_id, trigger=trigger, force=True)
        except Exception as exc:
            log.warning(f"org_repo_inventory background sync failed org={org_id}: {exc}")

    threading.Thread(target=_run, name=f"org-repo-inventory-{org_id}",
                     daemon=True).start()


def maybe_sync_inventory(org_id: str, *, refresh: bool = False) -> dict:
    state = get_sync_state(org_id)
    if refresh:
        state = sync_org_inventory(org_id, trigger="refresh", force=True)
        return {"state": state, "pending": False}
    if _is_fresh(state):
        return {"state": state, "pending": False}
    if is_syncing(org_id):
        return {"state": state, "pending": True}
    if _in_backoff(state):
        return {"state": state, "pending": False, "backoff": True}
    schedule_inventory_sync(org_id, trigger="lazy")
    return {"state": state, "pending": True}


def backfill_org_inventories(
    limit: int | None = None,
    min_age_seconds: int | None = None,
) -> int:
    limit = max(1, min(int(limit if limit is not None else backfill_limit()), 50))
    min_age_seconds = int(
        min_age_seconds if min_age_seconds is not None else backfill_min_age_seconds())
    try:
        with org_db_lock:
            rows = org_db.cursor().execute(
                "SELECT id FROM organization "
                "WHERE COALESCE(is_personal,0)=0 AND provision_status='ready' "
                "ORDER BY updated_at ASC LIMIT ?",
                (limit * 10,),
            ).fetchall()
    except Exception as exc:
        log.warning(f"backfill_org_inventories query failed: {exc}")
        return 0
    picked: list[str] = []
    now = datetime.now(timezone.utc)
    for row in rows:
        org_id = str(row[0] or "")
        if not org_id:
            continue
        if is_syncing(org_id):
            continue
        state = get_sync_state(org_id)
        if _is_fresh(state):
            continue
        updated = str(state.get("updated_at") or "")
        if updated:
            try:
                stamp = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                if (now - stamp).total_seconds() < max(0, int(min_age_seconds)):
                    continue
            except ValueError:
                pass
        picked.append(org_id)
        if len(picked) >= limit:
            break
    for org_id in picked:
        schedule_inventory_sync(org_id, trigger="backfill")
    if picked:
        log.info(f"org_repo_inventory backfill scheduled: {len(picked)} org(s)")
    return len(picked)



def list_inventory_repos(org_id: str) -> list[dict]:
    from src.domains.mgmt.org_repo_map import list_map_identities

    out = []
    for row in list_map_identities(org_id) or []:
        key = str(row.get("repo_key") or "")
        if not key:
            continue
        out.append({
            "repo_key": key,
            "full_name": str(row.get("full_name") or key.split(":", 1)[-1]),
            "status": str(row.get("status") or STATUS_NONE),
            "is_org_repo": bool(row.get("is_org_repo")),
        })
    out.sort(key=lambda x: (x.get("full_name") or x.get("repo_key") or ""))
    return out


def inventory_summary(org_id: str, *, state: "dict | None" = None) -> dict:
    state = get_sync_state(org_id) if state is None else state
    if not state:
        state = _empty_state(org_id)
    return {
        "status": state.get("status") or STATUS_NONE,
        "reason_code": state.get("reason_code") or "",
        "reason": state.get("reason") or "",
        "fetched": int(state.get("fetched") or 0),
        "merged": int(state.get("merged") or 0),
        "created": int(state.get("created") or 0),
        "pages": int(state.get("pages") or 0),
        "truncated": bool(state.get("truncated")),
        "synced_at": state.get("synced_at") or "",
        "provider": state.get("provider") or "",
        "namespace": state.get("namespace_owner") or "",
        "syncing": is_syncing(org_id),
    }
