from __future__ import annotations

import copy

from src.domains.grape_context.core.manifest import (
    compute_sources_fingerprint,
    manifest_hash,
    verify_published,
)
from src.domains.grape_context.domain.errors import ConflictError
from src.domains.grape_context.domain.models import (
    AggregateDelta,
    AggregateResult,
    AggregateSchedule,
    AggregateView,
    Asset,
    AssetRef,
    ExtractRequest,
    FileSet,
    Generated,
    Manifest,
    PublishedState,
    Snapshot,
    SourceBinding,
    SourceRef,
    TargetConfig,
    UnitTrigger,
    WorkItem,
)
from src.domains.grape_context.kinds.issue import aggregate as issue_aggregate
from src.domains.grape_context.kinds.issue import snapshot as issue_snapshot
from src.domains.grape_context.kinds.registry import build_default_registry
from src.domains.grape_context.public import GrapeContextService


class FakeClock:
    def __init__(self, now=1000.0):
        self.value = now

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class FakeConfig:
    def __init__(self):
        self.targets = {}
        self._settings = {
            "min_regeneration_interval": 0,
            "aggregate_interval_seconds": 86400,
            "governance_interval_seconds": 3600,
            "retry_backoff_base": 10,
            "retry_backoff_cap": 100,
            "publish_backoff_base": 10,
            "publish_backoff_cap": 100,
            "lock_ttl": 30,
        }

    def load(self, target_key):
        return copy.deepcopy(self.targets.get(target_key))

    def list_targets(self):
        return [copy.deepcopy(t) for t in self.targets.values()]

    def settings(self):
        return dict(self._settings)

    def save_target(self, target_key, enabled, sources, base_branch=""):
        target = TargetConfig(target_key=target_key, enabled=enabled, sources=list(sources),
                              base_branch=base_branch)
        self.targets[target_key] = target
        return copy.deepcopy(target)


class FakeQueue:
    def __init__(self, clock):
        self.clock = clock
        self.rows = {}
        self.schedules = {}
        self.publish_backoff = {}
        self.publish_permanently_blocked = {}

    def upsert_pending(self, work, min_regeneration_interval=0.0):
        existing = next((r for r in self.rows.values()
                         if r.target_key == work.target_key and r.kind == work.kind
                         and r.unit_key == work.unit_key), None)
        if existing is None:
            self.rows[work.id] = copy.deepcopy(work)
        else:
            existing.state = "pending"
            existing.force = work.force
            existing.source_ref = work.source_ref
            existing.next_retry_at = 0
            existing.attempts = 0

    def enqueue_evolution(self, items, fingerprint, min_regeneration_interval=0.0):
        for work in items:
            self.upsert_pending(work, min_regeneration_interval)
        return len(items)

    def claim_due(self, target_key, now):
        for row in self.rows.values():
            if target_key and row.target_key != target_key:
                continue
            if row.state in ("pending", "failed") and row.next_retry_at <= now:
                row.next_retry_at = now + 300
                return copy.deepcopy(row)
        return None

    def mark_ready(self, work, generated, files, aggregate_delta=None):
        row = self.rows[work.id]
        row.state = "ready"
        row.force = False
        row.source_hash = work.source_hash
        row.generated = generated
        row.files = files
        row.aggregate_delta = aggregate_delta
        row.attempts = 0
        row.next_retry_at = 0

    def fail(self, work, delay_seconds, error=""):
        row = self.rows[work.id]
        row.state = "failed"
        row.attempts += 1
        row.next_retry_at = self.clock.now() + delay_seconds
        row.last_error = error

    def finish(self, work_id, lease=None):
        self.rows.pop(work_id, None)

    def complete_batch(self, work_ids):
        for work_id in work_ids:
            self.rows.pop(work_id, None)

    def list_ready(self, target_key=None, limit=50):
        items = [copy.deepcopy(r) for r in self.rows.values()
                 if r.state == "ready" and (not target_key or r.target_key == target_key)]
        return items[:limit]

    def aggregate_due(self, target_key, kind, now):
        sched = self.schedules.get((target_key, kind))
        if sched is None or sched.next_due_at <= now:
            return AggregateSchedule(target_key=target_key, kind=kind,
                                     last_run_at=sched.last_run_at if sched else 0,
                                     next_due_at=sched.next_due_at if sched else 0)
        return None

    def mark_aggregate_done(self, target_key, kind, now, next_due_at):
        prev = self.schedules.get((target_key, kind))
        self.schedules[(target_key, kind)] = AggregateSchedule(
            target_key, kind, now, next_due_at)

    def request_aggregate(self, target_key, kind, now):
        prev = self.schedules.get((target_key, kind))
        self.schedules[(target_key, kind)] = AggregateSchedule(
            target_key, kind, prev.last_run_at if prev else 0, now)

    def defer_aggregate(self, target_key, kind, next_due_at):
        prev = self.schedules.get((target_key, kind))
        self.schedules[(target_key, kind)] = AggregateSchedule(
            target_key, kind, prev.last_run_at if prev else 0, next_due_at)

    def publish_next_retry_at(self, target_key):
        return float(self.publish_backoff.get(target_key, 0))

    def publish_blocked(self, target_key):
        return bool(self.publish_permanently_blocked.get(target_key, False))

    def record_publish_failure(self, target_key, delay_seconds, error=""):
        self.publish_backoff[target_key] = self.clock.now() + delay_seconds

    def record_publish_permanent_failure(self, target_key, error=""):
        self.publish_permanently_blocked[target_key] = True

    def clear_publish_failure(self, target_key):
        self.publish_backoff.pop(target_key, None)
        self.publish_permanently_blocked.pop(target_key, None)


