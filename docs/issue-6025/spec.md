# Spec: Issue #6025 — 会话 token 下 pulls update 受限写通道与结构化 403

> Issue: #6025 | Target Branch: `arch-weekly-11-yaw` | 来源: Issue 评论 207076488 (Spec v2)

## 背景

`grape git-repo pulls update`（PATCH `/api/git-repo/{owner}/{repo}/pulls/{n}`）此前未登记在
会话 token 的写 allowlist（`_TAKEOVER_ALLOWED_MUTATIONS`）中，coding-cli runbook 却将其列为
可执行可选步骤 → agent 照文档执行固定 403，浪费调用。平台也没有「仅更新 PR body」的受限通道。

## 目标

1. 为会话 token（tk_）提供 `pulls update` 的**字段级受限写通道**：仅允许 `body`/`title`
   等非敏感元数据（#6383 起 `labels` 收回用户级面）；`state`（关闭/重开）等敏感字段维持拒绝。
2. 403 返回**结构化负载**：`reason` + `required_credential` + `next_step`，agent 可据此收敛/降级。
3. 不放开 `patch state`、合并等敏感操作；接管 token（tko_）不随 tk_ 一并放开该动作。

## 非目标

- 合并（`PUT /pulls/{n}/merge`）、关闭/重开 PR 的会话级放开。
- grape-skills 仓 runbook 文本修订（协同推进，不在本仓编码范围）。

## 设计

| 决策 | 选择 | 理由 |
|------|------|------|
| 受限通道粒度 | 动作级 scope + 端点内字段白名单 | 不扩大敏感字段攻击面 |
| 新动作 scope | `pr:update`（仅 SESSION_TOKEN 登记） | 与 #5460 `issue:write` 同模型；tko_ 不登记 |
| 敏感字段判定 | `state` 非空即 403 | 关闭/重开属治理动作，仍走用户级凭据 |
| 403 形状 | `error_code=session_token_scope_limited`（#6383 起统一为 `session_token_scope_denied`）+ `reason`/`required_credential`/`next_step` | 可执行、向后兼容 |

## 验收标准

- [x] 会话 token 仅改 body/title/labels 时受限通道放行。（#6383 按权威 Spec v2 收回 labels，仅 title/body）
- [x] 含 `state` 时 403 且 detail 带 `reason=session_token_scope_denied`（#6383 归一后）、
      `required_credential=user_level`、`next_step`。
- [x] 接管 token（tko_）对 `PATCH /pulls/{n}` 仍 403。
- [x] 未登记的治理写 403 也带 `required_credential`/`next_step`。
- [x] 现有测试通过 + 新增分支测试。