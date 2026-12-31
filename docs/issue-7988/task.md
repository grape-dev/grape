# Issue #7988 — 任务拆解

- [x] `_probe_hwcloud_acp` finally 清理 `_probe_cwd`（清理前置动作异常不跳过清理）
- [x] `_extract_keyframes` 空帧/异常清理自建临时目录
- [x] `understand_video` 清理路径不再依赖 `frame_paths[0]`
- [x] 新增定向测试 `tests/runtime/test_issue_7988_tmp_dir_leak.py`
- [x] 定向测试 9 passed；改动文件自检通过（完整 `make lint` 受存量门禁阻塞，见 PR 说明）
- [x] 定向测试已登记 `.github/workflows/lint.yml` 门禁
