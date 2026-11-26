# Tasks: Issue #4385

- [x] T1 去重键与账本：head_sha 解析（多 payload 形态）+ 四元组键 + `PR_REVIEW_DEDUPE_WINDOW_SECONDS`（默认 600s，300–600 区间）；账本 = 事件 payload 内嵌键（#3349 本地台账模式，不新建去重语义/新表）。
- [x] T2 派发前闸门：1.5 bot 预派发与主路由（首场景主事件 + extra 补派）两通道统一校验；命中不建任务，skip 原因（duplicate_pr_head）+ 命中 seq 写 event_skipped + 日志。
- [x] T3 短窗报告复用：同键 completed → reason=reuse_pr_report，report_id 取 agent_tasks.id（回退事件 seq），不新起任务。
- [x] T4 窗口生命周期：登记幂等（键写 payload 随事件落库）；窗口过期自然失效；head_sha 变化生成新键正常重审；merge/无新 commit 不订阅保持现状。
- [x] T5 测试：tests/runtime/test_issue_4385_pr_review_dedupe.py 全用例 + 既有 PR 订阅/派发回归。
- [x] T6 观测：skip/reuse 字段固定 key/reason/existing_task_seq/report_id（event_skipped.detail + 日志）。
- [x] R2-1 修复 LIKE 通配符未转义（ESCAPE + 结构化精确比对）
- [x] R2-2 判重-登记原子化（`grape_t_pr_review_dedupe_guard` 唯一键 INSERT OR IGNORE 抢占）
- [x] R2-3 统一闸门生效面与账本扫描事件族（PR_EVENT_TYPES + a2a_event）
- [x] R2-4 evt 去重留痕改 list（JSON 可序列化）
- [x] R2-5 补并发/非 opened-updated 事件族测试
- [x] R3-1 条件窃取期望值改取账本登记的 claim_token（payload 落库），修复终态重试并发双派发（QA 第二轮复审 Required）
- [x] R3-2 fail-closed：守卫 token 与登记不一致 / 旧登记无 token 均不窃取，skip 留痕 status=in_flight
- [x] R3-3 补测：并发 in-flight 窃取拦截、无 token 旧登记 fail-closed、孤儿守卫窗口内拦截+过期自愈
- [x] R6-1 修复前端 ratchet 半同步（页面 ?v= / 注入 ?v= / i18n cacheVer 抬档 + 指纹按真实树重算），3 守卫归零
- [x] R6-2 去重键纳入目标分支（retarget 同 head_sha 改分支 → 新键重新审查）+ retarget×dedupe 交叠用例
