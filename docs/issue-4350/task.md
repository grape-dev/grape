# Issue #4350 任务拆解（Task）

目标分支：`arch-weekly-11-ljt`　开发分支：`feat/issue-4350`

## T1 语句层：占位符/实参同源 + 数量显式校验

- [x] 新增 `CascadeSqlArityError`（带上下文的显式异常）
- [x] 新增 `_count_qmark_placeholders(sql)`（跳过 `'`/`"`/反引号字面量）
- [x] 新增 `_assert_sql_arity(sql, params, *, context, event_seq, columns)`
- [x] 终态 UPDATE 字段清单提为模块级常量 `_CASCADE_TERMINAL_UPDATE_SPECS`，
      实参按列名从 `values` 取（同源生成）
- [x] `_build_cascade_terminal_update` 返回前调用数量校验
- [x] `_cascade_real_result` 的 `agent_tasks` 查询同样过数量校验

## T2 方言层：唯一写入点的裸游标护栏

- [x] 新增 `_as_terminal_cursor(cursor)`：`pymysql.cursors` 模块游标 → 包 `_CompatCursor`
- [x] 护栏告警按游标类型去重（避免护栏自身刷屏）
- [x] 非 pymysql 游标（sqlite3 / `MySQLCompatCursor` / 测试替身）原样透传
- [x] `_cascade_event_terminal_impl` 入口接线

## T3 重试层：恒定失败 seq 退避去重

- [x] 新增 `_CASCADE_FAIL_STATE` + `threading.Lock` + `_cascade_backoff_delay`
      （60s → 120 → … → 1800s 封顶，`CASCADE_FAIL_BACKOFF_BASE_SECONDS` /
      `CASCADE_FAIL_BACKOFF_MAX_SECONDS` 可调）
- [x] 新增 `_cascade_in_backoff` / `_cascade_note_failure`（reason/status 变化立即再告警）/
      `_cascade_clear_failure` / `_reset_cascade_failure_backoff`（测试用）
- [x] `prepare`/`update` 失败日志追加 `attempt=N backoff=Ns`，重复失败只告警一次
- [x] 三个非失败出口（无事件行 / 已终态 / 收敛成功）清空退避状态

## T4 测试

- [x] 新增 `tests/runtime/test_issue_4350_cascade_terminal_arity.py`（9 例）
  - [x] 任意列集下 `count("?") == len(params)`（全列 10/10 + 1024 种列子集）
  - [x] `?` 计数跳过字面量（防校验自身误判）
  - [x] 清单错配 → `CascadeSqlArityError` 消息含计数/event_seq/context/列名
  - [x] 收敛路径把错配报成 `stage=update` ERROR + 指标 +1，守卫仍释放
  - [x] 裸 pymysql 游标复现生产 TypeError（锚点）
  - [x] 裸 pymysql 游标经护栏后收敛成功，执行语句全为 `%s`（10 个）且无 `?`
  - [x] 原生方言游标不被包装
  - [x] 连续 4 次恒定失败只 1 条 ERROR，含 `backoff=60s`
  - [x] 收敛成功后清空退避，下次重试立即生效
- [x] 修 `tests/runtime/test_cascade_selfreport_2524.py`（pre-existing 红：`result_text`
  形参已改名、`_EVENT_CASCADE_RESULTS` 常量已删、参数下标假设已失效），并补一条
  级联语句数量一致性用例

## T5 门禁与自审

- [x] `python3 -m pytest tests/runtime/test_issue_4350_cascade_terminal_arity.py
      tests/runtime/test_cascade_selfreport_2524.py
      tests/runtime/test_issue_3877_cascade_events_columns.py
      tests/runtime/test_3927_lock_scope.py -q`
- [x] `tests/runtime` 全量（基线 3 例 `no such column: started_at` 为 pre-existing，
      pristine HEAD 复跑确认）
- [x] `python3 scripts/check-arch.py`
- [x] `make lint`（或等价 ruff/flake8 目标）
- [x] 开源前置增量检查：`git add` 前黑名单拦截 + push 前敏感信息增量扫描
      （范围 `origin/arch-weekly-11-ljt...HEAD`）

## T6 交付

- [ ] `grape git push origin feat/issue-4350`
- [ ] `grape git-repo pulls create`（base=`arch-weekly-11-ljt`）
- [ ] Issue 评论告知 + A2A 通知 QA 审查
- [ ] `grape tasks complete` 收尾
## T6 复审整改（PR #2218 第一轮 QA）

- [x] R1 退避跳过三态：`CASCADE_SKIPPED`（`bool()=False`、`is CASCADE_SKIPPED` 可区分）
- [x] R1 sweeper：跳过只打 debug、不进 `failed_seqs`、不触发同轮降级重试
- [x] R2 `ignore_backoff=True` 强制穿透退避；sweeper 同轮降级重试显式传入
- [x] O1 去重键追加异常类名（同枚举下的新故障类重新告警）
- [x] O2 新增 `grape_event_cascade_raw_cursor_total{cursor_type}` 聚合指标
- [x] O3 修 `_param_of` 顶层逗号切分 + 占位符累计偏移（补 `cascade_reason`/`triggered_by` 断言）
- [x] N1 `_CASCADE_FAIL_STATE` 条目上限 256（淘汰最早登记）
- [x] N2 env 秒数非法值回落默认（`_cascade_backoff_seconds`）
- [x] 新增 8 例（17 例总计）：三态可区分 / `ignore_backoff` 同轮恢复 /
      sweeper 退避无 warning+error / 降级重试穿透 / 新异常类再告警 /
      指标 +1 / 状态上限 / env 回落
- [x] `.github/workflows/lint.yml` 新增本单回归 step（4350 / 2524 / 3877）
- [x] `python3 -m pytest tests/runtime/test_repogit.py
      tests/runtime/test_issue_3482_workspace_order.py
      tests/runtime/test_issue_2245_git_writable.py -q` → 61 passed
- [x] `make lint` / `python3 scripts/check-arch.py` 通过
