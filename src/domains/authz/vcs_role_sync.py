"""VCS 角色快照 → 仓库级 authz 绑定分层同步。

写权限不再由 personal-owner/org-owner 自带，而由每仓上游 VCS 角色快照生成
`granted_by=vcs-role-sync` 的仓库级绑定。手工绑定（非 sync/link-org）优先，
legacy `link-org` 绑定保留不自动撤；`unknown` 只标记 stale、不动绑定。
"""

from __future__ import annotations

from datetime import datetime, timezone

from src.domains.authz import db, service
from src.kernel.config import log

VCS_ROLE_BUNDLE = {
    "admin": "repo-admin",
    "owner": "repo-admin",
    "maintainer": "repo-maintainer",
    "maintain": "repo-maintainer",
    "developer": "repo-developer",
    "write": "repo-developer",
    "push": "repo-developer",
    "read": "repo-viewer",
    "pull": "repo-viewer",
    "triage": "repo-viewer",
    "reporter": "repo-viewer",
}
REPO_ROLE_BUNDLES = ("repo-viewer", "repo-developer", "repo-maintainer", "repo-admin")
_SYNC_SOURCE = "vcs-role-sync"
_LEGACY_SOURCE = "link-org"


def canonical_role(snapshot: dict) -> str:
    """把快照/上游权限结果归一成 admin/maintainer/developer/read/none。"""
    raw = str(snapshot.get("vcs_role") or snapshot.get("role") or "").strip().lower()
    if raw in ("admin", "owner"):
        return "admin"
    if raw in ("maintain", "maintainer"):
        return "maintainer"
    if raw in ("developer", "write", "push"):
        return "developer"
    if raw in ("read", "pull", "triage", "reporter"):
        return "read"
    if raw in ("none", "denied", "no_access"):
        return "none"
    try:
        level = int(snapshot.get("access_level") or 0)
    except (TypeError, ValueError):
        level = 0
    if level >= 50:
        return "admin"
    if level >= 40:
        return "maintainer"
    if level >= 30:
        return "developer"
    if level >= 20:
        return "read"
    return "none"


def project_snapshot(snapshot: dict) -> tuple[str, str | None]:
    """返回 (state, target_bundle)。state ∈ ok / denied / unknown。"""
    state = str(snapshot.get("state") or snapshot.get("vcs_status") or "").strip().lower()
    if state == "unknown":
        return "unknown", None
    if state in ("denied", "none"):
        return "denied", None
    if state != "ok":
        # 缺 state 的旧调用按角色推断；仍无法确认则 fail-safe unknown。
        role = canonical_role(snapshot)
        if not snapshot.get("vcs_role") and not snapshot.get("role") and not snapshot.get("access_level"):
            return "unknown", None
        if role == "none":
            return "denied", None
        return "ok", VCS_ROLE_BUNDLE.get(role)
    role = canonical_role(snapshot)
    if role == "none":
        return "denied", None
    return "ok", VCS_ROLE_BUNDLE.get(role)


def _canonical_repo_key(repo_key: str) -> str:
    from src.kernel.repo_key import parse_repo_key, to_repo_key
    try:
        prov, owner, repo = parse_repo_key(repo_key)
        if owner and repo:
            return f"{prov}:{owner}/{repo}" if prov else to_repo_key(f"{owner}/{repo}")
    except Exception:  # noqa: BLE001
        pass
    return repo_key


def repo_scope_for(repo_key: str) -> str:
    from src.api.authz_pep_guard import resolve_repo_scope
    return resolve_repo_scope(repo_key)


def _subject_ref(uid) -> str:
    return f"grape:{uid}"


def _active_repo_bindings(subject_id: str, scope: str) -> list[dict]:
    rows = db.conn().execute(
        "SELECT b.id, u.code, b.granted_by FROM grape_t_auth_binding b"
        " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
        " WHERE b.subject_id=? AND b.scope_ref=? AND b.status='active'",
        (subject_id, scope),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r) if hasattr(r, "keys") else {"id": r[0], "code": r[1], "granted_by": r[2]}
        if str(d.get("code") or "") in REPO_ROLE_BUNDLES:
            out.append(d)
    return out


def _revoke_sync(ref: str, code: str, scope: str) -> bool:
    try:
        res = service.revoke(ref, code, scope)
        return bool(res.get("revoked"))
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] revoke failed scope={scope} code={code}: {exc}")
        return False


