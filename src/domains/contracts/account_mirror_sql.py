from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from src.kernel.account_mirror_fields import MAX_REPORTED_ERRORS
from src.kernel.config import log
from src.kernel.db_health import is_sqlite_conn

_BATCH_SAVEPOINT = "account_mirror_batch"


def ph_for(db) -> str:
    return "?" if is_sqlite_conn(db) else "%s"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def columns_of(cur, table: str) -> list[str]:
    cur.execute(f"SELECT * FROM {table} LIMIT 1")
    return [str(d[0]) for d in (getattr(cur, "description", None) or [])]


def is_missing_table(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "no such table" in msg or "doesn't exist" in msg or "1146" in msg


def execute_many(cur, sql: str, rows: list) -> None:
    if hasattr(cur, "executemany"):
        cur.executemany(sql, rows)
    else:
        for params in rows:
            cur.execute(sql, params)


def safe_rollback(db) -> None:
    try:
        db.rollback()
    except Exception as exc:
        log.warning(f"account_mirror rollback failed error={type(exc).__name__}")


def append_errors(out: dict, extra: list[dict]) -> None:
    if not extra:
        return
    errors = out.setdefault("errors", [])
    if MAX_REPORTED_ERRORS is None:
        errors.extend(list(extra))
        return
    room = MAX_REPORTED_ERRORS - len(errors)
    if room > 0:
        errors.extend(list(extra)[:room])


@dataclass
class UpdatePlan:
    rid: str
    values: dict
    cols: tuple[str, ...]
    prev: dict | None
    active_prev: bool
    pre_text: str


@dataclass
class InsertPlan:
    rid: str
    values: dict
    cols: tuple[str, ...]
    prev: dict | None


@dataclass
class RevertUpdatePlan:
    rid: str
    cols: tuple[str, ...]
    values: tuple


@dataclass
class RevertDeletePlan:
    rid: str


def batch_with_fallback(domain: str, cur, *, sql: str, items: list, params_for,
                        failure_reason: str,
                        require_affected: bool = False) -> tuple[list, list[dict]]:
    if not items:
        return [], []
    if not require_affected:
        try:
            cur.execute(f"SAVEPOINT {_BATCH_SAVEPOINT}")
            execute_many(cur, sql, [params_for(item) for item in items])
            cur.execute(f"RELEASE SAVEPOINT {_BATCH_SAVEPOINT}")
            return list(items), []
        except Exception as batch_exc:
            log.warning(
                f"account_mirror batch fallback domain={domain} "
                f"reason={failure_reason} error={type(batch_exc).__name__}"
            )
            try:
                cur.execute(f"ROLLBACK TO SAVEPOINT {_BATCH_SAVEPOINT}")
                cur.execute(f"RELEASE SAVEPOINT {_BATCH_SAVEPOINT}")
            except Exception as rb_exc:
                raise batch_exc from rb_exc
    ok: list = []
    failed: list[dict] = []
    for item in items:
        try:
            cur.execute(sql, params_for(item))
            if require_affected:
                affected = getattr(cur, "rowcount", None)
                if affected is not None and int(affected) <= 0:
                    log.warning(
                        f"account_mirror row no affected rows domain={domain} "
                        f"id={item.rid} reason={failure_reason}"
                    )
                    failed.append({
                        "id": item.rid,
                        "reason": f"{failure_reason}:no_rows_affected",
                    })
                    continue
            ok.append(item)
        except Exception as row_exc:
            log.warning(
                f"account_mirror row write failed domain={domain} "
                f"id={item.rid} reason={failure_reason} "
                f"error={type(row_exc).__name__}"
            )
            failed.append({
                "id": item.rid,
                "reason": f"{failure_reason}:{type(row_exc).__name__}",
            })
    return ok, failed