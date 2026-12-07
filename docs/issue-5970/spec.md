# Spec: Issue #5970 — atomcode 环境下 repeated_step 指纹判据误判

## 1. 目标
- 修复「无进展空转（repeated_step）」判据在 atomcode 执行环境下的误判：同前缀的正常连续
  `terminal` 命令不应因 tool 名被截断、且 `input_json` 恒为 `{}` 而被算作同一指纹。
- 收益：消除活跃任务被 `NO_PROGRESS_REQUEUE` 误杀重派（实证一次多耗约 10 分钟），
  不削弱对真实空转的识别能力。
- 成功标准：atomcode 场景下多条同前缀、入参语义为空的正常工具调用连续执行时不再触发重派；
  真实「同 tool + 同非空入参」连续重复仍按原阈值命中。

## 2. 现状（代码证据）

> 锚点一律用「文件 + 符号」表述，复核以符号为准；行号只作辅助，会随换基漂移。
> 下表给出同一符号在三个提交上的位置：`fe442a957b`（本单分析时的 dev-zj 尖端）、
> `36d8737679`（本 PR 基线，即换基目标）、本 PR head（行号自整改轮起未再变动）。

| 符号（文件内） | `fe442a957b`（分析时尖端） | `36d8737679`（PR 基线） | 本 PR head |
|---|---|---|---|
| `task_activity.py`：`_tool_input_fingerprint` 定义 | `:175` | `:239` | `:246` |
| `task_activity.py`：双空降级口 `if not _tool and not _norm` | `:195-196` | `:259-260` | 已删除（`:273` 的语义空集合判定为其超集） |
| `task_activity.py`：`repeated_tool_steps` 定义 | `:200` | `:264` | `:280` |
| `scheduler.py`：读取 `no_progress_repeat_steps` | `:3955` | `:3980` | `:3981` |
| `atomcode.py`：`tool.started` 映射块 | `:85-94` | `:156-165` | `:156-165` |

- `src/domains/runtime/engine/task_activity.py` 的 `_tool_input_fingerprint`：`input_json` 只要
  是非空字符串即参与指纹；`"{}"` 经 JSON 规范化后仍是 `"{}"`（语义为空对象），指纹退化为
  `sha1(lower(tool) + "\n{}")`，**与具体命令内容无关**。
- 同文件的双空降级口：唯一的降级口是 **tool 与 input 同时为空** 才返回空串（`#5249` 的落点）；
  tool 非空 + input 为 `"{}"` 时不降级。
- 同文件 `repeated_tool_steps`：从最新一条 `tool_use` 倒推「连续相同指纹」，改前遇空指纹即
  `break`（本单改为跳过并计数，见 §5）；判据本身不依赖静默时长。
- `src/domains/runtime/engine/scheduler.py` 的 `_sweep_no_progress_tasks` 取 `no_progress_repeat_steps`，命中即写
  `NO_PROGRESS(repeated_step)` 诊断并原子回炉一次（`NO_PROGRESS_REQUEUE`）。
- `src/domains/runtime/engine/atomcode.py` 的 `tool.started` 分支：`tool.started` → `{"type":"tool_use",
  "tool": event.get("name"), "input": arguments}`，`arguments` 缺省即 `"{}"`；上游 `name`
  是 90 字符截断标签，40 次 terminal 调用只压成 3 个标签。

## 3. 根因链
上游 `tool.started`（name=90 字符截断标签、arguments 缺省）→ `atomcode.py` 映射为 `input={}`
→ `task_messages.tool` 落截断标签、`input_json` 落 `"{}"` → `_tool_input_fingerprint` 得到
同前缀恒定指纹 → `repeated_tool_steps` 数出连续 31 步 → scheduler 判定 `repeated_step`
→ `NO_PROGRESS_REQUEUE` 重派。

## 4. #5249 覆盖复核（结论：不覆盖）
- `#5249` 的修复形态是「tool 与 input 双空 → 空指纹 → 调用方跳过」，只解决 ACP 后端
  「工具名与入参**同时缺失**」。
- atomcode 的形态是「tool 非空（截断标签）+ input 恒 `{}`（语义空但字符串非空）」，
  不满足双空条件，指纹照常生成且恒定 → **不在 #5249 覆盖范围**。
- 本单独立落一层「语义空入参」判定，`#5249` 的双空分支保持原语义不变（空入参判定为其超集）。

## 5. 技术方案
1. `_tool_input_fingerprint`：把「语义空入参」纳入空指纹判定——空串 `""` / `{}` / `[]` /
   `null` / JSON 空串 `'""'` 归一后返回空串，使该步不参与指纹比对（tool 有值也返回空串）。
2. `repeated_tool_steps`：把「空指纹即 `break`」调整为「空指纹步跳过、不计入连续计数」，
   并在返回值中带 `skipped` 跳步数；真实「同 tool + 同非空入参」序列计数语义保持不变。
