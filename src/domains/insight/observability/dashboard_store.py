"""用户自定义看板：布局声明存储与鉴权。

边界铁律（对所有 /api/obs/dashboards 生效）：
- 布局声明只存查询意图，绝不存查询结果
- 数据鉴权永远发生在查询侧（渲染时逐 binding 调 /api/obs/q/metrics）
- 保存校验 422（metric 可见性 / binding 白名单 / 组件数 / 坐标 / 越权 repo 过滤值）
- 越权读改 → 404（不暴露存在性）

作用域与可编辑性（§3.3 表）：
- 个人级（repo_key='' 且 is_default=0）：仅 owner 可见可改
- 仓库级（repo_key 非空）：repo 成员可见（只读），owner 与 repo admin 可改
- 平台预置（repo_key='' 且 is_default=1）：全体可见，任何用户不可改

存储：layout_json 以 TEXT 存（SQLite/MySQL 双方言），读取时应用层 json.loads + 结构校验。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.kernel.config import log
from src.kernel.session_manager import db, db_lock

_TABLE = "grape_t_obs_dashboard_layouts"

MAX_COMPONENTS = 12          # §6.2 查询放大防护
MAX_TITLE_LEN = 128
GRID_COLS = 12
# SQLite default SQL_VARIABLE limit is 999; keep headroom for uid + other params.
_SQL_REPO_KEY_CHUNK = 400
_BINDING_KEYS = {"metric", "range", "dims", "split_by", "reduce", "source"}
_LEGAL_EXTRA_KEYS = {"link", "params"}   # 预留键位（§3.4-5）：保存时忽略内容
_RANGE_VALUES = {"1h", "6h", "24h", "7d"}
_REDUCE_VALUES = {"latest", "mean", "sum", "max"}


class LayoutValidationError(ValueError):
    """保存校验失败（路由层转 422 + 原因）。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class LayoutNotVisible(Exception):
    """布局不存在或调用者不可见（路由层转 404，不暴露存在性）。"""


