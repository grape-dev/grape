# Issue #7912 实施方案

1. worker 环境止血：静态 systemd unit 增加 `UnsetEnvironment=JWT_SECRET`；`grape-systemd-run.sh` worker 分支 `unset JWT_SECRET`；install-worker 生成的 unit 同样 unset，并过滤旧 runtime.env 中保留的 `JWT_SECRET`；edge worker 启动脚本 source 配置后清除 `JWT_SECRET`。
2. 验签收口：`_get_verify_secret("")` 在有效池 + 生产判据命中时默认拒绝；环境变量 `JWT_ALLOW_LEGACY_NOKID` 显式开启时允许回退 `JWT_SECRET`，输出 WARNING 并递增计数；非生产与无池沿用既有逻辑。
3. 测试：新增生产判据/池/开关组合验证、兼容开关告警计数验证、非生产兼容验证，以及部署配置防回归断言。
