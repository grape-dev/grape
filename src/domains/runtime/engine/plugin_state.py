import json
import logging
import time

from src.kernel.config import env_int

from src.kernel.plugin_scope import visibility_sql as _visibility_sql

log = logging.getLogger(__name__)

#: 能力清单条目上限（B2 数值证据门，见 docs/issue-5490/pending-values.md）：
#: <undecided: 需插件清单规模分布实测>——默认 20 为工程临时上限（Spec Risks
#: 「防 Prompt 膨胀」定性约束的量化占位），已登记 PR 待决策清单；定值前可经
#: PLUGIN_LIST_MAX env 调整。不得表述为实测/厂商值。
PLUGIN_LIST_MAX = env_int(
    "PLUGIN_LIST_MAX", 20, maximum=200,
    why="能力清单条目上限（B2 待定值：Spec Risks 定性约束的临时工程占位，见 PR #3058 待决策清单；上界 200 防 Prompt 膨胀防护失效）")

_CAP_CACHE: dict = {}
#: 能力缓存 TTL，秒（B2 数值证据门，见 docs/issue-5490/pending-values.md）：
#: <undecided: 需缓存命中/陈旧窗口测量>——默认 60 为临时工程值（在「停用立即生效
#: 需跨进程现查 disabled 名单」与「任务下发 DB 查询频度」之间的折中），登记待决策。
_CAP_CACHE_TTL = env_int(
    "PLUGIN_CAP_CACHE_TTL", 60, maximum=600,
    why="能力缓存 TTL（B2 待定值：临时工程折中，见 PR #3058 待决策清单；上界 600s 防「停用立即生效」语义退化）")


def invalidate_plugin_cache() -> None:
    _CAP_CACHE.clear()


def notify_plugin_installed(repo_key: str = "", name: str = "") -> None:
    invalidate_plugin_cache()


def _normalize_installed_row(row, columns) -> dict:
    d = dict(zip(columns, row))
    name = d.get("name") or d.get("plugin_name") or ""
    if not name:
        return {}
    hooks_raw = d.get("hook_types") or d.get("hooks") or ""
    if isinstance(hooks_raw, str):
        hooks = [h.strip() for h in hooks_raw.replace(";", ",").split(",") if h.strip()]
    elif isinstance(hooks_raw, (list, tuple)):
        hooks = [str(h).strip() for h in hooks_raw if str(h).strip()]
    else:
        hooks = []
    return {
        "name": name,
        "version": d.get("version") or "",
        "capabilities": d.get("capabilities") or "",
        "hooks": hooks or ["runtime_installed"],
        "status": "installed",
        "health": d.get("health") or "unknown",
        "fingerprint": d.get("fingerprint") or "",
        "source": "installed_plugins",
    }


def _read_self_report_plugins(runtime_id: int):
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                "SELECT installed_plugins FROM agent_runtimes WHERE id=?",
                (runtime_id,)).fetchone()
        if row is None:
            return None
        out = []
        for p in json.loads(row[0] or "[]"):
            if not isinstance(p, dict):
                continue
            name = str(p.get("name", "")).strip()
            if not name:
                continue
            out.append({
                "name": name,
                "version": str(p.get("version", "")).strip(),
                "capabilities": "",
                "hooks": ["runtime_installed"],
                "status": str(p.get("status", "installed")).strip() or "installed",
                "health": "unknown",
                "fingerprint": "",
                "source": "runtime_self_report",
            })
        return out
    except Exception:
        return None


def _resolve_user_id(user_id: str = "") -> str:
    uid = str(user_id or "").strip()
    if uid:
        return uid
    try:
        from src.kernel.config import user_var
        return str(user_var.get() or "").strip()
    except Exception:
        return ""


