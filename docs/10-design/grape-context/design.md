# grape-context Design

> **Reference only.** This document describes the intended module layout, boundaries, and operating model for `grape-context`. It is non-normative: where this document and the ACI standard disagree, the ACI standard wins, and the implementation must follow the standard's objects, interfaces, and invariants.

## 1. Positioning

`grape-context` is Grape's implementation of an Agent Context Interface (ACI) engine. It turns source material (issues, pull requests, documents, uploads) into immutable, versioned context manifests and serves authorized, version-pinned views to consumers.

The engine is hosted inside the management (`mgmt`) process for the initial delivery. No separate service process is introduced yet. The module is designed with explicit port and adapter boundaries so that moving the engine to its own process later changes only the composition root, the adapters, and table ownership, not the ACI contract or the engine core.

The authoritative state lives in the management database and content-addressed blob storage. Repository files and Git branches are not the source of truth for context content, version, authorization, or redaction.

## 2. Standard and contract boundary

The ACI contract is an independent package:

```text
src/domains/context/aci/
├── models.py       ACI objects, enums, and result types
├── protocols.py    ACI-C (ContextConsumer), ACI-P (ContextProducer), ACI-G (ContextGovernance), ACI-K (ContextKind), and AgentContextInterface
└── rules.py        Pure predicates and candidate transformations
```

Versioning and negotiation:

- `ACI_VERSION = "v1"` is the current standard version; `ACI_SUPPORTED_VERSIONS` lists versions an implementation accepts.
- `Capabilities` carries `api_version` and `supported_versions` so consumers can discover the interface version before calling other operations.
- HTTP callers may send `X-ACI-Version`, `X-Context-API-Version`, or `api_version`; absent means `v1`, and an unsupported value returns `400 UNSUPPORTED_ACI_VERSION` listing the accepted versions. Every `/api/context/*` response carries `X-ACI-Version`.
- Adding an optional field or a new operation is backward compatible within the major version; changing an existing signature, field meaning, or state transition requires a new ACI version.

Rules of the contract package:

- No I/O, no database access, no HTTP, no framework imports.
- Every implementation and every consumer imports objects and rules from this package.
- Model-level invariants are fixed here; implementation details are not added to the contract.

The engine package depends only on the contract package and its own ports:

```text
src/domains/context/
├── domain/         Scope key normalization and other engine-local helpers
├── core/           ACI-C/P/G engine over ports (`engine.py`, `ports.py`)
├── kinds/          ACI-K ContextKind implementations (currently `issue`)
├── adapters/       Port implementations for VCS, LLM, authz, and optional blob storage
├── service.py      ACI-C/P facade (`ContextService`) and background production lifecycle
├── routes.py       HTTP handlers exposed under /api/context
├── scheduler.py    Delivery consumption and due-work loop invoked by the mgmt process
└── wiring.py       Composition root for the current mgmt-hosted deployment
```

Dependency rule: `domain`, `core`, and `kinds` must not import `src.domains.mgmt`, `src.domains.runtime`, `src.domains.authz`, a database driver, or an HTTP client. All external access goes through `adapters` implementing the protocols declared in `src/domains/context/aci/protocols.py`.

## 3. Scopes and identity

A scope is the isolation boundary for context versions, visibility, governance, and audit. Every object belongs to exactly one scope, and a manifest is published into exactly one scope. A scope identifier is opaque to ACI; its notation is a host convention.

A scope has a kind determined by the audience its content serves:

- **Repository scope** — context about one repository: issues, files, code semantics, derived views, and repository-local documents. Repository identity and access authority are those of the repository.
- **Organization scope** — context shared across repositories in an organization and not owned by any single repository: cross-repository relationship documents, dependency maps, shared architecture notes, and organization-wide indexes. Access authority is organization membership and roles.
- **Platform or global scope** — reserved for content that is shared across organizations when a host supports it; it is not a substitute for repository or organization ownership.

There is no global manifest; every scope has its own version counter, current pointer, ceiling, idempotency entries, approvals, redaction ledger, and audit stream.

A scope can contain units from multiple kinds and multiple producers; producer identity does not create separate scopes. A repository scope is the primary scope for repository collection, and its lifecycle is independent of automatic collection configuration:

- Any hosted repository can have a repository scope created on first use (event, upload, or explicit publication by an authorized principal).
- Automatic collection requires its own source configuration, but that configuration is not a prerequisite for reading, uploading, publishing, or governance of the scope.
- Repository access is checked against the authenticated principal and the repository, including organizations the repository is associated with; organization access is checked against the principal and the organization.

### 3.1 Ownership of documents and cross-scope context

