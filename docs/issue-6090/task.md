# Issue #6090 — 任务拆解（task）

| # | 任务 | 产出 | 验收 |
|---|---|---|---|
| T1 | 新增 kernel 指标模块 | `src/kernel/codearts_metrics.py` | 顶层零硬依赖；`install` 幂等；`record_overridden` 未安装即 no-op、异常记 debug |
| T2 | 改造 codearts 计数入口 | `src/domains/runtime/engine/codearts.py` | 顶层无 `prometheus_client` / `insight` import；无 `counter unavailable` WARNING；无 `pragma: no cover`；`log.error` 与原因码保留 |
| T3 | 主控注册 | `src/domains/insight/observability/__init__.py` | `_install_codearts_metrics(registry)` 在启动期调用 |
| T4 | 单测（主控侧） | `tests/runtime/test_issue_6090_codearts_metrics.py` | 注册成功 / 命中 +1 / 同 registry 幂等 / 多 registry 同步计数 |
| T5 | 单测（worker 侧） | 同上 | `sys.modules["prometheus_client"]=None` 下 `install()==False`、`record_overridden()` 不抛、`codearts` 模块 import 无 WARNING |
| T6 | 单测（接线 + 源级守卫） | 同上 | `note_wrapper_overridden` 命中后 kernel 计数器 +1；`codearts.py` 源码不含 `prometheus_client` 顶层 import / `counter unavailable` |
| T7 | 回归验证 | 测试输出 | `tests/runtime/test_issue_5370_*`、`tests/arch`、`scripts/check-arch.py`、`make lint` 全绿 |
| T8 | 交付 | PR + Issue 评论 + A2A QA | PR base = `dev-zj`；Issue 评论带 PR 链接；A2A 交办含 issue_number/pr_number |