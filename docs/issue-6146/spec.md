# Issue #6146 Spec（实现摘要）

## 目标
修复 notice-pr 长尾巡检：①同 cron 整点重复派发；②排队未认领被误判 worker 超时；
③tool_exec 静默无中途归因；④is_secret 自定义字段未进入执行环境。

## 范围
- B：autopilot execution 库级单飞（同一 task_id 非终态执行存在则拒绝新建）；
  轮询超时拆 `queue_wait_timeout` / `tool_call_hung` / `task_runtime_timeout`；
  认领后最小运行时长 60s 内不杀。
- C：`queue_starve` 排队软 900s / 硬 1800s，硬阈值小于轮询 5400s。
- D：调度/事件注入侧写入自定义变量放行清单，ACP 白名单放行 `is_secret=true` 字段。
- A：技能侧增量取数/进度行/请求超时在 `grape-skills` 仓单独交付（本仓无 linked worktree）。

## 验收
1. 同 task_id 每小时仅 1 个新 execution；
2. 排队终态 `queue_wait_timeout`，文案含 waited_seconds / candidate_count；
3. 已认领 tool_exec 无返回归因 `tool_call_hung`；
4. 认领后 60s 内不被终止；
5. 密文字段不再因未注入 fail-closed，零写操作语义不变。
