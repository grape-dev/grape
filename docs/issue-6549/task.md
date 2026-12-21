# Task: Issue #6549 — 预置 worktree core.askpass 以支持自动鉴权 push

- [x] askpass 脚本写入 common git dir（含 wrapper 兜底）
- [x] 配置 worktree `core.askpass` 并回读校验
- [x] 建树/复用路径接线
- [x] 失败告警不阻断建树
- [x] 新增回归测试并通过