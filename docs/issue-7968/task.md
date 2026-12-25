# Issue #7968 — 任务拆解

- [ ] 新增回归测试：纯 SQLite 无 pymysql 导入、缺失 pymysql 的 MySQL 提示、依赖清单与 Makefile 一致性（先红）
- [x] `pyproject.toml` 核心/`[otel]` 对齐 requirements，worker 清单核对一致
- [x] `requirements-local.txt` 注释与内容对齐
- [ ] `Makefile` `install-all` 帮助/.PHONY/行为一致
- [ ] `mysql_compat.py` 与 `featured_order.py` pymysql 惰性导入与缺包提示
- [ ] 自审查 + 开源前置增量检查 + 构建/回滚验证说明
- [ ] 创建 PR、Issue 评论告知、A2A QA 审查、tasks complete