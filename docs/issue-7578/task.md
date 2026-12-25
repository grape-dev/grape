# Task: Issue #7578

> This doc contains no real IP, domain, password, account or token.

- [x] T1 `scripts/check_declared_deps.py`：pyproject `[project].dependencies`（core）与
      `[project.optional-dependencies].worker` ∪ `requirements-worker.txt`（worker）派生期望模块集；
      分发名→import 名映射；缺失清单 + pip 建议；`--check-install-scripts` 断言 install-worker.sh
      的 `WORKER_DEPS` 未落后于 pyproject `[worker]`。
- [x] T2 `scripts/doctor.py::check_core_deps` 改清单驱动，脚本/清单不可读时退回原硬列表；可选依赖仍只 warn。
- [x] T3 `scripts/check-all.sh` 接入预检（含安装脚本断言），缺失即非零退出。
- [x] T4 `tests/runtime/test_issue_5009_health_check_reason.py` 的模块级 `from cubesandbox import ApiError`
      前置 `pytest.importorskip`，SDK 缺席只 skip 本模块。
- [x] T5 `tests/scripts/test_check_declared_deps.py`：清单派生与映射、缺失判定 + pip 建议、CLI 退出码、
      3.10 无 tomllib 的窄解析与 tomllib 同源、安装脚本一致性守卫。
- [x] T6 回归：`tests/scripts`、`tests/runtime/test_cubesandbox.py`、`tests/runtime/test_issue_5009_*`、
      `scripts/check_undefined_names.py`、`scripts/check_duplicate_defs.py`、`scripts/check_f811.py`、ruff。
- [x] T7 文档：`docs/issue-7578/{spec,plan,task}.md`。