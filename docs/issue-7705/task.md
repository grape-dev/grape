# Tasks: Issue #7705

- [x] 新增 engine_session 登记模块与 task_engine_sessions 表 DDL
- [x] 执行入口登记会话（worker / direct），失败拒绝启动
- [x] 任务终态关闭对应代次活跃会话
- [x] redispatch 入口增加上一轮会话终态前置判定（409）
- [x] workspace lease 增加 session 维度、冲突拒覆盖、持有者释放、in-flight 识别
- [x] branch lease holder 增加 session 维度与释放归属
- [x] 补并发/重派/租约隔离回归测试
- [x] 本地测试与门禁电池验证