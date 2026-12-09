# Plan: Issue #5514

## 落点

- `src/kernel/sha_snapshot.py`（新增）：全仓唯一的 sha 等值判定（`same_commit`）、
  快照/失配字段整形、`non_ff_basis` / `evaluate_non_ff` / `evaluate_conflict`、
  对齐时清空失配标记。放在 kernel 是为了让 api/domains/kernel 各层共用同一实现
  （`base_sha_guard` 已合并删除，不再有第二套快照/判定代码）。
- `src/domains/runtime/engine/repogit.py`：`resolve_pr_head_from_api(with_base=True)`
  用同一次 `pulls get` 返回 `base_sha`/`base_ref`；默认返回结构不变。
- `src/domains/runtime/engine/a2a_sha_authority.py`：派发 payload 写入
  `target_base_sha` 快照；事件详情回显扩展。
- `src/api/a2a_dispatch.py`：派发时 `capture_base=True`；比较上一次快照与实时 tip，
  失配写标记并以新快照重派；**对齐派发显式清空失配/重派标记并保留审计**；首次解析
  失败写 `target_base_sha_unresolved` 显式卡片态；快照注入任务 env。
- `src/domains/runtime/pipeline/event_pipeline.py`：`_inject_issue_pr_env` 透传
  `GRAPE_TARGET_BASE_SHA` / `GRAPE_TARGET_BASE_REF`。
- `src/kernel/prompt_builder.py`：prompt 声明快照基准与失配重派语义。
- `src/api/merge_readiness.py`：用 `evaluate_conflict` 判快照 vs 实时 tip 失配、
  用 `evaluate_non_ff` 以快照为基准判 non_ff，失配判 not_mergeable。
- `src/api/git_repo_api.py`：merge body 可携带派发快照；缺省时从事件账本
  `a2a_event` 自动回取最近派发快照（`_dispatch_base_snapshot`），使合入拦截
  默认生效而非 opt-in。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| base 判定基准 | 派发快照 | 实时 tip 会随基线推进反复推翻旧结论 |
| 采集时点 | 与 head 同一次 `pulls get` | 避免 TOCTOU 与双请求 |
| 失配处理 | 标记 + 新快照重派 | 可观测且可恢复，不静默失效 |
| 解析失败 | 保留旧快照并标 unresolved；首次即失败标显式 unresolved 卡片态 | 不丢历史锚点，也不静默派发空快照 |
| 对齐派发 | 清空 mismatch/redispatch，保留 base_sha_snapshot | 避免事件回显长期误报失配 |

## 测试

`tests/runtime/test_issue_5514_target_base_sha.py`：resolver、首次快照、失配重派、
解析失败保留/首次 unresolved、对齐清空审计、sha 等值单一实现、
`evaluate_conflict`/`evaluate_non_ff`、env、prompt、merge readiness、
合入路径账本自动取快照（集成）。