Content is placed in the scope whose authority boundary matches the audience that must read and govern it, not the scope that happens to be mentioned in it:

- A document that describes one repository and should be governed by that repository's members belongs to that repository scope.
- A document that describes relationships between multiple repositories, or is shared by several repositories, belongs to the organization scope. It is not assigned to one repository merely because it references that repository.
- Repository-scoped content stays usable without organization ownership; organization scope is required only when content must be shared beyond one repository or describe cross-repository relations.

Cross-scope relationships do not become manifest edges. A manifest's edges are closed over the units of that manifest:

- A cross-scope reference is carried by a citation and a claim. The citation's source reference identifies the target scope, version, and unit (or another immutable revision), and the claim cites that citation. A consumer resolves the referenced scope and reads its published version.
- An organization scope may publish a local proxy unit that represents an external target, so consumers can navigate from an organization manifest to the proxy in the same manifest; the proxy carries its own visibility and lifecycle, and the external content is not copied into the organization manifest.
- Cross-scope redaction does not automatically propagate. A producer or governance process that copies content across scopes is responsible for reconciling redaction state in each scope.

Unit keys identify addressing within a scope. `View` values are `index`, `summary`, `overview`, `source`, `evidence`, and `aggregate`. A unit has separate artifacts per view. A manifest artifact entry is unique by `(unit_key, view)`.

## 4. ACI object model and persisted state

The engine persists the ACI objects as bounded rows, not as one manifest document per scope.

| Table | Content | Notes |
|---|---|---|
| `t_context_scope` | `scope`, `ceiling`, `current_version`, `next_version` | One row per scope; pointer advanced by compare-and-set |
| `t_context_version` | `scope`, `version`, `ceiling`, `manifest_hash`, `created_at` | Immutable version header; unique on `(scope, version)` |
| `t_context_manifest_artifact` | `scope`, `unit_key`, `view`, `valid_from_version`, `valid_to_version`, `visibility`, `status`, `content_hash` | Version-interval rows: a version resolves rows with `valid_from_version <= version` and `valid_to_version` NULL or >= version |
| `t_context_content` | `content_hash`, `encoding`, `content` | Content-addressed text/bytes, deduplicated across versions and scopes |
| `t_context_search_term` | `content_hash`, `term`, `tf` | Token index over content-addressed text used by `Search`; terms are lowercased words and CJK bigrams |
| `t_context_search_doc` | `content_hash`, `doc_len` | Document token length for BM25 ranking; shared across versions through content-addressed hashes |
| `t_context_manifest_claim` | `scope`, `claim_id`, `valid_from_version`, `valid_to_version`, `unit_key`, `state`, `evidence_json` | Version-interval rows across the manifest; unchanged claims keep their interval and state changes open a new interval, so `Cite` queries the unit structurally without copying every claim per version |
| `t_context_manifest_citation` | `scope`, `citation_id`, `valid_from_version`, `valid_to_version`, `source_ref`, `source_hash`, `verified` | Version-interval rows; unchanged citations keep their interval |
| `t_context_manifest_edge` | `scope`, `src`, `rel`, `dst`, `valid_from_version`, `valid_to_version` | Version-interval rows; indexed by source unit for bounded navigation |
| `t_context_idem` | `scope`, `idem_key`, `payload_hash`, `version` | Unique on `(scope, idem_key)`; `payload_hash` is the idempotency digest: manifest content hash for `Publish`, canonical logical payload digest for producer facades |
| `t_context_approval` | global `approval_id`, `scope`, `action`, `target_hash`, `requester`, `approver`, `state` | State machine transitions with compare-and-set |
| `t_context_redaction` | `scope`, `content_hash`, `action`, `reason`, `approval_id`, `actor`, `version` | Append-only ledger |
| `t_context_audit` | `actor`, `action`, `scope`, `purpose`, `base_version`, `new_version`, `idem_key`, `outcome`, `approval_id`, `reason` | Append-only write-attempt log |
| `t_context_access` | `actor`, `operation`, `scope`, `purpose`, `version`, `outcome`, `unit_key`, `view`, `query`, `result_count`, `content_hash`, `created_at` | Append-only read-access ledger |
| `t_context_staged` | `scope`, `content_hash`, `principal`, `created_at` | Staging metadata; not readable until published; publish requires content staged in the same scope |
| `t_context_source_hash` | `scope`, `unit_key`, `source_hash` | Change detection for automatic producers |

Non-ACI scheduling state is stored separately and never participates in ACI decisions:

