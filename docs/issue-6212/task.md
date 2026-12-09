# Task: Issue #6212 — F1-F3

- [x] F1: `--version` probe timeout 15 -> 30s.
- [x] F2: timeout + ACP deep-check failure WARNING (engine + elapsed + cold-start
      hint); replace silent `except: continue`.
- [x] F3: engine-level timeout raises `ProbeEngineTimeout`; worker classifies it
      as probe-failure (no result entry, no `ok=true` cache, counted, retried).
- [x] Probe sandbox kill preserved on the exception path (`_kill_probe_inst`
      under `finally`).
- [x] Tests: stub-sandbox timeout (no cache / counted / retried), normal empty
      probe still success, ACP failure warning, non-timeout warning.
- [x] Existing probe suites + lint + arch check green.
- [ ] Real box replay: `sleep 16` slow `--version` -> WARNING and convergence
      (needs a live sandbox; left for QA/ops verification).
- [ ] F4 (short TTL for empty-probe negative cache): out of scope.

## Baseline note

`tests/runtime/test_probe_watch_cache.py::test_refresh_loop_triggers_probe_on_platform_template_change`
fails on the untouched baseline (`dev-zj`): its literal asserts a single-line
`asyncio.wait_for(...)` call while the source wraps it across two lines. Not
caused by this change; noted for the QA stage.
