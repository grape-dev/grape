
import os

import json

import sys

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi.testclient import TestClient

from src.api.main import app

from src.kernel.auth_sdk import auth_token

from src.api import openapi

from src.kernel.auth_sdk.jwt_utils import create_access_token

from src.domains.mgmt.user import db as user_db

from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

EXPECTED_PUBLIC = {
    "settings_system_llm_status": ("get", "/api/settings/llm-credentials/system-status"),
    "auth_beta_apply_verified_identities": ("get", "/api/auth/beta-apply/verified-identities"),
    "scenes_custom_env_detect": ("post", "/api/scenes/{scene_id}/custom-env/detect"),
    "scenes_custom_env_detect_job": ("get", "/api/scenes/{scene_id}/custom-env/detect/jobs/{job_id}"),
    "im_engine_status_api_im_status_get": ("get", "/api/im/status"),
    "im_installations_api_im_installations_get": ("get", "/api/im/installations"),
    "im_channel_health_api_im_channels_health_get": ("get", "/api/im/channels/health"),
    "im_installation_recover_api_im_installations__installation_id__recover_post": ("post", "/api/im/installations/{installation_id}/recover"),
    "im_notify_test_api_im_notify_test_post": ("post", "/api/im/notify-test"),
    "im_set_installation_status_api_im_installations__installation_id__put": ("put", "/api/im/installations/{installation_id}"),
    "im_dingtalk_card_setup_api_im_dingtalk_card_setup_get": ("get", "/api/im/dingtalk/card-setup"),
    "im_dingtalk_card_setup_save_api_im_dingtalk_card_setup_post": ("post", "/api/im/dingtalk/card-setup"),
    "im_notify_prefs_get": ("get", "/api/im/notify-prefs"),
    "im_notify_prefs_put": ("put", "/api/im/notify-prefs"),
    "im_notify_pref_repo_get": ("get", "/api/im/notify-prefs/repos/{repo_key}"),
    "im_notify_pref_repo_put": ("put", "/api/im/notify-prefs/repos/{repo_key}"),
    "im_notify_pref_repo_delete": ("delete", "/api/im/notify-prefs/repos/{repo_key}"),
    "gitrepo_issue_artifacts_clean": ("post", "/api/git-repo/{owner}/{repo}/issues/{number}/artifacts/clean"),
    "dashboard_efficiency_board": ("get", "/api/dashboard/efficiency/board"),
    "dashboard_efficiency_daily": ("get", "/api/dashboard/efficiency/daily"),
    "dashboard_efficiency_issues": ("get", "/api/dashboard/efficiency/issues"),
    "chat_wechat_login_start": ("post", "/api/chat/im/wechat/login/start"),
    "chat_wechat_login_status": ("get", "/api/chat/im/wechat/login/status"),
    "scenes_skill_scope_audit": ("get", "/api/scenes/skill-scope-audit"),
    "scenes_skill_scope_repair": ("post", "/api/scenes/skill-scope-repair"),
    "scenes_pin": ("post", "/api/scenes/{scene_id}/pin"),
    "issues_awaiting-input": ("post", "/api/issues/{issue_id}/awaiting-input"),
    "issues_reactivate": ("post", "/api/issues/{issue_id}/reactivate"),
    "issues_pending-review": ("post", "/api/issues/{issue_id}/pending-review"),
    "issues_review-pass": ("post", "/api/issues/{issue_id}/review-pass"),
    "issues_review-reject": ("post", "/api/issues/{issue_id}/review-reject"),
    "issues_qa-conclusion": ("post", "/api/issues/{issue_id}/qa-conclusion"),
    "runtime_takeover_context": ("get", "/api/runtime/issues/takeover-context"),
    "runtime_task_detail": ("get", "/api/runtime/tasks/{task_id}/detail"),
    # Issue #6859：逐 (repo, PR) 审查锚点读写
    "runtime_pr_review_anchor_get": ("get", "/api/runtime/pr-review-anchor"),
    "runtime_pr_review_anchor_put": ("put", "/api/runtime/pr-review-anchor"),
    "a2a_handoff": ("post", "/api/a2a"),
    "a2a_status": ("get", "/api/a2a/status"),
    "a2a_supersede": ("post", "/api/a2a/supersede"),
    "a2a_cancel": ("post", "/api/a2a/cancel"),
    "a2a_base_sha_resolve": ("post", "/api/a2a/base-sha/resolve"),
    "takeover_list": ("get", "/api/takeover/sessions"),
    "takeover_start": ("post", "/api/takeover/sessions"),
    "takeover_get": ("get", "/api/takeover/sessions/{session_id}"),
    "takeover_abort": ("post", "/api/takeover/sessions/{session_id}/abort"),
    "takeover_attach": ("post", "/api/takeover/sessions/{session_id}/attach"),
    "takeover_finish": ("post", "/api/takeover/sessions/{session_id}/finish"),
    "takeover_progress": ("post", "/api/takeover/sessions/{session_id}/progress"),
    "takeover_request_finish": ("post", "/api/takeover/sessions/{session_id}/request-finish"),
    "im_outbound_api_im_outbound_get": ("get", "/api/im/outbound"),
    "im_outbound_retry_api_im_outbound__out_track_id__retry_post": ("post", "/api/im/outbound/{out_track_id}/retry"),
    "repos_connection_get": ("get", "/api/repos/{provider}/connection"),
    "repos_connection_put": ("put", "/api/repos/{provider}/connection"),
    "repos_connection_delete": ("delete", "/api/repos/{provider}/connection"),
    "repos_create_targets": ("get", "/api/repos/create-targets"),
    "settings_agent_runtime_desired_plugins_put": ("put", "/api/settings/agent-runtimes/{rid}/desired-plugins"),
    "plugins_install_requests_list": ("get", "/api/plugins/install-requests"),
    "plugins_install_requests_create": ("post", "/api/plugins/install-requests"),
    "plugins_runtime_status": ("put", "/api/plugins/{name}/status"),
    "obs_plugin_calls_summary": ("get", "/api/obs/plugin-calls/summary"),
    "obs_plugin_calls": ("get", "/api/obs/plugin-calls"),
    "obs_plugin_coverage": ("get", "/api/obs/plugin-coverage"),
    "track_collect": ("post", "/api/track/collect"),
    "track_device_token": ("post", "/api/track/device-token"),
    "track_voice": ("post", "/api/track/voice"),
    "version_gate_get": ("get", "/api/version-gate"),
    "auth_platform_links": ("get", "/api/auth/platform-links"),
    "engines_meta": ("get", "/api/engines/meta"),
    "serve_chat_file": ("get", "/api/chat/file/{conv_id}/{filename}"),
    "issues_reopen": ("post", "/api/issues/{issue_id}/reopen"),
    "external_api_audit_query": ("get", "/admin/sandbox/external-api-audit/{task_id}"),
    "runtime_cloud_sandbox_kill": ("delete", "/api/runtime/cloud-sandboxes/{sandbox_id}"),
    "runtime_cloud_sandboxes": ("get", "/api/runtime/cloud-sandboxes"),
    "runtime_sandbox_lifecycle_events": ("get", "/api/runtime/sandbox-lifecycle-events"),
    "runtime_sandbox_engines": ("get", "/api/runtime/admin/sandbox/engines"),
    "sandbox_alerts_query": ("get", "/admin/sandbox/audit/{task_id}/alerts"),
    "sandbox_audit_query": ("get", "/admin/sandbox/audit/{task_id}"),
    "sandbox_config_list": ("get", "/admin/sandbox/config"),
    "sandbox_config_update": ("put", "/admin/sandbox/config/{config_id}"),
    "sandbox_paths_create": ("post", "/admin/sandbox/paths"),
    "sandbox_paths_delete": ("delete", "/admin/sandbox/paths/{path_id}"),
    "sandbox_paths_list": ("get", "/admin/sandbox/paths"),
    "sandbox_paths_update": ("put", "/admin/sandbox/paths/{path_id}"),
    "sandbox_whitelist_create": ("post", "/admin/sandbox/whitelist"),
    "sandbox_whitelist_delete": ("delete", "/admin/sandbox/whitelist/{rule_id}"),
    "sandbox_whitelist_list": ("get", "/admin/sandbox/whitelist"),
    "sandbox_whitelist_update": ("put", "/admin/sandbox/whitelist/{rule_id}"),
    "scenes_engine_selector_preview": ("post", "/api/scenes/engine-selector-preview"),
    "settings_bind_engine": ("post", "/api/settings/sandbox-templates/{tpl_id}/bind-engine"),
    "settings_llm_credential_create": ("post", "/api/settings/llm-credentials"),
    "settings_llm_credential_toggle": ("put", "/api/settings/llm-credentials/{cred_id}/toggle"),
    "settings_llm_credential_delete": ("delete", "/api/settings/llm-credentials/{cred_id}"),
    "settings_llm_credentials": ("get", "/api/settings/llm-credentials"),
    "settings_llm_engine_types": ("get", "/api/settings/llm-engine-types"),
    "settings_provider_config_update": ("put", "/api/settings/sandbox-provider-configs/{provider}"),
    "settings_provider_configs": ("get", "/api/settings/sandbox-provider-configs"),
    "settings_repo_llm_credential_delete": ("delete", "/api/settings/llm-credentials/repo/{cred_id}"),
    "settings_repo_llm_credential_toggle": ("put", "/api/settings/llm-credentials/repo/{cred_id}/toggle"),
    "settings_repo_llm_credential_upsert": ("post", "/api/settings/llm-credentials/repo"),
    "settings_repo_llm_credentials_list": ("get", "/api/settings/llm-credentials/repo"),
    "settings_sandbox_engines": ("get", "/api/settings/sandbox-engines"),
    "settings_sandbox_platforms": ("get", "/api/settings/sandbox-platforms"),
    "settings_sandbox_provider_create": ("post", "/api/settings/sandbox-providers"),
    "settings_sandbox_provider_health": ("post", "/api/settings/sandbox-providers/{provider_id}/health"),
    "settings_sandbox_provider_scan_templates": ("post", "/api/settings/sandbox-providers/{provider_id}/scan-templates"),
    "settings_sandbox_provider_toggle": ("put", "/api/settings/sandbox-providers/{provider_id}/toggle"),
    "settings_sandbox_provider_update": ("put", "/api/settings/sandbox-providers/{provider_id}"),
    "settings_sandbox_providers": ("get", "/api/settings/sandbox-providers"),
    "settings_sandbox_template_check": ("post", "/api/settings/sandbox-templates/{tpl_id}/check"),
    "settings_sandbox_template_create": ("post", "/api/settings/sandbox-templates"),
    "settings_sandbox_template_delete": ("delete", "/api/settings/sandbox-templates/{tpl_id}"),
    "settings_sandbox_template_probe": ("post", "/api/settings/sandbox-templates/{tpl_id}/probe"),
    "settings_sandbox_template_toggle": ("put", "/api/settings/sandbox-templates/{tpl_id}/toggle"),
    "settings_sandbox_template_update": ("put", "/api/settings/sandbox-templates/{tpl_id}"),
    "settings_unbind_engine": ("delete", "/api/settings/sandbox-templates/{tpl_id}/bind-engine/{engine_type}"),
    "agents_clean": ("post", "/api/agents/{name}/{owner}/{repo}/clean"),
    "agents_detail": ("get", "/api/agents/{name}/{owner}/{repo}"),
    "agents_update": ("put", "/api/agents/{name}/{owner}/{repo}"),
    "auth_beta_eligibility": ("get", "/api/auth/beta-eligibility"),
    "authz_api_tokens": ("get", "/api/authz/api-tokens"),
    "authz_repos": ("get", "/api/authz/repos"),
    "authz_subject_upsert": ("post", "/api/authz/subjects/upsert"),
    "authz_api_key_grants": ("put", "/api/authz/api-keys/{token_id}/grants"),
    "authz_capabilities": ("get", "/api/authz/capabilities"),
    "authz_roles": ("get", "/api/authz/roles"),
    "authz_members": ("get", "/api/authz/members"),
    "authz_role_capabilities": ("get", "/api/authz/roles/{role_id}/capabilities"),
    "authz_role_capabilities_batch": ("get", "/api/authz/role-capabilities-batch"),
    "authz_key_bindings": ("get", "/api/authz/key-bindings"),
    "authz_role_upsert": ("put", "/api/authz/roles/{role_id}"),
    "authz_role_delete": ("delete", "/api/authz/roles/{role_id}"),
    "authz_simulate": ("post", "/api/authz/simulate"),
    "authz_simulate_role": ("post", "/api/authz/simulate-role"),
    "authz_simulate_key": ("post", "/api/authz/simulate-key"),
    "authz_my_roles": ("get", "/api/authz/my-roles"),
    "authz_my_bindings": ("get", "/api/authz/my-bindings"),
    "authz_bindings": ("get", "/api/authz/bindings"),
    "authz_bindings_create": ("post", "/api/authz/bindings"),
    "authz_org_default_get": ("get", "/api/authz/org-default"),
    "authz_org_default_put": ("put", "/api/authz/org-default"),
    "authz_effective": ("get", "/api/authz/effective"),
    "authz_decisions": ("get", "/api/authz/decisions"),
    "auth_beta_apply_verified_identities": ("get", "/api/auth/beta-apply/verified-identities"),
    "auth_logout": ("post", "/api/auth/logout"),
    "auth_profile": ("get", "/api/auth/profile"),
    "bind_provider_api_auth_bind__provider__get": ("get", "/api/auth/bind/{provider}"),
    "change_email_api_auth_change_email_post": ("post", "/api/auth/change-email"),
    "change_email_send_code_api_auth_change_email_send_code_post": ("post", "/api/auth/change-email/send-code"),
    "change_password_api_auth_change_password_post": ("post", "/api/auth/change-password"),
    "chat_config_get": ("get", "/api/chat/config"),
    "chat_config_update": ("put", "/api/chat/config"),
    "chat_conversations": ("get", "/api/chat/conversations"),
    "chat_conversations_create": ("post", "/api/chat/conversations"),
    "chat_conversations_delete": ("delete", "/api/chat/conversations/{conv_id}"),
    "chat_conversations_ensure_issue": ("post", "/api/chat/conversations/ensure-issue"),
    "chat_feedback": ("post", "/api/chat/feedback"),
    "chat_messages": ("get", "/api/chat/messages/{conv_id}"),
    "chat_recall_message": ("post", "/api/chat/messages/{msg_id}/recall"),
    "chat_send": ("post", "/api/chat/send"),
    "chat_send_async": ("post", "/api/chat/send/async"),
    "chat_send_stream": ("post", "/api/chat/send/stream"),
    "chat_submit": ("post", "/api/chat/submit"),
    "chat_task_status": ("get", "/api/chat/task/{task_id}/status"),
    "chat_task_stream": ("get", "/api/chat/task/{task_id}/stream"),
    "chat_task_cancel": ("post", "/api/chat/tasks/{task_id}/cancel"),
    "dashboard_ops_a2a_health": ("get", "/api/dashboard/ops/a2a-health"),
    "dashboard_ops_error_log_sources": ("get", "/api/dashboard/ops/error-logs/sources"),
    "dashboard_ops_error_logs": ("get", "/api/dashboard/ops/error-logs"),
    "dashboard_ops_engine_select_explain": ("get", "/api/dashboard/ops/engine-select-explain"),
    "dashboard_ops_overview": ("get", "/api/dashboard/ops/overview"),
    "dashboard_ops_probe_now": ("get", "/api/dashboard/ops/probe-now"),
    "dashboard_ops_timeline": ("get", "/api/dashboard/ops/timeline"),
    "dashboard_efficiency": ("get", "/api/dashboard/efficiency"),
    "dashboard_repo": ("get", "/api/dashboard/{owner}/{repo}"),
    "delete_account_api_auth_delete_account_post": ("post", "/api/auth/delete-account"),
    "delete_account_send_code_api_auth_delete_account_send_code_post": ("post", "/api/auth/delete-account/send-code"),
    "delete_account_via_oauth_api_auth_delete_account_oauth__provider__get": ("get", "/api/auth/delete-account/oauth/{provider}"),
    "devstage_config_get": ("get", "/api/devstage/config"),
    "devstage_config_update": ("put", "/api/devstage/config"),
    "devstage_environment_action": ("post", "/api/devstage/environments/{action}"),
    "devstage_environment_create": ("post", "/api/devstage/environments"),
    "devstage_environment_delete": ("delete", "/api/devstage/environments/{devstage_id}"),
    "devstage_environments": ("get", "/api/devstage/environments"),
    "devstage_specs": ("get", "/api/devstage/specs"),
    "devstage_templates": ("get", "/api/devstage/templates"),
    "events_a2a_redo": ("post", "/api/events/{seq}/a2a-redo"),
    "events_a2a_redo_scene": ("get", "/api/events/{seq}/a2a-redo/scene"),
    "events_chat_delete": ("delete", "/api/events/{seq}/chat"),
    "events_chat_send": ("post", "/api/events/{seq}/chat"),
    "events_chat_stream": ("post", "/api/events/{seq}/chat/stream"),
    "events_chat_submit": ("post", "/api/events/{seq}/chat/submit"),
    "events_chat_task_status": ("get", "/api/events/chat/task/{task_id}/status"),
    "events_chat_task_stream": ("get", "/api/events/chat/task/{task_id}/stream"),
    "events_detail": ("get", "/api/events/detail/{seq}"),
    "events_knowledge_delete": ("delete", "/api/events/{seq}/knowledge/{scope}"),
    "events_list": ("get", "/api/events/{owner}/{repo}"),
    "events_redispatch": ("post", "/api/events/{seq}/redispatch"),
    "events_terminate": ("post", "/api/events/{seq}/terminate"),
    "events_thread": ("get", "/api/events/{seq}/thread"),
    "feedback_context": ("get", "/api/feedback/context/{event_seq}"),
    "feedback_delete": ("delete", "/api/feedback/{fid}"),
    "feedback_mine": ("get", "/api/feedback/mine"),
    "feedback_submit": ("post", "/api/feedback"),
    "feedback_upload": ("post", "/api/feedback/upload"),
    "feishu_onboard_cancel": ("post", "/api/feishu/onboard/cancel"),
    "feishu_onboard_start": ("post", "/api/feishu/onboard/start"),
    "feishu_onboard_status": ("get", "/api/feishu/onboard/status"),
    "get_identities_api_auth_identities_get": ("get", "/api/auth/identities"),
    "gitrepo_branches": ("get", "/api/git-repo/{owner}/{repo}/branches"),
    "gitrepo_commits": ("get", "/api/git-repo/{owner}/{repo}/commits"),
    "gitrepo_compare": ("get", "/api/git-repo/{owner}/{repo}/compare"),
    "gitrepo_contents": ("get", "/api/git-repo/{owner}/{repo}/contents/{path}"),
    "gitrepo_contents_root": ("get", "/api/git-repo/{owner}/{repo}/contents"),
    "gitrepo_issues_close": ("post", "/api/git-repo/{owner}/{repo}/issues/{number}/close"),
    "gitrepo_issues_comments_create": ("post", "/api/git-repo/{owner}/{repo}/issues/{number}/comments"),
    "gitrepo_issues_comments_delete": ("delete", "/api/git-repo/{owner}/{repo}/issues/{number}/comments/{comment_id}"),
    "gitrepo_issues_comments_list": ("get", "/api/git-repo/{owner}/{repo}/issues/{number}/comments"),
    "gitrepo_issues_comments_update": ("patch", "/api/git-repo/{owner}/{repo}/issues/{number}/comments/{comment_id}"),
    "gitrepo_issues_create": ("post", "/api/git-repo/{owner}/{repo}/issues"),
    "gitrepo_issues_get": ("get", "/api/git-repo/{owner}/{repo}/issues/{number}"),
    "gitrepo_issues_list": ("get", "/api/git-repo/{owner}/{repo}/issues"),
    "gitrepo_issues_update": ("patch", "/api/git-repo/{owner}/{repo}/issues/{number}"),
    "gitrepo_labels_create": ("post", "/api/git-repo/{owner}/{repo}/labels"),
    "gitrepo_labels_list": ("get", "/api/git-repo/{owner}/{repo}/labels"),
    "gitrepo_milestones": ("get", "/api/git-repo/{owner}/{repo}/milestones"),
    "gitrepo_milestones_create": ("post", "/api/git-repo/{owner}/{repo}/milestones"),
    "gitrepo_milestones_update": ("patch", "/api/git-repo/{owner}/{repo}/milestones/{number}"),
    "gitrepo_pulls_comments_create": ("post", "/api/git-repo/{owner}/{repo}/pulls/{number}/comments"),
    "gitrepo_pulls_comments_delete": ("delete", "/api/git-repo/{owner}/{repo}/pulls/{number}/comments/{comment_id}"),
    "gitrepo_pulls_comments_list": ("get", "/api/git-repo/{owner}/{repo}/pulls/{number}/comments"),
    "gitrepo_pulls_comments_update": ("patch", "/api/git-repo/{owner}/{repo}/pulls/{number}/comments/{comment_id}"),
    "gitrepo_pulls_create": ("post", "/api/git-repo/{owner}/{repo}/pulls"),
    "gitrepo_pulls_files": ("get", "/api/git-repo/{owner}/{repo}/pulls/{number}/files"),
    "gitrepo_pulls_get": ("get", "/api/git-repo/{owner}/{repo}/pulls/{number}"),
    "gitrepo_pulls_materialize": ("post", "/api/git-repo/{owner}/{repo}/pulls/{number}/materialize"),
    "gitrepo_pulls_list": ("get", "/api/git-repo/{owner}/{repo}/pulls"),
    "gitrepo_pulls_merge": ("put", "/api/git-repo/{owner}/{repo}/pulls/{number}/merge"),
    "gitrepo_pulls_issues_unlink": ("delete", "/api/git-repo/{owner}/{repo}/pulls/{number}/issues/{issue_number}"),
    "gitrepo_pulls_refresh": ("post", "/api/git-repo/{owner}/{repo}/pulls/{number}/refresh"),
    "gitrepo_pulls_update": ("patch", "/api/git-repo/{owner}/{repo}/pulls/{number}"),
    "gitrepo_review_materials": ("post", "/api/git-repo/{owner}/{repo}/review-materials"),
    "gitrepo_repo": ("get", "/api/git-repo/{owner}/{repo}"),
    "gitrepo_tree": ("get", "/api/git-repo/{owner}/{repo}/tree"),
    "grape_auth_me": ("get", "/api/auth/me"),
    "grape_auth_transfer_context": ("get", "/api/auth/transfer-context"),
    "grape_auth_update_profile": ("put", "/api/auth/profile"),
    "grape_t_patrol_findings_dismiss": ("post", "/api/patrol/findings/{finding_id}/dismiss"),
    "grape_t_patrol_findings_list": ("get", "/api/patrol/findings"),
    "patrol_scan_run": ("post", "/api/patrol/scan"),
    "patrol_pipeline_advance_run": ("post", "/api/patrol/pipeline-advance"),
    "list_tasks_api_autopilot_tasks_get": ("get", "/api/autopilot/tasks"),
    "create_task_api_autopilot_tasks_post": ("post", "/api/autopilot/tasks"),
    "list_skill_candidates_api_autopilot_skill_candidates_get": ("get", "/api/autopilot/skill-candidates"),
    "get_task_api_autopilot_tasks__task_id__get": ("get", "/api/autopilot/tasks/{task_id}"),
    "update_task_api_autopilot_tasks__task_id__put": ("put", "/api/autopilot/tasks/{task_id}"),
    "delete_task_api_autopilot_tasks__task_id__delete": ("delete", "/api/autopilot/tasks/{task_id}"),
    "trigger_task_api_autopilot_tasks__task_id__trigger_post": ("post", "/api/autopilot/tasks/{task_id}/trigger"),
    "list_executions_api_autopilot_executions_get": ("get", "/api/autopilot/executions"),
    "get_findings_api_autopilot_executions__exec_id__findings_get": ("get", "/api/autopilot/executions/{exec_id}/findings"),
    "dispatch_finding_api_autopilot_executions__exec_id__dispatch_post": ("post", "/api/autopilot/executions/{exec_id}/dispatch"),
    "subscribe_task_api_autopilot_tasks__task_id__subscribe_post": ("post", "/api/autopilot/tasks/{task_id}/subscribe"),
    "unsubscribe_task_api_autopilot_tasks__task_id__subscribe_delete": ("delete", "/api/autopilot/tasks/{task_id}/subscribe"),
    "get_subscription_api_autopilot_tasks__task_id__subscription_get": ("get", "/api/autopilot/tasks/{task_id}/subscription"),
    "polish_instruction_api_autopilot_polish_post": ("post", "/api/autopilot/polish"),
    "issues_admin_confirm_done": ("post", "/api/issues/{issue_id}/admin-confirm-done"),
    "issues_awaiting-input": ("post", "/api/issues/{issue_id}/awaiting-input"),
    "issues_cancel": ("post", "/api/issues/{issue_id}/cancel"),
    "issues_clarifications": ("get", "/api/issues/{issue_id}/clarifications"),
    "issues_clarify": ("post", "/api/issues/{issue_id}/clarify"),
    "issues_confirm_done": ("post", "/api/issues/{issue_id}/confirm-done"),
    "issues_create": ("post", "/api/issues/{owner}/{repo}"),
    "issues_delete_attachment": ("delete", "/api/issues/{issue_id}/attachments/{filename}"),
    # Issue #7503：建单前临时附件与评论附件代理（此前 include_in_schema=False 长期缺席契约）
    "pre_upload_attachment": ("post", "/api/issues/attachments/pre-upload"),
    "pre_delete_attachment": ("delete", "/api/issues/attachments/pre-upload/{filename}"),
    "proxy_comment_attachment": ("get",
                                 "/api/issues/{owner}/{repo}/comment-attachments/proxy"),
    "issues_detail": ("get", "/api/issues/{owner}/{repo}/{number}"),
    "issues_events": ("get", "/api/issues/{owner}/{repo}/{number}/events"),
    "issues_handoff": ("post", "/api/issues/{issue_id}/handoff"),
    "issues_handoff_targets": ("get", "/api/issues/{issue_id}/handoff/targets"),
    "issues_list": ("get", "/api/issues/{owner}/{repo}"),
    "issues_loop_stats": ("get", "/api/issues/{owner}/{repo}/loop-stats"),
    "issues_list_attachments": ("get", "/api/issues/{issue_id}/attachments"),
    "issues_scene_options": ("get", "/api/issues/{owner}/{repo}/scene-options"),
    "issues_mine": ("get", "/api/issues/mine"),
    "issues_pending-review": ("post", "/api/issues/{issue_id}/pending-review"),
    "issues_pipeline": ("get", "/api/issues/{owner}/{repo}/{number}/pipeline"),
    "issues_pipeline_detail": ("get", "/api/issues/{issue_id}/pipeline"),
    "issues_production_release": ("post", "/api/issues/{issue_id}/production-release"),
    "issues_production_release_list": ("get", "/api/issues/{issue_id}/production-release"),
    "issues_pr_diagnosis": ("get", "/api/issues/{owner}/{repo}/pr/{pr_number}/diagnosis"),
    "issues_pr_disposition": ("post", "/api/issues/{owner}/{repo}/pr/{pr_number}/disposition"),
    "issues_recover_failed": ("post", "/api/issues/{issue_id}/recover-failed"),
    "issues_reopen": ("post", "/api/issues/{issue_id}/reopen"),
    "issues_resume": ("post", "/api/issues/{issue_id}/resume"),
    "issues_review-points": ("post", "/api/issues/{issue_id}/review-points"),
    "issues_review-pass": ("post", "/api/issues/{issue_id}/review-pass"),
    "issues_review-reject": ("post", "/api/issues/{issue_id}/review-reject"),
    "issues_workspace_rebuild": ("post", "/api/issues/{issue_id}/workspace/rebuild"),
    "issues_workspace_repush": ("post", "/api/issues/{issue_id}/workspace/repush"),
    "issues_workspace_reset": ("post", "/api/issues/{issue_id}/workspace/reset"),
    "issues_start": ("post", "/api/issues/{issue_id}/start"),
    "issues_status": ("put", "/api/issues/{issue_id}/status"),
    "issues_status_get": ("get", "/api/issues/{issue_id}/status"),
    "issues_upload_attachment": ("post", "/api/issues/{issue_id}/attachments"),
    "knowledge_add_refs_batch": ("post", "/api/knowledge/{knowledge_id}/refs/batch"),
    "knowledge_delete": ("delete", "/api/knowledge/{knowledge_id}"),
    "knowledge_detail": ("get", "/api/knowledge/{knowledge_id}"),
    "knowledge_entry_create": ("post", "/api/knowledge/entry"),
    "knowledge_list": ("get", "/api/knowledge"),
    "knowledge_ref_create": ("post", "/api/knowledge/{knowledge_id}/refs"),
    "knowledge_ref_delete": ("delete", "/api/knowledge/ref/{ref_id}"),
    "knowledge_ref_update": ("put", "/api/knowledge/ref/{ref_id}"),
    "knowledge_refs_list": ("get", "/api/knowledge/{knowledge_id}/refs"),
    "knowledge_stats": ("get", "/api/knowledge/stats"),
    "knowledge_update": ("put", "/api/knowledge/{knowledge_id}"),
    "obs_alert_rule_notify": ("post", "/api/obs/alerts/rules/{rule_id}/notify"),
    "obs_alert_rule_threshold": ("post", "/api/obs/alerts/rules/{rule_id}/threshold"),
    "obs_alert_rule_toggle": ("post", "/api/obs/alerts/rules/{rule_id}/toggle"),
    "obs_alert_silence": ("post", "/api/obs/alerts/{event_id}/silence"),
    "obs_sandbox_resource": ("get", "/api/obs/sandbox-resource"),
    "obs_sandbox_setup": ("get", "/api/obs/sandbox-setup"),
    "obs_alert_test_notify": ("post", "/api/obs/alerts/test-notify"),
    "obs_alerts": ("get", "/api/obs/alerts"),
    "obs_dashboards_create": ("post", "/api/obs/dashboards"),
    "obs_dashboards_delete": ("delete", "/api/obs/dashboards/{dashboard_id}"),
    "obs_dashboards_generate": ("post", "/api/obs/dashboards/generate"),
    "obs_dashboards_generate_job": ("get", "/api/obs/dashboards/generate/jobs/{job_id}"),
    "obs_dashboards_get": ("get", "/api/obs/dashboards/{dashboard_id}"),
    "obs_dashboards_list": ("get", "/api/obs/dashboards"),
    "obs_dashboards_update": ("put", "/api/obs/dashboards/{dashboard_id}"),
    "obs_metrics_catalog": ("get", "/api/obs/q/metrics/catalog"),
    "obs_task_events_sse": ("get", "/api/obs/tasks/{task_id}/events"),
    "obs_events": ("get", "/api/obs/events"),
    "obs_events_failed_result_gap": ("get", "/api/obs/events/failed-result-gap"),
    "obs_logs": ("get", "/api/obs/logs"),
    "obs_logs_sources": ("get", "/api/obs/logs/sources"),
    "obs_metrics_series": ("get", "/api/obs/metrics/series"),
    "obs_overview": ("get", "/api/obs/overview"),
    "obs_lock_hold": ("get", "/api/obs/lock-hold"),
    "obs_incident_issue_register": ("post", "/api/obs/incident-issue"),
    "obs_pr_family": ("get", "/api/obs/pr-family"),
    "obs_pr_family_recurrence": ("get", "/api/obs/pr-family/recurrence"),
    "obs_queue_triage": ("get", "/api/obs/queue-triage"),
    "obs_runtime_history": ("get", "/api/obs/runtimes/history"),
    "obs_slo_detail": ("get", "/api/obs/slo/{slo_id}"),
    "obs_slo_list": ("get", "/api/obs/slo"),
    "obs_tokens_engines": ("get", "/api/obs/tokens/engines"),
    "obs_tokens_issue_stages": ("get", "/api/obs/tokens/issues/{issue_id}/stages"),
    "obs_tokens_stages": ("get", "/api/obs/tokens/stages"),
    "obs_tokens_tasks": ("get", "/api/obs/tokens/tasks"),
    "obs_trace": ("get", "/api/obs/trace/{trace}"),
    "obs_trace_by_issue": ("get", "/api/obs/trace"),
    "obs_trace_stamp": ("post", "/api/obs/trace/stamp"),
    "orgs_audit": ("get", "/api/orgs/{org_id}/audit"),
    "orgs_create": ("post", "/api/orgs"),
    "orgs_delete": ("delete", "/api/orgs/{org_id}"),
    "orgs_detail": ("get", "/api/orgs/{org_id}"),
    "orgs_leave": ("post", "/api/orgs/{org_id}/leave"),
    "orgs_personal_owner_get": ("get", "/api/orgs/{org_id}/personal-owner"),
    "orgs_personal_owner_restore": ("post", "/api/orgs/{org_id}/personal-owner/restore"),
    "orgs_list": ("get", "/api/orgs"),
    "orgs_members_add": ("post", "/api/orgs/{org_id}/members"),
    "orgs_members_list": ("get", "/api/orgs/{org_id}/members"),
    "orgs_members_remove": ("delete", "/api/orgs/{org_id}/members/{user_id}"),
    "orgs_members_update": ("patch", "/api/orgs/{org_id}/members/{user_id}"),
    "orgs_repo_namespaces": ("get", "/api/orgs/repo-namespaces"),
    "org_repo_map_list": ("get", "/api/orgs/{org_id}/repo-map"),
    "org_repo_map_analyze_all": ("post", "/api/orgs/{org_id}/repo-map/analyze"),
    "org_repo_map_recall": ("get", "/api/orgs/{org_id}/repo-map/recall"),
    "org_repo_map_summary": ("get", "/api/orgs/{org_id}/repo-map/summary"),
    "org_repo_map_sync": ("post", "/api/orgs/{org_id}/repo-map/sync"),
    "org_repo_map_detail": ("get", "/api/orgs/{org_id}/repo-map/{repo_key}"),
    "org_repo_map_analyze_one": ("post", "/api/orgs/{org_id}/repo-map/{repo_key}/analyze"),
    "org_repo_analysis_targets": ("get", "/api/orgs/{org_id}/repo-analysis/targets"),
    "org_repo_analysis_context": ("get", "/api/orgs/{org_id}/repo-analysis/context/{repo_key}"),
    "org_repo_analysis_docs": ("get", "/api/orgs/{org_id}/repo-analysis/docs"),
    "org_repo_map_ai_result": ("post", "/api/orgs/{org_id}/repo-map/{repo_key}/ai-result"),
    "org_repo_analysis_run": ("post", "/api/orgs/{org_id}/repo-analysis/run"),
    "org_repo_analysis_status": ("get", "/api/orgs/{org_id}/repo-analysis/status"),
    "org_repo_analysis_automation_ensure": ("post", "/api/orgs/{org_id}/repo-analysis/automation/ensure"),
    "orgs_search_users": ("get", "/api/orgs/search/users"),
    "orgs_update": ("put", "/api/orgs/{org_id}"),
    "pipeline_handoff": ("post", "/api/pipeline/handoff"),
    "pipeline_get": ("get", "/api/pipeline/{owner}/{repo}"),
    "project_template_create": ("post", "/api/project-templates/create"),
    "project_template_preview": ("get", "/api/project-templates/{template_id}/preview"),
    "project_template_readme": ("get", "/api/project-templates/{template_id}/readme"),
    "project_templates_list": ("get", "/api/project-templates"),
    "repos_bot_token_get": ("get", "/api/repos/bot-token/{owner}/{repo_name}"),
    "repos_bot_token_set": ("put", "/api/repos/bot-token"),
    "repos_bot_token_bind": ("put", "/api/repos/{owner}/{repo_name}/bot-token"),
    "repos_check_name": ("get", "/api/repos/check-name"),
    "repos_create": ("post", "/api/repos/create"),
    "repos_deploy_url": ("get", "/api/repos/deploy-url/{owner}/{repo_name}"),
    "repos_deploy_url_set": ("put", "/api/repos/deploy-url"),
    "repos_host_failure": ("get", "/api/repos/{owner}/{repo}/host-failure"),
    "repos_favorite_add": ("put", "/api/repos/favorite"),
    "repos_favorite_remove": ("delete", "/api/repos/favorite"),
    "repos_git_credential": ("get", "/api/repos/{owner}/{repo}/git-credential"),
    "repos_host": ("post", "/api/repos/host"),
    # Issue #7692：历史 Issue 批量回填（手动重跑 / 结果查询）
    "repos_issue_backfill_start": ("post", "/api/repos/{owner}/{repo}/issue-backfill"),
    "repos_issue_backfill_get": ("get", "/api/repos/{owner}/{repo}/issue-backfill"),
    "repos_managed": ("get", "/api/repos/managed"),
    "repos_member": ("get", "/api/repos/member"),
    "repos_migrate": ("post", "/api/repos/migrate"),
    "repos_migrate_orgs": ("get", "/api/repos/migrate-orgs"),
    "repos_project_info": ("get", "/api/repos/{owner}/{repo}/project-info"),
    "repos_remove": ("post", "/api/repos/remove"),
    "repos_repair_host": ("post", "/api/repos/{owner}/{repo}/repair-host"),
    "repos_vcs_health_reset": ("post", "/api/repos/{owner}/{repo}/vcs-health/reset"),
    "repos_vcs_role_refresh": ("post", "/api/repos/{owner}/{repo}/vcs-role/refresh"),
    "repos_scene_recommend_config_get": ("get", "/api/repos/{owner}/{repo}/scene-recommend-config"),
    "repos_scene_recommend_config_set": ("put", "/api/repos/{owner}/{repo}/scene-recommend-config"),
    "repos_sync": ("post", "/api/repos/sync"),
    "repos_workspace": ("get", "/api/repos/{owner}/{repo}/workspace"),
    "runtime_alias_set": ("put", "/api/runtime/runtimes/{runtime_id}/alias"),
    "runtime_batch_recover": ("post", "/api/runtime/admin/batch-recover"),
    "runtime_broadcast_set": ("put", "/api/runtime/runtimes/{runtime_id}/broadcast"),
    "runtime_credential_tasks": ("get", "/api/runtime/credentials/{cid}/tasks"),
    "runtime_credential_worker_instances": ("get", "/api/runtime/credentials/{cid}/worker-instances"),
    "runtime_engine_onboarding": ("get", "/api/runtime/engine-onboarding"),
    "runtime_event_bus": ("get", "/api/runtime/admin/event-bus"),
    "runtime_machine_health": ("get", "/api/runtime/admin/machine-health"),
    "runtime_machine_health_detail": ("get", "/api/runtime/admin/machine-health/{runtime_id}"),
    "runtime_machine_health_recalc": ("post", "/api/runtime/admin/machine-health/{runtime_id}/recalc"),
    "runtime_max_concurrent_set": ("put", "/api/runtime/runtimes/{runtime_id}/max-concurrent"),
    "runtime_refresh_skills": ("post", "/api/runtime/runtimes/{runtime_id}/refresh-skills"),
    "runtime_role_tags": ("get", "/api/runtime/runtimes/{runtime_id}/role-tags"),
    "runtime_scene_tags_get": ("get", "/api/runtime/runtimes/{runtime_id}/scene-tags"),
    "runtime_scene_tags_list": ("get", "/api/runtime/scene-tags"),
    "runtime_scene_tags_set": ("put", "/api/runtime/runtimes/{runtime_id}/scene-tags"),
    "runtime_sessions_list": ("get", "/api/runtime/runtimes/{runtime_id}/sessions"),
    "runtime_tags_set": ("put", "/api/runtime/runtimes/{runtime_id}/tags"),
    "runtime_task_cancel": ("post", "/api/runtime/tasks/{task_id}/cancel"),
    "runtime_task_converge_event": ("post", "/api/runtime/tasks/{task_id}/converge-event"),
    "runtime_task_status": ("get", "/api/runtime/tasks/{task_id}/status"),
    "runtime_tasks_list": ("get", "/api/runtime/runtimes/{runtime_id}/tasks"),
    "scenes_advanced_options_get": ("get", "/api/scenes/{scene_id}/advanced-options"),
    "scenes_advanced_options_reveal": ("post", "/api/scenes/{scene_id}/advanced-options/reveal"),
    "scenes_advanced_options_set": ("put", "/api/scenes/{scene_id}/advanced-options"),
    "scenes_apply": ("post", "/api/scenes/apply/{owner}/{repo}"),
    "scenes_branch_create": ("post", "/api/scenes/branches/{owner}/{repo}"),
    "scenes_branches": ("get", "/api/scenes/branches/{owner}/{repo}"),
    "scenes_check_name": ("get", "/api/scenes/check-name"),
    "scenes_copy": ("post", "/api/scenes/{scene_id}/copy"),
    "scenes_create": ("post", "/api/scenes"),
    "scenes_delete": ("delete", "/api/scenes/{scene_id}"),
    "scenes_deploy_url_get": ("get", "/api/scenes/{scene_id}/deploy-url"),
    "scenes_deploy_url_set": ("put", "/api/scenes/{scene_id}/deploy-url"),
    "scenes_detail": ("get", "/api/scenes/{scene_id}"),
    "scenes_engine_status": ("get", "/api/scenes/{scene_id}/engine-status"),
    "scenes_list": ("get", "/api/scenes"),
    "scenes_market_applied": ("get", "/api/scenes/market/{market_id}/applied"),
    "scenes_market_apply": ("post", "/api/scenes/market/{market_id}/apply"),
    # personal Loop PR：复制到个人 Loop / 技能复制到个人仓 / 市场 AI 填充（分支自建端点，
    # 此前未登记导致本门禁在分支上即红）
    "scenes_copy_to_personal": ("post", "/api/scenes/{scene_id}/copy-to-personal"),
    "scenes_market_ai_fill": ("post", "/api/scenes/market/ai-fill"),
    "scenes_market_ai_fill_result": ("get", "/api/scenes/market/ai-fill/{job_id}"),
    "issues_trigger_pending_pipeline": ("post", "/api/issues/{issue_id}/pipeline/trigger"),
    "categories_tree": ("get", "/api/categories/tree"),
    "issues_terminal_disposition": ("post", "/api/issues/{issue_id}/terminal-disposition"),
    "scenes_tag_suggest": ("get", "/api/scenes/tag-suggest"),
    "scenes_market_categories": ("get", "/api/scenes/market/categories"),
    "scenes_market_comments_list": ("get", "/api/scenes/market/{market_id}/comments"),
    "scenes_market_comments_create": ("post", "/api/scenes/market/{market_id}/comments"),
    "scenes_market_create": ("post", "/api/scenes/market"),
    "scenes_market_delete": ("delete", "/api/scenes/market/{market_id}"),
    "scenes_market_detail": ("get", "/api/scenes/market/{market_id}"),
    "scenes_market_experience": ("post", "/api/scenes/market/{market_id}/experience"),
    "scenes_market_experience_check": ("get", "/api/scenes/market/{market_id}/experience-check"),
    "scenes_market_icon_upload": ("post", "/api/scenes/market/icon-upload"),
    "scenes_market_like_toggle": ("post", "/api/scenes/market/{market_id}/like"),
    "scenes_market_reaction": ("post", "/api/scenes/market/{market_id}/reaction"),
    "scenes_market_practices": ("get", "/api/scenes/market/{market_id}/practices"),
    "scenes_market_practice_create": ("post", "/api/scenes/market/{market_id}/practices"),
    "scenes_market_wish_create": ("post", "/api/scenes/market/wishes"),
    "scenes_market_list": ("get", "/api/scenes/market"),
    "scenes_market_update": ("put", "/api/scenes/market/{market_id}"),
    "scenes_skills_for_agent": ("get", "/api/scenes/skills/{agent_type}"),
    "scenes_update": ("put", "/api/scenes/{scene_id}"),
    "scenes_with_pipeline": ("get", "/api/scenes/with-pipeline"),
    "search_global": ("get", "/api/search"),
    "set_password_api_auth_set_password_post": ("post", "/api/auth/set-password"),
    "set_password_send_code_api_auth_set_password_send_code_post": ("post", "/api/auth/set-password/send-code"),
    "settings_agent_runtime_detail": ("get", "/api/settings/agent-runtimes/{rid}"),
    "settings_agent_runtime_health_reset": ("post", "/api/settings/agent-runtimes/{rid}/health-reset"),
    "settings_agent_runtime_readd": ("post", "/api/settings/agent-runtimes/{rid}/readd"),
    "settings_agent_runtimes": ("get", "/api/settings/agent-runtimes"),
    "settings_agent_runtimes_refresh": ("post", "/api/settings/agent-runtimes/refresh"),
    "settings_backend_agents": ("get", "/api/settings/backend-agents"),
    "settings_backend_agents_refresh": ("post", "/api/settings/backend-agents/refresh"),
    "settings_credentials_get": ("get", "/api/settings/credentials"),
    "settings_credentials_reveal": ("post", "/api/settings/credentials/reveal"),
    "settings_credentials_update": ("put", "/api/settings/credentials"),
    "settings_engine_tag_create": ("post", "/api/settings/agent-runtimes/{rid}/tags"),
    "settings_engine_tag_delete": ("delete", "/api/settings/agent-runtimes/{rid}/tags/{tag}"),
    "settings_engine_tag_update": ("put", "/api/settings/agent-runtimes/{rid}/tags/{tag}"),
    "settings_engine_tags": ("get", "/api/settings/agent-runtimes/{rid}/tags"),
    "settings_event_action_filters": ("get", "/api/settings/event-action-filters"),
    "settings_event_action_rule_create": ("post", "/api/settings/event-action-filters"),
    "settings_event_action_rule_delete": ("delete", "/api/settings/event-action-filters/{rule_id}"),
    "settings_event_action_rule_update": ("put", "/api/settings/event-action-filters/{rule_id}"),
    "settings_execution_mode_get": ("get", "/api/settings/execution-mode"),
    "settings_execution_mode_set": ("put", "/api/settings/execution-mode"),
    "settings_gitcode_repo_get": ("get", "/api/settings/gitcode-repo/{owner}/{repo}"),
    "settings_gitcode_repo_update": ("put", "/api/settings/gitcode-repo/{owner}/{repo}"),
    "settings_key_create": ("post", "/api/settings/api-keys"),
    "settings_key_delete": ("delete", "/api/settings/api-keys/{key_id}"),
    "settings_keys": ("get", "/api/settings/api-keys"),
    "settings_notifications_get": ("get", "/api/settings/notifications"),
    "settings_notifications_update": ("put", "/api/settings/notifications"),
    "settings_oauth_get": ("get", "/api/settings/oauth"),
    "settings_oauth_github_get": ("get", "/api/settings/oauth-github"),
    "settings_oauth_github_update": ("put", "/api/settings/oauth-github"),
    "settings_oauth_update": ("put", "/api/settings/oauth"),
    "settings_pipeline_mode_get": ("get", "/api/settings/pipeline-mode"),
    "settings_pipeline_mode_set": ("put", "/api/settings/pipeline-mode"),
    "settings_runtime_credential_create": ("post", "/api/settings/runtime-credentials"),
    "settings_runtime_credential_rename": ("put", "/api/settings/runtime-credentials/{cid}"),
    # Issue #6734：worker（凭据）维度总并发上限独立更新入口
    "settings_runtime_credential_max_concurrent": ("put", "/api/settings/runtime-credentials/{cid}/max-concurrent"),
    "settings_runtime_credential_repo_options": ("get", "/api/settings/runtime-credentials/repo-options"),
    "settings_runtime_credential_revoke": ("post", "/api/settings/runtime-credentials/{cid}/revoke"),
    "settings_runtime_credential_scope": ("put", "/api/settings/runtime-credentials/{cid}/scope"),
    "settings_runtime_credentials": ("get", "/api/settings/runtime-credentials"),
    "settings_runtime_devices": ("get", "/api/settings/runtime-devices"),
    "engines_meta": ("get", "/api/engines/meta"),
    "serve_chat_file": ("get", "/api/chat/file/{conv_id}/{filename}"),
    "skills_agent_stats": ("get", "/api/skills/agent-stats"),
    "skills_categories": ("get", "/api/skills/categories"),
    "skills_ai_fill": ("post", "/api/skills/by-id/{skill_id}/ai-fill"),
    "skills_convert": ("post", "/api/skills/convert"),
    "skills_convert_scope": ("post", "/api/skills/by-id/{skill_id}/convert"),
    "skills_copy_to_user": ("post", "/api/skills/by-id/{skill_id}/copy-to-user"),
    "skills_delete": ("delete", "/api/skills/by-id/{skill_id}"),
    "skills_detail": ("get", "/api/skills/by-id/{skill_id}"),
    "skills_download": ("get", "/api/skills/by-id/{skill_id}/download"),
    "skills_featured": ("get", "/api/skills/featured"),
    "skills_like_toggle": ("post", "/api/skills/{skill_id}/like"),
    "skills_list": ("get", "/api/skills"),
    "skills_patch_meta": ("patch", "/api/skills/{skill_id}"),
    "skills_files": ("get", "/api/skills/by-id/{skill_id}/files"),
    "skills_versions": ("get", "/api/skills/by-id/{skill_id}/versions"),
    "skills_related": ("get", "/api/skills/by-id/{skill_id}/related"),
    "skills_comments_list": ("get", "/api/skills/by-id/{skill_id}/comments"),
    "skills_comments_create": ("post", "/api/skills/by-id/{skill_id}/comments"),
    "skills_package_sub_get": ("get", "/api/skills/package-sub/{pkg_id}/{sub_name}"),
    "skills_search": ("get", "/api/skills/search"),
    "skills_stats": ("get", "/api/skills/stats"),
    "skills_tag_suggest": ("get", "/api/skills/tag-suggest"),
    "skills_sub_get": ("get", "/api/skills/{skill_id}/sub/{sub_name}"),
    "skills_sub_list": ("get", "/api/skills/{skill_id}/sub"),
    "skills_copy_to_repo": ("post", "/api/skills/by-id/{skill_id}/copy-to-repo"),
    "skills_update": ("post", "/api/skills/by-id/{skill_id}/update"),
    "skills_save_content": ("put", "/api/skills/by-id/{skill_id}/content"),
    "skills_upload": ("post", "/api/skills/upload"),
    "task_logs_info": ("get", "/api/task-logs/{task_id}/info"),
    "task_logs_messages": ("get", "/api/task-logs/{task_id}/messages"),
    "task_logs_stream": ("get", "/api/task-logs/{task_id}/stream"),
    "tasks_complete": ("post", "/api/tasks/complete"),
    "tasks_commit_binding_write": ("post", "/api/tasks/commit-binding"),
    "tasks_commit_binding_read": ("get", "/api/tasks/commit-binding"),
    "tasks_current": ("get", "/api/tasks/current"),
    "tasks_notify": ("post", "/api/tasks/notify"),
    "tasks_preflight": ("get", "/api/tasks/preflight"),
    "runs_status": ("get", "/api/runs/{run_id}"),
    "transfer_bind_api_auth_transfer_bind_post": ("post", "/api/auth/transfer-bind"),
    "unbind_provider_api_auth_bind__provider__delete": ("delete", "/api/auth/bind/{provider}"),
    "auth_beta_apply_verified_identities": ("get", "/api/auth/beta-apply/verified-identities"),
    "auth_platform_links": ("get", "/api/auth/platform-links"),
    "im_outbound_api_im_outbound_get": ("get", "/api/im/outbound"),
    "im_outbound_retry_api_im_outbound__out_track_id__retry_post": ("post", "/api/im/outbound/{out_track_id}/retry"),
    "org_context_create": ("post", "/api/orgs/{org_id}/context"),
    "org_context_delete": ("delete", "/api/orgs/{org_id}/context/{ctx_id}"),
    "org_context_deprecate": ("post", "/api/orgs/{org_id}/context/{ctx_id}/deprecate"),
    "org_context_get": ("get", "/api/orgs/{org_id}/context/{ctx_id}"),
    "org_context_list": ("get", "/api/orgs/{org_id}/context"),
    "org_context_publish": ("post", "/api/orgs/{org_id}/context/{ctx_id}/publish"),
    "org_context_update": ("put", "/api/orgs/{org_id}/context/{ctx_id}"),
    "org_dispatches_cancel": ("post", "/api/orgs/{org_id}/dispatches/{dispatch_id}/cancel"),
    "org_dispatches_context": ("get", "/api/orgs/{org_id}/dispatches/{dispatch_id}/context"),
    "org_dispatches_context_file": ("get", "/api/orgs/{org_id}/dispatches/{dispatch_id}/context/files"),
    "org_dispatches_create": ("post", "/api/orgs/{org_id}/dispatches"),
    "org_dispatches_detail": ("get", "/api/orgs/{org_id}/dispatches/{dispatch_id}"),
    "org_dispatches_list": ("get", "/api/orgs/{org_id}/dispatches"),
    "org_dispatches_target_retry": ("post", "/api/orgs/{org_id}/dispatches/{dispatch_id}/targets/{repo_key}/retry"),
    "org_dispatches_scene_catalog": ("get", "/api/orgs/{org_id}/dispatch/scene-catalog"),
    "org_knowledge_archive": ("post", "/api/orgs/{org_id}/knowledge/{knowledge_id}/archive"),
    "org_knowledge_create": ("post", "/api/orgs/{org_id}/knowledge"),
    "org_knowledge_delete": ("delete", "/api/orgs/{org_id}/knowledge/{knowledge_id}"),
    "org_knowledge_deprecate": ("post", "/api/orgs/{org_id}/knowledge/{knowledge_id}/deprecate"),
    "org_knowledge_get": ("get", "/api/orgs/{org_id}/knowledge/{knowledge_id}"),
    "org_knowledge_list": ("get", "/api/orgs/{org_id}/knowledge"),
    "org_knowledge_publish": ("post", "/api/orgs/{org_id}/knowledge/{knowledge_id}/publish"),
    "org_knowledge_update": ("put", "/api/orgs/{org_id}/knowledge/{knowledge_id}"),
    "org_repos_available": ("get", "/api/orgs/{org_id}/repos/available"),
    "org_repos_bind": ("post", "/api/orgs/{org_id}/repos"),
    "org_repos_bind_batch": ("post", "/api/orgs/{org_id}/repos/batch"),
    "org_repos_branch_update": ("put", "/api/orgs/{org_id}/repos/{repo_key}/branch"),
    "org_repos_list": ("get", "/api/orgs/{org_id}/repos"),
    "org_repos_transfer": ("post", "/api/orgs/{org_id}/repos/{repo_key}/transfer"),
    "org_repos_unbind": ("delete", "/api/orgs/{org_id}/repos/{repo_key}"),
    "orgs_provision_get": ("get", "/api/orgs/{org_id}/provision"),
    "orgs_provision_manual_bind": ("put", "/api/orgs/{org_id}/provision/repo"),
    "orgs_provision_retry": ("post", "/api/orgs/{org_id}/provision/retry"),
    "orgs_provision_upgrade": ("post", "/api/orgs/{org_id}/provision/upgrade"),
    "repos_issue_closed_autoclose_get": ("get", "/api/repos/{owner}/{repo}/issue-closed-autoclose"),
    "repos_issue_closed_autoclose_set": ("put", "/api/repos/{owner}/{repo}/issue-closed-autoclose"),
    "repos_sre_merge_exempt_get": ("get", "/api/repos/{owner}/{repo}/sre-merge-exempt"),
    "repos_sre_merge_exempt_set": ("put", "/api/repos/{owner}/{repo}/sre-merge-exempt"),
    "takeover_abort": ("post", "/api/takeover/sessions/{session_id}/abort"),
    "takeover_attach": ("post", "/api/takeover/sessions/{session_id}/attach"),
    "takeover_finish": ("post", "/api/takeover/sessions/{session_id}/finish"),
    "takeover_get": ("get", "/api/takeover/sessions/{session_id}"),
    "takeover_list": ("get", "/api/takeover/sessions"),
    "takeover_progress": ("post", "/api/takeover/sessions/{session_id}/progress"),
    "takeover_request_finish": ("post", "/api/takeover/sessions/{session_id}/request-finish"),
    "takeover_start": ("post", "/api/takeover/sessions"),
    "gitrepo_checks_list": ("get", "/api/git-repo/{owner}/{repo}/commits/{ref}/check-runs"),
    "gitrepo_statuses_list": ("get", "/api/git-repo/{owner}/{repo}/commits/{ref}/status"),
    "orgs_ov_credential_delete": ("delete", "/api/orgs/{org_id}/ov-credentials/{user_id}"),
    "orgs_ov_credential_put": ("put", "/api/orgs/{org_id}/ov-credentials/{user_id}"),
    "orgs_ov_credentials_list": ("get", "/api/orgs/{org_id}/ov-credentials"),
    "plugin_market_validate": ("post", "/api/plugin-market/validate"),
    "plugin_market_validate_package": ("post", "/api/plugin-market/validate-package"),
    "plugin_market_convert": ("post", "/api/plugin-market/convert"),
    "plugins_agent_installed": ("get", "/api/plugins/agent/installed"),
    "plugins_agent_report_missing": ("post", "/api/plugins/agent/report-missing"),
    "plugins_categories": ("get", "/api/plugins/categories"),
    "plugins_config_get": ("get", "/api/plugins/{name}/config"),
    "plugins_config_put": ("put", "/api/plugins/{name}/config"),
    "plugins_detail": ("get", "/api/plugins/by-id/{plugin_id}"),
    "plugins_download": ("get", "/api/plugins/by-id/{plugin_id}/download"),
    "plugins_like_toggle": ("post", "/api/plugins/{plugin_id}/like"),
    "plugins_list": ("get", "/api/plugins"),
    "plugins_market_delete": ("delete", "/api/plugins/by-id/{plugin_id}"),
    "plugins_rollback": ("post", "/api/plugins/by-id/{plugin_id}/rollback"),
    "plugins_runtime_agent_defaults": ("get", "/api/plugins/agent-defaults"),
    "plugins_runtime_bundled_skills": ("get", "/api/plugins/{name}/skills"),
    "plugins_runtime_detail": ("get", "/api/plugins/{name}"),
    "plugins_runtime_get_credentials": ("get", "/api/plugins/{name}/credentials"),
    "plugins_runtime_install": ("post", "/api/plugins/install"),
    "plugins_runtime_list": ("get", "/api/plugins/installed"),
    "plugins_runtime_save_credentials": ("post", "/api/plugins/{name}/credentials"),
    "plugins_runtime_uninstall": ("delete", "/api/plugins/{name}"),
    "plugins_search": ("get", "/api/plugins/search"),
    "plugins_upload": ("post", "/api/plugins/upload"),
    "plugins_validate_consistency": ("post", "/api/plugins/validate-consistency"),
    "plugins_versions": ("get", "/api/plugins/by-id/{plugin_id}/versions"),
    "gitrepo_issues_comments_get": ("get", "/api/git-repo/{owner}/{repo}/issues/{number}/comments/{comment_id}"),
    "repos_default_scene_set": ("put", "/api/repos/{owner}/{repo}/default-scene"),
    "repos_issue_closed_autoclose_get": ("get", "/api/repos/{owner}/{repo}/issue-closed-autoclose"),
    "repos_issue_closed_autoclose_set": ("put", "/api/repos/{owner}/{repo}/issue-closed-autoclose"),
    "scenes_node_skill_set": ("patch", "/api/scenes/{scene_id}/nodes/{node_id}/skill"),
    "scenes_plugins_for_agent": ("get", "/api/scenes/plugins/{agent_type}"),
    "scenes_node_plugins_set": ("patch", "/api/scenes/{scene_id}/nodes/{node_id}/plugins"),
    "track_collect": ("post", "/api/track/collect"),
    "track_device_token": ("post", "/api/track/device-token"),
    "track_voice": ("post", "/api/track/voice"),
    "version_gate_get": ("get", "/api/version-gate"),
    "devbox_credentials_status": ("get", "/api/devbox/credentials/status"),
    "devbox_credentials_install_status": ("get", "/api/devbox/credentials/install-status"),
    "devbox_credentials_auto_create": ("post", "/api/devbox/credentials"),
    "devbox_credentials_revalidate": ("post", "/api/devbox/credentials/revalidate"),
    "settings_runtime_credential_repo_bindings": ("put", "/api/settings/runtime-credentials/{cid}/repos"),
    "repos_sre_merge_exempt_get": ("get", "/api/repos/{owner}/{repo}/sre-merge-exempt"),
    "repos_sre_merge_exempt_set": ("put", "/api/repos/{owner}/{repo}/sre-merge-exempt"),
    "repos_host_user_bind": ("put", "/api/repos/{owner}/{repo_name}/host-user"),
    "auth_beta_apply_verified_identities": (
        "get", "/api/auth/beta-apply/verified-identities"),
    "repos_rehost_self": ("post", "/api/repos/{owner}/{repo_name}/rehost"),
    "repos_host_request": ("post", "/api/repos/{owner}/{repo_name}/host-request"),
    "repos_vcs_role": ("get", "/api/repos/{owner}/{repo}/vcs-role"),
    "orgs_transfer_owner": ("post", "/api/orgs/{org_id}/transfer-owner"),
    # dev 周更（weekly-mys / #8029 系列）新增的对外端点此前只进了 schema、未登记在本表，
    # 本 PR 并入 dev 时同步补登，避免「契约门禁」在并集树上红（与 #4659 功能无关的既有缺口）。
    "context_access_list": ("get", "/api/context/access"),
    "context_approval_approve": ("post", "/api/context/approvals/approve"),
    "context_approval_expire": ("post", "/api/context/approvals/expire"),
    "context_approval_reject": ("post", "/api/context/approvals/reject"),
    "context_approval_request": ("post", "/api/context/approvals/request"),
    "context_assemble": ("get", "/api/context/assemble"),
    "context_audit_list": ("get", "/api/context/audit"),
    "context_capabilities": ("get", "/api/context/capabilities"),
    "context_ceiling_set": ("post", "/api/context/ceiling"),
    "context_changes": ("get", "/api/context/changes"),
    "context_cite": ("get", "/api/context/cite"),
    "context_claim_state": ("post", "/api/context/claim-state"),
    "context_materialize": ("get", "/api/context/materialize"),
    "context_navigate": ("get", "/api/context/navigate"),
    "context_publish": ("post", "/api/context/publish"),
    "context_read": ("get", "/api/context/read"),
    "context_redact": ("post", "/api/context/redact"),
    "context_resolve": ("post", "/api/context/resolve"),
    "context_restore_redaction": ("post", "/api/context/restore-redaction"),
    "context_retire": ("post", "/api/context/retire"),
    "context_scopes": ("get", "/api/context/scopes"),
    "context_search": ("get", "/api/context/search"),
    "context_stage": ("post", "/api/context/stage"),
    "context_upload": ("post", "/api/context/upload"),
    "context_verify": ("get", "/api/context/verify"),
    "latency_report": ("post", "/api/latency/report"),
    "obs_alert_serial_pr_release": ("post", "/api/obs/alerts/serial-pr/release"),
    "chat_analyze_image": ("get", "/api/chat/analyze-image"),
    "chat_image_get": ("get", "/api/chat/image/{conv_id}/{filename}"),
    "obs_repo_pipeline": ("get", "/api/obs/repo-pipeline"),
}

