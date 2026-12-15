# Issue #6882 — 任务拆解

| # | 任务 | 状态 |
|---|------|------|
| 1 | docs/issue-6882 spec/plan/task | done |
| 2 | 红：tests/scripts/test_pr_incremental_gate.py 映射/回落/归因守卫用例 | done |
| 3 | 绿：src/domains/runtime/engine/incremental_gate.py + scripts/pr_incremental_gate.py + Makefile `test-incremental` | done |
| 4 | 验证：pytest tests/scripts/test_pr_incremental_gate.py + make lint | done |
| 5 | 建 PR + 评论 + A2A QA | done |
| 6 | 复审修复：test-js 覆盖 tests/api/js、等价性机械派生对照、已完成/未执行清单、自执行映射、单一来源与 subset 语义 | done |

D6 硬约束落实：

1. 守卫集始终全量执行（always 集与 make lint 原样调用）→ `plan_gate` 测试断言。
2. 无映射回落标注「未覆盖域，存在漏检可能」→ `plan_gate` / `render_conclusion` 测试断言。
3. PR 人工核对全部入口后合入（PR 描述声明禁止自动合并；QA 等价性验证由 QA 阶段留存）；
   等价性以 Makefile 真实入口派生断言留证（lint 守卫用例、DOMAINS、test-js glob）。
