from src.kernel.audit.decorators import audited
import hashlib
import io
import json
import os
import re
import sqlite3
import tempfile
import zipfile

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from pydantic import BaseModel

from src.api.deps import (get_current_user_or_api_key, require_admin,
                          require_no_session_token, require_org_member)
from src.kernel.config import log, env_int
from src.kernel.id_gen import uuid7_str
from src.kernel.ttl_cache import TTLCache
from src.kernel.plugin_scope import MARKET_SCOPE_BY_INSTALL
from src.domains.mgmt.plugin_market.l0_adapter import validate_plugin_l0, l0_degraded_hint
from src.domains.mgmt.plugin_market.security import certification_projection as _certification_projection
from src.domains.mgmt.plugin_market.source_consistency import is_commit_sha40 as _is_commit_sha40
from src.api.auth_caps import is_worker_session

router = APIRouter(prefix="/api/plugins", tags=["plugins"])

# 数值口径（Issue #7861，架构守护 B2 五源登记；待决策清单见 docs/issue-7861/pending-values.md）：
#   PLUGIN_CATEGORY_CACHE_TTL = 60s / 上界 600s <undecided: 分类表变更频率 + 命中率/陈旧容忍度测量>；
#   PLUGIN_USAGE_CACHE_TTL    = 60s / 上界 600s <undecided: 节点 usage 聚合命中率/陈旧容忍度测量>。
# 未实测前按占位值上线，env 可配且保留 10 倍上界防护；写路径失效见 invalidate_plugin_usage_cache /
# pipeline_config.invalidate_scene_cache。
PLUGIN_CATEGORY_CACHE = TTLCache(
    "plugin-categories", ttl_provider=lambda: env_int("PLUGIN_CATEGORY_CACHE_TTL", 60, maximum=600))
PLUGIN_USAGE_CACHE = TTLCache(
    "plugin-usage", ttl_provider=lambda: env_int("PLUGIN_USAGE_CACHE_TTL", 60, maximum=600))


def invalidate_plugin_usage_cache() -> None:
    PLUGIN_USAGE_CACHE.invalidate()


def _load_plugin_categories() -> list[dict]:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        rows = c.execute(
            "SELECT id, name, slug, icon, order_num FROM grape_t_plugin_category "
            "WHERE is_active=1 ORDER BY order_num, id").fetchall()
    return [{"id": r[0], "name": r[1], "slug": r[2] or "", "icon": r[3] or "",
             "order_num": r[4] or 0} for r in rows]

MAX_EXTRACT_BYTES = int(os.environ.get("PLUGIN_MAX_EXTRACT_BYTES", str(100 * 1024 * 1024)))
MAX_UPLOAD_BYTES = int(os.environ.get("PLUGIN_MAX_UPLOAD_BYTES", str(50 * 1024 * 1024)))

_RE_KEY_SEG = re.compile(r"^[A-Za-z0-9._-]+$")
_RE_BRANCH_NAME = re.compile(r"^[A-Za-z0-9._\-/]{1,120}$")


def _valid_source_branch_name(name: str) -> bool:
    if not name:
        return True
    if not _RE_BRANCH_NAME.match(name):
        return False
    if ".." in name or name.startswith("-") or name.endswith("/"):
        return False
    return True

STATUS_ACTIVE = "active"
STATUS_SUPERSEDED = "superseded"
STATUS_REVOKED = "revoked"


def _get_plugin_storage():
    from src.domains.runtime.storage import get_skill_storage
    return get_skill_storage()


def _plugin_key(scope: str, owner: str, name: str, version: str) -> str:
    from src.domains.mgmt.plugin_market.security import parse_plugin_name
    if scope not in ("user", "repo"):
        raise ValueError(f"invalid scope: {scope}")
    ns, bare = parse_plugin_name(name)
    if ns:
        if not _RE_KEY_SEG.match(ns) or not _RE_KEY_SEG.match(bare or ""):
            raise ValueError(f"invalid plugin name: {name}")
        name_seg, stem = f"_ns_{ns}/{bare}", bare
    else:
        if not _RE_KEY_SEG.match(name or ""):
            raise ValueError(f"invalid plugin name: {name}")
        name_seg, stem = name, name
    if not _RE_KEY_SEG.match(version or ""):
        raise ValueError(f"invalid plugin version: {version}")
    if scope == "user":
        if not re.match(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$|^\d+$", str(owner or "")):
            raise ValueError(f"invalid user_id: {owner}")
        owner_seg = str(owner)
    else:
        _owner = owner or ""
        _provider = "gitcode"
        if ":" in _owner:
            _provider, _owner = _owner.split(":", 1)
            if not _RE_KEY_SEG.match(_provider):
                raise ValueError(f"invalid provider in repo_key: {owner}")
        parts = _owner.split("/", 1)
        if len(parts) != 2 or not _RE_KEY_SEG.match(parts[0]) or not _RE_KEY_SEG.match(parts[1]):
            raise ValueError(f"invalid repo_key: {owner}")
        owner_seg = f"{_provider}/{parts[0]}/{parts[1]}"
    from src.kernel.config import OBS_PREFIX
    prefix = (OBS_PREFIX or "").strip("/")
    return f"{prefix}/plugins/{scope}/{owner_seg}/{name_seg}/{stem}-{version}.zip"


def _resolve_repo_key(repo: str, strict: bool = False) -> str:
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo)
    if ":" in repo:
        return rk
    try:
        from src.kernel.session_manager import db as _db, db_lock as _dl
        with _dl:
            c = _db.cursor()
            rows = c.execute("SELECT repo_key FROM managed_repos WHERE repo_key IN (?, ?)",
                             (f"gitcode:{repo}", f"github:{repo}")).fetchall()
            if len(rows) == 2 and strict:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": f"仓库 {repo} 同时存在于 gitcode 与 github，请指定完整仓库标识（如 gitcode:{repo}）后重试"})
            if rows:
                return rows[0][0]
    except HTTPException:
        raise
    except Exception:
        pass
    return rk


class PluginUpsertConflict(Exception):
    pass


def _upsert_plugin(name: str, version: str, display_name: str, description: str,
                   manifest_text: str, manifest_hash: str, category_id: int,
                   author: str, object_key: str, content_hash: str, scope: str,
                   owner_id: str, created_by: str,
                   namespace_owner: str = "", source_repo: str = "",
                   source_ref: str = "", source_content_hash: str = "") -> int | None:
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT id, source_repo, source_ref, source_content_hash "
                "FROM grape_t_plugin WHERE name=? AND version=? AND scope=? AND owner_id=?",
                (name, version, scope, owner_id))
            row = c.fetchone()
            if row:
                src_repo = source_repo or (row[1] or "")
                src_ref = source_ref or (row[2] or "")
                src_hash = source_content_hash or (row[3] or "")
                c.execute(
                    f"UPDATE grape_t_plugin SET display_name=?, description=?, manifest=?, manifest_hash=?, "
                    f"category_id=?, author=?, object_key=?, content_hash=?, created_by=?, "
                    f"namespace_owner=?, source_repo=?, source_ref=?, source_content_hash=?, "
                    f"status='{STATUS_ACTIVE}', revoked_at='', "
                    f"updated_at=datetime('now') WHERE id=?",
                    (display_name or name, description or "", manifest_text or "{}",
                     manifest_hash or "", category_id or "", author or "", object_key or "",
                     content_hash or "", created_by or "", namespace_owner or "",
                     src_repo, src_ref, src_hash, row[0]))
                plugin_id = str(row[0])
            else:
                plugin_id = uuid7_str()
                cur = c.execute(
                    "INSERT INTO grape_t_plugin (id, name, version, display_name, description, manifest, "
                    "manifest_hash, category_id, author, object_key, content_hash, scope, "
                    "owner_id, created_by, namespace_owner, status) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (plugin_id, name, version, display_name or name, description or "", manifest_text or "{}",
                     manifest_hash or "", category_id or "", author or "", object_key or "",
                     content_hash or "", scope, owner_id, created_by or "", namespace_owner or "",
                     STATUS_ACTIVE))
            _demote_other_active(c, name, scope, owner_id, plugin_id)
            db.commit()
            return plugin_id
    except sqlite3.IntegrityError as e:
        db.rollback()
        from src.kernel.config import log
        log.warning(f"upsert_plugin unique-key conflict: {e}")
        raise PluginUpsertConflict(f"{name}@{version} scope={scope} owner={owner_id}")
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"upsert_plugin failed: {e}")
        return None


def _demote_other_active(c, name: str, scope: str, owner_id: str, keep_id: int) -> None:
    c.execute(
        f"UPDATE grape_t_plugin SET status='{STATUS_SUPERSEDED}', updated_at=datetime('now') "
        f"WHERE name=? AND scope=? AND owner_id=? AND status='{STATUS_ACTIVE}' AND id<>?",
        (name, scope, owner_id, keep_id))


