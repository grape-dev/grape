# Issue #4350 需求文档（Spec）

> 来源：Issue #4350（songspace）+ VOD 收敛（评论 2035533xx）+ issue agent 深度可开发性分析
> （评级 ready）+ Issue 评论中的 📋 Spec Document。本文件是 Coding 侧对**已发布 Spec** 的
> 落地细化：补上根因核实证据与可机械验证的验收口径。

## 1. 问题陈述

生产 `grape-event` 每小时 28 条：

```
_cascade_event_terminal: failed for event 107358 -> completed: not all arguments converted during string formatting
_cascade_event_terminal: failed for event 108362 -> cancelled: not all arguments converted during string formatting
_cascade_event_terminal: failed for event 108367 -> cancelled: not all arguments converted during string formatting
```

- 只涉及 3 个固定事件，4 台主控（ecs-grape-master-001/002/003/004）各按 15 分钟周期重复重试；
- 任务早已终态、事件停在活跃态 → A2A 去重被长期阻断（只能靠 `event_active_guard` TTL 30min 兜底）；
- 事件终态、补偿归因字段（`cascade_reason`/`report_missing`/`triggered_by`/…）与真实结论全部丢失；
- 与 #3877（`cascade_reason` 缺列 → 1054）不是同一错误类，两条失败路径并存。

## 2. 根因（已核实，非猜测）

`TypeError: not all arguments converted during string formatting` 有两个可产生点，本单两个都要封：

### 2.1 直接产生点：`?` 占位符绕过方言翻译层被送进 pymysql

pymysql 执行参数化语句时先做 `query = query % args`。语句里 0 个格式符、实参 1 个 →
Python 抛的正是这句 `not all arguments converted during string formatting`。

`?` → `%s` 的翻译只发生在 `db_registry._CompatCursor.execute` 和
`mysql_compat.MySQLCompatCursor.execute` 内部。调用方一旦传**裸 pymysql 游标**
（`c.connection.cursor()` 经 `_CompatCursor.__getattr__` 透传到裸连接再开游标），
方言层被整个绕过，`_cascade_event_terminal_impl` 的**第一条语句**
`SELECT status FROM events WHERE seq=?` 就抛这句 TypeError，被同一 try 的
`except Exception` 吞成一条 WARNING 并 `return False` → 事件永不收敛 → 4 副本周期重试。

证据：
- Issue 给出的定位行号（`service.py:3032` impl / `3099` catch）与日志措辞
  （`failed for event {seq} -> {status}: {e}`）**精确匹配 `origin/main`**，
  而当前开发基线 `arch-weekly-11-ljt` 对应行号是 3416/3522 且日志已带 `stage=`——
  说明生产跑的是 main 版本，异常发生在 main 版 impl 内。
- main 版 `cleanup.py:661` 为 `_c2 = _c.connection.cursor()`（裸游标），
  sweeper 每轮把 dead seq 交给 `_cascade_event_terminal` → 与该 TypeError 完全对得上。
- #4303 已在 `arch-weekly-11-ljt` 把该调用点改为 `_second_sweep_cursor`
  （重包 `_CompatCursor`），但**缺陷类仍潜伏**：任何调用方漂移都会重演，
  且写入点没有任何护栏。本单在**唯一写入点**把这一类整体封死。

### 2.2 次要产生点：占位符/实参错配被静默吞掉

`#3877` 起终态 UPDATE 已由单一字段清单生成（同源），但：
- 生成结果**没有任何数量校验**——清单被改动（如某片段加 `?` 而「是否带参数」仍为 False、
  或 SQL 里混入字面 `?`）即错配，且错配语句会被直接送进驱动，只留下一句无法归因的
  `not all arguments converted`；
- 同一 try 内的 `_cascade_real_result` 查询同样无校验。

错配必须以**带上下文**的形式在写入前暴露，而不是等驱动 `%` 格式化抛一句无坐标的 TypeError。

### 2.3 放大面：恒定失败 seq 无退避

同一 seq 恒定失败时，4 副本 × 15 分钟无限重试，日志线性放大（潜在 96 条/小时）。

## 3. 期望行为

