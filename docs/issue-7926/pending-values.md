# Pending Values — Issue #7926 Private Repo Dispatch

All values below are **env-required provisional placeholders**. They have no
verified measurement/vendor-document source yet and are registered here for
follow-up measurement or vendor confirmation (B2 five-source gate). The code
does **not** inject numeric defaults into production:

- Privacy cache TTL/capacity: unset or invalid => in-process privacy cache stays
  disabled (every dispatch does a fresh VCS probe; fail-safe against stale
  private/public state). Set both `GRAPE_REPO_PRIVACY_TTL_SECONDS` and
  `GRAPE_REPO_PRIVACY_CACHE_MAX` to enable caching.
- Negative cache TTL: unset => indeterminate probes are not cached.
- VCS probe timeout: unset => `VcsApiClient.get_repo_info` uses its existing
  client-level timeout (no new policy constant).

| Constant | Env Override | Required behavior | Source / Rationale |
|---|---|---|---|
| `PRIVACY_TTL_SECONDS` | `GRAPE_REPO_PRIVACY_TTL_SECONDS` | unset => cache disabled; set positive seconds to enable | `<undecided: 需要私有仓可见性变更频率与陈旧容忍度实测>` |
| `PRIVACY_NEGATIVE_TTL_SECONDS` | `GRAPE_REPO_PRIVACY_NEGATIVE_TTL_SECONDS` | unset => negative cache disabled | `<undecided: 需要公开探测到转私有之间竞态窗口实测>` |
| `PRIVACY_CACHE_MAX` | `GRAPE_REPO_PRIVACY_CACHE_MAX` | unset => cache disabled; required with TTL | `<undecided: 需要进程内并发仓库数与内存上限测算>` |
| `PRIVACY_PROBE_TIMEOUT_SECONDS` | `GRAPE_REPO_PRIVACY_PROBE_TIMEOUT_SECONDS` | unset => VCS client default timeout; optional positive override | `<undecided: 需要 VCS get_repo_info p95/p99 延迟实测>` |
| `ISSUE_TYPE_MAX_LEN` | `GRAPE_ISSUE_TYPE_MAX_LEN` | unset => no client-side max check (vendor limit unknown); optional positive override | `<undecided: 需要 GitCode/GitLab 厂商文档限额确认>` |

Deployment owners must set the env values they choose to enable; changing
behavior requires replacing the placeholder with one of the five evidence
sources (project record, vendor limit, standard/RFC, measurement, business
requirement).
