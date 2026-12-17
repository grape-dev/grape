# Task: Issue #5417

- [x] 文档：spec / plan
- [x] 依赖装配：pytest / pytest-asyncio / pytest-timeout / SQLAlchemy 进五处声明点 + install-pull.sh；补齐 install-pull.sh 的 ruff
- [x] 声明漂移修复：`devbox-sdk` 进 `pyproject [worker]` / `requirements-worker.txt` / `install-worker.ps1`（同源守卫原为红）
- [x] 门禁探测：`scripts/check_gate_env.py`（缺失模块清单 + 声明来源 + 退出码 3）
- [x] Makefile：`lint` / `test` 前置 gate-env；`.gitignore` 放行该门禁脚本
- [x] 测试：`tests/scripts/test_check_gate_env.py`（6 例）；回归 `test_worker_deps_lists_sync` / `TestWorkerDependencyConsistency` / `make lint`
- [ ] 提交 + PR + A2A QA