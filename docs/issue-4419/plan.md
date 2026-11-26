# Issue #4419 Plan

## 模块

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/engine/test_evidence.py` | 新增：测试证据记录、discovery 解析、基线差异、类别子集、PR/QA 渲染、差异检测（纯函数，零 DB/网络） |
| `scripts/test_evidence.py` | 新增：collect/render/check 三命令，供 Coding/QA 共用同一证据 JSON |
| `src/api/git_repo_api.py` | 修改：`pulls create` 接受可选 `test_evidence`，由同一记录渲染 PR 描述统计段（幂等） |
| `src/domains/runtime/pipeline/event_pipeline.py` | 修改：结果回帖（Issue/PR）在结构化产出携带 `test_evidence` 时渲染 QA/PR 统计段 |
| `tests/runtime/test_issue_4419_test_evidence.py` | 新增：21/9/12 验收、子集不二次相加、方法/参数组合分列、基线缺失、差异提示、乱序规则、PR/QA 端到端同源 |
| `docs/issue-4419/*` | Spec / Plan / Task |

## 数据流

discovery 输出 + 基线清单 → `build_evidence()` → `TestEvidenceRecord`（同一份 JSON）
→ `render_summary(record, audience="pr"|"qa")` 渲染统计段 → `diff_evidence(pr, qa)` 检测差异并提示。

生产消费方（同一份证据 JSON）：

1. PR 描述：`create_pull` 收到 `test_evidence` → `render_report_section(audience="pr")` → 幂等并入 PR body；
2. QA 报告：结构化 agent 产出携带 `test_evidence` → `_post_result_to_pr` / `_post_result_to_issue`
   → `render_report_section(audience="qa")` 追加到回帖正文；
3. 两处均可传 `counterpart_test_evidence`，差异由 `diff_evidence` 显式提示。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 计数单位 | 方法数为主，参数组合单列 | subTest/参数组合不得混入方法数 |
| 基线缺失 | `unconfirmed` + 不输出原有/新增数字 | 验收要求不生成推测数字 |
| 类别子集 | `subset_of="added"` 显式标注 | checkout 回归 2 个属于新增 12，不二次相加 |
| 类别归类 | 按命中长度取最具体规则 | 规则乱序（order|cli 在 checkout 前）不再把 checkout 回归归入订单/CLI |
| 证据形态 | 纯 JSON 记录 + 确定性渲染 | PR/QA 两处可复算、可对比；#4417 门禁后续复用同一记录 |

## 风险

- 旧报告链路：证据缺失时回退为「无法确认」，不伪造数字。
- 解析兼容：unittest `-v` 与 pytest collect/verbose 两种形态分别解析；无法识别时返回空清单而非猜测。