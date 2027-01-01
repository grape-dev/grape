from __future__ import annotations

import json
import logging
from dataclasses import replace

_ledger_log = logging.getLogger("devops-bot")

from ..aci import (
    ACI_SUPPORTED_VERSIONS,
    ACI_VERSION,
    AccessEvent,
    AccessOutcome,
    Approval,
    ApprovalState,
    Artifact,
    AuditEvent,
    AuditOutcome,
    Capabilities,
    Claim,
    Citation,
    ClaimState,
    CitedClaim,
    ContextKind,
    Envelope,
    Lifecycle,
    Manifest,
    NavigatedUnit,
    ProductionContribution,
    WriteOutcome,
    WriteResult,
    ReadOp,
    RedactionAction,
    RedactionRecord,
    SearchFilter,
    ScopeInfo,
    ScopeState,
    StagedContent,
    VerifyReport,
    Visibility,
    View,
    VersionChanges,
    WriteOp,
    approval_valid,
    authorized,
    content_hash,
    manifest_hash,
    merge_production,
    next_manifest,
    operation_payload_hash,
    redact_manifest,
    redact_manifest_many,
    restore_manifest,
    retire_manifest,
    update_claim_state,
    valid_for,
    visible_at,
    well_formed,
)
from .ports import BlobStore, ContextStore, Policy, SearchStatsCache
from ..aci.models import VISIBILITY_ORDER as VisibilityOrder
from ..domain.search import search_terms

_REPRESENTATIVE_VIEWS = (
    View.SUMMARY,
    View.OVERVIEW,
    View.INDEX,
    View.AGGREGATE,
    View.EVIDENCE,
    View.SOURCE,
)
_REPRESENTATIVE_VIEW_RANK = {
    view: index for index, view in enumerate(_REPRESENTATIVE_VIEWS)
}


class ContextError(RuntimeError):
    pass


class Denied(ContextError):
    pass


class Invalid(ContextError):
    pass


