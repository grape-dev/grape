# Issue #7171 方案：landed_sha 一致性与偏差暴露

## 改动

1. `src/kernel/landed_sha.py`（新增）：纯函数单一口径。
   - `evaluate_source_snapshot(recorded_head, source_tip)`：落树基准取发起时刻 tip，
     记录 head 与 tip 不一致 → `head_snapshot_stale`；
   - `evaluate_landed(landed, head, landed_tree, head_tree, relation)`：sha 相同
     `matched`；提交图能判定 landed 含 head（或提交树相同）为内容一致；landed 是
     head 的祖先（更旧快照）为 `mismatch`；其余 `unverified`。提交树不同不单独判
     `mismatch`——merge/squash/rebase 落树建立在前进的 base 上，tree 天然不同；
   - `event_landed_fields(payload)`：事件载荷只从 merge/squash 显式字段取
     `landed_sha`（不用 `object_attributes.sha` 兜底，避免与 head 同值假 `matched`），
     提取 `head_sha_at_merge`；ff 可据 sha 判 `mismatch`，其余合入方式标
     `unverified`（事件侧不做网络树读取）。
   - 处置模式 `GRAPE_MERGE_LANDED_SHA_MODE`（默认 `alarm`，`block` 阻断）。

2. `src/api/git_repo_api.py`：
   - `merge_pull` 发起时 `_provider_branch_tip` 重读源分支 tip，以 tip 作
     `head_sha_at_merge`；记录 head 与 tip 失配按模式记为 `pre_merge_landed_sha`
     告警/阻断并写合入日志；
   - 合入后 `_commit_tree_sha` 读取落树与 head 的提交树，`evaluate_landed` 判定，
     结果写 `post_merge_landed_sha` 合入日志；响应追加 `landed_sha` 等字段。

3. `src/domains/runtime/pipeline/event_pipeline.py`：`pull_request_merged` 事件落库前
   补 `landed_sha`/`head_sha_at_merge`/`landed_sha_status`/`landed_sha_mismatch`。

4. 文档：`docs/openapi/10-git-repos.md` 合入端点补 landed_sha 口径与「head.sha 不等于
   已合入内容」的下游核对要求。

## 风险与取舍

- 合入已在上游完成后返回，post-merge 只能告警/回传，无法回滚；阻断点前移到发起快照
  失配（`block` 模式）。
- 提交树读取失败按 `unverified` 显式标记，不把「无法判定」伪装成一致。
- squash/merge 提交 sha 与 head 天然不同，用提交树内容判定，避免常态告警。
