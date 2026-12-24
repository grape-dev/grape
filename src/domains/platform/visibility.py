from __future__ import annotations

from src.kernel.config import log


def platform_enabled(provider: str) -> bool:
    p = str(provider or "").strip()
    if not p:
        return False
    try:
        from sqlalchemy.orm import Session

        from src.domains.platform.importer import is_table_backed
        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

        if not is_table_backed():
            return True
        with Session(get_engine()) as s:
            row = RepoPlatformRepo.get(s, p)
        if row is None:
            return True
        return bool(getattr(row, "enabled", 1))
    except Exception as e:
        log.warning(f"platform_enabled({p}) 读取失败，按可见处理（fail-open）: {e}")
        return True


def is_platform_visible(provider: str) -> bool:
    return platform_enabled(provider)
