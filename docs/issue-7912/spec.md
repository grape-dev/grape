# Issue #7912 — 四进程进程环境移除 JWT_SECRET 且无 kid 用户 token 不再无条件回退

## 目标
关闭四个进程环境（mgmt / event / worker / insight）残留 `JWT_SECRET` 与无 `kid` 用户 token 无条件回退 `JWT_SECRET` 验签两条链路，消除自签无 `kid` 普通用户 JWT 冒充风险。

## 范围
### In Scope
- 静态 systemd 单元 `grape-server` / `grape-event-server` / `grape-worker-server` / `grape-insight-server` 均增加 `UnsetEnvironment=JWT_SECRET`。
- 模板启动路径 `scripts/grape-systemd-run.sh` 在四个角色下均 `unset JWT_SECRET`。
- `scripts/install-worker.sh` / `scripts/start-worker.sh` / `scripts/start-worker.ps1`：worker 安装与启动路径不保留/不继承 `JWT_SECRET`，含安装器生成的 `$INSTALL_DIR/start-worker.sh` 在加载 `runtime.env` 后清除该变量。
- `deploy/hosted/entrypoint.sh`（`deploy/Dockerfile` ENTRYPOINT）：`worker` 角色不读取卷、不生成、不导出 `JWT_SECRET`，并在 `exec` 前清除容器环境带来的该变量；其余角色保持原行为。
- `scripts/restart-four-process.sh` 直启路径：`worker` 子进程不再继承 `.env` 的 `JWT_SECRET`（其余三个进程维持共享密钥，避免开发/单机跨进程验签断裂）；非生产且未配置 `security.json` jwt 池时 worker 侧用户 token 验签会退化为进程内随机密钥，该脚本仅适用于已配置 jwt 池或单进程模式，须在文档中写明。
- `docker/entrypoint.sh`（根 `Dockerfile` ENTRYPOINT，`docker-bake` 四个镜像）：`worker` 角色跳过 `JWT_SECRET` 必填校验，并在 `exec uvicorn` 前清除 `env_file` 带入的该变量；其余角色保持原行为。
- `deploy/docker-compose.yml` 四个服务不再通过 `environment` 注入 `JWT_SECRET`；`compose.yaml` / `compose.dev.yaml` 经 `env_file: [.env]` 注入容器的 `JWT_SECRET` 由 `docker/entrypoint.sh` 的 `worker` 分支在 `exec` 前清除（worker 进程环境不含该变量）。
- `src/kernel/auth_sdk/jwt_utils.py::_get_verify_secret`：生产判据 + 已配置 jwt 池（含池处于错误态，如 `kid_current` 拼错、secret 过短）时，对 `kid=""` 返回 `None`；仅显式开启 `JWT_ALLOW_LEGACY_NOKID` 时 WARNING 并计数回退强 `JWT_SECRET`；非生产或未配池保持原逻辑。
- 补充验签分支（含池热加载好→坏）、部署配置回归测试。

### Out of Scope
- 长期架构演进（worker 不持有用户验签长期密钥）。
- 管理员 `admin_jwt`、`credential_keys`、管理员鉴权、用户登录签发逻辑。

## 验收标准
- [x] 四进程静态单元、`grape@` 模板启动脚本与三套 compose 编排（`deploy/docker-compose.yml` 移除 `environment` 注入；`compose.yaml` / `compose.dev.yaml` 的 `env_file` 注入由 `docker/entrypoint.sh` worker 分支在 `exec` 前清除）下 worker 进程环境均不含 `JWT_SECRET`；worker 安装/启动路径、hosted 入口（`deploy/hosted/entrypoint.sh`）、根 `Dockerfile` 入口（`docker/entrypoint.sh`）与 `restart-four-process.sh` 直启的 worker 进程环境同样不含该变量（部署断言按真实进程环境采样验证）。
- [x] 生产判据 + 已配置 jwt 池（含池错误态）+ 开关关闭：原 `JWT_SECRET` 自签无 kid 普通用户 token 验签失败（接口 401），带 kid 正常 token 放行。
- [x] 兼容开关默认关闭；开启且进程环境仍显式保留强 `JWT_SECRET` 时允许回退，输出 WARNING 并递增计数（进程环境已剔除 `JWT_SECRET` 时开关不生效，需临时回补 env 方可回滚）。
- [x] 带 kid/未知 kid/短 secret/过期/损坏 token、管理员 token、登录刷新行为不变；现有测试通过。