def _read_registry_plugins(repo_key: str = "", user_id: str = "") -> list:
    """读取插件安装注册表 installed 条目（#1089 挂点⑤；description 作能力说明）。

    数据源 = 安装注册表 `grape_t_plugin_registry`（安装事实）；市场表
    `grape_t_plugin` 只答在架，不答已装（#5431）。
    Issue #5509：按当前仓 + 当前用户过滤三档归属；表不存在/查询失败 → []。
    Issue #6605：scope/owner_id 契约列缺失（跨域视图快照漂移）→ 不发必然 1054
    的 SQL，直接返回 []（每进程一条 ERROR，见 _registry_scope_columns_present）。
    """
    if not _registry_scope_columns_present():
        return []
    try:
        from src.kernel.session_manager import db, db_lock
        visible, params = _visibility_sql(repo_key, user_id)
        with db_lock:
            rows = db.cursor().execute(
                "SELECT name, display_name, version, description FROM grape_t_plugin_registry "
                f"WHERE status='installed' AND {visible} ORDER BY name LIMIT ?",
                (*params, PLUGIN_LIST_MAX)).fetchall()
        return [{
            "name": r[0],
            "version": r[2] or "",
            "capabilities": r[3] or "",
            "hooks": ["registry"],
            "status": "installed",
            "health": "unknown",
            "fingerprint": "",
            "source": "grape_t_plugin_registry",
        } for r in rows]
    except Exception:
        return []


def _read_disabled_plugin_names(repo_key: str = "", user_id: str = "") -> set | None:
    """读取当前 context 可见的被停用插件名（Issue #5490 / #5509）。

    只按可见归属行取 disabled：同一名字的个人停用不应影响他人/本仓的 org 行。
    CS3-01（PR #3058 双轨第 1 轮 Critical）：读取失败返回 **None**（不是空集）——
    调用方据此把 B5/自报等未过滤来源整体降级，只保留注册表（自带
    visibility_sql 过滤）兜底，防止停用名单失效让 disabled 插件重新进入能力链。
    「确认无停用」仍返回空集，与失败可区分。
    Issue #6605：scope/owner_id 契约列缺失 → 不发 SQL、返回 None（fail-closed
    与读取失败同语义，走既有 registry-only 降级链）。
    """
    if not _registry_scope_columns_present():
        return None
    try:
        from src.kernel.session_manager import db
        visible, params = _visibility_sql(repo_key, user_id)
        rows = db.cursor().execute(
            f"SELECT name FROM grape_t_plugin_registry WHERE status='disabled' AND {visible}",
            tuple(params)).fetchall()
        return {r[0] for r in rows if r and r[0]}
    except Exception as _e:  # noqa: BLE001 - 失败不抛，但必须与「无停用」可区分
        log.warning(f"plugin_state: disabled-names read failed (repo={repo_key or '-'}): {_e}")
        return None


def _hidden_plugin_names(repo_key: str = "", user_id: str = "") -> set | None:
    """当前 context 不可见的 user/repo 安装名（防止 B5/自报跨用户串味）。

    同名存在任一可见行时不隐藏；org 行始终可见。
    CS3-01（PR #3058 双轨第 1 轮 Critical）：读取失败返回 **None**——调用方据此
    放弃 B5/自报（未过滤）来源，只保留注册表兜底；返回空集 = 确认无隐藏，
    与失败可区分。否则 user/repo 档不可见名单失效，其他用户/仓库的插件名
    会被注入当前任务 prompt（跨用户串味）。
    Issue #6605：scope/owner_id 契约列缺失（r.scope 别名同样 1054）→ 不发 SQL、
    返回 None（fail-closed）。
    """
    if not _registry_scope_columns_present():
        return None
    try:
        from src.kernel.session_manager import db
        visible, params = _visibility_sql(repo_key, user_id)
        # 合并单查（QA Standards-major 的另一选项）：任一 NOT EXISTS 同名可见行即隐藏。
        # 单条只读 SQL 自带一致快照，无需 db_lock，也不破坏「请求路径不排队」约定。
        rows = db.cursor().execute(
            "SELECT DISTINCT r.name FROM grape_t_plugin_registry r "
            f"WHERE r.scope IN ('user','repo') AND NOT ({visible}) "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM grape_t_plugin_registry v "
            f"  WHERE v.name=r.name AND {visible})",
            (*params, *params)).fetchall()
        return {r[0] for r in rows if r and r[0]}
    except Exception as _e:  # noqa: BLE001 - 失败不抛，但必须与「无隐藏」可区分
        log.warning(f"plugin_state: hidden-names read failed (repo={repo_key or '-'}): {_e}")
        return None


def missing_plugin_names(names, repo_key: str = "") -> list:
    wanted = [str(n).strip() for n in (names or []) if str(n).strip()]
    if not wanted:
        return []
    try:
        from src.domains.runtime import public as _rt
        rows = _rt.read_all_any("plugin_known_names")
    except Exception:
        return []
    known = {str(r[0]) for r in (rows or []) if r and r[0]}
    if not known:
        return []
    return [n for n in wanted if n not in known]


