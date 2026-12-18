# Autopilot 授权面收口：repo_key 必填与已知接受风险

> Issue #7395（2026-12-17）| 目标分支 `dev`

## 用户拍板口径（原文）

> 绑仓即可建 + 一次永久（2026-12-17）

- **绑仓即可建**：建单要求 `repo_key`，鉴权沿用仓库可见校验（`check_repo_access`）——登录且对该仓库有读权限即可建单，不设管理员/托管人门槛。
- **一次永久**：不引入 `expires_at`、续期确认、审批流；任务长期有效是明确决策。

## 收口内容

- `POST /api/autopilot/tasks`：`repo_key` 必填；空串/纯空白返回 `400 + REPO_KEY_REQUIRED`，缺省/`null` 返回 `422 + REPO_KEY_REQUIRED`。
- `PUT /api/autopilot/tasks/{id}`：禁止把任务 `repo_key` 清空，空值返回 `400 + REPO_KEY_REQUIRED`。
- 任务/执行访问（`get`/`update`/`delete`/`trigger`/订阅/执行查询）：存量任务 `repo_key` 为空时返回 `409 + TASK_REPO_KEY_MISSING` 并记 warning，不再静默放行。
- 存量空 `repo_key` 任务：不迁移、不停用，继续按现状派发；清单由 `scripts/audit_autopilot_repo_key.py` 只读盘点。

## 已知接受风险

| 编号 | 风险 | 处置 |
|------|------|------|
| C3 | 派发前无人工确认，任务按 cron 自动发起执行 | 已知接受（用户拍板），不新增审批流 |
| C4 | 任务无时效约束，创建后长期有效 | 已知接受（用户拍板），不新增 `expires_at` |

后续 QA/架构复审不得以「缺少时效字段」「缺少派发确认」「缺少审批状态机」判为缺陷；如需调整须由用户重新拍板。

## C5：能力面收口（worker 与平台凭据同盘）灰度口径

> Issue #7417（2026-12-18）| 目标分支 `dev` | 缺口 C5/C10（基线 1f8617b226）

`deploy/docker-compose.yml` 曾让四个应用容器都以读写方式挂载平台 configs 目录（`../configs:/app/configs`），agent 执行环境与平台自身凭据（`oauth-providers.json`、`email.json`、`platforms/*.json`、`credential-filter.json`）同盘——worker 侧一次 `cat` 即可读到平台凭据。按 RCA P2 方案 1 分两阶段收口。

### 第一阶段（本单，`:ro` 灰度）

- **挂载**：三套编排（`deploy/docker-compose.yml`、`compose.yaml`、`compose.dev.yaml`）的 worker 服务 configs 挂载统一改为只读（`../configs:/app/configs:ro` / `grape-configs:/app/configs:ro` / `grape-dev-configs:/app/configs:ro`）；各编排的 server/event/insight 维持读写，行为不变。
- **entrypoint 分流**：`deploy/hosted/entrypoint.sh` 以 `GRAPE_PROCESS_ROLE` 为唯一角色信号；worker 跳过写 `/app/configs` 的全部引导（`mkdir`、`server-config.json`、模板同步、`GRAPE_CONFIG_RAW_BASE` 种子下载）；非法值显式报错退出，不以 try/except 或 `|| true` 静默。`docker/entrypoint.sh` 把 `/app/configs` 可写校验收口到 `mgmt` 角色，worker 等其它角色不再因只读挂载触发 `exit 5`。
- **迁移要求（单容器托管）**：`deploy/Dockerfile` 的单容器 CMD 是 `src.api.main:app`（全路由），镜像以 `ENV GRAPE_PROCESS_ROLE=single` 给出默认角色；角色缺失时 entrypoint 也按 `single` 处理，Railway 等只注入 `RAILWAY_PUBLIC_DOMAIN`/`SERVER_BASE_URL` 的部署升级后可直接启动。`single` 只决定托管引导写 configs（同 server 侧），不改 main:app 的域/DDL/契约归属：kernel 域判定判不出域（与未设角色一致），`openapi_merge` 仍按 legacy 合并四进程契约。四服务 compose 的每个 service 仍显式声明 server|event|worker|insight，不依赖该默认值。
- **观察期目标**：确认 worker 运行时对 configs 只读，无写入依赖；`server-config.json` 与种子文件在 worker 侧缺省即可用（服务器侧生成、镜像内置）。

### 第二阶段（待观察期后另单，不在本单范围）

- 完全摘除 worker 的 configs 挂载，改为镜像内只读烘焙或由 API 下发，使 worker 容器内不再存在平台凭据文件。
- **前置遗留**：`.dockerignore` 第 38–42 行仍把 `configs/oauth-providers.json` 与 `configs/platforms/{gitcode,gitee,github,gitlab}.json` 作为白名单打入镜像，因此「worker 与凭据同盘」在**镜像层**尚未消失；第一阶段只收口挂载面，镜像内只读烘焙 / API 下发归本阶段。
- **遗留**：`.dockerignore` 第 38–42 行仍把 `configs/oauth-providers.json` 与 `configs/platforms/{gitcode,gitee,github,gitlab}.json` 作为白名单打入镜像，因此「worker 与凭据同盘」在**镜像层**尚未消失；第一阶段只收口挂载面与 entrypoint 角色门禁，镜像内只读烘焙 / API 下发归本阶段。
- 独立 uid 与 `_build_acp_envs` / token 注入不在 C5 阶段一、二范围（4b 与第三阶段另单）。
