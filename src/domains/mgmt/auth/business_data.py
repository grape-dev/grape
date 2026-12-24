from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from contextlib import contextmanager
from typing import Callable, ContextManager

log = logging.getLogger(__name__)

WARN_EVENT = "placeholder_business_data_table_unreadable"


@dataclass(frozen=True)
class BusinessTableSpec:

    table: str
    domain: str
    user_column: str = "user_id"
    extra_where: str = ""

    @property
    def count_sql(self) -> str:
        where = f"{self.user_column}=?"
        if self.extra_where:
            where += f" AND {self.extra_where}"
        return f"SELECT COUNT(*) FROM {self.table} WHERE {where}"


@dataclass(frozen=True)
class TableReadFailure:

    table: str
    domain: str
    error: str
    error_code: str = ""
    missing_table: bool = False

    @property
    def action(self) -> str:
        return "missing-table->no-data" if self.missing_table else "unreadable->indeterminate"

    def as_warn_payload(self) -> dict:
        return {
            "event": WARN_EVENT,
            "table": self.table,
            "domain": self.domain,
            "error_code": self.error_code,
            "missing_table": self.missing_table,
            "action": self.action,
            "error": self.error[:300],
        }


@dataclass(frozen=True)
class BusinessDataVerdict:

    has_data: bool
    hits: tuple[str, ...] = ()
    failures: tuple[TableReadFailure, ...] = ()
    indeterminate: bool = False

    @property
    def checked_tables(self) -> int:
        return len(self.hits) + len(self.failures)

    @property
    def degraded(self) -> bool:
        return bool(self.failures)

    @property
    def reason(self) -> str:
        if self.indeterminate:
            return "indeterminate"
        return "has-data" if self.has_data else "no-data"


MGMT_TABLES: tuple[BusinessTableSpec, ...] = (
    BusinessTableSpec("user_repos", "mgmt", extra_where="is_admin=1"),
    BusinessTableSpec("user_feedback", "mgmt"),
    BusinessTableSpec("user_credentials", "mgmt"),
    BusinessTableSpec("api_tokens", "mgmt"),
    BusinessTableSpec("session_api_tokens", "mgmt"),
    BusinessTableSpec("scene_likes", "mgmt"),
    BusinessTableSpec("skill_likes", "mgmt"),
)

RUNTIME_DOMAIN = "runtime"


def legacy_table_tuples() -> list[tuple[str, str, str]]:
    return [(s.table, s.user_column, s.extra_where) for s in MGMT_TABLES]


def classify_read_error(table: str, domain: str, exc: BaseException) -> TableReadFailure:
    code = ""
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int):
        code = str(args[0])
    text = f"{exc}"
    lowered = text.lower()
    missing = (
        code == "1146"
        or "1146" in text
        or "doesn't exist" in lowered
        or "no such table" in lowered
        or "unknown table" in lowered
    )
    return TableReadFailure(table=table, domain=domain, error=text,
                            error_code=code, missing_table=missing)


class BusinessDataProbe:

    def __init__(self, cursor=None,
                 cursor_factory: Callable[[], ContextManager] | None = None,
                 runtime_counts: Callable[[object], dict] | None = None,
                 warn_sink: Callable[[dict], None] | None = None):
        self._cursor = cursor
        self._cursor_factory = cursor_factory
        self._counts_provider = runtime_counts
        self._warn_sink = warn_sink

    def _local_cursor(self):
        if self._cursor is not None:
            return _shared(self._cursor)
        if self._cursor_factory is not None:
            return self._cursor_factory()
        from src.kernel.bulk_read import reader
        return reader()

    def _runtime_counts(self, user_id) -> dict:
        if self._counts_provider is not None:
            return self._counts_provider(user_id)
        from src.kernel.provider import get_runtime_service
        return get_runtime_service().user_business_table_counts(user_id)

    def _warn(self, failure: TableReadFailure) -> None:
        payload = failure.as_warn_payload()
        try:
            if self._warn_sink is not None:
                self._warn_sink(payload)
            else:
                log.warning(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        except Exception as exc:
            log.warning(f"{WARN_EVENT}: warn sink failed: {exc} (payload={payload})")

    def _count_local(self, spec: BusinessTableSpec, user_id) -> int:
        with self._local_cursor() as c:
            row = c.execute(spec.count_sql, (user_id,)).fetchone()
        return int(row[0] or 0) if row else 0

    def probe(self, user_id) -> BusinessDataVerdict:
        hits: list[str] = []
        failures: list[TableReadFailure] = []
        for spec in MGMT_TABLES:
            try:
                if self._count_local(spec, user_id) > 0:
                    hits.append(spec.table)
                    return BusinessDataVerdict(has_data=True, hits=tuple(hits),
                                               failures=tuple(failures))
            except Exception as exc:
                failure = classify_read_error(spec.table, spec.domain, exc)
                failures.append(failure)
                self._warn(failure)
                if not failure.missing_table:
                    return BusinessDataVerdict(has_data=True, hits=tuple(hits),
                                               failures=tuple(failures), indeterminate=True)

        try:
            counts = self._runtime_counts(user_id) or {}
        except Exception as exc:
            self._warn(classify_read_error(RUNTIME_DOMAIN, RUNTIME_DOMAIN, exc))
            return BusinessDataVerdict(has_data=True, hits=tuple(hits),
                                       failures=tuple(failures), indeterminate=True)

        for table, info in counts.items():
            count = info.get("count")
            if count is None:
                failure = TableReadFailure(
                    table=table, domain=RUNTIME_DOMAIN,
                    error=str(info.get("error") or ""),
                    error_code=str(info.get("code") or ""),
                    missing_table=bool(info.get("missing_table")),
                )
                failures.append(failure)
                self._warn(failure)
                if not failure.missing_table:
                    return BusinessDataVerdict(has_data=True, hits=tuple(hits),
                                               failures=tuple(failures), indeterminate=True)
                continue
            if int(count) > 0:
                hits.append(table)
                return BusinessDataVerdict(has_data=True, hits=tuple(hits),
                                           failures=tuple(failures))
        return BusinessDataVerdict(has_data=False, hits=tuple(hits), failures=tuple(failures))

    def has_business_data(self, user_id) -> bool:
        return self.probe(user_id).has_data


@contextmanager
def _shared(cursor):
    yield cursor
