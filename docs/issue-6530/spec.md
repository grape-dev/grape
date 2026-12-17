# Spec: Issue #6530 — QA 门禁以显式 verdict 为登记权威判据并修正门禁评论 PR 关联

## 目标

平台 QA 门禁的「结论登记」「门禁评论抬头」「issues status」「pulls merge 拦截」共用同一
权威判据：QA 事件 result 中显式的 `verdict=PASS/FAIL`。门禁评论只关联当前 Issue 唯一在途
PR；误判后可经受支持接口重登记或解除结论，解除后合入不再被旧 QA 结论阻断。

## 范围

- 结论解析：显式 `verdict=PASS/FAIL/skipped`（允许 `QA verdict=PASS` 等前置修饰）优先于
  结构化字段与文本否定词扫描。
- 登记来源：事件终态 status → 显式文本 verdict → 结构化 verdict → 文本分类 → next_step 兜底，
  并记录判定来源供审计。
- 门禁评论 PR 关联：取 QA 事件实际被审 PR；缺失时解析当前 Issue 唯一 open PR（结构化关联 +
  被审 head 佐证）；仍不唯一则标注「未关联」，不任取最近 PR。
- 重登记/解除：平台端点写入一条人工 QA 结论事件（actor/理由留痕），`clear` 解除后门禁放行。
- `pulls merge` 409 文案携带判定来源，便于对账。

## 不在范围

- QA 审查能力本身、前端 pending-review 交互改版、历史误判数据批量修数。

## 验收标准

- [x] 正文含 `verdict=PASS` 且夹杂「兼容/不支持/失败」等否定词 → 登记 pass，门禁不阻断。
- [x] `verdict=FAIL` 仍登记 fail 并阻断合并。
- [x] 多轮结论以最新事件 seq 为准，可被覆盖。
- [x] 门禁评论只关联 QA 事件实际 PR；无唯一在途 PR 时标注「未关联」。
- [x] 重登记/解除接口可用：解除后不再 409，操作有事件与审计留痕。
- [x] 现有测试全绿，新增用例覆盖以上场景。