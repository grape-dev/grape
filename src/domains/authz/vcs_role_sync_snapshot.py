"""VCS 角色快照存储。"""

from __future__ import annotations

from datetime import datetime, timezone

from src.domains.authz import db
from src.domains.authz.vcs_role_sync_common import (
    SnapshotScanError, _canonical_repo_key, _mgmt_rows,
)
from src.domains.authz.vcs_role_sync_roles import canonical_role, project_snapshot
from src.kernel.config import log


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