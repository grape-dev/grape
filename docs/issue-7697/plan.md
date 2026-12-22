# Plan: Issue #7697 实现方案

## 改动清单

1. `scripts/install-android-toolchain.sh`（新增，可执行）
   - 参数沿用 `scripts/install-codegraph.sh` 风格：`--src/--prefix/--arch/--force`。
   - 默认 `--prefix /opt`，落点 `/opt/android-sdk` 与 `/opt/gradle-user-home`，可被
     `ANDROID_HOME` / `GRADLE_USER_HOME` 环境变量覆盖。
   - 预置 Gradle `8.13` 分发包到 `GRADLE_USER_HOME/wrapper/dists/gradle-8.13-all/<hash>/`，
     写入 `.ok` 标记并解包出 `gradle-8.13/`；`--prefix/bin/gradle` 软链。
   - 预置 Android cmdline-tools + `platforms;android-35` + `build-tools;35.0.0`，非交互
     `sdkmanager --licenses`；`--prefix/bin/sdkmanager` 软链。
   - 离线优先：`--src` 存在匹配归档直接用；否则 curl 按 `HTTP_TIMEOUT`/`HTTP_RETRY` 下载，
     `GRADLE_DIST_URL`/`ANDROID_CMDLINE_TOOLS_URL` 可覆盖端点。
   - 失败路径：打印 `warning: ...` 并写 `<android_home>/.install-failed`
     （`component`/`expected`/`hint`），非零退出。已装同版本跳过（幂等）。

2. `scripts/check_gradle_android_env.py`（新增）
   - `--json` 输出；退出码 0=可用 / 1=env_missing / 2=参数或内部错误。
   - 检查顺序：失败标记 → JDK ≥17 → Gradle 8.13 缓存（或 `GRADLE_DIST_URL` 短超时可探测）
     → `platforms/android-35` 与 `build-tools/35.*`。
   - 全部只做本地存在性检查（java 探测带短超时），缺失 10s 内返回 `env_missing`。

3. `deploy/Dockerfile`
   - apt 层补 `openjdk-17-jdk-headless unzip`（与既有 gcc/g++/git/curl 合并层）。
   - 新增 build-arg：`GRADLE_VERSION/GRADLE_DIST_URL/ANDROID_COMPILE_SDK/ANDROID_BUILD_TOOLS/
     ANDROID_CMDLINE_TOOLS_URL/HTTP_TIMEOUT/HTTP_RETRY/INSTALL_ANDROID_TOOLCHAIN`。
   - `ENV GRADLE_USER_HOME=/opt/gradle-user-home ANDROID_HOME=/opt/android-sdk
     ANDROID_SDK_ROOT=/opt/android-sdk`。
   - 新增独立层：先单独 COPY 安装脚本，再执行安装（失败仅 warning + 标记，不阻断构建）。

4. `docker/entrypoint.sh`
   - worker 角色导出三个变量默认值；启动前调用 `scripts/check_gradle_android_env.py --json`，
     非 0 只输出 `[entrypoint] warning: ...`，不改变启动流程与退出码。

5. `deploy/docker-compose.yml`
   - worker 服务 environment 追加 `GRADLE_USER_HOME`/`ANDROID_HOME`/`ANDROID_SDK_ROOT`/
     `GRADLE_DIST_URL`/`GRADLE_MIRROR`/`ANDROID_CMDLINE_TOOLS_URL`/`HTTP_TIMEOUT`/`HTTP_RETRY`
     （全部 `${VAR:-默认}`）；缓存卷 `grape-gradle-cache:/opt/gradle-user-home`。

6. `scripts/install-worker.sh`
   - 新增 `--with-android-toolchain` 可选开关（或环境变量），调用随包安装脚本，失败只告警。

7. `tests/deploy/test_issue_7697_android_toolchain.py`
   - 预检三路径：命中 exit 0 / 缺失 exit 1 + env_missing (<10s) / 失败标记 exit 1。
   - 安装脚本失败路径：显式 warning + 标记文件落盘 + 非零退出。
   - compose worker 变量默认值与 entrypoint worker 导出/告警接线。

## 测试 seam

- 预检：命令行 `--json` + 退出码（对外 Contract），用临时目录伪造 JDK/Gradle/SDK 树。
- 安装脚本：命令行参数 + 失败标记文件；不依赖网络。
- compose/entrypoint：YAML 解析与脚本文本接线断言（不执行容器入口）。