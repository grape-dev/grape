# Plan — Issue #6818

## 切片 1：runtime public 只读入口 + insight 读路径改只读
- `src/domains/runtime/public/__init__.py`：新增 `read_health_score(runtime_id)`
  （内部 `get_health_score(rid, allow_compute=False)`），作为跨域只读契约入口。
- `src/domains/insight/routes/dashboard.py`：`get_ops_overview` 引擎健康分段改调
  `read_health_score`；无档（None）时 health_score=None 空值回退，其余健康字段不发。
  obs_events / unified_events 经 get_ops_overview 传递获得同一行为，本身无需改动
  （其唯一健康分触点就是 get_ops_overview，栈内帧被日志折叠）。

## 切片 2：health_scorer 统计取值键集分页化（短锁）
- `_snapshot_task_rows`：窗口终态行改为按页（500 行/页）以 (completed_at, id) 键集
  循环取全量，每页独立进入快照锁后释放（SQLite 单连接串行段被页粒度截断；MySQL
  本就无进程锁），每页由索引定位游标、不重扫已取行与窗口全序排序。
- 登记式迁移 `202612130002`：建 `idx_agent_tasks_runtime_completed_id`
  (runtime_id, completed_at, id) 对齐键集游标与排序，post_check 保证索引在位。
- 聚合口径不变（仍取全量行，`_aggregate_task_rows` 纯函数不动）。
- `_persist_score` 维持现有二级短锁（lock_owner + _lock）不扩大。

## 切片 3：测试
- 只读入口契约：无档返回 None、无 INSERT（GET 不写表）、读档失败不落 compute。
- get_ops_overview：无档引擎 health_score=None 且不触发 compute/persist。
- 分页快照：行数 > 页大小时聚合计数与未分页口径一致。
- is_healthy 语义回归（既有用例保持通过）。

## 明确不做
owner 维度面板（二期）、runtime_health_scores DDL（#6808）、mgmt/settings、
mgmt/feedback 的 get_health_score 调用（不在本 Issue 读路径范围）。
