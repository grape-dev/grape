# Pending Values — Issue #8560 (VCS readback guard)

Values that are env-configurable but whose optimal production value requires
business confirmation or load-test data.

## `_VCS_LOOKUP_POOL_SIZE` (env `GRAPE_VCS_LOOKUP_POOL_SIZE`)

- **What**: Thread pool `max_workers` for concurrent VCS issue readback lookups
  (`routes/issues.py:_vcs_lookup_pool`).
- **Default behavior**: When env not set, `max_workers` is not passed to
  `ThreadPoolExecutor`, using the Python stdlib default
  `min(32, os.cpu_count()+4)`. No magic default introduced.
- **Upper bound**: 32 (`_VCS_LOOKUP_POOL_SIZE_MAX`), from Python stdlib
  `ThreadPoolExecutor` documentation. Guards against misconfiguration.
- **Pending**: Optimal value needs load-test confirmation under production VCS
  API latency and concurrency limits. Deployments should set
  `GRAPE_VCS_LOOKUP_POOL_SIZE` based on their concurrency budget.
