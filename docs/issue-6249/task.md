# Issue #6249 — 任务拆解（task）

- [x] 共享校验函数：`scene_skill_scope.failure_root_cause` / `repair_paths` /
      `evaluate_scene_consistency`。
- [x] 保存/更新入口：`scenes._validate_scene_skill_scope` 接入共享函数，
      400 顶层输出 `root_cause` + `repair_paths`。
- [x] 可配置降级：`GRAPE_SCENE_SCOPE_SAVE_ON_MISMATCH=warn|allow|degrade` 告警放行。
- [x] 派发前置留痕：`_fail_skill_resolve_event` 写根因与修复路径，
      `_fail_event` 落 `failure_info.failure_category=scope_mismatch`。
- [x] A2A 400 回执：补充 `root_cause` / `repair_paths`，message 附首条修复路径。
- [x] 测试：`tests/mgmt/test_issue_6249_scene_scope_consistency.py`（共享函数 /
      保存拦截 / 降级 / 派发根因 / 环境失败区分 / 一致场景回归）。