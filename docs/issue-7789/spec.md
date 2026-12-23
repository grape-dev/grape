# Issue #7789 — Repo issue list page-narrowed aggregation

## Objective
- Keep `grape issues list` (`GET /api/issues/{owner}/{repo}`, operation `issues_list`) responsive on large repos by aggregating only the returned page.
- Provide a lightweight check-dup projection (`number`/`title`/`state`/`status`/`labels`) and keep server-side `page`/`per_page`/`q`/`statuses` filtering semantics.
- Keep actionable narrowing hints for deep pagination and large queries.

## Scope
- In: `src/domains/runtime/routes/issues.py` paginated list path: page-number-scoped attachments, light PR subscription projection with page-only heavy hydration, `fields=basic` projection, contract/docs sync, regression tests.
- Out: CLI `--timeout` parser change lives in the separate `grape-cli` repo (tracked as cross-repo follow-up); no change to event/PR write paths or status sorting/total semantics.

## Acceptance
- Paged responses query attachments/events/stage only for page issue numbers.
- PR cards merge/sort in light mode; only page PR numbers are hydrated.
- `fields=basic` returns exactly `number`/`title`/`state`/`status`/`labels` without heavy enrichment.
- Existing `q`/`statuses`/pagination semantics and tests remain intact.
