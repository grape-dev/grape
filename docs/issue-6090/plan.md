# Issue #6090 — 方案设计（plan）

## 1. 现状与落点

| 位置 | 现状 | 问题 |
|---|---|---|
| `src/domains/runtime/engine/codearts.py:109-120` | 顶层 `from prometheus_client import Counter` + `from src.domains.insight import public`，失败打 WARNING | 业务模块硬依赖服务端依赖与 insight 域；worker 每次启动刷一条无效 WARNING；降级分支 `pragma: no cover` 不可测 |
| `note_wrapper_overridden()`（同文件） | 命中 `unconditional` → `log.error` + 直接 `.inc()` | 计数器由业务模块自建自注册，与 kernel 指标契约不一致 |
| `src/domains/insight/observability/__init__.py` | 集中 `install(registry)` 各 kernel 指标（claim/webhook/sandbox/db_lock…） | 未包含 codearts 指标 |

## 2. 目标形态（kernel 指标分层契约）

沿用 `src/kernel/claim_metrics.py` / `src/kernel/webhook_metrics.py` /
`src/kernel/sandbox_status_metrics.py` 已固化的三段式：

```
install(registry) -> bool      # 由 insight 域调用；未装 prometheus_client → ImportError → 返回 False（no-op）
record_xxx() -> None           # 业务侧调用；未安装 → 立即 return；异常 → log.debug 吞掉（绝不抛）
reset_installs() -> None       # 仅测试用
```

约束：
- kernel 模块顶层**不 import** `prometheus_client`、**不 import** `src.domains.*`（check-arch R1 HARD / R2）；
- 一个进程可注册进多个 registry（各测试 `CollectorRegistry()`），record 对所有已注册收集器同步计数；
- 同 registry 重复 `install` 返回 `False`（幂等，不重复建收集器）；
- record 的吞异常体**写 log.debug 而非裸 pass**（`tests/arch/test_silent_except_ratchet.py` 只拦
  `except...: pass/continue`，新文件裸 pass 会直接判 RED）。

## 3. 变更清单

| # | 文件 | 变更 |
|---|---|---|
| 1 | `src/kernel/codearts_metrics.py` | 新增：`OVERRIDDEN_TOTAL_METRIC`、`install()`、`record_overridden()`、`reset_installs()` |
| 2 | `src/domains/runtime/engine/codearts.py` | 删除顶层 counter 自建块（含 WARNING 与 `pragma: no cover`）；`note_wrapper_overridden()` 改调 `record_overridden()`；保留 `log.error` 与原因码 |
| 3 | `src/domains/insight/observability/__init__.py` | 新增 `from src.kernel.codearts_metrics import install as _install_codearts_metrics` + `_install_codearts_metrics(registry)` |
| 4 | `tests/runtime/test_issue_6090_codearts_metrics.py` | 新增单测：主控注册/计数/幂等、worker 无依赖 import 与 no-op、`note_wrapper_overridden` 接线、源级守卫 |
| 5 | `docs/issue-6090/{spec,plan,task}.md` | 规格/方案/任务拆解存档 |

## 4. 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|---|---|---|---|
| 指标定义位置 | 业务模块 / kernel | kernel | 与既有 kernel 指标同口径；domains → kernel 单向依赖 |
| 无依赖行为 | 抛错 / WARNING / no-op | no-op（静默） | worker 最小依赖下不得影响任务执行，WARNING 无行动价值（本单诉求） |
| 注册职责 | codearts 自注册 / insight 统一注册 | insight 统一注册 | 主控侧集中管理 registry，避免重复注册与跨域取值 |
| registry 绑定点 | 单 registry 覆盖 / 多 registry 列表 | 多 registry 列表（`_INSTALLS`） | 测试各建 `CollectorRegistry()` 互不吃账；与 sandbox/webhook 一致 |
| 计数失败处理 | 裸 pass / log.debug | log.debug | 静默 except ratchet 只拦 `pass/continue`；保留可定位性 |

## 5. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 指标重复注册 / registry 冲突 | Med | `install` 按 registry 幂等；`ValueError` 降级 False |
| kernel ↔ domains 循环依赖 | Med | 指标只放 kernel，domains 单向调用；`check-arch.py` R1/R5 校验 |
| 改指标名/原因码导致看板断档 | Low | 指标名、`log.error`、原因码 `codearts_data_dir_overridden` 全部原样保留 |
| worker 环境 import 失败 | Med | kernel 模块顶层零硬依赖；`install()` 捕 `ImportError`/`ValueError` |
| 单测里全局 `_INSTALLS` 污染其它用例 | Low | 用例内快照 + `reset_installs()` + `finally` 还原 |

## 6. 验证

```bash
python3 -m pytest tests/runtime/test_issue_6090_codearts_metrics.py -q
python3 -m pytest tests/runtime/test_issue_5370_codearts_wrapper_provision.py \
                  tests/runtime/test_issue_5370_write_denied.py -q
python3 -m pytest tests/runtime/test_issue_3906_webhook_reject_observability.py -q   # 同类分层模式未回归
python3 -m pytest tests/arch -q                                                      # 静默 except / 层次边界
python3 scripts/check-arch.py
make lint
```

## 7. 回滚

单个 commit 可整体 revert：删除 `src/kernel/codearts_metrics.py`、恢复 `codearts.py`
顶层计数块、移除 observability 的 `install` 调用。指标名与语义不变，看板无迁移成本。