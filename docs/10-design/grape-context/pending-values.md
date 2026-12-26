# Pending Values

This ledger records provisional configuration defaults and `<undecided: ...>` placeholders
that still need a measurement or product decision before being treated as final. Each
setting names its code location and override; no value is claimed as measured unless a
measurement is recorded with it.

## Context engine defaults

| Setting | Default | Override | Current status | Measurement needed |
|---|---:|---|---|---|
| `hcap` (navigation hop cap) | 2 | `GRAPE_CONTEXT_MAX_HOPS` | Provisional bound | Navigation depth distribution and cost per hop on real manifests |
| `max_budget` | 32 | `GRAPE_CONTEXT_MAX_BUDGET` | Provisional bound | Typical assemble budget needed by task prompts |
| `max_search_limit` | 64 | `GRAPE_CONTEXT_MAX_SEARCH` | Provisional bound | Search result count needed for real queries |
| `max_content_bytes` | 4194304 (4 MiB) | `GRAPE_CONTEXT_MAX_CONTENT_BYTES` | Provisional cap | Artifact content size distribution |
| `max_attempts` | 3 | `GRAPE_CONTEXT_MAX_ATTEMPTS` | Provisional retry cap | Source/extractor failure recovery-time distribution |
| `delivery_max_attempts` | 5 | `GRAPE_CONTEXT_DELIVERY_MAX_ATTEMPTS` | Provisional retry cap | Webhook delivery failure recovery-time distribution |
| `lease_seconds` | 60 s | `GRAPE_CONTEXT_LEASE_SECONDS` | Provisional lease | P99 job processing duration and safe reclaim window |
| `retention_seconds` | 604800 s (7 days) | `GRAPE_CONTEXT_RETENTION_SECONDS` | Provisional retention | Retention requirement for terminal jobs/deliveries and staged content |
| `policy_cache_seconds` | 5 s | `GRAPE_CONTEXT_POLICY_CACHE_SECONDS` | Provisional cache TTL | Authorization decision propagation tolerance vs. query load |
| `llm_timeout` | 30 s | `GRAPE_CONTEXT_LLM_TIMEOUT` | Provisional timeout | Configured LLM provider response-time P99 |
| `llm_max_tokens` | 800 | `GRAPE_CONTEXT_LLM_MAX_TOKENS` | Provisional cap | Extraction output length distribution |
| `max_snapshot_chars` | 200000 | `GRAPE_CONTEXT_MAX_SNAPSHOT_CHARS` | Provisional cap | Issue snapshot length distribution and model context budget |
| `llm_snapshot_chars` (LLM prompt slice) | 24000 | `GRAPE_CONTEXT_LLM_MAX_SNAPSHOT_CHARS` | Provisional truncation | Token budget of the extraction model; slice length beyond this silently drops content |
| `llm_response_bytes` | 2097152 (2 MiB) | `GRAPE_CONTEXT_MAX_RESPONSE_BYTES` | Provisional cap | LLM completion body size distribution |
| `llm_max_claims` | 16 | `GRAPE_CONTEXT_LLM_MAX_CLAIMS` | Provisional cap | Extraction claim count distribution |
| `max_comments` | 100 | `GRAPE_CONTEXT_MAX_COMMENTS` | Provisional cap | Comment count distribution on active issues |
| `default_ceiling` | `team` | `GRAPE_CONTEXT_DEFAULT_CEILING` | Provisional default | Product decision for the default visibility ceiling |
| Scheduler scan interval | 60 s | `GRAPE_CONTEXT_SCAN_INTERVAL_SECONDS` | Provisional loop interval | Due-work latency requirement and idle scan cost |
| `scheduler_max_jobs` | 16 | `GRAPE_CONTEXT_MAX_JOBS` | Provisional batch cap | Due-work backlog per scan round and safe batch throughput |
| `retry_backoff_base` / `retry_backoff_cap` | 2 s base, 300 s cap | `GRAPE_CONTEXT_RETRY_BACKOFF_CAP_SECONDS` | Provisional backoff | Failure recovery-time distribution for source/extractor retries |
| `policy_cache_max` | 1024 entries | `GRAPE_CONTEXT_POLICY_CACHE_MAX` | Provisional cache cap | Active principal/repo decision concurrency |
| `search_key_overfetch` | 2 | `GRAPE_CONTEXT_SEARCH_KEY_OVERFETCH` | Provisional overfetch | Ratio of filtered results needed when visibility/redaction hides hits |
| `search_content_overfetch` | 4 | `GRAPE_CONTEXT_SEARCH_CONTENT_OVERFETCH` | Provisional overfetch | Term-match candidate ratio before readability filtering |
| `search_expand_hops` | 1 | `GRAPE_CONTEXT_SEARCH_EXPAND_HOPS` | Provisional expansion | Token expansion depth and cost per search |
| `search_expand_terms` | 8 | `GRAPE_CONTEXT_SEARCH_EXPAND_TERMS` | Provisional expansion | Activated term budget per expansion hop |
| `search_term_limit` | 16 | `GRAPE_CONTEXT_SEARCH_TERM_LIMIT` | Provisional query-term cap | Query term length distribution and recall impact of truncating terms |
| `search_expand_seed_artifacts` | 4 | `GRAPE_CONTEXT_SEARCH_EXPAND_SEED_ARTIFACTS` | Provisional seed count | Expansion recall gain and latency cost per seed artifact count |
| `search_candidate_multiplier` / `search_candidate_floor` | 4x / 64 | `GRAPE_CONTEXT_SEARCH_CANDIDATE_MULTIPLIER` / `GRAPE_CONTEXT_SEARCH_CANDIDATE_FLOOR` | Provisional candidate cap | Recall loss from bounded SQL candidates vs. query latency at 50 tps and <200 ms |
| `expand_candidate_multiplier` / `expand_candidate_floor` | 8x / 32 | `GRAPE_CONTEXT_SEARCH_EXPAND_CANDIDATE_MULTIPLIER` / `GRAPE_CONTEXT_SEARCH_EXPAND_CANDIDATE_FLOOR` | Provisional expansion candidate cap | Expanded-term recall vs. expansion query cost |
| `search_term_count_limit` | 2000 | `GRAPE_CONTEXT_SEARCH_TERM_COUNT_LIMIT` | Provisional per-document term cap | Distinct term count distribution per document and index coverage |
| `TERM_MAX_CHARS` | 64 | none | Schema-bound token cap matching `term VARCHAR(64)` | Query term length distribution; changing requires term column and reindex review |
| `bm25_k1` | 1.2 | `GRAPE_CONTEXT_BM25_K1` | Provisional ranker | Term-frequency saturation on real context queries |
| `bm25_b` | 0.75 | `GRAPE_CONTEXT_BM25_B` | Provisional ranker | Document-length normalization on real context queries |
| `maintenance_interval` | 3600 s | `GRAPE_CONTEXT_MAINTENANCE_INTERVAL_SECONDS` | Provisional interval | Retention purge cadence vs. table growth |
| `scan_budget_seconds` | 30 s | `GRAPE_CONTEXT_SCAN_BUDGET_SECONDS` | Provisional bound | Scan latency budget versus backlog drain time |
| `sql_chunk_size` | 200 | `GRAPE_CONTEXT_SQL_CHUNK_SIZE` | Provisional chunk bound | SQLite/MySQL `IN (...)` parameter limits and batch query latency; 200 stays below the common SQLite/MySQL placeholder caps |

