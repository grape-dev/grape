# Task: Issue #6027

- [x] `_merge_live_authoritative_segments` + `_pipeline_readout` 接入（live 权威去重）
- [x] `events list` 新增 `issue_number` 别名 + 冲突 400
- [x] 更新 `openapi.json` / `help/api/08-events.md` / `help/api/11-issues.md`
- [x] 新增回归测试 `tests/runtime/test_issue_6027_segment_status_alias.py`
- [x] 相关既有测试回归（5378 / 4162 / contracts）
- [x] `make lint`、`scripts/check-arch.py`、AGENTS.md 指定测试