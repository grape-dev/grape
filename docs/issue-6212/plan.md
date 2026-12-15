# Plan: Issue #6212 — probe timeout layering

## Root cause (two coupled defects)

1. `_probe_engines_shell` probes every whitelist engine's `--version` with a
   15s timeout. Cold first start measured 12-15s, so an edge hit raises and
   the engine is silently `continue`d away — no log, no retry signal.
2. The probe then returns `engines=[]`, which the worker treats as a
   *successful empty probe* and writes `probe-state.json` with `ok=true`
   (TTL 86400s). Every later round hits the negative cache and skips, pinning
   the template as "no engines" until someone deletes the cache by hand.

## Implementation

### F1 — widen the cap (`cloud_base.py::E2BAdapterBase._probe_engines_shell`)

- `run_cmd(..., timeout=15)` → `timeout=30`. Whitelist of 5 engines stays
  serial, worst case +75s per probe batch, acceptable per spec.

### F2 — layered WARNING traces (`E2BAdapterBase._probe_engines_shell`, same method)

- New `_is_probe_timeout(exc)` predicate — structured signals only (REQ-D16):
  builtin/transport timeout types (`TimeoutError`, `TransportTimeout`),
  ``errno.ETIMEDOUT`` on the exception chain, or the exception *type name*
  family (`timeout`/`timedout`/`timed_out` in the class name, for SDK timeout
  classes). Message text is never used for classification — only as a log clue.
- Engine-level timeout: WARNING with engine + elapsed + "suspected cold start".
- ACP handshake failure: WARNING with engine + elapsed + error (instead of a
  bare `continue`). Non-timeout engine exceptions: WARNING + skip engine, as
  before.

### F3 — timeout becomes probe-failure (`cloud_worker.py::_probe_templates_engines`)

- Same method raises `ProbeEngineTimeout` on an engine-level timeout (new
  exception class in `cloud_base.py`).
- The worker's `_probe_one` propagates it; the existing handler sets
  `_engines = None`, increments `_probe_failed`, and does not append to `out`.
  Therefore: no result entry, no `ok=true` cache entry, and the existing retry
  loop re-probes next round. The error is not `130597`, so no needless batch
  backoff.
- The probe sandbox kill block moved behind `finally` (`_kill_probe_inst`);
  an exception must not leak the probe sandbox.

## Risk / mitigation

- Widened timeout lengthens a cold batch only; warm boxes are 0.2s.
- "not-found → success + ok=true" semantics untouched; a dedicated test pins
  it.
- Reuses the existing retry channel; zero new mechanism.

## Verification

- `tests/runtime/test_issue_6212_probe_timeout.py` (8 tests: behavioral for F1
  and F2/shell, source anchors for F3 wiring).
- Existing probe suites: `test_probe_watch_cache.py`,
  `test_cubesandbox_descriptor_probe.py`, `test_issue_4449_sandbox_setup_retry.py`,
  `test_issue_2791_probe_latency.py`.
- `make lint`, `python3 scripts/check-arch.py`.