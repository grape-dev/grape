# Issue #5281 需求文档（Spec）

> 状态：ready（Issue Agent 已发布 Spec 评论 206030163）｜ 分支基线：weekly-atomCode

## 1. 背景

QA 长跑任务（2571.7s，runtime=atomcode-worker，issue #5012）以 `failed` 收尾，事件列表里
`failure_info` 只有：

```json
{"error_type": "ProcessExitError", "phase": "execution", "message": "<与 result 完全相同的进度叙述>"}
```

真实原因（safe compaction 后仍超限 → `ProviderError`）只存在于 agent_logs。即：「失败原因」
字段展示的是任务自述的进度叙述，不是失败原因；排障必须翻日志才能判断是「引擎上下文超限」
还是「一般执行失败」。

## 2. 目标

任务收口组装 `failure_info` 时，失败原因必须取**真实错误证据**，并按下列优先级选择：

1. **turn/stream 级 error 帧**（引擎 JSONL 解析产出的 error 帧，一手证据）；
2. **引擎 `parse_output` 失败分类**（如 #4953 产出的 `context_window_exceeded`）；
3. **通用 process_exit**（无一手证据时的退出口径，明确标注「未捕获到错误帧」）。

同时：

- `failure_info.message` **禁止**与 `result_text`（任务自述进度叙述）同源复用；
- 新增来源标记 `error_source` ∈ `turn_error` / `engine_classified` / `unclassified` /
  `process_exit`；
- 被剔除的进度叙述移入 `progress` 辅助字段（可回溯，不污染失败原因）。

> **复审修订（PR #2764 复审 F1/F2/F4/F5）**：关键词清单只用于「排序 / 来源标注」，
> **不得淘汰真实一手证据**。证据选择的硬约束：
> 1. 一手帧不因「不含关键词」被丢弃——无关键词命中、也无结构化分类码的帧原样成为
>    `message`，来源标 `unclassified`；
> 2. 排序 = 非合成条目 > 来源优先级（`engine_classified` > `turn_error` > `unclassified`）
>    > 出现顺序；本仓合成条目只降到末位、不退场；
> 3. 来源判定优先读结构化字段（`error_code` / `raw_type` 归一后比对分类码集合），文案
>    子串只作回退，避免文案漂移静默改变归因；
> 4. 已在陈述失败原因的 `result` 文本不得混入 `progress`（该字段只放进度叙述）；
> 5. 帧上报的截断/超限必须留可见标记（`…[truncated]` / `…[N more error frames dropped]`）。

## 3. 范围边界

In scope：

- 收口层失败归因组装（`failure_info` 选择器 + 来源标记 + 与 `result_text` 解耦）；
- 一手证据透传链路：executor `done` → direct 收口 / worker 上报 → 服务端 `complete_task`；
- 事件落库读取兼容（`error_source`/`progress` 随 `failure_info` 持久化）。

Out of scope（边界，本单不实现）：

- 引擎侧「超限识别 + 确定性降级链 + tool_result 体量闸」→ #4953 / PR #2525；
  本单**只消费** `context_window_exceeded` 分类；
- atomcode 模型归因缺失（#5064）、错误文案硬截断（#4023，已关闭）；
- 前端展示改版（新增字段如需在事件列表渲染，另行提单）。

## 4. 验收标准

- [x] 构造 atomcode 上下文超限失败：`failure_info.message` 含 `ProviderError` /
      `exceeds the usable context window` / `context_window_exceeded`，且**不等于** `result_text`；
- [x] 不读 agent_logs，事件详情即可区分「上下文超限」与「一般执行失败」；
- [x] `failure_info.error_source` 可判定证据来源（四值枚举，含 `unclassified`）；
- [x] 回归：非超限失败的 `phase`/`error_type` 维持 #3433 / #4448 既有口径；
- [x] 长跑（>2000s）超限用例有明确终态归因（message 为一手错误帧，progress 保留叙述）；
- [x] 复审 F1：无关键词帧（`socket hang up` / `upstream returned 502 Bad Gateway` /
      `request timed out`）原样成为 `message`，不退化为「未捕获到错误帧」通用文案。
