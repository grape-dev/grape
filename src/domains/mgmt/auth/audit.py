import hashlib
import json
import re

from src.kernel.config import log


from src.kernel.owner_db import db_pair

db, db_lock = db_pair("mgmt")





ADMIN_ACTION_EVENT_TYPES = frozenset({
    "admin_config_updated",
    "admin_job_redriven",
    "admin_job_redrive_failed",
    "admin_template_published",
    "admin_template_publish_failed",
    "admin_template_disabled",
    "admin_template_deleted",
    "admin_template_cleanup_missing",
    "admin_templates_scanned",
    "admin_scan_job_enqueued",
    "admin_scan_job_wait_failed",
    "admin_probe_job_enqueued",
    "admin_worker_renamed",
    "admin_worker_disabled",
    "admin_worker_enabled",
    "admin_worker_device_reset",
    "admin_worker_reissue_failed",
    "admin_worker_disable_failed",
    "admin_worker_enable_failed",
    "admin_worker_revoke_credential_delete_failed",
    "admin_worker_revoke_relay_reclaim_failed",
    "admin_provider_created",
    "admin_provider_updated",
    "admin_provider_deleted",
    "admin_provider_disabled_on_revoke",
    "admin_provider_observe_enqueued",
    "admin_sandbox_kill_enqueued",
    "admin_sandbox_kill_failed",
    "admin_system_llm_created",
    "admin_system_llm_updated",
    "admin_system_llm_enabled",
    "admin_system_llm_disabled",
    "admin_system_llm_deleted",
})
ADMIN_CONFIG_LEGACY_EVENT_TYPES = frozenset({"admin_config_saved"}) | ADMIN_ACTION_EVENT_TYPES

