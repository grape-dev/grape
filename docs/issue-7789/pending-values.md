# Issue #7789 — Pending values / decisions

Values whose final production target or threshold still needs a decision or
additional load-test evidence. Current defaults are recorded in
`numeric-basis.md`.

| Item | Current default | Pending decision / needed measurement | Owner / next step |
|---|---|---|---|
| `GrapeIssueListP95High` alert threshold | 5s warning (aligned with production P1) | Decide staged warning threshold vs A4 `<200ms` business target; measure production route p95/p99 distribution at 50tps for the summary path. | Load test (A3/A4) before tightening below 5s. |
| `GrapeIssueListPrSummaryRowsHigh` threshold | 500 rows (5x page cap) | Confirm production row-read p95 distribution after rollout; tune if hydration burst allowances change. | Observe `grape_runtime_issues_pr_summary_rows` histogram for one release cycle. |
| `GRAPE_PR_SUMMARY_MAINT_*` values | batch 8 / idle 1.0s / pause 0.2s / lease 30s | Re-check against measured per-batch time and dirty-queue drain latency under production load; values are env-overridable. | Tune from maintenance logs / MySQL slow-query evidence if needed. |