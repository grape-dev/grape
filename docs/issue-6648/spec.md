# Spec: Issue #6648 — 代执行打标/设负责人偶发使用成员账号

> 目标分支：weekly-mys

## Objective

- 修复 Grape 以机器人身份代执行「添加标签 / 设定负责人」时，偶发以成员账号
  （如 user12345987）身份写回 VCS 的缺陷。
- 成功标准：连续多次打标/指派后操作记录均为预期机器人账号；机器人凭据不可用时
  显式失败而非串号；现有测试通过。

## Scope

### In Scope

- 平台 agent 代执行写回（`git-repo issues update` 的 labels/assignee、
  `git-repo issues create` 的 assignee）的凭据解析与身份守卫。
- 凭据解析层 `_repo_token` 的代执行只认机器人身份，禁止跨身份回退。

### Out of Scope

- 前端展示与大盘。
- 凭据仓库/组织级共享等独立需求。

## 根因

`_repo_token` 平台 agent 分支在机器人凭据解析为空（缓存过期、轮换窗口、解析链路
抖动）时，按 `GRAPE_PLATFORM_BOT_FALLBACK` 回退到成员个人 token，代执行写回因而
以成员账号落库。根因在「跨身份回退」，非某个具体调用点。

## 验收

- [x] `_repo_token` 代执行只认机器人身份，禁止跨身份回退（`identity="bot"`）
- [x] 回帖身份链取不到即失败关闭，不回落执行链 `mod.bot_token(rk)`（路径 B 归属者 PAT）
- [x] 连续多次打标/指派后写入身份恒为机器人账号，凭据轮换后仍稳定
- [x] `update_issue` labels/assignee 与 `create_issue` assignee 两条写回路径分别验证
- [x] 身份不匹配守卫拒绝写回、不触达上游并留审计
- [x] 回归用例接入 CI（`.github/workflows/lint.yml` 逐文件清单）并通过