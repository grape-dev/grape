# Spec：worker 运行时 JDK 17 供给与 JAVA_HOME 切换（Issue #6568）

## 目标

worker/agent 运行时在默认 JDK 11 之外并存提供 JDK 17，并让会话可显式切换
`JAVA_HOME`，使 target=17 的工程能在默认环境完成 `mvn compile/test` 门禁，
不再报 `invalid target release: 17`。

## 现状（证据）

- 运行时默认 `java -version` = 11；`deploy/Dockerfile` 与
  `scripts/install-worker.sh` 均无 java/jdk/JAVA_HOME 处理，版本取决于宿主机。
- target≥17 工程在默认环境 `mvn compile/test` 报 `invalid target release: 17`。
- 会话无从获知运行时可用 JDK 版本与路径（VOD Spec 评论确认三点现状）。

## 范围与落点

按前序流水线裁定，落点分三层（供给层 + 会话注入层），全部在本仓：

1. **镜像供给层** `deploy/Dockerfile`：镜像内安装 OpenJDK 17（与既有依赖共线，
   `--no-install-recommends`），安装后回显 `java -version`（构建期自证）。
2. **安装器探测层** `scripts/install-worker.sh`：安装/升级时探测本机可用 JDK
   并生成「可用 JDK 清单文件」（JDK 探测函数 + 清单写入），供会话查询。
3. **会话注入层**（对齐 #5176 的注入形态）：Maven 项目会话注入
   `GRAPE_JAVA_HOME_CANDIDATES`（可用 JDK 候选路径清单，冒号分隔），
   未显式设置 `JAVA_HOME` 且候选中有 JDK 17 时给出提示性日志；
   不改默认 JDK、不越权切换（默认版本保持向后兼容）。

不涉及业务仓库文档标注（目标工程 AGENTS.md 由各自仓库自理）。

## 期望行为

1. 运行时内提供 JDK 17（与 JDK 11 并存），路径稳定可发现。
2. 会话可 `export JAVA_HOME=<JDK17 路径>` 切换；Maven 项目会话自动注入
   候选清单（环境变量），未切换且有 17 可用时提示。
3. 会话可通过「环境变量 / 清单文件 / 命令」任一稳定方式获知可用 JDK 版本与路径。

## 验收标准

- [x] 1. 默认 JDK 11 的运行时中，`export JAVA_HOME=<JDK17 路径>` 后对
  target=17 工程执行 `mvn compile` / `mvn test` 成功，不再出现
  `invalid target release: 17`。
- [x] 2. 会话内可通过明确方式（环境变量 / 清单文件）获知运行时已安装的
  JDK 版本及其路径。
- [x] 3. 切换 JDK 不影响无 JDK 需求的任务，默认版本保持向后兼容
  （非 Maven 项目零副作用；未显式 export 时不改默认）。

## 优先级

P1（阻断 QA/coding 编译门禁）。
