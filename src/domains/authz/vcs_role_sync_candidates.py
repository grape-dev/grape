"""VCS 角色同步候选与关联主体扫描。"""

from __future__ import annotations

from src.domains.authz import db
from src.domains.authz.vcs_role_sync_common import (
    CandidateScanError, _canonical_repo_key, _mgmt_rows, _subject_ref,
)
from src.kernel.config import log


def _repo_keys_for_scopes(scope_refs) -> dict[str, str]:
    from src.domains.mgmt.public import repo_keys_by_org_scopes
    pairs = []
    for scope_ref in scope_refs:
        scope = str(scope_ref or "")
        if scope.startswith("org:") and "/repo:" in scope:
            org_id, repo_name = scope[4:].split("/repo:", 1)
            if org_id and repo_name:
                pairs.append((scope, org_id, repo_name))
    out: dict[str, str] = {}
    if not pairs:
        return out
    mapping = repo_keys_by_org_scopes(
        [(org_id, repo_name) for _, org_id, repo_name in pairs])
    for scope, org_id, repo_name in pairs:
        rk = mapping.get((org_id, repo_name))
        if rk:
            out[scope] = _canonical_repo_key(rk)
    return out


def list_backfill_candidates() -> list[dict]:
    """候选 = (user_repos) ∪ (managed_repos.host_user_id) ∪ (已有仓库级绑定主体)。"""
    from src.domains.authz import vcs_role_sync as core
    from src.domains.mgmt.public import read_all_any

    cands: set[tuple[str, str]] = set()
    try:
        for repo_key, uid in read_all_any("vcs_sync_backfill_pairs_user") or ():
            if repo_key and uid:
                cands.add((str(uid), _canonical_repo_key(str(repo_key))))
        try:
            for repo_key, host_uid in read_all_any("vcs_sync_backfill_pairs_host") or ():
                if repo_key and host_uid:
                    cands.add((str(host_uid), _canonical_repo_key(str(repo_key))))
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[VCS_ROLE_SYNC] backfill host scan failed: {exc}")
            raise CandidateScanError(str(exc)) from exc
    except CandidateScanError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] backfill mgmt scan failed: {exc}")
        raise CandidateScanError(str(exc)) from exc

    scope_by_repo: dict[str, str] = {}
    scope_to_repo: dict[str, str] = {}
    pair_scope: dict[tuple[str, str], str] = {}
    for uid, rk in list(cands):
        if rk not in scope_by_repo:
            try:
                scope_by_repo[rk] = core.repo_scope_for(rk)
            except Exception:  # noqa: BLE001
                scope_by_repo[rk] = ""
        scope = scope_by_repo[rk]
        if scope:
            scope_to_repo[scope] = rk
            pair_scope[(uid, rk)] = scope
    try:
        rows = db.conn().execute(
            "SELECT DISTINCT b.scope_ref, s.external_ref"
            " FROM grape_t_auth_binding b"
            " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
            " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
            " WHERE b.status='active' AND u.code IN ('repo-viewer','repo-developer','repo-maintainer','repo-admin')"
        ).fetchall()
        for r in rows:
            scope, ref = str(r[0] or ""), str(r[1] or "")
            rk = scope_to_repo.get(scope)
            if rk and ref.startswith("grape:"):
                uid = ref[len("grape:"):]
                cands.add((uid, rk))
                pair_scope[(uid, rk)] = scope
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] backfill binding scan failed: {exc}")
        raise CandidateScanError(str(exc)) from exc

    items = [{"uid": uid, "repo_key": rk, "scope": pair_scope.get((uid, rk), "")}
             for uid, rk in sorted(cands)]
    return [item for item in items if item["scope"]]


def list_repo_related_users(repo_key: str) -> list[str]:
    from src.domains.authz import vcs_role_sync as core

    rk = _canonical_repo_key(repo_key)
    users: set[str] = set()
    for r in _mgmt_rows("vcs_sync_repo_member_ids", (rk,)):
        uid = str(r[0] or "").strip() if r else ""
        if uid and uid != "0":
            users.add(uid)
    for r in _mgmt_rows("vcs_sync_repo_host_user", (rk,)):
        uid = str(r[0] or "").strip() if r else ""
        if uid and uid != "0":
            users.add(uid)
    try:
        scope = core.repo_scope_for(rk)
    except Exception:  # noqa: BLE001
        scope = ""
    if scope:
        try:
            rows = db.conn().execute(
                "SELECT DISTINCT s.external_ref FROM grape_t_auth_binding b"
                " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
                " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
                " WHERE b.status='active' AND b.scope_ref=?"
                " AND u.code IN ('repo-viewer','repo-developer','repo-maintainer','repo-admin')",
                (scope,),
            ).fetchall()
            for r in rows:
                ref = str(r[0] or "")
                if ref.startswith("grape:") and ref[6:]:
                    users.add(ref[6:])
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[VCS_ROLE_SYNC] repo binding subjects scan failed: {exc}")
    return sorted(users)


def list_user_sync_candidates(uid) -> list[str]:
    uid_s = str(uid or "").strip()
    if not uid_s:
        return []
    repos: set[str] = set()
    for r in _mgmt_rows("vcs_sync_user_repo_keys", (uid_s,)):
        if r and r[0]:
            repos.add(_canonical_repo_key(str(r[0])))
    for r in _mgmt_rows("vcs_sync_user_host_repo_keys", (uid_s,)):
        if r and r[0]:
            repos.add(_canonical_repo_key(str(r[0])))
    try:
        ref = _subject_ref(uid_s)
        rows = db.conn().execute(
            "SELECT DISTINCT b.scope_ref FROM grape_t_auth_binding b"
            " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
            " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
            " WHERE s.external_ref=? AND b.status='active'"
            " AND u.code IN ('repo-viewer','repo-developer','repo-maintainer','repo-admin')",
            (ref,),
        ).fetchall()
        scopes = [str(r[0] or "") for r in rows]
        for scope, rk in _repo_keys_for_scopes(scopes).items():
            if rk:
                repos.add(rk)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] user binding scan failed uid={uid_s}: {exc}")
    return sorted(repos)