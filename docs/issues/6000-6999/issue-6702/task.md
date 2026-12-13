# Task: Issue #6702

- [x] 代码线索考察：knowledge.py sync 链路、读路径、public/routes 引用、测试先例
- [x] spec/plan/task 文档
- [x] 失败测试（红）：tests/mgmt/test_6702_knowledge_dead_link.py
- [x] 实现（绿）：哨兵标记 + 扫描排除 + 读路径过滤 + 移除内存 set
- [x] 存量回填脚本（dry-run/可重入）
- [x] 文档更新 knowledge-obs-design.md
- [x] 全量测试回归（knowledge 相关 174+131 通过；mgmt 全域/api 样例失败为基线既有环境问题，stash 配对验证同结果）
- [ ] 自审查 + 在途 PR 扫描 + 建 PR + A2A QA
