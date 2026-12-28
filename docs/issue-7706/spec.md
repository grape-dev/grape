# Issue #7706 — clarify 续跑目标判定（failed→resume 后不误派 VOD）

## 目标
修复 issues clarify 续跑在 Issue 经历 failed→resume 后按当前节点/阶段派发，避免把已进入下游的任务误派回 VOD。

## 背景
`get_events` 按 `seq` 倒序返回（最新在前）。续跑目标解析与 resume 节点推算却遍历 `reversed(events)`（最早在前）：
- resume 取到最早的 completed 节点 vod，把续派 stage 算成 issue；
- clarify 续跑在 `owner_agent=resume` 兜底时又取到最早事件 vod，派发目标误判为 VOD。

## 范围
- `src/domains/runtime/issue_resume.py`：按 seq 倒序取最近完成节点，resume_stage 与派发目标一致。
- `src/api/a2a_dispatch.py`：`_resolve_continuation_target` 按 seq 倒序取最近真实 agent；resume 标记优先采用仍在途/失败的最近节点，否则采用记录 stage。
- `tests/runtime/test_issue_7706_clarify_resume_target.py`：覆盖 resume 后 clarify 目标判定、边界与正常 issue→issue 路径。

## 验收
- failed→resume 后 clarify 续跑道 coding 而非 vod。
- 正常 issue→issue 交办/clarify 与 owner_agent 缺失路径不回归。
- 新增用例与现有相关测试通过。