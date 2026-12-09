# Issue #6090 — codearts data-dir-overridden counter 分层化（Spec 摘要）

> 权威 Spec 见 Issue #6090 评论（Issue Agent 发布，评级 ready）。本文件只记录本次
> 实现落地的规格摘要与代码落点，避免与 Issue 评论双份维护时漂移。

## 缺陷

1. `src/domains/runtime/engine/codearts.py:109-120` 在**模块顶层**做两件事：
   - `from prometheus_client import Counter`；
   - `from src.domains.insight import public as _obs_public`（取主控 registry）。
2. worker 包按设计不安装 `prometheus_client`（`scripts/install-worker.sh` 注释），
   import 失败 → 计数器置 `None` + 每次启动打一条无行动价值的 WARNING：
   `codearts data-dir-overridden counter unavailable: ModuleNotFoundError: No module named 'prometheus_client'`。
3. 业务模块强依赖服务端专属依赖与 insight 域（kernel 分层契约被绕过），且该降级分支
   用 `pragma: no cover` 规避，无法在单测里覆盖。

## 修复（kernel 指标分层）

| 层 | 落点 | 做法 |
|---|---|---|
| 指标定义 | `src/kernel/codearts_metrics.py`（新增） | 定义 `grape_codearts_data_dir_overridden_total`、`install(registry) -> bool`、`record_overridden()`、`reset_installs()`；模块顶层零硬依赖（不 import prometheus_client / 不 import domains） |
| 计数调用点 | `src/domains/runtime/engine/codearts.py` | `note_wrapper_overridden()` 改调 kernel `record_overridden()`；保留 `log.error` 与任务上下文原因码 `codearts_data_dir_overridden`；删除顶层 prometheus/insight import 与 WARNING |
| 注册职责 | `src/domains/insight/observability/__init__.py` | 启动期 `install(registry)`，与 `claim_metrics` / `webhook_metrics` / `sandbox_status_metrics` 同口径 |
| 单测 | `tests/runtime/test_issue_6090_codearts_metrics.py`（新增） | 主控侧注册并计数（含幂等、重复 registry）；worker 侧无 `prometheus_client` 时 import 正常、record no-op、无 WARNING |

分层方向：`domains → kernel`（单向），kernel 不反向 import domains（check-arch R1）。

## Out of Scope（与 Issue Spec 一致）

- #5370 的 wrapper 无条件覆盖判定逻辑与数据目录选择行为（`probe_wrapper_kernel_data_dir` 语义不变）。
- 指标名 `grape_codearts_data_dir_overridden_total`、命中时的 `log.error`、任务上下文原因码语义。
- 其它同形态模块（如 `delivery_verify.py` 的 `delivery verify counter unavailable` /
  `codearts write-denied counter unavailable`）——属其它指标链路的同类改造，不在本单范围。
- 不新增/升级 worker 服务端专属依赖。

## 验收对照

| Issue 验收项 | 本次覆盖 |
|---|---|
| worker 启动不再出现 `codearts data-dir-overridden counter unavailable` WARNING | `codearts.py` 顶层删除该 WARNING；单测以 `sys.modules["prometheus_client"]=None` + `caplog` 断言无该 WARNING |
| 主控 `/metrics` 暴露 `grape_codearts_data_dir_overridden_total` 且命中时 +1 | `observability/__init__.py` 注册；单测断言 registry 取到该样本、`record_overridden()` 后值 +1 |
| 无 `prometheus_client` 环境 import 正常、record no-op 不抛 | 单测断言 `install()` 返回 False、`record_overridden()` 不抛、模块 import 不抛 |
| 单测覆盖两种环境且不再依赖 `pragma: no cover` | 新增 `tests/runtime/test_issue_6090_codearts_metrics.py`，两个环境各有用例；`codearts.py` 内删除 `pragma: no cover` |
| 现有测试通过 | 见 plan.md「验证」小节命令与结果 |