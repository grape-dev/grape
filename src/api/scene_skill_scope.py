"""Issue #1758: single authoritative judge for scene-node skill scope.

Every entry point that decides whether a scene node may reference a skill
(save/apply precheck, read-only audit, dispatch gate, scene precheck, scene
detail) MUST call :func:`evaluate`.  No other module may re-implement the
skill_id / name resolution, scope comparison or error policy.

Fixed rule (Issue #1722 / #1758 / #4041 / #5187):
    Name-based resolution in a repo-scoped scene MUST NOT implicitly fall back
    to an arbitrary ``user``-scope skill.  Two explicit channels are allowed:
    (a) a node that explicitly carries a valid ``skill_id`` whose row is a
    ``user``-scope skill (#4041); (b) an explicitly named ``user``-scope skill
    whose owner is available to the current operator / repo owner / scene owner
    (#5187, ``owner_available``).  Generic name resolution that hits a personal
    skill without such ownership evidence stays rejected.  The "whole repo
    shares a personal asset" risk is surfaced by the frontend either way.

Error policy: lookups default to fail-closed.  A caller that must stay
available during a database hiccup may explicitly pass ``on_error="allow"``
(the degradation is logged and reflected in ``source == "db_error"``).
Issue #6795 adds ``on_transient``: a per-call override applied only when the
exception is a transient db-lock timeout (:func:`is_transient_db_error`), so
dispatch entries can ride out lock jitter without loosening the policy for
genuine database failures.  Every db_error outcome is counted in
``grape_scene_skill_scope_db_error_total{policy}``.
"""
from src.kernel.config import log

SCENE_SCOPE_REPO = "repo"
COMPATIBLE_SCOPES = ("repo", "official")
DEFAULT_ERROR_POLICY = "deny"
ERROR_POLICIES = ("deny", "allow")

#: 派发侧 scope 不匹配的处置策略（Issue #6499）。
#: ``deny`` 默认仍阻断派发；``warn`` 降级为一次性告警后放行；``allow`` 直接放行。
SCOPE_MISMATCH_POLICIES = ("deny", "warn", "allow")
DEFAULT_SCOPE_MISMATCH_POLICY = "deny"


TRANSIENT_DB_LOCK_MARKERS = ("db_lock acquire timed out", "database is locked",
                             "database is busy")


def is_transient_db_error(exc: BaseException) -> bool:
    """查询异常是否为 db_lock 锁超时类瞬时可用性异常（Issue #6795）。

    锁超时只说明本轮查询没拿到进程级 ``db_lock``（如长持锁任务把预算耗尽），
    不是技能/场景配置冲突：``LockAcquireTimeout``、消息含锁超时标记、或
    sqlite 的 locked/busy 同类瞬时争用均归瞬时。其余异常（连接损坏、缺表等）
    返回 False，维持各自入口的 fail-closed 口径。
    """
    try:
        from src.kernel.db_lock_metrics import LockAcquireTimeout
        if isinstance(exc, LockAcquireTimeout):
            return True
    except Exception:  # pragma: no cover - kernel 不可导入时按消息兜底
        pass
    msg = str(exc)
    return any(marker in msg for marker in TRANSIENT_DB_LOCK_MARKERS)


def _env_error_policy() -> str:
    """入口未显式传 on_error 时的默认策略（Issue #1758 复审：给运维留一个降级开关）。

    `GRAPE_SCENE_SCOPE_ON_ERROR=allow` 时，技能 scope 查询异常按放行处理（记日志 +
    source=db_error），用于 DB 故障期间避免整仓派发被 fail-closed 打死；默认仍是 deny。
    """
    import os
    value = (os.environ.get("GRAPE_SCENE_SCOPE_ON_ERROR") or "").strip().lower()
    return value if value in ERROR_POLICIES else DEFAULT_ERROR_POLICY


def scope_mismatch_policy() -> str:
    """派发侧 scope 不匹配的处置策略（Issue #6499）。

    ``GRAPE_SKILL_SCOPE_ON_MISMATCH=warn|allow`` 时由平台运维（进程级开关）显式
    降级，未配置时保持 ``deny``（硬阻断），与保存侧的默认口径一致。该开关作用于
    本进程内的全部仓库/场景，是平台侧授权而非单场景 owner 授权；A2A 显式引用
    user 技能还须随单携带 owner id（见 a2a_skill_selection）。
    """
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
        # Issue #6499：反查仓库供一键修复提示拼出可执行的 convert 调用。
        "repo_key": repo_key or "",
        # Issue #4041：detail/scope_check 统一投影，供前端渲染「个人技能·所有者」徽标。
        "skill_scope": _actual,
        "owner": _owner,
        "is_user_skill": _actual == "user",
        # Issue #3788：只对 None 回退 repo —— 无场景分支的 expected_scope="" 必须
        # 原样透传（否则「无场景」又会被显示成 repo 场景，决策来源不可区分）。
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
    """账号 id 归一（复用 ``scene_owner_uid.normalize_uid``，Issue #5187 复审去重）。"""
    from src.domains.runtime.scene_owner_uid import normalize_uid
    return normalize_uid(value)