class ContextEngine:
    def __init__(
        self,
        store: ContextStore,
        blobs: BlobStore | None,
        policy: Policy,
        *,
        kinds: dict[str, ContextKind] | None = None,
        hcap: int = 2,
        max_budget: int = 32,
        max_search_limit: int = 64,
        search_key_overfetch: int = 2,
        search_content_overfetch: int = 4,
        search_expand_hops: int = 0,
        search_expand_terms: int = 8,
        search_term_limit: int = 16,
        search_expand_seed_artifacts: int = 4,
    ) -> None:
        self.store = store
        self.blobs = blobs
        self.policy = policy
        self.kinds = dict(kinds or {})
        self.hcap = hcap
        self.max_budget = max_budget
        self.max_search_limit = max_search_limit
        self.search_key_overfetch = max(1, int(search_key_overfetch))
        self.search_content_overfetch = max(1, int(search_content_overfetch))
        self.search_expand_hops = max(0, int(search_expand_hops))
        self.search_expand_terms = max(1, int(search_expand_terms))
        self.search_term_limit = max(1, int(search_term_limit))
        self.search_expand_seed_artifacts = max(1, int(search_expand_seed_artifacts))

    def capabilities(self) -> Capabilities:
        return Capabilities(
            api_version=ACI_VERSION,
            supported_versions=ACI_SUPPORTED_VERSIONS,
            hcap=self.hcap,
            max_budget=self.max_budget,
            max_search_limit=self.max_search_limit,
        )

    def _audit(
        self,
        env: Envelope,
        action: WriteOp,
        outcome: AuditOutcome,
        *,
        base: int | None = None,
        new_version: int | None = None,
        idem_key: str | None = None,
        approval_id: str | None = None,
        reason: str = "",
    ) -> None:
        self.store.audit_append(
            AuditEvent(
                actor=env.principal,
                action=action,
                scope=env.scope,
                purpose=env.purpose,
                base_version=base,
                new_version=new_version,
                idem_key=idem_key,
                outcome=outcome,
                approval_id=approval_id,
                reason=reason,
            )
        )

    def _access(
        self,
        env: Envelope,
        operation: ReadOp,
        outcome: AccessOutcome,
        *,
        version: int | None = None,
        unit_key: str = "",
        view: str = "",
        query: str = "",
        result_count: int = 0,
        content_hash: str = "",
    ) -> None:
        try:
            self.store.access_append(
                AccessEvent(
                    actor=env.principal,
                    operation=operation,
                    scope=env.scope,
                    purpose=env.purpose,
                    version=version,
                    outcome=outcome,
                    unit_key=unit_key or "",
                    view=view or "",
                    query=query or "",
                    result_count=int(result_count or 0),
                    content_hash=content_hash or "",
                )
            )
        except Exception as exc:
            _ledger_log.debug(f"context access ledger append skipped: {exc}")

    def _can_read_scope(self, env: Envelope, scope: str) -> bool:
        if env.scope != scope:
            return False
        return bool(self.policy.allows_read_scope(env, scope))

    def _can_write(self, env: Envelope, op: WriteOp, scope: str) -> bool:
        if env.scope != scope:
            return False
        return bool(self.policy.allows_write(env, op, scope))

    def _can_upload(self, env: Envelope, scope: str) -> bool:
        if env.scope != scope:
            return False
        return bool(self.policy.allows_upload(env, scope))

    def _can_review(self, env: Envelope, scope: str) -> bool:
        if env.scope != scope:
            return False
        return bool(self.policy.allows_review(env, scope))

    def _kind_owns(self, unit_key: str) -> bool:
        return any(kind.owns(unit_key) for kind in self.kinds.values())

    def resolve(self, env: Envelope) -> ScopeInfo | None:
        if not self._can_read_scope(env, env.scope):
            self._access(env, ReadOp.RESOLVE, AccessOutcome.NOT_FOUND)
            return None
        meta = self.store.get_scope_meta(env.scope)
        if meta is None:
            self._access(env, ReadOp.RESOLVE, AccessOutcome.NOT_FOUND)
            return None
        ceiling, current, _nxt = meta
        self._access(env, ReadOp.RESOLVE, AccessOutcome.FOUND, version=current)
        return ScopeInfo(
            scope=env.scope,
            ceiling=ceiling,
            current_version=current,
        )

    def _readable(self, env: Envelope, ceiling: Visibility, artifact: Artifact, redactions: set[str]) -> bool:
        return (
            artifact.status == Lifecycle.ACTIVE
            and artifact.content_hash not in redactions
            and authorized(env, env.scope, ceiling, artifact.visibility)
            and bool(self.policy.allows_read(env, artifact))
        )

    def _readable_from_artifacts(self, env: Envelope, ceiling: Visibility, artifacts: list[Artifact], redactions: set[str]) -> set[str]:
        return {
            artifact.unit_key
            for artifact in artifacts
            if self._readable(env, ceiling, artifact, redactions)
        }

    def _read_artifact(self, env: Envelope, version: int, unit_key: str, view: str) -> Artifact | None:
        if not self._can_read_scope(env, env.scope):
            return None
        try:
            view_value = View(view)
        except ValueError:
            return None
        state = self.store.get_artifact_read_state(
            env.scope, version, unit_key, view_value.value)
        if state is None:
            return None
        artifact, ceiling, redacted = state
        redactions = {artifact.content_hash} if redacted else set()
        if not self._readable(env, ceiling, artifact, redactions):
            return None
        return artifact

    def read(self, env: Envelope, version: int, unit_key: str, view: str) -> Artifact | None:
        artifact = self._read_artifact(env, version, unit_key, view)
        if artifact is None:
            self._access(env, ReadOp.READ, AccessOutcome.NOT_FOUND, version=version,
                         unit_key=unit_key, view=view)
            return None
        self._access(env, ReadOp.READ, AccessOutcome.FOUND, version=version,
                     unit_key=unit_key, view=view, result_count=1,
                     content_hash=artifact.content_hash)
        return artifact

    def read_with_content(
        self, env: Envelope, version: int, unit_key: str, view: str,
    ) -> tuple[Artifact, bytes] | None:
        artifact = self._read_artifact(env, version, unit_key, view)
        if artifact is None:
            self._access(env, ReadOp.READ, AccessOutcome.NOT_FOUND, version=version,
                         unit_key=unit_key, view=view)
            return None
        data = self._content(artifact.content_hash)
        if data is None or content_hash(data) != artifact.content_hash:
            self._access(env, ReadOp.READ, AccessOutcome.NOT_FOUND, version=version,
                         unit_key=unit_key, view=view)
            return None
        self._access(env, ReadOp.READ, AccessOutcome.FOUND, version=version,
                     unit_key=unit_key, view=view, result_count=1,
                     content_hash=artifact.content_hash)
        return artifact, data

    def _readable_visibilities(self, env: Envelope, ceiling: Visibility) -> list[Visibility]:
        allowed = [
            visibility
            for visibility in self.policy.readable_visibilities(env)
            if visible_at(visibility, ceiling) and visible_at(visibility, env.clearance)
        ]
        return sorted(set(allowed), key=lambda v: VisibilityOrder[v])

    def _search_artifacts(
        self,
        env: Envelope,
        version: int,
        query: str,
        limit: int,
        ceiling: Visibility,
        search_filter: SearchFilter | None = None,
    ) -> list[Artifact]:
        bounded = min(int(limit), self.max_search_limit)
        if bounded <= 0:
            return []
        redactions = self.store.redactions_active(env.scope)
        excluded_hashes = sorted(redactions)
        visibilities = self._readable_visibilities(env, ceiling)
        by_unit: dict[str, dict[str, Artifact]] = {}
        unit_order: list[str] = []
        seen_hashes: set[str] = set()
        exact_unit = ""

        def _collect(artifact: Artifact) -> None:
            if not self._readable(env, ceiling, artifact, redactions):
                return
            unit = artifact.unit_key
            views = by_unit.get(unit)
            if views is None:
                views = {}
                by_unit[unit] = views
                unit_order.append(unit)
            views.setdefault(artifact.view.value, artifact)
            seen_hashes.add(artifact.content_hash)

        def _result() -> list[Artifact]:
            out: list[Artifact] = []
            for unit in unit_order:
                views = by_unit[unit]
                ranked = sorted(
                    views.values(),
                    key=lambda a: (
                        _REPRESENTATIVE_VIEW_RANK.get(a.view, len(_REPRESENTATIVE_VIEWS)),
                        a.view.value,
                    ),
                )
                for artifact in (ranked if unit == exact_unit else ranked[:1]):
                    out.append(artifact)
                    if len(out) >= bounded:
                        return out
            return out

        def _complete() -> bool:
            return len(_result()) >= bounded

        fetch_limit = bounded * len(View) * self.search_key_overfetch
        matched = self.store.search_artifacts(
            env.scope, version, query or "", fetch_limit,
            visibilities=visibilities, exclude_hashes=excluded_hashes,
            search_filter=search_filter)
        q = str(query or "").strip()
        for artifact in matched:
            _collect(artifact)
            if q and artifact.unit_key == q and not exact_unit:
                exact_unit = q
        if _complete():
            return _result()

        if not q:
            return _result()
        terms = search_terms(q, limit=self.search_term_limit)
        if not terms:
            return _result()
        stats = SearchStatsCache()
        candidates = self.store.search_artifacts_by_terms(
            env.scope, version, terms,
            bounded * len(View) * self.search_content_overfetch, stats=stats,
            visibilities=visibilities, exclude_hashes=excluded_hashes,
            search_filter=search_filter)
        for artifact in candidates:
            _collect(artifact)
        if _complete():
            return _result()
        used_expand_terms: set[str] = set()
        for _hop in range(self.search_expand_hops):
            if _complete():
                break
            exclude_terms = sorted({*terms, *used_expand_terms})
            expand_terms = self._expanded_terms(
                env.scope, version, _result(), exclude_terms, stats)
            if not expand_terms:
                break
            used_expand_terms.update(expand_terms)
            expanded = self.store.search_artifacts_by_expanded_terms(
                env.scope, version, sorted(seen_hashes | redactions), expand_terms,
                bounded * len(View) * self.search_content_overfetch, stats=stats,
                visibilities=visibilities, search_filter=search_filter)
            before = len(by_unit)
            for artifact in expanded:
                _collect(artifact)
            if len(by_unit) == before:
                break
        return _result()

    def _expanded_terms(self, scope: str, version: int, artifacts: list[Artifact],
                        exclude_terms: list[str],
                        stats: SearchStatsCache | None = None) -> list[str]:
        seeds = artifacts[:self.search_expand_seed_artifacts]
        hashes = sorted({artifact.content_hash for artifact in seeds})
        if not hashes:
            return []
        return self.store.expand_terms(
            scope, version, hashes, exclude_terms, self.search_expand_terms, stats=stats)

    def search(
        self,
        env: Envelope,
        version: int,
        query: str,
        limit: int = 32,
        filter: SearchFilter | None = None,
    ) -> list[Artifact]:
        if int(limit) < 0:
            raise Invalid("limit must be non-negative")
        if not self._can_read_scope(env, env.scope):
            self._access(env, ReadOp.SEARCH, AccessOutcome.NOT_FOUND, version=version, query=query)
            return []
        ceiling = self.store.version_ceiling(env.scope, version)
        if ceiling is None:
            self._access(env, ReadOp.SEARCH, AccessOutcome.NOT_FOUND, version=version, query=query)
            return []
        result = self._search_artifacts(
            env, version, query, limit, ceiling, search_filter=filter)
        self._access(env, ReadOp.SEARCH,
                     AccessOutcome.FOUND if result else AccessOutcome.EMPTY,
                     version=version, query=query, result_count=len(result))
        return result

    def assemble(self, env: Envelope, version: int, budget: int) -> list[Artifact]:
        if int(budget) < 0:
            raise Invalid("budget must be non-negative")
        if not self._can_read_scope(env, env.scope):
            self._access(env, ReadOp.ASSEMBLE, AccessOutcome.NOT_FOUND, version=version)
            return []
        ceiling = self.store.version_ceiling(env.scope, version)
        if ceiling is None:
            self._access(env, ReadOp.ASSEMBLE, AccessOutcome.NOT_FOUND, version=version)
            return []
        bounded = min(int(budget), self.max_budget)
        items = self._search_artifacts(env, version, "", bounded, ceiling)[:max(0, bounded)] if bounded > 0 else []
        self._access(env, ReadOp.ASSEMBLE,
                     AccessOutcome.FOUND if items else AccessOutcome.EMPTY,
                     version=version, result_count=len(items))
        return items

    def navigate(
        self,
        env: Envelope,
        version: int,
        start: str,
        max_hops: int,
    ) -> list[NavigatedUnit]:
        hops = int(max_hops)
        if hops < 0:
            raise Invalid("max_hops must be non-negative")
        if hops > self.hcap:
            self._access(env, ReadOp.NAVIGATE, AccessOutcome.EMPTY, version=version,
                         unit_key=start, result_count=0)
            return []
        if not self._can_read_scope(env, env.scope):
            self._access(env, ReadOp.NAVIGATE, AccessOutcome.NOT_FOUND, version=version,
                         unit_key=start, result_count=0)
            return []
        ceiling = self.store.version_ceiling(env.scope, version)
        if ceiling is None:
            self._access(env, ReadOp.NAVIGATE, AccessOutcome.NOT_FOUND, version=version,
                         unit_key=start, result_count=0)
            return []
        redactions = self.store.redactions_active(env.scope)

        def _visible_units(units: list[str]) -> set[str]:
            artifacts = self.store.artifacts_for_units(env.scope, version, units)
            return self._readable_from_artifacts(env, ceiling, artifacts, redactions)

        if _visible_units([start]) == set():
            self._access(env, ReadOp.NAVIGATE, AccessOutcome.NOT_FOUND, version=version,
                         unit_key=start, result_count=0)
            return []
        frontier = {start}
        reached = {start}
        out: list[NavigatedUnit] = []
        for hop in range(hops + 1):
            for unit in sorted(reached):
                out.append(NavigatedUnit(unit_key=unit, hops=hop))
            if hop == hops:
                break
            candidates: set[str] = set()
            for edge in self.store.edges_from_sources(env.scope, version, sorted(frontier)):
                if edge.dst not in reached:
                    candidates.add(edge.dst)
            visible_next = _visible_units(sorted(candidates)) if candidates else set()
            frontier = visible_next - reached
            reached.update(frontier)
        self._access(env, ReadOp.NAVIGATE,
                     AccessOutcome.FOUND if out else AccessOutcome.EMPTY,
                     version=version, unit_key=start, result_count=len(out))
        return out

    def _evidence_statements(self, env: Envelope, version: int, unit_key: str) -> dict[str, str]:
        evidence = self._read_artifact(env, version, unit_key, View.EVIDENCE.value)
        if evidence is None:
            return {}
        data = self._content(evidence.content_hash)
        if data is None or content_hash(data) != evidence.content_hash:
            return {}
        try:
            document = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {}
        if not isinstance(document, dict):
            return {}
        items = document.get("claims")
        if not isinstance(items, list):
            items = document.get("knowledge")
        if not isinstance(items, list):
            return {}
        statements: dict[str, str] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            claim_id = str(item.get("id") or "")
            statement = item.get("statement")
            if claim_id and isinstance(statement, str) and statement.strip():
                statements[claim_id] = statement.strip()
        return statements

    def cite(self, env: Envelope, version: int, unit_key: str, view: str) -> list[CitedClaim] | None:
        artifact = self._read_artifact(env, version, unit_key, view)
        if artifact is None:
            self._access(env, ReadOp.CITE, AccessOutcome.NOT_FOUND, version=version,
                         unit_key=unit_key, view=view)
            return None
        claims = self.store.claims_for_unit(env.scope, version, unit_key)
        statements = self._evidence_statements(env, version, unit_key)
        evidence_ids = {ev for claim in claims for ev in claim.evidence}
        citations = {c.id: c for c in self.store.citations_by_ids(env.scope, version, evidence_ids)}
        result = [
            CitedClaim(
                claim=replace(claim, statement=statements.get(claim.id, "")),
                citations=tuple(citations[eid] for eid in claim.evidence if eid in citations),
            )
            for claim in claims
        ]
        self._access(env, ReadOp.CITE,
                     AccessOutcome.FOUND if result else AccessOutcome.EMPTY,
                     version=version, unit_key=unit_key, view=view,
                     result_count=len(result), content_hash=artifact.content_hash)
        return result

    def materialize(
        self,
        env: Envelope,
        version: int,
        unit_key: str,
        view: str,
        content_hash_value: str,
    ) -> bytes | None:
        artifact = self._read_artifact(env, version, unit_key, view)
        if artifact is None:
            self._access(env, ReadOp.MATERIALIZE, AccessOutcome.NOT_FOUND, version=version,
                         unit_key=unit_key, view=view, content_hash=content_hash_value)
            return None
        if artifact.content_hash != content_hash_value:
            self._access(env, ReadOp.MATERIALIZE, AccessOutcome.NOT_FOUND, version=version,
                         unit_key=unit_key, view=view, content_hash=content_hash_value)
            return None
        data = self._content(content_hash_value)
        if data is None:
            self._access(env, ReadOp.MATERIALIZE, AccessOutcome.NOT_FOUND, version=version,
                         unit_key=unit_key, view=view, content_hash=content_hash_value)
            return None
        if content_hash(data) != content_hash_value:
            self._access(env, ReadOp.MATERIALIZE, AccessOutcome.NOT_FOUND, version=version,
                         unit_key=unit_key, view=view, content_hash=content_hash_value)
            return None
        self._access(env, ReadOp.MATERIALIZE, AccessOutcome.FOUND, version=version,
                     unit_key=unit_key, view=view, content_hash=content_hash_value,
                     result_count=1)
        return data

    def _content(self, content_hash_value: str) -> bytes | None:
        if self.blobs is not None:
            data = self.blobs.get(content_hash_value)
            if data is not None:
                return data
        return self.store.content(content_hash_value)

    def _put_content(self, content_hash_value: str, data: bytes) -> None:
        if self.blobs is None:
            self.store.put_content(content_hash_value, data)
            return
        try:
            self.blobs.put(content_hash_value, data)
        except Exception as exc:
            _ledger_log.warning(
                f"context blob put failed hash={content_hash_value[:12]}, falling back to db: {exc}")
            self.store.put_content(content_hash_value, data)
            return
        self.store.put_content_ref(content_hash_value)

    def changes(self, env: Envelope, since_version: int) -> VersionChanges:
        if not self._can_read_scope(env, env.scope):
            self._access(env, ReadOp.CHANGES, AccessOutcome.NOT_FOUND)
            return VersionChanges(scope=env.scope, since_version=since_version, versions=())
        versions = tuple(self.store.versions(env.scope, since_version))
        self._access(env, ReadOp.CHANGES,
                     AccessOutcome.FOUND if versions else AccessOutcome.EMPTY,
                     version=versions[-1] if versions else None,
                     result_count=len(versions))
        return VersionChanges(
            scope=env.scope,
            since_version=since_version,
            versions=versions,
        )

    def stage_content(self, env: Envelope, data: bytes) -> StagedContent:
        return self.stage_contents(env, [data])[0]

    def stage_contents(self, env: Envelope, items: list[bytes]) -> list[StagedContent]:
        if not items:
            return []
        if not self._can_write(env, WriteOp.STAGE, env.scope):
            self._audit(env, WriteOp.STAGE, AuditOutcome.REFUSED)
            raise Denied("stage denied")
        return self._stage_payload(env, items)

    def _stage_payload(self, env: Envelope, items: list[bytes]) -> list[StagedContent]:
        max_bytes = self._max_content_bytes()
        encoded: list[tuple[str, bytes]] = []
        for data in items:
            if not isinstance(data, (bytes, bytearray)):
                self._audit(env, WriteOp.STAGE, AuditOutcome.INVALIDATED)
                raise Invalid("content must be bytes")
            raw = bytes(data)
            if max_bytes and len(raw) > max_bytes:
                self._audit(env, WriteOp.STAGE, AuditOutcome.INVALIDATED)
                raise Invalid("content too large")
            encoded.append((content_hash(raw), raw))
        unique: dict[str, bytes] = {}
        for hash_value, raw in encoded:
            unique.setdefault(hash_value, raw)
        present = set(self.store.contents_present(list(unique)))
        to_put: dict[str, bytes] = {h: raw for h, raw in unique.items() if h not in present}
        staged: dict[str, bool] = {}
        for hash_value, raw in to_put.items():
            self._put_content(hash_value, raw)
        self.store.index_content_terms(list(unique.items()))
        for hash_value in unique:
            inserted = self.store.stage(env.scope, hash_value, env.principal)
            staged[hash_value] = not inserted
        self._audit(env, WriteOp.STAGE, AuditOutcome.STAGED)
        return [
            StagedContent(
                content_hash=hash_value,
                scope=env.scope,
                principal=env.principal,
                duplicate=staged.get(hash_value, False),
            )
            for hash_value, _raw in encoded
        ]

    def _max_content_bytes(self) -> int:
        try:
            import os
            return max(0, int(os.environ.get("GRAPE_CONTEXT_MAX_CONTENT_BYTES", "4194304")))
        except ValueError:
            return 4194304

    def set_ceiling(self, env: Envelope, ceiling: Visibility) -> bool:
        if not self._can_review(env, env.scope):
            self._audit(env, WriteOp.SET_CEILING, AuditOutcome.REFUSED)
            return False
        result = self.store.set_ceiling_checked(env.scope, ceiling)
        if result == "missing":
            self._audit(env, WriteOp.SET_CEILING, AuditOutcome.INVALIDATED,
                        reason="scope missing")
            return False
        if result == "invalid":
            self._audit(env, WriteOp.SET_CEILING, AuditOutcome.INVALIDATED,
                        reason=f"ceiling below active artifact visibility: {ceiling.value}")
            raise Invalid("ceiling below artifact visibility in current version")
        if result != "ok":
            self._audit(env, WriteOp.SET_CEILING, AuditOutcome.CONFLICTED,
                        reason="ceiling update failed")
            return False
        self._audit(env, WriteOp.SET_CEILING, AuditOutcome.SUCCEEDED, reason=f"ceiling={ceiling.value}")
        return True

    def _scope_or_none(self, scope: str) -> ScopeState | None:
        meta = self.store.get_scope_meta(scope)
        if meta is None:
            return None
        ceiling, current, nxt = meta
        return ScopeState(
            scope=scope,
            ceiling=ceiling,
            current_version=current,
            next_version=nxt,
            redacted_hashes=tuple(sorted(self.store.redactions_active(scope))),
        )

    def _ensure_scope_for_publish(self, scope: str, ceiling: Visibility) -> ScopeState:
        return self.store.ensure_scope(scope, ceiling)

    def _publish_commit(
        self,
        env: Envelope,
        op: WriteOp,
        *,
        base: int | None,
        idem_key: str,
        payload_hash: str,
        candidate: Manifest,
        approval_id: str | None = None,
        redaction: RedactionRecord | None = None,
        reason: str = "",
        check_access: bool = True,
        current_manifest: Manifest | None = None,
        load_current_manifest: bool = True,
    ) -> WriteResult:
        if check_access and not self._can_write(env, op, env.scope):
            self._audit(env, op, AuditOutcome.REFUSED, base=base, idem_key=idem_key, approval_id=approval_id, reason=reason)
            return WriteResult(WriteOutcome.DENIED, detail="denied")
        existing = self.store.idem_lookup(env.scope, idem_key)
        if existing is not None:
            if existing[0] == payload_hash:
                self._audit(env, op, AuditOutcome.SUCCEEDED, base=base, new_version=existing[1], idem_key=idem_key, approval_id=approval_id, reason=reason)
                return WriteResult(WriteOutcome.OK, version=existing[1])
            self._audit(env, op, AuditOutcome.INVALIDATED, base=base, idem_key=idem_key, approval_id=approval_id, reason=reason)
            return WriteResult(WriteOutcome.INVALID, detail="idempotency key reused")
        state = self._scope_or_none(env.scope)
        if state is None:
            if candidate.scope != env.scope or base is not None:
                self._audit(env, op, AuditOutcome.CONFLICTED, base=base, idem_key=idem_key, approval_id=approval_id, reason=reason)
                return WriteResult(WriteOutcome.CONFLICT, detail="scope missing")
            state = self._ensure_scope_for_publish(env.scope, candidate.ceiling)
        if candidate.scope != env.scope:
            self._audit(env, op, AuditOutcome.CONFLICTED, base=base, idem_key=idem_key, approval_id=approval_id, reason=reason)
            return WriteResult(WriteOutcome.CONFLICT, detail="scope mismatch")
        if candidate.version != state.next_version:
            self._audit(env, op, AuditOutcome.CONFLICTED, base=base, idem_key=idem_key, approval_id=approval_id, reason=reason)
            return WriteResult(WriteOutcome.CONFLICT, detail="version mismatch")
        if base != state.current_version:
            self._audit(env, op, AuditOutcome.CONFLICTED, base=base, idem_key=idem_key, approval_id=approval_id, reason=reason)
            return WriteResult(WriteOutcome.CONFLICT, detail="base mismatch")
        if candidate.ceiling != state.ceiling:
            self._audit(env, op, AuditOutcome.INVALIDATED, base=base, idem_key=idem_key, approval_id=approval_id, reason=reason)
            return WriteResult(WriteOutcome.INVALID, detail="ceiling mismatch")
        if not env.principal.startswith("service:"):
            current = current_manifest
            if current is None and load_current_manifest:
                current = self._current_manifest(
                    env.scope, version=state.current_version, ceiling=state.ceiling)
            current_artifacts = {
                (a.unit_key, a.view.value): (a.visibility, a.content_hash)
                for a in (current.artifacts if current is not None else ())
            }
            for artifact in candidate.artifacts:
                if visible_at(artifact.visibility, env.clearance):
                    continue
                existing = current_artifacts.get((artifact.unit_key, artifact.view.value))
                if existing == (artifact.visibility, artifact.content_hash):
                    continue
                self._audit(env, op, AuditOutcome.INVALIDATED, base=base, idem_key=idem_key, approval_id=approval_id, reason=reason)
                return WriteResult(WriteOutcome.INVALID, detail="visibility exceeds clearance")
        if not well_formed(candidate):
            self._audit(env, op, AuditOutcome.CONFLICTED, base=base, idem_key=idem_key, approval_id=approval_id, reason=reason)
            return WriteResult(WriteOutcome.CONFLICT, detail="ill formed")
        active = self.store.redactions_active(env.scope)
        if redaction is not None and redaction.action == RedactionAction.RESTORE:
            active = active - {redaction.hash}
        final_manifest = redact_manifest_many(candidate, active, candidate.version)
        required_hashes = sorted({artifact.content_hash for artifact in final_manifest.artifacts})
        present = set(self.store.contents_present(required_hashes))
        if any(h not in present for h in required_hashes):
            self._audit(env, op, AuditOutcome.INVALIDATED, base=base, idem_key=idem_key, approval_id=approval_id, reason=reason)
            return WriteResult(WriteOutcome.INVALID, detail="content hash missing")
        in_scope = set(self.store.content_in_scope_many(env.scope, required_hashes))
        if any(h not in in_scope for h in required_hashes):
            self._audit(env, op, AuditOutcome.INVALIDATED, base=base, idem_key=idem_key, approval_id=approval_id, reason=reason)
            return WriteResult(WriteOutcome.INVALID, detail="content hash not staged in scope")
        audit_event = AuditEvent(
            actor=env.principal,
            action=op,
            scope=env.scope,
            purpose=env.purpose,
            base_version=base,
            new_version=None,
            idem_key=idem_key,
            outcome=AuditOutcome.SUCCEEDED,
            approval_id=approval_id,
            reason=reason,
        )
        record = redaction
        if record is not None:
            record = RedactionRecord(
                hash=record.hash,
                action=record.action,
                reason=record.reason,
                approval_id=record.approval_id,
                actor=record.actor,
                version=candidate.version,
            )
        result = self.store.commit_publish(
            scope=env.scope,
            expected_current=state.current_version,
            manifest=final_manifest,
            idem_key=idem_key,
            payload_hash=payload_hash,
            audit=audit_event,
            manifest_hash_value=manifest_hash(final_manifest),
            approval_id=approval_id,
            redaction=record,
        )
        if result.outcome == WriteOutcome.OK:
            return WriteResult(WriteOutcome.OK, version=result.version)
        audit_outcome = {
            WriteOutcome.CONFLICT: AuditOutcome.CONFLICTED,
            WriteOutcome.INVALID: AuditOutcome.INVALIDATED,
            WriteOutcome.DENIED: AuditOutcome.REFUSED,
        }.get(result.outcome, AuditOutcome.CONFLICTED)
        self._audit(env, op, audit_outcome, base=base, idem_key=idem_key, approval_id=approval_id, reason=reason)
        return WriteResult(result.outcome, detail=result.detail or result.outcome.value)

    def publish(
        self,
        env: Envelope,
        base: int | None,
        idem_key: str,
        content_hash: str,
        manifest: Manifest,
    ) -> WriteResult:
        if not self._can_write(env, WriteOp.PUBLISH, env.scope):
            self._audit(env, WriteOp.PUBLISH, AuditOutcome.REFUSED, base=base, idem_key=idem_key)
            return WriteResult(WriteOutcome.DENIED, detail="denied")
        if not idem_key or not isinstance(idem_key, str):
            self._audit(env, WriteOp.PUBLISH, AuditOutcome.INVALIDATED, base=base,
                        idem_key=idem_key if isinstance(idem_key, str) else None)
            return WriteResult(WriteOutcome.INVALID, detail="idempotency key required")
        if content_hash != manifest_hash(manifest):
            self._audit(env, WriteOp.PUBLISH, AuditOutcome.INVALIDATED, base=base, idem_key=idem_key)
            return WriteResult(WriteOutcome.INVALID, detail="manifest content hash mismatch")
        return self._publish_commit(
            env,
            WriteOp.PUBLISH,
            base=base,
            idem_key=idem_key,
            payload_hash=content_hash,
            candidate=manifest,
        )

    def _current_manifest(
        self, scope: str, *, version: int | None = None, ceiling: Visibility | None = None,
    ) -> Manifest | None:
        if version is None or ceiling is None:
            meta = self.store.get_scope_meta(scope)
            if meta is None or meta[1] is None:
                return None
            ceiling = meta[0]
            version = meta[1]
        manifest = self.store.get_manifest(scope, version)
        if manifest is None:
            return None
        return replace(manifest, ceiling=ceiling)

    def request_approval(self, env: Envelope, approval_id: str, action: WriteOp, target_hash: str) -> Approval:
        if not isinstance(action, WriteOp):
            try:
                action = WriteOp(action)
            except ValueError as exc:
                raise Invalid("unknown approval action") from exc
        write_op = action
        if write_op not in (WriteOp.REDACT, WriteOp.CLAIM_STATE, WriteOp.RESTORE_REDACTION):
            self._audit(env, write_op, AuditOutcome.INVALIDATED,
                        approval_id=approval_id, reason="action does not require approval")
            raise Invalid("action does not require approval")
        if not self._can_write(env, write_op, env.scope):
            self._audit(env, write_op, AuditOutcome.REFUSED, approval_id=approval_id, reason="approval request denied")
            raise Denied("request approval denied")
        existing = self.store.approval_get(approval_id)
        if existing is not None:
            if (existing.scope != env.scope or existing.requester != env.principal
                    or existing.action != write_op or existing.target_hash != target_hash):
                self._audit(env, write_op, AuditOutcome.INVALIDATED,
                            approval_id=approval_id, reason="approval id already exists")
                raise Invalid("approval id already exists")
            return existing
        approval = Approval(
            id=approval_id,
            action=write_op,
            scope=env.scope,
            target_hash=target_hash,
            requester=env.principal,
            approver=None,
            state=ApprovalState.PENDING,
        )
        if not self.store.approval_insert(approval):
            return self.store.approval_get(approval_id) or approval
        self._audit(env, write_op, AuditOutcome.SUCCEEDED, approval_id=approval_id, reason="approval requested")
        return approval

    def approve_approval(self, env: Envelope, approval_id: str) -> Approval | None:
        approval = self.store.approval_get(approval_id)
        action = approval.action if approval is not None and approval.scope == env.scope else WriteOp.PUBLISH
        if not self._can_review(env, env.scope):
            self._audit(env, action, AuditOutcome.REFUSED, approval_id=approval_id, reason="review denied")
            raise Denied("review denied")
        if approval is None or approval.scope != env.scope:
            self._audit(env, action, AuditOutcome.INVALIDATED, approval_id=approval_id, reason="approval not found")
            return None
        if approval.state != ApprovalState.PENDING:
            self._audit(env, approval.action, AuditOutcome.INVALIDATED, approval_id=approval_id, reason="approval not pending")
            return approval
        if approval.requester == env.principal:
            self._audit(env, approval.action, AuditOutcome.REFUSED, approval_id=approval_id, reason="self approval denied")
            raise Denied("self approval denied")
        updated = Approval(
            id=approval.id,
            action=approval.action,
            scope=approval.scope,
            target_hash=approval.target_hash,
            requester=approval.requester,
            approver=env.principal,
            state=ApprovalState.APPROVED,
        )
        if not self.store.approval_update(updated, expected_state=ApprovalState.PENDING.value):
            self._audit(env, approval.action, AuditOutcome.CONFLICTED, approval_id=approval_id, reason="approval transition conflicted")
            return self.store.approval_get(approval_id)
        self._audit(env, approval.action, AuditOutcome.SUCCEEDED, approval_id=approval_id, reason="approval approved")
        return self.store.approval_get(approval_id) or updated

    def reject_approval(self, env: Envelope, approval_id: str) -> Approval | None:
        approval = self.store.approval_get(approval_id)
        action = approval.action if approval is not None and approval.scope == env.scope else WriteOp.PUBLISH
        if not self._can_review(env, env.scope):
            self._audit(env, action, AuditOutcome.REFUSED, approval_id=approval_id, reason="review denied")
            raise Denied("review denied")
        if approval is None or approval.scope != env.scope:
            self._audit(env, action, AuditOutcome.INVALIDATED, approval_id=approval_id, reason="approval not found")
            return None
        if approval.state != ApprovalState.PENDING:
            self._audit(env, approval.action, AuditOutcome.INVALIDATED, approval_id=approval_id, reason="approval not pending")
            return approval
        updated = Approval(
            id=approval.id,
            action=approval.action,
            scope=approval.scope,
            target_hash=approval.target_hash,
            requester=approval.requester,
            approver=approval.approver,
            state=ApprovalState.REJECTED,
        )
        if not self.store.approval_update(updated, expected_state=ApprovalState.PENDING.value):
            self._audit(env, approval.action, AuditOutcome.CONFLICTED, approval_id=approval_id, reason="approval transition conflicted")
            return self.store.approval_get(approval_id)
        self._audit(env, approval.action, AuditOutcome.SUCCEEDED, approval_id=approval_id, reason="approval rejected")
        return self.store.approval_get(approval_id) or updated

    def expire_approval(self, env: Envelope, approval_id: str) -> Approval | None:
        approval = self.store.approval_get(approval_id)
        action = approval.action if approval is not None and approval.scope == env.scope else WriteOp.PUBLISH
        if not self._can_review(env, env.scope):
            self._audit(env, action, AuditOutcome.REFUSED, approval_id=approval_id, reason="review denied")
            raise Denied("review denied")
        if approval is None or approval.scope != env.scope:
            self._audit(env, action, AuditOutcome.INVALIDATED, approval_id=approval_id, reason="approval not found")
            return None
        if approval.state not in (ApprovalState.PENDING, ApprovalState.APPROVED):
            self._audit(env, approval.action, AuditOutcome.INVALIDATED, approval_id=approval_id, reason="approval not pending")
            return approval
        updated = Approval(
            id=approval.id,
            action=approval.action,
            scope=approval.scope,
            target_hash=approval.target_hash,
            requester=approval.requester,
            approver=approval.approver,
            state=ApprovalState.EXPIRED,
        )
        if not self.store.approval_update(updated, expected_state=approval.state.value):
            self._audit(env, approval.action, AuditOutcome.CONFLICTED, approval_id=approval_id, reason="approval transition conflicted")
            return self.store.approval_get(approval_id)
        self._audit(env, approval.action, AuditOutcome.SUCCEEDED, approval_id=approval_id, reason="approval expired")
        return self.store.approval_get(approval_id) or updated

    def _require_approval(
        self,
        env: Envelope,
        op: WriteOp,
        hash_value: str,
        approval_id: str | None,
        *,
        base: int | None,
        idem_key: str,
        reason: str,
    ) -> Approval | None:
        approval = self.store.approval_get(approval_id) if approval_id else None
        if approval_valid(approval, op, env.scope, hash_value):
            return approval
        self._audit(
            env,
            op,
            AuditOutcome.REFUSED,
            base=base,
            idem_key=idem_key,
            approval_id=approval_id,
            reason=reason,
        )
        return None

    def retire(self, env: Envelope, base: int | None, idem_key: str, unit_key: str) -> WriteResult:
        if not self._can_write(env, WriteOp.RETIRE, env.scope):
            self._audit(env, WriteOp.RETIRE, AuditOutcome.REFUSED, base=base, idem_key=idem_key)
            return WriteResult(WriteOutcome.DENIED, detail="denied")
        if self._kind_owns(unit_key) and not env.principal.startswith("service:"):
            self._audit(env, WriteOp.RETIRE, AuditOutcome.REFUSED, base=base, idem_key=idem_key,
                        reason="unit_key is owned by a registered context kind")
            return WriteResult(WriteOutcome.DENIED, detail="denied")
        state = self._scope_or_none(env.scope)
        if state is None:
            self._audit(env, WriteOp.RETIRE, AuditOutcome.CONFLICTED, base=base, idem_key=idem_key)
            return WriteResult(WriteOutcome.CONFLICT, detail="scope missing")
        current = self._current_manifest(env.scope, version=state.current_version, ceiling=state.ceiling)
        if current is None:
            self._audit(env, WriteOp.RETIRE, AuditOutcome.CONFLICTED, base=base, idem_key=idem_key)
            return WriteResult(WriteOutcome.CONFLICT, detail="empty scope")
        candidate = retire_manifest(current, unit_key, state.next_version)
        return self._publish_commit(
            env,
            WriteOp.RETIRE,
            base=base,
            idem_key=idem_key,
            payload_hash=operation_payload_hash({"op": "retire", "scope": env.scope, "unit_key": unit_key}),
            candidate=candidate,
        )

    def redact(
        self,
        env: Envelope,
        base: int | None,
        idem_key: str,
        content_hash_value: str,
        approval_id: str,
        reason: str,
    ) -> WriteResult:
        if not self._can_write(env, WriteOp.REDACT, env.scope):
            self._audit(
                env,
                WriteOp.REDACT,
                AuditOutcome.REFUSED,
                base=base,
                idem_key=idem_key,
                approval_id=approval_id,
                reason=reason,
            )
            return WriteResult(WriteOutcome.DENIED, detail="denied")
        approval = self._require_approval(
            env,
            WriteOp.REDACT,
            content_hash_value,
            approval_id,
            base=base,
            idem_key=idem_key,
            reason=reason,
        )
        if approval is None:
            return WriteResult(WriteOutcome.DENIED, detail="approval required")
        state = self._scope_or_none(env.scope)
        current = (self._current_manifest(env.scope, version=state.current_version,
                                         ceiling=state.ceiling)
                   if state is not None and state.current_version is not None else None)
        if state is None or current is None:
            self._audit(
                env,
                WriteOp.REDACT,
                AuditOutcome.CONFLICTED,
                base=base,
                idem_key=idem_key,
                approval_id=approval_id,
                reason=reason,
            )
            return WriteResult(WriteOutcome.CONFLICT, detail="empty scope")
        if content_hash_value in state.redacted_hashes:
            self._audit(
                env,
                WriteOp.REDACT,
                AuditOutcome.CONFLICTED,
                base=base,
                idem_key=idem_key,
                approval_id=approval_id,
                reason=reason,
            )
            return WriteResult(WriteOutcome.CONFLICT, detail="content hash already redacted")
        if not any(a.content_hash == content_hash_value for a in current.artifacts):
            if not self.store.artifact_hash_exists(env.scope, content_hash_value):
                self._audit(
                    env,
                    WriteOp.REDACT,
                    AuditOutcome.INVALIDATED,
                    base=base,
                    idem_key=idem_key,
                    approval_id=approval_id,
                    reason=reason,
                )
                return WriteResult(WriteOutcome.INVALID, detail="content hash not found")
        candidate = redact_manifest(current, content_hash_value, state.next_version)
        record = RedactionRecord(
            hash=content_hash_value,
            action=RedactionAction.REDACT,
            reason=reason,
            approval_id=approval_id,
            actor=env.principal,
            version=state.next_version,
        )
        return self._publish_commit(
            env,
            WriteOp.REDACT,
            base=base,
            idem_key=idem_key,
            payload_hash=operation_payload_hash({"op": "redact", "scope": env.scope, "content_hash": content_hash_value, "approval_id": approval_id}),
            candidate=candidate,
            approval_id=approval_id,
            redaction=record,
            reason=reason,
        )

    def restore_redaction(
        self,
        env: Envelope,
        base: int | None,
        idem_key: str,
        content_hash_value: str,
        approval_id: str,
        reason: str,
    ) -> WriteResult:
        if not self._can_write(env, WriteOp.RESTORE_REDACTION, env.scope):
            self._audit(
                env,
                WriteOp.RESTORE_REDACTION,
                AuditOutcome.REFUSED,
                base=base,
                idem_key=idem_key,
                approval_id=approval_id,
                reason=reason,
            )
            return WriteResult(WriteOutcome.DENIED, detail="denied")
        approval = self._require_approval(
            env,
            WriteOp.RESTORE_REDACTION,
            content_hash_value,
            approval_id,
            base=base,
            idem_key=idem_key,
            reason=reason,
        )
        if approval is None:
            return WriteResult(WriteOutcome.DENIED, detail="approval required")
        state = self._scope_or_none(env.scope)
        current = (self._current_manifest(env.scope, version=state.current_version,
                                         ceiling=state.ceiling)
                   if state is not None and state.current_version is not None else None)
        if state is None or current is None or content_hash_value not in state.redacted_hashes:
            self._audit(
                env,
                WriteOp.RESTORE_REDACTION,
                AuditOutcome.CONFLICTED,
                base=base,
                idem_key=idem_key,
                approval_id=approval_id,
                reason=reason,
            )
            return WriteResult(WriteOutcome.CONFLICT, detail="not redacted")
        candidate = restore_manifest(current, content_hash_value, state.next_version)
        record = RedactionRecord(
            hash=content_hash_value,
            action=RedactionAction.RESTORE,
            reason=reason,
            approval_id=approval_id,
            actor=env.principal,
            version=state.next_version,
        )
        return self._publish_commit(
            env,
            WriteOp.RESTORE_REDACTION,
            base=base,
            idem_key=idem_key,
            payload_hash=operation_payload_hash({"op": "restore", "scope": env.scope, "content_hash": content_hash_value, "approval_id": approval_id}),
            candidate=candidate,
            approval_id=approval_id,
            redaction=record,
            reason=reason,
        )

    def publish_claim_state(
        self,
        env: Envelope,
        base: int | None,
        idem_key: str,
        target_hash: str,
        claim_id: str,
        state: ClaimState,
        approval_id: str,
        reason: str,
    ) -> WriteResult:
        if not self._can_write(env, WriteOp.CLAIM_STATE, env.scope):
            self._audit(
                env,
                WriteOp.CLAIM_STATE,
                AuditOutcome.REFUSED,
                base=base,
                idem_key=idem_key,
                approval_id=approval_id,
                reason=reason,
            )
            return WriteResult(WriteOutcome.DENIED, detail="denied")
        if state == ClaimState.ACTIVE:
            approval = self._require_approval(
                env,
                WriteOp.CLAIM_STATE,
                target_hash,
                approval_id,
                base=base,
                idem_key=idem_key,
                reason=reason,
            )
            if approval is None:
                return WriteResult(WriteOutcome.DENIED, detail="approval required")
        scope_state = self._scope_or_none(env.scope)
        current = (self._current_manifest(env.scope, version=scope_state.current_version,
                                         ceiling=scope_state.ceiling)
                   if scope_state is not None and scope_state.current_version is not None else None)
        if scope_state is None or current is None:
            self._audit(
                env,
                WriteOp.CLAIM_STATE,
                AuditOutcome.CONFLICTED,
                base=base,
                idem_key=idem_key,
                approval_id=approval_id,
                reason=reason,
            )
            return WriteResult(WriteOutcome.CONFLICT, detail="empty scope")
        updated = update_claim_state(current, claim_id, state)
        claim = next((c for c in updated.claims if c.id == claim_id), None)
        if claim is None or claim.state != state:
            self._audit(
                env,
                WriteOp.CLAIM_STATE,
                AuditOutcome.INVALIDATED,
                base=base,
                idem_key=idem_key,
                approval_id=approval_id,
                reason=reason,
            )
            return WriteResult(WriteOutcome.INVALID, detail="illegal claim transition")
        candidate = next_manifest(updated, scope_state.next_version)
        return self._publish_commit(
            env,
            WriteOp.CLAIM_STATE,
            base=base,
            idem_key=idem_key,
            payload_hash=operation_payload_hash({"op": "claim_state", "scope": env.scope, "claim_id": claim_id, "state": state.value, "approval_id": approval_id, "target_hash": target_hash}),
            candidate=candidate,
            approval_id=approval_id if state == ClaimState.ACTIVE else None,
            reason=reason,
        )

    def audit_list(self, env: Envelope, limit: int = 100) -> list[AuditEvent]:
        if not self._can_review(env, env.scope):
            return []
        return self.store.audit_list(env.scope, max(1, min(int(limit or 100), 500)))

    def access_list(self, env: Envelope, limit: int = 100) -> list[AccessEvent]:
        if not self._can_review(env, env.scope):
            return []
        return self.store.access_list(env.scope, max(1, min(int(limit or 100), 500)))

    def verify(self, env: Envelope, version: int) -> VerifyReport:
        if not self._can_review(env, env.scope):
            return VerifyReport(scope=env.scope, version=version, exists=False,
                                well_formed=False, manifest_hash_matches=False,
                                redacted_hashes=())
        redactions = tuple(sorted(self.store.redactions_active(env.scope)))
        manifest = self.store.get_manifest(env.scope, version)
        if manifest is None:
            return VerifyReport(
                scope=env.scope,
                version=version,
                exists=False,
                well_formed=False,
                manifest_hash_matches=False,
                redacted_hashes=redactions,
            )
        stored = self.store.version_hash(env.scope, version)
        return VerifyReport(
            scope=env.scope,
            version=version,
            exists=True,
            well_formed=well_formed(manifest),
            manifest_hash_matches=bool(stored) and stored == manifest_hash(manifest),
            redacted_hashes=redactions,
        )

    def upload(
        self,
        env: Envelope,
        data: bytes,
        unit_key: str,
        title: str,
        visibility: Visibility,
        *,
        idem_key: str | None = None,
    ) -> WriteResult:
        if not self._can_upload(env, env.scope):
            self._audit(env, WriteOp.PUBLISH, AuditOutcome.REFUSED, idem_key=idem_key,
                        reason="upload denied")
            return WriteResult(WriteOutcome.DENIED, detail="denied")
        meta = self.store.get_scope_meta(env.scope)
        ceiling = meta[0] if meta is not None else self.policy.default_ceiling(env, env.scope)
        if visibility not in (Visibility.PRIV, Visibility.TEAM, Visibility.ORG):
            self._audit(env, WriteOp.PUBLISH, AuditOutcome.INVALIDATED, idem_key=idem_key)
            raise Invalid("invalid visibility")
        if visibility not in self._allowed_visibilities(ceiling):
            self._audit(env, WriteOp.PUBLISH, AuditOutcome.INVALIDATED, idem_key=idem_key)
            raise Invalid("visibility exceeds scope ceiling")
        if not env.principal.startswith("service:") and not visible_at(visibility, env.clearance):
            self._audit(env, WriteOp.PUBLISH, AuditOutcome.INVALIDATED, idem_key=idem_key)
            raise Invalid("visibility exceeds clearance")
        unit = str(unit_key or "").strip()
        if not unit:
            self._audit(env, WriteOp.PUBLISH, AuditOutcome.INVALIDATED, idem_key=idem_key)
            raise Invalid("unit_key required")
        if self._kind_owns(unit):
            self._audit(env, WriteOp.PUBLISH, AuditOutcome.INVALIDATED, idem_key=idem_key,
                        reason="unit_key is owned by a registered context kind")
            raise Invalid("unit_key is owned by a registered context kind")
        staged = self._stage_payload(env, [data])[0]
        content_hash_value = staged.content_hash
        citation_id = f"cite:upload:{unit}:{content_hash_value[:12]}"
        artifact = Artifact(
            unit_key=unit,
            view=View.SOURCE,
            visibility=visibility,
            status=Lifecycle.ACTIVE,
            content_hash=content_hash_value,
        )
        citation = Citation(
            id=citation_id,
            source_ref=f"upload:{title or unit}",
            source_hash=content_hash_value,
            verified=True,
        )
        result = ProductionContribution(
            artifacts=(artifact,),
            claims=(Claim(id=f"claim:upload:{unit}", state=ClaimState.ACTIVE,
                          evidence=(citation_id,), unit_key=unit),),
            citations=(citation,),
            edges=(),
        )
        token = idem_key or operation_payload_hash({
            "op": "upload",
            "scope": env.scope,
            "unit_key": unit,
            "title": title or "",
            "visibility": visibility.value,
            "content_hash": content_hash_value,
        })
        return self._produce_payload(env, result, idem_key=token, check_access=False)

    @staticmethod
    def _allowed_visibilities(ceiling: Visibility) -> tuple[Visibility, ...]:
        out = [Visibility.PRIV]
        if ceiling in (Visibility.TEAM, Visibility.ORG):
            out.append(Visibility.TEAM)
        if ceiling == Visibility.ORG:
            out.append(Visibility.ORG)
        return tuple(out)

    def produce(
        self,
        env: Envelope,
        contribution: ProductionContribution,
        *,
        idem_key: str,
        base_manifest: Manifest | None = None,
    ) -> WriteResult:
        state = self._scope_or_none(env.scope)
        if not self._can_write(env, WriteOp.PUBLISH, env.scope):
            self._audit(env, WriteOp.PUBLISH, AuditOutcome.REFUSED,
                        base=state.current_version if state is not None else None, idem_key=idem_key)
            return WriteResult(WriteOutcome.DENIED, detail="denied")
        return self._produce_payload(env, contribution, idem_key=idem_key,
                                     base_manifest=base_manifest, check_access=False)

    def _produce_payload(
        self,
        env: Envelope,
        contribution: ProductionContribution,
        *,
        idem_key: str,
        base_manifest: Manifest | None = None,
        check_access: bool = True,
    ) -> WriteResult:
        state = self._scope_or_none(env.scope)
        ceiling = state.ceiling if state is not None else self.policy.default_ceiling(env, env.scope)
        if not valid_for(contribution, ceiling):
            self._audit(env, WriteOp.PUBLISH, AuditOutcome.INVALIDATED,
                        base=state.current_version if state is not None else None, idem_key=idem_key)
            return WriteResult(WriteOutcome.INVALID, detail="invalid production contribution")
        if state is None:
            state = self._ensure_scope_for_publish(env.scope, ceiling)
            base = None
            current = None
        else:
            base = state.current_version
            current = (self._current_manifest(env.scope, version=base, ceiling=state.ceiling)
                       if base is not None and base_manifest is None else None)
        if base_manifest is not None:
            if base_manifest.scope != env.scope or base_manifest.ceiling != state.ceiling:
                self._audit(env, WriteOp.PUBLISH, AuditOutcome.INVALIDATED,
                            base=state.current_version, idem_key=idem_key)
                return WriteResult(WriteOutcome.INVALID, detail="base manifest scope or ceiling mismatch")
            base = base_manifest.version
            merged = merge_production(base_manifest, contribution)
        elif current is not None:
            merged = merge_production(current, contribution)
        else:
            merged = Manifest(
                version=state.next_version,
                scope=env.scope,
                ceiling=state.ceiling,
                artifacts=contribution.artifacts,
                claims=contribution.claims,
                citations=contribution.citations,
                edges=contribution.edges,
            )
        candidate = next_manifest(merged, state.next_version)
        return self._publish_commit(
            env,
            WriteOp.PUBLISH,
            base=base,
            idem_key=idem_key,
            payload_hash=operation_payload_hash({
                "op": "produce",
                "scope": env.scope,
                "artifacts": [
                    (a.unit_key, a.view.value, a.visibility.value, a.status.value, a.content_hash)
                    for a in contribution.artifacts
                ],
                "claims": [
                    (c.id, c.state.value, list(c.evidence), c.unit_key)
                    for c in contribution.claims
                ],
                "citations": [
                    (c.id, c.source_ref, c.source_hash, bool(c.verified))
                    for c in contribution.citations
                ],
                "edges": [(e.src, e.rel, e.dst) for e in contribution.edges],
                "retire": list(contribution.retire),
                "drop_edges": [list(pair) for pair in contribution.drop_edges],
            }),
            candidate=candidate,
            check_access=check_access,
            current_manifest=current if base_manifest is None else None,
            load_current_manifest=base_manifest is not None,
        )