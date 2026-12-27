from __future__ import annotations

import os
import threading

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from src.kernel.config import log


from src.kernel.db_registry import DomainUnavailable as DomainEngineUnavailable


def _mysql_url(user, password, host, port=None, database=None, charset="utf8mb4") -> str:
    from urllib.parse import quote_plus
    return (f"mysql+pymysql://{quote_plus(str(user or ''))}:"
            f"{quote_plus(str(password or ''))}"
            f"@{host}:{port or 3306}/{database or ''}"
            f"?charset={charset or 'utf8mb4'}")


def get_db_url() -> str:
    from src.kernel.mysql_compat import get_db_backend, mysql_config
    if get_db_backend() == "mysql":
        cfg = mysql_config()
        return _mysql_url(cfg.get("user"), cfg.get("password"), cfg.get("host"),
                          cfg.get("port", 3306), cfg.get("database"))
    from src.kernel.session_manager import _db_path
    return f"sqlite:///{_db_path}"


_engine_cache: "dict[tuple, Engine]" = {}
_engine_cache_lock = threading.Lock()

def cache_clear() -> None:
    _engine_cache.clear()


def get_engine() -> Engine:
    import src.kernel.session_manager as _sm
    url = os.environ.get("GRAPE_PERSISTENCE_URL") or get_db_url()
    if url.startswith("sqlite"):
        from sqlalchemy.pool import StaticPool
        key = ("sqlite", id(_sm.db), getattr(_sm, "_db_path", ""))
        with _engine_cache_lock:
            eng = _engine_cache.get(key)
            if eng is None:
                eng = create_engine("sqlite://", creator=lambda: _sm.db,
                                    poolclass=StaticPool, future=True)
                _engine_cache[key] = eng
                log.info("persistence engine ready: sqlite (shared session_manager conn)")
            return eng
    key = ("url", url)
    with _engine_cache_lock:
        eng = _engine_cache.get(key)
        if eng is None:
            eng = create_engine(url, pool_pre_ping=True, future=True)
            _engine_cache[key] = eng
            log.info(f"persistence engine ready: {url.split('@')[0].split('//')[0]}://***")
        return eng


get_engine.cache_clear = cache_clear


def _dsn_to_url(dsn: str) -> str:
    from urllib.parse import urlparse
    scheme = (urlparse(dsn).scheme or "").lower()
    if scheme == "sqlite":
        log.warning("persistence domain engine: 域 DSN 使用 sqlite scheme"
                    "（仅测试通道，生产必须 mysql）：scheme=sqlite")
        return dsn
    from src.kernel import db_registry
    cfg = db_registry.parse_dsn(dsn)
    return _mysql_url(cfg.get("user"), cfg.get("password"), cfg.get("host"),
                      cfg.get("port", 3306), cfg.get("database"),
                      cfg.get("charset") or "utf8mb4")


def get_domain_engine(domain: str) -> Engine:
    from sqlalchemy import create_engine

    from src.kernel import db_registry

    key_domain = (domain or "").lower()
    if not key_domain:
        return get_engine()
    if db_registry.route_of(key_domain) == "local":
        return get_engine()
    url = _dsn_to_url(db_registry.dsn_of(key_domain))
    key = ("domain", key_domain, url)
    with _engine_cache_lock:
        eng = _engine_cache.get(key)
        if eng is None:
            eng = create_engine(url, pool_pre_ping=True, pool_size=2, max_overflow=2, future=True)
            _engine_cache[key] = eng
            log.info(f"persistence domain engine ready: {key_domain} {url.split('@')[0].split('//')[0]}://***")
        return eng
