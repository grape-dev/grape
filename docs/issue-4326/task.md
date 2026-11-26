# Issue #4326 任务拆解（Task）

| # | 任务 | 文件 | 验证 |
|---|------|------|------|
| 1 | RED：新增用例（peer 渲染 `check_baseline=False`、合并后校验、x-groups 重算、dump fail-open + 未锁存重试、legacy 三组补齐） | tests/contracts/test_issue_4326_merged_contract_gate.py | 未修复代码上按预期红 |
| 2 | 渲染层：`enforce_contract_integrity` + 缓存门禁标记 + `legacy_only_contract_spec` + `_side_process_openapi_paths` 冷分支返回值修正 | src/api/openapi.py | 用例 1/2/5 |
| 3 | 聚合器：`_RENDER_TPL` 传 False、`compose_contract`（合并 + x-groups 重算 + mgmt schema 装回）、`build_contract` 合并后校验 | src/api/openapi_merge.py | 用例 1/2/3 |
| 4 | 落盘：`dump_contract` 结构化结果 + fail-open 标注 + `_DUMPED` 不永久锁存 | src/api/openapi_merge.py | 用例 4 |
| 5 | 后台重试：`dump_contract_with_retry`（有上限 + 可配间隔）接线 `_dump_contract_bg` | src/api/server_tasks.py | 用例 6 |
| 6 | 实测：逐进程渲染 + 合并 → paths=401 / groups=32（含四组）；本地 mgmt 启动验证 `/static/openapi.json` 与 `/openapi.json` 同源 | /tmp 临时脚本（不入库） | 与 baseline 精确一致 |
| 7 | 回归：tests/api/test_openapi.py、tests/contracts/、tests/api/test_write_openapi_contract_no_shrink.py | — | 无新增失败 |
| 8 | 自审查（5 轴 + 开源前置增量检查）→ commit/push → 建 PR → Issue 评论 → A2A QA → tasks complete | — | runbook Step 5-8 |