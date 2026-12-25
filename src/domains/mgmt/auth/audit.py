"""审计日志——append-only + 哈希链。

每条日志记录前一条的哈希值，任何篡改会断链。
使用自增序列号保证链顺序，数据库行锁保证并发安全。
不记录密码、验证码等敏感信息。
"""
import hashlib
import json
import re

from src.kernel.config import log
# 审计表归 mgmt 域：worker/event 进程调用时必须走 owner 连接，否则会写进
# 进程本库（runtime）——三库下要么 1146 被吞，要么拆断审计哈希链。
from src.kernel.owner_db import db_pair

db, db_lock = db_pair("mgmt")


# 兼容改造：管理台写操作按真实动作落 event_type，不再统一塞 admin_config_saved；
# detail 保留旧字段/动作名。此集合是唯一来源，EVENT_TYPES 注册与查询层
# admin_config_saved 历史别名映射都从它派生（避免三处硬编码漂移）。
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
    "issue_status_failed_backfill",  # C3 审计：sweeper 批量把 processing 卡回填为 failed（Issue #5087）
    "issue_user_id_backfill",     # C3 审计：归属回填批量改写 issue.user_id（Issue #6125）
    "register",                    # 注册成功
    "login_success",               # 登录成功
    "login_failed",                # 登录失败
    "password_reset",              # 密码重置
    "password_change",             # 密码修改
    "email_change",                # 邮箱变更
    "bind",                        # 第三方绑定
    "unbind",                      # 第三方解绑
    "transfer_bind",               # 绑定转移到另一个账号（此前不在白名单 → 转移动作没有任何审计行）
    "login_rename",                # 第三方登录名变更（Issue #497：external_id 不变、login 变）
    "nickname_sync",               # 登录回流同步展示昵称（Issue #6416：仅未手动接管的账号）
    "account_disabled",            # 账号禁用
    "account_restored",            # 账号恢复
    "account_locked",              # 账号锁定
    "account_unlocked",            # 账号解锁
    "account_deleted",             # 账号注销
    "account_anonymized",          # 账号匿名化（冷静期到期自动执行）
    "set_password",                # 设置密码（无密码用户）
    "admin_user_created",          # admin 手动创建用户
    "admin_user_edited",           # admin 编辑用户信息
    "admin_password_reset",        # admin 重置用户密码
    "admin_password_reset_reauth_failed",  # reset-password 管理员密码二次确认拒绝（缺失/错误/限流；detail 只记 reason，不落密码）
    "admin_whitelist_added",       # admin 添加登录白名单
    "admin_whitelist_deleted",     # admin 删除登录白名单
    "admin_whitelist_toggled",     # admin 切换白名单开关
    "admin_login_failed",          # admin 登录失败
    "llm_broker_mode_change",      # LLM broker 形态切换（embedded/external/off，阶段 1 P4）
    "admin_signup_whitelist_added",   # admin 添加注册白名单
    "admin_signup_whitelist_deleted", # admin 删除注册白名单
    "admin_allow_signup_toggled",     # admin 切换开放注册开关
    "admin_password_changed",        # admin 修改自己的密码
    "webhook_secret_rotation_auto",  # 自动定时轮换周期留痕（provider/cursor/scanned/rotated/breaker/remaining）
    "admin_config_saved",            # 历史沿用：admin 保存平台凭据配置（保留旧查询兼容）
    "admin_provider_visibility_read_failed",  # Provider 归属读失败但按 fail-open 放行（detail 含 provider_id/异常类型，不落凭据）
    "admin_provider_bound_worker_read_failed",  # Provider→Worker 绑定读失败但按 fail-open 放行清理（detail 只记 provider_id/异常类型）
    "background_task_failed",        # 统一后台任务包装捕获到未处理异常（detail 只记 task/job/provider 与脱敏异常摘要，不新建表）
    "task_llm_blocked",              # 认领资格闸：任务因缺 LLM 凭据留队列（不消费，配置后自动恢复）
    # DevBox 凭据延迟校验（worker-pull，文档 §10.22.0）：结论只来自 Worker 回报。
    "sandbox_credential_validated",  # 校验通过：provider valid/enabled（detail 只记 id/状态/来源）
    "sandbox_credential_validation_failed",  # 校验失败：provider invalid/disabled + relay 回收结果
    "pull_worker_upgrade_rejected",  # pull worker 自升级下载被信任链拒绝（非 https/缺 sha256/不匹配；detail 只记 reason/url/sha，不落 token）
    "dev_verification_code_used",   # 固定验证码使用（需求8/16）
    "repo_cascade_cleanup",         # 仓库级联清理（Issue #340：解除托管/仓库删除清空关联数据）
    "managed_repo_metadata_update",  # 托管仓库展示元数据回写（C3：列表页改名刷新 UPDATE managed_repos；detail 只记 repo_key/变更字段，不落凭据）
    "repo_bot_credential_invalidated",  # 仓库级 bot 凭据失效清理（Issue #5472：只剩令牌不再等于有权限；detail 只记 repo/provider/reason/deleted，不落 token）
    "repo_default_scene_set",       # 仓库默认场景绑定（grape-kit 报告 P3/P5：应用场景 ≠ 切换默认场景，需可审计）
    "scene_node_skill_set",         # 节点级换技能（QA round-13 C3）：scenes.py PATCH 端点的审计事件类型此前未登记，调用点写了但永不落库
    "scene_wish_create",           # 场景市场留言创建（QA C3/Issue #6577）：create_scene_wish 写操作须留痕，detail 含 scene_name/problem 摘要，contact 不落明文
    "scene_practice_create",       # 场景实践分享创建（QA C3/Issue #6577）：create_scene_practice 写操作须留痕，detail 含 scene_id/title
    "scene_reaction",              # 场景赞踩投票（QA C3/Issue #6577）：set_scene_reaction 写操作须留痕，detail 含 scene_id/value
    "a2a_force_handoff",            # force 越过 A2A 派发门禁（E1：宿主可用 CLI 带 force，必须服务端留痕）
    "repo_archive_observed",        # 运行中任务所绑仓库被归档的观测告警留痕（Issue #6045）
    "repos_issue_closed_autoclose_set",  # issue 关闭自动收口开关写入留痕（QA C3：PUT 落库后补审计）
    "repos_sre_merge_exempt_set",  # sre 合入豁免开关写入留痕（C3：非查询写操作必须可审计）
    "scene_skill_scope_repair",   # 场景技能 scope 批量修复（C3/Issue #6499：批量 unbind/copy 写操作须留痕，detail 含 repo/mode/scene_id/actions 摘要）
    "skill_copied_to_repo",       # 个人技能复制为仓库技能（C3/Issue #6499：copy_skill_to_repo 写新技能须留痕，detail 含 source/target skill_id/repo）
    "a2a_qa_verdict_force_bypass",  # Issue #5270：force 越过 qa_verdict coding 去重门禁（detail 含 verdict/head 证据）
    # 运维类破坏性 DDL 留痕（QA C3，2026-11-21）：启动期删副本表 / 列宽 MODIFY
    "table_copy_cleanup",           # 别域副本表清理（detail: table/owner/rows/db/role/migration/phase）
    "session_token_key_widen",      # session_api_tokens.session_key 列宽对齐（同一 detail 形状）
    "dead_table_retirement",        # 死表退役 DROP（detail: dry_run/tables/dropped/backups/result，不落凭据值）
    # Issue #6562：会话令牌生命周期（issue/extend/revoke/leak/rotate）——明细只含
    # session_key / sha 前缀 / actor / 说明，明文令牌写出前已脱敏。未登记的类型会被
    # log_audit 直接 return（见上方 warning 分支），审计会静默为零，故必须在此枚举。
    "session_token_issue",
    "session_token_extend",
    "session_token_revoke",
    "session_token_leak",
    "session_token_rotate",
    "session_token_unknown",
    "issue_admin_confirmed",        # 仓库 admin 确认需求完成（Issue #393：人工终审留痕）
    "issue_created",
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
    "devbox_credential_reissued",    # DevBox 旧 appkey invalid → 回收旧 Key 后重新换发（§10.22.0；detail 只记新旧 credential/key id，不落 Key 明文）
    "devbox_credential_reissue_failed",  # DevBox 换发失败但旧凭据保留（revoke 成功/mint 失败；detail 只记 credential/provider/owner/reason）
    "devbox_reissue_rate_limited",   # 自动换发触达冷却/每小时上限转人工（detail 只记 owner/scope/attempts）
    "runtime_credential_max_concurrent_set",  # 凭据并发上限修改留痕（MR !4348 C3）
    "runtime_credential_renamed",  # 凭据改名留痕（P1-1 横向越权整改：改他人 worker 名可劫持/混淆设备归属；detail 只记 cid/old/new/operator，不落 token）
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
    "notify_pref_update",           # 用户级通知偏好全局变更（bot 私聊 /notify 写操作；detail 只记字段名，不含内容）
    "notify_pref_repo_update",      # 用户级通知偏好仓库覆盖变更（bot 私聊 /notify repo 写操作）
    "notify_pref_repo_delete",      # 用户级通知偏好仓库覆盖删除（bot 私聊 /notify repo clear）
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
    "obs_incident_issue_register",  # 事故台账 issue 覆盖登记（Issue #6809 C3：detail 只记 dedup_key/issue_url/updated_rows）
    "branch_guard_fail_open",       # pre-push 分支守卫异常/锁库只读阻断留痕（Issue #7422 / #7196 共用通道；detail 含 reason_code/exception_type/脱敏 error_message/fail_open=false/allow_result=blocked，不含凭据）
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
    "engine_health_recalc",         # 引擎健康分强制重算（Issue #7470：detail 含 runtime_id/operator/old_score/new_score/reason/source，不含凭据）
    # C3 收口（2026-11-24 架构闸）：以下事件此前在调用点已埋 log_audit，但未登记进白名单，
    # 一律被「Unknown audit event type」丢弃 = 写了等于没写。逐条按调用点用途登记。
    "repos_connection_bind",        # 平台 PAT 绑定（repos.py::put_connection，写 user_repos/path A）
    "repos_connection_clear",       # 平台 PAT 解绑（repos.py::delete_connection）
    "repos_unmanage",               # 解除托管 + 仓库级凭据清理（Issue #5464 审计补齐）
    "repos_host_takeover",          # 托管归属被他人接管放行（Issue #7632：detail 含旧/新托管人、依据档位 org_admin|vcs_maintainer、vcs_role，不含 token）
    "repos_webhook_backfill",       # 探活把上游已存在的 hook id 回填到 webhook_id=0 的存量行（Issue #7632 验收 2：detail 记 repo_key/provider/hook_id/source，不动验签密钥）
    "repos_bot_token_bind",         # 仓库级 bot token 显式绑定（Issue #3427：PUT /{owner}/{repo}/bot-token）
    "repo_workflows_capability_set",  # 能力落键（Issue #4301：/repos/bot-token 与 /settings/gitcode-repo 两入口）
    "admin_repo_platform_bot_bind",   # 平台级 bot 置位/轮换（Issue #4301 审计补齐；仓库级已有 repos_bot_token_bind）
    "repos_vcs_health_reset",       # 运维清除仓库级 VCS 熔断台账（repos.py::reset_repo_vcs_health，detail 只含状态与计数，不含 token）
    "repos_favorite_add",           # 项目关注（Issue #4962：repos.py::add_repo_favorite，detail 含 repo_key/is_favorite，不含凭据；幂等重复关注也算一次写调用）
    "repos_favorite_remove",        # 取消项目关注（Issue #4962：repos.py::remove_repo_favorite，detail 含 repo_key/is_favorite）
    "repos_local_demo_ensure",      # GET /repos/member 补齐本地演示仓缓存与托管行（detail 含 repo_key/user_repo/managed_repo）
    "admin_auth_channels_saved",    # admin 保存登录渠道（admin/routes.py）
    "admin_obs_alert_policy_updated",  # admin 更新可观测告警策略（admin/routes.py）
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
    "repos_scene_recommend_config_set",  # 智能推荐配置写入（Issue #7659：PUT scene-recommend-config；detail 含 repo_key/fallback_scene/use_fallback_as_default）
    "chat_task_cancelled",             # 停止本人会话当前一轮生成（Issue #7346 C3 / MR !4448：POST /api/chat/tasks/{task_id}/cancel 写接口留痕；detail 只放 task_id/conv_id/terminated，不落消息内容）
}) | ADMIN_ACTION_EVENT_TYPES