def _list_plugin_categories() -> list[dict]:
    return PLUGIN_CATEGORY_CACHE.get_or_compute("all", _load_plugin_categories)


def _build_plugin_usage_map() -> dict:
    from src.kernel.session_manager import db, db_lock
    usage_map = {}
    try:
        with db_lock:
            _uc = db.cursor()
            _usage_rows = _uc.execute(
                "SELECT nodes_json FROM devops_pipeline_scene").fetchall()
        for _r in _usage_rows:
            try:
                _nodes = json.loads(_r[0]) if _r[0] else []
            except Exception:
                continue
            for _n in (_nodes or []):
                for _pn in ((_n.get("plugins") if isinstance(_n, dict) else None) or []):
                    _pn = str(_pn).strip()
                    if _pn:
                        usage_map[_pn] = usage_map.get(_pn, 0) + 1
    except Exception as _ue:
        log.warning(f"plugins usage_map build failed: {_ue}")
    return usage_map


def _plugin_usage_map() -> dict:
    return PLUGIN_USAGE_CACHE.get_or_compute("all", _build_plugin_usage_map)


def _get_plugin_category(category_id: "int | str") -> dict | None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT id, name, slug FROM grape_t_plugin_category WHERE id=?",
                        (category_id,)).fetchone()
    return {"id": row[0], "name": row[1], "slug": row[2] or ""} if row else None


def _is_plugin_liked(user_id, plugin_id: str) -> bool:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT 1 FROM grape_t_plugin_likes WHERE user_id=? AND plugin_id=?",
                        (user_id, plugin_id)).fetchone()
    return row is not None


def _ensure_plugin_visible(scope: str, owner_id: str, user: dict) -> None:
    if scope == "user" and owner_id != str(user["id"]):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问该插件"})
    if scope == "repo":
        from src.domains.mgmt.user.db import get_user_repos
        user_repo_keys = {r["repo_key"] for r in (get_user_repos(user["id"]) if user.get("id") else [])}
        if owner_id not in user_repo_keys:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权访问该插件"})


def _source_gate_form_contract(scope: str, source_repo: str, source_ref: str,
                               source_branch: str = "") -> dict | None:
    s_repo = (source_repo or "").strip()
    s_ref = (source_ref or "").strip()
    s_branch = (source_branch or "").strip()
    if not s_repo and not s_ref and not s_branch:
        if scope == "repo":
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "PLUGIN_SOURCE_REQUIRED",
                "message": "仓库作用域（scope=repo）插件上传必须声明 source_repo 与 "
                           "source_ref（40 位 commit sha），用于来源一致性校验"})
        return {"status": "unverified", "source_repo": "", "source_ref": "",
                "source_branch": "", "head_sha": "",
                "warnings": ["未声明来源（source_repo/source_ref），"
                             "跳过来源一致性校验：consistency=unverified"]}
    if not s_repo or not s_ref:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "PLUGIN_SOURCE_REQUIRED",
            "message": "source_repo 与 source_ref 必须同时声明（来源一致性校验）"})
    if not _is_commit_sha40(s_ref):
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "PLUGIN_SOURCE_INVALID",
            "message": f"source_ref 必须为 40 位完整 commit sha（当前值：{s_ref[:64]!r}）"})
    if not _valid_source_branch_name(s_branch):
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "PLUGIN_SOURCE_INVALID",
            "message": f"source_branch 不是合法的分支名（当前值：{s_branch[:64]!r}）"})
    return None


def _requester_authorized_repo_keys(user: dict | None, upload_repo_key: str = "") -> set:
    keys: set = set()
    if user is None:
        return keys
    try:
        if upload_repo_key:
            keys.add(upload_repo_key)
        if is_worker_session(user):
            keys.add((user.get("repo_key") or "").strip())
        elif user.get("id"):
            from src.domains.mgmt.user.db import get_user_repos
            keys.update(r["repo_key"] for r in
                        (get_user_repos(user["id"]) or []) if r.get("repo_key"))
    except Exception:
        pass
    return {k for k in keys if k}


async def _evaluate_source_gate(scope: str, source_repo: str, source_ref: str,
                                 plugin_dir: str, manifest: dict,
                                 source_branch: str = "",
                                 user: dict | None = None,
                                 upload_repo_key: str = "",
                                 manifest_derived: bool = False) -> dict:
    pre = _source_gate_form_contract(scope, source_repo, source_ref, source_branch)
    if pre is not None:
        return pre
    from src.domains.mgmt.plugin_market.source_consistency import evaluate_source_consistency
    from src.kernel.repo_key import to_repo_key
    s_repo = (source_repo or "").strip()
    s_ref = (source_ref or "").strip()
    s_branch = (source_branch or "").strip()
    authorized = to_repo_key(s_repo) in _requester_authorized_repo_keys(
        user, upload_repo_key)
    from fastapi.concurrency import run_in_threadpool
    return await run_in_threadpool(
        evaluate_source_consistency, plugin_dir, manifest, s_repo, s_ref,
        s_branch, authorized, manifest_derived)


async def _check_source_consistency(scope: str, source_repo: str, source_ref: str,
                                    plugin_dir: str, manifest: dict,
                                    source_branch: str = "",
                                    user: dict | None = None,
                                    upload_repo_key: str = "",
                                    manifest_derived: bool = False) -> dict:
    consistency = await _evaluate_source_gate(scope, source_repo, source_ref,
                                              plugin_dir, manifest,
                                              source_branch=source_branch,
                                              user=user, upload_repo_key=upload_repo_key,
                                              manifest_derived=manifest_derived)
    if consistency.get("status") == "mismatch":
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "PLUGIN_SOURCE_MISMATCH",
            "message": "来源一致性校验未通过：上架包与来源仓库 HEAD 产物不一致"
                       "（差异清单见 consistency 明细）",
            "consistency": consistency})
    return consistency

def _ensure_plugin_writable(scope: str, owner_id: str, user: dict) -> None:
    if scope == "official":
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "message": "official 货架条目为部署内置，不支持市场侧软删/回滚"})
    _ensure_plugin_visible(scope, owner_id, user)


def _load_visible_anchor(db, plugin_id: str, user: dict, write: bool = False):
    row = db.execute(
        "SELECT id, name, version, scope, owner_id, status FROM grape_t_plugin WHERE id=?",
        (plugin_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "插件未找到"})
    if write:
        _ensure_plugin_writable(row[3], row[4], user)
    else:
        _ensure_plugin_visible(row[3], row[4], user)
    return row


@router.get("", operation_id="plugins_list", summary="List plugins",
            description="Lists plugins: official visible to all, user visible to owner, repo visible to members. "
                        "Supports scope/repo/category_id filtering, q keyword, sort (latest/hot) and paging.")
