# Plan: Issue #7697 实现方案

## 改动清单

1. `scripts/install-android-toolchain.sh`（新增，可执行）
   - 参数沿用 `scripts/install-codegraph.sh` 风格：`--src/--prefix/--arch/--force`；
     `--arch` 显式值与主机架构不一致即拒绝安装（两个归档本身架构无关，写错只会
     把错误推迟到运行期）。
   - 默认 `--prefix /opt`，落点 `/opt/android-sdk` 与 `/opt/gradle-user-home`，可被
     `ANDROID_HOME` / `GRADLE_USER_HOME` 环境变量覆盖。
   - 预置 Gradle `8.13` 分发包到 wrapper 缓存布局 `dists/<归档名>/<hash>/`：
     `<归档名>` 取实际使用的归档（all/bin），`<hash>` 取**同一个归档**的下载 URL
     （md5 的 base36），解包后写 `<zip>.ok`；`--prefix/bin/gradle` 软链。
   - 预置 Android cmdline-tools + `platforms;android-35` + `build-tools;35.0.0`，非交互
     `sdkmanager --licenses`；`--prefix/bin/sdkmanager` 软链。
   - 离线优先：`--src` 存在匹配归档直接用；否则 curl 按 `HTTP_TIMEOUT`/`HTTP_RETRY` 下载，
     `GRADLE_DIST_URL`/`ANDROID_CMDLINE_TOOLS_URL` 可覆盖端点。
   - 失败路径：打印 `warning: ...` 并写 `<android_home>/.install-failed`
     （`component`/`expected`/`hint`），非零退出。已装同版本（含 `.ok`）跳过。

2. `scripts/check_gradle_android_env.py`（新增）
   - `--json` 输出；退出码 0=可用 / 1=env_missing / 2=参数或内部错误。
   - 检查顺序：失败标记 → JDK ≥17 → Gradle 8.13 wrapper 缓存（要求解包树 + `.ok` 标记）
     → `platforms/android-35` 与 `build-tools/35.*`。
   - 全部本地检查（java 探测带短超时），不做网络探测；缺失 10s 内返回 `env_missing`。
   - 版本/SDK 读 `GRADLE_VERSION`/`ANDROID_COMPILE_SDK`/`ANDROID_BUILD_TOOLS`，与镜像 ENV 同口径。

3. `scripts/android_preflight.sh`（新增，source 使用）
   - `android_toolchain_preflight <role>`：非 worker 直接返回；脚本位置固定
     `$GRAPE_APP_ROOT/scripts/check_gradle_android_env.py`（镜像内 `/app/scripts`）。
   - 预检非零只输出一行 `warning:`，恒返回 0——启动阶段缺工具链不是阻断条件。

3b. `src/domains/runtime/engine/dependency_check.py`（运行期的硬判定）
   - 工作区是 Android 构建（Gradle 脚本声明 `com.android.*` 插件，字面量 `id` 或经版本目录
     别名 `alias(libs.plugins.android.*)`——后者按 `gradle/libs.versions.toml` 里登记的 id 判定）时，
     任务启动前消费
     `check_gradle_android_env.py` 的退出码；缺失按 `DependencyError` 收口并带
     `code=env_missing`/`component`/`expected`/`hint`。普通 JVM Gradle 工程不判定。
   - 两个装配点（`agent.py` / `direct_executor.py`）共用 `validate_workspace_execution_env`，
     结束的是「缺工具链 → 跑满构建超时」这条路径。