def _now_str() -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _get_last_hash() -> str:
    """获取最后一条审计日志的哈希值。"""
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
    """获取下一个序列号。"""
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
    user_id: "str | int" = 0,   # uuid7 主键 TEXT（operator 侧 admin id 仍可为 int）
    operator_id: "str | int" = 0,
    ip: str = "",
    detail: "dict | None" = None,
) -> None:
    """记录审计日志。

    参数：
    - event_type: 事件类型（见 EVENT_TYPES）
    - user_id: 被操作的用户 ID
    - operator_id: 操作者 ID（管理员操作时与 user_id 不同）
    - ip: 请求 IP
    - detail: 附加信息（JSON，不可包含密码/验证码等敏感信息）
    """
    from src.api.audit_boot import audit_enabled
    if audit_enabled():
        from src.domains.mgmt.audit.bridge import legacy_log_audit

        return legacy_log_audit(event_type, user_id, operator_id, ip, detail)

    if event_type not in EVENT_TYPES:
        log.warning(f"Unknown audit event type: {event_type}")
        return

    try:
        for attempt in range(3):
            with db_lock:
                c = db.cursor()
                seq = _next_seq()
                prev_hash = _get_last_hash()
                created_at = _now_str()

                # 构建哈希内容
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

                # 插入（seq UNIQUE 约束——集群并发时冲突重试）
                try:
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
                    return  # 成功，退出重试循环
                except Exception as insert_err:
                    db.rollback()
                    if attempt < 2:
                        # seq 冲突，重试（重新获取 seq + prev_hash）
                        continue
                    raise insert_err  # 最后一次重试仍失败，抛出
    except Exception as e:
        log.warning(f"Audit log failed: {e}")


