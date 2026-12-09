# Task: Issue #6205 — 终端安全 hook 拦截判据收窄

> 目标合入分支：`weekly-mys` | 开发分支：`feat/issue-6205`

- [ ] 新增 `src/domains/runtime/agents/policy/guard/cloud_cli_obfuscation.py`
      （云 CLI 特征串 + 可疑 shell 展开联合判据）。
- [ ] 修改 `src/domains/runtime/agents/policy/guard/command_guard.py`
      （`CloudCliObfuscationGuard` + `RegexCommandGuard` 接入）。
- [ ] 新增回归测试 `tests/runtime/test_issue_6205_cloud_cli_shell_expansion.py`：
      - 非云命令 + heredoc / 管道 / 命令替换 → ALLOW；
      - 云命令 + 展开 → DENY；
      - 拦截文案含触发子串；
      - 既有危险命令模式仍 DENY。
- [ ] 跑相关测试与 `make lint`。
- [ ] 建 PR 并在 Issue 评论告知，A2A 通知 QA。