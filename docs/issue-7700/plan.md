# Issue #7700 方案设计

## 止血

`src/domains/grape_context/public/service.py` 顶部补
`from src.kernel import grape_context_metrics as metrics`，与同族模块一致。`observe_webhook_purge`
在 registry 未安装时是 no-op，补 import 后 purge 成功/失败分支不再二次抛出，`_drain_webhook_events`
返回值与 `stats["ingress"]` 恢复真实值。

## e2e 断言收紧

`e2e-tests/grape-context/run_e2e.py` 的 final integrity 步骤：

- 从「名字存在」列表移除 `grape_context_webhook_purge_total`；
- 单独过滤 `grape_context_webhook_purge_total{...result="ok"...}` 样本，要求其计数 `> 0`。
  计数为 0 或缺失都失败，从而拦住「collector 已注册但 purge 从未被记录」的缺陷。

## 单测

`tests/domains/grape_context/test_issue_flow.py`：

- `FakeQueue` 补 drainer 所需 `claim_webhook_event` / `finish_webhook_event` /
  `fail_webhook_event` / `purge_webhook_events`，记录 purge 调用；
- 新增 `test_drain_webhook_events_records_purge_metric`，用 `mock.patch` 包住
  `src.kernel.grape_context_metrics.observe_webhook_purge`，断言以 `"ok"` 调用一次、drain 返回 0
  且不抛。缺少 import 时 `metrics` 名未定义会 NameError，测试转红。