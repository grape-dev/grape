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
    "session_token_key_widen",      
    "dead_table_retirement",        
    
    
    
    "session_token_issue",
    "session_token_extend",
    "session_token_revoke",
    "session_token_leak",
    "session_token_rotate",
    "session_token_unknown",
    "issue_admin_confirmed",        
    "issue_created",
    "issue_reverted_to_pending_review",  
    "task_result_overwritten",        
    "task_token_renewed",             
    "task_commit_binding_set",        
    "task_commit_binding_conflict",   
    
    
    "task_state_desync_converged",    
    "sandbox_orphan_reclaimed",       
    "sandbox_slot_leaked",            
    "credential_reveal",            
    "runtime_credential_issued",     
    "devbox_credential_reissued",    
    "devbox_credential_reissue_failed",  
    "devbox_reissue_rate_limited",   
    "runtime_credential_max_concurrent_set",  
    "runtime_credential_renamed",  
    "runtime_credential_repos_updated",  
    "runtime_credential_scope_changed",  
    "install_host_updated",          
    "llm_credential_toggle",         
    "repo_llm_credential_deleted",  
    "runtime_credential_revoked",    
    "credential_decrypt_failed",    
    "scene_secret_reveal",          
    "scene_pin",                    
    "scene_linked_repos_set",       
    "scene_skill_user_binding",     
    "webhook.rebuild",              
    "webhook.stale_clear",          
    "im_installation_change",       
    "notify_pref_update",           
    "notify_pref_repo_update",      
    "notify_pref_repo_delete",      
    "org_repo_bind",                
    "org_repo_bind_reclaim",        
    "knowledge_entry_create",        
    "knowledge_entry_delete",        
    "org_repo_branch_set",          
    "org_repo_map_analyze",         
    "org_repo_map_analyze_all",     
    "org_repo_map_sync",            
    "org_repo_ai_result",           
    "org_repo_analysis_run",        
    "org_repo_analysis_automation_ensure",  
    "org_repo_unbind",              
    "org_repo_transfer",            
    "org_provision_manual_bind",    
    "org_provision_started",        
    "org_provision_completed",      
    "org_provision_failed",         
    "org_provision_upgrade",        
    "org_content_sync_failed",      
    "issue_pipeline_advanced",      
    "issue_pipeline_triggered_from_created",  
    "obs_incident_issue_register",  
    "branch_guard_fail_open",       
    
    "dispatch_created",             
    "target_created",               
    "dispatch_completed",           
    "dispatch_partial_failed",      
    "dispatch_cancelled",           
    "target_retried",               
    "target_transition",            
    "dispatch_needs_review",        
    
    "plugin_upload",                
    "plugin_delete",                
    "plugin_certify",               
    "plugin_rollback",              
    "plugin_like",                  
    "plugin_install",               
    "plugin_uninstall",             
    "plugin_credentials_saved",     
    "plugin_config_saved",          
    
    "org_context_create",           
    "org_context_update",           
    "org_context_publish",          
    "org_context_deprecate",        
    "org_context_delete",           
    "org_knowledge_create",         
    "org_knowledge_update",         
    "org_knowledge_publish",        
    "org_knowledge_deprecate",      
    "org_knowledge_archive",        
    "org_knowledge_delete",         
    "cross_write_apply",            
    "sandbox_whitelist_created",    
    "sandbox_whitelist_updated",    
    "sandbox_whitelist_deleted",    
    "sandbox_path_created",         
    "sandbox_path_updated",         
    "sandbox_path_deleted",         
    "sandbox_config_updated",       
    "event_self_loop_cleared",      
    "issue_terminal_disposition",   
    "issue_review_decided",         
    "git_proxy_access",             
    "git_repo_write",               
    "git_repo_bot_credential_used",   
    "takeover_aborted",             
    "takeover_started",             
    "skill_comment_posted",          
    "scene_comment_posted",          
    "pr_failure_disposition_registered",  
    "skill_meta_patched",            
    "skill_version_created",         
    "engine_tag_change",            
    "engine_broadcast_change",      
    "engine_health_recalc",         
    
    
    "repos_connection_bind",        
    "repos_connection_clear",       
    "repos_unmanage",               
    "repos_host_takeover",          
    "repos_webhook_backfill",       
    "repos_bot_token_bind",         
    "repo_workflows_capability_set",  
    "admin_repo_platform_bot_bind",   
    "repos_vcs_health_reset",       
    "repos_favorite_add",           
    "repos_favorite_remove",        
    "repos_local_demo_ensure",      
    "admin_auth_channels_saved",    
    "admin_obs_alert_policy_updated",  
    "admin_vcs_platforms_saved",    
    "email_change_no_secondary_factor",  
    "beta_apply_email_sync",            
    "beta_apply_verify_issued",         
    "beta_apply_verify_accepted",       
    "beta_apply_verify_rejected",        
    "issue_reopened_from_completed",     
    "issue_reactivated",                 
    "issue_comment_attachment_transfer",  
    "placeholder_merge",            
    "rebind",                       
    "repo_migrate",                 
    "scene_copy",                   
    "runtime_credential_force_revoke",  
    "folded_issue_finalize",         
    "repos_scene_recommend_config_set",  
    "authz_vcs_role_refresh",
    "chat_task_cancelled",             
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

    try:
        for attempt in range(3):
            with db_lock:
                c = db.cursor()
                seq = _next_seq()
                prev_hash = _get_last_hash()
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
                    return  
                except Exception as insert_err:
                    db.rollback()
                    if attempt < 2:
                        
                        continue
                    raise insert_err  
    except Exception as e:
        log.warning(f"Audit log failed: {e}")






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
    
    "pr_review_anchor_set",
    "grape_context_target_update",
    "grape_context_unit_refresh",
    "grape_context_due_scan",
    "grape_context_consolidate",
    "grape_context_governance_inspect",
    "grape_context_evolution_decide",
})


try:
    from src.kernel.security_audit import register_writer as _register_security_audit_writer
    _register_security_audit_writer(log_audit)
except Exception:  
    pass
