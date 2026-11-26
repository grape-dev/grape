# Plan：Issue #4438 实现方案

## 状态机（deploy/systemd/grape-worker-watchdog.sh）

```text
cycle():
  probe → ok
    └─ 恢复路径：fail_count=0；rounds>0 → rounds=0 + 记「recovered, protection resumed」
  probe 失败（tcp-fail / http-timeout / http-noreply / http-error:NNN）
    ├─ grace_ref = max(单元 ActiveEnterTimestamp, last_restart_ts)
    ├─ now - grace_ref < GRACE(90s)
    │    └─ 「probe failed (…) - worker starting (grace …), skip」不计数、不重启   ← 根因①修复
    ├─ rounds >= GIVEUP_ROUNDS(4)
    │    └─ 熔断开启：记 ERROR（manual attention required），不再 restart          ← 根因④修复
    ├─ fail_count += 1（达 THRESHOLD(3) 才升级）
    │    └─ restart_round:
    │         systemctl restart UNIT
    │         fail_count 立即归零                                                    ← 根因②修复
    │         last_restart_ts=now；restarts_total++；write_prom
    │         轮询 /api/ping 最长 READY_TIMEOUT(120s)                                  ← 根因③修复
    │         ├─ 就绪 → rounds=0，记「restart restored service」
    │         └─ 未就绪 → rounds+=1，记「restart did NOT restore service」
    │              ├─ rounds >= GIVEUP_ROUNDS → giveup_total++、write_prom、记 GAVE UP
    │              └─ 否则 sleep BACKOFF[rounds]（5/30/120/600 封顶）
```

## 文件与改动

| 文件 | 类型 | 要点 |
|------|------|------|
| `deploy/systemd/grape-worker-watchdog.sh` | 新增 | 上表状态机；`set -uo pipefail`；所有参数 env 可覆盖（`GRAPE_WATCHDOG_*`）；`main_loop` 以 `BASH_SOURCE` 守卫，支持测试 source 后直接驱动 `cycle()`；启动期 STATE_DIR/PROM 可写探测 fail-closed；每轮写 NRestarts/心跳指标；熔断日志节流 |
| `deploy/systemd/grape-worker-watchdog.service` | 新增 | `ExecStart=/usr/local/bin/grape-worker-watchdog.sh`；`EnvironmentFile=-/etc/grape/grape.env`（可选）；`Restart=on-failure` + `RestartSec=30`（只拉看门狗自身，不构成 worker 重启循环）；最小加固（`NoNewPrivileges`/`ProtectSystem=strict`/`ProtectHome=read-only`/`PrivateTmp`） |
| `scripts/install-grape-systemd.sh` | 修改 | 看门狗安装段移到 §5 健康核对之后：端口一致性校验（与 `grape-systemd-run.sh` 同源，不一致 `exit 1`）→ 首启 `last_restart_ts` → install `0755`/`0644` → daemon-reload → enable → restart（重跑即覆盖线上旧版） |
| `deploy/alerts.yml` | 修改 | `GrapeWorkerWatchdogGiveup`（critical，`increase(grape_watchdog_giveup_total[1h])>0`，文案「看门狗停止介入」）+ `GrapeWorkerWatchdogRestartStorm`（warning，`increase(grape_worker_unit_nrestarts_total{unit="grape@worker.service"}[1h])>2`，含自愈重启）+ `GrapeWorkerWatchdogStale`（warning，心跳 > 60s） |
| `tests/deploy/test_issue_4438_worker_watchdog.py` | 新增 | ①shellcheck（CI 缺 binary 即 fail）②静态契约（脚本关键语句/unit 加固/installer 顺序与端口护栏/告警规则）③行为级：PATH shim 假体 `systemctl`（记录调用 + 伪造 ActiveEnterTimestamp/NRestarts/restart 失败）/`curl`（队列式 code:rc）/`sleep`（记录不等待），驱动 cycle 断言状态文件与日志；含 STATE_DIR 不可写、http-error:5xx、600 封顶 |
| `docs/issue-4438/{spec,plan,task}.md` | 新增 | 需求/方案/拆解登记 |

## 测试驱动方式（行为级）

- 假体 `systemctl`：`restart` 记录到 `$CALLS`；`show … ActiveEnterTimestamp` 回放
  `$UNIT_TS`（测试写「过去 300s」的格式化时间或 `now`）。
- 假体 `curl`：从 `$CURL_Q` 队列弹 `code:rc` 行（如 `200:0` / `000:28`），空队列默认
  `000:0`；同时把每次调用记入 `$CALLS`。
- 假体 `sleep`：记录 `$*` 到 `$CALLS`，不等待（退避/轮询秒级快进）。
- driver：`source` 脚本 → 重定义 `probe()` 回放 `$PROBE_STATUS` → 循环 `cycle`，每轮把
  `last_restart_ts` 置 0 模拟时间越过宽限；断言状态文件（`fail_count`/`rounds`/`watchdog.prom`）
  与 stdout 日志（`starting (grace` / `consecutive=N/3` / `restart did NOT restore service` /
  `GAVE UP`）。

## 风险与缓解

| 风险 | 影响 | 缓解 |
|------|------|------|
| 双源不一致（线上旧版脚本仍在） | High | install 段幂等覆盖 `/usr/local/bin`；M2 sre 部署后核对 `md5sum` |
| 首装时序竞态（看门狗早于 worker 启动） | High | 安装段移到 §5 健康核对之后；首启初始化 `last_restart_ts`；健康未 4/4 时跳过启动看门狗 |
| 端口配置漂移静默熔断 | High | 安装器与 `grape-systemd-run.sh` 同源校验 worker 端口，`GRAPE_WATCHDOG_PORT` 不一致直接 `exit 1` |
| STATE_DIR 不可写导致保护静默失效 | High | 启动期可写探测 + 运行期写失败 `exit 1`（fail-closed，unit 拉起并经 journal 暴露） |
| 宽限/退避过保守，真 wedged 恢复变慢 | Med | 验收限定 SIGSTOP 单次重启 120s 内恢复；就绪轮询成功即整轮复位，退避只在持续故障时生效 |
| 熔断后服务无人介入 | Med | giveup 同时触发 critical 告警（GrapeWorkerWatchdogGiveup）+ 日志 ERROR；探活成功自动复归 |
| `restarts_total` 指标名过泛 | Low | 保留生产既有指标名（看门狗归因）；告警「总重启」口径用 NRestarts 并限定 unit 标签 |
| 节点内存压力本身未消除（#4203） | Med | 本单只修看门狗判据；内存治理由 #4203 跟进 |
