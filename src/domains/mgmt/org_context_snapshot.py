"""组织上下文快照：组织级 L0/L1 + 目标仓库目录 + 需求 L3 + Top-K 知识。

设计口径：
- 快照正文随快照落库（grape_t_org_context_snapshot_file），同时写平台快照目录做本地兜底；
- `org_context_snapshot` 存 manifest（路径/大小/哈希）与统计；
- 下派时生成一次，同一批次子任务共用；
- 有预算、凭证过滤、按目标仓库选取，不注入其他仓库上下文。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from enum import IntEnum

from src.kernel.config import WORKSPACE_DIR, log
from src.kernel.issue_ident import native_issue_number


class DispatchContextStatus(IntEnum):
    """批次 context 读取的 HTTP 语义化结果（Issue #4352）。"""

    OK = 200
    FORBIDDEN = 403
    NOT_FOUND = 404
    # 快照无法生成（manifest 为空/组织无上下文）：不再用空 files 掩盖失败。
    SNAPSHOT_MISSING = 410

_SECTION_CAPS = {
    "l0": 8 * 1024,
    "l1": 32 * 1024,
    "l2": 64 * 1024,
    "l3": 32 * 1024,
    "knowledge": 32 * 1024,
}
_TOTAL_CAP = 256 * 1024
_FILE_CAP = 64 * 1024

# 复合主键成员在 MySQL 兼容层收敛为 VARCHAR(191)；manifest 路径必须同界，
# 否则严格模式 INSERT 1406、非严格模式截断后主键冲突，整个快照事务回滚。
REL_MAX_CHARS = 191


def _ensure_rel_keys(rels) -> None:
    """校验 manifest 路径长度，超界直接报错而不是落库截断。"""
    too_long = [str(r) for r in rels if len(str(r)) > REL_MAX_CHARS]
    if too_long:
        raise ValueError(
            f"snapshot rel exceeds {REL_MAX_CHARS} chars "
            f"(count={len(too_long)}, first={too_long[0][:80]!r})")


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default) or default))
    except Exception:
        return default


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _repo_path(repo_key: str) -> str:
    from src.kernel.repo_key import parse_repo_key

    provider, owner, name = parse_repo_key(repo_key)
    return f"org-context/repos/{provider}/{owner}/{name}/context.md"


def _select_files(files: dict[str, str], targets: list[str],
                  org_issue_number) -> list[tuple[str, str, str]]:
    """按 L0/L1/L2/L3/知识顺序选取，返回 [(section, rel, content)]。"""
    selected: list[tuple[str, str, str]] = []
    seen: set[str] = set()

    def _add(section: str, rel: str) -> None:
        if rel in seen or rel not in files:
            return
        seen.add(rel)
        selected.append((section, rel, files[rel]))

    # L0：组织硬规则总是注入
    _add("l0", "org-context/rules.md")
    # L1：组织 overview / profile / standards
    for rel in ("org-context/profile.md", "org-context/architecture.md"):
        _add("l1", rel)
    for rel in sorted(files):
        if rel.startswith("org-context/standards/"):
            _add("l1", rel)
    # L2：仅目标仓库目录条目，不注入其他仓库
    for repo_key in targets:
        if repo_key:
            _add("l2", _repo_path(repo_key))
    # L3：本次需求的 brief / dispatch-plan / acceptance
    prefix = f"org-context/demands/{native_issue_number(org_issue_number)}/"
    for rel in sorted(files):
        if rel.startswith(prefix):
            _add("l3", rel)
    # Top-K 组织知识：按文件名字典序稳定选取，受预算限制
    for rel in sorted(files):
        if rel.startswith("org-context/knowledge/"):
            _add("knowledge", rel)
    return selected


