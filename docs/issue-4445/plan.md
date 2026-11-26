# Plan: Issue #4445

## 改动清单

| 模块 | 改动 |
|---|---|
| `src/domains/runtime/engine/cleanup.py` | 新增 `_sweep_tmp_task_residuals()` / `tmp_janitor_metrics_snapshot()`，挂进 `_sweep_tmp_residuals()`（sweep_once 既有链路）；活跃任务归属识别 `_tmp_janitor_owned_by_active()`；`_sweep_local_tmp_once()` 供未持集群锁的节点跑本机清理 |
| `src/domains/runtime/engine/state_db_maintenance.py` | `worker_metrics_snapshot()` 合并 janitor 累计量 |
| `src/domains/runtime/routes/runtime.py` | `HeartbeatBody` 增 2 列并写入 UPDATE |
| `src/domains/runtime/migrations/tmp_janitor_metrics_columns.py` | 新增注册式迁移（safe + post_check） |
| `src/api/db_setup.py` | 注册迁移 `202611260003`（原 `202611250014` 与基线 #4366 的 event_agent_logs 迁移撞号改号；撞号会被版本表判「已执行」永久跳过 DDL） |
| `src/domains/insight/observability/tmp_usage.py` | 新增 tmpfs 水位 + janitor 指标 install/collect；**节点侧** `grape_node_tmp_*` 由心跳落库行采样 |
| `src/domains/runtime/public/__init__.py` | 登记 `runtime_credentials_tmp_rows`（insight 采样用 owner 读口） |
| `src/domains/insight/observability/__init__.py` | 注册 install + on_metrics_scrape 采样；`METRICS_ADDR` 已设但缺 `prometheus_client` 时显式 warning |
| `deploy/alerts.yml` | 节点心跳通路 `grape_node_tmp_used_ratio` + 控制面本机通路 `grape_tmpfs_used_ratio` 各 2 条（>80% warning / >90% critical） |
| `src/domains/runtime/engine/engine_select.py` | `_filter_by_tmp_headroom()`，接入档位选择与健康兜底；水位按候选凭据一次预取复用 |

## 安全边界

- 前缀白名单（收敛后）：默认 `qa[0-9]*,qa-*,pr[0-9]*,pr-*,verify[0-9]*,verify-*,base[0-9]*,rev[0-9]*,head[0-9]*,deploy-ws,venv[0-9]*,venv-*,pkg-*,wt-*`，
  `SWEEPER_TMP_PATTERNS` 可覆盖；`baseline*`/`review*`/`headless*` 等第三方目录不再命中。
- TTL 默认 7200s（`SWEEPER_TMP_TTL_SECONDS`）；`SWEEPER_TMP_JANITOR=off|dry|on`，未知拼写落 `dry`；
  env 误配（空串/非数字）回落默认值并留 warning，不在导入期崩溃。
- 符号链接不跟随、不删除；活跃任务目录（`qa-<task_id>`、`pr<task_id>-head` 等归属形态）、
  当前 `TASK_TMPDIR`/会话暂存根豁免。
- **活跃任务探测两类失败分开**：本地库缺 `agent_tasks`（worker 默认形态，打包方随包浇库、
  agent 从不迁移主库）按 `src/kernel/db_errors.py` 既有语义视为「本机无活跃任务概念」，继续按
  TTL 清理（同 #2225 `_sweep_opencode_tmpdirs` 口径）；仅其它异常（连接/权限/锁）本轮整体跳过
  （fail-closed）。缺表路径记 debug 而非每轮 WARNING。
- `SWEEPER_TMP_PATTERNS` env 覆盖过下限校验：以通配符起头/字面前缀 <2 的过宽模式（`*`、`?*`、
  `[0-9]*`、`a*`）拒收并回落默认白名单。
- opencode 会话目录清理与 janitor 共用同一次活跃任务探测：真故障时两条路径同轮都跳过。
- `dry` 只统计不删除，且不累加 `tmp_janitor_*_total`（避免看板/告警假阳性）。
- 水位门 fail-open：查询异常/缺列不挡派发；本机直连（credential_id=0）不参与。
- 派发侧错误码分叉：目标节点都健康、只是 /tmp ≥ 阈值 → `TMP_HEADROOM_EXHAUSTED`（文案带当前
  水位与阈值，`_TMP_HEADROOM_LOG_FINGERPRINT` 供存量库缺列时回推），不再折成 `ENGINE_OFFLINE`；
  真离线/悬空绑定语义不变。

