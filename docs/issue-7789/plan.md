# Issue #7789 — Implementation plan

1. `_issue_attachments_batch(repo_keys)`: repository-level prefix map; cache key is the normalized repo_keys tuple; OBS reads `issue_attachments/{owner}/{repo}/` once (cursor-paged), local backend lists the repo attachment root once; timeout falls back to an uncached read with a warning.
2. `_query_pr_subscription_events(..., light=False, pr_numbers=None)`:
   - `pr_numbers` narrows events/carrier/disposition/ticket SQL to target PRs (empty list short-circuits to empty).
   - `light=True` skips heavy columns (`result`/`failure_info`/`payload`), cascade attribution, review/intervention/task queries and diagnosis; keeps status/disposed parity from dispositions.
3. `list_repo_issues`:
   - Paged path reads the page-sized summary window (`_load_pr_summary_light_window`) for PR light ordering/total, then hydrates only page PR numbers via `_hydrate_pr_cards_by_numbers`; page PR projection/hydration is shared by `_finalize_pr_page_cards`.
   - Issue events/stage enrichment is narrowed to current-page issue numbers; attachments reuse the repository-level batch map.
   - `fields=basic` skips event/stage/attachment enrichment and projects cards to `number`/`title`/`state`/`status`.
4. Background maintenance: `drain_pr_summary_maintenance_once` drains the dirty queue / initializes scopes under a lease; initialization keeps in-process pending queue per scope so each batch does not re-scan `DISTINCT issue_id`. Read requests only read materialized rows or fall back to the legacy scan when summary is not ready.
5. Contract/docs: regenerate `src/api/frontend/shell/openapi.json`, document `fields` and narrowing hints in `help/api/11-issues.md`; numeric sources in `docs/issue-7789/numeric-basis.md`.
6. Tests: attachment repo map/OBS single scan, board-column sharing, cache single-flight, timeout fallback, summary initialization scan-once, paged event/PR hydration narrowing, basic projection, migration/read-only guards, and A13 observability contract.