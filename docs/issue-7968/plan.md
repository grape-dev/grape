# Issue #7968 — 方案设计

## 技术方案
- `pyproject.toml`：核心依赖补 `openpyxl>=3.1`，`httpx` 下限从 `>=0.24` 对齐到 `>=0.27`。
  - `[otel]` 对齐 `requirements.txt`：`opentelemetry-sdk>=1.27,<2`、`opentelemetry-exporter-otlp-proto-grpc>=1.27,<2`、`opentelemetry-exporter-otlp-proto-http>=1.27,<2`、`opentelemetry-instrumentation-fastapi>=0.48b0,<1`、`opentelemetry-instrumentation-httpx>=0.48b0,<1`（保留代码仍引用的 requests 插桩并同步版本带）。
  - `[worker]` 已含 `SQLAlchemy>=2.0` 等安装链依赖，`requirements-worker.txt` 作为离线超集保留 `openpyxl` / otel 声明，不改动 worker 安装脚本。
- `requirements-local.txt`：移除 `pymysql` / `DBUtils` / `lark-oapi`，补齐 `click>=8.0` / `cubesandbox>=0.7` / `jsonschema>=4.18,<5`，使内容与「不含 OBS/MySQL/飞书」注释一致。
- `Makefile`：`install-all` 帮助说明改为实际行为 `(mysql, obs, im)`；`.PHONY` 已包含 `install-all`，保持一致。
- `src/kernel/mysql_compat.py`：删除顶层 `import pymysql`，新增 `_require_pymysql()` 惰性导入并在缺包时抛出带 `pip install "pymysql>=1.1"` / `pip install -e ".[mysql]"` 提示的 `ImportError`；`_pymysql_connect`、`dedicated_connection` 统一经由该函数；模块级 `__getattr__` 保留按需访问 `pymysql` 的兼容路径。
- `src/kernel/featured_order.py`：删除顶层 `import pymysql`，在 `_get_conn` 内复用 `_require_pymysql()`。

## 测试 seam
- 行为 seam：通过子进程屏蔽 `pymysql` 导入后验证 `from src.kernel.mysql_compat import get_db_backend`、`import src.kernel.featured_order` 成功且 `get_db_backend()` 返回 `sqlite`；调用 `_pymysql_connect()` / `dedicated_connection()` 抛出的 `ImportError` 含安装提示。
- 清单 seam：读取 `pyproject.toml`、`requirements-local.txt`、`Makefile`、`Dockerfile` 校验声明一致性。

## 回滚
- 配置与导入时机变更为独立提交，按 commit 回退即可；不涉及数据迁移与 SQL 翻译逻辑。