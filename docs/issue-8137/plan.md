# Plan: Issue #8137 — 任务元数据补充技能绑定状态与任务类型

## 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 技能绑定状态 | A. 新增 `skill_bound` bool；B. 只在文档解释 `skill` 空串 | A | 结构化布尔字段可核验、向后兼容，调用方无需解析空串歧义 |
| 任务类型标识 | A. 新增 `task_kind`（event_type 的别名）；B. 直接暴露 `event_type` | B | `agent_tasks.event_type` 就是任务类型的既有枚举（`autopilot_event`、`a2a_event` 等），直接暴露同名值，文档与库内值一一对应、可核验，不引入第二套词汇 |
| 元数据缺失判定 | A. 新增三态 `skill_state`；B. 用既有字段组合表达 | B | 服务端只陈述事实（`skill`、`event_type`），三态判定属于调用方策略，服务端不应代为解释 |
| 视图范围 | A. 只改 `list_runtime_tasks`；B. 同形视图一并改 | B | `list_credential_tasks` 是同一 `agent_tasks` 元数据视图、同形字段，单改一处会留下同样的空串歧义 |
| 空串来源 | 改写入侧填默认值 | 不改 | 空串是真实语义（无技能自动化），改写入侧会改写历史语义 |
| 存量数据 | 回填 `event_type` | 不回填 | 需求要求保留原始历史；空 `event_type` 本身即「元数据缺失」的可核验信号 |

## 实现

1. `src/domains/runtime/routes/runtime.py`
   - 新增模块内 helper `_task_skill_metadata(skill, event_type)`：`{"skill_bound": bool(skill.strip()), "event_type": event_type.strip()}`，两个任务视图共用，禁止两处各写一份判定。
   - `list_runtime_tasks`：SELECT 追加 `t.event_type`（追加于末列，既有列索引不变），行组装合并 helper 输出。
   - `list_credential_tasks`：同形改动。
   - 两处路由 description 补充 `skill` 空串语义。
2. `src/domains/runtime/routes/runtime_view.py`：视图进程挂载的同一 operation 描述同步（否则设备视图与管理视图描述分叉）。
3. 契约副本：`scripts/regenerate_openapi.py --update-baseline --reason ...` 后再次 regen；三份工件 footer 同代（`x-source-commit` = 本次基线提交）。
4. 文档：`help/api/14-runtime.md` 与 `docs/openapi/14-runtime.md` 双副本同步出参与空值语义；`python -m src.kernel.help_page_gen` 重生成 `src/api/frontend/shell/help.html`（help 文档与产物一致性由 `tests/kernel/test_help_page_generation.py` 守护）。
5. 测试：`tests/runtime/test_issue_8137_task_skill_metadata.py` 走 HTTP 端点覆盖三类结构，并钉住两个任务视图字段一致。

## 风险与对策

| Risk | Impact | Mitigation |
|------|--------|------------|
| 调用方对新增字段做严格 schema 校验 | Low | 仅新增字段，不改变既有字段语义 |
| 契约工件代际分叉（三份 footer） | Med | 一次 `--update-baseline` + 一次 regen 同 `GRAPE_SOURCE_COMMIT`，由 `tests/contracts/test_issue_5326_openapi_footer_drift.py` 守护 |
| 视图进程描述与主进程描述漂移 | Low | `runtime_view.py` 同轮同步，描述文案一致 |
| 行索引错位 | Med | `event_type` 追加在 SELECT 末列，既有 `r[0..16]` / `r[0..14]` 索引不变 |

## 验证

```bash
python3 -m pytest -q tests/runtime/test_issue_8137_task_skill_metadata.py
python3 -m pytest -q tests/runtime/test_issue_6698_task_read_visibility.py
python3 -m pytest -q tests/kernel/test_help_page_generation.py
python3 -m pytest -q tests/contracts/test_issue_5326_openapi_footer_drift.py
python3 scripts/check-api-docs.py --require-baseline
```
