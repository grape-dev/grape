# Numeric Values and Pending Evidence

Status legend: `<undecided: ...>` means no final source has been established and the default is a provisional placeholder; a `Provisional` row records an operational default whose production value still needs measurement. Each row is evaluated against the five sources (existing spec/standard, vendor/platform limit, measured data, repository precedent, or explicit project record); values below are not claimed as measured unless a measurement is named.

| Setting | Default | Override | Current status | Measurement needed |
|---|---:|---|---|---|
| `min_regeneration_interval` | 60 s | `GRAPE_CONTEXT_MIN_REGENERATION_INTERVAL` | Provisional coalescing window | Issue webhook burst interval and acceptable regeneration latency on a busy repository |
| `aggregate_interval_seconds` | 86400 s | `GRAPE_CONTEXT_AGGREGATE_INTERVAL_SECONDS` | Provisional consolidation cadence | Required freshness of `similar.md` and issue-set churn rate |
| `governance_interval_seconds` | 3600 s | `GRAPE_CONTEXT_GOVERNANCE_INTERVAL_SECONDS` | Provisional drift check cadence | Tolerated duration of undetected manual edits to published context files |
| `evolution_interval_seconds` | 3600 s | `GRAPE_CONTEXT_EVOLUTION_INTERVAL_SECONDS` | Provisional evolution check cadence | Tolerated propagation delay for configuration and rendering changes |
| `retry_backoff_base` | 30 s | config file | Provisional exponential backoff base | Source and extraction dependency recovery-time distribution |
| `retry_backoff_cap` | 3600 s | config file | Provisional exponential backoff cap | Maximum acceptable retry delay during dependency outages |
| `publish_backoff_base` | 60 s | config file | Provisional publish backoff base | VCS merge and commit failure recovery-time distribution |
| `publish_backoff_cap` | 3600 s | config file | Provisional publish backoff cap | Maximum acceptable delay before republishing a ready batch |
| `lock_ttl` | 120 s | `GRAPE_CONTEXT_LOCK_TTL` | Provisional distributed lock TTL; renewal runs at one third TTL | P99 publish duration for target repository sizes |
| `claim_lease_seconds` | 900 s | config file | Floor is `max(configured, 1.5 x extraction budget)`; extraction budget is `max(worker timeout, LLM timeout + asset timeout x asset_max_images)` | P99 end-to-end unit evaluation duration and slowest configured backend |
| `scan_time_limit_seconds` | 300 s | `GRAPE_CONTEXT_SCAN_TIME_LIMIT_SECONDS` | Provisional due-scan wall-clock budget | Due-scan P99 duration at production target volume |
| `per_target_scan_limit` | 50 | config file | Provisional per-target claim budget | Per-scan throughput and fairness across enabled targets |
| `list_ready_limit` | 50 | config file | Provisional ready-batch read limit | Publish batch size versus Git commit/tree size and VCS limits |
| `webhook_max_attempts` | 5 | config file | Provisional management webhook inbox retry cap; matches the platform webhook inbox retry budget | Sustained webhook failure rate and dead-letter retention requirement |
| `webhook_retention_seconds` | 604800 s (7 days) | config file | Consumed delivery-ID retention matching platform webhook inbox dead/archive retention | Platform webhook replay window requirement |
| `asset_timeout_seconds` | 20 s | config file | Provisional per-image download timeout | Image host response-time P99 |
| `asset_max_images` | 8 | config file | Provisional image count cap | Issue image count distribution and vision token budget |
| `asset_max_bytes` | 10485760 B (10 MiB) | config file | Provisional image byte cap | Issue image size distribution and memory budget under concurrent extraction |
| `llm.timeout` | 120 s | config file | Provisional LLM request timeout; keep at or below the upstream gateway timeout (measured about 60 s in deployment; 120 s exceeds it and lets the gateway return 504 first) | Configured LLM provider response-time P99 |
| `llm.max_images` | 8 | config file | Provisional vision image cap | Vision token budget and issue image count distribution |
| `worker.timeout_seconds` | 600 s | config file | Provisional worker task timeout | Worker extraction P99 duration and task timeout policy |
| `worker.poll_interval` | 2 s | config file | Provisional result polling interval | Acceptable task-result latency versus poll load on `agent_tasks` |
| `published_fetch_concurrency` | 4 | config file | Provisional VCS parallel read limit | Upstream VCS API rate-limit budget and published file count per target |
| `git_timeout_seconds` | 300 s | config file | Provisional git clone/fetch/push timeout | Git operation P99 duration over target repository sizes |
| `GRAPE_CONTEXT_SCAN_INTERVAL_SECONDS` | 60 s | environment | Provisional scheduler loop interval | Due-work latency requirement and idle scan cost |
| `GRAPE_CONTEXT_SEARCH_STATS_CACHE_TTL` | 60 s | environment | Provisional per-version search corpus/DF cache TTL | Query mix and acceptable recall/latency under content churn |
| `GRAPE_CONTEXT_SEARCH_STATS_CACHE_MAX` | 256 | environment | Provisional cache entry bound | Active scope/version working set distribution |
| `GRAPE_CONTEXT_ACCESS_FLUSH_THRESHOLD` | 64 | environment | Provisional read-access buffer flush size | Read QPS per process and acceptable access-ledger visibility delay |
| `GRAPE_CONTEXT_ACCESS_FLUSH_INTERVAL` | 5 s | environment | Provisional read-access buffer flush interval | Acceptable access-ledger delay vs write amplification |
| `GRAPE_CONTEXT_REDACTION_CACHE_TTL` | 5 s | environment | Provisional active-redaction set cache TTL per scope | Redaction propagation latency requirement |
| `GRAPE_CONTEXT_ACCESS_BUFFER_MAX` | 4096 | environment | Provisional upper bound for buffered read-access rows | Memory budget under sustained access-ledger write failures |
| `GRAPE_CONTEXT_REDACTION_CACHE_MAX` | 256 | environment | Provisional bound for active-redaction cache scopes | Number of active scopes per process |
| `MYSQL_COMPAT_MULTIROW_MIN_ROWS` | 8 | environment | Provisional minimum row count for multi-row INSERT expansion | Measured round-trip vs packet-size tradeoff on target MySQL deployments |
| `MYSQL_COMPAT_MAX_PARAMS` | 1000 | environment | Provisional parameter budget per expanded INSERT | MySQL deployment placeholder limit and packet-size measurements |
| `GRAPE_CONTEXT_RELEVANCE_CACHE_SECONDS` | 5 s | environment | Event-process cache for configured target-bindings check; collapses burst webhooks to one management query per window | Target-config propagation delay requirement versus webhook query load |
| `GRAPE_CONTEXT_SCOPE_DISCOVERY_CACHE_SECONDS` | 5 s | environment | Provisional candidate scope cache TTL for `GET /api/context/scopes` | Membership-change propagation delay versus discovery query load |
| `GRAPE_CONTEXT_SCOPE_DISCOVERY_CACHE_MAX` | 1024 | environment | Provisional bound for candidate scope cache entries | Concurrent-user count and per-user membership fan-out distribution |
| `DEFAULT_LIMIT` / `MAX_LIMIT` | 50 / 200 | none | Provisional page bounds for `GET /api/context/scopes` (`src/domains/context/adapters/scope_directory.py`) | Per-request candidate fan-out, response-size budget, and concurrency/throughput at target scale |
| `GRAPE_CONTEXT_LLM_MAX_CLAIMS` | 0 (unlimited) | environment | Claim-count cap for issue extraction; `0` keeps every extracted claim statement | Claim count distribution per issue and evidence artifact size budget |
| `GRAPE_CONTEXT_LLM_MAX_KNOWLEDGE_ITEMS` | 0 (unlimited) | environment | Knowledge-item cap for knowledge extraction; `0` keeps every extracted knowledge statement | Knowledge item count distribution per source and evidence artifact size budget |
| `_CONFIRM_ATTEMPTS` / `_CONFIRM_INTERVAL_SECONDS` | 5 / 1 s | code constant | Bounded read-after-merge confirmation | VCS default-branch visibility lag after merge |
| Linked PR pagination (`max_pages=2`) | 2 pages | code constant | Bound on upstream reads | Linked PR page distribution per issue |
| `GITHUB_GET_ATTEMPTS` | `<undecided: 需要上游 GitHub 错误率/限流配额与重试收益测量>` | `GITHUB_GET_ATTEMPTS` | Placeholder only; unset disables retries (single upstream attempt) | Sustained upstream GitHub error rate, rate-limit quota, and retry gain measurement |
| `GITHUB_RETRY_BACKOFF_BASE_SECONDS` | `<undecided: 需要上游错误恢复时延测量>` | `GITHUB_RETRY_BACKOFF_BASE_SECONDS` | Placeholder only; unset performs no backoff sleep | Upstream GitHub error recovery-time distribution |
| `UI_HOVER_CLOSE_DELAY_MS` | `<undecided: 需要交互可用性测试/明确产品要求>` | `GRAPE_FE_UI_HOVER_CLOSE_DELAY_MS` | Placeholder only; unset closes discovery menu on pointer leave without delay | Interaction usability test and explicit product requirement |
| `UI_DRAG_THRESHOLD_PX` | `<undecided: 需要交互可用性测试/明确产品要求>` | `GRAPE_FE_UI_DRAG_THRESHOLD_PX` | Placeholder only; unset treats any horizontal movement as drag | Interaction usability test and explicit product requirement |
| `PAGE_SIZE_DEFAULT` | `12` | `GRAPE_FE_PAGE_SIZE_DEFAULT` | Default page size; single default source `src/api/frontend_flags.py`; env override only | 明确产品要求：Loop 分页默认 12 条 |
| `PAGE_SIZES` / `PAGE_SIZE_OPTIONS` | `12,24,48` | `GRAPE_FE_PAGE_SIZES` | Page-size options; single default source `src/api/frontend_flags.py`; env override only | 明确产品要求：Loop 分页选项 12/24/48 |
| `TEMPLATE_PAGE_SIZE_DEFAULT` | `10` | `GRAPE_FE_TEMPLATE_PAGE_SIZE_DEFAULT` | Default page size for templates page; single default source `src/api/frontend_flags.py`; env override only | 明确产品口径：模板页与需求表格一致，默认 10 条 |
| `TEMPLATE_PAGE_SIZES` | `10,20,50,100` | `GRAPE_FE_TEMPLATE_PAGE_SIZES` | Page-size options for templates page; single default source `src/api/frontend_flags.py`; env override only | 明确产品口径：模板页与需求表格一致，分页选项 10/20/50/100 |
| `UI_CONFIG_BOUNDS` | `<undecided: 需要各前端配置项的合法区间与产品上限依据>` | none | No default clamp bounds in server or client; env values validate format only and are used as configured | Legal range and product upper bounds for each frontend setting |
| `SCENE_AI_JOB_TTL_SECONDS` | `<undecided: 需要单次 LLM 生成耗时分布（P50/P95）实测>` | `GRAPE_SCENE_AI_JOB_TTL_SECONDS` | Placeholder only; unset keeps terminal jobs until the next submit clears them (no time-based expiry) | Single LLM round-trip duration distribution, concurrent submit rate, gateway rate-limit budget |
| `SCENE_AI_JOB_MAX_ENTRIES` | `<undecided: 需要并发与提交速率实测>` | `GRAPE_SCENE_AI_JOB_MAX_ENTRIES` | Placeholder only; unset clears every terminal job on the next submit and keeps in-flight ones | Concurrent submit rate and acceptable in-process retention |
| `SCENE_AI_JOB_MAX_RUNNING` | `<undecided: 需要 LLM 网关限流阈值实测>` | `GRAPE_SCENE_AI_JOB_MAX_RUNNING` | Placeholder only; unset runs the executor serially (one worker) | Gateway concurrency limit and P95 latency at that concurrency |
| `SCENE_AI_JOB_MAX_PENDING` | `<undecided: 需要真实提交速率与排队时长实测>` | `GRAPE_SCENE_AI_JOB_MAX_PENDING` | Placeholder only; unset queues nothing (saturated submits get HTTP 429) | Real submit rate and tolerable queue wait |
| `SCENE_AI_ERROR_MAX_CHARS` | `<undecided: 需要网关/LLM 异常串长度分布实测>` | `GRAPE_SCENE_AI_ERROR_MAX_CHARS` | Placeholder only; unset stores the full error text | Gateway/LLM exception message length distribution |
| `PERSONAL_LOOP_NAME_MAX` | `<undecided: 需要个人 Loop 标识长度分布实测>` | `GRAPE_PERSONAL_LOOP_NAME_MAX` | Placeholder only; unset keeps the source identifier untruncated (unique index still guarantees uniqueness) | Live identifier length distribution for personal Loops |
| `PERSONAL_LOOP_NAME_TRY_MAX` | `<undecided: 需要同名复制次数分布实测>` | `GRAPE_PERSONAL_LOOP_NAME_TRY_MAX` | Placeholder only; unset skips deterministic suffixes and appends a random one immediately | Same-name copy count distribution per user |
| `SCENE_AI_POLL_INTERVAL_MS` / `SCENE_AI_POLL_MAX_MS` | `<undecided: 需要单次 LLM 生成耗时分布与网关限流阈值实测>` | `GRAPE_FE_SCENE_AI_POLL_INTERVAL_MS` / `GRAPE_FE_SCENE_AI_POLL_MAX_MS` | Placeholder only; unset disables Loop "AI quick edit" in the UI (buttons greyed, toast explains) | Single LLM round-trip distribution, gateway rate-limit budget |
| `_REPO_PIN_LIMIT` | 10 | none | Provisional pin cap | Repository pin count distribution and list-page usability |
| `DEFAULT_MAX_ARCHIVE_ENTRIES` / `TARBALL_MAX_MEMBERS` / `PLUGIN_MAX_PACKAGE_ENTRIES` | `10000` | `TARBALL_MAX_MEMBERS` / `PLUGIN_MAX_PACKAGE_ENTRIES` | Ratified by maintainer 2026-12-28 (explicit business requirement); see `docs/issue-8037/pending-values.md`; re-evaluate when normal package entries approach 10000 or extraction fails | Normal archive entry distribution |
| `DEFAULT_MAX_REDIRECTS` / `TARBALL_MAX_REDIRECTS` | `5` | `TARBALL_MAX_REDIRECTS` | Ratified by maintainer 2026-12-28 (explicit business requirement); see `docs/issue-8037/pending-values.md`; re-evaluate when a legitimate source redirect chain approaches 5 hops | Redirect chain distribution |
| `TARBALL_MAX_DOWNLOAD_BYTES` / `TARBALL_MAX_EXTRACT_BYTES` | `100 MiB` | `TARBALL_MAX_DOWNLOAD_BYTES` / `TARBALL_MAX_EXTRACT_BYTES` | Ratified by maintainer 2026-12-28 (explicit business requirement; repo 100 MiB precedent); see `docs/issue-8037/pending-values.md`; re-evaluate when archive/extracted p99 exceeds 100 MiB | Archive size distribution |
| `_USER_STATUS_CACHE_MAX_ENTRIES` / `_USER_STATUS_CACHE_TTL_SECONDS` | `4096` / `5 s` | none | Ratified by maintainer 2026-12-28 (explicit business requirement; `DEFAULT_CACHE_MAX=4096` precedent and origin/dev 5 s TTL); see `docs/issue-8037/pending-values.md`; re-evaluate on working-set/memory or visibility-latency changes | Active uid working set and revocation visibility |
| `GRAPE_SESSION_TOKEN_REFRESH_ATTEMPTS` | `<undecided: 需要 /env 失败率与恢复延迟测量>` | `GRAPE_SESSION_TOKEN_REFRESH_ATTEMPTS` | Placeholder only; unset performs a single refresh attempt | Sustained `/api/runtime/tasks/{id}/env` failure rate and recovery latency |
| `GRAPE_SESSION_TOKEN_REFRESH_DELAY_SECONDS` | `<undecided: 需要 /env 失败率与恢复延迟测量>` | `GRAPE_SESSION_TOKEN_REFRESH_DELAY_SECONDS` | Placeholder only; unset performs no backoff sleep | Sustained `/api/runtime/tasks/{id}/env` failure rate and recovery latency |
