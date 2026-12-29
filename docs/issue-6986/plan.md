# Plan: Issue #6986

## 实现步骤
1. `src/kernel/a2a_handoff_hint.py`：新增 `build_handoff_endpoint_hint`（统一端点提示）与
   `build_mgmt_pipeline_handoff_unavailable`（代理失败 502 信封），移除被代理取代的 405 重定向构造器。
2. `src/api/pipeline_handoff_proxy.py`：mgmt 反代实现——按 `GRAPE_EVENT_URL` > GSB 注册表 >
   本机回退解析 event 入口，透传 body/Authorization，回传上游状态码；传输失败转 502 信封。
3. `src/api/grape_server.py`：`POST /api/pipeline/handoff` 由 405 兜底改为调用反代。
4. `src/domains/runtime/routes/webhook.py`：`/api/a2a` 跨流水线错误信封（400 缺字段 / 跳过）
   复用内核端点提示，与可排队冲突提示同 `action/params/expected_result` 口径。
5. `scripts/probe/route_contract_probe.py`：新增 POST 探测，断言 mgmt 不再裸 405、405/502 必带端点提示。
6. 测试：`tests/runtime/test_issue_6986_pipeline_handoff_proxy.py` 覆盖代理成功/失败；
   更新 #4922 / #6438 中原「mgmt 回 405」断言。

## 测试
- 新增：`tests/runtime/test_issue_6986_pipeline_handoff_proxy.py`
- 回归：`test_issue_6438_pipeline_handoff_routing.py`、`test_issue_4922_cross_pipeline_handoff_errors.py`、
  `test_route_contract_probe.py`、`test_pipeline_handoff_api.py`