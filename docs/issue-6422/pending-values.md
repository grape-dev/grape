# Issue #6422 — Numeric Defaults Pending Evidence

The numeric defaults introduced by Issue #6422 are provisional safety/compatibility
values. Each is either a vendor-document default, a standard constant, or marked
`<undecided: ...>` in code with `INSUFFICIENT DATA TO VERIFY`. No value in the
undecided list below is claimed as measured or sourced; the required measurement
is recorded in the last column. Changing any value requires updating this ledger
and the adjacent source comment in the same commit.

## Source-backed values (not pending)

| Setting | Default | Location | Source | Rationale |
|---|---:|---|---|---|
| `_ELF_MAGIC` / `_ELF_MAGIC_OFFSET` / `_ELF_MACHINE_OFFSET` / `_ELF_MACHINE_BYTES` / `_ELF_HEADER_BYTES` | `b"\x7fELF"` / 0 / 18 / 2 / 20 | `src/kernel/worker_package.py` | Source ③: ELF specification (e_ident `EI_MAG` at offset 0, 4 bytes; `e_machine` at offset 18, 2 bytes little-endian; ELF32/ELF64 layouts identical) | Static validation of cross-architecture jq binaries on build hosts that cannot execute them |

## Pending values (INSUFFICIENT DATA TO VERIFY)

All rows below are `<undecided: ...>` in code. None has a verified vendor/standard/business source for the
chosen value (vendor defaults differ and were deliberately overridden; the overrides are not documented
requirements). Values remain as safety/compatibility defaults until measured.

| Variable | Current default | Location | Env override | Measurement needed | Status |
|---|---:|---|---|---|---|
| `GRAPE_CLI_PROBE_TIMEOUT_S` (install/start/guard CLI probe) | 10 s | `src/domains/runtime/engine/cli_env_guard.py`, `scripts/install-worker.sh`, `scripts/start-worker.sh`, `scripts/install-worker.ps1`, `scripts/start-worker.ps1` | `GRAPE_CLI_PROBE_TIMEOUT_S` | P99 duration of `grape --version` and `import grape_cli` probes on target worker images plus the worker startup probe budget | INSUFFICIENT DATA TO VERIFY |
| `DEFAULT_PROBE_TIMEOUT` | 5.0 s | `src/domains/runtime/engine/jq_guard.py` | `GRAPE_JQ_PROBE_TIMEOUT_S` | P99 duration of `jq --version` and `jq -r .a` on target worker images | INSUFFICIENT DATA TO VERIFY |
| `DEFAULT_PROBE_TTL` | 300.0 s | `src/domains/runtime/engine/jq_guard.py` | `GRAPE_JQ_PROBE_TTL` | Worker runtime jq availability change rate / probe frequency | INSUFFICIENT DATA TO VERIFY |
| `PKG_INSTALL_TIMEOUT` | 90 s | `scripts/install-worker.sh` | `GRAPE_PKG_INSTALL_TIMEOUT` | Per-package install duration distribution per package manager and upgrade total latency budget under slow/unreachable mirrors | INSUFFICIENT DATA TO VERIFY |
| apt `DPkg::Lock::Timeout` | 30 s | `scripts/install-worker.sh` (`pkg_install`, apt branch) | none (option literal; total budget governed by `PKG_INSTALL_TIMEOUT`) | apt/dpkg lock wait duration distribution on hosts with concurrent package operations | INSUFFICIENT DATA TO VERIFY |
| apt/yum `Acquire::Retries` / `--setopt=retries` | 1 | `scripts/install-worker.sh` (`pkg_install`; also apt index-refresh block) | none | Mirror transient failure rate and retry gain | INSUFFICIENT DATA TO VERIFY |
| apt `Acquire::http::Timeout` / `Acquire::https::Timeout` | 15 s | `scripts/install-worker.sh` (`pkg_install`, apt branch; also apt index-refresh block) | none | Package mirror single-request P95 latency | INSUFFICIENT DATA TO VERIFY |
| yum `--setopt=timeout` | 15 s | `scripts/install-worker.sh` (`pkg_install`, yum branch) | none | yum mirror single-request P95 latency | INSUFFICIENT DATA TO VERIFY |
| `_JQ_MIN_BYTES` | 500,000 B | `src/kernel/worker_package.py` | none | Actual size distribution of jq 1.7.1 release binaries per architecture | INSUFFICIENT DATA TO VERIFY |
| `_fetch_jq` `timeout` | 60 s | `src/kernel/worker_package.py` (`_fetch_jq` parameter default) | none (internal default parameter) | GitHub release download latency distribution under restricted networks | INSUFFICIENT DATA TO VERIFY |
| `_fetch_jq` curl `--connect-timeout` | 5 s | `src/kernel/worker_package.py` (`_fetch_jq`) | none | TCP connect latency distribution to release host under restricted networks | INSUFFICIENT DATA TO VERIFY |
| `_fetch_jq` subprocess `timeout + 10` | `timeout + 10` s | `src/kernel/worker_package.py` (`_fetch_jq`) | none | Grace bound for curl to report timeout error after `--max-time` | INSUFFICIENT DATA TO VERIFY |