def list_plugins(user: dict = Depends(require_org_member), repo: str = "", scope: str = "",
                 category_id: str = "", q: str = "", sort: str = "",
                 page: int = 1, page_size: int = 0):
    from src.kernel.session_manager import db, db_lock

    repo_key = _resolve_repo_key(repo) if repo else ""
    conditions = [f"status='{STATUS_ACTIVE}'"]
    params = []
    if scope == "official":
        conditions.append("scope='official'")
    elif scope == "repo":
        if not repo:
            return {"plugins": [], "total": 0, "page": page, "page_size": page_size}
        conditions.append("scope='repo'")
        conditions.append("owner_id=?")
        params.append(repo_key)
    elif scope == "user":
        conditions.append("scope='user'")
        conditions.append("owner_id=?")
        params.append(str(user["id"]))
    else:
        if repo_key:
            conditions.append("(scope='official' OR (scope='user' AND owner_id=?) OR (scope='repo' AND owner_id=?))")
            params.extend([str(user["id"]), repo_key])
        else:
            conditions.append("(scope='official' OR (scope='user' AND owner_id=?))")
            params.append(str(user["id"]))

    _org_id = user.get("org_id", 0)
    if _org_id and scope not in ("repo", "user"):
        conditions.append("(org_id=0 OR org_id=?)")
        params.append(_org_id)

    q = (q or "").strip()
    if q:
        conditions.append("(name LIKE ? OR display_name LIKE ? OR description LIKE ? OR author LIKE ?)")
        kw = f"%{q}%"
        params.extend([kw, kw, kw, kw])

    if category_id:
        conditions.append("category_id=?")
        params.append(category_id)

    order_by = ("ORDER BY like_count DESC, updated_at DESC" if sort == "hot"
                else "ORDER BY updated_at DESC")
    where_sql = " WHERE " + " AND ".join(conditions)
    use_paging = page_size and page_size > 0

    plugins = []
    plugin_ids: list[int] = []
    cat_map = {}
    try:
        for cat in _list_plugin_categories():
            cat_map[cat["id"]] = cat["name"]
    except Exception:
        pass
    with db_lock:
        c = db.cursor()
        try:
            if use_paging:
                offset = (page - 1) * page_size
                c.execute(f"SELECT COUNT(*) FROM grape_t_plugin{where_sql}", tuple(params))
                total = c.fetchone()[0]
                c.execute(
                    f"SELECT id, name, version, display_name, description, author, like_count, "
                    f"scope, owner_id, category_id, updated_at, certification, namespace_owner "
                    f"FROM grape_t_plugin{where_sql} {order_by} LIMIT {int(page_size)} OFFSET {int(offset)}",
                    tuple(params))
            else:
                c.execute(
                    f"SELECT id, name, version, display_name, description, author, like_count, "
                    f"scope, owner_id, category_id, updated_at, certification, namespace_owner "
                    f"FROM grape_t_plugin{where_sql} {order_by}", tuple(params))
            for r in c.fetchall():
                cat_id = r[9] or 0
                card = _certification_projection(r[11])
                plugins.append({
                    "id": r[0],
                    "name": r[1],
                    "version": r[2] or "1.0.0",
                    "display_name": r[3] or r[1],
                    "description": r[4] or "",
                    "author": r[5] or "",
                    "type": "official" if r[7] == "official" else "repo" if r[7] == "repo" else "user-uploaded",
                    "scope": r[7] or "",
                    "like_count": r[6] or 0,
                    "category_id": cat_id,
                    "category_name": cat_map.get(cat_id, ""),
                    "certification": card["certification"],
                    "certified": card["certified"],
                    "namespace_owner": r[12] or "",
                    "updated_at": r[10] or "",
                })
                plugin_ids.append(r[0])
        except Exception:
            pass

    usage_map = _plugin_usage_map()

    liked_map = {}
    if plugin_ids and user.get("id"):
        from src.kernel.session_manager import db as _db, db_lock as _dl
        placeholders = ",".join(["?"] * len(plugin_ids))
        with _dl:
            c2 = _db.cursor()
            rows = c2.execute(
                f"SELECT plugin_id FROM grape_t_plugin_likes WHERE user_id=? AND plugin_id IN ({placeholders})",
                [str(user["id"])] + plugin_ids).fetchall()
        liked_ids = {r[0] for r in rows}
        liked_map = {pid: (pid in liked_ids) for pid in plugin_ids}
    for p in plugins:
        p["liked_by_me"] = liked_map.get(p["id"], False)
        p["usage_count"] = usage_map.get(p["name"], 0)

    if use_paging:
        return {"plugins": plugins, "total": total, "page": page, "page_size": page_size}
    return {"plugins": plugins}


@router.get("/categories", operation_id="plugins_categories", summary="List plugin categories",
            description="Lists plugin categories (grape_t_plugin_category table).")
def list_categories(user: dict = Depends(require_org_member)):
    return {"categories": _list_plugin_categories()}


@router.get("/by-id/{plugin_id}", operation_id="plugins_detail", summary="Plugin detail",
            description="Plugin detail incl. manifest content and zip_url (short-lived signed URL). "
                        "Access: official public, user=owner, repo=managed by caller.")
def get_plugin_detail(plugin_id: str, user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT id, name, version, display_name, description, manifest, manifest_hash, "
            "category_id, author, like_count, object_key, scope, owner_id, created_by, "
            "content_hash, namespace_owner, certification, certified_by, certified_at, updated_at "
            f"FROM grape_t_plugin WHERE id=? AND status='{STATUS_ACTIVE}'",
            (plugin_id,)).fetchone()

    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "插件未找到"})

    (pid, name, version, display_name, description, manifest_text, manifest_hash,
     category_id, author, like_count, object_key, scope, owner_id, created_by,
     content_hash, namespace_owner, certification, certified_by, certified_at,
     updated_at) = row

    _ensure_plugin_visible(scope, owner_id, user)

    cat = _get_plugin_category(category_id) if category_id else None
    category_name = cat["name"] if cat else ""
    liked_by_me = _is_plugin_liked(user.get("id", 0), pid) if user.get("id") else False

    zip_url = ""
    plugin_json_text = ""
    storage = _get_plugin_storage()
    if storage is not None and object_key:
        from src.domains.mgmt.plugin_market.security import verify_content_hash
        try:
            data = storage.read_bytes(object_key)
        except Exception:
            data = None
        if data is not None:
            if not verify_content_hash(content_hash, data):
                raise HTTPException(status_code=409, detail={
                    "code": 409,
                    "message": f"插件包完整性校验失败（content_hash 与包内容不一致，疑似被篡改）: "
                               f"{name}@{version}"})
            plugin_json_text = _read_package_plugin_json(data)
            try:
                zip_url = storage.temporary_url(object_key) or ""
            except Exception:
                zip_url = ""

    cert = _certification_projection(certification)
    return {
        "id": pid,
        "name": name,
        "version": version or "1.0.0",
        "display_name": display_name or name,
        "description": description or "",
        "manifest": manifest_text or "{}",
        "manifest_hash": manifest_hash or "",
        "plugin_json": plugin_json_text,
        "author": author or "",
        "created_by": created_by or "",
        "scope": scope or "",
        "type": "official" if scope == "official" else "repo" if scope == "repo" else "user-uploaded",
        "like_count": like_count or 0,
        "liked_by_me": liked_by_me,
        "category_id": category_id or "",
        "category_name": category_name,
        "zip_url": zip_url,
        "is_obs": bool(object_key),
        "content_hash": content_hash or "",
        "namespace_owner": namespace_owner or "",
        "certification": cert["certification"],
        "certified": cert["certified"],
        "certified_by": certified_by or "",
        "certified_at": certified_at or "",
        "updated_at": updated_at or "",
    }


@router.get("/by-id/{plugin_id}/download", operation_id="plugins_download",
            summary="Download plugin package with content_hash verification",
            description="B2 #1085 消费链路统一入口（下载/安装/物化取包）：从对象存储读包后"
                        "重算 sha256 指纹与入库 content_hash 比对——不一致 409 拒绝（防篡改），"
                        "对象缺失 404。可见性对齐详情：official 公开；user 仅本人；repo 托管成员。")
def download_plugin(plugin_id: str, user: dict = Depends(get_current_user_or_api_key)):
    from fastapi import Response
    from src.domains.mgmt.plugin_market.security import verify_content_hash, parse_plugin_name
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        row = db.execute(
            "SELECT name, version, object_key, content_hash, scope, owner_id "
            f"FROM grape_t_plugin WHERE id=? AND status='{STATUS_ACTIVE}'", (plugin_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "插件未找到"})
    name, version, object_key, content_hash, scope, owner_id = row

    _ensure_plugin_visible(scope, owner_id, user)

    if not object_key:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "插件包对象未登记"})
    storage = _get_plugin_storage()
    data = storage.read_bytes(object_key) if storage is not None else None
    if data is None:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "插件包对象缺失"})

    if not verify_content_hash(content_hash, data):
        raise HTTPException(status_code=409, detail={
            "code": 409,
            "message": f"插件包完整性校验失败（content_hash 与包内容不一致，疑似被篡改）: "
                       f"{name}@{version}"})

    bare_name = parse_plugin_name(name)[1] or name
    return Response(
        content=data,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{bare_name}-{version}.zip"',
            "X-Content-Hash": content_hash or "",
        })


class CertificationBody(BaseModel):
    certified: bool




def _audit_write(event: str, user: dict, **detail):
    try:
        from src.domains.mgmt.auth import audit as _auth_audit
        _auth_audit.log_audit(event, operator_id=(user or {}).get("id") or 0,
                              detail=detail or None)
    except Exception as _e:
        log.warning(f"plugin audit write failed ({event}): {_e}")

@router.put("/by-id/{plugin_id}/certification",
            operation_id="plugins_set_certification",
            summary="Mark / revoke official certification (admin only)",
            description="B2 #1085 管理端认证位入口（D5 双轨）：标记/撤销官方认证并留痕"
                        "（grape_t_plugin_certification_audit）；撤销后列表/详情卡片标记同步消失。")
@audited
def set_plugin_certification(plugin_id: str, body: CertificationBody,
                             admin: dict = Depends(require_admin)):
    from src.domains.mgmt.plugin_market.security import set_certification
    try:
        out = set_certification(plugin_id, body.certified, admin.get("username", ""))
        _audit_write("plugin_certify", admin, plugin_id=plugin_id, certified=body.certified)
        return out
    except LookupError:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "插件未找到"})


