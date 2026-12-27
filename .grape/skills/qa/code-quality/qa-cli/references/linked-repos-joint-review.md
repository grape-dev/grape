# 关联仓库联合审查（当 `$GRAPE_LINKED_REPOS` 非空时）

> version_source：以 `$GRAPE_WORK_BRANCH` 为开发基线。本文是 SKILL.md §4.9 的正文；SKILL.md 只保留入口指针。

当场景配置了关联仓库时，QA Agent 需要对主仓库和每个关联仓库的 PR 分别审查，并做联合验证。

## 环境变量

| 变量 | 格式 | 说明 |
|------|------|------|
| `GRAPE_LINKED_REPOS` | `[{"repo_key":"gitcode:owner/repo","branch":"main"},...]` | 场景高级选项中配置的关联仓库列表 |
| `GRAPE_LINKED_WORKTREES` | `[{"repo_key":"gitcode:owner/repo","branch":"main","dir":"/path/to/worktree"},...]` | 平台自动初始化的 worktree 路径 |

> 如果 `GRAPE_LINKED_WORKTREES` 为空，QA Agent 可通过 `grape git-repo pulls list` 查询关联仓库的 PR。

## 联合审查流程

1. **解析关联仓库列表**：读取 `$GRAPE_LINKED_REPOS` 获取所有关联仓库
2. **主仓库 PR 审查**：按正常流程审查主仓库 PR
3. **关联仓库 PR 审查**：对每个关联仓库：
   - 查询该仓库是否有对应 Issue 的 PR（`grape git-repo pulls list --owner {owner} --repo {repo} --state open`，过滤 `feat/issue-{N}` 分支）
   - 如果有 PR：对该 PR 执行代码审查 + 安全扫描，通过 `grape git-repo pulls comments create --json-out` 在关联仓库 PR 上发总结评论并回读 `id`
   - 如果无 PR：跳过（coding agent 可能未对该仓库做改动）
4. **联合验证**：检查主仓库和关联仓库的改动是否兼容：
   - 前后端接口契约一致性（如前端调用的 API 路径与后端定义一致）
   - 数据模型字段匹配（前端传参与后端接收参数一致）
   - 跨仓库依赖变更影响（如后端改了响应格式，前端是否同步适配）
5. **联合审查结论**：在主仓库 PR 的总结评论中附「关联仓库联合审查」章节

## 关键约束

- 关联仓库无 PR 时不阻塞主仓库审查流程
- 联合验证发现不一致时记录为 Required 级别问题，通过 A2A 通知 Coding Agent 修复
- 每个关联仓库的总结评论发到对应仓库的 PR 上，不发到主仓库
- 联合验证结论汇总在主仓库 PR 的总结评论中
- 关联仓库审查使用 `grape git-repo pulls` 系列命令（grape CLI 透传），不走 curl 直连