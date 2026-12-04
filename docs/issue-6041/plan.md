# Plan: Issue #6041

## 现状

- 平台服务端 `src/` 全仓检索 `semantic_batch_check` / `analysis-qa` 零命中；该脚本
  归属 analysis-qa 技能包（服务端 materialize 分发），同 Issue #5273 的跨仓依赖口径。
- 本仓可交付的是**草案输出契约的平台侧参考实现**：不复制技能分类规则，只消费草案已
  给出的证据（命中原文 / 类别边界推断），统一补齐强弱、默认状态与复核优先级。

## 实现

### 模块 `src/kernel/semantic_batch_check.py`

- `classify_evidence(entry) -> (strength, ref)`：
  1. 显式 `evidence_kind=boundary` 或 `boundary_reason` / `category_boundary`
     优先判 weak：与任一非空 strong 字段冲突时仍按 weak，避免杂散字段翻案；
  2. 显式 `evidence_strength` 次优先，但 strong 无原文时 fail-closed 降级 weak；
  3. `matched_exclusions` / `exclusion_condition` / `matched_keywords` /
     `core_keywords` 等命中原文 → strong；
  4. `evidence_kind=exclusion/keyword` 须同时给出 `evidence_text`（可定位原文）
     或 `evidence_verbatim=True` 才判 strong；仅有 `evidence_ref` 的引用不算原文，
     降级 weak 并标注 `evidence_ref_kind=reference`；
  5. 无证据 → weak，并给出「未提供可定位原文/条件」占位提示。
- `annotate_semantic_batch_check(draft)`：
  - 深拷贝输入，逐条补 `evidence_strength` / `evidence_ref` / `evidence_ref_kind`
    / `evidence_locatable` / `status`；
  - strong 点名 `status=wrong`，weak 点名 `status=pending_review`；
  - 顶层输出 `review_priority`（strong 在前）、`review_priority_groups`、
    `evidence_strength_summary`；重复 `sample_id` 只保留首条进入计数与优先级，保证摘要总数与优先级一致；
  - `notes` 为 dict 时补计数/待复核清单，强弱摘要写入独立键
    `evidence_strength_summary`，不覆盖上游已有 `summary`；为 str 时追加摘要。

## 跨仓依赖（analysis-qa 技能）

- `semantic_batch_check.py` 不在本仓工作树，无法直接修改其分类规则与调用点；
- 本仓交付参考实现与契约（字段名、状态机、排序口径），由 analysis-qa 技能归属仓接入；
- 接入后 run 990501 同类样本可直接复用本仓测试夹具的 17 条样本口径。

## 测试

`tests/kernel/test_issue_6041_semantic_batch_check.py`：run 990501 同类 8 strong + 9 weak
分层、weak 默认待复核、review_priority 排序、证据不足降级、notes 汇总、入参不变。