@router.delete("/by-id/{plugin_id}", operation_id="plugins_market_delete",
               summary="Revoke shelf entry (soft delete)",
               description="Issue #1799 B1：市场侧条目软删——status=revoked + revoked_at 留痕，"
                           "行与对象包保留（台账可追溯），货架/详情/下载随之下架。"
                           "与 runtime 卸载 DELETE /api/plugins/{name}（注销已安装插件）语义不同、互不影响。"
                           "权限：user scope 仅本人；repo scope 需托管成员；official 货架为部署内置，"
                           "不支持市场侧软删（403）；重复删 409 显式冲突提示。")
@audited
def revoke_plugin_shelf_entry(plugin_id: str,
                              user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        row = _load_visible_anchor(db, plugin_id, user, write=True)
        _pid, name, version, _scope, _owner, status = row
        _conflict = {
            "code": 409,
            "message": f"插件 {name}@{version} 已处于 revoked（软删）状态，无需重复删除；"
                       f"台账保留，如需恢复可重新上传该版本"}
        if status == STATUS_REVOKED:
            raise HTTPException(status_code=409, detail=_conflict)
        cur = db.execute(
            f"UPDATE grape_t_plugin SET status='{STATUS_REVOKED}', revoked_at=datetime('now'), "
            f"updated_at=datetime('now') WHERE id=? AND status<>'{STATUS_REVOKED}'",
            (plugin_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=409, detail=_conflict)
        db.commit()
    log.info(f"plugin shelf entry revoked: id={plugin_id} {name}@{version} "
             f"operator={user.get('username') or user.get('id')}")
    _audit_write("plugin_delete", user, plugin=name, version=version, plugin_id=plugin_id)
    return {"message": f"插件 {name}@{version} 已软删（revoked），台账保留",
            "plugin_id": plugin_id, "status": STATUS_REVOKED}


@router.get("/by-id/{plugin_id}/versions", operation_id="plugins_versions",
            summary="List all versions of a plugin (ledger)",
            description="Issue #1799 B1：返回某插件同 (name, scope, owner) 版本族全部记录"
                        "（active=生效 / superseded=被顶替历史 / revoked=软删台账），"
                        "生效版本排前，updated_at 降序。可见性对齐详情端点。")
def list_plugin_versions(plugin_id: str, user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        row = _load_visible_anchor(db, plugin_id, user)
        _pid, name, _anchor_version, scope, owner_id, _status = row
        rows = db.execute(
            "SELECT id, name, version, display_name, status, like_count, certification, "
            "namespace_owner, updated_at FROM grape_t_plugin "
            "WHERE name=? AND scope=? AND owner_id=? "
            f"ORDER BY (status='{STATUS_ACTIVE}') DESC, updated_at DESC, id DESC",
            (name, scope, owner_id)).fetchall()
    versions = []
    for r in rows:
        vid, vname, vversion, vdisplay, vstatus, vlikes, vcert, vns, vupdated = r
        card = _certification_projection(vcert)
        versions.append({
            "id": vid,
            "name": vname,
            "version": vversion or "1.0.0",
            "display_name": vdisplay or vname,
            "status": vstatus or STATUS_ACTIVE,
            "effective": vstatus == STATUS_ACTIVE,
            "like_count": vlikes or 0,
            "certification": card["certification"],
            "certified": card["certified"],
            "namespace_owner": vns or "",
            "updated_at": vupdated or "",
            "scope": scope,
            "owner_id": owner_id,
        })
    return {"plugin_id": plugin_id, "name": name, "scope": scope,
            "owner_id": owner_id, "total": len(versions), "versions": versions}


class RollbackBody(BaseModel):
    version: str


@router.post("/by-id/{plugin_id}/rollback", operation_id="plugins_rollback",
             summary="Roll back effective version",
             description="Issue #1799 B1：版本族内切换生效版本——目标版本置 active，"
                         "其余 active 行降 superseded（历史版本保留可再回滚）。"
                         "revoked 目标不可回滚（409 显式冲突，提示重传恢复）。"
                         "权限对齐软删端点：user 本人；repo 托管成员；official 部署内置 403。")
@audited
def rollback_plugin_version(plugin_id: str, body: RollbackBody,
                            user: dict = Depends(require_no_session_token)):
    from src.kernel.session_manager import db, db_lock

    target_version = (body.version or "").strip()
    if not target_version:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "version 不能为空"})

    with db_lock:
        row = _load_visible_anchor(db, plugin_id, user, write=True)
        _pid, name, _anchor_version, scope, owner_id, _status = row
        target = db.execute(
            "SELECT id, status FROM grape_t_plugin WHERE name=? AND version=? AND scope=? AND owner_id=?",
            (name, target_version, scope, owner_id)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail={
                "code": 404,
                "message": f"插件 {name} 在该作用域下不存在版本 {target_version}，"
                           f"可先 GET /api/plugins/by-id/{plugin_id}/versions 查看全部版本"})
        target_id, target_status = target
        if target_status == STATUS_REVOKED:
            raise HTTPException(status_code=409, detail={
                "code": 409,
                "message": f"版本 {target_version} 已被软删（revoked），不可回滚；"
                           f"如需恢复请重新上传该版本"})
        other_active = db.execute(
            f"SELECT COUNT(*) FROM grape_t_plugin WHERE name=? AND scope=? AND owner_id=? "
            f"AND status='{STATUS_ACTIVE}' AND id<>?",
            (name, scope, owner_id, target_id)).fetchone()[0]
        if target_status == STATUS_ACTIVE and not other_active:
            return {"message": f"版本 {target_version} 已是生效版本，无需回滚",
                    "plugin_id": plugin_id, "effective_version": target_version,
                    "status": "noop"}
        cur = db.execute(
            f"UPDATE grape_t_plugin SET status='{STATUS_ACTIVE}', updated_at=datetime('now') "
            f"WHERE id=? AND status<>'{STATUS_REVOKED}'",
            (target_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=409, detail={
                "code": 409,
                "message": f"版本 {target_version} 已被软删（revoked），不可回滚；"
                           f"如需恢复请重新上传该版本"})
        _demote_other_active(db, name, scope, owner_id, target_id)
        db.commit()
    log.info(f"plugin rolled back: {name}@{target_version} (family scope={scope} "
             f"owner={owner_id}) operator={user.get('username') or user.get('id')}")
    try:
        from src.domains.mgmt.plugins.registry import sync_installed_version
        sync_installed_version(name, scope, owner_id, target_version)
    except Exception as e:
        log.warning(f"plugin rollback registry version sync failed: {e}")
    _audit_write("plugin_rollback", user, plugin=name, plugin_id=plugin_id,
                 target_version=target_version)
    return {"message": f"插件 {name} 生效版本已切换为 {target_version}（原生效版本转历史）",
            "plugin_id": plugin_id, "effective_version": target_version,
            "status": STATUS_ACTIVE}


@router.get("/search", operation_id="plugins_search", summary="Search plugins",
            description="Plugin lookup: exact name/display_name match first, then keyword match "
                        "on description/display_name/author.")
def search_plugins(q: str = "", user: dict = Depends(require_org_member)):
    from src.kernel.session_manager import db, db_lock

    q = (q or "").strip()
    if not q:
        return {"plugins": []}

    cat_map = {}
    try:
        for cat in _list_plugin_categories():
            cat_map[cat["id"]] = cat["name"]
    except Exception:
        pass

    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, name, version, display_name, description, author, category_id "
            f"FROM grape_t_plugin WHERE status='{STATUS_ACTIVE}' AND (name=? OR display_name=?) ORDER BY name",
            (q, q))
        exact_rows = c.fetchall()

    if exact_rows:
        return {"plugins": [
            {"plugin_id": r[0], "name": r[1], "version": r[2] or "1.0.0",
             "display_name": r[3] or r[1], "description": r[4] or "",
             "author": r[5] or "", "category_id": r[6] or 0,
             "category_name": cat_map.get(r[6] or 0, ""), "match_reason": "名称精确匹配"}
            for r in exact_rows
        ]}

    keywords = [w for w in re.split(r"[\s,，、/;；]+", q) if len(w) >= 2]
    if not keywords:
        keywords = [q]

    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, name, version, display_name, description, author, category_id "
            f"FROM grape_t_plugin WHERE status='{STATUS_ACTIVE}' ORDER BY name")
        all_rows = c.fetchall()

    results = []
    for r in all_rows:
        pid, name, version, display_name, desc, author, cat_id = r
        display_name = display_name or name
        desc = desc or ""
        hit_keywords = []
        searchable = f"{name} {display_name} {desc} {author}".lower()
        for kw in keywords:
            if kw.lower() in searchable:
                hit_keywords.append(kw)
        if hit_keywords:
            results.append({
                "plugin_id": pid, "name": name, "version": version or "1.0.0",
                "display_name": display_name, "description": desc,
                "author": author or "", "category_id": cat_id or 0,
                "category_name": cat_map.get(cat_id or 0, ""),
                "match_reason": f"匹配关键词：{', '.join(hit_keywords)}",
                "_hit_count": len(hit_keywords),
            })

    results.sort(key=lambda x: x["_hit_count"], reverse=True)
    for r in results:
        del r["_hit_count"]
    return {"plugins": results}


