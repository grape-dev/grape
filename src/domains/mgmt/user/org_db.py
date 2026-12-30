from __future__ import annotations

import inspect

from src.kernel.session_manager import db, db_lock
from src.kernel.config import log
from src.kernel.lock import (
    acquire_lock_with_retry,
    release_lock,
    repo_dispatch_lease_key,
)







_ORG_REPO_BIND_LEASE_TTL = 30  
_ORG_REPO_BIND_LOCK_ATTEMPTS = 20  
_ORG_REPO_BIND_LOCK_INTERVAL = 0.05  
_REPO_DISPATCH_LEASE_TTL = 30
# 综合组织预取分批大小：低于 SQLite SQLITE_MAX_VARIABLE_NUMBER=999，留参数余量。
ORG_PREFETCH_BATCH_SIZE = 200


def _seed_org_overview_basic(org: dict) -> None:
    try:
        from src.domains.mgmt import org_context_store as _ocs
        content = (
            "# 组织概览\n\n"
            f"- 名称：{org.get('name') or ''}\n"
            f"- Slug：{org.get('slug') or ''}\n"
            f"- 描述：{org.get('description') or '（未填写）'}\n"
            "- 类型：团队组织\n"
            f"- Owner：{org.get('owner_id') or ''}\n"
            f"- 创建时间：{org.get('created_at') or ''}\n"
            "\n> 系统自动生成；组织仓库、流水线场景与关联仓库会在 provisioning 完成后补充。\n"
        )
        _ocs.upsert_context(
            str(org.get("id") or ""), "brief", "overview", "组织概览", content,
            owner_id=str(org.get("owner_id") or ""), user_id=str(org.get("owner_id") or ""))
    except Exception as e:
        log.warning(f"seed org overview failed org={org.get('id')}: {e}")


class _OwnedCursor:

    def __init__(self, conn, cursor):
        self._conn = conn
        self._cur = cursor

    def __getattr__(self, item):
        return getattr(self._cur, item)

    def close(self):
        try:
            self._cur.close()
        finally:
            try:
                self._conn.close()
            except Exception as _e:
                log.debug(f"cursor close failed: {_e}")


class _MgmtDbProxy:

    def cursor(self, *a, **kw):
        from src.kernel import db_registry
        if db_registry.current_domain() == "mgmt":
            from src.kernel.session_manager import db as _main
            return _main.cursor(*a, **kw)
        if db_registry.uses_own_dsn("mgmt"):
            _conn = db_registry.new_connection("mgmt")
            return _OwnedCursor(_conn, _conn.cursor(*a, **kw))
        from src.kernel.session_manager import db as _main
        return _main.cursor(*a, **kw)

    def commit(self):
        from src.kernel import db_registry
        if db_registry.current_domain() == "mgmt":
            from src.kernel.session_manager import db as _main
            return _main.commit()
        if db_registry.uses_own_dsn("mgmt"):
            return None
        from src.kernel.session_manager import db as _main
        return _main.commit()

    def rollback(self):
        from src.kernel import db_registry
        if db_registry.current_domain() == "mgmt":
            from src.kernel.session_manager import db as _main
            return _main.rollback()
        if db_registry.uses_own_dsn("mgmt"):
            try:
                db_registry.domain_db("mgmt").rollback()
            except Exception as _e:
                log.debug(f"domain rollback failed: {_e}")
            return None
        from src.kernel.session_manager import db as _main
        return _main.rollback()

    def __getattr__(self, item):
        from src.kernel.session_manager import db as _main
        return getattr(_main, item)


_mg_db = _MgmtDbProxy()
db = _mg_db


def _authz_sync():
    try:
        from src.domains.authz import membership_sync
        return membership_sync
    except Exception as _e:  
        log.debug(f"authz membership_sync unavailable: {_e}")
        return None


def create_org(name: str, slug: str, owner_id: str, description: str = "",
               is_personal: int = 0, extra_fields: dict | None = None) -> dict | None:
    extra = dict(extra_fields or {})
    invalid = set(extra) - _PROVISION_FIELDS
    if invalid:
        raise ValueError(f"invalid organization create fields: {sorted(invalid)}")
    try:
        from src.kernel.id_gen import uuid7_str
        with db_lock:
            c = db.cursor()
            owner_id = str(owner_id)
            org_id = uuid7_str()
            cols = ["id", "name", "slug", "description", "owner_id", "is_personal"]
            values = [org_id, name, slug, description, owner_id, is_personal]
            for key, value in extra.items():
                cols.append(key)
                values.append(value)
            c.execute(
                f"INSERT INTO organization ({', '.join(cols)}) "
                f"VALUES ({', '.join('?' for _ in cols)})",
                values,
            )
            c.execute(
                "INSERT OR IGNORE INTO org_member (org_id, user_id, role) VALUES (?, ?, 'owner')",
                (org_id, owner_id)
            )
            db.commit()
        _sync = _authz_sync()
        if _sync:
            _sync.sync_owner(org_id, owner_id)
        org = get_org(org_id)
        if org and not is_personal:
            _seed_org_overview_basic(org)
        return org
    except Exception as e:
        log.warning(f"create_org failed: {e}")
        return None


