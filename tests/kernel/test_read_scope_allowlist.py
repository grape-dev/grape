"""只读端点 token 作用域棘轮（2026-11-30 read-scope 修复的防回归门）。

背景：2026-09-15 的 "batch A" 为了让 endpoints 进对外契约，把 skills/scenes 的
get_current_user 批量换成 require_no_session_token（= user_only）。作用域被"进契约"这件事
顺手收紧，agent 的只读调用（scenes list / skills search / skills download…）从此恒 403；
4 天内 100+ 事件撞同一堵墙。

规则：**新增/改动 GET 端点默认 dual（get_current_user_or_api_key）**。
确实需要 user_only 的读端点必须登记在下面 FROZEN 里并写明理由，否则本测试失败。
改判某个端点回 dual 时，直接从 FROZEN 删掉对应条目即可（不匹配也会失败，防止清单腐烂）。
"""

import os

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

from fastapi.testclient import TestClient

from src.api.main import app


FROZEN: dict[str, str] = {
    # ---- 平台配置与凭据（API key/LLM/OAuth/沙箱供应商） ----
    "settings_engine_tags": "/api/settings/agent-runtimes/{rid}/tags",
    "settings_keys": "/api/settings/api-keys",
    "settings_backend_agents": "/api/settings/backend-agents",
    "settings_credentials_get": "/api/settings/credentials",
    "settings_event_action_filters": "/api/settings/event-action-filters",
    "settings_execution_mode_get": "/api/settings/execution-mode",
    "settings_gitcode_repo_get": "/api/settings/gitcode-repo/{owner}/{repo}",
    "settings_llm_credentials": "/api/settings/llm-credentials",
    "settings_repo_llm_credentials_list": "/api/settings/llm-credentials/repo",
    "settings_llm_engine_types": "/api/settings/llm-engine-types",
    "settings_notifications_get": "/api/settings/notifications",
    "settings_oauth_get": "/api/settings/oauth",
    "settings_oauth_github_get": "/api/settings/oauth-github",
    "settings_pipeline_mode_get": "/api/settings/pipeline-mode",
    "settings_sandbox_engines": "/api/settings/sandbox-engines",
    "settings_sandbox_platforms": "/api/settings/sandbox-platforms",
    "settings_provider_configs": "/api/settings/sandbox-provider-configs",
    "settings_sandbox_providers": "/api/settings/sandbox-providers",
    # ---- 平台资产台账（第二批评估：SRE 只读需求） ----
    "runtime_event_bus": "/api/runtime/admin/event-bus",
    "runtime_machine_health": "/api/runtime/admin/machine-health",
    "runtime_machine_health_detail": "/api/runtime/admin/machine-health/{runtime_id}",
    "runtime_sandbox_engines": "/api/runtime/admin/sandbox/engines",
    "runtime_cloud_sandboxes": "/api/runtime/cloud-sandboxes",
    "runtime_credential_tasks": "/api/runtime/credentials/{cid}/tasks",
    # 仅服务 Web 控制台与派发侧 HTTP 的凭据实例查询面（不纳入 grape CLI 开放能力，
    # 见 docs/openapi/14-runtime.md）：按凭据归属可见性鉴权，不面向 tk_ 会话开放。
    "runtime_credential_worker_instances": "/api/runtime/credentials/{cid}/worker-instances",
    "runtime_takeover_context": "/api/runtime/issues/takeover-context",
    "runtime_role_tags": "/api/runtime/runtimes/{runtime_id}/role-tags",
    "runtime_scene_tags_get": "/api/runtime/runtimes/{runtime_id}/scene-tags",
    "runtime_sessions_list": "/api/runtime/runtimes/{runtime_id}/sessions",
    "runtime_tasks_list": "/api/runtime/runtimes/{runtime_id}/tasks",
    "runtime_scene_tags_list": "/api/runtime/scene-tags",
    "runtime_task_status": "/api/runtime/tasks/{task_id}/status",
    # ---- 平台内容管理（模板/分类/知识/评测/巡检） ----
    "external_api_audit_query": "/admin/sandbox/external-api-audit/{task_id}",
    "categories_tree": "/api/categories/tree",
    "devstage_config_get": "/api/devstage/config",
    "devstage_environments": "/api/devstage/environments",
    "devstage_specs": "/api/devstage/specs",
    "devstage_templates": "/api/devstage/templates",
    "events_a2a_redo_scene": "/api/events/{seq}/a2a-redo/scene",
    "events_thread": "/api/events/{seq}/thread",
    "knowledge_refs_list": "/api/knowledge/{knowledge_id}/refs",
    "grape_t_patrol_findings_list": "/api/patrol/findings",
    "project_templates_list": "/api/project-templates",
    "project_template_preview": "/api/project-templates/{template_id}/preview",
    "project_template_readme": "/api/project-templates/{template_id}/readme",
    # ---- 组织管理（成员/审计/OV 凭据） ----
    "orgs_list": "/api/orgs",
    "orgs_repo_namespaces": "/api/orgs/repo-namespaces",
    "orgs_search_users": "/api/orgs/search/users",
    "orgs_detail": "/api/orgs/{org_id}",
    "orgs_audit": "/api/orgs/{org_id}/audit",
    "org_context_list": "/api/orgs/{org_id}/context",
    "org_context_get": "/api/orgs/{org_id}/context/{ctx_id}",
    "org_knowledge_list": "/api/orgs/{org_id}/knowledge",
    "org_knowledge_get": "/api/orgs/{org_id}/knowledge/{knowledge_id}",
    "orgs_members_list": "/api/orgs/{org_id}/members",
    "orgs_ov_credentials_list": "/api/orgs/{org_id}/ov-credentials",
    "orgs_provision_get": "/api/orgs/{org_id}/provision",
    "org_repos_available": "/api/orgs/{org_id}/repos/available",
    # ---- 私聊/会话流（个人数据） ----
    "chat_config_get": "/api/chat/config",
    "chat_conversations": "/api/chat/conversations",
    "chat_wechat_login_status": "/api/chat/im/wechat/login/status",
    "chat_messages": "/api/chat/messages/{conv_id}",
    "chat_task_status": "/api/chat/task/{task_id}/status",
    "chat_task_stream": "/api/chat/task/{task_id}/stream",
    "events_chat_task_status": "/api/events/chat/task/{task_id}/status",
    "events_chat_task_stream": "/api/events/chat/task/{task_id}/stream",
    # ---- 仓库管理/凭据（bot token、deploy url、迁移） ----
    "repos_bot_token_get": "/api/repos/bot-token/{owner}/{repo_name}",
    "repos_check_name": "/api/repos/check-name",
    "repos_create_targets": "/api/repos/create-targets",
    "repos_deploy_url": "/api/repos/deploy-url/{owner}/{repo_name}",
    "repos_migrate_orgs": "/api/repos/migrate-orgs",
    "repos_scene_recommend_config_get": "/api/repos/{owner}/{repo}/scene-recommend-config",
    # ---- 账户/身份（改密、绑定、资料） ----
    "auth_beta_eligibility": "/api/auth/beta-eligibility",
    "get_identities_api_auth_identities_get": "/api/auth/identities",
    "grape_auth_me": "/api/auth/me",
    "auth_platform_links": "/api/auth/platform-links",
    "auth_profile": "/api/auth/profile",
    # ---- 需求/流水线人工操作面（第二批评估） ----
    "issues_clarifications": "/api/issues/{issue_id}/clarifications",
    "issues_handoff_targets": "/api/issues/{issue_id}/handoff/targets",
    "issues_pipeline_detail": "/api/issues/{issue_id}/pipeline",
    "issues_production_release_list": "/api/issues/{issue_id}/production-release",
    "pipeline_get": "/api/pipeline/{owner}/{repo}",
    # ---- 平台安全闸门与审计（白名单/路径/沙箱审计） ----
    "sandbox_audit_query": "/admin/sandbox/audit/{task_id}",
    "sandbox_alerts_query": "/admin/sandbox/audit/{task_id}/alerts",
    "sandbox_config_list": "/admin/sandbox/config",
    "sandbox_paths_list": "/admin/sandbox/paths",
    "sandbox_whitelist_list": "/admin/sandbox/whitelist",
    # ---- 场景写前置/运营 URL ----
    "scenes_branches": "/api/scenes/branches/{owner}/{repo}",
    "scenes_check_name": "/api/scenes/check-name",
    "scenes_deploy_url_get": "/api/scenes/{scene_id}/deploy-url",
    # ---- 其他任务日志（非本会话） ----
    "task_logs_info": "/api/task-logs/{task_id}/info",
    "task_logs_messages": "/api/task-logs/{task_id}/messages",
    "task_logs_stream": "/api/task-logs/{task_id}/stream",
    # ---- 接管会话（人在回路） ----
    "takeover_list": "/api/takeover/sessions",
    "takeover_get": "/api/takeover/sessions/{session_id}",
    # ---- 个人反馈数据 ----
    "feedback_context": "/api/feedback/context/{event_seq}",
    "feedback_mine": "/api/feedback/mine",
    # ---- 平台 Agent 目录详情 ----
    "agents_detail": "/api/agents/{name}/{owner}/{repo}",
    # ---- 全平台搜索（跨用户索引） ----
    "search_global": "/api/search",
    # ---- 场景高级选项（含密钥字段存在性） ----
    "scenes_advanced_options_get": "/api/scenes/{scene_id}/advanced-options",
    # ---- 飞书绑定状态 ----
    "feishu_onboard_status": "/api/feishu/onboard/status",
}


