# Sources

## Source Platforms

An issue source is a platform and a project on it, configured as a binding under a `ContextTarget`. The current `issue` kind reads sources through Grape's VCS layer, which normalizes platform differences (API base, authentication mode, dialect, webhook shape) per platform card.

Each source has a short name configured for the target: `github`, `gitcode`, `gitee`, `gitlab`, and further platforms as they are added. A second configuration of the same platform uses its own short name so that its issue numbers do not collide with the first. The source short name is the first component of every issue directory name and of the `source` front-matter value. A short name matches `^[a-z0-9][a-z0-9-]*$`, is unique within a target's sources, and its provider must resolve to a registered platform card. Owner and repository segments must contain no path traversal or empty segment.

The canonical source identity used in front-matter is:

```text
<source>:<owner>/<repo>#<number>
```

The issue number is unique within one source's project.

Source identity is part of the normalized snapshot, not taken from configuration at render time. A source that names another project resolves its token from that project's repository key through the repository-level token lookup; a missing token skips that source with a warning, and the warning distinguishes a missing token from an authentication failure.

## Triggers and Source Reads

The source is trigger-driven. A platform `issue.*` webhook event is received by the platform event pipeline and passed to the issue-kind driving adapter (`IssueSourceAdapter.handle_webhook`), which normalizes it through `ContextKind.normalize_event` into a domain `UnitTrigger`. An administrator or caller can also request a single-unit refresh through the HTTP management endpoint for the target and unit. Both paths enter `TriggerHandler.ingest`, which validates the binding and writes scheduling state only; it does not fetch snapshots or call a model.

The normalized snapshot itself is read on demand by `Evaluator` through `SourcePort.fetch_snapshot(SourceRef)`; there is no active enumeration or full list of issues. A caller that needs a full rebuild loops the single-unit refresh API.

## Normalized Issue Snapshot

The issue snapshot is a platform-independent record built by the issue source adapter from the platform API. It contains only what the platform provides; an unsupported field stays absent.

- number, title, body, author, created time, updated time, state, labels, issue URL;
- comments in chronological order: comment id, author, time, body, replies-to relation from the platform's thread metadata when present, and a comment web address derived from the platform card;
- linked pull requests: number and URL;
- linked commits: sha and URL;
- the object that closed the issue when the platform names it;
- images: URLs in the body and comments, covering Markdown images, HTML `<img>` tags, and relative URLs resolved against the issue URL, each with its canonical key and full URL.

Platform capabilities that differ—webhook shape, thread/reply relations, linked objects, comment web addresses, image hosts—are declared per platform card or provider in the VCS layer. When a platform does not support a field, the snapshot omits it and no placeholder is created.

Platform times are parsed using their own offset; a value without an offset is warned and treated as UTC, never with the database timezone assumption. Times are normalized to UTC with fixed second precision before hashing.

## Content Hash

The issue kind computes a deterministic hash over the normalized snapshot fields that shape the generated files: source identity (short name, provider, owner, repo), number, title, body, author, created/updated times, state, labels in sorted order, comments in `(time, id)` order with author, time, body, reply relation and comment address, linked pull requests sorted by number, linked commits sorted by sha, the closing object, the issue URL, and image URLs in appearance order. The serialization sorts object keys, normalizes line endings, and omits absent fields rather than inserting placeholders. The hash is computed by `IssueKind.hash_snapshot` and is the sole signal for whether a unit's files need regeneration. Image descriptions are generated content and are not part of this hash.

## Source Removal

When an issue is deleted or becomes invisible on the platform, the source read returns an explicit not-found result (404/410). `Evaluator` drops the unit's queue row and does nothing to the published directory or manifest entry: the last snapshot stays as published. Authentication failures and server errors (5xx) are transient failures, so the work item fails and is retried with backoff.

There is no periodic reconciliation that enumerates all issues; source removal is handled only when that unit is evaluated after an explicit trigger or refresh.