## 指标通路（为什么需要两条）

远端 worker 最小依赖不含 `prometheus_client`（Issue #2923），`src.domains.runtime.engine.agent`
进程也**没有** `/metrics` 端点——只靠 worker 侧 gauge，节点 /tmp 告警永远不会触发。

1. **节点通路（主）**：worker 心跳把 `tmp_percent` 与 janitor 累计量写入 `runtime_credentials`
   （迁移 202611260003）→ 控制面 `/metrics` scrape 时按 host 采样为
   `grape_node_tmp_used_ratio{host}` / `grape_node_tmp_janitor_removed_items_total{host}` /
   `grape_node_tmp_janitor_removed_bytes_total{host}`（同 Issue #3773 的 `grape_acp_state_db_*`）。
2. **控制面本机通路**：`grape_tmpfs_used_ratio{mount}` / `grape_tmp_janitor_*`，仅在装了
   `prometheus_client` 且配置了 `METRICS_ADDR` 的进程上导出。

节点侧采样按 `last_seen_at` 时效窗（`GRAPE_NODE_TMP_STALE_SECONDS`，默认 3600s）跳过失联 host：
否则失联 worker 的最后读数会把 `GrapeWorkerTmpUsageCritical`（`for: 5m`）永久钉住。**跳过之外还要
摘序列**：`prometheus_client` 的 labeled child 一旦导出就常驻进程，只 `continue` 会让 92% 的读数继续
被抓取。故模块级 `_exported_node_hosts` 记录上轮导出过的 host，本轮消失（转失联 / 行被删）的 host
对 3 条 node gauge 调 `remove(host)`（先摘后 set，避免误伤本轮复活的 host；no-op 桩无 `remove` 时静默）。

派发侧分类：只有**全部绑定成员**都被 /tmp 拦下才记 `TMP_HEADROOM_EXHAUSTED`；「部分真离线 + 部分
/tmp 见底」的混合失败沿用 `ENGINE_OFFLINE`（保住指纹与存量库回推口径），报文并列报出被容量拦下的
成员数与最差水位，值守可区分「谁挂了 / 谁满了」。

上线验收：在控制面 `/metrics` 抓 `grape_node_tmp_used_ratio` 有值（覆盖所有在线 worker）；
在缺 `agent_tasks` 的 worker 节点日志上确认出现 `tmp janitor: removed N items, freed X bytes`,
且控制面 `grape_node_tmp_janitor_removed_items_total{host}` 在该 host 上有非 0 增长；
在任一配置了 `METRICS_ADDR` 的进程抓 `/metrics` 能看到 `grape_tmpfs_used_ratio{mount="/tmp"}`。
若日志出现 `METRICS_ADDR=... set but prometheus_client is unavailable`，说明该进程只装了 no-op 桩，
`/metrics` 为空 body —— 装 `prometheus_client` 或清空 `METRICS_ADDR`。

## 测试

- `tests/runtime/test_issue_4445_tmp_janitor.py`（活跃归属/`qa-<id>` 豁免、fail-closed、dry 不累加指标、env 容错、per-host 清理）
- `tests/runtime/test_issue_4445_tmp_headroom.py`
- `tests/api/test_issue_4445_tmp_metrics_columns.py`
- `tests/insight/test_issue_4445_tmp_node_metrics.py`（心跳落库 → 控制面序列）
- `tests/deploy/test_issue_4445_tmp_alerts.py`（两条通路的告警规则）

## 待决策（数值证据，B2 五源闸门 · PR #2245 复审）

| 数值 | 位置 | 缺哪种测量 | 现状 |
|---|---|---|---|
| `SWEEPER_TMP_MAX_ITEMS = 2000` | `src/domains/runtime/engine/cleanup.py` | 单节点 /tmp 残留条目数、单轮耗时 | 2000 条 ≈100s/轮（15min 周期内）；env `SWEEPER_TMP_MAX_ITEMS` 可调；未实测 |
| `SWEEPER_TMP_TTL_SECONDS = 7200` | 同上 | 运行中任务最长静默时长 | 有设计记录、无实测；空活跃集时 TTL 降级到 6h（OPS-1） |
