# Pending Numeric Values — Issue #7793 Search Index & Attachment Concurrency

Status legend: `<undecided: ...>` means no final source has been established and the default is a provisional placeholder; a `Decided` row records a value whose source has been verified against one of the five sources (existing spec/standard, vendor/platform limit, measured data, repository precedent, or explicit project record). Each row is evaluated against those five sources; values below are not claimed as measured unless a measurement is named.

## B2 — Architecture review default-value source registration

| Setting | Default | file:line | Override env | Current status | Source |
|---|---:|---|---|---|---|
| `FTS_MIN_CHARS` | 3 | `src/domains/runtime/search_sql.py:19` | none | Decided | SQLite FTS5 trigram tokenizer official documentation ([sqlite.org/fts5.html#the_trigram_tokenizer](https://www.sqlite.org/fts5.html#the_trigram_tokenizer)): "Substrings consisting of fewer than 3 unicode characters do not match any rows when used with a full-text query." Local SQLite 3.53.1 verified: 1/2-char queries return zero hits, 3-char queries match. MySQL ngram default token size is 2 (MySQL 8.4 official docs: "The ngram parser has a default ngram token size of 2 (bigram)."); short keywords fall back to LIKE in this codebase. |
| `_ATTACH_LIST_CONCURRENCY` | 8 | `src/domains/runtime/routes/issues.py:2318` | `GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY` | Decided | Repository precedent: aligns with existing I/O concurrency default 8 — `GRAPE_LEDGER_MAX_WORKERS` (`src/domains/runtime/engine/repogit.py:7818`), `src/domains/mgmt/routes/repos.py:484`, `src/domains/runtime/engine/local_probe.py:140`. |
| `DEFAULT_SEARCH_TIMEOUT_SECONDS` | 5.0 | `src/domains/runtime/search_policy.py:30` | `SEARCH_TIMEOUT_SECONDS` | Decided | Repository precedent: aligns with existing 5.0s defaults — `GRAPE_PROBE_TIMEOUT_S` (`src/kernel/upstream_repo.py:312`), attach wait (`routes/issues.py:2312`), `security_rotation/contract.py:142`, `local_probe.py:7`, `db_lock_metrics.py:170`. Stays below gateway default `DEFAULT_TIMEOUT_SEC=8.0` / `MAX_TIMEOUT_SEC=10.0` (`src/kernel/endpoint_guard.py:17-18`). No production measurement; value is based on existing default relationships, not measured client/gateway latency. |
| `_SQLITE_PROGRESS_STEPS` | 1000 | `src/domains/runtime/search_policy.py:38` (definition), `:221` (usage) | `GRAPE_SEARCH_SQLITE_PROGRESS_STEPS` | Decided (measured micro-benchmark) | Micro-benchmark on SQLite 3.53.1 with FTS5 trigram index on 50k/100k events. Progress handler n=1000 adds negligible overhead vs no handler: FTS5 MATCH +0.4% (50k) / -1.0% (100k), FTS5 phrase +0.3% (50k/100k), LIKE scan -0.9% to +0.2% — all within noise. Handler n=100 shows similar overhead (+0.3–1.2%). Interrupt latency with 50ms deadline and n=1000: median 50.02ms across 10 trials (range 50.01–50.03ms), confirming timely interruption. Benchmark method: median of 5 runs per query type, 10 interrupt trials. Value 1000 is supported: minimal CPU overhead with timely interrupt capability. |
| `MAX_INTERMEDIATE_RESUMES` | 3 | `src/domains/runtime/handoff_guard.py:360` | `GRAPE_MAX_INTERMEDIATE_RESUMES` | Decided (repository precedent) | Aligns with existing task recovery/retry cap 3 — `RECOVER_MAX_ATTEMPTS = 3` (`src/domains/runtime/routes/runtime.py:3487`); additional repository precedents: `vcs_role_sync_webhook.py:25`, `worker_package.py:208`, `repogit.py:3083`. No production intermediate-resume misjudgment rate or requeue frequency measurement; value is based on existing repository retry-cap precedent, not measured data. Env overridable via `GRAPE_MAX_INTERMEDIATE_RESUMES`. |

## A7 — Large-table FTS partitioning / archival capacity assessment (Medium)

`<undecided: 需要生产规模 events 行数/索引体积/write amplification/rebuild 耗时测量>`

No production-scale measurement has been performed for FTS index size, write amplification, or rebuild duration on the `events` / `issue` tables. The current design uses synchronous FTS trigger writes without partitioning or archival.

Maintenance plan (pending evaluation):
- Offline or batched FTS rebuild strategy (e.g., `INSERT INTO fts(fts) VALUES('rebuild')` during maintenance window) — not yet scheduled.
- Archival monitoring for historical events growth — no threshold established; requires production row-count and index-volume measurement.
- Re-evaluate when events table row count or FTS index size approaches operational limits (specific thresholds TBD with measured data).
