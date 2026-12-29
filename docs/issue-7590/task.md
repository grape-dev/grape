# Task: Issue #7590 — project info 降级路径兜底

- [x] 降级路径 README 获取与解析（本地 worktree/bare mirror 优先，GitCode API 兜底）
- [x] `_degraded_capabilities_md()` 填充 Tech Stack / Features / API，无 README 显式标注
- [x] 补全 codegraph 占位检测并让空章节判 degraded
- [x] `meta.note` 统一中文降级提示（来源 + 建议安装 codegraph）
- [x] 单测覆盖：有 README / 无 README / 索引缺失 / 正常路径不回退
- [x] project_info 相关测试全部通过