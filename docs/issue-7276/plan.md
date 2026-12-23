# Plan: Issue #7276 — 自动化任务回填 PR 受控合并通道

> Target Branch: `weekly-mys` | 落点: `src/api/git_repo_api.py`

## 方案

在 `merge_pull` 的 agent 分支内，把「同任务即 403」改为「同任务先过受控通道判定」：

1. `_backfill_merge_rules()` 解析 `GRAPE_BACKFILL_MERGE_WHITELIST`
   （`分支glob:文件glob,文件glob`，规则间 `;`/换行分隔）。空配置返回空列表。
2. `_evaluate_backfill_merge()` 执行三键与判定：
   - 调用方已确认 `_origin == session_key`（同任务）；
   - `pr.base.ref` 命中分支 glob；
   - `_pull_files_fetch_all()` 取到的全部变更文件命中文件 glob，且变更集完整可判定；
     改名/迁移条目的旧路径（`previous_filename`/`old_path`）也须命中。
   - 未配置白名单立即 deny（不读文件、不写审计），维持现状 403。
3. `_record_backfill_merge_audit()` 拦截在判定后即写、放行延后到合入成功再写
   `outbound_content_ledger`（`pr_merge_backfill_allowed`/`pr_merge_backfill_denied`），
   并写 `merge_gate_log`（repo_key 与 `merge_pull` 同口径 `owner/repo`）携带
   base ref / 命中项 / reason / request_id；返回 `audit_ref`。
4. `merge_pull` 判定为 deny 仍抛 `_agent_self_merge_denied`；allow 时继续既有门禁，
   合并成功后在响应附 `backfill:{allowed,whitelist_hit,audit_ref}`。

## 不改动的部分

- QA 结论门禁、merge readiness、冲突标记扫描、本链绑定断言顺序与语义不变。
- 非 agent 通道（人合）不进入本判定。
- 台账无 origin_task 的存量/外部 PR 仍按原逻辑告警放行。

## 测试

`tests/api/test_issue_7276_backfill_merge.py`：
- 白名单内回填 PR → 2xx + `backfill` 回执；
- 文件出白名单 / base 出白名单 / 未配置白名单 → 403；
- 未配置时不读文件、不写审计；
- 变更集不完整 → fail-closed；
- 白名单多规则解析。
