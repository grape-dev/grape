from __future__ import annotations

from functools import singledispatch
import os
import sqlite3
import threading
import time
from typing import Any, Callable, Optional

from src.kernel.config import log

_STALE_MARKERS = (
    "disk i/o error",
    "database disk image is malformed",
    "unable to open database file",
    "file is not a database",
    "cannot operate on a closed database",
)


def _stale_guarded(run: Callable[[], Any], rebuild: Callable[[BaseException], Any]) -> Any:
    try:
        result = run()
    except (sqlite3.OperationalError, sqlite3.DatabaseError) as e:
        if not is_stale_error(e):
            raise
        return rebuild(e)
    return result

DEFAULT_CHECK_TTL = 5.0


def is_stale_error(exc: BaseException) -> bool:
    if not isinstance(exc, (sqlite3.OperationalError, sqlite3.DatabaseError)):
        return False
    msg = str(exc).lower()
    return any(m in msg for m in _STALE_MARKERS)


@singledispatch
def is_sqlite_conn(conn: Any) -> bool:
    return isinstance(conn, (sqlite3.Connection, SelfHealingSQLiteDB))


_READ_SQL_PREFIXES = ("SELECT", "PRAGMA", "EXPLAIN")


def is_read_sql(sql: Any) -> bool:
    try:
        text = str(sql).strip()
    except Exception:
        return False
    while True:
        if text.startswith("/*"):
            end = text.find("*/")
            if end < 0:
                return False
            text = text[end + 2:].lstrip()
        elif text.startswith("--") or text.startswith("#"):
            end = text.find("\n")
            if end < 0:
                return False
            text = text[end + 1:].lstrip()
        else:
            break
    first = text.split(None, 1)[0].upper() if text else ""
    return first in _READ_SQL_PREFIXES


def record_wal_files(db_path: str) -> dict:
    snap = {}
    for suffix in ("-wal", "-shm"):
        p = db_path + suffix
        try:
            st = os.stat(p)
            snap[p] = (True, st.st_ino)
        except OSError:
            snap[p] = (False, 0)
    return snap


def _db_label(db_path: str) -> str:
    try:
        return os.path.basename((db_path or "").rstrip("/")) or "unknown"
    except Exception:
        return "unknown"


def _absorb_wal_snapshot(inst) -> None:
    snap = inst.__dict__["_wal_snap"]
    if snap and not any(existed for existed, _ in snap.values()):
        fresh = record_wal_files(inst.__dict__["_db_path"])
        if any(existed for existed, _ in fresh.values()):
            object.__setattr__(inst, "_wal_snap", fresh)


def wal_files_changed(db_path: str, recorded: dict) -> bool:
    if not recorded:
        return False
    for p, (existed, ino) in recorded.items():
        try:
            st = os.stat(p)
        except OSError:
            if existed:
                return True
            continue
        if not existed:
            continue
        if st.st_ino != ino:
            return True
    return False


class _StaleAwareCursor:

    def __init__(self, owner: "SelfHealingSQLiteDB", cur):
        self._owner = owner
        self._cur = cur

    def _swap(self, run: Callable[[], Any], replay: Callable[[Any], Any],
              sql: Any) -> None:
        def _rebuild(e: BaseException):
            return self._owner._rebuild_and_retry(
                replay, retry=is_read_sql(sql), original=e)

        self._cur = _stale_guarded(run, _rebuild)

    def execute(self, sql: str, params=()):
        self._swap(
            lambda: self._owner._inner().execute(sql, params),
            lambda conn: conn.execute(sql, params), sql)
        return self

    def executemany(self, sql: str, seq_of_params):
        self._swap(
            lambda: self._owner._inner().executemany(sql, seq_of_params),
            lambda conn: conn.executemany(sql, seq_of_params), sql)
        return self

    def __iter__(self):
        return iter(self._cur)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__dict__["_cur"], name)


