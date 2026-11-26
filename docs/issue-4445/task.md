# Tasks: Issue #4445

- [x] T1 `cleanup.py` janitor 实现 + 挂接 sweeper
- [x] T2 心跳列 + 注册式迁移 + db_setup 登记
- [x] T3 janitor 计数并入 worker 心跳指标快照
- [x] T4 `tmp_usage.py` tmpfs 水位 / janitor 指标
- [x] T5 `alerts.yml` 80% / 90% 告警规则
- [x] T6 派发前 `/tmp` 水位门（engine_select + scheduler）
- [x] T7 单测：清理行为 / 水位门 / 迁移
- [x] T8 建 PR + Issue 评论 + A2A QA
- [x] T9 PR #2303 复审 R1：活跃任务归属识别（`qa-<task_id>` 形态）+ 探测失败 fail-closed + 补测
- [x] T10 PR #2303 复审 R2：dry 模式不累加累计指标、日志改 `would remove` + 补测
- [x] T11 PR #2303 复审 R3：worker 节点指标走「心跳落库 → 控制面采样」`grape_node_tmp_*`，
      告警改挂节点通路；`METRICS_ADDR` 已设但缺 `prometheus_client` 时显式 warning
- [x] T12 PR #2303 复审 Optional：前缀收敛（`base[0-9]*` 等）、env 安全解析与模式白名单、
      派发水位 ratios 一次预取复用、未持集群锁节点照跑本机 janitor
- [x] T13 PR #2303 复审（第二轮）F1：`_query_active_task_ids()` 把 `missing_schema`（worker 本地库
      无 `agent_tasks`）与真故障分开——缺表按「本机无活跃任务概念」继续按 TTL 清理，仅其它异常
      fail-closed；补「本地库无 agent_tasks」用例（走真实 reader 的 `no such table` 分支）
- [x] T14 PR #2303 复审（第二轮）Optional：opencode 会话目录与 janitor 共用同一次探测（口径统一）、
      派发 /tmp 见底独立错误码 `TMP_HEADROOM_EXHAUSTED`（带水位/阈值，不再报 ENGINE_OFFLINE）、
      节点指标采样按 `last_seen_at` 时效窗跳过失联 host、`SWEEPER_TMP_PATTERNS` env 覆盖拒收过宽模式、
      5 个文件补尾换行
- [x] T15 PR #2308 复审（第三轮）Required：失联 host 的已导出 gauge 序列必须 `remove()`（跟踪
      `_exported_node_hosts`，先摘后 set），补「新鲜导出 → 转失联/行被删 → 序列从 /metrics 消失」
      与「复活后重新导出」用例
- [x] T16 PR #2308 复审（第三轮）Optional：`TMP_HEADROOM_EXHAUSTED` 仅在全部成员被 /tmp 拦下时
      归类；混合失败沿用 `ENGINE_OFFLINE` 并在报文并列容量原因（不写 TMP 指纹）+ 补测
