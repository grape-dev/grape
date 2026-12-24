# Task: Issue #7671

- [x] 失败测试：引擎缺失/无索引/有索引/探测失败、无索引新文案、旧基线归一、双入口一致。
- [x] 恢复 dev-liufei 合并丢失的 project-info 文档索引接线（测试可执行前置）。
- [x] builder 增加引擎错误码/提示常量与探测归一，净化 `engine_version` 与降级详情。
- [x] builder 各降级分支写入结构化引擎原因，未索引分支对齐 `degraded` 语义。
- [x] 读取侧两个入口共用归一 helper。
- [x] 定向回归通过：builder / degraded / kernel project_info（63 passed）。