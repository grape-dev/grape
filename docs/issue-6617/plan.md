# Plan: Issue #6617

## 设计

1. `event_store.normalize_task_event_seq(repo_key, seq)`：复用
   `is_live_event_seq`，返回 `(存储值, 原值, 原因)`。live 原样返回；非 live 返回
   `(0, 原整数, "non_live_event_seq")`；空值/0/非法形态保持既有语义。
2. `service.enqueue_task` 与 `event_pipeline` 的 direct / 失败快照写入口：目标引擎为
   平台托管沙箱（`agent_runtimes.runtime_type` 属 cloud/sandbox 等）且非 autopilot
   任务时调用归一；落库写 `event_seq`、`sandbox_local_seq`、`seq_domain_mismatch`。
   运行时探测失败不阻断建任务。
3. `routes.events.get_event_detail`：新增可选 query `task_id`。seq 查不到时按
   `agent_tasks.id` 取其 `event_seq` 再查 events；命中返回事件并带
   `task_id_fallback.status=resolved`；未命中在 404 detail 中带结构化 `task_id_fallback`。
4. 迁移 `202612110001` 为存量库补 `sandbox_local_seq` / `seq_domain_mismatch`，
   新库由 schema DDL 直接建出；写入侧按列探测兼容未迁移库。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 非 live 处理 | 置 0 + 另存原值 | 保留审计原值，不阻断任务 |
| 校验范围 | 沙箱托管运行时 | 缺陷限定在沙箱执行路径，不改变普通任务既有 seq 语义 |
| autopilot | 显式豁免 | 合成 seq 属合法命名空间，不在 events 表 |
| 404 回退 | 可选 task_id | 闭合审计链；无 task_id 时行为不变 |