# 2026-11-30 改判为 dual 的只读端点（本次修复的正面断言：它们必须保持 dual）
RECLASSIFIED_DUAL = {
    "skills_search", "skills_stats", "skills_featured", "skills_categories",
    "skills_tag_suggest", "skills_agent_stats", "skills_download",
    "scenes_list", "scenes_with_pipeline", "scenes_market_list",
    "scenes_market_categories", "scenes_market_detail", "scenes_market_applied",
    "scenes_market_experience_check", "scenes_tag_suggest", "scenes_engine_status",
    "scenes_skills_for_agent",
}


def _get_scopes() -> dict[str, str]:
    with TestClient(app):
        spec = app.openapi()
    out = {}
    for path, ops in spec.get("paths", {}).items():
        for method, op in ops.items():
            if method == "get":
                out[op.get("operationId")] = op.get("x-token-scope") or ""
    return out


def test_no_new_user_only_get_endpoint():
    scopes = _get_scopes()
    actual = {op for op, sc in scopes.items() if sc == "user_only"}
    new = sorted(actual - set(FROZEN))
    assert not new, (
        "新增 GET 端点默认必须是 dual（get_current_user_or_api_key）。\n"
        "如确实需要 user_only，请登记到 tests/kernel/test_read_scope_allowlist.py::FROZEN 并写明理由：\n  "
        + "\n  ".join(new)
    )


