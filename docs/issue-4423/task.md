# Task Breakdown: Issue #4423

| # | 任务 | 状态 |
|---|------|------|
| 1 | `repogit.py` 交付段新增 `_build_qa_delivery_env`（四键装配）+ `qa_delivery_ref` / `qa_delivery_producer_workspace` 口径函数 | 完成 |
| 2 | `no_delivery_sha` 任务级留痕：`record_qa_delivery_degraded` 写 `agent_tasks.errors` 诊断槽（嵌套 db_lock 跳过） | 完成 |
| 3 | 指标 `grape_qa_delivery_env_build_failed_total`（`insight/observability`）+ `repogit.record_qa_delivery_env_build_failed` 转发（worker 无 prometheus 时静默） | 完成 |
| 4 | `direct_executor.py`：删函数体内 import，顶层符号导入；调用点改走单点实现；失败定级 ERROR + 指标 | 完成 |
| 5 | `agent.py` worker 建树段：补 `delivery_branch` / `delivery_info`（inspector 生效），建树后装配同一 env | 完成 |
| 6 | `tests/runtime/test_qa_delivery_env_contract.py`（10 例：可导入 / 四键 / 幂等 / 两路径同源 / worker 交付上下文 / 读写对称 / 降级留痕正反向 / 指标） | 完成（10 passed） |
| 7 | `tests/test_import_symbol_integrity.py`：去掉 `_mark_guarded` 豁免，`try` 包裹的 `src.*` 导入同样校验；7 处存量违规登记基线；新增合成树回归用例 | 完成（4 passed） |
| 8 | `.github/workflows/lint.yml` 登记本单契约测件 + 导入门禁 step | 完成 |
| 9 | 验证：`make lint` / `python3 scripts/check-arch.py` / `tests/silent_except_baseline.json` 计数同步核对 / runtime+kernel 相关套件 | 完成 |
| 10 | 自审查（5 轴 + pre-pr-release-check：黑名单拦截 + 敏感增量扫描 + commit 全英文） | 完成 |
| 11 | 提交 `feat/issue-4423` → 建 PR（base=`arch-weekly-11-ljt`）→ Issue 评论 → A2A 交办 QA | 完成 |

## 第二轮（QA 复审 PR #2283，2 Required）

| # | 任务 | 状态 |
|---|------|------|
| 12 | Required-1：`_build_qa_delivery_env` 只在 `delivery_info["aligned"]` 为真时注入 `GRAPE_DELIVERY_SHA`；`dirty_skip` / `status_failed` / `checkout_failed` → 空串 + 降级记录（worker 无 `check_delivery_alignment` 兜底）；env 显式 SHA 不再兜底 | 完成 |
| 13 | Required-2：交付降级诊断改走 `env_extra_security.runtime_agent_tasks_write()` + `_nested_under_process_db_lock()`（单库 `db_lock` / 三库 `owner_lock("runtime")`，不嵌套），删除重复 `_nested_under_db_lock`，repogit 不再反向 import `service` | 完成 |
| 14 | 降级诊断按 code 分口径：`no_delivery_sha`（未解析）/ `delivery_unaligned`（解析到但未对齐，`delivery_reason` 记具体原因） | 完成 |
| 15 | Nit 收口：四键常量单源（测件引用 `repogit.QA_DELIVERY_ENV_KEYS`）、REF 优先级文档对齐（`info.ref` > env > 默认）、日志指标名改导出名 `grape_qa_delivery_env_build_failed_total` | 完成 |
| 16 | 契约测件扩到 16 例：`aligned=False` 三分支、显式 env SHA 不兜底、单库/三库拓扑持锁、嵌套 db_lock 跳过、幂等覆盖、不再反向 import service | 完成 |

## Out of Scope（后续迭代）

- qa 侧 prompt / 审查逻辑改为消费四个 `GRAPE_DELIVERY_*` / `GRAPE_CASE_DIR` 键；
- `check_delivery_alignment` 的通过/阻断语义变更；
- 「确认不注入」分支（删死代码 + #1954 契约文档改写）；
- 四键快照回写 `agent_tasks.env_extra`（`grape runtime tasks {id}/env` 因此看不到四键，见 spec
  「核对手段说明」）；`GRAPE_DELIVERY_WORKSPACE` 的 `os.path.isdir` 存在性校验；
  PR 维度（`pr-{k}` 工位）下 `GRAPE_DELIVERY_REF` 改用 PR head ref/sha。