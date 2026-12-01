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
2. `event_types.py`：暴露 `push_target_branch` / `push_head_tip` /
   `push_requires_pr_resync` 三个单点入口（委托 pr_resync，避免口径分叉）。
3. `event_pipeline.run_pipeline`：`event_type == "push"` 时调用 `note_push_event`，
   fail-open（记录失败不阻断事件处理）。
4. `git_repo_api.py`：
   - `_provider_branch_tip`：push tip 缓存 → branches 列表 → commits?sha 三级解析，
     不确定即返回 None（fail-open，不误标 stale）；
   - `get_pull`：head.sha 与远端 tip 失配 → `apply_head_sync` 覆盖 head.sha + 告警；
   - `list_pull_files`：请求前预检 head（失败 fail-open），失配时按 compare 取新 diff
     并返回 `{files, stale}` 包装；head 一致时保持既有列表契约不变；
   - 新增 `POST /pulls/{number}/refresh`：非破坏性重解析 head、重算 merge_readiness，
     返回 `refresh{refreshed, recorded_head_sha, remote_head_sha, ...}`。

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
- files 失配时响应形态变化 → 仅失配场景包装，常态 list 契约不变，文档注明。
- 额外查询延迟 → push tip 缓存优先，未命中才查 provider。