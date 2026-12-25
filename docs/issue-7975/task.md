# Tasks: Issue #7975

- [ ] Task: 补充迁移路径测试（reader("insight") 读、db_pair("insight") 写与清理方言）
  - Verify: 新增/调整测试在实现前失败
- [ ] Task: dashboard.py 迁移 obs_llm_usage 读并释放锁块
  - Files: src/domains/insight/routes/dashboard.py
- [ ] Task: latency.py 迁移读写与 to_thread 下沉
  - Files: src/domains/insight/routes/latency.py
- [ ] Task: 重生成并校验两份基线
  - Verify: scan_pgconn --check、check_async_blocking 均通过