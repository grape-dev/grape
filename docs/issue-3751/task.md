# Issue #3751 任务拆解（Task）

| # | 任务 | 文件 | 验证 |
|---|------|------|------|
| 1 | RED：拒绝台账用例（指纹/维度键/落库字段/队满丢弃/窗口×存在期/留存清理/DDL/索引/归属） | `tests/insight/test_issue_3751_runtime_credential_rejects.py` | 未实现前按预期红（ImportError / AttributeError） |
| 2 | RED：告警用例（种子规则字段 / 平台多维求值 / 按维度独立 firing / 停掉后 resolved） | `tests/insight/test_issue_3751_credential_reject_alert.py` | 同上 |
| 3 | RED：路由用例（两条 401 路径日志字段 / 落一行 / 落库异常不影响 401 / 无明文 token） | `tests/runtime/test_issue_3751_credential_reject_logging.py` | 同上 |
| 4 | RED：`deploy/alerts.yml` 规则与计数器口径一致 | `tests/deploy/test_issue_3751_alerts_yml.py` | 同上 |
| 5 | GREEN：新表 DDL + 建表/索引登记 + 归属 | `src/domains/insight/schema_ddl.py`、`src/api/db_setup.py`、`configs/table_ownership.json` | 用例 1 |
| 6 | GREEN：共用有界写线程 | `src/domains/insight/observability/bounded_writer.py`、`webhook_rejects.py` | 用例 1 + #3750 回归 |
| 7 | GREEN：拒绝台账模块（写入/计数/清理） | `src/domains/insight/observability/runtime_credential_rejects.py` | 用例 1 |
| 8 | GREEN：insight public 暴露落库原语 | `src/domains/insight/public/__init__.py` | 用例 1/3 |
| 9 | GREEN：鉴权 401 补日志字段 + 落拒绝事实 | `src/domains/runtime/routes/runtime.py` | 用例 3 |
| 10 | GREEN：平台多维求值 + 指标 + 种子规则 + Prometheus 计数器 | `src/domains/insight/observability/alerts.py`、`observability/__init__.py` | 用例 2 |
| 11 | GREEN：`deploy/alerts.yml` 规则 + 留存清理挂点 | `deploy/alerts.yml`、`src/api/main.py`、`src/api/server_tasks.py` | 用例 4 |
| 12 | 回归：新用例 + #3750 / obs_alerts / 表归属 / `make lint` / `scripts/check-arch.py` | — | 无新增失败 |
| 13 | 自审查（5 轴 + 开源前置增量检查）→ commit/push → 建 PR → Issue 评论 → A2A QA → `tasks complete` | — | runbook Step 5-8 |