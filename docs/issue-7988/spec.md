# Issue #7988 — 修复探活与视频抽帧的临时目录泄漏

Target Branch: dev

## Goal
Eliminate two temporary-directory lifecycle leaks in runtime probe and video keyframe extraction so `/tmp` does not accumulate `hwcloud-probe-*` and `video_frames_*` directories.

## Current Behavior
1. `src/domains/runtime/engine/agent.py` `_probe_hwcloud_acp` creates `_probe_cwd = tempfile.mkdtemp(prefix="hwcloud-probe-")` for `session/new`, but its `finally` block only terminates the child process tree and closes pipes, never removing `_probe_cwd`.
2. `src/domains/runtime/agents/image_understanding.py` `_extract_keyframes` creates `tmp_dir = tempfile.mkdtemp(prefix="video_frames_")`; when ffmpeg yields zero frames, `_extract_keyframes` returns `[]` leaving the directory behind, `understand_video` returns early before its cleanup `try`, and the cleanup path derives `tmp_dir` from `frame_paths[0]`.

## Expected Behavior
- `_probe_hwcloud_acp` removes `_probe_cwd` in `finally` after terminating the child process on success, timeout, error response, and exception paths.
- `_extract_keyframes` removes a self-created `tmp_dir` before returning empty or propagating an exception.
- `understand_video` owns the keyframe temp directory lifecycle and cleans it in `finally` without deriving the directory from `frame_paths[0]`.

## Acceptance Criteria
- [ ] No `hwcloud-probe-*` directory remains after `_probe_hwcloud_acp` succeeds, times out, fails, or raises.
- [ ] No `video_frames_*` directory remains after zero-frame extraction or extraction failure.
- [ ] Targeted tests cover both cleanup paths and `make lint` passes.

## Priority
P2
