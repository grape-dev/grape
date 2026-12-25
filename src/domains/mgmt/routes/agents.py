"""Agent 路由：详情、配置、类型元数据"""
from src.kernel.audit.decorators import audited

import json
import asyncio

from fastapi import APIRouter, HTTPException, Depends, Query
from src.api.exception_handlers import INTERNAL_ERROR_MESSAGE

from pydantic import BaseModel

from src.domains.mgmt.user import db as user_db

from src.api.deps import get_current_user_or_api_key, get_bot_token, require_no_session_token

from src.kernel.agent_roles import ROLES, role_to_legacy
from src.kernel.config import log
from src.kernel.db_registry import DomainUnavailable

# 会话/事件/引擎/技能表归运行域：读走 owner 域具名查询或组合原语
from src.domains.runtime import public as _rt_agents  # noqa: E402

from src.kernel.time_utils import normalize_event_time
from src.kernel.subgroup_routing import add_subgroup_routes  # noqa: E402

router = APIRouter(prefix="/api/agents", tags=["agents"])


AGENT_TYPES = [role_to_legacy(r) for r in ROLES]

# Issue #4240：事件统计卡状态集合（单一来源，前端 AgentView EVENT_STATUSES 与之对齐）
EVENT_STATUSES = ("pending", "completed", "running", "failed", "cancelled")

def _update_scene_engine_ids(repo_key: str, agent_type: str, engine_ids: list[int], user_id: int = 0):
    """更新当前场景 node 的引擎绑定（Issue #1208 D11：一律写 uids 清 ids）。

    查找仓库当前应用的场景（managed_repos.dev_scene），更新对应 node：
    - engine_runtime_ids（数字）→ 服务端透明升格解析 engine_uid → 写
      engine_runtime_uids + 清空 engine_runtime_ids + 清空 engine_selector
      （三模式互斥，保存引擎清单即离开标签模式）；
    - uid 解析失败（悬空/未迁移）→ 降级保留 ids 形态（不猜不静默，detach 链负责清理）。
    方案 B：场景只与仓库关联，无 official/user fork 逻辑。

    Issue #1208 v2 审查整改：返回 ("", False)（场景不存在/未更新）或
    (scene_id, had_selector)——had_selector=True 表示本次保存覆盖了原标签(selector)
    模式（显式模式切换），调用方须在响应带 cleared_selector 警告。
    """
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.pipeline_config import _query_scene_by_id, update_custom_scene
    # 查当前场景
    scene_id = ""
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT dev_scene FROM managed_repos WHERE repo_key=?", (repo_key,))
            row = c.fetchone()
            if row and row[0]:
                scene_id = row[0]
    except Exception:
        pass
    if not scene_id:
        return "", False
    # 查场景
    scene_info = _query_scene_by_id(scene_id, repo_key=repo_key)
    if not scene_info:
        return "", False
    # 数字 id → engine_uid（透明升格，D11；悬空项置 None，全部可解析才升格）
    _uids = []
    try:
        from src.domains.mgmt.user.db import get_engine_uid_by_runtime_id
        _uids = [get_engine_uid_by_runtime_id(int(x)) for x in (engine_ids or [])]
    except (TypeError, ValueError):
        _uids = []
    _all_resolved = bool(engine_ids) and all(_uids)
    # 更新 node 的引擎绑定
    nodes = scene_info.get("nodes", [])
    updated = False
    had_selector = False
    for node in nodes:
        if (node.get("tag") or node.get("id", "")) == agent_type:
            _sel = node.get("engine_selector") or {}
            had_selector = bool(isinstance(_sel, dict) and _sel.get("tags"))
            if _all_resolved:
                node["engine_runtime_uids"] = [str(u).strip().lower() for u in _uids if u]
                node["engine_runtime_ids"] = []
            else:
                node["engine_runtime_ids"] = list(engine_ids or [])
                node["engine_runtime_uids"] = []
            node["engine_selector"] = {}
            updated = True
            break
    if updated:
        update_custom_scene(
            scene_id=scene_id, repo_key=repo_key, nodes=nodes)
    return scene_id, had_selector

async def _remove_vod_bot(app_id: str) -> None:
    """从 BotManager 移除 VOD bot（仅在该 app_id 已释放、无其他仓库引用时调用）。"""
    if not app_id:
        return
    try:
        from src.api.main import bot_manager
        if bot_manager and bot_manager.api:
            await bot_manager.remove_bot(app_id)
            log.info(f"VOD IM: removed bot {app_id[:30]} from BotManager (unbind)")
    except Exception as e:
        log.warning(f"VOD BotManager update failed: {e}")

def _unbind_vod_im(repo_key: str) -> tuple[str, str, bool]:
    """VOD IM 解绑清理（Issue #294）：撤销安装 + 清理本仓库群会话。

    A2 收尾：凭证真相源是 grape_t_channel_installation；legacy im_* 三列与 global_im_bot_config
    登记行不再维护。返回 (old_app_id, session_id, released)：
    released=True 表示该 app_id 已无任何其他 active 安装引用（app 级 open_id 随之失效）。
    """
    from datetime import datetime, timezone
    from src.kernel.session_manager import db, db_lock
    # 会话表归运行域：读走 owner 域具名查询（三库独立后进程库≠runtime 库）
    row = _rt_agents.read_one_any("devops_session_vod_id", (repo_key,))
    if not row:
        return "", "", False
    session_id = row[0]
    inst = _active_repo_installation(repo_key)
    old_app_id = str((inst.get("config") or {}).get("app_id", "") or "")
    if not old_app_id:
        return "", session_id, False

    released = False
    try:
        from src.domains.runtime.public import im_db_connection
        conn = im_db_connection()
        try:
            released = int(conn.execute(
                "SELECT COUNT(*) FROM grape_t_channel_installation WHERE legacy_app_id=? "
                "  AND status='active' AND NOT (scope='repo' AND repo_key=?)",
                (old_app_id, repo_key)).fetchone()[0]) == 0
        finally:
            conn.close()
    except Exception as e:
        log.warning(f"VOD IM: install ref check failed: {e}")

    with db_lock:
        c = db.cursor()
        if released:
            c.execute("UPDATE unified_user_mapping SET feishu_open_id='', feishu_name='', app_id='', "
                      "updated_at=? WHERE app_id=?",
                      (datetime.now(timezone.utc).isoformat(), old_app_id))
        # P3-5g：vod_conversations 在 runtime 域
        from src.kernel.domain_read import runtime_lib as _rt_lib_vd
        from src.kernel import cross_write as _xw_vd
        _vd_done = False
        _rt_vd = _rt_lib_vd(foreign_only=True)
        if _rt_vd is not None:
            _rt_vd_ok = _rt_vd
            _vd_done = _xw_vd.submit_if_lib(
                _rt_vd_ok, "runtime", "vod_conversations_delete",
                f"vod-conv-del:{session_id}", {"agent_session_ids": [str(session_id)]},
                lambda: _rt_vd_ok.delete_vod_conversations(agent_session_ids=[str(session_id)]), log)
        if not _vd_done:
            _rt_agents.vod_conversations_delete([session_id])
        db.commit()

    log.info(f"VOD IM: unbound app_id={old_app_id[:30]} repo={repo_key} (released={released})")
    try:
        from src.domains.runtime.public import revoke_installation
        if revoke_installation("repo", repo_key=repo_key, app_id=old_app_id):
            log.info(f"VOD IM: grape_t_channel_installation revoked for {repo_key}")
    except Exception as e:
        log.warning(f"VOD IM: revoke grape_t_channel_installation failed: {e}")
    return old_app_id, session_id, released

