# Issue #7968 — 对齐依赖清单（补齐 openpyxl 等）并解除 mysql_compat 对 pymysql 的顶层强依赖

Target Branch: dev-liufei

## Objective
对齐 `pyproject.toml`、`requirements*.txt`、`Makefile` 的依赖与安装说明，使纯 SQLite 安装、Docker 镜像构建与本地开发依赖一致可用；解除 `src/kernel/mysql_compat.py` 对 `pymysql` 的顶层导入强依赖，缺失时在 MySQL 建连路径给出清晰安装提示。

## Scope (In)
- `pyproject.toml` 核心依赖与 `[otel]` extra 对齐 `requirements*.txt`：核心补 `openpyxl>=3.1`，对齐 `httpx>=0.27`、`SQLAlchemy>=2.0` 与 OpenTelemetry 版本上下限；`[worker]` 保持既有安装链声明并与 `requirements-worker.txt` 超集核对。
- `requirements-local.txt` 注释与内容一致：移除与「不含 OBS/MySQL/飞书」冲突的 `pymysql` / `DBUtils` / `lark-oapi`，补齐核心依赖 `click` / `cubesandbox` / `jsonschema`。
- `requirements.txt` 作为生产完整清单包含 `pyproject.toml` 全部核心依赖（已补 `click>=8.0` / `cubesandbox>=0.7`），并由回归测试锁定核心依赖名集合为其子集。
- `Makefile` 的 `install-all` 帮助说明、`.PHONY` 与实际行为一致。
- `src/kernel/mysql_compat.py` 与 `src/kernel/featured_order.py` 的 `pymysql` 改为建连时惰性导入，缺失时给出清晰安装提示。
- 回归测试覆盖纯 SQLite 导入、缺失 `pymysql` 的 MySQL 提示、依赖清单与 Makefile 一致性。

## Out of Scope
- 不修改 SQL 方言翻译逻辑与连接池行为。
- 不改动业务模块的 `db` 调用方式。
- 不新增/升级与本 Issue 无关的依赖版本。

## Technical Approach
- 以 `requirements.txt` / `requirements-worker.txt` 为事实基线反向对齐 `pyproject.toml` 与 `requirements-local.txt`。
- `pymysql` 由模块加载期改为建立 MySQL 连接时惰性导入，统一封装缺包提示（`pymysql>=1.1` / `pip install -e ".[mysql]"`）。
- Dockerfile 依赖层继续从 `pyproject.toml` 安装 `.[mysql,obs,im]`，核心依赖补齐 `openpyxl` 后镜像自动可得。
- 保留 worker 安装链现有依赖集不变，`requirements-worker.txt` 仍作为离线超集（已含 `openpyxl` / otel）与 `pyproject [worker]` 核对。

## Acceptance Criteria
- [x] `pyproject.toml` 核心依赖及 `[worker]`/`[otel]` extra 与 `requirements*.txt` 对齐（含 `openpyxl>=3.1`），Docker 镜像安装链可带出 `openpyxl`
- [x] `requirements-local.txt` 注释与实际内容一致，`Makefile` 的 `install-all` 说明/`.PHONY`/行为一致
- [x] 未安装 `pymysql` 的纯 SQLite 环境下导入 `get_db_backend` 不抛 `ModuleNotFoundError`
- [x] 缺失 `pymysql` 且实际使用 MySQL 后端时报错信息包含明确安装提示
- [x] 现有测试通过，新增回归测试覆盖上述场景

## Risks & Mitigations
- 依赖清单变更影响离线 worker 打包 → `requirements-worker.txt` 超集核对无缺失，未改动 worker 安装脚本与五处一致性守卫。
- `pymysql` 引用遗漏 → 已全仓检索顶层导入，`mysql_compat` 与 `featured_order` 统一走惰性导入。
- 回滚 → 纯配置与导入时机调整，可按单个 commit 回退，不影响数据库结构与 SQL 翻译。