EVENT_TYPES = frozenset({
    # 个人 Loop / 技能复制（PR #4659）：三条业务事件若未登记会被 audit 层静默丢弃
    "scene_copied_to_personal",
    "skill_copied_to_personal",
    "skill_copied_to_repo",
    "skill_copied_to_user",
    "authz_grant",
    "authz_revoke",
    "authz_binding_migrated",
    "authz_bundle_created",
    "authz_legacy_api_key_backfill",
    "authz_subject_created",
    "authz_subject_status_changed",
    "authz_org_default_changed",
    "authz_repo_default_changed",
    "authz_bundle_updated",
    "authz_bundle_deleted",
    "authz_org_purged",
    "org_member_role_changed",
    "issue_status_failed_backfill",  
    "issue_user_id_backfill",     
    "register",                    
    "login_success",               
    "login_failed",                
    "password_reset",              
    "password_change",             
    "email_change",                
    "bind",                        
    "unbind",                      
    "transfer_bind",               
    "login_rename",                
    "nickname_sync",               
    "account_disabled",            
    "account_restored",            
    "account_locked",              
    "account_unlocked",            
    "account_deleted",             
    "account_anonymized",          
    "set_password",                
    "admin_user_created",          
    "admin_user_edited",           
    "admin_password_reset",        
    "admin_password_reset_reauth_failed",  
    "admin_whitelist_added",       
    "admin_whitelist_deleted",     
    "admin_whitelist_toggled",     
    "admin_login_failed",          
    "llm_broker_mode_change",      
    "admin_signup_whitelist_added",   
    "admin_signup_whitelist_deleted", 
    "admin_allow_signup_toggled",     
    "admin_password_changed",        
    "webhook_secret_rotation_auto",  
    "admin_config_saved",            
    "admin_provider_visibility_read_failed",  
    "admin_provider_bound_worker_read_failed",  
    "background_task_failed",        
    "task_llm_blocked",              
    
    "sandbox_credential_validated",  
    "sandbox_credential_validation_failed",  
    "pull_worker_upgrade_rejected",  
    "dev_verification_code_used",   
    "repo_cascade_cleanup",         
    "managed_repo_metadata_update",  
    "repo_bot_credential_invalidated",  
    "repo_default_scene_set",       
    "scene_node_skill_set",         
    "scene_wish_create",           
    "scene_practice_create",       
    "scene_reaction",              
    "a2a_force_handoff",            
    "repo_archive_observed",        
    "repos_issue_closed_autoclose_set",  
    "repos_sre_merge_exempt_set",  
    "scene_skill_scope_repair",   
    "skill_copied_to_repo",       
    "a2a_qa_verdict_force_bypass",  
    
    "table_copy_cleanup",           
    "feedback_voice_ttl_cleanup",
    "session_token_key_widen",      
    "dead_table_retirement",        
    
    
    
    "session_token_issue",
    "session_token_extend",
    "session_token_revoke",
    "session_token_leak",
    "session_token_rotate",
    "session_token_unknown",
    "issue_admin_confirmed",        # 仓库 admin 确认需求完成（Issue #393：人工终审留痕）
    "issue_reverted_to_pending_review",  # 需求属主撤销已完成需求回待审核（Issue #1408）
    "task_result_overwritten",        # 自报冲正 CAS 覆盖终态 result_text（Issue #3604 / PR !2663 QA C3：系统态写须留痕，detail 只放 task_id/旧值摘要）
    "task_token_renewed",             # 任务会话 token 轮换（MR !3138 R7 C3：tk_ 续签是凭据生命周期写操作，必须可审计；detail 只放 task_id/agent_type/expires_at，不落 token 值）
    "task_commit_binding_set",        # 任务提交绑定写入/覆盖（Issue #6158：任务↔工作区↔提交三元组写操作须留痕；detail 只放 task_id/repo_key/task_sha，不落凭据）
    "task_commit_binding_conflict",   # 任务提交绑定 CAS 冲突被拒（Issue #6158：并发丢失更新拦截须可归因；detail 只放 task_id/expected_old_sha/current_task_sha/reason）
    # Issue #4809 C3：云沙箱对账 sweeper 的系统自动写操作，与人工终态操作同口径留痕。
    # detail 只放 task_id / sandbox 行 id / sandbox_id / reason / from-to 状态。
    "task_state_desync_converged",    # 沙箱已异常终态而任务仍 dispatched/running → 系统收敛任务 failed
    "sandbox_orphan_reclaimed",       # 台账 live 但任务终态/缺失且停止续租 → 杀箱并置 killed 归还槽位
    "sandbox_slot_leaked",            # 回收后杀箱失败，槽位仍泄漏（行置 kill_failed，下轮重试）
    "credential_reveal",            # 凭据明文按需取回（Issue #474 方案A：二次确认后当次返回，detail 含 provider/field，不落明文）
    "runtime_credential_issued",     # worker 凭据发放留痕
    "runtime_credential_repos_updated",  # 凭据绑定仓库集合全量替换（Issue #5237 C3：直接改变授权/派发边界，必须可归因；detail 只记 cred_id/旧新集合/operator，不落密钥）
    "runtime_credential_scope_changed",  # 凭据 scope 切换（Issue #5237 C3：切 scope 全量重写绑定集合，同样改变授权/派发边界；detail 只记 cred_id/scope/旧新集合/operator，不落密钥）
    "install_host_updated",          # 安装机池容量/启停改动留痕（QA C3 2026-12-08 r14：管理面人为改 max_instances/enabled 会直接改变派单面，普通 log 无 append-only 链；detail 只记 operator/hid/旧→新值串，不含凭据材料）
    "llm_credential_toggle",         # 用户级 LLM 凭据启停留痕（QA M2 整改 2026-12-05：新增 toggle 写操作此前仅 log.info，无审计链；detail 只记 cred_id/enabled，不落密钥）（Issue #4422 global 收口 · QA C3：管理台发放全平台可用的 global 凭据属最高特权路径，必须可归因取证；detail 只记 cred_id/name/scope/operator，不落 token 明文/哈希）
    "repo_llm_credential_deleted",  # 仓库共享 LLM 凭据删除留痕（实删与幂等命中两分支均须可归因；detail 只记 cred_id/repo_key/deleted，不落密钥）
    "runtime_credential_revoked",    # 凭据吊销留痕（Issue #4422 管理台吊销 global：删除式吊销不可逆且级联清理引擎行，管理动作必须可归因；detail 只记 cred_id/scope/proxy_owner）（Issue #4422 global 收口 · QA C3：管理台发放全平台可用的 global 凭据属最高特权路径，必须可归因取证；detail 只记 cred_id/name/scope/operator，不落 token 明文/哈希）
    "credential_decrypt_failed",    # 渠道表凭据密文解密失败（Issue #3054 P1-3：密钥事故显式化，detail 只记 provider/field/column/kid/error，不落密文与明文）
    "scene_secret_reveal",          # 场景自定义变量密钥明文按需取回（Issue #885：二次确认后当次返回，detail 含 scene_id/repo_key/name，不落明文）
    "scene_pin",                    # 场景置顶/取消置顶（Issue #1735：仓库共享状态变更留痕，detail 含 scene_id/repo_key/pinned）
    "scene_linked_repos_set",       # 场景关联仓库集合变更（MR !3108 架构复审 C-2：create/update/advanced-options 三条写入路径统一留痕，detail 含 scene_id/repo_key/action/linked 数量与键摘要）
    "scene_skill_user_binding",     # 场景节点显式绑定 user 档技能（QA C3/#4041：全仓共享场景写入个人技能留痕，detail 含 scene_id/repo_key/node_tag/skill/skill_id/owner/operator，不落明文口令）
    "webhook.rebuild",              # 托管/修复路径删旧重建 hook 或重建失败（Issue #5374 C3：detail 记 repo_key/provider/hook_id/action/reason，不落密钥值）
    "webhook.stale_clear",          # 路径 A 残留验签密钥清理（同 detail 形状，action=secret_cleared/secret_clear_failed）
    "im_installation_change",       # IM 渠道安装变更（凭证保存/解绑/引擎启停/卡片配置；detail 只记动作与标识，不含 secret）
    "org_repo_bind",                # 组织关联托管仓库
    "org_repo_bind_reclaim",        # 组织升级回收归属残留（清归属/失效 hook；detail 含前归属方）
    "knowledge_entry_create",        # 任务会话登记知识条目（Issue #5974 C3：tk_ 凭据新增非查询写通道必须可审计）
    "knowledge_entry_delete",        # 托管者撤销 agent 知识条目（Issue #5974 C3：撤销连带删 OBS/工作区文件，必须可追溯）
    "org_repo_branch_set",          # 组织关联仓库分析分支变更（含首次关联/重绑/独立切换端点）
    "org_repo_map_analyze",         # 组织仓库地图：单仓分析
    "org_repo_map_analyze_all",     # 组织仓库地图：全量分析
    "org_repo_map_sync",            # 组织仓库地图：显式同步汇总文档到 grape-org
    "org_repo_ai_result",           # 组织仓库 AI 分析结果回写（worker / 手动）
    "org_repo_analysis_run",        # 组织 AI 分析手动触发（单仓/全量）
    "org_repo_analysis_automation_ensure",  # 组织 AI 分析每日自动任务开启
    "org_repo_unbind",              # 组织解绑普通关联仓库
    "org_repo_transfer",            # 组织间迁移普通关联仓库
    "org_provision_manual_bind",    # 组织手动绑定已有仓库为组织仓库（Issue #2258 兜底）
    "org_provision_started",        # 组织供给开始（建仓/建场景/绑定）
    "org_provision_completed",      # 组织供给完成
    "org_provision_failed",         # 组织供给失败（含租约丢失）
    "org_provision_upgrade",        # 存量组织一键升级（legacy→full，QA #3007 C3）
    "org_content_sync_failed",      # ready 后异步组织内容/地图同步最终失败（QA #3101 C3）
    "issue_pipeline_advanced",      # 流水线确定性推进（manual/patrol；detail 含任务/from/to/seq，不落正文）
    "issue_pipeline_triggered_from_created",  # 挂单首次触发入链（Issue #3621 / #3913 C3：created→vod 留痕；detail 含 repo_key/issue_id/issue_number/from_stage/to_stage/actor/seq）
    "branch_guard_degraded_push",   # pre-push 分支守卫依赖故障受控降级放行（Issue #4963；detail 含 repo_key/head_branch/port/reason_code/fault_class/safety_precondition，不含凭据）
    # Issue #2112：组织需求跨仓下派（6 类事件，未登记会走 Unknown 分支丢弃）
    "dispatch_created",             # 下派批次创建
    "target_created",               # 单目标子 Issue 创建成功
    "dispatch_completed",           # 下派全部目标成功收敛
    "dispatch_partial_failed",      # 下派存在失败目标（含全部失败）
    "dispatch_cancelled",           # 下派被取消
    "target_retried",               # 单目标重试（复用既有子 Issue）
    "target_transition",            # 单目标证据驱动状态迁移（收口/重开；detail 含 from/to/outcome/failure_class/evidence 摘要）
    "dispatch_needs_review",        # 下派批次等待人工复核
    # 插件市场写操作（QA #1847 C3：未登记会被静默丢弃，等于没有审计）
    "plugin_upload",                # 插件上传（detail: plugin/version/scope）
    "plugin_delete",                # 插件市场条目软删（detail: plugin/version/plugin_id）
    "plugin_certify",               # 官方认证位标记/撤销（detail: plugin_id/certified）
    "plugin_rollback",              # 生效版本回滚（detail: plugin/plugin_id/target_version）
    "plugin_like",                  # 点赞开关（detail: plugin_id/liked）
    "plugin_install",               # 运行时安装（detail: plugin）
    "plugin_uninstall",             # 运行时卸载（detail: plugin）
    "plugin_credentials_saved",     # 插件凭据保存（detail 只记 key 名，不落值）
    "plugin_config_saved",          # 插件参数默认值保存（detail 只记 key 名）
    # Issue #2150：组织上下文与组织知识库（未登记会被静默丢弃）
    "org_context_create",           # 组织上下文创建（draft）
    "org_context_update",           # 组织上下文更新
    "org_context_publish",          # 组织上下文发布（自动降级旧 active）
    "org_context_deprecate",        # 组织上下文废弃
    "org_context_delete",           # 组织上下文删除
    "org_knowledge_create",         # 组织知识创建（draft）
    "org_knowledge_update",         # 组织知识更新
    "org_knowledge_publish",        # 组织知识发布（自动降级旧 active）
    "org_knowledge_deprecate",      # 组织知识废弃
    "org_knowledge_archive",        # 组织知识归档（终态，Issue #2150 契约 archived）
    "org_knowledge_delete",         # 组织知识删除
    "cross_write_apply",            # 跨域补偿写应用（/internal/xwrite/apply：action/幂等键/调用方/结果摘要，detail 不落 payload 原文）
    "sandbox_whitelist_created",    # admin 新增沙箱五维白名单规则（PR #1507 F7：detail 只记标识，不记凭据）
    "sandbox_whitelist_updated",    # admin 更新沙箱白名单规则（detail 含 rule_id/backend/domain）
    "sandbox_whitelist_deleted",    # admin 删除沙箱白名单规则（detail 含 rule_id/backend）
    "sandbox_path_created",         # admin 新增沙箱文件系统路径（detail 含 backend/path/access）
    "sandbox_path_updated",         # admin 更新沙箱文件系统路径
    "sandbox_path_deleted",         # admin 删除沙箱文件系统路径
    "sandbox_config_updated",       # admin 更新沙箱配置（detail 含 config_id/mode/degrade_policy）
    "event_self_loop_cleared",      # owner/维护者受控清除自循环拦截标记并重派（Issue #4965：detail 含 actor/repo_key/event_seq/reason/清除计数，不含 secret）
    "issue_terminal_disposition",   # 终态载体单人工处置（Issue #2816：new_carrier/reassign/close，detail 含 repo_key/issue_id/action/结果，不含 secret）
    "issue_review_decided",         # 审核决策留痕（Issue #4359：tko_ review_decide，detail 含 repo_key/issue_id/issue_number/decision/target/result/changed/auth_type/task_id，不含 secret）
    "issue_attachment_pre_uploaded",  # Issue #7503：建单前临时附件写入 pending（detail 含 repo_key/safe_name/original_name/size，不含文件内容）
    "issue_attachment_pre_deleted",   # Issue #7503：删除 pending 临时附件（detail 含 repo_key/filename，不含文件内容）
    "issue_reopen_approval",        # Issue reopen 人工审批链（Issue #6633：request/approve/deny/execute，detail 含 approver/executor=platform/repo_key/issue_number/request_id/ts，不含用户令牌）
    "git_proxy_access",             # Git smart-HTTP 代理访问（P0-1：detail 含 repo_key/session_key/task_id/method/path/status，不含 token/PAT）
    "git_repo_write",               # Git 仓库写动作（P0-2 审计：detail 含 repo_key/session_key/method/path/result，不含 secret）
    "git_repo_bot_credential_used",   # 平台任务回落平台 bot PAT（api/git_repo_api.py::_audit_bot_credential；detail 含 repo_key/provider/session_key/task_id/agent_type/credential_source，不含 token）
    "takeover_aborted",             # 接管会话被外部取消/abort（S-3/S-4：detail 含 repo_key/session_id/task_id/reason/actor，不含 secret）
    "takeover_started",             # 接管会话创建（S-3：detail 含 repo_key/session_id/task_id/issue_id/agent_type/host，不含 secret）
    "skill_comment_posted",          # 技能详情页发表评论（Issue #3168 D11：detail 含 skill_id/comment_id/字数，不落评论原文）
    "scene_comment_posted",          # 场景概览发表评论（Issue #6780：detail 含 scene_id/comment_id/字数，不落评论原文）
    "pr_failure_disposition_registered",  # PR 失败处置登记（Issue #6789 C3：detail 含 repo/pr/seq/action/reason 摘要，不落 evidence 全文）
    "skill_meta_patched",            # 技能元信息免传包更新（Issue #3202：detail 含 skill_id/更新字段名列表，不记值）
    "skill_version_created",         # 技能版本行写入（Issue #3168：detail 含 skill_id/version，上传/更新/重传共用）
    "engine_tag_change",            # 引擎角色标签写入（Issue #3396 F2：add/update/delete/set，detail 含 runtime_id/tag(s)/enabled/priority，不含凭据）
    "engine_broadcast_change",      # 引擎级广播开关写入（Issue #5326：detail 含 runtime_id/action/broadcast_enabled/operator/source，不含凭据）
    # C3 收口（2026-11-24 架构闸）：以下事件此前在调用点已埋 log_audit，但未登记进白名单，
    # 一律被「Unknown audit event type」丢弃 = 写了等于没写。逐条按调用点用途登记。
    "repos_connection_bind",        # 平台 PAT 绑定（repos.py::put_connection，写 user_repos/path A）
    "repos_connection_clear",       # 平台 PAT 解绑（repos.py::delete_connection）
    "repos_unmanage",               # 解除托管 + 仓库级凭据清理（Issue #5464 审计补齐）
    "repos_bot_token_bind",         # 仓库级 bot token 显式绑定（Issue #3427：PUT /{owner}/{repo}/bot-token）
    "repo_agent_identity_resolved",
    "repo_agent_identity_fallback",
    "repo_comment_owner_fallback",
    "bot_permission_required",
    "path_b_blocked",
    "repo_workflows_capability_set",  # 能力落键（Issue #4301：/repos/bot-token 与 /settings/gitcode-repo 两入口）
    "admin_repo_platform_bot_bind",   # 平台级 bot 置位/轮换（Issue #4301 审计补齐；仓库级已有 repos_bot_token_bind）
    "repos_vcs_health_reset",       # 运维清除仓库级 VCS 熔断台账（repos.py::reset_repo_vcs_health，detail 只含状态与计数，不含 token）
    "repos_favorite_add",           # 项目关注（Issue #4962：repos.py::add_repo_favorite，detail 含 repo_key/is_favorite，不含凭据；幂等重复关注也算一次写调用）
    "repos_favorite_remove",        # 取消项目关注（Issue #4962：repos.py::remove_repo_favorite，detail 含 repo_key/is_favorite）
    "admin_auth_channels_saved",    # admin 保存登录渠道（admin/routes.py）
    "admin_obs_alert_policy_updated",  # admin 更新可观测告警策略（admin/routes.py）
    "admin_obs_logs_backfilled",  # admin 回填 obs_log 断流窗口（admin/routes.py）
    "admin_vcs_platforms_saved",    # admin 保存 VCS 平台卡（admin/platform_cards/service.py）
    "email_change_no_secondary_factor",  # 无次要因子改邮箱（auth/email_change.py）
    "beta_apply_email_sync",            # 内测申请邮箱同步到账号安全（Issue #4481；detail 含 action/provider/脱敏邮箱，不落明文 PII）
    "beta_apply_verify_issued",         # 核验凭据签发（Issue #6300；detail 含 provider/脱敏 login，不落凭据本体）
    "beta_apply_verify_accepted",       # 提交端凭据验签通过（Issue #6300；detail 含 provider/脱敏 login）
    "beta_apply_verify_rejected",        # 提交端凭据验签拒绝（Issue #6300；detail 含 reason/provider/脱敏 login）
    "issue_reopened_from_completed",     # 已完成需求被重新打开（runtime/routes/issues.py）
    "issue_reactivated",                 # 中转/失败态回迁可处理态（Issue #6905：awaiting_input/pending_review/failed → processing，detail 含 from/to）
    "issue_comment_attachment_transfer",  # 评论附件转存结果留痕（Issue #5316 / 架构闸 C3：detail 含 repo_key/issue_number/ok/failed 列表（comment_id/file_key/filename/reason），不含 token/下载内容）
    "placeholder_merge",            # 占位账号合并（grape_auth.py）
    "rebind",                       # 第三方重新绑定（grape_auth.py）
    "repo_migrate",                 # 仓库账本迁移（kernel/repo_migrate.py）
    "scene_copy",                   # 场景复制（mgmt/routes/scenes.py）
    "runtime_credential_force_revoke",  # 强制吊销沙箱凭据（Issue #4453 S-C7/C3：confirm=true 带活跃箱吊销，detail 只含凭据 id 与活跃数）
    "folded_issue_finalize",         # 折叠 Issue 终结留痕（Issue #2075 / 架构闸 C3：承载 PR 合入后终结被折叠 Issue；detail 含 repo_key/issue_number/carrier_pr/source/status，不含凭据）
    "authz_vcs_role_refresh",
    "autopilot_task_create",
    "autopilot_task_update",
    "autopilot_task_delete",
    "autopilot_task_trigger",
    "autopilot_task_subscribe",
    "autopilot_task_unsubscribe",

    "sandbox_ledger_purged",
    "engine_health_recalc",
    "devbox_credential_reissued",
    "repos_webhook_backfill",
    "notify_pref_repo_delete",
    "runtime_credentials_merged",
    "issue_reactivated",
    "obs_incident_issue_register",
    "repos_local_demo_ensure",
    "devbox_reissue_rate_limited",
    "chat_task_cancelled",
    "branch_guard_fail_open",
    "branch_guard_anchor_change",
    "runtime_credential_renamed",
    "devbox_credential_reissue_failed",
    "repos_host_takeover",
    "repos_rehost_self",
    "repos_host_user_bind",
    "repo_host_requested",
    "notify_pref_repo_update",
    "repos_scene_recommend_config_set",
    "runtime_credential_max_concurrent_set",
    "issue_created",
    "notify_pref_update",
    # — feature branch additions (semantic union rebase) —
    "pr_base_work_branch_rejected",  # Issue #7714: coding PR base != work_branch rejected
    "upstream_repo_unavailable",    # upstream repo unavailable observed (Issue #7713)
    "issue_intake_merged",          # duplicate intake merge audit (C3)
    "issue_intake_autoclosed",      # process issue auto-close on PR terminal state (C3)
    "issue_intake_process_attached",  # process followup parent-chain attach (C3)
}) | ADMIN_ACTION_EVENT_TYPES

