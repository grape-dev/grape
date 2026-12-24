# 任务交接校验（handoff guard）：自报完成时提示 + 巡检兜底告警

> 存档说明：本文引用的 `test_issue_5484_handoff_autocompensate.py` 已由 PR #3304 删除，仅作历史记录。


## 要解决的问题

agent 自报「任务完成」后，本该走三条出口之一把活交出去：

1. **A2A 交下一棒**（流水线继续跑）；
2. **挂待审核**（人来看一眼决定下一步）；
3. **挂待澄清**（要用户回答才能继续）。

实际经常发生的是：任务正常结束、状态却停在 processing，下一棒永远不启动，链断在这里。
巡检观察到的样本里，一批 issue 停在 processing 且没有活跃任务，其中相当比例的最后一条完成
记录里连 a2a 字样都没有——现有链路巡检对这批基本失明（它靠 result_text 里的 next_step 判链，
agent 压根没写下一步时无从判起）。

## 方案：两段式（提示 + 兜底）

### 第一段：自报完成时软提示（即时，不改任何状态）

`POST /api/tasks/complete` 返回前做一次判定：

- 节点 `handoff` 是 `complete`（末节点）→ 跳过。**必须豁免**，否则自动结单会因 issue 已
  pending_review 直接 noop，大面积失效；
- 任务没关联 issue（autopilot）、issue 号不是可执行单号（`#pr_` 订阅链、子任务链）→ 跳过；
- issue 已经是 `pending_review` / `awaiting_input` → 通过；
- 任务开始之后出现过 a2a 交棒事件 → 通过；
- 以上都不成立 → 在响应里追加 `handoff` 块：三条命令模板 + 一段引导语
  （"现在不要结束，先执行其中一条"；并点明"认为没人要交接就挂待审核"）。

只提示、不拦截：任务终态由引擎流结束定案，端点返回 4xx 拦不住 agent 结束，
反而会多出一批错误。所以这一段**只做可见性**——不改 issue、不改任务状态、不派发、不重跑。

### 第二段：巡检兜底 + 告警

链路巡检（5 分钟一轮）继续跑既有断链检测，并新增一路**交接缺失检测**
（`detect_no_handoff_tasks`），它不依赖结论文本，判据只有一条硬边界：
任务完成超确认窗后，该 issue 再没有任何流水线事件——

- 任务已 completed 且超 `confirm_minutes`；
- issue 仍非终态（pending_review / awaiting_input / cancelled 都是合法出口）；
- 没有引用本任务的结构化交棒事件（`handoff:{task}:{agent}` 幂等键）；
- 完成之后没有新的流水线段事件（有=链在推进，可能只是换人接手）。

命中按既有 finding 表去重落库（kind 沿用 `broken_chain`，reason 写
`no_handoff_evidence`，同任务不会与文本类判定重复出两条），并**按间隔汇总**推一条到
告警 webhook（飞书自定义机器人形态，默认 60 分钟一条，可配为 0 关闭）。只推"本轮新增"
的，已落库的不重复推。告警只告知 owner，不替代自动补发——补发仍归补偿链路。

> 上线前观测到的现状（必须知道）：巡检 finding 表长期为空，而巡检租约心跳正常——
> 说明巡检在跑，但既有判据几乎从不产出 finding。所以第二段的价值取决于新检测能否
> 真的出量：上线第一周只看 `[patrol] scan done` 日志里 `no_handoff` 的候选数与
> finding 行数，再决定是否配 webhook。

## 判定口径（避免误报的三条）

| 情形 | 处理 | 原因 |
|---|---|---|
| 末节点 / 无 issue / 非可执行单号 | 不要求交接 | 不存在"下一棒" |
| issue 已 pending_review 或 awaiting_input | 通过 | 已经是合法出口 |
| 任务开始后有 a2a 交棒事件（不限目标 agent） | 通过 | 交回上游棒也算交接 |
| 场景配置解析失败 / 节点不在流水线 | 不提示不报警 | 宁可漏报不误报 |

