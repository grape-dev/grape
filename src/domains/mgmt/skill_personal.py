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
import zipfile

from src.kernel.config import log

VERSION_INITIAL = "1.0.0"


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
    """zip 内的 (相对路径, 字节数) 清单；坏包返回空清单（不阻断复制）。"""
    out: list[tuple[str, int]] = []
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                name = info.filename.replace("\\", "/").lstrip("./")
                if name:
                    out.append((name, int(info.file_size or 0)))
    except Exception as exc:  # noqa: BLE001 - 清单失败不影响包本体复制
        log.warning(f"skill_personal: zip entry listing failed: {exc}")
    return out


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


def _ensure_skill_in_scope(skill_id: int, target_scope: str, target_owner: str,
                           user: dict) -> dict:
    from src.domains.mgmt.user.db import (
        get_skill_by_id, get_skill_object_key, upsert_skill_obs)
    from src.domains.runtime.public import (
        get_skill_storage, skill_key, zip_cache_put, mem_cache_invalidate, read_one_any,
        exec_any)
    from src.kernel.id_gen import uuid7_str
    from datetime import datetime

    row = get_skill_by_id(int(skill_id)) or {}
    skill_name = str(row.get("skill_name") or "").strip()
    if not skill_name:
        return {"skill_id": 0, "skill_name": "", "scope": target_scope, "copied": False,
                "reason": "missing_skill"}

    owner = target_owner or ""
    if not owner:
        return {"skill_id": 0, "skill_name": skill_name, "scope": target_scope,
                "copied": False, "reason": "no_owner"}
    if target_scope == "user":
        existing = find_personal_skill(skill_name, user)
    else:
        _row = read_one_any("skill_id_repo_owner", (skill_name, owner))
        existing = int(_row[0]) if _row and _row[0] else 0
    if existing:
        return {"skill_id": existing, "skill_name": skill_name, "scope": target_scope,
                "copied": False, "reason": "exists"}

    storage = get_skill_storage()
    if storage is None:
        return {"skill_id": 0, "skill_name": skill_name, "scope": target_scope,
                "copied": False, "reason": "storage_disabled"}
    src_key = get_skill_object_key(int(skill_id))
    payload = b""
    if src_key:
        try:
            payload = storage.read_bytes(src_key) or b""
        except Exception as exc:  # noqa: BLE001 - 读取失败按不可用处理
            log.warning(f"skill_personal: read source package failed id={skill_id}: {exc}")
            payload = b""
    if not payload:
        # 官方技能没有对象键（由场景同步落到本地 .grape/skills）——从本地快照打包
        payload = _zip_from_local_skill_dir(row)
    if not payload:
        return {"skill_id": 0, "skill_name": skill_name, "scope": target_scope,
                "copied": False, "reason": "source_object_missing"}

    content_hash = hashlib.sha256(payload).hexdigest()
    # 个人技能的对象键 scope 段是 custom（owner 段放用户 id），不是 "user"
    # 个人档对象键 scope 段是 custom；仓库档是 repo
    dst_key = (skill_key("custom", owner, skill_name) if target_scope == "user"
               else skill_key("repo", owner, skill_name))
    storage.save_bytes(dst_key, payload)
    display_row = read_one_any("skill_display_name_by_id", (int(skill_id),))
    display_name = (display_row or [None])[0]
    try:
        new_id = upsert_skill_obs(
            target_scope, owner, skill_name, row.get("agent_type") or "",
            row.get("description") or "", dst_key, str(user.get("id") or ""), 0,
            content_hash, display_name=display_name)
    except Exception as exc:  # noqa: BLE001 - 写入失败回滚新对象
        try:
            storage.delete_object(dst_key)
        except Exception:  # noqa: BLE001 - 回滚失败不掩盖原始错误
            pass
        log.warning(f"skill_personal: upsert failed id={skill_id}: {exc}")
        return {"skill_id": 0, "skill_name": skill_name, "scope": target_scope,
                "copied": False, "reason": "upsert_failed"}
    if not new_id:
        try:
            storage.delete_object(dst_key)
        except Exception:  # noqa: BLE001
            pass
        return {"skill_id": 0, "skill_name": skill_name, "scope": target_scope,
                "copied": False, "reason": "conflict"}

    try:
        exec_any("skill_version_insert", (
            uuid7_str(), int(new_id), VERSION_INITIAL, "从仓库技能复制到个人技能" if target_scope == "user" else "从个人技能复制到仓库技能",
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            str(user.get("username") or user.get("id") or "")[:120]))
        entries = _zip_entries(payload)
        if entries:
            for path, size in entries:
                exec_any("skill_file_insert", (uuid7_str(), int(new_id), path, int(size)))
    except Exception as exc:  # noqa: BLE001 - 附加元数据失败不阻断主流程
        log.warning(f"skill_personal: metadata write failed id={new_id}: {exc}")
    zip_cache_put(dst_key, payload, content_hash, int(new_id))
    mem_cache_invalidate(dst_key)

    try:
        from src.domains.mgmt.auth import audit as _audit
        # 归属口径：user_id/operator_id 必须是真实用户 id；repo 档的 owner 是 repo_key，
        # 直接写会把仓库 key 记成操作人（QA C3）。user 缺失时才退回 owner。
        _actor = str((user or {}).get("id") or owner) if isinstance(user, dict) else str(owner)
        _audit.log_audit("skill_copied_to_personal" if target_scope == "user"
                             else "skill_copied_to_repo", user_id=_actor, operator_id=_actor,
                         detail={"source_skill_id": int(skill_id),
                                 "target_skill_id": int(new_id),
                                 "skill_name": skill_name})
    except Exception:  # noqa: BLE001 - 审计失败不回滚
        pass
    log.info(f"skill_personal: copied skill {skill_name} ({skill_id} -> {new_id}) owner={owner}")
    return {"skill_id": int(new_id), "skill_name": skill_name, "scope": target_scope,
            "copied": True, "reason": ""}