def _get_agent_type_meta(agent_type: str) -> dict | None:
    """从 agent_type 表读取 Agent 元数据"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            from src.kernel.domain_read import runtime_lib as _ru_lib_b07f0c_f
            _ru_lib_b07f0c = _ru_lib_b07f0c_f(foreign_only=True)
            if _ru_lib_b07f0c is not None:
                row = _ru_lib_b07f0c.read_one("agent_type_b07f0c", (agent_type,))
            else:
                row = _rt_agents.read_one_any("agent_type_row", (agent_type,))
            if row:
                return {"agent_type": row[0], "display_name": row[1], "description": row[2],
                        "default_backend": row[3] or "", "icon": row[4] or "", "order_num": row[5] or 0,
                        "enable": bool(row[6]) if row[6] is not None else True}
        except Exception as e:
            # Issue #2091/#2096（上游 #10/#15）：缺表/缺列/连接异常不得静默吞成 404「未配置」，
            # 否则真实 SQL 错误全丢、只能进容器查库。记录原始异常并显式 500。
            log.error(f"agent_type query failed for {agent_type}: {e}")
            raise HTTPException(status_code=500, detail={
                "code": 500, "error_code": "AGENT_TYPE_QUERY_FAILED",
                "message": f"agent_type 查询失败: {e}"})
    return None

@router.get("/types")
def list_agent_types():
    """返回所有 Agent 类型的元数据（显示名、图标、描述、颜色等）"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            from src.kernel.domain_read import runtime_lib as _ru_lib_7eae90_f
            _ru_lib_7eae90 = _ru_lib_7eae90_f(foreign_only=True)
            if _ru_lib_7eae90 is not None:
                rows = _ru_lib_7eae90.read_all("agent_type_7eae90", ())
            else:
                rows = _rt_agents.read_all_any("agent_type_all")
        except Exception as e:
            # Issue #2091/#2096：返回 200 空数组会把「查询失败」伪装成「还没有数据」
            log.error(f"agent_type list query failed: {e}")
            raise HTTPException(status_code=500, detail={
                "code": 500, "error_code": "AGENT_TYPE_LIST_FAILED",
                "message": f"agent_type 列表查询失败: {e}"})

    COLORS = {"vod": "var(--pk)", "issue": "var(--r)", "coding": "var(--a)", "qa": "var(--pu)", "sre": "var(--or)"}
    BGS = {"vod": "#fde8f0", "issue": "#fce5e5", "coding": "#e3edfd", "qa": "#f3e9fe", "sre": "#fef0e4"}

    return {"types": [{
        "agent_type": r[0], "display_name": r[1], "description": r[2] or "",
        "default_backend": r[3] or "", "icon": r[4] or "",
        "order_num": r[5] or 0,
        "enable": bool(r[6]) if r[6] is not None else True,
        "color": COLORS.get(r[0], "var(--t2)"),
        "bg": BGS.get(r[0], "var(--bg)"),
    } for r in rows]}

