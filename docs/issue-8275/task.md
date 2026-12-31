# Issue #8275 — 任务拆解

- [x] T1 `config.py` 消费 `GRAPE_LOG_QUIET` / `GRAPE_LOG_STDERR_LEVEL` 并控制 stderr handler 级别
- [x] T2 分支守卫两套入口模板统一安静日志环境
- [x] T3 新增 stderr 边界回归测试（静默、显式覆盖、导入链、fail-open）
- [x] T4 更新需求/方案/任务文档并完成自审查
- [x] T5 递增 `HOOK_TEMPLATE_VERSION` 至 `2028-19` 并补存量 hook 重写用例
- [x] T6 将新增回归套件登记进 CI `lint.yml`