# ---------------------------------------------------------------------------
# 脱敏工具
# ---------------------------------------------------------------------------

def mask_email(email: str) -> str:
    """邮箱脱敏：alice@example.com → a***@example.com"""
    if not email or "@" not in email:
        return email
    name, domain = email.split("@", 1)
    if len(name) <= 1:
        return f"*@{domain}"
    return f"{name[0]}***@{domain}"


def mask_identifier(identifier: str) -> str:
    """标识符脱敏：邮箱用 mask_email，用户名保留首尾字符。"""
    if "@" in identifier:
        return mask_email(identifier)
    if len(identifier) <= 2:
        return identifier
    return f"{identifier[0]}***{identifier[-1]}"


# ---------------------------------------------------------------------------
# 组织审计查询（Issue #2260：只读，不改写入链路/哈希链）
# ---------------------------------------------------------------------------

# 组织相关事件前缀（组织事件名以此开头）
_ORG_EVENT_PREFIXES = ("org_repo_", "org_context_", "org_knowledge_")

# 跨仓下派事件（Issue #2112）：实际事件名为 dispatch_*/target_*，无 org_dispatch_ 前缀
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

# 组织审计事件全集（唯一来源：EVENT_TYPES 白名单 + 下派事件），查询只允许命中此集合
ORG_AUDIT_EVENT_TYPES = frozenset(
    e for e in EVENT_TYPES if e.startswith(_ORG_EVENT_PREFIXES)
) | _DISPATCH_EVENT_TYPES

