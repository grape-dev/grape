# Issue #8289 — Implementation Plan

- `native_arch.py`: add browser binary validation by host arch and platform (ELF on Linux, Mach-O on macOS, PE on Windows; unrecognized format on non-ELF platforms degrades to executability), local cache candidate discovery (`~/.cache/ms-playwright`, `~/.cache/puppeteer`), and `detect_local_browser_cache`.
- `workspace_cache_env.py`: resolve each framework cache dir in order existing-valid env var > valid workspace native cache > opt-in detected local cache (`allow_local` / `GRAPE_NATIVE_CACHE_ALLOW_LOCAL`) > default workspace path, recording the resolution source plus injecting host id (`sources.host`). The injected framework path returned in `out` matches the value written to task env, including the default fallback path.
- `dependency_check.py`: add `probe_browser_dependencies` returning `node_modules`, `playwright`, `browser_path`, `suggested_action`, `ok`.
- Tests cover fallback success, existing valid env preservation, missing local cache, and structured probe output.
