# Issue #7700 需求文档

## 目标

消除 grape-context webhook inbox 每轮 drain 抛
`NameError: name 'metrics' is not defined`，恢复
`grape_context_webhook_purge_total` 指标与 `stats["ingress"]` 真实值，止住日志刷屏。

## 现状（根因）

`src/domains/grape_context/public/service.py` 的 `_drain_webhook_events` 在 purge 成功/失败分支
调用 `metrics.observe_webhook_purge(...)`，但文件未 import `metrics`。purge 本身成功、事件已
consumed；`NameError` 在 except 分支二次抛出，冒到 `DueScanScheduler._run_once` 兜底记为 drain
failed，导致每轮 WARNING。同族模块（`scheduler/due_scan.py`、`orchestration/evaluator.py`、
`publisher.py`、`consolidator.py`）均写 `from src.kernel import grape_context_metrics as metrics`。

## 期望改动

1. `public/service.py` 顶部补 `from src.kernel import grape_context_metrics as metrics`。
2. e2e（`e2e-tests/grape-context/run_e2e.py` 的 final integrity 步骤）对
   `grape_context_webhook_purge_total` 的断言由「名字出现在 /metrics 文本」收紧为「该计数器有
   实际样本，且至少一条 `result="ok"` 计数大于 0」。
3. 补单测：`_drain_webhook_events` 在 `purge_webhook_events` 可调用时断言
   `observe_webhook_purge("ok")` 被调用且 drain 不抛。

## 验收标准

- drain 每轮不再产生 `name 'metrics' is not defined` WARNING。
- `/metrics` 中 `grape_context_webhook_purge_total` 出现实际样本（含 `result="ok"`）。
- due_scan `stats["ingress"]` 拿到真实返回值。
- 新增单测通过；e2e 断言可拦住「注册但从不调用」类缺陷。