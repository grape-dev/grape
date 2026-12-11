# Spec: Issue #6212 — sandbox engine probe cold-start timeout

> Canonical spec lives in Issue comment #207760008. This file records what the
> coding stage implemented; it does not re-litigate the requirement.

## Objective

Fix the sandbox template engine-probe chain so a cold-start `--version`
timeout (measured 12-15s vs the old 15s cap) is no longer silently dropped and
no longer pins the template in an `ok=true` negative cache forever.

## In Scope (delivered)

- **F1**: `cloud_base.py::E2BAdapterBase._probe_engines_shell` — `--version` probe timeout
  15 → 30s.
- **F2**: layered WARNING traces — engine-level `--version` timeout logs
  engine name + elapsed + suspected cold start; ACP deep-check failure logs a
  WARNING instead of a silent `continue`.
- **F3**: `cloud_worker.py::_probe_templates_engines` — an engine-level timeout
  is classified as probe-failure: the template is not appended to the result
  list, not written to the `ok=true` negative cache, counted in the failure
  total, and re-probed through the existing retry loop. Zero new mechanism.

## Out of Scope

- **F4**: shorter TTL for empty-probe negative cache (optional hardening).
- The paused `wt-b64guard` guard-rail cases (orthogonal to F1-F3).

## Acceptance

- [ ] Stub sandbox: engine `--version` raises timeout → no negative cache,
      failure count incremented, re-probed next round (red before fix).
- [ ] Stub sandbox: normal empty probe (all not-found) still writes `ok=true`.
- [ ] Real box: `sleep 16` slow `--version` → WARNING before convergence.