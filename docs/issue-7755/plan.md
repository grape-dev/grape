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
- `check_pipeline_contract.py` 新增 `SPLIT_MODULE_RULES` 覆盖上述入口、阶段与辅助函数；
  阶段/辅助函数统一拒绝 `**kwargs` 且受 150 行上限（未登记顶层辅助函数同样受限，既有大函数登记豁免），拆分模块整模块扫描 `locals()` 与 `**kwargs`
  （容器构造 `__init__(**fields)` 白名单，历史遗留转发函数/既有 `locals()` 原样登记）。
- 四个状态容器均提供 annotations overrides（`_COMPLETE_TASK_ANNOTATIONS` /
  `_FAIL_TASK_ANNOTATIONS` / `_REDISPATCH_EVENT_ANNOTATIONS` /
  `_CROSS_PIPELINE_HANDOFF_ANNOTATIONS`），不再全量退化为 `Any`，可选字段按实际传值标 `| None`；
  `RedispatchEventState` 由 202 slots 收敛到 64 slots，仅函数内使用的瞬态字段改回阶段局部变量，未使用槽位删除。
- `configs/read_path_lock_baseline.json` 的 `total` 241→246（净 +5）为重分类而非新增锁调用：
  `service.py` 新增 2 个拆分后锁块归属（`_complete_task_post_hooks`、
  `_fail_task_stale_report_guard`；`_fail_task_event_finalize` 的只读查询改用 `runtime_read`，不计入锁基线），`redispatch_flow.py`
  承接 4 个迁移锁块（`_history_prompt_lookup`、`_redispatch_prepare_replay_task`、
  `_redispatch_reuse_task_plugin_select`、`_redispatch_reuse_task_pool_binding`），
  `events.py` 移除 1 个迁移项（`_history_prompt_lookup`），合计 +2+4-1=+5；
  原有锁块总数与形态不变。`configs/import_boundaries_baseline.json`
  将 `events.py` 减少的 2 处 `src.api` 导入迁移到 `redispatch_flow.py`，总数不变。

## 分层边界说明（pipeline → routes）
- 本批 `redispatch_flow.py` 为保持行为等价，复用了 `routes/events.py` 的 28 个共享符号
  （`_rt_db`/`_load_event`/`_refresh_task_binding`/`_redispatch_success` 等 126 处访问），
  因此 pipeline 层仍反向依赖 routes 层的私有 helper；架构审查已记为 Informational，
  `check_import_boundaries` 通过。
- 边界约定：`redispatch_flow.py` 不得新增对 `routes/events.py` 新业务函数的依赖，
  仅允许现有共享 I/O/鉴权/回执 helper；抽取这些共享 helper 到 runtime 公共层列入后续
  批次（与 `get_event_detail` 拆分同批）统一处理。
- 既有源级守卫测试改为检查拆分后全部阶段/辅助函数的源码，不降低断言强度
  （令牌兜底断言恢复为 `_get_task_token(state.task)`）。
