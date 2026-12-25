# Issue #7789 — Numeric basis (B2)

Every operational number introduced by the list latency / PR summary change is
recorded here with its source. Measurements were taken on 2026-12-24 against
the production four-master deployment unless stated otherwise.

| Constant / threshold | Default | Source | Basis |
|---|---|---|---|
| `GRAPE_PR_SUMMARY_MAINT_BATCH` | 8 | Measured data | Production Issue #7799 investigation measured `rebuild_pr_summary` at ~0.18s per PR (986-card full backfill ~180s). A batch of 8 bounds one write-lock batch to ~1.4s, keeping maintenance pauses below the observed list request tail and below the 5s service P1 threshold. |
| `GRAPE_PR_SUMMARY_MAINT_IDLE` | 1.0s | Measured data | Empty production dirty-queue scan (`SELECT DISTINCT repo_key ... ORDER BY repo_key`) measured median 0.117ms, min 0.102ms, max 0.235ms over 30 runs (0 dirty rows). Polling at 1s adds <0.3ms per poll (<0.03% of one core); active writes also call `wake_pr_summary_maintenance()` immediately, so idle only bounds lease-failover wake latency. |
| `GRAPE_PR_SUMMARY_MAINT_PAUSE` | 0.2s | Measured data | Derived from measured ~0.18s single-PR rebuild: pause ~= one rebuild duration between write bursts; with batch 8 (~1.4s) + 0.2s pause, a 986-PR backfill completes in ~3.4min of background work while yielding the DB between batches. |
| `GRAPE_PR_SUMMARY_MAINT_LEASE_TTL` | 30s | Measured data + design constraint | Worst measured batch ~1.4s (8 x 0.18s); 30s is >20x that batch time, so a healthy drain always renews before expiry, while a crashed master's lease can be taken over within 30s. Lease renewal across consecutive batches is covered by `test_maintenance_loop_keeps_lease_across_batches`. |
| `GRAPE_PR_SUMMARY_FLIGHT_TIMEOUT` | 5.0s | Existing project record | Same freshness bound as `GRAPE_PR_SUB_CACHE_TTL`/`_cached_repo_list(5.0)` (existing project rationale: 5s list cache window, below the 8s frontend watchdog). Follower requests return legacy fallback if the leader does not finish inside the cache window. |
| `GRAPE_ISSUE_ATTACH_FLIGHT_TIMEOUT` | 5.0s | Existing project record + measured data | Aligned with the same 5s list-cache window / 8s frontend watchdog after removing the unexplained 20s wait. Measured repo-level OBS prefix scan is ~90ms for `grape-dev/grape` (98 attachment objects), so 5s is >50x the measured normal scan; on timeout the follower logs a warning and serves an uncached repo-level scan. |
| `GrapeIssueListP95High` threshold | 5s | Existing project record (production alert) | Matches the production P1 alert definition in force on 2026-12-24: "P1 · 用户接口 p95 超过 5 秒". Post-fix production route p95 was ~2.2s; A4 `<200ms` remains the longer-term target and is tracked in `pending-values.md`. |
| `GrapeIssueListPrSummaryRowsHigh` threshold | 500 rows | Existing project record + measured data | List `per_page` is capped at 100 (default 20), so a page-sized summary read is <=100 rows; 500 = 5x page cap leaves room for hydration bursts while staying below a full-repo scan. Production runtime has 3,042 summary cards and `grape-dev/grape` measured 770 PR cards, so a return to full-repo scanning crosses the threshold. |

## Verification
- Unit tests cover the maintenance lease lifecycle, bounded batches, scan-once initialization, single-flight cache dedupe and attachment timeout fallback.
- The production measurements above are the baseline for tuning; A3/A4 load-test evidence remains a separate follow-up (see `pending-values.md`).