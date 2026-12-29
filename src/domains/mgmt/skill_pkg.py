"""技能包（zip）清单解析——技能上传/复制共用一份实现（QA CS1-14）。

为什么要单一实现：`skill_files` 清单里的路径必须**相对技能根**（去掉公共顶层目录），
否则同一技能在「上传/更新」与「复制/同步」两条链上会写出不同口径的路径，后续
修一处漏一处。任何调用方都不应再自己解析 zip。
"""
from __future__ import annotations

import io
import zipfile


def list_zip_entries(zip_bytes: bytes) -> list[tuple[str, int]]:
    """返回 zip 内 (相对技能根路径, 字节数) 清单；坏包/空包返回空清单（不抛错）。

    口径：
    - 目录项跳过；
    - 所有文件共享同一个顶层目录时去掉该前缀（`my-skill/SKILL.md` → `SKILL.md`）；
    - 反斜杠统一成 `/`，去掉前导 `/`。
    """
    if not zip_bytes:
        return []
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
    except Exception as exc:  # noqa: BLE001 - 坏包按空清单处理，但不能静默（CS3-02）
        try:
            from src.kernel.config import log
            log.warning(f"skill_pkg: zip listing failed ({len(zip_bytes)} bytes): {exc}")
        except Exception:  # noqa: BLE001 - 日志不可用时不掩盖原始结果
            pass
        return []
    names = [i.filename.replace("\\", "/") for i in infos]
    prefix = ""
    if names and all("/" in n for n in names):
        head = names[0].split("/", 1)[0]
        if head and all(n.split("/", 1)[0] == head for n in names):
            prefix = head + "/"
    out: list[tuple[str, int]] = []
    for info, name in zip(infos, names):
        rel = name[len(prefix):] if prefix and name.startswith(prefix) else name
        rel = rel.lstrip("/")
        if not rel:
            continue
        out.append((rel, int(info.file_size or 0)))
    return out