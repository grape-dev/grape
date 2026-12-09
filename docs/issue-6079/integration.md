# Issue #6079 接入契约与消费方改动清单

## 结论：交叉验证点与 step/run 聚合点均不在本仓

本仓快照无 `workflow/src/cross_validate` 源，也无 run/stage 台账存储与 step/run 聚合
生产者。`grape` 只提供共享组件 `src/kernel/llm.py`。因此本 PR 的交付物是：

1. `chat_completion_result` / `LLMCallResult`：每次 LLM 调用返回实际模型与回退标记；
2. `build_fill_record`：per-fill 台账记录，已由 `src/domains/mgmt/routes/skills.py`
   的 AI 填写路径生产写入 fill meta（`model_used` / `per_fill_model` / `prompt_hash`）；
3. `classify_fill_rounds` / `aggregate_model_used`：供 vod 运行时消费的 step/run 聚合
   公开契约（本仓不落台账存储，避免另造第二套实现）；
4. 本文档：消费方接入清单 + 回归。

> 显式收窄范围：本 PR 不把 `classify_fill_rounds` / `aggregate_model_used` 硬接到本仓
> 不存在的 step/run 存储上；端到端台账聚合由 vod 运行时按下列契约接入后闭环。

## 公开契约（只依赖 `src.kernel.llm.__all__`）

```python
from src.kernel.llm import (
    LLMCallResult, chat_completion_result,
    build_fill_record, classify_fill_rounds, aggregate_model_used,
    FILL_STATUS_VALID, FILL_STATUS_DEGRADED, FILL_STATUS_INVALID,
    COUNT_AS_BACKUP_ROUND,
)
```

### 调用：`chat_completion_result(prompt, *, ..., force_model="", caller="") -> LLMCallResult`

| 字段 | 语义 |
|------|------|
| `text` | 返回文本（已 strip） |
| `model_used` | 实际使用模型 |
| `requested_model` | 点名/首判模型（候选第一条） |
| `fallback` | 是否发生回退 |
| `fallback_from` | 回退来源（= `requested_model`） |

点名模型空返回/异常时按候选池（`(base_url, model)` 去重保序）逐条切换；全部失败抛
`LLMRequestError`，配置缺失抛 `LLMConfigError`。`chat_completion` 保持单端点语义，
不获得未记录的多 provider 回退（既有 autopilot / scene_env 调用方行为不变）。

### 记录：`build_fill_record(result, prompt, *, fill_round=None) -> dict`

产出 `model_used` / `requested_model` / `fallback` / `fallback_from` /
`per_fill_model` / `prompt_hash`（可选 `fill_round`）。`per_fill_model` 是
requested/actual/fallback 的唯一来源。

### 判定：`classify_fill_rounds(records) -> list[dict]`

- `fallback=true` 且回退模型已就同一 `(model_used, prompt_hash)` 答过 →
  `invalid`，`invalid_reason="same_model_same_prompt_reask"`；
- 非回退轮的重复 `(model_used, prompt_hash)` → `invalid`，`duplicate_model_prompt`；
- 其余回退轮 → `degraded`；非回退轮 → `valid`；
- 只有 `valid` 轮 `counts_as_backup_round=true`，降级/无效轮不计有效备用模型轮。

### 聚合：`aggregate_model_used(records) -> dict`

输出 `model_used` / `valid_model_used` / `valid_backup_round_count` /
`degraded_round_count` / `invalid_round_count`。

## 消费方改动清单（vod 运行时仓库）

| # | 改动点 | 改动 |
|---|--------|------|
| 1 | cross_validate 的 `_call_llm_raw` | 改调 `chat_completion_result`，回执落 `model_used` / `fallback` / `fallback_from` |
| 2 | fill meta 写入层 | 每 fill 用 `build_fill_record` 记录 `per_fill_model` / `prompt_hash` |
| 3 | step/run 台账聚合 | 收集本轮各 fill 记录 → `classify_fill_rounds` → `aggregate_model_used`，以 `valid_backup_round_count` 作为有效备用模型轮 |
| 4 | QA 复核 / 质量看板 | 读 `fallback` 与 `invalid_reason`，排除 `degraded` / `invalid` 轮次 |

## 回归

```bash
python3 -m pytest tests/kernel/test_issue_6079_cross_validate_model_fallback.py -q
python3 -m pytest tests/mgmt/test_issue3976_skill_detail_actions.py -q
```