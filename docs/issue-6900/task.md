# Issue #6900 Task 拆解

- [ ] 1. 红测试：`tests/runtime/test_issue_6900_resume_redispatch.py`（短路/成功/失败回滚/指标/双入口一致性）。
- [ ] 2. 绿实现：issues.py resume 路由改统一派发解析 + 快照回滚 + 阶段后移 + 失败计数器。
- [ ] 3. 旧测试 seam 迁移：#4238 / #1741 两处 `urllib.request.urlopen` patch 改为 a2a_dispatch 新 seam。
- [ ] 4. 回归：ruff + 相关 pytest 子集全绿。
- [ ] 5. 自审查 + PR。