| Table | Purpose |
|---|---|
| `t_context_job` | Pending evaluation or publication work, lease, attempts, retry state, and ready result; unique on `(scope, kind, unit_key)` |
| `t_context_delivery` | Verified webhook delivery inbox, deduplication, lease, attempts, and retry state |

Blob storage holds the bytes addressed by `content_hash`. Storage is content-addressed and deduplicated by hash. The content store is a `BlobStore` adapter over the shared storage abstraction (object storage when enabled, local storage otherwise); if a blob backend fails, the engine falls back to a `t_context_content` row. The `t_context_content` row holds bytes when blob storage is not configured and otherwise holds only a content-addressed reference used by publish-time presence checks; materialization reads the blob first. Both are addressed by the same hash.

Every artifact content hash is computed from the bytes. Before publication or materialization, the implementation must verify that the bytes match the hash.

Content-addressed search index rows are derived data, not authoritative context state. They are shared across versions and scopes through `content_hash`, can be rebuilt from the content store, and maintenance removes rows whose content hash has no artifact, staged, or citation reference. Partitioning or archival is a future operational decision recorded in `pending-values.md`; a move to a separate index store keeps the ACI search interface and the content-addressed rebuild path unchanged.

## 5. Write path

### 5.1 Single write exit

All state changes enter through the producer core (`ContextProducer`, ACI-P). There is no direct update path to versioned rows, no multi-writer route, and no in-place update of a published manifest:

- `Publish(env, base, idem_key, content_hash, manifest)` creates a new immutable version; `content_hash` is the manifest content hash and is recomputed and verified by the engine.
- `Retire`, `Redact`, `RestoreRedaction`, and `PublishClaimState` construct a candidate manifest and call the same publish transaction.
- `StageContent` writes a blob and staging metadata, creates no version, and changes no read result.

Publish transaction order:

1. Authorize the principal for the operation on the scope.
2. Check the idempotency key. A replay with the same `payload_hash` returns the recorded version without changing state; a reused key with a different `payload_hash` is rejected.
3. Require `base == current`, `manifest.version == next`, and `manifest.scope == scope`.
4. Require the manifest ceiling to equal the scope ceiling.
5. Require the candidate manifest to be well-formed: valid unit keys, views, visibility, lifecycle, claim states, unique `(unit_key, view)`, verified claim evidence, closed edges.
6. Apply the active redaction set to artifact lifecycle.
7. Write artifact, claim, citation, edge, content and version rows; advance `current_version` and `next_version` by compare-and-set; insert the idempotency entry; consume an approval if the operation requires one; append one audit event.
8. On any failure, roll back and leave the previous state unchanged.

`t_context_version` is immutable. Older versions remain readable even after a new version is published; redaction is evaluated globally against the active redaction ledger.

Each version resolves to a complete logical `Manifest`: rows in the manifest tables whose `valid_from_version <= version` and `valid_to_version` is NULL or >= `version` form the artifacts, claims, citations, and edges of that version. A publish runs a merge diff against the open interval rows (the rows with `valid_to_version IS NULL`): unchanged entries keep their existing interval open, changed or removed entries close at the previous version, and new entries open at the new version. Historical versions are therefore retained in full and reconstruct to the same canonical manifest hash, while unchanged content is stored once across versions instead of being copied per version (`Verify` still recomputes `manifest_hash` over the reconstructed manifest and compares it with `t_context_version.manifest_hash`). The `t_context_manifest_*` tables are the version-interval storage; the `t_context_artifact`, `t_context_claim`, `t_context_citation`, and `t_context_edge` tables are the legacy per-version layout, migrated by the `202612300003` backfill when present. When upgrading by wiping the legacy tables, the operator first copies them to `t_context_*_copy`, drops the `t_context_*` tables, upgrades, and then restores each scope's current version into the interval tables at version 0 with the manual migration script. The storage switch is not a rolling migration: old and new layouts must not share a scope while publishing.

### 5.2 Authorization

Authorization is evaluated before any state change. The implementation adapts the existing `authz` domain:

- `repo.context.read` for read operations.
- `repo.context.write` for upload, retire, redact, restore, and claim-state writes.
- `repo.context.review` for approving, rejecting, expiring, or otherwise reviewing approvals, for scope ceiling changes, and for reading scope audit/verification reports.
- `StageContent` and `Publish` are protocol primitives for the engine and protocol-credential producers; ordinary writers, API-key callers, and session-bound agents are denied those primitives and write through terminal facades (`Upload`, `Produce`, `Retire`).
- Session-bound principals (`agent:` / `takeover:`) are additionally restricted to the repository bound to their session.

