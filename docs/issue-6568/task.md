# 任务拆解：Issue #6568（worker 运行时 JDK 17 供给与 JAVA_HOME 切换）

| # | 切片 | 产物 | 提交 |
|---|------|------|------|
| 1 | 失败测试先行 | tests/runtime/test_issue_6568_jdk_env.py（探测/注入/兼容三组） | test(#6568) |
| 2 | 会话注入层实现 | workspace_cache_env.py 新增 detect_jdk_candidates/inject_jdk_env；maybe_inject_maven_env 返回扩展 | feat(#6568) |
| 3 | 调用点接线 | agent.py / direct_executor.py 日志行扩展 | 同 2 合并 |
| 4 | 镜像供给层 | deploy/Dockerfile（default-jdk-headless + java -version 自证 + GRAPE_JDK_CANDIDATE） | feat(#6568) |
| 5 | 安装器探测层 | install-worker.sh（JDK 探测 + jdk-versions 清单文件 + root 安装 best-effort） | feat(#6568) |
| 6 | 自审查 + 验证 | 全量相关测试 + grep 守卫核对 | — |
