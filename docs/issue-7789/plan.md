# Issue #7789 — Implementation plan

1. `_issue_attachments_batch(repo_keys, numbers=None)`: optional page-number filter; cache key includes normalized numbers; OBS reads each `{prefix}/{number}/` per page issue number with bounded concurrency (GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY), local backend reads only those issue dirs.
2. `_query_pr_subscription_events(..., light=False, pr_numbers=None)`:
   - `pr_numbers` narrows events/carrier/disposition/ticket SQL to target PRs (empty list short-circuits to empty).
   - `light=True` skips heavy columns (`result`/`failure_info`/`payload`), cascade attribution, review/intervention/task queries and diagnosis; keeps status/disposed parity from dispositions.
3. `list_repo_issues`:
   - Paged path fetches light PR cards for merge/sort, then hydrates only page PR numbers via `pr_numbers`.
   - Paged attachment batch receives current-page issue numbers.
   - `fields=basic` skips event/stage/attachment enrichment and projects cards to `number`/`title`/`state`/`status`.
4. Contract/docs: regenerate `src/api/frontend/shell/openapi.json`, document `fields` and narrowing hints in `help/api/11-issues.md`.
5. Tests: attachment prefix narrowing, paged attachment/event/PR hydration narrowing, basic projection.
