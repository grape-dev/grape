# Spec: Issue #5161 — NO_PROGRESS_REQUEUE 重排拉起前重建工作区与重新物化技能

> Target branch: `weekly-mys`
> 状态：已开发（Spec 复核 v2 由 issue 流程发布，本文件为 coding 侧落地记录）

## 背景

`_requeue_no_progress` 只做数据库态回炉（status→queued、runtime_id/started_at 归零、
attempts+1、复位执行信号、释放 busy slot、事件回 pending），不触碰任务工作区与
`DEVOPS_SKILLS_DIR/.skills`。重排实例被 claim 后若工作区/技能目录已不存在，技能只能走
`grape skills detail` API 兜底（degraded delivery）。

## 目标

- 重排实例起跑前重建任务工作区（cwd、AGENTS.md）。
- 重新物化任务绑定技能，保证 `.skills` 就绪。
- 物化失败显式告警 + 结构化诊断，不静默降级。
- 就绪即跳过，避免重复建树/物化与 `.skills` 双重覆盖。
- 补重排路径「工作区/技能就绪」目录存在性断言与回归用例。

## 方案

在 `_requeue_no_progress` 的**回炉事务提交之前**执行
`_requeue_workspace_preflight`（锁内只读快照 → 锁外建树/物化 → 回炉事务置
`queued`/`pending`，提交后事件才可被 claim）：

1. cwd 由任务行 `cwd` 或 `get_agent_workdir` 派生（与执行期同源）。
2. 就绪判定：`cwd` + `.git` + `.skills/<绑定skill>/SKILL.md` 均存在则跳过。
   技能就绪**只认绑定名或本次物化声明的替身技能名**（fallback）；`.skills/` 下任意
   异名/stale 子目录含 `SKILL.md` 不得冒充就绪（否则绑定技能缺失仍跳过物化）。
3. 工作区缺失 → 复用 `repogit.ensure_issue_worktree` 建树（检出即含 AGENTS.md）；
   工作区已存在则不重建（避免破坏仍可能被旧执行使用的活工位），只补技能。
   活工位存在但 `AGENTS.md` 缺失 → 从共享基线 `AGENTS.md` 原子补回（tmp+replace），
   避免每轮 `not_ready` 永不修复。
4. 技能缺失 → 复用 `event_pipeline._materialize_direct_workdir` 物化到 `.skills`；
   该入口不抛异常，**必须消费 `evt["_skill_materialize"]`**：`status=degraded` 视为
   未就绪并显式告警，`status=fallback` 只接受其声明的 `skill_name` 为就绪。
   物化后复用 `verify_skill_execution_consistency` 做与 direct/worker 同口径的门禁。
5. 共享基线不存在时返回 `deferred`（不在调度线程拉网），交给执行期照常建树。
6. 失败 → `REQUEUE_WORKSPACE_NOT_READY` 显式告警并写入任务 errors 诊断。
7. **先预检、后置 pending**：锁内只读任务快照 → 锁外完成建树/物化 → 再进入回炉事务
   置 `task=queued` / `event=pending`。提交后事件才可被 claim，消除「pending 事件在
   预检前被其它进程抢占」的并发窗口。
8. **远端执行在 claim 侧准备**（QA R2）：部署未共享卷，worker 用 `_remap_cwd` 映射到
   各自 home，`queue_remote` 任务在调度宿主预检直接 deferred；worker/direct 在本机
   建树/物化后用同一 helper 修复 AGENTS.md，保证实际 claim 实例起跑前就绪。
   非 git agent（issue/vod）的 `.skills` 由执行侧既有物化覆盖，预检不重复承担。

## 验收

- [x] 重排实例起跑前 cwd / AGENTS.md / `.skills` 已重建（direct 由预检，远端由 claim/执行侧）。
- [x] 物化失败输出显式告警，不静默降级。
- [x] 就绪即跳过。
- [x] 回归用例覆盖重建/跳过/失败告警/回炉触发预检。
- [x] 回归用例覆盖 QA 复审项：异名/stale 技能不得误判就绪、声明 fallback 可接受、
      物化 degraded 显式告警、活工位缺 AGENTS.md 修复、预检先于 pending 提交。
- [x] 现有 runtime 回归通过。