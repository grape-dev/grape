# Plan: Issue #5417

## 方案

1. **依赖装配（根因侧）**：QA 会话用的是 worker venv，缺什么就往 worker 依赖集合里声明什么。
   沿 Issue #5329（ruff）的同一机制，把门禁工具链加入 `[worker]` extra 与各安装清单：
   - `pytest`：`make lint` 尾段与 `make test` 的入口；
   - `pytest-asyncio`：`pytest.ini asyncio_mode = auto` 由它提供；
   - `pytest-timeout`：`pytest.ini timeout = 120`；
   - `SQLAlchemy`：`requirements-worker.txt` 早已声明为必需（D85），安装清单漏装属漂移。
   同步 `install-pull.sh`（第 4 份硬拷贝）并对齐 ruff 漂移。

2. **显式降级（可观测侧）**：新增 `scripts/check_gate_env.py`：
   - 探测门禁工具链 import（pytest / pytest_asyncio / pytest_timeout / ruff）；
   - 以门禁同一解释器执行 `import src.api.main`（探测即门禁的导入检查，lint 不再重复导入），失败时解析
     `No module named 'x'` 取顶层模块名；
   - 每个缺失项给出声明来源（`pyproject.toml` 的 dependencies / optional-dependencies.<extra>
     或 worker 安装清单），未声明则标注 undeclared；
   - 有缺失 → 打印「环境缺失」+ 清单，退出码 3；全部可用 → 静默通过，退出码 0。
   - `Makefile` 的 `lint` / `test` 以它为前置依赖，缺依赖时先显式报清单，不落到
     `ModuleNotFoundError`。

## 关键决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 依赖落地 | 每次审查在工作树建 `.venv` 装 `.[dev]` vs worker venv 预置工具链 | worker venv 预置 | QA 复用 worker venv；每树建 venv 需网络与分钟级安装，离线 worker 不可用；#5329 已确立该机制 |
| 探测口径 | 维护一份门禁依赖常量清单 vs 直接跑导入检查 | 直接跑导入检查 | 常量清单会与 pyproject 漂移；导入失败是同一判据 |
| 缺失时行为 | 跳过/静默 vs 显式清单 + 非零退出 | 显式清单 + 退出码 3 | REQ-D15 要求区分「PR 真失败」与「环境无法执行」 |

## 验证

- `python3 scripts/check_gate_env.py`（本机全依赖）→ 0；
- 用 `-c 'import nonexistent_mod'` 注入缺失模块 → 清单含模块名与来源标注；
- `python3 -m pytest tests/kernel/test_worker_deps_lists_sync.py tests/scripts/test_check_gate_env.py tests/runtime/test_worker_package.py -q`。