NOT_IN_CONTRACT = [
    "/api/agents/types",
    "/api/auth/login",
    "/api/runtime/start",
    "/api/feedback/list",
    "/api/feedback/stats",
    "/api/feedback/{fid}/status",
    "/api/repos/{owner}/{repo_name}/webhook/rebuild",
    "/api/repos/{owner}/{repo_name}/webhook/secret",
]

def _schema():
    r = client.get("/openapi.json")
    assert r.status_code == 200
    return r.json()

def test_docs_endpoints_accessible():
    assert client.get("/docs").status_code == 200
    assert client.get("/redoc").status_code == 200
    assert client.get("/openapi.json").status_code == 200

def test_contract_version_and_security_schemes():
    from src.api.contract_versioning import CONTRACT_VERSION

    s = _schema()
    assert s["info"]["version"] == CONTRACT_VERSION
    schemes = s["components"]["securitySchemes"]
    assert set(schemes) == {"apiKey", "privateKey", "accessToken"}
    assert schemes["apiKey"]["scheme"] == "bearer"
    assert schemes["privateKey"]["in"] == "header"
    assert schemes["accessToken"]["in"] == "query"

def test_only_public_security_routes_in_contract():
    s = _schema()
    paths = set(s["paths"])
    assert {p for _, p in EXPECTED_PUBLIC.values()} <= paths
    for p in NOT_IN_CONTRACT:
        assert p not in paths, f"内部路由不应进契约: {p}"

