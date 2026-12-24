from src.kernel.config import log

SCENE_SCOPE_REPO = "repo"
COMPATIBLE_SCOPES = ("repo", "official")
DEFAULT_ERROR_POLICY = "deny"
ERROR_POLICIES = ("deny", "allow")

SCOPE_MISMATCH_POLICIES = ("deny", "warn", "allow")
DEFAULT_SCOPE_MISMATCH_POLICY = "deny"


TRANSIENT_DB_LOCK_MARKERS = ("db_lock acquire timed out", "database is locked",
                             "database is busy")


def is_transient_db_error(exc: BaseException) -> bool:
    try:
        from src.kernel.db_lock_metrics import LockAcquireTimeout
        if isinstance(exc, LockAcquireTimeout):
            return True
    except Exception:
        pass
    msg = str(exc)
    return any(marker in msg for marker in TRANSIENT_DB_LOCK_MARKERS)


def _env_error_policy() -> str:
    import os
    value = (os.environ.get("GRAPE_SCENE_SCOPE_ON_ERROR") or "").strip().lower()
    return value if value in ERROR_POLICIES else DEFAULT_ERROR_POLICY


def scope_mismatch_policy() -> str:
    import os
    value = (os.environ.get("GRAPE_SKILL_SCOPE_ON_MISMATCH") or "").strip().lower()
    return value if value in SCOPE_MISMATCH_POLICIES else DEFAULT_SCOPE_MISMATCH_POLICY


def _node_skill_name(node: dict) -> str:
    return str(node.get("skill") or "").strip()


def _node_skill_id(node: dict) -> int:
    try:
        return int(node.get("skill_id") or 0)
    except (TypeError, ValueError):
        return 0


def _node_label(node: dict) -> str:
    return str(node.get("tag") or node.get("id") or "").strip()


def _node_role(node: dict) -> str:
    return str(node.get("id") or node.get("tag") or "").strip()


def _result(node: dict, expected_scope: str, *, ok: bool, skill: str = "",
            skill_id: int = 0, actual_scope: str = "", reason: str = "",
            source: str = "", owner_id: str = "", repo_key: str = "",
            rebind_candidates: list | None = None) -> dict:
    node = node if isinstance(node, dict) else {}
    _actual = actual_scope or ""
    _owner = owner_id or ""
    return {
        "ok": bool(ok),
        "skill": skill or "",
        "skill_id": int(skill_id or 0),
        "actual_scope": _actual,
        "repo_key": repo_key or "",
        "skill_scope": _actual,
        "owner": _owner,
        "is_user_skill": _actual == "user",
        "expected_scope": SCENE_SCOPE_REPO if expected_scope is None else expected_scope,
        "reason": reason or "",
        "source": source or "",
        "owner_id": _owner,
        "node_id": node.get("id") or node.get("tag") or "",
        "node_tag": _node_label(node),
        "rebind_candidates": list(rebind_candidates or []),
    }


def _get_skill_cached(skill_id: int, cache: dict | None) -> dict | None:
    key = ("id", int(skill_id))
    if cache is not None and key in cache:
        return cache[key]
    from src.domains.mgmt.user.db import get_skill_by_id
    row = get_skill_by_id(skill_id, raise_on_error=True)
    if cache is not None:
        cache[key] = row
    return row


def _get_scope_info_cached(skill_name: str, repo_key: str, cache: dict | None) -> dict:
    key = ("name", skill_name, repo_key or "")
    if cache is not None and key in cache:
        return cache[key]
    from src.domains.mgmt.user.db import get_skill_scope_info
    info = get_skill_scope_info(skill_name, repo_key, raise_on_error=True)
    if cache is not None:
        cache[key] = info
    return info


def _norm_uid(value) -> str:
    from src.domains.runtime.scene_owner_uid import normalize_uid
    return normalize_uid(value)