1. 终态 UPDATE 的占位符与实参由**同一份清单**生成，写入前机械校验数量一致；
   不一致 → 显式抛 `CascadeSqlArityError`（带 `event_seq` / 列清单 / `placeholders=N params=M` / SQL 片段），
   由 `stage=update` 结构化 ERROR + 失败指标暴露，**绝不让错配语句流进驱动**。
2. 单一写入点做**游标方言护栏**：拿到裸 pymysql 游标即在写入点包回 `_CompatCursor`，
   `?` 一律译成 `%s`；非 pymysql 游标（sqlite3 原生 / `MySQLCompatCursor` / 测试替身）原样透传。
   同时打一条可见告警，指明「调用方传了裸游标」，避免漂移被静默吸收。
3. 恒定失败 seq 进**指数退避**（60s → 120 → … → 1800s 封顶）并去重日志：
   同一失败原因只告警一次（含 `attempt` 与 `backoff` 字段），失败原因/异常类名一变立即再告警；
   收敛成功即清空退避状态（正常路径零影响）。
4. 退避跳过对调用方**可区分**（`CASCADE_SKIPPED`，非写失败）：sweeper 退避中只打 debug、
   不计入失败、不触发同轮降级重试；同一轮内的降级重试用 `ignore_backoff=True`
   强制穿透退避，瞬时故障可在本轮恢复。
5. 事件 107358 / 108362 / 108367 收敛到终态，该 WARNING 归零。

## 4. 验收标准（与 Issue 评论一致 + 可机械验证）

- [ ] 任意 events 列集下，终态 UPDATE 满足 `count("?") == len(params)`
      （全列写 10/10，逐列裁剪任意子集均成立）。
- [ ] 清单错配 → `CascadeSqlArityError`，消息含 `placeholder/param arity mismatch`、
      `placeholders=`/`params=`、`event_seq=`、`context=`、参与列名；收敛路径把它报成
      `stage=update` ERROR 且失败指标 +1，守卫仍释放。
- [ ] 裸 pymysql 游标（复刻 `query % args` 行为）经写入点护栏后收敛成功，
      执行语句里不再出现 `?`；非 pymysql 游标不被包装。
- [ ] 恒定失败 seq：4 次连续失败只产生 1 条 ERROR；收敛成功后第一次重试立即生效。
- [ ] 退避窗口内 impl 返回 `CASCADE_SKIPPED`（`bool()=False` 且 `is not False`）；
      sweeper 该轮不产生 warning/error、不计入 `failed_seqs`。
- [ ] 同轮降级重试以 `ignore_backoff=True` 穿透退避，瞬时故障可在本轮收敛。
- [ ] 护栏命中进 `grape_event_cascade_raw_cursor_total{cursor_type}`（跨副本可聚合）。
- [ ] 107358 / 108362 / 108367 收敛终态、1 小时窗口该 WARNING 归零（部署后验证，
      可先用 `reconverge_terminal_gaps(seqs=[...])` 立即收敛）。
- [ ] 相关既有测试通过（`test_issue_3877_cascade_events_columns`、
      `test_3927_lock_scope`、`test_cascade_selfreport_2524`、`tests/runtime`）。
      基线已失败的 3 个 `TestTaskBigFieldsOrdering`/`TestClaimNotBlocked...` 用例
      在 pristine HEAD 上同样失败（`no such column: started_at`，测试自建 schema 缺列），
      属 pre-existing，不在本单扩 diff 修复。

## 5. 范围

- **In**：`runtime/engine/service.py` 终态写入点（同源生成 + 数量校验 + 方言护栏 + 退避去重
  + 跳过三态 + `ignore_backoff`）、`kernel/cascade_converge_metrics.py`（裸游标计数指标）、
  `runtime/engine/cleanup.py` sweeper 的跳过/同轮重试语义（复审 R1/R2）、
  `tests/runtime/test_issue_4350_cascade_terminal_arity.py`（新增）、
  `tests/runtime/test_cascade_selfreport_2524.py`（同步到现行实现，修 pre-existing 红）。
- **Out**：#3877 的 `cascade_reason` 缺列（1054，已在 arch-weekly-11 修）；
  事件状态机语义变更；历史数据回填策略；`cleanup.py` / `sweep_no_session.py` 调用方
  游标修复（#4303 已修，本单只做写入点兜底，不改调用方的游标来源）。