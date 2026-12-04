# 任务拆解：Issue #6034

- [x] T1 `engine/atomcode.py`：新增 `fence_safe_tmpdir()` + `AtomCodeRuntime.prepare_env()`
- [x] T2 环境注入链路核对：executor 在 env_extra 合并后调用 `prepare_env`（无需改代码）
- [x] T3 交付排除：`.gitignore` 增加 `.tmp/`
- [x] T4 文档：`help/usage/agent-environment-variables.md` 补 atomcode 临时目录口径
- [x] T5 回归测试：`tests/runtime/test_atomcode_runtime.py`
  - 工位外 TASK_TMPDIR → 映射到 `<workspace>/.tmp`
  - 工位内 → 保留
  - 未声明 → 补默认
  - 只改两把会话临时目录键（工位外非临时路径无授权）
  - cwd 不存在 → fail-open
  - executor 端到端：fake CLI 实际读到的 TASK_TMPDIR 在工位内
- [x] T6 运行 `tests/runtime/test_atomcode_runtime.py`（新增用例全绿；已知 7 条 Windows mock 用例在 Linux 基线即失败）