def test_public_ops_have_operation_id_summary_security():
    s = _schema()
    op_ids = set()
    seen = set()
    for path, ops in s["paths"].items():
        for method, op in ops.items():
            assert op.get("operationId"), f"缺 operation_id: {path} {method}"
            assert op.get("summary"), f"缺 summary: {path} {method}"
            assert op.get("security"), f"缺 security: {path} {method}"
            assert {"apiKey": []} in op["security"]
            op_ids.add(op["operationId"])
            seen.add((method, path))
    assert op_ids == set(EXPECTED_PUBLIC)
    assert seen == set(EXPECTED_PUBLIC.values())

def test_public_ops_have_x_token_scope():
    s = _schema()
    for path, ops in s["paths"].items():
        for method, op in ops.items():
            scope = op.get("x-token-scope")
            assert scope in {"user_only", "user_or_admin", "session_only", "dual"},                 f"缺 x-token-scope: {method} {path} -> {scope!r}"

def test_x_token_scope_consistency():
    s = _schema()

    actual_session_only = {
        (m, p)
        for p, ops in s["paths"].items()
        for m, op in ops.items()
        if op.get("x-token-scope") == "session_only"
    }

    for path, ops in s["paths"].items():
        for method, op in ops.items():
            op_id = op["operationId"]
            is_session_rule = (
                op_id in openapi._SESSION_ONLY_OPERATIONS
                or path.startswith(openapi._SESSION_ONLY_PATH_PREFIXES)
            )
            if is_session_rule:
                assert (method, path) in actual_session_only,                     f"session 规则命中但未标 session_only: {op_id} {method} {path}"

    for method, path in actual_session_only:
        op_id = s["paths"][path][method]["operationId"]
        assert (op_id in openapi._SESSION_ONLY_OPERATIONS
                or path.startswith(openapi._SESSION_ONLY_PATH_PREFIXES)),             f"标了 session_only 但未命中规则: {op_id} {method} {path}"

    user_only_samples = {"/api/auth/logout": "post",
                         "/api/issues/{issue_id}/status": "put",
                         "/api/issues/{issue_id}/start": "post",
                         "/api/feedback/mine": "get", "/api/feedback/{fid}": "delete"}
    for path, method in user_only_samples.items():
        assert s["paths"][path][method]["x-token-scope"] == "user_only",             f"期望 user_only: {method} {path}"
    for path, method in (
        ("/api/settings/api-keys", "get"),
        ("/api/settings/api-keys", "post"),
        ("/api/settings/api-keys/{key_id}", "delete"),
    ):
        assert s["paths"][path][method]["x-token-scope"] == "user_only",             f"期望 user_only: {method} {path}"

    assert s["paths"]["/api/skills/{skill_id}"]["patch"]["x-token-scope"] == "user_or_admin"

    dual_samples = {"/api/issues/{owner}/{repo}": "get", "/api/a2a": "post",
                    "/api/skills": "get",
                    "/api/skills/search": "get", "/api/skills/stats": "get",
                    "/api/skills/agent-stats": "get",
                    "/api/skills/by-id/{skill_id}/download": "get",
                    "/api/scenes": "get", "/api/scenes/with-pipeline": "get",
                    "/api/scenes/market": "get",
                    "/api/dashboard/ops/overview": "get", "/api/issues/mine": "get",
                    "/api/issues/{owner}/{repo}": "post",
                    "/api/skills/upload": "post",
                    "/api/skills/by-id/{skill_id}/update": "post",
                    "/api/skills/by-id/{skill_id}": "get",
                    "/api/skills/{skill_id}/sub": "get",
                    "/api/issues/{issue_id}/status": "get",
                    "/api/feedback": "post",
                    "/api/knowledge/entry": "post"}
    for path, method in dual_samples.items():
        assert s["paths"][path][method]["x-token-scope"] == "dual",             f"期望 dual: {method} {path}"

    session_samples = {"/api/git-repo/{owner}/{repo}/branches": "get",
                       "/api/tasks/current": "get",
                       "/api/tasks/notify": "post",
                       "/api/issues/{issue_id}/awaiting-input": "post",
                       "/api/repos/{owner}/{repo}/git-credential": "get",
                       "/api/repos/{owner}/{repo}/workspace": "get"}
    for path, method in session_samples.items():
        assert (method, path) in actual_session_only,             f"期望 session_only: {method} {path}"

