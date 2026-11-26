# Task：Issue #4438 任务拆解与完成状态

| # | 任务 | 文件 | 状态 |
|---|------|------|------|
| 1 | 看门狗脚本：宽限（grace_ref=单元启动/last_restart_ts 较新者）、starting (grace) 跳过 | `deploy/systemd/grape-worker-watchdog.sh` | ✅ |
| 2 | 看门狗脚本：restart 后 fail_count 立即归零（保留探活成功归零） | 同上 | ✅ |
| 3 | 看门狗脚本：重启后轮询 /api/ping 最长 120s 等就绪（替代 sleep 5 二启） | 同上 | ✅ |
| 4 | 看门狗脚本：指数退避 5/30/120/600 + 默认 4 轮熔断（giveup 指标 + ERROR 日志） | 同上 | ✅ |
| 5 | 看门狗脚本：textfile 指标 restarts_total / grape_watchdog_giveup_total | 同上 | ✅ |
| 6 | systemd unit（Restart=on-failure，看门狗自身异常才拉起） | `deploy/systemd/grape-worker-watchdog.service` | ✅ |
| 7 | 部署安装段（幂等覆盖 /usr/local/bin + enable + restart） | `scripts/install-grape-systemd.sh` | ✅ |
| 8 | 告警规则 giveup(critical) + restart-storm(warning, 1h>2) | `deploy/alerts.yml` | ✅ |
| 9 | shellcheck + 静态契约 + 状态机行为级测试（宽限/计数复位/退避/熔断/复归/指标） | `tests/deploy/test_issue_4438_worker_watchdog.py` | ✅ |
| 10 | 全量回归（tests/deploy + tests/scripts 相关门禁）+ `make lint` | — | ✅ |
| 11 | QA 复审 Required：看门狗安装移到 §5 健康核对后 + 首启 `last_restart_ts` 初始化 | `scripts/install-grape-systemd.sh`、`grape-worker-watchdog.sh` | ✅ |
| 12 | QA 复审 Required：安装器端口一致性护栏（与 `grape-systemd-run.sh` 同源，不一致 `exit 1`） | `scripts/install-grape-systemd.sh` | ✅ |
| 13 | QA 复审 Required：STATE_DIR 不可写 fail-closed（启动探测 + 写失败 exit 1） | `deploy/systemd/grape-worker-watchdog.sh` | ✅ |
| 14 | QA 复审 Required：导出 systemd NRestarts（含自愈重启），修正验收/告警/giveup 文案 | 脚本 + `deploy/alerts.yml` | ✅ |
| 15 | QA 复审 Suggestion：熔断日志节流、600 封顶说明与用例、看门狗心跳序列与告警、unit 加固、shellcheck CI fail、补 restart 失败/STATE_DIR/http-5xx/轮询用例 | 脚本/unit/alerts/tests/docs | ✅ |
| 16 | M2 生产节点回归（内存压测/SIGSTOP/NRestarts 1h≤2/502 1h≤10） | sre 部署阶段 | ⏳ 待 sre |

## 门禁结果

- `pytest tests/deploy/test_issue_4438_worker_watchdog.py`：31 passed, 1 skipped（shellcheck 项随二进制可用性自动生效；CI 缺 binary 时 fail）。
- `pytest tests/deploy tests/scripts -q`：211 passed；基线既有红 `test_scan_cross_domain_reads.py` 5 例与本次改动无关。
- `make lint`：rc=0；`python3 scripts/check-arch.py`：PASS（无 src/ 改动，无新增模块级环）。
- 敏感信息增量扫描（origin/arch-weekly-11-ljt...HEAD）：0 命中。

## 未做（Out of Scope）

- node_exporter textfile 采集下发与生产节点级回归（M2 sre）。
- #4203 chrome/opencode 内存治理；#3961/#3969/#4294/#4366/#4295/#4219 相关面。
