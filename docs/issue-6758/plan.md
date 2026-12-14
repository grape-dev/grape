# Issue #6758 — 方案设计（plan）

## 1. 现状与落点

| 位置 | 现状 | 问题 |
|---|---|---|
| `src/domains/runtime/engine/probe_dispatch.py:8` | `_PROBE_TIMEOUT = 30` 模块常量 | 所有 cli_run 引擎共用固定 30s，慢响应模型被截断误判 |
| `src/domains/runtime/engine/probe_dispatch.py:199` | `_timeout = min(float(_PROBE_TIMEOUT), _remaining)` | 预算不可配置、无上下界 |
| `src/domains/runtime/engine/probe_dispatch.py` 超时分支 | `error=f"timeout ({_timeout:.0f}s)"` | 不报告耗时，失败原因不可分类 |
| `src/domains/runtime/engine/descriptors/codex.json` | `probe.mode/command`，无预算 | Codex 需要 180s 预算但无处声明 |

## 2. 目标形态

### 2.1 预算解析（可配置 + 上下界）

新增 `probe_timeout_budget(engine_name) -> float`：

- 优先级：`RUNTIME_PROBE_TIMEOUT_<ENGINE>`（引擎名大写、`-` 转 `_`）>
  descriptor `probe.timeout` > 缺省 `_PROBE_TIMEOUT = 30.0`；
- 非数值 / 非有限值回退缺省并 `log.warning`；
- 有效值 clamp 到 `[_PROBE_TIMEOUT_MIN=5.0, _PROBE_TIMEOUT_MAX=600.0]`，越界告警；
- 缺省回退保持既有行为：未声明预算的引擎仍为 30s。

descriptor 侧新增可选字段 `probe.timeout`，`_validate` 校验为正数（秒）；Codex 声明 180。

### 2.2 cli_run 派发使用预算

`probe_deep` 的 cli_run 分支改为 `_budget = probe_timeout_budget(engine_name)`，
实际超时 `_timeout = _budget`（有 deadline 时取 `min(_budget, _remaining)`）。
总预算 `_PROBE_TOTAL_BUDGET` 语义不变，仍是跨引擎收口上界。

### 2.3 报告预算/耗时 + 失败分类

- 所有 cli_run 结果携带 `budget`（实际生效超时）与 `latency`（耗时）；
- 失败附加 `reason`：
  - `model_timeout`：`subprocess.TimeoutExpired`——模型响应慢；
  - `startup`：`FileNotFoundError`、spawn 失败、启动类文本；
  - `auth`：鉴权/凭据类文本（401/403、API Key、未登录等）；
  - `network`：网络/连接/DNS/TLS 类文本；
  - `budget_exhausted`：总预算在本次引擎前已耗尽；
  - `cli_error`：其余非零退出兜底。
- 超时错误文本：`timeout (budget=Xs, elapsed=Ys): model response exceeded budget`。

### 2.4 误判场景

Codex 预算 180s，真实探活 115.9s 在预算内 → 返回 `ok`。其余引擎保持 30s，行为不变。

## 3. 兼容性

- `probe_timeout_budget` 只读 descriptor 与 env，不改动注册表结构与消费者；
- 结果字典新增 `budget`/`reason` 键，现有消费方（`engine_probe` 内存表、
  `routes/runtime.py` probe_* 列）只读取 `status/latency/error/last_probe`，向后兼容；
- 未声明 `probe.timeout` 的引擎预算仍为 30s。

## 4. 文件清单

- `src/domains/runtime/engine/probe_dispatch.py`（预算解析、失败分类、cli_run 使用）
- `src/domains/runtime/engine/descriptor.py`（可选 `probe.timeout` 校验）
- `src/domains/runtime/engine/descriptors/codex.json`（`timeout: 180`）
- `tests/runtime/test_issue_6758_probe_budget.py`（预算边界 + 分类 + 误判场景回归）
- `docs/issue-6758/{spec,plan,task}.md`