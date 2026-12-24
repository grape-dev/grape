# Issue #7912 实施方案

1. 环境止血：四进程静态 systemd 单元均增加 `UnsetEnvironment=JWT_SECRET`；`grape-systemd-run.sh` 在角色分支前 `unset JWT_SECRET`（覆盖 mgmt/event/worker/insight 四个角色）；`install-worker.sh` 生成的 unit 同样 unset 并过滤旧 runtime.env 中 `JWT_SECRET`，生成的 `start-worker.sh` 在 source `runtime.env` 后 `unset JWT_SECRET`；edge worker 启动脚本 source 配置后清除 `JWT_SECRET`；compose 四服务移除 `environment` 的 `JWT_SECRET` 注入；`docker/entrypoint.sh` 与 hosted 入口对 `worker` 角色跳过 `JWT_SECRET` 校验/生成/导出并在 `exec` 前清除该变量；`restart-four-process.sh` 启动 worker 前清空该变量（非生产无池环境需配 jwt 池或单进程模式）。
2. 验签收口：`_get_verify_secret("")` 在生产判据 + 已配置池（含池错误态）时默认拒绝；环境变量 `JWT_ALLOW_LEGACY_NOKID` 显式开启时允许回退 `JWT_SECRET`，输出 WARNING 并递增计数；非生产与无池沿用既有逻辑。
3. 测试：新增生产判据/池/开关组合验证、池热加载好→坏的无 kid 拒绝验证、兼容开关告警计数验证、非生产兼容验证，以及四进程部署配置防回归断言。
