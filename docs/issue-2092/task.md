# Issue #2092 任务拆解

- [x] 读 Issue / Spec，核对工作基线五处依赖声明与 import 链
- [x] `requirements-worker.txt` 补 `pymysql>=1.1`（ASCII-only）
- [x] `pyproject.toml [worker]` extra 补 `pymysql>=1.1`
- [x] `src/kernel/worker_package.py::WORKER_DEPS` 补 `pymysql>=1.1`
- [x] `scripts/install-worker.sh` / `install-worker.ps1` 依赖列表补 pymysql
- [x] 离线 wheel 下载集覆盖 pymysql + cryptography（三平台矩阵不变）
- [x] 五处声明点同步声明 `cryptography`（MySQL 8 caching_sha2_password 运行期依赖）
- [x] 新增五声明点一致性守卫测试
- [x] `test_worker_package_import_closure` 覆盖 mysql_compat / session_manager
- [x] 实跑相关测试：`tests/runtime/test_worker_package.py` 33 passed
- [x] 自审查（5 轴 + pre-pr 增量检查）
- [x] 创建 PR 并通知 QA

## PR 审查整改（#1252）

- [x] Required：将 `cryptography` 从 wheel-only 下载集改为硬声明，五处安装来源一致
- [x] Optional：`_requirements_hash()` 纳入 `_wheel_download_requirements()` 文本
- [x] Optional：守卫测试改用 `tomllib` 解析 `pyproject.toml [worker]`
- [x] Nit：勾选 task/spec 验收清单并补 EOF 换行
- [x] Nit：闭包用例注释说明依赖可用性由一致性测试兜底