4. `deploy/Dockerfile`
   - apt 层补 `openjdk-17-jdk-headless unzip`，与工具链预置层同受 `GRAPE_PROCESS` 开关约束
     （默认 `worker`：compose 四个服务共用该镜像；不跑 worker 的镜像传 `--build-arg
     GRAPE_PROCESS=server` 省掉 JDK 与 SDK）。包安装失败即构建失败，best-effort 只覆盖安装脚本。
   - 新增 build-arg：`GRADLE_VERSION/GRADLE_DIST_URL/ANDROID_COMPILE_SDK/ANDROID_BUILD_TOOLS/
     ANDROID_CMDLINE_TOOLS_URL/HTTP_TIMEOUT/HTTP_RETRY/INSTALL_ANDROID_TOOLCHAIN`；
     版本类 build-arg 同时写运行期 `ENV`（预检只读 ENV）。
   - `ENV GRADLE_USER_HOME=/opt/gradle-user-home ANDROID_HOME=/opt/android-sdk
     ANDROID_SDK_ROOT=/opt/android-sdk`。
   - 新增独立层：先单独 COPY 安装脚本，再执行安装（失败仅 warning + 标记，不阻断构建）。

5. `deploy/hosted/entrypoint.sh`（`deploy/Dockerfile` 的实际入口）
   - 角色解析前移到托管惰性短路之前；worker 在该短路之前调用
     `android_toolchain_preflight`，自建/四服务形态同样执行。

6. `docker/entrypoint.sh`（root `Dockerfile` 的实际入口）
   - 保留 worker 角色三个路径默认值导出；预检改为 source
     `$GRAPE_APP_ROOT/scripts/android_preflight.sh`（原按入口目录相对定位会指到
     不存在的 `/scripts`）。

7. `Dockerfile`（compose.yaml worker 镜像）
   - `GRAPE_PROCESS=worker` 时安装 JDK17 + unzip + 工具链，落点/ENV 与 `deploy/Dockerfile` 一致；
     `INSTALL_ANDROID_TOOLCHAIN=false` 可跳过。
   - 安装后把 `/opt/gradle-user-home`、`/opt/android-sdk` 归属改为运行用户 `grape`。

8. `compose.yaml` / `deploy/docker-compose.yml`
   - worker 服务：`grape-gradle-cache:/opt/gradle-user-home` 卷（编排根文件系统只读，
     缓存目录必须可写）；注入预检读取的路径/版本键（`${VAR:-默认}`）。
   - 不再注入无运行期消费点的下载端点/超时重试/`GRADLE_MIRROR`。

9. `scripts/install-worker.sh`
   - 新增 `--with-android-toolchain` 可选开关（或环境变量），调用随包安装脚本，失败只告警。

10. `tests/deploy/test_issue_7697_android_toolchain.py`
    - 预检路径：命中 exit 0 / 缺失 exit 1 + env_missing (<10s) / 失败标记 exit 1 /
      只有目录没有 `.ok` 判缺失 / ENV 覆盖版本后按新版本判定。
    - 安装脚本：离线 all/bin 归档 → wrapper 目录名与 hash 与被归档 URL 一致 + `.ok`；
      桩 sdkmanager 完成 SDK 落盘后预检判 ok（安装与预检同口径）；失败路径 warning + 标记。
    - 入口接线：按镜像布局物化 `$APP_ROOT/scripts` 与入口脚本后真实执行，
      worker 触发预检（stub 标记文件）、非 worker 不触发、helper 缺失只告警。
    - 任务接线：Android 工作区 + 缺工具链 → `validate_workspace_execution_env` 抛
      `DependencyError`（含 `code=env_missing`）；工具链齐备放行；普通 JVM Gradle 工程放行。
    - 角色开关：`deploy/Dockerfile` 的 `GRAPE_PROCESS` 默认值，以及包安装层与工具链层各自的
      角色条件。

## 测试 seam

- 预检：命令行 `--json` + 退出码（对外 Contract），用临时目录伪造 JDK/Gradle/SDK 树。
- 安装脚本：命令行参数 + 归档 + 失败标记文件；用桩 sdkmanager/java 跑通，不依赖网络。
- 入口：`GRAPE_APP_ROOT` 指向物化目录后真实执行入口，断言预检是否被调用（不是源码子串比对）。
- Dockerfile：解析 `ARG`/`ENV` 求值，断言运行期版本口径 = build-arg 默认值与覆盖值。