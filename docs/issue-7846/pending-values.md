# Issue #7846 Pending Values

- `src/domains/runtime/event_store.py` 中 `latest_resolved_issue_base_sha` 的事件扫描上限：`<undecided: 需要超长生命周期 Issue 的事件量与回填命中位置分布实测来收敛>`。
  环境变量 `GRAPE_ISSUE_BASE_SHA_SCAN_ROWS` 为必填/可选覆盖；未配置或非法时不加 SQL `LIMIT`（全量扫描），不再以固定 200 条默认值进入生产。待测量后确定上限并改为必填配置或登记五源依据。
