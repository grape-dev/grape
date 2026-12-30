# Issue #7789 — Repo issue list page-narrowed aggregation

## Objective
- Keep `grape issues list` (`GET /api/issues/{owner}/{repo}`, operation `issues_list`) responsive on large repos by aggregating only the returned page.
- Provide a lightweight check-dup projection (`number`/`title`/`state`/`status`) and keep server-side `page`/`per_page`/`q`/`statuses` filtering semantics.
- Keep actionable narrowing hints for deep pagination and large queries.

## Scope
- In: `src/domains/runtime/routes/issues.py` paginated list path: page-number-scoped attachments, light PR subscription projection with page-only heavy hydration, `fields=basic` projection, contract/docs sync, regression tests.
- Out: CLI `--timeout` parser change lives in the separate `grape-cli` repo (tracked as cross-repo follow-up); no change to event/PR write paths or status sorting/total semantics.

## Acceptance
- Paged responses query attachments/events/stage only for page issue numbers.
- PR cards merge/sort in light mode; only page PR numbers are hydrated.
- `fields=basic` returns exactly `number`/`title`/`state`/`status` without heavy enrichment (the repo list path has no local label store; VCS label readback remains detail-only).
- Existing `q`/`statuses`/pagination semantics and tests remain intact.

## Follow-ups
- A3/A4 throughput and p50/p95 latency benchmarks against Issue #2403 targets remain tracked outside this fix; narrowed-path latency is guarded by the 20k-row tests in `tests/runtime/test_issue_6789_pr_intervention.py`.
- The first light PR subscription pass still reads all `#pr_%` events so PR pseudo-cards can be merged and counted in the paged total; narrowing it to page keys would change pagination semantics.
- Paged attachment narrowing issues one per-page-issue-number prefix enumeration with bounded concurrency (GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY, default 8); page size is capped at 100, avoiding a repo-wide object listing.