class SelfHealingSQLiteDB:

    def __init__(self, factory: Callable[[], Any], db_path: str = "",
                 check_ttl: float = DEFAULT_CHECK_TTL):
        object.__setattr__(self, "_factory", factory)
        object.__setattr__(self, "_db_path", db_path)
        object.__setattr__(self, "_check_ttl", float(check_ttl))
        object.__setattr__(self, "_lock", threading.RLock())
        object.__setattr__(self, "_inner_conn", None)
        object.__setattr__(self, "_wal_snap", {})
        object.__setattr__(self, "_last_check", 0.0)
        object.__setattr__(self, "_stale_since", 0.0)
        object.__setattr__(self, "_reconnects", 0)
        object.__setattr__(self, "_last_status", "ok")
        self._rebuild(reason="init")

    def health(self) -> dict:
        return {
            "db_status": self.__dict__["_last_status"],
            "wal_valid": not self._check_stale(force=True),
            "last_stale_at": self.__dict__["_stale_since"],
            "reconnects": self.__dict__["_reconnects"],
        }

    def _inner(self) -> Any:
        return self.__dict__["_inner_conn"]

    def _rebuild(self, reason: str) -> Any:
        with self.__dict__["_lock"]:
            old = self.__dict__["_inner_conn"]
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
            conn = self.__dict__["_factory"]()
            object.__setattr__(self, "_inner_conn", conn)
            object.__setattr__(self, "_wal_snap",
                               record_wal_files(self.__dict__["_db_path"]))
            object.__setattr__(self, "_last_check", time.time())
            if reason != "init":
                object.__setattr__(self, "_reconnects",
                                    self.__dict__["_reconnects"] + 1)
                log.info("db file invalid (reason=%s) -> connection rebuilt (reconnects=%d)",
                         reason, self.__dict__["_reconnects"])
                from src.kernel.org_metrics import observe_db_reconnect
                observe_db_reconnect(_db_label(self.__dict__["_db_path"]))
            return conn

    def _rebuild_and_retry(self, op: Callable[[Any], Any], *,
                           retry: bool = True,
                           original: Optional[BaseException] = None,
                           protect_txn: bool = True) -> Any:
        if retry and protect_txn and self._in_transaction():
            retry = False
            if original is None:
                original = sqlite3.OperationalError(
                    "stale connection detected with open transaction; "
                    "transaction lost after reconnect")
        log.warning("event=db_stale_detected reason=wal_shm_replaced_or_missing db=%s",
                    self.__dict__["_db_path"])
        with self.__dict__["_lock"]:
            object.__setattr__(self, "_stale_since", time.time())
            object.__setattr__(self, "_last_status", "stale")
            self._rebuild(reason="stale_error")
        if not retry:
            log.warning("event=db_txn_lost_after_reconnect db=%s（事务随失效连接丢弃，请重试整笔）",
                        self.__dict__["_db_path"])
            raise original if original is not None else sqlite3.OperationalError(
                "stale connection; transaction lost after reconnect")
        try:
            result = op(self.__dict__["_inner_conn"])
        except Exception as e:
            if is_stale_error(e):
                log.warning("event=db_reconnect_failed db=%s err=%s",
                            self.__dict__["_db_path"], e)
            raise
        object.__setattr__(self, "_last_status", "recovered")
        log.info("event=db_reconnect_ok db=%s", self.__dict__["_db_path"])
        from src.kernel.org_metrics import set_db_wal_valid
        set_db_wal_valid(_db_label(self.__dict__["_db_path"]), True)
        return result

    def _in_transaction(self) -> bool:
        try:
            return bool(self._inner().in_transaction)
        except Exception:
            return False

    def _guarded(self, run: Callable[[], Any], replay: Callable[[Any], Any],
                 *, check: bool = True, retry: bool = True,
                 protect_txn: bool = True) -> Any:

        def _rebuild(e: BaseException):
            return self._rebuild_and_retry(replay, retry=retry, original=e,
                                           protect_txn=protect_txn)

        def _run_checked():
            if check:
                self._maybe_check_and_rebuild()
            return run()

        return _stale_guarded(_run_checked, _rebuild)

    def _check_stale(self, force: bool = False) -> bool:
        now = time.time()
        if not force and now - self.__dict__["_last_check"] < self.__dict__["_check_ttl"]:
            return False
        object.__setattr__(self, "_last_check", now)
        changed = wal_files_changed(self.__dict__["_db_path"],
                                    self.__dict__["_wal_snap"])
        if changed:
            if self.__dict__["_last_status"] != "stale":
                object.__setattr__(self, "_stale_since", now)
                object.__setattr__(self, "_last_status", "stale")
                log.warning("event=db_stale_detected reason=wal_inode_mismatch db=%s",
                            self.__dict__["_db_path"])
            from src.kernel.org_metrics import set_db_wal_valid
            set_db_wal_valid(_db_label(self.__dict__["_db_path"]), False)
        else:
            if self.__dict__["_last_status"] == "stale":
                from src.kernel.org_metrics import set_db_wal_valid
                set_db_wal_valid(_db_label(self.__dict__["_db_path"]), True)
        return changed

    def _maybe_check_and_rebuild(self) -> None:
        if self._check_stale():
            self._rebuild_and_retry(
                lambda conn: None,
                retry=not self._in_transaction(),
                original=sqlite3.OperationalError(
                    "stale connection detected with open transaction; "
                    "transaction lost after reconnect"))

    def execute(self, sql: str, params=()):
        cur = self._guarded(
            lambda: self._inner().execute(sql, params),
            lambda conn: conn.execute(sql, params),
            retry=is_read_sql(sql))
        _absorb_wal_snapshot(self)
        return _StaleAwareCursor(self, cur)

    def executemany(self, sql: str, seq_of_params):
        cur = self._guarded(
            lambda: self._inner().executemany(sql, seq_of_params),
            lambda conn: conn.executemany(sql, seq_of_params),
            retry=is_read_sql(sql))
        _absorb_wal_snapshot(self)
        return _StaleAwareCursor(self, cur)

    def executescript(self, sql: str):
        return self._guarded(
            lambda: self._inner().executescript(sql),
            lambda conn: conn.executescript(sql),
            retry=False)

    def cursor(self, *args: Any, **kwargs: Any) -> _StaleAwareCursor:
        self._maybe_check_and_rebuild()
        return _StaleAwareCursor(self, self._inner().cursor(*args, **kwargs))

    def commit(self):
        self._guarded(lambda: self._inner().commit(),
                      lambda conn: conn.commit(), check=False, retry=False)

    def rollback(self):
        self._guarded(lambda: self._inner().rollback(),
                      lambda conn: conn.rollback(), check=False,
                      protect_txn=False)

    def close(self):
        try:
            self._inner().close()
        except Exception:
            pass

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__dict__["_inner_conn"], name)

    def __setattr__(self, name: str, value: Any):
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            setattr(self.__dict__["_inner_conn"], name, value)



