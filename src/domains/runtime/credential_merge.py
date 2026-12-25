from __future__ import annotations

from collections import defaultdict

from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS


class CredentialOwnerUnresolved(RuntimeError):
    pass


def _ts(value) -> float:
    from src.domains.runtime.public import parse_dt
    return parse_dt(value) or 0.0


def _credential_owner_id(scope: str, owner_id: str, owner_name: str) -> str:
    if scope != "user":
        return ""
    _oid = str(owner_id or "").strip()
    _uname = str(owner_name or "").strip()
    if _uname:
        try:
            from src.domains.mgmt.public import account_id_by_username_first_any
            _aid = account_id_by_username_first_any(_uname)
        except DB_ERRORS as exc:
            log.warning(
                f"merge_duplicate_worker_credentials owner lookup failed owner={_uname}: {exc}")
            _aid = None
        if _aid:
            return str(_aid)
    if _oid:
        try:
            from src.domains.mgmt.public import account_username_by_id_any
            _exists = account_username_by_id_any(_oid)
        except DB_ERRORS as exc:
            log.warning(
                f"merge_duplicate_worker_credentials owner fallback check failed "
                f"owner_id={_oid}: {exc}")
            _exists = ""
        if _exists:
            return _oid
    raise CredentialOwnerUnresolved(
        f"cannot confirm user-scope credential owner (owner_id={_oid!r}, owner_name={_uname!r})")


def _provider_credential_refs() -> set:
    from src.domains.mgmt import public as _mgmt_pub
    _pids = _mgmt_pub.sandbox_provider_ids_all()
    _idmap = _mgmt_pub.sandbox_provider_credential_ids(_pids) or {}
    refs = {int(v) for v in _idmap.values() if str(v or "").isdigit()}
    refs.update(int(cid) for cid in
                (_mgmt_pub.sandbox_provider_worker_credential_ids(_pids) or []))
    return refs


def _build_plan(rows: list, counts: dict, provider_refs: set) -> list:
    groups: dict = defaultdict(list)
    for r in rows:
        cid = int(r[0])
        ctype = str(r[6] or "worker").strip().lower()
        platform = str(r[7] or "").strip()
        scope = str(r[3] or "").strip().lower()
        device = str(r[2] or "").strip().lower()
        if not device or ctype not in ("worker", "") or platform or scope == "repo":
            continue
        groups[(device, scope, str(r[4] or "").strip())].append({
            "id": cid, "name": r[1] or "", "device_name": r[2] or "",
            "scope": scope, "owner_name": r[4] or "",
            "owner_id": (r[10] if len(r) > 10 else "") or "",
            "last_seen_at": r[8] or "", "credential_uid": r[9] or "",
            "runtime_count": counts.get(cid, 0),
        })

    plan = []
    for key, items in groups.items():
        if len(items) < 2:
            continue
        if any(it["id"] in provider_refs for it in items):
            plan.append({"device_name": key[0], "scope": key[1], "owner": key[2],
                         "keeper": items[0]["id"], "dropped": [],
                         "skipped": "sandbox_provider_ref"})
            continue
        ordered = sorted(items, key=lambda it: (-it["runtime_count"],
                                                -_ts(it["last_seen_at"]), it["id"]))
        keeper = ordered[0]
        dropped = [it for it in ordered[1:]]
        try:
            keeper_owner_id = _credential_owner_id(
                keeper["scope"], keeper.get("owner_id", ""),
                keeper.get("owner_name", ""))
        except CredentialOwnerUnresolved as exc:
            log.warning(
                f"merge_duplicate_worker_credentials skip device={key[0]}: {exc}")
            plan.append({"device_name": key[0], "scope": key[1], "owner": key[2],
                         "keeper": keeper["id"], "dropped": [],
                         "skipped": "owner_unresolved"})
            continue
        plan.append({"device_name": key[0], "scope": key[1], "owner": key[2],
                     "keeper": keeper["id"], "dropped": [it["id"] for it in dropped],
                     "keeper_name": keeper["name"],
                     "keeper_owner_id": keeper_owner_id,
                     "runtimes": sum(
                         it["runtime_count"] for it in items)})
    return plan


def validate_merge_references(c, keeper_id: int, dropped_ids: list) -> None:
    ids = [int(keeper_id)] + [int(x) for x in dropped_ids]
    ph = ",".join("?" * len(ids))
    c.execute(
        "SELECT name, COALESCE(scope,''), COALESCE(owner_id,''), COALESCE(host_name,'') "
        f"FROM agent_runtimes WHERE credential_id IN ({ph})", tuple(ids))
    seen = set()
    for row in (c.fetchall() or []):
        key = (row[0], row[1], row[2], row[3])
        if key in seen:
            raise RuntimeError(
                f"merge_duplicate_worker_credentials cannot repoint runtimes: "
                f"duplicate key {key!r} between keeper {keeper_id} and dropped {dropped_ids}")
        seen.add(key)
    from src.domains.mgmt import public as _mgmt_pub
    refs = _mgmt_pub.runtime_credential_external_references(dropped_ids)
    if (refs.get("install_hosts") or refs.get("install_records")):
        raise RuntimeError(
            f"merge_duplicate_worker_credentials cannot repoint external refs "
            f"for dropped credentials {dropped_ids}: {refs}")