# 前缀别名：用户可传的语义前缀 → 实际事件集合
#   org_dispatch_ : 实际无此前缀，映射到 6 类下派事件（否则按字面过滤查不到下派记录）
#   org_provision_: 组织供给 started/completed/failed（Issue #1820 C3 整改）
_EVENT_TYPE_ALIASES = {
    "org_dispatch_": _DISPATCH_EVENT_TYPES,
    "org_provision_": frozenset({
        "org_provision_started", "org_provision_completed", "org_provision_failed",
        "org_provision_upgrade", "org_content_sync_failed",
    }),
}

# detail 脱敏键（归一化分词后按 token 精确/后缀匹配，覆盖 *_token/*_secret/camelCase/Header 式键名）
#   只放语义明确的片段，避免误伤业务字段（如 repo_key / context_id / target_count）。
_SENSITIVE_KEY_TOKENS = frozenset({
    "token", "secret", "password", "passwd", "credential", "credentials",
    "authorization", "cookie",
})
# 连写形态的后缀（camelCase/下划线/连字符归一后：apiKey→apikey、private_key→privatekey）
_SENSITIVE_KEY_SUFFIXES = (
    "token", "secret", "password", "passwd", "credential", "credentials",
    "apikey", "privatekey", "accesskey", "signingkey", "secretkey", "sshkey",
    "authorization", "cookie",
)
_CONTENT_KEY_TOKENS = frozenset({"content", "body", "text", "markdown", "prompt"})
# 连写形态后缀：不含 text（"context" 以 text 结尾，误伤组织上下文键）
_CONTENT_KEY_SUFFIXES = ("content", "body", "markdown", "prompt")
_MASK_DETAIL_MAX_DEPTH = 3
_REDACTED = "[REDACTED]"

# 组织审计查询：行流式读取块大小（避免全量 fetchall 进内存）
_ORG_AUDIT_FETCH_CHUNK = 200

# 键名分词：驼峰边界先拆，再按非字母数字切分
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_KEY_SPLIT = re.compile(r"[^a-z0-9]+")
_SINCE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}:\d{2})?$")