The policy engine is a trusted input to the ACI model. The model enforces scope, ceiling, visibility, lifecycle, redaction, and authorization calls; correctness of ACLs, group membership, and deny rules is the policy engine's responsibility.

A refused write returns `denied`, leaves state unchanged, and appends an audit event with outcome `refused`.

### 5.3 Producer facade and protocol primitives

`Publish` is the protocol primitive and remains available for engines implementing versioned publication. Terminal producers do not construct manifests or manage protocol parameters:

- `produce(env, ProductionContribution, base_manifest=None)` merges the contribution onto the current manifest, or onto `base_manifest` when supplied, fills `version`, `scope`, and `ceiling`, takes the caller-supplied logical `idem_key` or an engine-generated operation token, derives the idempotency comparison from the canonical logical payload, and uses the current version as `base` (or `base_manifest.version` when supplied); a concurrent publish advances the scope and makes this attempt return `conflict` so the caller can retry from the same ready result. A supplied `base_manifest` must match the envelope scope and the scope ceiling.
- `upload(env, bytes, unit_key, title, visibility)` stages bytes, builds a `ProductionContribution` with a source artifact and a verified citation, and publishes through the same path.
- `retire` rejects unit keys owned by a registered `ContextKind` unless the caller is a protocol service principal; unit ownership is enforced on the shared write path, not only on upload.
- Upload visibility must not exceed the scope ceiling and must not exceed what the principal may share.
- An upload idempotency token covers unit key, content hash, visibility, title, and scope, so a retry is stable and a changed visibility is a distinct operation.
- A full-snapshot publish replaces the manifest and therefore requires the caller-observed `base`; the facade must not silently substitute the current version for snapshot replacement because that would hide lost updates.
- Content hash for a blob and operation payload digest for idempotency are distinct concepts and are computed separately.

## 6. Read path

Every read uses an authenticated `Envelope` containing `principal`, `scope`, `purpose`, and `clearance`, and a pinned published `version`.

Read gates, evaluated in order by pure rules:

1. Envelope scope matches the manifest scope.
2. Artifact visibility is within the manifest ceiling and the current scope ceiling.
3. Artifact visibility is within the viewer clearance.
4. Policy allows the read.
5. Artifact lifecycle is `active` and the content hash is not in the active redaction set.

Any failure returns the same `NotFound` outcome, whether the artifact is absent or unauthorized.

ACI-C operations (`ContextConsumer`):

- `Resolve(Envelope)` returns `ScopeInfo`: current published version and ceiling; redaction state belongs to governance/verify and is not exposed to consumers.
- `Read(Envelope, version, unit_key, view)` returns one artifact.
- `Search(Envelope, version, q, limit)` returns readable artifacts matching the query, at most `limit` results, with at most one representative view per unit (summary, overview, index, aggregate, evidence, then source); an exact `unit_key` query returns every readable view of that unit instead. Visibility, ceiling, clearance, lifecycle, and active-redaction filters are applied inside the bounded search query rather than after truncation.
- `Assemble(Envelope, version, budget)` returns at most the budget in search order, one representative view per unit; no ranking or synthesis is performed by the engine. A non-positive `limit` or `budget` returns no items, and negative values are invalid.
- `Navigate(Envelope, version, start, max_hops)` walks explicit manifest edges through visible units and returns `(unit_key, hops)` pairs for every visible unit reachable within each hop bound from `0` through `max_hops`; a hidden unit is never traversed or returned, an unknown version returns an empty result, `max_hops` above `Capabilities.hcap` returns an empty result, and a negative `max_hops` is invalid. It loads only the frontier units needed for each hop.
- `Cite(Envelope, version, unit_key, view)` returns `CitedClaim` entries (claim plus its citations) for a readable artifact; an unreadable or absent artifact returns the same `NotFound`, while a readable artifact without claims returns an empty list.
- `Materialize(Envelope, version, unit_key, view, content_hash)` re-checks readability and the active redaction set and returns bytes for a matching content hash.

HTTP read endpoints accept an omitted `version` by resolving the current version and then read one view through the same gates; callers that already have a pinned version pass it explicitly and the gate does not substitute a different version.

Every ACI-C read operation appends one access event to `t_context_access` with the actor, operation, scope, purpose, version, outcome (`found`, `empty`, `not_found`), addressed unit/view or query, result count, and returned content hash. The ledger is append-only and does not participate in read decisions: a failed append is logged and does not fail the read. `Access.List(scope, limit)` requires review permission and is used for engine-level optimization (hot units, unseen units, denial mix, pinned-version usage).

## 7. Generation contract (ACI-K)

