# Issue #4458 Spec — event 重启可归因 + db_lock 后台收敛 + webhook 500 可诊断

来源：Issue #4458 正文 + Issue Agent 📋 Spec（评论 id=204080466）。

## 目标

1. grape-event 任一退出路径可归因：`boot_id + exit_reason + 最后请求 + 最后持锁`，
   且 `kernel ports bound` 启动序列追加同一 `boot_id`，启动/退出可一一配对。
2. `db_lock` 治理覆盖 `bg:*` 后台任务：持有者命名 `bg:<job>#<slot>`、持有预算
   超限 ERROR + 计数 + 栈采样（限流截断）、长任务分段持锁。
3. `/webhook/gitcode` 5xx 可诊断：`exc_type / repr / request_id / 截断堆栈`；
   5xx 时把异常写入 `grape_t_webhook_inbox.last_error`（截断）并 `attempts+1`。

## 范围

- In：A 退出埋点、B 后台锁治理与分段 purge、C 异常日志与 inbox last_error、告警/查询规则、测试。
- Out：发布债刷屏（#4365）、mgmt 重启窗 502（#4294）、db_lock 整体移除（#3688/#4366）、
  nginx 499 与调用方重试、其余超预算 bg 任务（另立跟进）。

## 关键设计决策

| 决策 | 选择 |
|------|------|
| 退出注册面 | SIGTERM/SIGINT + atexit + lifespan + 未捕获异常，reason 优先级去重 |
| 启动-退出配对键 | 启动序列行追加 `boot_id`（只追加不改格式） |
| 计数口径 | 每 `boot_id` 的 start/exit 各计一次（注册/入口/lifespan 重复触达不去重会误报） |
| 配对判定 | 启动时判定「上一个 boot 有 start、进程已消失、无配对 exit」，运行中进程不参与比较 |
| 锁超限处理 | 只告警 + 计数 + 栈采样 + 分段，不 kill |
| bg 任务改造 | 机制先行；本次实证超限链路（inbox purge / 消费 to_thread）命名 + 分段 |
| last_error 写入 | 全局 db_lock 外独立短事务 upsert（占位行保证命中），失败吞掉不改响应码 |
| request_id | 复用请求头/作用域，缺失才生成并回写响应头（含路由自返 500 的分支） |

## 验收

见 Issue #4458 验收 7 条；测试覆盖：
`tests/kernel/test_issue_4458_service_lifecycle.py`、
`tests/kernel/test_issue_4458_db_lock_bg.py`、
`tests/runtime/test_issue_4458_webhook_diagnostics.py`、
`tests/deploy/test_issue_4458_lifecycle_alerts.py`。