def _now_str() -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _get_last_hash() -> str:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT curr_hash FROM audit_logs ORDER BY seq DESC LIMIT 1"
            )
            row = c.fetchone()
        return row[0] if row else ""
    except Exception:
        return ""


def _next_seq() -> int:
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT MAX(seq) FROM audit_logs")
            row = c.fetchone()
            return (row[0] + 1) if row and row[0] else 1
    except Exception:
        return 1


def log_audit(
    event_type: str,
    user_id: "str | int" = 0,   
    operator_id: "str | int" = 0,
    ip: str = "",
    detail: "dict | None" = None,
    operator_type: str = "",
) -> None:
    from src.api.audit_boot import audit_enabled
    if audit_enabled():
        from src.domains.mgmt.audit.bridge import legacy_log_audit

        return legacy_log_audit(event_type, user_id, operator_id, ip, detail,
                                operator_type=operator_type)

    if event_type not in EVENT_TYPES:
        log.warning(f"Unknown audit event type: {event_type}")
        return

    from src.domains.mgmt.audit.serial import (
        AUDIT_WRITE_RETRIES,
        acquire_audit_serial,
        audit_dialect,
        release_audit_serial,
        sleep_audit_retry,
    )
    _dialect = audit_dialect(db)
    _locked = False
    for attempt in range(AUDIT_WRITE_RETRIES):
        try:
            with db_lock:
                try:
                    c = db.cursor()
                    _dialect = acquire_audit_serial(db, _dialect)
                    _locked = True
                    c.execute("SELECT seq, curr_hash FROM audit_logs ORDER BY seq DESC LIMIT 1")
                    row = c.fetchone()
                    seq = int(row[0]) + 1 if row and row[0] is not None else 1
                    prev_hash = str(row[1] or "") if row else ""
                    created_at = _now_str()
                    content = json.dumps({
                        "seq": seq,
                        "event_type": event_type,
                        "user_id": user_id,
                        "operator_id": operator_id,
                        "ip": ip,
                        "detail": detail or {},
                        "prev_hash": prev_hash,
                        "created_at": created_at,
                    }, sort_keys=True, ensure_ascii=False)
                    curr_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
                    c.execute(
                        "INSERT INTO audit_logs "
                        "(seq, event_type, user_id, operator_id, ip, detail, "
                        "prev_hash, curr_hash, created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (seq, event_type, user_id, operator_id, ip,
                         json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
                         prev_hash, curr_hash, created_at),
                    )
                    db.commit()
                    if _locked:
                        release_audit_serial(db, _dialect)
                        _locked = False
                    return
                except Exception:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    if _locked:
                        try:
                            release_audit_serial(db, _dialect)
                        except Exception:
                            pass
                        _locked = False
                    raise
        except Exception as e:
            if attempt < AUDIT_WRITE_RETRIES - 1:
                sleep_audit_retry(attempt)
                continue
            log.warning(f"Audit log failed: {e}")
            return


