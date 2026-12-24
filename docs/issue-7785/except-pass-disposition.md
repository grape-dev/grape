# Issue #7785 except: pass 分类处置表

共处置 238 处（critical 61，best-effort 177）。判定口径：关键路径（状态变更/事务提交回滚/派发闸门/事件终态/失败留痕）改为 `log.warning` + `grape_runtime_swallowed_exception_total{site}`；合理 best-effort 保留 `pass` 并标注豁免理由。

| # | 文件:行 | 函数 | 分类 | 动作 | 理由 |
|---|---|---|---|---|---|
| 1 | `engine/service.py:820` | `_fail_task_with_reason` | critical | log.warning + metric |  |
| 2 | `engine/service.py:859` | `_fail_task_chat_unclaimed` | critical | log.warning + metric |  |
| 3 | `engine/service.py:975` | `_write_dispatch_exhausted` | critical | log.warning + metric |  |
| 4 | `engine/service.py:1040` | `_write_dispatch_park` | critical | log.warning + metric |  |
| 5 | `engine/service.py:1098` | `_handle_dispatch_transient_unreachable` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 6 | `engine/service.py:1512` | `_fail_task_pool_unclaimed` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 7 | `engine/service.py:1586` | `_fail_task_pool_unhealthy` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 8 | `engine/service.py:1649` | `get_execution_mode` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 9 | `engine/service.py:1828` | `_runtime_claimable_reason_locked` | critical | log.warning + metric |  |
| 10 | `engine/service.py:1837` | `_runtime_claimable_reason_locked` | critical | log.warning + metric |  |
| 11 | `engine/service.py:1936` | `_log_pool_skip_once` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 12 | `engine/service.py:2032` | `_note_claim_gate_open` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 13 | `engine/service.py:2260` | `_disk_guard_decision` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 14 | `engine/service.py:2273` | `_log_disk_skip_once` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 15 | `engine/service.py:2301` | `_note_disk_decision` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 16 | `engine/service.py:2367` | `_check_pool_selector_reachable` | critical | log.warning + metric |  |
| 17 | `engine/service.py:2470` | `_fail_task_selector` | critical | log.warning + metric |  |
| 18 | `engine/service.py:2568` | `_pack_skill_dir` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 19 | `engine/service.py:2885` | `_collect_server_env` | best-effort | keep pass + exemption comment | optional environment/metadata enrichment |
| 20 | `engine/service.py:2948` | `load_project_info` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 21 | `engine/service.py:3019` | `load_project_info_with_obs` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 22 | `engine/service.py:3081` | `collect_knowledge_files` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 23 | `engine/service.py:3087` | `collect_knowledge_files` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 24 | `engine/service.py:3097` | `collect_knowledge_files` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 25 | `engine/service.py:3248` | `verify_skill_materializable` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 26 | `engine/service.py:3391` | `_enqueue_target_is_sandbox` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 27 | `engine/service.py:3622` | `enqueue_task` | best-effort | keep pass + exemption comment | noqa: BLE001 - 取不到就留空，worker 侧回退其它候选 |
| 28 | `engine/service.py:3629` | `enqueue_task` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 29 | `engine/service.py:3649` | `enqueue_task` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 30 | `engine/service.py:3671` | `enqueue_task` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 31 | `engine/service.py:3753` | `enqueue_task` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 32 | `engine/service.py:3824` | `enqueue_task` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 33 | `engine/service.py:3829` | `enqueue_task` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 34 | `engine/service.py:3836` | `enqueue_task` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 35 | `engine/service.py:4066` | `_recover_stale_dispatched` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 36 | `engine/service.py:4087` | `_recover_stale_dispatched` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 37 | `engine/service.py:4097` | `_recover_stale_dispatched` | best-effort | keep pass + exemption comment | display title fallback |
| 38 | `engine/service.py:4114` | `_recover_stale_dispatched` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 39 | `engine/service.py:4131` | `_recover_stale_dispatched` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 40 | `engine/service.py:4151` | `_recover_stale_dispatched` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 41 | `engine/service.py:4303` | `_claim_runtime_candidates` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 42 | `engine/service.py:4441` | `_claim_row_skip_reason` | critical | log.warning + metric |  |
| 43 | `engine/service.py:4583` | `claim` | critical | log.warning + metric |  |
| 44 | `engine/service.py:4664` | `claim` | critical | log.warning + metric |  |
| 45 | `engine/service.py:4764` | `claim` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 46 | `engine/service.py:4768` | `claim` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 47 | `engine/service.py:4830` | `get_task` | best-effort | keep pass + exemption comment | optional environment/metadata enrichment |
| 48 | `engine/service.py:4977` | `_engine_claimable_now` | critical | log.warning + metric |  |
| 49 | `engine/service.py:5376` | `_takeover_placeholder_gate` | critical | log.warning + metric |  |
| 50 | `engine/service.py:5526` | `claim_by_tag` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 51 | `engine/service.py:5535` | `claim_by_tag` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 52 | `engine/service.py:5575` | `claim_by_tag` | critical | log.warning + metric |  |
| 53 | `engine/service.py:5638` | `claim_by_tag` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 54 | `engine/service.py:5642` | `claim_by_tag` | critical | log.warning + metric |  |
| 55 | `engine/service.py:5714` | `claim_by_tag` | critical | log.warning + metric |  |
| 56 | `engine/service.py:5761` | `claim_by_tag` | critical | log.warning + metric |  |
| 57 | `engine/service.py:6291` | `_cascade_clear_failure` | best-effort | keep pass + exemption comment | noqa: BLE001 - 退避状态清理失败不阻断收敛 |
| 58 | `engine/service.py:7229` | `update_task_status` | critical | log.warning + metric |  |
| 59 | `engine/service.py:7431` | `_update_task_status_once` | best-effort | keep pass + exemption comment | noqa: BLE001 - 回滚失败不掩盖原始锁错误 |
| 60 | `engine/service.py:7587` | `_update_task_status_once` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 61 | `engine/service.py:7965` | `report_messages` | critical | log.warning + metric |  |
| 62 | `engine/service.py:8052` | `list_task_messages` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 63 | `engine/service.py:8088` | `list_task_messages_recent` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 64 | `engine/service.py:8531` | `_run_aggregate_recheck` | critical | log.warning + metric |  |
| 65 | `engine/service.py:9103` | `_complete_task_leak_and_span` | best-effort | keep pass + exemption comment | noqa: BLE001 - 指标失败不影响收尾 |
| 66 | `engine/service.py:9116` | `_complete_task_leak_and_span` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 67 | `engine/service.py:9388` | `_complete_task_event_archive` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 68 | `engine/service.py:9554` | `_complete_task_build_errors` | best-effort | keep pass + exemption comment | noqa: BLE001 - 归因落库失败不阻断收尾 |
| 69 | `engine/service.py:9757` | `_complete_task_observability` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 70 | `engine/service.py:9762` | `_complete_task_observability` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 71 | `engine/service.py:9766` | `_complete_task_observability` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 72 | `engine/service.py:9772` | `_complete_task_observability` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 73 | `engine/service.py:9909` | `_rollback_on_db_busy` | best-effort | keep pass + exemption comment | noqa: BLE001 - 回滚失败不掩盖原始锁错误 |
| 74 | `engine/service.py:10161` | `_finalize_stream_end_locked` | best-effort | keep pass + exemption comment | noqa: BLE001 - 指标失败不影响收尾 |
| 75 | `engine/service.py:10178` | `_finalize_stream_end_locked` | best-effort | keep pass + exemption comment | noqa: BLE001 - 指标失败不影响收尾 |
| 76 | `engine/service.py:10194` | `_finalize_stream_end_locked` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 77 | `engine/service.py:10313` | `enrich_task_on_late_report` | critical | log.warning + metric |  |
| 78 | `engine/service.py:10395` | `_set_task_late_result` | best-effort | keep pass + exemption comment | noqa: BLE001 - 指标失败不影响收尾 |
| 79 | `engine/service.py:10460` | `_handle_vod_recommend_complete` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 80 | `engine/service.py:10470` | `_handle_vod_recommend_complete` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 81 | `engine/service.py:10495` | `_handle_vod_recommend_complete` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 82 | `engine/service.py:10527` | `_handle_vod_recommend_complete` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 83 | `engine/service.py:10583` | `_task_errors_json` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 84 | `engine/service.py:10805` | `_parse_task_ts` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 85 | `engine/service.py:11140` | `_escalate_baseline_issue` | best-effort | keep pass + exemption comment | noqa: BLE001 - 计数失败不影响升级动作 |
| 86 | `engine/service.py:11185` | `_terminal_failure_retry_count` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 87 | `engine/service.py:11293` | `_notify_terminal_failure` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 88 | `engine/service.py:11393` | `_fail_task_span` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 89 | `engine/service.py:11557` | `_fail_task_blocked_status_and_span` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 90 | `engine/service.py:11585` | `_fail_task_archive_and_summary` | best-effort | keep pass + exemption comment | noqa: BLE001 - 历史错误读取失败不阻断归档判别 |
| 91 | `engine/service.py:11769` | `_fail_task_errors_and_status_update` | best-effort | keep pass + exemption comment | noqa: BLE001 - 归因落库失败不阻断判死 |
| 92 | `engine/service.py:11780` | `_fail_task_errors_and_status_update` | critical | log.warning + metric |  |
| 93 | `engine/service.py:11840` | `_fail_task_token_expiry_prepare` | critical | log.warning + metric |  |
| 94 | `engine/service.py:11912` | `_fail_task_token_expiry_prepare` | critical | log.warning + metric |  |
| 95 | `engine/service.py:11944` | `_fail_task_token_expiry_notify` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 96 | `engine/service.py:11987` | `_fail_task_token_expiry_notify` | critical | log.warning + metric |  |
| 97 | `engine/service.py:12040` | `_fail_task_no_token_and_session_check` | critical | log.warning + metric |  |
| 98 | `engine/service.py:12113` | `_fail_task_observability_and_notify` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 99 | `engine/service.py:12118` | `_fail_task_observability_and_notify` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 100 | `engine/service.py:12124` | `_fail_task_observability_and_notify` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 101 | `engine/service.py:12130` | `_fail_task_observability_and_notify` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 102 | `engine/service.py:12516` | `reap_stale_runtimes` | critical | log.warning + metric |  |
| 103 | `engine/service.py:13831` | `_locked_connection` | best-effort | keep pass + exemption comment | best-effort temp/worktree cleanup |
| 104 | `engine/service.py:13854` | `_session_token_lock_name` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 105 | `engine/service.py:14037` | `sync_task_session_token` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 106 | `engine/service.py:14041` | `sync_task_session_token` | critical | log.warning + metric |  |
| 107 | `engine/service.py:14064` | `sync_task_session_token` | critical | log.warning + metric |  |
| 108 | `engine/service.py:14221` | `_clear_task_session_token_snapshot` | critical | log.warning + metric |  |
| 109 | `engine/service.py:14383` | `_release_task_token_lock` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 110 | `pipeline/event_pipeline.py:1936` | `_create_direct_task` | critical | log.warning + metric |  |
| 111 | `pipeline/event_pipeline.py:2062` | `_create_direct_task` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 112 | `pipeline/event_pipeline.py:2383` | `cancel_direct_task` | critical | log.warning + metric |  |
| 113 | `pipeline/event_pipeline.py:2879` | `_inject_bot_agent_env` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 114 | `pipeline/event_pipeline.py:2938` | `_inject_bot_agent_env` | best-effort | keep pass + exemption comment | optional environment/metadata enrichment |
| 115 | `pipeline/event_pipeline.py:3553` | `_inject_baseline_resolution_env` | best-effort | keep pass + exemption comment | noqa: BLE001 - 序列化失败只丢标注细节，不阻断 |
| 116 | `pipeline/event_pipeline.py:4160` | `_merged_issue_exists` | best-effort | keep pass + exemption comment | noqa: BLE001 - 卡片读失败继续其它本地证据 |
| 117 | `pipeline/event_pipeline.py:4172` | `_merged_issue_exists` | best-effort | keep pass + exemption comment | noqa: BLE001 - 本地读失败按不存在处理（宁可不派不误派） |
| 118 | `pipeline/event_pipeline.py:4758` | `_dispatch_subscription_agent` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 119 | `pipeline/event_pipeline.py:4785` | `_dispatch_subscription_agent` | best-effort | keep pass + exemption comment | display title fallback |
| 120 | `pipeline/event_pipeline.py:5566` | `_stage_normalize` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 121 | `pipeline/event_pipeline.py:5620` | `_stage_admit` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 122 | `pipeline/event_pipeline.py:5786` | `_stage_admit` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 123 | `pipeline/event_pipeline.py:5822` | `_stage_admit` | critical | log.warning + metric |  |
| 124 | `pipeline/event_pipeline.py:5944` | `_stage_admit_2` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 125 | `pipeline/event_pipeline.py:6030` | `_stage_admit_2` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 126 | `pipeline/event_pipeline.py:6331` | `_stage_route` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 127 | `pipeline/event_pipeline.py:6425` | `_stage_route` | critical | log.warning + metric |  |
| 128 | `pipeline/event_pipeline.py:6500` | `_stage_route` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 129 | `pipeline/event_pipeline.py:6505` | `_stage_route` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 130 | `pipeline/event_pipeline.py:6512` | `_stage_route` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 131 | `pipeline/event_pipeline.py:6598` | `_stage_dispatch` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 132 | `pipeline/event_pipeline.py:6946` | `_stage_dispatch_2` | critical | log.warning + metric |  |
| 133 | `pipeline/event_pipeline.py:7080` | `_stage_dispatch_2` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 134 | `pipeline/event_pipeline.py:8078` | `_fail_event` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 135 | `pipeline/event_pipeline.py:8089` | `_fail_event` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 136 | `pipeline/event_pipeline.py:8249` | `_delayed_recheck_should_skip` | critical | log.warning + metric |  |
| 137 | `pipeline/event_pipeline.py:8257` | `_delayed_recheck_should_skip` | critical | log.warning + metric |  |
| 138 | `pipeline/event_pipeline.py:8600` | `_claim_and_dispatch_queued` | critical | log.warning + metric |  |
| 139 | `pipeline/event_pipeline.py:9404` | `_enqueue_pipeline_task` | critical | log.warning + metric |  |
| 140 | `pipeline/event_pipeline.py:9485` | `_enqueue_pipeline_task` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 141 | `pipeline/event_pipeline.py:9492` | `_enqueue_pipeline_task` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 142 | `pipeline/event_pipeline.py:9525` | `_enqueue_pipeline_task` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 143 | `pipeline/event_pipeline.py:9596` | `_enqueue_pipeline_task` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 144 | `pipeline/event_pipeline.py:9891` | `_read_scene_linked_repos` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 145 | `pipeline/event_pipeline.py:9897` | `_read_scene_linked_repos` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 146 | `pipeline/event_pipeline.py:10027` | `build_task_env` | best-effort | keep pass + exemption comment | optional environment/metadata enrichment |
| 147 | `pipeline/event_pipeline.py:10121` | `_materialize_direct_workdir` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 148 | `pipeline/event_pipeline.py:10133` | `_materialize_direct_workdir` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 149 | `pipeline/event_pipeline.py:10509` | `_cleanup_direct_workdir` | best-effort | keep pass + exemption comment | best-effort temp/worktree cleanup |
| 150 | `pipeline/event_pipeline.py:10519` | `_cleanup_direct_workdir` | best-effort | keep pass + exemption comment | best-effort temp/worktree cleanup |
| 151 | `pipeline/event_pipeline.py:10542` | `_cleanup_direct_workdir` | best-effort | keep pass + exemption comment | best-effort temp/worktree cleanup |
| 152 | `pipeline/event_pipeline.py:10577` | `_extract_deploy_url` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 153 | `pipeline/event_pipeline.py:11153` | `_post_result_to_issue` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 154 | `pipeline/event_pipeline.py:11163` | `_post_result_to_issue` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 155 | `pipeline/event_pipeline.py:11237` | `_post_result_to_issue` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 156 | `pipeline/event_pipeline.py:11250` | `_post_result_to_issue` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 157 | `pipeline/event_pipeline.py:11332` | `_post_result_to_issue_from_exec_done` | critical | log.warning + metric |  |
| 158 | `pipeline/event_pipeline.py:11368` | `_post_result_to_pr` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 159 | `pipeline/event_pipeline.py:11544` | `_sync_issue_comments_to_conversation` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 160 | `pipeline/event_pipeline.py:11593` | `_redispatch_vod_after_recommend` | best-effort | keep pass + exemption comment | display title fallback |
| 161 | `pipeline/event_pipeline.py:12545` | `_vcs_get_issue` | best-effort | keep pass + exemption comment | noqa: BLE001 - 退避层读失败一律放行 |
| 162 | `pipeline/event_pipeline.py:12553` | `_vcs_get_issue` | best-effort | keep pass + exemption comment | noqa: BLE001 - 恢复信号上报失败不阻断存在性判定 |
| 163 | `pipeline/event_pipeline.py:12559` | `_vcs_get_issue` | best-effort | keep pass + exemption comment | noqa: BLE001 - 永久失败打标失败不阻断缺失判定 |
| 164 | `pipeline/event_pipeline.py:12566` | `_vcs_get_issue` | best-effort | keep pass + exemption comment | noqa: BLE001 - 永久失败打标失败不阻断未知判定 |
| 165 | `engine/repogit.py:641` | `workspace_baseline_state` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 166 | `engine/repogit.py:1100` | `_write_workspace_lease` | best-effort | keep pass + exemption comment | best-effort temp/worktree cleanup |
| 167 | `engine/repogit.py:1114` | `_workspace_lease_heartbeat_seconds` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 168 | `engine/repogit.py:1172` | `_loop` | critical | log.warning + metric |  |
| 169 | `engine/repogit.py:1959` | `_metrics_self_heal_inc` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 170 | `engine/repogit.py:3106` | `_is_git_timeout_result` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 171 | `engine/repogit.py:5036` | `_baseline_candidates` | best-effort | keep pass + exemption comment | noqa: BLE001 - 候选收集失败不阻断交付 |
| 172 | `engine/repogit.py:5042` | `_baseline_candidates` | best-effort | keep pass + exemption comment | noqa: BLE001 - 候选收集失败不阻断交付 |
| 173 | `engine/repogit.py:5324` | `_write_askpass_script` | best-effort | keep pass + exemption comment | best-effort temp/worktree cleanup |
| 174 | `engine/repogit.py:5333` | `_write_askpass_script` | best-effort | keep pass + exemption comment | best-effort temp/worktree cleanup |
| 175 | `engine/repogit.py:6486` | `_rollback_dot_git` | best-effort | keep pass + exemption comment | best-effort temp/worktree cleanup |
| 176 | `engine/repogit.py:6577` | `_fail` | best-effort | keep pass + exemption comment | noqa: BLE001 - 清理失败不掩盖原始错误 |
| 177 | `engine/repogit.py:8666` | `_branch_vs_baseline` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 178 | `engine/repogit.py:8795` | `_precheck_behind_threshold` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 179 | `engine/repogit.py:8912` | `align_diverged_worktree` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 180 | `engine/repogit.py:9525` | `_ensure_repo_base_with_context` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 181 | `engine/repogit.py:11439` | `cleanup_pr_worktree` | best-effort | keep pass + exemption comment | best-effort temp/worktree cleanup |
| 182 | `engine/repogit.py:11586` | `cleanup_issue_worktree` | best-effort | keep pass + exemption comment | best-effort temp/worktree cleanup |
| 183 | `engine/repogit.py:12333` | `ensure_agents_md_present` | best-effort | keep pass + exemption comment | best-effort temp/worktree cleanup |
| 184 | `a2a_dispatch.py:84` | `_run_handoff_emit_bounded` | best-effort | keep pass + exemption comment | best-effort temp/worktree cleanup |
| 185 | `a2a_dispatch.py:88` | `_run_handoff_emit_bounded` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 186 | `a2a_dispatch.py:1597` | `run_a2a_dispatch` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 187 | `a2a_dispatch.py:1780` | `run_a2a_dispatch` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 188 | `a2a_dispatch.py:1789` | `run_a2a_dispatch` | critical | log.warning + metric |  |
| 189 | `a2a_dispatch.py:1863` | `run_a2a_dispatch` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 190 | `a2a_dispatch.py:1935` | `run_a2a_dispatch` | critical | log.warning + metric |  |
| 191 | `a2a_dispatch.py:1958` | `run_a2a_dispatch` | critical | log.warning + metric |  |
| 192 | `a2a_dispatch.py:2398` | `dispatch_issue_continuation` | best-effort | keep pass + exemption comment | display title fallback |
| 193 | `a2a_dispatch.py:4004` | `a2a_endpoint` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 194 | `a2a_dispatch.py:4135` | `a2a_endpoint` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 195 | `a2a_dispatch.py:4583` | `a2a_endpoint` | best-effort | keep pass + exemption comment | display title fallback |
| 196 | `a2a_dispatch.py:4757` | `a2a_endpoint` | best-effort | keep pass + exemption comment | display title fallback |
| 197 | `a2a_dispatch.py:5019` | `a2a_endpoint` | critical | log.warning + metric |  |
| 198 | `routes/webhook.py:266` | `_header_get` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 199 | `routes/webhook.py:387` | `_handle_repo_deleted` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 200 | `routes/webhook.py:2525` | `_handoff_result_of` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 201 | `routes/webhook.py:2809` | `_enqueue_a2a_queued` | best-effort | keep pass + exemption comment | display title fallback |
| 202 | `routes/webhook.py:2919` | `_record_webhook_5xx` | best-effort | keep pass + exemption comment | noqa: BLE001 - 仓库名规范化失败沿用原值 |
| 203 | `routes/webhook.py:2926` | `_record_webhook_5xx` | best-effort | keep pass + exemption comment | noqa: BLE001 - 埋点绝不影响响应码 |
| 204 | `routes/webhook.py:3373` | `_authorize_a2a` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 205 | `routes/webhook.py:4066` | `_handoff_persist_context_and_audit` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 206 | `routes/webhook.py:4206` | `_handoff_append_event` | best-effort | keep pass + exemption comment | display title fallback |
| 207 | `routes/webhook.py:5932` | `_on_handoff_dispatch` | critical | log.warning + metric |  |
| 208 | `routes/webhook.py:5956` | `_on_handoff_dispatch` | critical | log.warning + metric |  |
| 209 | `routes/events.py:942` | `get_event_detail` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 210 | `routes/events.py:1027` | `get_event_detail` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 211 | `routes/events.py:1064` | `get_event_detail` | best-effort | keep pass + exemption comment | observability/metrics emission must not affect main path |
| 212 | `routes/events.py:1097` | `get_event_detail` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 213 | `routes/events.py:1327` | `terminate_event` | critical | log.warning + metric |  |
| 214 | `routes/events.py:1657` | `_plugin_emit_fail` | best-effort | keep pass + exemption comment | 指标注册被并发替换等异常态 |
| 215 | `routes/events.py:1899` | `_redispatch_a2a_event` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 216 | `routes/events.py:1933` | `_redispatch_a2a_event` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 217 | `routes/events.py:1994` | `_fail` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 218 | `routes/events.py:2143` | `_redispatch_prompt_from_event` | best-effort | keep pass + exemption comment | optional metadata lookup with default fallback |
| 219 | `routes/events.py:2529` | `a2a_redo_event` | best-effort | keep pass + exemption comment | display title fallback |
| 220 | `routes/events.py:2679` | `_cancel_issue_tasks` | critical | log.warning + metric |  |
| 221 | `routes/events.py:2864` | `_run_conversation` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 222 | `routes/events.py:2974` | `delete_event_knowledge` | best-effort | keep pass + exemption comment | best-effort enrichment/logging, failure already handled |
| 223 | `routes/events.py:3227` | `_execute_conv_task` | critical | log.warning + metric |  |
| 224 | `routes/events.py:3356` | `_execute_conv_task` | critical | log.warning + metric |  |
| 225 | `event_store.py:754` | `reopen_handed_off_events` | critical | log.warning + metric |  |
| 226 | `event_store.py:1127` | `append_event` | critical | log.warning + metric |  |
| 227 | `event_store.py:1145` | `append_event` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 228 | `event_store.py:1224` | `append_queued_a2a_event` | critical | log.warning + metric |  |
| 229 | `event_store.py:1409` | `requeue_a2a_event_engine_unreachable` | critical | log.warning + metric |  |
| 230 | `event_store.py:1462` | `mark_a2a_queue_delivered` | critical | log.warning + metric |  |
| 231 | `event_store.py:1523` | `mark_a2a_queue_retry` | critical | log.warning + metric |  |
| 232 | `event_store.py:1566` | `mark_a2a_queue_expired` | critical | log.warning + metric |  |
| 233 | `event_store.py:2256` | `merge_event_payload` | critical | log.warning + metric |  |
| 234 | `event_store.py:2293` | `merge_event_failure_info` | critical | log.warning + metric |  |
| 235 | `event_store.py:2870` | `parse_agent_output_json` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 236 | `event_store.py:2878` | `parse_agent_output_json` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 237 | `event_store.py:3896` | `update_event_complete` | best-effort | keep pass + exemption comment | fallback parse/default value, main path continues |
| 238 | `event_store.py:5321` | `append_event_agent_logs` | critical | log.warning + metric |  |