def test_knowledge_entry_scope_matches_committed_contract():
    rendered = _schema()["paths"]["/api/knowledge/entry"]["post"]["x-token-scope"]
    assert rendered == "dual", f"渲染值漂移: {rendered!r}"

    root = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
    copies = ("src/api/frontend/shell/openapi.json", "help/api/openapi.json")
    for rel in copies:
        path = os.path.join(root, rel)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            committed = json.load(f)["paths"]["/api/knowledge/entry"]["post"].get("x-token-scope")
        assert committed == rendered, (
            f"{rel} 的 x-token-scope={committed!r} 与代码渲染值 {rendered!r} 不一致"
            f"（跑 scripts/regenerate_openapi.py 重新生成）"
        )

def _user():
    import uuid
    u = grape_account_db.create_grape_account(f"openapi_{uuid.uuid4().hex[:6]}", email=None, password="pw")
    return u["id"], u["username"]

def test_three_channels_can_call_public_api():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute("DELETE FROM session_api_tokens WHERE id LIKE 'test_%' OR id LIKE 'sess_%' OR session_key LIKE 'test_%'")
        db.cursor().execute("DELETE FROM api_tokens WHERE user_id IN (SELECT id FROM grape_accounts WHERE username LIKE 'test_%' OR username LIKE 'tc_%')")
        db.commit()
    uid, _uname = _user()

    jwt = create_access_token(uid, _uname)
    api_key = auth_token.generate_api_token(uid, name="t")["token"]
    session_tk = auth_token.issue_session_token(
        session_key=f"conv-{uid}", repo_key="o/r", agent_type="chat", user_id=uid)

    assert client.get("/api/issues/mine",
                      headers={"Authorization": f"Bearer {jwt}"}).status_code == 200
    assert client.get("/api/issues/mine",
                      headers={"Authorization": f"Bearer {api_key}"}).status_code == 200
    assert client.get("/api/issues/mine",
                      headers={"PRIVATE-TOKEN": api_key}).status_code == 200
    assert client.get("/api/issues/mine?access_token=" + api_key).status_code == 200
    assert client.get("/api/issues/mine",
                      headers={"Authorization": f"Bearer {session_tk}"}).status_code == 200
    assert client.put("/api/issues/999999/status", json={"status": "processing"},
                      headers={"Authorization": f"Bearer {session_tk}"}).status_code == 403
    assert client.post("/api/issues/999999/start",
                       headers={"Authorization": f"Bearer {session_tk}"}).status_code == 403
    assert client.put("/api/issues/999999/status", json={"status": "processing"},
                      headers={"Authorization": f"Bearer {api_key}"}).status_code == 404
    assert client.get("/api/issues/999999/status",
                      headers={"Authorization": f"Bearer {session_tk}"}).status_code == 404
    assert client.get("/api/scenes",
                      headers={"Authorization": f"Bearer {api_key}"}).status_code == 200
    assert client.get("/api/scenes",
                      headers={"PRIVATE-TOKEN": api_key}).status_code == 200

