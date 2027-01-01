from __future__ import annotations

import json
import uuid
from typing import Optional

from .aci import (
    AccessEvent,
    Approval,
    Artifact,
    AuditEvent,
    Capabilities,
    Claim,
    ClaimState,
    Citation,
    CitedClaim,
    ContextKind,
    Edge,
    Envelope,
    Lifecycle,
    Manifest,
    NavigatedUnit,
    ProductionPlan,
    ProductionContribution,
    SearchFilter,
    WriteOutcome,
    WriteResult,
    ScopeInfo,
    StagedContent,
    VerifyReport,
    View,
    Visibility,
    VersionChanges,
    WriteOp,
    content_hash,
    operation_payload_hash,
    text_hash,
)
from .core.engine import ContextEngine, Invalid
from .core.ports import (
    BlobStore,
    ContextStore,
    Extractor,
    ExtractorNotConfigured,
    Policy,
    SourceAdapter,
    WorkQueue,
)
from .domain.scope import is_valid_scope, repo_key_from_scope, scope_for_org, scope_for_repo


class ContextService:
    def __init__(
        self,
        store: ContextStore,
        policy: Policy,
        source: SourceAdapter,
        extractor: Extractor,
        *,
        queue: Optional[WorkQueue] = None,
        blobs: Optional[BlobStore] = None,
        kinds: Optional[dict[str, ContextKind]] = None,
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
        self.queue = queue or store
        self.policy = policy
        self.source = source
        self.extractor = extractor
        self.kinds = dict(kinds) if kinds is not None else {}
        self.engine = ContextEngine(
            store,
            blobs,
            self.policy,
            kinds=self.kinds,
            hcap=hcap,
            max_budget=max_budget,
            max_search_limit=max_search_limit,
            search_key_overfetch=search_key_overfetch,
            search_content_overfetch=search_content_overfetch,
            search_expand_hops=search_expand_hops,
            search_expand_terms=search_expand_terms,
            search_term_limit=search_term_limit,
            search_expand_seed_artifacts=search_expand_seed_artifacts,
        )

    def scope_for_repo(self, repo_key: str) -> str:
        return scope_for_repo(repo_key)

    def scope_for_org(self, org_id: str) -> str:
        return scope_for_org(org_id)

    def repo_from_scope(self, scope: str) -> str:
        return repo_key_from_scope(scope)

    def capabilities(self) -> Capabilities:
        return self.engine.capabilities()

    def resolve(self, env: Envelope) -> Optional[ScopeInfo]:
        return self.engine.resolve(env)

    def set_ceiling(self, env: Envelope, ceiling: Visibility) -> bool:
        return self.engine.set_ceiling(env, ceiling)

    def read(self, env: Envelope, version: int, unit_key: str, view: str) -> Optional[Artifact]:
        return self.engine.read(env, version, unit_key, view)

    def read_with_content(
        self, env: Envelope, version: int, unit_key: str, view: str,
    ) -> Optional[tuple[Artifact, bytes]]:
        return self.engine.read_with_content(env, version, unit_key, view)

    def search(
        self,
        env: Envelope,
        version: int,
        query: str,
        limit: int = 32,
        filter: Optional[SearchFilter] = None,
    ) -> list[Artifact]:
        return self.engine.search(env, version, query, limit, filter=filter)

    def assemble(self, env: Envelope, version: int, budget: int) -> list[Artifact]:
        return self.engine.assemble(env, version, budget)

    def navigate(
        self,
        env: Envelope,
        version: int,
        start: str,
        max_hops: int,
    ) -> list[NavigatedUnit]:
        return self.engine.navigate(env, version, start, max_hops)

    def cite(self, env: Envelope, version: int, unit_key: str, view: str) -> Optional[list[CitedClaim]]:
        return self.engine.cite(env, version, unit_key, view)

    def materialize(
        self,
        env: Envelope,
        version: int,
        unit_key: str,
        view: str,
        content_hash_value: str,
    ) -> Optional[bytes]:
        return self.engine.materialize(env, version, unit_key, view, content_hash_value)

    def changes(self, env: Envelope, since_version: int) -> VersionChanges:
        return self.engine.changes(env, since_version)

    def stage_content(self, env: Envelope, data: bytes) -> StagedContent:
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile

        with feature_span("context.stage", {"scope": env.scope}), feature_profile(
                {"feature": "context", "op": "stage"}):
            return self.engine.stage_content(env, data)

    def publish(
        self,
        env: Envelope,
        base: Optional[int],
        idem_key: str,
        content_hash: str,
        manifest: Manifest,
    ) -> WriteResult:
        return self._observed_publish(
            lambda: self.engine.publish(env, base, idem_key, content_hash, manifest)
        )

    def produce(
        self,
        env: Envelope,
        contribution: ProductionContribution,
        *,
        idem_key: str,
        base_manifest: Optional[Manifest] = None,
    ) -> WriteResult:
        return self._observed_publish(
            lambda: self.engine.produce(
                env,
                contribution,
                idem_key=idem_key,
                base_manifest=base_manifest,
            )
        )

    def _observed_publish(self, call) -> WriteResult:
        import time
        from src.kernel import context_metrics as metrics
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile

        started = time.monotonic()
        try:
            with feature_span("context.publish"), feature_profile(
                    {"feature": "context", "op": "publish"}):
                result = call()
        except Exception:
            metrics.observe_publish("invalid", time.monotonic() - started)
            raise
        metrics.observe_publish(result.outcome.value, time.monotonic() - started)
        return result

    def upload(
        self,
        env: Envelope,
        data: bytes,
        unit_key: str,
        title: str,
        visibility: Visibility,
        *,
        idem_key: Optional[str] = None,
    ) -> WriteResult:
        return self._observed_publish(
            lambda: self.engine.upload(
                env, data, unit_key, title, visibility, idem_key=idem_key)
        )

    def request_approval(self, env: Envelope, approval_id: str, action: WriteOp, target_hash: str) -> Approval:
        return self.engine.request_approval(env, approval_id, action, target_hash)

    def approve_approval(self, env: Envelope, approval_id: str) -> Optional[Approval]:
        return self.engine.approve_approval(env, approval_id)

    def reject_approval(self, env: Envelope, approval_id: str) -> Optional[Approval]:
        return self.engine.reject_approval(env, approval_id)

    def expire_approval(self, env: Envelope, approval_id: str) -> Optional[Approval]:
        return self.engine.expire_approval(env, approval_id)

    def publish_claim_state(
        self,
        env: Envelope,
        base: Optional[int],
        idem_key: str,
        target_hash: str,
        claim_id: str,
        state: ClaimState,
        approval_id: str,
        reason: str,
    ) -> WriteResult:
        return self._observed_publish(
            lambda: self.engine.publish_claim_state(
                env,
                base,
                idem_key,
                target_hash,
                claim_id,
                state,
                approval_id,
                reason,
            )
        )

    def restore_redaction(
        self,
        env: Envelope,
        base: Optional[int],
        idem_key: str,
        content_hash_value: str,
        approval_id: str,
        reason: str,
    ) -> WriteResult:
        return self._observed_publish(
            lambda: self.engine.restore_redaction(
                env, base, idem_key, content_hash_value, approval_id, reason)
        )

    def retire(self, env: Envelope, base: Optional[int], idem_key: str, unit_key: str) -> WriteResult:
        return self._observed_publish(
            lambda: self.engine.retire(env, base, idem_key, unit_key)
        )

    def redact(
        self,
        env: Envelope,
        base: Optional[int],
        idem_key: str,
        content_hash_value: str,
        approval_id: str,
        reason: str,
    ) -> WriteResult:
        return self._observed_publish(
            lambda: self.engine.redact(
                env, base, idem_key, content_hash_value, approval_id, reason)
        )

    def audit_list(self, env: Envelope, limit: int = 100) -> list[AuditEvent]:
        return self.engine.audit_list(env, limit)

    def access_list(self, env: Envelope, limit: int = 100) -> list[AccessEvent]:
        return self.engine.access_list(env, limit)

    def verify(self, env: Envelope, version: int) -> VerifyReport:
        return self.engine.verify(env, version)

    def enqueue_unit(self, scope: str, kind: str, unit_key: str, source_ref: str = "", force: bool = False) -> str:
        if not is_valid_scope(scope) or not kind or kind not in self.kinds or not unit_key:
            raise Invalid("invalid scope, kind, or unit key")
        return self.queue.job_enqueue(scope, kind, unit_key, source_ref or unit_key, force)

    def enqueue_issue(self, scope: str, unit_key: str, source_ref: str = "", force: bool = False) -> str:
        return self.enqueue_unit(scope, "issue", unit_key, source_ref=source_ref, force=force)

    def ingest_delivery(self, scope: str, provider: str, event_header: str, payload: dict, delivery_id: str) -> bool:
        if not scope or not delivery_id:
            return False
        return bool(self.queue.delivery_enqueue(
            scope, provider or "unknown", delivery_id, str(event_header or ""),
            json.dumps(payload, ensure_ascii=False),
        ))

    def resolve_event(self, event_header: str, payload: dict) -> list[tuple[str, str]]:
        if not isinstance(payload, dict):
            return []
        matched: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for kind_name, kind_impl in self.kinds.items():
            for unit_key in kind_impl.unit_keys_from_event(event_header, payload) or ():
                pair = (kind_name, str(unit_key))
                if unit_key and pair not in seen:
                    seen.add(pair)
                    matched.append(pair)
        return matched

    def _process_job(self, job: dict) -> None:
        scope = str(job["scope"])
        kind = str(job.get("kind") or "")
        unit_key = str(job["unit_key"])
        job_id = str(job["id"])
        kind_impl = self.kinds.get(kind)
        if kind_impl is None:
            self.queue.job_fail(job_id, "unsupported kind", int(job.get("attempts") or 1), self._retry_at(1), permanent=True)
            return
        from src.kernel import context_metrics as metrics
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile

        with feature_span("context.fetch", {"scope": scope, "unit": unit_key}), feature_profile(
                {"feature": "context", "op": "fetch"}):
            status, snapshot = self.source.fetch_result(scope, unit_key)
        if status == "missing":
            metrics.observe_evaluate("missing")
            self._retire_missing_unit(scope, kind, unit_key, job_id, int(job.get("attempts") or 1))
            return
        if status == "invalid":
            metrics.observe_evaluate("missing")
            self.queue.job_complete(job_id, 0)
            return
        if status != "ok" or snapshot is None:
            metrics.observe_evaluate("fetch_failed")
            attempts = int(job.get("attempts") or 1)
            permanent = attempts >= self._max_attempts()
            self.queue.job_fail(job_id, "source fetch failed", attempts, self._retry_at(attempts), permanent=permanent)
            return
        source_hash = kind_impl.snapshot_hash(snapshot)
        previous = self.queue.source_hash_get(scope, unit_key)
        if previous and previous == source_hash and not job.get("force"):
            metrics.observe_evaluate("skipped")
            self.queue.job_complete(job_id, 0)
            return
        env = Envelope(
            principal="service:context-producer",
            scope=scope,
            purpose=f"ingest:{kind}",
            clearance=Visibility.ORG,
        )
        with feature_span("context.extract", {"scope": scope, "kind": kind}), feature_profile(
                {"feature": "context", "op": "extract"}):
            try:
                extracted = self.extractor.extract(kind, snapshot)
            except ExtractorNotConfigured as exc:
                metrics.observe_evaluate("extract_unconfigured")
                self.queue.job_fail(job_id, str(exc), int(job.get("attempts") or 1),
                                    self._retry_at(int(job.get("attempts") or 1)),
                                    permanent=True)
                return
        if extracted is None:
            metrics.observe_evaluate("extract_failed")
            attempts = int(job.get("attempts") or 1)
            permanent = attempts >= self._max_attempts()
            self.queue.job_fail(job_id, "extractor failure", attempts, self._retry_at(attempts), permanent=permanent)
            return
        try:
            plan = kind_impl.plan(
                snapshot,
                extracted,
                snapshot_hash=source_hash,
                existing_units=self._owned_units(kind_impl, scope),
            )
        except Invalid as exc:
            metrics.observe_evaluate("failed")
            self.queue.job_fail(job_id, f"invalid production plan: {exc}",
                                int(job.get("attempts") or 1),
                                self._retry_at(int(job.get("attempts") or 1)), permanent=True)
            return
        if not self._plan_owned(kind_impl, plan):
            metrics.observe_evaluate("failed")
            self.queue.job_fail(job_id, "plan exceeds kind ownership",
                                int(job.get("attempts") or 1),
                                self._retry_at(int(job.get("attempts") or 1)), permanent=True)
            return
        staged: dict[tuple[str, str], str] = {}
        pending_content: dict[str, bytes] = {}
        for record in plan.records:
            for draft in record.contents:
                key = (record.unit_key, draft.view)
                content_hash_value = staged.get(key)
                if content_hash_value is None:
                    content_hash_value = text_hash(draft.content)
                    staged[key] = content_hash_value
                    pending_content.setdefault(content_hash_value, draft.content.encode("utf-8"))
        if pending_content:
            ordered = [(h, data) for h, data in pending_content.items()]
            staged_results = self.engine.stage_contents(env, [data for _h, data in ordered])
            if any(sr.content_hash != h for sr, (h, _d) in zip(staged_results, ordered)):
                raise Invalid("staged content hash mismatch")
        contribution = kind_impl.resolve_plan(staged, plan)
        if not (contribution.artifacts or contribution.claims or contribution.citations
                or contribution.edges or contribution.retire or contribution.drop_edges):
            self.queue.source_hash_set(scope, unit_key, source_hash)
            self.queue.job_complete(job_id, 0)
            return
        payload = {
            "idem_key": uuid.uuid4().hex,
            "scope": scope,
            "unit_key": unit_key,
            "source_hash": source_hash,
            "artifacts": [
                {
                    "unit_key": a.unit_key,
                    "view": a.view.value,
                    "visibility": a.visibility.value,
                    "status": a.status.value,
                    "content_hash": a.content_hash,
                }
                for a in contribution.artifacts
            ],
            "claims": [
                {"id": c.id, "state": c.state.value, "evidence": list(c.evidence),
                 "unit_key": c.unit_key}
                for c in contribution.claims
            ],
            "citations": [
                {
                    "id": c.id,
                    "source_ref": c.source_ref,
                    "source_hash": c.source_hash,
                    "verified": c.verified,
                }
                for c in contribution.citations
            ],
            "edges": [
                {"src": e.src, "rel": e.rel, "dst": e.dst}
                for e in contribution.edges
            ],
            "retire": list(contribution.retire),
            "drop_edges": [list(pair) for pair in contribution.drop_edges],
        }
        result_json = json.dumps(payload, ensure_ascii=False)
        if not self.queue.job_ready(job_id, source_hash, result_json):
            metrics.observe_evaluate("failed")
            return
        metrics.observe_evaluate("ready")
        self._publish_ready_job({"id": job_id, "scope": scope, "kind": kind, "unit_key": unit_key,
                                  "source_hash": source_hash,
                                  "result_json": result_json,
                                  "attempts": job.get("attempts")})

    def _retire_missing_unit(self, scope: str, kind: str, unit_key: str, job_id: str,
                             attempts: int) -> None:
        marker = "missing"
        previous = self.queue.source_hash_get(scope, unit_key)
        if previous == marker:
            self.queue.job_complete(job_id, 0)
            return
        env = Envelope(
            principal="service:context-producer",
            scope=scope,
            purpose=f"ingest:{kind}",
            clearance=Visibility.ORG,
        )
        meta = self.store.get_scope_meta(scope)
        current = meta[1] if meta is not None else None
        active = []
        if current is not None:
            artifacts = self.store.artifacts_for_units(scope, current, [unit_key])
            active = [a for a in artifacts if a.status == Lifecycle.ACTIVE]
        if active:
            contribution = ProductionContribution(retire=(unit_key,))
            result = self.produce(
                env,
                contribution,
                idem_key=uuid.uuid4().hex,
            )
            if result.outcome != WriteOutcome.OK:
                permanent = attempts >= self._max_attempts()
                self.queue.job_fail(job_id, result.detail or result.outcome.value,
                                    attempts, self._retry_at(attempts), permanent=permanent)
                return
        self.queue.source_hash_set(scope, unit_key, marker)
        self.queue.job_complete(job_id, 0)

    def _owned_units(self, kind_impl, scope: str) -> tuple[str, ...]:
        meta = self.store.get_scope_meta(scope)
        if meta is None or meta[1] is None:
            return ()
        prefix = str(getattr(kind_impl, "unit_prefix", "") or "")
        if prefix:
            return tuple(self.store.artifact_unit_keys_for(scope, meta[1], prefix))
        units = {
            artifact.unit_key
            for artifact in self.store.artifacts_for(scope, meta[1])
            if artifact.status == Lifecycle.ACTIVE and kind_impl.owns(artifact.unit_key)
        }
        return tuple(sorted(units))

    @staticmethod
    def _plan_owned(kind_impl, plan: ProductionPlan) -> bool:
        for record in plan.records:
            if not kind_impl.owns(record.unit_key):
                return False
        for unit in plan.retire:
            if not kind_impl.owns(unit):
                return False
        for src, dst in plan.drop_edges:
            if not kind_impl.owns(src) and not kind_impl.owns(dst):
                return False
        return True

    def _max_attempts(self) -> int:
        try:
            import os
            return max(1, int(os.environ.get("GRAPE_CONTEXT_MAX_ATTEMPTS", "3")))
        except ValueError:
            return 3

    def _delivery_max_attempts(self) -> int:
        try:
            import os
            return max(1, int(os.environ.get("GRAPE_CONTEXT_DELIVERY_MAX_ATTEMPTS", "5")))
        except ValueError:
            return 5

    @staticmethod
    def _scan_budget_seconds() -> float:
        import os
        try:
            return max(0.0, float(os.environ.get("GRAPE_CONTEXT_SCAN_BUDGET_SECONDS", "30") or 0))
        except ValueError:
            return 30.0

    def lease_seconds_default(self) -> float:
        try:
            import os
            return max(1.0, float(os.environ.get("GRAPE_CONTEXT_LEASE_SECONDS", "450")))
        except ValueError:
            return 450.0

    def _retry_at(self, attempts: int) -> float:
        import os
        import time
        try:
            cap = float(os.environ.get("GRAPE_CONTEXT_RETRY_BACKOFF_CAP_SECONDS", "300") or 300)
        except ValueError:
            cap = 300.0
        return time.time() + min(cap, 2.0 ** min(attempts, 8))

    def _publish_ready_job(self, job: dict) -> bool:
        payload = json.loads(job["result_json"] or "{}")
        kind = str(job.get("kind") or "")
        env = Envelope(
            principal="service:context-producer",
            scope=job["scope"],
            purpose=f"ingest:{kind}",
            clearance=Visibility.ORG,
        )
        try:
            result = ProductionContribution(
                artifacts=tuple(Artifact(**_artifact_payload(a)) for a in payload.get("artifacts") or ()),
                claims=tuple(Claim(**_claim_payload(c)) for c in payload.get("claims") or ()),
                citations=tuple(Citation(**c) for c in payload.get("citations") or ()),
                edges=tuple(Edge(**e) for e in payload.get("edges") or ()),
                retire=tuple(str(u) for u in payload.get("retire") or ()),
                drop_edges=tuple((str(pair[0]), str(pair[1])) for pair in payload.get("drop_edges") or ()),
            )
        except Exception as exc:
            attempts = int(job.get("attempts") or 1)
            self.queue.job_fail(job["id"], f"invalid ready payload: {exc}", attempts,
                                self._retry_at(attempts), permanent=True)
            return False
        idem_key = str(payload.get("idem_key") or "")
        if not idem_key:
            idem_key = operation_payload_hash({"op": "ready", "scope": job["scope"], "unit_key": job["unit_key"],
                                               "source_hash": job.get("source_hash") or ""})
        publish_result = self.produce(env, result, idem_key=idem_key)
        if publish_result.outcome == WriteOutcome.OK:
            self.queue.source_hash_set(job["scope"], job["unit_key"], str(job.get("source_hash") or ""))
            self.queue.job_complete(job["id"], int(publish_result.version or 0))
            return True
        attempts = int(job.get("attempts") or 1)
        permanent = attempts >= self._max_attempts()
        self.queue.job_fail(job["id"], publish_result.detail or publish_result.outcome.value,
                            attempts, self._retry_at(attempts), permanent=permanent)
        return False

    def publish_ready_jobs(self, limit: int = 16) -> int:
        published = 0
        for job in self.queue.job_ready_list(limit):
            try:
                if self._publish_ready_job(job):
                    published += 1
            except Exception as exc:
                attempts = int(job.get("attempts") or 1)
                self.queue.job_fail(job["id"], str(exc), attempts, self._retry_at(attempts))
        return published

    def consume_deliveries(self, limit: int = 16) -> int:
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile

        with feature_span("context.delivery.consume", {"limit": limit}), feature_profile(
                {"feature": "context", "op": "delivery_consume"}):
            return self._consume_deliveries(limit)

    def _consume_deliveries(self, limit: int) -> int:
        processed = 0
        max_attempts = self._delivery_max_attempts()
        for row in self.queue.delivery_claim_due(limit, lease_seconds=self.lease_seconds_default()):
            attempts = int(row.get("attempts") or 1)
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except Exception as exc:
                self.queue.delivery_fail(row["id"], str(exc), self._retry_at(attempts), max_attempts=max_attempts)
                continue
            try:
                for kind, unit_key in self.resolve_event(row.get("event_header", ""), payload):
                    self.enqueue_unit(row["scope"], kind, unit_key)
                self.queue.delivery_complete(row["id"])
                processed += 1
            except Exception as exc:
                self.queue.delivery_fail(row["id"], str(exc), self._retry_at(attempts), max_attempts=max_attempts)
        return processed

    def due_scan(self, limit: int = 16, lease_seconds: float = 450.0) -> int:
        import time
        from src.kernel import context_metrics as metrics

        try:
            self.queue.job_reclaim_expired(max_attempts=self._max_attempts())
            self.queue.delivery_reclaim_expired(max_attempts=self._delivery_max_attempts())
            budget = self._scan_budget_seconds()
            deadline = time.monotonic() + budget if budget > 0 else None
            processed = 0
            while processed < int(limit):
                if deadline is not None and time.monotonic() >= deadline:
                    break
                jobs = self.queue.job_claim_due(1, lease_seconds)
                if not jobs:
                    break
                self._process_job(jobs[0])
                processed += 1
        except Exception:
            metrics.observe_due_scan("error")
            raise
        metrics.observe_due_scan("ok")
        return processed

    def maintenance(self, retention_seconds: float | None = None) -> dict:
        if retention_seconds is None:
            try:
                import os
                retention_seconds = float(os.environ.get("GRAPE_CONTEXT_RETENTION_SECONDS", "604800") or 604800)
            except ValueError:
                retention_seconds = 604800.0
        from src.kernel import context_metrics as metrics

        try:
            flush = getattr(self.queue, "flush_access", None)
            if callable(flush):
                flush()
            result = self.queue.purge_terminal(retention_seconds)
            hashes = result.pop("content_hashes", []) if isinstance(result, dict) else []
            if hashes and self.engine.blobs is not None:
                self.engine.blobs.delete_contents(hashes)
        except Exception:
            metrics.observe_purge("failed")
            raise
        metrics.observe_purge("ok")
        return result


def _artifact_payload(data: dict) -> dict:
    return {
        "unit_key": data["unit_key"],
        "view": View(data["view"]),
        "visibility": Visibility(data["visibility"]),
        "status": Lifecycle(data["status"]),
        "content_hash": data["content_hash"],
    }


def _claim_payload(data: dict) -> dict:
    return {
        "id": data["id"],
        "state": ClaimState(data["state"]),
        "evidence": tuple(data.get("evidence") or ()),
        "unit_key": str(data.get("unit_key") or ""),
    }
