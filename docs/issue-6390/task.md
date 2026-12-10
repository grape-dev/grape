# Issue #6390 任务拆解

- [x] 定位交付核验与终态判定入口（`src/domains/runtime/engine/delivery_verify.py`，两条收尾路径共用）。
- [x] 增加 A2A 进入判定，使 A2A coding 不受 skill 清单限制。
- [x] 无关联 PR 且 A2A 进入 → `zero_delivery`，不置 completed，附原因码与下一步。
- [x] 结构化错误项 / 展示文案携带下一步；Worker、direct、迟到提升、瞬时降级同入口。
- [x] 已交付与 PR 订阅维持成功/skip 路径。
- [x] 新增零交付 / 已交付 / 非 A2A 无 PR 边界用例，回归既有交付核验测试。