# Plan: Issue #3439 实现方案

## 改动点
1. **builder.py 归一化 reason**：`_degraded_reason_entry(code, stage, message)` 与 `_set_degraded_reasons(meta, reasons)` 复用 Issue #2140 原因码枚举；`degraded_reason` 由各失败分支按 #2140 契约写入机器码，`_set_degraded_reasons` 只写 `degraded_reasons` 与 `degraded_reason_text`；成功路径清空两字段（保持 meta 不残留旧原因）；分支列表探测失败回落 main/master 时记录 `branches_analyzed_empty`（不置 degraded 布尔，透明披露部分失败）。
2. **渲染区分**：`_cap(text, limit, missing_reason="")` 空串时 degraded 上下文输出「本节未生成：<原因>」，否则「N/A（无对应内容）」；`_build_graph_md` / `_build_capabilities_md` 从 meta 取 `degraded_reason_text` 作为 missing_reason；degraded 分支调用处的字面量 "N/A" 改传空串，统一走占位生成。
3. **prompt**：降级提示同时展示机器码与人类可读说明，缺字段时回退 `degraded_reasons[].code`。
4. **透传**：`load_project_info` / `repos project info` 对 meta 整包读写，天然透传新字段；补单测锁行为。
5. **runbook**：本仓交付 `docs/issue-3439/degraded-forensics-runbook.md`（目标分支 → tree --depth single → contents --raw → [degraded] 标注 + 读 degraded_reasons/degraded_reason_text）。issue-cli / vod-cli / coding-cli 的官方 runbook 由独立 grape-skills 仓库供给，需在那边同步同款段落；本 PR 不含 skills 仓改动。
6. **测试**：`test_project_info_degraded.py` 新增 TestDegradedReasonsMeta / TestDegradedRendering / TestReasonPassthrough；更新 TestCapHelper 空串期望为「N/A（无对应内容）」；保持 `test_project_info_degraded_reason.py` 契约测试全绿。

## 兼容性
- `degraded_reason` 维持 Issue #2140 机器码语义；新增 `degraded_reasons` / `degraded_reason_text` 字段，`degraded`/`note`/`engine_version` 语义不变。
- 渲染占位从 "N/A" 变为「N/A（无对应内容）」/「本节未生成：…」，属 Spec 要求的行为修正，同步更新受影响断言。

## 测试 seam
公开 seam = `build_project_info()` 的 meta 产物 + 生成的 md 文档 + `load_project_info()` 读取结果（不测内部私有状态，通过产物断言）。

## 提交拆分（TDD 红/绿）
1. `test(#3439)`: 先写失败测试（reasons meta + 渲染区分 + 透传）。
2. `feat(#3439)`: builder 归一化 + 渲染实现使测试转绿。
3. `docs(#3439)`: runbook 取证路径。