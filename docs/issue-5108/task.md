# Task: Issue #5108

- [x] 新增 a2a_sha_authority 单一来源（sha 识别/重写/回显字段）
- [x] run_a2a_dispatch 派发前按最新 PR head 对齐 context 并落库双 sha
- [x] PR 查询失败保留历史 context + 权威标注（不阻断派发）
- [x] 事件详情 a2a_sha_authority 双 sha 回显（含来源/生成时点，历史兼容）
- [x] 交付 sha 固定进任务 env（GRAPE_REVIEW_HEAD_SHA），建树与 GRAPE_DELIVERY_SHA 同源
- [x] 回归用例：排队期间 head 前进 477b9aa → 93e2800
- [x] 现有测试/架构门禁回归