def apply_snapshot(uid, repo_key: str, snapshot: dict, *, scope: str | None = None) -> dict:
    """按一份快照收敛仓库级 sync 绑定。不抛异常，失败只记日志。"""
    state, target = project_snapshot(snapshot or {})
    out = {"state": state, "target": target, "action": "noop",
           "granted": False, "revoked": [], "manual_override": False}
    rk = _canonical_repo_key(repo_key)
    scope_ref = scope if scope is not None else repo_scope_for(rk)
    if not scope_ref:
        out["action"] = "skip_scope_unresolved"
        return out
    ref = _subject_ref(uid)
    try:
        sub = service.get_subject(ref)
        if sub is None:
            service.upsert_subject(ref, "human")
            sub = service.get_subject(ref)
        if not sub:
            out["action"] = "skip_no_subject"
            return out
        active = _active_repo_bindings(sub["id"], scope_ref)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] inspect failed repo={rk}: {exc}")
        out["action"] = "error"
        return out

    sync_codes = [r["code"] for r in active if str(r.get("granted_by") or "") == _SYNC_SOURCE]
    legacy_codes = [r["code"] for r in active if str(r.get("granted_by") or "") == _LEGACY_SOURCE]
    manual_codes = [r["code"] for r in active
                    if str(r.get("granted_by") or "") not in (_SYNC_SOURCE, _LEGACY_SOURCE)]

    if state == "unknown":
        out["action"] = "preserve_unknown"
        return out
    if manual_codes:
        # 手工绑定优先：收敛掉 sync 绑定（保留手工），避免同层并集把收紧覆盖掉。
        out["manual_override"] = True
        for code in sync_codes:
            if _revoke_sync(ref, code, scope_ref):
                out["revoked"].append(code)
        out["action"] = "manual_override"
        return out
    if state == "denied":
        for code in sync_codes:
            if _revoke_sync(ref, code, scope_ref):
                out["revoked"].append(code)
        out["action"] = "revoked_denied"
        return out
    # state == ok：legacy link-org 绑定保留不撤；存在 legacy 时不叠加新 sync。
    if legacy_codes:
        out["action"] = "preserve_legacy"
        return out
    if not target:
        for code in sync_codes:
            if _revoke_sync(ref, code, scope_ref):
                out["revoked"].append(code)
        out["action"] = "revoked_no_target"
        return out
    for code in sync_codes:
        if code == target:
            continue
        if _revoke_sync(ref, code, scope_ref):
            out["revoked"].append(code)
    if target not in sync_codes:
        try:
            service.grant(ref, target, scope_ref, granted_by=_SYNC_SOURCE)
            out["granted"] = True
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[VCS_ROLE_SYNC] grant failed repo={rk} code={target}: {exc}")
            out["action"] = "grant_error"
            return out
    out["action"] = "synced"
    return out


# ── 快照存储（user_repos 增列） ──────────────────────────────────────────

def save_snapshot(uid, repo_key: str, snapshot: dict) -> bool:
    try:
        from src.domains.mgmt.user import db as user_db
        rk = _canonical_repo_key(repo_key)
        state, _target = project_snapshot(snapshot or {})
        role = canonical_role(snapshot or {}) if state == "ok" else state
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with user_db.db_lock:
            user_db.db.execute(
                "UPDATE user_repos SET vcs_role=?, vcs_role_state=?, vcs_role_at=?"
                " WHERE user_id=? AND repo_key=?",
                (role, state, ts, uid, rk),
            )
            user_db._mg_db.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] save snapshot failed repo={repo_key}: {exc}")
        return False


def get_snapshot(uid, repo_key: str) -> dict | None:
    try:
        from src.domains.mgmt.user import db as user_db
        rk = _canonical_repo_key(repo_key)
        with user_db.db_lock:
            row = user_db.db.execute(
                "SELECT vcs_role, vcs_role_state, vcs_role_at FROM user_repos"
                " WHERE user_id=? AND repo_key=?",
                (uid, rk),
            ).fetchone()
        if not row:
            return None
        return {"vcs_role": row[0] or "", "state": row[1] or "", "at": row[2] or ""}
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] read snapshot failed repo={repo_key}: {exc}")
        return None


# ── 上游探测 ────────────────────────────────────────────────────────────

