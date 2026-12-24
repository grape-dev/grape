# Plan: Issue #7466 — 开发者指令只认显式 token

## 方案

### 指令解析（developer_commands.py）

- `_DEVELOPER_COMMANDS` 仅登记 `/done`、`/cancel`、`/resume`。
- `parse_developer_command` 逐行归一化（`strip` → `lower` → 去句末标点）后查表；
  支持 `@<bot> /done` 形式的显式触发；整条文本不再参与子串扫描。
- `is_report_comment(text, issue_title)`：标题含 `[晨会]` / `[纪要]`，或正文首行匹配
  `纪要[:：]` 时返回 True，汇报类评论仅接受 `@<bot>` 显式触发。

### 评论事件入口（event_pipeline.py）

1. 抽出 `_handle_issue_comment_developer_command`：解析、汇报豁免、`@<bot>` 覆盖、
   动作执行与统一留痕不再内联在 `_stage_admit`。
2. 指令命中先在 Issue 回评再执行副作用；`/cancel` `/resume` 在执行后按实际结果
   （affected / dispatch）回评，noop 不宣称已取消/已恢复。
3. `append_skipped_event` 传 `issue_id`，并记录 `user_confirm_done` /
   `user_cancel` / `user_resume*` reason。

### 读侧可见性（routes/issues.py + event_store.py）

- `event_store.get_issue_visible_skipped` 按对外可见 reason 集合读取 `event_skipped`。
- `get_issue_detail` 输出 `skipped_events`，Issue 详情可看到 `user_confirm_done`。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 指令判据 | 整行 token | 纪要正文「任务完成」是状态描述，子串/整条匹配都无边界 |
| 中文自然语言词 | 移除 | 任何自然语言判据都会把汇报当指令 |
| 留痕与副作用顺序 | 先留痕后副作用 | 现状副作用先发生且无回评，用户侧表现为评论凭空消失 |
| 汇报类单 | 按标题与正文首行豁免 + `@bot` 显式触发 | 汇报正文是状态罗列，但仍需人工逃生通道 |
| 回评文案 | 按实际结果 | 避免 noop 路径宣称已取消/已恢复，与审计 reason 矛盾 |
| 留痕失败 | 告警后继续执行 | 留痕是说明，不是指令成立的前提 |

## 测试

`tests/runtime/test_issue_7466_developer_command_token.py` 在内存库上跑真实
`run_pipeline` 入口，覆盖五类输入、标题/首行豁免独立验证、`@<bot>` 触发、
正常建事件/派发/回评、cancel/resume 实际结果回评、Issue 详情 skip 可见性；
同步更新原有指令解析用例的中文指令期望（改为显式 `/done`）。