Producers implement a `ContextKind` whose pure contract is `owns`, `unit_keys_from_event`, `snapshot_hash`, `plan`, and `resolve_plan`. `plan` returns a `ProductionPlan` of per-unit `ArtifactRecord` entries plus explicit edges, retired unit keys, and dropped edges; `resolve_plan` maps staged `(unit_key, view)` content hashes to a `ProductionContribution`.

Validation requires every evidence citation to be verified in the same contribution, every artifact visibility to be within the ceiling, and unique `(unit_key, view)` pairs. A kind owns a unit-key namespace through `owns(unit_key)`; every record unit key and retired unit key in its plan must satisfy that predicate, so a producer cannot overwrite or retire another producer's units. Edges are validated against the merged manifest: `Produce` merges the contribution onto the current manifest and then requires the complete candidate manifest to be well-formed, so an edge may connect to a unit already published by another producer in the same scope.

The transport-neutral protocol is `ContextKind` in `src/domains/context/aci/protocols.py`; `AgentContextInterface` combines `ContextConsumer`, `ContextProducer`, and `ContextGovernance`. The only extractor implementation in this delivery is the HTTP LLM extractor behind the extractor port; worker-task extraction is not part of the engine.

The issue kind maps issue webhook events to `issue:<number>` unit keys, hashes the issue snapshot and comments, builds an extraction request, validates the model output, and produces `source`, `summary`, `overview`, and `evidence` artifacts for the issue unit; the `evidence` artifact carries a JSON document mapping each manifest claim id to its statement, while the manifest claims reference the issue citation. Extraction validates the structured output and, when a field is missing or empty (for example a claim without a statement), sends the validation error back to the model for one bounded correction round before failing the job. Every claim statement is kept: `GRAPE_CONTEXT_LLM_MAX_CLAIMS` defaults to `0`, meaning no claim-count truncation; a positive value caps the number of claims retained. An extracted issue with no claims produces no claim entities rather than a placeholder claim without a statement.

The knowledge kind produces `knowledge:<source_key>` unit keys from a generic source snapshot. Event-derived kind instances accept triggers that map a platform event to a source key; for issue-derived knowledge the close trigger maps an issue close to `issue:<number>`, and the source adapter returns a snapshot carrying `source_key` and `source_type`. The extractor validates `summary`, a free-form Markdown `overview`, and `knowledge` items with an id, statement, and optional section label, then publishes `summary`, `overview`, and `evidence` artifacts; claims reference the snapshot citation. Every knowledge statement is kept: `GRAPE_CONTEXT_LLM_MAX_KNOWLEDGE_ITEMS` defaults to `0`, meaning no item-count truncation; a positive value caps the number of knowledge items retained. Any source type can register its own source adapter under its `source_key` prefix (for example `issue:` or a future `chat:`) without changing the kind. When extraction returns an empty knowledge array, an existing unit for that source is retired rather than replaced with empty content, and an empty plan is a successful no-op that records the source hash. A snapshot without `source_key` is rejected as invalid rather than treated as empty knowledge. A `knowledge:` unit stays inside the scope it was derived for.

### 7.1 Repository context model

A repository scope aggregates multiple producers and unit families. The repository kind is the ingestion skeleton, not a fixed repository document model.

- `repo` is the repository root unit, the anchor other units attach to; its view is not fixed to `index`. A repository overview or directory index is an optional view, not the shape of the repository itself.
- Repository content is addressed by separate units owned by their producer: `file:<path>` for files, and later `symbol:<...>`, `callchain:<...>`, or `graph:<...>` for derived code semantics. Unit keys stay opaque to ACI-C.
- Derived code semantics are separate units connected with edges to `file:` or `repo` (`contains`, `defines`, `calls`, `implements`, `references`) instead of being packed into the root repository unit.
- A unit's view follows its content shape: source artifacts use `source`, extracted or derived evidence uses `evidence`, aggregated views such as call chains or code graphs use `aggregate` where the content fits, and new view values are added to ACI only when the standard defines them.
- New unit families and edge relations are the producer's choice; the standard does not fix repository-derived schemas, and a future producer adds its own units and edges without changing the repository ingestion producer.
- Consumers traverse the graph with `Navigate` (`repo` -> `file:` -> `symbol:` -> `callchain:` / `graph:`) and ground claims with `Cite`, which links derived units back to the source citation.
- Any producer may publish derived units into the same repository scope; merged-manifest edge validation lets their edges target units already published by the repository ingestion producer.

No repository ingestion producer is registered in this delivery. A repository producer adds the `repo` root unit, file or derived units, and their edges as described above; symbol, call-chain, and code-graph units belong to separate producers, not fixed views of a repository kind.

