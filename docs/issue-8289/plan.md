# Issue #8289 — Implementation Plan

- `native_arch.py`: add browser binary validation by host arch and platform (ELF on Linux, Mach-O on macOS, PE on Windows; unrecognized format on non-ELF platforms degrades to executability), local cache candidate discovery (`~/.cache/ms-playwright`, `~/.cache/puppeteer`), and `detect_local_browser_cache`.
- `workspace_cache_env.py`: resolve each framework cache dir in order existing-valid env var > valid workspace native cache > detected local cache > default workspace path, recording the resolution source.
- `dependency_check.py`: add `probe_browser_dependencies` returning `node_modules`, `playwright`, `browser_path`, `suggested_action`, `ok`.
- Tests cover fallback success, existing valid env preservation, missing local cache, and structured probe output.
