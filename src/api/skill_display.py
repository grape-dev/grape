import logging

from src.domains.runtime import public as runtime_public

logger = logging.getLogger(__name__)


def _norm_user_id(user_id) -> str:
    if user_id is None:
        return ""
    return str(user_id)


def _pick_display(display_name: str, skill_name: str) -> str:
    return display_name or skill_name


def resolve_skill_display_name(skill_name: str, skill_id: int = 0,
                               scope: str = "", owner_id: str = "",
                               repo_key: str = "", user_id=None,
                               allow_user: bool = False) -> str:
    if not skill_name:
        return ""
    uid = _norm_user_id(user_id)
    try:
        if skill_id:
            name = runtime_public.skill_display_name_by_id_any(skill_id)
            if name is not None:
                return _pick_display(name, skill_name)
        if scope:
            name = runtime_public.skill_display_name_by_scope_any(skill_name, scope, owner_id)
            if name is not None:
                return _pick_display(name, skill_name)
        if allow_user and uid:
            name = runtime_public.skill_display_name_by_scope_any(skill_name, "user", uid)
            if name is not None:
                return _pick_display(name, skill_name)
        if repo_key:
            name = runtime_public.skill_display_name_by_scope_any(skill_name, "repo", repo_key)
            if name is not None:
                return _pick_display(name, skill_name)
        official = runtime_public.skill_display_name_official_any(skill_name)
        if official:
            return official
    except Exception as exc:
        logger.warning("resolve_skill_display_name failed for %r, fallback to skill_name: %s", skill_name, exc)
    return skill_name


def build_skill_display_map(repo_key: str = "", user_id=None,
                            allow_user: bool = False) -> dict:
    uid = _norm_user_id(user_id)
    skill_map: dict = {}
    try:
        rows = runtime_public.skill_active_display_rows_any()
    except Exception as exc:
        logger.debug("build_skill_display_map query failed, fallback to empty map: %s", exc)
        return {}
    best: dict = {}
    for skill_name, display_name, scope, owner_id in rows:
        if scope == "user" and allow_user and uid and owner_id == uid:
            prio = 3
        elif scope == "repo" and repo_key and owner_id == repo_key:
            prio = 2
        elif scope == "official":
            prio = 1
        else:
            continue
        if skill_name not in best or prio > best[skill_name][0]:
            best[skill_name] = (prio, _pick_display(display_name, skill_name))
    return {name: val[1] for name, val in best.items()}


def resolve_node_skill_display(skill_name: str, skill_id, display_map: dict,
                               repo_key: str = "", user_id=None,
                               allow_user: bool = False) -> str:
    if not skill_name:
        return ""
    if skill_id:
        return resolve_skill_display_name(
            skill_name, skill_id=int(skill_id), repo_key=repo_key, user_id=user_id,
            allow_user=allow_user)
    return display_map.get(skill_name, skill_name)
