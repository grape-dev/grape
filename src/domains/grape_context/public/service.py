from __future__ import annotations

import json
import re
import threading
import time
from typing import Any

from src.domains.grape_context.core.sanitize import sanitize_error
from src.domains.grape_context.core.state import backoff
from src.domains.grape_context.domain.errors import ValidationError
from src.domains.grape_context.domain.models import (
    SourceBinding,
    SourceRef,
    UnitTrigger,
    WorkItem,
)
from src.domains.grape_context.kinds.registry import KindRegistry
from src.domains.grape_context.orchestration.consolidator import Consolidator
from src.domains.grape_context.orchestration.evaluator import Evaluator
from src.domains.grape_context.orchestration.evolution import EvolutionDecider
from src.domains.grape_context.orchestration.generator import Generator
from src.domains.grape_context.orchestration.governance import GovernanceChecker
from src.domains.grape_context.orchestration.publisher import Publisher
from src.domains.grape_context.orchestration.trigger_handler import TriggerHandler
from src.domains.grape_context.scheduler.due_scan import DueScanScheduler
from src.kernel.config import log
from src.kernel import grape_context_metrics as metrics


_PROVIDER_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_BRANCH_MAX_LEN = 255
_BRANCH_FORBIDDEN = set(" ~^:?*[\\\x7f")


def normalize_base_branch(raw: str | None) -> str:
    """Validate a configured base branch ref name; empty keeps the API default."""
    value = str(raw or "").strip()
    if not value:
        return ""
    if len(value) > _BRANCH_MAX_LEN or value.startswith(("-", "/", ".")):
        raise ValidationError(f"invalid base_branch: {raw!r}")
    if value.endswith(("/", ".", ".lock")) or ".." in value:
        raise ValidationError(f"invalid base_branch: {raw!r}")
    if "//" in value or "@{" in value or value == "@":
        raise ValidationError(f"invalid base_branch: {raw!r}")
    for ch in value:
        if ord(ch) < 0x20 or ch in _BRANCH_FORBIDDEN:
            raise ValidationError(f"invalid base_branch: {raw!r}")
    for part in value.split("/"):
        if not part or part.startswith(".") or part.endswith(".lock"):
            raise ValidationError(f"invalid base_branch: {raw!r}")
    return value


def normalize_target_key(raw_key: str) -> str:
    text = str(raw_key or "").strip()
    if ":" in text:
        provider, _, owner_repo = text.partition(":")
    else:
        provider, owner_repo = "gitcode", text
    owner, _, repo = owner_repo.rpartition("/")
    if not provider or not owner or not repo or not _PROVIDER_RE.match(provider):
        raise ValidationError(f"invalid target_key: {raw_key!r}")
    owner_parts = owner.split("/")
    for part in owner_parts + [repo]:
        if (not part or part in (".", "..") or ".." in part
                or not _SEGMENT_RE.match(part)):
            raise ValidationError(f"invalid target_key: {raw_key!r}")
    return f"{provider}:{owner}/{repo}"


