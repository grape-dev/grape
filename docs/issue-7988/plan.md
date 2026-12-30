# Issue #7988 — 方案设计

## Technical Approach
- `src/domains/runtime/engine/agent.py`: initialize `_probe_cwd = ""` before the `try` in `_probe_hwcloud_acp`; in `finally`, after process-tree termination and pipe closing, remove `_probe_cwd` with `shutil.rmtree(_probe_cwd, ignore_errors=True)` when non-empty.
- `src/domains/runtime/agents/image_understanding.py`: allow `_extract_keyframes` to accept an optional caller-owned `tmp_dir`; keep default self-created behavior, remove it on empty result or exception when self-owned. `understand_video` creates `tmp_dir`, passes it to `_extract_keyframes`, and cleans frames plus `tmp_dir` in a single `finally` block that does not depend on `frame_paths[0]`.

## Tests
Add `tests/runtime/test_issue_7988_tmp_dir_leak.py` covering probe outcomes (`ok`/`error`/`timeout`/`exception`), empty keyframe extraction, and `understand_video` cleanup on exception.
