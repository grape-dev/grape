# Plan: Issue #7074

## 存储

- `issue.review_pass_record TEXT DEFAULT ''`：JSON 快照
  `{result,status,round,head,evidence,waiver,at}`；与 `review_points` 正文同事务写入。
- 新装库由 `schema_ddl._ISSUE_DDL` 带列；存量库由注册式迁移 `202612160006`
  `_ensure_column(force=True, strict=True)` 补列，post_check 验列。

## 状态机

- 身份键 `(issue, round, head)`：显式入参优先，缺省从最新事件 payload 推导
  （`event_round` / `derive_reviewed_head_sha`）。
- `processing`：无同键快照则写快照 `passed_processing`；同键则 `noop:already_persisted`。
- `pending_review`（非末节点）：条件 UPDATE 到 processing 后写快照。
- 末节点：归一 `pending_review` 后写快照；已 `pending_review` 且无同键快照时补写。
- 终态/前置态不符：沿用 `_review_noop_reason`，回执 `noop_code=state_not_allowed`。

## 读投影

- `_review_point_from_row(status, refs, raw_record)` 单一实现：
  pending_review 输出在位 references；processing 有快照输出 `status=processing` 与
  轮次/head/evidence/waiver/result/recorded_at；其余状态维持空投影。
- `_review_point_readonly`（detail）与 `issues status get` 共用该 helper；
  存量库缺列时降级到两列原投影。

## 测试

- processing 落库与 detail 回读；重复同键幂等；新轮次新记录；显式 waiver；
  终态不落库且 `state_not_allowed`；末节点 pending_review 落库。