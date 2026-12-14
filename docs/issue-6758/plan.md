# Issue #6758 — 方案设计（plan）

## 1. 现状与落点

| 位置 | 现状 | 问题 |
|---|---|---|
| `src/domains/runtime/engine/probe_dispatch.py:8` | `_PROBE_TIMEOUT = 30` 模块常量 | 所有 cli_run 引擎共用固定 30s，慢响应模型被截断误判 |
| `src/domains/runtime/engine/probe_dispatch.py` cli_run 分支 | `_timeout = min(float(_PROBE_TIMEOUT), _remaining)` | 预算不可配置、无上下界 |
| `src/domains/runtime/engine/probe_dispatch.py` 超时分支 | `error=f"timeout ({_timeout:.0f}s)"` | 不报告耗时，失败原因不可分类 |
| `src/domains/runtime/engine/descriptors/codex.json` | `probe.mode/command`，无预算 | Codex 需要 180s 预算但无处声明 |
| `src/domains/runtime/routes/runtime.py` 心跳消费 | 只写 `probe_status/latency/last/error` | `reason` 在落库前被丢弃，分类对运维不可见 |

## 2. 目标形态

### 2.1 预算解析（可配置 + 上下界）

新增 `probe_timeout_budget(engine_name, descriptor=None) -> float`：

- 优先级：`RUNTIME_PROBE_TIMEOUT_<ENGINE>`（引擎名大写、`-` 转 `_`）>
  descriptor `probe.timeout` > 缺省 `_PROBE_TIMEOUT = 30.0`；
- 非数值 / 非有限值回退缺省并 `log.warning`；
- 有效值 clamp 到 `[_PROBE_TIMEOUT_MIN=5.0, _PROBE_TIMEOUT_MAX=600.0]`，越界告警；
- 缺省回退保持既有行为：未声明预算的引擎仍为 30s；
- `descriptor` 已解析时由调用方传入（`probe_deep` 已持有），不再重复查注册表。

descriptor 侧新增可选字段 `probe.timeout`，`_validate` 校验为正的有限数（秒，
`1e999` 这类解析成 `inf` 的声明被校验挡下，与消费侧 `isfinite` 口径一致）；
Codex 声明 180。该字段只作用于 `cli_run` 分支，`acp_handshake` 引擎的超时由 ACP
deadline 链路承担，声明不生效。

数值五源登记（`templates/numerical-recommendation.md`，详版登记在
`probe_dispatch.py` 常量注释）：

| 数值 | Kind | 依据 | Confidence |
|---|---|---|---|
| `_PROBE_TIMEOUT` 30s | 策略缺省 | descriptor 未声明时的单引擎预算，非实测 | provisional |
| `_PROBE_TIMEOUT_MIN` 5s | 护栏边界 | 非实测，仅防呆；低于此值冷启动握手未完成即截断 | — |
| `_PROBE_TIMEOUT_MAX` 600s | 护栏边界 | 非实测，仅防呆；高于此值单引擎可独占整轮补探周期 | — |
| codex `probe.timeout` 180s | 实测下界 + 未量化余量 | 实测 115.9s（Issue #6758 单引擎单次探活），余量 64.1s | provisional，`<undecided: 需多引擎冷启动超时实测 p95 收紧余量>` |

### 2.2 cli_run 派发使用预算

`probe_deep` 的 cli_run 分支改为 `_budget = probe_timeout_budget(engine_name, d)`，
实际超时 `_timeout = _budget`（有 deadline 时取 `min(_budget, _remaining)`）。
总预算 `_PROBE_TOTAL_BUDGET` 语义不变，仍是跨引擎收口上界。

### 2.3 报告预算/耗时 + 失败分类

- 所有 cli_run 结果携带 `budget`（实际生效超时，deadline 已压窄）与
  `configured_budget`（配置预算）与 `latency`（耗时）：同一个键不承载两种语义，
  下游按 `budget` 判断实际等了多久；本引擎未被探就返回（预检/钩子未注册/总预算
  在它之前耗尽）时 `budget=0.0` 表示没为等待开出窗口，`configured_budget` 仍是
  该引擎的配置预算；
- **每个 fail 出口都带 `reason`**（不只跑完子进程的那几个）：`probe_deep` 自身返回
  的出口、ACP 实现回传的失败（补 `acp_error`，实现侧只报 error/retryable）、worker
  级预算耗尽出口都不留空——空串在 `probe_reason` 列上等于「本机未上报」，运维读到的
  失败会没有原因。判据按结构化信号优先：
  - `model_timeout`：`subprocess.TimeoutExpired`，或 CLI 自报 `timed out`/`timeout`
    ——模型响应慢，指向网络/鉴权会把排查引向死路；
  - `startup`：`FileNotFoundError`、`OSError` 的 `ENOENT/EACCES/ENOEXEC`、spawn 失败、
    启动类文本；
  - `auth`：退出码 401/403 或带边界的 `\b401\b`/`\b403\b`，或 API Key/未登录类文本；
  - `network`：连接/DNS/TLS 类标记（含 `connection timed out`、`ETIMEDOUT`）；
  - `budget_exhausted`：总预算在本次引擎前已耗尽（此时 `budget=0`）；
  - `acp_error`：ACP 握手/会话步失败，细分原因见 `probe_error`；
  - `cli_error`：预检与钩子未注册（未进到跑命令那一步），以及其余非零退出兜底。
- 超时错误文本：`timeout (budget=Xs, elapsed=Ys): model response exceeded budget`。

### 2.4 失败原因落库与看板

- 注册式迁移 `202612140001` 给 `agent_runtimes` 补 `probe_reason VARCHAR(32)`；
- `routes/runtime.py` 心跳消费把上报的 `reason` 写入该列（五个 UPDATE 分支同口径，
  幂等重放分支同样刷新）；
- `public.dashboard_runtime_rows` 补选该列，`insight/routes/dashboard.py` 在
  `runtimes.list[]` 下发 `probe_reason`——失败分类与 `probe_error` 同样可查。

### 2.5 误判场景

Codex 预算 180s，真实探活 115.9s 在预算内 → 返回 `ok`。其余引擎保持 30s，行为不变。

## 3. 兼容性

- `probe_timeout_budget` 只读 descriptor 与 env，不改动注册表结构；
- 结果字典新增 `configured_budget`/`reason` 键，现有消费方（`engine_probe` 内存表、
  `routes/runtime.py` probe_* 列）只读取 `status/latency/error/last_probe`，向后兼容；
- `agent_runtimes.probe_reason` 由注册式迁移补列，存量库启动时自动补；老 worker
  不上报 `reason` 时写空串，读侧按空值处理，不影响既有判定；
- 未声明 `probe.timeout` 的引擎预算仍为 30s。

## 4. 文件清单

- `src/domains/runtime/engine/probe_dispatch.py`（预算解析、失败分类、cli_run 使用）
- `src/domains/runtime/engine/descriptor.py`（可选 `probe.timeout` 校验）
- `src/domains/runtime/engine/descriptors/codex.json`（`timeout: 180`）
- `src/domains/runtime/migrations/probe_reason_column.py` + `src/api/db_setup.py`（补列登记）
- `src/domains/runtime/routes/runtime.py`（心跳写 `probe_reason`）
- `src/domains/runtime/public/__init__.py` + `src/domains/insight/routes/dashboard.py`（看板下发）
- `tests/runtime/test_issue_6758_probe_budget.py`（预算边界 + 分类 + 误判场景 + 落库回归）
- `.github/workflows/lint.yml`（新增套件 CI 入口）
- `docs/issue-6758/{spec,plan,task}.md`