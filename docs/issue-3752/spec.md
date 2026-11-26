# Spec：Issue #3752 — coding 会话工作目录挂载到非目标仓库，git 写入不可用

> 基线：`arch-weekly-11-zj` | 开发分支：`feat/issue-3752` | 优先级 P1

## 目标

Agent 会话的工作目录（CWD）/worktree 必须绑定任务目标仓库 `REPO_FULL_NAME`，并在其
`feat/issue-<N>` 工作区可写；不得挂载到其它仓库静默执行 git 命令。

## 现场（来自 Issue #3752 证据，反馈 ID 387）

- 任务目标仓 `github:yangaiwu/hello_kimi`（`REPO_FULL_NAME=yangaiwu/hello_kimi`）
- 会话 CWD 为 `grape-arch4`（worker 自身检出目录，非任务仓）
- 目标仓无 worktree；`GRAPE_GIT_WRITABLE=false`
- `grape git status` 在 foreign repo 上照常执行
- `grape git credential` 注入 403（repo scope mismatch）——凭据按会话初始仓作用域校验，
  CWD 错挂时表现为「凭据不可用」的误导性归因

## 根因（代码定位）

1. **worker 侧 cwd 回退到进程目录**：`_execute_task_impl` 用
   `task.get("cwd") or os.getcwd()`，任务行 `cwd` 缺失时直接落到 worker 自身的检出目录
   （foreign repo）。后续 `.skills`/`.project-info` 物化与 git 操作全部落在外仓。
2. **建树被 `issue_session_id` 双重门禁**：worker/direct 两入口的 worktree 前置条件为
   `is_git_agent(agent_type) and issue_num and task.get("issue_session_id")`。会话 id 缺失的
   派发（跨仓/历史任务行）直接跳过建树 → 目标仓永远没有 `feat/issue-<N>` worktree，
   随后以只读/外仓形态继续执行。
3. **无 CWD ↔ 目标仓归属守卫**：两条执行入口都没有「本次会话 cwd 是否属于任务目标仓」的
   校验，foreign repo 上静默跑 git 只读命令，把「CWD 错挂」呈现成凭据 403。

## 期望行为

1. git agent（coding/qa/sre）的 cwd 一律由目标仓派生（`{WORKSPACE_DIR}/{provider}/{owner}/{repo}/issues/<N>/<agent>`），
   不回退到 worker 进程 cwd。
2. 建树成功后 cwd 收敛到该 worktree（与 `GRAPE_GIT_WRITABLE`/`GRAPE_GIT_DIR` 同源）。
3. 开工前做 CWD ↔ 目标仓一致性校验；不一致时 fail-closed 阻断任务，并输出
   「期望仓 / 实际仓 / cwd 路径」可诊断信号（不在外仓上继续执行 git）。
4. 不一致时的机器可读信号：`GRAPE_GIT_REPO_MISMATCH=true` 四件套，且**不得**再落成
   `GRAPE_GIT_READONLY=true` 或「凭据不可用」式的误导归因（提示文案点明 403 repo scope
   mismatch 的根因是 CWD 错挂，不是缺凭据）。

## 范围

### In Scope
- `src/domains/runtime/engine/repogit.py`：CWD ↔ 目标仓归属判定 + 阻断 + env/prompt 注入
- `src/domains/runtime/engine/agent.py`：worker 入口 cwd 派生、建树门禁、建树后 cwd 收敛、开工前守卫
- `src/domains/runtime/engine/direct_executor.py`：direct 入口建树门禁与开工前守卫
- 回归用例 + CI 门禁

### Out of Scope
- 任务何时派发/重试策略、技能分发、用户级凭据轮换
- 同族单 #3377（worktree 预置与当前 Issue 不匹配）、#3344（gitdir 只读）——验收口径不同
- `grape` CLI（独立仓）侧的 repo scope 校验实现

## 验收标准

- [ ] git agent 任务行 cwd 缺失时，cwd 由目标仓派生（`issues/<N>/<agent>`），不回退进程 cwd
- [ ] worktree 建树不再因子 `issue_session_id` 缺失而被跳过
- [ ] 建树成功后会话 cwd 收敛到该 worktree，`GRAPE_GIT_WRITABLE`/`GRAPE_GIT_DIR` 与之一致
- [ ] CWD 与目标仓不一致时开工前阻断，阻断文案含期望仓/实际仓/cwd 路径
- [ ] 不一致时注入 `GRAPE_GIT_REPO_MISMATCH*`，且不置 `GRAPE_GIT_READONLY`
- [ ] 跨仓/关联仓派发（目标仓 ≠ 会话初始仓）有回归用例
- [ ] 现有 worktree / git 可写测试全绿

## 风险

| 风险 | 影响 | 缓解 |
|------|------|------|
| 守卫误伤正常单仓任务 | 高 | 仅在「CWD 不在目标仓根下且归属证据显示别的仓」时阻断；判定失败一律放行（不 fail-closed 无证据） |
| 建树门禁放宽后新增建树开销 | 中 | 仅 git agent + 有 Issue 号才建树（与原范围一致，只去掉 session id 依赖） |
| cwd 收敛影响资源栈/用量采集基线 | 中 | 建树后同步 `cwd` 字段，收敛只发生在「原 cwd ≠ 目标 worktree」 |