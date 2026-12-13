# Task: Issue #6702

- [x] 代码线索考察：knowledge.py sync 链路、读路径、public/routes 引用、测试先例
- [x] spec/plan/task 文档
- [ ] 失败测试（红）：tests/mgmt/test_6702_knowledge_dead_link.py
- [ ] 实现（绿）：哨兵标记 + 扫描排除 + 读路径过滤 + 移除内存 set
- [ ] 存量回填脚本（dry-run/可重入）
- [ ] 文档更新 knowledge-obs-design.md
- [ ] 全量测试回归
- [ ] 自审查 + 在途 PR 扫描 + 建 PR + A2A QA