def get_org(org_id: str) -> dict | None:
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        c.execute("SELECT * FROM organization WHERE id=?", (org_id,))
        row = c.fetchone()
        if not row:
            return None
        cols = [d[0] for d in c.description]
        data = dict(zip(cols, row))
        
        if str(data.get("org_id") or "") in ("", "0"):
            data["org_id"] = ""
        return data


def get_org_by_slug(slug: str) -> dict | None:
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        c.execute("SELECT * FROM organization WHERE slug=?", (slug,))
        row = c.fetchone()
        if not row:
            return None
        cols = [d[0] for d in c.description]
        return dict(zip(cols, row))


def get_org_ids_by_repo_keys(repo_keys, *, strict: bool = False,
                             chunk_size: int = ORG_PREFETCH_BATCH_SIZE) -> dict[str, list[str]]:
    keys = [str(k or "").strip() for k in (repo_keys or [])]
    keys = [k for k in dict.fromkeys(keys) if k]
    if not keys:
        return {}
    from src.kernel.bulk_read import reader
    from src.kernel.repo_key import parse_repo_key
    key_low = {k.lower(): k for k in keys}
    pairs: dict[tuple[str, str], list[str]] = {}
    for k in keys:
        try:
            _prov, owner, repo = parse_repo_key(k)
        except Exception:
            owner, repo = "", ""
        if owner and repo:
            pairs.setdefault((owner.lower(), repo.lower()), []).append(k)
    out: dict[str, list[str]] = {k: [] for k in keys}
    chunk_keys = list(key_low.keys())
    chunk_pairs = list(pairs.keys())
    _size = max(1, int(chunk_size))
    try:
        with reader("mgmt") as c:
            for start in range(0, len(chunk_keys), _size):
                part = chunk_keys[start:start + _size]
                _ph = ",".join("?" * len(part))
                c.execute(
                    "SELECT id, COALESCE(org_repo_key,'') FROM organization "
                    f"WHERE LOWER(COALESCE(org_repo_key,'')) IN ({_ph}) "
                    "AND COALESCE(id,'')<>''",
                    tuple(part),
                )
                for row in c.fetchall():
                    if not row or not row[0]:
                        continue
                    _k = str(row[1] or "").lower()
                    if _k in key_low:
                        out[key_low[_k]].append(str(row[0]))
            for start in range(0, len(chunk_pairs), _size):
                part_pairs = chunk_pairs[start:start + _size]
                conds = []
                params: list[str] = []
                for owner, repo in part_pairs:
                    conds.append("(LOWER(COALESCE(org_repo_owner,''))=? "
                                 "AND LOWER(COALESCE(org_repo_name,''))=?)")
                    params.extend([owner, repo])
                c.execute(
                    "SELECT id, COALESCE(org_repo_owner,''), COALESCE(org_repo_name,'') "
                    "FROM organization WHERE (" + " OR ".join(conds) + ") "
                    "AND COALESCE(id,'')<>''",
                    tuple(params),
                )
                for row in c.fetchall():
                    if not row or not row[0]:
                        continue
                    _pair = (str(row[1] or "").lower(), str(row[2] or "").lower())
                    for _k in pairs.get(_pair, []):
                        _id = str(row[0])
                        if _id not in out[_k]:
                            out[_k].append(_id)
    except Exception as exc:
        if strict:
            raise
        log.warning(f"get_org_ids_by_repo_keys failed: {exc}")
        return {k: [] for k in keys}
    return out


def get_org_ids_by_repo_key(repo_key: str, *, strict: bool = False) -> list[str]:
    rk = str(repo_key or "").strip()
    if not rk:
        return []
    return get_org_ids_by_repo_keys([rk], strict=strict).get(rk, [])


