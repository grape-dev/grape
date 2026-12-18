# Similar

`issue/similar.md` is the cross-issue layer above the individual issue directories. It groups issues by module feature so that a coding agent handling one issue can find the already-analyzed history about the same module feature without opening the other issues one by one.

## Format

```markdown
## uploader的大文件上传功能
- github-issue-123 — 大文件上传时出现 5xx 错误
- github-issue-120 — 大文件上传偶发 503 错误
- gitcode-issue-45 — 分片上传时最后一个分片失败

## payments的回调超时功能
- github-issue-125 — 支付回调偶发超时导致订单状态不更新
- github-issue-123 — 回调处理超过限制时订单状态停留
```

- Each group is introduced by a natural-language heading of the form `<module>的<feature>功能`, such as `uploader的大文件上传功能`. The heading is a natural-language title, not a structured key assembled from fixed fields.
- Under a heading, every entry has the same format: the issue directory name, an em-dash, and one sentence stating what the issue is about in that module feature, such as `大文件上传时出现 5xx 错误`. Entries carry no basis or why field.
- Entry order carries no meaning.
- A group has no item limit.
- One issue can appear in several groups when it concerns several module features, with one entry under each heading.

## Membership

Each issue's analysis states the module features it concerns. When an issue is generated:

1. `Generator` loads the published aggregate view through `KnowledgeStorePort.load_manifest(target)` and passes its existing headings to `ContextKind.build_extract_request`, so the extractor reuses an existing heading whenever one fits and creates a new heading only when none fits.
2. After validation, `ContextKind.build_aggregate_delta(snapshot, generated, AggregateView)` produces an `AggregateDelta` for the unit: it removes the unit's old entries and adds the new `(heading, line)` entries.
3. `QueuePort.mark_ready` stores the `AggregateDelta` with the unit's `WorkItem`. `Publisher.publish_batch` applies the pending deltas to the current aggregate view under the target lock, renders `similar.md` and the manifest aggregate entry, and publishes them in the same batch as the unit files.

Routine partial updates therefore add, move, or remove entries without renaming headings. Applying deltas under the lock against the fresh manifest avoids losing a concurrent unit's update; a stale `base_aggregate_input_hash` is rejected as a conflict.

A periodic automatic consolidation handles cross-issue heading cleanup. `Consolidator.run(kind)` is due according to `AggregateSchedule`; it builds an `AggregateRequest` from the aggregate view and units, calls `ExtractorPort.aggregate`, validates the result with `ContextKind.validate_aggregate`, renders the aggregate files, and publishes them through the same `Publisher` path. It may merge near-duplicate headings, normalize heading wording, and delete empty groups; it does not regenerate unit files or delete ready queue rows. If its base aggregate input hash is stale it recomputes/retries rather than overwriting newer membership. There is no manual step in any of these paths.

The manifest's aggregate entry stores the group state (headings and members), the input hash, and the hashes of `similar.md` and `index.md`. All of this is published only through `Publisher`.
