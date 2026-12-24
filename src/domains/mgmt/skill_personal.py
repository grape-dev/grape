"""把技能包复制成当前用户的个人技能（个人 Loop 仓库的技能移交）。

需求口径（Loop → 个人 Loop 仓库）：

- Loop 里引用的是 **grape 技能市场（official）** 技能时，保持引用，**不**复制进个人技能仓库；
- 引用的是仓库/个人档技能时，个人技能仓库里要有同名可用技能——已存在则跳过（幂等，
  不重复添加），不存在才复制一份；
- 复制而非移动：源技能不受影响，仓库场景仍按原技能运行。

复制实现与 ``routes/skills.py::copy_skill_to_repo`` 同源（对象字节复制 + 归属行 +
版本行 + 文件清单），方向相反：目标 scope=``user``，owner=用户 id。
"""
from __future__ import annotations

import hashlib
import io
import threading
import zipfile
from contextlib import contextmanager

from src.kernel.config import log

VERSION_INITIAL = "1.0.0"

#: 目标对象键 → 锁（QA CS7-10）：同名复制必须串行，否则并发写同一对象键、失败回滚
#: 会删掉另一请求刚落的包，upsert 命中既有行还会写出重复版本行/文件清单。
_LOCKS: "dict[str, threading.Lock]" = {}
_LOCKS_GUARD = threading.Lock()


@contextmanager
def _copy_lock(dst_key: str):
    """按目标对象键加串行锁（进程内；跨进程由同名唯一约束兜底）。"""
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(dst_key, threading.Lock())
    with lock:
        yield


def personal_owner(user: dict) -> str:
    """个人技能 owner：个人档技能按用户 id 归属（含 oauth 的 UUID 形态）。"""
    user = user or {}
    return str(user.get("id") or user.get("username") or "")


def find_personal_skill(skill_name: str, user: dict) -> int:
    """当前用户个人仓库里的同名技能 id（没有则 0）。"""
    if not skill_name:
        return 0
    from src.domains.runtime.public import read_one_any

    row = read_one_any("skill_id_user_owner", (skill_name, personal_owner(user)))
    return int(row[0]) if row and row[0] else 0


def _zip_entries(zip_bytes: bytes) -> list[tuple[str, int]]:
    """zip 内的 (相对技能根路径, 字节数) 清单；坏包返回空清单（不阻断复制）。

    QA CS1-14：与技能上传/更新共用 `skill_pkg.list_zip_entries`，避免两处去前缀口径漂移。
    """
    from src.domains.mgmt.skill_pkg import list_zip_entries
    return list_zip_entries(zip_bytes)


def ensure_personal_skill(skill_id: int, user: dict) -> dict:
    """把技能复制成当前用户的个人技能（幂等）。

    返回 ``{skill_id, skill_name, scope, copied, reason}``：
    - 同名个人技能已存在 → ``copied=False``、``reason="exists"``，直接复用；
    - 源包缺失/OBS 未启用 → ``skill_id=0``、``reason`` 说明原因（调用方决定是否继续）。
    """
    return _ensure_skill_in_scope(skill_id, "user", personal_owner(user), user)


def ensure_repo_skill(skill_id: int, repo_key: str, user: dict) -> dict:
    """把技能复制成仓库级技能（幂等）。

    Loop 应用时把引用的个人技能同步成仓库技能，让应用后的仓库 Loop 不出现
    skill_pending；同名仓库技能已存在则直接复用（copied=False）。
    """
    return _ensure_skill_in_scope(skill_id, "repo", str(repo_key or ""), user)


def _zip_from_local_skill_dir(row: dict) -> bytes:
    """从仓库本地官方技能快照（``.grape/skills``）打一个技能包 zip。

    官方技能由 scene-sync 直接落到 ``SKILLS_DIR``，没有对象存储键——把技能落成仓库
    技能时必须能读到这里，否则「市场技能随复制冻结」的语义无法成立。
    返回 b"" 表示本地快照没有这个技能目录。
    """
    import os
    from src.kernel.config import SKILLS_DIR

    name = str(row.get("skill_name") or "").strip()
    path = str(row.get("skill_path") or "").strip().strip("/")
    cands = []
    if path:
        cands.append(os.path.join(SKILLS_DIR, *path.split("/")))
    if name:
        cands.append(os.path.join(SKILLS_DIR, name))
    root = next((c for c in cands if os.path.isfile(os.path.join(c, "SKILL.md"))), "")
    if not root and name:
        for dirpath, _dirs, files in os.walk(SKILLS_DIR):
            if os.path.basename(dirpath) == name and "SKILL.md" in files:
                root = dirpath
                break
    if not root:
        return b""
    buf = io.BytesIO()
    try:
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for dirpath, _dirs, files in os.walk(root):
                for f in sorted(files):
                    full = os.path.join(dirpath, f)
                    arc = os.path.relpath(full, root).replace("\\", "/")
                    zf.write(full, arc)
    except Exception as exc:  # noqa: BLE001 - 打包失败按缺失处理
        log.warning(f"skill_personal: zip local skill dir failed {root}: {exc}")
        return b""
    return buf.getvalue()


