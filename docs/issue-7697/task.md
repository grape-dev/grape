# Task: Issue #7697

- [ ] T1 新增 `scripts/install-android-toolchain.sh`（幂等、离线优先、显式降级 + 标记）。
- [ ] T2 新增 `scripts/check_gradle_android_env.py`（--json、0/1/2、env_missing 结构化、`.ok` 判据）。
- [ ] T3 `deploy/Dockerfile`：JDK17 + unzip + 独立预置层 + build-arg 与运行期 ENV 同口径；
  JDK/SDK 层受 `GRAPE_PROCESS` 角色开关约束，包安装失败不被 best-effort 吞掉。
- [ ] T4 新增 `scripts/android_preflight.sh`（worker 入口共用的启动告警调用）。
- [ ] T5 `deploy/hosted/entrypoint.sh`（deploy 镜像真实入口）：预检置于托管惰性短路之前。
- [ ] T6 `docker/entrypoint.sh`（root 镜像真实入口）：委托同一预检 helper 与固定路径。
- [ ] T7 `Dockerfile`（compose.yaml worker）：worker 角色的工具链预置层 + 运行期 ENV。
- [ ] T8 `compose.yaml` / `deploy/docker-compose.yml`：缓存卷与预检输入键。
- [ ] T9 `scripts/install-worker.sh`：可选安装步骤。
- [ ] T9b `src/domains/runtime/engine/dependency_check.py`：Android 工作区在任务启动前消费预检
  退出码，缺失即 `code=env_missing` 失败（普通 JVM Gradle 工程不判定）。
- [ ] T10 测试：预检路径、安装→预检同口径、入口真实执行接线、Dockerfile ARG/ENV 求值；
  登记 `.github/workflows/lint.yml`，跑既有测试回归。
- [ ] T11 自审查 + 增量敏感扫描 + PR 评论 + A2A QA 复审。