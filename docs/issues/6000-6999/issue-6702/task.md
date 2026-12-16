# Task: Issue #6702

- [x] 代码线索考察：knowledge.py sync 链路、读路径、public/routes 引用、测试先例
- [x] spec/plan/task 文档
- [x] 失败测试（红）：tests/mgmt/test_6702_knowledge_dead_link.py
- [x] 实现（绿）：哨兵标记 + 扫描排除 + 读路径过滤 + 移除内存 set
- [x] 存量回填脚本（dry-run/可重入）
- [x] 文档更新 knowledge-obs-design.md
- [x] 全量测试回归（knowledge 相关 174+131 通过；mgmt 全域/api 样例失败为基线既有环境问题，stash 配对验证同结果）
- [x] 复审修复：未物化仓库不置哨兵、扫描游标先推进、OBS 删除清单排除哨兵、路径解析与回填脚本共用、SQL 参数化
- [x] 复审回归用例：物化文件字典 obs_key 归空不生成 OBS URL、未物化仓库不置哨兵
- [ ] 自审查 + 在途 PR 扫描 + 建 PR + A2A QA
