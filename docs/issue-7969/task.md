# Issue #7969 — 任务拆解

- [x] 更新 `.github/workflows/windows-smoke.yml` #3822 测试路径并核对四个路径存在。
- [x] 合并 `pytest.ini` 重复 `atomic` marker，补充 `asyncio_default_fixture_loop_scope = function`。
- [x] 删除 `configs/platforms/gitlab.json` 重复 `branch_create_form` 键。
- [x] 新增 `tests/runtime/test_issue_7969_ci_config_hygiene.py` 回归断言并运行相关测试。
