# Issue #4996 — 跨仓 coding 写凭据作用域与前置可写性探测

## 背景

Issue 宿主仓 A 与需求实现仓 B 不同时，coding 会话仅携带 A 的仓库作用域：
向 B 换取 git 凭据在 403 被拒，`GRAPE_LINKED_REPOS` 也未自动并入 B。任务
只能在 push/建 PR 阶段失败，无法在开工前给出可判定诊断与降级指引。

## 目标

1. `GIT_CREDENTIAL` 授权集合限定为：本仓 ∪ 场景 `linked_repos` ∪ Issue
   声明实现仓，且要求同平台；任意仓不放宽。
2. 换券 403 携带 `target_repo_key`、`session_repo_key`、`authorized_scope`、
   `missing`，授权仓库无凭据时返回可判定的 424。
3. 派发侧把 Issue 声明实现仓并入 `GRAPE_LINKED_REPOS`，并用 `target=true`
   显式区分实现仓与普通关联仓。
4. worker/direct 在技能物化前仅对显式实现仓做建树与可写性探测；失败即任务
   failed，不回退只读完成，提示在 Issue 评论提供内联补丁。

## 非目标

- 不允许任意仓库换券；不处理跨平台同名仓；不新增 git-repo 平台写接口。
- 普通场景关联仓继续沿用既有初始化与 PR 流程，不做目标仓强前置连坐。

## 验收

- 授权策略、403 诊断、424 诊断、任务 env 装配、worker/direct fail-closed
  均有测试覆盖。
- 跨仓端到端验收由 QA 执行：授权仓可写时 push B 并创建 PR；授权或建树失败
  时任务 failed 且错误文本包含降级交付指引。
