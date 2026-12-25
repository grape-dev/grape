"""VCS 角色快照 → 仓库级 authz 绑定分层同步。

写权限不再由 personal-owner/org-owner 自带，而由每仓上游 VCS 角色快照生成
`granted_by=vcs-role-sync` 的仓库级绑定。手工绑定（非 sync/link-org）优先，
legacy `link-org` 绑定保留不自动撤；`unknown` 只标记 stale、不动绑定。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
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
        res = service.revoke(ref, code, scope, operator_id="system", operator_type="system",
                             operator_source="system:vcs_role_sync")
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
        from src.domains.mgmt.public import exec_any
        rk = _canonical_repo_key(repo_key)
        uid_s = str(uid)
        state, _target = project_snapshot(snapshot or {})
        role = canonical_role(snapshot or {}) if state == "ok" else state
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        exec_any("vcs_sync_snapshot_update", (role, state, ts, uid, rk))
        conn = db.conn()
        params = (uid_s, rk, state, role, ts)
        if conn.dialect == "mysql":
            conn.execute(
                "INSERT INTO grape_t_auth_vcs_snapshot"
                " (user_id, repo_key, state, role, captured_at) VALUES (?,?,?,?,?)"
                " ON DUPLICATE KEY UPDATE state=VALUES(state),"
                " role=VALUES(role), captured_at=VALUES(captured_at)",
                params,
            )
        else:
            conn.execute(
                "INSERT INTO grape_t_auth_vcs_snapshot"
                " (user_id, repo_key, state, role, captured_at) VALUES (?,?,?,?,?)"
                " ON CONFLICT(user_id, repo_key) DO UPDATE SET"
                " state=excluded.state, role=excluded.role,"
                " captured_at=excluded.captured_at",
                params,
            )
        conn.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] save snapshot failed repo={repo_key}: {exc}")
        return False


def get_snapshot(uid, repo_key: str) -> dict | None:
    try:
        rk = _canonical_repo_key(repo_key)
        row = db.conn().execute(
            "SELECT state, role, captured_at FROM grape_t_auth_vcs_snapshot"
            " WHERE user_id=? AND repo_key=?",
            (str(uid), rk),
        ).fetchone()
        if row:
            d = dict(row) if hasattr(row, "keys") else {
                "state": row[0], "role": row[1], "captured_at": row[2]}
            return {"state": str(d.get("state") or ""),
                    "vcs_role": str(d.get("role") or ""),
                    "at": str(d.get("captured_at") or "")}
        from src.domains.mgmt.public import read_one_any
        row = read_one_any("vcs_sync_snapshot_row", (uid, rk))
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
        from src.kernel.otel import external_call_span
        from src.kernel.profiling import feature_profile
        with feature_profile({"feature": "vcs.sync", "operation": "probe"}), \
                external_call_span("vcs", f"{prov}:{owner}/{repo}", {
                    "vcs.provider": prov,
                    "vcs.operation": "collaborator_permission",
                    "repo_key": _canonical_repo_key(repo_key),
                }):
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
    state = str(result.get("state") or "")
    if state == "ok":
        result["vcs_role"] = canonical_role(snapshot or {})
    elif state == "denied":
        result["vcs_role"] = "none"
    else:
        result["vcs_role"] = "unknown"
    result["trigger"] = trigger
    log.info(f"[VCS_ROLE_SYNC] uid={uid} repo={repo_key} trigger={trigger or '-'} "
             f"state={result['state']} action={result['action']} target={result['target']}")
    return result

# ── 存量回填（一次性脚本调用；不挂启动） ─────────────────────────────────

class CandidateScanError(RuntimeError):
    """候选扫描失败：调用方必须 fail-closed（不得当作空候选）。"""


class SnapshotScanError(RuntimeError):
    """快照/状态读取失败：调用方必须 fail-closed（不得当作空快照）。"""


def list_backfill_candidates() -> list[dict]:
    """候选 = (user_repos) ∪ (managed_repos.host_user_id) ∪ (已有仓库级绑定主体)。"""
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
                scope_by_repo[rk] = repo_scope_for(rk)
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


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return value


def _meta_get(key: str) -> str:
    try:
        row = db.conn().execute(
            "SELECT v FROM grape_t_auth_meta WHERE k=?", (key,)
        ).fetchone()
        return str(row["v"]) if row else ""
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] meta read failed key={key}: {exc}")
        return ""


def _meta_set(key: str, value) -> None:
    text = str(value)[:255]
    try:
        c = db.conn()
        cur = c.execute("SELECT v FROM grape_t_auth_meta WHERE k=?", (key,)).fetchone()
        if cur:
            c.execute("UPDATE grape_t_auth_meta SET v=? WHERE k=?", (text, key))
        else:
            c.execute("INSERT INTO grape_t_auth_meta(k,v) VALUES(?,?)", (key, text))
        c.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] meta write failed key={key}: {exc}")


def _mgmt_rows(name: str, params: tuple = (), *, strict: bool = False) -> list:
    try:
        from src.domains.mgmt.public import read_all_any
        return list(read_all_any(name, params) or ())
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] mgmt query failed name={name}: {exc}")
        if strict:
            raise
        return []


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


def list_repo_related_users(repo_key: str) -> list[str]:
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
        scope = repo_scope_for(rk)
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


_EXECUTOR_LOCK = threading.RLock()
_EXECUTOR = None
_INFLIGHT_NAMES: set[str] = set()
_ASYNC_WORKERS = 4


def _executor():
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        if _EXECUTOR is None:
            from concurrent.futures import ThreadPoolExecutor

            _EXECUTOR = ThreadPoolExecutor(max_workers=_ASYNC_WORKERS,
                                           thread_name_prefix="vcs-sync")
        return _EXECUTOR


def _spawn_async(fn, name: str) -> None:
    key = str(name or "")
    with _EXECUTOR_LOCK:
        if key and key in _INFLIGHT_NAMES:
            return
        if key:
            _INFLIGHT_NAMES.add(key)
        ex = _executor()

    def _run():
        try:
            fn()
        finally:
            if key:
                with _EXECUTOR_LOCK:
                    _INFLIGHT_NAMES.discard(key)

    try:
        ex.submit(_run)
    except Exception:
        if key:
            with _EXECUTOR_LOCK:
                _INFLIGHT_NAMES.discard(key)
        raise


def _cancel_pending_timers() -> None:
    with _PENDING_LOCK:
        for timer in _PENDING.values():
            timer.cancel()
        _PENDING.clear()


def _shutdown_sync_executor(wait: bool = True) -> None:
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        ex, _EXECUTOR = _EXECUTOR, None
        _INFLIGHT_NAMES.clear()
    if ex is not None:
        ex.shutdown(wait=wait)


_PENDING_LOCK = threading.Lock()
_PENDING: dict[str, threading.Timer] = {}


def _safe_sync(uid: str, repo_key: str, trigger: str) -> None:
    try:
        sync_user_repo(uid, repo_key, trigger=trigger)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] async sync failed uid={uid} repo={repo_key}: {exc}")


def enqueue_sync(uid, repo_key: str, *, trigger: str = "") -> bool:
    uid_s = str(uid or "").strip()
    rk = str(repo_key or "").strip()
    if not uid_s or not rk:
        return False
    _spawn_async(lambda: _safe_sync(uid_s, rk, trigger),
                 f"vcs-sync-{uid_s}-{rk}")
    return True


def enqueue_repo_users(repo_key: str, *, trigger: str = "",
                       extra_users=None) -> int:
    rk = _canonical_repo_key(repo_key)
    users = set(list_repo_related_users(rk))
    for uid in extra_users or ():
        uid_s = str(uid or "").strip()
        if uid_s and uid_s != "0":
            users.add(uid_s)
    if not users:
        return 0
    ordered = sorted(users)

    def _run():
        for uid in ordered:
            _safe_sync(uid, rk, trigger)

    _spawn_async(_run, f"vcs-sync-repo-{rk}")
    return len(ordered)


def _debounce_seconds() -> float:
    value = _env_float("GRAPE_AUTHZ_SYNC_DEBOUNCE_SECONDS", 1.0)
    return max(0.0, value)


def _schedule_debounced(key: str, fn, name: str) -> bool:
    delay = _debounce_seconds()
    if delay <= 0:
        _spawn_async(fn, name)
        return True
    with _PENDING_LOCK:
        if key in _PENDING:
            return False

        def _fire():
            with _PENDING_LOCK:
                _PENDING.pop(key, None)
            fn()

        timer = threading.Timer(delay, _fire)
        timer.daemon = True
        _PENDING[key] = timer
        timer.start()
        return True


def enqueue_user_candidates(uid, *, trigger: str = "login") -> bool:
    uid_s = str(uid or "").strip()
    if not uid_s:
        return False

    def _run():
        for rk in list_user_sync_candidates(uid_s):
            _safe_sync(uid_s, rk, trigger)
        _consume_member_pending_for_user(uid_s)

    return _schedule_debounced(f"user:{uid_s}", _run, f"vcs-sync-user-{uid_s}")


def refresh_user_role(uid, repo_key: str, *, trigger: str = "manual") -> dict:
    return sync_user_repo(uid, repo_key, trigger=trigger)


_MEMBER_EVENT_TOKENS = ("member", "membership", "repository_member", "repo_member")


def _canon_event_header(event_header: str) -> str:
    text = str(event_header or "").strip().lower()
    if text.endswith(" hook"):
        text = text[:-5].strip()
    return text.replace(" ", "_")


def parse_member_event(provider: str, repo_key: str, event_header: str,
                       payload: dict) -> dict | None:
    if not isinstance(payload, dict):
        return None
    canon = _canon_event_header(event_header)
    object_kind = str(payload.get("object_kind") or "").strip().lower()
    if not (any(tok in canon for tok in _MEMBER_EVENT_TOKENS)
            or object_kind in _MEMBER_EVENT_TOKENS):
        return None
    obj = payload.get("object_attributes")
    obj = obj if isinstance(obj, dict) else {}
    action = str(payload.get("action") or obj.get("action")
                 or payload.get("event") or "").strip().lower()
    login = ""
    for key in ("member", "user", "target_user", "assignee", "object_attributes"):
        candidate = payload.get(key)
        if not isinstance(candidate, dict):
            continue
        for field_name in ("login", "username", "name", "external_login"):
            value = str(candidate.get(field_name) or "").strip()
            if value:
                login = value
                break
        if login:
            break
    if not login:
        for field_name in ("member_login", "username", "user_name", "login"):
            value = str(payload.get(field_name) or "").strip()
            if value:
                login = value
                break
    return {"provider": str(provider or "").strip().lower(),
            "repo_key": repo_key, "action": action or "update", "login": login}


_MEMBER_PENDING_PREFIX = "vcs_member_pending:"
_MEMBER_PENDING_MAX = 500
_MEMBER_PENDING_TTL_SECONDS = 7 * 24 * 3600


def _member_pending_key(provider: str, repo_key: str, login: str) -> str:
    raw = f"{provider}\x00{repo_key}\x00{login.lower()}".encode("utf-8")
    return _MEMBER_PENDING_PREFIX + hashlib.sha1(raw).hexdigest()[:32]


def _encode_member_pending(provider: str, repo_key: str, login: str,
                           action: str, at: int) -> str:
    return json.dumps({
        "p": str(provider or "").lower()[:16],
        "r": str(repo_key or "")[:90],
        "l": str(login or "").strip()[:64],
        "a": str(action or "update")[:24],
        "t": int(at),
    }, separators=(",", ":"))


def _decode_member_pending(raw) -> dict | None:
    try:
        data = json.loads(str(raw or ""))
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    provider = str(data.get("p") or "").strip().lower()
    repo_key = str(data.get("r") or "").strip()
    login = str(data.get("l") or "").strip()
    if not provider or not repo_key or not login:
        return None
    try:
        at = int(data.get("t") or 0)
    except (TypeError, ValueError):
        at = 0
    return {"provider": provider, "repo_key": repo_key, "login": login,
            "action": str(data.get("a") or "update"), "at": at}


def _row_pair(row) -> tuple:
    if hasattr(row, "keys"):
        return row["k"], row["v"]
    return row[0], row[1]


def _list_member_pending() -> list[tuple[str, dict]]:
    try:
        rows = db.conn().execute(
            "SELECT k, v FROM grape_t_auth_meta WHERE k LIKE ?",
            (_MEMBER_PENDING_PREFIX + "%",),
        ).fetchall()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] member pending read failed: {exc}")
        return []
    now = time.time()
    out: list[tuple[str, dict]] = []
    for row in rows:
        key, raw = _row_pair(row)
        data = _decode_member_pending(raw)
        if not data:
            continue
        if data["at"] and now - data["at"] > _MEMBER_PENDING_TTL_SECONDS:
            continue
        out.append((str(key), data))
    return sorted(out, key=lambda item: (item[1]["at"], item[0]))


def _delete_member_pending(keys) -> None:
    keys = [str(k) for k in keys or () if k]
    if not keys:
        return
    try:
        conn = db.conn()
        for key in keys:
            conn.execute("DELETE FROM grape_t_auth_meta WHERE k=?", (key,))
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] member pending delete failed: {exc}")


def _prune_member_pending() -> None:
    try:
        conn = db.conn()
        rows = conn.execute(
            "SELECT k, v FROM grape_t_auth_meta WHERE k LIKE ?",
            (_MEMBER_PENDING_PREFIX + "%",),
        ).fetchall()
        now = time.time()
        entries: list[tuple[int, str]] = []
        stale: list[str] = []
        for row in rows:
            key, raw = _row_pair(row)
            data = _decode_member_pending(raw)
            if not data or (data["at"] and now - data["at"] > _MEMBER_PENDING_TTL_SECONDS):
                stale.append(str(key))
                continue
            entries.append((data["at"], str(key)))
        entries.sort()
        if len(entries) > _MEMBER_PENDING_MAX:
            stale.extend(k for _, k in entries[:len(entries) - _MEMBER_PENDING_MAX])
        if stale:
            for key in stale:
                conn.execute("DELETE FROM grape_t_auth_meta WHERE k=?", (key,))
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] member pending prune failed: {exc}")


def _record_member_pending(provider: str, repo_key: str, login: str,
                           action: str) -> bool:
    try:
        rk = _canonical_repo_key(str(repo_key or ""))
        key = _member_pending_key(provider, rk, login)
        value = _encode_member_pending(provider, rk, login, action, int(time.time()))
        conn = db.conn()
        cur = conn.execute("SELECT k FROM grape_t_auth_meta WHERE k=?", (key,)).fetchone()
        if cur:
            conn.execute("UPDATE grape_t_auth_meta SET v=? WHERE k=?", (value, key))
        else:
            conn.execute("INSERT INTO grape_t_auth_meta(k,v) VALUES(?,?)", (key, value))
        conn.commit()
        _prune_member_pending()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] member pending write failed repo={repo_key}: {exc}")
        return False


def _user_provider_logins(uid: str) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    try:
        from src.domains.mgmt.auth.grape_account_db import get_user_identities_with_tokens
        for ident in get_user_identities_with_tokens(str(uid)):
            provider = str(ident.get("provider") or "").strip().lower()
            if not provider:
                continue
            for field in ("external_login", "username", "external_name"):
                login = str(ident.get(field) or "").strip().lower()
                if login:
                    out.add((provider, login))
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] identity lookup failed uid={uid}: {exc}")
    return out


def _consume_member_pending_for_user(uid: str, trigger: str = "") -> int:
    identities = _user_provider_logins(uid)
    if not identities:
        return 0
    consumed = 0
    for key, data in _list_member_pending():
        if (data["provider"], data["login"].lower()) not in identities:
            continue
        entry_trigger = trigger or f"member-pending:{data['action']}"
        try:
            result = sync_user_repo(str(uid), data["repo_key"], trigger=entry_trigger)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[VCS_ROLE_SYNC] member pending sync failed: {exc}")
            continue
        if result.get("state") in ("ok", "denied"):
            _delete_member_pending([key])
            consumed += 1
    return consumed


def _consume_member_pending() -> int:
    consumed = 0
    for key, data in _list_member_pending():
        try:
            from src.domains.mgmt.public import resolve_user_id_by_platform_login
            uid = str(resolve_user_id_by_platform_login(
                data["provider"], data["login"]) or "").strip()
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[VCS_ROLE_SYNC] member pending resolve failed: {exc}")
            continue
        if not uid:
            continue
        try:
            result = sync_user_repo(uid, data["repo_key"],
                                    trigger=f"member-pending:{data['action']}")
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[VCS_ROLE_SYNC] member pending sync failed uid={uid}: {exc}")
            continue
        if result.get("state") in ("ok", "denied"):
            _delete_member_pending([key])
            consumed += 1
    return consumed


def handle_member_event(provider: str, repo_key: str, event_header: str,
                        payload: dict) -> dict:
    parsed = parse_member_event(provider, repo_key, event_header, payload)
    if parsed is None:
        return {"handled": False}
    action = parsed["action"]
    login = parsed["login"]
    if not login:
        return {"handled": True, "enqueued": False, "action": action,
                "reason": "MEMBER_LOGIN_MISSING"}
    uid = 0
    try:
        from src.domains.mgmt.public import resolve_user_id_by_platform_login
        uid = resolve_user_id_by_platform_login(parsed["provider"], login) or 0
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] member user lookup failed provider={provider}: {exc}")
    if not uid:
        _record_member_pending(parsed["provider"], parsed["repo_key"], login, action)
        return {"handled": True, "enqueued": False, "action": action,
                "reason": "USER_NOT_MAPPED"}
    enqueued = enqueue_sync(str(uid), parsed["repo_key"],
                            trigger=f"webhook-member:{action}")
    return {"handled": True, "enqueued": bool(enqueued), "action": action,
            "uid": str(uid)}


def _binding_snapshot_state(uid, repo_key: str, scope_ref: str) -> dict:
    state = {"scope": scope_ref, "sync": [], "legacy": [], "manual": [],
             "subject_exists": False}
    if not scope_ref:
        return state
    ref = _subject_ref(uid)
    try:
        sub = service.get_subject(ref)
        if sub is None:
            return state
        state["subject_exists"] = True
        active = _active_repo_bindings(sub["id"], scope_ref)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] inspect failed repo={repo_key}: {exc}")
        state["error"] = True
        return state
    state["sync"] = [r["code"] for r in active
                     if str(r.get("granted_by") or "") == _SYNC_SOURCE]
    state["legacy"] = [r["code"] for r in active
                       if str(r.get("granted_by") or "") == _LEGACY_SOURCE]
    state["manual"] = [r["code"] for r in active
                       if str(r.get("granted_by") or "") not in (_SYNC_SOURCE, _LEGACY_SOURCE)]
    return state


def _apply_probed_snapshot(uid, repo_key: str, snapshot: dict, *,
                           scope: str | None = None, trigger: str = "") -> dict:
    save_snapshot(uid, repo_key, snapshot)
    result = apply_snapshot(uid, repo_key, snapshot, scope=scope)
    result["trigger"] = trigger
    return result


def _plan_change(uid, repo_key: str, snapshot: dict, scope_ref: str) -> dict:
    state, target = project_snapshot(snapshot or {})
    plan = {"state": state, "target": target, "action": "noop",
            "add": [], "remove": [], "manual_override": False}
    if not scope_ref:
        plan["action"] = "skip_scope_unresolved"
        return plan
    current = _binding_snapshot_state(uid, repo_key, scope_ref)
    if current.get("error"):
        plan["action"] = "error"
        return plan
    sync_codes = list(current["sync"])
    legacy_codes = list(current["legacy"])
    manual_codes = list(current["manual"])
    if state == "unknown":
        plan["action"] = "preserve_unknown"
        return plan
    if manual_codes:
        plan["manual_override"] = True
        plan["remove"] = sync_codes
        plan["action"] = "manual_override"
        return plan
    if state == "denied":
        plan["remove"] = sync_codes
        plan["action"] = "revoked_denied"
        return plan
    if legacy_codes:
        plan["action"] = "preserve_legacy"
        return plan
    if not target:
        plan["remove"] = sync_codes
        plan["action"] = "revoked_no_target"
        return plan
    plan["add"] = [target] if target not in sync_codes else []
    plan["remove"] = [code for code in sync_codes if code != target]
    plan["action"] = "synced" if plan["add"] or plan["remove"] else "noop"
    return plan


def _record_last_run(out: dict) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _meta_set("vcs_role_sync_last_run_at", ts)
    _meta_set("vcs_role_sync_last_result", "ok" if int(out.get("failed") or 0) == 0 else "failed")
    counts = {k: int(out.get(k) or 0) for k in
              ("candidates", "add", "remove", "keep", "unknown",
               "manual_override", "legacy", "failed")}
    _meta_set("vcs_role_sync_last_counts", json.dumps(counts, separators=(",", ":")))


_SYNC_FAILURE_ACTIONS = ("error", "grant_error", "skip_scope_unresolved", "skip_no_subject")


def _candidate_cursor(item: dict) -> str:
    return f"{item.get('uid') or ''}\x00{item.get('repo_key') or ''}"


def migrate_repo_authz(old_repo_key: str, new_repo_key: str, *,
                       old_scope: str = "", new_scope: str = "") -> dict:
    """仓库改名后迁移 VCS 快照与旧 scope 的 authz 绑定（冲突保留新 scope）。"""
    old_rk = _canonical_repo_key(old_repo_key)
    new_rk = _canonical_repo_key(new_repo_key)
    out = {"snapshots": 0, "bindings": 0, "conflicts": 0}
    if not old_rk or not new_rk or old_rk == new_rk:
        return out
    try:
        c = db.conn()
        rows = c.execute(
            "SELECT user_id FROM grape_t_auth_vcs_snapshot WHERE LOWER(repo_key)=LOWER(?)",
            (old_rk,),
        ).fetchall()
        for row in rows or []:
            uid = str(dict(row).get("user_id") if hasattr(row, "keys") else row[0])
            if not uid:
                continue
            if c.execute(
                    "SELECT 1 FROM grape_t_auth_vcs_snapshot WHERE user_id=?"
                    " AND LOWER(repo_key)=LOWER(?)",
                    (uid, new_rk)).fetchone():
                c.execute("DELETE FROM grape_t_auth_vcs_snapshot WHERE user_id=?"
                          " AND LOWER(repo_key)=LOWER(?)",
                          (uid, old_rk))
            else:
                c.execute(
                    "UPDATE grape_t_auth_vcs_snapshot SET repo_key=?"
                    " WHERE user_id=? AND LOWER(repo_key)=LOWER(?)",
                    (new_rk, uid, old_rk))
            out["snapshots"] += 1
        if old_scope and new_scope and old_scope != new_scope:
            _migrate_scope_bindings(c, old_scope, new_scope, out)
        c.commit()
        if out["bindings"] or out["conflicts"]:
            service._bump()
        if out["snapshots"] or out["bindings"] or out["conflicts"]:
            service._audit_change("authz_binding_migrated", {
                "repo_key": new_rk, "old_repo_key": old_rk,
                "old_scope": old_scope, "new_scope": new_scope,
                "snapshots": out["snapshots"], "bindings": out["bindings"],
                "conflicts": out["conflicts"], "operator_id": "system",
                "operator_type": "system",
                "operator_source": "system:vcs_role_sync",
            })
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] migrate repo authz failed {old_rk}->{new_rk}: {exc}")
        raise
    return out


def _migrate_scope_bindings(c, old_scope: str, new_scope: str, out: dict) -> None:
    c.execute(
        "UPDATE grape_t_auth_binding SET scope_ref=?"
        " WHERE scope_ref=? AND status!='active'",
        (new_scope, old_scope),
    )
    active = c.execute(
        "SELECT id, subject_id, bundle_id FROM grape_t_auth_binding"
        " WHERE scope_ref=? AND status='active'",
        (old_scope,),
    ).fetchall()
    ts = time.time()
    for row in active or []:
        d = dict(row) if hasattr(row, "keys") else {
            "id": row[0], "subject_id": row[1], "bundle_id": row[2]}
        existing = c.execute(
            "SELECT id FROM grape_t_auth_binding WHERE subject_id=?"
            " AND bundle_id=? AND scope_ref=? AND status='active'",
            (d["subject_id"], d["bundle_id"], new_scope),
        ).fetchone()
        if existing:
            c.execute(
                "UPDATE grape_t_auth_binding SET status='revoked', revoked_at=?,"
                " valid_until=?, active_flag=NULL WHERE id=?",
                (ts, ts, d["id"]),
            )
            out["conflicts"] += 1
        else:
            c.execute(
                "UPDATE grape_t_auth_binding SET scope_ref=? WHERE id=?",
                (new_scope, d["id"]),
            )
            out["bindings"] += 1


def migrate_scope_authz(old_scope: str, new_scope: str) -> dict:
    """组织归属变化后迁移旧作用域的 authz 绑定（仓库键不变）。"""
    old_s = str(old_scope or "").strip()
    new_s = str(new_scope or "").strip()
    out = {"bindings": 0, "conflicts": 0}
    if not old_s or not new_s or old_s == new_s:
        return out
    try:
        c = db.conn()
        _migrate_scope_bindings(c, old_s, new_s, out)
        c.commit()
        if out["bindings"] or out["conflicts"]:
            service._bump()
            service._audit_change("authz_binding_migrated", {
                "old_scope": old_s, "new_scope": new_s,
                "bindings": out["bindings"], "conflicts": out["conflicts"],
                "operator_id": "system", "operator_type": "system",
                "operator_source": "system:vcs_role_sync",
            })
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] migrate scope authz failed {old_s}->{new_s}: {exc}")
        raise
    return out


def reconcile_vcs_roles(*, dry_run: bool = False, limit: int = 0,
                        batch_size: int | None = None,
                        rate_limit_seconds: float | None = None,
                        probe=None) -> dict:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("vcs.sync.reconcile", {
            "dry_run": bool(dry_run),
            "batch_size": int(batch_size or 0),
    }), feature_profile({"feature": "vcs.sync", "operation": "reconcile"}):
        return _reconcile_vcs_roles(dry_run=dry_run, limit=limit,
                                    batch_size=batch_size,
                                    rate_limit_seconds=rate_limit_seconds,
                                    probe=probe)


def _reconcile_vcs_roles(*, dry_run: bool = False, limit: int = 0,
                        batch_size: int | None = None,
                        rate_limit_seconds: float | None = None,
                        probe=None) -> dict:
    try:
        candidates = list_backfill_candidates()
    except CandidateScanError as exc:
        log.warning(f"[VCS_ROLE_SYNC] reconcile candidate scan failed: {exc}")
        out = {"dry_run": bool(dry_run), "candidates": 0,
               "add": 0, "remove": 0, "keep": 0, "unknown": 0,
               "manual_override": 0, "legacy": 0, "failed": 1, "applied": 0,
               "error": "candidate_scan_failed", "items": []}
        if not dry_run:
            _record_last_run(out)
        return out
    out = {"dry_run": bool(dry_run), "candidates": len(candidates),
           "add": 0, "remove": 0, "keep": 0, "unknown": 0,
           "manual_override": 0, "legacy": 0, "failed": 0, "applied": 0,
           "items": []}
    if limit and int(limit) > 0:
        todo = candidates[:int(limit)]
    else:
        todo = candidates
    size = batch_size if batch_size is not None else int(_env_float("GRAPE_AUTHZ_SYNC_BATCH_SIZE", 0))
    if size and size > 0 and len(todo) > size:
        cursor = _meta_get("vcs_role_sync_cursor")
        if cursor:
            head = [c for c in todo if _candidate_cursor(c) > cursor]
            tail = [c for c in todo if _candidate_cursor(c) <= cursor]
            todo = head + tail
        todo = todo[:size]
    rate = (rate_limit_seconds if rate_limit_seconds is not None
            else _env_float("GRAPE_AUTHZ_SYNC_RATE_LIMIT_SECONDS", 0.0))
    probe_fn = probe or probe_snapshot
    last_cursor = ""
    for index, item in enumerate(todo):
        uid = str(item.get("uid") or "")
        rk = str(item.get("repo_key") or "")
        if not uid or not rk:
            continue
        last_cursor = _candidate_cursor(item)
        scope_ref = str(item.get("scope") or "")
        if not scope_ref:
            try:
                scope_ref = repo_scope_for(rk)
            except Exception:  # noqa: BLE001
                scope_ref = ""
        try:
            snapshot = probe_fn(uid, rk)
        except Exception as exc:  # noqa: BLE001
            out["failed"] += 1
            out["items"].append({"uid": uid, "repo_key": rk, "action": "probe_failed",
                                 "error": str(exc)[:200]})
            log.warning(f"[VCS_ROLE_SYNC] reconcile probe failed uid={uid} repo={rk}: {exc}")
            continue
        plan = _plan_change(uid, rk, snapshot, scope_ref)
        action = plan["action"]
        if action == "preserve_unknown":
            out["unknown"] += 1
        elif action == "manual_override":
            out["manual_override"] += 1
        elif action == "preserve_legacy":
            out["legacy"] += 1
        out["add"] += len(plan["add"])
        out["remove"] += len(plan["remove"])
        if action in ("noop", "preserve_unknown", "manual_override", "preserve_legacy"):
            out["keep"] += 1
        if action in _SYNC_FAILURE_ACTIONS:
            out["failed"] += 1
        if action != "noop":
            out["items"].append({
                "uid": uid, "repo_key": rk, "action": action,
                "state": plan["state"], "add": list(plan["add"]),
                "remove": list(plan["remove"]),
            })
        if dry_run or action in _SYNC_FAILURE_ACTIONS:
            continue
        try:
            result = _apply_probed_snapshot(uid, rk, snapshot, scope=scope_ref,
                                            trigger="reconcile")
            out["applied"] += 1
            if str(result.get("action") or "") in _SYNC_FAILURE_ACTIONS:
                out["failed"] += 1
        except Exception as exc:  # noqa: BLE001
            out["failed"] += 1
            log.warning(f"[VCS_ROLE_SYNC] reconcile apply failed uid={uid} repo={rk}: {exc}")
        if rate > 0 and index + 1 < len(todo):
            time.sleep(rate)
    if not dry_run:
        if last_cursor:
            _meta_set("vcs_role_sync_cursor", last_cursor)
        _record_last_run(out)
        _consume_member_pending()
    return out


def backfill_vcs_roles(*, dry_run: bool = False, limit: int = 0) -> dict:
    return reconcile_vcs_roles(dry_run=dry_run, limit=limit)


def _parse_iso_utc(text: str) -> float | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _clamp_ratio(value: float, default: float) -> float:
    if not math.isfinite(value):
        return default
    return min(1.0, max(0.0, value))


def _sync_thresholds() -> dict:
    min_cov = _clamp_ratio(_env_float("GRAPE_AUTHZ_SYNC_MIN_COVERAGE", 0.8), 0.8)
    max_unknown = _clamp_ratio(_env_float("GRAPE_AUTHZ_SYNC_MAX_UNKNOWN_RATIO", 0.2), 0.2)
    interval = _env_float("GRAPE_AUTHZ_SYNC_RECONCILE_INTERVAL_SECONDS", 300.0)
    if not math.isfinite(interval) or interval <= 0:
        interval = 300.0
    max_age = _env_float("GRAPE_AUTHZ_SYNC_MAX_AGE_SECONDS", max(900.0, interval * 3))
    if not math.isfinite(max_age) or max_age <= 0:
        max_age = max(900.0, interval * 3)
    return {"min_coverage": min_cov, "max_unknown_ratio": max_unknown,
            "max_age_seconds": max_age}


def _snapshot_state_map() -> dict[tuple[str, str], str]:
    out: dict[tuple[str, str], str] = {}
    try:
        rows = db.conn().execute(
            "SELECT user_id, repo_key, state FROM grape_t_auth_vcs_snapshot").fetchall()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] snapshot table scan failed: {exc}")
        raise SnapshotScanError(str(exc)) from exc
    for r in rows:
        if not r:
            continue
        d = dict(r) if hasattr(r, "keys") else {
            "user_id": r[0], "repo_key": r[1], "state": r[2]}
        uid = str(d.get("user_id") or "").strip()
        rk = str(d.get("repo_key") or "").strip().lower()
        state = str(d.get("state") or "").strip().lower()
        if uid and rk and state:
            out[(uid, rk)] = state
    try:
        state_rows = _mgmt_rows("vcs_sync_user_repo_states", strict=True)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] snapshot state scan failed: {exc}")
        raise SnapshotScanError(str(exc)) from exc
    for r in state_rows:
        if not r or len(r) < 3:
            continue
        uid = str(r[0] or "").strip()
        rk = str(r[1] or "").strip().lower()
        state = str(r[2] or "").strip().lower()
        if uid and rk and state and (uid, rk) not in out:
            out[(uid, rk)] = state
    return out


def sync_status() -> dict:
    scan_failed = False
    try:
        candidates = list_backfill_candidates()
    except CandidateScanError as exc:
        log.warning(f"[VCS_ROLE_SYNC] status candidate scan failed: {exc}")
        candidates = []
        scan_failed = True
    total = len(candidates)
    flags_by_pair: dict[tuple[str, str], dict[str, bool]] = {}
    try:
        rows = db.conn().execute(
            "SELECT DISTINCT s.external_ref, b.scope_ref, b.granted_by"
            " FROM grape_t_auth_binding b"
            " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
            " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
            " WHERE b.status='active'"
            " AND u.code IN ('repo-viewer','repo-developer','repo-maintainer','repo-admin')"
        ).fetchall()
        for r in rows:
            ref = str(r[0] or "")
            if not ref.startswith("grape:"):
                continue
            scope = str(r[1] or "")
            granted_by = str(r[2] or "")
            slot = flags_by_pair.setdefault((ref[6:], scope),
                                            {"sync": False, "manual": False, "legacy": False})
            if granted_by == _SYNC_SOURCE:
                slot["sync"] = True
            elif granted_by == _LEGACY_SOURCE:
                slot["legacy"] = True
            else:
                slot["manual"] = True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] status binding scan failed: {exc}")
        scan_failed = True
    snapshot_scan_failed = False
    try:
        snapshot_state = _snapshot_state_map()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] status snapshot scan failed: {exc}")
        snapshot_state = {}
        snapshot_scan_failed = True
    synced = 0
    pending = 0
    manual_override = 0
    legacy = 0
    denied = 0
    for c in candidates:
        uid = str(c.get("uid") or "")
        rk = _canonical_repo_key(str(c.get("repo_key") or "")).lower()
        scope = str(c.get("scope") or "")
        flags = flags_by_pair.get((uid, scope))
        if flags and flags["sync"]:
            synced += 1
        elif flags and flags["manual"]:
            manual_override += 1
        elif flags and flags["legacy"]:
            legacy += 1
        elif snapshot_state.get((uid, rk)) == "denied":
            denied += 1
        else:
            pending += 1
    eligible = synced + pending
    coverage = (synced / eligible) if eligible else 1.0
    snapshot_rows = len(snapshot_state)
    unknown_rows = sum(1 for v in snapshot_state.values() if v == "unknown")
    unknown_ratio = (unknown_rows / snapshot_rows) if snapshot_rows else 0.0
    last_run_at = _meta_get("vcs_role_sync_last_run_at")
    last_result = _meta_get("vcs_role_sync_last_result")
    thresholds = _sync_thresholds()
    alerts: list[str] = []
    if scan_failed:
        alerts.append("candidate_scan_failed")
    if snapshot_scan_failed:
        alerts.append("snapshot_scan_failed")
    if last_result == "failed":
        alerts.append("last_reconcile_failed")
    if total > 0:
        if coverage < thresholds["min_coverage"]:
            alerts.append("coverage_below_threshold")
        if unknown_ratio > thresholds["max_unknown_ratio"]:
            alerts.append("unknown_ratio_too_high")
        last_ts = _parse_iso_utc(last_run_at)
        if last_ts is None:
            alerts.append("reconcile_never_run")
        elif (time.time() - last_ts) > thresholds["max_age_seconds"]:
            alerts.append("reconcile_stale")
    status = {
        "ok": not alerts,
        "alerts": alerts,
        "candidates": total,
        "synced": synced,
        "pending": pending,
        "manual_override": manual_override,
        "legacy": legacy,
        "denied": denied,
        "coverage": round(coverage, 4),
        "unknown": unknown_rows,
        "snapshot_rows": snapshot_rows,
        "unknown_ratio": round(unknown_ratio, 4),
        "last_run_at": last_run_at,
        "last_result": last_result,
        "thresholds": thresholds,
    }
    try:
        from src.domains.authz import observability as _obs
        _obs.observe_vcs_sync(status)
    except Exception as exc:  # noqa: BLE001
        log.debug(f"[VCS_ROLE_SYNC] observe status failed: {exc}")
    return status


def enforce_gate(status: dict | None = None) -> dict:
    status = status if status is not None else sync_status()
    return {"ok": bool(status["ok"]), "alerts": list(status["alerts"]),
            "coverage": status["coverage"], "pending": status["pending"],
            "unknown_ratio": status["unknown_ratio"],
            "last_run_at": status["last_run_at"],
            "last_result": status["last_result"],
            "thresholds": status["thresholds"]}


_SYNC_TASKS: set = set()


def start_vcs_role_sync_scheduler(interval: float | None = None):
    from src.domains.mgmt.user.periodic_worker import (
        run_blocking_cycle, run_periodic_loop, start_periodic_task,
    )

    raw_interval = (interval if interval is not None else
                    _env_float("GRAPE_AUTHZ_SYNC_RECONCILE_INTERVAL_SECONDS", 300.0))
    try:
        interval_s = float(raw_interval)
    except (TypeError, ValueError):
        interval_s = 300.0
    if not math.isfinite(interval_s) or interval_s <= 0:
        interval_s = 300.0
    raw_initial = os.environ.get(
        "GRAPE_AUTHZ_SYNC_RECONCILE_INITIAL_DELAY_SECONDS", "60").strip()
    try:
        initial = float(raw_initial) if raw_initial else 60.0
    except ValueError:
        initial = 60.0
    if not math.isfinite(initial) or initial < 0:
        initial = 0.0

    async def _cycle():
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        with feature_span("vcs.sync.cycle", {"interval": interval_s}), \
                feature_profile({"feature": "vcs.sync", "operation": "cycle"}):
            try:
                await run_blocking_cycle(reconcile_vcs_roles)
                status = await run_blocking_cycle(sync_status)
                if status.get("alerts"):
                    log.warning(
                        f"[VCS_ROLE_SYNC] gate alerts={','.join(status['alerts'])} "
                        f"coverage={status['coverage']} pending={status['pending']}"
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning(f"[VCS_ROLE_SYNC] reconcile cycle failed: {exc}")

    def _factory():
        return run_periodic_loop("vcs role sync", interval_s, initial, _cycle)

    return start_periodic_task("vcs-role-sync-reconcile", _factory, _SYNC_TASKS,
                               f"VCS role sync scheduler (interval={interval_s}s)")


async def stop_vcs_role_sync_scheduler():
    import asyncio

    _cancel_pending_timers()
    from src.domains.mgmt.user.periodic_worker import stop_periodic_tasks
    await stop_periodic_tasks(_SYNC_TASKS, "VCS role sync scheduler")
    await asyncio.to_thread(_shutdown_sync_executor, True)