@router.post("/{plugin_id}/like", operation_id="plugins_like_toggle", summary="Toggle plugin like",
             description="Toggles a plugin like: liked -> unlike, not liked -> like.")
@audited
def toggle_plugin_like(plugin_id: str, user: dict = Depends(require_org_member)):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        row = c.execute(f"SELECT 1 FROM grape_t_plugin WHERE id=? AND status='{STATUS_ACTIVE}'", (plugin_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "插件未找到"})
        uid = user.get("id", 0)
        liked_row = c.execute("SELECT 1 FROM grape_t_plugin_likes WHERE user_id=? AND plugin_id=?",
                              (uid, plugin_id)).fetchone()
        if liked_row:
            c.execute("DELETE FROM grape_t_plugin_likes WHERE user_id=? AND plugin_id=?", (uid, plugin_id))
            c.execute("UPDATE grape_t_plugin SET like_count=like_count-1 WHERE id=?", (plugin_id,))
            db.commit()
            liked = False
        else:
            c.execute("INSERT INTO grape_t_plugin_likes (id, user_id, plugin_id) VALUES (?, ?, ?)", (uuid7_str(), str(uid), str(plugin_id)))
            c.execute("UPDATE grape_t_plugin SET like_count=like_count+1 WHERE id=?", (plugin_id,))
            db.commit()
            liked = True
        like_count = c.execute("SELECT like_count FROM grape_t_plugin WHERE id=?", (plugin_id,)).fetchone()[0]
    _audit_write("plugin_like", user, plugin_id=plugin_id, liked=liked)
    return {"liked": liked, "like_count": like_count or 0}


def _read_package_plugin_json(zip_bytes: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            candidates = [n for n in zf.namelist()
                          if n == "plugin.json" or n.endswith("/plugin.json")]
            if not candidates:
                return ""
            candidates.sort(key=lambda n: (n.count("/"), len(n)))
            return zf.read(candidates[0]).decode("utf-8-sig")
    except Exception:
        return ""


def _extract_plugin_package(content: bytes, filename: str) -> tuple:
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": f"插件包不能超过 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB"})
    tmp_dir = tempfile.mkdtemp()
    zip_path = os.path.join(tmp_dir, filename or "plugin.zip")
    with open(zip_path, "wb") as f:
        f.write(content)
    extract_dir = os.path.join(tmp_dir, "extracted")
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            total = sum((i.file_size or 0) for i in zf.infolist())
            if total > MAX_EXTRACT_BYTES:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": f"ZIP 解压后总大小超过 {MAX_EXTRACT_BYTES // (1024 * 1024)}MB 上限"})
            zf.extractall(extract_dir)
    except HTTPException:
        raise
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "不是有效的 ZIP 文件，请上传 .zip 格式"})

    entries = os.listdir(extract_dir)
    if not entries:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "ZIP 文件为空"})
    real_entries = [e for e in entries if e not in ("__MACOSX", ".DS_Store", ".git") and not e.startswith(".")]
    if not real_entries:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "ZIP 中未找到插件目录"})

    def _find_in_package(basename: str) -> str:
        for _root, _dirs, _files in os.walk(extract_dir):
            _dirs[:] = [d for d in _dirs
                        if d not in ("__MACOSX", ".DS_Store", ".git") and not d.startswith(".")]
            if basename in _files:
                return os.path.join(_root, basename)
        return ""

    manifest_path = _find_in_package("manifest.json")
    manifest_derived = False
    if not manifest_path:
        plugin_json_path = _find_in_package("plugin.json")
        if plugin_json_path:
            plugin_dir = os.path.abspath(os.path.dirname(plugin_json_path))
            try:
                with open(plugin_json_path, encoding="utf-8-sig") as f:
                    plugin_json = json.loads(f.read())
            except Exception as e:
                raise HTTPException(status_code=400, detail={
                    "code": 400, "error_code": "PLUGIN_JSON_INVALID",
                    "message": f"plugin.json 不是合法 JSON: {e}"})
            from src.domains.mgmt.plugin_market.compat import (
                derive_market_manifest)
            from src.domains.mgmt.plugin_market.manifest import ManifestValidationError
            try:
                derived = derive_market_manifest(plugin_json)
            except ManifestValidationError as e:
                raise HTTPException(status_code=400, detail={
                    "code": 400, "error_code": "PLUGIN_JSON_INVALID",
                    "message": "plugin.json 未通过 contracts/plugin.schema.json "
                               "校验，无法派生 B1 manifest.json",
                    "errors": list(e.errors)})
            manifest_path = os.path.join(plugin_dir, "manifest.json")
            try:
                with open(manifest_path, "w", encoding="utf-8") as f:
                    f.write(json.dumps(derived, ensure_ascii=False, indent=2))
            except OSError as e:
                raise HTTPException(status_code=400, detail={
                    "code": 400,
                    "message": f"派生 manifest.json 写入插件目录失败: {e}"})
            manifest_derived = True
    if not manifest_path:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "PLUGIN_MANIFEST_MISSING",
            "message": "插件目录缺少 manifest.json 或 plugin.json（须位于插件目录根）"})
    plugin_dir = os.path.abspath(os.path.dirname(manifest_path))
    try:
        with open(manifest_path, encoding="utf-8-sig") as f:
            manifest_text = f.read()
        manifest = json.loads(manifest_text)
    except Exception as e:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "PLUGIN_MANIFEST_INVALID",
            "message": f"manifest.json 不是合法 JSON: {e}"})
    return tmp_dir, plugin_dir, manifest_text, manifest, manifest_derived


@router.post("/upload", operation_id="plugins_upload", summary="Upload plugin (user personal / repo)",
             description="Uploads a plugin ZIP (manifest.json required in plugin dir; "
                         "A1 plugin.json-only packages are accepted — the server derives "
                         "the B1 manifest.json, Issue #5430). "
                         "scope=user stores a personal plugin; scope=repo requires repo. "
                         "L0 validation runs synchronously (A1 adapter; builtin minimal fallback when A1 not merged).")
