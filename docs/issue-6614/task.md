# Issue #6614 任务清单

| # | 任务 | 落点 | 状态 |
|---|------|------|------|
| 1 | 判据新增 `tool_running` 态与在飞上限 | `engine/liveness.py` | 完成 |
| 2 | 在飞事实采集（最后一条工具行，与 `last_tool_call_at` 共用一次扫描） | `engine/task_activity.py::_latest_tool_row`（`open_tool_epoch` 保留为测试/兼容入口） | 完成 |
| 3 | 任务侧消费：非致命诊断收敛 + 收口写可归因 result | `engine/scheduler.py` | 完成 |
| 4 | 云沙箱轮合并窗口封顶 | `engine/cloud_worker.py` | 完成 |
| 5 | 读侧卡片口径同步（剔除 reasoning + 在飞豁免） | `engine/stall_observe.py` | 完成 |
| 6 | 回归用例 | `tests/runtime/test_issue_6614_branch_progress_gate.py` | 完成 |
| 7 | CI 白名单登记（逐文件 job） | `.github/workflows/lint.yml` | 完成 |
| 8 | 文档 | `docs/issue-6614/{spec,plan,task}.md` | 完成 |

## 验证命令

```bash
python -m pytest -q tests/runtime/test_issue_6614_branch_progress_gate.py
python -m pytest -q tests/runtime/test_issue_5222_progress_signal.py \
                  tests/runtime/test_issue_2793_no_progress.py \
                  tests/runtime/test_issue_3741_no_progress_stall.py \
                  tests/runtime/test_issue_3772_no_progress_scan.py \
                  tests/runtime/test_issue_4846_no_progress_attribution.py \
                  tests/runtime/test_issue_5165_timeout_policy.py \
                  tests/runtime/test_issue_5970_atomcode_repeated_step.py
python -m pytest -q tests/runtime/test_issue_4412_stall_observe.py \
                  tests/runtime/test_issue_5361_stall_terminal_gate.py \
                  tests/runtime/test_issue_5453_stall_observe.py \
                  tests/runtime/test_issue_6019_write_payload.py \
                  tests/runtime/test_1071_worker_restart_liveness.py
```

## 待复核决策（Pending）

- `TOOL_IN_FLIGHT_MAX_FACTOR = 4`（2400s @600s 阈值）为 provisional：缺沙箱内工具调用
  墙钟分布采样，沿用读侧既有的 4× 长耗时倍率；env 出口已留。