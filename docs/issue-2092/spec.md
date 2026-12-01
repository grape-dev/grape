# Issue #2092 Spec：worker 依赖缺 pymysql

> 目标分支：`weekly-13`（squash 后） | 工作基线：`weekly-13` | 优先级：P1 | 类型：bug

## 目标

按文档安装 worker 后，包内 `src/kernel/mysql_compat.py` 可被导入，MySQL 后端部署的
worker 不再在导入链上抛 `ModuleNotFoundError: No module named 'pymysql'`；同时消除
worker 依赖声明（requirements / pyproject / 打包清单 / 安装脚本）之间的漂移。

## 现状（对工作基线逐项核实）

| 位置 | 现状 |
|---|---|
| `requirements-worker.txt` | 声明 aiohttp / bcrypt / click / httpx / opentelemetry×2，**无 pymysql** |
| `pyproject.toml` `[worker]` extra | 仅 aiohttp / bcrypt / click / httpx，**无 pymysql** |
| `src/kernel/worker_package.py::WORKER_DEPS` | 仅 aiohttp / bcrypt / click / httpx（离线 wheel 下载来源），**无 pymysql** |
| `scripts/install-worker.sh` | `WORKER_DEPS="aiohttp bcrypt click httpx"` 硬编码，**不读 requirements-worker.txt** |
| `scripts/install-worker.ps1` | `$workerDeps = @("aiohttp", "bcrypt", "click", "httpx")`，同上 |
| `src/kernel/mysql_compat.py:28` | 模块级无保护 `import pymysql` |
| `src/kernel/session_manager.py:120` | `_is_mysql_backend()` 为真时导入 `mysql_compat` |
| `test_worker_package_import_closure` | 闭包只导入 config / agent，**不覆盖 mysql_compat** |

结论：只补 `requirements-worker.txt` 不能修复真实安装路径（两个安装脚本与离线 wheel
打包都不读该文件），必须四个声明点同源补齐。

## 范围

### In Scope

1. 四个依赖声明点补 `pymysql>=1.1`：`requirements-worker.txt`、`pyproject.toml`
   `[worker]` extra、`src/kernel/worker_package.py::WORKER_DEPS`、
   `scripts/install-worker.sh` 与 `scripts/install-worker.ps1`。
2. worker 依赖安装集与三平台离线 wheel（linux x86_64 / linux aarch64 /
   win_amd64）下载集均覆盖 pymysql 及 cryptography（PyMySQL
   `caching_sha2_password` 认证的运行期依赖）。
3. 新增依赖声明同源一致性守卫测试；`test_worker_package_import_closure` 追加
   `src.kernel.mysql_compat` 与 `src.kernel.session_manager` 导入。

### Out of Scope

- 改 `mysql_compat` 为保护式导入、或将 `mysql_compat.py` 移出 MANIFEST。
- `fastapi` / `SQLAlchemy` / `opentelemetry` 在 pyproject `[worker]` 与
  `WORKER_DEPS` 的历史漂移：本单只保证不引入新漂移，现状记录于守卫测试。
- 服务端 `requirements.txt` 行为变更。

## 验收标准

- [x] 干净 venv 按 worker 依赖安装后 `python -c "import src.kernel.mysql_compat"` 成功。
- [x] `python -c "import src.kernel.session_manager"` 与
  `python -c "import src.domains.runtime.engine.agent"` 在 worker 依赖环境下均成功。
- [x] `DEVOPS_DB_BACKEND=mysql` 且 MySQL 不可达时，失败形态为连接错误而非缺模块。
- [x] 离线 wheels 在三平台均能解析 pymysql，且下载集含 cryptography。
- [x] 一致性守卫测试改动前失败、改动后通过；闭包用例覆盖 mysql_compat / session_manager。
- [x] 现有相关测试通过，服务端 requirements 路径不回退。
