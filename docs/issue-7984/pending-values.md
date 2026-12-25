# Issue #7984 — Pending numeric decisions

All five values below lack a five-source basis. They are **placeholders only**:
no default is hardcoded in code, and each is overridable by environment variable.
Every item is marked `INSUFFICIENT DATA TO VERIFY` until the listed measurement or
business decision is supplied.

| Parameter | Code location | Placeholder default | Override | Needed evidence |
|---|---|---|---|---|
| `ARCHIVE_GC_MAX_BYTES_DEFAULT` | `src/domains/runtime/engine/archive_gc.py` | unset (no byte cap) | `GRAPE_ARCHIVE_MAX_BYTES` | `<undecided: 需要单仓 archive 增长的长期生产指标与磁盘配额要求>` — `INSUFFICIENT DATA TO VERIFY` |
| `ARCHIVE_GC_MAX_AGE_DAYS_DEFAULT` | `src/domains/runtime/engine/archive_gc.py` | unset (no TTL) | `GRAPE_ARCHIVE_MAX_AGE_DAYS` | `<undecided: 需要取证/找回窗口的明确业务要求>` — `INSUFFICIENT DATA TO VERIFY` |
| `ARCHIVE_GC_MIN_AGE_DAYS` | `src/domains/runtime/engine/archive_gc.py` | unset (deletion disabled until configured) | `GRAPE_ARCHIVE_MIN_AGE_DAYS` | `<undecided: 需要最小保留窗口的业务确认与归档峰值测量>` — `INSUFFICIENT DATA TO VERIFY` |
| `INTERPRETER_PROBE_TIMEOUT_SECONDS` | `src/domains/runtime/engine/branch_guard_deps.py` | unset (no subprocess timeout, aligned with shell probe) | `GRAPE_INTERPRETER_PROBE_TIMEOUT_SECONDS` | `<undecided: 需要在目标 worker 主机上实测 --version 冷启动耗时分布>` — `INSUFFICIENT DATA TO VERIFY` |
| `LOCK_PROBE_TTL_SECONDS` | `src/domains/runtime/engine/branch_guard_deps.py` | unset (uses existing `src/kernel/lock.py` `acquire_lock` default) | `GRAPE_LOCK_PROBE_TTL_SECONDS` | `<undecided: 需要锁库负载下 acquire/release 耗时与超时测量>` — `INSUFFICIENT DATA TO VERIFY` |

## Numerical Recommendation: `ARCHIVE_GC_MAX_BYTES_DEFAULT`

**Proposed value**
`INSUFFICIENT DATA TO VERIFY` (unset until decided).

**Kind of value**
Business requirement / production measurement.

**Technical source or basis of measurement**
No project record, vendor limit, standard, or measurement exists yet.

**Document version or date**
N/A (placeholder recorded 2026-12-25).

**Applicability to this project**
Governs repository-level archive GC byte cap in the sweeper worker disk path.

**Empirical project data**
None recorded beyond an unlinked note of 117 issues / 11GB; no metric/load-test/issue link.

**Calculation**
Not applicable until empirical data exists.

**Risk if set lower**
Archives are deleted earlier than expected; recovery evidence can be lost.

**Risk if set higher**
Worker disk fills before GC releases space, causing task materialization ENOSPC.

**Confidence**
insufficient data

## Numerical Recommendation: `ARCHIVE_GC_MAX_AGE_DAYS_DEFAULT`

**Proposed value**
`INSUFFICIENT DATA TO VERIFY` (unset until decided).

**Kind of value**
Business requirement.

**Technical source or basis of measurement**
No explicit evidence-retention / recovery-window requirement supplied.

**Document version or date**
N/A (placeholder recorded 2026-12-25).

**Applicability to this project**
Governs TTL deletion of whole issue archive directories.

**Empirical project data**
None.

**Calculation**
Not applicable.

**Risk if set lower**
Archives older than the intended forensic window are irreversibly removed.

**Risk if set higher**
Disk growth from stale archives is not reclaimed.

**Confidence**
insufficient data

## Numerical Recommendation: `ARCHIVE_GC_MIN_AGE_DAYS`

**Proposed value**
`INSUFFICIENT DATA TO VERIFY` (unset; deletion disabled until configured).

**Kind of value**
Business requirement / peak-archive measurement.

**Technical source or basis of measurement**
No business confirmation of the forced-retention window or archive peak measurement exists.

**Document version or date**
N/A (placeholder recorded 2026-12-25).

**Applicability to this project**
Governs the forced-retention window for recent issue archives.

**Empirical project data**
None.

**Calculation**
Not applicable.

**Risk if set lower**
Recently deleted work cannot be recovered during incident investigation.

**Risk if set higher**
Recent archives accumulate and count against disk capacity.

**Confidence**
insufficient data

## Numerical Recommendation: `INTERPRETER_PROBE_TIMEOUT_SECONDS`

**Proposed value**
`INSUFFICIENT DATA TO VERIFY` (unset; no timeout by default, matching the shell probe).

**Kind of value**
Measured current value (not yet measured).

**Technical source or basis of measurement**
Requires `--version` cold-start timing distribution on target worker hosts.

**Document version or date**
N/A (placeholder recorded 2026-12-25).

**Applicability to this project**
Governs per-candidate `--version` probing in hook interpreter resolution.

**Empirical project data**
None.

**Calculation**
Choose a value above the cold-start p99 on target hosts, including Windows launcher startup.

**Risk if set lower**
A valid interpreter on a slow host is misclassified unavailable.

**Risk if set higher**
A hanging shim blocks hook resolution longer.

**Confidence**
insufficient data

## Numerical Recommendation: `LOCK_PROBE_TTL_SECONDS`

**Proposed value**
`INSUFFICIENT DATA TO VERIFY` (unset; delegates to existing `src/kernel/lock.py` default).

**Kind of value**
Measured current value (not yet measured).

**Technical source or basis of measurement**
Requires lock-store load measurements for acquire/release timing and timeout behavior.

**Document version or date**
N/A (placeholder recorded 2026-12-25).

**Applicability to this project**
Governs TTL passed to the dependency-precheck lock probe.

**Empirical project data**
None.

**Calculation**
Not applicable until measurements exist.

**Risk if set lower**
Probe lock expires while still in use under lock-store slowness.

**Risk if set higher**
A leaked probe lock row persists longer if release fails.

**Confidence**
insufficient data
