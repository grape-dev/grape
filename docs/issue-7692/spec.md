# Issue #7692 — 托管仓库后批量同步历史未处理 Issue

## Objective

托管仓库完成后（或管理员手动触发）批量回填历史未进入流水线的 Issue：把每个
open 且尚未入链的 Issue 以 `issue_opened` 补发事件接入既有流水线，结果可查
（成功 / 失败 / 跳过 + 原因），同仓库幂等、可重跑。

## Scope

### In scope

- 托管完成紧邻钩子异步入队一次批次（托管失败不入队）。
- 管理员对同一仓库手动重跑。
- 按 VCS 分页枚举 open Issue；复用既有事件表与 Issue 台账判定「未进入流水线」。
- 复用 `issue_opened` 事件构造与既有路由补发，payload 带 `backfill=true` 与
  `backfill_batch_id`。
- 批次行 + 明细行统计（成功 / 失败 / 跳过 + 原因）。
- 批次级幂等锁：同仓库同一时刻只允许一个批次在跑。
- 单条级幂等键 `backfill:{issue_number}:issue_opened` 走事件表
  `(repo_key, idempotency_key)` 唯一索引。

### Out of scope

- reopen 事件路由变更（`issue_reopened` 仍在既有跳过集合，不依赖它）。
- 跨仓库 / 定时自动同步。

## 现状约束（Spec v2）

- 托管=Webhook + 验签密钥 + 推送凭据 + bot maintainer，不含历史 Issue 枚举。
- 平台自动创建的 Webhook 默认十项事件全开，无需人工勾选评论类事件。
- 已存在单 Issue 入链触发、单事件重派、A2A redo 三条单点通道；本需求补的是
  批量编排 + 幂等 + 结果统计，复用既有原语而不另造第二套。
- 跳过判定只读既有 `events` 与 `issue` / `issue_state` 台账。
- 跳过原因复用既有词表：`issue_done`（已完成/取消的终态）、
  `already_dispatched`（已在流水线）。

## Acceptance Criteria

- [ ] 托管后可触发一次批量同步，无需逐条手动评论。
- [ ] 管理员可对同一仓库手动重跑；重跑不产生重复事件（同幂等键返回既有 seq）。
- [ ] 已进入流水线或已完成的 Issue 判为跳过，原因可查。
- [ ] 批次结果可查看：成功 / 失败 / 跳过数量与原因分布。
- [ ] 补发事件带 backfill 标记，路由与既有 `issue_opened` 一致。
- [ ] 同仓库并发触发只有一个批次在跑（批次级锁生效）。
- [ ] 现有测试通过；新增测试覆盖回填 / 幂等重跑 / 跳过判定 / 结果统计。

## Risks & Mitigations

| Risk | Mitigation |
|------|-----------|
| 大仓库枚举触发限流 | 分页 + 批内节流，幂等重跑 |
| 补发事件与真实事件混淆 | `backfill=true` + `backfill_batch_id` 入库 |
| 复用单点通道路由误触发二次派发 | 单条幂等键 + 跳过判定先于派发 |
| 托管钩子阻塞托管主流程 | 后台线程异步入队，托管失败不入队 |