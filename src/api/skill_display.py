"""Shared skill display-name resolution (Issue #980).

场景列表（scenes.py with-pipeline）与 dashboard 此前各自构建
`scope='official'` 的 skill_name → display_name 映射并直接覆盖节点显示名，
导致三档同名技能（official/repo/user，唯一键 UNIQUE(skill_name, scope, owner_id)）
无法区分：节点实际绑定 user/repo 档却显示官方名。

本模块提供共用解析：
- resolve_skill_display_name(skill_name, skill_id, scope, owner_id, repo_key, user_id)
  解析优先级：skill_id 精确命中 → (scope, skill_name) 显式档位 →
  （仅 allow_user=True 时）user(owner=user_id) → repo(owner=repo_key) →
  official 兜底 → skill_name 本身。
  失活技能（is_active=0）视为未命中，沿回退链继续。
- build_skill_display_map(repo_key, user_id, allow_user=False)
  批量版：一次查询全部 active 技能，按上述优先级为每个 skill_name 选定
  display_name，供列表类接口按名批量 enrich（避免 N+1）。

**口径必须与派发侧一致**：``resolve_skill_id`` 默认只认 repo→official
（user 档须显式 ``allow_user=True``），本模块默认同口径，避免「节点实际派发
到 repo 档、列表却显示某人的个人档名字」——这就是 Issue #980 要治的展示/
实际不一致，个人档优先的回退链会重新制造它。
场景列表 / dashboard 的节点展示属仓库级共享配置，一律 ``allow_user=False``。
"""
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
    """按回退链解析技能显示名（Issue #980）。

    优先级：skill_id → (scope, owner_id) 显式档 →（allow_user=True 时）user →
    repo → official → skill_name。任一层只认 is_active=1 的行（失活=未命中，
    继续回退）。skill_name 为空直接返回空串（与既有节点语义一致）。
    默认 allow_user=False：与派发侧 resolve_skill_id 同口径，个人档不参与回退。
    """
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
    """批量构建 skill_name → display_name 映射（与 resolve 同一回退链）。

    单次查询全部 active 技能，Python 侧按（allow_user=True 时）user(匹配 user_id)
    > repo(匹配 repo_key) > official 的优先级为每个 skill_name 选定显示名；
    allow_user=False（默认）时跳过 user 档，与派发侧同口径；display_name 为空回退
    skill_name。他人 user 档/他仓 repo 档（prio=0）不写入映射，无 official 档的
    skill_name 缺省回退 skill_name 本身（与旧 official-only 行为一致，零回归）。
    DB 异常时返回空 dict（调用方按旧语义回退 skill_name）。
    """
    uid = _norm_user_id(user_id)
    skill_map: dict = {}
    try:
        rows = runtime_public.skill_active_display_rows_any()
    except Exception as exc:
        logger.debug("build_skill_display_map query failed, fallback to empty map: %s", exc)
        return {}
    # 优先级打分：3=user(本上下文) 2=repo(本上下文) 1=official 0=不相关档
    # prio=0（他人 user 档/他仓 repo 档）不写入映射：否则无 official 档的
    # skill_name 会被显示成他人档位的 display_name，破坏零回归（旧
    # official-only 映射下该名称回退显示 skill_name 本身）。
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
    """节点级共用分支：有 skill_id 走精确解析，否则查批量映射兜底（Issue #980）。

    scenes / dashboard 两路由的 `_sid → resolve : map.get` 分支统一收敛到这里，
    避免两处重复同一优先级逻辑。
    """
    if not skill_name:
        return ""
    if skill_id:
        return resolve_skill_display_name(
            skill_name, skill_id=int(skill_id), repo_key=repo_key, user_id=user_id,
            allow_user=allow_user)
    return display_map.get(skill_name, skill_name)
