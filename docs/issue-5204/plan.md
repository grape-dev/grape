# Plan: Issue #5204 — PR head 重解析

## 方案

1. 新增 `src/domains/runtime/vcs/pr_resync.py`（与 provider 无关的纯函数 + 短窗 tip 缓存）：
   - `push_branch` / `push_head_sha` / `push_is_deletion`：兼容 GitCode/GitHub/GitLab
     push payload 提取分支与新 tip；
   - `push_requires_pr_resync(payload, recorded_head_sha)`：删除重建 / 首次推送 /
     force-push 判定；纯删除返回 False（等待重建 push）；
   - `head_sync_fields` / `apply_head_sync`：失配时把 head.sha 覆盖为远端 tip，
     附加 `stale{head_stale_reason, recorded_head_sha, remote_head_sha}`；
   - `note_push_event` / `push_tip`：push 到达即记录「分支 → 权威 tip」（默认 300s，
     `GRAPE_PR_PUSH_TIP_TTL` 可调），供 provider 分支查询滞后时优先采用。
2. `event_types.py`：删除未接入生产路径的 `push_target_branch` / `push_head_tip` /
   `push_requires_pr_resync` 三个薄封装（死代码，仅测试引用）；push 判定单点实现在
   `pr_resync`，读取侧统一经 `_provider_branch_tip`。
3. `event_pipeline.run_pipeline`：`event_type == "push"` 时调用 `note_push_event`，
   fail-open（记录失败不阻断事件处理）。
4. `git_repo_api.py`：
   - `_provider_branch_tip`：push tip 缓存 → branches 列表 → commits?sha 三级解析，
     不确定即返回 None（fail-open，不误标 stale）；
   - `get_pull`：**先** `apply_head_sync` 覆盖 head.sha + 告警，**再**算 merge_readiness；
     head 重建后重读一次 provider 详情，标记 `mergeable_source`；
   - `list_pull_files`：请求前预检 head（失败 fail-open），失配时按 compare 取新 diff；
     **body 恒为文件数组**，失配/刷新状态走响应头（契约兼容）；
   - 新增 `POST /pulls/{number}/refresh`：非破坏性重解析 head、compare 取新 commits、
     重算 merge_readiness，返回 `refresh{refreshed, commits_refreshed, commits, ...}`。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 自动 vs 手动 | 两者 | push 自动 + refresh 兜底 provider 异常 |
| 失配呈现 | 新增显式字段 | 向后兼容（不删既有字段），避免静默旧快照 |
| push tip 来源 | push payload `after` 优先 | push 投递是分支 tip 的权威事实，早于分支查询缓存 |
| files 响应形态 | 仅失配时包装为 `{files, stale}` | 常态保持既有 list 契约，失配时显式告警 |
| 无判定/查询失败 | fail-open 不误标 | 避免把网络抖动误报为 stale |

## 影响面

- `src/domains/runtime/vcs/pr_resync.py`（新增）
- `src/domains/runtime/vcs/event_types.py`
- `src/domains/runtime/pipeline/event_pipeline.py`
- `src/api/git_repo_api.py`
- 新增测试：`tests/api/test_issue_5204_pr_head_resync.py`

## 风险

- provider 差异（branches/commits 形态）→ 多级兜底 + fail-open。
- files 失配告警 → 响应头并列，body 恒为数组，不破坏下游数组解析契约。
- 额外查询延迟 → push tip / 分支 tip / PR 上下文读侧短窗缓存（进程内）优先，
  未命中才查 provider；多进程不共享缓存时由远端查询兜底（仅多一次调用）。
- provider 专有 mergeable 无法本地重算 → 重读 + `mergeable_source` 标注 + refresh 兜底。