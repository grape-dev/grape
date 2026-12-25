# Architecture

## Overview

`grape-context` is a generic context engine with pluggable knowledge kinds and pluggable storage/extractor adapters. The engine owns the closed loop:

```text
Trigger → Evaluate → Generate → Publish → (published state)
                                    ↘ Governance / Evolution / Consolidate → back to the queue or Publisher
```

The implementation is split into:

- **Domain language** — types used by the engine and kinds; no external SDK types.
- **Ports** — boundaries to the external world and infrastructure.
- **ContextKind contract** — per-kind pure policy interface registered in `KindRegistry`.
- **Orchestration** — generic components `TriggerHandler`, `Evaluator`, `Generator`, `Publisher`, `Consolidator`, `GovernanceChecker`, and `EvolutionDecider`.
- **Core** — deterministic pure functions shared by the engine and kinds.
- **Adapters** — implementations of ports that translate between domain types and external systems.

The diagrams in [diagrams/grape-context-c4.drawio](diagrams/grape-context-c4.drawio) present the same architecture at four levels: L1 system context, L2 containers/modules, L3 components, and L4 issue use-case flow.

## Domain Language

The engine operates on these domain concepts:

- `ContextTarget` / `TargetKey` — the abstract target whose context is maintained. The current target binds to a Git repository through configuration.
- `UnitKey`, `SourceRef`, `UnitTrigger` — identity and trigger types for one knowledge unit.
- `Snapshot[K]` — the normalized input for a unit of kind `K`.
- `Generated[K]` — the validated extraction result for kind `K`.
- `FileSet` — logical generated files (path + content) under the context namespace.
- `Manifest`, `ManifestEntry`, `AggregateEntry` — the logical published index: per-unit kind, source reference, source hash, file hashes, kind version; aggregate entries hold group state, input hash, and files.
- `PublishedState` — logical `Manifest` + `FileSet`.
- `PublishBatch`, `PublishChange` — a batch of ready units and the change derived from the current manifest for `KnowledgeStorePort.publish`; `PublishChange` carries `base_manifest_hash` for optimistic conflict detection.
- `WorkItem` — queue scheduling record: target, kind, unit key, state, force flag, generated payload, rendered files, and optional aggregate delta.
- `AggregateView`, `AggregateDelta` — cross-unit aggregate input and incremental update; issue kind updates `similar.md` membership through these.
- `AggregateSchedule` — per target and kind due state (`last_run_at`, `next_due_at`).

`ExtractRequest[K]`, `AggregateRequest[K]`, `AggregateResult[K]`, `AssetRef`, and `Asset` complete the parameter language used by ports and kinds.

## Ports

All port operations accept and return domain types:

- `SourcePort` — `fetch_snapshot(SourceRef) → Snapshot[K]`, `fetch_asset(AssetRef) → Asset`. Inbound event translation lives in a driving adapter (`IssueSourceAdapter.handle_webhook`) which uses `ContextKind.normalize_event` and calls `TriggerHandler.ingest(UnitTrigger)`.
- `ExtractorPort` — `extract(ExtractRequest[K]) → Generated[K]` and `aggregate(AggregateRequest[K]) → AggregateResult[K]`. Backend A (native LLM) and backend B (Grape task execution system) implement this port; both are orthogonal to `ContextKind`.
- `KnowledgeStorePort` — `load_manifest(target) → Manifest`, `load_published(target) → PublishedState`, and `publish(target, change) → PublishedState | Conflict`. The current implementation is `GitStoreAdapter`.
- `QueuePort` — WorkItem lifecycle `upsert_pending`, `claim_due`, `mark_ready`, `fail`, `finish`, `complete_batch`; and AggregateSchedule operations `aggregate_due`, `mark_aggregate_done`.
- `LockPort` — target lock `acquire`, `renew`, `release`.
- `ConfigPort` / `ClockPort` — configuration and injectable time.

## ContextKind Contract

`ContextKind` is the domain policy contract for one knowledge kind. It is a pure strategy interface registered in `KindRegistry.resolve(kind)`; it does not perform I/O. The current implementation is `kinds/issue`.

Its responsibilities are:

- kind metadata: namespace, unit key rules, and validation of namespace/unit key ownership;
- event and snapshot mapping, `decode_snapshot → Snapshot[K]`, and `hash_snapshot`;
- extraction contract: `build_extract_request(snapshot, AggregateView) → ExtractRequest[K]`, `validate_generated → Generated[K]`;
- rendering: `render(Snapshot[K], Generated[K]) → FileSet`;
- optional aggregation hooks: `build_aggregate_delta(snapshot, generated, AggregateView) → AggregateDelta`, `apply_aggregate_deltas(AggregateView, deltas) → AggregateView`, `build_aggregate_request(units, AggregateView) → AggregateRequest[K]`, `validate_aggregate → AggregateResult[K]`, and `render_aggregate → FileSet`.

`ContextKind` never talks to Git, databases, model providers, or the network. Source I/O belongs to `SourcePort` adapters, storage mechanics to `KnowledgeStorePort` adapters, and model/task execution to `ExtractorPort` adapters.

## Orchestration

- `TriggerHandler.ingest(trigger)` validates target enabled state and binding, deduplicates/debounces, and calls `QueuePort.upsert_pending(work)`; it does not fetch snapshots or call models.
- `Evaluator.evaluate(work)` claims due work, fetches the unit snapshot through `SourcePort`, computes the content hash through `ContextKind`, compares it with the published manifest entry, and either finishes, drops (404/410), fails with backoff (transient error), or hands off to `Generator`.
- `Generator.generate(work, snap)` builds the extraction request with the published aggregate view, fetches assets for the kind, calls `ExtractorPort.extract`, validates and renders files, builds the optional `AggregateDelta`, and marks the work ready. Retryable failures fail the work with backoff; permanent image failures are recorded as error markers in `Generated.images`.
- `Publisher.publish_batch(batch)` is the only write exit. Under the target lock it loads the manifest, applies the batch with `base_manifest_hash` validation, applies aggregate deltas, and calls `KnowledgeStorePort.publish(target, change)`. It verifies the returned `PublishedState`, clears ready queue rows, and keeps ready work (generated + files + delta) on failure or conflict for retry without re-extraction.
- `Consolidator.run(kind)` periodically normalizes aggregates through `ExtractorPort.aggregate` and `ContextKind` validation/rendering, publishes through `Publisher`, and marks the aggregate schedule done. Routine membership updates happen in the normal generator → publisher path; consolidation merges near-duplicate headings, normalizes wording, and removes empty groups.
- `GovernanceChecker.inspect()` loads the published state, verifies manifest file hashes against the published files, re-enqueues mismatched units, and requests consolidation for mismatched aggregates. Source removal is not mirrored.
- `EvolutionDecider.decide(change)` judges manifest/kind schema versions, configuration fingerprints, render formats, and new fields; newer or corrupt state fails closed, incremental changes re-enqueue affected units, and a full rebuild is driven by callers looping the single-unit refresh API.

## Core

`core` contains pure, external-dependency-free helpers: canonical JSON and hashing, manifest validation/application/verification, state transitions and backoff, safe paths, and Markdown/frontmatter utilities. Kind implementations may reuse these pure helpers. All timestamps are normalized to UTC with fixed second precision for hashing.

## Storage and Publication

The current `KnowledgeStorePort` implementation is `GitStoreAdapter`:

- `load_manifest` reads `manifest.json` from the configured base branch (`base_branch`, falling back to the platform default branch); `load_published` returns `Manifest + FileSet`.
- `publish(target, change)` validates `change.base_manifest_hash`, verifies the base branch exists, builds the baseline tree from the base branch plus the rolling branch (`grape-context/<base>`) when an open pull request matches both head and base, maps logical `FileSet` paths under `grape-context/` (for example `issue/<unit_key>/issue.md` → `grape-context/issue/<unit_key>/issue.md`), creates one commit, pushes with lease semantics, creates or reuses the rolling pull request against the base branch, merges it, and confirms the base-branch manifest.
- `Manifest` is the logical domain object; `manifest.json` is the current Git adapter serialization. A different storage adapter persists the same logical state through the same port.

Publishing conflict, lost lock, push rejection, or merge failure aborts the batch or triggers publish backoff; queue rows remain ready with their generated payload/files for a retry.

## Extension Points

- A new `ContextKind` registers in `KindRegistry` and supplies its namespace, snapshot schema/hash, extraction contract, renderer, and optional aggregate hooks.
- A new storage implementation implements `KnowledgeStorePort`; the engine and kinds do not change.
- A new extraction backend implements `ExtractorPort`; `ContextKind` contracts and orchestration do not change.