def count_recent_events(event_type: str, since_seconds: float | None = None,
                        repo_key: str = "") -> int:
    try:
        import time
        with db_lock:
            c = db.cursor()
            if since_seconds:
                cutoff = time.strftime(
                    "%Y-%m-%d %H:%M:%S",
                    time.localtime(time.time() - float(since_seconds)))
                c.execute(
                    "SELECT detail FROM audit_logs WHERE event_type=? AND created_at>=?",
                    (event_type, cutoff))
            else:
                c.execute(
                    "SELECT detail FROM audit_logs WHERE event_type=?",
                    (event_type,))
            rows = c.fetchall()
        total = 0
        for (raw,) in rows:
            try:
                detail = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                detail = {}
            if repo_key and str((detail or {}).get("repo_key") or "") != str(repo_key):
                continue
            total += 1
        return total
    except Exception as e:
        log.warning(f"count_recent_events failed: {e}")
        return 0


def mask_email(email: str) -> str:
    if not email or "@" not in email:
        return email
    name, domain = email.split("@", 1)
    if len(name) <= 1:
        return f"*@{domain}"
    return f"{name[0]}***@{domain}"


def mask_identifier(identifier: str) -> str:
    if "@" in identifier:
        return mask_email(identifier)
    if len(identifier) <= 2:
        return identifier
    return f"{identifier[0]}***{identifier[-1]}"







