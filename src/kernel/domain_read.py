from __future__ import annotations

import os
from types import ModuleType


def _lib(domain: str, env_flag: str) -> ModuleType | None:
    try:
        from src.kernel import db_registry

        if not db_registry.uses_own_dsn(domain):
            if os.environ.get(env_flag) == "1":
                import logging

                logging.getLogger(__name__).warning(
                    f"{env_flag}=1 但 {domain} 未配置自有 DSN，读路径仍走本地 SQL")
            return None
        mod = __import__(f"src.domains.{domain}.public", fromlist=["*"])
        avail = getattr(mod, "available", None)
        if callable(avail) and not avail():
            return None
        return mod
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning(f"{domain} lib unavailable: {exc}")
        return None


def mgmt_lib(foreign_only: bool = False) -> ModuleType | None:
    lib = _lib("mgmt", "GRAPE_MGMT_READ_VIA_LIB")
    if lib is not None and foreign_only:
        from src.kernel import db_registry

        if db_registry.current_domain() == "mgmt":
            return None
    return lib


def runtime_lib(foreign_only: bool = False) -> ModuleType | None:
    lib = _lib("runtime", "GRAPE_RUNTIME_READ_VIA_LIB")
    if lib is not None and foreign_only:
        from src.kernel import db_registry

        if db_registry.current_domain() == "runtime":
            return None
    return lib


def insight_lib() -> ModuleType | None:
    return _lib("insight", "GRAPE_INSIGHT_READ_VIA_LIB")

def mgmt_write_lib(foreign_only: bool = True) -> ModuleType | None:
    try:
        from src.kernel import db_registry

        if not db_registry.uses_own_dsn("mgmt"):
            return None
        if foreign_only and db_registry.current_domain() == "mgmt":
            return None
        mod = __import__("src.domains.mgmt.public", fromlist=["*"])
        avail = getattr(mod, "available", None)
        if callable(avail) and not avail():
            return None
        return mod
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning(f"mgmt write lib unavailable: {exc}")
        return None


def owner_lib(domain: str, foreign_only: bool = True) -> ModuleType | None:
    if domain not in ("mgmt", "runtime", "insight"):
        raise ValueError(f"unknown domain: {domain}")
    try:
        from src.kernel import db_registry

        if not db_registry.uses_own_dsn(domain):
            return None
        if foreign_only and db_registry.current_domain() == domain:
            return None
        mod = __import__(f"src.domains.{domain}.public", fromlist=["*"])
        avail = getattr(mod, "available", None)
        if callable(avail) and not avail():
            return None
        return mod
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning(f"{domain} owner lib unavailable: {exc}")
        return None


def switch_on(env_flag: str, domain: str) -> bool:
    if os.environ.get(env_flag) == "1":
        return True
    try:
        from src.kernel import db_registry

        return db_registry.uses_own_dsn(domain)
    except Exception:
        return False