@router.get("/{name}/{owner}/{repo}", operation_id="agents_detail", summary="Get agent config", description="Returns the agent session config (runtime/skill/engine bindings) for name/owner/repo. metrics.total_events is the sum of the five whitelisted statuses (pending/completed/running/failed/cancelled, unknown statuses excluded); the unbounded raw count is returned separately as metrics.total_events_raw.")
def get_agent_detail(name: str, owner: str, repo: str, issue_number: str = "",
                     seq: int = Query(0, ge=0, description="目标事件序号，命中时返回 highlight_seq 并定位所在页"),
                     keyword: str = Query("", description="事件关键词搜索（seq/issue_id/event_type/title/summary/actor）"),
                     page: int = Query(1, ge=1, description="页码，从 1 开始"),
                     page_size: int = Query(10, ge=1, le=100, description="每页条数"),
                     user: dict = Depends(require_no_session_token)):
    if name not in AGENT_TYPES:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"未知 Agent: {name}"})

    meta = _get_agent_type_meta(name)
    if not meta:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"Agent 类型未配置: {name}"})

    from src.kernel.repo_key import to_repo_key
    _owner_repo = f"{owner}/{repo}"
    repo_key = to_repo_key(_owner_repo)

    # 权限校验：用户必须有权访问该仓库
    from src.api.deps import check_repo_access
    check_repo_access(user, repo_key)

    # 同时查全部在册平台前缀（用户可能切换了 provider）——候选集由平台卡目录
    # 派生（repo_key_candidates），gitee/gitlab 等新平台 session 同样命中。
    from src.kernel.repo_key import repo_key_candidates
    _repo_keys = repo_key_candidates(_owner_repo)
    _rk_placeholders = ",".join("?" * len(_repo_keys))

    # Issue #108: 归一化 issue_number → #N 格式，供前端高亮匹配
    highlight_issue_id = ""
    if issue_number:
        _inum = str(issue_number).strip().lstrip("#")
        if _inum:
            highlight_issue_id = f"#{_inum}"

    # Issue #5394：可选 seq 精确定位到「用户点的那一条」事件。目标事件不在
    # 当前页时按 seq 倒序计算出所在页（与 events_search 的过滤口径一致）。
    highlight_seq = int(seq or 0)

    from src.kernel.session_manager import db, db_lock
    session_data = {}
    # Issue #4240：固定下发五个状态键（缺省 0），状态卡之和 = total_events
    event_stats = {st: 0 for st in EVENT_STATUSES}
    # Issue #4240：原始总数与状态计数同源，取不到时置 None（前端回退状态之和，避免冒充原始值）
    total_events_raw = None
    recent_events = []
    events_total = 0
    vod_bot_connected = False
    vod_conversations = []
    _vod_app_id = ""

    # 2026-11-30：三处 GSB（跨节点 HTTP，默认 ReadTimeout 10s，失败还要 failover）
    # 一律在 db_lock 之外取；锁内只留本地单行读。holder 实测曾达 9s+，
    # 把同进程的 /api/issues/mine、/api/auth/refresh 一起拖慢。
    from src.kernel.repo_key import parse_repo_key as _parse_rk_pre
    _provider_pre = "gitcode"
    if _repo_keys:
        _provider_pre, _, _ = _parse_rk_pre(_repo_keys[0])
    from src.domains.mgmt.vcs import create_provider as _create_provider_pre
    _token_col_pre = _create_provider_pre(_provider_pre).session_token_field()

    _gs_row_pre = None
    _gs_row_ok = False   # GSB 成功返回（即使查无会话）→ 不再回落本地读
    _gs_cnts_pre = None
    _gs_ev_pre = None
    _gs_svc_pre = None
    try:
        from src.kernel.gsb.provider import get_service as _gs_pre
        _gs_svc_pre = _gs_pre("runtime")
    except Exception as _ge_pre:  # noqa: BLE001
        log.debug(f"agents: gsb runtime service unavailable: {_ge_pre}")
    # Issue #5394：seq→目标页必须与事件详情行同源（runtime 权威 events）。
    # GSB 可用时由 runtime 服务按同一过滤口径算页；仅 GSB 不可用才回落本地。
    if highlight_seq > 0:
        _target_page = None
        _page_resolved = False
        if _gs_svc_pre is not None:
            try:
                _target_page = _gs_svc_pre.event_seq_page(
                    _repo_keys, name, highlight_seq, keyword=keyword, page_size=page_size)
                _page_resolved = True
            except Exception as _ge_pre:  # noqa: BLE001
                log.debug(f"agents: provider event_seq_page failed, fallback: {_ge_pre}")
        if not _page_resolved:
            _target_page = _rt_agents.event_seq_page(
                _repo_keys, name, highlight_seq, keyword=keyword, page_size=page_size)
        if _target_page:
            page = _target_page

    if _gs_svc_pre is not None:
        try:
            _gs_row_pre = _gs_svc_pre.get_agent_session_row(_repo_keys, name, _token_col_pre)
            _gs_row_ok = True
        except Exception as _ge_pre:  # noqa: BLE001
            log.debug(f"agents: provider agent_session_row failed, fallback: {_ge_pre}")
        try:
            _gs_cnts_pre = _gs_svc_pre.get_event_status_counts(_repo_keys, name)
        except Exception as _ge_pre:  # noqa: BLE001
            log.debug(f"agents: provider event_status_counts failed, fallback: {_ge_pre}")
        try:
            _gs_ev_pre = _gs_svc_pre.search_events(
                _repo_keys, name, keyword=keyword, page=page, page_size=page_size)
        except Exception as _ge_pre:  # noqa: BLE001
            log.debug(f"agents: provider search_events failed, fallback: {_ge_pre}")

    with db_lock:
        c = db.cursor()
        try:
            # FR-21.9: 按 repo_key 前缀选 token 列——GitHub 仓查 repo_github_token
            # 2026-11-30：provider 派生与 GSB 调用已在锁外完成，锁内只做本地回落
            row = _gs_row_pre
            if not _gs_row_ok:
                # 仅「GSB 调用失败/服务不可用」才回落 owner 域本地读；
                # GSB 明确查无会话时保持原语义（不拿本地陈旧行冒充）
                row = _rt_agents.agent_session_row(_repo_keys, name, _token_col_pre)
            if row:
                backend_name = ""
                instance_name_val = ""
                if row[1]:
                    # P4：删视图后 agent_runtimes 只能走 lib 读（白名单查询，未知名会抛错）
                    from src.kernel.domain_read import runtime_lib as _rt_lib_rn
                    _rn_lib = _rt_lib_rn(foreign_only=True)
                    if _rn_lib is not None:
                        brow = _rn_lib.read_one("runtime_name_cred", (row[1],))
                    else:
                        brow = _rt_agents.read_one_any("runtime_name_cred", (row[1],))
                    if brow and brow[0]:
                        backend_name = brow[0]
                        _dev = ""
                        if brow[1]:
                            _d = _rt_agents.read_one_any("credential_device_name", (brow[1],))
                            _dev = _d[0] if _d else ""
                        from src.domains.runtime.public import instance_name
                        instance_name_val = instance_name(brow[0], _dev or "", brow[1] or 0)
                _sub_evts = []
                try:
                    _sub_evts = json.loads(row[9] or "[]") if row[9] else []
                except Exception:
                    _sub_evts = []
                # R25.8: token 脱敏——不原样外发，只返回存在性布尔（前端无引用，grep 确认零消费）
                session_data = {"id": row[0], "runtime": backend_name, "skill": row[2] or "", "skill_id": row[3] or 0, "repo_token_exists": bool(row[4]), "runtime_session_id": row[5], "status": row[6], "last_active_at": row[7],
                               "instance_name": instance_name_val,
                               "runtime_id": row[1] or 0,  # Issue #524: 实际生效引擎 ID（声明/生效区分）
                               "enable": bool(row[8]) if row[8] is not None else True,
                               "subscribe_events": _sub_evts}
        except Exception:
            pass

        # VOD IM — 查询已绑定的群
        if name == "vod" and session_data.get("id"):
            try:
                _vod_rows = _rt_agents.read_all_any("vod_conv_rows_by_session",
                                                    (session_data["id"],))
                vod_conversations = [
                    {"chat_id": r[0], "chat_name": r[1] or "", "runtime_session_id": r[2] or "",
                     "status": r[3], "last_active_at": normalize_event_time(r[4] or "")}
                    for r in _vod_rows
                ]
            except Exception:
                pass
            # A2 收尾：VOD 绑定状态读 grape_t_channel_installation（不再查 legacy 登记行）
            _vod_inst = _active_repo_installation(repo_key)
            _vod_app_id = str((_vod_inst.get("config") or {}).get("app_id", "") or "")
            vod_bot_connected = bool(_vod_app_id)

        try:
            # _cnts 为 None 只代表「锁外那次 GSB 没成功取到」（初值/异常）→ 回落本地读；
            # GSB 成功返回空列表（真的零事件）时是 []，不回落到本地读。
            _cnts = _gs_cnts_pre
            if _cnts is None:
                _cnts = _rt_agents.event_status_counts(_repo_keys, name)
            # Issue #4240：仅回填五状态白名单，未知状态不进状态卡字典（只计入原始总数）
            _raw_total = 0
            for r in _cnts:
                if not r:
                    continue
                _cnt = int(r[1] or 0)
                _raw_total += _cnt
                if r[0] in event_stats:
                    event_stats[r[0]] = _cnt
            # Issue #4240：原始总数由同一份分布求和，含未知状态与回执桶，不受 keyword 影响
            total_events_raw = _raw_total
        except Exception:
            pass

        # Issue #127: 事件历史支持 keyword 搜索 + 分页（替换硬编码 LIMIT 10）
        # 事件检索（keyword LIKE 条件在 owner 域构造）：一次调用拿 (total, rows)
        _rows_ev: list = []
        try:
            # 同 _cnts：None = 锁外 GSB 没成功取到 → 回落本地检索；dict（含空）按原样用。
            _ev = _gs_ev_pre
            if _ev is not None:
                events_total = int(_ev.get("total") or 0)
                _rows_ev = list(_ev.get("rows") or [])
            else:
                events_total, _rows_ev = _rt_agents.events_search(
                    _repo_keys, name, keyword=keyword, page=page, page_size=page_size)
        except Exception as e:
            log.warning(f"agent events search failed (keyword={keyword!r}): {e}")
            events_total = 0
        try:
            recent_events = [
                {"seq": r[0], "event_type": r[1], "title": r[2] or r[1], "actor": r[3] or "",
                 "summary": r[4] or r[2] or r[1],
                 "status": r[5], "created_at": normalize_event_time(r[6]),
                 "backend": r[7] or "", "skill": r[8] or "",
                 "exit_code": r[9], "duration": r[10],
                 "started_at": normalize_event_time(r[11] or ""), "completed_at": normalize_event_time(r[12] or ""),
                 "issue_id": r[13] or "", "repo_key": r[14] or ""}
                for r in _rows_ev
            ]
        except Exception as e:
            log.warning(f"agent events search query failed (keyword={keyword!r}): {e}")

    # 事件列表与事件详情/看板同口径：留痕行下发 is_trace / trace_kind /
    # receipt_kind / origin_event_seq，失败回执才能按业务结论着色而非按
    # status=completed 显示成功（Issue #7421）。
    # events 表归 runtime 域：装配统一走 runtime/public 入口
    # attach_event_trace_origins（域内自持读通道与锁，A11），mgmt 不再
    # `db_pair("runtime")` 直取跨域句柄；ImportError 显式上抛（CS3-01：
    # 旧路径导入失败被吞会让回执装配恒定跳过、失败回执显示成功）。
    try:
        _rt_agents.attach_event_trace_origins(recent_events)
    except ImportError:
        raise
    except DomainUnavailable as e:
        log.warning(f"agent events trace origins unavailable: {e}")
        raise
    except Exception as e:  # noqa: BLE001 - 展示增强，不得影响详情读取
        log.warning(f"agent events trace origins skipped: {e!r}")

    COLORS = {"vod": "var(--pk)", "issue": "var(--r)", "coding": "var(--a)", "qa": "var(--pu)", "sre": "var(--or)"}
    BGS = {"vod": "#fde8f0", "issue": "#fce5e5", "coding": "#e3edfd", "qa": "#f3e9fe", "sre": "#fef0e4"}

    # 当前配置技能的 scope（用于前端下拉回显同名技能）
    skill_scope = ""
    if session_data.get("skill_id"):
        try:
            with db_lock:
                c = db.cursor()
                row = _rt_agents.read_one_any("skill_scope_by_id", (session_data["skill_id"],))
                skill_scope = row[0] if row else ""
        except Exception:
            pass

    # 当前引擎集合（从场景 node 的 engine_runtime_ids 读取，前端回显多选）
    pool = []
    _eids = []  # Issue #524: 场景声明引擎集合（声明配置），供 declared/effective 区分
    try:
        from src.domains.runtime.public import instance_name
        from src.domains.mgmt.pipeline_config import get_scene_engine_ids
        from src.kernel.session_manager import db, db_lock
        # Issue #1310：凭据名（runtime_credentials.name）查询；本机直连（cid=0）回退 host_name
        def _lookup_worker_name(_p):
            _cid = _p.get("credential_id") or 0
            _wname = ""
            try:
                with db_lock:
                    c = db.cursor()
                    if _cid:
                        from src.kernel.domain_read import runtime_lib as _ru_lib_f8ea2f_f
                        _ru_lib_f8ea2f = _ru_lib_f8ea2f_f(foreign_only=True)
                        if _ru_lib_f8ea2f is not None:
                            _wr = _ru_lib_f8ea2f.read_one("runtime_credentials_f8ea2f", (_cid,))
                        else:
                            _wr = _rt_agents.read_one_any("credential_name", (_cid,))
                        _wname = (_wr[0] or "") if _wr else ""
                    else:
                        from src.kernel.domain_read import runtime_lib as _rt_lib_wn
                        _wn_lib = _rt_lib_wn(foreign_only=True)
                        if _wn_lib is not None:
                            _wr = _wn_lib.read_one("runtime_host_name", (_p.get("runtime_id") or 0,))
                        else:
                            _wr = _rt_agents.read_one_any("runtime_host_name",
                                                         (_p.get("runtime_id") or 0,))
                        _wname = (_wr[0] or "") if _wr else ""
            except Exception:
                _wname = ""
            return _wname
        # 查当前场景（Issue #524: 从 managed_repos.dev_scene 解析，声明配置来源）
        _scene_id = ""
        try:
            with db_lock:
                c.execute("SELECT dev_scene FROM managed_repos WHERE repo_key IN ({}) LIMIT 1".format(_rk_placeholders),
                          tuple(_repo_keys))
                _sr = c.fetchone()
            if _sr and _sr[0]:
                _scene_id = _sr[0]
        except Exception:
            pass
        _uid = user.get("id", 0) if isinstance(user, dict) else 0
        def _lookup_worker_name(_p):
            """Issue #1310：凭据名（runtime_credentials.name）；本机直连回退 host_name。"""
            _cid = _p.get("credential_id") or 0
            _wname = ""
            try:
                if not _cid:
                    from src.kernel.domain_read import runtime_lib as _rt_lib_wn2
                    _wn2_lib = _rt_lib_wn2(foreign_only=True)
                    if _wn2_lib is not None:
                        _wr = _wn2_lib.read_one("runtime_host_name", (_p.get("runtime_id") or 0,))
                        _wname = (_wr[0] or "") if _wr else ""
                        return _wname
                _wr = (_rt_agents.read_one_any("credential_name", (_cid,)) if _cid
                       else _rt_agents.read_one_any("runtime_host_name",
                                                    (_p.get("runtime_id") or 0,)))
                _wname = (_wr[0] or "") if _wr else ""
            except Exception:
                _wname = ""
            return _wname

        _eids = get_scene_engine_ids(_scene_id, name, repo_key=repo_key, user_id=_uid)
        if _eids:
            from src.domains.runtime.public import _engines_by_ids, load_engine_selection, _norm_repo
            _cfg = load_engine_selection()
            _repo = _norm_repo(repo_key)
            pool = _engines_by_ids(_eids, _repo, _cfg)
            for _p in pool:
                _p["instance_name"] = instance_name(_p.get("name") or "engine", _p.get("device_name") or "", _p.get("credential_id") or 0)
                _p["worker_name"] = _lookup_worker_name(_p)  # Issue #1310：引擎 chip 显示「引擎名（凭据名）」
    except Exception:
        pass

    # 引擎绑定真实性同步 §4.3：该仓库场景有引擎被系统解绑且未重绑 → 前端编辑页提示条
    detached_engines = []
    detached_engines_degraded = False
    detached_engines_unavailable_reason = ""
    try:
        from src.kernel.session_manager import db as _sdb, db_lock as _slock
        with _slock:
            _sc = _sdb.cursor()
            _sc.execute("SELECT dev_scene FROM managed_repos WHERE repo_key IN ({})".format(_rk_placeholders),
                        tuple(_repo_keys))
            _r = _sc.fetchone()
            _dev_scene = _r[0] if _r else ""
        if _dev_scene:
            with _slock:
                _sc = _sdb.cursor()
                _sc.execute("SELECT id FROM devops_pipeline_scene WHERE scene_id=? AND repo_key IN ({}) LIMIT 1".format(_rk_placeholders),
                            (_dev_scene, *_repo_keys))
                _sr = _sc.fetchone()
            if _sr:
                from src.domains.runtime.public import get_detached_engine_hints
                # Issue #3909：返回 {hints, degraded, reason}——「查询失败」不得与「无解绑」同形
                _det = get_detached_engine_hints(scene_row_id=_sr[0])
                detached_engines = _det.get("hints") or []
                detached_engines_degraded = bool(_det.get("degraded"))
                detached_engines_unavailable_reason = _det.get("reason") or ""
    except Exception as _de:
        log.warning(f"get_agent_detail: detached_engines lookup failed: {_de}")
        detached_engines_degraded = True
        detached_engines_unavailable_reason = detached_engines_unavailable_reason or "query"

    return {
        "agent_type": name,
        "display_name": meta["display_name"],
        "icon": meta["icon"],
        "description": meta["description"],
        "color": COLORS.get(name, "var(--t2)"),
        "bg": BGS.get(name, "var(--bg)"),
        "backend": session_data.get("instance_name") or session_data.get("backend", ""),
        "backends": [p.get("instance_name") or p.get("name") for p in pool],  # 引擎集合（多选回显）
        "pool": pool,  # 完整集合信息（含 priority/status 等）
        "declared_runtime_ids": _eids or [],  # Issue #524: 场景声明的引擎集合（声明配置）
        "effective_runtime_id": session_data.get("runtime_id", 0),  # Issue #524: 实际生效引擎（生效配置）
        "detached_engines": detached_engines,  # 被系统解绑的引擎提示（引擎绑定真实性同步 §4.3）
        # Issue #3909：解绑提示不可用（runtime 域不可达/查询失败）时显式标记，
        # 前端渲染「解绑信息暂不可用」，不再把「查询失败」画成「无解绑」
        "detached_engines_degraded": detached_engines_degraded,
        "detached_engines_unavailable_reason": detached_engines_unavailable_reason,
        "skill": session_data.get("skill", ""),
        "skill_id": session_data.get("skill_id", 0),
        "skill_scope": skill_scope,
        "repo_token_exists": bool(session_data.get("repo_token_exists", False)),
        "subscribe_events": session_data.get("subscribe_events", []),
        "status": session_data.get("status", "idle"),
        "last_active": session_data.get("last_active_at", ""),
        "metrics": {
            "total_events": sum(event_stats.values()),
            "total_events_raw": total_events_raw,
            "event_stats": event_stats,
        },
        "recent_events": recent_events,
        "events_total": events_total,
        "events_page": page,
        "events_page_size": page_size,
        "highlight_issue_id": highlight_issue_id,
        "highlight_seq": highlight_seq,
        "im": {
            "im_app_id": _vod_app_id,
            "connected": vod_bot_connected,
            "conversations": vod_conversations,
        } if name == "vod" else None,
    }

