# Task: Issue #3906

| # | 切片 | 产出 | 提交 |
|---|---|---|---|
| 1 | 日志可定位 | `src/domains/runtime/routes/webhook.py`（`_header_get` / `_webhook_hook_id` / `managed_hook` 字段）、`src/domains/contracts/local/mgmt_local.py` + `mgmt_service.py`（`webhook_id` 透出） | `feat(#3906)` |
| 2 | 指标可计算 | `src/kernel/webhook_metrics.py`（新增）、`src/domains/insight/observability/__init__.py`（registry 注册）、三入口打点 | `feat(#3906)` |
| 3 | 告警可触发 | `deploy/alerts.yml`（`GrapeWebhookRejected` / `GrapeWebhookRejectRatioHigh`） | `feat(#3906)` |
| 4 | 文档可执行 | `docs/issue-3906/{spec,plan,task}.md`、`webhook-token-rotation.md` | `docs(#3906)` |
| 5 | 用例 | `tests/runtime/test_issue_3906_webhook_reject_observability.py` | `test(#3906)` |
| 6 | 复审 Required/Optional 收口 | 比率规则改计数口径 + 闸门、`_verify_reject_reason` 卡分派、`lint.yml` 接入 CI、`_webhook_config` 单次读、hook id 控制字符过滤、`_as_int` 脏值容错、测试快照恢复 | `fix(#3906)` |
| 7 | 复审第二轮（变基后）收口 | `tests/runtime/test_issue_3750_webhook_reject_ledger.py` mock 目标随读链迁移到 `_webhook_config`（变基丢失后重做）、gitcode 入口空 token 记 `missing_credentials`、`webhook_metrics.install` 兜 `ImportError`、告警分工叙述 | `fix(#3906)` |

验收钩子：`python3 -m pytest tests/runtime/test_issue_3906_webhook_reject_observability.py -q` 全绿；
`make lint` 与 `python3 scripts/check-arch.py` PASS；`deploy/alerts.yml` 可被 `yaml.safe_load` 解析。
运维侧「删除陈旧 hook 后 `token_mismatch` 归零」为独立验收项（维护者权限），不在本单代码范围。