@audited
async def upload_plugin(file: UploadFile = File(...), user: dict = Depends(get_current_user_or_api_key),
                        scope: str = Form("user"), repo: str = Form(""),
                        category_id: str = Form("0"),
                        source_repo: str = Form(""), source_ref: str = Form(""),
                        source_branch: str = Form("")):
    if scope not in ("user", "repo"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "scope 必须为 user 或 repo"})
    if scope == "repo" and not repo:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "仓库插件必须指定 repo"})

    if is_worker_session(user):
        if scope != "repo":
            raise HTTPException(status_code=403, detail={"code": 403, "message": "会话 token 仅支持上传仓库插件（scope=repo）"})
        from src.kernel.repo_key import split_owner_repo
        _tok_owner, _tok_repo = split_owner_repo(user.get("repo_key") or "")
        if not _tok_owner or split_owner_repo(repo) != (_tok_owner, _tok_repo):
            raise HTTPException(status_code=403, detail={"code": 403, "message": "无权上传到该仓库插件（仓库作用域不匹配）"})

    if str(category_id or "0") not in ("0", ""):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            n = c.execute("SELECT COUNT(*) FROM grape_t_plugin_category WHERE id=? AND is_active=1",
                          (category_id,)).fetchone()[0]
        if not n:
            raise HTTPException(status_code=400, detail={"code": 400, "message": f"分类 ID {category_id} 不存在"})

    content = await file.read()

    tmp_dir = ""
    try:
        (tmp_dir, plugin_dir, manifest_text, manifest,
         manifest_derived) = _extract_plugin_package(content, file.filename)
        plugin_name = os.path.basename(plugin_dir)

        file_names = []
        for _root, _dirs, _files in os.walk(plugin_dir):
            for _fn in _files:
                file_names.append(os.path.relpath(os.path.join(_root, _fn), plugin_dir).replace(os.sep, "/"))
        l0 = validate_plugin_l0(manifest, file_names)
        if not l0["ok"]:
            raise HTTPException(status_code=400, detail={
                "code": 400, "error_code": "PLUGIN_L0_INVALID",
                "message": "插件 L0 校验失败", "errors": l0["errors"],
                "validator": l0["validator"], "degraded": l0["degraded"]})

        m_name = str(manifest.get("name") or "").strip() or plugin_name
        m_version = str(manifest.get("version") or "").strip() or "1.0.0"
        display_name = str(manifest.get("display_name") or "").strip() or m_name
        description = str(manifest.get("description") or "").strip()
        author = str(manifest.get("author") or "").strip() or user.get("username", "")

        from src.domains.mgmt.plugin_market.security import ensure_namespace_ownership, NamespaceViolationError
        if scope == "repo":
            upload_repo_key = _resolve_repo_key(repo, strict=True)
            from src.kernel.repo_key import split_owner_repo
            ns_publisher = split_owner_repo(upload_repo_key)[0] or user.get("username", "")
        else:
            ns_publisher = user.get("username", "")
        try:
            ns_owner, bare_name = ensure_namespace_ownership(m_name, ns_publisher)
        except NamespaceViolationError as e:
            raise HTTPException(status_code=403,
                                detail={"code": 403, "message": str(e)})

        consistency = await _check_source_consistency(
            scope, source_repo, source_ref, plugin_dir, manifest,
            source_branch=source_branch, user=user,
            upload_repo_key=(upload_repo_key if scope == "repo" else ""),
            manifest_derived=manifest_derived)

        from src.domains.mgmt.routes.skills import (
            _normalize_skill_zip, _read_prev_bytes_for_rollback,
        )
        from src.kernel.session_manager import db, db_lock
        from src.kernel.config import log
        storage = _get_plugin_storage()
        if storage is not None:
            owner = _resolve_repo_key(repo, strict=True) if scope == "repo" else str(user["id"])
            if consistency.get("status") == "pass":
                src_repo = consistency.get("source_repo") or ""
                src_ref = consistency.get("source_ref") or ""
                src_hash = (consistency.get("canonical_hash") or {}).get("package") or ""
            else:
                src_repo = src_ref = src_hash = ""
            try:
                object_key = _plugin_key(scope, owner, m_name, m_version)
                zip_bytes = _normalize_skill_zip(plugin_dir, m_name)
                _prev_bytes = _read_prev_bytes_for_rollback(
                    storage, object_key, label="插件上传",
                    log_action="plugin upload pre-read",
                    log_context=f"plugin={m_name}@{m_version} storage={storage.backend_name()}")
                storage.save_bytes(object_key, zip_bytes)
                content_hash = hashlib.sha256(zip_bytes).hexdigest()
                manifest_hash = hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()
                plugin_id = _upsert_plugin(m_name, m_version, display_name, description,
                                           manifest_text, manifest_hash, category_id,
                                           author, object_key, content_hash, scope,
                                           owner, str(user["id"]), ns_owner,
                                           source_repo=src_repo, source_ref=src_ref,
                                           source_content_hash=src_hash)

                try:
                    plugin_id = _upsert_plugin(m_name, m_version, display_name, description,
                                               manifest_text, manifest_hash, category_id,
                                               author, object_key, content_hash, scope,
                                               owner, str(user["id"]), ns_owner)
                except PluginUpsertConflict:
                    if _prev_bytes is not None:
                        storage.save_bytes(object_key, _prev_bytes)
                    raise HTTPException(status_code=409, detail={
                        "code": 409,
                        "message": f"插件 {m_name}@{m_version} 上传冲突：唯一键 "
                                    f"(name, version, scope, owner) 已被并发写入，请重试"})
                if not plugin_id:
                    if _prev_bytes is not None:
                        storage.save_bytes(object_key, _prev_bytes)
                    raise HTTPException(status_code=409, detail={
                        "code": 409, "message": f"插件 {m_name}@{m_version} 记录写入失败（同名冲突或并发上传）"})
                log.info(f"plugin uploaded (storage={storage.backend_name()}, key={object_key})")
            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(status_code=502, detail={"code": 502, "message": f"插件上传存储失败: {e}"})
            resp = {"message": f"插件 {m_name}@{m_version} 上传成功", "plugin_id": plugin_id,
                    "l0_validator": l0["validator"], "consistency": consistency,
                    "manifest_derived": manifest_derived,
                    "manifest_source": "plugin.json" if manifest_derived else "manifest.json"}
            if l0["degraded"]:
                resp["l0_degraded_hint"] = l0_degraded_hint()
            if l0.get("l0_warnings"):
                resp["l0_warnings"] = l0["l0_warnings"]
            _audit_write("plugin_upload", user, plugin=m_name, version=m_version,
                         scope=scope)
            return resp
        raise HTTPException(status_code=503, detail={"code": 503,
                                                     "message": "对象存储未启用且本地存储被禁用，插件上传失败。请检查服务端存储配置后重试。"})
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"上传失败: {e}"})
    finally:
        import shutil
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)


@router.post("/validate-consistency", operation_id="plugins_validate_consistency",
             summary="Dry-run source consistency check (no persist)",
             description="Issue #1798 dry-run：预上传自检「上架包 == 仓库 HEAD 产物」。"
                         "入参与 /upload 同（file + scope + source_repo + source_ref），"
                         "返回同一份 consistency 评估（diff 清单/告警），不写对象存储、"
                         "不落库。mismatch 在 dry-run 中不映射 409——自检输出以 200 + "
                         "consistency.status 呈现，由调用方（如 plugin-publish）决定处置。")
@audited
async def validate_plugin_consistency(file: UploadFile = File(...),
                                       user: dict = Depends(get_current_user_or_api_key),
                                       scope: str = Form("user"),
                                       source_repo: str = Form(""),
                                       source_ref: str = Form(""),
                                       source_branch: str = Form("")):
    if scope not in ("user", "repo"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "scope 必须为 user 或 repo"})

    content = await file.read()

    tmp_dir = ""
    try:
        (tmp_dir, plugin_dir, _manifest_text, manifest,
         manifest_derived) = _extract_plugin_package(content, file.filename)

        consistency = await _evaluate_source_gate(scope, source_repo, source_ref,
                                                 plugin_dir, manifest,
                                                 source_branch=source_branch,
                                                 user=user,
                                                 manifest_derived=manifest_derived)
        return {"dry_run": True, "consistency": consistency}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"一致性校验失败: {e}"})
    finally:
        import shutil
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)


from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, ConfigDict

from src.api.deps import require_org_member, require_no_session_token
from src.kernel.config import log


class PluginInstallBody(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str = ""
    scope: str = ""
    repo: str = ""


class PluginStatusBody(BaseModel):
    status: str = ""
    scope: str = ""
    repo: str = ""


class PluginInstallRequestCreateBody(BaseModel):
    plugins: list[str] = []
    reason: str = ""
    repo_key: str = ""
    agent_type: str = ""
    runtime_id: int = 0


def _plugin_context(user: dict, repo: str = "") -> tuple[str, str]:
    repo_key = ""
    if str(repo or "").strip():
        from src.api.deps import check_repo_access
        check_repo_access(user, repo)
        repo_key = _resolve_repo_key(repo)
    user_id = str((user or {}).get("id") or "")
    return repo_key, user_id


def _resolve_write_scope(user: dict, scope: str | None, repo: str | None,
                         *, allow_org: bool = True) -> tuple[str, str]:
    scope = str(scope or "").strip()
    if not scope:
        return "", ""
    if scope == "repo":
        repo = str(repo or "").strip()
        if not repo:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "仓库插件必须指定 repo"})
        return scope, _resolve_repo_key(repo, strict=True)
    if scope == "user":
        return scope, str(user.get("id") or "")
    if scope == "org":
        if not allow_org:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "scope 必须为 repo 或 user（org 档不接受写入）"})
        return scope, ""
    raise HTTPException(status_code=400, detail={
        "code": 400, "message": f"scope 必须为 repo 或 user（org 档不接受写入），got={scope}"})


def _require_repo_scope_access(user: dict, scope: str, owner_id: str) -> None:
    if scope != "repo":
        return
    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, owner_id, "repo.settings.write")


def _attach_market_plugin_ids(plugins: list[dict], repo_key: str, user_id: str) -> list[dict]:
    if not plugins:
        return plugins
    names = sorted({p.get("name") for p in plugins if p.get("name")})
    if not names:
        return plugins
    mapping: dict[tuple, str] = {}
    try:
        from src.kernel.session_manager import db, db_lock
        placeholders = ",".join("?" for _ in names)
        with db_lock:
            rows = list(db.cursor().execute(
                f"SELECT id, name, scope, owner_id FROM grape_t_plugin WHERE status=? "
                f"AND name IN ({placeholders})",
                (STATUS_ACTIVE, *names)))
        for pid, name, scope, owner in rows:
            mapping[(name, scope or "", owner or "")] = pid
    except Exception as e:
        log.warning(f"attach market_plugin_id failed: {e}")
        return plugins
    for p in plugins:
        reg_scope = p.get("scope") or "org"
        owner = p.get("owner_id") or ""
        if reg_scope == "org":
            owner = ""
        elif reg_scope == "repo":
            owner = repo_key or owner
        elif reg_scope == "user":
            owner = user_id or owner
        p["market_plugin_id"] = mapping.get(
            (p.get("name"), MARKET_SCOPE_BY_INSTALL.get(reg_scope, reg_scope), owner), "")
    return plugins


