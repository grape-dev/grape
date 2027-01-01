# Pending Values — Issue #7924

| Constant | Env Override | Behavior when unset/invalid | Source / Rationale |
|---|---|---|---|
| `ISSUES_FULL_LIST_MAX_ROWS` | `ISSUES_FULL_LIST_MAX_ROWS` | `issues_full_list_max_rows()` returns `None`; `per_page=0` without status/statuses filter returns 503 `FULL_LIST_GUARD_UNAVAILABLE` (fail-closed) | `<undecided: 需要仓库需求行数分布与全量调用方流量测量，或业务要求登记>` |
| `PR_CARD_COUNT_FETCH_SIZE` | `GRAPE_PR_CARD_COUNT_FETCH_SIZE` | unset => `cursor.fetchmany()` uses driver default array size; optional positive override | `<undecided: 需要 PR 订阅卡片行数与单行体积测算>` |
| `LOOP_STATS_RESPONSE_BYTES_BUCKETS` | — | Uses Prometheus `Histogram` default buckets (no custom bucket literals) | `<undecided: 需要响应体积分布测量；当前按闸门改用 Prometheus 默认桶>` |

Deployment must set `ISSUES_FULL_LIST_MAX_ROWS` to enable the full-list escape
guard; until calibration is complete use a value chosen by the release owner
and record the basis in the release ticket.