class GrapeContextService:
    def __init__(self, *, config, source, extractor, store, queue, lock, clock,
                 kinds: KindRegistry):
        self.config = config
        self.source = source
        self.extractor = extractor
        self.store = store
        self.queue = queue
        self.lock = lock
        self.clock = clock
        self.kinds = kinds
        self._background_lock = threading.Lock()
        self._scan_running = False
        self._governance_running: set[str] = set()
        self.trigger_handler = TriggerHandler(config, queue, kinds, clock)
        self.generator = Generator(source, extractor, queue, store, kinds, config, clock)
        self.evaluator = Evaluator(source, store, queue, kinds, config, clock,
                                   generator=self.generator)
        self.publisher = Publisher(store, queue, lock, config, clock, kinds)
        self.consolidator = Consolidator(store, extractor, self.publisher, queue,
                                         kinds, config, clock)
        self.governance = GovernanceChecker(store, queue, kinds, config, clock)
        self.evolution = EvolutionDecider(store, queue, kinds, config, clock)
        self.scheduler = DueScanScheduler(
            config, queue, self.evaluator, self.publisher, self.consolidator,
            self.governance, self.evolution, clock,
            ingress_drainer=self._drain_webhook_events)

    def handle_webhook(self, payload: dict[str, Any], provider: str,
                       target_key: str | None = None) -> list[WorkItem]:
        handler = getattr(self.source, "handle_webhook", None)
        if callable(handler):
            triggers = handler(payload, provider, target_key)
        else:
            triggers = self._normalize_webhook(payload, provider, target_key)
        works: list[WorkItem] = []
        for trigger in triggers:
            work = self.trigger_handler.ingest(trigger)
            if work is not None:
                works.append(work)
        return works

    def _drain_webhook_events(self, now: float) -> int:
        claim = getattr(self.queue, "claim_webhook_event", None)
        finish = getattr(self.queue, "finish_webhook_event", None)
        fail = getattr(self.queue, "fail_webhook_event", None)
        if not (callable(claim) and callable(finish) and callable(fail)):
            return 0
        settings = self.config.settings() or {}
        limit = int(settings.get("list_ready_limit", 50) or 50)
        lease_seconds = float(settings.get("claim_lease_seconds", 900) or 900)
        budget = float(settings.get("scan_time_limit_seconds", 300) or 0)
        started = time.monotonic()
        processed = 0
        for _ in range(max(1, limit)):
            if budget > 0 and time.monotonic() - started >= budget:
                break
            row = claim(now, lease_seconds)
            if not row:
                break
            event_id = str(row.get("id") or "")
            lease = float(row.get("next_retry_at") or 0)
            try:
                payload = json.loads(row.get("payload_json") or "{}")
                if not isinstance(payload, dict):
                    raise ValidationError("webhook payload must be an object")
                self.handle_webhook(payload, str(row.get("provider") or ""))
            except Exception as exc:
                attempts = int(row.get("attempts") or 0) + 1
                reason = sanitize_error(exc)
                max_attempts = int(settings.get("webhook_max_attempts", 5) or 5)
                if attempts >= max_attempts:
                    finish(event_id, lease)
                    log.error(
                        f"grape-context webhook delivery dropped event={event_id} "
                        f"repo={row.get('repo_key')} attempts={attempts} error={reason}")
                    continue
                delay = backoff(attempts,
                                float(settings.get("retry_backoff_base", 30)),
                                float(settings.get("retry_backoff_cap", 3600)))
                fail(event_id, attempts, delay, reason, lease)
                log.warning(
                    f"grape-context webhook delivery failed event={event_id} "
                    f"repo={row.get('repo_key')} attempt={attempts} "
                    f"retry_seconds={delay:.1f} error={reason}")
                continue
            finish(event_id, lease)
            processed += 1
        purge = getattr(self.queue, "purge_webhook_events", None)
        if callable(purge):
            retention = float(settings.get("webhook_retention_seconds", 604800) or 604800)
            try:
                purge(now, retention)
                metrics.observe_webhook_purge("ok")
            except Exception as exc:
                metrics.observe_webhook_purge("failed")
                log.warning(f"grape-context webhook inbox purge failed: "
                            f"{sanitize_error(exc)}")
        if processed:
            log.info(f"grape-context webhook inbox processed={processed}")
        return processed

    def _normalize_webhook(self, payload: dict[str, Any], provider: str,
                           target_key: str | None) -> list[UnitTrigger]:
        targets = [self.config.load(target_key)] if target_key else self.config.list_targets()
        triggers: list[UnitTrigger] = []
        for target in targets:
            if target is None:
                continue
            for binding in target.sources:
                if (binding.provider or "").lower() != (provider or "").lower():
                    continue
                try:
                    kind = self.kinds.resolve(binding.kind)
                    kind.validate_binding(binding)
                    triggers.extend(kind.normalize_event(payload, target.target_key, binding))
                except Exception:
                    continue
        return triggers

    def _resolve_unit(self, target, kind_name: str, unit_key: str):
        kind = self.kinds.resolve(kind_name)
        short_name = ""
        object_id = ""
        if kind_name == "issue":
            marker = "-issue-"
            if marker not in unit_key:
                raise ValidationError(f"invalid issue unit_key: {unit_key!r}")
            short_name, object_id = unit_key.rsplit(marker, 1)
        else:
            raise ValidationError(f"refresh is not implemented for kind: {kind_name!r}")
        if not object_id.isdigit() or int(object_id) <= 0:
            raise ValidationError(f"invalid issue number: {object_id!r}")
        binding = target.binding_for(short_name, kind_name)
        if binding is None:
            raise ValidationError(f"source binding not found: {short_name!r}")
        kind.validate_binding(binding)
        ref = SourceRef(
            kind=kind_name,
            target_key=target.target_key,
            short_name=binding.short_name,
            provider=binding.provider,
            owner=binding.owner,
            repo=binding.repo,
            object_id=object_id,
        )
        if kind.unit_key(ref) != unit_key:
            raise ValidationError(f"invalid issue unit_key: {unit_key!r}")
        return binding, ref

    def refresh_unit(self, target_key: str, kind: str, unit_key: str,
                     force: bool = False) -> dict:
        target = self.config.load(target_key)
        if target is None or not target.enabled:
            return {"accepted": False, "reason": "target_unavailable"}
        _binding, ref = self._resolve_unit(target, kind, unit_key)
        trigger = UnitTrigger(kind=kind, target_key=target_key, source_ref=ref,
                              origin="refresh", force=bool(force))
        work = self.trigger_handler.ingest(trigger)
        return {
            "accepted": work is not None,
            "target_key": target_key,
            "kind": kind,
            "unit_key": unit_key,
        }

    def get_target(self, target_key: str):
        target = self.config.load(target_key)
        if target is None:
            return None
        return self._target_dict(target)

    def list_targets(self) -> list[dict]:
        return [self._target_dict(t) for t in self.config.list_targets()]

    @staticmethod
    def _target_dict(target) -> dict:
        return {
            "target_key": target.target_key,
            "enabled": target.enabled,
            "sources": [s.to_dict() for s in target.sources],
            "base_branch": target.base_branch,
            "publish_state": target.publish_state,
            "publish_attempts": target.publish_attempts,
            "publish_next_retry_at": target.publish_next_retry_at,
            "last_error": target.last_error,
        }

    def update_target(self, target_key: str, enabled: bool = True,
                      sources: list[dict] | None = None,
                      base_branch: str | None = None):
        normalized = normalize_target_key(target_key)
        if base_branch is None:
            existing = self.config.load(normalized)
            branch = normalize_base_branch(existing.base_branch if existing else "")
        else:
            branch = normalize_base_branch(base_branch)
        bindings: list[SourceBinding] = []
        seen: set[str] = set()
        for raw in sources or []:
            binding = SourceBinding.from_dict(raw if isinstance(raw, dict) else {})
            if binding.short_name in seen:
                raise ValidationError(f"duplicate source short_name: {binding.short_name}")
            seen.add(binding.short_name)
            kind = self.kinds.resolve(binding.kind)
            kind.validate_binding(binding)
            bindings.append(binding)
        target = self.config.save_target(normalized, bool(enabled), bindings, branch)
        return self._target_dict(target)

    def due_scan(self, now: float | None = None) -> dict:
        return self.scheduler.run_once(now=now)

    def trigger_due_scan(self) -> bool:
        with self._background_lock:
            if self._scan_running:
                return False
            self._scan_running = True

        def _run() -> None:
            try:
                self.due_scan()
            except Exception as exc:
                log.warning(f"grape-context background due scan failed: "
                            f"{sanitize_error(exc)}")
            finally:
                with self._background_lock:
                    self._scan_running = False

        threading.Thread(target=_run, name="grape-context-due-scan", daemon=True).start()
        return True

    def request_consolidate(self, target_key: str | None = None,
                            kind: str | None = None) -> dict:
        now = self.clock.now()
        targets = ([self.config.load(target_key)] if target_key
                   else self.config.list_targets())
        requested = 0
        for target in targets:
            if target is None or not target.enabled:
                continue
            for context_kind in self.kinds.all():
                if kind and context_kind.kind != kind:
                    continue
                if not getattr(context_kind, "supports_aggregate", False):
                    continue
                self.queue.request_aggregate(target.target_key, context_kind.kind, now)
                requested += 1
        return {"accepted": True, "requested": requested}

    def consolidate(self, target_key: str | None = None, kind: str | None = None,
                    now: float | None = None) -> dict:
        ts = self.clock.now() if now is None else float(now)
        if target_key and kind:
            self.queue.request_aggregate(target_key, kind, ts)
        count = self.consolidator.run_due(now=ts, target_key=target_key)
        return {"consolidated": count}

    def inspect_governance(self, target_key: str | None = None,
                           now: float | None = None) -> dict:
        return {"actions": self.governance.inspect(target_key=target_key, now=now)}

    def trigger_governance_inspect(self, target_key: str | None = None) -> bool:
        key = target_key or "*"
        with self._background_lock:
            if key in self._governance_running:
                return False
            self._governance_running.add(key)

        def _run() -> None:
            try:
                self.inspect_governance(target_key)
            except Exception as exc:
                log.warning(f"grape-context background governance inspect failed: "
                            f"{sanitize_error(exc)}")
            finally:
                with self._background_lock:
                    self._governance_running.discard(key)

        threading.Thread(target=_run, name="grape-context-governance", daemon=True).start()
        return True

    def decide_evolution(self, target_key: str, change: dict | None = None) -> dict:
        return self.evolution.decide(target_key, change)

    def apply_evolution(self, target_key: str, change: dict | None = None) -> dict:
        return self.evolution.apply(target_key, change)