class FakeSource:
    def __init__(self):
        self.snapshots = {}
        self.assets = {}
        self.not_found = set()

    def fetch_snapshot(self, ref):
        key = ref.source_identity
        if key in self.not_found:
            from src.domains.grape_context.domain.errors import NotFoundError
            raise NotFoundError(key)
        return self.snapshots[key]

    def fetch_asset(self, ref):
        if ref.canonical_key in self.assets:
            return self.assets[ref.canonical_key]
        return Asset(data=b"PNG", mime="image/png", url=ref.url)


class FakeExtractor:
    def extract(self, request: ExtractRequest) -> Generated:
        return Generated(kind="issue", payload={
            "abstract": "short guide",
            "overview": "detailed guide",
            "topics": [{"heading": "uploader的大文件上传功能",
                        "line": "大文件上传时出现 5xx 错误"}],
            "images": [{"url": a.url, "description": "screenshot"}
                       for a in request.snapshot.assets],
        })

    def aggregate(self, request):
        groups = copy.deepcopy(request.aggregate_view.groups)
        return AggregateResult(kind="issue", payload={"groups": groups})


class FakeStore:
    def __init__(self, kinds):
        self.kinds = kinds
        self.manifests = {}
        self.files = {}

    def load_manifest(self, target_key):
        manifest = self.manifests.get(target_key)
        return copy.deepcopy(manifest) if manifest else None

    def load_published(self, target_key):
        manifest = self.load_manifest(target_key)
        if manifest is None:
            return None
        return PublishedState(manifest=manifest,
                              files=copy.deepcopy(self.files.get(target_key, FileSet())))

    def publish(self, target_key, change):
        current = self.manifests.get(target_key)
        current_hash = manifest_hash(current) if current else ""
        if change.base_manifest_hash != current_hash:
            raise ConflictError("base manifest changed")
        files = copy.deepcopy(self.files.get(target_key, FileSet()))
        files.merge(change.files)
        self.manifests[target_key] = copy.deepcopy(change.manifest)
        self.files[target_key] = files
        published = PublishedState(manifest=copy.deepcopy(change.manifest),
                                   files=copy.deepcopy(files))
        verify_published(published)
        return published


class FakeLock:
    def acquire(self, key, ttl, holder):
        return True

    def renew(self, key, ttl, holder):
        return True

    def release(self, key, holder):
        return None


TARGET = "gitcode:acme/demo"
BINDING = SourceBinding(short_name="github", provider="github", owner="acme", repo="demo", kind="issue")


