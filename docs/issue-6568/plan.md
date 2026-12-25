# 方案：worker 运行时 JDK 17 供给与 JAVA_HOME 切换（Issue #6568）

## 设计原则

对齐 #5176（Maven 工作区缓存）的三层形态：**供给层**（镜像/安装器，静态）+
**会话注入层**（运行时按 Maven 项目特征注入 env，非 Maven 零副作用）。不改
默认 JDK；切换权留给会话（显式 `export JAVA_HOME`）。

## 改动清单

### 1. `deploy/Dockerfile`（供给层：镜像内装 JDK 17）

- 在系统依赖 RUN 层追加 `default-jdk-headless`（Debian `openjdk-17-jdk-headless`
  的 portable 别名；python:3.12-slim 基底即 Debian bookworm，默认 JDK = 17，
  且 headless 无 GUI 依赖，镜像体积增量最小）。
- 同层回显 `java -version`（构建期自证 JDK 17 在场）。
- `ENV GRAPE_JDK_CANDIDATE=/usr/lib/jvm/java-17-openjdk-<arch>` —— 把 JDK17
  稳定路径暴露为镜像级环境变量，容器内会话可直接引用。
  arch 差异由 shell 展开而非硬编码单架构。

### 2. `scripts/install-worker.sh`（安装器探测层：宿主机 JDK 清单）

- 新增 `install_jdk17`/探测段（对齐 install_bwrap/install_codegraph 的
  best-effort 风格）：探测 `/usr/lib/jvm/` 下已有 JDK（11/17/21…），root
  模式尝试 `apt-get install openjdk-17-jdk-headless`（失败仅告警不阻断）。
- 生成清单文件 `$CFG_DIR/jdk-versions`：每行 `<version> <JAVA_HOME 路径>`，
  幂等覆盖；无任何 JDK 时写入空清单并告警。
- 普通用户（非 root）：只探测不安装，提示手动安装命令。

### 3. `src/domains/runtime/engine/workspace_cache_env.py`（会话注入层）

新增 JDK 候选探测与注入（与 Maven 缓存注入同模块、同调用点）：

- `detect_jdk_candidates()`：扫 `/usr/lib/jvm/*` 目录名解析版本号，返回
  `[(major, path)]`（升序）。
- `inject_jdk_env(env, workdir)`：Maven 项目（复用 `is_maven_project`）时写
  `GRAPE_JAVA_HOME_CANDIDATES=<path17:path11...>`（冒号分隔、17 优先）；
  env 已有 `JAVA_HOME` 或候选为空时不改写、不注入（向后兼容：会话显式
  选择权 > 平台注入）。
- 返回 out dict（`applicable/jdk17_home/candidates`），调用方记日志。
- `maybe_inject_maven_env` 返回值追加 `jdk17_home`/`jdk_candidates` 字段。

### 4. 调用点接线（agent.py / direct_executor.py）

两处 `maybe_inject_maven_env` 调用后的日志行追加 JDK 候选信息（仅 Maven
项目命中时），不动其它逻辑。

## 测试 seam

公开函数 `inject_jdk_env` / `detect_jdk_candidates` / `maybe_inject_maven_env`
返回值（tests/runtime/test_issue_6568_jdk_env.py，对齐 #5176 测试文件形态）：
- candidates 探测与排序（伪造 /usr/lib/jvm 结构，monkeypatch）；
- Maven 项目注入 `GRAPE_JAVA_HOME_CANDIDATES`；显式 JAVA_HOME 不覆盖；
- 非 Maven 项目零副作用；无候选零副作用；
- Dockerfile/install-worker.sh 文本守卫（grep 断言，参照既有 install-worker
  文本断言测试先例）。

## 不做

- 不改默认 `JAVA_HOME`/`PATH`（向后兼容硬约束）；运行时自动切 JDK（留待
  pom target 感知，超出本单）。
- 不动业务仓 AGENTS.md（前序裁定）。