def repo_owner_uid(repo_key: str) -> str:
    if not repo_key:
        return ""
    try:
        from src.kernel.repo_key import parse_repo_key
        _provider, owner, _repo = parse_repo_key(repo_key) or ("", "", "")
        if not owner:
            return ""
        from src.domains.mgmt.public import account_id_by_username_ci_any
        return _norm_uid(account_id_by_username_ci_any(owner))
    except Exception as e:
        log.info(f"scene_skill_scope: repo owner uid resolve failed ({repo_key}): {e}")
        return ""


def _scene_owner_uid(repo_key: str, scene_id: str) -> str:
    if not scene_id:
        return ""
    try:
        from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid
        return _norm_uid(resolve_scene_owner_uid(repo_key or "", scene_id))
    except Exception as e:
        log.info(f"scene_skill_scope: scene owner uid resolve failed "
                 f"(scene={scene_id}): {e}")
        return ""


def _cached_owner_candidate(kind: str, repo_key: str, scene_id: str,
                            cache: dict | None) -> str:
    key = (kind, repo_key or "", scene_id or "")
    if cache is not None and key in cache:
        return cache[key]
    if kind == "repo_owner":
        value = repo_owner_uid(repo_key)
    else:
        value = _scene_owner_uid(repo_key, scene_id)
    if cache is not None:
        cache[key] = value
    return value


def owner_available(owner_id, repo_key: str = "", scene_id: str = "",
                    operator_id=0, cache: dict | None = None) -> bool:
    owner = _norm_uid(owner_id)
    if not owner:
        return False
    candidates = {_norm_uid(operator_id),
                  _cached_owner_candidate("repo_owner", repo_key, "", cache),
                  _cached_owner_candidate("scene_owner", repo_key, scene_id, cache)}
    candidates.discard("")
    return owner in candidates


def skill_agent_type_by_name(skill_name: str, repo_key: str = "") -> str:
    if not skill_name:
        return ""
    try:
        from src.domains.runtime import public as _runtime_public
        return _runtime_public.skill_agent_type_by_priority_any(
            skill_name, repo_key or "")
    except Exception as e:
        log.warning(f"scene_skill_scope: resolve agent_type failed: {e}")
        return ""


def rebind_candidates(skill_name: str, repo_key: str, agent_type: str = "",
                      limit: int = 5) -> list:
    if not skill_name:
        return []
    agent_type = agent_type or skill_agent_type_by_name(skill_name, repo_key)
    try:
        from src.domains.runtime import public as _runtime_public
        rows = _runtime_public.skill_rebind_candidate_rows_any(
            skill_name, repo_key, agent_type, limit)
        return [{"skill_id": r[0], "skill_name": r[1], "scope": r[2],
                 "agent_type": r[3] or ""} for r in rows]
    except Exception as e:
        log.warning(f"scene_skill_scope: rebind candidates failed: {e}")
        return []


def format_rebind_hint(candidates: list | None,
                       fallback: str = "请改用 repo/official 级技能") -> str:
    names = ", ".join(
        f"{c.get('skill_name')}({c.get('scope')})"
        for c in (candidates or []) if isinstance(c, dict))
    return f"可改绑为：{names}" if names else fallback


ROOT_CAUSE_SCOPE_MISMATCH = "scope_mismatch"
ROOT_CAUSE_LOOKUP_ERROR = "scope_lookup_error"
ROOT_CAUSE_INVALID_SKILL = "skill_invalid"
ROOT_CAUSE_UNRESOLVED = "skill_unresolved"
ROOT_CAUSE_DENIED = "skill_scope_denied"


def should_degrade_skill_scope_mismatch(result: dict | None) -> bool:
    if scope_mismatch_policy() == "deny":
        return False
    return failure_root_cause(result) == ROOT_CAUSE_SCOPE_MISMATCH


def failure_root_cause(result: dict | None) -> str:
    result = result if isinstance(result, dict) else {}
    source = str(result.get("source") or "")
    if source == "db_error":
        return ROOT_CAUSE_LOOKUP_ERROR
    if source == "invalid_skill_id":
        return ROOT_CAUSE_INVALID_SKILL
    if source == "unresolved":
        return ROOT_CAUSE_UNRESOLVED
    if str(result.get("actual_scope") or ""):
        return ROOT_CAUSE_SCOPE_MISMATCH
    return ROOT_CAUSE_DENIED


