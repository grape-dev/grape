# Issue #7912 — worker 进程环境移除 JWT_SECRET 且无 kid 用户 token 不再无条件回退

## 目标
关闭 worker 进程环境残留 `JWT_SECRET` 与无 `kid` 用户 token 无条件回退 `JWT_SECRET` 验签两条链路，消除自签无 `kid` 普通用户 JWT 冒充风险。

## 范围
### In Scope
- `deploy/systemd/grape-worker-server.service` 增加 `UnsetEnvironment=JWT_SECRET`。
- `scripts/grape-systemd-run.sh` 在 `role=worker` 分支 `unset JWT_SECRET`。
- `scripts/install-worker.sh` / `scripts/start-worker.sh` / `scripts/start-worker.ps1`：worker 安装与启动路径不保留/不继承 `JWT_SECRET`。
- `src/kernel/auth_sdk/jwt_utils.py::_get_verify_secret`：生产判据 + 有效 `jwt.secret_keys` 池 + 兼容开关关闭时，对 `kid=""` 返回 `None`；默认关闭的 `JWT_ALLOW_LEGACY_NOKID` 开启时 WARNING 并计数；非生产/无池保持原逻辑。
- 补充验签分支与部署配置回归测试。

### Out of Scope
- 长期架构演进（worker 不持有用户验签长期密钥）。
- 管理员 `admin_jwt`、`credential_keys`、管理员鉴权、用户登录签发逻辑。

## 验收标准
- [x] worker 静态单元、`grape@worker` 启动脚本与 edge worker 安装/启动路径均移除 `JWT_SECRET`。
- [x] 生产判据 + 有效 jwt 池 + 开关关闭：原 `JWT_SECRET` 自签无 kid 普通用户 token 验签失败（接口 401），带 kid 正常 token 放行。
- [x] 兼容开关默认关闭，开启时允许回退并输出 WARNING、递增计数。
- [x] 带 kid/未知 kid/短 secret/过期/损坏 token、管理员 token、登录刷新行为不变；现有测试通过。
