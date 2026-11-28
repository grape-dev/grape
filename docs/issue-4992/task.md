# Issue #4992 任务拆解

| # | 任务 | 落点 | 状态 |
|---|------|------|------|
| T1 | labels 写判据（method+path+body） | `src/api/git_repo_api.py::_is_labels_write` | 完成 |
| T2 | 403 原因码二分 + 可行动提示 | `src/api/git_repo_api.py::_labels_write_403_error_code` / `_vcs_req` | 完成 |
| T3 | 行为用例：两类原因码 / 回落 / 非 labels 回归 / 401 / 去 labels 成功 / PR 标签通道 | `tests/api/test_issue_4992_labels_write_403_reasons.py` | 完成（29 passed） |
| T4 | 仓内 API 文档补两个原因码 + 透传口径 | `docs/openapi/10-git-repos.md` | 完成 |
| T5 | 跨仓 issue-cli 文档（权限口径 + 一次失败即转人工） | `grape-dev/grape-skills#12182` | 关联跟踪（不在本基线） |
| T6 | CI 门禁登记（复审 Required） | `.github/workflows/lint.yml` lint job | 完成（#4992 套件 + #4351 回归） |
| T7 | PR 标签写判据扩展（复审 Optional） | `src/api/git_repo_api.py::_is_labels_write`（`PATCH /pulls/{n}`） | 完成 |

## 验证

- `tests/api/test_issue_4992_labels_write_403_reasons.py`：29 passed
- `tests/api/test_issue_4351_comment_credential_receipt.py`：通过（已随 T6 登记 CI）
- `make lint` 等价项（import OK / undefined-name 0 / duplicate-defs 0 / F811 基线持平）、
  `scripts/check-arch.py`：PASS