def repo_owner_uid(repo_key: str) -> str:
    """repo_key 的属主账号 id（owner 名 → grape_accounts.id），解析不到返回空。

    Issue #5187 复审：公开导出（``repo_owner_uid``），供 mgmt 保存链与存量回填
    脚本复用，避免以私有名跨层 import。
    """
    if not repo_key:
        return ""
    try:
        from src.kernel.repo_key import parse_repo_key
        _provider, owner, _repo = parse_repo_key(repo_key) or ("", "", "")
        if not owner:
            return ""
        from src.domains.mgmt.public import account_id_by_username_ci_any
        return _norm_uid(account_id_by_username_ci_any(owner))
    except Exception as e:  # noqa: BLE001 - 属主解析失败不阻断判定（按不可用处理）
        log.info(f"scene_skill_scope: repo owner uid resolve failed ({repo_key}): {e}")
        return ""


def _scene_owner_uid(repo_key: str, scene_id: str) -> str:
    """场景归属账号 id（created_by/user_id），解析不到返回空。"""
    if not scene_id:
        return ""
    try:
        from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid
        return _norm_uid(resolve_scene_owner_uid(repo_key or "", scene_id))
    except Exception as e:  # noqa: BLE001 - 场景归属解析失败按不可用处理
        log.info(f"scene_skill_scope: scene owner uid resolve failed "
                 f"(scene={scene_id}): {e}")
        return ""


def _cached_owner_candidate(kind: str, repo_key: str, scene_id: str,
                            cache: dict | None) -> str:
    """身份候选解析并复用 ``evaluate`` 的 cache（Issue #5187 复审）。

    scenes 列表/场景详情路径上 N 场景 × M 节点共用同一 cache，仓库属主只查
    一次、场景归属每场景一次，避免每个节点都打身份查询。
    """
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
    """user 档技能 owner 是否「对当前仓库属主/操作者可用」（Issue #5187）。

    显式绑定放行的唯一依据：技能 owner 等于当前操作者、仓库属主或场景归属账号之一。
    解析不到 owner 一律不可用，保持 fail-closed（不会因身份查询失败误放行）。
    ``cache`` 传入 ``evaluate`` 的同一缓存时，仓库属主/场景归属查询在单次请求
    内复用，列表路径不再按节点重复查身份（Issue #5187 复审性能项）。
    """
    owner = _norm_uid(owner_id)
    if not owner:
        return False
    candidates = {_norm_uid(operator_id),
                  _cached_owner_candidate("repo_owner", repo_key, "", cache),
                  _cached_owner_candidate("scene_owner", repo_key, scene_id, cache)}
    candidates.discard("")
    return owner in candidates


def skill_agent_type_by_name(skill_name: str, repo_key: str = "") -> str:
    """Return the skill's agent_type (read-only, used for rebind suggestions)."""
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
    # limit=5 取值依据（MR !1145 Critical-3）：400 响应体里给「可直接改绑的去向」，
    # 5 条覆盖同 agent_type 下 repo 优先 + 官方兜底的常见组合，再多前端展示反而不可选。
    """List repo/official skills a conflicting user skill can be rebound to.

    Read-only guidance only; never mutates the scene or skill table.
    """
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
    """Human-readable re-bind guidance shared by save precheck and dispatch."""
    names = ", ".join(
        f"{c.get('skill_name')}({c.get('scope')})"
        for c in (candidates or []) if isinstance(c, dict))
    return f"可改绑为：{names}" if names else fallback


# Issue #6249：场景 scope ↔ 引用技能 scope 一致性校验的结构化产出。
# 保存/更新入口与派发前置校验共用本模块的根因标记与修复路径，避免两处各写
# 一套文案导致口径漂移。
ROOT_CAUSE_SCOPE_MISMATCH = "scope_mismatch"
ROOT_CAUSE_LOOKUP_ERROR = "scope_lookup_error"
ROOT_CAUSE_INVALID_SKILL = "skill_invalid"
ROOT_CAUSE_UNRESOLVED = "skill_unresolved"
ROOT_CAUSE_DENIED = "skill_scope_denied"