def _service():
    clock = FakeClock()
    config = FakeConfig()
    kinds = build_default_registry()
    source = FakeSource()
    queue = FakeQueue(clock)
    store = FakeStore(kinds)
    service = GrapeContextService(
        config=config, source=source, extractor=FakeExtractor(),
        store=store, queue=queue, lock=FakeLock(), clock=clock, kinds=kinds)
    service.update_target(TARGET, True, [BINDING.to_dict()])
    ref = SourceRef(kind="issue", target_key=TARGET, short_name="github",
                    provider="github", owner="acme", repo="demo", object_id="123")
    raw = {
        "issue": {"number": 123, "title": "upload fails", "body": "![shot](https://img.example.com/a.png)",
                  "author": {"login": "alice"}, "created_at": "2026-01-01T00:00:00Z",
                  "updated_at": "2026-01-01T00:00:00Z", "state": "open",
                  "labels": ["bug"], "html_url": "https://github.com/acme/demo/issues/123"},
        "comments": [{"id": "c1", "author": {"login": "bob"},
                      "created_at": "2026-01-02T00:00:00Z", "body": "same here"}],
        "linked_prs": [], "linked_commits": [],
    }
    snap = issue_snapshot.decode_snapshot(ref, raw)
    source.snapshots[ref.source_identity] = snap
    return service, ref, snap


def test_issue_flow_closes_loop():
    service, ref, snap = _service()
    works = service.handle_webhook(
        {"issue": {"number": 123}, "repository": {"full_name": "acme/demo"}}, "github")
    assert len(works) == 1
    work = works[0]
    assert work.unit_key == "github-issue-123"
    outcome = service.evaluator.evaluate(work)
    assert outcome == "ready"
    ready = service.queue.list_ready(TARGET)
    assert len(ready) == 1
    published = service.publisher.publish_batch(TARGET, ready)
    assert published is not None
    files = published.files.files
    assert "issue/github-issue-123/issue.md" in files
    assert "issue/similar.md" in files
    assert "图片内容（自动生成）：screenshot" in files["issue/github-issue-123/issue.md"]
    assert "uploader的大文件上传功能" in files["issue/similar.md"]
    assert not service.queue.rows

    # 再次触发：快照 hash 相同，直接跳过
    trigger2 = service._normalize_webhook(
        {"issue": {"number": 123}, "repository": {"full_name": "acme/demo"}},
        "github", None)[0]
    work2 = service.trigger_handler.ingest(trigger2)
    assert service.evaluator.evaluate(work2) == "skipped"
    assert not service.queue.rows

    # 治理巡检：篡改文件后重新入队
    service.store.files[TARGET].files["issue/github-issue-123/issue.md"] = "tampered"
    assert service.governance.inspect(TARGET) == 1
    assert len(service.queue.rows) == 1



def test_publish_validation_error_blocks_retries():
    from src.domains.grape_context.domain.errors import ValidationError

    service, _ref, _snap = _service()
    works = service.handle_webhook(
        {"issue": {"number": 123}, "repository": {"full_name": "acme/demo"}}, "github")
    assert service.evaluator.evaluate(works[0]) == "ready"
    calls = []

    def reject(target_key, change):
        calls.append(target_key)
        raise ValidationError("base branch does not exist: dev")

    service.store.publish = reject
    assert service.publisher.publish_batch(TARGET) is None
    assert len(calls) == 1
    assert service.queue.publish_blocked(TARGET)
    assert service.publisher.publish_batch(TARGET) is None
    assert len(calls) == 1
    service.scheduler.run_once(now=service.clock.now(), target_key=TARGET)
    assert len(calls) == 1


def test_scheduler_scoped_scan_does_not_touch_other_target():
    service, _ref, _snap = _service()
    other = "gitcode:acme/other"
    other_binding = SourceBinding(
        short_name="github", provider="github", owner="acme", repo="other", kind="issue")
    service.update_target(other, True, [other_binding.to_dict()])
    other_ref = SourceRef(
        kind="issue", target_key=other, short_name="github",
        provider="github", owner="acme", repo="other", object_id="456")
    service.trigger_handler.ingest(UnitTrigger(
        kind="issue", target_key=other, source_ref=other_ref, origin="refresh"))
    result = service.refresh_unit(TARGET, "issue", "github-issue-123")
    assert result["accepted"] is True
    service.scheduler.run_once(now=service.clock.now(), target_key=TARGET)
    assert service.store.files.get(TARGET)
    other_row = next(r for r in service.queue.rows.values() if r.target_key == other)
    assert other_row.state == "pending"
