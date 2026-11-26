# Issue #4458 任务拆解

- [x] C1 `exception_handlers` 异常日志四项 + request_id 兜底
- [x] C2 `webhook_inbox.record_webhook_failure`（锁外短事务 last_error/attempts）
- [x] C3 `/webhook/gitcode` 5xx 路径落库
- [x] A1 `kernel/service_lifecycle`（boot_id / 三路退出 / 优先级去重）
- [x] A2 启动序列追加 boot_id；event lifespan + main 入口接线
- [x] A3 请求中间件记录最后请求；退出记录带最后持锁
- [x] B1 `background_owner` / `owner_kind` / `last_hold_snapshot`
- [x] B2 超预算栈采样限流 + 截断
- [x] B3 `segmented_hold` / `run_in_segments`，inbox purge 分段 + to_thread 命名
- [x] D1 `deploy/alerts.yml` 三类规则；`deploy/loki-rules.yml` 查询口径
- [x] T1 kernel/runtime/deploy 新测试
- [x] V1 `make lint` + `python3 scripts/check-arch.py` + 现有锁/收件箱测试全绿

## PR #2328 审查返工（Required 三项 + 回归测试修复）

- [x] R1（A 组）`record_start`/`emit_exit` 按 `boot_id` 只计一次；`install_metrics`
      新建 Counter 时按累计值重放一次 → 一个 boot start:exit = 1:1，日志也只落一条
- [x] R2（A 组）配对告警换 boot 维度：启动时判定「上一个 boot 有 start 无 exit」，
      计 `grape_service_lifecycle_unpaired_boots_total{service}` + 落
      `service_lifecycle: unpaired_previous_boot`；运行中的进程不再参与比较；
      loki 规则同步改正向信号（不再比较启动行/退出行数量）
- [x] R3（C 组）`record_webhook_failure` 改 upsert（占位行 `orphan_5xx` + 冲突更新
      attempts+1/last_error）；`enqueue_webhook` 遇占位行升级为 pending（不吞上游重投）；
      enqueue 失败 / 仓删失败两条 500 显式落四项 ERROR（复用 `log_api_error`）并带
      `X-Request-ID`；占位行按 dead 同口径（7 天）归档，避免无界增长
- [x] R4（测试）补「运行中不误报」「仅 start 无 exit 不计数」「enqueue/仓删失败 500
      落库 + 四项 ERROR」「上游重投升级占位行」用例；修复 B 组分段 purge 导致的
      `tests/runtime/test_webhook_inbox_lifecycle.py::test_purge_only_touches_consumed_and_dead`
      回归（改真实 sqlite 断言清扫口径）
## PR #2336 QA 复审（第三轮 Required + Optional）

- [x] R5（A 组，Required）容器 PID 1 配对告警修复：状态 key 改为
      `service@instance@pid`（`GRAPE_INSTANCE_ID` > `HOSTNAME`/`gethostname`）；
      同 key 但 `boot_id` 不同 → 上一 boot 已结束，不再用 `os.kill(pid==self)`
      判存活；跨实例（跨 pid 命名空间）不用 `os.kill`，只按 staleness 有界回收且
      不越权计数。验收：预置 `{pid: os.getpid(), boot_id: "prev", clean_exit: false}`
      → `unpaired_boot_count==1`；kill -9 重启出现 `unpaired_previous_boot`。
- [x] O1（测试，Optional）标记 read-modify-write 用 `fcntl.flock` 跨进程串行化；
      写失败首条提 warning（能力停用可见），后续降 debug。
- [x] O2（测试，Optional）存活条目不再按 7 天 aging 淘汰（长跑进程不丢标记）。
- [x] O3（CI，Optional）`.github/workflows/lint.yml` 新增 #4458 五个用例文件 step，
      PR 声明的用例计数可在 CI 复算。
- [x] O4（MySQL，Optional）`tests/runtime/test_issue_3580_inbox_mysql.py` 补
      `record_webhook_failure` upsert/attempts+1/占位行升级用例，覆盖 MySQL 方言路径。
