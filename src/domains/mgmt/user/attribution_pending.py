from __future__ import annotations

from typing import Any

from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS

BATCH_LIMIT = 100
MAX_REPOS_PER_CALL = 100
LIST_LIMIT_MAX = 500


def _pub() -> Any:
    from src.domains.mgmt import public as _p

    return _p


def _norm_provider(provider: Any) -> str:
    p = str(provider or "").strip().lower()
    if not p:
        return ""
    if len(p) > 32 or not p.isascii():
        return "unknown"
    return p


def _norm_login(platform_login: Any) -> str:
    return str(platform_login or "").strip()


def _norm_repo_key(repo_key: Any) -> str:
    raw = str(repo_key or "").strip()
    if not raw:
        return ""
    try:
        from src.kernel.repo_key import to_repo_key

        return to_repo_key(raw) or raw
    except (ImportError, AttributeError, ValueError):
        return raw


def _norm_user_id(user_id: Any) -> str:
    uid = str(user_id or "").strip()
    return "" if uid in ("", "0", "None") else uid


def _row_to_dict(row: Any) -> dict:
    keys = ("provider", "platform_login", "repo_key", "miss_count",
            "first_seen_at", "last_seen_at", "claimed_user_id", "claimed_at",
            "backfilled_count")
    values = tuple(row or ())
    out: dict[str, Any] = {k: (values[i] if i < len(values) else "") for i, k in enumerate(keys)}
    out["miss_count"] = int(out.get("miss_count") or 0)
    out["backfilled_count"] = int(out.get("backfilled_count") or 0)
    return out




def upsert_pending(provider: Any, platform_login: Any, repo_key: Any = "") -> None:
    login = _norm_login(platform_login)
    if not login:
        return
    try:
        _pub().exec_any("attribution_pending_upsert",
                        (_norm_provider(provider), login, _norm_repo_key(repo_key)))
    except DB_ERRORS + (ImportError, AttributeError) as exc:

        log.warning(f"attribution_pending upsert failed (provider={provider!r}, login={login!r}): {exc}")




def has_pending(provider: Any, platform_login: Any) -> bool:
    login = _norm_login(platform_login)
    if not login:
        return False
    try:
        row = _pub().read_one_any("attribution_pending_exists",
                                  (_norm_provider(provider), login))
    except DB_ERRORS + (ImportError, AttributeError) as exc:

        log.warning(f"attribution_pending exists probe failed (login={login!r}): {exc}")
        return False
    return row is not None


def unclaimed_rows(provider: Any, platform_login: Any, limit: int = BATCH_LIMIT) -> list[dict]:
    login = _norm_login(platform_login)
    if not login:
        return []
    size = max(1, min(int(limit or BATCH_LIMIT), BATCH_LIMIT))
    try:
        rows = _pub().read_all_any("attribution_pending_rows_by_login",
                                   (_norm_provider(provider), login, size))
    except DB_ERRORS + (ImportError, AttributeError) as exc:

        log.warning(f"attribution_pending read failed (login={login!r}): {exc}")
        return []
    return [_row_to_dict(r) for r in rows]


def list_pending(provider: Any = "", limit: int = BATCH_LIMIT) -> list[dict]:
    size = max(1, min(int(limit or BATCH_LIMIT), LIST_LIMIT_MAX))
    prov = _norm_provider(provider) if provider else ""
    try:
        if prov:
            rows = _pub().read_all_any("attribution_pending_list", (prov, size))
        else:
            rows = _pub().read_all_any("attribution_pending_list_all", (size,))
    except DB_ERRORS + (ImportError, AttributeError) as exc:

        log.warning(f"attribution_pending list failed: {exc}")
        return []
    return [_row_to_dict(r) for r in rows]




def claim_by_login(provider: Any, platform_login: Any, user_id: Any) -> int:
    login, uid = _norm_login(platform_login), _norm_user_id(user_id)
    if not login or not uid:
        return 0
    try:
        return int(_pub().exec_any("attribution_pending_claim",
                                   (uid, _norm_provider(provider), login)) or 0)
    except DB_ERRORS + (ImportError, AttributeError) as exc:

        log.warning(f"attribution_pending claim failed (login={login!r}): {exc}")
        return 0


def _mark_backfilled(provider: str, login: str, repo_key: str, user_id: str, count: int) -> None:
    try:
        _pub().exec_any("attribution_pending_mark_backfilled",
                        (int(count or 0), user_id, provider, login, repo_key))
    except DB_ERRORS + (ImportError, AttributeError) as exc:

        log.warning(f"attribution_pending mark failed (login={login!r}, repo={repo_key!r}): {exc}")


def backfill_from_pending(user_id: Any, provider: Any, platform_login: Any,
                          limit: int = BATCH_LIMIT) -> int:
    login, uid = _norm_login(platform_login), _norm_user_id(user_id)
    if not login or not uid:
        return 0
    prov = _norm_provider(provider)
    rows = unclaimed_rows(prov, login, limit)
    if not rows:
        return 0
    try:
        from src.domains.runtime import public as _rt
    except ImportError as exc:

        log.warning(f"attribution backfill skipped (runtime public unavailable): {exc}")
        return 0

    total = 0
    for row in rows[:MAX_REPOS_PER_CALL]:
        repo_key = str(row.get("repo_key") or "")
        if not repo_key:
            _mark_backfilled(prov, login, repo_key, uid, 0)
            continue
        filled = 0
        try:
            filled = int(_rt.backfill_issue_user_id_by_login(repo_key, login, uid, limit) or 0)
        except DB_ERRORS + (ImportError, AttributeError, ValueError) as exc:

            log.warning(f"attribution backfill failed (repo={repo_key!r}, login={login!r}): {exc}")
        total += filled
        _mark_backfilled(prov, login, repo_key, uid, filled)
    if total:
        try:
            from src.domains.mgmt.public import log_audit as _log_audit
            _log_audit(
                "issue_user_id_backfill",
                user_id=uid,
                detail={
                    "provider": prov,
                    "login": login,
                    "user_id": str(uid),
                    "repos": [str(r.get("repo_key") or "") for r in rows[:MAX_REPOS_PER_CALL]],
                    "updated": int(total),
                    "batch_limit": int(limit),
                    "source": "mgmt_backfill_from_pending",
                },
            )
        except Exception as _au:
            log.error(f"attribution backfill audit failed (login={login!r}): {_au}")
    return total