class AgentConfig(BaseModel):
    backend: str = ""  # 无字面默认（engine-selection-design.md v2）：单引擎由 backends 集合派发解析
    backends: list[str] | None = None  # 引擎集合（1..N 引擎实例名）
    skill: str = ""  # 兼容旧前端（按名称保存）；新前端传 skill_id 直传
    skill_id: int = 0  # 新：直接传 skill 主键 id，避免同名 skill 误命中
    skill_scope: str = ""  # 兼容旧前端（official / repo / user）
    enable: bool | None = None
    subscribe_events: list | None = None
    im_app_id: str = ""
    im_app_secret: str = ""
    im_unbind: bool = False  # Issue #294：显式解绑标记（防普通保存误清既有 IM 绑定）

@router.post("/{name}/{owner}/{repo}/clean", operation_id="agents_clean", summary="Clean agent session", description="Cleans an agent session by clearing runtime_session_id; a new session is created on the next event.")
@audited
def clean_agent_session(name: str, owner: str, repo: str,
                              user: dict = Depends(require_no_session_token)):
    """清理 Agent 会话：将 devops_agent_session.runtime_session_id 置空。

    clean 之后清除 runtime_session_id，下一次事件到来时会创建新的 runtime_session_id
    （Agent 重新开始全新上下文，不延续历史对话）。
    """
    if name not in AGENT_TYPES:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"未知 Agent: {name}"})

    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    # 前缀按 managed_repos 解析（裸 to_repo_key 恒 gitcode:，gitee/github 托管仓会落到错行）
    repo_key = resolve_managed_repo_key(owner, repo) or to_repo_key(f"{owner}/{repo}")
    # 清会话是写动作：只读可见（组织成员）不授予写权限（Issue #6981）。
    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, repo_key, "repo.settings.write")
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        # P3-5g：devops_agent_session 在 runtime 域；需要 rowcount 判"是否清理了会话"
        from src.kernel.domain_read import runtime_lib as _rt_lib_cs
        from src.kernel import cross_write as _xw_cs
        _cs_n: dict = {}
        _rt_cs = _rt_lib_cs(foreign_only=True)
        _cs_done = False
        if _rt_cs is not None:
            _rt_cs_ok = _rt_cs

            def _apply_cs() -> None:
                _cs_n["n"] = _rt_cs_ok.clear_agent_session_runtime(repo_key, name)

            _cs_done = _xw_cs.submit_if_lib(
                _rt_cs_ok, "runtime", "agent_session_runtime_clear",
                f"agent-sess-clear:{repo_key}:{name}", {"repo_key": repo_key, "agent_type": name},
                _apply_cs, log)
        if _cs_done:
            updated = int(_cs_n.get("n") or 0)
        else:
            updated = _rt_agents.exec_any("devops_session_reset_runtime_session", (repo_key, name))
        db.commit()
    log.info(f"Agent session cleaned: repo={repo_key}, agent={name}, rows={updated}")
    return {"message": "Agent 会话已清理（runtime_session_id 已置空）", "cleaned": updated > 0, "agent_type": name}

