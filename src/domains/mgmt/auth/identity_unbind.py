
from __future__ import annotations

import abc
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

ACTIVE_STATUS = 1
EXPIRED_STATUS = 4
UNBOUND_STATUS = 0
LIVE_STATUSES: Tuple[int, ...] = (ACTIVE_STATUS, EXPIRED_STATUS)


@dataclass(frozen=True)
class UnbindTarget:

    identity_id: str
    status: int
    external_id: str
    metadata: str

    @property
    def is_expired(self) -> bool:
        return int(self.status or 0) == EXPIRED_STATUS


class KeepOnePredicate:

    def __init__(self, grape_user_id: str):
        self._user_id = str(grape_user_id)

    def sql_and_params(self) -> Tuple[str, List[Any]]:
        sql = (
            "(EXISTS(SELECT 1 FROM grape_accounts WHERE id=?"
            " AND password_hash IS NOT NULL AND password_hash<>'')"
            " OR " + self._remaining_bindings_sql() + " > 1)"
        )
        return sql, [self._user_id, self._user_id]

    def _remaining_bindings_sql(self) -> str:
        return (
            "(SELECT COUNT(*) FROM external_identities"
            " WHERE grape_user_id=? AND status IN (1,4))"
        )


class MySqlKeepOnePredicate(KeepOnePredicate):

    def _remaining_bindings_sql(self) -> str:
        return (
            "(SELECT COUNT(*) FROM (SELECT id FROM external_identities"
            " WHERE grape_user_id=? AND status IN (1,4)) _remain)"
        )


class AtomicUnbindStatement(abc.ABC):

    def __init__(self, target: UnbindTarget, grape_user_id: str, *,
                 now: str, keep_one: bool = True,
                 new_external_id: str = "", new_metadata: str = ""):
        self.target = target
        self._user_id = str(grape_user_id)
        self._now = now
        self._keep_one = bool(keep_one)
        self._new_external_id = new_external_id or target.external_id
        self._new_metadata = new_metadata or target.metadata or "{}"

    @abc.abstractmethod
    def keep_one_predicate(self) -> KeepOnePredicate:
        pass

    def release_key_clause(self) -> str:
        return "external_id=CASE WHEN status=4 THEN ? ELSE external_id END"

    def build(self) -> Tuple[str, List[Any]]:
        sql = (
            "UPDATE external_identities SET access_token='', "
            "refresh_token='', token_expires_at='', updated_at=?, "
            + self.release_key_clause() + ", "
            "metadata=CASE WHEN status=4 THEN ? ELSE metadata END, "
            "status=0 "
            "WHERE id=? AND (status=1 OR status=4)"
        )
        params: List[Any] = [self._now, self._new_external_id,
                             self._new_metadata, str(self.target.identity_id)]
        if self._keep_one:
            clause, extra = self.keep_one_predicate().sql_and_params()
            sql += " AND " + clause
            params += extra
        return sql, params


class SqliteUnbindStatement(AtomicUnbindStatement):

    def keep_one_predicate(self) -> KeepOnePredicate:
        return KeepOnePredicate(self._user_id)


class MySqlUnbindStatement(AtomicUnbindStatement):

    def keep_one_predicate(self) -> KeepOnePredicate:
        return MySqlKeepOnePredicate(self._user_id)


def statement_for_backend(target: UnbindTarget, grape_user_id: str, **kwargs) -> AtomicUnbindStatement:
    backend = ""
    try:
        from src.kernel.mysql_compat import get_db_backend

        backend = str(get_db_backend() or "")
    except Exception:
        backend = ""
    cls = MySqlUnbindStatement if backend.lower() == "mysql" else SqliteUnbindStatement
    return cls(target, grape_user_id, **kwargs)


class IdentityUnbindGateway:

    def __init__(self, db: Any, lock: Any):
        self._db = db
        self._lock = lock

    def load_target(self, grape_user_id: str, provider: str) -> Optional[UnbindTarget]:
        with self._lock:
            cursor = self._db.cursor()
            cursor.execute(
                "SELECT id, status, external_id, metadata FROM external_identities "
                "WHERE grape_user_id=? AND provider=? AND status IN (1,4) "
                "ORDER BY CASE status WHEN 1 THEN 0 ELSE 1 END LIMIT 1",
                (str(grape_user_id), provider))
            row = cursor.fetchone()
        if not row:
            return None
        return UnbindTarget(identity_id=str(row[0]), status=int(row[1] or 0),
                            external_id=str(row[2] or ""), metadata=row[3] or "{}")

    def execute(self, statement: AtomicUnbindStatement) -> int:
        sql, params = statement.build()
        with self._lock:
            cursor = self._db.cursor()
            cursor.execute(sql, tuple(params))
            affected = int(cursor.rowcount or 0)
            self._db.commit()
        return affected
