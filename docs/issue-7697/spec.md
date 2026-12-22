# Spec: Issue #7697 — worker 预置 Gradle 8.13 与 Android SDK 35

> 评级：ready | 承接基线：dev-liufei | 参考 Issue 已发布 Spec v2（评论 212467649）。

## Objective

为 grape worker 提供 Gradle 8.13 分发包与 Android SDK 35 的本地可用性：
worker 镜像预置 OpenJDK 17 + Gradle 分发包缓存 + Android SDK 35，
主机部署可通过同一幂等脚本安装，运行期提供结构化环境缺失预检。

## 现状

- `deploy/Dockerfile` 基线为 `python:3.12-slim`，无 JDK、无 unzip、无 Android SDK。
- worker 上执行 `samples/gradlew --version` 会从公网下载 `gradle-8.13-all.zip`
  （约 27KB/s），`./gradlew :androidApp:testDebugUnitTest` 跑满 400s 超时记 BLOCKED。
- 承载点在 worker 镜像与主机安装运行时，不在被测仓库 `xuqingquan/umeng-plus`。

## Scope

### In Scope
- `deploy/Dockerfile`：apt 层补 `openjdk-17-jdk-headless` 与 `unzip`；新增独立预置层调用
  `scripts/install-android-toolchain.sh`；`build-arg` 参数化版本 / 端点 / 超时重试及开关。
- `scripts/install-android-toolchain.sh`（新增）：幂等、离线优先，镜像层与主机安装共用；
  失败打印显式 warning 并落 `$ANDROID_HOME/.install-failed` 标记（禁止静默）。
- `scripts/check_gradle_android_env.py`（新增）：`--json`，退出码 0/1/2，缺失输出
  `code=env_missing` 与 component/expected/hint；失败标记存在直接报缺。
- `docker/entrypoint.sh`：worker 角色导出 `GRADLE_USER_HOME`/`ANDROID_HOME`/`ANDROID_SDK_ROOT`
  默认值；启动时调用预检，只告警不阻断。
- `deploy/docker-compose.yml`：worker 服务注入上述变量与缓存卷，全部 `${VAR:-默认}` 向后兼容。
- `scripts/install-worker.sh`：可选步骤（`--with-android-toolchain`）调用同一安装脚本。

### Out of Scope
- 被测仓库构建脚本改动。
- 公网链路带宽治理与镜像源运维。
- 强制主机部署安装工具链（未安装时由预检显式报缺）。

## 降级契约

安装失败不阻断镜像构建，但必须打印显式 warning 并写入 `$ANDROID_HOME/.install-failed`
（内容含 `component`/`expected`/`hint`）。运行期预检发现标记即输出 `env_missing` 快速失败，
不回落到跑满 400s 超时。

## Acceptance Criteria

- [ ] `gradlew --version` 秒级完成且无公网分发包下载（分发包在 `GRADLE_USER_HOME/wrapper/dists`）。
- [ ] `ANDROID_HOME/platforms/android-35` 与 `build-tools/35.*` 存在，licenses 非交互接受。
- [ ] 移除产物后 `check_gradle_android_env.py --json` 10s 内 exit 1 且 `code=env_missing`。
- [ ] 版本/端点/超时重试均可 build-arg 或环境变量覆盖，未设置时等价现状。
- [ ] 既有测试通过；新增测试覆盖预检命中 / 缺失 / 失败标记三路径与 compose/entrypoint 默认值。