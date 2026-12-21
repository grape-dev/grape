# Issue #7402 — 任务拆解

| # | 切片 | 交付 | 状态 |
|---|---|---|---|
| 1 | 失败出口收敛 | `_create_repo_via_provider` 取代两处 502 折叠分支（异常 + err-dict） | done |
| 2 | 归因日志 | `_log_repo_create_failure`：provider/owner/name/path/exc/upstream_status/attempt/duration_ms，原文脱敏 | done |
| 3 | 分类映射 | `_map_repo_create_failure` 复用 `map_upstream_error`；409 补 `REPO_ALREADY_EXISTS`；超时独立 504 | done |
| 4 | 有界重试 | `_repo_create_failure_kind` + `_repo_create_retry_delay`：429 按 Retry-After(1..30)、连接未建立 1s/3s，各 ≤2 次 | done |
| 5 | 同名预检 | `_precheck_repo_create_duplicate`：命中 409 且建仓 0 次；预检异常降级 | done |
| 6 | 用例 | `tests/mgmt/test_issue_7402_repo_create_failure.py`（10 例） | done |
| 7 | 文档 | `docs/issue-7402/{spec,plan,task}.md` | done |

## 验证

- `python3 -m pytest tests/mgmt/test_issue_7402_repo_create_failure.py -q` → 10 passed
- 建仓相关既有用例（#3354 / #6160 / #4231 / org 建仓选项 / create-targets / 手工绑定）→ 84 passed
- `make lint`：`check_async_blocking` 的 284/282 越界在基线 HEAD 上同样复现（不在本单改动文件内），
  其余脚本（import / undefined-names / duplicate-defs / F811 / db_lock-external-IO）全绿。

## 未做（Out of Scope）

- 不追 502 归零：本单只落归因与语义，定因依赖新日志入库后的第二轮。
- 不改 `_vcs_error_map` 与各 provider 实现。