def _repoint_dropped_repo_links(c, keeper_id: int, dropped_id: int) -> int:
    c.execute(
        "SELECT id, repo_key FROM grape_t_runtime_credential_repos "
        "WHERE credential_id=?", (int(dropped_id),))
    links = list(c.fetchall() or [])
    for link_id, repo_key in links:
        c.execute(
            "SELECT 1 FROM grape_t_runtime_credential_repos "
            "WHERE credential_id=? AND repo_key=? LIMIT 1", (int(keeper_id), repo_key))
        if c.fetchone():
            c.execute("DELETE FROM grape_t_runtime_credential_repos WHERE id=?", (link_id,))
        else:
            c.execute(
                "UPDATE grape_t_runtime_credential_repos SET credential_id=? WHERE id=?",
                (int(keeper_id), link_id))
    return len(links)


def _apply_plan(plan: list, rows: list, out: dict) -> list:
    from src.domains.runtime.public import _any_sql, _any_tx
    uid_by_id = {int(it[0]): str(it[9] or "") for it in rows}
    merged_groups = []
    with _any_tx() as c:
        for p in plan:
            dropped_ids = p.get("dropped") or []
            if not dropped_ids:
                continue
            validate_merge_references(c, int(p["keeper"]), dropped_ids)
        for p in plan:
            dropped_ids = p.get("dropped") or []
            if not dropped_ids:
                continue
            keeper_id = int(p["keeper"])
            keeper_row = next((it for it in rows if int(it[0]) == keeper_id), None)
            keeper_uid = str(keeper_row[9] or "") if keeper_row else ""
            keeper_scope = str(keeper_row[3] or "").strip().lower() if keeper_row else ""
            keeper_owner_id = str(p.get("keeper_owner_id") or "")
            group_deleted_credentials = 0
            group_deleted_repo_links = 0
            group_reassigned_runtimes = 0
            for did in dropped_ids:
                c.execute("SELECT COUNT(*) FROM agent_runtimes WHERE credential_id=?",
                          (int(did),))
                expected_runtimes = int((c.fetchone() or [0])[0] or 0)
                cur = c.execute(
                    _any_sql("runtime_credential_merge_reassign"),
                    (keeper_id, keeper_scope, keeper_owner_id, keeper_uid, int(did)))
                reassigned = int(getattr(cur, "rowcount", 0) or 0)
                if reassigned != expected_runtimes:
                    raise RuntimeError(
                        f"merge_duplicate_worker_credentials runtime reassign incomplete "
                        f"dropped={did} expected={expected_runtimes} reassigned={reassigned}")
                out["reassigned_runtimes"] += reassigned
                group_reassigned_runtimes += reassigned
                handled_links = _repoint_dropped_repo_links(c, keeper_id, did)
                out["deleted_repo_links"] += handled_links
                group_deleted_repo_links += handled_links
                cur = c.execute(_any_sql("runtime_credential_merge_drop_worker"), (str(did),))
                deleted_creds = int(getattr(cur, "rowcount", 0) or 0)
                out["deleted_credentials"] += deleted_creds
                group_deleted_credentials += deleted_creds
            merged_groups.append({
                "device_name": p.get("device_name", ""),
                "keeper_uid": uid_by_id.get(keeper_id, ""),
                "dropped_uids": [uid_by_id.get(int(did), "") for did in dropped_ids],
                "reassigned_runtimes": group_reassigned_runtimes,
                "deleted_credentials": group_deleted_credentials,
                "deleted_repo_links": group_deleted_repo_links,
            })
    for grp in merged_groups:
        try:
            from src.domains.mgmt.auth.audit import log_audit
            log_audit("runtime_credentials_merged", user_id="system", operator_id="0",
                      detail={"source": "merge_duplicate_worker_credentials", **grp})
        except Exception as exc:
            log.warning(f"merge_duplicate_worker_credentials audit failed: {exc}")
    return merged_groups


def merge_duplicate_worker_credentials(dry_run: bool = True) -> dict:
    from src.domains.runtime.public import read_all_any
    rows = read_all_any("runtime_credentials_worker_active")
    counts = {int(r[0]): int(r[1] or 0)
              for r in read_all_any("runtime_counts_by_credential")}
    provider_refs = _provider_credential_refs()
    plan = _build_plan(rows, counts, provider_refs)
    out = {"dry_run": bool(dry_run), "groups": plan,
           "duplicate_groups": len([p for p in plan if p.get("dropped")]),
           "reassigned_runtimes": 0, "deleted_credentials": 0,
           "deleted_repo_links": 0}
    if dry_run:
        return out
    _apply_plan(plan, rows, out)
    return out
