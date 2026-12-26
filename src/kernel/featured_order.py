import os
import threading
import logging

log = logging.getLogger(__name__)

_lock = threading.Lock()
_conn = None


def _admin_db_config() -> dict:
    import json as _json
    _cfg_host = "127.0.0.1"
    _cfg_port = 3306
    _cfg_user = "root"
    _cfg_password = ""
    try:
        _cfg_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "configs", "db-backend.json")
        with open(_cfg_path, encoding="utf-8") as f:
            _db_cfg = _json.load(f)
            _mysql = _db_cfg.get("mysql", {})
            _cfg_host = _mysql.get("host", _cfg_host)
            _cfg_port = _mysql.get("port", _cfg_port)
            _cfg_user = _mysql.get("user", _cfg_user)
            _cfg_password = _mysql.get("password", _cfg_password)
    except Exception:
        pass
    host = os.environ.get("ADMIN_DB_HOST", os.environ.get("DEVOPS_DB_HOST", _cfg_host))
    port = int(os.environ.get("ADMIN_DB_PORT", os.environ.get("DEVOPS_DB_PORT", str(_cfg_port))))
    user = os.environ.get("ADMIN_DB_USER", os.environ.get("DEVOPS_DB_USER", _cfg_user))
    password = os.environ.get("ADMIN_DB_PASSWORD", os.environ.get("DEVOPS_DB_PASSWORD", _cfg_password))
    database = os.environ.get("ADMIN_DB_NAME", "grape_admin_db")
    return {
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "database": database,
        "charset": "utf8mb4",
        "connect_timeout": 5,
    }


def _get_conn():
    global _conn
    from src.kernel.mysql_compat import _require_pymysql

    pymysql = _require_pymysql()
    if _conn is None:
        _conn = pymysql.connect(autocommit=True, **_admin_db_config())
    try:
        _conn.ping(reconnect=True)
    except Exception:
        try:
            _conn = pymysql.connect(autocommit=True, **_admin_db_config())
        except Exception:
            _conn = None
            raise
    return _conn


def get_featured_order(featured_type: str) -> list[int]:
    try:
        with _lock:
            conn = _get_conn()
            cur = conn.cursor()
            cur.execute(
                "SELECT item_id FROM admin_featured_config WHERE type = %s ORDER BY sort_order ASC",
                (featured_type,),
            )
            return [int(r[0]) for r in cur.fetchall()]
    except Exception as e:
        log.debug("读取精选排序失败 type=%s: %s", featured_type, e)
        return []
