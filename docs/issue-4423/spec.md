# Spec: Issue #4423 — QA 交付环境注入（`_build_qa_delivery_env` 补齐 + 门禁收紧）

来源：Issue #4423 原始描述 + issue Agent 已发布 Spec（Issue 评论「📋 Spec Document」）。
本文件为 coding 侧落地摘要，权威需求以 Issue 内 Spec 评论为准。

## 现状（缺陷）

- `direct_executor.py` 在函数体 `try` 里 `from src.domains.runtime.engine.agent import
  _build_qa_delivery_env`，而被导入的符号**全仓不存在** → 每个 direct QA 任务 100%
  `ImportError`，被 `except Exception` 吞成一条 WARNING（24h 实测 3 条，频度只取决于
  direct QA 任务量）；
- `GRAPE_DELIVERY_SHA` 全仓只有**读**点（`direct_executor.py` 交付基线门禁兜底），
  **无写入点**；`GRAPE_CASE_DIR` / `GRAPE_DELIVERY_REF` / 产出方工作区同样从未注入；
- worker 路径（`agent.py` 建树段）连交付上下文都没传：`delivery_info` / `delivery_branch`
  全文 0 命中 → 两侧都没有这份交付环境，`check_delivery_alignment` 只剩
  `no_delivery_sha` 的 degraded 告警（不阻断）；
- `tests/test_import_symbol_integrity.py`（#3414）的 `_mark_guarded` 把 `try.body` 内
  导入当「故意降级」整体跳过，恰好放过了本缺陷形态。

## 期望行为

1. **单点实现**：`repogit._build_qa_delivery_env(env_extra, repo_key, issue_num, wt_dir,
   token, delivery_info, task_id)`（落在 `repogit.py` 交付段，与 `_delivery_info` /
   `align_worktree_to_delivery` 同处），产出恰好四键：

   | 键 | 语义 | 取值 |
   |----|------|------|
   | `GRAPE_CASE_DIR` | 被检交付物落盘工区 | inspector 工作区 `wt_dir`（已按被检 sha 对齐） |
   | `GRAPE_DELIVERY_REF` | 被检交付 ref | `delivery_info["ref"]` > env 显式值 > 默认 `feat/issue-{N}` |
   | `GRAPE_DELIVERY_SHA` | 被检交付提交 sha | `delivery_info["sha"]`/`new_sha`，**仅当 `aligned=True` 才写入**；对齐失败或 sha 未解析 → 空串 + 任务级降级记录（env 显式值不作兜底） |
   | `GRAPE_DELIVERY_WORKSPACE` | 产出方（coding）工作区 | inspector 工位同层兄弟 `coding` 目录 |

   纯装配、幂等（以自身产出再装配一次四键不变）；`GRAPE_CASE_DIR` / REF / WORKSPACE 的
   env 显式值优先。
2. **两路径同源**：`direct_executor` 与 `agent` 均以**顶层符号导入**引用同一函数对象
   （不是 `repogit.xxx` 属性访问——#3414 门禁只校验 `from ... import <name>`）。
3. **降级不静默**：装配异常 → `log.error` + 指标 `grape_qa_delivery_env_build_failed_total`
   （`src/domains/insight/observability/__init__.py`，label `agent_type`）；
   交付降级按 error_code 分两种写 `agent_tasks.errors` 诊断槽（`diagnostic=true`，
   同 error_code 幂等覆盖、保留 5 条，`delivery_reason` 记具体原因）：
   `no_delivery_sha`（sha 未解析）/ `delivery_unaligned`（sha 解析到但工作区没检出到它：
   `dirty_skip` / `status_failed` / `checkout_failed`）。写通道走
   `env_extra_security.runtime_agent_tasks_write()`——单库/同域拓扑只持
   `session_manager.db_lock`、三库拓扑只持 `owner_lock("runtime")`，按拓扑二选一不嵌套
   （QA #3770 锁序口径）；嵌套持锁时跳过写。repogit 不反向 import `service`。
4. **worker 补交付上下文**：`agent.py` 建树段与 direct 同口径传
   `delivery_branch=f"feat/issue-{N}"` / `delivery_info={}`（仅 inspector 生效）。
5. **门禁收紧**：`tests/test_import_symbol_integrity.py` 对 `try` 包裹的 `src.*` 导入
   同样校验模块与符号；收紧后暴露的 7 处存量违规按 `_BASELINE_KNOWN_VIOLATIONS` 逐条
   登记（新回归即红）。
