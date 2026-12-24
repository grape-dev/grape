# Plan: Issue #6492

## 切片 1：查询侧（红→绿）

**测试先行（红）**：tests/insight/test_obs_logs.py 新增三分支：
- 有键命中：ingest 显式 task_id/runtime_id 行 → query(task_id=...) 返回该行，coverage.task_id.filled ≥ 1。
- 无键未打标：范围内全部行 task_id 空 → query(task_id=t_xxx) 返回 total=0 + `untagged` 标识（范围内无已打标行）。
- coverage 计算：混合行 → filled/total/ratio 数值正确，且不带 task_id 的全量查询同样带 coverage。

**实现（绿）**：`logs.py query()`：
- 计算 field_coverage：同一 where（含时间窗，不含分页）`SELECT COUNT(*), SUM(CASE WHEN task_id!='' THEN 1 ELSE 0 END), SUM(CASE WHEN runtime_id!=0 THEN 1 ELSE 0 END)` 一次聚合。
- task_id 过滤且 total=0 时：去掉 task_id 条件复用其余 where 查 `COUNT(*) WHERE task_id != ''`，>0 → untagged=false（有打标但无匹配）；=0 → untagged=true（范围内无已打标行）。

## 切片 2：写入侧 worker 打标

**实现**：
- `src/kernel/config.py`：`log_context` 增加 task_id/runtime_id 参数（contextvar），`_RequestIdFilter` 注入 record.task_id/record.runtime_id。
- `src/domains/runtime/engine/agent.py`：
  - `_WorkerLogHandler.emit` 从 record 读 task_id/runtime_id 写入缓冲条目。
  - `_execute_task` 的 `log_context(...)` 调用补 task_id=task id、runtime_id=task runtime_id。
- `src/domains/runtime/engine/client.py heartbeat`：log_lines 原样透传（dict 自带新字段，无需改）。
- `src/domains/runtime/routes/runtime.py`：
  - `LogLineBody` 增加 `task_id: str = ""`、`runtime_id: int = 0`（可选，旧 worker 不带 → 空，行为不变）。
  - `_heartbeat_impl` 落 obs_log：`task_id` 优先用行内值，正文抽取兜底（ingest 已做）；`runtime_id` 行内值优先，缺失时回退 0（多 runtime 凭据下心跳无行级归属，保持现状不猜）。

## 验收命令

```
python3 -m pytest tests/insight/test_obs_logs.py -x -q
python3 -m pytest tests/api/test_openapi.py -q   （契约不新增端点，参数变更需过）
```

注：`grape obs logs` CLI 为契约驱动（参数来自服务端契约），响应字段直出 JSON，CLI 无需改动即透传 `field_coverage`/`untagged`。
