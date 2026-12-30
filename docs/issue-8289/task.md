# Issue #8289 — Tasks

- [x] Add local browser cache detection in `native_arch.py`.
- [x] Validate and fall back before injecting browser cache env vars in `workspace_cache_env.py`.
- [x] Add structured browser dependency probe in `dependency_check.py`.
- [x] Add runtime tests for fallback and missing-cache scenarios.
- [x] Add non-ELF platform browser binary tests (macOS Mach-O, Windows PE, degrade rules).
- [x] Gate HOME-local cache injection behind explicit opt-in and record host id in `sources` (CS5-16).
- [x] Keep injected framework path metadata consistent with env value (CS2-04).
- [x] Run targeted runtime tests and pre-PR checks.
