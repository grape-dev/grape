# Spec: Issue #4819 — 会话环境变量注入缺失/不一致

> Target Branch: weekly-mys | Developability: ready

## 目标

任务派发/会话启动时，技能 runbook 依赖的平台注入变量必须完整且语义一致；
不一致时在派发/装配阶段被纠正并留下可检索告警，而不是把错误值交给 Agent。

## 背景与范围

本单是会话环境变量注入问题的聚合跟踪单。多数机械缺口已由既有 Issue 收敛：

| 变量 | 既有实现 | 状态 |
|------|---------|------|
| `REPO_FULL_NAME/REPO_OWNER/REPO_NAME` 派生 | #1660 / #3397 / #4087 | 已实现 |
| `REPO_NAME` 缺失补齐（逐变量） | #4363 | 已实现 |
| 仓库改名后三元组回写 | #5407 | 已实现 |
| `ISSUE_NUMBER` / `PR_NUMBER` 事件注入 | #528 / #1579 / #1802 / #5112 / #5468 | 已实现 |
| `BOT_USERNAME` / `BOT_EMAIL` / git 身份 | #573 / #5939 | 已实现 |
| `ACCOUNT` 权威解析 | #1819 / #3905 | 已实现 |
| 契约缺失告警与结构化指标 | #2395 / #3905 / #6299 | 已实现 |

本 PR **只关闭剩余的真实缺陷**：仓库身份三元组的值一旦来自多条旁路
（旧任务快照、`_env_extra` 覆盖、历史自定义注入），`REPO_FULL_NAME` 与
`REPO_OWNER`/`REPO_NAME` 可能**各自有值但互相矛盾**。既有 `_fill_repo_identity_env`
在所有键非空时直接返回，从不校验三者是否指向同一仓库，于是技能用
`--owner "$REPO_OWNER" --repo "$REPO_NAME"` 拼出的命令命中错误仓库，返回 403/404。

## 根因

- `_fill_repo_identity_env` 的补齐判据是「三键是否非空」，不是「三键是否一致」。
- `_canonicalize_repo_identity_env` 只在仓库改名映射存在时整体回写，无法纠正
  旁路注入造成的 owner/name 分叉。
- 派发快照 (`_enqueue_pipeline_task`) 与执行装配 (`_apply_runtime_env_contract`)
  都依赖上述逻辑，两处同时暴露同一缺陷。

## 方案

1. 在 `src/kernel/repo_key.py` 增加唯一的一致性收敛入口
   `enforce_repo_identity_env(env, repo_key)`：以 `REPO_FULL_NAME`（缺失回退
   `repo_key`）为权威事实源，派生 `(full, owner, name)`，把不一致的键改写为派生值，
   返回被改写的键名。不做全历史/无仓库上下文推断。
2. `_fill_repo_identity_env` 在「补齐缺失」之后调用一致性收敛，被改写时输出结构化
   WARNING（变量名 + 纠正前后仓库名，不含敏感值）并写 `REPO_IDENTITY_CORRECTED=1`
   快照标记。chat 兜底块以 `converge=False` 调用：其 env_extra 是用户显式值，按
   #4363 只补缺失、不覆盖显式 `REPO_NAME`，因此 chat 不在收敛范围。
3. 派发主路径 `_enqueue_pipeline_task` 在环境装配完成后调用同一收敛入口；当
   `ISSUE_NUMBER` 在 Issue 锚点明确时仍缺失，输出 `DISPATCH_ENV_CONTRACT_MISSING`
   结构化 WARNING 并写 `GRAPE_DISPATCH_ENV_MISSING` 标记（派发阶段可检索，不阻断）。

## 验收

- [x] `REPO_FULL_NAME` 与 `REPO_OWNER`/`REPO_NAME` 不一致时，执行装配后三键指向同一仓库，且留有 `REPO_IDENTITY_CORRECTED=1` 与结构化告警。
- [x] 三键本就一致时不改写、不告警（零回归）。
- [x] `REPO_NAME` 缺失（`REPO_FULL_NAME` 有值）仍被补齐（#4363 行为保持）。
- [x] Issue 锚点事件派发快照中 `ISSUE_NUMBER` 缺失时产生可检索的派发阶段告警与标记。
- [x] 既有相关测试通过。

## 范围外

- 具体业务技能的 runbook 改写（各技能自维护）。
- 场景资产（`workflow_url`、`APPROVING_REVIEWERS`/`MERGER`、`valid_targets`）的
  业务责任田配置：场景 `custom_fields` 已可承载这些变量，若缺项属场景资产问题，
  由场景资产仓跟进，不在运行时硬编码。
- 凭据签发/轮换逻辑。
- `REPO_FULL_NAME` 带 provider 前缀的历史/旁路快照：一致性收敛按派生裸名改写并留
  `REPO_IDENTITY_CORRECTED` 标记；正常派发路径已在 `_repo_identity_env` 归一裸名，
  不属此列，也不为前缀形态单独豁免告警。