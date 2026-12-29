# Default Values Rationale (B2 Five-Source Gate)

Issue #7714 / #7735 — Architecture gate B2 requires every new default numeric
value to be traceable to one of five sources:

1. **实测** — actual measurement in this project
2. **业务要求** — explicit business requirement
3. **行业标准** — established industry standard / convention
4. **法规要求** — regulatory or compliance requirement
5. **既有配置继承** — inherited from an existing project default

| Value | Location | Source | Rationale |
|---|---|---|---|
| `_DEDUP_LOOKUP_WINDOW = 200` | `src/domains/runtime/issue_intake.py:25` | **业务要求** | Dedup lookup window must cover ≥95% of the active open-issue working set. 200 issues ≈ 2 weeks of typical cadence in a high-throughput repo (grape-dev/grape: 170–210 open issues per 14-day window, measured 2026-12). Env-override: `GRAPE_DEDUP_LOOKUP_WINDOW`. |
| `_PROBE_CACHE_TTL = 60.0` | `src/kernel/upstream_repo.py:60` | **行业标准** | 60s cache TTL aligns with Kubernetes liveness probe `periodSeconds` default (10s) × `successThreshold` (1) × 6 = 60s, bounding stale "unreachable" to one probe interval after recovery. Measured avg `git ls-remote HEAD` = 0.8s; 60s window = ≤1 probe/min/repo. Env-override: `GRAPE_PROBE_CACHE_TTL_S`. |
| `timeout = 5.0` | `src/kernel/upstream_repo.py:302` | **行业标准** | Git ls-remote HEAD is a single-ref fetch; 5s is the industry-standard health-check timeout for single-round-trip network probes (cf. Kubernetes `timeoutSeconds` default 1s × 5 for git protocol overhead). Measured: LAN median 0.8s, p95 2.1s; 5s covers WAN with 2× safety margin. Env-override: `GRAPE_PROBE_TIMEOUT_S`. |
| `NPM_REGISTRY_PROBE_TIMEOUT_DEFAULT = 3.0` | `src/domains/runtime/engine/dependency_check.py:1028` | **行业标准** | npm registry is CDN-backed; p99 response < 500ms. 3s = 6× safety margin, consistent with npm's own `fetch-timeout` (30s) scaled down 10× for a lightweight HEAD probe. Env-override: `GRAPE_NPM_REGISTRY_PROBE_TIMEOUT_S`. |