A2A 事件判定用 `seq > 任务源事件 seq`，并用"事件时间晚于任务开始"兜底，
兼容外部上报、历史数据等 seq 异常的情况。

## 影响面

- 响应体新增一个可选字段 `handoff`，只在缺失时出现；老客户端按字段名取用，不受影响。
- 不新增 HTTP 调用、不新增后台线程；判定是一组只读查询（最多 4 条，均带索引键）。
- 巡检侧只新增 finding 类型与一个通知函数，不改既有断链判定与补偿逻辑。
- 通知地址走 DB meta / 配置文件（`patrol:handoff_notify_webhook`），不引入新的环境变量。

## 数值取值依据

| 值 | 位置 | 依据 |
|---|---|---|
| 推送间隔默认 `0`（关闭） | `patrol:handoff_notify_interval_minutes` | 上线计划是「先只落 finding 观察命中量，确认出量后再开推送」。在拿到实测命中量之前不设默认间隔，开启时由运维写入 meta 并按值班节奏定值——避免凭空取值，也避免观察期就刷屏。 |
| 单条告警列出条目 `10` | `patrol:handoff_notify_max_items` | 告警的职责是「把人叫过来」，全量清单以 `GET /api/patrol/findings` 为权威；10 取手机端一屏可读的条数，超出部分只给计数与页面入口。可用 meta 调整。 |
| 兜底扫描条数 `50` | `_HANDOFF_EVENT_SCAN_LIMIT` | 对活跃场景的实测统计：节点数最大 5、均值 4.6。events 只记流水线段事件，单 issue 全生命周期的条数 ≈ 节点数 × 轮次，50 相当于走满 10 轮仍未截断，不会把真实交棒漏在窗口外。 |
| 投递超时 `5s` | `_post_webhook_text` | 与既有观测告警投递同口径（`insight/observability/alerts.py` 的 webhook 投递同为 5s）。 |

## 观测（架构闸 A13）

两个可巡检计数器，收集器在 kernel（`handoff_metrics`），由 insight 启动时注册；
未安装前全部 no-op（worker 包不带 prometheus_client 也能 import）：

- `grape_task_handoff_total{result}`：ok / not_required / missing / error ——
  「agent 到底有多少次没交接」从这里看分母与比率；
- `grape_handoff_alert_total{result}`：sent / deferred / no_channel / failed ——
  「告警通道到底通不通、有没有被间隔窗压住」。

标签取值全是枚举常量，不含仓库名/任务 id/错误文本。

## 完成时点自动补派（Issue #5484）

> 现状更正（Issue #7026）：「完成时点自动补派下游」**未在当前主线落地**——
> `handoff_autocompensate.py` 仅存在于已废弃的 arch-weekly-11-yaw 系谱线，
> `grape_completed_no_handoff_total{result}` 无生产写入方。当前实际兜底 =
> **原会话续跑一次**（#5425 的 `resume_missing_handoff`）；下文为原始设计存档。

两段式只解决「提示 + 告警」；完成时点仍然缺交接时，平台**默认自己把棒交出去**，
消除「完成即断链」（#5430 / #5431 / #5463 实证：只能人工 `a2a redo` 救活）。

- **触发点**：只有两个「完成时点已定案」的时机——`POST /api/tasks/complete` 第二次命中
  （告警升级）、引擎流结束 `finalize_by_stream_end`。第一次缺交接仍留给 agent 自己补动作
  （端点返回 `handoff_required` 引导），此时补派会抢走本应由 agent 做的交棒。
- **动作**：按场景节点 `next` 关系直调既有 `a2a_endpoint`（与 a2a redo / 巡检补偿同一条路），
  载荷带 `compensated_by=auto:{task_id}`（同时写进 `context`——a2a 端点只把 context 落进
  事件，标记不进 context 就不可审计），并在后台线程执行，不阻塞任务收尾。