## 8. Automatic production lifecycle

```text
webhook / explicit enqueue
  -> record verified event or enqueue one unit
  -> evaluator fetches source snapshot, hashes it, compares with t_context_source_hash
  -> unchanged source is skipped; changed or forced source continues
  -> generator calls extractor, validates, builds ProductionContribution, checks validFor
  -> ready job stores source hash and result
  -> publisher merges the contribution onto the current manifest and calls Publish
  -> new immutable version and audit event
```

- Ingress records scheduling state only (delivery inbox and job table); it does not fetch snapshots or call models.
- A source that disappears from the platform drops its work item; no published version is modified. Expiry and removal use `Retire` and `Redact`.
- Publishing conflicts leave state unchanged and are retried from the same ready result with the same logical token.
- Each new evaluation, including a forced reevaluation or a source snapshot that changes back to an earlier value, produces a new logical token stored with its ready result; retries of that ready result reuse the stored token. Automatic `retire_missing` work is an independent write attempt with its own idempotency token.
- Permanent validation failures stop automatic retry for that unit.
- Scheduling claims due deliveries and jobs in retry order with bounded batches; expired leases are reclaimed and capped by maximum attempts.

## 9. Runtime consumption

Task runtimes consume context through ACI-C rather than from Git branch state.

- Task startup does not write context files into the worktree or repository. The context engine never modifies `.git`, exclusion files, or workspace trees.
- The prompt supplies a pointer with the repository scope and the `grape context` CLI. The agent calls those commands when it needs context during execution.
- The CLI authenticates with the task's session token and calls the context interface. Each call carries the scope, a pinned version if known, and the specific ACI-C parameters (`unit_key`, `view`, query, budget, or navigation bounds).
- The first `Resolve` may record its version on the task for reproducibility. The task record does not store context bytes.
- If the scope has no published version, the unit has not been generated, or the principal cannot read it, the read returns a uniform not-found result and the task continues without context; task startup does not block on generation.
- Because the runtime reads from the platform rather than the branch, the same view does not depend on the worktree state of the task.

Scope discovery is a host-level API outside ACI-C: `GET /api/context/scopes` pages the readable published scopes for the authenticated principal (`scope`, `kind`, `current_version`, `ceiling`) with a keyset cursor over the scope column. Membership candidates are resolved from repository and organization tables, and each candidate is filtered through the context policy read decision (including the authz capability check when authz is enabled); only scopes with a current published version are returned. ACI-C calls still require one explicit scope; callers may use the discovery result to drive per-scope reads or searches.

## 10. Governance

Write authorization and audit apply to every write attempt, including refusals and conflicts.

High-impact operations require an approval:

- Redaction.
- Restoring a redaction.
- Restoring a claim to `active`.

Approval rules:

- A principal requests an approval for an action, scope, and target hash. The request starts `pending`.
- Only a distinct principal with review permission may approve or reject it. Self-approval is denied.
- Only `pending` approvals can be approved or rejected; `pending` or `approved` can be expired.
- An approval is effective only when `approved`, approved by a principal different from the requester, matching the action, scope, and target hash, and not consumed.
- Successful redaction, restore, or claim restoration consumes the approval in the same transaction; an approval cannot be replayed.
- Approval ids are globally unique. Reusing an existing approval id with a different requester, scope, action, or target hash is invalid; state transitions use compare-and-set.
- Every approval action and approval refusal appends an audit event, including attempts on an absent, out-of-scope, or non-pending approval.

Redaction records a hash in the append-only ledger and publishes a new version whose matching `active` artifacts are marked `redacted`; a hash that has never appeared in any published artifact of the scope is invalid and a hash already in the active redaction set is a conflict. A retired artifact keeps `retired` rather than becoming `redacted`. The active redaction set hides the hash from every version's reads, searches, navigation, and materialization. Restoring a redaction requires a separate approval and publishes a new version that clears the active redaction while recording the restore in the ledger; only `redacted` artifacts return to `active`, so a retired artifact is not revived.

`SetCeiling(scope, ceiling)` changes only the scope ceiling; a ceiling below the visibility of any artifact in the current published manifest is invalid and leaves state unchanged. The ceiling check reads the current version and applies the update with a row-level compare-and-set on both the scope's current version and current ceiling, so a concurrent publish or ceiling change makes one side conflict and retry; existing published versions keep their manifest ceiling. Read and search visibility checks use the stricter of the manifest ceiling and the current scope ceiling. Lookups of the effective ceiling for a version therefore take the minimum of the version ceiling and the scope ceiling.

