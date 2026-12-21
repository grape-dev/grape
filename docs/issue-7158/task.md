# Task: Issue #7158

1. `_ndjson_common.py`：身份事件、`positional_prompt_args`、`argv_evidence`、`emit_done(argv, prompt)`。
2. `opencode_wrapper.py` / `codearts_wrapper.py`：发身份事件；codearts 位置参数归一；两者失败时带 argv。
3. `agents/sandbox/wrapper_identity.py`：`IDENTITY_EVENT` / `expected_identity` / `mismatch`。
4. `agents/executor.py`：本机链 `_argv_evidence`；PTY 身份自检；非 PTY stdin 通道缺失收口。
5. `sandbox/backends/cloud_base.py`、`cubesandbox.py`、`devbox.py`：`interactive_stdin` 能力位——基类不声明，实现方按实际 `send_stdin` 覆写 `capabilities`；交付判据只读声明位。
6. `engine/prompt_argv.py` + `engine/hermes.py` + `engine/codearts.py`：argv 归一。
7. 测试两套件并登记进 `.github/workflows/lint.yml`（逐文件白名单）。
8. 自审查（5 轴 + 增量敏感扫描 + uid 引用自检）→ 建 PR → A2A QA。