_HEALTH_REGISTRY: dict = {"instances": []}
_REGISTRY_LOCK = threading.Lock()


def register(instance: SelfHealingSQLiteDB) -> None:
    with _REGISTRY_LOCK:
        if instance not in _HEALTH_REGISTRY["instances"]:
            _HEALTH_REGISTRY["instances"].append(instance)


def db_health() -> dict:
    with _REGISTRY_LOCK:
        insts = list(_HEALTH_REGISTRY["instances"])
    if not insts:
        return {"db_status": "unknown", "wal_valid": True,
                "last_stale_at": 0.0, "reconnects": 0}
    status = "ok"
    wal_valid = True
    last_stale_at = 0.0
    reconnects = 0
    for inst in insts:
        h = inst.health()
        if h["db_status"] == "stale":
            status = "stale"
            wal_valid = False
        elif status == "ok" and h["db_status"] == "recovered":
            status = "recovered"
        if not h["wal_valid"]:
            wal_valid = False
        last_stale_at = max(last_stale_at, h.get("last_stale_at") or 0.0)
        reconnects += h.get("reconnects") or 0
    return {"db_status": status, "wal_valid": wal_valid,
            "last_stale_at": last_stale_at, "reconnects": reconnects}


def reset_health() -> None:
    with _REGISTRY_LOCK:
        _HEALTH_REGISTRY["instances"] = []


def wrap_with_health_tracking(factory: Callable[[], Any], db_path: str) -> SelfHealingSQLiteDB:
    inst = SelfHealingSQLiteDB(factory, db_path)
    register(inst)
    return inst
