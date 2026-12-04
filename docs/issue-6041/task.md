# Task breakdown: Issue #6041

- [x] T1 核实 analysis-qa / semantic_batch_check 归属（本仓零命中 → 跨仓依赖登记）
- [x] T2 定义草案证据强弱契约（strong = 命中原文/条件；weak = 类别边界推断）
- [x] T3 实现 `src/kernel/semantic_batch_check.py`：强弱判定 + 默认状态 + review_priority
- [x] T4 新增 run 990501 同类 17 条样本回归（8 strong / 9 weak）
- [x] T5 自审查（5 轴 + 敏感信息增量扫描）
- [ ] T6（跨仓）analysis-qa `semantic_batch_check.py` 接入本契约字段与状态机
- [ ] T7 回归测试 + lint + check-arch