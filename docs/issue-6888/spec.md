# Issue #6888 需求文档（Spec）

## 目标

消除平台对开发者/Agent 的两处输出干扰：

1. 平台 INFO/WARNING 日志混入 CLI 命令结果流（`grape git push` / `grape git status` 的 stdout）。
2. 脱敏器把普通文本重写为 `***` 时连带吞掉命中值之后的字符、并把 `key: value` 改写成 `key=***`。

成功标准：平台日志只落 stderr（与文件），命令结果流干净且可经 `LOG_LEVEL` 降级/静默；
脱敏只替换命中 key 的**值**，分隔符与后续文本原样保留。

## 范围

### In Scope

- `src/kernel/config.py`：平台日志 handler 的落点与传播。
- `src/domains/insight/observability/logs.py`：`redact()` 的 key 匹配与替换粒度。
- 回归测试：日志落点、脱敏粒度。

### Out of Scope

- `grape-cli` 客户端仓库（宿主进程自身的日志配置）。
- `obs_log` 采集链路、既有敏感凭据的宽松化（不得放宽）。
- `src/api/git_repo_api.py` 的评论写入路径：`create_pull_comment` 当前无正文脱敏（已核对），
  `_redact_upstream_snippet` 复用 `logs.redact`，修复随 `logs.redact` 同源生效，不改其域内逻辑。

## 关键现状核对

- `src/kernel/config.py` 的 `logging.StreamHandler()` 默认流即 stderr，**不是**混入源；
  混入源是 `logging.basicConfig(handlers=...)` 在宿主已配置 root 时是不生效的空操作，
  于是 `devops-bot` 记录沿 `propagate=True` 落到宿主的 root handler（CLI 的 stdout）。
  复现：先给 root 装 stdout handler，再导入 `src.kernel.config` 并 `log.info(...)`
  → 该行出现在 stdout。修复前实测命中。
- `src/domains/insight/observability/logs.py` 的 `_TOKEN_RES[1]` 以 `[^\s"',;]+` 取值：
  值后的 `)`、`，`、`。` 等被吞；替换体固定写 `f"{key}=***"`，把 `key: value` 改写成 `key=***`。
  实测：`token: abc123` → `token=***`；`api_key=abc123)` → `api_key=***`；`token=abc，后续` → `token=***`。
- 词干匹配同时命中连字符前缀的普通词：`no-token=1` 被改写为 `no-token=***`。

## 验收标准

- [ ] 宿主 root logger 已配 stdout 时，平台日志不出现于 stdout，仍出现于 stderr。
- [ ] `LOG_LEVEL=error` 时 WARNING 不落 stderr（可降级/静默）。
- [ ] `redact("token: abc123") == "token: ***"`（分隔符保留）。
- [ ] `redact("api_key=abc123)") == "api_key=***)"`、`redact("token=abc，后续") == "token=***，后续"`
      （后续字符不被吞）。
- [ ] `Authorization` 头同样在收尾标点处终止：
      `redact("Authorization: Bearer abc123，后续") == "Authorization: Bearer ***，后续"`。
- [ ] `redact("X-CSRF-TOKEN=abc123") == "X-CSRF-TOKEN=***"`、`redact("Xsrf-Token=abc123") == "Xsrf-Token=***"`
      （CSRF/XSRF 命名的凭据仍打码）。
- [ ] `redact("no-token=1") == "no-token=1"`（整标识符等值匹配，不误伤普通连字符词）。
- [ ] 连字符命名的真实凭据名与头名仍打码：`redact("X-Api-Key: abc123") == "X-Api-Key: ***"`、
      `redact("client-secret=abc123") == "client-secret=***"`（不得放宽既有打码范围）。
- [ ] 已知敏感 key（`password` / `secret` / `token` / `api_key` / `access_token` 等）仍打码，
      `api_key=${API_KEY}` 等变量引用仍原样保留。
- [ ] root 未被宿主配置时平台 logger 保持向 root 传播，root 上挂载的捕获 handler 能收到平台记录
      （既有 `caplog` 用例在任意 pytest 版本下都能捕获）。
- [ ] 既有测试（`tests/insight/test_obs_logs*.py`、`tests/runtime/test_issue_2933_*`、
      `tests/runtime/test_log_redaction.py` 等依赖 `devops-bot` 日志捕获的用例）保持通过。