def repair_paths(result: dict | None) -> list:
    result = result if isinstance(result, dict) else {}
    node = str(result.get("node_tag") or result.get("node_id") or "").strip()
    skill = str(result.get("skill") or "").strip()
    actual = str(result.get("actual_scope") or "").strip()
    expected = str(result.get("expected_scope") or SCENE_SCOPE_REPO).strip()
    candidates = list(result.get("rebind_candidates") or [])
    source = str(result.get("source") or "")
    skill_id = int(result.get("skill_id") or 0)
    repo_key = str(result.get("repo_key") or "").strip()
    paths = []
    if source == "db_error":
        return [f"检查数据库连接与技能 scope 查询是否可用后重试"
                f"（node={node or '-'}，skill={skill or '-'}）"]
    if actual == "user" and skill_id:
        _repo_hint = repo_key or "<当前仓库>"
        paths.append(
            f"一键修复：调用 POST /api/skills/by-id/{skill_id}/copy-to-repo"
            f"（repo={_repo_hint}）将个人技能复制为仓库级技能后重试")
    if candidates:
        paths.append(f"将节点 {node or '-'} 的引用{format_rebind_hint(candidates)}")
    if skill:
        paths.append(f"将技能 '{skill}' 上传/发布为 repo 级或 official 级技能后重试")
    paths.append(f"调整节点 {node or '-'} 引用的技能为当前仓库可用的 repo/official 级技能")
    if actual and actual != expected:
        paths.append(f"如确需使用 {actual} 级技能，调整场景 scope 使其与技能 scope 一致"
                     f"（当前场景 scope={expected or SCENE_SCOPE_REPO}）")
    out = []
    for p in paths:
        if p and p not in out:
            out.append(p)
    return out


def _violation(node, repo_key: str, expected: str, scene_id: str,
               operator_id, on_error: str, cache: dict | None) -> dict | None:
    result = evaluate(node, repo_key, expected, scene_id=scene_id,
                      operator_id=operator_id, on_error=on_error, cache=cache)
    if result.get("ok"):
        return None
    return {
        "node_id": result.get("node_id") or result.get("node_tag") or "",
        "node_tag": result.get("node_tag") or result.get("node_id") or "",
        "skill": result.get("skill") or "",
        "skill_id": result.get("skill_id") or 0,
        "actual_scope": result.get("actual_scope") or "",
        "expected_scope": result.get("expected_scope") or expected,
        "owner_id": result.get("owner_id") or "",
        "source": result.get("source") or "",
        "reason": result.get("reason") or "",
        "root_cause": failure_root_cause(result),
        "repair_paths": repair_paths(result),
        "rebind_candidates": list(result.get("rebind_candidates") or []),
    }


def evaluate_scene_consistency(nodes, repo_key: str,
                               scene_scope: str = SCENE_SCOPE_REPO, *,
                               scene_id: str = "", operator_id: str | int = "",
                               on_error: str = "",
                               cache: dict | None = None) -> dict:
    expected = SCENE_SCOPE_REPO if scene_scope is None else (scene_scope or SCENE_SCOPE_REPO)
    if cache is None:
        cache = {}
    violations = []
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        violations.append(_violation(node, repo_key, expected, scene_id,
                                     operator_id, on_error, cache))
    violations = [v for v in violations if v is not None]
    if not violations:
        return {"ok": True, "scene_scope": expected, "root_cause": "",
                "message": "", "repair_paths": [], "violations": []}
    root = ROOT_CAUSE_SCOPE_MISMATCH if any(
        v["root_cause"] == ROOT_CAUSE_SCOPE_MISMATCH for v in violations
    ) else violations[0]["root_cause"]
    repairs = []
    for v in violations:
        for p in v["repair_paths"]:
            if p not in repairs:
                repairs.append(p)
    return {
        "ok": False,
        "scene_scope": expected,
        "root_cause": root,
        "message": "；".join(v["reason"] for v in violations if v.get("reason")),
        "repair_paths": repairs,
        "violations": violations,
    }