class LayoutForbidden(Exception):
    """布局可见但调用者无权写：非创建者且非仓库管理员（路由层转 403）。"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _layout_box(cid: str, comp: Dict[str, Any]) -> Dict[str, int]:
    lay = comp.get("layout") or {}
    try:
        x, y, w, h = (int(lay.get(k)) for k in ("x", "y", "w", "h"))
    except Exception:
        raise LayoutValidationError("component.layout needs x/y/w/h integers")
    if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > GRID_COLS:
        raise LayoutValidationError(f"layout out of bounds: {cid}")
    return {"x": x, "y": y, "w": w, "h": h}


def _ensure_repo_visible(dv: str, visible_repos: set) -> None:
    from src.kernel.repo_key import repo_key_candidates, to_repo_key
    try:
        want = set(repo_key_candidates(to_repo_key(dv)))
    except Exception:
        raise LayoutValidationError(f"repo not visible: {dv}")
    if not (want & visible_repos):
        raise LayoutValidationError(f"repo not visible: {dv}")


def _repo_visible_in_set(repo_key: str, visible_repos: set) -> bool:
    from src.kernel.repo_key import repo_key_candidates, to_repo_key
    try:
        want = set(repo_key_candidates(to_repo_key(repo_key)))
    except Exception:
        log.warning(f"dashboard_store: repo_key normalize failed for {repo_key}", exc_info=True)
        return False
    return bool(want & visible_repos)


def _load_metric_catalog(user: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """调用者可见的 metric 目录（visibility 裁剪后）。复用查询层目录，不另造口径。"""
    from src.domains.insight.observability.dashboard_catalog import visible_catalog
    return visible_catalog(user)


def _visible_repo_keys(user: Dict[str, Any]) -> set:
    from src.domains.insight.observability.overview import visible_repo_keys
    try:
        return set(visible_repo_keys(user))
    except Exception:
        log.warning("dashboard_store: visible_repo_keys failed (treated as "
                    "no visible repos, unknown vs deny distinguished by log)",
                    exc_info=True)
        return set()


def _is_repo_admin(user: Dict[str, Any], repo_key: str) -> bool:
    """repo admin 判定：user_repos.is_admin（缓存行缺失时按 False 处理，fail-closed）。"""
    uid = str(user.get("id") or "")
    try:
        from src.kernel.repo_key import to_repo_key
        want = to_repo_key(repo_key)
    except Exception:
        log.warning(f"dashboard_store: repo_key normalize failed for {repo_key} "
                    f"(admin check falls back to False)", exc_info=True)
        return False
    try:
        from src.domains.mgmt.public import get_user_repos
        cached = get_user_repos(uid) or []
    except Exception:
        log.warning(f"dashboard_store: get_user_repos failed uid={uid} "
                    f"(admin check falls back to False)", exc_info=True)
        return False
    cached = cached if isinstance(cached, list) else []
    for r in cached:
        if (r or {}).get("repo_key") == want:
            return bool(r.get("is_admin"))
    return False


# ---------------------------------------------------------------- 保存校验（§3.4-3）

def validate_layout(user: Dict[str, Any], layout: Dict[str, Any]) -> Dict[str, Any]:
    """服务端保存校验。全部通过返回规范化后的 layout；失败抛 LayoutValidationError。"""
    if not isinstance(layout, dict):
        raise LayoutValidationError("layout must be a JSON object")

    title = str(layout.get("title") or "").strip()
    if not title:
        raise LayoutValidationError("title is required")
    if len(title) > MAX_TITLE_LEN:
        raise LayoutValidationError(f"title too long (max {MAX_TITLE_LEN})")

    grid = layout.get("grid")
    if grid is None:
        grid = {}
    if not isinstance(grid, dict):
        raise LayoutValidationError(f"grid.cols must be {GRID_COLS}")
    if "cols" in grid:
        raw_cols = grid.get("cols")
        if isinstance(raw_cols, bool) or not isinstance(raw_cols, int):
            raise LayoutValidationError(f"grid.cols must be {GRID_COLS}")
        if raw_cols != GRID_COLS:
            raise LayoutValidationError(f"grid.cols must be {GRID_COLS}")

    components = layout.get("components")
    if not isinstance(components, list) or not components:
        raise LayoutValidationError("components must be a non-empty array")
    if len(components) > MAX_COMPONENTS:
        raise LayoutValidationError(f"too many components (max {MAX_COMPONENTS})")

    catalog = _load_metric_catalog(user)
    visible_repos = None  # 惰性：仅当出现 repo dim 时解析一次

    seen_ids = set()
    norm_components = []
    for comp in components:
        if not isinstance(comp, dict):
            raise LayoutValidationError("component must be a JSON object")
        ctype = str(comp.get("type") or "")
        if not ctype:
            raise LayoutValidationError("component.type is required")
        if ctype not in _COMPONENT_CAPS:
            raise LayoutValidationError(f"unknown component type: {ctype}")
        cid = str(comp.get("id") or "")
        if not cid or cid in seen_ids:
            raise LayoutValidationError("component.id must be unique and non-empty")
        seen_ids.add(cid)

        binding = comp.get("binding")
        if not isinstance(binding, dict):
            raise LayoutValidationError("component.binding is required")
        for k in binding:
            if k not in _BINDING_KEYS:
                raise LayoutValidationError(f"unknown binding key: {k}")

        if ctype == "table":
            tlay = _layout_box(cid, comp)
            norm_components.append(_validate_table_binding(user, binding, cid, tlay))
            continue

        metric = str(binding.get("metric") or "")
        spec = catalog.get(metric)
        if spec is None:
            raise LayoutValidationError(f"unknown or not-visible metric: {metric}")

        rng = str(binding.get("range") or "24h")
        if rng not in _RANGE_VALUES:
            raise LayoutValidationError(f"invalid range: {rng}")

        dims = binding.get("dims") or {}
        if not isinstance(dims, dict):
            raise LayoutValidationError("binding.dims must be an object")
        allowed_dims = set(spec.get("dims") or [])
        for dk, dv in dims.items():
            if dk not in allowed_dims:
                raise LayoutValidationError(f"dim not allowed for {metric}: {dk}")
            dv = str(dv)
            if "," in dv:
                raise LayoutValidationError(f"multi-value not supported: {dk}")
            if dk == "repo":
                if visible_repos is None:
                    visible_repos = _visible_repo_keys(user)
                _ensure_repo_visible(dv, visible_repos)

        split_by = binding.get("split_by")
        if split_by is not None:
            split_by = str(split_by)
            if split_by not in allowed_dims:
                raise LayoutValidationError(f"split_by not allowed for {metric}: {split_by}")

        reduce_ = binding.get("reduce")
        if reduce_ is not None:
            reduce_ = str(reduce_)
            if reduce_ not in _REDUCE_VALUES:
                raise LayoutValidationError(f"invalid reduce: {reduce_}")

        lay = _layout_box(cid, comp)

        norm_components.append({
            "id": cid, "type": ctype,
            "binding": {"metric": metric, "range": rng,
                        **({"dims": dims} if dims else {}),
                        **({"split_by": split_by} if split_by else {}),
                        **({"reduce": reduce_} if reduce_ else {})},
            "layout": lay,
        })

    norm = {"schema_version": 1, "title": title,
            "grid": {"cols": GRID_COLS}, "components": norm_components}
    # 预留键位原样保留（内容不校验，§3.4-5）
    for extra in _LEGAL_EXTRA_KEYS:
        if extra in layout:
            norm[extra] = layout[extra]
    return norm


def _validate_table_binding(user: Dict[str, Any], binding: Dict[str, Any],
                            cid: str, lay: Dict[str, Any]) -> Dict[str, Any]:
    """table 组件（二期 §4.3）：binding = {source: logs|events, range, dims{repo,level?}}。

    - source 必填且 ∈ {logs, events}（对应 /obs/logs、/obs/events 既有端点）
    - dims.repo 可见性同 metric 分支校验；dims.level 仅 logs 允许
    - range 白名单同 §3.1
    """
    src_ = str(binding.get("source") or "")
    if src_ not in ("logs", "events"):
        raise LayoutValidationError(f"table source must be logs|events: {src_}")
    rng = str(binding.get("range") or "24h")
    if rng not in _RANGE_VALUES:
        raise LayoutValidationError(f"invalid range: {rng}")
    dims = binding.get("dims") or {}
    if not isinstance(dims, dict):
        raise LayoutValidationError("binding.dims must be an object")
    visible_repos = None
    for dk, dv in dims.items():
        if dk not in ("repo", "level"):
            raise LayoutValidationError(f"dim not allowed for table: {dk}")
        dv = str(dv)
        if "," in dv:
            raise LayoutValidationError(f"multi-value not supported: {dk}")
        if dk == "level" and src_ != "logs":
            raise LayoutValidationError("level dim only allowed for logs source")
        if dk == "repo":
            if visible_repos is None:
                visible_repos = _visible_repo_keys(user)
            _ensure_repo_visible(dv, visible_repos)
    return {"id": cid, "type": "table",
            "binding": {"source": src_, "range": rng, **({"dims": dims} if dims else {})},
            "layout": lay}


# 组件能力表（§4.3：一期 4 种；kind 与 catalog 声明一致）
_COMPONENT_CAPS = {
    "kpi":  {"kinds": {"snapshot"}},
    "line": {"kinds": {"timeseries"}},
    "area": {"kinds": {"timeseries"}},
    "bar":  {"kinds": {"timeseries", "snapshot"}},
    # 二期（设计 §4.3）：table 绑定 /obs/logs 或 /obs/events（source 字段），
    # 不走 metric 序列；binding 形状 = {source, range, dims{repo,level...}}。
    "table": {"kinds": {"list"}, "sources": {"logs", "events"}},
}


# ---------------------------------------------------------------- CRUD

def _row_to_dict(r) -> Optional[Dict[str, Any]]:
    if not r:
        return None
    try:
        layout = json.loads(r[3])
    except Exception:
        log.warning(f"{_TABLE} layout_json corrupt for id={r[0]}")
        return None
    return {"id": r[0], "owner_user_id": r[1], "repo_key": r[2] or "", "layout": layout,
            "schema_version": r[4], "is_default": bool(r[5]), "name": r[6],
            "created_at": r[7], "updated_at": r[8]}


def _can_read(user: Dict[str, Any], d: Dict[str, Any]) -> bool:
    uid = str(user.get("id") or "")
    if d["owner_user_id"] == uid:
        return True
    if d["is_default"]:
        return True
    rk = d["repo_key"]
    if not rk:
        return False
    if visible_repo_of(user, rk):
        return True
    return False


def visible_repo_of(user: Dict[str, Any], repo_key: str) -> bool:
    """repo 成员可见性（复用查询层公开口径，不访问私有函数）。"""
    from src.domains.insight.observability.overview import is_repo_visible
    return is_repo_visible(user, repo_key)


def _can_write(user: Dict[str, Any], d: Dict[str, Any]) -> bool:
    uid = str(user.get("id") or "")
    if d["is_default"]:
        return False                    # 平台预置：任何用户不可改
    if d["owner_user_id"] == uid:
        return True
    rk = d["repo_key"]
    if rk and _is_repo_admin(user, rk):
        return True                     # 仓库级：owner 或 repo admin
    return False


def _repo_key_or_sentinel(repo_key: str) -> str:
    """哨兵值：个人级/预置的 repo_key 空值 → ''（参与应用层唯一性判定）。"""
    return (repo_key or "").strip()


def _filter_repo_key(repo_key: str) -> str:
    raw = _repo_key_or_sentinel(repo_key)
    if not raw:
        return ""
    from src.kernel.repo_key import to_repo_key
    try:
        return to_repo_key(raw).lower()
    except Exception:
        return raw.lower()


def _validate_name(raw: Any, fallback: str = "") -> str:
    if raw is None:
        name = str(fallback or "").strip()
    else:
        name = str(raw).strip()
    if not name:
        raise LayoutValidationError("name is required")
    if len(name) > MAX_TITLE_LEN:
        raise LayoutValidationError(f"name too long (max {MAX_TITLE_LEN})")
    return name


def _visible_repo_sql_keys(user: Dict[str, Any]) -> set:
    from src.kernel.repo_key import from_repo_key, repo_key_candidates, to_repo_key
    out = set()
    for rk in _visible_repo_keys(user):
        if not rk:
            continue
        variants = [rk, from_repo_key(rk)]
        try:
            variants.extend(repo_key_candidates(to_repo_key(rk)))
        except Exception as exc:
            log.warning("dashboard_store: repo_key candidate expansion failed for %s: %s",
                        rk, type(exc).__name__, exc_info=True)
        for v in variants:
            if v:
                out.add(v.lower())
    return out


def list_dashboards(user: Dict[str, Any], repo_key: str = "") -> List[Dict[str, Any]]:
    """列出调用者可见看板（个人级 + 平台预置 + 可见仓库级）。软删行排除。"""
    uid = str(user.get("id") or "")
    visible_sql_keys = _visible_repo_sql_keys(user)
    ordered = sorted(visible_sql_keys)
    select = (
        f"SELECT id, owner_user_id, repo_key, layout_json, schema_version, is_default,"
        f" name, created_at, updated_at FROM {_TABLE} WHERE deleted_at IS NULL AND "
        f"(owner_user_id=? OR is_default=1"
    )
    rows = []
    with db_lock:
        c = db.cursor()
        if ordered:
            for offset in range(0, len(ordered), _SQL_REPO_KEY_CHUNK):
                chunk = ordered[offset:offset + _SQL_REPO_KEY_CHUNK]
                sql = select + " OR LOWER(repo_key) IN (" + ",".join("?" * len(chunk)) + "))"
                c.execute(sql, [uid, *chunk])
                rows.extend(c.fetchall() or [])
        else:
            c.execute(select + ")", [uid])
            rows = c.fetchall() or []
    seen_ids = set()
    unique_rows = []
    for r in rows:
        rid = r[0] if r else None
        if rid in seen_ids:
            continue
        seen_ids.add(rid)
        unique_rows.append(r)
    rows = unique_rows
    out = []
    want_repo = _filter_repo_key(repo_key) if repo_key else ""
    for r in rows or []:
        d = _row_to_dict(r)
        if not d:
            continue
        if want_repo and _filter_repo_key(d["repo_key"]) != want_repo:
            continue
        out.append(d)
    out.sort(key=lambda d: (not d["is_default"], d["repo_key"], d["name"]))
    return out


def get_dashboard(user: Dict[str, Any], dashboard_id: str) -> Dict[str, Any]:
    with db_lock:
        c = db.cursor()
        c.execute(
            f"SELECT id, owner_user_id, repo_key, layout_json, schema_version, is_default,"
            f" name, created_at, updated_at FROM {_TABLE}"
            f" WHERE id=? AND deleted_at IS NULL", (str(dashboard_id),))
        row = c.fetchone()
    d = _row_to_dict(row)
    if not d or not _can_read(user, d):
        raise LayoutNotVisible(dashboard_id)
    d["can_edit"] = _can_write(user, d)
    return d


def _audit(event: str, user: Dict[str, Any], detail: Dict[str, Any]) -> None:
    """C3：看板写操作落审计（哈希链），失败不阻断主流程。"""
    try:
        from src.domains.mgmt import public as mgmt_public
        mgmt_public.log_audit(event, user_id=str(user.get("id") or "0"),
                              operator_id=str(user.get("id") or "0"), detail=detail)
    except Exception as e:
        log.warning(f"dashboard_store: audit write failed ({event}): {e}")


def create_dashboard(user: Dict[str, Any], name: str, repo_key: str,
                     layout: Dict[str, Any]) -> Dict[str, Any]:
    uid = str(user.get("id") or "")
    name = _validate_name(name)
    rk = _repo_key_or_sentinel(repo_key)
    if rk and not visible_repo_of(user, rk):
        raise LayoutValidationError(f"repo not visible: {rk}")
    norm = validate_layout(user, layout)

    now = _now_iso()
    new_id = str(uuid.uuid4())
    with db_lock:
        c = db.cursor()
        # CS7-10 竞态收敛：唯一性检查与 INSERT 在同一把 db_lock 内串行（进程内
        # 原子）。DDL 无 (owner, repo_key, name) 唯一约束（软删口径下避免方言性
        # 部分索引，见 DDL 注释与设计文档 §3.3）——多进程/多 worker 部署下同名
        # 竞态由调用方重试幂等与列表侧展示容忍，设计文档已声明该边界。
        c.execute(
            f"SELECT COUNT(*) FROM {_TABLE}"
            f" WHERE owner_user_id=? AND repo_key=? AND name=? AND deleted_at IS NULL",
            (uid, rk, name))
        if (c.fetchone() or [0])[0] > 0:
            raise LayoutValidationError(f"dashboard name already exists: {name}")
        c.execute(
            f"INSERT INTO {_TABLE} (id, owner_user_id, repo_key, name, layout_json,"
            f" schema_version, is_default, created_at, updated_at)"
            f" VALUES (?,?,?,?,?,?,0,?,?)",
            (new_id, uid, rk, name, json.dumps(norm, ensure_ascii=False), 1, now, now))
        db.commit()
    _audit("obs_dashboard_created", user, {"dashboard_id": new_id, "name": name,
                                            "repo_key": rk})
    return {"id": new_id, "name": name, "repo_key": rk, "layout": norm}


def update_dashboard(user: Dict[str, Any], dashboard_id: str, name: Optional[str],
                     layout: Dict[str, Any]) -> Dict[str, Any]:
    existing = get_dashboard(user, dashboard_id)
    if not _can_write(user, existing):
        raise LayoutForbidden(dashboard_id)   # 403：可见但非创建者且非仓库管理员
    new_name = _validate_name(name, existing["name"])
    norm = validate_layout(user, layout)
    now = _now_iso()
    with db_lock:
        c = db.cursor()
        if new_name != existing["name"]:
            # 同锁内串行复核（同 create 的竞态收敛口径）。
            c.execute(
                f"SELECT COUNT(*) FROM {_TABLE}"
                f" WHERE owner_user_id=? AND repo_key=? AND name=? AND deleted_at IS NULL"
                f" AND id<>?",
                (existing["owner_user_id"], existing["repo_key"], new_name, str(dashboard_id)))
            if (c.fetchone() or [0])[0] > 0:
                raise LayoutValidationError(f"dashboard name already exists: {new_name}")
        c.execute(
            f"UPDATE {_TABLE} SET layout_json=?, name=?, updated_at=? WHERE id=?",
            (json.dumps(norm, ensure_ascii=False), new_name, now, str(dashboard_id)))
        db.commit()
    _audit("obs_dashboard_updated", user, {"dashboard_id": str(dashboard_id),
                                           "name": new_name,
                                           "repo_key": existing["repo_key"]})
    return {"id": str(dashboard_id), "name": new_name, "layout": norm}


def delete_dashboard(user: Dict[str, Any], dashboard_id: str) -> None:
    existing = get_dashboard(user, dashboard_id)
    if not _can_write(user, existing):
        raise LayoutForbidden(dashboard_id)
    now = _now_iso()
    with db_lock:
        c = db.cursor()
        c.execute(f"UPDATE {_TABLE} SET deleted_at=? WHERE id=? AND deleted_at IS NULL",
                  (now, str(dashboard_id)))
        db.commit()
    _audit("obs_dashboard_deleted", user, {"dashboard_id": str(dashboard_id),
                                           "name": existing["name"],
                                           "repo_key": existing["repo_key"]})


def ensure_default_dashboard(name: str, layout: Dict[str, Any]) -> str:
    """平台预置看板幂等落库（升级脚本单点写入；启动去重收敛由重复调用保证）。"""
    norm = {"schema_version": 1, "title": name, "grid": {"cols": GRID_COLS},
            "components": layout.get("components") or []}
    now = _now_iso()
    with db_lock:
        c = db.cursor()
        c.execute(
            f"SELECT id FROM {_TABLE} WHERE is_default=1 AND deleted_at IS NULL AND name=?",
            (name,))
        row = c.fetchone()
        if row:
            c.execute(f"UPDATE {_TABLE} SET layout_json=?, updated_at=? WHERE id=?",
                      (json.dumps(norm, ensure_ascii=False), now, row[0]))
            db.commit()
            return str(row[0])
        c.execute(
            f"SELECT id FROM {_TABLE} WHERE is_default=1 AND deleted_at IS NULL")
        rows = c.fetchall()
        if rows:      # 收敛：已有任一预置看板则不重复建
            return str(rows[0][0])
        new_id = str(uuid.uuid4())
        c.execute(
            f"INSERT INTO {_TABLE} (id, owner_user_id, repo_key, name, layout_json,"
            f" schema_version, is_default, created_at, updated_at)"
            f" VALUES (?, '', '', ?, ?, 1, 1, ?, ?)",
            (new_id, name, json.dumps(norm, ensure_ascii=False), now, now))
        db.commit()
        return new_id
