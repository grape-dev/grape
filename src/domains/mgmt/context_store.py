from __future__ import annotations

import base64
import binascii
import bisect
import json
import logging
import math
import threading
import time
import uuid
from typing import Optional

from src.kernel.owner_db import db_pair

from src.domains.context.aci import (
    AccessEvent,
    AccessOutcome,
    Approval,
    ApprovalState,
    Artifact,
    AuditEvent,
    AuditOutcome,
    Claim,
    ClaimState,
    Citation,
    Edge,
    Lifecycle,
    Manifest,
    WriteOutcome,
    ReadOp,
    RedactionAction,
    RedactionRecord,
    ScopeState,
    SearchFilter,
    View,
    Visibility,
    WriteOp,
)
from src.domains.context.aci.models import VISIBILITY_ORDER
from src.domains.context.aci.rules import manifest_hash
from src.domains.context.core.ports import CommitResult, SearchStatsCache
from src.domains.context.domain.search import document_length, term_counts


from src.domains.mgmt.schema_ddl import _CONTEXT_DDL as DDL, _CONTEXT_INDEXES as INDEXES

log = logging.getLogger("devops-bot")


def _parse_claim_evidence(raw, *, scope: str, version: int, claim_id: str) -> tuple[str, ...]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError) as exc:
        log.warning(
            f"context claim evidence unreadable scope={scope} version={version} "
            f"claim={claim_id}: {exc}")
        return ()
    if not isinstance(values, list):
        log.warning(
            f"context claim evidence not a list scope={scope} version={version} "
            f"claim={claim_id}")
        return ()
    return tuple(str(x) for x in values)


def ensure_schema(db=None, lock=None) -> None:
    if db is None or lock is None:
        db, lock = db_pair("mgmt")
    with lock:
        c = db.cursor()
        try:
            for ddl in DDL:
                c.execute(ddl)
            for index in INDEXES:
                c.execute(index)
            db.commit()
        finally:
            c.close()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _id() -> str:
    return f"{time.time_ns():020d}{uuid.uuid4().hex[:8]}"


