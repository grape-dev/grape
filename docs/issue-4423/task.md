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

## Out of Scope（后续迭代）

- qa 侧 prompt / 审查逻辑改为消费四个 `GRAPE_DELIVERY_*` / `GRAPE_CASE_DIR` 键；
- `check_delivery_alignment` 的通过/阻断语义变更；
- 「确认不注入」分支（删死代码 + #1954 契约文档改写）。