def _filter_credentials(files: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    try:
        from src.domains.mgmt.knowledge import _is_credential_file

        return [item for item in files if not _is_credential_file(item[1])]
    except Exception:
        return files


def _cap_files(files: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    used: dict[str, int] = {}
    total = 0
    for section, rel, content in files:
        data = str(content or "")
        size = len(data.encode("utf-8"))
        section_cap = _SECTION_CAPS.get(section, _FILE_CAP)
        truncated_file = False
        if size > min(section_cap, _FILE_CAP):
            data = data.encode("utf-8")[:min(section_cap, _FILE_CAP)].decode(
                "utf-8", "ignore") + "\n\n> （快照超预算，已截断）\n"
            size = len(data.encode("utf-8"))
            truncated_file = True
        if used.get(section, 0) + size > section_cap and not truncated_file:
            continue
        if total + size > _TOTAL_CAP:
            break
        used[section] = used.get(section, 0) + size
        total += size
        out.append((section, rel, data))
    return out


def _snapshot_dir(org_id: str, demand_id: int, dispatch_id: str) -> str:
    return os.path.join(
        WORKSPACE_DIR, "context-snapshots", f"org-{org_id}",
        f"demand-{native_issue_number(demand_id)}", f"batch-{dispatch_id}")


def build_org_snapshot(org_id: str, dispatch: dict, *, force: bool = False) -> str:
    """为一次下派构建 (或复用) 组织上下文快照，返回 snapshot id。"""
    from src.domains.mgmt import org_context_repo as repo_mod
    from src.kernel.bulk_read import reader

    org_id = str(org_id or "")
    dispatch_id = str((dispatch or {}).get("id") or "")
    org_issue = native_issue_number((dispatch or {}).get("org_issue_number"))
    if not org_id or not dispatch_id:
        return ""
    if not force:
        with reader("mgmt") as c:
            row = c.execute(
                "SELECT id FROM grape_t_org_context_snapshot WHERE org_id=? AND dispatch_id=? "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (org_id, dispatch_id)).fetchone()
        if row:
            return str(row[0] or "")
    files = repo_mod._render_files(org_id)
    targets = [str(t) for t in ((dispatch or {}).get("targets_requested") or [])]
    if not targets:
        try:
            from src.domains.mgmt.user.org_db import list_org_repos
            targets = [r.get("repo_key") or "" for r in list_org_repos(org_id)]
        except Exception:
            targets = []
    selected = _cap_files(_filter_credentials(_select_files(files, targets, org_issue)))
    if not selected:
        return ""
    _ensure_rel_keys([rel for _section, rel, _content in selected])

    rel_dir = os.path.join(
        "context-snapshots", f"org-{org_id}", f"demand-{org_issue}",
        f"batch-{dispatch_id}")
    abs_dir = os.path.join(WORKSPACE_DIR, rel_dir)
    files_dir = os.path.join(abs_dir, "files")
    os.makedirs(files_dir, exist_ok=True)
    manifest: dict[str, dict] = {}
    file_rows: list[tuple[str, str, int, str, str]] = []
    for section, rel, content in selected:
        target = os.path.join(files_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        size = len(content.encode("utf-8"))
        digest = _sha(content)
        manifest[rel] = {
            "section": section,
            "size": size,
            "hash": digest,
            "storage": os.path.relpath(target, abs_dir),
        }
        file_rows.append((rel, section, size, digest, content))
    manifest_path = os.path.join(abs_dir, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2, sort_keys=True)
    content_hash = _sha(json.dumps(manifest, ensure_ascii=False, sort_keys=True))
    total_bytes = sum(v["size"] for v in manifest.values())
    # mgmt 域表走域连接与域锁：进程级 db_lock 的批量写会让心跳/claim 一起排队。
    from src.kernel.owner_db import db_pair

    db, mgmt_lock = db_pair("mgmt")
    with mgmt_lock:
        c = db.cursor()
        try:
            if force:
                c.execute(
                    "DELETE FROM grape_t_org_context_snapshot_file WHERE snapshot_id IN "
                    "(SELECT id FROM grape_t_org_context_snapshot WHERE org_id=? AND dispatch_id=?)",
                    (org_id, dispatch_id))
                c.execute(
                    "DELETE FROM grape_t_org_context_snapshot WHERE org_id=? AND dispatch_id=?",
                    (org_id, dispatch_id))
            _snap_id = uuid.uuid4().hex
            c.execute(
                "INSERT INTO grape_t_org_context_snapshot "
                "(id, org_id, demand_id, dispatch_id, storage_path, files_json, "
                "content_hash, total_bytes, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (_snap_id, org_id, org_issue, dispatch_id, rel_dir,
                 json.dumps(manifest, ensure_ascii=False, sort_keys=True),
                 content_hash, total_bytes, time.strftime("%Y-%m-%d %H:%M:%S")),
            )
            created_at = time.strftime("%Y-%m-%d %H:%M:%S")
            c.executemany(
                "INSERT INTO grape_t_org_context_snapshot_file "
                "(snapshot_id, rel, section, size, hash, content, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                [(_snap_id, rel, section, size, digest, content, created_at)
                 for rel, section, size, digest, content in file_rows],
            )
            snap_id = _snap_id
            db.commit()
        except Exception:
            db.rollback()
            raise
    log.info(f"org context snapshot built id={snap_id} org={org_id} "
             f"dispatch={dispatch_id} files={len(manifest)} bytes={total_bytes}")
    return snap_id


def get_snapshot(snapshot_id: str) -> dict:
    from src.kernel.bulk_read import reader

    with reader("mgmt") as c:
        row = c.execute(
            "SELECT id, org_id, demand_id, dispatch_id, storage_path, files_json, "
            "content_hash, total_bytes, created_at FROM grape_t_org_context_snapshot WHERE id=?",
            (str(snapshot_id or ""),)).fetchone()
    if not row:
        return {}
    try:
        manifest = json.loads(row[5] or "{}")
    except Exception:
        manifest = {}
    return {
        "id": str(row[0] or ""),
        "org_id": str(row[1] or ""),
        "demand_id": int(row[2] or 0),
        "dispatch_id": str(row[3] or ""),
        "storage_path": str(row[4] or ""),
        "manifest": manifest,
        "content_hash": str(row[6] or ""),
        "total_bytes": int(row[7] or 0),
        "created_at": str(row[8] or ""),
    }


def _load_snapshot_file_rows(snapshot_id: str) -> dict[str, str]:
    """读取正文表中该快照的全部正文；无行返回空表。"""
    from src.kernel.bulk_read import reader

    with reader("mgmt") as c:
        rows = c.execute(
            "SELECT rel, content FROM grape_t_org_context_snapshot_file WHERE snapshot_id=?",
            (str(snapshot_id or ""),)).fetchall()
    return {str(rel or ""): str(content or "") for rel, content in rows}


def _resolve_one(rel: str, meta: dict, db_content: str | None, base: str,
                 snapshot_id: str = "") -> tuple[str | None, str]:
    """解析一条正文：DB 权威 → 本地兜底 → 哈希校验，返回 ``(content, reason)``。

    批量端点与单文件端点共用本函数，避免两处「DB 优先/本地兜底/哈希校验」的
    顺序与 reason 取值分叉。
    """
    meta = meta or {}
    expected = str(meta.get("hash") or "")
    content = db_content
    reason = ""
    if content is not None and expected and _sha(content) != expected:
        content = None
        reason = "hash_mismatch"
    if content is None:
        storage = str(meta.get("storage") or "")
        path = os.path.join(base, storage) if storage else ""
        if path:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    content = f.read()
            except FileNotFoundError:
                content = None
                reason = reason or "storage_missing"
            except Exception as e:  # noqa: BLE001 - 单文件读取失败不阻断其它条目
                content = None
                reason = reason or "read_error"
                log.warning(f"org snapshot read failed id={snapshot_id} rel={rel}: {e}")
        else:
            reason = reason or "storage_missing"
        if content is not None and expected and _sha(content) != expected:
            content = None
            reason = "hash_mismatch"
    return content, ("" if content is not None else (reason or "storage_missing"))


def _files_meta_entry(meta: dict, content: str | None,
                      missing_reason: str = "") -> dict:
    """manifest 条目的 files_meta 形状（两个端点共用，字段增减只改这里）。"""
    meta = meta or {}
    if content is None:
        return {
            "section": str(meta.get("section") or ""),
            "size": 0,
            "hash": str(meta.get("hash") or ""),
            "source": "snapshot",
            "missing": True,
            "reason": str(missing_reason or "storage_missing"),
        }
    return {
        "section": str(meta.get("section") or ""),
        "size": len(content.encode("utf-8")),
        "hash": _sha(content),
        "source": "snapshot",
        "missing": False,
        "reason": "",
    }


def load_snapshot_files(snapshot_id: str) -> tuple[dict[str, str], dict[str, dict]]:
    """按 manifest 全量读取快照正文，返回 ``(files, missing)``。

    正文表为权威，未命中回退实例本地文件；均失败或哈希不一致记入 ``missing``
    （``reason=storage_missing|read_error|hash_mismatch``），不再静默跳过已声明条目。
    历史快照无正文行且本地文件已清理时标 ``legacy_snapshot``。
    """
    snap = get_snapshot(snapshot_id)
    if not snap:
        return {}, {}
    db_contents = _load_snapshot_file_rows(snapshot_id)
    base = os.path.join(WORKSPACE_DIR, snap["storage_path"])
    files: dict[str, str] = {}
    missing: dict[str, dict] = {}
    for rel, meta in (snap.get("manifest") or {}).items():
        content, reason = _resolve_one(rel, meta, db_contents.get(rel), base, snapshot_id)
        if content is None:
            if not db_contents and reason == "storage_missing":
                reason = "legacy_snapshot"
            missing[rel] = {"reason": reason or "storage_missing"}
        else:
            files[rel] = content
    return files, missing


def _dispatch_visible_org_ids(dispatch: dict, targets: list[dict]) -> list[str]:
    """批次可见组织集合：dispatch 归属组织 + 各目标仓库（子 Issue）当前所属组织。

    子 Issue 的 ``issue.org_id`` 来自 ``managed_repos.org_id``；仓库跨组织重绑定后，
    子 Issue 正文内嵌的是新的组织，而批次仍记在下派时的组织下。两者都应能读取同一
    批次快照，避免把「跨组织可见」误判为「资源不存在」。
    """
    orgs: list[str] = []
    dispatch_org = str((dispatch or {}).get("org_id") or "")
    if dispatch_org:
        orgs.append(dispatch_org)
    try:
        from src.domains.mgmt.user.org_db import get_repo_org_id
    except Exception:  # noqa: BLE001 - 解析失败仅按 dispatch 组织判定可见性
        get_repo_org_id = None  # type: ignore[assignment]
    for target in targets or []:
        repo_key = str((target or {}).get("repo_key") or "")
        if not repo_key or get_repo_org_id is None:
            continue
        try:
            org_id = str(get_repo_org_id(repo_key) or "")
        except Exception:  # noqa: BLE001 - 单仓解析失败不阻断其它目标
            continue
        if org_id and org_id not in orgs:
            orgs.append(org_id)
    return orgs


def _visible_dispatch(org_id: str, dispatch_id: str) -> tuple[dict, list[dict], "DispatchContextStatus"]:
    """按调用组织判定可见性：不存在 → NOT_FOUND；跨组织不可见 → FORBIDDEN。"""
    from src.domains.mgmt import org_dispatch as od
    from src.kernel.bulk_read import reader

    with reader("mgmt") as c:
        d = od._get_dispatch_row(c, dispatch_id)
        targets = od._get_target_rows(c, dispatch_id) if d else []
    if not d:
        return {}, [], DispatchContextStatus.NOT_FOUND
    if org_id not in _dispatch_visible_org_ids(d, targets):
        return {}, [], DispatchContextStatus.FORBIDDEN
    return d, targets, DispatchContextStatus.OK


def _latest_snapshot_id(snapshot_org: str, dispatch_id: str) -> str:
    from src.kernel.bulk_read import reader

    with reader("mgmt") as c:
        row = c.execute(
            "SELECT id FROM grape_t_org_context_snapshot WHERE org_id=? AND dispatch_id=? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (str(snapshot_org or ""), str(dispatch_id or ""))).fetchone()
    return str(row[0] or "") if row else ""


def _resolve_snapshot(dispatch: dict, targets: list[dict], snapshot_org: str) -> dict:
    """取批次快照；未生成时按当前组织重建。返回快照 dict（不可用时为空）。"""
    dispatch_id = str((dispatch or {}).get("id") or "")
    snapshot_id = _latest_snapshot_id(snapshot_org, dispatch_id)
    if not snapshot_id:
        payload = dict(dispatch)
        payload["targets_requested"] = [
            t.get("repo_key") for t in targets if t.get("repo_key")]
        snapshot_id = build_org_snapshot(snapshot_org, payload)
    return get_snapshot(snapshot_id) if snapshot_id else {}


def _load_dispatch_bundle(request_org_id: str, dispatch: dict, targets: list[dict],
                          *, snapshot_org: str = "") -> dict:
    """按 (快照归属组织, dispatch_id) 读取或重建批次快照，返回 CLI/API 出参。

    ``request_org_id`` 仅用于回显调用组织；``snapshot_org`` 决定快照取数/重建的组织，
    缺省取批次归属组织。
    """
    request_org_id = str(request_org_id or "")
    dispatch_id = str((dispatch or {}).get("id") or "")
    snapshot_org = str(snapshot_org or (dispatch or {}).get("org_id") or "")
    snap = _resolve_snapshot(dispatch, targets, snapshot_org)
    snapshot_id = str((snap or {}).get("id") or "")
    files, missing = load_snapshot_files(snapshot_id) if snapshot_id else ({}, {})
    manifest = (snap or {}).get("manifest") or {}
    files_meta: dict[str, dict] = {}
    for rel, meta in manifest.items():
        reason = str((missing.get(rel) or {}).get("reason") or "")
        files_meta[rel] = _files_meta_entry(meta, files.get(rel), reason)
    # 快照对执行侧是不可变口径；CLI 人工读取时叠加当前 L3 需求文件，
    # 让验收后能看到最新 acceptance，而不是下派瞬间的空文件。
    try:
        from src.domains.mgmt import org_context_repo as repo_mod

        _prefix = f"org-context/demands/{native_issue_number(dispatch.get('org_issue_number'))}/"
        for _rel, _content in (repo_mod._render_files(snapshot_org) or {}).items():
            if str(_rel).startswith(_prefix):
                files[_rel] = _content
                files_meta[_rel] = {
                    "section": str((manifest.get(_rel) or {}).get("section") or "l3"),
                    "size": len(_content.encode("utf-8")),
                    "hash": _sha(_content),
                    "source": "demand_overlay",
                    "missing": False,
                    "reason": "",
                }
    except Exception as _e:  # noqa: BLE001 - 叠加失败时保留快照原文
        log.warning(f"overlay current demand files failed dispatch={dispatch_id}: {_e}")
    warnings = [
        f"{_rel} 未取到正文（{_meta.get('reason')}）"
        for _rel, _meta in files_meta.items() if _meta.get("missing")
    ]
    _rules = files_meta.get("org-context/rules.md") or {}
    degraded = bool(_rules.get("missing"))
    if not snap:
        warnings.append("组织上下文快照不可用（未生成或组织无上下文）")
        degraded = True
    return {
        "org_id": request_org_id,
        "dispatch_org_id": str(dispatch.get("org_id") or ""),
        "snapshot_org_id": snapshot_org,
        "dispatch_id": dispatch_id,
        "org_issue_number": native_issue_number(dispatch.get("org_issue_number")),
        "status": dispatch.get("status") or "",
        "title": (dispatch.get("plan_json") and _json_title(dispatch.get("plan_json"))) or "",
        "snapshot": snap,
        "files": files,
        "files_meta": files_meta,
        "warnings": warnings,
        "degraded": degraded,
        "targets": [
            {
                "repo_key": t.get("repo_key") or "",
                "child_issue_number": native_issue_number(t.get("child_issue_number")),
                "status": t.get("status") or "",
                "pr_number": int(t.get("pr_number") or 0),
                "error": t.get("error") or "",
            }
            for t in targets
        ],
    }


def dispatch_context_read(org_id: str,
                          dispatch_id: str) -> tuple[dict, DispatchContextStatus]:
    """HTTP 语义化读取入口：返回 (bundle, status)。

    - NOT_FOUND：dispatch 不存在（资源不存在）；
    - FORBIDDEN：dispatch 存在，但调用组织既非批次归属组织、也非任一目标仓库所属组织
      （跨组织不可见），不再混报 ``Organization not found``；
    - SNAPSHOT_MISSING：可见但快照未能生成（manifest 为空/组织无上下文），不再用空 files 掩盖；
    - OK：可见，返回批次 + 快照 manifest + 快照正文 + files_meta/warnings/degraded。
    """
    org_id = str(org_id or "")
    dispatch_id = str(dispatch_id or "")
    d, targets, status = _visible_dispatch(org_id, dispatch_id)
    if status != DispatchContextStatus.OK:
        return {}, status
    bundle = _load_dispatch_bundle(org_id, d, targets)
    # 批次归属组织已不可渲染（组织迁移/删除）时，回退到当前可见的请求组织重建快照，
    # 保证子 Issue 内嵌 org_id 仍能取到非空上下文。
    if not (bundle.get("files") or {}):
        dispatch_org = str(d.get("org_id") or "")
        if org_id and org_id != dispatch_org:
            fallback = _load_dispatch_bundle(org_id, d, targets, snapshot_org=org_id)
            if fallback.get("files") or {}:
                bundle = fallback
    if not (bundle.get("snapshot") or {}):
        return bundle, DispatchContextStatus.SNAPSHOT_MISSING
    return bundle, DispatchContextStatus.OK


def _one_snapshot_file(snap: dict, rel: str) -> tuple[str | None, str]:
    """按 (snapshot_id, rel) 直取一条正文，DB 优先、本地兜底，返回 ``(content, reason)``。"""
    from src.kernel.bulk_read import reader

    meta = (snap.get("manifest") or {}).get(rel) or {}
    with reader("mgmt") as c:
        row = c.execute(
            "SELECT content FROM grape_t_org_context_snapshot_file "
            "WHERE snapshot_id=? AND rel=?",
            (str(snap.get("id") or ""), rel)).fetchone()
    content = None if row is None else str(row[0] if row[0] is not None else "")
    base = os.path.join(WORKSPACE_DIR, str(snap.get("storage_path") or ""))
    return _resolve_one(rel, meta, content, base, str(snap.get("id") or ""))


def dispatch_context_file_read(org_id: str, dispatch_id: str,
                               rel: str) -> tuple[dict, DispatchContextStatus]:
    """按 manifest 相对路径读取单条正文（不装配整份批次）。

    返回 ``{path, ...files_meta, content}``；路径不在 manifest 内 → NOT_FOUND；
    已声明但正文不可读时返回 ``missing=true`` + ``reason``，内容为空串。
    """
    org_id = str(org_id or "")
    dispatch_id = str(dispatch_id or "")
    rel = str(rel or "").strip().lstrip("/")
    d, targets, status = _visible_dispatch(org_id, dispatch_id)
    if status != DispatchContextStatus.OK:
        return {}, status
    snapshot_org = str(d.get("org_id") or "")
    snap = _resolve_snapshot(d, targets, snapshot_org)
    if not snap and org_id and org_id != snapshot_org:
        # 与 context 端点同口径：批次归属组织不可渲染时按请求组织重建。
        snap = _resolve_snapshot(d, targets, org_id)
        snapshot_org = org_id
    if not snap:
        return {}, DispatchContextStatus.SNAPSHOT_MISSING
    meta = (snap.get("manifest") or {}).get(rel)
    if not meta:
        return {}, DispatchContextStatus.NOT_FOUND
    content, reason = _one_snapshot_file(snap, rel)
    entry = _files_meta_entry(meta, content, reason)
    entry["path"] = rel
    entry["content"] = content or ""
    return entry, DispatchContextStatus.OK


def build_dispatch_context_bundle(org_id: str, dispatch_id: str) -> dict:
    """CLI/API 读取入口：返回批次 + 快照 manifest + 快照正文。

    与 HTTP 端点同口径：只有不可见/不存在返回 {}；快照缺失由 degraded/warnings
    表达，批次仍可读，否则同一份数据在 CLI 侧会变成「批次不存在」。
    """
    bundle, status = dispatch_context_read(org_id, dispatch_id)
    if status in (DispatchContextStatus.NOT_FOUND, DispatchContextStatus.FORBIDDEN):
        return {}
    return bundle


def _json_title(raw: str) -> str:
    try:
        return str((json.loads(raw or "{}") or {}).get("title") or "")
    except Exception:
        return ""
