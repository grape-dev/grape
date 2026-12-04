# Tasks: Issue #5378

- [x] S1 统一读数域组装：`issues._pipeline_readout`，detail / pipeline / VCS 兜底共用；
  默认 auto 跨域合并，支持 `seq_domain=live|archive|merged`。
- [x] S2 读数时点/序号：顶层与 pipeline 输出 `as_of` / `latest_seq` /
  `live_latest_seq` / `archive_latest_seq` / `seq_source` / `seq_sources`。
- [x] S3 mismatch 信号：`pipeline_status.attach_seq_domain_mismatch`（与 #4902
  completion mismatch 分字段）。
- [x] S4 文档：`help/api/11-issues.md`、`docs/openapi/11-issues.md` 同步域标注口径。
- [x] S5 测试：`tests/runtime/test_issue_5378_seq_domain_readout.py`（合并/显式选域/
  mismatch/读数时点/eos#87 复现）；更新 `test_issue_4162_seq_scope_source.py`
  原有 archive 短路断言为合并语义；既有 detail/pipeline/events 用例不回归。