# 根因核对：2026-11-26T16:17:07Z engine-status 批量 ImportError（Issue #4506）

## 1. 结论

一次 `/api/scenes/{id}/engine-status` 请求在 **A 进程（主控 master）** 内对场景绑定引擎读取健康分时，
`src/domains/runtime/engine/health_scorer.py` 在**部署目录内瞬时不可达**，导致该请求的延迟 import 全部失败；
健康分读取失败被旧实现压成 `warning` 日志 + 聚合判空，响应里没有降级标记。

即：**部署包完整性（半部署/覆盖窗口）问题**，而非仓库代码缺失；仓库内该模块与
`tests/runtime/test_health_scorer.py` 均在 `weekly-13-zj` 上存在且通过。

## 2. 已核对证据（obs，可复现命令）

```bash
grape obs logs --q health_scorer --limit 100 --json-out
grape obs logs --q "No module named" --since 2026-11-26T16:00:00Z --until 2026-11-26T16:30:00Z --json-out
```

| 事实 | 值 |
|---|---|
| 日志条数 | 24 条（全部为同一 trace `5f5b7b898429d714cf880efab9ed75ab`） |
| 时间窗口 | `2026-11-26T16:17:07.511136Z` – `2026-11-26T16:17:07.638105Z`（127 ms） |
| 进程 | `source=master`、`component=devops-bot`（A 进程，engine-status 路由所在进程） |
| 涉及 runtime | **12 个**（17591/17596/17604/17612/17616/17649/17687/17692/17725/17788/17814/17816），每个出现两次 → 24 条 = 1 次请求 × 12 台 × 2 条绑定 |
| 缺失模块 | 仅 `src.domains.runtime.engine.health_scorer`（同窗口按 `No module named` 检索无第二模块） |
| 复发情况 | `q=health_scorer` 全窗口检索仅这 24 条，后续无新增（与原报「秒级自愈」一致） |

结论要点：同一秒、单一模块、单一进程、单一请求 → 与「整个 src 树/解释器环境坏掉」不符，符合
**部署目录文件覆盖/解包过程中的瞬时缺件窗口**；Python 不缓存失败的 import，文件回到位后立刻恢复。

备注：Issue 标题「24 台 runtime」实为 24 条日志；去重后为 12 台引擎，粒度差异写入本记录。

## 3. 部署单元对齐核对

| 项 | 事实 | 影响 |
|---|---|---|
| 四进程部署目录 | `deploy/systemd/grape-server.service`、`grape-event-server.service`、`grape-worker-server.service`、`grape-insight-server.service` 全部 `WorkingDirectory=/opt/grape`，`ExecStart=/opt/grape/.venv/bin/...` | 四进程共用**一个**部署目录：缺件会同时影响多进程，因此预检只需在该目录跑一次即可覆盖 A/B/C/insight | <!-- secrets-check: allow (部署单元清单引用通用 /opt/grape 前缀，开源仓通用路径，非内部主机信息) -->
| engine-status 归属 | 路由 `GET /api/scenes/{id}/engine-status` 在 mgmt（A 进程，systemd `GRAPE_PROCESS_ROLE=server`） | 报错 source=master 与路由归属一致，**不存在「读健康分的 D 进程」与部署单元错配**：A 进程自身延迟 import health_scorer |
| 健康分计算链路 | `scenes.py` → `runtime.public.get_health_score` → `engine.health_scorer.get_health_score` | 该链路在 A 进程内完成（只读缓存表 `runtime_health_scores`），未跨进程调用 D/worker 单元 |
| 角色别名 | systemd 用 `server/event/worker`，代码域用 `mgmt/runtime/insight`（`src/kernel/db_registry.py::ROLE_DOMAIN`） | 预检探活清单按别名归一，避免「按 server 传给预检却查不到 mgmt 清单」的漏探 |

## 4. 缺口（未闭环部分）

- **发布/重启记录不可得**：本环境为 git worker（`ecs-grape-github-39ad`），无部署机 systemd journal /
  解包日志；obs 仅存 WARNING/ERROR，无 INFO 级启动行。仓库侧亦无 `2026-11-27T00:17:07+08:00`
  （= 16:17:07Z）的提交（最近为 `00:28:08+08` #4237、`00:37:24+08` #4435），无法据此确认解包/重启时刻。
- 因此「缺件窗口的触发动作」（是 `tar` 解包覆盖、还是 rsync 增量同步）**未确认**，需 sre/运维补充：
  `journalctl -u grape-server --since "2026-11-27 00:10" --until "2026-11-27 00:25"` 与部署机解包日志。
- 已闭环部分：现象、窗口、影响面、代码侧归属、仓库代码完整性；缺口不影响本次修复的有效性
  （预检 import 探活对「缺件窗口」本身 fail-closed，engine-status 对失败显式降级）。

## 5. 对应修复

| 层 | 改动 | 防线 |
|---|---|---|
| 上线前 | `scripts/deploy_preflight.py::check_critical_imports` + `deploy_mysql_gate.py::phase_import_probe` | 部署目录内真 import `health_scorer` / `runtime.public`，缺文件/缺符号即 exit 1，切流前拦下 |
| 上线后 | `scenes.py::_engine_health_entry/_scene_engine_status` | `health_degraded`/`health_error` + `degraded_nodes`/`health_unavailable`，日志 error 级带 runtime id，obs `q=health_scorer` 可检索 |
