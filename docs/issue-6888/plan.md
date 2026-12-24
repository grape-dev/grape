# Issue #6888 方案设计（Plan）

## 决策

| 决策 | 选项 | 选择 | 理由 |
|---|---|---|---|
| 日志 handler 归属 | 依赖 root（现状）/ 平台 logger 自持 | root 未被配置时经 root 传播；宿主已配 root 时平台 logger 自持 + `propagate=False` | 宿主已配 root 时 `basicConfig` 是空操作，平台日志才会漏到 CLI 的 stdout；root 干净时保持传播以兼容既有日志采集约定 |
| 日志流 | stdout / stderr | 显式 stderr | 与命令结果流分离；`StreamHandler()` 的隐式默认在宿主替换 `sys.stderr` 时不可控 |
| 降级 | 新增开关 / 复用 `LOG_LEVEL` | 复用 `LOG_LEVEL` | 已有解析路径，运维面零新增概念 |
| 脱敏匹配 | 词干包含 / 整标识符等值 | 整标识符等值 | 普通连字符词（`no-token=1`）不再被误伤；连字符命名的真实凭据名与头名（`client-secret`、`X-Api-Key`）仍在清单内 |
| 脱敏粒度 | 整段重写 / 仅值替换 | 仅值替换 | 保留 `key: value` 的分隔符与命中值之后的文本 |

## 改动点

1. `src/kernel/config.py`
   - `_stream_handler` 显式绑定 `sys.stderr`。
   - root 未被配置时执行 `logging.basicConfig(...)`，`devops-bot` 沿 root 传播（root 持有平台 handler）；
     第三方库仍按原样落 stderr + 文件，既有 root 日志采集约定不受影响。
   - 宿主已配 root 时，handler 挂到 `devops-bot` logger，`setLevel(_LOG_LEVEL)`，`propagate=False`，
     平台日志只落 stderr + 文件，不进入宿主 root handler。
2. `src/domains/insight/observability/logs.py`
   - `_TOKEN_RES[1]` 的 key 改为「整标识符 + 敏感清单」：`-` 折成 `_` 后与清单等值比对，
     `client-secret` / `X-Api-Key` 等连字符真实凭据名命中，`no-token` / `XXX_TOKEN` 不命中。
   - 命名分组 `key` / `sep` / `value`；替换只换 `value`，`key` 与 `sep` 原样保留。
   - 值终止符集合扩充到收尾括号与标点（`)` `]` `}` `>`、`,` `;` 与全角标点），
     `${VAR}` / `<placeholder>` 由专门的值分支整段识别，避免被括号终止符截成裸前缀。
   - `Authorization: Bearer|Token` 的值采用同一组值分支与终止符，命中值后的文本保留。
3. 回归用例
   - `tests/kernel/test_issue_6888_platform_log_stream.py`：宿主 root 已配 stdout 时的落点、root 未配置时保持传播、`LOG_LEVEL` 降级。
   - `tests/insight/test_issue_6888_redact_precision.py`：分隔符保留、后续字符不吞、普通连字符词不误伤、
     连字符真实凭据名仍打码、敏感 key 仍打码。

## 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 清单外的连字符组合（如 `foo-secret`）不再打码 | Med | 清单按「真实凭据名 / 头名」枚举（含 `csrf_token` / `xsrf_token`）；带前缀的真实密钥值仍由 `tk_`/`gcw_`/`rta_` 前缀规则兜底，`URL user:pass` 与 `Authorization` 规则不受 key 匹配影响 |
| 宿主已配 root 时 `propagate=False` 影响其 root 采集 | Med | 平台日志本就要求只走 stderr + 文件；采集侧可读文件/重定向 stderr；root 未被配置时保持传播 |
| 值终止符过宽导致值截断后泄露尾段 | Med | 终止符只收紧到括号与标点，`.`/`:`/`/` 等值内常见字符不在终止符集合内 |

## 测试 seam

- 日志：进程级 `python -c`（import 期行为，无法在进程内重复配置），沿用
  `tests/runtime/test_issue_2933_readonly_log_failopen.py` 的子进程口径。
- 脱敏：`src.domains.insight.observability.logs.redact`（公开纯函数，入库前与用户面共用）。