def get_installed_plugins(repo_key: str = "", runtime_id: int = 0,
                          user_id: str = "") -> list:
    user_id = _resolve_user_id(user_id)
    disabled = _read_disabled_plugin_names(repo_key, user_id)
    hidden = _hidden_plugin_names(repo_key, user_id)
    # CS3-01（Issue #5490 复审）：过滤名单读取失败（None）→ B5/自报来源
    # 不做可见性过滤，直接弃用；只保留注册表兜底（SQL 自带 visibility 过滤）。
    # 旧形态 fail-open（空集放行全部）会让 disabled 复活 + 跨用户串味。
    filters_ok = disabled is not None and hidden is not None
    if not filters_ok:
        # Issue #6605：降级告警每进程每原因一次（原逐请求 WARNING 在缺列场景刷屏）
        _registry_only_warn_once("filters",
                                  f"repo={repo_key or '-'}, user={user_id or '-'}, "
                                  f"disabled={'none' if disabled is None else 'ok'}, "
                                  f"hidden={'none' if hidden is None else 'ok'}")

    def _drop_disabled(items):
        return [x for x in items
                if x and x.get("name") not in disabled and x.get("name") not in hidden]

    # ① B5 物化表（契约形态一）：表存在且有匹配行即采用；表存在但无行 → 继续源链
    #    过滤不可用（filters_ok=False）时跳过本来源（B5 行未做可见性过滤）
    if filters_ok:
        try:
            from src.kernel.session_manager import db, db_lock
            with db_lock:
                c = db.cursor()
                c.execute("SELECT * FROM installed_plugins LIMIT 0")
                columns = [desc[0] for desc in c.description]
                _where, _params = [], []
                if repo_key:
                    _where.append("(repo_key=? OR repo_key='')")
                    _params.append(repo_key)
                if runtime_id:
                    _where.append("runtime_id=?")
                    _params.append(runtime_id)
                sql = "SELECT * FROM installed_plugins"
                if _where:
                    sql += " WHERE " + " AND ".join(_where)
                sql += " ORDER BY id LIMIT ?"
                _params.append(PLUGIN_LIST_MAX)
                rows = c.execute(sql, tuple(_params)).fetchall()
            items = _drop_disabled([x for x in (_normalize_installed_row(r, columns) for r in rows) if x])
            if items:
                return items[:PLUGIN_LIST_MAX]
        except Exception:
            pass
    if filters_ok and runtime_id and runtime_id > 0:
        self_report = _read_self_report_plugins(runtime_id)
        # 本机直连行（credential_id=0，无 worker 心跳上报）自报恒空 → 设备级清单在
        # 同引擎类型的 worker 行上（设备目录共享，装到 worker 行对直连行同样生效）——
        # 空自报回退同名引擎的 worker 行读取，避免直连会话误判"未安装"。
        if self_report is not None and not self_report:
            try:
                from src.kernel.session_manager import db, db_lock
                with db_lock:
                    _row = db.cursor().execute(
                        "SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,)).fetchone()
                    _eng_name = (_row[0] or "") if _row else ""
                if _eng_name:
                    # Issue #7041：本行 name 已收敛 canonical，但 sibling worker 行可能仍是
                    # 存量别名；按 descriptor 归一后两侧同时命中，避免直连回退漏读。
                    from src.domains.runtime.engine.instances import normalize_engine_name
                    _eng_raw = str(_eng_name or "").strip().lower()
                    _eng_norm = normalize_engine_name(_eng_raw)
                    with db_lock:
                        _wrow = db.cursor().execute(
                            "SELECT id FROM agent_runtimes WHERE lower(name) IN (?,?) AND credential_id>0 "
                            "ORDER BY CASE WHEN lower(name)=? THEN 0 ELSE 1 END, last_seen_at DESC LIMIT 1",
                            (_eng_norm, _eng_raw, _eng_norm)).fetchone()
                    if _wrow:
                        _w_report = _read_self_report_plugins(_wrow[0])
                        if _w_report:
                            return _drop_disabled(_w_report)[:PLUGIN_LIST_MAX]
            except Exception:
                pass
        if self_report is not None:
            return _drop_disabled(self_report)[:PLUGIN_LIST_MAX]
    # ③ 注册表兜底（#1089 挂点⑤）/ ④ 全部不可用 → []
    return _read_registry_plugins(repo_key, user_id)


def _plugin_names(raw) -> list:
    """期望/已装插件列 → 保序去重的名称列表（解码单点在 resolver.parse_plugin_names）。"""
    from src.domains.mgmt.plugins.resolver import parse_plugin_names
    return parse_plugin_names(raw)


def parse_runtime_ids(values) -> list[int]:
    """任意 runtime id 集合（列表 / JSON 串）→ 正整数、保序去重（脏条目丢弃）。"""
    if isinstance(values, str):
        try:
            values = json.loads(values) if values.strip() else []
        except (TypeError, ValueError):
            values = [values]
    out: list[int] = []
    for value in values or []:
        try:
            rid = int(value)
        except (TypeError, ValueError):
            rid = 0
        if rid > 0 and rid not in out:
            out.append(rid)
    return out


def _installed_plugin_names(repo_key: str = "", runtime_id: int = 0,
                            user_id: str = "") -> set | None:
    """目标 runtime 已装载/已安装插件名；无法判定返回 None（未知≠未装载）。

    生产库没有 ``agent_runtimes.installed_plugins`` 自报列（B5 #1088 契约未落库），
    因此已装事实改走 ``get_installed_plugins``——B5 物化表 → worker 自报 → 安装注册表
    的既有口径。空结果既可能来自「确实无插件」也可能来自「来源全不可读」，用注册表
    可读性区分：注册表都读不到才是「未知」，不得当作「未装载」。
    """
    try:
        items = get_installed_plugins(repo_key, runtime_id, _resolve_user_id(user_id))
    except Exception as _e:  # noqa: BLE001 - 读取失败降级为未知，不误报
        log.warning(f"plugin_state: installed plugins read failed "
                    f"(runtime={runtime_id}, repo={repo_key or '-'}): {_e}")
        return None
    names = {p["name"] for p in items if p and p.get("name")}
    if names:
        return names
    try:
        from src.domains.contracts.sandbox_registry_contract import plugin_registry_readable
        plugin_registry_readable()
    except Exception as _e:  # noqa: BLE001 - 注册表不可读 = 事实未知
        log.warning(f"plugin_state: install registry unavailable -> installed unknown "
                    f"(runtime={runtime_id}, repo={repo_key or '-'}): {_e}")
        return None
    return set()


def _runtime_plugin_state(runtime_id: int, repo_key: str = "",
                          user_id: str = "") -> dict | None:
    """目标 runtime 的期望与已装插件（角色标签种子并入期望）。

    行不存在或读库失败返回 None（与「无插件」区分）；已装取
    ``_installed_plugin_names``（B5/注册表口径）；无法判定时为 None（未知），
    调用方不得当作「已装载」。
    """
    if not runtime_id or runtime_id <= 0:
        return None
    try:
        from src.domains.runtime import public as _rt
        row = _rt.read_one_any("agent_runtimes_plugin_state", (int(runtime_id),))
    except Exception as _e:  # noqa: BLE001 - 读失败降级为「未知」，不阻断能力清单
        log.warning(f"plugin_state: plugin state read failed (runtime={runtime_id}): {_e}")
        return None
    if row is None:
        return None
    desired = set(_plugin_names(row[0]))
    try:
        tags = row[1]
        if isinstance(tags, str):
            tags = json.loads(tags) if tags else []
        if not isinstance(tags, list):
            tags = []
        from src.domains.mgmt.plugins.resolver import desired_plugins_for_tags
        desired.update(desired_plugins_for_tags(tags))
    except Exception as _e:  # noqa: BLE001 - 种子派生失败只丢种子，不误判已装
        log.warning(f"plugin_state: desired_plugin seed derive failed (runtime={runtime_id}): {_e}")
    installed = _installed_plugin_names(repo_key, int(runtime_id), user_id)
    return {"desired": desired, "installed": installed}


def _node_pending_names(node: dict) -> set:
    """节点保存时被降级为 ``plugin_pending`` 的插件名（未安装/不在市场）。"""
    from src.domains.mgmt.plugins.resolver import normalize_plugin_names
    return set(normalize_plugin_names(node.get("plugin_pending") or []))


def _node_matches_role(node: dict, agent_type: str) -> bool:
    if not agent_type:
        return False
    return node.get("id") == agent_type or node.get("tag") == agent_type


def get_declared_plugins(scene_id: str = "", repo_key: str = "",
                         runtime_id: int = 0, agent_type: str = "",
                         include_pending: bool = True,
                         fallback_all: bool = True,
                         user_id: str = "") -> list:
    """场景节点声明的插件（status=declared / pending_load / declared_not_loaded）。

    传入 runtime_id 时按目标 runtime 的已装口径（B5/注册表；见
    ``_installed_plugin_names``）判定是否已装载：期望列里有、尚未装载的标
    ``pending_load``；期望列里也没有的标 ``declared_not_loaded``——「声明已保存但
    执行侧不会装载」的显式信号，只有真正装载后才消除。已装事实无法判定时
    ``loaded_unknown=True``（status 保持 declared），与「已装载」不混同。agent_type
    非空时只取该角色节点；fallback_all=True 时无匹配节点回落全场景（存量自定义 tag
    只读展示），写/信号路径传 False 只认本角色节点，避免把其它节点的声明写进该
    runtime。include_pending=False 跳过保存时已降级的 ``plugin_pending`` 项（未安装/
    不在市场，执行侧本就不会装载）。
    """
    if not scene_id:
        return []
    try:
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        cfg = get_pipeline_config(scene_id, repo_key=repo_key) or {}
        nodes = [n for n in (cfg.get("nodes") or []) if isinstance(n, dict)]
    except Exception:
        return []
    if agent_type:
        matched = [n for n in nodes if _node_matches_role(n, agent_type)]
        if matched:
            nodes = matched
        elif not fallback_all:
            return []
    state = _runtime_plugin_state(runtime_id, repo_key, user_id) if runtime_id else None
    installed = state["installed"] if state else None
    items, seen = [], set()
    for node in nodes:
        pending = set() if include_pending else _node_pending_names(node)
        plugins = node.get("plugins") or []
        if isinstance(plugins, str):
            plugins = [plugins]
        for p in plugins or []:
            if not isinstance(p, str) or not p.strip():
                continue
            name = p.strip()
            if name in seen or name in pending:
                continue
            seen.add(name)
            unknown = installed is None
            not_loaded = installed is not None and name not in installed
            pending_load = (not_loaded and name in state["desired"])
            if pending_load:
                status = "pending_load"
            elif not_loaded:
                status = "declared_not_loaded"
            else:
                status = "declared"
            items.append({
                "name": name,
                "version": "",
                "capabilities": "",
                "hooks": ["scene_node"],
                "status": status,
                "declared_not_loaded": not_loaded,
                "pending_load": pending_load,
                "loaded_unknown": unknown,
                "health": "unknown",
                "fingerprint": "",
                "source": "node_plugins",
            })
            if len(items) >= PLUGIN_LIST_MAX:
                break
        if len(items) >= PLUGIN_LIST_MAX:
            break
    return items


def _scene_target_runtime_ids(scene_id: str, agent_type: str, repo_key: str = "",
                              user_id="") -> tuple[list, bool]:
    """场景节点当前可执行的 runtime id 列表 + 是否绑定但无健康引擎。

    返回 ``(ids, bound_unresolved)``：``bound_unresolved=True`` 表示节点配置了引擎
    绑定但解析不到可用实例（全离线）——此时声明插件必然无法装载。
    """
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        uid = 0
    try:
        from src.domains.runtime.public import get_scene_pool_engine_ids
        raw = get_scene_pool_engine_ids(scene_id, agent_type, repo_key=repo_key, user_id=uid)
    except Exception as _e:  # noqa: BLE001 - 解析失败按无目标处理，不误报
        log.warning(f"plugin_state: scene pool resolve failed (scene={scene_id}): {_e}")
        return [], False
    if isinstance(raw, str):
        if not raw.strip():
            return [], False
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return [], False
        return parse_runtime_ids(parsed), False
    if raw is None:
        return [], True
    return [], False


def _role_broadcast_runtime_ids(agent_type: str, repo_key: str = "",
                               user_id="") -> list:
    """可认领该角色的在线广播候选引擎（未绑定节点的目标集），范围与派发同尺。

    仅取 current repo/user scope 内的引擎（``_selector_scope_blocks``）——否则
    跨仓库/跨用户的同角色引擎会被算进目标集，未装载信号对其永久误报。
    """
    try:
        from src.domains.runtime.engine.engine_select import (
            broadcast_claim_role_runtime_ids)
        try:
            uid = int(user_id or 0)
        except (TypeError, ValueError):
            uid = 0
        return broadcast_claim_role_runtime_ids(agent_type, repo_key=repo_key, user_id=uid)
    except Exception as _e:  # noqa: BLE001 - 探测失败按无法确认目标集处理
        log.warning(f"plugin_state: role broadcast candidates resolve failed "
                    f"(agent={agent_type}): {_e}")
        return []


def _resolve_target_runtime_ids(scene_id: str, agent_type: str, repo_key: str = "",
                                user_id="", runtime_ids=None) -> tuple[list, bool]:
    """声明插件的目标 runtime 集合 + 是否存在可装载目标。

    顺序（与派发同源）：显式 runtime_ids > 节点绑定引擎 > 可认领该角色的在线广播
    候选（同 repo/user scope）。``bound_unresolved``（绑定节点但全部离线/解析为空）
    **不回落广播**——绑定是硬约束，回落会把声明写进未绑定引擎。返回
    ``(rids, resolved)``：resolved=False 表示没有任何目标能装载，调用方须按
    「全部声明未装载」处理（与 ``declared_not_loaded_plugins`` 同口径）。
    """
    rids = parse_runtime_ids(runtime_ids)
    if rids:
        return rids, True
    if not agent_type:
        return [], False
    rids, bound_unresolved = _scene_target_runtime_ids(
        scene_id, agent_type, repo_key, user_id)
    if rids:
        return rids, True
    if bound_unresolved:
        return [], False
    rids = _role_broadcast_runtime_ids(agent_type, repo_key, user_id)
    return rids, bool(rids)


def _declared_not_loaded_for_targets(names: list, rids: list, repo_key: str,
                                     user_id="") -> list:
    """名字在目标 runtime 中未装载的子集；已装事实全部无法判定 → 未知，返回 []。"""
    installed_sets = []
    for rid in rids:
        state = _runtime_plugin_state(rid, repo_key, user_id)
        if state is None or state["installed"] is None:
            continue
        installed_sets.append(state["installed"])
    if not installed_sets:
        return []
    loaded = set.intersection(*installed_sets)
    return [n for n in names if n not in loaded]


def declared_not_loaded_plugins(scene_id: str, agent_type: str = "", repo_key: str = "",
                                runtime_ids=None, user_id="") -> list:
    """场景节点声明但目标 runtime 未装载的插件名（显式 declared-not-loaded）。

    目标集：显式 runtime_ids > 节点绑定引擎 > 可认领该角色的在线广播候选（同
    repo/user scope；见 ``_resolve_target_runtime_ids``）。已装取目标 runtime 的已装
    口径（B5/注册表）；任一**可判定**的目标未装载即列出。目标集无法解析（节点绑定
    全灭 / 无候选引擎）→ 全部声明——没有引擎能装载，属实打实的未装载。目标已装事实
    无法判定（未知）→ 不计入信号，未知不得当作未装载。
    """
    declared = get_declared_plugins(scene_id, repo_key, agent_type=agent_type,
                                    include_pending=False, fallback_all=False)
    names = [d["name"] for d in declared]
    if not names:
        return []
    rids, resolved = _resolve_target_runtime_ids(
        scene_id, agent_type, repo_key, user_id, runtime_ids=runtime_ids)
    if not resolved:
        return names
    return _declared_not_loaded_for_targets(names, rids, repo_key, user_id)


def reconcile_declared_plugins(runtime_ids, scene_id: str, repo_key: str = "",
                               agent_type: str = "", user_id="") -> dict:
    """派发/任务环境组装时把场景节点声明插件合并进目标 runtime 的期望插件列。

    只追加缺失项，跳过保存时已降级的 ``plugin_pending`` 项；合并走单条 CAS 写，
    保留控制台并发写入的既有声明。目标集与 ``declared_not_loaded_plugins`` 共用
    ``_resolve_target_runtime_ids``：显式 id 池优先，未绑定节点按可认领该角色的
    在线广播候选解析，绑定节点全部离线（``bound_unresolved``）不回落广播。返回
    ``{"reconciled", "runtimes", "declared_not_loaded"}``——``declared_not_loaded``
    与 ``declared_not_loaded_plugins`` 同口径，无任何目标引擎可装载时即全部声明。
    """
    result = {"reconciled": 0, "runtimes": {}, "declared_not_loaded": []}
    declared = get_declared_plugins(scene_id, repo_key, agent_type=agent_type,
                                    include_pending=False, fallback_all=False)
    names = [d["name"] for d in declared]
    if not names:
        return result
    rids, resolved = _resolve_target_runtime_ids(
        scene_id, agent_type, repo_key, user_id, runtime_ids=runtime_ids)
    if not resolved:
        result["declared_not_loaded"] = names
        return result
    from src.domains.runtime import public as _rt
    for rid in rids:
        try:
            merged = _rt.merge_desired_plugins(rid, names)
            if not merged.get("found"):
                result["runtimes"][rid] = {"added": [], "desired_plugins": [],
                                           "error": "runtime_not_found"}
                continue
            if merged.get("error"):
                # CAS 重试耗尽：声明未进期望列，必须留痕，不能当作成功（added=[] 同形）
                log.warning(f"plugin_state: reconcile cas conflict (runtime={rid}, "
                            f"scene={scene_id}, names={names})")
                result["runtimes"][rid] = {"added": [], "desired_plugins": [],
                                           "error": merged["error"]}
                continue
            result["runtimes"][rid] = {
                "added": merged["added"],
                "desired_plugins": merged["desired_plugins"]}
            result["reconciled"] += len(merged["added"])
        except Exception as _e:  # noqa: BLE001 - 单个 runtime 失败不阻断派发链
            log.warning(f"plugin_state: reconcile failed (runtime={rid}, scene={scene_id}): {_e}")
            result["runtimes"][rid] = {"added": [], "desired_plugins": [], "error": str(_e)}
    if result["reconciled"]:
        invalidate_plugin_cache()
    result["declared_not_loaded"] = _declared_not_loaded_for_targets(
        names, rids, repo_key, user_id)
    return result


def collect_plugin_capabilities(repo_key: str = "", runtime_id: int = 0,
                                scene_id: str = "", user_id: str = "") -> list:
    user_id = _resolve_user_id(user_id)
    cache_key = (repo_key, str(user_id or ""), scene_id, runtime_id)
    now = time.time()
    cached = _CAP_CACHE.get(cache_key)
    # Issue #5490（QA S2）：disabled 名单每次读取时现查，缓存命中也要按最新名单过滤。
    # set_plugin_status 只能清本进程缓存，worker 另有 60s TTL；停用必须在其它进程
    # 的下一次任务下发即生效，不能等 TTL 到期后还在注入已停用插件。
    # 反向的「启用恢复」仍受进程内 TTL 约束（最长 _CAP_CACHE_TTL 秒），属可接受窗口。
    disabled = _read_disabled_plugin_names(repo_key, user_id)
    # CS3-01（Issue #5490 复审）：disabled 名单读取失败（None）→ 缓存/合并链整体跳过，
    # 只走注册表单源（get_installed_plugins 内部已按 filters_ok 降级）。
    if disabled is None:
        _registry_only_warn_once("disabled", f"repo={repo_key or '-'}")
        return get_installed_plugins(repo_key, runtime_id, user_id)
    if cached and now - cached[0] < _CAP_CACHE_TTL:
        return [x for x in cached[1] if x and x.get("name") not in disabled][:PLUGIN_LIST_MAX]
    try:
        installed = get_installed_plugins(repo_key, runtime_id, user_id)
    except Exception:
        installed = []
    try:
        declared = get_declared_plugins(
            scene_id, repo_key, runtime_id=runtime_id, user_id=user_id)
    except Exception:
        declared = []
    merged, seen = [], set()
    for item in installed + declared:
        name = item.get("name")
        if not name or name in seen or name in disabled:
            continue
        seen.add(name)
        merged.append(item)
        if len(merged) >= PLUGIN_LIST_MAX:
            break
    if merged:
        _CAP_CACHE[cache_key] = (now, list(merged))
    return list(merged)


# ── Issue #6605：grape_t_plugin_registry 可见性契约列守卫 ─────────────────────
# 生产根因：非 owner 库只有跨域视图（建视图时刻的列快照）或没有视图，scope/owner_id
# （迁移 202612040006）不在位 → visibility_sql 的每条读取都 1054 → except 吞掉 →
# registry-only 降级 + 逐请求 WARNING 刷屏。守卫口径：
#   · 每进程探测一次（列在位与否在进程生命周期内不变，修复需重启，见部署顺序）；
#   · 缺列：一条 ERROR（表/缺列/期望迁移版本/修复命令），三个读函数不再发 SQL——
#     disabled/hidden 返回 None（fail-closed，复用既有 registry-only 降级链），
#     registry 返回 []；
#   · 探测走 schema_probe 双方言（MySQL 查 information_schema，视图列也在其中；
#     sqlite 走 PRAGMA）。探测失败口径不对称是有意的：column_exists 自身失败
#     按缺列（fail-closed，守住安全过滤）；外层组装失败按在位（fail-open，
#     守卫故障不拦读取）——与 token_resolver 侧「凭据读取保可用」的 fail-open
#     互补：安全过滤宁可误降级，凭据读取宁可多试一次。
_REGISTRY_SCOPE_COLUMNS = ("scope", "owner_id")
_REGISTRY_SCOPE_MIGRATION = "202612040006"
_REGISTRY_SCOPE_REMEDIATION = (
    "owner 库执行迁移 202612040006 后跑 "
    "python3 scripts/domain_view_freshness.py --repair 重建非 owner 库跨域视图"
    "（scripts/view_create_missing_allowlist.txt 已登记 grape_t_plugin_registry），"
    "再重启进程")
_registry_scope_state: "bool | None" = None
#: registry-only 降级已告警的原因（每进程每原因一次，请求增加不新增告警）。
_REGISTRY_ONLY_WARNED: set = set()


def reset_registry_scope_probe() -> None:
    """清空契约列探测与告警去重状态（测试/进程内复检用；无外部副作用）。"""
    global _registry_scope_state
    _registry_scope_state = None
    _REGISTRY_ONLY_WARNED.clear()


def _registry_scope_columns_present() -> bool:
    """grape_t_plugin_registry 的 scope/owner_id 契约列在当前库是否在位。

    每进程探测一次并缓存；缺列只产出一条 ERROR（含修复命令）。

    探测失败的两种口径（均不抛异常，读取继续按降级链走）：
      · ``column_exists`` 自身失败（方言/权限异常）→ 返回 False，按缺列处理
        ——fail-closed：这里守住的是**安全过滤**（disabled/hidden 可见性名单），
        探测故障误判缺列只是退到 registry-only 降级，误判在位才会放行越权数据；
      · 外层组装探测（import/cursor）失败 → 缺列清单为空，按列在位处理
        ——fail-open：守卫自身故障不应拦截读取（保持原行为），读取路径随后
        自行失败并走各自的既有降级。
    """
    global _registry_scope_state
    if _registry_scope_state is not None:
        return _registry_scope_state
    from src.kernel.session_manager import db
    missing: list[str] = []
    try:
        from src.domains.runtime.schema_probe import column_exists
        c = db.cursor()
        missing = [col for col in _REGISTRY_SCOPE_COLUMNS
                   if not column_exists(c, "grape_t_plugin_registry", col)]
    except Exception as _e:  # noqa: BLE001 - 守卫自身故障不拦读取（保持原行为）
        log.warning(f"plugin_state: registry scope probe failed: {_e}")
        missing = []
    if missing:
        log.error(
            "plugin_state: schema drift — grape_t_plugin_registry 缺列 %s"
            "（期望迁移 %s，当前库为基表或跨域视图快照）；可见性读取停用（disabled/"
            "hidden 返回 None、registry 兜底为空），不发必然 1054 的 SQL；"
            "remediation: %s", ",".join(missing), _REGISTRY_SCOPE_MIGRATION,
            _REGISTRY_SCOPE_REMEDIATION)
        _registry_scope_state = False
    else:
        _registry_scope_state = True
    return _registry_scope_state


def _registry_only_warn_once(reason: str, detail: str) -> None:
    """registry-only 降级告警：每进程每原因一次（不随请求数放大）。"""
    if reason in _REGISTRY_ONLY_WARNED:
        return
    _REGISTRY_ONLY_WARNED.add(reason)
    log.warning(f"plugin_state: visibility filters unavailable -> registry-only "
                f"source ({detail})")
