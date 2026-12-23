# Plan: Issue #4619 — 超时重试 WIP 保活

## 设计
```
_wrap timeout 分支（普通引擎，_will_retry=True）
  └─ _kill_stale_engine → _wip_snapshot_on_timeout(task)
       └─ worktree_guard.wip_snapshot_before_retry(cwd, repo, issue, agent, task_id, base)
            ├─ parse_issue_workdir 校验（repo/issue/agent 均匹配）
            ├─ collect_reset_risk(include_unpushed=False)：扫描失败 → fail-closed
            ├─ base commit 解析与 HEAD/base 关系校验
            ├─ git stash create → WIP commit（零副作用，失败 fail-closed）
            ├─ 未跟踪文件 → wip-<task_id>/untracked/
            ├─ update-ref refs/grape/wip/<task_id> <commit>
            └─ wip.json（原子写、0600、目录 0700；写失败撤销 ref）
takeover.start_takeover / terminate_for_requeue
  └─ worktree_guard.wip_snapshot_for_task：同机终止前调用同一快照入口（含 env 解密、
     cwd 重映射与 task token）
下一轮 _execute_task_impl
  └─ inject_wip_context：校验 worktree 身份，未告知过则写 notified_at 后注入
     env GRAPE_WIP_SNAPSHOT_* + prompt 恢复块（一次生效）；不自动 apply
恢复后清理
  └─ 任务成功收尾调用 clear_wip_snapshot_for_task 清理该任务 ref/目录
cleanup
  └─ prune_wip_snapshots 回收陈旧 WIP 归档目录
```

## 关键决策
| 决策 | 选择 | 理由 |
|---|---|---|
| 保活形式 | stash create 产出的 commit + 任务级 ref | `git stash create` 只建对象，不动工作区/索引，也不占用全局 stash 栈 |
| 未跟踪文件 | 文件级快照到 issue 归档目录 | commit/bundle 覆盖不到未跟踪内容 |
| 恢复方式 | 提示 + 显式恢复 | 不把过期改动静默叠到新基线 |
| ref 命名 | `refs/grape/wip/<task_id>` | 多任务共享 gitdir 互不干扰 |
| 落点校验 | `parse_issue_workdir` 匹配 repo/issue/agent（空 agent 拒绝） | 防止在非 issue worktree（如仓库根）写入 WIP 对象/引用 |
| 基线解析 | `GRAPE_WORK_BRANCH` → 工作区标记 baseline → `@{upstream}` | detached/PR-head 工位不依赖失效的 upstream |
| 基线分叉 | 仍保全并记录 `base_relation=diverged` | 重试重置前不丢未提交改动 |
| 路径边界 | 普通引擎超时重试 + 同机接管/requeue | 云沙箱无本地 worktree 且无自动重试，不产生本地快照 |

## 落点
- `src/domains/runtime/engine/worktree_guard.py`：WIP 快照/恢复/注入/回收函数。
- `src/domains/runtime/engine/agent.py`：`_will_retry` 超时分支调用快照；执行前注入提示。
- `src/domains/runtime/engine/takeover.py`：接管/requeue 终止前调用快照。
- `src/domains/runtime/engine/cleanup.py`：回收陈旧 WIP 归档。
- `tests/runtime/test_issue_4619_timeout_wip.py`：回归用例。
