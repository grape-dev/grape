"""运行时插件状态读取（Issue #1090 / 插件市场 C2）。

数据来源（契约对接 + 降级先行），按精确度从高到低：
1. B5（#1088）物化表 `installed_plugins`（repo_key/runtime_id/name/version/
   fingerprint/capabilities/hook_types/health）；表不存在 → 跳过下一来源。
2. C1（#1089 挂点④）真实契约：agent_runtimes.installed_plugins 设备注册自报
   （JSON [{name, version, status}]）。绑定引擎（runtime_id>0）读该行自报为
   事实源（空清单也权威）；行不存在/JSON 损坏 → 跳过下一来源。
3. C1（#1089 挂点⑤）插件安装注册表：`grape_t_plugin_registry` 中
   status='installed' 条目（description 作能力说明）；广播（runtime_id=0）
   无引擎事实源时兜底。
4. 全部来源不可用 → 空清单降级，绝不抛异常、不阻塞任务下发（降级先行）。

判定纪律（Issue #5431 固化，改查询前先读）：
- 市场表不答安装（在架≠已装）：`grape_t_plugin` 是市场表，status 枚举仅
  active/superseded/revoked，只回答「是否在架」；安装事实只查安装注册表
  `grape_t_plugin_registry`（status='installed' 才是已装）。本文件第 ③ 步
  曾误查市场表，条件永不命中 → 兜底链恒空（#5431 根因）。
- 引擎自报不答事实：`agent_runtimes.installed_plugins` 是设备自报，只作
  健康/可用性信号，不得当作平台侧跨引擎的安装事实结论。
- 健康不翻状态：探测失败只降健康分/健康态，不得翻转安装状态；安装事实的
  增删只由 install/uninstall 链路改写。

另有 C1 五类挂点声明（scene.json node.plugins 节点挂点）由 get_declared_plugins
读取，与 installed 源在 collect_plugin_capabilities 合并（同名 installed 优先）。

设计约束（Spec 关键决策）：
- 以 B5 物化状态为唯一事实源，不做运行时二次探测（决策：数据来源 A）；
- 任何读取异常一律降级为空清单，不抛异常、不阻塞任务下发（降级先行）；
- 进程内 TTL 缓存减少任务下发 DB 查询；补装完成后 invalidate_plugin_cache()
  使下一次任务下发读到新能力（恢复闭环）。缓存命中时仍按最新 disabled 名单过滤，
  使「停用」在其它进程（worker）下一次下发立即生效（跨进程只读现查，无需广播）；
  「启用」恢复跨进程最长受 TTL（60s）窗口约束。
"""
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

# (repo_key, scene_id) -> (ts, items)
_CAP_CACHE: dict = {}
#: 能力缓存 TTL，秒（B2 数值证据门，见 docs/issue-5490/pending-values.md）：
#: <undecided: 需缓存命中/陈旧窗口测量>——默认 60 为临时工程值（在「停用立即生效
#: 需跨进程现查 disabled 名单」与「任务下发 DB 查询频度」之间的折中），登记待决策。
_CAP_CACHE_TTL = env_int(
    "PLUGIN_CAP_CACHE_TTL", 60, maximum=600,
    why="能力缓存 TTL（B2 待定值：临时工程折中，见 PR #3058 待决策清单；上界 600s 防「停用立即生效」语义退化）")


def invalidate_plugin_cache() -> None:
    """补装恢复闭环：确认单安装完成后调用，清空能力清单缓存。"""
    _CAP_CACHE.clear()


def notify_plugin_installed(repo_key: str = "", name: str = "") -> None:
    """恢复闭环触发点（契约）：确认单补装完成、B5（#1088）状态回写后由安装链路调用。

    使下一次任务下发的能力清单读取到新插件（Spec AC ④：经确认单补装后，
    Agent 同任务重试或后续任务可恢复完整能力）。

    语义别名：与 invalidate_plugin_cache 当前动作一致（清空能力清单缓存），
    委托实现；保留独立名以表达「补装回写」契约语义，将来若需按 repo_key/name
    精细失效，只需改此处。
    """
    invalidate_plugin_cache()


def _normalize_installed_row(row, columns) -> dict:
    """把 B5 installed_plugins 行归一化为插件条目（宽松字段适配）。"""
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
    """读取绑定引擎的 installed_plugins 自报（#1089 挂点④ / B5 真实契约）。

    返回 None = 行不存在/列缺失/JSON 损坏（继续下一来源）；
    返回 list（可空）= 该引擎自报事实源（空清单也权威，不回退）。
    """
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
    """user_id 缺省时取请求上下文（middleware 设置 user_var），保持调用方兼容。"""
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
        # 单条只读查询不持 db_lock（避免请求路径排队；与 owner_db 读侧约定一致）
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
    """逐项校验插件是否存在（Issue #5462，软引用降级告警用）。

    存在 = 插件市场表 ``grape_t_plugin``（status='active'）或已安装注册表
    ``grape_t_plugin_registry``（status='installed'）有名。查询异常/表缺失一律按
    「存在」处理（返回空 missing），绝不因校验自身故障阻塞聊天提交。
    """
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
        # 两张表都读不到（库/表不可用）→ 不能判定缺失，按存在处理
        return []
    return [n for n in wanted if n not in known]


def get_installed_plugins(repo_key: str = "", runtime_id: int = 0,
                          user_id: str = "") -> list:
    """读取已安装插件清单（源链：B5 物化表 → 绑定引擎自报 → 注册表 → 降级空）。

    - B5 物化表存在且有匹配行 → 直接采用（最精确）；
    - 绑定引擎（runtime_id>0）自报可读 → 该行即事实源（空清单也权威）；
    - 其余（广播/行缺失/自报损坏）→ plugin 注册表 installed 兜底；
    - 全部不可用 → []，不抛异常不阻塞。
    - Issue #5490：所有来源统一剔除注册表 `status='disabled'` 的插件（停用不卸载）。
    - Issue #5509：按 repo_key + user_id 过滤三档归属（个人档不跨用户泄漏）。
    """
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
            pass  # B5 未合入（表不存在）/ schema 漂移 → 继续下一来源
    # ② 绑定引擎自报（#1089 挂点④ 真实契约；自报行未做可见性过滤 → 过滤不可用时跳过）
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
                    with db_lock:
                        _wrow = db.cursor().execute(
                            "SELECT id FROM agent_runtimes WHERE name=? AND credential_id>0 "
                            "ORDER BY last_seen_at DESC LIMIT 1", (_eng_name,)).fetchone()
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
    """读取 C1 五类挂点声明（本期消费 scene.json node.plugins 节点挂点）。

    C1 未合入/节点未声明 plugins → 空清单；读取失败不抛异常。
    """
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
    """汇总插件能力清单（installed + declared 合并去重，同名 installed 优先）。

    任何异常降级为空清单；结果按 (repo_key, user_id, scene_id, runtime_id)
    进程内 TTL 缓存——缓存键必须带 context 防跨用户串味（Issue #5509）。
    """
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
    if merged:  # 空结果不缓存（B5 未合入/表空/自报未落时，下次重查而非把空钉死 TTL）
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