def should_degrade_skill_scope_mismatch(result: dict | None) -> bool:
    """派发侧 scope 不匹配是否降级放行（Issue #6499）。

    仅当策略为 ``warn``/``allow`` 且根因确为 ``scope_mismatch`` 时返回 True；
    环境类失败（db_error 等）不受该开关影响，仍按 fail-closed 阻断。
    """
    if scope_mismatch_policy() == "deny":
        return False
    return failure_root_cause(result) == ROOT_CAUSE_SCOPE_MISMATCH


def failure_root_cause(result: dict | None) -> str:
    """把判官结论归一为 failed 留痕的根因标记（Issue #6249）。

    ``scope_mismatch`` 只在技能与场景 scope 实际冲突时返回；DB 查询异常 /
    skill_id 失效 / 官方包未登记各有独立根因，便于与环境类失败区分。
    """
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
    """给出一条及以上可执行修复路径（Issue #6249，返回永不为空）。"""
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
        # 查询类失败：技能表本身查不到，给出改绑/上传建议会误导运维。
        return [f"检查数据库连接与技能 scope 查询是否可用后重试"
                f"（node={node or '-'}，skill={skill or '-'}）"]
    if actual == "user" and skill_id:
        # Issue #6499：一键修复——把个人技能复制为同名仓库级技能（生成新 skill_id，
        # 源个人技能保留），供保存侧拦截与存量体检复用同一修复动作。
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
    """单节点一致性判决投影；``ok`` 时返回 None（供聚合器过滤）。"""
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
    """场景级一致性校验（Issue #6249）：场景 scope 与其引用技能 scope。

    保存/更新与派发前置共用同一判官（:func:`evaluate`）。``ok=False`` 时返回
    ``root_cause``、至少一条 ``repair_paths`` 与逐节点 ``violations``（含改绑候选）。
    """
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
    """「无场景绑定」判定结果（Issue #3788）：策略不适用，按 session 档位放行。

    仅在调用方**显式**传 ``scene_scope=None`` 时进入（派发侧确认 Issue 未绑定任何
    场景）。best-effort 记录技能实际档位供事件中心/日志观测；解析失败不影响放行
    结论——无场景时「repo 级场景不可引用 user 技能」这条策略本就不适用。
    """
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
    """Judge whether a scene node may reference its skill under scene scope.

    Returns ``{ok, skill, skill_id, actual_scope, skill_scope, owner,
    is_user_skill, expected_scope, reason, source, owner_id, node_id,
    node_tag, rebind_candidates}``.  ``skill_scope``/``owner``/
    ``is_user_skill`` are the projection consumed by detail and scene
    targets (Issue #4041).

    ``source`` records the decision provenance: ``empty`` / ``disabled`` /
    ``skill_id`` / ``name`` / ``name_user_owner`` / ``unresolved`` /
    ``db_error`` / ``invalid_skill_id`` / ``no_scene``.

    Issue #5187 explicit-binding rule: a scene node that explicitly names a
    ``user``-scope skill is allowed when that skill's owner is available to the
    current repo owner / operator / scene owner (``owner_available``).  This is
    the "explicit binding" channel; generic name resolution that hits a personal
    skill without such ownership evidence stays rejected (``source="name"``).
    The explicit ``skill_id`` channel keeps the Issue #4041 allow rule.

    Issue #3788「无场景」语义载体：**仅** ``scene_scope is None``（派发侧显式入参）
    表示「Issue 未绑定任何场景」→ 不做 repo→user 拦截，返回 ``ok=True``、
    ``expected_scope=""``、``source="no_scene"``。``""`` 与缺省仍回落
    ``SCENE_SCOPE_REPO``：保存/体检/详情/预检四个入口不传该入参，其 fail-closed
    口径（#1722/#1758）因此零改动，也不会被静默关闭。

    Issue #6795 瞬时降级通道：``on_transient``（取值同 ``ERROR_POLICIES``，
    空/非法回落 ``on_error``）仅在异常被判为 db_lock 锁超时类瞬时异常
    （:func:`is_transient_db_error`）时生效——派发入口传 ``allow`` 即可在
    DB 抖动期放行（``source="db_error"``），其余异常与真实 scope 冲突的
    deny 语义不变。异常一律计数（按生效策略）。
    """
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
                    # Issue #4041：显式 skill_id（有效行）是唯一放行个人技能的通道；
                    # 按名解析仍然拒绝（见下方名分支），不会隐式落到 user 档。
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
                # Issue #5187：显式绑定且 owner 对当前仓库属主/操作者可用 → 放行，
                # 与 skill_id 通道（#4041）同口径；保留全仓共享风险说明。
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
        # Issue #6795：锁超时类瞬时异常可用 on_transient 单独降级（空/非法回落
        # on_error）；db_error 无论 deny/allow 都计数（grape_scene_skill_scope_
        # db_error_total{policy}），替代仅 WARNING 刷屏的可观测缺口。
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