def probe_snapshot(uid, repo_key: str) -> dict:
    """用用户本人凭据探测上游角色；缺凭据/身份/网络失败一律 unknown。"""
    from src.domains.mgmt.user import db as user_db
    from src.domains.mgmt.user import repo_manager as rm
    from src.kernel.repo_key import parse_repo_key

    try:
        prov, owner, repo = parse_repo_key(repo_key)
        prov = str(prov or "").lower()
        if not prov or not owner or not repo:
            return {"state": "unknown", "reason": "INVALID_REPO_KEY"}
        token = user_db.get_user_platform_token(uid, prov)
        login = ""
        try:
            from src.domains.mgmt.auth.grape_account_db import get_user_identities_with_tokens
            for ident in get_user_identities_with_tokens(str(uid)):
                if str(ident.get("provider") or "").lower() == prov:
                    login = str(ident.get("external_login") or ident.get("username") or "")
                    token = token or str(ident.get("access_token") or "")
                    break
        except Exception:  # noqa: BLE001
            pass
        if not token or not login:
            return {"state": "unknown", "reason": "NO_USER_CREDENTIAL"}
        if owner.lower() == login.lower():
            return {"state": "ok", "vcs_role": "admin", "access_level": 50}
        res = rm.vcs_user_permission_status(prov, token, owner, repo, login)
        state = str(res.get("state") or "unknown").lower()
        if state == "ok":
            return {"state": "ok", "vcs_role": canonical_role(res),
                    "access_level": int(res.get("access_level") or 0)}
        if state == "denied":
            return {"state": "denied"}
        return {"state": "unknown"}
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] probe failed uid={uid} repo={repo_key}: {exc}")
        return {"state": "unknown", "reason": type(exc).__name__}


def sync_user_repo(uid, repo_key: str, *, trigger: str = "") -> dict:
    """探测 → 落快照 → 收敛绑定（best-effort，不阻断业务）。"""
    snapshot = probe_snapshot(uid, repo_key)
    save_snapshot(uid, repo_key, snapshot)
    result = apply_snapshot(uid, repo_key, snapshot)
    result["trigger"] = trigger
    log.info(f"[VCS_ROLE_SYNC] uid={uid} repo={repo_key} trigger={trigger or '-'} "
             f"state={result['state']} action={result['action']} target={result['target']}")
    return result

# ── 存量回填（一次性脚本调用；不挂启动） ─────────────────────────────────

def list_backfill_candidates() -> list[dict]:
    """候选 = (user_repos) ∪ (managed_repos.host_user_id) ∪ (已有仓库级绑定主体)。"""
    from src.domains.mgmt.user import db as user_db

    cands: set[tuple[str, str]] = set()
    try:
        with user_db.db_lock:
            c = user_db.db.cursor()
            c.execute("SELECT DISTINCT repo_key, user_id FROM user_repos")
            for repo_key, uid in c.fetchall():
                if repo_key and uid:
                    cands.add((str(uid), _canonical_repo_key(str(repo_key))))
            try:
                c.execute("SELECT repo_key, COALESCE(host_user_id,'') FROM managed_repos")
                for repo_key, host_uid in c.fetchall():
                    if repo_key and host_uid:
                        cands.add((str(host_uid), _canonical_repo_key(str(repo_key))))
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] backfill mgmt scan failed: {exc}")
        return []

    scope_to_repo: dict[str, str] = {}
    for _uid, rk in list(cands):
        try:
            scope = repo_scope_for(rk)
        except Exception:  # noqa: BLE001
            scope = ""
        if scope:
            scope_to_repo[scope] = rk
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
                cands.add((ref[len("grape:"):], rk))
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] backfill binding scan failed: {exc}")

    return [{"uid": uid, "repo_key": rk} for uid, rk in sorted(cands)]


def backfill_vcs_roles(*, dry_run: bool = False, limit: int = 0) -> dict:
    """一次性存量回填；dry_run 仅统计候选，不探测、不写任何表。"""
    candidates = list_backfill_candidates()
    out = {"dry_run": dry_run, "candidates": len(candidates),
           "applied": 0, "unknown": 0, "failed": 0}
    if dry_run:
        return out
    todo = candidates[:limit] if limit and limit > 0 else candidates
    for item in todo:
        try:
            res = sync_user_repo(item["uid"], item["repo_key"], trigger="backfill")
            out["applied"] += 1
            if res.get("state") == "unknown":
                out["unknown"] += 1
        except Exception as exc:  # noqa: BLE001
            out["failed"] += 1
            log.warning(f"[VCS_ROLE_SYNC] backfill failed item={item}: {exc}")
    return out
