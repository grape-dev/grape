# Issue #7969 — windows-smoke 失效测试路径与配置文件重复定义修复

## 目标

修复 `windows-smoke.yml` 中 #3822 步骤的两个迁移后失效测试路径、`pytest.ini` 重复 `atomic` marker 与缺失 `asyncio_default_fixture_loop_scope`、`configs/platforms/gitlab.json` 重复 `branch_create_form` 键。

## 范围

- `.github/workflows/windows-smoke.yml`：#3822 步骤两个测试路径更新为 `tests/runtime/` 下实际路径。
- `pytest.ini`：合并重复 `atomic` marker 为一条并合并两者语义（Issue 级红/绿切片契约测试 + 真实数据库写入/迁移类原子测试 #512 验收命令），补充 `asyncio_default_fixture_loop_scope = function`。
- `configs/platforms/gitlab.json`：删除重复的 `branch_create_form` 键。
- `tests/runtime/test_issue_7969_ci_config_hygiene.py`：三处配置卫生回归断言。

## 验收

- `windows-smoke.yml` 中 #3822 四个测试文件路径均存在且 pytest 可收集；
- `pytest.ini` 仅保留一条 `atomic` marker 且合并两者语义（切片契约测试 + 真实数据库写入/迁移类原子测试验收命令），pytest 不再输出 `asyncio_default_fixture_loop_scope` 弃用警告；
- `configs/platforms/gitlab.json` 无重复 JSON key，结构校验通过；
- 现有测试不受影响。
