# Issue #7405 任务拆解

| # | 切片 | 文件 | 测试 |
|---|------|------|------|
| 1 | reason 派生原语（三分支 + 终态字段） | `src/api/event_scope_reason.py`（新增） | `TestReasonDerivation` |
| 2 | 四读入口共用同一出口（含 pipeline 补守卫、status 按台账行仓判定） | `src/domains/runtime/routes/issues.py`、`src/domains/runtime/routes/events.py` | `TestReadEntrypointConsistency` |
| 3 | 403 入仓级负缓存：探测确认 + 退避阶梯 + 停用单告警 + 恢复 | `src/domains/runtime/vcs/issue_poll_breaker.py`、`src/domains/runtime/pipeline/event_pipeline.py` | `TestUnreachableLedger` |
| 4 | 任务超阈值收敛（warn/enforce、幂等、通知） | `src/domains/runtime/vcs/unreachable_task_convergence.py`（新增）、`src/domains/runtime/engine/cleanup.py` | `TestTaskConvergence` |
| 5 | 404 死仓链路契约保持（回归，不改语义） | — | `tests/runtime/test_issue_3759_vcs_breaker.py` 既有用例 |

## 交付顺序

1 → 2 → 3 → 4，每步先跑对应用例再推进；5 为回归门（既有 404 台账用例全绿）。

## 验收命令

```
python3 -m pytest tests/runtime/test_issue_7405_unreachable_reason.py \
  tests/runtime/test_issue_3759_vcs_breaker.py \
  tests/runtime/test_issue_6814_caller_backoff.py \
  tests/api/test_session_repo_scope_integration.py \
  tests/api/test_issue_6006_vcs_403_failure_layer.py -q
make lint
```