def _escape_like(value: str) -> str:
    return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _is_unique_conflict(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "unique" in text or "duplicate entry" in text or "1062" in text


class _IntervalStateConflict(RuntimeError):
    pass


def _row_dict(cursor, row) -> dict:
    names = [d[0] for d in (cursor.description or [])]
    return {name: row[i] for i, name in enumerate(names)}


class DbContextStore:
    def __init__(self, db=None, lock=None, *, bm25_k1: float = 1.2,
                 bm25_b: float = 0.75, term_count_limit: int = 2000,
                 search_candidate_multiplier: int = 4,
                 search_candidate_floor: int = 64,
                 expand_candidate_multiplier: int = 8,
                 expand_candidate_floor: int = 32,
                 sql_chunk_size: int = 200,
                 search_stats_cache_ttl: float = 60.0,
                 search_stats_cache_max: int = 256,
                 access_flush_threshold: int = 64,
                 access_flush_interval: float = 5.0,
                 access_buffer_max: int = 4096,
                 redaction_cache_ttl: float = 5.0,
                 redaction_cache_max: int = 256) -> None:
        if db is None or lock is None:
            db, lock = db_pair("mgmt")
        self.db = db
        self.lock = lock
        self.bm25_k1 = max(0.0, float(bm25_k1))
        self.bm25_b = min(1.0, max(0.0, float(bm25_b)))
        self.term_count_limit = max(1, int(term_count_limit))
        self.search_candidate_multiplier = max(1, int(search_candidate_multiplier))
        self.search_candidate_floor = max(1, int(search_candidate_floor))
        self.expand_candidate_multiplier = max(1, int(expand_candidate_multiplier))
        self.expand_candidate_floor = max(1, int(expand_candidate_floor))
        self.sql_chunk_size = max(1, int(sql_chunk_size))
        self.search_stats_cache_ttl = max(0.0, float(search_stats_cache_ttl))
        self.search_stats_cache_max = max(1, int(search_stats_cache_max))
        self._search_stats: dict[tuple[str, int], tuple[float, SearchStatsCache]] = {}
        self._search_stats_lock = threading.Lock()
        self.access_flush_threshold = max(1, int(access_flush_threshold))
        self.access_flush_interval = max(0.0, float(access_flush_interval))
        self.access_buffer_max = max(self.access_flush_threshold, int(access_buffer_max))
        self._access_buffer: list[tuple] = []
        self._access_buffer_since = time.monotonic()
        self._access_buffer_lock = threading.Lock()
        self._access_timer: threading.Timer | None = None
        self.redaction_cache_ttl = max(0.0, float(redaction_cache_ttl))
        self.redaction_cache_max = max(1, int(redaction_cache_max))
        self._redaction_cache: dict[str, tuple[float, set[str]]] = {}
        self._redaction_cache_lock = threading.Lock()

    def _cursor(self):
        return self.db.cursor()

    def _search_stats_entry(self, scope: str, version: int) -> SearchStatsCache | None:
        if self.search_stats_cache_ttl <= 0:
            return None
        key = (scope, version)
        now = time.monotonic()
        with self._search_stats_lock:
            entry = self._search_stats.get(key)
            if entry is None:
                return None
            expires, cache = entry
            if expires <= now:
                self._search_stats.pop(key, None)
                return None
            return cache

    def _store_search_stats(self, scope: str, version: int, cache: SearchStatsCache) -> None:
        if self.search_stats_cache_ttl <= 0:
            return
        key = (scope, version)
        now = time.monotonic()
        with self._search_stats_lock:
            if key not in self._search_stats and len(self._search_stats) >= self.search_stats_cache_max:
                oldest = min(self._search_stats, key=lambda k: self._search_stats[k][0])
                self._search_stats.pop(oldest, None)
            self._search_stats[key] = (now + self.search_stats_cache_ttl, cache)

    def _invalidate_search_stats(self, scope: str = "", version: int | None = None) -> None:
        if self.search_stats_cache_ttl <= 0:
            return
        with self._search_stats_lock:
            if not scope:
                self._search_stats.clear()
                return
            if version is None:
                for key in [k for k in self._search_stats if k[0] == scope]:
                    self._search_stats.pop(key, None)
                return
            self._search_stats.pop((scope, version), None)

    def ensure_scope(self, scope: str, ceiling: Visibility) -> ScopeState:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "INSERT OR IGNORE INTO t_context_scope "
                    "(scope, ceiling, current_version, next_version, created_at, updated_at) "
                    "VALUES (?,?,NULL,0,?,?)",
                    (scope, ceiling.value, now, now),
                )
                self.db.commit()
            finally:
                c.close()
        return self.get_scope(scope) or ScopeState(scope=scope, ceiling=ceiling, current_version=None, next_version=0)

    def get_scope_meta(self, scope: str) -> Optional[tuple[Visibility, Optional[int], int]]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT ceiling, current_version, next_version FROM t_context_scope WHERE scope=?",
                (scope,),
            )
            row = c.fetchone()
            if not row:
                return None
            return (Visibility(str(row[0])), int(row[1]) if row[1] is not None else None, int(row[2]))
        finally:
            c.close()

    def get_scope(self, scope: str) -> Optional[ScopeState]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT scope, ceiling, current_version, next_version FROM t_context_scope WHERE scope=?",
                (scope,),
            )
            row = c.fetchone()
            if not row:
                return None
            approvals = self._approvals(scope)
            idem = {key: (payload_hash, version) for key, payload_hash, version in self._idem_rows(scope)}
            return ScopeState(
                scope=str(row[0]),
                ceiling=Visibility(str(row[1])),
                current_version=int(row[2]) if row[2] is not None else None,
                next_version=int(row[3]),
                redacted_hashes=tuple(sorted(self.redactions_active(scope))),
                idempotency=idem,
                approvals=tuple(approvals),
            )
        finally:
            c.close()

    def set_ceiling(self, scope: str, ceiling: Visibility) -> bool:
        return self.set_ceiling_checked(scope, ceiling) == "ok"

    def set_ceiling_checked(self, scope: str, ceiling: Visibility) -> str:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "SELECT current_version, ceiling FROM t_context_scope WHERE scope=?",
                    (scope,),
                )
                row = c.fetchone()
                if not row:
                    self.db.rollback()
                    return "missing"
                current = int(row[0]) if row[0] is not None else None
                previous = str(row[1] or "")
                disallowed = [
                    visibility.value
                    for visibility in Visibility
                    if VISIBILITY_ORDER[visibility] > VISIBILITY_ORDER[ceiling]
                ]
                if current is not None and disallowed:
                    marks = ",".join("?" for _ in disallowed)
                    c.execute(
                        "SELECT 1 FROM t_context_manifest_artifact "
                        f"WHERE scope=? AND visibility IN ({marks}) "
                        "AND valid_from_version<=? "
                        "AND (valid_to_version IS NULL OR valid_to_version>=?) LIMIT 1",
                        (scope, *disallowed, current, current),
                    )
                    if c.fetchone() is not None:
                        self.db.rollback()
                        return "invalid"
                lexpected = -1 if current is None else current
                c.execute(
                    "UPDATE t_context_scope SET ceiling=?, updated_at=? "
                    "WHERE scope=? AND COALESCE(current_version,-1)=? AND ceiling=?",
                    (ceiling.value, now, scope, lexpected, previous),
                )
                if int(getattr(c, "rowcount", 0) or 0) == 1:
                    self.db.commit()
                    return "ok"
                c.execute(
                    "SELECT current_version, ceiling FROM t_context_scope WHERE scope=?",
                    (scope,),
                )
                latest = c.fetchone()
                self.db.rollback()
                if not latest:
                    return "missing"
                latest_current = int(latest[0]) if latest[0] is not None else None
                if latest_current == current and str(latest[1] or "") == ceiling.value:
                    return "ok"
                return "conflict"
            finally:
                c.close()

    def version_ceiling(self, scope: str, version: int) -> Optional[Visibility]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT v.ceiling, s.ceiling FROM t_context_version v "
                "LEFT JOIN t_context_scope s ON s.scope=v.scope "
                "WHERE v.scope=? AND v.version=?",
                (scope, version),
            )
            row = c.fetchone()
            if not row:
                return None
            values = [Visibility(str(row[0]))]
            if row[1] is not None:
                values.append(Visibility(str(row[1])))
            return min(values, key=lambda v: VISIBILITY_ORDER[v])
        finally:
            c.close()

    def version_hash(self, scope: str, version: int) -> str:
        c = self._cursor()
        try:
            c.execute("SELECT manifest_hash FROM t_context_version WHERE scope=? AND version=?", (scope, version))
            row = c.fetchone()
            return str(row[0] or "") if row else ""
        finally:
            c.close()

    def _approvals(self, scope: str) -> list[Approval]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT approval_id, action, scope, target_hash, requester, approver, state "
                "FROM t_context_approval WHERE scope=? ORDER BY created_at, approval_id",
                (scope,),
            )
            out: list[Approval] = []
            for row in c.fetchall() or []:
                out.append(
                    Approval(
                        id=str(row[0]),
                        action=WriteOp(str(row[1])),
                        scope=str(row[2]),
                        target_hash=str(row[3]),
                        requester=str(row[4]),
                        approver=str(row[5]) if row[5] is not None else None,
                        state=ApprovalState(str(row[6])),
                    )
                )
            return out
        finally:
            c.close()

    def _idem_rows(self, scope: str) -> list[tuple[str, str, int]]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT idem_key, payload_hash, version FROM t_context_idem WHERE scope=?",
                (scope,),
            )
            return [(str(r[0]), str(r[1]), int(r[2])) for r in (c.fetchall() or [])]
        finally:
            c.close()

    def get_manifest(self, scope: str, version: int) -> Optional[Manifest]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT ceiling FROM t_context_version WHERE scope=? AND version=?",
                (scope, version),
            )
            header = c.fetchone()
            if not header:
                return None
            ceiling = Visibility(str(header[0]))
            artifacts = self._artifacts(c, scope, version)
            claims = self._claims(c, scope, version)
            citations = self._citations(c, scope, version)
            edges = self._edges(c, scope, version)
            return Manifest(
                version=int(version),
                scope=scope,
                ceiling=ceiling,
                artifacts=tuple(artifacts),
                claims=tuple(claims),
                citations=tuple(citations),
                edges=tuple(edges),
            )
        finally:
            c.close()

    def _artifact_from_row(self, row) -> Artifact:
        return Artifact(
            unit_key=str(row[0]),
            view=View(str(row[1])),
            visibility=Visibility(str(row[2])),
            status=Lifecycle(str(row[3])),
            content_hash=str(row[4]),
        )

    def artifacts_for(self, scope: str, version: int) -> list[Artifact]:
        c = self._cursor()
        try:
            return self._artifacts(c, scope, version)
        finally:
            c.close()

    def _artifacts(self, c, scope: str, version: int) -> list[Artifact]:
        c.execute(
            "SELECT unit_key, view, visibility, status, content_hash "
            "FROM t_context_manifest_artifact "
            "WHERE scope=? AND valid_from_version<=? "
            "AND (valid_to_version IS NULL OR valid_to_version>=?) "
            "ORDER BY unit_key, view",
            (scope, version, version),
        )
        return [self._artifact_from_row(row) for row in (c.fetchall() or [])]

    def artifact_unit_keys_for(
        self, scope: str, version: int, prefix: str, *, active_only: bool = True,
    ) -> list[str]:
        esc = _escape_like(str(prefix or ""))
        sql = (
            "SELECT DISTINCT unit_key FROM t_context_manifest_artifact "
            "WHERE scope=? AND valid_from_version<=? "
            "AND (valid_to_version IS NULL OR valid_to_version>=?) "
            "AND unit_key>=? AND unit_key<=? "
            + ("AND status='active' " if active_only else "")
            + "AND unit_key LIKE ? ESCAPE '!' ORDER BY unit_key"
        )
        hi = esc + chr(0x10FFFF)
        c = self._cursor()
        try:
            c.execute(sql, (scope, version, version, esc, hi, esc + "%"))
            return [str(row[0]) for row in (c.fetchall() or [])]
        finally:
            c.close()

    def published_scopes(
        self, candidates: list[str], *, after: str = "", limit: int = 50,
    ) -> tuple[list[tuple[str, str, Optional[int]]], bool]:
        if not candidates or limit <= 0:
            return [], False
        wanted = sorted({str(s) for s in candidates if s})
        start = bisect.bisect_right(wanted, str(after or ""))
        if start >= len(wanted):
            return [], False
        bound = int(limit)
        fetch_limit = bound + 1
        rows: list[tuple[str, str, Optional[int]]] = []
        c = self._cursor()
        try:
            for i in range(start, len(wanted), self.sql_chunk_size):
                chunk = wanted[i:i + self.sql_chunk_size]
                marks = ",".join("?" for _ in chunk)
                c.execute(
                    "SELECT scope, ceiling, current_version FROM t_context_scope "
                    f"WHERE scope IN ({marks}) AND current_version IS NOT NULL",
                    tuple(chunk),
                )
                for row in c.fetchall() or []:
                    scope = str(row[0])
                    rows.append((
                        scope,
                        str(row[1] or ""),
                        int(row[2]) if row[2] is not None else None,
                    ))
                rows.sort(key=lambda row: row[0])
                if len(rows) > fetch_limit:
                    del rows[fetch_limit:]
                if len(rows) >= fetch_limit:
                    break
        finally:
            c.close()
        return rows[:bound], len(rows) > bound

    def artifacts_for_units(
        self, scope: str, version: int, unit_keys: list[str]
    ) -> list[Artifact]:
        wanted = sorted({str(unit) for unit in unit_keys if unit})
        if not wanted:
            return []
        out: list[Artifact] = []
        c = self._cursor()
        try:
            for i in range(0, len(wanted), self.sql_chunk_size):
                chunk = wanted[i:i + self.sql_chunk_size]
                marks = ",".join("?" for _ in chunk)
                c.execute(
                    "SELECT unit_key, view, visibility, status, content_hash "
                    "FROM t_context_manifest_artifact WHERE scope=? "
                    "AND valid_from_version<=? "
                    "AND (valid_to_version IS NULL OR valid_to_version>=?) "
                    f"AND unit_key IN ({marks}) ORDER BY unit_key, view",
                    (scope, version, version, *chunk),
                )
                out.extend(self._artifact_from_row(row) for row in (c.fetchall() or []))
            return out
        finally:
            c.close()

    def get_artifact(self, scope: str, version: int, unit_key: str, view: str) -> Optional[Artifact]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT unit_key, view, visibility, status, content_hash "
                "FROM t_context_manifest_artifact "
                "WHERE scope=? AND unit_key=? AND view=? "
                "AND valid_from_version<=? "
                "AND (valid_to_version IS NULL OR valid_to_version>=?)",
                (scope, unit_key, view, version, version),
            )
            row = c.fetchone()
            return self._artifact_from_row(row) if row else None
        finally:
            c.close()

    def get_artifact_read_state(
        self, scope: str, version: int, unit_key: str, view: str
    ) -> Optional[tuple[Artifact, Visibility, bool]]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT a.unit_key, a.view, a.visibility, a.status, a.content_hash, "
                "v.ceiling, s.ceiling, "
                "(SELECT r.action FROM t_context_redaction r "
                "WHERE r.scope=a.scope AND r.content_hash=a.content_hash "
                "ORDER BY r.created_at DESC, r.id DESC LIMIT 1) "
                "FROM t_context_manifest_artifact a "
                "JOIN t_context_version v ON v.scope=a.scope AND v.version=? "
                "LEFT JOIN t_context_scope s ON s.scope=a.scope "
                "WHERE a.scope=? AND a.unit_key=? AND a.view=? "
                "AND a.valid_from_version<=? "
                "AND (a.valid_to_version IS NULL OR a.valid_to_version>=?)",
                (version, scope, unit_key, view, version, version),
            )
            row = c.fetchone()
            if not row:
                return None
            artifact = self._artifact_from_row(row)
            values = [Visibility(str(row[5]))]
            if row[6] is not None:
                values.append(Visibility(str(row[6])))
            ceiling = min(values, key=lambda v: VISIBILITY_ORDER[v])
            redacted = str(row[7] or "") == RedactionAction.REDACT.value
            return artifact, ceiling, redacted
        finally:
            c.close()

    @staticmethod
    def _search_filters(
        *, visibilities=None, exclude_hashes=None,
        search_filter: Optional[SearchFilter] = None,
    ) -> tuple[str, list]:
        clauses: list = []
        values: list = []
        prefix = str(search_filter.unit_key_prefix or "").strip() if search_filter is not None else ""
        if prefix:
            clauses.append("a.unit_key LIKE ? ESCAPE '!'")
            values.append(_escape_like(prefix) + "%")
        if visibilities is not None:
            allowed = sorted({Visibility(v).value for v in visibilities},
                             key=lambda v: VISIBILITY_ORDER[Visibility(v)])
            if allowed:
                marks = ",".join("?" for _ in allowed)
                clauses.append(f"a.visibility IN ({marks})")
                values.extend(allowed)
            else:
                clauses.append("1=0")
        excluded = sorted({str(h) for h in (exclude_hashes or []) if h})
        if excluded:
            marks = ",".join("?" for _ in excluded)
            clauses.append(f"a.content_hash NOT IN ({marks})")
            values.extend(excluded)
        if not clauses:
            return "", []
        return " AND " + " AND ".join(clauses), values

    def search_artifacts(
        self, scope: str, version: int, query: str, limit: int,
        *, visibilities=None, exclude_hashes=None,
        search_filter: Optional[SearchFilter] = None,
    ) -> list[Artifact]:
        limit = int(limit)
        if limit <= 0:
            return []
        c = self._cursor()
        try:
            q = str(query or "").strip()
            filter_sql, filter_values = self._search_filters(
                visibilities=visibilities, exclude_hashes=exclude_hashes,
                search_filter=search_filter)
            if q:
                escaped = _escape_like(q)
                prefix = f"{escaped}%"
                c.execute(
                    "SELECT a.unit_key, a.view, a.visibility, a.status, a.content_hash "
                    "FROM t_context_manifest_artifact a "
                    f"WHERE a.scope=? AND a.status='active' "
                    "AND a.valid_from_version<=? "
                    "AND (a.valid_to_version IS NULL OR a.valid_to_version>=?) "
                    f"AND (a.unit_key=? OR a.unit_key LIKE ? ESCAPE '!'){filter_sql} "
                    "ORDER BY a.unit_key, a.view LIMIT ?",
                    (scope, version, version, q, prefix, *filter_values, limit),
                )
            else:
                c.execute(
                    "SELECT a.unit_key, a.view, a.visibility, a.status, a.content_hash "
                    "FROM t_context_manifest_artifact a "
                    f"WHERE a.scope=? AND a.status='active' "
                    "AND a.valid_from_version<=? "
                    "AND (a.valid_to_version IS NULL OR a.valid_to_version>=?)"
                    f"{filter_sql} "
                    "ORDER BY a.unit_key, a.view LIMIT ?",
                    (scope, version, version, *filter_values, limit),
                )
            return [self._artifact_from_row(row) for row in (c.fetchall() or [])]
        finally:
            c.close()

    def _search_corpus_stats(self, c, scope: str, version: int,
                             stats: SearchStatsCache | None = None) -> tuple[int, float]:
        key = (scope, version)
        if stats is not None and key in stats.corpus:
            return stats.corpus[key]
        shared = self._search_stats_entry(scope, version)
        if shared is not None:
            with self._search_stats_lock:
                cached = shared.corpus.get(key)
            if cached is not None:
                if stats is not None:
                    stats.corpus[key] = cached
                return cached
        c.execute(
            "SELECT COUNT(*), COALESCE(AVG(doc_len), 0) FROM ("
            "SELECT a.content_hash, MAX(d.doc_len) AS doc_len "
            "FROM t_context_manifest_artifact a "
            "LEFT JOIN t_context_search_doc d ON d.content_hash=a.content_hash "
            "WHERE a.scope=? AND a.status='active' "
            "AND a.valid_from_version<=? "
            "AND (a.valid_to_version IS NULL OR a.valid_to_version>=?) "
            "GROUP BY a.content_hash) corpus",
            (scope, version, version),
        )
        row = c.fetchone() or (0, 0)
        result = (int(row[0] or 0), float(row[1] or 0.0))
        if stats is not None:
            stats.corpus[key] = result
        if shared is None:
            shared = SearchStatsCache()
        with self._search_stats_lock:
            shared.corpus[key] = result
        self._store_search_stats(scope, version, shared)
        return result

    def _search_term_df(self, c, scope: str, version: int, terms: list[str],
                        stats: SearchStatsCache | None = None) -> dict[str, int]:
        if not terms:
            return {}
        wanted = sorted({str(t) for t in terms})
        key = (scope, version)
        shared = self._search_stats_entry(scope, version)
        if shared is None:
            shared = SearchStatsCache()
        cache = stats.term_df.setdefault(key, {}) if stats is not None else {}
        with self._search_stats_lock:
            shared_cache = shared.term_df.setdefault(key, {})
            for term in wanted:
                if term not in cache and term in shared_cache:
                    cache[term] = shared_cache[term]
        missing = [t for t in wanted if t not in cache]
        if missing:
            marks = ",".join("?" for _ in missing)
            c.execute(
                "SELECT t.term, COUNT(DISTINCT a.content_hash) "
                "FROM t_context_search_term t "
                "JOIN t_context_manifest_artifact a ON a.content_hash=t.content_hash "
                "WHERE a.scope=? AND a.status='active' "
                "AND a.valid_from_version<=? "
                "AND (a.valid_to_version IS NULL OR a.valid_to_version>=?) "
                f"AND t.term IN ({marks}) GROUP BY t.term",
                (scope, version, version, *missing),
            )
            found = {str(row[0]): int(row[1] or 0) for row in (c.fetchall() or [])}
            with self._search_stats_lock:
                shared_cache = shared.term_df.setdefault(key, {})
                for term in missing:
                    value = found.get(term, 0)
                    cache[term] = value
                    shared_cache[term] = value
            self._store_search_stats(scope, version, shared)
        return {t: cache[t] for t in wanted if t in cache}

    def _bm25_score(self, tf: int, doc_len: int, avgdl: float, df: int,
                    total_docs: int) -> float:
        tf = max(0, int(tf or 0))
        if tf <= 0 or total_docs <= 0 or df <= 0:
            return 0.0
        k1 = self.bm25_k1
        b = self.bm25_b
        idf = math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))
        dlen = max(1, int(doc_len or 0)) if avgdl > 0 else 0
        avg = avgdl if avgdl > 0 else 1.0
        norm = k1 * (1.0 - b + b * (dlen / avg))
        return idf * (tf * (k1 + 1.0)) / (tf + norm)

    def _hybrid_search(self, c, scope: str, version: int, terms: list[str],
                       *, exclude_hashes: list[str], limit: int,
                       stats: SearchStatsCache | None = None,
                       visibilities=None,
                       search_filter: Optional[SearchFilter] = None) -> list[Artifact]:
        wanted = list(dict.fromkeys(str(t) for t in terms if t))
        if not wanted or limit <= 0:
            return []
        total_docs, avgdl = self._search_corpus_stats(c, scope, version, stats)
        if total_docs <= 0:
            return []
        df_map = self._search_term_df(c, scope, version, wanted, stats)
        filter_sql, filter_values = self._search_filters(
            visibilities=visibilities, exclude_hashes=exclude_hashes,
            search_filter=search_filter)
        candidate_limit = max(
            limit * self.search_candidate_multiplier, self.search_candidate_floor)
        marks = ",".join("?" for _ in wanted)
        c.execute(
            "SELECT a.unit_key, a.view, a.visibility, a.status, a.content_hash, "
            "COUNT(DISTINCT t.term) AS matched_terms, SUM(t.tf) AS total_tf "
            "FROM t_context_search_term t "
            "JOIN t_context_manifest_artifact a ON a.content_hash=t.content_hash "
            "WHERE a.scope=? AND a.status='active' "
            "AND a.valid_from_version<=? "
            "AND (a.valid_to_version IS NULL OR a.valid_to_version>=?) "
            f"AND t.term IN ({marks})" + filter_sql +
            " GROUP BY a.unit_key, a.view, a.visibility, a.status, a.content_hash "
            "ORDER BY matched_terms DESC, total_tf DESC, a.unit_key ASC, a.view ASC LIMIT ?",
            (scope, version, version, *wanted, *filter_values, candidate_limit),
        )
        artifacts: dict[str, Artifact] = {}
        for row in c.fetchall() or []:
            content_hash = str(row[4])
            key = f"{row[0]}\x00{row[1]}\x00{content_hash}"
            if key not in artifacts:
                artifacts[key] = self._artifact_from_row(
                    (row[0], row[1], row[2], row[3], row[4]))
        if not artifacts:
            return []
        candidate_hashes = sorted({artifact.content_hash for artifact in artifacts.values()})
        term_rows: dict[str, dict[str, int]] = {}
        doc_lengths: dict[str, int] = {}
        for i in range(0, len(candidate_hashes), self.sql_chunk_size):
            chunk = candidate_hashes[i:i + self.sql_chunk_size]
            hmarks = ",".join("?" for _ in chunk)
            c.execute(
                "SELECT content_hash, term, tf FROM t_context_search_term "
                f"WHERE content_hash IN ({hmarks}) AND term IN ({marks})",
                (*chunk, *wanted),
            )
            for row in c.fetchall() or []:
                term_rows.setdefault(str(row[0]), {})[str(row[1])] = int(row[2] or 0)
            c.execute(
                "SELECT content_hash, doc_len FROM t_context_search_doc "
                f"WHERE content_hash IN ({hmarks})",
                tuple(chunk),
            )
            for row in c.fetchall() or []:
                doc_lengths[str(row[0])] = int(row[1] or 0)
        ranked = []
        for artifact in artifacts.values():
            terms_for_doc = term_rows.get(artifact.content_hash, {})
            matched = len(terms_for_doc)
            if matched <= 0:
                continue
            doc_len = doc_lengths.get(artifact.content_hash, 0)
            score = 0.0
            for term, tf in terms_for_doc.items():
                df = df_map.get(term, 0)
                if tf > 0 and df > 0 and avgdl > 0:
                    score += self._bm25_score(tf, doc_len, avgdl, df, total_docs)
            ranked.append((matched, score, artifact))
        ranked.sort(
            key=lambda item: (-item[0], -item[1],
                              item[2].unit_key, item[2].view.value),
        )
        return [artifact for _matched, _score, artifact in ranked[:limit]]

    def search_artifacts_by_terms(self, scope: str, version: int, terms: list[str],
                                  limit: int, *,
                                  stats: SearchStatsCache | None = None,
                                  visibilities=None,
                                  exclude_hashes: list[str] | None = None,
                                  search_filter: Optional[SearchFilter] = None) -> list[Artifact]:
        c = self._cursor()
        try:
            return self._hybrid_search(
                c, scope, version, terms, exclude_hashes=list(exclude_hashes or []),
                limit=int(limit), stats=stats, visibilities=visibilities,
                search_filter=search_filter)
        finally:
            c.close()

    def search_artifacts_by_expanded_terms(self, scope: str, version: int,
                                            exclude_hashes: list[str],
                                            terms: list[str], limit: int, *,
                                            stats: SearchStatsCache | None = None,
                                            visibilities=None,
                                            search_filter: Optional[SearchFilter] = None) -> list[Artifact]:
        c = self._cursor()
        try:
            return self._hybrid_search(
                c, scope, version, terms, exclude_hashes=exclude_hashes,
                limit=int(limit), stats=stats, visibilities=visibilities,
                search_filter=search_filter)
        finally:
            c.close()

    def expand_terms(self, scope: str, version: int, content_hashes: list[str],
                     exclude_terms: list[str], limit: int, *,
                     stats: SearchStatsCache | None = None) -> list[str]:
        hashes = sorted({str(h) for h in content_hashes if h})
        excluded = sorted({str(t) for t in exclude_terms if t})
        limit = int(limit)
        if not hashes or limit <= 0:
            return []
        c = self._cursor()
        try:
            total_docs, _avgdl = self._search_corpus_stats(c, scope, version, stats)
            if total_docs <= 0:
                return []
            marks = ",".join("?" for _ in hashes)
            sql = (
                "SELECT term, SUM(tf) AS seed_tf FROM t_context_search_term "
                f"WHERE content_hash IN ({marks}) "
            )
            params: list = list(hashes)
            if excluded:
                emarks = ",".join("?" for _ in excluded)
                sql += f"AND term NOT IN ({emarks}) "
                params.extend(excluded)
            sql += "GROUP BY term ORDER BY seed_tf DESC, term ASC LIMIT ?"
            params.append(max(
                limit * self.expand_candidate_multiplier, self.expand_candidate_floor))
            c.execute(sql, tuple(params))
            seed = [(str(row[0]), int(row[1] or 0)) for row in (c.fetchall() or [])]
            if not seed:
                return []
            terms = [term for term, _tf in seed]
            df_map = self._search_term_df(c, scope, version, terms, stats)
            ranked = []
            for term, seed_tf in seed:
                df = df_map.get(term, 0)
                if df <= 0:
                    continue
                idf = math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))
                ranked.append((-(seed_tf * idf), term))
            ranked.sort()
            return [term for _score, term in ranked[:limit]]
        finally:
            c.close()

    def _claims(self, c, scope: str, version: int) -> list[Claim]:
        c.execute(
            "SELECT claim_id, state, evidence_json, unit_key "
            "FROM t_context_manifest_claim "
            "WHERE scope=? AND valid_from_version<=? "
            "AND (valid_to_version IS NULL OR valid_to_version>=?) "
            "ORDER BY claim_id",
            (scope, version, version),
        )
        out: list[Claim] = []
        for row in c.fetchall() or []:
            evidence = _parse_claim_evidence(
                row[2], scope=scope, version=version, claim_id=str(row[0]))
            out.append(Claim(
                id=str(row[0]),
                state=ClaimState(str(row[1])),
                evidence=evidence,
                unit_key=str(row[3] or ""),
            ))
        return out

    def claims_for(self, scope: str, version: int) -> list[Claim]:
        c = self._cursor()
        try:
            return self._claims(c, scope, version)
        finally:
            c.close()

    def claims_for_unit(self, scope: str, version: int, unit_key: str) -> list[Claim]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT claim_id, state, evidence_json, unit_key "
                "FROM t_context_manifest_claim "
                "WHERE scope=? AND unit_key=? "
                "AND valid_from_version<=? "
                "AND (valid_to_version IS NULL OR valid_to_version>=?) "
                "ORDER BY claim_id",
                (scope, unit_key, version, version),
            )
            out: list[Claim] = []
            for row in c.fetchall() or []:
                evidence = _parse_claim_evidence(
                    row[2], scope=scope, version=version, claim_id=str(row[0]))
                out.append(Claim(
                    id=str(row[0]),
                    state=ClaimState(str(row[1])),
                    evidence=evidence,
                    unit_key=str(row[3] or ""),
                ))
            return out
        finally:
            c.close()

    def _citations(self, c, scope: str, version: int) -> list[Citation]:
        c.execute(
            "SELECT citation_id, source_ref, source_hash, verified "
            "FROM t_context_manifest_citation "
            "WHERE scope=? AND valid_from_version<=? "
            "AND (valid_to_version IS NULL OR valid_to_version>=?) "
            "ORDER BY citation_id",
            (scope, version, version),
        )
        return [
            Citation(
                id=str(row[0]),
                source_ref=str(row[1]),
                source_hash=str(row[2]),
                verified=bool(int(row[3] or 0)),
            )
            for row in (c.fetchall() or [])
        ]

    def citations_for(self, scope: str, version: int) -> list[Citation]:
        c = self._cursor()
        try:
            return self._citations(c, scope, version)
        finally:
            c.close()

    def citations_by_ids(self, scope: str, version: int, ids) -> list[Citation]:
        wanted = sorted({str(i) for i in ids if i})
        if not wanted:
            return []
        marks = ",".join("?" for _ in wanted)
        c = self._cursor()
        try:
            c.execute(
                "SELECT citation_id, source_ref, source_hash, verified "
                "FROM t_context_manifest_citation "
                "WHERE scope=? AND citation_id IN (" + marks + ") "
                "AND valid_from_version<=? "
                "AND (valid_to_version IS NULL OR valid_to_version>=?) "
                "ORDER BY citation_id",
                (scope, *wanted, version, version),
            )
            return [
                Citation(
                    id=str(row[0]),
                    source_ref=str(row[1]),
                    source_hash=str(row[2]),
                    verified=bool(int(row[3] or 0)),
                )
                for row in (c.fetchall() or [])
            ]
        finally:
            c.close()

    def _edges(self, c, scope: str, version: int) -> list[Edge]:
        c.execute(
            "SELECT src, rel, dst FROM t_context_manifest_edge "
            "WHERE scope=? AND valid_from_version<=? "
            "AND (valid_to_version IS NULL OR valid_to_version>=?) "
            "ORDER BY src, rel, dst",
            (scope, version, version),
        )
        return [Edge(src=str(row[0]), rel=str(row[1]), dst=str(row[2])) for row in (c.fetchall() or [])]

    def edges_from(self, scope: str, version: int, src: str) -> list[Edge]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT src, rel, dst FROM t_context_manifest_edge "
                "WHERE scope=? AND src=? AND valid_from_version<=? "
                "AND (valid_to_version IS NULL OR valid_to_version>=?) "
                "ORDER BY rel, dst",
                (scope, src, version, version),
            )
            return [Edge(src=str(row[0]), rel=str(row[1]), dst=str(row[2])) for row in (c.fetchall() or [])]
        finally:
            c.close()

    def edges_from_sources(self, scope: str, version: int, srcs: list[str]) -> list[Edge]:
        wanted = sorted({str(src) for src in srcs if src})
        if not wanted:
            return []
        out: list[Edge] = []
        c = self._cursor()
        try:
            for i in range(0, len(wanted), self.sql_chunk_size):
                chunk = wanted[i:i + self.sql_chunk_size]
                marks = ",".join("?" for _ in chunk)
                c.execute(
                    "SELECT src, rel, dst FROM t_context_manifest_edge "
                    f"WHERE scope=? AND src IN ({marks}) "
                    "AND valid_from_version<=? "
                    "AND (valid_to_version IS NULL OR valid_to_version>=?) "
                    "ORDER BY src, rel, dst",
                    (scope, *chunk, version, version),
                )
                out.extend(
                    Edge(src=str(row[0]), rel=str(row[1]), dst=str(row[2]))
                    for row in (c.fetchall() or [])
                )
            return out
        finally:
            c.close()

    @staticmethod
    def _content_row(content_hash_value: str, data: bytes) -> tuple[str, str, str]:
        encoding = "utf8"
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            encoding = "base64"
            text = base64.b64encode(data).decode("ascii")
        return (content_hash_value, encoding, text)

    def put_content(self, content_hash_value: str, data: bytes) -> None:
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "INSERT OR IGNORE INTO t_context_content (content_hash, encoding, content) VALUES (?,?,?)",
                    self._content_row(content_hash_value, data),
                )
                self._index_content_terms(c, [(content_hash_value, data)])
                self.db.commit()
            finally:
                c.close()

    def index_content_terms(self, contents: list[tuple[str, bytes]]) -> None:
        if not contents:
            return
        with self.lock:
            c = self._cursor()
            try:
                self._index_content_terms(c, contents)
                self.db.commit()
            finally:
                c.close()
        self._invalidate_search_stats()

    def _index_content_terms(self, c, contents: list[tuple[str, bytes]]) -> None:
        decoded: dict[str, str] = {}
        for content_hash_value, data in contents:
            if data is None:
                continue
            try:
                decoded[content_hash_value] = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
        if decoded:
            hashes = sorted(decoded)
            indexed: set[str] = set()
            for i in range(0, len(hashes), self.sql_chunk_size):
                chunk = hashes[i:i + self.sql_chunk_size]
                marks = ",".join("?" for _ in chunk)
                c.execute(
                    "SELECT d.content_hash FROM t_context_search_doc d "
                    "WHERE d.content_hash IN (" + marks + ") "
                    "AND EXISTS (SELECT 1 FROM t_context_search_term t "
                    "WHERE t.content_hash=d.content_hash LIMIT 1)",
                    tuple(chunk),
                )
                indexed.update(str(row[0]) for row in (c.fetchall() or []))
            pending = [h for h in hashes if h not in indexed]
            term_rows: list[tuple[str, str, int]] = []
            doc_rows: list[tuple[str, int]] = []
            for content_hash_value in pending:
                text = decoded[content_hash_value]
                counts = term_counts(text, limit=self.term_count_limit)
                for term, tf in counts.items():
                    term_rows.append((content_hash_value, term, int(tf)))
                doc_rows.append((content_hash_value, document_length(text)))
            if term_rows:
                for i in range(0, len(term_rows), self.sql_chunk_size):
                    c.executemany(
                        "INSERT OR IGNORE INTO t_context_search_term "
                        "(content_hash, term, tf) VALUES (?,?,?)",
                        term_rows[i:i + self.sql_chunk_size],
                    )
            if doc_rows:
                c.executemany(
                    "INSERT OR IGNORE INTO t_context_search_doc (content_hash, doc_len) VALUES (?,?)",
                    doc_rows,
                )

    def put_content_refs(self, hashes: list[str]) -> None:
        wanted = sorted({str(h) for h in hashes if h})
        if not wanted:
            return
        with self.lock:
            c = self._cursor()
            try:
                c.executemany(
                    "INSERT OR IGNORE INTO t_context_content (content_hash, encoding, content) VALUES (?,?,?)",
                    [(h, "blob", "") for h in wanted],
                )
                self.db.commit()
            finally:
                c.close()

    def put_content_ref(self, content_hash_value: str) -> None:
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "INSERT OR IGNORE INTO t_context_content (content_hash, encoding, content) VALUES (?,?,?)",
                    (content_hash_value, "blob", ""),
                )
                self.db.commit()
            finally:
                c.close()

    def put_contents(self, contents: list[tuple[str, bytes]]) -> None:
        if not contents:
            return
        rows = [self._content_row(hash_value, data) for hash_value, data in contents]
        with self.lock:
            c = self._cursor()
            try:
                c.executemany(
                    "INSERT OR IGNORE INTO t_context_content (content_hash, encoding, content) VALUES (?,?,?)",
                    rows,
                )
                self._index_content_terms(c, contents)
                self.db.commit()
            finally:
                c.close()
        self._invalidate_search_stats()

    def contents_present(self, hashes: list[str]) -> set[str]:
        wanted = sorted({str(h) for h in hashes if h})
        if not wanted:
            return set()
        found: set[str] = set()
        c = self._cursor()
        try:
            for i in range(0, len(wanted), self.sql_chunk_size):
                chunk = wanted[i:i + self.sql_chunk_size]
                marks = ",".join("?" for _ in chunk)
                c.execute(
                    f"SELECT content_hash FROM t_context_content WHERE content_hash IN ({marks})",
                    tuple(chunk),
                )
                found.update(str(row[0]) for row in (c.fetchall() or []))
            return found
        finally:
            c.close()

    def content(self, content_hash_value: str) -> Optional[bytes]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT encoding, content FROM t_context_content WHERE content_hash=?",
                (content_hash_value,),
            )
            row = c.fetchone()
            if not row:
                return None
            encoding = str(row[0] or "utf8")
            if encoding == "blob":
                return None
            text = row[1]
            if isinstance(text, bytes):
                raw = text
            else:
                raw = str(text or "").encode("utf-8")
            if encoding == "base64":
                try:
                    return base64.b64decode(raw)
                except (binascii.Error, ValueError) as exc:
                    log.warning(
                        f"context content base64 decode failed hash={content_hash_value[:12]}: {exc}")
                    return None
            return raw
        finally:
            c.close()

    def stage(self, scope: str, content_hash_value: str, principal: str) -> bool:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "INSERT OR IGNORE INTO t_context_staged "
                    "(scope, content_hash, principal, created_at) VALUES (?,?,?,?)",
                    (scope, content_hash_value, principal, now),
                )
                inserted = int(getattr(c, "rowcount", 0) or 0) > 0
                self.db.commit()
                return inserted
            finally:
                c.close()

    def stage_contents(self, scope: str, principal: str, contents: list[tuple[str, str]]) -> None:
        if not contents:
            return
        now = _now()
        rows = [(scope, content_hash, principal, now) for content_hash, _principal in contents]
        with self.lock:
            c = self._cursor()
            try:
                c.executemany(
                    "INSERT OR IGNORE INTO t_context_staged "
                    "(scope, content_hash, principal, created_at) VALUES (?,?,?,?)",
                    rows,
                )
                self.db.commit()
            finally:
                c.close()

    def staged(self, scope: str, content_hash_value: str) -> bool:
        c = self._cursor()
        try:
            c.execute(
                "SELECT 1 FROM t_context_staged WHERE scope=? AND content_hash=?",
                (scope, content_hash_value),
            )
            return c.fetchone() is not None
        finally:
            c.close()

    def content_in_scope(self, scope: str, content_hash_value: str) -> bool:
        if self.staged(scope, content_hash_value):
            return True
        c = self._cursor()
        try:
            c.execute(
                "SELECT 1 FROM t_context_manifest_artifact WHERE scope=? AND content_hash=? LIMIT 1",
                (scope, content_hash_value),
            )
            return c.fetchone() is not None
        finally:
            c.close()

    def artifact_hash_exists(self, scope: str, content_hash_value: str) -> bool:
        c = self._cursor()
        try:
            c.execute(
                "SELECT 1 FROM t_context_manifest_artifact WHERE scope=? AND content_hash=? LIMIT 1",
                (scope, content_hash_value),
            )
            return c.fetchone() is not None
        finally:
            c.close()

    def content_in_scope_many(self, scope: str, hashes: list[str]) -> set[str]:
        wanted = sorted({str(h) for h in hashes if h})
        if not wanted:
            return set()
        found: set[str] = set()
        c = self._cursor()
        try:
            for i in range(0, len(wanted), self.sql_chunk_size):
                chunk = wanted[i:i + self.sql_chunk_size]
                marks = ",".join("?" for _ in chunk)
                c.execute(
                    f"SELECT content_hash FROM t_context_staged WHERE scope=? AND content_hash IN ({marks})",
                    (scope, *chunk),
                )
                found.update(str(row[0]) for row in (c.fetchall() or []))
                c.execute(
                    f"SELECT DISTINCT content_hash FROM t_context_manifest_artifact "
                    f"WHERE scope=? AND content_hash IN ({marks})",
                    (scope, *chunk),
                )
                found.update(str(row[0]) for row in (c.fetchall() or []))
            return found
        finally:
            c.close()

    def versions(self, scope: str, since_version: int) -> list[int]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT version FROM t_context_version WHERE scope=? AND version>? ORDER BY version",
                (scope, int(since_version)),
            )
            return [int(row[0]) for row in (c.fetchall() or [])]
        finally:
            c.close()

    def idem_lookup(self, scope: str, idem_key: str) -> Optional[tuple[str, int]]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT payload_hash, version FROM t_context_idem WHERE scope=? AND idem_key=?",
                (scope, idem_key),
            )
            row = c.fetchone()
            return (str(row[0]), int(row[1])) if row else None
        finally:
            c.close()

    @staticmethod
    def _sync_interval_table(
        c,
        table: str,
        scope: str,
        version: int,
        prev: Optional[int],
        columns: tuple[str, ...],
        key_len: int,
        items: list[tuple],
    ) -> None:
        select_cols = ", ".join(columns + ("valid_from_version",))
        c.execute(
            f"SELECT {select_cols} FROM {table} "
            "WHERE scope=? AND valid_to_version IS NULL",
            (scope,),
        )
        open_rows: dict[tuple, tuple[tuple, int]] = {}
        for row in c.fetchall() or []:
            values = tuple(row[i] for i in range(len(columns)))
            open_rows[values[:key_len]] = (values, int(row[len(columns)]))
        incoming: dict[tuple, tuple] = {}
        for item in items:
            values = tuple(item)
            incoming[values[:key_len]] = values
        close_to = prev if prev is not None else version - 1
        if close_to >= version:
            raise _IntervalStateConflict(
                f"context interval close target {close_to} is not before version {version} for {table}")
        for key, (values, valid_from) in open_rows.items():
            new_values = incoming.get(key)
            if new_values == values:
                continue
            if valid_from > close_to:
                raise _IntervalStateConflict(
                    f"context interval row in {table} starts at {valid_from} "
                    f"but would be closed at {close_to} (scope={scope})")
            c.execute(
                f"UPDATE {table} SET valid_to_version=? "
                "WHERE scope=? AND valid_to_version IS NULL AND "
                + " AND ".join(f"{column}=?" for column in columns[:key_len]),
                (close_to, scope, *key),
            )
        for key, values in incoming.items():
            existing = open_rows.get(key)
            if existing is not None and existing[0] == values:
                continue
            c.execute(
                f"INSERT INTO {table} (scope, {', '.join(columns)}, valid_from_version, valid_to_version) "
                f"VALUES (?, {', '.join('?' for _ in columns)}, ?, NULL)",
                (scope, *values, version),
            )

    def sync_manifest_intervals(
        self,
        c,
        scope: str,
        version: int,
        prev: Optional[int],
        *,
        artifacts: list[tuple],
        claims: list[tuple],
        citations: list[tuple],
        edges: list[tuple],
    ) -> None:
        self._sync_interval_table(
            c,
            "t_context_manifest_artifact",
            scope,
            version,
            prev,
            ("unit_key", "view", "visibility", "status", "content_hash"),
            2,
            artifacts,
        )
        self._sync_interval_table(
            c,
            "t_context_manifest_claim",
            scope,
            version,
            prev,
            ("claim_id", "unit_key", "state", "evidence_json"),
            1,
            claims,
        )
        self._sync_interval_table(
            c,
            "t_context_manifest_citation",
            scope,
            version,
            prev,
            ("citation_id", "source_ref", "source_hash", "verified"),
            1,
            citations,
        )
        self._sync_interval_table(
            c,
            "t_context_manifest_edge",
            scope,
            version,
            prev,
            ("src", "rel", "dst"),
            3,
            edges,
        )

    def commit_publish(
        self,
        *,
        scope: str,
        expected_current: Optional[int],
        manifest: Manifest,
        idem_key: str,
        payload_hash: str,
        audit: AuditEvent,
        manifest_hash_value: str = "",
        approval_id: Optional[str] = None,
        redaction: Optional[RedactionRecord] = None,
    ) -> CommitResult:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                lexpected = -1 if expected_current is None else int(expected_current)
                c.execute(
                    "UPDATE t_context_scope SET current_version=?, next_version=?, updated_at=? "
                    "WHERE scope=? AND COALESCE(current_version,-1)=? AND ceiling=?",
                    (manifest.version, manifest.version + 1, now, scope, lexpected,
                     manifest.ceiling.value),
                )
                if int(getattr(c, "rowcount", 0) or 0) != 1:
                    self.db.rollback()
                    existing = self.idem_lookup(scope, idem_key)
                    if existing is not None:
                        if existing[0] == payload_hash:
                            return CommitResult(WriteOutcome.OK, version=existing[1])
                        return CommitResult(WriteOutcome.INVALID)
                    return CommitResult(WriteOutcome.CONFLICT)
                if approval_id:
                    c.execute(
                        "UPDATE t_context_approval SET state='consumed', updated_at=? "
                        "WHERE approval_id=? AND scope=? AND state='approved' "
                        "AND approver IS NOT NULL AND approver<>requester",
                        (now, approval_id, scope),
                    )
                    if int(getattr(c, "rowcount", 0) or 0) != 1:
                        self.db.rollback()
                        return CommitResult(WriteOutcome.DENIED)
                c.execute(
                    "INSERT INTO t_context_version (scope, version, ceiling, manifest_hash, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (scope, manifest.version, manifest.ceiling.value,
                     manifest_hash_value or manifest_hash(manifest), now),
                )
                self.sync_manifest_intervals(
                    c,
                    scope,
                    manifest.version,
                    expected_current,
                    artifacts=[
                        (
                            artifact.unit_key,
                            artifact.view.value,
                            artifact.visibility.value,
                            artifact.status.value,
                            artifact.content_hash,
                        )
                        for artifact in manifest.artifacts
                    ],
                    claims=[
                        (
                            claim.id,
                            claim.unit_key,
                            claim.state.value,
                            json.dumps(list(claim.evidence), ensure_ascii=False),
                        )
                        for claim in manifest.claims
                    ],
                    citations=[
                        (
                            citation.id,
                            citation.source_ref,
                            citation.source_hash,
                            1 if citation.verified else 0,
                        )
                        for citation in manifest.citations
                    ],
                    edges=[(edge.src, edge.rel, edge.dst) for edge in manifest.edges],
                )
                c.execute(
                    "INSERT INTO t_context_idem (scope, idem_key, payload_hash, version, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (scope, idem_key, payload_hash, manifest.version, now),
                )
                if redaction is not None:
                    c.execute(
                        "INSERT INTO t_context_redaction "
                        "(id, scope, content_hash, action, reason, approval_id, actor, version, created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            _id(),
                            scope,
                            redaction.hash,
                            redaction.action.value,
                            redaction.reason,
                            redaction.approval_id,
                            redaction.actor,
                            redaction.version,
                            now,
                        ),
                    )
                c.execute(
                    "INSERT INTO t_context_audit "
                    "(id, scope, actor, action, purpose, base_version, new_version, idem_key, outcome, approval_id, reason, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        _id(),
                        scope,
                        audit.actor,
                        audit.action.value,
                        audit.purpose,
                        audit.base_version,
                        manifest.version,
                        audit.idem_key,
                        AuditOutcome.SUCCEEDED.value,
                        audit.approval_id,
                        audit.reason,
                        now,
                    ),
                )
                self.db.commit()
                self._invalidate_search_stats(scope)
                if redaction is not None:
                    self._invalidate_redaction_cache(scope)
                return CommitResult(WriteOutcome.OK, version=manifest.version)
            except Exception as exc:
                self.db.rollback()
                if isinstance(exc, _IntervalStateConflict):
                    return CommitResult(WriteOutcome.CONFLICT, detail="interval state corrupt")
                if _is_unique_conflict(exc):
                    existing = self.idem_lookup(scope, idem_key)
                    if existing is not None:
                        if existing[0] == payload_hash:
                            return CommitResult(WriteOutcome.OK, version=existing[1])
                        return CommitResult(WriteOutcome.INVALID)
                raise
            finally:
                c.close()

    def audit_append(self, event: AuditEvent) -> None:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "INSERT INTO t_context_audit "
                    "(id, scope, actor, action, purpose, base_version, new_version, idem_key, outcome, approval_id, reason, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        _id(),
                        event.scope,
                        event.actor,
                        event.action.value,
                        event.purpose,
                        event.base_version,
                        event.new_version,
                        event.idem_key,
                        event.outcome.value,
                        event.approval_id,
                        event.reason,
                        now,
                    ),
                )
                self.db.commit()
            finally:
                c.close()

    def audit_list(self, scope: str, limit: int) -> list[AuditEvent]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT actor, action, scope, purpose, base_version, new_version, idem_key, outcome, approval_id, reason "
                "FROM t_context_audit WHERE scope=? ORDER BY created_at DESC, id DESC LIMIT ?",
                (scope, int(limit)),
            )
            return [
                AuditEvent(
                    actor=str(row[0]),
                    action=WriteOp(str(row[1])),
                    scope=str(row[2]),
                    purpose=str(row[3] or ""),
                    base_version=int(row[4]) if row[4] is not None else None,
                    new_version=int(row[5]) if row[5] is not None else None,
                    idem_key=str(row[6]) if row[6] is not None else None,
                    outcome=AuditOutcome(str(row[7])),
                    approval_id=str(row[8]) if row[8] is not None else None,
                    reason=str(row[9] or ""),
                )
                for row in (c.fetchall() or [])
            ]
        finally:
            c.close()

    @staticmethod
    def _access_rows(events: list[AccessEvent]) -> list[tuple]:
        now = _now()
        return [
            (
                _id(),
                event.scope,
                event.actor,
                event.operation.value,
                event.purpose,
                event.version,
                event.outcome.value,
                event.unit_key,
                event.view,
                event.query,
                int(event.result_count or 0),
                event.content_hash,
                now,
            )
            for event in events
        ]

    def _write_access_rows(self, rows: list[tuple]) -> None:
        if not rows:
            return
        with self.lock:
            c = self._cursor()
            try:
                c.executemany(
                    "INSERT INTO t_context_access "
                    "(id, scope, actor, operation, purpose, version, outcome, unit_key, view, query, result_count, content_hash, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    rows,
                )
                self.db.commit()
            finally:
                c.close()

    def _cancel_access_timer_locked(self) -> None:
        if self._access_timer is not None:
            self._access_timer.cancel()
            self._access_timer = None

    def _schedule_access_timer_locked(self) -> None:
        if self.access_flush_interval <= 0 or not self._access_buffer:
            return
        if self._access_timer is not None:
            return
        timer = threading.Timer(self.access_flush_interval, self._on_access_timer)
        timer.daemon = True
        timer.name = "context-access-flush"
        self._access_timer = timer
        timer.start()

    def _on_access_timer(self) -> None:
        with self._access_buffer_lock:
            self._access_timer = None
            if not self._access_buffer:
                return
            rows, self._access_buffer = self._access_buffer, []
            self._access_buffer_since = time.monotonic()
        self._flush_access_rows(rows)

    def _flush_access_rows(self, rows: list[tuple]) -> bool:
        if not rows:
            return True
        try:
            self._write_access_rows(rows)
            return True
        except Exception as exc:
            log.warning(
                f"context access ledger batch flush failed rows={len(rows)}: {exc}")
            with self._access_buffer_lock:
                self._access_buffer = rows + self._access_buffer
                if len(self._access_buffer) > self.access_buffer_max:
                    dropped = len(self._access_buffer) - self.access_buffer_max
                    self._access_buffer = self._access_buffer[-self.access_buffer_max:]
                    log.warning(
                        f"context access ledger buffer over cap, dropped={dropped}")
                self._schedule_access_timer_locked()
            return False

    def access_append(self, event: AccessEvent) -> None:
        row = self._access_rows([event])[0]
        due = False
        with self._access_buffer_lock:
            if not self._access_buffer:
                self._access_buffer_since = time.monotonic()
            self._access_buffer.append(row)
            due = (
                len(self._access_buffer) >= self.access_flush_threshold
                or (self.access_flush_interval > 0
                    and time.monotonic() - self._access_buffer_since >= self.access_flush_interval)
            )
            if due:
                self._cancel_access_timer_locked()
                rows, self._access_buffer = self._access_buffer, []
                self._access_buffer_since = time.monotonic()
            else:
                self._schedule_access_timer_locked()
        if due:
            self._flush_access_rows(rows)

    def flush_access(self) -> None:
        with self._access_buffer_lock:
            self._cancel_access_timer_locked()
            rows, self._access_buffer = self._access_buffer, []
            self._access_buffer_since = time.monotonic()
        self._flush_access_rows(rows)

    def access_list(self, scope: str, limit: int) -> list[AccessEvent]:
        self.flush_access()
        c = self._cursor()
        try:
            c.execute(
                "SELECT actor, operation, scope, purpose, version, outcome, unit_key, view, query, result_count, content_hash "
                "FROM t_context_access WHERE scope=? ORDER BY created_at DESC, id DESC LIMIT ?",
                (scope, int(limit)),
            )
            return [
                AccessEvent(
                    actor=str(row[0]),
                    operation=ReadOp(str(row[1])),
                    scope=str(row[2]),
                    purpose=str(row[3] or ""),
                    version=int(row[4]) if row[4] is not None else None,
                    outcome=AccessOutcome(str(row[5])),
                    unit_key=str(row[6] or ""),
                    view=str(row[7] or ""),
                    query=str(row[8] or ""),
                    result_count=int(row[9] or 0),
                    content_hash=str(row[10] or ""),
                )
                for row in (c.fetchall() or [])
            ]
        finally:
            c.close()

    def approval_get(self, approval_id: str) -> Optional[Approval]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT approval_id, action, scope, target_hash, requester, approver, state "
                "FROM t_context_approval WHERE approval_id=?",
                (approval_id,),
            )
            row = c.fetchone()
            if not row:
                return None
            return Approval(
                id=str(row[0]),
                action=WriteOp(str(row[1])),
                scope=str(row[2]),
                target_hash=str(row[3]),
                requester=str(row[4]),
                approver=str(row[5]) if row[5] is not None else None,
                state=ApprovalState(str(row[6])),
            )
        finally:
            c.close()

    def approval_insert(self, approval: Approval) -> bool:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "INSERT OR IGNORE INTO t_context_approval "
                    "(approval_id, scope, action, target_hash, requester, approver, state, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        approval.id,
                        approval.scope,
                        approval.action.value,
                        approval.target_hash,
                        approval.requester,
                        approval.approver,
                        approval.state.value,
                        now,
                        now,
                    ),
                )
                inserted = int(getattr(c, "rowcount", 0) or 0) > 0
                self.db.commit()
                return inserted
            finally:
                c.close()

    def approval_update(self, approval: Approval, expected_state: str) -> bool:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "UPDATE t_context_approval SET approver=?, state=?, updated_at=? "
                    "WHERE approval_id=? AND state=?",
                    (approval.approver, approval.state.value, now, approval.id, expected_state),
                )
                changed = int(getattr(c, "rowcount", 0) or 0) > 0
                self.db.commit()
                return changed
            finally:
                c.close()

    def approval_next_id(self) -> str:
        return _id()

    def _invalidate_redaction_cache(self, scope: str) -> None:
        with self._redaction_cache_lock:
            self._redaction_cache.pop(scope, None)

    def redactions_active(self, scope: str) -> set[str]:
        now = time.monotonic()
        if self.redaction_cache_ttl > 0:
            with self._redaction_cache_lock:
                entry = self._redaction_cache.get(scope)
                if entry is not None:
                    if entry[0] > now:
                        return set(entry[1])
                    self._redaction_cache.pop(scope, None)
        c = self._cursor()
        try:
            c.execute(
                "SELECT content_hash, action FROM t_context_redaction WHERE scope=? "
                "ORDER BY created_at, id",
                (scope,),
            )
            active: set[str] = set()
            for row in c.fetchall() or []:
                hash_value = str(row[0])
                if str(row[1]) == RedactionAction.REDACT.value:
                    active.add(hash_value)
                else:
                    active.discard(hash_value)
            if self.redaction_cache_ttl > 0:
                expires = time.monotonic() + self.redaction_cache_ttl
                with self._redaction_cache_lock:
                    stale = [key for key, (expires_at, _) in self._redaction_cache.items()
                             if expires_at <= now]
                    for key in stale:
                        self._redaction_cache.pop(key, None)
                    if scope not in self._redaction_cache and len(self._redaction_cache) >= self.redaction_cache_max:
                        oldest = min(self._redaction_cache,
                                     key=lambda key: self._redaction_cache[key][0])
                        self._redaction_cache.pop(oldest, None)
                    self._redaction_cache[scope] = (expires, set(active))
            return active
        finally:
            c.close()

    def redaction_records(self, scope: str) -> list[RedactionRecord]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT content_hash, action, reason, approval_id, actor, version "
                "FROM t_context_redaction WHERE scope=? ORDER BY created_at, id",
                (scope,),
            )
            return [
                RedactionRecord(
                    hash=str(row[0]),
                    action=RedactionAction(str(row[1])),
                    reason=str(row[2] or ""),
                    approval_id=str(row[3] or ""),
                    actor=str(row[4] or ""),
                    version=int(row[5] or 0),
                )
                for row in (c.fetchall() or [])
            ]
        finally:
            c.close()

    def source_hash_get(self, scope: str, unit_key: str) -> str:
        c = self._cursor()
        try:
            c.execute(
                "SELECT source_hash FROM t_context_source_hash WHERE scope=? AND unit_key=?",
                (scope, unit_key),
            )
            row = c.fetchone()
            return str(row[0] or "") if row else ""
        finally:
            c.close()

    def source_hash_set(self, scope: str, unit_key: str, value: str) -> None:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "INSERT OR REPLACE INTO t_context_source_hash "
                    "(scope, unit_key, source_hash, updated_at) VALUES (?,?,?,?)",
                    (scope, unit_key, value, now),
                )
                self.db.commit()
            finally:
                c.close()

    def job_enqueue(self, scope: str, kind: str, unit_key: str, source_ref: str, force: bool) -> str:
        now = _now()
        job_id = _id()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "INSERT INTO t_context_job "
                    "(id, scope, kind, unit_key, source_ref, force_flag, state, attempts, next_retry_at, "
                    "lease_until, source_hash, result_json, last_error, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,'pending',0,0,NULL,'','','',?,?) "
                    "ON CONFLICT(scope, kind, unit_key) DO UPDATE SET "
                    "source_ref=excluded.source_ref, force_flag=excluded.force_flag, state='pending', "
                    "attempts=0, next_retry_at=0, lease_until=NULL, last_error='', updated_at=excluded.updated_at",
                    (
                        job_id,
                        scope,
                        kind,
                        unit_key,
                        source_ref,
                        1 if force else 0,
                        now,
                        now,
                    ),
                )
                self.db.commit()
            finally:
                c.close()
        return self._find_job(scope, kind, unit_key) or job_id

    def _find_job(self, scope: str, kind: str, unit_key: str) -> str:
        c = self._cursor()
        try:
            c.execute(
                "SELECT id FROM t_context_job WHERE scope=? AND kind=? AND unit_key=? "
                "ORDER BY created_at DESC LIMIT 1",
                (scope, kind, unit_key),
            )
            row = c.fetchone()
            return str(row[0]) if row else ""
        finally:
            c.close()

    def job_claim_due(self, limit: int, lease_seconds: float) -> list[dict]:
        now_epoch = time.time()
        now = _now()
        claimed: list[dict] = []
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "SELECT id, scope, kind, unit_key, source_ref, force_flag, attempts, source_hash, result_json "
                    "FROM t_context_job WHERE state='pending' AND next_retry_at<=? "
                    "ORDER BY next_retry_at, created_at LIMIT ?",
                    (now_epoch, int(limit)),
                )
                rows = c.fetchall() or []
                for row in rows:
                    job_id = str(row[0])
                    c.execute(
                        "UPDATE t_context_job SET state='leased', attempts=attempts+1, "
                        "lease_until=?, updated_at=? WHERE id=? AND state='pending'",
                        (now_epoch + lease_seconds, now, job_id),
                    )
                    if int(getattr(c, "rowcount", 0) or 0) == 1:
                        claimed.append({
                            "id": job_id,
                            "scope": str(row[1]),
                            "kind": str(row[2]),
                            "unit_key": str(row[3]),
                            "source_ref": str(row[4]),
                            "force": bool(int(row[5] or 0)),
                            "attempts": int(row[6] or 0) + 1,
                        })
                self.db.commit()
            finally:
                c.close()
        return claimed

    def job_ready(self, job_id: str, source_hash: str, result_json: str) -> bool:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "UPDATE t_context_job SET state='ready', source_hash=?, result_json=?, "
                    "last_error='', updated_at=? WHERE id=? AND state='leased'",
                    (source_hash, result_json, now, job_id),
                )
                changed = int(getattr(c, "rowcount", 0) or 0) == 1
                self.db.commit()
                return changed
            finally:
                c.close()

    def job_complete(self, job_id: str, version: int) -> None:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "UPDATE t_context_job SET state='done', updated_at=? WHERE id=?",
                    (now, job_id),
                )
                self.db.commit()
            finally:
                c.close()

    def job_fail(self, job_id: str, error: str, attempts: int, retry_at: float, permanent: bool = False) -> None:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "UPDATE t_context_job SET state=?, next_retry_at=?, last_error=?, updated_at=? WHERE id=?",
                    (
                        "permanent_failure" if permanent else "pending",
                        retry_at,
                        str(error or "")[:1000],
                        now,
                        job_id,
                    ),
                )
                self.db.commit()
            finally:
                c.close()

    def job_list_ready(self, limit: int = 32) -> list[dict]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT id, scope, kind, unit_key, source_ref, source_hash, result_json, attempts "
                "FROM t_context_job WHERE state='ready' ORDER BY updated_at LIMIT ?",
                (int(limit),),
            )
            return [
                {
                    "id": str(row[0]),
                    "scope": str(row[1]),
                    "kind": str(row[2]),
                    "unit_key": str(row[3]),
                    "source_ref": str(row[4]),
                    "source_hash": str(row[5] or ""),
                    "result_json": str(row[6] or ""),
                    "attempts": int(row[7] or 1),
                }
                for row in (c.fetchall() or [])
            ]
        finally:
            c.close()

    def job_reclaim_expired(self, max_attempts: int = 0) -> int:
        now_epoch = time.time()
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                if max_attempts and max_attempts > 0:
                    c.execute(
                        "UPDATE t_context_job SET state='permanent_failure', lease_until=NULL, "
                        "last_error='lease expired', updated_at=? "
                        "WHERE state='leased' AND lease_until IS NOT NULL AND lease_until<? AND attempts>=?",
                        (now, now_epoch, int(max_attempts)),
                    )
                c.execute(
                    "UPDATE t_context_job SET state='pending', next_retry_at=?, lease_until=NULL, updated_at=? "
                    "WHERE state='leased' AND lease_until IS NOT NULL AND lease_until<?",
                    (now_epoch, now, now_epoch),
                )
                changed = int(getattr(c, "rowcount", 0) or 0)
                self.db.commit()
                return changed
            finally:
                c.close()

    def job_ready_list(self, limit: int) -> list[dict]:
        return self.job_list_ready(limit)

    def job_mark_ready(self, job_id: str, source_hash: str, result_json: str) -> None:
        self.job_ready(job_id, source_hash, result_json)

    def delivery_claim_due(self, limit: int, lease_seconds: float = 60.0) -> list[dict]:
        now_epoch = time.time()
        now = _now()
        claimed: list[dict] = []
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "SELECT id, scope, provider, delivery_id, event_header, payload_json, attempts "
                    "FROM t_context_delivery WHERE state='pending' AND next_retry_at<=? "
                    "ORDER BY created_at LIMIT ?",
                    (now_epoch, int(limit)),
                )
                for row in c.fetchall() or []:
                    c.execute(
                        "UPDATE t_context_delivery SET state='processing', attempts=attempts+1, "
                        "lease_until=?, updated_at=? WHERE id=? AND state='pending'",
                        (now_epoch + lease_seconds, now, str(row[0])),
                    )
                    if int(getattr(c, "rowcount", 0) or 0) == 1:
                        claimed.append({"id": str(row[0]), "scope": str(row[1]), "provider": str(row[2]),
                                        "delivery_id": str(row[3]), "event_header": str(row[4]),
                                        "payload_json": str(row[5] or ""), "attempts": int(row[6] or 0) + 1})
                self.db.commit()
            finally:
                c.close()
        return claimed

    def delivery_reclaim_expired(self, max_attempts: int = 0) -> int:
        now_epoch = time.time()
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                if max_attempts and max_attempts > 0:
                    c.execute(
                        "UPDATE t_context_delivery SET state='permanent_failure', lease_until=NULL, updated_at=? "
                        "WHERE state='processing' AND lease_until IS NOT NULL AND lease_until<? AND attempts>=?",
                        (now, now_epoch, int(max_attempts)),
                    )
                c.execute(
                    "UPDATE t_context_delivery SET state='pending', next_retry_at=?, lease_until=NULL, updated_at=? "
                    "WHERE state='processing' AND lease_until IS NOT NULL AND lease_until<?",
                    (now_epoch, now, now_epoch),
                )
                changed = int(getattr(c, "rowcount", 0) or 0)
                self.db.commit()
                return changed
            finally:
                c.close()

    def delivery_complete(self, delivery_id: str) -> None:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "UPDATE t_context_delivery SET state='done', lease_until=NULL, updated_at=? WHERE id=?",
                    (now, delivery_id),
                )
                self.db.commit()
            finally:
                c.close()

    def delivery_fail(self, delivery_id: str, error: str, retry_at: float, max_attempts: int = 0) -> None:
        from src.kernel.config import log
        log.warning(f"context delivery {delivery_id} failed: {str(error or '')[:500]}")
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute("SELECT attempts FROM t_context_delivery WHERE id=?", (delivery_id,))
                row = c.fetchone()
                attempts = int(row[0] or 0) if row else 0
                permanent = bool(max_attempts and max_attempts > 0 and attempts >= max_attempts)
                c.execute(
                    "UPDATE t_context_delivery SET state=?, next_retry_at=?, lease_until=NULL, updated_at=? "
                    "WHERE id=? AND state='processing'",
                    ("permanent_failure" if permanent else "pending", retry_at, now, delivery_id),
                )
                self.db.commit()
            finally:
                c.close()

    def purge_terminal(self, older_than: float) -> dict:
        self.flush_access()
        cutoff = time.time() - float(older_than)
        cutoff_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(cutoff))
        removed = {}
        with self.lock:
            c = self._cursor()
            try:
                for table, state_col, time_col, states in (
                    ("t_context_job", "state", "updated_at", ("done", "permanent_failure")),
                    ("t_context_delivery", "state", "created_at", ("done", "permanent_failure")),
                ):
                    marks = ",".join("?" for _ in states)
                    c.execute(
                        f"DELETE FROM {table} WHERE {state_col} IN ({marks}) AND {time_col}<?",
                        (*states, cutoff_ts),
                    )
                    removed[table] = int(getattr(c, "rowcount", 0) or 0)
                c.execute(
                    "DELETE FROM t_context_staged WHERE created_at<?",
                    (cutoff_ts,),
                )
                removed["t_context_staged"] = int(getattr(c, "rowcount", 0) or 0)
                c.execute(
                    "DELETE FROM t_context_access WHERE created_at<?",
                    (cutoff_ts,),
                )
                removed["t_context_access"] = int(getattr(c, "rowcount", 0) or 0)
                stale_refs = (
                    "content_hash NOT IN (SELECT DISTINCT content_hash FROM t_context_manifest_artifact) "
                    "AND content_hash NOT IN (SELECT DISTINCT content_hash FROM t_context_staged) "
                    "AND content_hash NOT IN (SELECT DISTINCT source_hash FROM t_context_manifest_citation)"
                )
                c.execute(f"SELECT content_hash FROM t_context_content WHERE {stale_refs}")
                stale_hashes = [str(row[0]) for row in (c.fetchall() or [])]
                c.execute(f"DELETE FROM t_context_content WHERE {stale_refs}")
                removed["t_context_content"] = int(getattr(c, "rowcount", 0) or 0)
                removed["content_hashes"] = stale_hashes
                c.execute(f"DELETE FROM t_context_search_term WHERE {stale_refs}")
                removed["t_context_search_term"] = int(getattr(c, "rowcount", 0) or 0)
                c.execute(f"DELETE FROM t_context_search_doc WHERE {stale_refs}")
                removed["t_context_search_doc"] = int(getattr(c, "rowcount", 0) or 0)
                self.db.commit()
            finally:
                c.close()
        self._invalidate_search_stats()
        return removed

    def delivery_enqueue(self, scope: str, provider: str, delivery_id: str, event_header: str, payload_json: str) -> bool:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "INSERT OR IGNORE INTO t_context_delivery "
                    "(id, scope, provider, delivery_id, event_header, payload_json, state, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,'pending',?,?)",
                    (_id(), scope, provider, delivery_id, event_header, payload_json, now, now),
                )
                inserted = int(getattr(c, "rowcount", 0) or 0) > 0
                self.db.commit()
                return inserted
            finally:
                c.close()