def _resolve_event_types(event_type: str) -> set:
    """把查询输入解析为白名单内的事件集合（禁止把用户输入拼进 LIKE/IN）。

    解析顺序：空 → 全集；精确命中；前缀别名（org_dispatch_/org_provision_）；
    否则在 EVENT_TYPES 白名单内做前缀展开。未知前缀返回空集。
    """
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
    """规范化 since：仅接受无时区的 YYYY-MM-DD / YYYY-MM-DD HH:MM:SS。"""
    s = (since or "").strip()
    if not s:
        return ""
    if not _SINCE_RE.fullmatch(s):
        raise ValueError("since 仅支持 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS，不支持时区")
    if len(s) == 10:
        return s + " 00:00:00"
    return s.replace("T", " ")


def _parse_detail(raw) -> dict:
    """detail 文本 → dict（非法/非对象 → 空 dict）。"""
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
    """组织归属匹配：主键 org_id；org_repo_transfer 只写 source/target 也需纳入。"""
    for key in ("org_id", "source_org_id", "target_org_id"):
        try:
            if str(detail.get(key) or "") == str(org_id):
                return True
        except (TypeError, ValueError):
            continue
    return False


def _key_tokens(key) -> list:
    """键名归一化分词：camelCase / 连字符 / 下划线 / 空格统一拆成小写 token。

    例：`X-Auth-Token` → [x, auth, token]；`clientSecret` → [client, secret]；
    `repo_key` → [repo, key]（key 不在敏感集合，保留业务标识）。
    """
    spaced = _CAMEL_BOUNDARY.sub("_", str(key))
    return [t for t in _KEY_SPLIT.split(spaced.lower()) if t]


def _key_kind(key) -> str:
    """键名分类：'content'（正文，剔除）/ 'sensitive'（敏感，替换）/ ''（保留）。"""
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
    """递归脱敏 detail（最深 3 层）：敏感键 → [REDACTED]，正文键直接剔除。

    超出深度上限按 fail-closed 处理：整棵子树替换为 [REDACTED]，
    不原样返回（否则深层嵌套的敏感数据会绕过脱敏直接外泄）。
    """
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
    """组织审计只读查询（Issue #2260）。

    - 事件集合以 EVENT_TYPES 白名单展开（前缀/别名；未知前缀 → 空页），不拼接 LIKE。
    - 组织隔离在 Python 解析 detail（匹配 org_id / source_org_id / target_org_id），
      兼容 SQLite/MySQL 双后端（不用各家不一致的 JSON 函数）。
    - 排序 `id DESC`；`total` 为匹配总数（与分页一致）；`limit` 夹取 1..200（默认 50），
      `offset` 夹取 >=0；`since` 与 created_at 文本比较。
    - 内存/CPU 有界：行按固定块流式读取（不全量 fetchall），`mask_detail` 只作用于
      当前分页窗口内的记录（先切片后脱敏），审计量增长不会带来线性内存/脱敏开销。
      `total` 仍需扫描候选行（detail 无派生列/索引，见后续 Issue）。

    注：`org_provision_` 前缀对应组织供给 started/completed/failed 审计。
    按空页返回，本次不新增写入。
    """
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
                # 先切片后脱敏：窗口外的行只计数，不构造记录、不做递归脱敏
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


# C3 复审整改：安全密钥轮换/密钥环写入/退役明文清理的审计事件注册（追加在文件末尾，
# 避免改动上方行号导致既有审计行漂移；detail 只记 operation/domain/trigger/outcome/counts）。
EVENT_TYPES = frozenset(set(EVENT_TYPES) | {
    "security_key_rotation",
    "security_key_rotation_error",
    "security_keyring_import",
    "security_plaintext_scrub",
    # Issue #6859：逐 PR 审查锚点 PUT 写入留痕（未登记的类型会被 log_audit 丢弃）。
    "pr_review_anchor_set",
    "grape_context_target_update",
    "grape_context_unit_refresh",
    "grape_context_due_scan",
    "grape_context_consolidate",
    "grape_context_governance_inspect",
    "grape_context_evolution_decide",
})

# kernel 安全轮换/密钥环写入通过审计桥写审计；mgmt 进程加载本模块即注册。
try:
    from src.kernel.security_audit import register_writer as _register_security_audit_writer
    _register_security_audit_writer(log_audit)
except Exception:  # pragma: no cover - 审计桥异常不影响审计模块导入
    pass
