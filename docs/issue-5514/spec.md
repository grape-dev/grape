# Spec: Issue #5514 派发（变基）卡片携带目标 base sha 快照

## 目标

派发（变基）卡片在**派发当刻**携带目标分支 tip 快照 `target_base_sha`；下游
non_ff/conflict 校验以卡片快照为基准；基线推进导致快照与实时 tip 不一致时显式
标记 `base_sha_mismatch` 并以新快照重派，避免「rebase → 失效 → 再 rebase」循环。

## 行为

1. **同刻快照**：A2A 派发时一次 `pulls get` 同时取 head 与 base，`target_base_sha`
   等于派发当刻目标分支 tip；与 context sha 对齐在同一次派发动作内完成（避免 TOCTOU）。
2. **卡片/环境透传**：快照写入事件 payload（`target_base_sha` / `target_base_ref` /
   `target_base_sha_source` / `target_base_sha_at`），并注入任务 env
   `GRAPE_TARGET_BASE_SHA` / `GRAPE_TARGET_BASE_REF`。
3. **下游判定基准**：prompt 显式声明 non_ff/conflict 以卡片快照为基准；统一实现在
   `src/kernel/sha_snapshot.py`（`non_ff_basis` / `evaluate_non_ff` / `evaluate_conflict`），
   不回落实时 tip。`evaluate_conflict` 接入 merge readiness 失配拦截，`evaluate_non_ff`
   以快照为基准判定 non_ff，`non_ff_basis` 供 env 注入取快照。
4. **失配与重派**：上一次派发快照与实时 base tip 不一致 → 写 `base_sha_mismatch`、
   `base_sha_snapshot`、`base_sha_live`、`base_sha_mismatch_at`，当前派发改用实时
   快照并以 `base_sha_redispatched=true` 标记重派；旧快照保留审计。
5. **合入拦截**：merge readiness 在派发快照与实时 base.sha 不一致时判
   `base_sha_mismatch`（not_mergeable），提示按新快照重派后再合入。合入路径
   `merge_pull` 在调用方未显式传快照时从事件账本 `a2a_event` 自动回取最近派发快照，
   拦截默认生效（非 opt-in）。
6. **可观测**：事件详情 `a2a_sha_authority` 回显快照与失配字段；结构化告警
   `base_sha_mismatch snapshot=... live=... reason=baseline_advanced`。对齐派发显式
   清空 `base_sha_mismatch`/`base_sha_redispatched`（保留 `base_sha_snapshot` 审计），
   首次解析失败写 `target_base_sha_unresolved` 显式卡片态，避免静默派发空快照。

## 验收

- [x] 派发卡片 payload 含 `target_base_sha`，等于派发当刻目标分支 tip。
- [x] 下游以卡片快照为基准（env + prompt + 纯函数），push 后复核/合入可判定失配。
- [x] 基线推进时记录 `base_sha_mismatch` 并触发（用新快照）重派；对齐派发清空标记。
- [x] 合入路径（`merge_pull`）从账本自动取快照，失配拦截默认生效。
- [x] 新增测试覆盖快照、失配/重派/对齐清空、首次 unresolved、env/prompt、
   `evaluate_conflict`/`evaluate_non_ff` 与合入路径账本取快照集成。
- [x] 现有测试回归通过。

## 范围外

- 不改变分支保护/人工审批；不重写 rebase 算法；不修改 VCS 平台自身的
  `conflict_passed` / `non_ff_passed` 字段计算。