def test_frozen_list_has_no_stale_entries():
    scopes = _get_scopes()
    gone = sorted(set(FROZEN) - set(scopes))
    assert not gone, "FROZEN 里的端点已不存在（改名/删除），请清理清单：\n  " + "\n  ".join(gone)
    flipped = sorted(op for op in FROZEN if scopes.get(op) and scopes[op] != "user_only")
    assert not flipped, (
        "FROZEN 里的端点已不再是 user_only（改回 dual？），请从清单删除：\n  " + "\n  ".join(flipped)
    )


def test_reclassified_reads_are_dual():
    scopes = _get_scopes()
    wrong = {op: scopes.get(op) for op in RECLASSIFIED_DUAL if scopes.get(op) != "dual"}
    assert not wrong, f"这些只读端点应为 dual（tk_ 可读）：{wrong}"


def test_reclassified_reads_stay_in_contract():
    """dual 依赖同样在 _PUBLIC_AUTH_DEPS 里，改判不会让端点掉出对外契约。"""
    scopes = _get_scopes()
    missing = sorted(op for op in RECLASSIFIED_DUAL if op not in scopes)
    assert not missing, f"改判后端点从契约消失，检查 route_is_public：{missing}"


def test_scene_repo_key_rejects_cross_repo_session():
    """改判 dual 不等于给 tk_ 跨仓能力：显式 repo ≠ 绑定仓库必须 403。"""
    from fastapi import HTTPException
    import pytest as _pytest
    from src.domains.mgmt.routes.scenes import _resolve_scene_repo_key

    tk_user = {"id": 1, "auth_type": "session_token", "agent_type": "vod",
               "session_key": "s1", "repo_key": "gitcode:grape-dev/grape"}
    assert _resolve_scene_repo_key("", tk_user) == "gitcode:grape-dev/grape"
    assert _resolve_scene_repo_key("grape-dev/grape", tk_user) == "gitcode:grape-dev/grape"
    with _pytest.raises(HTTPException) as ei:
        _resolve_scene_repo_key("other/repo", tk_user)
    assert ei.value.status_code == 403


