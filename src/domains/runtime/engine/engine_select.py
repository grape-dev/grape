
import os

import json

import logging

import random

import threading

import time as _time

import threading

from src.kernel.host_identity import engine_host
from src.kernel.config import CONFIG_DIR, log
from src.kernel.session_manager import db
from src.kernel.repo_key import repo_key_in_params
from src.kernel.org_scope import normalize_org_id
from src.domains.runtime.engine.agent_tags import load_engine_tags

_ENGINE_SELECTION_PATH = os.path.join(CONFIG_DIR, "engine-selection.json")

# resolve_local_engine 结果缓存（30s TTL）——避免每条飞书消息都查 DB agent_runtimes 表
_resolve_local_cache: dict = {}

_RESOLVE_LOCAL_TTL = 30.0

# 远端引擎心跳超时阈值（秒）：last_seen_at 超过此值视为死引擎（AI DevSpace 被删后残留 runtime）。
# 与 service.py _RUNTIME_STALE_SECONDS 保持一致。
_RUNTIME_STALE_SECONDS = int(os.environ.get("RUNTIME_STALE_SECONDS", "100"))

# 默认优先级档位（小=高优先）
_PRIO_REPO = 10

_PRIO_GLOBAL = 50

_PRIO_LOCAL = 90

# ===== Issue #658 修订（2026-11-03 用户裁定）：引擎角色不按类型默认映射 =====
# 撤销 opencode/codearts/hermes 的类型刻板映射——引擎能力与引擎类型无关。
# （类型默认映射曾把 hermes 锁在 vod/chat/sre、opencode 锁在 coding/issue/qa，
# 误伤跨类型绑定的合法场景；保留显式声明轨，默认口径 = 不限。）
_DEFAULT_ENGINE_ROLE_TAGS: dict = {}

# 已知节点角色全集（认领侧守卫仅对角色类 pool_tag 生效；自定义路由 tag 如 "b520tag"
# 不是角色，不受角色硬过滤约束）。Issue #955：节点 id 即角色名（agent_type），
# 场景写侧/读侧统一引用该公开常量做枚举校验与 id 优先匹配（避免各模块重复定义漂移）。
KNOWN_AGENT_ROLES = {"coding", "issue", "qa", "vod", "chat", "sre"}

# 兼容别名（既有内部引用保留；外部模块请使用 KNOWN_AGENT_ROLES）
_KNOWN_AGENT_ROLES = KNOWN_AGENT_ROLES

def node_agent_role(node) -> str:
    if not isinstance(node, dict):
        return ""
    return (node.get("id") or node.get("tag") or "").strip()

def node_matches_agent_role(node, role) -> bool:
    if not isinstance(node, dict) or not role:
        return False
    return node.get("id") == role or node.get("tag") == role

# Issue #1208：engine: 维度值域（引擎类型名）。v2 审查整改：不再硬编码固定集合，
# 动态查 agent_runtimes DISTINCT name（已注册引擎类型即为合法值域，扩容免改代码）；
# 查询异常或空结果回退默认已知类型集（保证 L1 校验永不失效）。
_DEFAULT_ENGINE_TYPES = ("opencode", "hermes", "codearts", "codex")


def known_engine_types() -> list:
    try:
        db, lock = _db()
        with lock:
            c = db.cursor()
            c.execute("SELECT DISTINCT name FROM agent_runtimes WHERE name IS NOT NULL AND name!=''")
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"known_engine_types: dynamic query failed, fallback to defaults: {e}")
        rows = []
    names = {str(r[0]).strip().lower() for r in rows if str(r[0] or "").strip()}
    return sorted(names) if names else sorted(_DEFAULT_ENGINE_TYPES)



def _selector_match(selector: dict, engine_tags: set) -> bool:
    if not selector:
        return True
    tags = selector.get("tags") if isinstance(selector, dict) else None
    if not isinstance(tags, list):
        return True
    groups = {}
    for tag in tags:
        if not isinstance(tag, str):
            continue
        _t = tag.strip().lower()
        if not _t:
            continue
        p, _, v = _t.partition(":")
        groups.setdefault(p, set()).add(f"{p}:{v}" if _t != p else _t)
    for _, wanted in groups.items():
        if not (wanted & {str(t or "").strip().lower() for t in (engine_tags or set())}):
            return False
    return True


def get_scene_engine_selector(scene_id: str, agent_type: str, repo_key: str = "",
                              user_id: int = 0) -> dict | None:
    try:
        from src.api.pipeline_config import get_pipeline_config
        cfg = get_pipeline_config(scene_id, repo_key=repo_key)
    except Exception as e:
        log.warning(f"get_scene_engine_selector: scene query failed: {e}")
        return None
    if not cfg or cfg.get("fallback"):
        return None
    for n in cfg.get("nodes") or []:
        if n.get("tag") == agent_type:
            sel = n.get("engine_selector")
            return sel if isinstance(sel, dict) and sel.get("tags") else None
    return None


def get_scene_engine_uids(scene_id: str, agent_type: str, repo_key: str = "",
                          user_id: int = 0) -> list:
    try:
        from src.api.pipeline_config import get_scene_engine_binding
        return get_scene_engine_binding(scene_id, agent_type,
                                        repo_key=repo_key, user_id=user_id).get("engine_uids") or []
    except Exception as e:
        log.warning(f"get_scene_engine_uids: scene query failed: {e}")
        return []


def resolve_redispatch_pool(*, scene_authoritative: bool, scene_engine_ids,
                            scene_selector: dict | None,
                            snapshot_engine_ids: str = "",
                            snapshot_selector: str = "") -> tuple:
    import json as _json
    if scene_authoritative:
        # O-1（QA 架构守护第 3 轮）：selector 判定必须早于「绑定全灭」短路。SRE 场景在
        # engine_runtime_ids/uids 皆空时 get_scene_pool_engine_ids 恒返回 None（不广播，
        # Q2 裁定），若先短路 None，则配了「按标签」的 SRE 场景重派会被判成「引擎全部离线」
        # 并 409——与首次派发 `_scene_pool_gate` 的 selector 优先口径相反（selector 模式本就
        # 不依赖 id 池）。绑定全灭只在 selector 模式不成立时才 fail-closed。
        #
        # 判据与 `_scene_pool_gate`（event_pipeline.py:3824 `sel and (sel.get("tags") or [])`）
        # 逐字一致：`{"tags": []}` 不是 selector 模式（dict 真值判定会把它当 selector，从而丢掉
        # 同节点的 id/uid 绑定，与派发侧口径相反）。
        if scene_selector and (scene_selector.get("tags") or []):
            return "", _json.dumps(scene_selector, ensure_ascii=False)
        if scene_engine_ids is None:
            return None, ""
        return (scene_engine_ids or ""), ""
    ids = (snapshot_engine_ids or "").strip()
    if ids and ids != "[]":
        return snapshot_engine_ids, ""
    return (snapshot_engine_ids or ""), (snapshot_selector or "")


