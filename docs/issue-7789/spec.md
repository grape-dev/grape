# Issue #7789 — Repo issue list page-narrowed aggregation

## Objective
- Keep `grape issues list` (`GET /api/issues/{owner}/{repo}`, operation `issues_list`) responsive on large repos by aggregating only the returned page where possible.
- Provide a lightweight check-dup projection (`number`/`title`/`state`/`status`) and keep server-side `page`/`per_page`/`q`/`statuses` filtering semantics.
- Keep actionable narrowing hints for deep pagination and large queries.

## Implemented behavior
- Attachments use the repository-level batch map (`_issue_attachments_batch(repo_keys)`): one OBS prefix enumeration (or one local directory scan) per repo, cached for 15 seconds and shared by all list/board requests in the process. The list route does not enumerate per-issue prefixes from the current page.
- Events and stage maps are queried only for the issue numbers returned on the current page.
- PR subscription cards use the materialized summary window (`_load_pr_summary_light_window`) for merge/sort and total counts; only PR numbers that land on the page are hydrated with heavy fields via `_hydrate_pr_cards_by_numbers`.
- `fields=basic` returns exactly `number`/`title`/`state`/`status` without event/stage/attachment enrichment or PR heavy hydration.
- Summary maintenance runs in a background thread; GET requests never flush/backfill/rebuild summary rows and never hold the runtime write lock.

## Scope
- In: `src/domains/runtime/routes/issues.py` paginated list path, `src/domains/runtime/pr_subscription_summary.py` background maintenance/read helpers, `fields=basic` projection, contract/docs sync, regression tests.
- Out: CLI `--timeout` parser change lives in the separate `grape-cli` repo; no change to event/PR write paths or status sorting/total semantics.

## Acceptance
- Paged responses query events/stage/PR hydration only for page keys; attachments reuse the repo-level map shared across board columns.
- PR cards merge/sort in light mode; only page PR numbers are hydrated.
- `fields=basic` returns exactly `number`/`title`/`state`/`status` without heavy enrichment.
- Existing `q`/`statuses`/pagination semantics and tests remain intact.

## Follow-ups
- A3/A4 throughput and p50/p95 latency benchmarks against Issue #2403 targets remain tracked outside this fix; narrowed-path latency is guarded by the 20k-row tests in `tests/runtime/test_issue_6789_pr_intervention.py`.
- Paged attachment enumeration is intentionally repository-wide (not per issue number) because board columns open concurrently and share one cached repo prefix scan; see `docs/issue-7789/numeric-basis.md` for measured attachment latency and cache sizing.
- Pending threshold decisions are tracked in `docs/issue-7789/pending-values.md`.