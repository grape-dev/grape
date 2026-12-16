# Issue #6888 方案设计（Plan）

## 决策

| 决策 | 选项 | 选择 | 理由 |
|---|---|---|---|
| 日志 handler 归属 | 依赖 root（现状）/ 平台 logger 自持 | 平台 logger 自持 + `propagate=False` | 宿主已配 root 时 `basicConfig` 是空操作，平台日志才会漏到 CLI 的 stdout |
| 日志流 | stdout / stderr | 显式 stderr | 与命令结果流分离；`StreamHandler()` 的隐式默认在宿主替换 `sys.stderr` 时不可控 |
| 降级 | 新增开关 / 复用 `LOG_LEVEL` | 复用 `LOG_LEVEL` | 已有解析路径，运维面零新增概念 |
| 脱敏匹配 | 词干包含 / 精确标识符 | 精确标识符 | 连字符普通词（`no-token=1`）不再被误伤 |
| 脱敏粒度 | 整段重写 / 仅值替换 | 仅值替换 | 保留 `key: value` 的分隔符与命中值之后的文本 |

## 改动点

1. `src/kernel/config.py`
   - `_stream_handler` 显式绑定 `sys.stderr`。
   - handler 同时挂到 `devops-bot` logger，`setLevel(_LOG_LEVEL)`，`propagate=False`。
   - 保留 `logging.basicConfig(...)`：root 未被宿主配置时，第三方库仍按原样落 stderr + 文件。
2. `src/domains/insight/observability/logs.py`
   - `_TOKEN_RES[1]` 的 key 改为敏感 key 精确清单、整标识符边界匹配（`(?<![\w-])` / `(?![\w-])`）。
   - 命名分组 `key` / `sep` / `value`；替换只换 `value`，`key` 与 `sep` 原样保留。
   - 值终止符集合扩充到收尾标点（`)` `}` `]` `>`、`,` `;` 与全角标点），避免吞掉后续文本。
3. 回归用例
   - `tests/kernel/test_issue_6888_platform_log_stream.py`：宿主 root 已配 stdout 时的落点 + `LOG_LEVEL` 降级。
   - `tests/insight/test_issue_6888_redact_precision.py`：分隔符保留、后续字符不吞、精确标识符、敏感 key 仍打码。

## 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 收紧 key 匹配后漏打某个真实凭据 key | High | 清单覆盖常见凭据标识符；真实凭据值的 `tk_`/`gcw_`/`rta_` 前缀规则不受 key 名影响；`URL user:pass`、`Authorization` 规则不变 |
| `propagate=False` 影响宿主对平台日志的采集 | Med | 平台日志本就要求只走 stderr + 文件；采集侧读文件/重定向 stderr 不受影响 |
| 值终止符过宽导致值截断后泄露尾段 | Med | 终止符只收紧到标点，`.`/`:` 等值内常见字符不在终止符集合内 |

## 测试 seam

- 日志：进程级 `python -c`（import 期行为，无法在进程内重复配置），沿用
  `tests/runtime/test_issue_2933_readonly_log_failopen.py` 的子进程口径。
- 脱敏：`src.domains.insight.observability.logs.redact`（公开纯函数，入库前与用户面共用）。