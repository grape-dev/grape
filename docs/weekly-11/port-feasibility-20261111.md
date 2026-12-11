# 移植可行性：weekly-mys 本批（ea76c5911..0e2a6549d）→ arch-weekly-11

> 只读评估，未改动任何代码。日期 2026-11-11。目标分支 `arch-weekly-11`（已合入上一轮移植 MR !1192，14:09）。
> 本地 weekly-mys HEAD = `0e2a6549d`（22 提交 + 1 版本号补丁 = 23 提交，无 merge commit）。
> 分叉：本地领先 170 / arch-weekly-11 领先 4836 → **不能直接开 MR（non_ff 必挡）**，须新建 feat 分支做移植。

## 一句话结论

**6 组里 3 组能直接搬；另外 3 组依赖的前置件在 arch 线上缺一半 ——
a2a 排队基建（#1667：`drain_queued_a2a`/`reconcile_queued_a2a`/`_a2a_queue`/`append_queued_a2a_event`）**在**
arch 线上已有；但 **a2a 派发判官（#1770：`a2a_dispatch_guard.py` 的 `find_running_downstream` /
`find_window_duplicate` / `record_skip` / `detect_dispatch_storm`）与 QA 门禁（#1739：`qa_gate.py`）全仓 0 命中。**
所以这不是"搬 23 个提交"，而是"先补两处判官（排队底座可复用），再搬本批"。

## 一、前置件缺口（硬阻塞，实测证据）

| 前置件 | weekly-mys 落点 | arch-weekly-11 实测 | 影响本批哪几组 |
|---|---|---|---|
| a2a 派发判官（#1770：`a2a_dispatch_guard.py`，`find_running_downstream` / `find_window_duplicate` / `find_active_duplicate` / `record_skip` / `detect_dispatch_storm` / `pipeline_order`） | `src/api/a2a_dispatch_guard.py`（421 行） | **0 命中**（`a2a_dispatch_guard`、`duplicate_key`、`downstream_running`、`record_skip`、`detect_dispatch_storm`、`pipeline_order` 全查不到）；arch 只有一处更粗的内联判定 `_has_active_a2a_event`（webhook:676/1425，Issue #329「同 issue + 同 scene 已有活跃事件」） | #1948 第一部分、#1962 全部、#1942 提示文案 |
| a2a 排队/补派（#1667） | `src/api/event_pipeline.py` | **arch 已有**：`drain_queued_a2a` / `reconcile_queued_a2a` / `_a2a_queue` / `append_queued_a2a_event` / `existing_seq`，`queue=true` 分支在 webhook:1420+ | #1948 第二部分的底座（可复用，不必重搬） |
| QA 门禁（#1739：`qa_gate.py`，`classify_qa_conclusion` / `qa_gate_check` / `gate_or_annotate`） | `src/api/qa_gate.py`（734 行） | **0 命中**（`qa_gate`、`classify_qa`、`qa_present`、`qa_failed`、`qa 未通过` 全无） | #1963 全部 |

补充事实：
- arch 有 `auto_finalize_issue_on_last_node`（issues_center 骨架在）、有 `A2ARedoBody` / `a2a-redo` 端点、有排队底座 ——
  但**判官层**（#1770 guard / #1739 qa_gate）不在，所以"下游 running 拦派发""QA 结论拦结单"这些行为在 arch 线本来就不存在。
  另：arch 的 `_has_active_a2a_event` 是"同 issue+scene 有活跃事件就跳"，**不带流水线顺序、不带时间窗、不带风暴统计**，
  与本批要改的 guard 语义不同源 —— 移植时不能拿它当 guard 用。
- 上一轮 MR !1192 搬的是上午那批（#1753/1844/1819/1668/prompt_builder 等），**不含 #1739/#1770**。

## 二、能直接搬的（3 组 + 补丁）

| 序号 | issue 组 | 落点 | 落点状态 | 备注 |
|---|---|---|---|---|
| 5 | #1961 看板搜索空态 | `src/api/static/js/pages/issues.js`、`static/locales/{zh,en}/tasks.json`、`static/index.html` | 同名同路径 | 纯前端，两侧差异 123 行（arch 版本较旧） |
| 3 | #1954 QA 检出基线 | `src/runtime/repogit.py`→`src/domains/runtime/engine/repogit.py`（504 行 vs 我方 652）、`worktree_guard.py`（46 行差）、`agent.py`（→`engine/agent.py`，413 行差）、`direct_executor.py` | 已搬迁，函数齐全 | 中等冲突：repogit 两侧差 165 行，需按 arch 结构人工接 |
| 6 | #1942 文档部分 | `docs/openapi/12-a2a.md`、`help/api/12-a2a.md`（两侧 29 行差） | 同名同路径 | 文档可先上；**提示函数 `_a2a_force_resend_hint` 无落点**（webhook 的 a2a 门禁段在 arch 不存在） |
| — | 版本号补丁 0e2a6549d | `src/api/static/index.html` | 同名同路径 | ⚠ 不能照抄 65/40：arch 线 events.js / i18n pin 现值不同，须按 arch 现值 +1 |

## 三、需要前置件的（3 组，暂不可搬）

