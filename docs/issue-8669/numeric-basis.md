# Numeric Basis — Issue #8669 (upload security text inspection)

All numeric constants in `src/domains/runtime/storage/upload_guard.py` related to
text format validation, with source evidence and env override.

Protocol constant (not adjustable):

| Constant | File:Line | Value | Source |
|----------|-----------|-------|--------|
| `_UTF8_MAX_BYTES` | upload_guard.py:102 | 4 | RFC 3629 §3: UTF-8 encoding uses at most 4 bytes per character. Used as boundary trim range when text is truncated at an env-configured limit. |

Env-configurable, unset = full scan (no default limit):

| Constant | File:Line | Default | Env Name | Source |
|----------|-----------|---------|----------|--------|
| `_text_inspect_limit()` | upload_guard.py:105 | None (full scan) | `UPLOAD_TEXT_INSPECT_BYTES` | No valid source for a default prefix limit. Security inspection must cover full content. Default: no limit (inspect entire file). Env is read at each call; deployments may set env to cap inspection for very large files. |

Removed numeric defaults (previously unjustified):

| Former constant | Former value | Replacement | Reason |
|-----------------|-------------|-------------|--------|
| `_TEXT_INSPECT_BYTES` | 65536 | `_text_inspect_limit()` (env, unset=full) | No source for 64KiB prefix limit; security check must cover full content. |
| `[:4096]` on stripped text | 4096 | removed (full text) | No source for 4096-char prefix limit on active-content detection; `startswith` and substring search now cover full text. |
| `[:1024]` on SVG/script check | 1024 | removed (full text) | No source for 1024-char limit on `<svg`/`<script>` detection; substring search now covers full text. |
