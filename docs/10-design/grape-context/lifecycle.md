# Lifecycle

## Architecture and Ownership

`grape-context` runs a generic engine over pluggable `ContextKind` implementations. The current kind is `issue`; future kinds (`repo`, `doc`, and others) plug into the same engine. The engine applies an event-driven trigger model: webhook events and explicit single-unit refresh calls produce scheduling work, while the scheduler only scans due retries, pending publishes, due aggregates, and governance checks. There is no active enumeration or full listing of source issues.

All state transitions use the domain language and ports:

- `SourcePort` reads the normalized unit snapshot and assets.
- `ExtractorPort` executes extraction and aggregation through backend A (native LLM) or backend B (Grape task execution system).
- `KnowledgeStorePort` reads and publishes the logical `Manifest` + `FileSet` (`PublishedState`); the current implementation is `GitStoreAdapter` writing the target Git repository.
- `QueuePort` owns `WorkItem` scheduling state and `AggregateSchedule` due state.
- `LockPort` owns the target lock; `ConfigPort` and `ClockPort` provide configuration and injectable time.

The logical `Manifest` is the content authority. The database queue is scheduling state only.

## Trigger and Queue

### Triggers

- A platform `issue.*` webhook event is normalized by `IssueSourceAdapter.handle_webhook` using `ContextKind.normalize_event` into a domain `UnitTrigger`, then passed to `TriggerHandler.ingest`.
- External Git platforms use the existing platform webhook endpoints (`/webhook/{provider}`, with the platform's registered verification secret); there is no grape-context-specific URL or token. After verification, the event process checks whether the repository matches an enabled target binding before recording a raw delivery in the management domain's webhook inbox through the standard cross-domain write path. The management process drains that inbox during its scheduler loop and calls `IssueSourceAdapter.handle_webhook` there, so only the management process normalizes events and changes target or unit scheduling state. Consumed delivery rows retain their `(repo_key, delivery_id)` key for the configured retention window, so a platform redelivery cannot re-enter `handle_webhook`.
- An administrator or caller can request a single-unit refresh through the HTTP management API (`POST /targets/{target}/units/{kind}/{unit_key}/refresh`; the issue-kind refresh is the current form). Callers that need a full rebuild loop this single-unit endpoint. The request carries the `force` option and only enqueues scheduling work; generation and publishing run asynchronously. Administrative control endpoints (`POST /due-scan`, `POST /consolidate`, `POST /governance/inspect`) accept the request, return `202` immediately, and run their work in a background task so no HTTP response is bound to LLM or Git I/O; failures are logged and surfaced through scan/evaluation metrics and target state.
- The scheduler runs due scans and wakeups for due retries, ready publish batches, `AggregateSchedule` due runs, and governance checks.

### Ingress

`TriggerHandler.ingest(trigger)`:

1. Loads target configuration through `ConfigPort` and validates that the target is enabled and the source binding is configured.
2. Deduplicates and debounces per kind (`min_regeneration_interval`); an active discussion that adds comments repeatedly is coalesced into one regeneration.
3. Calls `QueuePort.upsert_pending(work: WorkItem)`. The work item records target, kind, unit key, state, and `force`. Only `force` clears previously prepared generated content.

Ingress writes scheduling state only: it does not fetch a snapshot or call a model.

### Queue states

A `WorkItem` is in one of:

- `pending` — needs evaluation/generation or the source hash changed;
- `failed` — generation failed and is waiting for backoff retry;
- `ready` — generation succeeded and the generated payload, rendered files, and optional aggregate delta wait to be published.

`WorkItem` holds `generated`, `files`, and `aggregate_delta` while it is ready. Publish retries reuse these files and do not call the extractor again. A changed source hash discards the generated payload and returns the work item to `pending`.

A work item is removed when the published manifest confirms its generated `source_hash` is published, when `Evaluator` finds the source is explicitly gone (404/410), or when a source hash returns to the published hash during evaluation. Transient evaluation failures set `failed` with backoff.

## Evaluate

`Evaluator.evaluate(work)`:

1. Claims a due work item through `QueuePort.claim_due(now)`.
2. Reads the single-unit snapshot through `SourcePort.fetch_snapshot(work.source_ref)`. The source adapter never lists or enumerates all issues.
3. Computes the content hash through `ContextKind.hash_snapshot(snapshot)`.
4. Loads the published manifest through `KnowledgeStorePort.load_manifest(work.target)` and compares the hash with the `ManifestEntry.source_hash` for `work.unit_key`.
5. Branches:
   - Explicit 404/410 from the source: drop the work item; the published directory and manifest entry remain unchanged (source removal is not mirrored).
   - Hash equal to the published entry and not `force`: `QueuePort.finish(work)` (skip, no model call, no file written).
   - Hash changed, no entry, or `force`: hand the work item and snapshot to `Generator`.
   - Transient source failure (timeout, 5xx, authentication): `QueuePort.fail(work, backoff)`.

## Generate

`Generator.generate(work, snapshot)`:

1. Loads the published manifest and obtains its aggregate view (`manifest.aggregate_view`).
2. Builds the extraction request with `ContextKind.build_extract_request(snapshot, aggregate_view)`. The aggregate view supplies existing headings and other kind hints; for the issue kind it contains the existing `similar.md` headings.
3. For image assets referenced by the snapshot, fetches up to `asset_max_images` values through `SourcePort.fetch_asset`; references beyond that cap are recorded as permanent error markers without a network request. Retryable image failures (timeout, 5xx, 429) fail the work item with backoff so the same work item is retried; permanent failures (host outside the allowed set, non-image content type, explicit 404/410) are recorded as error markers in `Generated.images` and do not invent content.
4. Calls `ExtractorPort.extract(request)`. The extractor adapter dispatches to backend A (native LLM with independent configuration) or backend B (Grape task execution system restricted internal task). The backend is orthogonal to `ContextKind`.
5. Validates the output with `ContextKind.validate_generated`. For the issue kind the generated result contains `abstract`, `overview`, `topics[{heading, line}]`, and `images[{url, description | error}]`.
6. Renders logical files with `ContextKind.render(snapshot, generated)`:
   - `issue.md` via `IssueKind.render_issue_md(snapshot, generated.images)`: fixed front-matter/title/metadata/body/comments/image description order;
   - `abstract.md` and `overview.md` via `IssueKind.render_guides(snapshot, generated)`;
   - the `FileSet` paths are `issue/<unit_key>/{issue.md, abstract.md, overview.md}`.
   Rendering is pure; it produces a `FileSet` in memory and writes no files.
7. When the kind has an aggregate, computes `AggregateDelta` via `ContextKind.build_aggregate_delta(snapshot, generated, aggregate_view)`. For the issue kind this removes the unit's old `similar.md` entries and adds the new `(heading, line)` entries.
8. Calls `QueuePort.mark_ready(work, generated, files, aggregate_delta)`.
9. On extraction/validation failure, calls `QueuePort.fail(work, core.backoff(attempt))`; failures do not block other units in the same batch.

Image descriptions are part of the same extraction pass as the issue text; there is no separate image cache table, image retry row, or separate image model loop. Guides are generated from snapshot text only; image descriptions appear in `issue.md` and do not change `abstract.md` or `overview.md`.

## Publish

`Publisher` is the only write exit. `Publisher.publish_batch(batch)`:

1. Acquires the target lock through `LockPort.acquire(target, ttl, holder)` and renews it on a timer before one third of its TTL elapses. The lock is rechecked before publishing/pushing; a failed renewal or lost lock aborts the round without writing.
2. Loads the published manifest through `KnowledgeStorePort.load_manifest(target)`.
3. Builds the change with `core.apply_batch(manifest, batch)`, validating `base_manifest_hash` against the current manifest. Unit files, new `ManifestEntry` values, and the manifest patch are derived from ready work items.
4. Applies pending aggregate deltas under the lock: `ContextKind.apply_aggregate_deltas(manifest.aggregate_view, batch.deltas)` then `ContextKind.render_aggregate(view)`, producing `similar.md` and the manifest aggregate entry in the same batch.
5. Calls `KnowledgeStorePort.publish(target, change)`. The change carries `base_manifest_hash`; the port performs an atomic batch commit and returns `PublishedState` or raises `Conflict` if the base is stale or the commit cannot be completed.
6. In the current `GitStoreAdapter`, `publish` internally:
   - loads the published state and determines the baseline tree: when an open pull request exists for the rolling branch targeting the base branch, the baseline is the base branch tree with its `grape-context/` path replaced by the branch's current context tree; otherwise it is the base branch tree alone;
   - maps logical `FileSet` paths under `grape-context/` (for example `issue/<unit_key>/issue.md` → `grape-context/issue/<unit_key>/issue.md`) and merges the batch into the context path; paths outside `grape-context/` keep the base branch version;
   - creates one commit and pushes to the rolling branch derived from the base branch (`grape-context/<base>`; plain push when the branch did not exist, `--force-with-lease=<branch>:<expected>` when it did); a rejected lease or non-fast-forward rejection aborts as a publish failure;
   - updates an existing open pull request matching head and base, or creates one against the base branch with a fixed title and body, merges it automatically, and confirms the base-branch `manifest.json`;
   - serializes the logical `Manifest` to `manifest.json` only inside this adapter.
7. Verifies the returned `PublishedState` with `core.verify_published(published)` (manifest entries and file hashes).
8. Calls `QueuePort.complete_batch(keys)` to delete the published ready rows and updates target publish state.
9. On failure or `Conflict`, records publish backoff (attempts, next retry time, sanitized truncated error) and retains `ready + generated + files + aggregate_delta` so a retry does not re-run extraction. A failed merge is retried with backoff and never bypassed by writing the base branch. A configured base branch that does not exist fails publish explicitly and blocks further publish retries until the target configuration changes. The lock is always released by its holder.

## Manifest and Change Detection

The manifest is the content authority and is committed with the generated files. It has a `schema_version`; a version newer than the implementation, a kind version newer than the implementation, or an unparseable manifest fails closed instead of being interpreted under the wrong schema. When the manifest is missing or invalid, content is not silently regenerated by a background scan; an explicit full rebuild is driven by callers looping the single-unit refresh API.

For each unit the manifest records the kind, source reference, source configuration fingerprint, last-generated snapshot hash, kind version, and file hashes. For aggregates it records the kind, group state, input hash, and aggregate file hashes. An entry needs regeneration when its current snapshot content hash differs from the recorded `source_hash`; equal hashes skip generation. Model or prompt changes do not by themselves cause regeneration.

`GovernanceChecker` compares recorded file hashes with the published files. A mismatch means a file was deleted, edited, or corrupted by hand and causes the unit to be re-enqueued or the aggregate to be re-consolidated on the next check.

## Consolidation and Aggregates

Routine membership updates for `issue/similar.md` happen in the normal `Generator → Publisher` path through `AggregateDelta`. Periodically, `Consolidator.run(kind)` runs when its `AggregateSchedule` is due (`QueuePort.aggregate_due(kind)`):

1. Loads the manifest and builds an aggregate request from the units and current aggregate view via `ContextKind.build_aggregate_request`.
2. Calls `ExtractorPort.aggregate(request)` and validates the result with `ContextKind.validate_aggregate`.
3. Renders aggregate files via `ContextKind.render_aggregate` and publishes them through `Publisher.publish_batch` with `base_aggregate_input_hash`. A stale base or conflict recomputes/retries instead of overwriting newer membership.
4. Calls `QueuePort.mark_aggregate_done(target, kind, now)` only after publish succeeds.

Consolidation updates only aggregate files and the manifest aggregate entry; it deletes no queue rows and does not regenerate unit files. A failed consolidation leaves the existing aggregate files and schedule state unchanged. There is no manual step in either routine updates or periodic consolidation.

## Governance and Evolution

`GovernanceChecker.inspect()` loads `PublishedState` through `KnowledgeStorePort.load_published(target)` and verifies file hashes with `core.verify_file_hashes(published.manifest, published.files)`. A mismatched unit is re-enqueued through `QueuePort.upsert_pending`; a mismatched aggregate requests `Consolidator.request(kind)`. A source that is deleted or invisible is not mirrored: published files and the old manifest entry stay, and only the work item is dropped when evaluation receives an explicit 404/410.

`EvolutionDecider.decide(change)` handles schema, kind-version, configuration-fingerprint, render-format, and new-field changes. Newer or corrupt manifest/kind state fails closed. Incremental changes re-enqueue affected units through `QueuePort.upsert_pending`; a full rebuild is performed only by callers looping the single-unit HTTP refresh endpoint. There is no active full enumeration or source polling.

## Images and Safe Access

Image URLs are part of the issue snapshot and their descriptions are part of `Generated.images` produced in the same extraction pass; there is no image table and no separate pending-publish image state. Images in `issue.md` keep their original position, URL, and alt text with a generated description marker. Permanent failures write a failure marker in `issue.md`; retryable failures fail the generation round with backoff. Image binaries are not stored in the repository.

Image downloading uses a dedicated fetcher rather than the generic authenticated download helper: redirects are disabled and every hop re-validated, only https on a precise host match with the default port is accepted, DNS-resolved addresses are rejected if private, loopback, link-local, reserved, multicast, or IPv4-mapped IPv6, and authentication headers are attached only to allowed hosts. Size, timeout, and `image/*` from the response header are enforced. Allowed hosts and prefixes come from the platform card; when a card has no new image-host field, the allowed set falls back to values derived from its existing image and download base fields. The vision call takes image bytes and content type, never derives the media type from the URL suffix.

## Task Time

No refresh happens when a coding task starts, and no task waits for generation. The agent reads the latest committed snapshot in the store; the current issue's live text is carried by the task prompt as before. Creating a task may mark the issue dirty in the background as a hint to refresh sooner, without waiting for that refresh.

## Source Removal and Disabled Targets

When `Evaluator` receives an explicit 404/410 for a unit, the work item is dropped; no directory is changed, no special state is written, and the old manifest entry stays and is no longer compared. Authentication failures and 5xx are transient failures: the work item stays queued and is retried with backoff. No periodic reconciliation enumerates sources to detect removals.

A target whose configuration is disabled stops evaluation, generation, consolidation, and publish retries; enabling it again resumes existing scheduling and backoff state.

## Configuration Change

The manifest records the source configuration fingerprint (sorted `{short_name, provider, owner, repo}` entries). Source identity is part of the normalized snapshot structure and therefore part of the content hash, not read from configuration at render time. A changed configuration (a new short name, changed owner/repo, an added source) generates under the new identity while old directories stay in place. A cross-project source uses its own repository's bot token resolved from the source's canonical repository key; a missing token skips that source with a warning and does not affect other sources of the same target.

Source short names match `^[a-z0-9][a-z0-9-]*$`, are unique within a target's sources, and the provider must resolve to a registered platform card; owner and repository segments must contain no path traversal or empty segments.

## Concurrent Execution Safety

Queue rows are unique per target, kind, and unit. Ingress upserts retry after a concurrent insert conflict instead of failing, and target configuration upserts follow the same rule. A claim carries a lease through `next_retry_at`; marking a unit ready, recording a failure, or deleting a skipped or missing unit only succeeds while that lease still matches, so an older evaluation cannot overwrite or discard a newer trigger for the same unit. Publishing reloads ready rows under the target lock and batch completion removes only rows still in the ready state, preventing a second scheduler from publishing the same batch or deleting a trigger that arrived during publish. Aggregate publication skips identical materialization, and configuration-fingerprint evolution claims the fingerprint in the same transaction that enqueues the incremental rebuild, so multiple scheduler processes do not duplicate the rebuild.

## Locking, Timing, and Sanitization

Batch work holds the target's distributed lock through the bootstrap lock primitives with an explicit per-run holder. The lock is renewed on a timer before one third of its TTL elapses, is checked again immediately before publish/push, and is released only by its holder; a failed renewal or a lost lock aborts the round without writing. `scan_time_limit_seconds` bounds how long a round keeps claiming new work: once exceeded, the round stops claiming and leaves remaining scheduling state for the next round; a work item already claimed is bounded by its extractor backend timeout.

Platform times are parsed using the offset carried by the platform value; a time without an offset is warned and treated as UTC, never with the database timezone assumption. Times are normalized to UTC with fixed second precision before hashing so equivalent instants produce the same hash.

Stored errors and warnings are truncated and sanitized: URL queries and token-shaped strings are stripped, matching the log rules.

## Observability and Audit

`grape-context` emits Prometheus series through `src/kernel/grape_context_metrics.py`, registered in the shared observability registry: queue depth and oldest-row age by state, due-scan duration and results, evaluation outcomes, publish outcomes (success, failure, conflict, lock conflict), and publish retries scheduled. The management scheduler refreshes queue gauges after each scan. Structured logs cover webhook acceptance, scan summaries and failures, evaluation/generation failures, publish success/failure with retry delay, LLM and image requests (URL without userinfo/query, status, duration), and worker task lifecycle. Background and external operations create Tempo spans through `feature_span`/`external_call_span` and Pyroscope tags through `feature_profile`. Grafana dashboard `deploy/grafana/dashboards/grape-context.json` and zero-tolerance rules in `deploy/alerts.yml` consume these series.

The management write endpoints for target updates, unit refresh, due scan, consolidation, governance inspection, and evolution decisions write `audit_logs` rows with actor, target, action, result, and safe operation details. Webhook ingestion is token-authenticated and logged without credentials.