def _mismatch(node: dict, expected_scope: str, skill: str, actual_scope: str,
              *, skill_id: int = 0, owner_id: str = "", source: str = "",
              reason: str = "", repo_key: str = "") -> dict:
    candidates = rebind_candidates(
        skill, repo_key, agent_type=_node_role(node))
    return _result(
        node, expected_scope, ok=False, skill=skill, skill_id=skill_id,
        actual_scope=actual_scope, reason=reason, source=source,
        owner_id=owner_id, repo_key=repo_key, rebind_candidates=candidates)


def _scope_mismatch_reason(skill: str, actual_scope: str,
                           expected_scope: str, node_tag: str = "",
                           scene_id: str = "") -> str:
    return (f"技能 '{skill}' scope 不匹配（技能 scope={actual_scope or '-'}，"
            f"场景 scope={expected_scope or SCENE_SCOPE_REPO}）："
            f"repo 级场景不可按名引用 owner 对当前操作者/仓库属主不可用的 user 级技能；"
            f"owner 可用的显式绑定会放行，否则保存/派发均会阻断"
            f"（scene={scene_id or '-'}，node={node_tag or '-'}）")


def _no_scene_result(node: dict, repo_key: str, cache: dict | None) -> dict:
    skill = _node_skill_name(node)
    skill_id = _node_skill_id(node)
    actual_scope = ""
    owner_id = ""
    try:
        if skill_id:
            bound = _get_skill_cached(skill_id, cache)
            if bound:
                skill = bound.get("skill_name") or skill
                actual_scope = bound.get("scope") or ""
                owner_id = bound.get("owner_id") or ""
        if not actual_scope and skill:
            info = _get_scope_info_cached(skill, repo_key, cache)
            if info.get("found"):
                actual_scope = info.get("scope") or ""
                owner_id = info.get("owner_id") or ""
                skill_id = info.get("skill_id") or skill_id
    except Exception as e:
        log.info(f"scene_skill_scope: no_scene 档位观测失败（放行结论不变）: {e}")
    return _result(
        node, "", ok=True, skill=skill, skill_id=skill_id,
        actual_scope=actual_scope, owner_id=owner_id, source="no_scene",
        reason=("Issue 无场景绑定（scene_id 为空），不适用 repo 级场景技能 scope 策略，"
                "按 session 档位放行"))


