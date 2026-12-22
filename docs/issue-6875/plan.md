# Issue #6875 — 工作区回收闸门：终态判定、活跃 cwd 保护与删前归档

> 需求与验收以 Issue #6875 的 Spec 评论为准；本文只记实现口径与落点。

## 缺陷

工作区回收有多条入口，各自的「是否仍在被使用」判据不齐：

- `cleanup._query_active_issue_sessions` 把 `agent_tasks.status` 为空串的行算作**非活跃**。
  这类行（写库异常、迁移残行）的工作区因此被终态清扫当成无主目录回收。
- 保护白名单只按 `(repo_key, agent_type, issue)` 会话维度取，看不到 `issue_session_id`
  为空的免会话任务；租约文件被上一轮清理改写后，现场也没有其它证据可用。
- `repogit.patrol_workspaces` 的 TTL 兜底只对平台物化目录做快照后即 `rmtree`：工作树
  **干净但仍有未推送提交**时，bundle 一次都没有落盘，回收等于丢提交
  （`archive_worktree_before_reset` 的 bundle/dirty.patch/manifest 链在该路径上没被调用）。

## 实现

三条入口共用一套判据，删除函数自己持有闸门，而不是只靠调用方：

| 落点 | 改动 |
|------|------|
| `cleanup.py` | `TERMINAL_TASK_STATUSES` 取自 kernel 单一词表（`src.kernel.task_states`，域内不留副本）；非终态谓词把 NULL/空串/空白一并算作在飞；新增 `_active_task_workdirs(exclude_task_id="")`（未终态任务 cwd 全集，复用面排除自身） |
| `repogit.py` | `workspace_in_flight` 增加任务 cwd 判据（`active_task_cwd`）；`cleanup_issue_worktree` 删前按 cwd 保留现场；`patrol_workspaces` 回收改写为 `reclaim_issue_workdir`（先归档后删除），并记录 `workspace_reclaim` 处置轨迹 |
| `worktree_guard.py` | `reclaim_issue_workdir()` 返回 `allow/bundle_path/archive_dir/archived_at`，`guard_issue_workdir_removal()` 保留布尔契约 |

口径：

- **终态是唯一放行条件**。`dispatched/running/pending_self_report` 与 NULL/空串 status
  一律保留；未终态目录不进候选池，也不占回收配额。
- **保护白名单 = 存活子进程 + 未终态任务 cwd + 执行态租约 + 会话活跃集合**，任一命中
  即保留，探测异常 fail-closed。
- **cwd 判据分两个调用面**。回收/扫描面（`exclude_task_id` 为空）认全量非终态任务，
  任务行即占用证据；复用/重置面（带 `exclude_task_id`）排除当前任务自身并只看
  `dispatched/running`——建树与终态重置时当前任务行本身已在飞且 cwd 就是被处理的
  工位，不排除即把「自己占用」判成「别人在写」，复用闸门自锁 `WORKSPACE_REUSE_BUSY`
  并拒绝存档重建；`queued` 尚未落盘、`pending_self_report` 已结束执行，与
  `_active_issue_sibling_tasks` 同口径不阻塞复用。
- **归档先于删除**。命中未提交/未推送改动 → bundle（`git bundle create HEAD`）+ dirty
  补丁 + untracked/平台物化快照 + `manifest.json`；manifest 与 `{agent}-reset.json`
  都带 `reset_reason`/`bundle_path`/`archived_at`。归档不完整 → 拒绝删除，目录保留待
  下一轮或人工处置。
- **租约覆盖执行窗口**。任务进入执行态即写租约，心跳按 `TTL/3` 续期（下限 30s），
  跨过 TTL 边界仍在有效期，长时 e2e 期间巡检/僵尸 TTL 都不会回收。

## 测试

`tests/runtime/test_issue_6875_workspace_terminal_gate.py`：空 status 任务不进入候选池
（终态任务才进）、免会话任务按 cwd 保留、干净树 + 未推送提交回收前落 bundle 且记录
三要素、归档失败拒绝删除、心跳跨 TTL 边界续期、复用闸门排除自身（queued 不阻塞）、
kernel 终态词表派生（`blocked` 目录可回收）。夹具为真实本地 git，零网络。

该套件已注册进 `.github/workflows/worktree-archive-regression.yml` 的 pytest 行——
本单的核心语义（是否进入候选池、在飞保留、删前归档）此前只有人工执行入口，后续
改动可绕过门禁回归线上。
