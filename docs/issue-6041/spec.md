# Spec: Issue #6041 — analysis-qa semantic_batch_check 证据强弱分层与复核优先级

> 来源：user feedback #24604（run 990501 classify）| 交付基线：weekly-mys

## Objective

让 analysis-qa 的 semantic_batch_check 草案在点名「分类错误」时区分证据强弱，降低
QA 逐条原文重判的成本与过判噪声。

- run 990501 实测：草案点名 17 条 wrong，QA 原文复核后维持 8 条、撤回 9 条；
- 撤回项集中在「纯权益抱怨/审美诉求/纯对比」等类别边界判定；
- 成功标准：weak 点名默认「待复核」而非直接判 wrong，QA 可按优先级组织复核。

## Scope

### In Scope

- semantic_batch_check 草案 per_sample/notes 增加 `evidence_strength`（strong/weak）、
  `evidence_ref`（可定位原文/条件）；
- strong = 命中排除条件或核心关键词原文；weak = 类别边界推断；
- weak 点名默认状态为「待复核」（`pending_review`），不直接判 wrong；
- 输出 `review_priority`：strong 优先逐条核验、weak 批量抽检。

### Out of Scope

- 不改变分类体系本身与 wrong 的判定规则；不改 QA 门禁/交办链路；不做前端展示；
- 不复刻 analysis-qa 技能内的分类规则（该脚本归属见 plan.md 跨仓依赖）。

## Acceptance Criteria

- [x] 每条点名均带 `evidence_strength`（strong/weak）与可定位的原文/条件依据，
  并以 `evidence_ref_kind` / `evidence_locatable` 标注依据来源（原文/边界条件/引用/理由/占位）；
- [x] weak 点名默认状态为 `pending_review`，而非直接判 wrong；显式 boundary 与
  strong 字段冲突时按 weak 处理，避免杂散字段把边界样本翻成 wrong；
- [x] 输出 `review_priority`，strong 在前，weak 进入批量抽检；重复 `sample_id` 去重；
- [x] 以 run 990501 同类 17 条样本作为契约回归（8 strong + 9 weak boundary），
  真实 run 回放待 analysis-qa 跨仓接入；
- [x] strong 缺少可机械核验原文时 fail-closed 降级 weak（仅 `evidence_ref` 引用不算原文），
  避免把推断当机械可核验证据。

## Risks & Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| 强弱判定口径漂移 | Med | strong 必须有可定位原文/条件，缺失即降级 weak |
| weak 批量抽检漏判 | Low | 保留 `pending_review`，可按需扩大抽检 |
| 外部技能未接入 | Med | 本仓提供参考实现与契约，跨仓接入在 plan.md 登记 |