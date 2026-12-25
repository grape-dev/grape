# Task: Issue #6672

- [ ] T1（红）`tests/kernel/test_issue_6672_business_probe_attribution.py`：403 HTML→denied、404/3xx/HTML→frontend_takeover、回退目标∉被拒集合、全部被拒→degraded、60s 窗口采样（跨 runtime 折叠）。
- [ ] T2（绿）`_StageOutcome` + `_probe_health`/`_probe_business_issues` 返回归因 + `_probe_business_api` 记录 attribution（stage 明细 + 候选级 detail）。
- [ ] T3（绿）`_resolve_business_base` 回退去 denied、无可用候选返回 `("", "degraded")`、日志含归因。
- [ ] T4（绿）guard 失败日志接 `WindowDeduper(60s)`，删除旧 trace 去重；`_clear_business_probe_cache` 联动 reset。
- [ ] T5 `deploy/issue-6672-worker-egress-allow.md` 变更清单（sre 落地）。
- [ ] T6 适配既有断言（`is True/is False` → truthy），回归 3766/6023/1731 与 kernel 相关套件；`make lint`。
- [ ] T7 push `feat/issue-6672`、建 PR（base=dev-liufei）、Issue 评论、A2A QA。
