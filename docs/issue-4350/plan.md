# Issue #4350 方案设计（Plan）

## 1. 总体思路

缺陷有三层，分别用三道**互不依赖**的机制封住，任何一层单点失效都不会再让事件"静默永不收敛"：

| 层 | 机制 | 位置 | 作用 |
|----|------|------|------|
| ① 方言层 | `_as_terminal_cursor(cursor)` | `_cascade_event_terminal_impl` 入口 | 裸 pymysql 游标 → 包回 `_CompatCursor`，`?` 一律译成 `%s` |
| ② 语句层 | `_CASCADE_TERMINAL_UPDATE_SPECS` + `_assert_sql_arity` | `_build_cascade_terminal_update` / `_cascade_real_result` | 占位符与实参同源生成 + 写入前机械校验数量，错配抛 `CascadeSqlArityError` |
| ③ 重试层 | `_cascade_in_backoff` / `_cascade_note_failure` / `_cascade_clear_failure` | `_cascade_event_terminal_impl` 入口与失败分支 | 恒定失败 seq 指数退避 + 日志去重，收敛成功即清空 |

## 2. 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 护栏放哪 | 逐个修调用方 / 唯一写入点兜底 | **唯一写入点兜底** | 调用方会持续增加（service/cleanup/sweep_no_session/routes…），写入点只有一个；#4303 修了 sweeper 一个点，本单把类封死 |
| 裸游标识别 | `hasattr(c, "connection")` / 模块名 | **模块名 `pymysql.cursors`** | `_OwnedCursor`/测试替身也有透传属性，按 `connection` 判会误伤；pymysql 游标类型模块名稳定 |
| 非 pymysql 游标 | 一律包装 / 原样透传 | **原样透传** | sqlite3 上 `?` 是原生语法，`_CompatCursor` 会把 `?` 译成 `%s` → 绑定直接报错（#4303 已踩过该坑） |
| 数量校验位置 | 只校验生成结果 / 生成 + 执行两处 | **生成结果处（同源函数返回值）** | 所有调用方都经该函数拿到 `(sql, params)`，一处校验覆盖全体；执行处再校验会与列裁剪重试分支重复 |
| 错配语义 | 静默降级 / 显式抛错 | **显式抛错** | 静默降级 = 事件永不收敛且无归因（本单生产现象），显式抛错进 `stage=update` ERROR + 指标，可告警 |
| 退避键 | `seq` / `(seq, status)` / `(seq, reason)` | **`seq`（记录最近 reason/status 用于"是否再告警"）** | 退避是"别再打同一个死马"；但如果失败原因变了必须立刻告警——用 reason/status 变化判定是否放行日志 |
| 退避上限 | 15min（对齐巡检周期）/ 30min | **1800s（30min）** | 与 `event_active_guard` TTL 同量级；恒定失败时每 seq 每 30min 至多一条，不再放大 |
| 退避生效面 | 只抑制日志 / 连尝试一起抑制 | **连尝试一起抑制** | 验收要求"4 台主控不再对该批事件周期重试"；只是少打日志仍是每 15 分钟空转 + 抢锁 |
| 退避状态存储 | 落库 / 进程内存 | **进程内存（threading.Lock）** | 单进程内已足以把单副本刷屏压到 1 条/窗口；落库会引入迁移与写失败的新故障面 |

## 3. 实现路径

