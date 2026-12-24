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
- `deploy/Dockerfile`：apt 层补 `openjdk-17-jdk-headless` 与 `unzip`，与工具链预置层同受
  `GRAPE_PROCESS` 角色开关约束（默认 `worker`，不跑 worker 的镜像传 `--build-arg
  GRAPE_PROCESS=server` 跳过）；`build-arg` 参数化版本 / 端点 / 超时重试及开关，
  版本类 build-arg 同时写运行期 `ENV`（预检读 ENV，不读 build-arg）。包安装失败即构建失败。
- `src/domains/runtime/engine/dependency_check.py`：Android 构建任务的运行期硬判定——工作区
  Gradle 脚本声明 `com.android.*` 插件（字面量 `id` 或经版本目录别名
  `alias(libs.plugins.android.*)`，别名按 `gradle/libs.versions.toml` 里登记的 id 判定）时，
  任务启动前消费 `check_gradle_android_env.py` 的
  退出码，缺失按依赖失败收口（`code=env_missing`）。普通 JVM Gradle 工程不判定。
- `Dockerfile`（compose.yaml worker 镜像）：同一预置层只在 `GRAPE_PROCESS=worker` 时执行，
  落点与 `ENV` 与 `deploy/Dockerfile` 一致；运行用户 `grape` 需写 `GRADLE_USER_HOME`，
  只读根文件的编排把该目录挂成卷（`compose.yaml` 的 `grape-gradle-cache`）。
- `scripts/install-android-toolchain.sh`（新增）：幂等、离线优先，镜像层与主机安装共用；
  wrapper 缓存目录按**实际使用的归档**推导（`dists/<归档名>/<该归档 URL 的 hash>/`）并写 `.ok`；
  失败打印显式 warning 并落 `$ANDROID_HOME/.install-failed` 标记（禁止静默）。
- `scripts/check_gradle_android_env.py`（新增）：`--json`，退出码 0/1/2，缺失输出
  `code=env_missing` 与 component/expected/hint；只认 wrapper 布局且要求 `.ok` 标记，
  失败标记存在直接报缺；全部本地检查，不做网络探测。
- `scripts/android_preflight.sh`（新增）：`android_toolchain_preflight <role>` 单一实现，
  worker 入口共用；启动阶段只告警不阻断，脚本位置固定 `$GRAPE_APP_ROOT/scripts`（镜像内
  `/app/scripts`）。
- `deploy/hosted/entrypoint.sh`（`deploy/Dockerfile` 的实际入口）：角色解析与预检置于托管惰性
  短路之前，worker 在自建/四服务形态下同样执行预检。
- `docker/entrypoint.sh`（`Dockerfile` 的实际入口）：source 同一 helper，不再按入口目录
  相对定位（入口在 `/usr/bin/tini`/`/app`，相对路径会指到不存在的 `/scripts`）。
- `deploy/docker-compose.yml`：worker 服务注入预检读取的路径/版本键与缓存卷，全部 `${VAR:-默认}`。
- `scripts/install-worker.sh`：可选步骤（`--with-android-toolchain`）调用同一安装脚本。

### Out of Scope
- 被测仓库构建脚本改动。
- 公网链路带宽治理与镜像源运维。
- 强制主机部署安装工具链（未安装时由预检显式报缺）。

## 降级契约

安装失败不阻断镜像构建，但必须打印显式 warning 并写入 `$ANDROID_HOME/.install-failed`
（内容含 `component`/`expected`/`hint`）。运行期分两段：worker 入口的预检只写一行告警
（缺工具链不是启动阻断条件）；Android 构建任务在启动前消费预检退出码，发现缺失即以
`code=env_missing` 失败，不回落到跑满 400s 构建超时。包安装（JDK/unzip）与工具链的
best-effort 边界不同：包安装失败即镜像构建失败。

## Acceptance Criteria

- [ ] `gradlew --version` 秒级完成且无公网分发包下载（分发包在 `GRADLE_USER_HOME/wrapper/dists`）。
- [ ] `ANDROID_HOME/platforms/android-35` 与 `build-tools/35.*` 存在，licenses 非交互接受。
- [ ] 移除产物后 `check_gradle_android_env.py --json` 10s 内 exit 1 且 `code=env_missing`。
- [ ] Android 工作区缺工具链时任务启动前即失败（`DependencyError` 带 `code=env_missing`），
      普通 JVM Gradle 工程不受影响。
- [ ] `deploy/Dockerfile` 的角色开关可关掉 JDK/SDK 层；包安装失败不被 best-effort 吞掉。
- [ ] 版本/端点/超时重试均可 build-arg 或环境变量覆盖，未设置时等价现状。
- [ ] 既有测试通过；新增测试覆盖预检命中 / 缺失 / 失败标记三路径与 compose/entrypoint 默认值。