def _accepts_strict(fn) -> bool:
    """Whether a lookup callable accepts keyword argument ``strict``."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "strict"
               for p in sig.parameters.values())


def call_with_strict(fn, *args):
    """Invoke an org lookup with ``strict=True`` when supported.

    Tests monkeypatch these lookups with single-argument lambdas; signature
    probing keeps strict production behavior without TypeError control flow.
    """
    if _accepts_strict(fn):
        return fn(*args, strict=True)
    return fn(*args)


def get_org_owner_info_map(org_ids, *, strict: bool = False) -> dict[str, dict]:
    ids = [str(i or "").strip() for i in (org_ids or [])]
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return {}
    out: dict[str, dict] = {}
    try:
        from src.kernel.bulk_read import reader
        with reader("mgmt") as c:
            for start in range(0, len(ids), ORG_PREFETCH_BATCH_SIZE):
                chunk = ids[start:start + ORG_PREFETCH_BATCH_SIZE]
                ph = ",".join("?" * len(chunk))
                c.execute(
                    "SELECT id, COALESCE(owner_id,''), COALESCE(is_personal, 0), "
                    "COALESCE(org_repo_key,''), COALESCE(org_repo_owner,''), "
                    "COALESCE(org_repo_name,'') "
                    f"FROM organization WHERE id IN ({ph})", tuple(chunk))
                for row in c.fetchall():
                    if not row or not row[0]:
                        continue
                    out[str(row[0])] = {"id": str(row[0] or ""),
                                        "owner_id": str(row[1] or ""),
                                        "is_personal": bool(row[2]),
                                        "org_repo_key": str(row[3] or ""),
                                        "org_repo_owner": str(row[4] or ""),
                                        "org_repo_name": str(row[5] or "")}
    except Exception as exc:
        if strict:
            raise
        log.warning(f"get_org_owner_info_map failed: {exc}")
        return {}
    return out


def get_org_member_pairs_map(org_ids, user_ids, *, strict: bool = False) -> set[tuple[str, str]]:
    _orgs = [str(i or "").strip() for i in (org_ids or [])]
    _orgs = [i for i in dict.fromkeys(_orgs) if i]
    _users = [str(i or "").strip() for i in (user_ids or [])]
    _users = [i for i in dict.fromkeys(_users) if i]
    if not _orgs or not _users:
        return set()
    out: set[tuple[str, str]] = set()
    _chunk = max(1, ORG_PREFETCH_BATCH_SIZE // 2)
    try:
        from src.kernel.bulk_read import reader
        with reader("mgmt") as c:
            for oi in range(0, len(_orgs), _chunk):
                org_chunk = _orgs[oi:oi + _chunk]
                for ui in range(0, len(_users), _chunk):
                    user_chunk = _users[ui:ui + _chunk]
                    ph_o = ",".join("?" * len(org_chunk))
                    ph_u = ",".join("?" * len(user_chunk))
                    c.execute(
                        "SELECT org_id, user_id FROM org_member "
                        f"WHERE org_id IN ({ph_o}) AND user_id IN ({ph_u})",
                        tuple(org_chunk) + tuple(user_chunk))
                    for row in c.fetchall():
                        if row and row[0] and row[1]:
                            out.add((str(row[0]), str(row[1])))
    except Exception as exc:
        if strict:
            raise
        log.warning(f"get_org_member_pairs_map failed: {exc}")
        return set()
    return out


def repo_org_ids(repo_key: str) -> list[str]:
    rk = str(repo_key or "").strip()
    if not rk:
        return []
    from src.kernel.repo_key import canonical_repo_key, repo_key_casefold, to_repo_key
    from src.kernel.bulk_read import reader

    canonical = canonical_repo_key(to_repo_key(rk))
    folded = repo_key_casefold(canonical)
    ids: list[str] = []
    try:
        with reader("mgmt") as c:
            c.execute("SELECT COALESCE(org_id,'') FROM managed_repos WHERE repo_key=?", (canonical,))
            row = c.fetchone()
            if not row:
                c.execute(
                    "SELECT COALESCE(org_id,'') FROM managed_repos WHERE LOWER(repo_key)=?",
                    (folded,),
                )
                row = c.fetchone()
            if row and str(row[0] or "").strip() not in ("", "0"):
                ids.append(str(row[0]).strip())
    except Exception as e:
        log.warning(f"repo_org_ids managed_repos lookup failed repo={rk}: {e}")
    for org_id in get_org_ids_by_repo_key(canonical):
        if org_id not in ids:
            ids.append(org_id)
    try:
        with reader("mgmt") as c:
            c.execute(
                "SELECT DISTINCT org_id FROM grape_t_org_repo_map "
                "WHERE repo_key=? AND COALESCE(org_id,'')<>''",
                (canonical,),
            )
            rows = c.fetchall() or []
            if not rows:
                c.execute(
                    "SELECT DISTINCT org_id FROM grape_t_org_repo_map "
                    "WHERE LOWER(repo_key)=? AND COALESCE(org_id,'')<>''",
                    (folded,),
                )
                rows = c.fetchall() or []
            for row in rows:
                org_id = str(row[0] or "").strip()
                if org_id and org_id != "0" and org_id not in ids:
                    ids.append(org_id)
    except Exception as e:
        log.debug(f"repo_org_ids org_repo_map lookup skipped repo={rk}: {e}")
    return ids


def list_user_orgs(user_id: str) -> list[dict]:
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        c.execute(
            "SELECT o.*, m.role as my_role, "
            "(SELECT count(*) FROM org_member WHERE org_id=o.id) as member_count "
            "FROM organization o "
            "INNER JOIN org_member m ON m.org_id = o.id "
            "WHERE m.user_id=? ORDER BY o.is_personal DESC, o.created_at",
            (user_id,)
        )
        rows = c.fetchall()
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in rows]


def update_org(org_id: str, name: str | None = None,
               description: str | None = None,
               avatar_url: str | None = None, settings: str | None = None,
               max_members: int | None = None, max_workers: int | None = None,
               max_repos: int | None = None, clear_description: bool = False) -> bool:
    sets = []
    params = []
    if name:
        sets.append("name=?")
        params.append(name)
    if clear_description:
        sets.append("description=?")
        params.append("")
    elif description is not None and description != "":
        sets.append("description=?")
        params.append(description)
    if avatar_url:
        sets.append("avatar_url=?")
        params.append(avatar_url)
    if settings:
        sets.append("settings=?")
        params.append(settings)
    if max_members is not None and max_members > 0:
        sets.append("max_members=?")
        params.append(max_members)
    if max_workers is not None and max_workers > 0:
        sets.append("max_workers=?")
        params.append(max_workers)
    if max_repos is not None and max_repos > 0:
        sets.append("max_repos=?")
        params.append(max_repos)
    with db_lock:
        c = db.cursor()
        if not sets:
            c.execute("SELECT 1 FROM organization WHERE id=?", (org_id,))
            return c.fetchone() is not None
        sets.append("updated_at=datetime('now')")
        params.append(org_id)
        c.execute(f"UPDATE organization SET {', '.join(sets)} WHERE id=?", params)
        db.commit()
        if c.rowcount > 0:
            return True
        
        c.execute("SELECT 1 FROM organization WHERE id=?", (org_id,))
        return c.fetchone() is not None


def delete_org(org_id: str, operator_id: str = "system") -> bool:
    with db_lock:
        c = db.cursor()
        
        c.execute("SELECT is_personal FROM organization WHERE id=?", (org_id,))
        row = c.fetchone()
        if not row:
            return False
        if row[0]:
            return False  
        c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
        c.execute("DELETE FROM organization WHERE id=?", (org_id,))
        db.commit()
        _sync = _authz_sync()
        if _sync:
            _sync.purge_org(org_id, operator_id=operator_id)
        return True


def get_org_members(org_id: str) -> list[dict]:
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        c.execute(
            "SELECT m.*, u.username, u.nickname "
            "FROM org_member m "
            "INNER JOIN grape_accounts u ON u.id = m.user_id "
            "WHERE m.org_id=? ORDER BY m.role, m.joined_at",
            (org_id,)
        )
        rows = c.fetchall()
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in rows]


def add_org_member(org_id: str, user_id: str, role: str = "member",
                   invited_by: str = "") -> bool:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO org_member (org_id, user_id, role, invited_by) "
                "VALUES (?, ?, ?, ?)",
                (org_id, user_id, role, invited_by)
            )
            db.commit()
            ok = c.rowcount > 0
            if ok:
                _sync = _authz_sync()
                if _sync:
                    _sync.sync_member(org_id, user_id, role)
            return ok
    except Exception as e:
        log.warning(f"add_org_member failed: {e}")
        return False


def update_member_role(org_id: str, user_id: str, role: str) -> bool:
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT role FROM org_member WHERE org_id=? AND user_id=?",
            (org_id, user_id)
        )
        row = c.fetchone()
        if not row:
            return False
        if str(row[0] or "") == "owner":
            raise ValueError("OWNER_ROLE_IMMUTABLE")
        c.execute(
            "UPDATE org_member SET role=? WHERE org_id=? AND user_id=?",
            (role, org_id, user_id)
        )
        db.commit()
        ok = c.rowcount > 0
        if ok:
            _sync = _authz_sync()
            if _sync:
                _sync.sync_member(org_id, user_id, role)
        return ok


def restore_personal_owner(org_id: str, owner_id: str) -> bool:
    if not org_id or not owner_id:
        return False
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT role FROM org_member WHERE org_id=? AND user_id=?",
            (org_id, owner_id)
        )
        row = c.fetchone()
        if row:
            if str(row[0] or "") != "owner":
                c.execute(
                    "UPDATE org_member SET role='owner' WHERE org_id=? AND user_id=?",
                    (org_id, owner_id)
                )
        else:
            c.execute(
                "INSERT OR IGNORE INTO org_member (org_id, user_id, role) VALUES (?, ?, 'owner')",
                (org_id, owner_id)
            )
        db.commit()
    sync = _authz_sync()
    if sync:
        sync.sync_owner(org_id, owner_id)
    return True


def transfer_owner_atomic(org_id: str, current_owner_id: str, target_user_id: str) -> str:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT role FROM org_member WHERE org_id=? AND user_id=?",
                  (org_id, current_owner_id))
        row = c.fetchone()
        if not row or row[0] != "owner":
            return "not_owner"
        c.execute("SELECT role FROM org_member WHERE org_id=? AND user_id=?",
                  (org_id, target_user_id))
        tr = c.fetchone()
        if not tr:
            return "target_not_member"
        if tr[0] == "owner":
            return "target_is_owner"
        try:
            c.execute("UPDATE org_member SET role='owner' WHERE org_id=? AND user_id=?",
                      (org_id, target_user_id))
            if c.rowcount == 0:
                db.rollback()
                return "target_not_member"
            c.execute("UPDATE org_member SET role='admin' WHERE org_id=? AND user_id=?",
                      (org_id, current_owner_id))
            c.execute("UPDATE organization SET owner_id=? WHERE id=?", (target_user_id, org_id))
            if c.rowcount == 0:
                raise RuntimeError("ORGANIZATION_NOT_FOUND")
            db.commit()
        except Exception:
            db.rollback()
            raise
    sync = _authz_sync()
    if sync:
        sync.sync_member(org_id, target_user_id, "owner")
        sync.sync_member(org_id, current_owner_id, "admin")
    return "ok"


def remove_org_member(org_id: str, user_id: str) -> bool:
    with db_lock:
        c = db.cursor()
        
        c.execute(
            "SELECT role FROM org_member WHERE org_id=? AND user_id=?",
            (org_id, user_id)
        )
        row = c.fetchone()
        if not row:
            return False
        if row[0] == "owner":
            return False  
        c.execute(
            "DELETE FROM org_member WHERE org_id=? AND user_id=?",
            (org_id, user_id)
        )
        db.commit()
        _sync = _authz_sync()
        if _sync:
            _sync.remove_member(org_id, user_id)
        return True


def get_member_role(user_id: str, org_id: str) -> str:
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        c.execute(
            "SELECT role FROM org_member WHERE org_id=? AND user_id=?",
            (org_id, user_id)
        )
        row = c.fetchone()
        return row[0] if row else ""


def is_org_member(user_id: str, org_id: str) -> bool:
    return bool(get_member_role(user_id, org_id))


def get_personal_org_id(user_id: str) -> str:
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        c.execute(
            "SELECT id FROM organization WHERE owner_id=? AND is_personal=1",
            (str(user_id),)
        )
        row = c.fetchone()
        return str(row[0]) if row else ""


def _read_personal_flag(org_id: str) -> bool:
    from src.kernel.bulk_read import reader

    with reader("mgmt") as c:
        c.execute(
            "SELECT is_personal FROM organization WHERE id=?",
            (org_id,)
        )
        row = c.fetchone()
        return bool(row and row[0])


def is_org_personal(org_id: str) -> bool:
    if not org_id:
        return False
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT is_personal FROM organization WHERE id=?",
            (org_id,)
        )
        row = c.fetchone()
        return bool(row and row[0])


def is_org_personal_read(org_id: str) -> bool:
    if not org_id:
        return False
    return _read_personal_flag(org_id)


def org_exists(org_id: str) -> bool:
    if not org_id:
        return False
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        c.execute("SELECT 1 FROM organization WHERE id=?", (org_id,))
        return c.fetchone() is not None


def get_org_id_by_repo_key(repo_key: str) -> str:
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        c.execute(
            "SELECT org_id FROM managed_repos WHERE repo_key=?", (repo_key,)
        )
        row = c.fetchone()
        return str(row[0]) if row and row[0] else ""


def get_repo_org_id(repo_key: str) -> str:
    org_id = get_org_id_by_repo_key(repo_key)
    return "" if org_id in ("", "0") else org_id


_PROVISION_FIELDS = frozenset({
    "org_repo_key",
    "org_repo_provider",
    "org_repo_owner",
    "org_repo_name",
    "org_repo_path",
    "org_repo_private",
    "org_scene_id",
    "provision_status",
    "provision_error",
    "provisioned_at",
    "provision_attempt",
})


_PROVISION_INTERMEDIATE_STATUSES = (
    "pending",
    "repo_creating",
    "hosting",
    "scene_creating",
)


def update_org_provision_fields(org_id: str, **fields) -> bool:
    invalid = set(fields) - _PROVISION_FIELDS
    if invalid:
        raise ValueError(f"invalid organization provision fields: {sorted(invalid)}")
    if not fields:
        return True
    sets = []
    params = []
    for key, value in fields.items():
        sets.append(f"{key}=?")
        params.append(value)
    params.append(org_id)
    with db_lock:
        c = db.cursor()
        c.execute(f"UPDATE organization SET {', '.join(sets)} WHERE id=?", params)
        db.commit()
        return c.rowcount > 0


def fail_org_provision_attempt(org_id: str, attempt: str, error: str) -> bool:
    if not attempt:
        return False
    placeholders = ", ".join("?" for _ in _PROVISION_INTERMEDIATE_STATUSES)
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE organization SET provision_status='failed', provision_error=? "
            f"WHERE id=? AND provision_attempt=? AND provision_status IN ({placeholders})",
            (error, org_id, attempt, *_PROVISION_INTERMEDIATE_STATUSES),
        )
        db.commit()
        if c.rowcount > 0:
            return True
        row = c.execute(
            "SELECT provision_attempt, provision_status FROM organization WHERE id=?",
            (org_id,),
        ).fetchone()
        return bool(
            row
            and str(row[0] or "") == attempt
            and (row[1] or "") == "failed"
        )


def claim_org_provision_retry(org_id: str) -> bool:
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE organization SET provision_status='pending', provision_error='' "
            "WHERE id=? AND (provision_status IN ('none', 'failed') "
            "OR provision_status IS NULL)",
            (org_id,),
        )
        db.commit()
        return c.rowcount > 0


def get_managed_repo_binding(repo_key: str) -> dict | None:
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT repo_key, repo_owner, repo_name, full_name, webhook_id, "
            "org_id, is_org_repo, linked_by, linked_at, created_at, "
            "COALESCE(analysis_branch,'') AS analysis_branch, "
            "COALESCE(host_status,'') AS host_status "
            "FROM managed_repos WHERE repo_key=?",
            (repo_key,),
        )
        row = c.fetchone()
        if not row:
            return None
        cols = [d[0] for d in c.description]
        return dict(zip(cols, row))


def get_managed_repo_bindings(repo_keys) -> dict[str, dict]:
    keys = [str(k or "").strip() for k in (repo_keys or [])]
    keys = [k for k in dict.fromkeys(keys) if k]
    out: dict[str, dict] = {}
    if not keys:
        return out
    from src.kernel.db_registry import cursor_for

    with cursor_for("mgmt") as c:
        for start in range(0, len(keys), ORG_PREFETCH_BATCH_SIZE):
            chunk = keys[start:start + ORG_PREFETCH_BATCH_SIZE]
            placeholders = ",".join("?" * len(chunk))
            c.execute(
                "SELECT m.repo_key, m.repo_owner, m.repo_name, m.full_name, m.webhook_id, "
                "m.org_id, m.is_org_repo, m.linked_by, m.linked_at, m.created_at, "
                "COALESCE(m.analysis_branch,'') AS analysis_branch, "
                
                
                "COALESCE(m.host_status,'') AS host_status, "
                "COALESCE(o.name,'') AS org_name, COALESCE(o.slug,'') AS org_slug, "
                "COALESCE(o.is_personal,0) AS org_personal "
                "FROM managed_repos m LEFT JOIN organization o ON o.id = m.org_id "
                f"WHERE m.repo_key IN ({placeholders})",
                chunk,
            )
            cols = [d[0] for d in c.description]
            for row in c.fetchall():
                rec = dict(zip(cols, row))
                rec["org_id"] = str(rec.get("org_id") or "")
                rec["is_org_repo"] = bool(rec.get("is_org_repo"))
                rec["org_name"] = str(rec.get("org_name") or "")
                rec["org_slug"] = str(rec.get("org_slug") or "")
                rec["org_personal"] = bool(rec.get("org_personal"))
                out[str(rec["repo_key"])] = rec
    return out


def bind_repo_as_org_repo(repo_key: str, org_id: str, user_id: str) -> bool:
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE managed_repos "
            "SET org_id=?, is_org_repo=1, linked_by=?, "
            "linked_at=COALESCE(NULLIF(linked_at, ''), datetime('now')) "
            "WHERE repo_key=? AND (COALESCE(org_id, '') IN ('', ?) "
            "                      OR COALESCE(org_id, '') NOT IN "
            "                         (SELECT id FROM organization))",
            (org_id, user_id, repo_key, org_id),
        )
        db.commit()
        return c.rowcount > 0


def get_org_owner_info(org_id: str, *, strict: bool = False) -> dict:
    if not org_id:
        return {}
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT id, owner_id, COALESCE(is_personal, 0) "
                      "FROM organization WHERE id=? LIMIT 1", (str(org_id),))
            row = c.fetchone()
        if not row:
            return {}
        return {"id": str(row[0] or ""), "owner_id": str(row[1] or ""),
                "is_personal": bool(row[2])}
    except Exception as exc:
        if strict:
            raise
        log.warning(f"get_org_owner_info failed org={org_id}: {exc}")
        return {}


def clear_managed_repo_org_binding(repo_key: str, org_id: str) -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE managed_repos SET org_id='', is_org_repo=0, linked_by='', "
            "linked_at='', host_step='org_reclaim', "
            "host_error='组织归属回收，webhook 待与上游核对' "
            "WHERE repo_key=? AND org_id=?",
            (repo_key, org_id),
        )
        db.commit()
        return int(c.rowcount or 0)


def clear_org_repo_flag(repo_key: str, org_id: str) -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE managed_repos SET is_org_repo=0 "
            "WHERE repo_key=? AND org_id=? AND COALESCE(is_org_repo, 0)=1",
            (repo_key, org_id),
        )
        db.commit()
        return int(c.rowcount or 0)


def delete_org_repo_records(repo_key: str) -> None:
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        db.commit()


def unbind_org_repo_local(repo_key: str, org_id: str) -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE managed_repos SET org_id='', is_org_repo=0, linked_by='', linked_at='' "
            "WHERE repo_key=? AND org_id=? AND COALESCE(is_org_repo, 0)=0",
            (repo_key, org_id),
        )
        db.commit()
        return c.rowcount


def delete_org_scenes(org_id: str) -> int:
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE org_id=?", (org_id,))
        db.commit()
        return c.rowcount


def has_running_org_dispatch(org_id: str, repo_key: str,
                             statuses: tuple[str, ...]) -> bool:
    if not statuses:
        return False
    placeholders = ",".join("?" for _ in statuses)
    with db_lock:
        c = db.cursor()
        row = c.execute(
            f"SELECT 1 FROM grape_t_org_dispatch WHERE org_id=? AND org_repo_key=? "
            f"AND status IN ({placeholders}) LIMIT 1",
            (org_id, repo_key, *statuses),
        ).fetchone()
        return bool(row)


def list_org_repos(org_id: str) -> list[dict]:
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        c.execute(
            "SELECT repo_key, repo_owner, repo_name, full_name, webhook_id, "
            "org_id, is_org_repo, linked_by, linked_at, created_at, "
            "COALESCE(dev_scene,'') AS dev_scene, "
            "COALESCE(scene_recommend_config,'') AS scene_recommend_config, "
            "COALESCE(analysis_branch,'') AS analysis_branch "
            "FROM managed_repos WHERE org_id=? ORDER BY full_name",
            (org_id,),
        )
        rows = c.fetchall()
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, row)) for row in rows]


def list_bindable_repos(org_id: str, user_id: str) -> list[dict]:
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        c.execute(
            "SELECT m.repo_key, m.repo_owner, m.repo_name, m.full_name, m.webhook_id, "
            "m.org_id, COALESCE(m.is_org_repo, 0) AS is_org_repo, "
            "m.linked_by, m.linked_at, m.created_at, "
            "COALESCE(m.analysis_branch,'') AS analysis_branch "
            "FROM managed_repos m "
            "WHERE EXISTS (SELECT 1 FROM user_repos u WHERE u.repo_key=m.repo_key "
            "              AND u.user_id=? AND (u.is_join=1 OR u.is_admin=1)) "
            "AND (COALESCE(m.org_id,'') IN ('', '0') "
            "     OR m.org_id=? "
            "     OR m.org_id IN (SELECT id FROM organization WHERE is_personal=1)) "
            "AND COALESCE(m.is_org_repo, 0)=0 "
            "AND m.repo_key NOT IN (SELECT org_repo_key FROM organization "
            "                       WHERE org_repo_key IS NOT NULL AND org_repo_key<>'') "
            "ORDER BY m.full_name",
            (user_id, org_id),
        )
        rows = c.fetchall()
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, row)) for row in rows]


def count_org_repos(org_id: str) -> int:
    from src.kernel.bulk_read import reader
    with reader("mgmt") as c:
        row = c.execute(
            "SELECT COUNT(*) FROM managed_repos WHERE org_id=?",
            (org_id,),
        ).fetchone()
        return int(row[0] or 0) if row else 0


def bind_managed_repo_to_org(repo_key: str, org_id: str, user_id: str,
                             is_org_repo: int = 0, *, max_repos: int = 0,
                             allowed_source_org_id: str = "",
                             analysis_branch: str = "") -> str:
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT COALESCE(org_id, 0), COALESCE(is_org_repo, 0) "
            "FROM managed_repos WHERE repo_key=?",
            (repo_key,),
        ).fetchone()
    if not row:
        return "not_hosted"
    current_org = str(row[0] or "")
    current_is_org_repo = int(row[1] or 0)
    if current_org and not org_exists(current_org):
        
        current_org = ""
        current_is_org_repo = 0
    target_org_id = str(org_id)
    force_org_repo = bool(is_org_repo) and not current_is_org_repo
    if current_org == target_org_id and not force_org_repo:
        return "already_bound"
    if current_is_org_repo and current_org != target_org_id and current_org:
        return "protected"
    if current_is_org_repo and not is_org_repo and current_org != target_org_id:
        return "protected"
    if current_org and current_org != str(allowed_source_org_id):
        return "conflict"

    lock_key = f"org-repo-bind:{target_org_id}"
    if not acquire_lock_with_retry(
        lock_key,
        ttl=_ORG_REPO_BIND_LEASE_TTL,
        attempts=_ORG_REPO_BIND_LOCK_ATTEMPTS,
        interval=_ORG_REPO_BIND_LOCK_INTERVAL,
    ):
        return "busy"
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT COALESCE(org_id, 0), COALESCE(is_org_repo, 0) "
                "FROM managed_repos WHERE repo_key=?",
                (repo_key,),
            ).fetchone()
            if not row:
                return "not_hosted"
            latest_org_raw = str(row[0] or "")
            latest_org = latest_org_raw
            latest_is_org_repo = int(row[1] or 0)
            if latest_org and not org_exists(latest_org):
                
                latest_org = ""
                latest_is_org_repo = 0
            force_org_repo = bool(is_org_repo) and not latest_is_org_repo
            if latest_org == target_org_id and not force_org_repo:
                return "already_bound"
            if latest_is_org_repo and latest_org != target_org_id and latest_org:
                return "protected"
            if latest_is_org_repo and not is_org_repo and latest_org != target_org_id:
                return "protected"
            if latest_org and latest_org != str(allowed_source_org_id):
                return "conflict"
            if max_repos > 0 and latest_org != target_org_id:
                count = c.execute(
                    "SELECT COUNT(*) FROM managed_repos WHERE org_id=?",
                    (target_org_id,),
                ).fetchone()[0]
                if int(count or 0) >= max_repos:
                    return "quota"
            c.execute(
                "UPDATE managed_repos "
                "SET org_id=?, is_org_repo=?, linked_by=?, linked_at=datetime('now'), "
                "analysis_branch=COALESCE(NULLIF(?, ''), analysis_branch) "
                "WHERE repo_key=? AND COALESCE(org_id, 0)=?",
                (target_org_id, int(bool(is_org_repo)), user_id,
                 str(analysis_branch or ""), repo_key, latest_org_raw),
            )
            if c.rowcount <= 0:
                db.rollback()
                return "conflict"
            db.commit()
            return "bound"
    finally:
        release_lock(lock_key)


def set_managed_repo_analysis_branch(repo_key: str, org_id: str, branch: str) -> bool:
    branch = str(branch or "").strip()
    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE managed_repos SET analysis_branch=? "
            "WHERE repo_key=? AND org_id=?",
            (branch, repo_key, org_id),
        )
        db.commit()
        return c.rowcount > 0


def unbind_managed_repo_from_org(repo_key: str, org_id: str) -> str:
    bind_lock_key = f"org-repo-bind:{org_id}"
    dispatch_lock_key = repo_dispatch_lease_key(repo_key)
    if not acquire_lock_with_retry(
        bind_lock_key,
        ttl=_ORG_REPO_BIND_LEASE_TTL,
        attempts=_ORG_REPO_BIND_LOCK_ATTEMPTS,
        interval=_ORG_REPO_BIND_LOCK_INTERVAL,
    ):
        return "busy"
    try:
        if not acquire_lock_with_retry(
            dispatch_lock_key,
            ttl=_REPO_DISPATCH_LEASE_TTL,
            attempts=_ORG_REPO_BIND_LOCK_ATTEMPTS,
            interval=_ORG_REPO_BIND_LOCK_INTERVAL,
        ):
            return "busy"
        try:
            with db_lock:
                c = db.cursor()
                row = c.execute(
                    "SELECT COALESCE(org_id, 0), COALESCE(is_org_repo, 0) "
                    "FROM managed_repos WHERE repo_key=?",
                    (repo_key,),
                ).fetchone()
                if not row or str(row[0] or "") != str(org_id):
                    db.rollback()
                    return "not_found"
                if int(row[1] or 0):
                    db.rollback()
                    return "protected"
                active = False
                try:
                    from src.domains.runtime import public as _runtime_public

                    active = _runtime_public.has_inflight_repo(repo_key)
                except Exception:
                    active = True
                if active:
                    db.rollback()
                    return "dispatch_running"
                c.execute(
                    "UPDATE managed_repos "
                    "SET org_id='', linked_by='', linked_at='' "
                    "WHERE repo_key=? AND org_id=? AND COALESCE(is_org_repo, 0)=0",
                    (repo_key, org_id),
                )
                if c.rowcount <= 0:
                    db.rollback()
                    return "not_found"
                db.commit()
                return "unbound"
        finally:
            release_lock(dispatch_lock_key)
    finally:
        release_lock(bind_lock_key)


def transfer_managed_repo_to_org(repo_key: str, source_org_id: str,
                                 target_org_id: str, user_id: str,
                                 *, max_repos: int = 0,
                                 include_rows: bool = False) -> str | tuple[str, int]:
    
    
    local_tables = (
        "devops_pipeline_scene", "events", "agent_shared_knowledge",
        "scene_market", "session_api_tokens",
    )
    runtime_tables = (
        "issue", "agent_tasks", "agent_runtimes", "chat_conversations",
        "devops_agent_session", "runtime_credentials",
    )
    lock_key = f"org-repo-bind:{str(target_org_id)}"
    if not acquire_lock_with_retry(
        lock_key,
        ttl=_ORG_REPO_BIND_LEASE_TTL,
        attempts=_ORG_REPO_BIND_LOCK_ATTEMPTS,
        interval=_ORG_REPO_BIND_LOCK_INTERVAL,
    ):
        return ("busy", 0) if include_rows else "busy"

    def _result(status: str, rows: int = 0):
        return (status, rows) if include_rows else status

    try:
        with db_lock:
            c = db.cursor()
            updated = 0
            try:
                row = c.execute(
                    "SELECT COALESCE(org_id, 0), COALESCE(is_org_repo, 0) "
                    "FROM managed_repos WHERE repo_key=?",
                    (repo_key,),
                ).fetchone()
                if (
                    not row
                ):
                    db.rollback()
                    return _result("not_found")
                if int(row[1] or 0):
                    db.rollback()
                    return _result("protected")
                if str(row[0] or "") != str(source_org_id):
                    db.rollback()
                    return _result("conflict")
                if max_repos > 0:
                    count = c.execute(
                        "SELECT COUNT(*) FROM managed_repos WHERE org_id=?",
                        (target_org_id,),
                    ).fetchone()[0]
                    if int(count or 0) >= max_repos:
                        db.rollback()
                        return _result("quota")
                c.execute(
                    "UPDATE managed_repos SET org_id=?, linked_by=?, linked_at=datetime('now') "
                    "WHERE repo_key=? AND org_id=? AND COALESCE(is_org_repo, 0)=0",
                    (target_org_id, user_id, repo_key, source_org_id),
                )
                if c.rowcount <= 0:
                    db.rollback()
                    return _result("conflict")
                updated += c.rowcount
                for table in local_tables:
                    try:
                        c.execute(
                            f"UPDATE {table} SET org_id=? WHERE repo_key=? AND org_id=?",
                            (target_org_id, repo_key, source_org_id),
                        )
                        if c.rowcount and c.rowcount > 0:
                            updated += c.rowcount
                    except Exception as exc:
                        log.warning(f"transfer_managed_repo_to_org: update {table} skipped: {exc}")
                db.commit()
                
                _rt_foreign = None
                try:
                    from src.kernel.domain_read import runtime_lib as _rt_lib
                    _rt_foreign = _rt_lib(foreign_only=True)
                except Exception as exc:
                    log.warning(f"transfer_managed_repo_to_org: runtime_lib unavailable: {exc}")
                if _rt_foreign is not None:
                    try:
                        _res = _rt_foreign.reassign_repo_org_id(repo_key, target_org_id)
                        updated += sum(int(v or 0) for v in (_res or {}).values())
                        log.info(f"transfer_managed_repo_to_org: runtime 侧 org_id 改写 {_res}")
                    except Exception as exc:
                        log.warning(f"transfer_managed_repo_to_org: runtime 侧改写失败: {exc}")
                else:
                    for table in runtime_tables:
                        try:
                            c.execute(
                                f"UPDATE {table} SET org_id=? WHERE repo_key=? AND org_id=?",
                                (target_org_id, repo_key, source_org_id),
                            )
                            if c.rowcount and c.rowcount > 0:
                                updated += c.rowcount
                        except Exception as exc:
                            log.warning(f"transfer_managed_repo_to_org: update {table} skipped: {exc}")
                    db.commit()
                return _result("transferred", updated)
            except Exception:
                db.rollback()
                raise
    finally:
        release_lock(lock_key)
