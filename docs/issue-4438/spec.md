# Spec：Issue #4438 worker 看门狗启动窗口误判 wedged 的自激重启风暴

> 来源：Issue #4438 正文 + Issue Agent 发布的 Spec（评论 id=203919474）。本文件为实现侧
> 对齐版，补齐仓库事实源（端口 38083 / `grape@worker.service`）与验证口径。

## Objective

修复 `grape-worker-watchdog.sh` 在 worker 启动窗口（实测 14–16s，内存压力下更久）把
「启动中」误判为 wedged 的 4 处叠加缺陷，消除自激重启风暴（master-004 47 分钟 37 次重启、
18,267 次 502），并把看门狗脚本与 systemd unit 纳入仓库 `deploy/systemd/` 受控，使修复
可通过流水线交付与回归。

### 改动前缺陷（生产 `/usr/local/bin` 脚本，不在仓库受控）

1. 无启动宽限：`probe()` 第一步 tcp 探活，启动期必然 `tcp-fail` 计为失败；
2. `fail_count` 失败分支不归零：首轮抬到 4（>THRESHOLD=3）后每轮从 4 起跳（日志
   `consecutive=4/3` 即证据）；
3. 重启后固定短等待并立即二次 restart（`sleep 5` / `sleep 10`），打断正在初始化的进程；
4. 无指数退避/熔断：`exit 1` 被 systemd 无限拉起，`$RST_FILE` 只写指标不参与决策，全程无告警。

## Scope

### In

1. `deploy/systemd/grape-worker-watchdog.sh`（新增）：探活判据区分 `starting` / `wedged`；
   `last_restart_ts` + 单元启动时间双基准 GRACE=90s 宽限；restart 后立即把 `fail_count` 归零
   （保留探活成功归零）；重启后轮询 `/api/ping`（最长 120s）等就绪；连续重启轮次指数退避
   `5s→30s→120s→600s`；默认 4 轮仍不恢复 → 熔断：停止重启 + giveup 计数指标 + 告警，
   服务恢复（探活成功）后自动复归。
2. `deploy/systemd/grape-worker-watchdog.service`（新增）：watchdog 自身 systemd unit；
   `Restart=on-failure`（仅看门狗自身异常退出才由 systemd 拉起，worker 的重启决策全部在
   脚本内部，消除「exit 1 → systemd 拉起 → 再重启 worker」的无限循环）。
3. `scripts/install-grape-systemd.sh`（修改）：新增幂等安装段——脚本装到
   `/usr/local/bin/grape-worker-watchdog.sh`（覆盖线上不受控版本）、unit 装到
   `/etc/systemd/system/`、daemon-reload + enable + restart。
4. `deploy/alerts.yml`（修改）：新增 `GrapeWorkerWatchdogGiveup`（critical，熔断即报）与
   `GrapeWorkerWatchdogRestartStorm`（warning，1h 重启增量 > 2，与验收阈值同口径）。
5. 指标：脚本以 node_exporter textfile 格式写 `restarts_total`（沿用生产既有指标名）与
   `grape_watchdog_giveup_total` 到 `$STATE_DIR/watchdog.prom`；SRE 在 M2 部署阶段把该文件
   挂进 textfile 采集。
6. 测试：`tests/deploy/test_issue_4438_worker_watchdog.py`——shellcheck + 静态契约（脚本/
   unit/安装器/告警规则）+ 判据状态机行为级用例（PATH shim 假体 `systemctl`/`curl`/`sleep`，
   source 后直接驱动 `cycle()`）。

### Out of Scope

- #4203 的 chrome/opencode 内存治理（仅作触发因引用）。
- #3961/#3969 计划内重启窗口、#4294 mgmt SIGKILL、#4366/#4295 db_lock、#4219 跨机 claim 噪声。
- node_exporter textfile 采集配置下发（M2 sre 部署阶段执行）。
- 生产节点级回归（内存压测 / SIGSTOP，M2 sre 执行）。

## 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| grace 基准 | 固定 sleep / `last_restart_ts` | `last_restart_ts` + 单元 `ActiveEnterTimestamp` 取较新者 | 单元基准覆盖 systemd 自愈/人工 restart，本地文件覆盖 `systemctl show` 不可用场景；90s 覆盖内存压力下的启动劣化 |
| fail_count 复位 | 仅探活成功归零 / restart 后立即归零 | restart 后立即归零（保留成功归零） | 防止首轮抬过阈值后每轮从 4 起跳（根因②） |
| 就绪判定 | `sleep 5` 立即二启 / 轮询 `/api/ping` | 轮询最长 120s，2s 步进 | `sleep 5` 必然打断 14–16s 启动窗口（根因③） |
| 熔断方式 | systemd 无限拉起 / 熔断+告警 | 默认 4 轮后停止重启、写 giveup 指标并触发告警 | 本次 37 次重启全程无告警即痛点（根因④）；探活成功自动复归，无需人工 reset |
| 退避序列 | 固定间隔 / 指数 | `5s→30s→120s→600s`（`GRAPE_WATCHDOG_BACKOFF` 可调） | 失败轮次之间指数拉开，600s 为封顶 |
| 探活端口默认值 | 8083（事故节点）/ 38083（仓库事实源） | 38083，env 可覆盖 | 与 `scripts/grape-systemd-run.sh`、`install-grape-systemd.sh` 的 worker=38083 事实源一致；8083 类旧部署在 `/etc/grape/grape.env` 覆写 `GRAPE_WATCHDOG_PORT=8083` |
| 指标通道 | 脚本直连平台 API / textfile + 告警规则 | node_exporter textfile（`watchdog.prom`）+ `deploy/alerts.yml` 规则 | 脚本保持无外部依赖、可测；平台通知经告警管道（与 webhook/502 告警同通道） |

## Acceptance Criteria（编码阶段可验证子集）

- [x] `deploy/systemd/` 可查到脚本与 unit 源；`scripts/install-grape-systemd.sh` 从仓库安装。
- [x] 宽限期内探活失败只记 `starting (grace)`，不计数、不重启（行为级用例）。
- [x] 过宽限连续失败按阈值累积；发出 restart 后 `fail_count` 文件为 0（行为级用例）。
- [x] 重启后轮询 `/api/ping` 就绪；未就绪记录 `restart did NOT restore service` 并按 5/30/120/600 退避。
- [x] 默认 4 轮仍不恢复 → 停止重启、`grape_watchdog_giveup_total` 递增并触发 critical 告警；
      探活成功后状态复位、恢复保护（行为级用例）。
- [x] shellcheck（如环境可用）+ 既有测试回归通过。
- [ ] 生产节点级回归（MemAvailable<500MB 启动不重启 / SIGSTOP 120s 恢复 / restarts_total 1h≤2 /
      502 1h≤10）——M2 由 sre 在部署阶段执行。
