# Plan: Issue #6534 — 任务派发注入的 GRAPE_ISSUE_ID 必须是内部卡片主键

## 根因

`GRAPE_ISSUE_ID` 曾被编号、内部主键、`#N` 锚点混用：消费侧按空值或编号调用接口时
得到 404/400；按编号列回读也可能命中同号异行，产生错误卡片。

## 方案

- `resolve_issue_card_id_traced`：按 Issue 编号解析主键并返回来源 `db:number`。
- `read_issue_number_by_card_id`：按内部主键回读编号，用于映射校验与识别「主键当编号」。
- `issue_card_mapping_matches`：回读编号与注入编号不一致只告警，保留按编号解析出的主键。
- `resolve_dispatch_issue_id`：统一处理编号 / 主键 / 伪 id，返回
  `(card_id, source, issue_number, mismatch)`。
- `emit_issue_id_env` / `fill_issue_id_env`：成功写 `GRAPE_ISSUE_ID` +
  `GRAPE_ISSUE_ID_SOURCE`，失败落 `GRAPE_ISSUE_ID_RESOLVE_FAILED`，不写空串。
- 派发主路径、`build_task_env`、重派与对话入队共用上述入口。

## 测试

`tests/runtime/test_issue_6534_issue_id_injection.py`：主键注入、主键沿用、映射漂移
告警、解析失败不兜底、重派/对话入队与派发主路径同源。