def evaluate(node, repo_key: str, scene_scope: str | None = SCENE_SCOPE_REPO,
             *, scene_id: str = "", on_error: str = "",
             on_transient: str = "", operator_id: str | int = "",
             cache: dict | None = None) -> dict:
    node = node if isinstance(node, dict) else {}
    if scene_scope is None:
        return _no_scene_result(node, repo_key, cache)
    expected_scope = scene_scope or SCENE_SCOPE_REPO
    if on_error not in ERROR_POLICIES:
        on_error = _env_error_policy()
    skill = _node_skill_name(node)
    skill_id = _node_skill_id(node)
    node_tag = _node_label(node)

    if node.get("enabled") is False:
        return _result(node, expected_scope, ok=True, skill=skill,
                       skill_id=skill_id, source="disabled",
                       reason="节点未启用，跳过技能 scope 校验")
    if not skill and not skill_id:
        return _result(node, expected_scope, ok=True, source="empty")

    try:
        if skill_id:
            bound = _get_skill_cached(skill_id, cache)
            if bound:
                scope = bound.get("scope") or ""
                owner = bound.get("owner_id") or ""
                name = bound.get("skill_name") or skill
                if scope in COMPATIBLE_SCOPES and not (
                        scope == "repo" and owner and repo_key and owner != repo_key):
                    return _result(
                        node, expected_scope, ok=True, skill=name,
                        skill_id=skill_id, actual_scope=scope,
                        source="skill_id", owner_id=owner,
                        reason=(f"节点显式绑定 skill_id={skill_id}"
                                f"（scope={scope or '-'}），与场景 scope 兼容"))
                if scope == "user":
                    return _result(
                        node, expected_scope, ok=True, skill=name,
                        skill_id=skill_id, actual_scope="user",
                        source="skill_id", owner_id=owner,
                        reason=(f"节点显式绑定个人技能 skill_id={skill_id}"
                                f"（scope=user，owner={owner or '-'}）：场景全仓共享，"
                                f"其他成员触发时也会执行该个人技能，技能停用/删除后派发"
                                f"将失败；长期共享请改用仓库级技能"))
                if scope == "repo":
                    reason = (
                        f"技能 '{name}' 归属仓库 '{owner}' 与场景仓库 "
                        f"'{repo_key}' 不一致（技能 scope=repo，场景 scope={expected_scope}），"
                        f"保存/派发均会阻断（scene={scene_id or '-'}，node={node_tag or '-'}）")
                else:
                    reason = _scope_mismatch_reason(
                        name, scope or "user", expected_scope, node_tag, scene_id)
                return _mismatch(node, expected_scope, name, scope,
                                 skill_id=skill_id, owner_id=owner,
                                 source="skill_id", reason=reason,
                                 repo_key=repo_key)
            log.warning(
                f"scene_skill_scope: skill_id={skill_id} invalid/inactive "
                f"(scene={scene_id or '-'} node={node_tag or '-'}), "
                f"fallback to name resolution")
            if not skill:
                return _mismatch(
                    node, expected_scope, "", "", skill_id=skill_id,
                    source="invalid_skill_id",
                    reason=(f"节点绑定 skill_id={skill_id} 已失效且无技能名，"
                            f"无法解析技能 scope"),
                    repo_key=repo_key)

        info = _get_scope_info_cached(skill, repo_key, cache)
        if info.get("found") and info.get("matched"):
            return _result(
                node, expected_scope, ok=True, skill=skill,
                skill_id=info.get("skill_id") or 0,
                actual_scope=info.get("scope") or "",
                owner_id=info.get("owner_id") or "",
                source="name",
                reason=f"技能 '{skill}' scope 与场景 scope 兼容")
        if info.get("found"):
            actual_scope = info.get("scope") or "user"
            _owner = info.get("owner_id") or ""
            if actual_scope == "user" and owner_available(
                    _owner, repo_key, scene_id, operator_id, cache=cache):
                return _result(
                    node, expected_scope, ok=True, skill=skill,
                    skill_id=info.get("skill_id") or 0,
                    actual_scope="user", owner_id=_owner,
                    source="name_user_owner",
                    reason=(f"技能 '{skill}' 为个人技能（scope=user，owner={_owner}），"
                            f"owner 对当前仓库属主/操作者可用，按显式绑定放行；"
                            f"场景全仓共享，其他成员触发时也会执行该个人技能，"
                            f"技能停用/删除后派发将失败；长期共享请改用仓库级技能"))
            return _mismatch(
                node, expected_scope, skill, actual_scope,
                skill_id=info.get("skill_id") or 0,
                owner_id=info.get("owner_id") or "",
                source="name",
                reason=_scope_mismatch_reason(
                    skill, actual_scope, expected_scope, node_tag, scene_id),
                repo_key=repo_key)
        return _result(
            node, expected_scope, ok=True, skill=skill, source="unresolved",
            reason=(f"技能 '{skill}' 不在 skill 表（官方内置包形态），"
                    f"按存量兼容放行"))
    except Exception as e:
        policy = on_error
        if on_transient in ERROR_POLICIES and is_transient_db_error(e):
            policy = on_transient
        from src.kernel.scene_skill_scope_metrics import record_db_error
        record_db_error(policy)
        log.warning(
            f"scene_skill_scope: lookup failed (policy={policy}, "
            f"scene={scene_id or '-'} node={node_tag or '-'} skill={skill or skill_id}): {e}")
        if policy == "allow":
            return _result(
                node, expected_scope, ok=True, skill=skill, skill_id=skill_id,
                source="db_error",
                reason=f"技能 scope 查询异常，按显式降级放行：{e}")
        return _mismatch(
            node, expected_scope, skill, "", skill_id=skill_id,
            source="db_error",
            reason=f"技能 scope 查询异常，按 fail-closed 拒绝：{e}",
            repo_key=repo_key)
