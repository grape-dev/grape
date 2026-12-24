# Issue #6888 任务拆解（Task）

| 切片 | 变更 | 测试（先红） | 提交 |
|---|---|---|---|
| S1 日志落点 | `src/kernel/config.py`：handler 显式 stderr、挂到 `devops-bot`、`propagate=False`、`LOG_LEVEL` 可降级 | `tests/kernel/test_issue_6888_platform_log_stream.py` | `test(kernel)` → `fix(kernel)` |
| S2 脱敏粒度 | `src/domains/insight/observability/logs.py`：敏感 key 精确匹配、仅替换值、终止符保留后续文本 | `tests/insight/test_issue_6888_redact_precision.py` | `test(insight)` → `fix(insight)` |
| S3 回归 | 既有 `tests/insight/test_obs_logs*.py`、`tests/runtime/test_issue_2933_readonly_log_failopen.py` | 无需新增 | 随 S2 |

验收命令：

```
python3 -m pytest tests/kernel/test_issue_6888_platform_log_stream.py tests/insight/test_issue_6888_redact_precision.py -q
python3 -m pytest tests/insight/test_obs_logs.py tests/insight/test_obs_logs_shell_refs.py tests/runtime/test_issue_2933_readonly_log_failopen.py -q
```