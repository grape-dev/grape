# Plan: Issue #5161

## 落点调研结论

- worker 执行入口 `agent.py::_execute_task_impl` 与 direct 执行入口
  `direct_executor.py::_execute_agent_inner` 本身都会建树 + 物化技能；真正的风险窗口在
  「回炉后、新实例被 claim 前」——工作区/技能目录可能已被清理，重排实例开局即降级。
- `AGENTS.md` 无独立写入方，它是仓库检出文件，随 `ensure_issue_worktree` 建树一并重建。

## 改动清单

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/engine/scheduler.py` | 新增 `_requeue_workspace_preflight` / 就绪断言 / 告警记录；`_requeue_no_progress` 在回炉事务提交前（锁外建树/物化）触发预检 |
| `src/domains/runtime/engine/repogit.py` | 新增 `read_agents_md` / `ensure_agents_md_present`：按 `HEAD:AGENTS.md` 对象库读取（bare 基线无工作树文件），供预检与 claim/执行侧共用 |
| `src/domains/runtime/engine/agent.py`、`direct_executor.py` | 远端 worker / direct 在本机 claim 侧建树/物化后同源修复 AGENTS.md（部署未共享卷，调度宿主预检目录不被远端 claim 使用） |
| `tests/runtime/test_issue_5161_requeue_workspace_ready.py` | 新增回归：就绪跳过、缺失重建、失败告警、基线缺失延期、回炉触发预检 |

## 关键决策

- **不另起物化逻辑**：复用 `repogit.ensure_issue_worktree` 与
  `event_pipeline._materialize_direct_workdir`。
- **活工位不重建**：仅当 cwd/`.git` 缺失才建树；已存在的工位只补 `.skills` 与缺失的
  `AGENTS.md`（从共享基线补回），避免与仍可能存活旧执行冲突（#4903 并发问题不在本单范围）。
- **技能就绪只认绑定名/声明 fallback**：`_skill_materialized_ready` 不再用「任意子目录含
  SKILL.md」兜底；物化后消费 `evt["_skill_materialize"]`（degraded → not_ready），并复用
  `verify_skill_execution_consistency` 与 direct/worker 同口径。
- **预检先于置 pending**：锁内只读快照任务视图 → 锁外建树/物化 → 回炉事务置
  queued/pending；事件提交后才可被 claim，消除预检与 claim 并发窗口。
- **锁外 IO**：建树/物化在 `db_lock` 之外，只读快照短锁，避免长时间占用数据库锁
  （通过 `check_db_lock_external_io.py`）。

## 风险

- 共享基线缺失时预检不拉网，返回 deferred 由执行期重建（不阻塞调度）。
- 告警与诊断写入失败只影响审计，不影响回炉结果。