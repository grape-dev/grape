"""组织仓库可见性（Issue #6981 · ORG-02）：可见范围与写权限分离的唯一判据。

读可见 = ``user_repos`` 命中（外部协作者路径）∪ 本人所属组织下 ``managed_repos`` 命中。
组织成员不需要 VCS 侧协作关系即可读本组织全部托管仓；**可见不推导出可写**——写权限走
``src.api.deps.check_repo_write_access``（关系 ∨ authz 能力）。

``managed_repos`` / ``org_member`` / ``organization`` 都归 mgmt 域，查询走
``cursor_for("mgmt")``（三库拓扑连 mgmt 库；单库/测试形态回落进程主库）。判定失败一律
fail-closed：返回空集/False，不因一次读异常把别组织仓库放进来。
"""

from __future__ import annotations

from src.kernel.config import log
from src.kernel.db_lock_metrics import LockAcquireTimeout


def _mgmt_cursor():
    from src.kernel.db_registry import cursor_for

    return cursor_for("mgmt")


def member_org_ids(user_id) -> set[str]:
    """本人实际是成员的组织 id 集合（``org_member`` 权威）。"""
    uid = str(user_id or "").strip()
    if not uid:
        return set()
    try:
        with _mgmt_cursor() as c:
            c.execute("SELECT org_id FROM org_member WHERE user_id=?", (uid,))
            return {str(r[0]) for r in c.fetchall() if r and r[0]}
    except LockAcquireTimeout:
        raise
    except Exception as exc:  # noqa: BLE001 - 成员判定失败不得放行
        log.warning(f"repo_visibility: org member lookup failed for user {uid}: {exc}")
        return set()


def org_managed_repos(user_id, org_id: str = "") -> list[dict]:
    """本人所属组织下的全部托管仓库。

    ``org_id`` 非空 = 团队组织作用域，只取该组织；空串/``'0'`` = 个人作用域，取本人全部组织。
    行形状与 ``list_managed_repos`` 消费的托管行一致（``is_admin`` 恒 False：成员无写权威）。
    """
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
    except LockAcquireTimeout:
        raise
    except Exception as exc:  # noqa: BLE001 - 列表失败按空集（不越权）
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
    """该仓库是否因「本人所属组织」而可读：已托管到本人所属组织。

    单次查询（``managed_repos`` × ``org_member``），大小写与平台前缀候选集与
    ``check_repo_access`` 同口径；未托管/归属未定 → False。
    """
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
    except LockAcquireTimeout:
        raise
    except Exception as exc:  # noqa: BLE001 - 判定失败 fail-closed
        log.warning(f"repo_visibility: membership read check failed ({repo_key}): {exc}")
        return False


def has_user_repo_relation(user_id, repo_key: str) -> bool:
    """``user_repos`` 是否有该仓库的关系行（托管人 / VCS 协作成员）。

    这是**写权威**的既有基线：改动前 ``check_repo_access`` 放行即代表该行存在。组织成员
    可见本组织仓库但没有这一行，因此这里为 False。
    """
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
    except LockAcquireTimeout:
        raise
    except Exception as exc:  # noqa: BLE001 - 判定失败 fail-closed
        log.warning(f"repo_visibility: user_repos relation check failed ({repo_key}): {exc}")
        return False


def visible_repo_keys(user_id, org_id: str = "") -> list[str]:
    """读可见的仓库集合 = ``user_repos`` ∪ 本人所属组织托管仓（去重排序）。"""
    uid = str(user_id or "").strip()
    if not uid:
        return []
    keys: set[str] = set()
    try:
        from src.domains.mgmt.user.db import get_user_repos

        keys |= {str(r.get("repo_key") or "") for r in (get_user_repos(uid) or [])}
    except LockAcquireTimeout:
        raise
    except Exception as exc:  # noqa: BLE001 - 缓存读失败只降级为组织集合
        log.warning(f"repo_visibility: user_repos cache read failed for user {uid}: {exc}")
    keys |= {r["repo_key"] for r in org_managed_repos(uid, org_id)}
    return sorted(k for k in keys if k)