3. 截断标签：同前缀、不同命令的 90 字符标签不得合并为同一指纹——由第 1、2 步的空入参降级
   直接消解；adapter 侧回填完整 tool+arguments 列为 follow-up。
4. 回归：新增 atomcode 用例（31 条同前缀 terminal 调用、tool 为截断标签、`input_json="{}"`
   → 不判空转），并补「真空转仍命中」对照用例。
5. 诊断可读性：`NO_PROGRESS(repeated_step)` 文案与诊断字典在有跳步时记录跳步数，不改判据。

### 关键设计决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 修哪一侧 | A. atomcode 上游回填完整 tool+arguments；B. grape 判据降级；C. A+B | **B 为本次主线**，C 记 follow-up | 上游事件契约在 atomcode 生产侧，短期不可控；判据侧降级可立即止血且与 #5249 同域 |
| 空入参处理 | A. 返回空指纹并 `break`（现状语义）；B. 返回空指纹并跳过该步 | **B** | `break` 会让「空入参与非空入参混排」提前截断计数，掩盖真实空转；跳过更精确 |
| 阈值 | 不动 `no_progress_repeat_steps` / 窗口 | **不动** | 治因不改口径，避免影响 #5222 的阈值与指标口径 |

## 6. 影响模块
| 模块 | 改动类型 | 说明 |
|------|---------|------|
| `src/domains/runtime/engine/task_activity.py` | 修改 | 指纹语义空入参降级 + 跳步计数 |
| `src/domains/runtime/engine/scheduler.py` | 小改 | 诊断字典补 `repeat_skipped`，`NO_PROGRESS` 文案带跳步数；reason 仍为 `repeated_step` |
| `tests/runtime/test_issue_3741_no_progress_stall.py` | 扩展 | 空入参跳步、真空转对照 |
| `tests/runtime/test_issue_5970_atomcode_repeated_step.py` | 新增 | 截断标签 + `input_json="{}"` 的 31 步不判空转（含 sweep 级回归） |
| `src/domains/runtime/engine/atomcode.py` | 仅记录 | 上游事件契约问题列为 follow-up，本次不改 |

## 7. 验收标准
- [ ] atomcode 环境连续 31 条同前缀、`input_json="{}"` 的正常 terminal 调用不再触发
      `NO_PROGRESS_REQUEUE`；
- [ ] 空入参（空串 `""` / `{}` / `[]` / `null` / JSON 空串 `'""'`）明确不参与 repeated_step 指纹判据；
- [ ] 真实空转仍可识别：同 tool + 同非空入参连续达到阈值时照常命中（#3741 原用例全绿）；
- [ ] 新增 atomcode 回归用例；`#3741 / #2793` 既有回归全绿；
- [ ] 结论中写明 #5249 覆盖边界与 atomcode 上游契约 follow-up。

## 8. 风险与缓解
| Risk | Impact | Mitigation |
|------|--------|------------|
| 空入参步不参与判据 → 真空转（每步入参都空）无法识别 | Med | **兜底只有「总任务超时」**（见 §8.1）；跳步数仅在命中时落诊断，全空入参形态单独观测列 F2；上游契约修复后缺口自然收窄 |
| 跳步语义变更影响 #3741 计数 | Med | 以 identical / key 顺序归一 / 序列中断 / 不同 tool 既有用例锁定语义 |
| 上游 atomcode 持续截断 tool 名 | Low | 判据已不依赖标签可区分性；同时登记 follow-up |

### 8.1 兜底口径更正（QA 复审 Required）

**不成立**的说法：空入参真空转由 `no_activity` / `heartbeat_missing` 静默兜底。

实测口径（纠偏）：

- 空入参的 `tool_use` 仍是**排除 heartbeat 后的真实进展消息**，每次空转都会让
  `last_progress_epoch` 前移 → `scheduler._sweep_no_progress_tasks` 的 `no_activity`（源自 `stall_verdict` 的 `progress_age`）恒为 `False`，
  **不会触发**；
- 心跳在时 `heartbeat_alive=True`，`heartbeat_missing` 派生的两类 reason 同样**不会触发**；
- 因此「每步入参全空」的真实空转，本单范围内**唯一兜底是总任务超时**
  （`src/domains/runtime/engine/task_timeout.py` 的 `DEFAULT_TASK_TIMEOUT` 默认 3600s，
  coding 场景 7200s），而非无进展判据自身的静默兜底。

观测现状：`repeat_skipped` 仅在 `repeated_tool_steps` **命中**时随诊断落库；「全空入参、
不命中」的形态不会产生该字段，运维无法直接从诊断侧读出「全空入参步数」。需要单独观测时，
应新增独立 metric/log（列为 follow-up，本单不改判据与诊断契约）。

## 9. 范围外
- 不调整 `no_progress_timeout_sec` / `no_progress_retries` / 窗口推导口径；
- 不在本单修改 atomcode 上游事件生产（列为 follow-up）；
- 不改动 #5222 新增的「最后有效进展时间」指标口径。
