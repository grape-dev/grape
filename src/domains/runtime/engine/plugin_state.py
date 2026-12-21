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
        log.warning("plugin_state: visibility filters unavailable -> registry-only "
                    f"source (repo={repo_key or '-'}, user={user_id or '-'})")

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


def get_declared_plugins(scene_id: str = "", repo_key: str = "") -> list:
    if not scene_id:
        return []
    try:
        from src.api.pipeline_config import get_pipeline_config
        cfg = get_pipeline_config(scene_id, repo_key=repo_key) or {}
        nodes = cfg.get("nodes") or []
    except Exception:
        return []
    items, seen = [], set()
    for node in nodes:
        if not isinstance(node, dict):
            continue
        plugins = node.get("plugins") or []
        if isinstance(plugins, str):
            plugins = [plugins]
        for p in plugins or []:
            if not isinstance(p, str) or not p.strip():
                continue
            name = p.strip()
            if name in seen:
                continue
            seen.add(name)
            items.append({
                "name": name,
                "version": "",
                "capabilities": "",
                "hooks": ["scene_node"],
                "status": "declared",
                "health": "unknown",
                "fingerprint": "",
                "source": "node_plugins",
            })
            if len(items) >= PLUGIN_LIST_MAX:
                break
        if len(items) >= PLUGIN_LIST_MAX:
            break
    return items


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
        log.warning("plugin_state: disabled-names unavailable -> registry-only "
                    f"(repo={repo_key or '-'})")
        return get_installed_plugins(repo_key, runtime_id, user_id)
    if cached and now - cached[0] < _CAP_CACHE_TTL:
        return [x for x in cached[1] if x and x.get("name") not in disabled][:PLUGIN_LIST_MAX]
    try:
        installed = get_installed_plugins(repo_key, runtime_id, user_id)
    except Exception:
        installed = []
    try:
        declared = get_declared_plugins(scene_id, repo_key)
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