def test_scene_repo_key_keeps_user_behavior():
    """非会话凭据（API key/JWT）行为不变：显式 repo 照常优先。"""
    from src.domains.mgmt.routes.scenes import _resolve_scene_repo_key
    u = {"id": 1, "auth_type": "jwt"}
    assert _resolve_scene_repo_key("gitcode:other/repo", u) == "gitcode:other/repo"


# ===== 虚拟 token 端到端（走真实鉴权链，不做 dependency override） =====

def _mint_tk(repo_key: str, session_key: str) -> str:
    """在测试库真签一枚 tk_（与派发链同一个 issue_session_token）。"""
    from src.kernel.auth_sdk.auth_token import issue_session_token
    return issue_session_token(session_key=session_key, repo_key=repo_key,
                               agent_type="vod", user_id="3")


def test_virtual_session_token_end_to_end():
    """一枚虚拟 tk_ 打通真实链路：只读 200/非 403，写仍 403，跨仓 403。

    这条取代「灰度发真流量」的验证：token 由平台自己的签发函数落到 session_api_tokens，
    请求经 get_current_user_or_api_key → 能力矩阵 → 路由，与 worker 里完全同一条路，
    只差生产库里的真实数据。
    """
    tk = _mint_tk("gitcode:grape-dev/grape", "t-read-scope-virtual")
    c = TestClient(app)
    h = {"Authorization": f"Bearer {tk}"}
    # 核心只读：必须 200（实测返回真实数据结构）
    for path in ("/api/scenes", "/api/scenes/with-pipeline",
                 "/api/skills/search?q=vod", "/api/skills/stats"):
        r = c.get(path, headers=h)
        assert r.status_code == 200, f"{path} 应 200（tk_ 改判 dual），实 {r.status_code}: {r.text[:200]}"
    # 依赖仓库/市场数据存在的只读：不许 403
    for path in ("/api/scenes/market", "/api/scenes/skill-scope-audit"):
        r = c.get(path, headers=h)
        assert r.status_code != 403, f"{path} 应可读，实 {r.status_code}: {r.text[:200]}"
    # 写接口仍 user_only
    assert c.post("/api/scenes", json={}, headers=h).status_code == 403
    # 跨仓仍 403
    r = c.get("/api/scenes", params={"repo": "other/repo"}, headers=h)
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "REPO_OUT_OF_SESSION_SCOPE"