def _target_skill_id(skill_name: str, target_scope: str, target_owner: str, user: dict) -> int:
    """目标 scope 里是否已有同名技能；有则返回其 id（幂等复用），无则 0。"""
    from src.domains.runtime.public import read_one_any

    if target_scope == "user":
        return find_personal_skill(skill_name, user)
    _row = read_one_any("skill_id_repo_owner", (skill_name, target_owner))
    return int(_row[0]) if _row and _row[0] else 0


def _source_meta(skill_id: int, row: dict) -> dict:
    """源技能的分类/展示名等元信息。

    ``get_skill_by_id`` 返回的字典没有 ``category_id``（只有 skill_meta_row 有），
    直接取会恒为 0、复制后丢分类（QA 回归项 1），因此这里按需补取。
    """
    from src.domains.runtime.public import read_one_any

    meta = {"category_id": 0, "display_name": None}
    row = row or {}
    if row.get("category_id"):
        meta["category_id"] = int(row["category_id"])
    if row.get("display_name"):
        meta["display_name"] = row["display_name"]
    if not meta["category_id"] or not meta["display_name"]:
        r = read_one_any("skill_meta_row", (int(skill_id),))  # (name, scope, owner, agent, cat, l1, l2, tags)
        if r:
            meta["category_id"] = meta["category_id"] or int(r[4] or 0)
        d = read_one_any("skill_display_name_by_id", (int(skill_id),))
        meta["display_name"] = meta["display_name"] or ((d or [None])[0])
    return meta


def _read_source_payload(skill_id: int, row: dict, storage, *, allow_snapshot: bool) -> bytes:
    """取源技能包字节。

    ``allow_snapshot`` 只对**官方**技能为真：官方技能由场景同步直接落到
    ``.grape/skills``、没有对象键，必须能从本地快照打包。仓库/个人档技能没有对象键
    就是「源包缺失」，不能用同名本地快照顶替——否则会静默换成另一份内容
    （上一版 copy-to-repo 直接 409）。
    """
    from src.domains.mgmt.user.db import get_skill_object_key

    src_key = get_skill_object_key(int(skill_id))
    payload = b""
    if src_key:
        try:
            payload = storage.read_bytes(src_key) or b""
        except Exception as exc:  # noqa: BLE001 - 读取失败按不可用处理
            log.warning(f"skill_personal: read source package failed id={skill_id}: {exc}")
            payload = b""
    if not payload and allow_snapshot:
        payload = _zip_from_local_skill_dir(row)
    return payload


def _dst_key_for(target_scope: str, target_owner: str, skill_name: str) -> str:
    """目标对象键：个人技能 scope 段是 custom（owner 段放用户 id），仓库档是 repo。

    键带 8 位随机段（``rand8``）：同名复制的归属行由唯一约束判重，对象本身用独立键，
    这样任何一次失败回滚删的都是**本请求自己写的对象**，不会误删别的进程刚落的包
    （QA CS7-10 跨进程部分）。读取方一律按 DB 行里的对象键取包，键不需可预测。
    """
    import secrets

    from src.domains.runtime.public import skill_key

    rand8 = secrets.token_hex(4)
    return (skill_key("custom", target_owner, skill_name, rand8=rand8) if target_scope == "user"
            else skill_key("repo", target_owner, skill_name, rand8=rand8))


def _write_package(skill_id: int, row: dict, skill_name: str, payload: bytes, dst_key: str,
                   target_scope: str, target_owner: str, user: dict,
                   storage) -> "tuple[int, str]":
    """写目标对象并落归属行，返回 ``(new_id, reason)``；失败时 new_id=0。

    调用方必须已持有同名目标的 ``_copy_lock``：对象键含随机段，回滚只会删本请求写的那一份。
    """
    from src.domains.mgmt.user.db import upsert_skill_obs

    content_hash = hashlib.sha256(payload).hexdigest()
    storage.save_bytes(dst_key, payload)
    meta = _source_meta(int(skill_id), row)
    try:
        new_id = upsert_skill_obs(
            target_scope, target_owner, skill_name, row.get("agent_type") or "",
            row.get("description") or "", dst_key, str(user.get("id") or ""),
            int(meta["category_id"] or 0), content_hash, display_name=meta["display_name"])
    except Exception as exc:  # noqa: BLE001 - 写入失败回滚新对象
        _rollback_object(storage, dst_key)
        log.warning(f"skill_personal: upsert failed id={skill_id}: {exc}")
        return 0, "upsert_failed"
    if not new_id:
        _rollback_object(storage, dst_key)
        return 0, "conflict"
    return int(new_id), ""