def test_public_api_401_without_or_invalid_token():
    assert client.get("/api/issues/mine").status_code == 401
    assert client.get("/api/issues/mine",
                      headers={"Authorization": "Bearer <bad-token>"}).status_code == 401
    assert client.get("/api/scenes",
                      headers={"PRIVATE-TOKEN": "grape_bad"}).status_code == 401

from src.domains.mgmt.auth import grape_account_db

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "data", "test_sessions.db"))


def test_org_ops_have_english_summary_and_scope():
    schema = app.openapi()
    bad = []
    org_ops = 0
    for path, methods in schema.get("paths", {}).items():
        if not path.startswith("/api/orgs"):
            continue
        for method, op in methods.items():
            if not isinstance(op, dict):
                continue
            org_ops += 1
            summary = op.get("summary") or ""
            if not summary or any(ord(ch) > 127 for ch in summary):
                bad.append((method, path, summary))
            if op.get("x-token-scope") not in ("user_only", "user_or_admin", "session_only", "dual"):
                bad.append((method, path, op.get("x-token-scope")))
    assert org_ops >= 37
    assert not bad, bad[:10]


def test_custom_openapi_degrades_when_deprecation_registry_missing(tmp_path, monkeypatch):
    from src.domains.contracts import deprecation as dep

    monkeypatch.setattr(dep, "DEPRECATED_ENDPOINTS_PATH",
                        str(tmp_path / "missing_deprecated_endpoints.json"))
    cached = app.openapi_schema
    app.openapi_schema = None
    try:
        schema = openapi.custom_openapi(app, check_baseline=False)
    finally:
        app.openapi_schema = cached

    assert schema.get("paths"), "降级契约不应为空"
    assert schema.get("x-degraded") == "deprecation-registry-missing"


