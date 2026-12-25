# Issue #7969 — 实施计划

## 改动点

| 文件 | 改动 |
|------|------|
| `.github/workflows/windows-smoke.yml` | #3822 步骤中 `tests/test_issue_3822_engine_model_prefix.py`、`tests/test_issue_3822_hermes_fallback.py` 改为 `tests/runtime/` 路径 |
| `pytest.ini` | 删除重复的 `atomic` marker 行；在 `asyncio_mode = auto` 下补充 `asyncio_default_fixture_loop_scope = function` |
| `configs/platforms/gitlab.json` | 删除第二处 `branch_create_form` 键定义，保留第一处 |
| `tests/runtime/test_issue_7969_ci_config_hygiene.py` | 断言 workflow #3822 四个路径存在、pytest.ini 无重复 marker 且已设 loop scope、gitlab.json 无重复键 |

## 验证

- `python3 -m pytest tests/runtime/test_issue_7969_ci_config_hygiene.py -v`
- `python3 -m pytest` 收集 #3822 四个文件
- `python3 -c "import json; json.load(open('configs/platforms/gitlab.json'))"`
