
from __future__ import annotations

from src.kernel.config import log
from src.kernel.db_lock_metrics import LockAcquireTimeout


def _mgmt_cursor():
    from src.kernel.bulk_read import reader

    return reader("mgmt")


def member_org_ids(user_id) -> set[str]:
    uid = str(user_id or "").strip()
    if not uid:
        return set()
    try:
        with _mgmt_cursor() as c:
            c.execute("SELECT org_id FROM org_member WHERE user_id=?", (uid,))
            return {str(r[0]) for r in c.fetchall() if r and r[0]}
    except Exception as exc:
        log.warning(f"repo_visibility: org member lookup failed for user {uid}: {exc}")
        return set()


def org_managed_repos(user_id, org_id: str = "") -> list[dict]:
    uid = str(user_id or "").strip()
    if not uid:
        return []
    _org = str(org_id or "").strip()
    sql = (
        "SELECT DISTINCT m.repo_key, COALESCE(m.repo_owner,''), COALESCE(m.repo_name,''), "
        "COALESCE(m.full_name,''), COALESCE(m.org_id,''), COALESCE(o.name,''), "
        "COALESCE(m.webhook_id,0), COALESCE(m.host_status,''), COALESCE(m.webhook_url,''), "
        "COALESCE(m.is_org_repo,0) "
        "FROM managed_repos m "
        "JOIN org_member om ON om.org_id=m.org_id AND om.user_id=? "
        "LEFT JOIN organization o ON o.id=m.org_id "
        "WHERE COALESCE(m.org_id,'') NOT IN ('','0')"
    )
    params: list = [uid]
    if _org and _org != "0":
        sql += " AND m.org_id=?"
        params.append(_org)
    sql += " ORDER BY m.full_name"
    try:
        with _mgmt_cursor() as c:
            c.execute(sql, tuple(params))
            rows = c.fetchall()
    except Exception as exc:
        log.warning(f"repo_visibility: org managed repos lookup failed for user {uid}: {exc}")
        return []
    from src.kernel.repo_key import from_repo_key

    out: list[dict] = []
    for r in rows:
        repo_key = str(r[0] or "")
        if not repo_key:
            continue
        out.append({
            "repo_key": repo_key,
            "repo_owner": str(r[1] or ""),
            "repo_name": str(r[2] or ""),
            "full_name": str(r[3] or "") or from_repo_key(repo_key),
            "org_id": str(r[4] or ""),
            "org_name": str(r[5] or ""),
            "webhook_id": int(r[6] or 0),
            "host_status": str(r[7] or ""),
            "webhook_url": str(r[8] or ""),
            "is_org_repo": bool(r[9]) if len(r) > 9 else False,
            "is_join": True,
            "is_admin": False,
        })
    return out


def repo_readable_by_membership(user_id, repo_key: str) -> bool:
    uid = str(user_id or "").strip()
    if not uid or not repo_key:
        return False
    from src.kernel.repo_key import repo_key_candidates, repo_key_casefold, to_repo_key

    folded = tuple(sorted({f for f in (repo_key_casefold(c)
                                      for c in repo_key_candidates(to_repo_key(repo_key))) if f}))
    if not folded:
        return False
    sql = (
        "SELECT 1 FROM managed_repos m "
        "JOIN org_member om ON om.org_id=m.org_id AND om.user_id=? "
        f"WHERE LOWER(m.repo_key) IN ({','.join('?' * len(folded))}) "
        "AND COALESCE(m.org_id,'') NOT IN ('','0') LIMIT 1"
    )
    try:
        with _mgmt_cursor() as c:
            c.execute(sql, (uid, *folded))
            return bool(c.fetchone())
    except Exception as exc:
        log.warning(f"repo_visibility: membership read check failed ({repo_key}): {exc}")
        return False


def has_user_repo_relation(user_id, repo_key: str) -> bool:
    uid = str(user_id or "").strip()
    if not uid or not repo_key:
        return False
    from src.kernel.repo_key import repo_key_candidates, repo_key_casefold, to_repo_key

    folded = tuple(sorted({f for f in (repo_key_casefold(c)
                                      for c in repo_key_candidates(to_repo_key(repo_key))) if f}))
    if not folded:
        return False
    sql = (
        f"SELECT 1 FROM user_repos WHERE user_id=? AND LOWER(repo_key) IN "
        f"({','.join('?' * len(folded))}) LIMIT 1"
    )
    try:
        with _mgmt_cursor() as c:
            c.execute(sql, (uid, *folded))
            return bool(c.fetchone())
    except Exception as exc:
        log.warning(f"repo_visibility: user_repos relation check failed ({repo_key}): {exc}")
        return False


