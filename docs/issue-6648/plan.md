# Plan: Issue #6648

## 实现路径

1. `src/api/git_repo_api.py::_repo_token` 增加 `identity` 形参：`identity="bot"`
   时代执行分支只解析机器人凭据（仓库 bot → 全局 bot），机器人不可用时抛结构化
   凭据失败，**不回退到 `_user()`**。非代执行调用方保持原优先级链。
2. 抽出 `_repo_credential_unavailable_exc`：解析异常 502 / 过期 401 / 未配置 424
   统一结构化，供代执行失败关闭与既有耗尽出口共用。
3. 代执行写回端点绑定机器人凭据：
   - `update_issue` 在 `labels`/`assignee` 非空且调用方为 agent 时按 `identity="bot"`
     取写回 token；
   - `create_issue` 在 `assignee` 非空且调用方为 agent 时同样处理。
4. `_guard_delegated_write_identity`：代执行写回前若 token 来源为 `user`，拒绝并写
   `git_repo_delegated_identity_mismatch` 审计，作为解析层回退复发的兜底。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 修复层级 | 凭据解析层 + 端点守卫 | 根因在身份选择；守卫兜底后续回退复发 |
| 机器人不可用 | 失败关闭 | 宁可显式失败，也不以成员账号写回 |
| 非代执行路径 | 保持原链 | 读/普通写不改变既有回退语义，避免误伤 |

## 风险与缓解

| 风险 | 影响 | 缓解 |
|------|------|------|
| 失败关闭使机器人缺失仓库代执行直接报错 | 低 | 返回 424/401 带可自助修复路径，不再是静默串号 |
| 守卫误伤 chat/接管/人身份 | 低 | `_is_delegated_agent_caller` 只覆盖平台 agent，chat/接管/人放行 |