def test_custom_openapi_keeps_deprecated_markup_when_registry_present(tmp_path, monkeypatch):
    import json
    from src.domains.contracts import deprecation as dep

    registry = {
        "entries": [{
            "operation_id": "a2a_status",
            "method": "get",
            "path": "/api/a2a/status",
            "deprecated_since_release": 1,
            "deprecated_since_date": "2026-11-22",
            "replacement": "/api/a2a",
        }]
    }
    reg = tmp_path / "deprecated_endpoints.json"
    reg.write_text(json.dumps(registry), encoding="utf-8")
    monkeypatch.setattr(dep, "DEPRECATED_ENDPOINTS_PATH", str(reg))
    cached = app.openapi_schema
    app.openapi_schema = None
    try:
        schema = openapi.custom_openapi(app, check_baseline=False)
    finally:
        app.openapi_schema = cached

    op = schema["paths"]["/api/a2a/status"]["get"]
    assert op.get("deprecated") is True
    assert op.get("x-deprecated-since") == 1
    assert op.get("x-deprecated-replacement") == "/api/a2a"
    assert schema.get("x-degraded") is None


def _render_with_registry(monkeypatch, registry_path):
    from src.domains.contracts import deprecation as dep

    monkeypatch.setattr(dep, "DEPRECATED_ENDPOINTS_PATH", str(registry_path))
    cached = app.openapi_schema
    app.openapi_schema = None
    try:
        return openapi.custom_openapi(app, check_baseline=False)
    finally:
        app.openapi_schema = cached


def test_custom_openapi_fails_fast_when_deprecation_registry_drifted(tmp_path, monkeypatch):
    import json

    reg = tmp_path / "deprecated_endpoints.json"
    reg.write_text(json.dumps({"entries": [{
        "operation_id": "a2a_status",
        "method": "get",
        "path": "/api/definitely-not-where-it-renders",
        "deprecated_since_release": 1,
        "deprecated_since_date": "2026-11-22",
        "replacement": "/api/a2a",
    }]}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="drifted"):
        _render_with_registry(monkeypatch, reg)


def test_custom_openapi_fails_fast_when_deprecation_registry_corrupt(tmp_path, monkeypatch):
    reg = tmp_path / "deprecated_endpoints.json"
    reg.write_text("{ not valid json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="corrupt"):
        _render_with_registry(monkeypatch, reg)