@router.get("/installed", operation_id="plugins_runtime_list", summary="List plugins",
            description="Lists installed plugins visible to the current context "
                        "(org all + repo current repo + user self, Issue #5509; #1089).")
def list_runtime_plugins_api(repo: str = "", user: dict = Depends(require_org_member)):
    from src.domains.mgmt.plugins.registry import list_plugins
    repo_key, user_id = _plugin_context(user, repo)
    plugins = list_plugins(repo_key=repo_key, user_id=user_id)
    return {"plugins": _attach_market_plugin_ids(plugins, repo_key, user_id)}


@router.post("/install", operation_id="plugins_runtime_install", summary="Install plugin",
             description="Installs (registers) a plugin from its plugin.json manifest; bundled_skills linkage: missing skills are created and annotated, existing skills only annotated (#1089 hook ⑤). "
                         "Issue #5509: scope=repo requires repo (must be a member) and is visible to all repo members; scope=user is visible to the caller only. org writes are not accepted. "
                         "Issue #5430: credentials accepts registry {key,label,required}, A1 list [{name,...}] and A1 object-table forms; bundled_skills accepts registry and A1 {name,path} forms. "
                         "For A1 plugin.json-only market packages (derived B1 manifest), credentials/bundled_skills are not part of the B1 projection — the caller passes them from the package's A1 plugin.json (also exposed as `plugin_json` in GET /api/plugins/by-id/{id}).")
@audited
def install_runtime_plugin_api(body: PluginInstallBody, user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.plugins.registry import install_plugin
    payload = body.model_dump()
    raw_scope = str(payload.get("scope") or "").strip()
    if raw_scope:
        scope, owner_id = _resolve_write_scope(
            user, raw_scope, payload.get("repo"), allow_org=False)
    else:
        scope, owner_id = "org", ""
        log.warning("legacy plugin install without scope: defaulting to org "
                    f"(plugin={payload.get('name') or '-'})")
    if scope == "repo":
        from src.domains.mgmt.user.db import get_user_repos
        allowed = {r["repo_key"] for r in (get_user_repos(user.get("id")) or [])}
        if owner_id not in allowed:
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": f"无权安装到仓库 {owner_id}（非本仓成员）"})
    payload.pop("repo", None)
    out = install_plugin(payload, scope=scope, owner_id=owner_id)
    if not out.get("ok"):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "插件清单校验失败: " + "; ".join(out.get("errors") or [])})
    _audit_write("plugin_install", user, plugin=body.name or out.get("name", ""),
                 scope=scope, repo=owner_id if scope == "repo" else "")
    return out


@router.get("/agent-defaults", operation_id="plugins_runtime_agent_defaults", summary="Agent-type default plugins",
            description="Issue #1089 hook ③ frontend selector data: agent-description.json agent.plugins per agent type (seed defaults pushed to runtimes via register desired_plugins).")
def runtime_plugins_agent_defaults_api(user: dict = Depends(require_org_member)):
    from src.domains.mgmt.plugins.resolver import _load_agent_description, get_agent_plugins
    from src.kernel.agent_roles import role_to_legacy
    try:
        types = sorted({role_to_legacy(t) for t in (_load_agent_description() or {}).keys()})
    except Exception:
        types = []
    return {"defaults": [{"agent_type": t, "plugins": get_agent_plugins(t)} for t in types]}



@router.get("/install-requests", operation_id="plugins_install_requests_list",
            summary="List plugin install requests",
            description=("Issue #5490: reads the unified plugin install queue "
                         "(`grape_t_plugin_install_requests`) for console queue-state rendering. "
                         "Filters by repo_key/runtime_id/plugin_name; newest first."))
def list_grape_t_plugin_install_requests_api(repo_key: str = "", runtime_id: int = 0,
                                     plugin_name: str = "",
                                     user: dict = Depends(require_org_member)):
    from src.api.deps import check_repo_access
    from src.domains.mgmt.user.db import get_managed_repo_keys
    from src.domains.runtime.engine.plugin_negotiation import list_install_requests
    rk = str(repo_key or "").strip()
    allowed: set | None = None
    if rk:
        check_repo_access(user, rk)
    else:
        uid = str((user or {}).get("id") or "")
        allowed = get_managed_repo_keys(uid) if uid else set()
    rows = list_install_requests(repo_key=rk, runtime_id=runtime_id,
                                 plugin_name=plugin_name, repo_keys=allowed)
    return {"requests": rows, "total": len(rows)}


@router.post("/install-requests", operation_id="plugins_install_requests_create",
             summary="Enqueue plugin install requests",
             description=("Issue #5490: console 'request install' for desired-but-missing "
                          "plugins. Enqueues into the unified confirmation queue "
                          "(source=console, idempotent per plugin/repo/source); never blocks "
                          "the console path when the queue is unavailable."))
@audited
def create_plugin_install_request_api(body: PluginInstallRequestCreateBody,
                                      user: dict = Depends(require_org_member)):
    from src.api.deps import check_repo_write_access
    from src.domains.runtime.engine.plugin_negotiation import (
        build_install_request, submit_install_request)
    rk = str(body.repo_key or "").strip()
    if rk:
        check_repo_write_access(user, rk, "repo.settings.write")
    names = []
    for raw in body.plugins or []:
        name = str(raw or "").strip()
        if name and name not in names:
            names.append(name)
    report = {"missing": [{"name": n, "reason": body.reason or "requested from console"}
                          for n in names], "task_ref": f"console:{body.runtime_id or 0}"}
    request = build_install_request(report, task_ref=f"console:{body.runtime_id or 0}")
    out = submit_install_request(request, repo_key=body.repo_key,
                                 agent_type=body.agent_type, runtime_id=body.runtime_id,
                                 source="console")
    if out.get("submitted"):
        _audit_write("plugin_install_request", user, plugins=",".join(names),
                     channel=out.get("channel", ""))
    return {"queued": out.get("queued", []), "deduped": out.get("deduped", []),
            "submitted": bool(out.get("submitted")), "channel": out.get("channel", "")}


@router.put("/{name}/status", operation_id="plugins_runtime_status",
            summary="Enable/disable installed plugin",
            description=("Issue #5490: installed <-> disabled state machine on "
                         "grape_t_plugin_registry; disabling keeps the row and does not "
                         "uninstall. Disabled plugins are filtered out of the capability "
                         "injection chain until re-enabled."))
@audited
def set_runtime_plugin_status_api(name: str, body: PluginStatusBody,
                                  user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.plugins.registry import set_plugin_status
    scope, owner_id = _resolve_write_scope(user, body.scope, body.repo)
    _require_repo_scope_access(user, scope, owner_id)
    out = set_plugin_status(name, (body.status or "").strip(),
                            scope=scope, owner_id=owner_id)
    if not out.get("ok"):
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "; ".join(out.get("errors") or ["插件状态更新失败"])})
    if out.get("changed"):
        _audit_write("plugin_status", user, plugin=name, status=out.get("status", ""))
    return out


@router.get("/{name}", operation_id="plugins_runtime_detail", summary="Plugin detail",
            description="Returns one installed plugin by name within the caller's repo/user context (credentials / bundled_skills resolved).")
def runtime_plugin_detail_api(name: str, repo: str = "",
                              user: dict = Depends(require_org_member)):
    from src.domains.mgmt.plugins.registry import get_plugin
    repo_key, user_id = _plugin_context(user, repo)
    plugin = get_plugin(name, repo_key=repo_key, user_id=user_id)
    if not plugin:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"插件不存在: {name}"})
    return plugin


@router.get("/{name}/skills", operation_id="plugins_runtime_bundled_skills", summary="Plugin bundled skills",
            description="Returns the plugin's bundled_skills within the caller's repo/user context (annotation state).")
def runtime_plugin_bundled_skills_api(name: str, repo: str = "",
                                      user: dict = Depends(require_org_member)):
    from src.domains.mgmt.plugins.registry import get_plugin, plugin_skill_source_map
    repo_key, user_id = _plugin_context(user, repo)
    plugin = get_plugin(name, repo_key=repo_key, user_id=user_id)
    if not plugin:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"插件不存在: {name}"})
    source_map = plugin_skill_source_map()
    skills = []
    for bs in plugin.get("bundled_skills") or []:
        sn = bs.get("skill_name", "")
        skills.append({
            **bs,
            "source_plugin": plugin.get("display_name") or name,
            "annotated": sn in source_map,
        })
    return {"plugin": name, "skills": skills}


