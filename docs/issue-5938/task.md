# Task: Issue #5938

- [x] T1 `pipeline_config.get_scene_engine_binding`：repo_key 归一 + user 场景兜底。
- [x] T2 `engine_select.pick_engine`：uid/id 双轨绑定统一解析。
- [x] T3 `engine_select.explain_engine_selection`：bound/pool/selected 同源，新增 uid/status 取证。
- [x] T4 `engine_select.scene_dispatch_failure_reason`：阶段化诊断（no_scene/no_node/unbound/
      deregistered/tag_filtered/heartbeat/all_offline）。
- [x] T5 `event_pipeline`：bound 场景失败改用阶段化原因。
- [x] T6 `scenes._scene_engine_status`：uid 优先；org_id 语义注释。
- [x] T7 `scenes._validate_scene_engine_ids`：跨组织绑定 400 阻止 + 提示。
- [x] T8 回归测试（新增 `tests/runtime/test_issue_5938_uid_binding_dispatch.py`，11 用例）。
- [x] T9 跑目标测试、`make lint`、`python3 scripts/check-arch.py`。