`Verify(scope, version)` is read-only and reports manifest well-formedness and the active redaction set. `Audit.List(scope, limit)` returns write-attempt events for the scope; `Access.List(scope, limit)` returns read-access events for the scope. All three require review permission on the scope.

## 11. Upload

A user upload is a manual producer, using the same publish path as generated context and requiring `repo.context.write` (or a session-bound repository write):

1. The caller presents an authenticated envelope for a writable scope (repository or organization).
2. The caller submits bytes — the engine computes the content hash and stores bytes in content-addressed storage, recording staging metadata without creating a version.
3. The engine builds a `ProductionContribution`: a `source` artifact referencing the content hash, a verified citation whose source hash equals the content hash, optional claims citing it, and optional edges closed over the merged manifest.
4. The engine fills version, scope, ceiling, base, and idempotency token, validates well-formedness and visibility, and publishes.
5. Updating a document publishes a new content hash as a new version. Removing a document uses `Retire`. Removing sensitive content uses `Redact`.

Extraction, summarization, OCR, or indexing of an uploaded source are separate producers whose derived claims cite the uploaded source and pass the same validation and publish path.

The automatic Issue producer requires LLM extractor configuration (`LLM_BASE_URL` and `LLM_MODEL`, with `LLM_API_KEY` when the endpoint requires it). Missing configuration is a permanent configuration failure: the job is failed with a warning rather than retried as a transient extraction error.

## 12. Performance constraints

These constraints apply to storage and access paths, not only to tuning:

### Reads

- `Resolve` reads one scope row.
- `Read` is a point lookup on `(scope, version, unit_key, view)`; the version scope ceiling, manifest ceiling, and latest redaction state for the artifact are read in the same query.
- `Search` is constrained to a scope and version and bounded by a result limit; unit-key prefix matches are checked first, then a bounded SQL candidate set from content-addressed token postings ranked by BM25, and optional term expansion over the same scope and version. It does not scan all versions or all scopes or fetch unbounded postings into the application. Corpus statistics and term document frequencies are cached per `(scope, version)` for a short TTL and invalidated when the scope publishes or the index changes.
- `Assemble` is bounded by its budget and a hard upper limit.
- `Navigate` walks edges through the `(scope, version, src)` index for at most `max_hops` hops, returning an empty result before walking when `max_hops` exceeds `Capabilities.hcap`, and loading only visible unit endpoints.
- `Cite` loads the claims and citations needed for the requested unit.
- Active redaction lookup is one query over the redaction ledger, not a scan of all history; the active set is cached per scope for a short TTL and invalidated by redaction commits.
- A read does not load the whole scope, all versions, or the whole manifest.
- Scope discovery pages a bounded candidate set: repository and organization membership candidates are resolved from their own tables and cached for a short TTL, while the published-scope lookup applies the keyset cursor and page bound to the candidates and returns only scopes with a current published version.
- Kind ownership lookups query unit keys by prefix on the version's artifact index instead of loading every artifact in the scope.
- Knowledge extraction triggered by an issue close runs as its own source-hash keyed job; the `knowledge:` namespace is resolved by prefix and does not add a table or a scope.
- Read paths do not call the LLM or upstream source APIs.

### Writes

- `Publish` touches only rows for the new version and one scope-pointer update.
- Read access events are buffered and written in batches; the buffer flushes on threshold, interval, access-list reads, and maintenance, and a failed append never fails the read.
- Artifact rows store only the content hash; content is deduplicated by hash in the content store and blob store.
- Existing unchanged content does not rewrite blobs.
- The publish transaction uses row-level compare-and-set and unique constraints; no process-wide global lock and no distributed lock participate.
- Idempotent replay is a point lookup on `(scope, idem_key)` and never rewrites rows.
- Audit and access rows are append-only and indexed by scope and time.

### Scheduling and extraction

- Job claims are indexed by state and due time and use bounded leases.
- Each scan has a time budget and per-repository limit; repositories are rotated for fairness.
- Unchanged source snapshots skip extraction.
- LLM and asset requests have count, byte, and timeout bounds.
- Permanent validation failures stop retries instead of looping indefinitely.

### Authorization

- Policy decisions may be cached per principal, scope, capability, and policy version for a short TTL.
- Policy, redaction, approval, and lifecycle changes invalidate cached decisions through that short TTL.

## 13. Error model