_ORG_EVENT_PREFIXES = ("org_repo_", "org_context_", "org_knowledge_")


_DISPATCH_EVENT_TYPES = frozenset({
    "dispatch_created",
    "target_created",
    "dispatch_completed",
    "dispatch_partial_failed",
    "dispatch_cancelled",
    "target_retried",
    "target_transition",
    "dispatch_needs_review",
})


ORG_AUDIT_EVENT_TYPES = frozenset(
    e for e in EVENT_TYPES if e.startswith(_ORG_EVENT_PREFIXES)
) | _DISPATCH_EVENT_TYPES




_EVENT_TYPE_ALIASES = {
    "org_dispatch_": _DISPATCH_EVENT_TYPES,
    "org_provision_": frozenset({
        "org_provision_started", "org_provision_completed", "org_provision_failed",
        "org_provision_upgrade", "org_content_sync_failed",
    }),
}



_SENSITIVE_KEY_TOKENS = frozenset({
    "token", "secret", "password", "passwd", "credential", "credentials",
    "authorization", "cookie",
})

_SENSITIVE_KEY_SUFFIXES = (
    "token", "secret", "password", "passwd", "credential", "credentials",
    "apikey", "privatekey", "accesskey", "signingkey", "secretkey", "sshkey",
    "authorization", "cookie",
)
_CONTENT_KEY_TOKENS = frozenset({"content", "body", "text", "markdown", "prompt"})