def _all_engines_snapshot() -> list:
    db, lock = _db()
    with lock:
        c = db.cursor()
        try:
            c.execute(
                "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, "
                "r.last_seen_at, COALESCE(r.scope,'global'), COALESCE(r.owner_id,''), "
                "COALESCE(r.role_tags,''), COALESCE(rc.scope,''), COALESCE(rc.owner_id,'') "
                "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                "ORDER BY r.id")
            rows = c.fetchall()
        except Exception as e:
            # 旧库/精简测试 schema 缺 runtime_credentials：退回镜像列（不阻断候选集）
            log.warning(f"_all_engines_snapshot credential join failed, fallback to mirror columns: {e}")
            try:
                c.execute(
                    "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, "
                    "r.last_seen_at, COALESCE(r.scope,'global'), COALESCE(r.owner_id,''), "
                    "COALESCE(r.role_tags,'') FROM agent_runtimes r ORDER BY r.id")
                rows = [tuple(r) + ("", "") for r in c.fetchall()]
            except Exception as e2:
                log.warning(f"_all_engines_snapshot failed: {e2}")
                return []
    out = [{"runtime_id": r[0], "name": r[1] or "", "status": r[2] or "offline",
            "healthy": bool(r[3]), "installed": bool(r[4]), "credential_id": r[5] or 0,
            "last_seen_at": r[6] or "", "scope": (r[10] or r[7] or "global"),
            "owner_id": (r[11] or r[8] or ""),
            "role_tags": r[9] or ""} for r in rows]
    # Issue #5294：开关开启后本机直连行（credential_id=0）不进入任何候选底表——
    # 场景引擎候选、命中预览、派发池都以本快照为底，此处分层过滤后下游零本机引擎。
    # 判定在列表外取一次，避免逐成员重复读配置文件（快照是列表/派发热路径）。
    if disable_recognize_local_engine():
        out = [m for m in out if not is_local_direct_member(m)]
    return out


def _selector_scope_blocks(m: dict, repo_key: str = "", user_id: int = 0) -> bool:
    if (m.get("credential_id") or 0) == 0:
        return False
    scope = (m.get("scope") or "global").strip().lower()
    if scope == "global":
        return False
    owner = str(m.get("owner_id") or "").strip()
    if not owner:
        return False
    if scope == "user":
        if not user_id:
            return False
        try:
            return int(owner) != int(user_id)
        except (TypeError, ValueError):
            return owner != str(user_id)
    if scope == "repo":
        if not repo_key:
            return False
        # 与 claim_by_tag 的 repo 档 SQL 逐字同源（service.py 2090 起：owner_id /
        # gitcode:owner_id / github:owner_id 三精确候选）。去前缀归一比较会在
        # 「owner 自带平台前缀」「跨平台同 owner/repo」两种形态下比 claim 宽松
        # （QA 架构守护 I-2 指出的 fail-open 残留），故此处按三候选集合判定。
        return repo_key not in (owner, f"gitcode:{owner}", f"github:{owner}")
    return False


def selector_candidate_engines(selector: dict, agent_type: str,
                               repo_key: str = "", user_id: int = 0) -> tuple:
    members = _all_engines_snapshot()
    if not selector or not (selector.get("tags") or []):
        return [], []
    db, lock = _db()
    matched, dropped = [], []
    with lock:
        c = db.cursor()
        for m in members:
            rid = m["runtime_id"]
            tags = load_engine_tags(c, rid)
            if not _selector_match(selector, tags):
                dropped.append({"runtime_id": rid, "name": m["name"], "reason": "selector"})
                continue
            # #658 角色硬守卫（selector 命中后叠加：角色六词不进 selector，防双入口漂移 D8）
            # Issue #3396：口径统一到 engine_capabilities（与派发/认领同一把尺子，UI 勾选即生效）；
            # 空标签 fail-closed（A7），role_tags 注册声明不再参与守卫判定（A4）。
            if is_agent_role(agent_type) and not engine_allows_role(rid, agent_type):
                dropped.append({"runtime_id": rid, "name": m["name"], "reason": "role"})
                continue
            if not _health_ok(m):
                why = "offline" if (m.get("status") or "") != "online" else "stale"
                dropped.append({"runtime_id": rid, "name": m["name"], "reason": why})
                continue
            # 第 ⑥ 级 scope 隔离（claim_by_tag 同尺）：别人的 user 档引擎、别的仓库的
            # repo 档引擎永远认领不到本场景任务，不能算命中（徽章/入队门禁同源）。
            if _selector_scope_blocks(m, repo_key=repo_key, user_id=user_id):
                dropped.append({"runtime_id": rid, "name": m["name"], "reason": "scope"})
                continue
            # 能力行匹配（claim 第 1 级同款：精确 tag OR 'all'；tags 已含平铺行）
            if agent_type and agent_type not in tags and "all" not in tags:
                dropped.append({"runtime_id": rid, "name": m["name"], "reason": "capability"})
                continue
            matched.append(m)
    return matched, dropped


def selector_enqueue_failure_reason(selector: dict, agent_type: str,
                                    repo_key: str = "", user_id: int = 0) -> str:
    matched, dropped = selector_candidate_engines(selector, agent_type,
                                                  repo_key=repo_key, user_id=user_id)
    if matched:
        return ""
    tags = ", ".join(str(t) for t in ((selector or {}).get("tags") or []))
    # 瞬时死：有引擎带过该标签（selector 匹配通过）但当前全离线/心跳过期——
    # 不下死刑结论；其余（含空库/标签无人携带/角色全排除）→ 配置死，去改场景
    if any(d.get("reason") in ("offline", "stale") for d in dropped):
        return (f"命中标签 [{tags}] 的引擎当前均不在线，可能正在重启——任务暂不入队，"
                f"稍后 redispatch 重试（Issue #1208）")
    return (f"无引擎满足标签 [{tags}]——请检查场景引擎配置（去场景编辑中调整标签，"
            f"Issue #1208）")


def validate_selector_tags(tags, scene_values=None) -> str:
    if not tags:
        return ""
    if not isinstance(tags, list):
        return "engine_selector.tags 必须为字符串数组"
    scope_domain = ["global", "user", "repo"]
    engine_domain = known_engine_types()
    if not scene_values:
        scene_values = ["default"]
    for t in tags:
        if not isinstance(t, str):
            return f"标签 {t!r} 非字符串"
        _t = t.strip()
        if ":" not in _t:
            return f"标签格式错误：{_t!r}（应为 前缀:值 形态，如 scope:repo）"
        if _t != _t.lower() or any(ch.isspace() for ch in _t) or not _t.split(":", 1)[1].strip():
            return (f"标签格式错误：{_t!r}（需全小写、不含空格、冒号后值非空）")
        p, _, v = _t.partition(":")
        v = v.strip()
        if p == "scope":
            if v not in scope_domain:
                return f"scope 值域外：{v}（合法值：{'/'.join(scope_domain)}）"
        elif p == "engine":
            if v not in engine_domain:
                return f"engine 值域外：{v}（合法值：{'/'.join(engine_domain)}）"
        elif p == "scene":
            if v not in [str(x).strip().lower() for x in scene_values]:
                return f"scene 值域外：{v}（合法值：{'/'.join(scene_values)}，动态取自场景市场活跃行）"
        else:
            if p == "label":
                return "label: 维度排期中（Issue #1208 D20），本期不可用"
            return (f"未实现的维度：{p}:（本期仅支持 engine:/scope:/scene:，"
                    f"自定义标签维度未开放）")
    return ""


def is_agent_role(tag: str) -> bool:
    return (tag or "").strip().lower() in KNOWN_AGENT_ROLES

def engine_role_tags(engine_name: str, role_tags_json: str = "") -> list | None:
    raw = (role_tags_json or "").strip()
    if raw:
        try:
            tags = json.loads(raw)
            if isinstance(tags, list):
                tags = [str(t).strip().lower() for t in tags if str(t).strip()]
                if tags:
                    return tags
        except Exception:
            pass
    name = (engine_name or "").strip().lower()
    return _DEFAULT_ENGINE_ROLE_TAGS.get(name)

def engine_capability_tags(runtime_id: int) -> list:
    rid = runtime_id or 0
    if not rid:
        return []
    try:
        rid = int(rid)
    except (TypeError, ValueError):
        return []
    try:
        db, lock = _db()
        with lock:
            c = db.cursor()
            c.execute("SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1", (rid,))
            return [str(r[0] or "").strip().lower() for r in c.fetchall() if str(r[0] or "").strip()]
    except Exception:
        return []


def engine_allows_role(runtime_id: int, agent_type: str) -> bool:
    at = (agent_type or "").strip().lower()
    if not at:
        return True
    tags = engine_capability_tags(runtime_id)
    return at in tags or "all" in tags


def _member_role_tags(m: dict) -> list:
    return engine_capability_tags(m.get("runtime_id") or 0)

def _filter_by_role(members: list[dict], agent_type: str) -> list[dict]:
    at = (agent_type or "").strip().lower()
    if not at or not members:
        return members
    return [m for m in members if engine_allows_role(m.get("runtime_id") or 0, at)]

def _role_no_candidates_detail(members: list[dict], agent_type: str) -> str:
    at = (agent_type or "").strip().lower()
    parts = []
    for m in members:
        roles = _member_role_tags(m)
        parts.append(f"{m.get('name') or '?'}(id={m.get('runtime_id')}):{','.join(roles) or 'none'}")
    return (f"no engine matches agent_type '{at}' by engine_capabilities "
            f"(available engines: {'; '.join(parts) or 'none'})")

def _log_role_no_candidates(stage: str, repo_key: str, agent_type: str, scene_id: str,
                            members: list[dict]) -> None:
    detail = _role_no_candidates_detail(members, agent_type)
    _decision_log(stage, repo_key=repo_key, agent_type=agent_type, scene_id=scene_id,
                  result="role_no_candidates", detail=detail)
    log.error(f"engine_select[{stage}]: {detail}")

_DEFAULT_CFG = {
    "enabled": True,
    "scopes": ["repo", "global", "local"],
    "rule": "order",
    "filters": {"only_online": True, "only_healthy": True, "only_installed": True},
    "local_priority": _PRIO_LOCAL,
    # Issue #653 / #2791 回归复核：场景节点已绑引擎时，候选解析为空（引擎已注销/全部离线）
    # 绝不静默回退全局池——默认严格（存量部署未写该键也是严格模式）。
    "strict_scene_engines": True,
}

def load_engine_selection() -> dict:
    try:
        if os.path.exists(_ENGINE_SELECTION_PATH):
            with open(_ENGINE_SELECTION_PATH, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg = dict(_DEFAULT_CFG)
                cfg.update(data)
                return cfg
    except Exception as e:
        log.warning(f"load_engine_selection failed: {e}")
    return dict(_DEFAULT_CFG)

_DISABLE_LOCAL_ENV = "GRAPE_DISABLE_LOCAL_ENGINE"
_TRUTHY_FLAGS = {"1", "true", "on", "yes", "y"}


def _flag_true(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        # 与文档取值表对齐：仅数字 1 视为真；其余数字（2/-1 等）按无法识别
        # 回落「不关闭」，避免脏数值把开关误开。
        return value == 1
    return str(value if value is not None else "").strip().lower() in _TRUTHY_FLAGS


def disable_recognize_local_engine(cfg: dict | None = None) -> bool:
    if _flag_true(os.environ.get(_DISABLE_LOCAL_ENV)):
        return True
    if cfg is None:
        cfg = load_engine_selection()
    return _flag_true((cfg or {}).get("disable_recognize_local_engine", False))


def local_engine_recognition_enabled(cfg: dict | None = None) -> bool:
    return not disable_recognize_local_engine(cfg)


def is_local_direct_credential(credential_id) -> bool:
    return (credential_id or 0) == 0


def is_local_direct_member(m: dict) -> bool:
    return is_local_direct_credential(m.get("credential_id"))


def hide_local_engine(m: dict, cfg: dict | None = None) -> bool:
    return is_local_direct_member(m) and disable_recognize_local_engine(cfg)


def _norm_repo(repo_key: str) -> str:
    from src.kernel.repo_key import from_repo_key
    return (from_repo_key(repo_key or "") or "").strip()

def engine_name(runtime_id: int) -> str:
    if not runtime_id:
        return ""
    db, lock = _db()
    with lock:
        try:
            c = db.cursor()
            c.execute("SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,))
            row = c.fetchone()
        except Exception:
            return ""
    return row[0] or "" if row else ""

def _db():
    from src.kernel import db_registry
    if db_registry.uses_own_dsn("runtime"):
        conn = db_registry.domain_db("runtime")
        if conn is not None:
            return conn, db_registry.domain_lock("runtime")
    from src.kernel.session_manager import db, db_lock
    return db, db_lock

def _member_scope(m: dict, repo: str) -> str:
    cid = m.get("credential_id") or 0
    if cid == 0:
        return "local"
    if m.get("scope") == "repo":
        from src.kernel.repo_key import from_repo_key
        oid = from_repo_key(m.get("owner_id") or "")
        if oid and oid == repo:
            return "repo"
    return "global"

def _health_ok(m: dict) -> bool:
    from src.domains.runtime.engine.health import engine_health_ok
    return engine_health_ok(
        m.get("credential_id") or 0,
        m.get("status"),
        m.get("healthy"),
        m.get("installed"),
        m.get("last_seen_at"),
        stale_seconds=_RUNTIME_STALE_SECONDS,
    )


def _backend_claimable_map(runtime_ids: list) -> dict | None:
    ids = sorted({int(r) for r in runtime_ids if r})
    if not ids:
        return {}
    db, lock = _db()
    try:
        with lock:
            c = db.cursor()
            ph = ",".join("?" * len(ids))
            c.execute(
                "SELECT id, COALESCE(backend_status,''), COALESCE(circuit_open_until,''), "
                "COALESCE(circuit_half_open,0), COALESCE(session_circuit_until,''), "
                "COALESCE(session_circuit_half_open,0), COALESCE(llm_provider_ok,1), "
                "(SELECT COUNT(*) FROM agent_tasks t WHERE t.runtime_id=agent_runtimes.id "
                " AND t.status IN ('dispatched','running')) "
                "FROM agent_runtimes "
                f"WHERE id IN ({ph})", tuple(ids))
            rows = c.fetchall()
    except Exception as e:
        log.debug(f"_backend_claimable_map failed (fail-open): {e}")
        return None
    from src.domains.runtime.engine.backend_health import claim_eligible
    from src.domains.runtime.engine.session_guard import session_eligible
    now = _time.time()
    return {
        int(r[0]): (claim_eligible(r[1], r[2], r[3], now)
                    and session_eligible(r[4], r[5], r[6], now, active=r[7]))
        for r in rows
    }


def _backend_claimable(members: list[dict]) -> dict | None:
    return _backend_claimable_map([m.get("runtime_id") for m in members])


def _backend_blocked(m: dict, claimable: dict | None) -> bool:
    if claimable is None:
        return False
    _rid = m.get("runtime_id")
    if not _rid:
        return False
    return claimable.get(int(_rid)) is False


def _apply_filters(members: list[dict], cfg: dict) -> list[dict]:
    f = cfg.get("filters") or {}
    _claimable = _backend_claimable(members)
    # Issue #5294：读路径兜底过滤——开关开启时本机直连成员一律退出候选集
    # （无论上游是 query_engines 还是 _engines_by_ids/_engines_by_uids 组装而来）。
    out = []
    for m in members:
        if hide_local_engine(m, cfg):
            continue
        if not m.get("enabled", True):
            continue
        # Issue #3928 R2：degraded / unavailable 在冷却期内不得被派发候选选中，
        # 否则「派发选中、认领拒绝」会空转到 120s stale 判死（spec In-2 池可达性同尺）。
        if _backend_blocked(m, _claimable):
            continue
        if f.get("only_installed") and not m.get("installed"):
            continue
        if f.get("only_healthy") and not m.get("healthy"):
            continue
        if f.get("only_online") and not _health_ok(m):
            continue
        # 本机直连引擎（credential_id=0）必须为已知引擎类型（防幽灵 `default-cred0` 占位，见 engine-selection-design.md §7.3）
        if (m.get("credential_id") or 0) == 0:
            from src.domains.mgmt.public import is_known_engine_name
            if not is_known_engine_name(m.get("name") or ""):
                continue
        out.append(m)
    # 单选约束：同一引擎身份（唯一键）只保留一个候选，防止同名/同实例重复计入
    # （Issue #400：接入个人机器后 user/repo 双档或多行重复导致“多个引擎同时选中”）
    if len(out) > 1:
        deduped = dedupe_engines(out)
        if len(deduped) != len(out):
            log.info(f"_apply_filters: dedupe engines by unique key, merged {len(out) - len(deduped)} duplicate(s)")
        return deduped
    return out

def engine_unique_key(m: dict) -> str:
    cid = m.get("credential_id") or 0
    scope = (m.get("scope") or "global").strip().lower()
    name = (m.get("name") or "").strip()
    if cid == 0:
        _hn = (m.get("host_name") or "").strip()
        if _hn:
            return f"local:{name.lower()}@{_hn}"
        return f"local:{name.lower()}"
    try:
        from src.domains.runtime.engine.instances import instance_name
        ins = instance_name(name, m.get("device_name") or "", cid)
    except Exception:
        ins = f"{name.lower()}-cred{cid}"
    return f"{scope}:{ins.lower()}"

def dedupe_engines(members: list[dict]) -> list[dict]:
    seen: set = set()
    out: list[dict] = []
    for m in members:
        if not isinstance(m, dict):
            out.append(m)
            continue
        key = engine_unique_key(m)
        if key in seen:
            continue
        seen.add(key)
        out.append(m)
    return out

def _repo_user_id(repo_key: str, issue_creator: str = "") -> int:
    if not repo_key:
        return 0
    repo = _norm_repo(repo_key)
    try:
        from src.domains.mgmt import public as _mgmt_public

        if issue_creator:
            if not issue_creator.strip():
                return 0
            from src.kernel.repo_key import parse_repo_key
            from src.domains.mgmt.public import resolve_user_id_by_platform_login
            _provider, _, _ = parse_repo_key(repo_key)
            # M5/S51（D31）：身份优先——平台登录名权威域命中即权威；
            # 原二级回退里已有同一身份查询，此处置前并保留原链兜底
            _uid = resolve_user_id_by_platform_login(_provider, issue_creator)
            if _uid:
                return _uid
            # 1. OAuth 映射优先（Issue #76 修复）：列名由 mgmt 侧白名单挑选，本域不拼 SQL
            from src.kernel.repo_key import um_column_for_repo
            _uid = _mgmt_public.mapping_user_id_by_column(
                um_column_for_repo(repo_key), issue_creator)
            if _uid:
                return _uid
            # 2. 二级回退：按平台登录名取账号（EXISTS 校验，LOWER 比较）
            _uid = _mgmt_public.account_id_by_platform_login(_provider, issue_creator)
            if _uid:
                return _uid
            # 3. 按平台数字 ID 查（issue_creator 可能是平台数字 ID；P4 已归 mgmt 原语）
            _uid = _mgmt_public.external_user_id(_provider, issue_creator)
            if _uid is not None:
                return _uid
            # 4. 成员回退：按创建者过滤（JOIN 全在 mgmt 域内，不在本域拆表）
            _uid = _mgmt_public.repo_user_id_by_platform_login(
                _provider, issue_creator, repo, f"{_provider}:{repo}")
            return _uid if _uid is not None else 0
        # issue_creator 为空：保留原逻辑（取第一个 join 用户）
        _uid = _mgmt_public.first_join_user_id_by_repo(repo, f"gitcode:{repo}")
        return _uid if _uid is not None else 0
    except Exception:
        return 0

def _engine_scope_info(runtime_id: int) -> tuple[str, str]:
    db, lock = _db()
    with lock:
        try:
            c = db.cursor()
            c.execute(
                "SELECT r.scope, r.owner_id, r.credential_id, COALESCE(rc.scope,''), COALESCE(rc.owner_id,'') "
                "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id WHERE r.id=?",
                (runtime_id,))
            row = c.fetchone()
        except Exception:
            return "global", ""
    if not row:
        return "global", ""
    if (row[2] or 0) == 0:
        return "local", ""
    return row[3] or row[0] or "global", row[4] or row[1] or ""

def _default_priority(runtime_id: int, repo: str, cfg: dict) -> int:
    scope, owner_id = _engine_scope_info(runtime_id)
    from src.kernel.repo_key import from_repo_key
    if scope == "repo" and from_repo_key(owner_id or "") == repo:
        return _PRIO_REPO
    return int(cfg.get("local_priority", _PRIO_LOCAL)) if scope == "local" else _PRIO_GLOBAL

def _engines_by_ids(engine_ids: list[int], repo: str, cfg: dict) -> list[dict]:
    if not engine_ids:
        return []
    db, lock = _db()
    members = []
    with lock:
        c = db.cursor()
        try:
            placeholders = ",".join("?" * len(engine_ids))
            c.execute(
                "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                " r.scope, r.owner_id, "
                " COALESCE(rc.device_name, ''), COALESCE(rc.owner_name, '') "
                "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id = r.credential_id "
                f"WHERE r.id IN ({placeholders})",
                tuple(engine_ids))
            rows = c.fetchall()
        except Exception as e:
            log.warning(f"_engines_by_ids failed: {e}")
            return []
    _hide_local = disable_recognize_local_engine(cfg)
    for r in rows:
        rid = r[0]
        if _hide_local and is_local_direct_credential(r[5]):
            continue
        members.append({
            "runtime_id": rid, "name": r[1] or "", "status": r[2] or "offline", "healthy": bool(r[3]),
            "installed": bool(r[4]), "credential_id": r[5] or 0, "last_seen_at": r[6] or "",
            "scope": r[7] or "global", "owner_id": r[8] or "", "device_name": r[9] or "",
            "owner_name": r[10] or "", "priority": _default_priority(rid, repo, cfg),
        })
    return members


def _engines_by_uids(engine_uids: list, repo: str, cfg: dict | None = None) -> list[dict]:
    if not engine_uids:
        return []
    norm = [str(u or "").strip().lower() for u in engine_uids if str(u or "").strip()]
    if not norm:
        return []
    db, lock = _db()
    members = []
    with lock:
        c = db.cursor()
        try:
            placeholders = ",".join("?" * len(norm))
            c.execute(
                "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                " r.scope, r.owner_id, LOWER(r.engine_uid), "
                " COALESCE(rc.device_name, ''), COALESCE(rc.owner_name, ''), COALESCE(r.role_tags, '') "
                "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id = r.credential_id "
                f"WHERE LOWER(r.engine_uid) IN ({placeholders})",
                tuple(norm))
            rows = c.fetchall()
        except Exception as e:
            log.warning(f"_engines_by_uids failed: {e}")
            return []
    _hide_local = disable_recognize_local_engine(cfg)
    for r in rows:
        if _hide_local and is_local_direct_credential(r[5]):
            continue
        members.append({
            "runtime_id": r[0], "name": r[1] or "", "status": r[2] or "offline", "healthy": bool(r[3]),
            "installed": bool(r[4]), "credential_id": r[5] or 0, "last_seen_at": r[6] or "",
            "scope": r[7] or "global", "owner_id": r[8] or "", "engine_uid": r[9] or "",
            "device_name": r[10] or "",
            "owner_name": r[11] or "", "priority": 0, "role_tags": r[12] or "",
        })
    return members


def _filter_by_tags(members: list[dict], agent_type: str) -> list[dict]:
    if not agent_type or not members:
        return members
    db, lock = _db()
    result = []
    with lock:
        c = db.cursor()
        for m in members:
            rid = m.get("runtime_id")
            if not rid:
                continue
            c.execute("SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1", (rid,))
            tags = [r[0] for r in c.fetchall()]
            if agent_type in tags or "all" in tags:
                result.append(m)
    return result

def _filter_by_health(members: list[dict]) -> list[dict]:
    try:
        from src.domains.runtime.engine.health_scorer import filter_healthy
        rids = [m["runtime_id"] for m in members if m.get("runtime_id")]
        healthy_rids = set(filter_healthy(rids))
        return [m for m in members if m.get("runtime_id") in healthy_rids]
    except Exception as e:
        log.warning(f"_filter_by_health failed, skipping health filter: {e}")
        return members

def _tmp_headroom_guard_on() -> bool:
    return (os.environ.get("DISPATCH_TMP_HEADROOM_GUARD", "on") or "on").strip().lower() != "off"


def _tmp_headroom_max_ratio() -> float:
    try:
        return float(os.environ.get("DISPATCH_TMP_MAX_USED_RATIO", "0.9"))
    except (TypeError, ValueError):
        return 0.9


def _tmp_used_ratios_by_credential(credential_ids: list[int]) -> dict | None:
    ids = sorted({int(c) for c in credential_ids if c and int(c) > 0})
    if not ids:
        return {}
    db, lock = _db()
    try:
        with lock:
            c = db.cursor()
            ph = ",".join("?" * len(ids))
            c.execute(f"SELECT id, tmp_percent FROM runtime_credentials WHERE id IN ({ph})", ids)
            rows = c.fetchall()
        out = {}
        for row in rows or []:
            try:
                if row[1] is None:
                    continue
                out[int(row[0])] = float(row[1]) / 100.0
            except (TypeError, ValueError, IndexError):
                continue
        return out
    except Exception as e:
        log.debug(f"_tmp_used_ratios_by_credential skipped: {e}")
        return None


def _filter_by_tmp_headroom(members: list[dict], ratios: dict | None = None,
                            blocked: list | None = None) -> list[dict]:
    if not _tmp_headroom_guard_on() or not members:
        return members
    if ratios is None:
        ratios = _tmp_used_ratios_by_credential(
            [m.get("credential_id") or 0 for m in members])
    if ratios is None:
        return members
    threshold = _tmp_headroom_max_ratio()
    kept = []
    for m in members:
        cid = int(m.get("credential_id") or 0)
        ratio = ratios.get(cid)
        if ratio is not None and ratio >= threshold:
            log.warning(
                f"engine_select: skip runtime {m.get('runtime_id')} "
                f"(tmp usage {ratio:.1%} >= {threshold:.0%}, "
                f"available <{max(1 - threshold, 0.0):.0%}) "
                f"for dispatch (Issue #4445)")
            if blocked is not None:
                blocked.append((m.get("runtime_id"), float(ratio), float(threshold)))
            continue
        kept.append(m)
    return kept


# Issue #3584：同负载并列时的轮转序号（进程内单调递增；多主控下允许最终收敛而非强一致）。
# 按候选集合（repo/角色/场景/同档候选 runtime_id 集合）分桶，避免不同场景共享同一全局
# 计数——多场景交织下同一 2 引擎场景若恒定落在奇/偶 seq 会固定命中同一台（QA 复审意见）。
# advance/peek 均加锁：peek 供取证路径只读预测下一次派发序号，不推进真实轮转。
class _RotationSeq:

    __slots__ = ("_lock", "_next")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next = 0

    def advance(self) -> int:
        with self._lock:
            seq = self._next
            self._next += 1
            return seq

    def peek(self) -> int:
        with self._lock:
            return self._next

# 桶数量上限：避免长生命周期进程里 scene/候选集合不断变化导致桶字典无限增长。
# 超出上限时按插入顺序淘汰最旧桶（FIFO），被淘汰桶下次命中时从 0 重新计数，
# 仅影响该桶短窗口内的轮转公平性，不影响负载优先语义。
_ROTATION_POOL_MAX_BUCKETS = 4096

class _RotationPool:

    __slots__ = ("_lock", "_seqs")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seqs: dict[tuple, _RotationSeq] = {}

    def _get(self, key: tuple) -> _RotationSeq:
        with self._lock:
            seq = self._seqs.get(key)
            if seq is None:
                if len(self._seqs) >= _ROTATION_POOL_MAX_BUCKETS:
                    # 有界内存：淘汰最早插入的桶（dict 保序），防止桶键只增不删
                    oldest = next(iter(self._seqs))
                    del self._seqs[oldest]
                seq = _RotationSeq()
                self._seqs[key] = seq
            return seq

    def advance(self, key: tuple) -> int:
        return self._get(key).advance()

    def peek(self, key: tuple) -> int:
        return self._get(key).peek()

    def reset(self) -> None:
        with self._lock:
            self._seqs.clear()

_PICK_ROTATION_POOL = _RotationPool()

def _rotation_bucket(repo_key: str, agent_type: str, scene_id: str,
                     runtime_ids) -> tuple:
    return (repo_key or "", agent_type or "", scene_id or "",
            tuple(sorted(int(rid) for rid in runtime_ids if rid)))

def _next_rotation_seq(key: tuple) -> int:
    return _PICK_ROTATION_POOL.advance(key)

def _peek_rotation_seq(key: tuple) -> int:
    return _PICK_ROTATION_POOL.peek(key)

def _engine_loads(engine_ids: list[int]) -> dict[int, int]:
    if not engine_ids:
        return {}
    db, lock = _db()
    with lock:
        try:
            c = db.cursor()
            placeholders = ",".join("?" * len(engine_ids))
            c.execute(
                "SELECT runtime_id, COUNT(*) FROM agent_tasks "
                f"WHERE runtime_id IN ({placeholders}) "
                "AND status IN ('running','dispatched','pending_self_report') "
                "GROUP BY runtime_id",
                tuple(engine_ids))
            return {r[0]: int(r[1] or 0) for r in c.fetchall()}
        except Exception as e:
            log.warning(f"_engine_loads failed: {e}")
            # fail-open 不可静默：负载读取失败时所有引擎按 load=0 参与轮转，
            # 决策日志留痕（Issue #3584 QA 审查意见：取证侧需可见负载读取失败）。
            _decision_log("engine_loads", result="fail_open", detail=str(e),
                          engine_count=len(engine_ids))
            return {}

def _attach_loads(members: list[dict]) -> list[dict]:
    if not members:
        return members
    loads = _engine_loads([m.get("runtime_id") for m in members if m.get("runtime_id")])
    return [dict(m, load=loads.get(m.get("runtime_id"), 0)) for m in members]

def _engine_tags_by_ids(engine_ids: list[int]) -> dict[int, list[str]] | None:
    ids = [rid for rid in engine_ids if rid]
    if not ids:
        return {}
    db, lock = _db()
    with lock:
        try:
            c = db.cursor()
            placeholders = ",".join("?" * len(ids))
            c.execute(
                "SELECT runtime_id, tag FROM engine_capabilities "
                f"WHERE enabled=1 AND runtime_id IN ({placeholders})",
                tuple(ids))
            out: dict[int, list[str]] = {}
            for rid, tag in c.fetchall():
                out.setdefault(rid, []).append(tag)
            return out
        except Exception as e:
            log.warning(f"_engine_tags_by_ids failed: {e}")
            return None

def _decision_candidates(cand: list[dict], cfg: dict, agent_type: str) -> list[dict]:
    if not cand:
        return []
    if not log.isEnabledFor(logging.INFO):
        return []
    rids = [m.get("runtime_id") for m in cand if m.get("runtime_id")]
    tags_map = _engine_tags_by_ids(rids) if agent_type else None
    out = []
    for m in cand:
        rid = m.get("runtime_id")
        if tags_map is None:
            _tags = None
        else:
            _tags = tags_map.get(rid, [])
        out.append({"rid": rid, "priority": m.get("priority"),
                    "load": m.get("load", 0),
                    "reasons": _candidate_reject_reasons(
                        m, cfg, agent_type, tags=_tags)})
    return out

def _pick_decision(cand: list[dict], *, repo_key: str = "", agent_type: str = "",
                   scene_id: str = "", scope: str = "", rule: str = "order",
                   cfg: dict | None = None, advance: bool = True,
                   members: list[dict] | None = None) -> dict | None:
    if not cand:
        return None
    if cfg is None:
        cfg = load_engine_selection()
    log_members = members if members is not None else cand
    _rule = (rule or "").strip().lower()
    if _rule not in ("order", "random"):
        log.warning(f"_pick_decision: unknown rule '{rule}' in engine-selection config, "
                    f"falling back to legacy random semantics")
        _rule = "random"
    if _rule == "random":
        picked = random.choice(cand)
        _decision_log("pick_engine", repo_key=repo_key, agent_type=agent_type,
                      scene_id=scene_id, scope=scope, rule=_rule, result="selected",
                      selected=picked["runtime_id"], reason=f"scope={scope} rule=random",
                      candidates=_decision_candidates(log_members, cfg, agent_type))
        return picked
    prio_min = min(m.get("priority", 0) for m in cand)
    tier = [m for m in cand if m.get("priority", 0) == prio_min]
    load_min = min(m.get("load", 0) for m in tier)
    least = sorted([m for m in tier if m.get("load", 0) == load_min],
                   key=lambda m: m["runtime_id"])
    # 仅并列（>1 台）时才推进轮转序号：单候选场景不消耗 seq，避免跨场景偏置
    # （QA 复审意见：len(least)==1 仍自增会干扰其它场景的奇偶交织）。
    if len(least) == 1:
        picked = least[0]
        rotation_seq = None
        reason = (f"scope={scope} rule={_rule} priority={prio_min} "
                  f"load={load_min} rotation=1")
    else:
        bucket = _rotation_bucket(repo_key, agent_type, scene_id,
                                  [m["runtime_id"] for m in tier])
        seq = _next_rotation_seq(bucket) if advance else _peek_rotation_seq(bucket)
        picked = least[seq % len(least)]
        rotation_seq = seq
        reason = (f"scope={scope} rule={_rule} priority={prio_min} "
                  f"load={load_min} rotation={seq % len(least)}/{len(least)}")
    _decision_log("pick_engine", repo_key=repo_key, agent_type=agent_type,
                  scene_id=scene_id, scope=scope, rule=_rule, result="selected",
                  selected=picked["runtime_id"], reason=reason,
                  rotation_seq=rotation_seq,
                  candidates=_decision_candidates(log_members, cfg, agent_type))
    return picked

def _best_health_fallback(members: list[dict]) -> int | None:
    try:
        from src.domains.runtime.engine.health_scorer import best_fallback
        rids = [m["runtime_id"] for m in members if m.get("runtime_id")]
        return best_fallback(rids)
    except Exception as e:
        log.warning(f"_best_health_fallback failed: {e}")
        # 兜底的兜底：取第一个候选
        return members[0]["runtime_id"] if members else None

# Issue #2791：`pool_engine_source` 取值（与 db schema 注释、local-claimer 设计的降级
# 判定共用一套词汇）：scene=场景绑定 / auto=引擎自动选择 / directed=engine_config 定向锁定。
# Issue #3790：扩展第四态 scene_missing=场景未在仓内 scene pool 登记（#541 同源的反向情形：
# 场景 ID 在 devops_pipeline_scene 查不到 → 跳过全局模板回退），供事件 payload 与
# agent_tasks.pool_engine_source 区分「场景未注册」与「引擎离线」。
POOL_SOURCE_SCENE = "scene"
POOL_SOURCE_AUTO = "auto"
POOL_SOURCE_DIRECTED = "directed"
POOL_SOURCE_SCENE_MISSING = "scene_missing"

# Issue #5978：显式引擎集合标记的单一推导点（agent_tasks.pool_explicit）。
# 「显式」= 用户/场景显式圈定的引擎实例集合（场景节点绑定、engine_config.runtime_id
# 定向、Chat 指定引擎）；「非显式」= 无约束广播（pool_engine_ids 为空）或系统自动选择
# （source=auto，例如智能推荐的 opencode 限定）。认领侧 broadcast_enabled=0 时只放行
# 显式集合，因此判定不能靠「pool_engine_ids 非空」猜（标签广播也可能非空）。
POOL_EXPLICIT_SOURCES = (POOL_SOURCE_SCENE, POOL_SOURCE_DIRECTED)


def resolve_pool_explicit(pool_engine_ids, pool_engine_source: str = "",
                          scene_id: str = "", hint: int | None = None) -> int:
    if hint is not None:
        return 1 if int(hint) else 0
    _ids = (pool_engine_ids or "").strip() if isinstance(pool_engine_ids, str) else (
        "1" if pool_engine_ids else "")
    if not _ids or _ids == "[]":
        return 0
    _src = (pool_engine_source or "").strip()
    if _src in POOL_EXPLICIT_SOURCES:
        return 1
    if _src:
        # 来源已明确且非显式（auto / scene_missing / selector）→ 不是用户圈定集合，
        # 不能再被 scene_id 兜底改判（auto+scene 实测曾被判成 1，与自述相反）。
        return 0
    if scene_id:
        return 1
    return 0

# Issue #3790：scene_missing 告警收敛窗口（秒）+ 状态上限。
# 生产实测未登记场景每小时 22 条无结构 WARNING（custom-ac64212e / grape-skill-dev /
# grape_loop 三个场景），按 (repo_key, scene_id, agent_type) 合并为「每窗口 1 行 + 计数」。
_SCENE_MISSING_ALERT_WINDOW_DEFAULT = 300
_SCENE_MISSING_ALERT_WINDOW_MAX = 86400


def _scene_missing_alert_window_seconds(raw: str | None = None) -> int:
    if raw is None:
        raw = os.environ.get("SCENE_MISSING_ALERT_WINDOW", "")
    _txt = str(raw).strip()
    if not _txt:
        return _SCENE_MISSING_ALERT_WINDOW_DEFAULT
    try:
        _val = int(_txt)
    except (TypeError, ValueError):
        log.warning(f"SCENE_MISSING_ALERT_WINDOW={_txt!r} 非法（须为秒数整数），"
                    f"回落默认 {_SCENE_MISSING_ALERT_WINDOW_DEFAULT}s")
        return _SCENE_MISSING_ALERT_WINDOW_DEFAULT
    if _val <= 0 or _val > _SCENE_MISSING_ALERT_WINDOW_MAX:
        log.warning(f"SCENE_MISSING_ALERT_WINDOW={_val} 越界"
                    f"（允许 1..{_SCENE_MISSING_ALERT_WINDOW_MAX}），"
                    f"回落默认 {_SCENE_MISSING_ALERT_WINDOW_DEFAULT}s")
        return _SCENE_MISSING_ALERT_WINDOW_DEFAULT
    return _val


_SCENE_MISSING_ALERT_WINDOW_SECONDS = _scene_missing_alert_window_seconds()
_SCENE_MISSING_ALERT_MAX_KEYS = 512
_SCENE_MISSING_ALERT_TTL_SECONDS = 3600
_scene_missing_alert_state: dict = {}
_scene_missing_alert_lock = threading.Lock()


def resolve_scene_user_scope(repo_key: str, issue_id, actor: str = "") -> tuple[str, int]:
    _scene_id, _scene_uid = "", 0
    try:
        from src.api.session_store import get_issue_scene
        _scene_id, _scene_uid = get_issue_scene(repo_key, issue_id) or ("", 0)
    except Exception as _se:
        log.warning(f"Pipeline emit: get_issue_scene failed for repo={repo_key} "
                    f"issue={issue_id}: {_se}")
    _scene_uid = _scene_uid or 0
    if not _scene_uid:
        try:
            _scene_uid = _repo_user_id(repo_key, issue_creator=actor) or 0
        except Exception:
            _scene_uid = 0
    return (_scene_id or "default"), _scene_uid


def log_directed_fallback(directive, runtime_id, pool_engine_ids, repo_key: str,
                          agent_type: str = "", seq=0) -> str:
    _final_desc = "broadcast"
    try:
        if runtime_id:
            _final_desc = f"{engine_name(runtime_id) or '-'}(id={runtime_id})"
        elif pool_engine_ids:
            try:
                _warn_ids = [int(x) for x in (json.loads(pool_engine_ids) or [])]
            except Exception:
                _warn_ids = []
            if len(_warn_ids) == 1:
                _final_desc = f"{engine_name(_warn_ids[0]) or '-'}(id={_warn_ids[0]})"
            elif _warn_ids:
                _final_desc = "pool:" + ",".join(str(x) for x in _warn_ids)
    except Exception as _e:
        log.warning(f"dispatch_directed: describe selected engine failed: {_e}")
    _pool_desc = pool_engine_ids or "\"\""
    _body = (f"dispatch_directed: engine_config.runtime_id={directive.get('requested')} "
             f"not used, fallback to global pool; reason={directive.get('reason') or 'unavailable'}; "
             f"selected_engine={_final_desc}; pool_engine_ids={_pool_desc}; "
             f"repo={repo_key} agent={agent_type} seq={seq}")
    log.warning(_body)
    return _body


def directed_pool_engine_ids(runtime_id: int) -> str:
    return json.dumps([int(runtime_id)])


def parse_engine_config_runtime_id(engine_config) -> int:
    if engine_config is None or isinstance(engine_config, bool):
        return 0
    _raw = engine_config
    if isinstance(engine_config, dict):
        _type = str(engine_config.get("type") or "runtime").strip().lower()
        if _type not in ("runtime", ""):
            return 0
        _raw = engine_config.get("runtime_id", 0)
    if isinstance(_raw, (int, float)):
        _rid = int(_raw)
    elif isinstance(_raw, str):
        _s = _raw.strip()
        if not _s.isdigit():
            return 0
        _rid = int(_s)
    else:
        return 0
    return _rid if _rid > 0 else 0


def resolve_directive_engine(engine_config, repo_key: str, agent_type: str = "") -> dict:
    _out = {"requested": 0, "runtime_id": 0, "hit": False, "reason": "",
            "engine_name": "", "tag_mismatch": False}
    requested = parse_engine_config_runtime_id(engine_config)
    if not requested:
        return _out
    _out["requested"] = requested
    try:
        cfg = load_engine_selection()
        members = _engines_by_ids([requested], _norm_repo(repo_key), cfg)
    except Exception as e:
        _out["reason"] = f"lookup_failed: {e}"[:200]
        log.warning(f"resolve_directive_engine: lookup runtime_id={requested} failed: {e}")
        return _out
    if not members:
        _out["reason"] = "engine_not_registered"
        return _out
    m = members[0]
    _out["engine_name"] = m.get("name") or ""
    if not _health_ok(m):
        if not m.get("installed"):
            _out["reason"] = "engine_not_installed"
        elif (m.get("status") or "") not in ("online", "active"):
            _out["reason"] = f"engine_not_online(status={m.get('status') or 'offline'})"
        elif not m.get("healthy"):
            _out["reason"] = "engine_unhealthy"
        else:
            _out["reason"] = f"stale_heartbeat>{_RUNTIME_STALE_SECONDS}s"
        return _out
    _out.update({"runtime_id": requested, "hit": True, "reason": "hit"})
    # 标签口径只用于「观测」，不用于否决（见 docstring 的取舍说明）
    if agent_type:
        try:
            _tag_hit = bool(_filter_by_tags([m], agent_type))
        except Exception as _tag_e:
            log.warning(f"resolve_directive_engine: capability tag lookup failed for "
                        f"runtime_id={requested}: {_tag_e}")
            _tag_hit = True
        if not _tag_hit:
            _out["tag_mismatch"] = True
            log.warning(
                f"dispatch_directed: engine_config.runtime_id={requested} "
                f"({m.get('name') or '-'}) has no capability tag for agent={agent_type}; "
                f"explicit directive takes precedence over the pool tag filter "
                f"(pool selection would exclude it)")
    return _out


def _select_rid_from_members(members: list[dict], cfg: dict, repo_key: str,
                             agent_type: str, scene_id: str,
                             *, advance: bool = True,
                             log_members: list[dict] | None = None
                             ) -> tuple[int | None, str]:
    repo = _norm_repo(repo_key)
    if log_members is None:
        log_members = members

    def _log_zero_dispatch(result: str, reason: str, selected=None) -> None:
        _decision_log("pick_engine", repo_key=repo_key, agent_type=agent_type,
                      scene_id=scene_id, result=result, selected=selected,
                      reason=reason,
                      candidates=_decision_candidates(log_members, cfg, agent_type))

    # Issue #4445（QA Optional）：/tmp 水位按候选凭据一次预取，档位循环与兜底复用同一份
    # 快照——原实现每个档位各查一次 runtime_credentials，派发热路径上重复持锁查询。
    # 查询失败返回 None（fail-open）统一折成空 dict：无水位数据即放行。
    tmp_ratios: dict = {}
    if _tmp_headroom_guard_on() and members:
        tmp_ratios = _tmp_used_ratios_by_credential(
            [m.get("credential_id") or 0 for m in members]) or {}

    for scope in cfg.get("scopes") or ["repo", "global", "local"]:
        cand = _apply_filters([m for m in members if _member_scope(m, repo) == scope], cfg)
        if not cand:
            continue
        # Issue #134: 健康度过滤增强层——在候选机器筛选阶段过滤低健康分引擎
        # 不改变广播协议/分发语义：仅在 pick_engine 选机阶段生效
        cand = _filter_by_health(cand)
        if not cand:
        # QA Optional：水位按候选凭据**一次预取**后在各档位复用——原实现每个档位各查
        # 数据 = 放行，与 _filter_by_tmp_headroom 的 fail-open 语义一致。
            continue
        cand = _filter_by_tmp_headroom(cand, tmp_ratios)
        if not cand:
            continue
        # Issue #3584：档内最小负载优先、负载并列按 seq 取模轮转
        # （替代旧 min(priority, runtime_id) 钉死最小 id，避免其余绑定引擎空转）
        picked = _pick_decision(cand, repo_key=repo_key, agent_type=agent_type,
                                scene_id=scene_id, scope=scope,
                                rule=cfg.get("rule") or "order", cfg=cfg,
                                advance=advance, members=log_members)
        if picked is not None:
            return picked["runtime_id"], scope
    # 所有档位均无健康引擎 → 降级兜底：取所有候选中健康分最高的
    # Issue #4445：兜底同样不得把 /tmp 已见底的节点选回来（否则水位门形同虚设）
    all_cand = _filter_by_tmp_headroom(_apply_filters(members, cfg), tmp_ratios)
    if all_cand:
        _best = _best_health_fallback(all_cand)
        if _best:
            log.info(f"pick_engine: all scopes unhealthy, fallback to best={_best}")
            # Issue #605：健康兜底选中同样留痕（result=selected / reason=health_fallback）
            _log_zero_dispatch("selected", "health_fallback", selected=_best)
            return _best, "fallback"
    # Issue #605：全档位不健康且无兜底 = 零派发，必须留痕可解释
    _log_zero_dispatch("engine_unavailable", "all_scopes_unhealthy")
    return None, ""

def pick_engine(repo_key: str, agent_type: str, fallback_runtime_id: int = 0,
                scene_id: str = "", user_id: int = 0,
                issue_creator: str = "") -> int | None:
    cfg = load_engine_selection()

    def _log_pick_decision(result: str, selected=None, reason: str = "",
                           members=None) -> None:
        _decision_log(
            "pick_engine", repo_key=repo_key, agent_type=agent_type, scene_id=scene_id,
            result=result, selected=selected, reason=reason,
            candidates=_decision_candidates(list(members or []), cfg, agent_type),
        )

    if not cfg.get("enabled", True):
        _log_pick_decision("disabled")
        return None
    try:
        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
        if is_plugin_mode():
            _log_pick_decision("plugin_broadcast")
            return 0
    except Exception:
        pass
    repo = _norm_repo(repo_key)
    if not user_id:
        user_id = _repo_user_id(repo_key, issue_creator=issue_creator)
    if scene_id:
        try:
            from src.api.pipeline_config import get_scene_engine_binding
            _binding = get_scene_engine_binding(scene_id, agent_type, repo_key=repo, user_id=user_id)
            engine_ids = (_binding or {}).get("engine_ids") or []
            engine_uids = (_binding or {}).get("engine_uids") or []
        except Exception:
            engine_ids, engine_uids = [], []
    else:
        engine_ids, engine_uids = [], []
    # Issue #3396：删除 SRE 禁广播特例（_sre_no_broadcast）——SRE 与其他角色同走
    # 通用选择链（role → tag → scope → health），global 池广播放开；官方机器由
    # engine_capabilities 角色守卫（派发侧 _filter_by_role + 认领侧 #658 守卫）拦截。
    # Issue #605：all_members = 标签过滤前候选全集（含 load），供决策日志输出
    # 每候选过滤原因（被过滤成员也可见），选择集 members 仅在其内进行。
    # engine_ids 为空时保持空列表，使 fallback 日志也能拿到已加载候选（AC4）。
    all_members: list[dict] = []
    if engine_uids:
        # uid 池路径（#1208 D11）：uids 为权威，先解析候选再判角色/健康
        all_members = _attach_loads(dedupe_engines(_engines_by_uids(engine_uids, repo, cfg)))
    elif engine_ids:
        # 多引擎选择：查引擎详情，按优先级 + 负载选健康引擎
        all_members = _attach_loads(dedupe_engines(_engines_by_ids(engine_ids, repo, cfg)))
    if engine_uids or engine_ids:
        members = _filter_by_tags(all_members, agent_type)
        if members:
            rid, _scope = _select_rid_from_members(members, cfg, repo_key,
                                                   agent_type, scene_id,
                                                   log_members=all_members)
            if rid is not None:
                return rid
        # 不在此直接失败，继续回落 fallback_runtime_id。
    # 绑定引擎为空/候选被过滤 → 回退会话主引擎（legacy）
            return None
    if fallback_runtime_id:
        # Issue #5294：开关开启（不识别本机引擎）时，回退目标若是本机直连行
        # （credential_id=0）则不可派发——执行侧 local_claimer 已停止认领，派给它
        # 等于把任务送进无人认领的黑洞（queued 而非显式失败）。此处与读路径同源
        # 判定：_engines_by_ids 在开关开启时已剔除本机行，命中空集即返回 None，
        # 由调用方按 engine_unavailable 显式失败；不回退、也不静默改派其它引擎。
        if not local_engine_recognition_enabled(cfg) and not _engines_by_ids(
                [int(fallback_runtime_id)], repo, cfg):
            _log_pick_decision("fallback", selected=None,
                               reason="fallback_runtime_id_local_engine_hidden",
                               members=all_members)
            return None
        _log_pick_decision("fallback", selected=int(fallback_runtime_id),
                           reason="fallback_runtime_id", members=all_members)
        return int(fallback_runtime_id)
    return None


def _prune_scene_missing_alert_state(now: float) -> None:
    stale = [k for k, v in _scene_missing_alert_state.items()
             if now - float(v.get("last_emit") or 0) > _SCENE_MISSING_ALERT_TTL_SECONDS]
    for k in stale:
        _scene_missing_alert_state.pop(k, None)
    if len(_scene_missing_alert_state) <= _SCENE_MISSING_ALERT_MAX_KEYS:
        return
    overflow = sorted(_scene_missing_alert_state.items(),
                      key=lambda kv: float(kv[1].get("last_emit") or 0))
    for k, _v in overflow[:len(overflow) // 2]:
        _scene_missing_alert_state.pop(k, None)


def _alert_scene_missing(repo_key: str, scene_id: str, agent_type: str = "") -> dict:
    now = _time.time()
    key = (repo_key or "", scene_id or "", agent_type or "")
    with _scene_missing_alert_lock:
        _prune_scene_missing_alert_state(now)
        st = _scene_missing_alert_state.get(key)
        if st is None:
            # last_emit=0 → 首条立即输出（新键不吞第一条）
            st = {"window_start": now, "last_emit": 0.0, "count": 0,
                  "suppressed": 0, "last_emit_count": 0}
            _scene_missing_alert_state[key] = st
        st["count"] = int(st.get("count") or 0) + 1
        _total = int(st["count"])
        _emitted = now - float(st.get("last_emit") or 0) >= _SCENE_MISSING_ALERT_WINDOW_SECONDS
        if _emitted:
            _suppressed = int(st.get("suppressed") or 0)
            # 本窗口条数 = 累计 - 上次汇报时的累计（首条即 1）
            _window_count = _total - int(st.get("last_emit_count") or 0)
            st["last_emit"] = now
            st["last_emit_count"] = _total
            st["suppressed"] = 0
        else:
            st["suppressed"] = int(st.get("suppressed") or 0) + 1
            _suppressed = st["suppressed"]
            _window_count = _total - int(st.get("last_emit_count") or 0)
    if _emitted:
        log.warning(
            f"get_scene_pool_engine_ids: scene_missing (Issue #3790): scene={scene_id} "
            f"repo={repo_key} agent={agent_type} "
            f"pool_engine_source={POOL_SOURCE_SCENE_MISSING} "
            f"window_count={_window_count} suppressed={_suppressed} "
            f"total_count={_total} "
            f"window_seconds={_SCENE_MISSING_ALERT_WINDOW_SECONDS}, "
            f"skip global template fallback for dispatch (Issue #541)")
        _decision_log("pool_engine_source", repo_key=repo_key, agent_type=agent_type,
                      scene_id=scene_id, pool_engine_source=POOL_SOURCE_SCENE_MISSING,
                      window_count=_window_count, suppressed=_suppressed, total_count=_total,
                      result="scene_missing")
    return {"emitted": _emitted, "window_count": _window_count, "suppressed": _suppressed,
            "total_count": _total, "window_seconds": _SCENE_MISSING_ALERT_WINDOW_SECONDS}


def get_scene_pool_engine_ids(scene_id: str, agent_type: str, repo_key: str = "", user_id: int = 0,
                              issue_creator: str = "", source_out: dict | None = None) -> str | None:
    import json
    if not user_id:
        user_id = _repo_user_id(repo_key, issue_creator=issue_creator)
    if scene_id:
        # Issue #541 / #3790：仓内存在性兜底——scene_id 在该仓库查不到（如误绑模板场景名）
        # 时不静默回退全局模板行（原仅告警留痕，无结构化来源）。
        if repo_key:
            try:
                from src.api.pipeline_config import scene_exists_in_repo
                if not scene_exists_in_repo(scene_id, repo_key, user_id=user_id):
                    # Issue #3790：上抛结构化来源 + 窗口收敛告警（替代每次派发一行 WARNING）
                    if source_out is not None:
                        source_out["pool_engine_source"] = POOL_SOURCE_SCENE_MISSING
                    _alert_scene_missing(repo_key, scene_id, agent_type)
            except Exception as _e541:
                log.warning(f"get_scene_pool_engine_ids: repo existence check failed: {_e541}")
        _strict_653 = bool(load_engine_selection().get("strict_scene_engines", True))
        try:
            from src.api.pipeline_config import get_scene_engine_binding
            _binding_653 = get_scene_engine_binding(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
            ids = (_binding_653 or {}).get("engine_ids") or []
            # Issue #1208（D11/D12）：uid 池路径——uids 非空优先，按 uid 解析候选；
            # 存量 id 节点 uids 恒空 → 走 ids 原路径（行为零变化）
            _bound_uids = (_binding_653 or {}).get("engine_uids") or []
        except Exception as e:
            log.warning(f"get_scene_pool_engine_ids: scene query failed: {e}")
            if _strict_653:
                _decision_log("pool_engine_ids", repo_key=repo_key, agent_type=agent_type,
                              scene_id=scene_id, bound_engine_ids=[], healthy_ids=[],
                              result="query_failed_strict")
                return None
            return ""
        if _bound_uids:
            # uid 池路径（#646 轨语义同款）：uid 解析 + 健康/角色同一把尺子（Issue #3396 去 SRE 特例）
            members = dedupe_engines(_engines_by_uids(_bound_uids, _norm_repo(repo_key),
                                                      load_engine_selection()))
            _decision_log("pool_engine_uids", repo_key=repo_key, agent_type=agent_type,
                          scene_id=scene_id, bound_engine_uids=_bound_uids,
                          healthy_ids=[m["runtime_id"] for m in members if _health_ok(m)],
                          result="uid_pool_resolved")
            if not members:
                if not _strict_653:
                    log.warning(f"get_scene_pool_engine_ids: scene={scene_id} agent={agent_type} "
                                f"bound uids {_bound_uids} missing in agent_runtimes, fallback to "
                                f"broadcast (strict_scene_engines=off, Issue #653)")
                    return ""
                _decision_log("pool_engine_uids", repo_key=repo_key, agent_type=agent_type,
                              scene_id=scene_id, bound_engine_uids=_bound_uids, healthy_ids=[],
                              result="bound_engines_missing")
                return None
            if members:
                _pre_role = list(members)
                members = _filter_by_role(members, agent_type)
                if not members:
                    _log_role_no_candidates("pool_engine_uids", repo_key, agent_type, scene_id, _pre_role)
                    return None
            _claimable = _backend_claimable(members)
            if _claimable is not None:
                members = [m for m in members if not _backend_blocked(m, _claimable)]
            healthy_ids = [m["runtime_id"] for m in members if _health_ok(m)]
            if healthy_ids:
                return json.dumps(healthy_ids)
            _decision_log("pool_engine_uids", repo_key=repo_key, agent_type=agent_type,
                          scene_id=scene_id, bound_engine_uids=_bound_uids, healthy_ids=[],
                          result="all_offline")
            return None
        if ids:
            members = dedupe_engines(_engines_by_ids(ids, _norm_repo(repo_key), load_engine_selection()))
            if not members:
                if not _strict_653:
                    log.warning(f"get_scene_pool_engine_ids: scene={scene_id} agent={agent_type} "
                                f"bound engines {ids} missing in agent_runtimes, fallback to broadcast "
                                f"(strict_scene_engines=off, Issue #653)")
                    return ""
                _decision_log("pool_engine_ids", repo_key=repo_key, agent_type=agent_type,
                              scene_id=scene_id, bound_engine_ids=ids, healthy_ids=[],
                              result="bound_engines_missing")
                return None
            # Issue #658/#3396：角色硬过滤（候选筛选最前置，先于健康过滤）——
            # agent_type ∈ engine_capabilities（单一事实源，UI 勾选即生效，空标签
            # fail-closed）；无候选返回 None（调用方明确报错，不静默降级/广播给
            # 不匹配引擎）
            _pre_role = list(members)
            members = _filter_by_role(members, agent_type)
            if not members:
                _log_role_no_candidates("pool_engine_ids", repo_key, agent_type, scene_id, _pre_role)
                return None
            # Issue #605：广播名单过滤留痕——每个被过滤引擎的 rid/name 与原因（stale 心跳/离线等）
            # Issue #3928 R2：后端健康态（degraded/unavailable 的冷却期）与认领闸门同尺，
            # 池里只剩被熔断引擎时按 all_offline 诚实失败，不再放进去空转到 stale 判死。
            _claimable = _backend_claimable(members)
            _dropped = []
            for m in members:
                if _backend_blocked(m, _claimable):
                    _dropped.append({"rid": m.get("runtime_id"), "name": m.get("name") or "",
                                     "reason": "backend_unavailable"})
                    continue
                if not _health_ok(m):
                    if (m.get("status") or "") != "online":
                        _why = f"status={m.get('status') or 'offline'}"
                    else:
                        _why = f"stale_heartbeat>{_RUNTIME_STALE_SECONDS}s"
                    _dropped.append({"rid": m.get("runtime_id"), "name": m.get("name") or "", "reason": _why})
            healthy_ids = [
                m["runtime_id"] for m in members
                if not _backend_blocked(m, _claimable) and _health_ok(m)
            ]
            if healthy_ids:
                _decision_log("pool_engine_ids", repo_key=repo_key, agent_type=agent_type,
                              scene_id=scene_id, bound_engine_ids=ids,
                              healthy_ids=healthy_ids, dropped=_dropped,
                              result="healthy_pool")
                return json.dumps(healthy_ids)
            _decision_log("pool_engine_ids", repo_key=repo_key, agent_type=agent_type,
                          scene_id=scene_id, bound_engine_ids=ids,
                          healthy_ids=[], dropped=_dropped,
                          result="all_offline")
            return None
    return ""

def _pick_local_engine(user_id: int = 0, agent_type: str = "") -> int | None:
    if disable_recognize_local_engine():
        return None
    cand = query_engines("", "local")
    cand = _apply_filters([dict(m, scope="local") for m in cand], load_engine_selection())
    if agent_type:
        cand = [m for m in cand if engine_allows_role(m.get("runtime_id") or 0, agent_type)]
    if user_id:
        try:
            _hn = engine_host()
            _own = [m for m in cand if (m.get("host_name") or "") == _hn]
            if _own:
                cand = _own
        except Exception as e:
            # 本机名取数失败 → 保留候选不过滤（fail-open），但留痕便于定位主机名异常。
            log.debug(f"engine-select: local host filter skipped (user_id={user_id}): {e}")
    if not cand:
        return None
    if user_id:
        _seed_src = str(user_id)
        try:
            _seed = int(_seed_src)
        except ValueError:
            import hashlib as _hl
            _seed = int(_hl.md5(_seed_src.encode("utf-8")).hexdigest()[:12], 16)
        _ids = sorted(r["runtime_id"] for r in cand)
        return _ids[_seed % len(_ids)]
    return min(cand, key=lambda r: r["runtime_id"])["runtime_id"]


def resolve_chat_engine(user_id: int = 0, username: str = "", repo_key: str = "",
                        agent_type: str = "chat") -> int | None:
    at = (agent_type or "chat").strip().lower()
    try:
        rid = _pick_local_engine(user_id, agent_type=at)
    except Exception:  # noqa: BLE001 - 本机档取数失败不阻断后续档位
        rid = None
    if rid:
        return rid
    plans = (
        ("user", "", {"username": username, "user_id": user_id}),
        ("repo", repo_key, {"username": username}),
        ("global", "", {}),
    )
    for scope, rk, extra in plans:
        try:
            cand = query_engines(rk, scope, agent_type=at, **extra)  # type: ignore[arg-type]  # extra 不含 _raise_on_failure（Pyright 对 ** 展开的保守误报）
            cand = _apply_filters([dict(m, scope=scope) for m in cand], load_engine_selection())
            cand = [m for m in cand if engine_allows_role(m.get("runtime_id") or 0, at)]
        except Exception:  # noqa: BLE001 - 单档异常继续下一档
            continue
        if cand:
            return min(cand, key=lambda r: r["runtime_id"])["runtime_id"]
    return None


def get_scene_engine_priorities(scene_id: str, agent_type: str, repo_key: str = "",
                                user_id: int = 0) -> str:
    if not scene_id:
        return ""
    try:
        from src.api.pipeline_config import get_scene_engine_binding
        binding = get_scene_engine_binding(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
        if not isinstance(binding, dict) or binding.get("status") != "bound":
            return ""
        priorities = binding.get("engine_priorities") or {}
        if not priorities:
            return ""
        return json.dumps(priorities, ensure_ascii=False, sort_keys=True)
    except Exception as e:
        log.warning(f"get_scene_engine_priorities: scene query failed: {e}")
        return ""


def resolve_local_engine(user_id: int = 0, agent_type: str = "") -> int | None:
    _hide_local = disable_recognize_local_engine()
    now = _time.time()
    _ck = _resolve_local_cache.get("expires", 0)
    if not _hide_local and _ck > now and not user_id and not agent_type:
        return _resolve_local_cache.get("result")
    # 本机档：抽到 _pick_local_engine（与 chat 四档兜底共用一份实现，避免规则漂移）
    _local_rid = _pick_local_engine(user_id, agent_type=agent_type)
    if _local_rid:
        return int(_local_rid)
    # 回退：任意健康全局引擎（chat 未配置时可用远端 worker 引擎入队执行）；
    # Issue #3396：global 回退同样必须过 agent_type 角色过滤
    cand = query_engines("", "global")
    cand = _apply_filters([dict(m, scope="global") for m in cand], load_engine_selection())
    if agent_type:
        _role_trace = list(cand)
        cand = [m for m in cand if engine_allows_role(m.get("runtime_id") or 0, agent_type)]
    if not cand:
        if agent_type and _role_trace:
            # A6：存在健康候选但均未勾角色（chat/all）→ 显式留痕，绝不静默放行
            _log_role_no_candidates("resolve_local_engine", "", agent_type, "", _role_trace)
        return None
    if user_id:
        # 稳定取模：同一用户恒定命中同一引擎（会话连续），用户间均匀散开
        # D105：user_id 为 uuid str（调用方 user.get("id")），int() 直接 ValueError →
        # 非数字串降级为稳定 md5 派生数值（同输入恒同结果，保持取模语义）
        _seed_src = str(user_id)
        try:
            _seed = int(_seed_src)
        except ValueError:
            import hashlib as _hl
            _seed = int(_hl.md5(_seed_src.encode("utf-8")).hexdigest()[:12], 16)
        _ids = sorted(r["runtime_id"] for r in cand)
        result = _ids[_seed % len(_ids)]
    else:
        result = min(cand, key=lambda r: (r["runtime_id"]))["runtime_id"]
    if not user_id and not agent_type and not _hide_local:
        _resolve_local_cache["result"] = result
        _resolve_local_cache["expires"] = _time.time() + _RESOLVE_LOCAL_TTL
    return result

def resolve_default_engine(repo_key: str, agent_type: str = "") -> int | None:
    cfg = load_engine_selection()
    if not cfg.get("enabled", True):
        return None
    for scope in cfg.get("scopes") or ["repo", "global", "local"]:
        cand = query_engines(repo_key, scope, agent_type=agent_type)
        cand = [dict(m, scope=scope) for m in cand]
        cand = _apply_filters(cand, cfg)
        if not cand:
            continue
        if cfg.get("rule") == "order":
            return min(cand, key=lambda r: (r["runtime_id"]))["runtime_id"]
        return random.choice(cand)["runtime_id"]
    return None

def query_engines(repo_key: str, scope: str, agent_type: str = "", username: str = "",
                  user_id: int | str = 0, _raise_on_failure: bool = False) -> list[dict]:
    repo = _norm_repo(repo_key)
    db, lock = _db()
    # 收集用户加入的仓库列表（用于 repo scope 无 repo_key 时的回退过滤）
    user_repos = set()
    if username and scope == "repo" and not repo:
        try:
            from src.kernel.repo_key import from_repo_key
            from src.domains.mgmt import public as _mgmt_public_ur
            for _repo_key in _mgmt_public_ur.user_repo_keys_by_username(username):
                user_repos.add(from_repo_key(_repo_key or ""))
        except Exception as _e:
            log.warning(f"query_engines: get_user_repos failed: {_e}")
    with lock:
        c = db.cursor()
        try:
            if scope == "repo":
                # 按当前仓库过滤：owner_id 可能带平台前缀也可能不带——候选集由
                # repo_key_in_params 原子产物派生（S100/D75：占位符与参数同源构造，
                # arity 由构造保证；候选面 = 全部平台卡前缀，与 knowledge.py 同口径）
                if repo:
                    _ph, _args = repo_key_in_params(repo)
                    c.execute(
                        "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                        " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                        " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                        " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                        " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,'')"
                        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                        "WHERE r.credential_id>0 AND rc.scope='repo' AND rc.status='active' "
                        f"AND rc.owner_id IN ({_ph}) ORDER BY r.id",
                        _args)
                else:
                    # 2026-11-20 用户裁定：「别人仓库的也不能用」。
                    # 空 repo_key 时**不再**返回全部仓库级引擎（那会把别人仓库的执行资源
                    # 当成本仓库候选，兜底/计费都落到别人头上）。只按当前用户加入的仓库收紧；
                    # 连 username 都没有 → 空集（fail-closed），宁可不给候选也不越界。
                    from src.kernel.repo_key import repo_key_candidates
                    _repo_cands: list[str] = []
                    for _r in sorted(user_repos):
                        _repo_cands.extend(repo_key_candidates(_r))
                    if not _repo_cands:
                        c.execute(
                            "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                            " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                            " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                            " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                            " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,'')"
                            "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                            "WHERE 1=0")
                    else:
                        _ph2 = ",".join("?" * len(_repo_cands))
                        c.execute(
                            "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                            " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                            " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                            " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                            " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,'')"
                            "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                            "WHERE r.credential_id>0 AND rc.scope='repo' AND rc.status='active' "
                            f"AND rc.owner_id IN ({_ph2}) ORDER BY r.id", tuple(_repo_cands))
            elif scope == "local":
                # Issue #5294：开关开启后本机直连档零候选（引擎列表/场景候选/chat
                # 兜底均经本函数取 local 档，此处收口后下游不再出现本机引擎）。
                if disable_recognize_local_engine():
                    return []
                # 本机引擎（credential_id=0）对所有人可见；host_name 区分多台主控机
                # （per-user-random-default-engine 方案 A 靠它过滤"当前这台主控机"）
                c.execute(
                    "SELECT id, name, status, healthy, installed, credential_id, last_seen_at, '', '', '',"
                    " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=agent_runtimes.id AND enabled=1),"
                    " COALESCE(alias,''), COALESCE(scene_tags,''), org_id, COALESCE(host_name,''), "
                    " COALESCE(LOWER(engine_uid),''), COALESCE(role_tags,'')"
                    "FROM agent_runtimes WHERE credential_id=0 ORDER BY id")
            elif scope == "user":
                _uid_s = str(user_id or "").strip()
                if _uid_s:
                    # 2026-11-20 用户裁定：个人档必须按 owner_id 精确过滤（个人引擎属私有设备，
                    # 绝不能把别人的机器当着"个人档"返回）。存量行 owner_id 为空时用 owner_name 兜底。
                    c.execute(
                        "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                        " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                        " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                        " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                        " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,'')"
                        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                        "WHERE r.credential_id>0 AND rc.scope='user' AND rc.status='active' "
                        "AND (rc.owner_id=? OR (COALESCE(rc.owner_id,'')='' AND rc.owner_name=?)) ORDER BY r.id",
                        (_uid_s, username or ""))
                elif username:
                    c.execute(
                        "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                        " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                        " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                        " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                        " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,'')"
                        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                        "WHERE r.credential_id>0 AND rc.scope='user' AND rc.status='active' AND rc.owner_name=? ORDER BY r.id", (username,))
                else:
                    c.execute(
                        "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                        " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                        " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                        " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                        " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,'')"
                        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                        "WHERE r.credential_id>0 AND rc.scope='user' AND rc.status='active' ORDER BY r.id")
            else:
                c.execute(
                    "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                    " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                    " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                    " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                        " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,'')"
                    "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                    "WHERE r.credential_id>0 AND rc.scope='global' AND rc.status='active' ORDER BY r.id")
            rows = c.fetchall()
        except Exception as e:
            if _raise_on_failure:
                raise
            log.warning(f"query_engines({scope}) failed: {e}")
            return []
    out = []
    for r in rows:
        if scope == "repo":
            from src.kernel.repo_key import from_repo_key
            _repo_owner = from_repo_key(r[9] or "")
            if repo:
                if _repo_owner != repo:
                    continue
            elif username and user_repos and _repo_owner not in user_repos:
                # 无 repo_key 回退：只返回用户加入的仓库的引擎
                continue
        if agent_type:
            tags_str = r[10] or ""
            tags = [t.strip() for t in tags_str.split(",") if t.strip()]
            if agent_type not in tags and "all" not in tags:
                continue
        # scene_tags（r[12] = JSON 字符串，如 '["default","iac"]'；空则回退 ["default"]）
        try:
            _scene_tags = json.loads(r[12]) if r[12] else ["default"]
            if not isinstance(_scene_tags, list):
                _scene_tags = ["default"]
        except Exception:
            _scene_tags = ["default"]
        out.append({
            "runtime_id": r[0], "name": r[1], "status": r[2] or "offline", "healthy": bool(r[3]),
            "installed": bool(r[4]), "credential_id": r[5] or 0, "last_seen_at": r[6] or "",
            "device_name": r[7] or "", "owner_name": r[8] or "",
            "owner_id": r[9] or "",
            "scope": scope,
            "tags": [t.strip() for t in (r[10] or "").split(",") if t.strip()],
            "alias": r[11] or "",
            "scene_tags": _scene_tags,
            "org_id": normalize_org_id(r[13]),
            "host_name": (r[14] or "") if len(r) > 14 else "",
            "engine_uid": (r[15] or "") if len(r) > 15 else "",
            "role_tags_raw": (r[16] or "") if len(r) > 16 else "",
        })
    return out

# 引擎离线判定为真死、触发场景绑定清理的阈值（秒）。默认 0 = 禁用自动解绑（只提示不清理）；
# 需要自动清理时显式设置 ENGINE_DETACH_AFTER_SECONDS（如 28800 = 8h：心跳 15s，8h 无恢复
# = 连续 ~1920 个心跳周期全丢，机器不会自己回来）。
_ENGINE_DETACH_AFTER_SECONDS = int(os.environ.get("ENGINE_DETACH_AFTER_SECONDS", "0"))

def cleanup_scene_engine_bindings(rid_list: list, commit: bool = True) -> int:
    if not rid_list:
        return 0
    import json as _json
    from datetime import datetime, timezone
    from src.kernel.session_manager import db, db_lock
    rid_set = set(rid_list)
    changed_rows = []
    with db_lock:
        c = db.cursor()
        try:
            from src.domains.mgmt import public as _mgmt_scene_cl
            rows = _mgmt_scene_cl.list_active_scene_nodes()
        except Exception as _e:
            log.warning(f"cleanup_scene_engine_bindings: query scenes failed: {_e}")
            return 0
        now = datetime.now(timezone.utc).isoformat()
        for row_id, nodes_str in rows:
            try:
                nodes = _json.loads(nodes_str or "[]") if nodes_str else []
            except Exception:
                continue
            changed = False
            for node in nodes:
                eids = node.get("engine_runtime_ids") or []
                if not eids:
                    continue
                new_eids = [eid for eid in eids if eid not in rid_set]
                if len(new_eids) != len(eids):
                    node["engine_runtime_ids"] = new_eids
                    changed = True
            if changed:
                try:
                    # P3-4b：场景节点写走 mgmt lib（幂等意图 + expected_hash 防并发覆盖）
                    from src.domains.runtime.engine.scene_nodes_write import (
                        write_scene_nodes as _wsn_cl, content_hash as _ch_cl)
                    _rc_cl = _wsn_cl(_json.dumps(nodes, ensure_ascii=False), row_id,
                                     _ch_cl(nodes_str or ""), c, now, log)
                    if _rc_cl in ("updated", "local", "skipped"):
                        changed_rows.append(row_id)
                    elif _rc_cl == "mismatch":
                        log.warning(f"cleanup_scene_engine_bindings: scene {row_id} "
                                    f"changed concurrently, transform skipped")
                    else:
                        log.warning(f"cleanup_scene_engine_bindings: scene {row_id} "
                                    f"lib write failed, intent queued for retry")
                except Exception as _e:
                    log.warning(f"cleanup_scene_engine_bindings: update scene {row_id} failed: {_e}")
        if commit:
            db.commit()
    return len(changed_rows)


def merge_duplicate_engine_rows(credential_id: int, c=None) -> dict:
    from src.kernel.session_manager import db, db_lock
    _own_tx = c is None
    if _own_tx:
        with db_lock:
            c = db.cursor()
            return _merge_duplicate_engine_rows_locked(credential_id, c, _own_tx)
    return _merge_duplicate_engine_rows_locked(credential_id, c, _own_tx)


def _find_scene_bindings_for_runtime(c, runtime_id: int) -> list:
    import json as _json
    hits = []
    try:
        from src.domains.mgmt import public as _mgmt_scene_find
        rows = _mgmt_scene_find.list_active_scene_bindings()
    except Exception as _e:
        log.warning(f"_find_scene_bindings_for_runtime: query failed: {_e}")
        return hits
    for row_id, repo_key, scene_id, nodes_str in rows:
        try:
            nodes = _json.loads(nodes_str or "[]") if nodes_str else []
        except Exception:
            continue
        for node in nodes:
            eids = node.get("engine_runtime_ids") or []
            if runtime_id in eids:
                hits.append((row_id, repo_key or "", scene_id or "",
                             node.get("tag") or node.get("id") or "", eids))
    return hits

def _find_autopilot_tasks_for_runtime(c, runtime_id: int) -> list:
    import json as _json
    out = []
    try:
        from src.domains.mgmt import public as _mgmt_apb
        rows = _mgmt_apb.list_enabled_autopilot_engine_ids()
    except Exception as _e:
        log.warning(f"_find_autopilot_tasks_for_runtime: query failed: {_e}")
        return out
    for tid, tname, eids_str in rows:
        try:
            eids = _json.loads(eids_str) if eids_str else []
        except Exception:
            continue
        if isinstance(eids, list) and runtime_id in eids:
            out.append({"id": tid, "name": tname or f"task-{tid}"})
    return out


def _engine_uid_by_rid(c, runtime_id) -> str:
    try:
        row = c.execute("SELECT COALESCE(engine_uid,'') FROM agent_runtimes WHERE id=?",
                        (int(runtime_id or 0),)).fetchone()
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def get_detached_engine_hints(scene_row_id: int = 0, runtime_ids: list | None = None,
                              repo_key: str = "") -> dict:
    from src.kernel import db_registry
    out: list = []

    def _degraded(reason: str, exc: Exception) -> dict:
        log.warning(
            f"get_detached_engine_hints: degraded ({reason}) {db_registry.conn_facts('runtime')} "
            f"scene_row_id={scene_row_id} runtime_ids={len(runtime_ids or [])} "
            f"repo_key={repo_key or '-'}: {exc}")
        return {"hints": out, "degraded": True, "reason": reason}

    if not scene_row_id and not runtime_ids:
        return {"hints": out, "degraded": False, "reason": ""}
    _rids: list = list(runtime_ids or [])

    try:
        with db_registry.cursor_for("runtime") as c:
            if scene_row_id:
                c.execute(
                    "SELECT scene_row_id, scene_id, node_tag, runtime_id, runtime_name, "
                    "detached_at, affected_autopilot_tasks "
                    "FROM scene_engine_detach_log WHERE scene_row_id=? AND (rebound_at='' OR rebound_at IS NULL)",
                    (scene_row_id,))
            elif repo_key:
                _ph = ",".join("?" * len(_rids))
                c.execute(
                    "SELECT scene_row_id, scene_id, node_tag, runtime_id, runtime_name, "
                    "detached_at, affected_autopilot_tasks "
                    f"FROM scene_engine_detach_log WHERE runtime_id IN ({_ph}) AND repo_key=? "
                    "AND (rebound_at='' OR rebound_at IS NULL)",
                    (*_rids, repo_key))
            else:
                _ph = ",".join("?" * len(_rids))
                c.execute(
                    "SELECT scene_row_id, scene_id, node_tag, runtime_id, runtime_name, "
                    "detached_at, affected_autopilot_tasks "
                    f"FROM scene_engine_detach_log WHERE runtime_id IN ({_ph}) "
                    "AND (rebound_at='' OR rebound_at IS NULL)",
                    tuple(_rids))
            import json as _json
            for r in c.fetchall():
                try:
                    _aff = _json.loads(r[6]) if r[6] else []
                except Exception:
                    _aff = []
                out.append({
                    "scene_row_id": r[0], "scene_id": r[1] or "", "node_tag": r[2] or "",
                    "runtime_id": r[3], "runtime_name": r[4] or "",
                    # Issue #868 前端 uid 消费：稳定键 uid 优先、id 兜底（旧库缺列降级 ''）
                    "engine_uid": _engine_uid_by_rid(c, r[3]),
                    "detached_at": r[5] or "", "affected_autopilot_tasks": _aff or [],
                })
    except db_registry.DomainUnavailable as e:
        return _degraded("domain", e)
    except Exception as e:
        return _degraded("query", e)
    return {"hints": out, "degraded": False, "reason": ""}

def _detach_dead_engine_bindings() -> dict:
    import json as _json
    from datetime import datetime, timezone
    from src.domains.runtime.engine.health import parse_dt
    from src.kernel.session_manager import db, db_lock

    if _ENGINE_DETACH_AFTER_SECONDS <= 0:
        return {"detached": 0, "disabled": True}

    now = _time.time()
    cutoff_ts = now - _ENGINE_DETACH_AFTER_SECONDS
    stats = {"detached": 0, "scenes_cleaned": 0, "audit_rows": 0}

    with db_lock:
        c = db.cursor()
        # 1. 找离线超阈值且未处理过的引擎
        try:
            c.execute(
                "SELECT id, name, last_seen_at FROM agent_runtimes "
                "WHERE (detached_from_scenes_at='' OR detached_from_scenes_at IS NULL)")
            candidates = c.fetchall()
        except Exception as e:
            log.warning(f"_detach_dead_engine_bindings: query runtimes failed: {e}")
            return stats

        dead = []
        for rid, rname, last_seen in candidates:
            ts = parse_dt(last_seen)
            # 从未心跳（last_seen NULL）的注册残留也视为死引擎
            if ts is None or ts <= cutoff_ts:
                dead.append((rid, rname))
            # ts > cutoff：8h 内有心跳（或从未有过心跳但 detached 标记为空的新行）——不动
        if not dead:
            return stats

        now_iso = datetime.now(timezone.utc).isoformat()
        for rid, rname in dead:
            # 2. 记录被移除前的绑定事实（审计 + detached_engines 提示的数据源）
            bindings = _find_scene_bindings_for_runtime(c, rid)
            affected_tasks = _find_autopilot_tasks_for_runtime(c, rid)

            try:
                cleaned = cleanup_scene_engine_bindings([rid])
                stats["scenes_cleaned"] += cleaned
            except Exception as e:
                log.warning(f"_detach_dead_engine_bindings: cleanup runtime={rid} failed: {e}")
            # 4. 审计留痕（每 scene+node 一行）
                continue

            for row_id, repo_key, scene_id, node_tag, before_ids in bindings:
                try:
                    c.execute(
                        "INSERT INTO scene_engine_detach_log "
                        "(scene_row_id, repo_key, scene_id, node_tag, runtime_id, runtime_name, "
                        "detached_at, reason, affected_autopilot_tasks) VALUES (?,?,?,?,?,?,?,?,?)",
                        (row_id, repo_key, scene_id, node_tag, rid, rname or "",
                         now_iso, "offline_timeout",
                         _json.dumps(affected_tasks, ensure_ascii=False)))
                    stats["audit_rows"] += 1
                except Exception as e:
                    log.warning(f"_detach_dead_engine_bindings: audit insert scene={row_id} failed: {e}")

            # 5. 全部处理完后写幂等标记
            try:
                c.execute(
                    "UPDATE agent_runtimes SET detached_from_scenes_at=? WHERE id=?",
                    (now_iso, rid))
                stats["detached"] += 1
            except Exception as e:
                log.warning(f"_detach_dead_engine_bindings: mark runtime={rid} failed: {e}")
        db.commit()

    if stats["detached"]:
        log.info(f"_detach_dead_engine_bindings: {stats} (threshold={_ENGINE_DETACH_AFTER_SECONDS}s)")
    return stats

def _candidate_reject_reasons(m: dict, cfg: dict, agent_type: str = "",
                              *, tags: list[str] | None = None) -> list:
    reasons = []
    f = cfg.get("filters") or {}
    if not m.get("enabled", True):
        reasons.append("disabled")
    if f.get("only_installed") and not m.get("installed"):
        reasons.append("not_installed")
    if f.get("only_healthy") and not m.get("healthy"):
        reasons.append("healthy=0")
    if f.get("only_online") and not _health_ok(m):
        if (m.get("status") or "") != "online":
            reasons.append(f"status={m.get('status') or 'offline'}")
        else:
            reasons.append(f"stale_heartbeat>{_RUNTIME_STALE_SECONDS}s")
    if (m.get("credential_id") or 0) == 0:
        try:
            from src.domains.mgmt.public import is_known_engine_name
            if not is_known_engine_name(m.get("name") or ""):
                reasons.append("unknown_local_engine")
        except Exception:
            pass
    rid = m.get("runtime_id") or 0
    if rid and agent_type:
        if tags is None:
            try:
                db, lock = _db()
                with lock:
                    c = db.cursor()
                    c.execute("SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1", (rid,))
                    tags = [r[0] for r in c.fetchall()]
            except Exception:
                tags = []
        if agent_type not in tags and "all" not in tags:
            # Issue #3396：角色硬过滤口径已与标签口径同源（engine_capabilities
            # 单一事实源，_filter_by_role/_filter_by_tags 同一把尺子），不再单列
            # role_mismatch——本 reason 即角色不匹配的取证口径。
            reasons.append(f"tag_mismatch({','.join(tags) or 'none'})")
    if rid:
        try:
            from src.domains.runtime.engine.health_scorer import is_healthy as _score_ok
            if not _score_ok(rid):
                reasons.append("health_score_below_threshold")
        except Exception:
            pass
    return reasons

def explain_engine_selection(repo_key: str, agent_type: str, scene_id: str = "",
                             user_id: int = 0, issue_creator: str = "") -> dict:
    out = {"repo": _norm_repo(repo_key), "agent_type": agent_type, "scene_id": scene_id,
           "mode": "legacy", "binding_status": "", "bound_engine_ids": [],
           "bound_engine_uids": [], "candidates": [],
           "pool_engine_ids": "", "selected": None, "selected_scope": "",
           "selected_is_diagnostic": False,
           "org_semantics": "explicit-id/uid binding dispatches by engine identity; "
                            "org_id is a write-side availability scope, not a dispatch filter"}
    try:
        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
        if is_plugin_mode():
            out["mode"] = "plugin"
    except Exception:
        pass
    cfg = load_engine_selection()
    repo = _norm_repo(repo_key)
    if not user_id:
        user_id = _repo_user_id(repo_key, issue_creator=issue_creator)
    engine_ids, engine_uids = [], []
    if scene_id:
        try:
            # Issue #5938：explain 与派发/pool 同源读 binding（uids 优先、ids 回落），
            # 消除 D11 升格后 explain bound 为空的分叉。
            from src.api.pipeline_config import get_scene_engine_binding
            _binding = get_scene_engine_binding(scene_id, agent_type, repo_key=repo, user_id=user_id)
            out["binding_status"] = (_binding or {}).get("status") or ""
            engine_ids = (_binding or {}).get("engine_ids") or []
            engine_uids = (_binding or {}).get("engine_uids") or []
        except Exception:
            engine_ids, engine_uids = [], []
    out["bound_engine_ids"] = list(engine_ids or [])
    out["bound_engine_uids"] = list(engine_uids or [])
    members: list[dict] = []
    if engine_uids:
        members = _attach_loads(dedupe_engines(_engines_by_uids(list(engine_uids), repo, cfg)))
        # uid 为权威形态：bound_engine_ids 回填解析出的 runtime_id，便于与 engine-status 互证
        out["bound_engine_ids"] = [m.get("runtime_id") for m in members if m.get("runtime_id")]
    elif engine_ids:
        members = _attach_loads(dedupe_engines(_engines_by_ids(list(engine_ids), repo, cfg)))
    if members:
        for m in members:
            out["candidates"].append({
                "runtime_id": m.get("runtime_id"), "name": m.get("name") or "",
                "instance": engine_unique_key(m), "scope": m.get("scope") or "",
                "priority": m.get("priority"), "status": m.get("status") or "",
                "healthy": bool(m.get("healthy")), "installed": bool(m.get("installed")),
                "last_seen_at": m.get("last_seen_at") or "",
                "credential_id": m.get("credential_id") or 0,
                "load": m.get("load", 0),
                "reasons": _candidate_reject_reasons(m, cfg, agent_type),
            })
    if scene_id:
        out["pool_engine_ids"] = get_scene_pool_engine_ids(
            scene_id, agent_type, repo_key=repo_key, user_id=user_id, issue_creator=issue_creator)
    # QA 复审意见：取证 selected 必须与 candidates 同一 load 快照、同一选择逻辑，
    # 且不得推进真实轮转序号——复用 _select_rid_from_members 并传 advance=False
    # （peek 下一次序号，只读取证）。无绑定成员时等价 fallback=0 → None。
    # Issue #5938：plugin 广播模式同样输出诊断性 selected（不改变派发行为），
    # 使 explain bound/pool/selected 与 /engine-status 可三方互证。
    if members:
        sel_rid, sel_scope = _select_rid_from_members(
            _filter_by_tags(members, agent_type), cfg, repo_key, agent_type, scene_id,
            advance=False, log_members=members)
        out["selected"] = sel_rid
        out["selected_scope"] = sel_scope
        out["selected_is_diagnostic"] = out["mode"] != "legacy"
    return out

def _scene_binding_members(binding: dict, repo_key: str, cfg: dict) -> tuple:
    uids = (binding or {}).get("engine_uids") or []
    ids = (binding or {}).get("engine_ids") or []
    if uids:
        return (dedupe_engines(_engines_by_uids(uids, _norm_repo(repo_key), cfg)),
                [], list(uids))
    if ids:
        return (dedupe_engines(_engines_by_ids(list(ids), _norm_repo(repo_key), cfg)),
                list(ids), [])
    return [], [], []


def scene_binding_is_bound(scene_id: str, agent_type: str, repo_key: str = "",
                           user_id: int = 0, issue_creator: str = "") -> bool:
    if not scene_id:
        return False
    if not user_id:
        user_id = _repo_user_id(repo_key, issue_creator=issue_creator)
    try:
        from src.api.pipeline_config import get_scene_engine_binding
        binding = get_scene_engine_binding(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
    except Exception:
        return False
    return (binding or {}).get("status") == "bound"


def scene_binding_stage(scene_id: str, agent_type: str, repo_key: str = "",
                        user_id: int = 0, issue_creator: str = "") -> dict:
    out = {"stage": "", "binding_status": "", "engine_ids": [], "engine_uids": [],
           "healthy_ids": [], "details": []}
    if not scene_id:
        out["stage"] = "no_scene"
        return out
    if not user_id:
        user_id = _repo_user_id(repo_key, issue_creator=issue_creator)
    cfg = load_engine_selection()
    try:
        from src.api.pipeline_config import get_scene_engine_binding
        binding = get_scene_engine_binding(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
    except Exception as e:
        out["stage"] = "query_failed"
        out["error"] = str(e)[:200]
        return out
    binding = binding or {}
    out["binding_status"] = binding.get("status") or "no_scene"
    out["engine_ids"] = list(binding.get("engine_ids") or [])
    out["engine_uids"] = list(binding.get("engine_uids") or [])
    status = out["binding_status"]
    if status in ("no_scene", "no_node", "unbound"):
        out["stage"] = status
        return out
    members, ids, uids = _scene_binding_members(binding, repo_key, cfg)
    out["engine_ids"] = ids
    out["engine_uids"] = uids
    if not members:
        out["stage"] = "deregistered"
        return out
    role_members = _filter_by_role(list(members), agent_type) or []
    if not role_members:
        out["stage"] = "tag_filtered"
        out["details"] = [
            {"runtime_id": m.get("runtime_id"), "name": m.get("name") or "",
             "reason": f"tag_mismatch({','.join(_member_role_tags(m)) or 'none'})"}
            for m in members
        ]
        return out
    # 与 pick 实际选择链同一过滤口径（_apply_filters → 健康分 → /tmp 水位）：
    # 诊断的「可派发候选」必须与 _select_rid_from_members 最终可选集合同源，
    # 否则会出现诊断有健康候选而 pick=None（最终 stage=unknown）或反之。
    tmp_ratios: dict = {}
    if _tmp_headroom_guard_on():
        tmp_ratios = _tmp_used_ratios_by_credential(
            [m.get("credential_id") or 0 for m in role_members]) or {}
    scoped = _filter_by_tmp_headroom(_apply_filters(list(role_members), cfg), tmp_ratios)
    if scoped:
        # _select_rid_from_members 对无健康分候选仍会健康兜底选中，故 scoped 非空即非失败。
        healthy = _filter_by_health(scoped)
        healthy_ids = [m.get("runtime_id") for m in healthy if m.get("runtime_id")]
        if not healthy_ids:
            _best = _best_health_fallback(scoped)
            if _best is not None:
                healthy_ids = [_best]
        out["healthy_ids"] = healthy_ids
        return out
    claimable = _backend_claimable(role_members)
    details = []
    for m in role_members:
        if _backend_blocked(m, claimable):
            reason = "backend_unavailable"
        elif not m.get("enabled", True):
            reason = "disabled"
        elif not m.get("installed"):
            reason = "not_installed"
        elif not _health_ok(m):
            if (m.get("status") or "") != "online":
                reason = f"status={m.get('status') or 'offline'}"
            elif not m.get("healthy"):
                reason = "healthy=0"
            else:
                reason = f"stale_heartbeat>{_RUNTIME_STALE_SECONDS}s"
        else:
            reason = "tmp_headroom_exhausted"
        details.append({"runtime_id": m.get("runtime_id"), "name": m.get("name") or "",
                        "reason": reason})
    out["details"] = details
    if any(str(d.get("reason") or "").startswith("stale_heartbeat") for d in details):
        out["stage"] = "heartbeat"
    else:
        out["stage"] = "all_offline"
    return out


def scene_dispatch_failure_reason(scene_id: str, agent_type: str, repo_key: str = "",
                                  user_id: int = 0, issue_creator: str = "") -> str:
    if not scene_id:
        return f"场景未绑定引擎（scene=空, agent={agent_type}），请先为任务绑定场景"
    if repo_key:
        try:
            from src.api.pipeline_config import scene_exists_in_repo
            if not scene_exists_in_repo(scene_id, repo_key, user_id=user_id):
                return (f"场景 {scene_id} 仓内不存在（仓库 {repo_key}，可能绑定了模板场景名"
                        f"而非仓内副本，Issue #541），请重新应用场景后再派发（agent={agent_type}，"
                        f"stage=no_scene）")
        except Exception as _e:
            log.warning(f"scene_dispatch_failure_reason: repo existence check failed: {_e}")
    diag = scene_binding_stage(scene_id, agent_type, repo_key=repo_key,
                               user_id=user_id, issue_creator=issue_creator)
    stage = diag.get("stage") or ""
    ids = diag.get("engine_ids") or []
    uids = diag.get("engine_uids") or []
    _bind = ids or uids
    if stage == "query_failed":
        return (f"场景引擎查询失败（scene={scene_id}, agent={agent_type}，"
                f"{diag.get('error') or 'unknown'}，stage=query_failed），"
                f"严格模式下宁失败不派发（Issue #653），请检查数据库后重试")
    if stage == "no_scene":
        return (f"场景配置不存在（scene={scene_id}, agent={agent_type}, stage=no_scene），"
                f"请重新应用场景后再派发")
    if stage == "no_node":
        return (f"场景 {scene_id} 无该 Agent 节点（agent={agent_type}, stage=no_node），"
                f"请检查场景节点配置")
    if stage == "unbound":
        return f"场景未绑定引擎（scene={scene_id}, agent={agent_type}, stage=unbound），请在场景中为该 Agent 配置引擎"
    if stage == "deregistered":
        return (f"场景绑定的引擎已注销或不存在（scene={scene_id}, agent={agent_type}, "
f"engines={_bind}，stage=deregistered），请检查引擎注册状态后重新配置（Issue #653）")
    if stage == "tag_filtered":
        _detail = "; ".join(
            f"{d.get('name') or '?'}(id={d.get('runtime_id')}):{d.get('reason')}"
            for d in (diag.get("details") or []))
        return (f"场景绑定的引擎均不具备角色 '{agent_type}' 的能力标签"
                f"（scene={scene_id}, agent={agent_type}, engines={_bind}, stage=tag_filtered；"
                f"{_detail or 'no capability tags'}），请在场景中改绑具备该角色能力的引擎")
    if stage in ("heartbeat", "all_offline"):
        _detail = "; ".join(
            f"{d.get('name') or '?'}(id={d.get('runtime_id')}):{d.get('reason')}"
            for d in (diag.get("details") or []))
        _reason = (f"场景绑定的引擎全部离线（scene={scene_id}, agent={agent_type}, engines={_bind}, "
                   f"stage={stage}；{_detail or 'no healthy engine'}），请检查引擎在线状态与心跳"
                   f"（可与 /engine-status 的 reachability 互证）")
        # Issue #5208：逐引擎暴露 heartbeat/health_score/阈值/失败率/命中规则；与场景
        # 编辑页 engine-status 共用同一阈值来源，作为阶段化文案的明细补充。
        try:
            from src.domains.runtime.engine.dispatch_decision import (
                build_dispatch_failure_detail, format_dispatch_failure_reason)
            if ids:
                _fdd = format_dispatch_failure_reason(
                    build_dispatch_failure_detail(
                        list(ids), scene_id=scene_id, agent_type=agent_type))
                if _fdd:
                    _reason = f"{_reason}；{_fdd}"
        except Exception as _de:
            log.warning(f"scene_dispatch_failure_reason: detail build failed: {_de}")
        return _reason
    return (f"场景绑定的引擎当前无可用候选（scene={scene_id}, agent={agent_type}, "
            f"engines={_bind}, stage={stage or 'unknown'}），请检查引擎在线状态")

from src.kernel.repo_key import repo_key_in_params

def _decision_log(event: str, **fields) -> None:
    try:
        payload = {"event": event}
        payload.update(fields)
        log.info("engine_select_decision " + json.dumps(payload, ensure_ascii=False, default=str))
    except Exception:
        pass

def _merge_duplicate_engine_rows_locked(credential_id: int, c, commit: bool) -> dict:
    rid_map = {}
    try:
        rows = c.execute(
            "SELECT id, lower(name), tags_user_set FROM agent_runtimes WHERE credential_id=?",
            (credential_id,)).fetchall()
    except Exception as _e:
        log.warning(f"merge_duplicate_engine_rows: query failed: {_e}")
        return rid_map
    _uid_ready = False
    try:
        from src.domains.runtime.engine.refs_reconcile import columns_exist as _columns_exist
        _uid_ready = (_columns_exist(c, "agent_runtimes", ("engine_uid",))
                      and _columns_exist(c, "engine_capabilities", ("engine_uid",)))
    except Exception:
        _uid_ready = False
    groups = {}
    for rid, lname, tus in rows:
        groups.setdefault(lname, []).append((rid, tus or 0))
    replaced_ids = []
    for lname, items in groups.items():
        if len(items) < 2:
            continue
        items_sorted = sorted(items, key=lambda x: x[0])
        surviving = items_sorted[-1][0]
        replaced = [rid for rid, _ in items_sorted[:-1]]
        try:
            has_cap = c.execute(
                "SELECT 1 FROM engine_capabilities WHERE runtime_id=? LIMIT 1",
                (surviving,)).fetchone()
            if not has_cap:
                for rid in replaced:
                    cap = c.execute(
                        "SELECT 1 FROM engine_capabilities WHERE runtime_id=? LIMIT 1",
                        (rid,)).fetchone()
                    if cap:
                        if _uid_ready:
                            # capabilities 迁移顺带同步 engine_uid 镜像 → 存活行 uid
                            # （存活行 uid 为 NULL 时置 NULL，与 runtime_id 轨道口径一致，
                            # 后续注册回填（engine_uid IS NULL）可再补齐；子查询取存活行
                            # uid，MySQL 更新 engine_capabilities / 子查 agent_runtimes 无同表限制）
                            c.execute(
                                "UPDATE engine_capabilities SET runtime_id=?, "
                                "engine_uid=(SELECT engine_uid FROM agent_runtimes WHERE id=?), "
                                "updated_at=CURRENT_TIMESTAMP WHERE runtime_id=?",
                                (surviving, surviving, rid))
                        else:
                            c.execute(
                                "UPDATE engine_capabilities SET runtime_id=?, "
                                "updated_at=CURRENT_TIMESTAMP WHERE runtime_id=?",
                                (surviving, rid))
                        break
        except Exception as _e:
            log.warning(f"merge_duplicate_engine_rows: migrate capabilities failed: {_e}")
        try:
            if items_sorted[-1][1] == 0 and any(tus for _, tus in items_sorted[:-1]):
                c.execute("UPDATE agent_runtimes SET tags_user_set=1 WHERE id=?", (surviving,))
        except Exception as _e:
            log.warning(f"merge_duplicate_engine_rows: inherit tags_user_set failed: {_e}")
        for rid in replaced:
            rid_map[rid] = surviving
        replaced_ids.extend(replaced)
    if replaced_ids:
        _ph = ",".join("?" * len(replaced_ids))
        try:
            c.execute(f"DELETE FROM engine_capabilities WHERE runtime_id IN ({_ph})", replaced_ids)
            c.execute(f"DELETE FROM agent_runtimes WHERE id IN ({_ph})", replaced_ids)
        except Exception as _e:
            log.warning(f"merge_duplicate_engine_rows: delete replaced rows failed: {_e}")
        if commit:
            db.commit()
    return rid_map


def remap_scene_engine_bindings(rid_map: dict) -> int:
    if not rid_map:
        return 0
    import json as _json
    from datetime import datetime, timezone
    from src.kernel.session_manager import db, db_lock
    changed_rows = []
    with db_lock:
        c = db.cursor()
        try:
            from src.domains.mgmt import public as _mgmt_scene_rm
            rows = _mgmt_scene_rm.list_active_scene_nodes()
        except Exception as _e:
            log.warning(f"remap_scene_engine_bindings: query scenes failed: {_e}")
            return 0
        now = datetime.now(timezone.utc).isoformat()
        for row_id, nodes_str in rows:
            try:
                nodes = _json.loads(nodes_str or "[]") if nodes_str else []
            except Exception:
                continue
            changed = False
            for node in nodes:
                eids = node.get("engine_runtime_ids") or []
                if not eids:
                    continue
                new_eids = [rid_map.get(eid, eid) for eid in eids]
                if new_eids != eids:
                    node["engine_runtime_ids"] = new_eids
                    changed = True
            if changed:
                try:
                    # P3-4b：场景节点写走 mgmt lib（幂等意图 + expected_hash 防并发覆盖）
                    from src.domains.runtime.engine.scene_nodes_write import (
                        write_scene_nodes as _wsn_rm, content_hash as _ch_rm)
                    _rc_rm = _wsn_rm(_json.dumps(nodes, ensure_ascii=False), row_id,
                                     _ch_rm(nodes_str or ""), c, now, log)
                    if _rc_rm in ("updated", "local", "skipped"):
                        changed_rows.append(row_id)
                    elif _rc_rm == "mismatch":
                        log.warning(f"remap_scene_engine_bindings: scene {row_id} "
                                    f"changed concurrently, transform skipped")
                    else:
                        log.warning(f"remap_scene_engine_bindings: scene {row_id} "
                                    f"lib write failed, intent queued for retry")
                except Exception as _e:
                    log.warning(f"remap_scene_engine_bindings: update scene {row_id} failed: {_e}")
        db.commit()
    return len(changed_rows)

def remap_engine_references(rid_map: dict, cid: int = 0, reason: str = "engine_row_replaced") -> dict:
    if not rid_map:
        return {}
    import json as _json
    from src.kernel.session_manager import db, db_lock
    stats = {"scenes": 0, "autopilot_tasks": 0, "devops_agent_session": 0,
             "chat_agent_session": 0, "agent_type": 0, "agent_type_runtime_pool": 0}
    old_ids = list(rid_map.keys())
    _ph = ",".join("?" * len(old_ids))
    with db_lock:
        c = db.cursor()
        try:
            stats["scenes"] = remap_scene_engine_bindings(rid_map)
        except Exception as _e:
            log.warning(f"remap_engine_references: remap scenes failed: {_e}")
        try:
            from src.domains.mgmt import public as _mg_at_pub
            from src.kernel.domain_read import mgmt_lib as _mgmt_lib_at
            _mg_at = _mgmt_lib_at(foreign_only=True)
            for tid, eids_str in _mg_at_pub.list_autopilot_engine_ids_nonempty():
                try:
                    eids = _json.loads(eids_str) if eids_str else []
                except Exception:
                    continue
                if not isinstance(eids, list):
                    continue
                new_eids = [rid_map.get(eid, eid) for eid in eids]
                if new_eids != eids:
                    _new_json = _json.dumps(new_eids)
                    if _mg_at is not None:
                        # P3-5d：mgmt 基表，跨域写走 lib；lib 不可用时回落 owner 域原语
                        # （单库/测试拓扑由 owner 自己路由连接，本域不再持 SQL）
                        try:
                            import hashlib as _hl_at
                            from src.kernel import cross_write as _xw_at
                            _sig_at = _hl_at.sha1(_new_json.encode("utf-8")).hexdigest()[:12]
                            _res_at = _xw_at.submit(
                                "mgmt", "autopilot_engine_ids_set",
                                _xw_at.unique_key(f"autopilot-eids:{tid}:{_sig_at}"),
                                {"task_id": int(tid), "engine_runtime_ids": _new_json},
                                lambda t=tid, j=_new_json: _mg_at.set_autopilot_engine_ids(int(t), j))
                            if _res_at.get("status") == "failed":
                                log.warning(f"remap_engine_references: autopilot task {tid} "
                                            f"queued for retry: {_res_at.get('error')}")
                            else:
                                stats["autopilot_tasks"] += 1
                        except Exception as _e_at:
                            log.warning(f"remap_engine_references: autopilot task {tid} lib path "
                                        f"failed, fallback to owner primitive: {_e_at}")
                            _mg_at_pub.set_autopilot_engine_ids_any(int(tid), _new_json)
                            stats["autopilot_tasks"] += 1
                    else:
                        _mg_at_pub.set_autopilot_engine_ids_any(int(tid), _new_json)
                        stats["autopilot_tasks"] += 1
        except Exception as _e:
            log.warning(f"remap_engine_references: remap autopilot_tasks failed: {_e}")
        for table, col in (("devops_agent_session", "runtime_id"),
                           ("chat_agent_session", "runtime_id"),
                           ("agent_type", "default_runtime_id"),
                           ("agent_type_runtime_pool", "runtime_id")):
            try:
                case = "CASE " + " ".join(
                    f"WHEN {col}={old} THEN {new}" for old, new in rid_map.items()) + f" ELSE {col} END"
                c.execute(f"UPDATE {table} SET {col}={case} WHERE {col} IN ({_ph})", old_ids)
                stats[table] = c.rowcount if c.rowcount and c.rowcount > 0 else 0
            except Exception as _e:
                log.warning(f"remap_engine_references: remap {table}.{col} failed: {_e}")
        db.commit()
    event = {"event": "engine_reference_remap", "credential_id": cid, "reason": reason,
             "engines_affected": len(rid_map), "id_mapping": {str(k): v for k, v in rid_map.items()},
             **stats}
    log.info("engine_change_event: " + _json.dumps(event, ensure_ascii=False))
    return stats


# ===== Issue #5098：派发期瞬时不可达 → 延迟入队重试 =====
def get_scene_bound_engine_ids(scene_id: str, agent_type: str, repo_key: str = "",
                               user_id: int = 0, issue_creator: str = "") -> list:
    if not scene_id:
        return []
    _repo = _norm_repo(repo_key)
    if not user_id:
        user_id = _repo_user_id(repo_key, issue_creator=issue_creator)
    try:
        from src.api.pipeline_config import get_scene_engine_binding
        _binding = get_scene_engine_binding(
            scene_id, agent_type, repo_key=repo_key, user_id=user_id) or {}
    except Exception as _e:
        log.warning(f"get_scene_bound_engine_ids: binding lookup failed scene={scene_id}: {_e}")
        return []
    _uids = _binding.get("engine_uids") or []
    _ids = _binding.get("engine_ids") or []
    if _uids:
        try:
            _members = dedupe_engines(
                _engines_by_uids(_uids, _repo, load_engine_selection()))
            return [int(m["runtime_id"]) for m in _members if m.get("runtime_id")]
        except Exception:
            return []
    return [int(x) for x in _ids if x]


def scene_transient_retry_engine_ids(scene_id: str, agent_type: str, repo_key: str = "",
                                     user_id: int = 0, issue_creator: str = "") -> list:
    _ids = get_scene_bound_engine_ids(
        scene_id, agent_type, repo_key=repo_key, user_id=user_id,
        issue_creator=issue_creator)
    if not _ids:
        return []
    try:
        from src.domains.runtime.engine import service as _svc
        with _svc.db_lock:
            _buckets = _svc._classify_pool_unreachable_reasons(
                _svc._rt_db.cursor(), _ids, agent_type or "",
                repo_key=repo_key or "", task_user_id=user_id or 0)
    except Exception as _e:
        log.warning(f"scene_transient_retry_engine_ids: classify failed scene={scene_id}: {_e}")
        return []
    # Issue #5098 复审：瞬时桶集合单源复用 service 常量，避免两处字面量漂移。
    if any(_buckets.get(_k) for _k in _svc._DISPATCH_TRANSIENT_BUCKETS):
        return _ids
    return []


def resolve_transient_retry_pool_ids_json(scene_id: str, agent_type: str, *,
                                          repo_key: str = "", user_id: int = 0,
                                          issue_creator: str = "", scene_missing: bool = False,
                                          log_prefix: str = "") -> str | None:
    if scene_missing or not scene_id:
        return None
    try:
        _ids = scene_transient_retry_engine_ids(
            scene_id, agent_type, repo_key=repo_key,
            user_id=user_id, issue_creator=issue_creator)
    except Exception as _e:
        log.warning(f"{log_prefix} scene transient retry resolve failed: {_e}")
        return None
    if not _ids:
        return None
    log.warning(f"{log_prefix} scene={scene_id} agent={agent_type} binding all "
                f"transiently unreachable, enqueue for retry ids={_ids} (Issue #5098)")
    return json.dumps(_ids)


def resolve_transient_dispatch_retry_5098(engine_id, pool_engine_ids, scene_id,
                                          agent_type, repo_key="", user_id=0,
                                          scene_missing=False, log_prefix=""):
    if pool_engine_ids is not None:
        return engine_id, pool_engine_ids
    try:
        _retry_json = resolve_transient_retry_pool_ids_json(
            scene_id or "", agent_type, repo_key=repo_key, user_id=user_id,
            scene_missing=scene_missing, log_prefix=log_prefix)
    except Exception as _e:
        log.warning(f"{log_prefix} scene transient retry resolve failed: {_e}")
        return engine_id, pool_engine_ids
    if not _retry_json:
        return engine_id, pool_engine_ids
    if engine_id is None:
        try:
            _ids = json.loads(_retry_json)
            engine_id = int(_ids[0]) if _ids else 0
        except Exception:
            engine_id = 0
    return engine_id, _retry_json
