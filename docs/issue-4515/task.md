# Issue #4515 — 任务拆解

- [x] 新增并发推导模块并接入 worker 启动/direct 线程池
- [x] 注册载荷上报 `max_concurrent`，服务端落库（本地引擎、尊重 manual）
- [x] 读取层移除无条件 20 回落
- [x] Linux/Windows 安装脚本按内存推导默认并发
- [x] 节点内存/抓取预警规则
- [x] 推导与注册落库测试、部署配置断言