# Issue #8289 — browser cache path fallback and structured dependency probe

## Goal
Verify `PLAYWRIGHT_BROWSERS_PATH` / `PUPPETEER_CACHE_DIR` target directories before worker env injection, falling back to a usable local browser cache when the injected path is missing, preserving already-valid env vars. Platform validation is host-platform aware: Linux parses ELF headers, macOS parses Mach-O headers, Windows parses PE headers, and unrecognized headers on non-ELF platforms degrade to executability checks instead of being treated as unusable. Provide a structured dependency/browser probe (`node_modules` / `playwright` / `browser_path` / `suggested_action`) so a fresh E2E workspace can get actionable repair hints instead of aborting.

## Scope
- In: `src/domains/runtime/engine/native_arch.py`, `workspace_cache_env.py`, `dependency_check.py`, related runtime tests.
- Out: gallery business repo tests, task-side dependency installation implementation, unrelated env injection logic.