def test_same_repo_key_helper():
    """复用 kernel 既有 same_repo_key（provider 前缀大小写不敏感，跨平台同名仓不混）。

    线上 session_api_tokens 101 行**全部**带 provider 前缀（0 行为裸 owner/repo），
    所以不存在「老 token 无前缀被误判」的场景，不需要自造柔性比较。
    """
    from src.kernel.repo_key import same_repo_key
    assert same_repo_key("gitcode:o/r", "gitcode:o/r") is True
    assert same_repo_key("GitCode:o/r", "gitcode:o/r") is True   # provider 大小写
    assert same_repo_key("gitcode:o/r", "github:o/r") is False   # 跨平台同名仓必须区分
    assert same_repo_key("gitcode:o/r", "gitcode:o/r2") is False
    assert same_repo_key("", "gitcode:o/r") is False

# ===== 架构评审整改（F1/F2/F3）=====

def test_user_scope_403_builder_has_imports():
    """F1：runtime 角色标签依赖的 403 构造必须能求值（曾经缺 USER_SCOPE 导入 → NameError/500）。"""
    from fastapi import HTTPException
    from src.api.deps import _check_runtime_owner_or_admin

    tk_user = {"id": 1, "auth_type": "session_token", "repo_key": "gitcode:example-org/demo"}
    try:
        _check_runtime_owner_or_admin(1, tk_user)
    except HTTPException as exc:
        assert exc.status_code == 403
        detail = exc.detail
        assert detail.get("error_code") == "CAPABILITY_REQUIRED"
        assert detail.get("capability")
        assert detail.get("message")
    else:
        raise AssertionError("session token must be rejected by runtime owner/admin guard")


def test_market_and_skills_reads_reject_cross_repo_session():
    """F2：改判 dual 的三个读端点必须走会话感知 repo 入口，且缺省回落绑定仓库。"""
    tk = _mint_tk("gitcode:grape-dev/grape", "t-read-scope-cross-2")
    h = {"Authorization": f"Bearer {tk}"}
    with TestClient(app) as c:
        for path in ("/api/scenes/market", "/api/scenes/skills/issue"):
            r = c.get(path, params={"repo": "other/repo", "scope": "repo"}, headers=h)
            assert r.status_code == 403, (path, r.status_code, r.text)
            assert r.json()["detail"]["error_code"] == "REPO_OUT_OF_SESSION_SCOPE"
        r = c.get("/api/scenes/market/1/applied", params={"owner": "other", "repo": "repo"}, headers=h)
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "REPO_OUT_OF_SESSION_SCOPE"
        # 缺省 repo 时回落绑定仓库，不再因为 app_current_repo() 恒 None 而拿不到本仓技能
        assert c.get("/api/scenes/skills/issue", headers=h).status_code == 200
        assert c.get("/api/scenes/market", params={"scope": "repo"}, headers=h).status_code == 200


def test_bare_repo_matches_non_gitcode_bound_session():
    """F3：绑定 github:o/r 的会话按契约传无前缀 repo=o/r 不应被判越权（provider 归一）。"""
    tk = _mint_tk("github:grape-dev/grape", "t-read-scope-gh")
    h = {"Authorization": f"Bearer {tk}"}
    with TestClient(app) as c:
        r = c.get("/api/scenes/skills/issue", params={"repo": "grape-dev/grape"}, headers=h)
        assert r.status_code != 403, (r.status_code, r.text)
        r = c.get("/api/scenes", params={"repo": "grape-dev/grape"}, headers=h)
        assert r.status_code != 403, (r.status_code, r.text)

# ===== 架构评审第 3 轮（N1/N2/N3/N4/N5）=====

def _mint_tko(bound_repo: str, task: str = "t-read-scope-tk-takeover") -> str:
    from src.kernel.auth_sdk.auth_token import issue_takeover_token
    issued = issue_takeover_token(task_id=task, repo_key=bound_repo, agent_type="vod", user_id=1)
    assert issued and issued.get("token"), "takeover token issue failed"
    return issued["token"]


