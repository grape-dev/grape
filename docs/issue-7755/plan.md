# Issue #7755 — 方案设计与前后对比

## 方案
1. 先行补齐行为锚与 typed 状态契约测试（`tests/runtime/test_issue_7755_service_split.py`），
   锁定终态幂等、事件终态语义、路由委托与容器边界。
2. 对每个函数先定义 slotted state（`__slots__` / `__required__` 显式声明字段），
   按职责阶段拆为只接收单个 `state` 的阶段函数；入口仅构造 state 并按顺序调度。
3. `_redispatch_event` 业务阶段与状态容器整体下沉到
   `src/domains/runtime/pipeline/redispatch_flow.py`，原路由函数仅委托
   `redispatch_event_impl`。
4. 原有局部导入与跨阶段变量显式列入 state 字段或阶段局部，保持 `except` 处理与
   返回/短路语义等价；保留既有锁块形态。
5. `scripts/check_pipeline_contract.py` 新增拆分模块规则：入口 ≤80 行、阶段/辅助
   函数 ≤150 行、单 state 无默认参数、禁 `locals()` 与 `**kwargs`。

## 前后对比表
| 函数 | 拆前行数 | 拆后入口行数 | 阶段/辅助函数数 | 阶段最大行数 | 状态传递 |
|------|---------:|------------:|---------------:|------------:|---------|
| `_redispatch_event` | 1125 | 9（路由委托）/ 11（实现入口） | 6 阶段 + 15 辅助 | 145 | `RedispatchEventState`（slotted） |
| `fail_task` | 843 | 7 | 15 阶段 + 2 辅助 | 126 | `FailTaskState`（slotted） |
| `complete_task` | 825 | 21 | 14 阶段 + 2 辅助 | 123 | `CompleteTaskState`（slotted） |
| `_cross_pipeline_handoff` | 630 | 26 | 10 阶段 + 2 辅助 | 122 | `CrossPipelineHandoffState`（slotted） |

## 门禁 / 基线说明
- `check_pipeline_contract.py` 新增 `SPLIT_MODULE_RULES` 覆盖上述入口、阶段与辅助函数。
- 因函数拆分后锁相关代码归属到新的函数名，`configs/read_path_lock_baseline.json`
  按函数键登记了原锁块所在的新函数（锁调用本身未新增）；`configs/import_boundaries_baseline.json`
  将 `events.py` 减少的 2 处 `src.api` 导入迁移到 `redispatch_flow.py`，总数不变。
- 既有源级守卫测试改为检查拆分后全部阶段/辅助函数的源码，不降低断言强度。
