import threading as _threading

db_lock = _threading.RLock()
_conn = None
_conn_lock = _threading.RLock()


def _get():
    global _conn
    if _conn is None:
        with _conn_lock:
            if _conn is None:
                from src.domains.runtime.im.engine_wiring import _connect, default_db_path
                _conn = _connect(default_db_path())
    return _conn


class _DBProxy:

    def __getattr__(self, name):
        return getattr(_get(), name)

    def __repr__(self) -> str:
        return f"<im_db proxy -> {_get()!r}>"


db = _DBProxy()