def _rollback_object(storage, dst_key: str) -> None:
    """写入失败时删掉刚落的对象，避免留下孤儿包。"""
    try:
        storage.delete_object(dst_key)
    except Exception:  # noqa: BLE001 - 回滚失败不掩盖原始错误
        pass


def _write_skill_detail(new_id: int, payload: bytes, target_scope: str, user: dict) -> None:
    """补版本行与文件清单；附加元数据失败不影响包本体（只告警）。"""
    from src.domains.runtime.public import exec_any
    from src.kernel.id_gen import uuid7_str
    from datetime import datetime

    try:
        exec_any("skill_version_insert", (
            uuid7_str(), int(new_id), VERSION_INITIAL,
            "从仓库技能复制到个人技能" if target_scope == "user" else "从个人技能复制到仓库技能",
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            str(user.get("username") or user.get("id") or "")[:120]))
        for path, size in _zip_entries(payload):
            exec_any("skill_file_insert", (uuid7_str(), int(new_id), path, int(size)))
    except Exception as exc:  # noqa: BLE001 - 附加元数据失败不阻断主流程
        log.warning(f"skill_personal: metadata write failed id={new_id}: {exc}")


def _announce_copy(skill_id: int, new_id: int, skill_name: str, payload: bytes,
                   dst_key: str, target_scope: str, target_owner: str, user: dict) -> None:
    """刷缓存并写审计（归属用真实用户 id：repo 档 owner 是 repo_key，不能当操作人）。"""
    from src.domains.runtime.public import zip_cache_put, mem_cache_invalidate

    zip_cache_put(dst_key, payload, hashlib.sha256(payload).hexdigest(), int(new_id))
    mem_cache_invalidate(dst_key)
    try:
        from src.domains.mgmt.auth import audit as _audit
        _actor = str((user or {}).get("id") or target_owner) if isinstance(user, dict) else str(target_owner)
        _audit.log_audit("skill_copied_to_personal" if target_scope == "user"
                         else "skill_copied_to_repo", user_id=_actor, operator_id=_actor,
                         detail={"source_skill_id": int(skill_id),
                                 "target_skill_id": int(new_id),
                                 "skill_name": skill_name})
    except Exception as exc:  # noqa: BLE001 - 审计失败不回滚，但不能静默（复制审计缺失不可观测）
        log.warning(f"skill_personal: audit failed for copy {skill_id} -> {new_id}: {exc}")
    log.info(f"skill_personal: copied skill {skill_name} ({skill_id} -> {new_id}) owner={target_owner}")


def _ensure_skill_in_scope(skill_id: int, target_scope: str, target_owner: str,
                           user: dict) -> dict:
    """把技能复制到目标 scope（幂等）。编排读源 → 写包 → 补元数据 → 缓存/审计。"""
    from src.domains.mgmt.user.db import get_skill_by_id
    from src.domains.runtime.public import get_skill_storage

    def _fail(skill_name: str, reason: str) -> dict:
        return {"skill_id": 0, "skill_name": skill_name, "scope": target_scope,
                "copied": False, "reason": reason}

    row = get_skill_by_id(int(skill_id)) or {}
    skill_name = str(row.get("skill_name") or "").strip()
    if not skill_name:
        return _fail("", "missing_skill")
    if not target_owner:
        return _fail(skill_name, "no_owner")
    # 锁键用 (scope, owner, name)：不依赖对象键格式校验，语义就是「同名目标」
    lock_key = f"{target_scope}|{target_owner}|{skill_name}"
    # 查重与写入在同一把锁内完成：并发同名复制按顺序执行，第二个请求直接命中 exists
    with _copy_lock(lock_key):
        existing = _target_skill_id(skill_name, target_scope, target_owner, user)
        if existing:
            return {"skill_id": existing, "skill_name": skill_name, "scope": target_scope,
                    "copied": False, "reason": "exists"}
        dst_key = _dst_key_for(target_scope, target_owner, skill_name)
        storage = get_skill_storage()
        if storage is None:
            return _fail(skill_name, "storage_disabled")
        # 只有官方技能允许回落本地快照（官方包由场景同步写到 .grape/skills，没有对象键）
        allow_snapshot = str(row.get("scope") or "") == "official"
        payload = _read_source_payload(int(skill_id), row, storage, allow_snapshot=allow_snapshot)
        if not payload:
            return _fail(skill_name, "source_object_missing")
        new_id, reason = _write_package(
            int(skill_id), row, skill_name, payload, dst_key,
            target_scope, target_owner, user, storage)
        if not new_id:
            return _fail(skill_name, reason)
        _write_skill_detail(new_id, payload, target_scope, user)
        _announce_copy(int(skill_id), new_id, skill_name, payload, dst_key,
                       target_scope, target_owner, user)
    return {"skill_id": new_id, "skill_name": skill_name, "scope": target_scope,
            "copied": True, "reason": ""}