from __future__ import annotations

import enum
from dataclasses import dataclass


class Scene(str, enum.Enum):

    GIT_CREDENTIAL = "git_credential"
    PROJECT_INFO = "project_info"
    ISSUE_OP = "issue_op"
    SKILL_UPLOAD = "skill_upload"
    TASK_NOTIFY = "task_notify"
    TASK_ACCESS = "task_access"
    EVENT_STREAM = "event_stream"
    DISPATCH = "dispatch"


@dataclass(frozen=True)
class ScenePolicy:

    scope: str
    credential_source: str
    allow_cross_repo: bool = False
    allow_pseudo_scope: bool = False
    allow_authorized_repos: bool = False
    legacy_unbound_ok: bool = False
    require_same_provider: bool = False
    code_pseudo: str = "SESSION_NOT_REPO_BOUND"
    code_mismatch: str = "REPO_SCOPE_MISMATCH"
    code_cross: str = "CROSS_REPO_DENIED"
    code_cross_not_linked: str = "CROSS_REPO_NOT_LINKED"
    code_provider: str = "PROVIDER_SCOPE_MISMATCH"


SCENE_POLICIES: dict[Scene, ScenePolicy] = {
    Scene.GIT_CREDENTIAL: ScenePolicy(
        scope="repo_bound", credential_source="explicit_rc_first",
        require_same_provider=True,
        allow_authorized_repos=True,
        legacy_unbound_ok=True),
    Scene.PROJECT_INFO: ScenePolicy(scope="repo_bound", credential_source="none",
                                    legacy_unbound_ok=True),
    Scene.ISSUE_OP: ScenePolicy(scope="repo_bound", credential_source="resolver_chain"),
    Scene.SKILL_UPLOAD: ScenePolicy(scope="repo_bound", credential_source="none"),
    Scene.EVENT_STREAM: ScenePolicy(scope="repo_bound", credential_source="none"),
    Scene.TASK_NOTIFY: ScenePolicy(scope="task_plane", credential_source="none",
                                    allow_cross_repo=True, allow_pseudo_scope=True),
    Scene.TASK_ACCESS: ScenePolicy(scope="repo_bound", credential_source="none"),
    Scene.DISPATCH: ScenePolicy(scope="task_plane", credential_source="none",
                                 allow_cross_repo=True, allow_pseudo_scope=True),
}


@dataclass(frozen=True)
class Decision:

    ok: bool
    code: str = ""
    message: str = ""
    cross_repo: bool = False
    pseudo_scope: bool = False
    linked_repo: bool = False
    authorized_scope: str = ""
    missing: tuple = ()


def is_pseudo_scope(repo_key: str) -> bool:
    rk = str(repo_key or "").strip()
    return (not rk) or rk.startswith("chat:")


def _split(repo_key: str) -> "tuple[str, str]":
    rk = str(repo_key or "").strip()
    if ":" in rk:
        provider, _, rest = rk.partition(":")
        return provider, rest
    return "gitcode", rk


def _norm_repo_key(repo_key: str) -> str:
    provider, rest = _split(repo_key)
    return f"{provider.strip().lower()}:{rest.strip().lower()}"


def _authorized_repo_key(repo_key: str, provider: str = "") -> str:
    provider = (provider or "").strip().lower()
    normalized = str(repo_key or "").strip()
    if provider and ":" not in normalized:
        normalized = f"{provider}:{normalized}"
    return _norm_repo_key(normalized)


def _same_authorized_repo_other_provider(target_norm: str, authorized: dict[str, str],
                                         target_rest: str):
    for rk, scope in authorized.items():
        if rk != target_norm and _split(rk)[1] == target_rest:
            return rk, scope
    return "", ""


def _authorized_repo_entries(authorized_repos) -> "dict[str, str]":
    if isinstance(authorized_repos, dict):
        entries = authorized_repos.items()
    else:
        entries = ((item, "linked_repos") for item in (authorized_repos or ()))
    out: dict[str, str] = {}
    for item, scope in entries:
        if isinstance(item, dict):
            rk = item.get("repo_key") or item.get("repo") or ""
            scope = item.get("scope") or "linked_repos"
        else:
            rk = item or ""
        rk = str(rk).strip()
        if rk:
            out.setdefault(_norm_repo_key(rk), str(scope or "authorized_repo"))
    return out