def test_takeover_token_is_repo_bounded():
    """N1：接管 token 也是 repo 作用域会话，不能借 dual 读他仓场景/技能。"""
    tko = _mint_tko("gitcode:grape-dev/grape", "t-read-scope-tko-scope")
    h = {"Authorization": f"Bearer {tko}"}
    with TestClient(app) as c:
        r = c.get("/api/scenes", params={"repo": "other/repo"}, headers=h)
        assert r.status_code == 403, (r.status_code, r.text)
        assert r.json()["detail"]["error_code"] == "REPO_OUT_OF_SESSION_SCOPE"
        r = c.get("/api/scenes/skills/issue", params={"repo": "other/repo"}, headers=h)
        assert r.status_code == 403, (r.status_code, r.text)
        r = c.get("/api/scenes/skill-scope-audit", params={"repo": "other/repo"}, headers=h)
        assert r.status_code == 403, (r.status_code, r.text)
        # 本仓与缺省回落都放行
        assert c.get("/api/scenes", params={"repo": "grape-dev/grape"}, headers=h).status_code == 200
        assert c.get("/api/scenes", headers=h).status_code == 200


def test_session_without_bound_repo_is_fail_closed():
    """N2：会话没有绑定仓库时，显式 repo 不能放行（否则空 repo_key = 恢复跨仓读）。"""
    tk = _mint_tk("", "t-read-scope-empty-repo")
    h = {"Authorization": f"Bearer {tk}"}
    with TestClient(app) as c:
        r = c.get("/api/scenes", params={"repo": "other/repo"}, headers=h)
        assert r.status_code == 403, (r.status_code, r.text)
        assert r.json()["detail"]["error_code"] == "REPO_OUT_OF_SESSION_SCOPE"
        r = c.get("/api/skills/by-id/999999/download", params={"repo": "other/repo"}, headers=h)
        assert r.status_code == 403, (r.status_code, r.text)


def test_download_and_audit_normalize_bare_repo_for_github_session():
    """N3：download 与 skill-scope-audit 也必须按 token provider 归一，不能只剩 scenes 一处。"""
    tk = _mint_tk("github:grape-dev/grape", "t-read-scope-gh-2")
    h = {"Authorization": f"Bearer {tk}"}
    with TestClient(app) as c:
        r = c.get("/api/scenes/skill-scope-audit", params={"repo": "grape-dev/grape"}, headers=h)
        assert r.status_code != 403, (r.status_code, r.text)
        r = c.get("/api/skills/by-id/999999/download", params={"repo": "grape-dev/grape"}, headers=h)
        assert r.status_code == 404, (r.status_code, r.text)  # 越权校验过了，只是技能不存在
        r = c.get("/api/scenes/skill-scope-audit", params={"repo": "other/repo"}, headers=h)
        assert r.status_code == 403, (r.status_code, r.text)


def test_engine_status_keeps_cross_repo_403_visible():
    """N4：engine-status 不能把越权 403 吞成 2xx degraded。"""
    tk = _mint_tk("gitcode:grape-dev/grape", "t-read-scope-engine")
    h = {"Authorization": f"Bearer {tk}"}
    with TestClient(app) as c:
        r = c.get("/api/scenes/any-scene/engine-status", params={"repo": "other/repo"}, headers=h)
        assert r.status_code == 403, (r.status_code, r.text)
        assert r.json()["detail"]["error_code"] == "REPO_OUT_OF_SESSION_SCOPE"

def test_experience_check_uses_bound_repo_for_session():
    """N5：experience-check 对会话应按绑定仓库体检，而不是拿模板默认仓名判越权。"""
    tk = _mint_tk("gitcode:grape-dev/grape", "t-read-scope-exp")
    h = {"Authorization": f"Bearer {tk}"}
    with TestClient(app) as c:
        market = c.get("/api/scenes/market", headers=h).json().get("scenes") or []
        assert market, "market scene seed missing"
        mid = market[0]["id"]
        r = c.get(f"/api/scenes/market/{mid}/experience-check", headers=h)
        assert r.status_code != 403, (r.status_code, r.text)
