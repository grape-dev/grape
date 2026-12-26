from __future__ import annotations

import base64
import json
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
    ViewRole,
    Visibility,
    WriteOp,
)
from src.domains.context.aci.rules import manifest_hash
from src.domains.context.core.ports import CommitResult


from src.domains.mgmt.schema_ddl import _CONTEXT_DDL as DDL, _CONTEXT_INDEXES as INDEXES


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


def _row_dict(cursor, row) -> dict:
    names = [d[0] for d in (cursor.description or [])]
    return {name: row[i] for i, name in enumerate(names)}


class DbContextStore:
    def __init__(self, db=None, lock=None) -> None:
        if db is None or lock is None:
            db, lock = db_pair("mgmt")
        self.db = db
        self.lock = lock

    def _cursor(self):
        return self.db.cursor()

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
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "UPDATE t_context_scope SET ceiling=?, updated_at=? WHERE scope=?",
                    (ceiling.value, now, scope),
                )
                changed = int(getattr(c, "rowcount", 0) or 0) > 0
                self.db.commit()
                return changed
            finally:
                c.close()

    def version_ceiling(self, scope: str, version: int) -> Optional[Visibility]:
        c = self._cursor()
        try:
            c.execute("SELECT ceiling FROM t_context_version WHERE scope=? AND version=?", (scope, version))
            row = c.fetchone()
            return Visibility(str(row[0])) if row else None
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
            role=ViewRole(str(row[1])),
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
            "SELECT unit_key, role, visibility, status, content_hash FROM t_context_artifact "
            "WHERE scope=? AND version=? ORDER BY unit_key, role",
            (scope, version),
        )
        return [self._artifact_from_row(row) for row in (c.fetchall() or [])]

    def get_artifact(self, scope: str, version: int, unit_key: str, role: str) -> Optional[Artifact]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT unit_key, role, visibility, status, content_hash FROM t_context_artifact "
                "WHERE scope=? AND version=? AND unit_key=? AND role=?",
                (scope, version, unit_key, role),
            )
            row = c.fetchone()
            return self._artifact_from_row(row) if row else None
        finally:
            c.close()

    def search_artifacts(self, scope: str, version: int, query: str, limit: int) -> list[Artifact]:
        limit = int(limit)
        if limit <= 0:
            return []
        c = self._cursor()
        try:
            q = str(query or "").strip()
            if not q:
                c.execute(
                    "SELECT unit_key, role, visibility, status, content_hash FROM t_context_artifact "
                    "WHERE scope=? AND version=? AND status='active' ORDER BY unit_key, role LIMIT ?",
                    (scope, version, limit),
                )
                return [self._artifact_from_row(row) for row in (c.fetchall() or [])]
            escaped = _escape_like(q)
            prefix = f"{escaped}%"
            c.execute(
                "SELECT unit_key, role, visibility, status, content_hash FROM t_context_artifact "
                "WHERE scope=? AND version=? AND status='active' "
                "AND (unit_key=? OR unit_key LIKE ? ESCAPE '!') "
                "ORDER BY unit_key, role LIMIT ?",
                (scope, version, q, prefix, limit),
            )
            return [self._artifact_from_row(row) for row in (c.fetchall() or [])]
        finally:
            c.close()

    def search_candidates(self, scope: str, version: int, limit: int) -> list[Artifact]:
        limit = int(limit)
        if limit <= 0:
            return []
        c = self._cursor()
        try:
            c.execute(
                "SELECT unit_key, role, visibility, status, content_hash FROM t_context_artifact "
                "WHERE scope=? AND version=? AND status='active' ORDER BY unit_key, role LIMIT ?",
                (scope, version, limit),
            )
            return [self._artifact_from_row(row) for row in (c.fetchall() or [])]
        finally:
            c.close()

    def _claims(self, c, scope: str, version: int) -> list[Claim]:
        c.execute(
            "SELECT claim_id, state, evidence_json FROM t_context_claim "
            "WHERE scope=? AND version=? ORDER BY claim_id",
            (scope, version),
        )
        out: list[Claim] = []
        for row in c.fetchall() or []:
            try:
                evidence = tuple(str(x) for x in (json.loads(row[2] or "[]") or []))
            except Exception:
                evidence = ()
            out.append(Claim(id=str(row[0]), state=ClaimState(str(row[1])), evidence=evidence))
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
                "SELECT claim_id, state, evidence_json FROM t_context_claim "
                "WHERE scope=? AND version=? AND evidence_json LIKE ? ESCAPE '!' ORDER BY claim_id",
                (scope, version, f"%{_escape_like(unit_key)}%"),
            )
            out: list[Claim] = []
            for row in c.fetchall() or []:
                try:
                    evidence = tuple(str(x) for x in (json.loads(row[2] or "[]") or []))
                except Exception:
                    evidence = ()
                out.append(Claim(id=str(row[0]), state=ClaimState(str(row[1])), evidence=evidence))
        finally:
            c.close()
        token = f":{unit_key}"
        return [claim for claim in out if any(token in ev or ev.endswith(f":{unit_key}") for ev in claim.evidence)]

    def _citations(self, c, scope: str, version: int) -> list[Citation]:
        c.execute(
            "SELECT citation_id, source_ref, source_hash, verified FROM t_context_citation "
            "WHERE scope=? AND version=? ORDER BY citation_id",
            (scope, version),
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
                "SELECT citation_id, source_ref, source_hash, verified FROM t_context_citation "
                f"WHERE scope=? AND version=? AND citation_id IN ({marks}) ORDER BY citation_id",
                (scope, version, *wanted),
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
            "SELECT src, rel, dst FROM t_context_edge WHERE scope=? AND version=? ORDER BY src, rel, dst",
            (scope, version),
        )
        return [Edge(src=str(row[0]), rel=str(row[1]), dst=str(row[2])) for row in (c.fetchall() or [])]

    def edges_from(self, scope: str, version: int, src: str) -> list[Edge]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT src, rel, dst FROM t_context_edge WHERE scope=? AND version=? AND src=? ORDER BY rel, dst",
                (scope, version, src),
            )
            return [Edge(src=str(row[0]), rel=str(row[1]), dst=str(row[2])) for row in (c.fetchall() or [])]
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
                self.db.commit()
            finally:
                c.close()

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
                self.db.commit()
            finally:
                c.close()

    def contents_present(self, hashes: list[str]) -> set[str]:
        wanted = sorted({str(h) for h in hashes if h})
        if not wanted:
            return set()
        found: set[str] = set()
        c = self._cursor()
        try:
            for i in range(0, len(wanted), 200):
                chunk = wanted[i:i + 200]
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
                except Exception:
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
                "SELECT 1 FROM t_context_artifact WHERE scope=? AND content_hash=? LIMIT 1",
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
            for i in range(0, len(wanted), 200):
                chunk = wanted[i:i + 200]
                marks = ",".join("?" for _ in chunk)
                c.execute(
                    f"SELECT content_hash FROM t_context_staged WHERE scope=? AND content_hash IN ({marks})",
                    (scope, *chunk),
                )
                found.update(str(row[0]) for row in (c.fetchall() or []))
                c.execute(
                    f"SELECT DISTINCT content_hash FROM t_context_artifact "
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

    def commit_publish(
        self,
        *,
        scope: str,
        expected_current: Optional[int],
        manifest: Manifest,
        idem_key: str,
        payload_hash: str,
        audit: AuditEvent,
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
                    "WHERE scope=? AND COALESCE(current_version,-1)=?",
                    (manifest.version, manifest.version + 1, now, scope, lexpected),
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
                    (scope, manifest.version, manifest.ceiling.value, manifest_hash(manifest), now),
                )
                for artifact in manifest.artifacts:
                    c.execute(
                        "INSERT INTO t_context_artifact "
                        "(scope, version, unit_key, role, visibility, status, content_hash) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (
                            scope,
                            manifest.version,
                            artifact.unit_key,
                            artifact.role.value,
                            artifact.visibility.value,
                            artifact.status.value,
                            artifact.content_hash,
                        ),
                    )
                for claim in manifest.claims:
                    c.execute(
                        "INSERT INTO t_context_claim (scope, version, claim_id, state, evidence_json) "
                        "VALUES (?,?,?,?,?)",
                        (
                            scope,
                            manifest.version,
                            claim.id,
                            claim.state.value,
                            json.dumps(list(claim.evidence), ensure_ascii=False),
                        ),
                    )
                for citation in manifest.citations:
                    c.execute(
                        "INSERT INTO t_context_citation "
                        "(scope, version, citation_id, source_ref, source_hash, verified) "
                        "VALUES (?,?,?,?,?,?)",
                        (
                            scope,
                            manifest.version,
                            citation.id,
                            citation.source_ref,
                            citation.source_hash,
                            1 if citation.verified else 0,
                        ),
                    )
                for edge in manifest.edges:
                    c.execute(
                        "INSERT INTO t_context_edge (scope, version, src, rel, dst) VALUES (?,?,?,?,?)",
                        (scope, manifest.version, edge.src, edge.rel, edge.dst),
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
                return CommitResult(WriteOutcome.OK, version=manifest.version)
            except Exception as exc:
                self.db.rollback()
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

    def access_append(self, event: AccessEvent) -> None:
        now = _now()
        with self.lock:
            c = self._cursor()
            try:
                c.execute(
                    "INSERT INTO t_context_access "
                    "(id, scope, actor, operation, purpose, version, outcome, unit_key, role, query, result_count, content_hash, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        _id(),
                        event.scope,
                        event.actor,
                        event.operation.value,
                        event.purpose,
                        event.version,
                        event.outcome.value,
                        event.unit_key,
                        event.role,
                        event.query,
                        int(event.result_count or 0),
                        event.content_hash,
                        now,
                    ),
                )
                self.db.commit()
            finally:
                c.close()

    def access_list(self, scope: str, limit: int) -> list[AccessEvent]:
        c = self._cursor()
        try:
            c.execute(
                "SELECT actor, operation, scope, purpose, version, outcome, unit_key, role, query, result_count, content_hash "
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
                    role=str(row[7] or ""),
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

    def redactions_active(self, scope: str) -> set[str]:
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
                c.execute(
                    "DELETE FROM t_context_content WHERE content_hash NOT IN "
                    "(SELECT DISTINCT content_hash FROM t_context_artifact) "
                    "AND content_hash NOT IN "
                    "(SELECT DISTINCT content_hash FROM t_context_staged) "
                    "AND content_hash NOT IN "
                    "(SELECT DISTINCT source_hash FROM t_context_citation)",
                )
                removed["t_context_content"] = int(getattr(c, "rowcount", 0) or 0)
                self.db.commit()
            finally:
                c.close()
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