## Pending design decisions

| Item | Current state | Decision needed |
|---|---|---|
| `t_context_search_term` / `t_context_search_doc` partition and archival | Search index rows are content-addressed, derived data shared across versions and scopes; maintenance purges rows whose content hash has no artifact/staged/citation reference; rows can be rebuilt from content | Measure corpus row growth and search latency before choosing a partition key or archival strategy; any future move to separate storage or database FTS keeps the content-addressed rebuild path |

## Other pending values

| Setting | Default | Override | Current status | Measurement needed |
|---|---:|---|---|---|
| `GITHUB_GET_ATTEMPTS` | `<undecided: 需要上游 GitHub 错误率/限流配额与重试收益测量>` | `GITHUB_GET_ATTEMPTS` | Placeholder only; unset disables retries (single upstream attempt) | Sustained upstream GitHub error rate, rate-limit quota, and retry gain measurement |
| `GITHUB_RETRY_BACKOFF_BASE_SECONDS` | `<undecided: 需要上游错误恢复时延测量>` | `GITHUB_RETRY_BACKOFF_BASE_SECONDS` | Placeholder only; unset performs no backoff sleep | Upstream GitHub error recovery-time distribution |
| `UI_HOVER_CLOSE_DELAY_MS` | `<undecided: 需要交互可用性测试/明确产品要求>` | `GRAPE_FE_UI_HOVER_CLOSE_DELAY_MS` | Placeholder only; unset closes discovery menu on pointer leave without delay | Interaction usability test and explicit product requirement |
| `UI_DRAG_THRESHOLD_PX` | `<undecided: 需要交互可用性测试/明确产品要求>` | `GRAPE_FE_UI_DRAG_THRESHOLD_PX` | Placeholder only; unset treats any horizontal movement as drag | Interaction usability test and explicit product requirement |
| `PAGE_SIZE_DEFAULT` | `<undecided: 需要列表页性能与可用性测试/明确产品要求>` | `GRAPE_FE_PAGE_SIZE_DEFAULT` | Placeholder only; unset disables UI pagination and loads the full list | List-page performance and usability test, or explicit product requirement |
| `PAGE_SIZES` / `PAGE_SIZE_OPTIONS` | `<undecided: 需要列表页性能与可用性测试/明确产品要求>` | `GRAPE_FE_PAGE_SIZES` | Placeholder only; unset disables UI pagination and page-size options | List-page performance and usability test, or explicit product requirement |
| `UI_CONFIG_BOUNDS` | `<undecided: 需要各前端配置项的合法区间与产品上限依据>` | none | No default clamp bounds in server or client; env values validate format only and are used as configured | Legal range and product upper bounds for each frontend setting |
| `_REPO_PIN_LIMIT` | 10 | none | Provisional pin cap | Repository pin count distribution and list-page usability |