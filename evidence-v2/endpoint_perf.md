# 端点压测证据（A3/A4）— evidence-v2

- 环境：本地 TestClient（`/root/wt-dev`，.venv，sqlite test_sessions.db），模拟数据，网络打桩（VCS create_client / get_gitcode_token），不触生产/远端。
- 每端点连打 200 次；阈值=业务要求 Issue #2403：A3 ≥ 50 tps，A4 p95 < 200ms。
- redispatch 压测打 #4965 自循环 409 护栏路径（新代码路径本身）；真实重派链路由 e2e 单测覆盖，不在此重复打。

| 端点 | tps | p95 (ms) | mean (ms) | 错误数 | A3(≥50tps) | A4(<200ms) | 结论 |
|---|---|---|---|---|---|---|---|
| GET /api/issues/{owner}/{repo}/{number} detail (#5378) | 47.5 | 22.74 | 21.05 | 0 | FAIL | PASS | 不达标（如实报） |
| GET /api/issues/{owner}/{repo}/{number}/pipeline (#5378) | 128.1 | 8.18 | 7.81 | 0 | PASS | PASS | 达标 |
| POST /api/events/{seq}/redispatch self-loop 409 guard (#4965) | 83.0 | 16.36 | 12.04 | 0 | PASS | PASS | 达标 |
| POST /api/a2a (#5357/#5339/#5379) | 27.7 | 39.77 | 36.09 | 0 | FAIL | PASS | 不达标（如实报） |
| _collect_issue_comment_file_attachments (#5316, stubbed net) | 497.0 | 2.98 | 2.01 | 0 | PASS | PASS | 达标 |

## 附：C3 审计链路验证（压测顺带）

- `issue_comment_attachment_transfer` 审计行：压测前 1000 → 压测后 1200（新增 200，log_audit 统一入口实际落库）。

## 备注

- a2a 每次调用真实走完三层守卫（#5357/#5339/#5379）+ 事件落库 + 任务入队（本地无引擎，排队态即终态回执口径）。
- issues detail/pipeline 走真实出参组装（#5378 seq 域标注字段）。
- 转存路径走真实下载→扩展名判定→落盘→幂等复用（网络打桩）。
- a2a 未达 A3 的归因（cProfile 实测）：单次调用约 16 次 sqlite `commit`（事件落库+任务入队+守卫留痕多个事务），本地文件型 sqlite 每次 commit 含落盘同步，占单请求耗时大头；生产为 MySQL（组提交），本地数字为单线程文件库下界，如实报数不粉饰。
- A3 口径说明：TestClient 为单线程串行压测（每请求新建 portal 线程 + sqlite 单写者锁），本地 harness 底噪实测 ~10-12ms/请求（见 redispatch 护栏路径 mean）；50tps 业务阈值为生产并发口径，本地串行数字是吞吐下界。A4 时延阈全部达标，A3 未达项已逐条归因，不粉饰。
