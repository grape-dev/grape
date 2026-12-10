# Issue #6523 任务清单

- [x] `scripts/build-cli-reference-cards.py` 生成脚本（确定、幂等、`--check`）
- [x] `assets/cli-reference/cli-reference-{vod,issue,coding,qa,sre,chat}.md`
- [x] `skill_materialize.py`：`is_soul_only_task` / `read_cli_reference_asset` / `materialize_cli_reference_card` / `cli_reference_pointer_line`
- [x] `agent._materialize_worker_skill` soul-only 分支
- [x] `event_pipeline._materialize_direct_workdir` soul-only 分支
- [x] 回归测试 `tests/runtime/test_issue_6523_cli_reference_card.py`
- [x] 文档 spec/plan/task
- [ ] PR 创建与 QA 交办

## 验证

```bash
python3 scripts/build-cli-reference-cards.py --skills-root <synced-skills> --check
python3 -m pytest tests/runtime/test_issue_6523_cli_reference_card.py -q
```