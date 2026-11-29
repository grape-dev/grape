# Spec: Issue #4429 — coding 基址闸门对「自有提交 + 基线已前进」的工作区一律阻断

## 背景

任何 issue 的 coding 工作区都会停在 `feat/issue-<N>`（自带提交 → ahead>0）。基线
`weekly-mys` 前进后（如每周快进 weekly-13，+200 提交），工作区相对基线同时
`behind>0`，`_validate_issue_baseline` 判「真分叉」直接抛 `WorkspaceBaselineError`：

- 闸门在 agent 启动之前执行，事件秒失败，agent 从未运行；
- 失败是确定性的：重派落到同一 worker 的同一 path，同因失败；
- 平台无清理 worker workdir 的端点，无法从平台侧解除死锁。

## 目标

1. 本流水线分支（`feat/issue-*`）且 `ahead>0 && behind>0` 时自愈落线，不再确定性阻断：
   优先 rebase `origin/<baseline>`，冲突则 reset 到基线后重放自有提交；提交不丢。
2. 平台提供幂等、可审计的工作区恢复端点 `POST /api/issues/{issue_id}/workspace/reset`。
3. `GRAPE_WORKSPACE_STRICT` 支持请求级覆盖（a2a payload / 任务 env），优先级
   请求 > worker 进程 env > 默认 1；非法值保持默认。
4. 失败 result 给出可操作指引（`expected_baseline/actual_head/ahead/behind/
   recovery_endpoint` + 调用示例）。

## 验收

- 基线前进后 10 个存量 issue 各派一次 coding 全部落线并进入执行；
- 阻塞场景可经端点一键恢复，恢复动作留审计；
- `feat/issue-*` 自有提交在重建后仍在（不丢提交）；
- 现有测试通过并新增覆盖。

## 范围

- In：`repogit.py` 基址闸门自愈与失败指引；a2a/任务 env 的 `workspace_strict` 透传；
  issue workspace reset 路由与审计。
- Out：基线分支换血策略；qa/sre inspector 自愈（其本就跳过闸门）；未推送提交的
  长期持久化备份机制。