- **幂等**：复用规范交棒键 `handoff:{task_id}:{target_agent}`（端点唯一索引语义），
  另在 `agent_tasks.errors` 预写 `HANDOFF_MISSING` + `status=dispatching` 认领标记，
  两条收尾路径并发命中同一任务也只派一次。
- **开关**：meta `handoff:auto_compensate`（默认开）。写 `0/false/no` 关闭后回退为「只告警
  不补派」；关闭时仍落 `status=disabled` 标记——缺交接是事实，开关只决定是否补派。
- **失败语义**：派发失败/无托管身份/子任务父单缺失只落标记（`failed` / `no_identity` /
  `skipped`），不改任务终态、不抛给收尾；剩余由巡检补偿兜底。身份与巡检补偿同口径
  （托管用户 → 仓库管理员映射），无主体绝不冒用无关身份。

### 观测

- 应用内规则 `completed_no_handoff`（`alerts.SEED_RULES`，user 级 / 1h 窗口 / gt 0）：
  指标由 `runtime.public.alerts_completed_no_handoff_split(window, presence)` 按仓库统计
  `status='completed'` 且 errors 含 `HANDOFF_MISSING` 且不含 `HANDOFF_RECOVERED`
  （Issue #7026：续跑轮成功交棒后 complete_task 写入的自愈终态标记，已自愈不计入）
  的任务数；仓库维度按 2h 存在期保留，完成滑出 1h 统计窗口后按 0 值求值并
  resolved（避免维度消失导致永久 firing）。命中出 `obs_alert_events`
  （`dim_key=repo:<repo_key>`），驾驶舱/仓库视图可见。续跑被跳过 / 续跑失败 /
  无托管身份的真断链不会带 RECOVERED 标记，仍照常计入。
- Prometheus：`grape_completed_no_handoff_total{result}`（compensated / idempotent /
  disabled / failed / skipped / no_identity）只有 result 枚举标签、无 repo 标签，故
  `deploy/alerts.yml` 的 `GrapeCompletedNoHandoff` 按全局求和；只对
  `failed|disabled|no_identity`（补派失败/关闭/无托管身份）告警，compensated/idempotent
  是成功口径不告警。仓库级定位看应用内规则（事件带 repo_key）。
- 验证：`tests/runtime/test_issue_5484_handoff_autocompensate.py`（开关/标记/幂等/失败语义）、
  `tests/runtime/test_handoff_complete_endpoint.py`（两条完成路径接线）、
  `tests/insight/test_issue_5484_completed_no_handoff_alert.py`（指标口径/种子规则/事件生命周期）。

## 上线节奏

1. 只读观察一周：只落 finding，不配 webhook（等于不推送），看命中量是否符合预期；
2. 灰度 1~2 个仓：打开提示（默认全量，无需开关），观察 agent 按提示补齐的比例；
3. 配好 webhook，并把 `patrol:handoff_notify_interval_minutes` 从默认 0 调到值班节奏（如 60 分钟）打开汇总推送；
4. 硬指标：自动结单量不掉、pending_review 增量在预期内、链路停摆数下降。

## 验证

- `tests/runtime/test_handoff_guard.py`：判定矩阵（末节点豁免、三出口、历史事件、
  非可执行单号、fail-open）。
- `tests/runtime/test_handoff_complete_endpoint.py`：端点联动 + 只读副作用断言
  （不改 issue 状态、不产生交棒事件）+ 补交接后提示消失 + 守卫异常不影响自报。
- `tests/mgmt/test_patrol_no_handoff.py`：交接缺失检测（真阳性、完成后再有事件、
  待审核/待澄清、结构化交棒、确认窗内、PR 订阅链、已落库去重、无 issue 行）。
- `tests/mgmt/test_patrol_handoff_notify.py`：间隔窗、失败不盖章、未配置渠道降级、
  只推新增 finding（run_patrol_once 接线）。