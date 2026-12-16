# Task: Issue #7001

- [x] 合并 origin/feat/issue-6702（PR #3677）进 feat/issue-7001，复用 #6702 实现
- [x] 补 pass 末汇总 `dead_link` 计数（knowledge.py）
- [x] 新增回归 test_7001：500 条全死链单 pass 退出 + 第二 pass 无重放
- [x] 既有 knowledge suites + #6702 用例全绿（基线既有失败与本次无关）
- [ ] sre 执行清洗：dry-run 留档清单 → --apply → 24h 观测无新增孤儿行
