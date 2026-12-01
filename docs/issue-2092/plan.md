# Issue #2092 方案设计

## 根因链

```
install-worker.sh / install-worker.ps1
  → pip install <WORKER_DEPS 硬编码列表>   # 不读 requirements-worker.txt
    → worker venv 无 pymysql
      → src.kernel.session_manager (DEVOPS_DB_BACKEND=mysql)
        → src.kernel.mysql_compat:28 import pymysql
          → ModuleNotFoundError，worker 启动即崩
```

离线路径同理：`worker_package.WORKER_DEPS` 是 `pip download` 的下载源，缺 pymysql
导致随包 wheels 也没有该包。

## 修复策略

以「声明同源 + 一致性守卫」修复，避免再次出现「打包清单发出去、依赖清单没声明」：

1. `requirements-worker.txt`：新增 `pymysql>=1.1`（保持 ASCII-only）。
2. `pyproject.toml [worker]` extra：新增 `"pymysql>=1.1"`。
3. `src/kernel/worker_package.py::WORKER_DEPS`：新增 `"pymysql>=1.1"`。
4. `scripts/install-worker.sh` / `.ps1`：`WORKER_DEPS` / `$workerDeps` 追加 `pymysql`，
   离线与在线两条安装路径都覆盖。
5. 离线 wheel 与安装列表同源：`cryptography` 直接声明进五个依赖点，补齐 PyMySQL
   `caching_sha2_password` 认证依赖；`pip download` 与安装脚本均消费同一集合，
   避免「下载了 wheel 却永不安装」（PR #1252 审查 Required）。
6. 守卫测试：
   - 五个声明点均含 pymysql（版本 `>=1.1`）与 cryptography；
   - `pyproject [worker]` / `WORKER_DEPS` / 两个安装脚本的包名集合完全一致；
   - `requirements-worker.txt` 覆盖上述集合（允许其保留 otel 等额外项，记录历史漂移）。
7. `test_worker_package_import_closure` 子进程导入序列追加
   `src.kernel.mysql_compat` 与 `src.kernel.session_manager`。

## 关键决策

| 决策 | 选项 | 选择 | 理由 |
|---|---|---|---|
| 修复方式 | 补声明 / 保护式导入 / 移出 MANIFEST | 补声明 | 风险最低、行为零变化 |
| cryptography | 硬声明 / 仅离线 wheel 下载集 | 硬声明 | PR #1252 审查确认：仅下载不安装导致运行期仍缺库，且每平台多打无消费方 wheel |
| 声明维护 | 多文件各自维护 / 单一事实源生成 | 一致性测试守卫 | 全量重构超范围，测试拦住后续漂移 |

## 风险

| 风险 | 缓解 |
|---|---|
| `_requirements_hash` 变化触发 worker 包重建/重装 | 属预期，发布说明提示 |
| 仅改 requirements 仍漏真实安装路径 | 一致性守卫覆盖五个声明点 |
| 离线 wheel 缺 cryptography 导致 MySQL 8 认证失败 | 五处声明均含 cryptography，三平台矩阵打包并实际安装 |
| 历史依赖漂移（otel 等）被误判为本单回归 | 守卫区分「安装三源必须一致」与「requirements 为超集」 |