@router.put("/{name}/{owner}/{repo}", operation_id="agents_update", summary="Update agent config", description="Updates the agent session config (engine/skill/IM bindings).")
@audited
async def update_agent_config(name: str, owner: str, repo: str, body: AgentConfig,
                              user: dict = Depends(require_no_session_token)):
    if name not in AGENT_TYPES:
        raise HTTPException(status_code=404, detail={"code": 404, "message": f"未知 Agent: {name}"})

    from src.kernel.repo_key import to_repo_key
    from src.domains.mgmt.user.db import resolve_managed_repo_key
    # 前缀按 managed_repos 解析（裸 to_repo_key 恒 gitcode:，gitee/github 托管仓会落到错行）
    repo_key = resolve_managed_repo_key(owner, repo) or to_repo_key(f"{owner}/{repo}")
    # 改 Agent 配置是写动作：只读可见（组织成员）不授予写权限（Issue #6981）。
    from src.api.deps import check_repo_write_access
    check_repo_write_access(user, repo_key, "repo.settings.write")

    app_secret = ""
    # R25.9 回声治理：保存 Agent 配置不触碰 token——session 行只允许存用户显式
    # 配置的 agent 专属 token（AgentConfig 无 token 字段，原 read_stored_token 取到
    # 的是 bot/用户级值回填，导致第 1 级命中 bot token → 自循环检测放行 → 回声）。
    # upsert 传 None = 保留既有 session token。

    from src.kernel.session_manager import db, db_lock

    # VOD IM 配置（A2 收尾）：凭证只落 grape_t_channel_installation；独占校验查 active 安装行，
    # legacy im_* / global_im_bot_config 不再读写。
    old_app_id = ""
    _vod_unbind_session_id = ""
    _vod_unbind_released = False
    _vod_im_unbind = bool(name == "vod" and body.im_unbind)
    if _vod_im_unbind:
        # Issue #294：显式解绑（im_unbind=true）——撤销安装 + 清理群会话
        old_app_id, _vod_unbind_session_id, _vod_unbind_released = _unbind_vod_im(repo_key)
    elif name == "vod" and body.im_app_id:
        app_secret = body.im_app_secret
        _inst = _active_repo_installation(repo_key)
        _inst_cfg = (_inst.get("config") or {})
        old_app_id = str(_inst_cfg.get("app_id", "") or "")
        if app_secret == "********":
            app_secret = str(_inst_cfg.get("app_secret", "") or "")
        if app_secret:
            # 类型独占校验：该 app_id 是否已被 user 轨（Chat）的 active 安装占用
            from src.domains.runtime.public import im_db_connection as _ew_db_conn
            _conn = _ew_db_conn()
            try:
                _holders = _conn.execute(
                    "SELECT scope FROM grape_t_channel_installation WHERE legacy_app_id=? AND status='active'",
                    (body.im_app_id,)).fetchall()
            finally:
                _conn.close()
            if any(str(r[0]) == "user" for r in _holders):
                raise HTTPException(status_code=400, detail={"code": 400, "message": "该凭证已被 Chat Agent 使用，不能同时绑定 VOD Agent 和 Chat Agent"})
            if old_app_id and old_app_id != body.im_app_id:
                # P3-5g：vod_conversations 在 runtime 域
                from src.kernel.domain_read import runtime_lib as _rt_lib_vr
                from src.kernel import cross_write as _xw_vr
                _vc_done = False
                _rt_vr = _rt_lib_vr(foreign_only=True)
                if _rt_vr is not None:
                    _rt_vr_ok = _rt_vr
                    _vc_done = _xw_vr.submit_if_lib(
                        _rt_vr_ok, "runtime", "vod_conversations_delete",
                        f"vod-conv-del-repo:{repo_key}", {"repo_key": repo_key},
                        lambda: _rt_vr_ok.delete_vod_conversations(repo_key=repo_key), log)
                if not _vc_done:
                    _rt_agents.vod_conversations_delete_by_repo(repo_key)
                log.info(f"VOD IM: cleaned conversations for {repo_key}")

    # Issue #294：解绑-only 请求（未带引擎/技能/订阅信息）→ 仅清 IM 三字段，保留其余 Agent 配置
    if _vod_im_unbind and body.backends is None and not body.skill and not body.skill_id and body.subscribe_events is None:
        session_id = _vod_unbind_session_id
        if not session_id:
            from src.api.session_store import upsert_agent_session
            session_id = upsert_agent_session(
                repo_key=repo_key, agent_type=name,
            )
        # 旧 IM（BotManager）已下线：解绑后由新引擎下一轮扫描（≤30s）让渡，无需手工摘 bot
        return {"message": "Agent 配置已更新", "session_id": session_id}

    # Issue #1208 v2 审查整改：engine_selector 仅在显式模式切换时清除（见引擎配置分支）
    _cleared_selector = False
    # ---- 引擎配置：写入场景 node 的 engine_runtime_ids ----
    # backends 显式提供 → 解析为 runtime_id 列表，更新当前场景 node；
    # 无场景则为空（全广播/兜底）。
    if body.backends is not None:
        from src.domains.runtime.public import resolve_instance_id, scope_of_runtime
        from src.domains.mgmt.user.db import get_runtime_id_by_name
        rids = []
        for bn in body.backends:
            # Issue #646：优先按 uid 字符串解析（服务端校验 fail-fast）；
            # 其次按数字 ID 解析（前端传 runtime_id）；非数字才按名字解析
            from src.kernel.engine_uid import is_uid_str
            if isinstance(bn, str) and is_uid_str(bn.strip()):
                from src.domains.mgmt.user.db import get_runtime_id_by_engine_uid
                _rid = get_runtime_id_by_engine_uid(bn.strip().lower())
                if not _rid:
                    raise HTTPException(status_code=400, detail={
                        "code": 400, "message": f"引擎 uid 无效: {bn.strip()}（请从引擎详情面板复制有效 uid）"})
                rids.append(_rid)
                continue
            _rid = None
            try:
                _rid = int(bn)
                # 校验 ID 存在
                from src.kernel.domain_read import runtime_lib as _rt_lib_ex
                _ex_lib = _rt_lib_ex(foreign_only=True)
                if _ex_lib is not None:
                    if not _ex_lib.read_one("runtime_exists", (_rid,)):
                        _rid = None
                else:
                    with db_lock:
                        c2 = db.cursor()
                        _rt_agents.read_one_any("runtime_exists_any", (_rid,))
                        if not c2.fetchone():
                            _rid = None
            except (ValueError, TypeError):
                pass
            if _rid is None:
                _rid = resolve_instance_id(bn)
            if _rid is None:
                _rid = get_runtime_id_by_name(bn)
            if not _rid:
                raise HTTPException(status_code=400, detail={"code": 400, "message": f"未知引擎: {bn}"})
            rids.append(_rid)
        # Issue #1208 v2 审查整改：engine_selector 只允许显式模式切换清除——
        # 空清单保存（backends=[]）且节点当前处于标签(selector)模式 → 拒绝 400
        # （避免把 selector 模式静默清成全广播）；非空清单保存 = 显式离开标签模式，
        # 清空合法但响应必须带 cleared_selector 警告。
        if not rids:
            try:
                from src.domains.mgmt.pipeline_config import get_pipeline_config
                # G-01（A6）：async 路由内同步读经 to_thread——dev_scene 单行
                # fetchone 读持 db_lock 会卡事件循环（守卫实测该形态复发四次）
                def _fetch_dev_scene_row(_rk):
                    from src.kernel.session_manager import db as _sdb, db_lock as _sdl
                    with _sdl:
                        _c1 = _sdb.cursor()
                        _c1.execute("SELECT dev_scene FROM managed_repos WHERE repo_key=?", (_rk,))
                        return _c1.fetchone()
                _dev_scene_row = await asyncio.to_thread(_fetch_dev_scene_row, repo_key)
                _ds = (_dev_scene_row[0] if _dev_scene_row else "") or ""
                if _ds:
                    _pc = get_pipeline_config(_ds, repo_key=repo_key)
                    if _pc and not _pc.get("fallback"):
                        for _n in _pc.get("nodes") or []:
                            if (_n.get("tag") or _n.get("id", "")) == name:
                                _sv = _n.get("engine_selector") or {}
                                if isinstance(_sv, dict) and _sv.get("tags"):
                                    raise HTTPException(status_code=400, detail={
                                        "code": 400, "message": (
                                            "该 Agent 当前为标签(selector)模式，空引擎清单保存会静默离开标签模式"
                                            "（变为全广播）——请改为显式选择引擎清单，或在场景编辑中调整/清除标签后重试"
                                            "（Issue #1208）")})
                                break
            except HTTPException:
                raise
            except Exception as _pre_e:
                log.warning(f"Agent engine config: selector mode precheck failed: {_pre_e}")
        # 更新场景 node 的 engine_runtime_ids
        try:
            _, _had_sel = _update_scene_engine_ids(repo_key, name, rids, user.get("id", 0))
            _cleared_selector = bool(_had_sel)
        except Exception as e:
            log.warning(f"Agent engine config: update scene node failed: {e}")
        # 引擎绑定真实性同步 §4.3：场景侧重绑 → 该 (场景, 节点) 的解绑审计标记 rebound，
        # 编辑页提示条消失。按 node_tag 精确清（不动其他节点/其他场景的审计）。
        try:
            from datetime import datetime, timezone
            with db_lock:
                c3 = db.cursor()
                c3.execute("SELECT dev_scene FROM managed_repos WHERE repo_key=?", (repo_key,))
                _r = c3.fetchone()
                _dev_scene = _r[0] if _r else ""
            if _dev_scene:
                with db_lock:
                    c3.execute(
                        "SELECT id FROM devops_pipeline_scene WHERE scene_id=? AND repo_key=? LIMIT 1",
                        (_dev_scene, repo_key))
                    _sr = c3.fetchone()
                if _sr:
                    _now = datetime.now(timezone.utc).isoformat()
                    # P3-5h：scene_engine_detach_log 在 runtime 域
                    from src.kernel.domain_read import runtime_lib as _rt_lib_dl
                    from src.kernel import cross_write as _xw_dl
                    _dl_n: dict = {}
                    _dl_done = False
                    _rt_dl = _rt_lib_dl(foreign_only=True)
                    with db_lock:
                        if _rt_dl is not None:
                            _rt_dl_ok = _rt_dl

                            def _apply_dl() -> None:
                                _dl_n["n"] = _rt_dl_ok.mark_detach_rebound(_sr[0], name, _now)

                            _dl_done = _xw_dl.submit_if_lib(
                                _rt_dl_ok, "runtime", "detach_log_rebound",
                                f"detach-rebound:{_sr[0]}:{name}", {"scene_row_id": _sr[0],
                                                                    "node_tag": name, "rebound_at": _now},
                                _apply_dl, log)
                        if not _dl_done:
                            _dl_n["n"] = _rt_agents.scene_detach_log_rebound(_sr[0], name, _now)
                    if _dl_n.get("n"):
                        log.info(f"Agent engine rebind: marked {_dl_n['n']} detach hints rebound (scene={_dev_scene}, node={name})")
        except Exception as _re:
            log.warning(f"Agent engine rebind: mark rebound failed: {_re}")
        log.info(f"Agent engine configured: {repo_key}:{name} -> {rids}")

    with db_lock:
        c = db.cursor()
        try:
            from src.domains.mgmt.user.db import ensure_default_backend, get_runtime_id_by_name
            from src.domains.runtime.public import resolve_instance_id, scope_of_runtime
            # runtime_id：优先按 backends 集合首项解析；其次 body.backend；否则按类型名兜底
            _backend_for_rid = body.backend
            if not _backend_for_rid and body.backends:
                _backend_for_rid = body.backends[0]
            runtime_id = resolve_instance_id(_backend_for_rid) if _backend_for_rid else None
            if runtime_id is not None:
                _scope = scope_of_runtime(runtime_id)
                if _scope == "user":
                    raise HTTPException(status_code=400, detail={"code": 400, "message": f"DevOps Agent 只能绑定仓库/全局引擎，所选为个人引擎: {_backend_for_rid}"})
            else:
                # 优先按唯一引擎名（engine name / instance_name）解析；否则按类型名（S2 健康选择）兜底
                runtime_id = resolve_instance_id(_backend_for_rid)
                if runtime_id is not None:
                    pass  # 个人引擎（scope=user）也允许绑定 DevOps Agent
                else:
                    runtime_id = get_runtime_id_by_name(_backend_for_rid) or ensure_default_backend(_backend_for_rid or "opencode") or 0
            # 精确解析 skill_id：
            # 新方式：body.skill_id 有值 → 直接用，同步查出 skill_name 写入 skill 字段（兜底）
            # 旧方式兼容：body.skill 有值且无 skill_id → 按 skill_scope 查 id
            # skill_id=0 且 skill='' → 清空配置（用默认映射）
            skill_id = 0
            skill_name_for_save = ""
            if body.skill_id:
                from src.domains.mgmt.user.db import get_skill_by_id
                _sk = get_skill_by_id(body.skill_id)
                if _sk:
                    skill_id = body.skill_id
                    skill_name_for_save = _sk.get("skill_name") or ""
                else:
                    log.warning(f"Agent config: skill_id={body.skill_id} not found or inactive, ignoring")
            elif body.skill:
                # 旧方式兼容：按名称+scope 查 id
                from src.kernel.session_manager import db as _db, db_lock as _db_lock
                def _find_skill(scope, owner_id=""):
                    with _db_lock:
                        _c = _db.cursor()
                        _owners = []
                        if owner_id:
                            from src.kernel.repo_key import from_repo_key
                            _owners = list(dict.fromkeys([owner_id, from_repo_key(owner_id)]))
                        # skill 归运行域：同名技能解析（owner 集合可选）走该域原语
                        return _rt_agents.skill_id_by_name_scope(body.skill, scope, _owners)

                if getattr(body, "skill_scope", "") == "repo":
                    skill_id = _find_skill("repo", repo_key)
                elif getattr(body, "skill_scope", "") == "official":
                    skill_id = _find_skill("official")
                elif getattr(body, "skill_scope", "") == "user":
                    skill_id = _find_skill("user", str(user["id"]))
                else:
                    skill_id = _find_skill("repo", repo_key)
                    if not skill_id:
                        skill_id = _find_skill("official")
                skill_name_for_save = body.skill
            # enable：body 显式传则用；否则继承 agent_type 默认（sre 默认关）
            if body.enable is not None:
                _enable = 1 if body.enable else 0
            else:
                from src.api.session_store import get_agent_type_enable
                _enable = get_agent_type_enable(name)
            # 保留既有主键 id（防 devops_agent_session.id 换新导致 vod_conversations 悬空，
            # 见 session_store.upsert_agent_session 背景注释）；im 三字段仅 VOD 显式传值时写
            from src.api.session_store import upsert_agent_session
            session_id = upsert_agent_session(
                repo_key=repo_key, agent_type=name,
                runtime_id=runtime_id, skill=skill_name_for_save, skill_id=skill_id,
                status="idle",
                enable=_enable,
                subscribe_events=json.dumps(body.subscribe_events, ensure_ascii=False) if body.subscribe_events is not None else "[]",
            )
            db.commit()
        except Exception as e:
            raise HTTPException(status_code=500, detail={"code": 500, "message": INTERNAL_ERROR_MESSAGE}) from e

    # VOD IM：旧 BotManager 已下线（A2 M2）——保存后由新引擎 30s 扫描接管，无需热加载
    # Issue #871 写方向反转：保存/换 app 直写 grape_t_channel_installation（secret 快照入
    # config，请求内生效不依赖扫描窗口），new 模式下自动反向回写 legacy 双轨表。
    if name == "vod" and body.im_app_id and app_secret:
        try:
            from src.domains.runtime.public import revoke_installation, sync_installation
            if sync_installation("repo", repo_key=repo_key, app_id=body.im_app_id,
                                        app_secret=app_secret):
                log.info(f"VOD IM: grape_t_channel_installation synced for {repo_key}")
            if old_app_id and old_app_id != body.im_app_id:
                revoke_installation("repo", repo_key=repo_key, app_id=old_app_id)
            # C3 审计：VOD（repo 轨）IM 凭证变更留痕，只记渠道与仓库，不落 secret
            try:
                from src.domains.mgmt.auth import audit as auth_audit
                auth_audit.log_audit("im_installation_change",
                                     user_id=int(user["id"]), operator_id=int(user["id"]),
                                     detail={"action": "credential_save", "provider": "feishu",
                                             "scope": "repo", "repo": repo_key,
                                             "app_ref": str(body.im_app_id or "")[:8]})
            except Exception as _ae:
                log.warning(f"VOD IM audit log failed: {_ae}")
        except Exception as e:
            log.warning(f"VOD IM: sync grape_t_channel_installation failed: {e}")

    # Issue #1208 v2 审查整改：显式模式切换（保存引擎清单覆盖标签模式）→ 响应带警告
    if _cleared_selector:
        return {"message": (
                    "Agent 配置已更新（原标签(selector)模式已被引擎清单保存覆盖，"
                    "engine_selector 已清空——如需标签模式请在场景编辑中重新配置标签，Issue #1208）"),
                "session_id": session_id, "cleared_selector": True}
    return {"message": "Agent 配置已更新", "session_id": session_id}

def _active_repo_installation(repo_key: str) -> dict:
    """仓库轨 active 的 IM 安装（A2 收尾后 VOD 凭证真相源；无则 {}）。"""
    try:
        from src.domains.runtime.public import get_active_installation
        return get_active_installation("repo", repo_key=repo_key) or {}
    except Exception as e:
        log.warning(f"VOD IM: read installation failed: {e}")
        return {}



add_subgroup_routes(router)
