# Issue #7735 Plan

## 改动
- `src/domains/runtime/engine/workspace_cache_env.py`
  - 解析 `.npmrc` registry 与仓库/子目录锁文件。
  - `resolve_npm_registry` 实现 显式 > 映射 > 回退 > 仓库原值。
  - `inject_npm_workspace_env` 注入 npm_config_* / yarn / pnpm 进程级配置与可写缓存。
  - `preseed_npm_cache` 按锁文件内容哈希从 seed 根复制缓存内容，幂等且缺失不报错。
- `src/domains/runtime/engine/dependency_check.py`
  - HTTP HEAD 短超时探测（默认 3s，可配）。
  - `preflight_npm_registry` 告警并写 env_degrade（sub_item=npm:registry）。
  - `classify_npm_build_failure` 基于探测/输出证据区分环境不可用与代码失败。
  - `annotate_npm_degrade_text` 在终态结果前保留环境不可达标记。
  - `record_env_degrade` 按 error_code + sub_item 幂等覆盖，保留 pre-push 与 npm 记录。
- 装配点：`agent.py`、`direct_executor.py` 注入缓存/依赖源并执行预检；ACP 子进程
  白名单透传 npm/yarn/pnpm 配置键；仓库声明拒绝依赖源控制键。

## 验证
- `tests/runtime/test_issue_7735_npm_registry.py` 覆盖配置优先级、探测超时/不可达、
  缓存命中/无缓存、归类正反例与 env 透传。
- 回归既有 workspace cache / pre-push env / native arch / env contract 测试。