def decide(scene: Scene, session_repo_key: str, target_repo_key: str, *,
           session_provider: str = "", target_provider: str = "",
           access_check=None, linked_repos=None, authorized_repos=None,
           target_provider_hint: str = "") -> Decision:
    policy = SCENE_POLICIES.get(scene)
    if policy is None:
        return Decision(False, "SCENE_NOT_REGISTERED",
                        f"未登记的调用场景：{scene}")

    target = str(target_repo_key or "").strip()
    t_provider = (target_provider or _split(target)[0]).strip().lower()
    s_provider = (session_provider or _split(session_repo_key)[0]).strip().lower()

    if policy.scope == "service_only":
        return Decision(False, "SESSION_NOT_ALLOWED_FOR_SERVICE",
                        "该接口仅接受内部服务凭据，不接受会话 token")

    raw = str(session_repo_key or "").strip()
    if not raw and policy.legacy_unbound_ok:
        return Decision(True, pseudo_scope=True)

    pseudo = is_pseudo_scope(session_repo_key)
    s_rest = _split(session_repo_key)[1]
    t_rest = _split(target)[1]
    same_repo = (not pseudo) and s_rest == t_rest
    same_provider = (not policy.require_same_provider) or (s_provider == t_provider)

    if same_repo and same_provider:
        return Decision(True)

    if same_repo and not same_provider:
        return Decision(False, policy.code_provider,
                        f"平台不匹配：会话绑定 {s_provider}，目标 {t_provider}")

    if pseudo:
        if not (policy.allow_pseudo_scope and policy.allow_cross_repo):
            return Decision(False, policy.code_pseudo,
                            "会话 token 未绑定仓库作用域（chat/空作用域），"
                            "该场景需要先绑定仓库", pseudo_scope=True)
        if access_check is not None and access_check(target):
            return Decision(True, cross_repo=True, pseudo_scope=True)
        return Decision(False, policy.code_pseudo,
                        "会话 token 未绑定仓库作用域，且当前用户对目标仓无可见权",
                        pseudo_scope=True)

    authorized: dict[str, str] = {}
    if policy.allow_authorized_repos:
        provider_hint = (target_provider_hint or target_provider or
                          session_provider or _split(target)[0])
        for rk, scope in _authorized_repo_entries(linked_repos).items():
            authorized.setdefault(_authorized_repo_key(rk, provider_hint), scope)
        for rk, scope in _authorized_repo_entries(authorized_repos).items():
            authorized.setdefault(_authorized_repo_key(rk, provider_hint), scope)
        target_norm = _norm_repo_key(target)
        if (target_norm in authorized and
                (not policy.require_same_provider or
                 _split(target_norm)[0] == t_provider)):
            scope = authorized[target_norm]
            return Decision(True, cross_repo=True,
                            linked_repo=(scope == "linked_repos"),
                            authorized_scope=scope)
        other_rk, other_scope = _same_authorized_repo_other_provider(
            _norm_repo_key(f"{t_provider}:{t_rest}"), authorized, t_rest)
        if other_rk:
            return Decision(False, policy.code_provider,
                            f"平台不匹配：授权仓库为 {other_rk}，目标 {target}",
                            authorized_scope=other_scope, missing=(other_rk,))

    if policy.allow_cross_repo:
        if access_check is not None and access_check(target):
            return Decision(True, cross_repo=True)
        return Decision(False, policy.code_cross,
                        f"跨仓操作被拒：会话绑定 {session_repo_key}，目标 {target}，"
                        f"且当前用户对目标仓无可见权")
    if policy.allow_authorized_repos:
        return Decision(False, policy.code_cross_not_linked,
                        f"仓库不在授权范围（会话任务需将 {target} 声明为实现仓库或加入场景关联仓库）",
                        authorized_scope="authorized_repos",
                        missing=tuple(sorted(authorized)))
    return Decision(False, policy.code_mismatch,
                    "仓库作用域不匹配")


def credential_source(scene: Scene) -> str:
    policy = SCENE_POLICIES.get(scene)
    return policy.credential_source if policy else "resolver_chain"