def readable_repo_key_subset(user_id, repo_keys) -> set[str]:
    """Batch variant of has_user_repo_relation / repo_readable_by_membership.

    Fetches the caller's related repo keys (user_repos + org managed repos)
    once and returns the subset of ``repo_keys`` readable by the caller.
    Query failures fail closed (rate the affected source as empty).
    """
    uid = str(user_id or "").strip()
    keys = [str(k) for k in (repo_keys or []) if str(k or "").strip()]
    if not uid or not keys:
        return set()
    from src.kernel.repo_key import repo_key_candidates, repo_key_casefold, to_repo_key

    related: set[str] = set()
    try:
        with _mgmt_cursor() as c:
            c.execute("SELECT repo_key FROM user_repos WHERE user_id=?", (uid,))
            related |= {repo_key_casefold(str(r[0] or ""))
                        for r in c.fetchall() if r and r[0]}
    except Exception as exc:
        log.warning(f"repo_visibility: batch user_repos lookup failed for user {uid}: {exc}")
    try:
        with _mgmt_cursor() as c:
            c.execute(
                "SELECT m.repo_key FROM managed_repos m "
                "JOIN org_member om ON om.org_id=m.org_id AND om.user_id=? "
                "WHERE COALESCE(m.org_id,'') NOT IN ('','0')",
                (uid,))
            related |= {repo_key_casefold(str(r[0] or ""))
                        for r in c.fetchall() if r and r[0]}
    except Exception as exc:
        log.warning(f"repo_visibility: batch membership lookup failed for user {uid}: {exc}")
    if not related:
        return set()
    out: set[str] = set()
    for key in keys:
        folded = {repo_key_casefold(c)
                  for c in repo_key_candidates(to_repo_key(key)) if c}
        if folded & related:
            out.add(key)
    return out


def user_context_repo_keys(user_id) -> set[str]:
    uid = str(user_id or "").strip()
    if not uid:
        return set()
    from src.kernel.repo_key import canonical_repo_key, to_repo_key

    keys: set[str] = set()
    try:
        with _mgmt_cursor() as c:
            from src.kernel.ddl_safety import table_exists

            if table_exists(c, "grape_t_org_repo_map"):
                c.execute(
                    "SELECT r.repo_key FROM grape_t_org_repo_map r "
                    "JOIN org_member om ON om.org_id=r.org_id AND om.user_id=? "
                    "WHERE COALESCE(r.org_id,'')<>''",
                    (uid,),
                )
                for row in c.fetchall() or []:
                    key = str(row[0] or "").strip()
                    if key:
                        keys.add(canonical_repo_key(to_repo_key(key)))
            for sql in (
                "SELECT repo_key FROM user_repos WHERE user_id=?",
                "SELECT repo_key FROM managed_repos WHERE host_user_id=?",
                "SELECT m.repo_key FROM managed_repos m "
                "JOIN org_member om ON om.org_id=m.org_id AND om.user_id=? "
                "WHERE COALESCE(m.org_id,'') NOT IN ('','0')",
                "SELECT o.org_repo_key FROM organization o "
                "JOIN org_member om ON om.org_id=o.id AND om.user_id=? "
                "WHERE COALESCE(o.org_repo_key,'')<>''",
            ):
                c.execute(sql, (uid,))
                for row in c.fetchall() or []:
                    key = str(row[0] or "").strip()
                    if key:
                        keys.add(canonical_repo_key(to_repo_key(key)))
    except Exception as exc:
        log.warning(f"repo_visibility: context repo keys lookup failed for user {uid}: {exc}")
    return keys


def visible_repo_keys(user_id, org_id: str = "") -> list[str]:
    uid = str(user_id or "").strip()
    if not uid:
        return []
    keys: set[str] = set()
    try:
        from src.domains.mgmt.user.db import get_user_repos

        keys |= {str(r.get("repo_key") or "") for r in (get_user_repos(uid) or [])}
    except Exception as exc:
        log.warning(f"repo_visibility: user_repos cache read failed for user {uid}: {exc}")
    keys |= {r["repo_key"] for r in org_managed_repos(uid, org_id)}
    return sorted(k for k in keys if k)