- **#1948**（门禁排除调用方 + 排队不丢事件）：前半（排除调用方）落在 `a2a_dispatch_guard.py`（不存在）；
  后半（排队不丢事件）要接 arch 已有的 `queue` 分支 + drain 钩子（底座在，接线点需重找）。
- **#1962**（时间口径归一化 + `exclude_event_seq`）：`_parse_ts` / `find_window_duplicate` 全在 guard 模块，需先有 guard。
- **#1963**（QA 门禁误判 + pending_review 迁移）：判定层 `classify_qa_conclusion` 不存在；只有 State 迁移那 23 行
  可以单独摘（落在 arch 的 `issues_center.py`，两侧差 388 行），但**摘了也没有判官调用它** → 无意义。

## 四、逐文件映射（44 个改动文件，按落点分类）

可直接（9 个）：`docs/openapi/12-a2a.md`(0/29)、`help/api/12-a2a.md`(0/29)、
`src/api/event_pipeline.py`(15/5781)、`src/api/issues_center.py`(120/388)、
`src/api/static/index.html`(3/3)、`pages/events.js`(2/10)、`pages/issues.js`(16/123)、
`locales/{en,zh}/tasks.json`(0/1 each)。

已搬目录、需改路径 apply（26 个）：
`src/api/routes/webhook.py`→`src/domains/runtime/routes/webhook.py`(381/848)、
`src/api/routes/events.py`→`src/domains/insight/observability/events.py`(50/2578)、
`src/runtime/agent.py`→`engine/agent.py`(267/413)、`direct_executor.py`(83/186)、
`repogit.py`(17/165)、`worktree_guard.py`(7/46)、
`tests/test_issue_656_auto_finalize.py`→`tests/runtime/…`(12/61)、
`tests/test_issue_pending_review.py`→`tests/runtime/…`(6/52)。
（数字为「我方 HEAD 版 ↔ arch 版」两侧内容差异行数，用于估解冲突成本，不是本批的改动量。）

无落点（9 个）：
- `src/api/a2a_dispatch_guard.py`、`src/api/qa_gate.py`（目标线不存在，见 §1）
- `tests/test_issue_1770_a2a_dispatch_guard.py`、`tests/test_issue_1739_qa_close_gate.py`、
  `tests/test_issue_1948_*`、`tests/test_issue_1962_*`（含新加用例，随前置件走）
- `tests/js/test_issue_1961_board_searching_empty.js`（arch 有 `tests/js/`，但无此文件；直接新增即可，
  分类上"无落点"仅表示同名文件不存在，不是阻塞）
- `docs/issue-1963/legacy-cards.md`（arch 的 `docs/issue-*` 只到 10xx，新建目录即可）

本批 18 个 `docs/issue-19xx/{plan,spec,task}.md` + 3 个 `legacy-cards`：arch 下 `docs/issue-19xx` 目录不存在 →
**直接新建，不冲突**（首轮脚本按 basename 匹配误判成 `.grape/docs/…`，已修正）。

## 五、分阶段报价

| 阶段 | 内容 | 涉及文件 | 估算 |
|---|---|---|---|
| P0 | 搬 #1770 判官到 arch（新文件 421 行）+ 接到已有 queue 分支 | `a2a_dispatch_guard.py`(新)、`domains/runtime/routes/webhook.py` | 大、最易冲突（webhook 两侧差 848 行；且要与 arch 的 `_has_active_a2a_event` 划清职责） |
| P1 | #1739 qa_gate 搬到 arch（新文件 + issues_center 4 处调用点接线） | `qa_gate.py`(新)、`issues_center.py` | 中等 |
| P2 | 本批 6 组（在 P0/P1 之上） | 见 §2/§4 | 中 |
| P3 | 前端 #1961 + 文档 #1942 + 版本号补丁（可与 P0–P2 并行） | 4 个静态文件 + 2 份 md | 小 |

## 六、风险

1. **P0/P1 是"把判官整体搬到另一套架构"**，不是本批增量；arch 的 event_pipeline 骨架与 weekly-mys 不同
   （4917 vs 5781 行），判官接线点要重新找，测试也要重建。返工风险高于本批 6 组本身。
2. arch 线**没有** guard/qa_gate 意味着它的线上行为本来就不同（不拦重复派发、不拦 QA fail）—— 搬过去等于
   **改变 arch 线的现网行为**，必须主人先确认这条产品面变化可以接受。
3. #1954 落点已搬迁但版本更旧（repogit 504 行），移植要人工接，不能用 patch 直放。
4. 版本号补丁必须按 arch 现值重算，照抄 65/40 会造成"版本号冲突/缓存不刷新"。
5. 移植完成后两边仍是两套布局，后续每周都要重复这次移植成本 —— 这是流程问题，不是本批技术问题。

## 七、建议

A. **只上能上的**：P3（#1961 前端 + #1942 文档 + 版本号）+ P2 里的 #1954，先给 arch 线；#1948/#1962/#1963 挂着，
   等 arch 线补齐前置件再说（要不要补前置件需要单独决策）。
B. **整包移植**：按 P0→P3 全做，工作量大、要分多轮，且会改变 arch 线现网行为（无门禁 → 有门禁）。