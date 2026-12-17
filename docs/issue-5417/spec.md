# Spec: Issue #5417 — QA 审查 worktree 无法复跑门禁（dev 依赖缺失）

## Objective

让 QA 审查会话复用的 worker venv 具备跑项目门禁的工具链（`make lint` / `pytest`），
并在依赖仍缺失时输出「环境缺失 + 缺失模块清单」，把「PR 真失败」与「环境无法执行」区分开
（REQ-D15 对账前提）。

## 现状（Issue #5417 反馈 + 代码核对）

| 事实 | 证据 |
|------|------|
| QA 会话复用 worker venv | `start-worker.sh` 把 `$WORKER_DIR/.venv/bin` 前置进 PATH；worker venv 只装安装脚本的 `WORKER_DEPS` |
| worker venv 只装运行期依赖 | `scripts/install-worker.sh` / `install-worker.ps1` / `src/kernel/worker_package.py:WORKER_DEPS` |
| `make lint` 自己就跑 pytest | `Makefile` 的 `lint` 目标末尾 `$(TEST_PYTHON) -m pytest -q tests/mgmt/... tests/scripts/...` |
| pytest 依赖插件 | `pytest.ini`：`asyncio_mode = auto`（pytest-asyncio）、`timeout = 120`（pytest-timeout） |
| 声明漂移 | `requirements-worker.txt` 已把 `SQLAlchemy>=2.0` 声明为 worker 必需（D85），四份安装清单都没装它 |
| 先例 | Issue #5329 已按同一理由把 ruff 加进 `[worker]` extra（QA 工位 `make lint` 的 F811 门禁） |
| 已有漂移缺陷 | `scripts/install-pull.sh` 的 `WORKER_DEPS` 缺 ruff，`tests/kernel/test_worker_deps_lists_sync.py` 现为红 |

## Scope

### In Scope

- worker 依赖装配补齐门禁工具链：pytest / pytest-asyncio / pytest-timeout / SQLAlchemy，
  同步五处声明点（`pyproject.toml [worker]`、`worker_package.WORKER_DEPS`、
  `install-worker.sh`、`install-worker.ps1`、`requirements-worker.txt`）与 `install-pull.sh`。
- 同源对齐 devbox-sdk 的声明漂移：`pyproject.toml [worker]`、`requirements-worker.txt`、
  `install-worker.ps1` 三处补齐，与 Python 侧 `WORKER_DEPS` 一致。
- 门禁前置探测：`scripts/check_gate_env.py` 在 `make lint` / `make test` 之前运行，
  逐项列出缺失模块 + 声明来源，退出码 3 表示环境缺失；非缺模块的导入失败（SyntaxError /
  NameError 等）单列为「导入链失败（非环境缺失）」保留错误末行，归 PR 代码而非环境。

### Out of Scope

- 只读门禁容器方案（镜像/容器级隔离）。
- node_modules（#11346）、门禁规则本身的增删。
- 为 worker venv 装服务端全量主依赖（uvicorn/paramiko 等）——缺项由探测显式报出，不静默失败。

## Acceptance Criteria

- [ ] 五处声明点 + `install-pull.sh` 的 worker 依赖集合一致含 pytest/pytest-asyncio/pytest-timeout/sqlalchemy。
- [ ] `make lint` / `make test` 在缺依赖环境中先输出「环境缺失」与缺失模块清单（含声明来源），而非 `ModuleNotFoundError`。
- [ ] 探测在依赖齐全时零输出噪声并以 0 退出，不改变门禁既有行为。
- [ ] 现有测试通过；新增用例覆盖探测的缺失清单与来源标注。