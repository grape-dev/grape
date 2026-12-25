from __future__ import annotations

import time

from src.domains.grape_context.core.sanitize import sanitize_error
from src.domains.grape_context.observability import observed
from src.domains.grape_context.ports import ClockPort, ConfigPort, QueuePort
from src.kernel import grape_context_metrics as metrics
from src.kernel.config import log


class DueScanScheduler:
    def __init__(self, config: ConfigPort, queue: QueuePort, evaluator, publisher,
                 consolidator, governance, evolution, clock: ClockPort,
                 ingress_drainer=None):
        self.config = config
        self.queue = queue
        self.evaluator = evaluator
        self.publisher = publisher
        self.consolidator = consolidator
        self.governance = governance
        self.evolution = evolution
        self.clock = clock
        self.ingress_drainer = ingress_drainer
        self._last_governance = 0.0
        self._last_evolution = 0.0

    def _record_queue_metrics(self, now: float) -> None:
        stats_fn = getattr(self.queue, "stats", None)
        if not callable(stats_fn):
            return
        try:
            metrics.set_queue_stats(stats_fn(), now)
        except Exception as exc:
            log.debug(f"grape-context queue metrics skipped: {sanitize_error(exc)}")

    def _run_once(self, now: float, per_target_limit: int, settings: dict,
                  target_key: str | None = None) -> dict:
        started = self.clock.now()
        time_limit = float(settings.get("scan_time_limit_seconds", 300) or 0)
        stats = {"ingress": 0, "evaluated": 0, "published": 0, "governance": 0,
                 "consolidated": 0, "evolution": 0, "time_limited": False}

        def over_budget() -> bool:
            if time_limit <= 0:
                return False
            if self.clock.now() - started < time_limit:
                return False
            stats["time_limited"] = True
            return True

        if target_key is None and callable(self.ingress_drainer):
            try:
                stats["ingress"] = int(self.ingress_drainer(now) or 0)
            except Exception as exc:
                log.warning(f"grape-context webhook inbox drain failed: "
                            f"{sanitize_error(exc)}")
        if target_key is None:
            all_targets = [t for t in self.config.list_targets() if t.enabled]
        else:
            target = self.config.load(target_key)
            all_targets = [target] if target is not None and target.enabled else []
        if target_key is None:
            evolution_interval = float(settings.get("evolution_interval_seconds", 3600) or 3600)
            if now - self._last_evolution >= evolution_interval and not over_budget():
                for target in all_targets:
                    if over_budget():
                        break
                    try:
                        self.evolution.apply(target.target_key)
                    except Exception as exc:
                        log.warning(
                            f"grape-context evolution apply failed for {target.target_key}: "
                            f"{sanitize_error(exc)}")
                self._last_evolution = now
        for target in all_targets:
            if over_budget():
                break
            for _ in range(max(1, int(per_target_limit))):
                if over_budget():
                    break
                work = self.queue.claim_due(target.target_key, now)
                if work is None:
                    break
                outcome = self.evaluator.evaluate(work, now=now)
                if outcome in ("failed", "skipped", "dropped", "generated", "ready", "changed"):
                    stats["evaluated"] += 1
            if stats["time_limited"]:
                break
            if self.queue.publish_blocked(target.target_key):
                continue
            if self.queue.publish_next_retry_at(target.target_key) > now:
                continue
            if self.queue.list_ready(target.target_key):
                if self.publisher.publish_batch(target.target_key) is not None:
                    stats["published"] += 1
        if target_key is not None or stats["time_limited"]:
            return stats
        stats["consolidated"] = self.consolidator.run_due(now)
        interval = float(settings.get("governance_interval_seconds", 3600) or 3600)
        if now - self._last_governance >= interval:
            stats["governance"] = self.governance.inspect(now=now)
            self._last_governance = now
        return stats

    def run_once(self, now: float | None = None, per_target_limit: int | None = None,
                 target_key: str | None = None) -> dict:
        now = self.clock.now() if now is None else float(now)
        started = time.monotonic()
        settings = self.config.settings() or {}
        if per_target_limit is None:
            per_target_limit = int(settings.get("per_target_scan_limit", 50) or 50)
        try:
            span_attrs = {"target_key": target_key} if target_key else {"targets": "*"}
            with observed("due_scan", span_attrs) as span:
                stats = self._run_once(now, int(per_target_limit), settings, target_key)
                result = "time_limited" if stats["time_limited"] else "ok"
                duration = time.monotonic() - started
                metrics.observe_due_scan(result, duration)
                self._record_queue_metrics(now)
                if span is not None:
                    try:
                        span.set_attribute("grape_context.result", result)
                        span.set_attribute("grape_context.evaluated", int(stats["evaluated"]))
                        span.set_attribute("grape_context.published", int(stats["published"]))
                    except Exception:
                        pass
                worked = any(int(stats.get(key) or 0) > 0 for key in (
                    "ingress", "evaluated", "published", "consolidated", "governance")) \
                    or stats["time_limited"]
                line = (
                    f"grape-context due scan result={result} duration_ms={duration * 1000:.0f} "
                    f"ingress={stats['ingress']} evaluated={stats['evaluated']} "
                    f"published={stats['published']} "
                    f"consolidated={stats['consolidated']} governance={stats['governance']} "
                    f"evolution={stats['evolution']} time_limited={stats['time_limited']}")
                if worked:
                    log.info(line)
                else:
                    log.debug(line)
                return stats
        except Exception as exc:
            duration = time.monotonic() - started
            metrics.observe_due_scan("error", duration)
            self._record_queue_metrics(now)
            log.warning(
                f"grape-context due scan failed duration_ms={duration * 1000:.0f}: "
                f"{sanitize_error(exc)}")
            raise