@router.delete("/{name}", operation_id="plugins_runtime_uninstall", summary="Uninstall plugin",
               description="Uninstalls a plugin; bundled skills created by the plugin are removed, pre-existing skills keep but lose the source annotation (#1089 hook ⑤).")
@audited
def uninstall_runtime_plugin_api(name: str, scope: str = "", repo: str = "",
                                 user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.plugins.registry import uninstall_plugin
    _scope, owner_id = _resolve_write_scope(user, scope, repo)
    _require_repo_scope_access(user, _scope, owner_id)
    out = uninstall_plugin(name, scope=_scope, owner_id=owner_id)
    if not out.get("ok"):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "; ".join(out.get("errors") or ["插件不存在"])})
    log.info(f"plugin uninstalled via API: {name} operator={user.get('username') or user.get('id')}")
    _audit_write("plugin_uninstall", user, plugin=name)
    return out


def _normalize_declared_creds(raw) -> list[dict]:
    if not raw:
        return []
    if isinstance(raw, dict):
        out = []
        for key, value in raw.items():
            name = str(key)
            entry = {"key": name, "name": name}
            if isinstance(value, dict):
                entry.update(value)
                entry["key"] = name
                if not entry.get("name"):
                    entry["name"] = name
            out.append(entry)
        return out
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


@router.post("/{name}/credentials", operation_id="plugins_runtime_save_credentials", summary="Save plugin credentials",
             description="Saves the current user's credentials for a plugin (user_credentials provider=plugin:{name}); consumed by the scene-apply credential negotiation (#1089 hook ①). Values are write-only; GET returns existence only. Optional repo/query context resolves repo-scoped installs (#5509 three-tier; the registry row must be visible before saving).")
@audited
def save_runtime_plugin_credentials_api(name: str, body: dict, repo: str = "",
                                        user: dict = Depends(require_no_session_token)):
    from src.domains.mgmt.user.db import set_credential
    from src.domains.mgmt.plugins.registry import get_plugin
    from src.kernel.session_manager import db as _cdb, db_lock as _cdblock
    repo_key, user_id = _plugin_context(user, repo)
    if not get_plugin(name, repo_key=repo_key, user_id=user_id):
        with _cdblock:
            _mrow = _cdb.execute(f"SELECT id FROM grape_t_plugin WHERE name=? AND status='{STATUS_ACTIVE}'", (name,)).fetchone()
        if not _mrow:
            raise HTTPException(status_code=404, detail={"code": 404, "message": f"插件不存在: {name}"})
    config = (body or {}).get("config")
    if not isinstance(config, dict):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "config 必须是对象（{凭据键: 值}）"})
    _mkt_manifest = {}
    with _cdblock:
        _mrow2 = _cdb.execute(f"SELECT manifest FROM grape_t_plugin WHERE name=? AND status='{STATUS_ACTIVE}'", (name,)).fetchone()
    if _mrow2 and _mrow2[0]:
        try: _mkt_manifest = json.loads(_mrow2[0])
        except Exception: pass
    _declared_creds = _normalize_declared_creds(
        (get_plugin(name, repo_key=repo_key, user_id=user_id) or {}).get("credentials")
        or _mkt_manifest.get("credentials"))
    declared_keys = {f.get("key") or f.get("name") for f in _declared_creds if f.get("key") or f.get("name")}
    cleaned = {str(k): ("" if v is None else str(v)) for k, v in config.items() if k in declared_keys}
    if not set_credential(user.get("id", 0), f"plugin:{name}", cleaned):
        raise HTTPException(status_code=500, detail={"code": 500, "message": "凭据保存失败"})
    log.info(f"plugin credentials saved: plugin={name} user={user.get('username') or user.get('id')} keys={sorted(cleaned.keys())}")
    _audit_write("plugin_credentials_saved", user, plugin=name,
                 keys=sorted(cleaned.keys()))
    return {"message": "凭据已保存", "configured_keys": sorted(cleaned.keys())}


@router.get("/{name}/config", operation_id="plugins_config_get", summary="Get my plugin param defaults",
             description="A4 配置继承链·个人档：读取当前用户对该插件的参数默认值（grape_t_plugin_config_overlays scope=personal）。未配置返回空对象。")
def get_plugin_config(name: str, user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.session_manager import db as _db, db_lock as _dblock
    with _dblock:
        row = _db.execute(
            "SELECT config_json FROM grape_t_plugin_config_overlays WHERE scope='personal' AND scope_key=? AND plugin_id=?",
            (str(user.get("id", 0)), name)).fetchone()
    return {"plugin": name, "config": json.loads(row[0]) if row else {}}


@router.put("/{name}/config", operation_id="plugins_config_put", summary="Save my plugin param defaults",
            description="A4 配置继承链·个人档：保存当前用户对该插件的参数默认值（仅写差异项，config 合并进既有 overlay）。任务运行时 Runner 从继承链现场解析。")
@audited
def put_plugin_config(name: str, body: dict, user: dict = Depends(get_current_user_or_api_key)):
    from src.kernel.session_manager import db as _db, db_lock as _dblock
    config = (body or {}).get("config")
    if not isinstance(config, dict):
        raise HTTPException(status_code=400, detail={"code": 400, "message": "config 必须是对象（{参数名: 默认值}）"})
    cleaned = {str(k): ("" if v is None else str(v)) for k, v in config.items()}
    with _dblock:
        c = _db.cursor()
        row = c.execute(
            "SELECT config_json FROM grape_t_plugin_config_overlays WHERE scope='personal' AND scope_key=? AND plugin_id=?",
            (str(user.get("id", 0)), name)).fetchone()
        merged = json.loads(row[0]) if row else {}
        merged.update(cleaned)
        if row:
            c.execute("UPDATE grape_t_plugin_config_overlays SET config_json=?, updated_by=? WHERE scope='personal' AND scope_key=? AND plugin_id=?",
                      (json.dumps(merged, ensure_ascii=False), str(user.get("username") or ""), str(user.get("id", 0)), name))
        else:
            c.execute("INSERT INTO grape_t_plugin_config_overlays (id, scope, scope_key, plugin_id, config_json, updated_by) VALUES (?,'personal',?,?,?,?)",
                      (uuid7_str(), str(user.get("id", 0)), name, json.dumps(merged, ensure_ascii=False), str(user.get("username") or "")))
        _db.commit()
    _audit_write("plugin_config_saved", user, plugin=name, keys=sorted(merged.keys()))
    return {"message": "参数默认值已保存", "plugin": name, "config": merged}


@router.get("/{name}/credentials", operation_id="plugins_runtime_get_credentials", summary="Plugin credential existence",
            description="Returns which credential keys are configured for the current user (no values — privacy parity with /credentials).")
def get_runtime_plugin_credentials_api(name: str, repo: str = "",
                                       user: dict = Depends(require_org_member)):
    from src.domains.mgmt.user.db import get_credential
    from src.domains.mgmt.plugins.registry import get_plugin
    from src.kernel.session_manager import db as _gdb, db_lock as _gdblock
    repo_key, user_id = _plugin_context(user, repo)
    plugin = get_plugin(name, repo_key=repo_key, user_id=user_id)
    _mkt_manifest = {}
    if not plugin:
        with _gdblock:
            _grow = _gdb.execute(
                f"SELECT id, manifest FROM grape_t_plugin WHERE name=? AND status='{STATUS_ACTIVE}' "
                "AND (COALESCE(scope,'')!='repo' OR owner_id=?)",
                (name, repo_key)).fetchone()
        if not _grow:
            raise HTTPException(status_code=404, detail={"code": 404, "message": f"插件不存在: {name}"})
        if _grow[1]:
            try: _mkt_manifest = json.loads(_grow[1])
            except Exception: pass
    cfg = get_credential(user.get("id", 0), f"plugin:{name}") or {}
    configured_keys = sorted([k for k, v in cfg.items() if str(v or "").strip()])
    _declared_creds = _normalize_declared_creds(
        (plugin or {}).get("credentials") or _mkt_manifest.get("credentials"))
    declared_required_keys = {
        f.get("key") or f.get("name")
        for f in _declared_creds
        if f.get("required") and (f.get("key") or f.get("name"))
    }
    complete = declared_required_keys.issubset(set(configured_keys)) if declared_required_keys else None

    return {"plugin": name,
            "configured_keys": configured_keys,
            "complete": complete}
