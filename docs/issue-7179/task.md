# Task：Issue #7179

- [x] T1 派发幂等模块与台账（`a2aev:` / `a2aseq:`，迁移 202612210005）
- [x] T2 事件创建期原子登记（`append_guarded_a2a_event(dispatch_key=...)` + duplicate 出口）
- [x] T3 派发层判重与 seq 回落（`event_pipeline` 短路 + skipped 留痕）
- [x] T4 报告发布单槽（marker + 台账，迁移 202612220002）
- [x] T5 评论网关与系统回帖接入单槽（issues/pulls create、结果回帖）
- [x] T6 回归测试 `tests/runtime/test_issue_7179_a2a_event_dispatch.py`
- [x] T7 既有相关套件回归（#6880/#6227/#4909/#4913/#1770/#544/#4088/#5132）