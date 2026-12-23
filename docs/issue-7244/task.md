# Issue #7244 任务拆解

- [x] H1/H2/H3 断点取证（静态事实 + 92B 信封字节比对），结论落 `spec.md`。
- [x] 非托管仓失败语义：`with-pipeline` 路由依赖 → `403 unhosted`。
- [x] `_resolve_repo_key` 静默回落补结构化 warning。
- [x] 5xx 记录恰一条：request-log 中间件装配幂等，消除重复 access-log。
- [x] 启动期装配自检：启动日志声明 + `/healthz` 布尔位。
- [x] 回归测试：非托管 403、托管 200/total、session 通道兼容、5xx 恰一条、
  装配幂等、自检位与启动日志。