| Condition | Result |
|---|---|
| Missing, unauthorized, or redacted artifact read | `NotFound` (uniform; no distinction) |
| Invalid manifest, invalid enum, duplicate unit/view, stale version, bad ceiling | `invalid` publish result; state unchanged |
| Stale base or version mismatch | `conflict`; state unchanged |
| Missing `write` permission or no effective approval, including self-approval | `denied`; state unchanged |
| Idempotent replay with same hash | original version returned |
| Reused idempotency key with different hash | `invalid` |
| Scope absent or principal cannot access repository | not found / forbidden at the transport boundary without leaking artifact existence |
| `Navigate` with `max_hops` above `Capabilities.hcap` or an unknown version | empty result; state unchanged |
| `Navigate` with negative `max_hops` | invalid (engine `Invalid`; HTTP query validation returns 422); state unchanged |
| `SetCeiling` below the visibility of an artifact in the current published manifest | invalid (`400 CONTEXT_INVALID`); state unchanged |
| `Redact` of a hash never published in any version of the scope | `invalid` (`400 CONTEXT_INVALID`); state unchanged |
| `Redact` of a hash already in the active redaction set | `conflict` (`409 CONTEXT_CONFLICT`); state unchanged |
| `RequestApproval` reusing an existing approval id with a different requester, scope, action, or target hash | `invalid` (`400 CONTEXT_INVALID`); state unchanged |
| Unsupported ACI version | `400 UNSUPPORTED_ACI_VERSION` with `supported_versions` |
| Extractor or upstream failure | bounded retry with backoff; published versions unchanged |
| Context unavailable to a running task | agent continues without context; no task failure |

## 14. Hosting in mgmt and path to a separate process

Current deployment composes the engine inside the mgmt process:

```text
mgmt process
  ├── grape_server.py        registers context routes
  ├── server_tasks.py        starts and stops the context due-scan loop
  ├── wiring.py              builds adapters and service
  └── adapters
        db_store   -> src/domains/mgmt/context_store.py (t_context_* rows and publish transaction)
        policy     -> ContextPolicy -> authz domain (repo.context.read/write/review for repo scopes, org.context.read/write/review for org scopes)
        blob       -> BlobStore over the shared storage abstraction (object/local storage); falls back to t_context_content
        source     -> IssueSourceAdapter -> VCS API for issue snapshots and comments
        extractor  -> LLMExtractor -> LLM HTTP endpoint
        auth       -> routes._envelope from the authenticated request
        queue      -> DbContextStore (t_context_job / t_context_delivery)
```

Tables belong to `mgmt` in the table ownership registry while hosted there. Only adapters access mgmt storage and services.

`/api/context/*` routes participate in the global authz PEP middleware and map to `repo.context.read` / `repo.context.write` / `repo.context.review` for repository scopes and `org.context.read` / `org.context.write` / `org.context.review` for organization scopes; the scope (`repo:<provider>:<owner>/<repo>` or `org:<org_id>`) is carried in the request query or JSON body. Repository scopes resolve through repository membership and each organization associated with the repository; organization scopes resolve through organization membership and roles. Ingress from the event process reaches the engine through the cross-domain write channel (`cross_write`), not through a direct in-process mgmt call.

A future move to a separate `context` process changes only:

1. `adapters` implementations — database connections, policy calls over the service bus, and request authentication.
2. `wiring` and a new server entrypoint — lifecycle, scheduler loop, health check, and gateway routing for `/api/context/*`.
3. Table ownership — move `t_context_*` tables from `mgmt` to `context`.

The contract package, engine core, kinds, service facade, HTTP routes, and pure rules remain unchanged.

## 15. Non-goals and explicit assumptions

The ACI standard proves governance and consistency invariants of the protocol model. The following are explicit implementation assumptions or future extensions, not properties of the model:

- Policy allows/write decisions are trusted inputs; ACL and PDP correctness belong to the policy engine.
- Content addressing relies on a collision-resistant hash and verified bytes-to-hash integrity in the implementation.
- `Citation.verified` records integrity and structural linkage, not source trustworthiness or factual correctness.
- Concurrency safety relies on storage compare-and-set and unique constraints; the model is a sequential state machine over an explicit `base`.
- Audit persistence and append-only storage are storage obligations; the model defines append semantics.
- Retrieval quality, embeddings, ranking, and query language are implementation freedom; current search is bounded BM25 over a content-addressed token index with optional query-term expansion.
- Wall-clock time, TTL, as-of reads, and push subscriptions are not part of the initial standard interface; `Changes(Envelope, since_version)` is pull introspection over version numbers.
- Automatic cross-scope federation, mirroring, and global search indexes are out of scope; cross-scope references are explicit citations or local proxies as described in the scope model.
- Fine-grained per-document ACLs, entity-level versioning, compaction, and rich graph inference are out of scope for this delivery.
- No Git branch, pull request, merge, or worktree file layout participates in context authority or versioning.