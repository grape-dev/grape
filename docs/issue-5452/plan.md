# Plan: Issue #5452

## 改动文件
| 文件 | 改动 |
|------|------|
| `src/domains/runtime/agents/materializer/asset_paths.py` | 新增：资产路径单一事实源常量 |
| `src/domains/runtime/agents/materializer/skill.py` | `{{SKILL_DIR}}` 替换值取自 sink / 资产路径常量 |
| `src/domains/runtime/agents/materializer/knowledge.py` | project-info / knowledge 物化与占位符改用 sink 资产目录，旧 sink 回退 repo 根 |
| `src/domains/runtime/agents/materializer/sink_cloud.py` | 转发 `asset_dir` / `project_info_dir` / `knowledge_dir` |
| `src/domains/runtime/agents/materializer/protocol.py` | 补充资产目录属性契约 |
| `src/domains/runtime/agents/sandbox/backends/cubesandbox.py` | `_ensure_workspace_dirs` 迁资产目录；新增 `ensure_repo` / `_prepare_empty_repo_dir` / `_ensure_work_branch` / `_clone_repo`；建箱钩子提前建目录 |
| `src/domains/runtime/engine/cloud_worker.py` | bootstrap 耗时结构化日志字段 |
| `docs/issue-5452/runbook.md` | coding 取码标准流程与禁止搬移平台资产 |
| `tests/runtime/test_issue_5452_asset_decoupling.py`、`tests/runtime/test_cubesandbox.py` | 新增/更新测试 |

## 关键顺序
1. `CubeSandboxInstance._post_create_hook()` 在 `__enter__` 阶段调用 `ensure_repo()`（内含 `_ensure_workspace_dirs()` + 遗留迁移），早于 cloud_worker 外层 materializer，避免知识/skill 回落到 repo 根。只对 `purpose="task"` 的箱执行：探针箱只验模板，把它的 ensure 失败记成「模板无引擎」是错误归因。
2. `configure_repo()` 仍调用 `ensure_repo()`（幂等），后续 executor 调用不会重复建目录。
3. `ensure_repo()` 为幂等入口：已克隆 → 复用并校验分支；未克隆 → 迁移遗留平台资产 + 保证空目录，`clone=True` 时主动克隆。
4. ensure 失败统一按 `kill()` 收尾（`_killed` 置位 + `killed` 上报 + 账本结案），与 `_init_sandbox` 失败路径同口径；接管路径（`_do_connect`）只补 SSL 与资产目录，不做「失败即 kill」。
5. executor 的续租线程在 repo/资产就绪之后启动，ensure 失败早退不遗留线程。

## 待决策项
| 项 | 现状 | 决策条件 |
|---|---|---|
| `GRAPE_SANDBOX_REPO_MIGRATE_TIMEOUT_S`（缺省 15s） | 箱内遗留资产迁移耗时无实测分布 | 采集 p50/p95/max（含大仓样本）后回填定值；在此之前缺省只是兜底，可经 env 调整 |
| `GRAPE_SANDBOX_REPO_CHECKOUT_TIMEOUT_S`（缺省 30s） | 箱内分支切换耗时无实测分布 | 同上 |

超时命中语义：显式失败（钩子 kill 箱 + `RuntimeError` 传染到执行层），不静默降级继续——超时的箱 repo 状态未知，继续执行会让任务在错误检出上工作；调大 env 后重派会建新箱。

## 兼容性
- 未迁移的 sink（如 DevBox）资产属性返回空串，Materializer 回退原 `repo_dir/.project-info` 等路径，行为不变。
- 遗留沙箱中 repo 根的 `.skills`/`.project-info`/`.knowledge` 由 ensure 迁出到新资产根，不 `rm -rf repo`。

## 风险与缓解
| 风险 | 缓解 |
|------|------|
| 资产路径迁移破坏既有消费方 | 路径常量单一事实源 + 物化/替换同源 + 一致性测试 |
| ensure 与 agent 并发取码竞态 | 基于 `_is_repo_cloned()` 的幂等探针；默认不主动 clone |
| runbook 变更未及时生效 | 仓库内 runbook 作为权威流程，随版本发布回归 AC4 样本 |
