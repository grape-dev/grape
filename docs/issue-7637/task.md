# Task: Issue #7637

- [x] 定位目标分支注入点：`a2a_dispatch.apply_a2a_sha_authority` 与
  `event_pipeline._inject_issue_pr_env`。
- [x] 新增共享同源补齐 helper（`sha_snapshot.inject_article_target_branch_env`）。
- [x] 两处注入点接入 helper，覆盖已有 `GRAPE_TARGET_BASE_REF` 回退补齐。
- [x] 新增回归测试并跑通相关既有测试。
- [x] 自审查、增量敏感扫描、七项门禁电池。
- [x] 推送分支、创建 PR、Issue 评论告知、A2A 通知 QA。
