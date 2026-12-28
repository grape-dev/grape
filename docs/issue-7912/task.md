# Issue #7912 任务拆解

- [x] 仅 worker 路径移除 `JWT_SECRET`（静态 unit `grape-worker-server.service` / `grape-systemd-run.sh` worker 角色 / worker 安装与 edge 启动路径），`mgmt` / `event` / `insight` 静态 unit 与模板角色保留 `JWT_SECRET`；compose 四服务不再注入。
- [x] `_get_verify_secret` 无 kid 回退收口（含池错误态 fail-closed）与 `JWT_ALLOW_LEGACY_NOKID` 兼容开关。
- [x] 单测（含池热加载坏配置）与部署配置断言覆盖各分支。
- [x] hosted 遗留路径补齐：hosted 入口 worker 分支、根 Dockerfile 入口 worker 分支、install-worker 生成启动器、restart-four-process worker 直启路径；测试采样真实进程环境。
- [x] 相关测试回归与自审查。
