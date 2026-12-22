# Task: Issue #7697

- [ ] T1 新增 `scripts/install-android-toolchain.sh`（幂等、离线优先、显式降级 + 标记）。
- [ ] T2 新增 `scripts/check_gradle_android_env.py`（--json、0/1/2、env_missing 结构化）。
- [ ] T3 `deploy/Dockerfile`：JDK17 + unzip + 独立预置层 + build-arg/ENV。
- [ ] T4 `docker/entrypoint.sh`：worker 默认变量导出 + 启动预检只告警。
- [ ] T5 `deploy/docker-compose.yml`：worker 变量与缓存卷（默认向后兼容）。
- [ ] T6 `scripts/install-worker.sh`：可选安装步骤。
- [ ] T7 新增预检三路径 + 失败降级 + compose/entrypoint 测试，跑既有测试回归。
- [ ] T8 自审查 + 增量敏感扫描 + 建 PR + 评论 + A2A QA。