6. **CI 登记**：`.github/workflows/lint.yml` 新增 step 跑本单契约测件 + 导入门禁
   （`make lint` 只跑 AST 门禁，不跑用例）。

## 关键设计决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 函数宿位 | `repogit.py` 交付段 | 交付信息装配处已在此；`agent` 是重模块，engine 包 `__init__` 为 PEP 562 惰性导出，R5 不允许新增模块级环 |
| import 位置 | 模块顶层符号导入 | 函数体内 import + 宽 `except` 正是本缺陷的放大器；顶层导入让 #3414 门禁直接覆盖 |
| `GRAPE_CASE_DIR` | 复用 `wt_dir` | 全仓无既有 reader，新增专用目录属扩范围 |
| `no_delivery_sha` | 显式记录（不阻断） | 阻断会让存量无被检交付任务成批失败，超本单范围 |
| `GRAPE_DELIVERY_SHA` 注入判据 | 仅 `delivery_info["aligned"]` 为真才写入 | worker 路径没有 `check_delivery_alignment` 兜底；未检出的 sha 正是「env 声称 X、工作区实际 Y」的静默降级形态（PR #2283 Required） |
| 诊断槽写通道 | `env_extra_security.runtime_agent_tasks_write()` + `_nested_under_process_db_lock()` | 域感知：单库只持 `db_lock`、三库只持 `owner_lock("runtime")`；`service._persist_task_diagnostic` 恒取进程 db_lock，三库拓扑下跨进程无互斥且锁序相反（PR #2283 Required） |
| 失败定性 | ERROR + 指标 | 函数缺失属编译期缺陷，不得只留在日志 |

## Out of Scope

- qa 侧 prompt / 审查逻辑改为消费这四个 env 键（消费侧改造另单）；
- `check_delivery_alignment` 的通过/阻断语义变更（只补可观测性）；
- 「确认不注入」分支（删死代码 + #1954 文档改写）。

## Acceptance Criteria 映射

| AC | 落地 | 验证 |
|----|------|------|
| 24h 内 `Exec agent: build QA delivery env failed` 计数为 0 | 函数存在 + 顶层导入（不可能再 ImportError） | `test_build_qa_delivery_env_is_importable`、CI 门禁 |
| direct / worker env 四键齐全且口径一致 | 单点实现 + 同一函数对象 | `test_build_qa_delivery_env_emits_four_keys`、`test_direct_and_worker_import_the_same_implementation` |
| `GRAPE_DELIVERY_SHA` 读写对称 | repogit 写入 / direct 门禁读取 | `test_delivery_sha_has_write_point_and_read_point` |
| `no_delivery_sha` 任务级记录 | `record_qa_delivery_degraded` | `test_no_delivery_sha_is_recorded_at_task_level` |
| 未对齐的交付 sha 不得进 env | `_build_qa_delivery_env` 的 `aligned` 判据 | `test_delivery_sha_is_empty_when_alignment_failed`、`test_unverified_explicit_env_sha_is_not_forwarded` |
| 诊断槽按拓扑持锁（单库 db_lock / 三库 owner_lock） | `runtime_agent_tasks_write()` | `test_degraded_diag_writes_errors_slot_under_single_db_lock`、`test_degraded_diag_uses_owner_lock_under_three_db_topology`、`test_nested_process_db_lock_skips_diag_write` |
| 单测覆盖可导入 / 四键 / 口径 | `tests/runtime/test_qa_delivery_env_contract.py` | 16 例 |
| 导入门禁覆盖 try 包裹的 `src.*` 导入 | 去掉 `_mark_guarded` 豁免 | `test_try_wrapped_src_import_is_checked` |
| 现有测试全绿 | — | `make lint` + `check-arch.py` + runtime/kernel 相关套件 |

> 核对手段说明（Issue AC 第 2 条的落地口径）：四键是**进程内 agent env**，当前全仓无回写
> `agent_tasks.env_extra` 的通道，`grape runtime tasks {id}/env` 组装的是服务端凭据/基址/
> scene/LLM 凭据，不含任务 `env_extra` → 事后核对以「`repogit delivery env degraded` 结构化
> 日志 + `agent_tasks.errors` 诊断槽 + `grape_qa_delivery_env_build_failed_total`」为准。
> 四键快照回写（经 `encrypt_env_extra`）与消费侧改造同属另单范围。