_CONTENT_KEY_SUFFIXES = ("content", "body", "markdown", "prompt")
_MASK_DETAIL_MAX_DEPTH = 3
_REDACTED = "[REDACTED]"


_ORG_AUDIT_FETCH_CHUNK = 200


_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_KEY_SPLIT = re.compile(r"[^a-z0-9]+")
_SINCE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}:\d{2})?$")


def _resolve_event_types(event_type: str) -> set:
    et = (event_type or "").strip()
    if not et:
        return set(ORG_AUDIT_EVENT_TYPES)
    if et in ORG_AUDIT_EVENT_TYPES:
        return {et}
    alias_key = et if et.endswith("_") else et + "_"
    if alias_key in _EVENT_TYPE_ALIASES:
        return set(_EVENT_TYPE_ALIASES[alias_key])
    return {e for e in ORG_AUDIT_EVENT_TYPES if e.startswith(et)}


def _normalize_since(since: str) -> str:
    s = (since or "").strip()
    if not s:
        return ""
    if not _SINCE_RE.fullmatch(s):
        raise ValueError("since 仅支持 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS，不支持时区")
    if len(s) == 10:
        return s + " 00:00:00"
    return s.replace("T", " ")


def _parse_detail(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _org_matches(detail: dict, org_id: str) -> bool:
    for key in ("org_id", "source_org_id", "target_org_id"):
        try:
            if str(detail.get(key) or "") == str(org_id):
                return True
        except (TypeError, ValueError):
            continue
    return False


def _key_tokens(key) -> list:
    spaced = _CAMEL_BOUNDARY.sub("_", str(key))
    return [t for t in _KEY_SPLIT.split(spaced.lower()) if t]


def _key_kind(key) -> str:
    tokens = _key_tokens(key)
    compact = "".join(tokens)
    if any(t in _SENSITIVE_KEY_TOKENS for t in tokens) or compact.endswith(
            _SENSITIVE_KEY_SUFFIXES):
        return "sensitive"
    if any(t in _CONTENT_KEY_TOKENS for t in tokens) or compact.endswith(
            _CONTENT_KEY_SUFFIXES):
        return "content"
    return ""


def mask_detail(value, _depth: int = 0):
    if _depth > _MASK_DETAIL_MAX_DEPTH:
        return _REDACTED
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            kind = _key_kind(k)
            if kind == "content":
                continue
            if kind == "sensitive":
                out[k] = _REDACTED
                continue
            out[k] = mask_detail(v, _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [mask_detail(v, _depth + 1) for v in value]
    return value


def query_org_audit(org_id: str, event_type: str = "", limit: int = 50,
                    offset: int = 0, since: str = "") -> dict:
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 50
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        offset = 0
    limit = max(1, min(limit, 200))
    offset = max(0, offset)

    event_types = _resolve_event_types(event_type)
    if not event_types:
        return {"items": [], "total": 0, "limit": limit, "offset": offset}

    placeholders = ",".join("?" for _ in event_types)
    sql = (
        "SELECT id, seq, event_type, user_id, operator_id, ip, detail, created_at "
        f"FROM audit_logs WHERE event_type IN ({placeholders})"
    )
    params: list = sorted(event_types)
    since_norm = _normalize_since(since)
    if since_norm:
        sql += " AND created_at >= ?"
        params.append(since_norm)
    sql += " ORDER BY id DESC"

    matched_total = 0
    page: list = []
    from src.kernel.audit.privacy import unprotect_row
    with db_lock:
        c = db.cursor()
        c.execute(sql, params)
        cols = [d[0] for d in c.description]
        detail_idx = cols.index("detail")
        while True:
            chunk = c.fetchmany(_ORG_AUDIT_FETCH_CHUNK)
            if not chunk:
                break
            for row in chunk:
                detail = _parse_detail(row[detail_idx])
                if not _org_matches(detail, org_id):
                    continue
                matched_total += 1
                
                if matched_total <= offset or len(page) >= limit:
                    continue
                rec = unprotect_row(dict(zip(cols, row)))
                rec["detail"] = mask_detail(detail)
                page.append(rec)

    return {
        "items": page,
        "total": matched_total,
        "limit": limit,
        "offset": offset,
    }




EVENT_TYPES = frozenset(set(EVENT_TYPES) | {
    "security_key_rotation",
    "security_key_rotation_error",
    "security_keyring_import",
    "security_plaintext_scrub",
    # Issue #6859：逐 PR 审查锚点 PUT 写入留痕（未登记的类型会被 log_audit 丢弃）。
    "pr_review_anchor_set",
})


try:
    from src.kernel.security_audit import register_writer as _register_security_audit_writer
    _register_security_audit_writer(log_audit)
except Exception:  
    pass
