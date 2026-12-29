# Tasks: Issue #7074

- [x] 新增 `issue.review_pass_record` 列（DDL + 迁移 + post_check）。
- [x] `_review_pass_inner`：processing / pending_review / 末节点归一落 pass 快照。
- [x] 幂等键 `(issue, round, head)` 与 `noop:already_persisted`。
- [x] 回执新增 `noop_code`（already_persisted / already_target / state_not_allowed）。
- [x] review-pass 入参新增 evidence / waiver / round / head_sha。
- [x] `review_point` 投影回读（detail 与 status get 共用 helper，缺列降级）。
- [x] 回归测试覆盖落库 / 序列化 / noop 语义 / 幂等 / 末节点归一。