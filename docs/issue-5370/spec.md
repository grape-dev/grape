# Issue #5370 — codearts run 模式 per-task 写权限白名单从未生效（Spec 摘要）

> 权威 Spec 见 Issue #5370 评论（Issue Agent 发布，评级 ready）。本文件只记录本次
> 实现落地的规格摘要与代码落点，避免与 Issue 评论双份维护时漂移。

## 缺陷

1. 平台为每个任务预写 per-task 数据目录 `/var/cache/codearts-tasks/<task>/cli-data`
   （`global.json` 里 `edit/write/external_directory_write=allow`），并把它注入
   `env["KERNEL_DATA_DIR"]`（`src/domains/runtime/engine/agent.py::_prepare_codearts_data_dir`）。
2. 引擎实际由华为安装器生成的 wrapper 启动：`~/.codeartsdoer/installers/codearts`，
   该文件无条件 `export KERNEL_DATA_DIR="$HOME/.codeartsdoer/cli-data"`，**覆盖**平台注入值。
3. CLI 因此读宿主机 `global.json`（一律 `ask`），无 TTY（systemd/nohup）无人确认 →
   Write/Edit 全被拒；bash 走 `--auto` 不受该闸门约束。
4. 结果：`bash 一切正常、落盘全拒、任务仍记 completed、exit=0、git status 干净`——
   长期「成功但零产出」且不告警。

## 修复（方案 A）

| 层 | 落点 | 做法 |
|---|---|---|
| wrapper 改写 | `scripts/codearts_cli_data_provision.sh` | 无条件 export → 默认值语义 `KERNEL_DATA_DIR="${KERNEL_DATA_DIR:-$HOME/.codeartsdoer/cli-data}"`；幂等 + 自检 |
| 固化 | `scripts/install-worker.sh`（5.8b）、`scripts/start-worker.sh`、生成的 worker 启动脚本、`deploy/systemd/grape-worker-server.service` 的 `ExecStartPre` | 全部复用同一函数（单一实现） |
| 失效可见 | `src/domains/runtime/engine/codearts.py::probe_wrapper_kernel_data_dir` + `agent.py` | 任务启动前静态校验；命中无条件 export → `log.error` + `grape_codearts_data_dir_overridden_total` + 任务上下文标注 `codearts_data_dir_overridden` |
| 零产出判非成功 | `delivery_verify.py::detect_codearts_write_denied` + `service.complete_task` / `direct_executor` | 拒绝写证据 ∧ 无 git 改动/commit → `failed` + 原因码 `codearts_write_denied`（复用 #4440 fail-closed 结构） |
| 残留回收 | `src/domains/runtime/engine/cleanup.py::_sweep_codearts_task_dirs` | mtime TTL 3 天（`SWEEPER_CODEARTS_TASKS_TTL_DAYS`）+ 活跃任务豁免 + 探测故障 fail-closed；指标通路（worker 最小依赖无 prometheus_client、无 /metrics）：worker 快照 → 心跳落 `runtime_credentials.codearts_tasks_residual_*` → 控制面按 host 采样导出 `grape_node_codearts_tasks_residual_dirs/_bytes{host}`（告警 `GrapeCodeartsTasksResidualHigh` 用该 node 序列） |
| 告警 | `deploy/alerts.yml` | `GrapeCodeartsTasksResidualHigh`（>50 个 或 >20GiB，warning，15m） |
| 回滚 | `CODEARTS_PER_TASK_DATA=0` | 平台不注入 per-task 目录、provisioning no-op，回落宿主机 cli-data |

## Out of Scope（与 Issue Spec 一致）

- 方案 B（平台自建 shim 完全取代安装器 wrapper）。
- ACP 模式（`codearts_acp.py` 刻意不重定向 `KERNEL_DATA_DIR`）。
- `runtime env contract missing: GRAPE_WORK_BRANCH`（另单）。

## 验收对照

| Issue 验收项 | 本次覆盖 |
|---|---|
| per-task `opencode.db` 出现、宿主机不再变化 | 需灰度机实测（代码层：注入值优先已由单测固定） |
| 任务产生实际改动 | 灰度实测 |
| dispose 后目录删除、连续 20 任务无增长 | 既有 dispose + 新增 TTL 兜底（单测覆盖 TTL/豁免） |
| 重装后复跑仍通过 | 启动期自愈（install/start/ExecStartPre 三处同源）+ 单测覆盖幂等 |
| 人为回落时可观测 | 探针 error 日志 + 指标 + `codearts_data_dir_overridden` 标注（单测） |
| 零改动任务带 `codearts_write_denied` | worker/direct 双路径 + 单测 |
| `CODEARTS_PER_TASK_DATA=0` 可止损 | 开关 + 单测 |
| 单测全绿 | `tests/runtime/test_issue_5370_*.py` |
