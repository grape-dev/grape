# Task — Issue #6686

红/绿拆分：先落「会红的测试」（manifest 契约 + --check 端到端），再落实现转绿。

1. **红**：`tests/deploy/test_issue_6686_tmp_alert_provisioning.py`
   - manifest 存在且每个名字有出处（alerts.yml alert: 或 provisioning title）；
   - `alerts-grape-sre.json` 含 `GrapeWorkerTmpUsageHigh`（0.85、10m、warning、host 标签、处置说明）与 `GrapeAlertRuleSetIncomplete`；
   - `bash -n` 语法 + 桩 Grafana/Prometheus 端到端：全集 0 退出；人为缺失非 0 且逐条打印。
2. **绿（实现）**：
   - `expected-alertnames.txt`（5 名 + 注释）；
   - `alerts-grape-sre.json` 两规则；
   - `import-dashboards.sh --check` §5 集合 diff（fail-closed）；
   - 两份 README。
3. **回归**：`tests/deploy/`、`tests/contracts/test_issue_3847_gateway_graceful.py` 全量绿；`promtool` 有则跑。
4. 自审查（5 轴 + pre-pr 增量检查）→ 提交推送 → 建 PR（base=dev-liufei）→ Issue 评论 → A2A QA → tasks complete。
