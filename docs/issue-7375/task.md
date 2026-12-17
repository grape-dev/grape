# Task: Issue #7375 拆解（TDD 红/绿切片）

| 切片 | 内容 | 提交 |
|---|---|---|
| T1 | 墓碑表：DDL + insight tombstones 模块 + public 导出 + db_setup 注册 + ownership 登记 + 迁移 | test(#7375) 红 → feat(#7375) 绿 |
| T2 | 服务端 401 归因：diag 墓碑分支 + detail credential_signal + burst 归因字段 + 24h 第二层抑制 | test(#7375) 红 → feat(#7375) 绿 |
| T3 | revoke 写墓碑（mgmt settings）+ /agent-runtimes needs_reissue | test(#7375) 红 → feat(#7375) 绿 |
| T4 | worker 立即 retire（client 解析 + cloud/pull 两处 streak 前置判定） | test(#7375) 红 → feat(#7375) 绿 |
| T5 | 前端待办卡片 + zh/en 文案 | 随 T3 提交 |
| T6 | 回归：#3878/#3751 全量 + 敏感增量扫描 + PR | — |