1. `_count_qmark_placeholders(sql)`：扫描 SQL 统计 `?`，跳过 `'`/`"`/``` ` ``` 包裹的字面量与标识符
   （防止 `WHERE result LIKE '?%'` 之类被误计）。
2. `CascadeSqlArityError(RuntimeError)` + `_assert_sql_arity(sql, params, *, context, event_seq, columns)`：
   数量不等即抛，消息带 `placeholders=N params=M | context | event_seq | columns | sql[:240]`。
3. 把终态 UPDATE 的字段清单提为模块级常量 `_CASCADE_TERMINAL_UPDATE_SPECS`
   （`(列名, SET 片段, 是否带参数)`），实参按**列名**从 `values` 取 —— 占位符与参数同源；
   `_build_cascade_terminal_update` 返回前调用 `_assert_sql_arity`。
   清单提为模块级常量同时让"错配变体"可被单测直接注入（`monkeypatch`）。
4. `_as_terminal_cursor(cursor)`：`type(cursor).__module__ == "pymysql.cursors"` → 包 `_CompatCursor`，
   并在**每类只告警一次**的前提下 WARNING 出"调用方传了裸游标"（护栏自身不许变成刷屏源）；
   包异常一律 `log.debug` 吞掉，护栏失败不得阻断收敛。
5. `_cascade_event_terminal_impl`：
   - 入口 `cursor = _as_terminal_cursor(cursor)`；
   - 入口 `if not ignore_backoff and _cascade_in_backoff(event_seq): return CASCADE_SKIPPED`
     （debug 记录；`CASCADE_SKIPPED` 可被调用方区分，见 §6）；
   - `prepare` / `update` 失败分支改为 `_should_log, _attempt, _delay = _cascade_note_failure(...)`，
     日志追加 `attempt=N backoff=Ns`；`should_log=False` 时不打（去重）；
   - 三个"非失败"出口（无事件行 / 已终态 / 收敛成功）`_cascade_clear_failure(event_seq)`。
6. `_cascade_real_result` 的查询同样过 `_assert_sql_arity`（同一 try 内的另一条参数化语句）。

## 4. 兼容性与风险

| 风险 | 影响 | 缓解 |
|------|------|------|
| 误包装 sqlite/兼容游标 → `?` 被译成 `%s` | 高（全库绑定报错） | 只按 `pymysql.cursors` 模块名识别；单测覆盖"原生游标不被包装" |
| 退避窗口误伤正常重试 | 中 | 只在**失败后**建立状态，上限 30min，`seq` 维度；收敛成功/事件已终态立即清空 |
| 退避状态跨测试污染 | 低 | 提供 `_reset_cascade_failure_backoff()`，新测试 autouse fixture 调用 |
| 不新增模块级环 | — | 全部改动留在 `service.py`（不新增模块），符合 `scripts/check-arch.py` R5 |
| 列裁剪重试分支绕开校验 | 低 | 两条分支都经 `_build_cascade_terminal_update`，校验在函数返回值处 |

## 5. 部署后收敛动作

修复随 `arch-weekly-11-ljt` 合入并部署到 4 台主控后：

1. 事件会由 sweeper 下一轮（≤15min）自然收敛；
2. 需要立即收敛时可调既有补偿入口
   `POST` 管理端 `/tasks/{id}/converge-event` 或直接
   `service.reconverge_terminal_gaps(seqs=[107358, 108362, 108367])`（幂等，
   已终态事件走 `noop` 不改写结论）；
3. 观测：`grape_event_cascade_converge_failed_total` 不增长、
   `_cascade_event_terminal: failed for event` 归零。
## 6. 复审整改（PR #2218 第一轮 QA）

| 轮次项 | 问题 | 整改 |
|--------|------|------|
| Required R1 | 退避窗口内 `return False` 与写失败同值，sweeper 每轮对同一 stuck seq 打 warning+error 两行（净日志量可能高于修复前） | 新增 `CASCADE_SKIPPED` 三态（`bool()` 仍为 False，既有 `if` 调用方零改动）；`cleanup._recover_stuck_events` 用 `is CASCADE_SKIPPED` 区分，退避中只打 debug、不计入 `failed_seqs`、不触发同轮降级重试 |
| Required R2 | #4303 的「换新游标同轮重试」在同一秒内被 ≥60s 退避短路，瞬时故障无法同轮恢复 | `_cascade_event_terminal(..., ignore_backoff=True)` 强制穿透退避；sweeper 降级重试显式传入 |
| Optional O1 | 去重键 `reason` 只到 `classify_failure` 的 4 值枚举，新故障类不重新告警 | 去重键追加 `type(e).__name__`（`prepare:db_error:TypeError`），枚举不变、基数字段不受影响 |
| Optional O2 | 护栏命中缺聚合指标（进程内告警跨副本不可观测） | 新增 `grape_event_cascade_raw_cursor_total{cursor_type}`（`cascade_converge_metrics.observe_raw_cursor`），标签限枚举、未知归 `other` |
| Optional O3 | `test_cascade_selfreport_2524._param_of` 用 `split(", ")` + `zip`，`COALESCE(?, structured_output)` 的括号内逗号导致列值整体错位 | 改为按顶层逗号切片段 + 片段内 `?` 数累计参数偏移；补 `cascade_reason`/`triggered_by` 取值断言 |
| Nit N1 | `_CASCADE_FAIL_STATE` 无淘汰，长跑进程缓慢累积 | 条目上限 256，超出淘汰最早登记项 |
| Nit N2 | env 值 import 期 `float()`，非法值使 service 导入失败 | `_cascade_backoff_seconds()` 捕获 `TypeError/ValueError` 回落默认 |

门禁：`.github/workflows/lint.yml` 新增本单回归 step（4350 / 2524 / 3877 三文件）；
AGENTS.md §6 要求的 `test_repogit` / `test_issue_3482_workspace_order` / `test_issue_2245_git_writable` 结果附于 PR 评论。
