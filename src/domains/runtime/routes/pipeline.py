"""Pipeline 路由：Issue 工作流聚合展示"""
import time
from fastapi import APIRouter, Depends, Query
from src.api.deps import require_no_session_token
from src.api.time_utils import normalize_event_time
from src.kernel.config import log
from src.kernel.issue_ident import native_issue_number, is_native_issue_ident
from src.domains.runtime.pipeline.owner_display import resolve_human_owner


class _OwnedCursor:
    """自带连接的游标：close 时把连接一并关掉。"""

    def __init__(self, conn, cursor):
        self._conn = conn
        self._cur = cursor

    def __getattr__(self, item):
        return getattr(self._cur, item)

    def close(self):
        try:
            self._cur.close()
        finally:
            try:
                self._conn.close()
            except Exception as _e:
                log.debug(f"cursor close failed: {_e}")


class _DomainDbProxy:
    """把 db.cursor()/commit()/rollback() 代理到 runtime 域连接。

    流水线看板读 events / agent_tasks（runtime 域），但路由由 mgmt 进程服务；
    三库模式下 mgmt 主库没有这些表，直连必然查空。
    """

    def cursor(self, *a, **kw):
        from src.kernel import db_registry
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.cursor(*a, **kw)
        if db_registry.uses_own_dsn("runtime"):
            _conn = db_registry.new_connection("runtime")
            return _OwnedCursor(_conn, _conn.cursor(*a, **kw))
        from src.kernel.session_manager import db as _main
        return _main.cursor(*a, **kw)

    def commit(self):
        from src.kernel import db_registry
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.commit()
        if db_registry.uses_own_dsn("runtime"):
            return None
        from src.kernel.session_manager import db as _main
        return _main.commit()

    def rollback(self):
        from src.kernel import db_registry
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.rollback()
        if db_registry.uses_own_dsn("runtime"):
            try:
                db_registry.domain_db("runtime").rollback()
            except Exception as _e:
                log.debug(f"domain rollback failed: {_e}")
            return None
        from src.kernel.session_manager import db as _main
        return _main.rollback()

    def __getattr__(self, item):
        from src.kernel.session_manager import db as _main
        return getattr(_main, item)


_rt_db = _DomainDbProxy()

router = APIRouter(prefix="/api/pipeline", tags=["pipeline"])


def _mock_pipeline(owner_repo: str, repo_key: str, history_limit: int) -> dict:
    """临时演示 mock：GRAPE_MOCK=1 时返回模拟流水线，不落库。"""
    items = [
        {"issue_id": "#8", "title": "账单服务对账接口优化", "duration": 245,
         "executing": False, "parent_issue_id": "", "stage": "done",
         "scene_id": "s1", "scene_name": "通用开发", "current_owner": "Lucas-0517",
         "result": "Done"},
        {"issue_id": "#7", "title": "接入第三方支付网关", "duration": 1820,
         "executing": True, "parent_issue_id": "#8", "stage": "coding",
         "scene_id": "s1", "scene_name": "通用开发", "current_owner": "Mika",
         "result": "Processing"},
        {"issue_id": "#6", "title": "数据库慢查询治理", "duration": 95,
         "executing": False, "parent_issue_id": "", "stage": "qa",
         "scene_id": "s2", "scene_name": "云原生开发", "current_owner": "Zoe_min",
         "result": "Failed"},
        {"issue_id": "#5", "title": "服务监控告警规则梳理", "duration": 660,
         "executing": False, "parent_issue_id": "", "stage": "done",
         "scene_id": "s3", "scene_name": "IaC 开发", "current_owner": "Lucas-0517",
         "result": "Done"},
        {"issue_id": "#4", "title": "容器镜像瘦身", "duration": 1180,
         "executing": False, "parent_issue_id": "#5", "stage": "sre",
         "scene_id": "s2", "scene_name": "云原生开发", "current_owner": "Mika",
         "result": "Done"},
    ]
    return {
        "repo": owner_repo,
        "repo_key": repo_key,
        "active": None,
        "history": items,
        "history_total": len(items),
        "history_limit": history_limit,
        "history_offset": 0,
        "history_has_more": False,
        "active_count": 1,
        "today_count": len(items),
        "failed_count": 1,
        "scene_id": "",
        "pipeline_config": None,
        "tasks_without_events": [],
        "has_tasks_without_events": False,
    }


AGENT_ORDER = ["vod", "issue", "coding", "qa", "sre"]
AGENT_LABELS = ["VOD", "Issue", "Coding", "QA", "SRE"]

# Issue #3444：状态映射收敛单一来源——直接复用 pipeline_status.EVENT_STATUS_MAP，
# 消除本表缺 skipped/deduped（去重留痕）导致 issues_center status_num 回落 0(pending)
# 的口径不一致；takeover→running 语义同值保留。
from src.api.pipeline_status import EVENT_STATUS_MAP as STAGE_STATUS_MAP  # noqa: E402

# Issue #2925 / 架构闸 A8 整改：标题兜底的实现（占位判定单一事实源、缓存三件套、
# 窗口收敛编排、写回护栏）已下沉到 `src/domains/runtime/pipeline/title_backfill.py`；
# 本层只保留调用与响应组装，不再持有编排逻辑。
from src.domains.runtime.pipeline import title_backfill as _title_backfill
from src.domains.runtime.pipeline.title_backfill import (  # noqa: F401  (兼容既有调用/测试)
    _EVENT_TYPE_NAMES,
    _PLACEHOLDER_PREFIXES,
    _TITLE_MARKER_QUERY_CHUNK,
    _TITLE_NEG_CACHE,
    _TITLE_NEG_CACHE_MAX,
    _TITLE_REAL_CACHE,
    _TITLE_WRITEBACK_GUARD,
    _is_placeholder_title,
    _issue_number_of,
    _title_marker_fresh,
    _title_neg_cache_put,
    _title_negative_ttl,
    _title_real_cache_put,
)


def _backfill_window_titles(repo_key: str, repo_keys: list, title_map: dict,
                            issue_ids: list, events_by_issue: dict = None,
                            window_size: int = 0) -> dict:
    """兼容入口：实现在 `title_backfill.backfill_window_titles`（A8 分层整改）。

    本层只做一件事——注入 routes 持有的 runtime DB 代理，保证调用点、测试注入点
    （`pipeline._rt_db`）与既有契约都不变。
    """
    return _title_backfill.backfill_window_titles(
        repo_key, repo_keys, title_map, issue_ids, events_by_issue, window_size,
        db=_rt_db)



def _get_latest_assignee(issue_events: list) -> str:
    """从 issue 事件（最新在前倒序）payload 解析 assignee（GitCode 用户名）

    优先 object_attributes.assignee / issue.assignee，assignee 可能为 str 或 dict{username}。
    """
    import json as _json
    for e in reversed(issue_events):
        payload = e.get("payload") or ""
        if isinstance(payload, str):
            try:
                payload = _json.loads(payload)
            except Exception:
                payload = {}
        if not isinstance(payload, dict):
            continue
        obj = payload.get("issue") or payload.get("object_attributes") or {}
        if not isinstance(obj, dict):
            continue
        asg = obj.get("assignee", "")
        if isinstance(asg, dict):
            asg = asg.get("username", "") or asg.get("login", "")
        if asg:
            return asg
    return ""


def _resolve_feishu_name(gitcode_user: str, repo_key: str = "") -> str:
    """按平台用户名查飞书昵称（缺失回退用户名）。

    FR-17.1: 有 repo_key 时按 provider 分查对应列，避免跨平台同名误命中。
    """
    if not gitcode_user:
        return ""
    from src.kernel.repo_key import um_column_for_repo
    _col = um_column_for_repo(repo_key)
    if not _col:
        # D39/S59：无 um 列的平台（gitee/gitlab 等）直接回退用户名——与原实现
        # 「拼出空列名 → SQL 语法错 → 整段吞掉 → 回退用户名」同口径，只是不再靠报错。
        return gitcode_user
    try:
        from src.domains.mgmt import public as _mgmt_public
        return _mgmt_public.feishu_name_by_platform_column(_col, gitcode_user) or gitcode_user
    except Exception as _e:
        log.debug(f"[pipeline] feishu name resolve failed (user={gitcode_user!r}): {_e}")
        return gitcode_user


def _scene_label_for_event(scene_id: str, get_pipe_cfg, repo_key: str, pipe_cfg_cache: dict) -> str:
    """按 (scene_id, repo_key) 解析事件级真实场景名（Issue #479 家族：跨场景移交徽章）。

    复用调用方传入的 get_pipe_cfg 回调（带缓存），无配置时返回空串
    （前端兜底显示原始 scene_id）。任何异常吞掉返回空串——徽章是纯展示层，
    不允许影响流水线列表主数据。
    """
    if not scene_id:
        return ""
    try:
        _cfg = get_pipe_cfg(scene_id) if get_pipe_cfg else None
        if not _cfg:
            from src.api.pipeline_config import get_pipeline_config
            _cfg = get_pipeline_config(scene_id, repo_key=repo_key)
            if pipe_cfg_cache is not None:
                pipe_cfg_cache[scene_id] = _cfg
        return (_cfg.get("display_name") or _cfg.get("name", "")) if _cfg else ""
    except Exception:
        return ""


def _get_issue_pipeline(repo_key: str, issue_id: str, events: list,
                        title_map: dict = None, stage_map: dict = None,
                        pipe_cfg_cache: dict = None, get_pipe_cfg=None,
                        bot_usernames: set = None, feishu_name_cache: dict = None,
                        events_by_issue: dict = None, confirm_minutes: int | None = None) -> dict:
    """根据 issue_id 下的事件列表构建单个 Pipeline

    参数:
        title_map: 批量查出的 issue 标题映射（消除标题 N+1）
        stage_map: 批量查出的 issue stage/scene/assignee 映射（消除 get_issue_stage N+1）
        pipe_cfg_cache: 场景配置缓存 {scene_id: config}（消除 get_pipeline_config N+1）
        get_pipe_cfg: 获取场景配置的回调函数（带缓存）
        bot_usernames: 仓库的 bot_username 集合（消除 get_all_bot_usernames N+1）
        feishu_name_cache: 飞书用户名缓存 {gitcode_user: feishu_name}（消除 _resolve_feishu_name N+1）
        events_by_issue: issue_id → events 列表索引（Issue #542：O(issues×events) 全量线性
            过滤 → O(1) 索引取数；None 时回退线性过滤兼容旧调用）
    """
    if events_by_issue is not None:
        issue_events = events_by_issue.get(issue_id) or []
    else:
        issue_events = [e for e in events if e.get("issue_id") == issue_id]
    if not issue_events:
        return None

    # PR 订阅伪 issue_id 提前解析（供 title 兜底使用）
    import re as _re
    _pr_match = _re.match(r'#pr_(\d+)_', issue_id)

    # 优先从批量 title_map 取标题（消除 N+1）
    title = ""
    if title_map:
        title = title_map.get(issue_id, "")
    if not title:
        title = issue_events[0].get("title", "") or issue_id
    # Issue #2925：占位判定收敛到模块级单一事实源（写回/兜底/验收同口径）
    _is_placeholder = _is_placeholder_title

    # title_map 已提供该 issue 的行时跳过 DB 查询（title_map 本身就来自 issue 表）；
    # 仅当调用方未传 title_map / 缺该键时回退 DB（兼容无 title_map 的旧调用）。
    if _is_placeholder(title) and (not title_map or issue_id not in title_map):
        _iss_num = _issue_number_of(issue_id)
        if _iss_num is not None:
            try:
                from src.kernel.session_manager import db_lock as _dl
                _db = _rt_db
                with _dl:
                    _c = _db.cursor()
                    _c.execute("SELECT title FROM issue WHERE repo_key=? AND issue_number=?", (repo_key, _iss_num))
                    _t = _c.fetchone()
                    if _t and _t[0] and not _is_placeholder(_t[0]):
                        title = _t[0]
            except Exception:
                pass
    # events 表中找一条非占位符标题做兜底
    if _is_placeholder(title):
        for _e in issue_events:
            _et = _e.get("title", "") or ""
            if not _is_placeholder(_et):
                title = _et
                break
    # payload 兜底：events title 都是占位符 → 从 issue_opened 事件的 payload 中提取真实标题
    if _is_placeholder(title):
        import json as _json
        for _e in issue_events:
            if _e.get("event_type") != "issue_opened":
                continue
            _pl = _e.get("payload", "")
            if isinstance(_pl, str):
                try:
                    _pl = _json.loads(_pl)
                except Exception:
                    _pl = {}
            if not isinstance(_pl, dict):
                continue
            _obj = _pl.get("object_attributes", {})
            _iss = _pl.get("issue", {})
            _pt = ""
            if isinstance(_obj, dict):
                _pt = _obj.get("title", "") or ""
            if not _pt and isinstance(_iss, dict):
                _pt = _iss.get("title", "") or ""
            if _pt and not _is_placeholder(_pt):
                title = _pt
                break
    # PR 订阅跨 issue 兜底：同一 PR 号的其他事件可能有真实 PR 标题
    if _is_placeholder(title) and _pr_match:
        _pr_num = _pr_match.group(1)
        def _e_id(e):
            return e.get("issue_id", "")
        if events_by_issue is not None:
            _pr_pool = [e for iid, evts in events_by_issue.items()
                        if iid != issue_id and (_re.match(rf'#pr_{_pr_num}_', iid) or iid == f'#pr_{_pr_num}')
                        for e in evts]
        else:
            _pr_pool = [e for e in events
                        if _e_id(e) != issue_id
                        and (_re.match(rf'#pr_{_pr_num}_', _e_id(e)) or _e_id(e) == f'#pr_{_pr_num}')]
        for _e in _pr_pool:
            _et = _e.get("title", "") or ""
            if not _is_placeholder(_et):
                title = _et
                break
    # 窗口外/取不到真实标题时保持占位：标题外呼已上移到 `get_pipeline` 的
    # `_backfill_window_titles`（有界并发 + 负缓存），此处不再逐条串行外呼
    # （Issue #2925：原实现 97 条 → 22~37s，且写回口径失配导致永不收敛）。
    # 统一计算节点状态（与任务详情页共享同一套逻辑）
    from src.api.pipeline_status import (
        compute_node_statuses, STATUS_COMPLETED, STATUS_FAILED, STATUS_RUNNING)

    # 优先从批量 stage_map 取（消除 get_issue_stage/get_issue_scene N+1）
    _st = (stage_map or {}).get(issue_id) or {}
    _stage = _st.get("stage", "")
    _scene_id = _st.get("scene_id", "")
    _pipe_cfg = get_pipe_cfg(_scene_id) if _scene_id and get_pipe_cfg else None
    if not _pipe_cfg and _scene_id:
        from src.api.pipeline_config import get_pipeline_config
        _pipe_cfg = get_pipeline_config(_scene_id, repo_key=repo_key)
        if pipe_cfg_cache is not None:
            pipe_cfg_cache[_scene_id] = _pipe_cfg
    _scene_nodes = (_pipe_cfg or {}).get("nodes", []) or [{"id": a, "tag": a} for a in AGENT_ORDER]

    _nodes, stage_statuses = compute_node_statuses(
        _scene_nodes, issue_events, _stage, repo_key=repo_key, issue_id=issue_id)

    stages = []
    for n in _nodes:
        _le = n.get("latest_event")
        if _le:
            _latest_event = {
                "seq": _le.get("seq", 0),
                "title": _le.get("title", "") or _le.get("event_type", ""),
                "event_type": _le.get("event_type", ""),
                "status": _le.get("status", ""),
                "actor": _le.get("actor", ""),
                # Issue #479 家族修复：跨场景移交徽章需要事件级 scene 信息。
                # compute_node_statuses 塞入的是原始事件 dict（含 DB 带出的 scene_id），
                # 此处白名单透传，并按 (scene_id, repo_key) 解析真实场景名（与场景列同构，
                # 仓库级场景被改名后显示真实名而非写死标签/原始 ID）。
                "scene_id": _le.get("scene_id", "") or "",
                "scene_name": _scene_label_for_event(_le.get("scene_id", "") or "", get_pipe_cfg, repo_key, pipe_cfg_cache),
                "failed_node": _le.get("failed_node", "") or "",
            }
        else:
            _latest_event = None
        stages.append({"agent": n.get("id", ""),
                       "failed_node": n.get("failed_node", "") or "",
                       "failed_node_name": n.get("failed_node_name", "") or "",
                       "latest_event": _latest_event})

    all_done = all(s == STATUS_COMPLETED for s in stage_statuses)
    any_failed = any(s == STATUS_FAILED for s in stage_statuses)
    any_running = any(s == STATUS_RUNNING for s in stage_statuses)

    if all_done:
        result = "Released"
    elif any_failed:
        result = "Failed"
    elif any_running:
        result = "Processing"
    else:
        result = "Pending"

    involved_agents = [_nodes[i].get("name") or _nodes[i].get("id", "") for i, s in enumerate(stage_statuses) if s > 0]

    # 责任人（Issue #3646）：**只展示人类**。优先级 ① issue_state.assignee（GitCode 真实指派）
    # → ② 事件 payload 的 assignee → ③ 最近一次人类事件操作者；bot / Agent runtime 身份 /
    # `gcw_*` 自动登录名一律过滤（#3644 曾因此把内部账号 gcw_0000 当成人展示），
    # 全为内部账号时回退当前阶段 Agent 显示名，绝不输出原始内部账号。
    current_owner = ""
    def _resolve_feishu_name_cached(name):
        if not name:
            return ""
        if feishu_name_cache is not None and name in feishu_name_cache:
            return feishu_name_cache[name]
        result = _resolve_feishu_name(name, repo_key)
        if feishu_name_cache is not None:
            feishu_name_cache[name] = result
        return result

    # 内部账号名单：调用方批量查询结果优先；为空时懒加载一次全局名单（不做 N+1）
    _owner_bots = bot_usernames
    if not _owner_bots:
        try:
            from src.domains.mgmt.public import get_all_bot_usernames
            _owner_bots = set(get_all_bot_usernames() or ())
        except Exception as _be:
            log.warning(f"[pipeline] bot username batch fallback failed: {_be}")
            _owner_bots = set()

    _assignee_candidates = []
    if _st and _st.get("assignee"):
        _assignee_candidates.append(_st["assignee"])
    _payload_assignee = _get_latest_assignee(issue_events)
    if _payload_assignee:
        _assignee_candidates.append(_payload_assignee)

    _actor_candidates = []
    _owner_agent = ""
    for i in range(len(stage_statuses) - 1, -1, -1):
        if stage_statuses[i] <= 0:
            continue
        if not _owner_agent:
            # 当前阶段 agent（全内部账号时用它的显示名兜底，与旧口径一致）
            _owner_agent = _nodes[i].get("id", "") if i < len(_nodes) else ""
        _actor = str(((stages[i].get("latest_event") or {}).get("actor") or "")).strip()
        if _actor:
            _actor_candidates.append(_actor)
    for _e in issue_events:
        _opener = str(_e.get("actor") or "").strip()
        if _opener:
            _actor_candidates.append(_opener)
            break

    _human_owner = resolve_human_owner(_assignee_candidates, _actor_candidates, _owner_bots)
    if _human_owner:
        current_owner = _resolve_feishu_name_cached(_human_owner)
    elif _owner_agent:
        from src.domains.runtime.pipeline.event_pipeline import get_agent_display_name
        current_owner = get_agent_display_name(_owner_agent)

    stage = (_st.get("stage") if _st else "") or "vod"
    # Issue 级开发场景（从 stage_map 取，不再回退 get_issue_scene）
    # PR 订阅事件不写 issue_state，回退从 events 表 scene_id 列取
    scene_id = (_st.get("scene_id") if _st else "") or _scene_id or ""
    if not scene_id:
        for _e in issue_events:
            _sid = _e.get("scene_id") or ""
            if _sid:
                scene_id = _sid
                break
    # 解析场景名称（内置 + 成员自定义）——单点解析（Issue #5455），
    # 卡片详情与卡片列表/create 返回同口径：开单人显式名 > 注册表 > none。
    from src.domains.runtime.scene_name_resolve import resolve_scene_name
    _operator_scene_name = ""
    try:
        from src.api.session_store import get_carried_context
        _cc = get_carried_context(repo_key, issue_id) or {}
        _operator_scene_name = str(_cc.get("operator_scene_name") or "")
    except Exception as _cce:  # noqa: BLE001 - annotation must not break detail
        log.debug(f"scene name: carried_context read failed: {_cce}")
    scene_name, scene_name_source = resolve_scene_name(
        scene_id, repo_key=repo_key, operator_name=_operator_scene_name)
    issue_pipeline_config = None
    if scene_id:
        _cfg = get_pipe_cfg(scene_id) if get_pipe_cfg else None
        if not _cfg:
            from src.api.pipeline_config import get_pipeline_config
            _cfg = get_pipeline_config(scene_id, repo_key=repo_key)
        if _cfg:
            issue_pipeline_config = _cfg

    total_duration = 0.0
    for e in issue_events:
        d = e.get("duration")
        if d and isinstance(d, (int, float)):
            total_duration += d

    parent_issue_id = (_st.get("parent_issue_id") if _st else "") or ""

    if _pr_match:
        display_issue_id = f"PR#{_pr_match.group(1)}"
    else:
        display_issue_id = issue_id

    from src.api.pipeline_status import attach_stall_state, extract_failed_node
    _failed_node, _failed_node_name = extract_failed_node(_nodes, stage_statuses)
    _out = {
        "issue_id": display_issue_id,
        "failed_node": _failed_node,
        "failed_node_name": _failed_node_name,
        "raw_issue_id": issue_id,
        "title": title,
        "stages": stages,
        "statuses": stage_statuses,
        "result": result,
        "stage": stage,
        "scene_id": scene_id,
        "scene_name": scene_name,
        "scene_name_source": scene_name_source,
        "pipeline_config": issue_pipeline_config,
        "agents": involved_agents,
        "current_owner": current_owner,
        "event_count": len(issue_events),
        "duration": round(total_duration, 1) if total_duration > 0 else None,
        "parent_issue_id": parent_issue_id,
    }
    # Issue #5361：同一响应内顶层停滞与 observability 必须共用同一组终态入参
    # （stage + task_status + Issue 原生 state），否则 task_status 终态 / VCS closed
    # 但 stage 非终态时两处口径仍会分叉（QA P2）。
    _issue_native_state = (_st.get("status") if _st else "") or ""
    attach_stall_state(_out, issue_events, stage, _issue_native_state,
                       confirm_minutes=confirm_minutes, issue_state=_issue_native_state)
    # Issue #4412：阻塞原因 / 阶段链 / 最后有效进展 / 心跳（无需询问 Agent 即可见）。
    try:
        from src.api.pipeline_status import attach_observability
        # Issue #5361：终态前置门与顶层停滞判定同口径（补齐 task_status/issue_state）。
        attach_observability(_out, [repo_key], issue_events,
                             issue_state=_issue_native_state, stage=stage,
                             task_status=_issue_native_state)
    except Exception as _obe:
        log.warning(f"issue pipeline observability attach failed: {_obe}")
    return _out


def _running_issue_ids(repo_keys) -> set[str]:
    """按 repo 查 agent_tasks 中 queued/dispatched/running 的 issue_id 集合（前端 B 执行态派生）。"""
    if isinstance(repo_keys, str):
        repo_keys = [repo_keys]
    from src.kernel.session_manager import db_lock
    db = _rt_db
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT DISTINCT issue_id FROM agent_tasks WHERE repo_key IN ({}) AND status IN ('queued','dispatched','running') AND issue_id NOT IN ('', '#0')".format(
                    ",".join("?" * len(repo_keys))
                ),
                repo_keys
            )
            return {r[0] for r in c.fetchall()}
    except Exception:
        return set()


def _pipeline_event_pred(alias: str):
    """参与流水线状态聚合的事件判据（与 compute_node_statuses 同口径）。

    PIPELINE_SEGMENT_EVENT_TYPES 是真正的执行段；历史 archive 段没有 event_type，
    同样参与聚合。审计/元数据（NON_PIPELINE_EVENT_TYPES）与系统留痕
    （SYSTEM_TRACE_EVENT_TYPES）不是执行载体，去重留痕
    （DEDUP_LEFTOVER_STATUSES）与接管守门忽略的 skipped_takeover 不代表节点进度，
    都不能作为「最新一条」参与判定。返回 (sql, params)。
    """
    from src.api.pipeline_constants import NON_PIPELINE_EVENT_TYPES
    from src.api.pipeline_status import DEDUP_LEFTOVER_STATUSES, SYSTEM_TRACE_EVENT_TYPES

    skip_types = tuple(NON_PIPELINE_EVENT_TYPES) + tuple(SYSTEM_TRACE_EVENT_TYPES)
    # Issue #3201：skipped_takeover 是被 active 接管守门忽略的事件，不参与节点状态
    # 聚合；这里与 compute_node_statuses / agent_statuses 同口径排除，否则它会作为
    # 「最新一条」把真实失败覆盖成未越过（菜单 failed_count 与流水线结论分叉）。
    skip_statuses = tuple(DEDUP_LEFTOVER_STATUSES) + ("skipped_takeover",)
    _ph_types = ",".join("?" * len(skip_types))
    _ph_statuses = ",".join("?" * len(skip_statuses))
    sql = (
        f"COALESCE({alias}.event_type, '') NOT IN ({_ph_types})"
        f" AND COALESCE({alias}.status, '') NOT IN ({_ph_statuses})"
    )
    return sql, (*skip_types, *skip_statuses)


def _pipeline_window(repo_keys: list, scene_filter: str, need: int):
    """Issue #1077-P：把「要构建哪几条流水线」下推到 SQL。

    返回 (ordered_ids, total, failed_ids)：
      ordered_ids : 按最新事件倒序的 issue（已按场景过滤），只取前 need 条
      total       : 该范围（全仓/单场景）的 issue 总数（用于 history_total）
      failed_pairs: {(issue_id, agent_type)}——某 agent 最新参与聚合事件 status='failed'
                    （与 compute_node_statuses 的状态码 3 同口径）。调用方还需按该
                    issue 所属场景的节点集合收口，见 `_resolve_scene_failed_ids`。

    场景判定用 SQL LEFT JOIN：issue.scene_id 权威、events.scene_id 兜底，
    走 idx_tasks_repo_issue(repo_key, issue_number) 等值查找，不扫全表。
    """
    from src.kernel.session_manager import db_lock
    db = _rt_db
    _ph = ",".join("?" * len(repo_keys))
    need = max(1, int(need))
    # Issue #1312：审计事件与无归属事件不参与流水线聚合
    _exclude_clause = " AND e.event_type <> 'admin_action' AND e.issue_id NOT IN ('', '#0')"
    _join = ""
    _scene_clause, _scene_params = "", []
    with db_lock:
        c = db.cursor()
        # 场景过滤：issue.scene_id 权威、events.scene_id 兜底。
        # 原写法 LEFT JOIN issue + CAST(SUBSTR(e.issue_id,2)) 逐行换算 issue_number，
        # 1.6 万事件的仓库实测 39 秒（EXPLAIN：8911 行驱动 + 每行 33 次 ref 查找），
        # 期间全程占着进程级 db_lock，导致同进程其它请求（含场景详情页自己的
        # advanced-options / deploy-url / dashboard）全部排队到浏览器 30 秒超时，
        # 页面卡在「加载中」、点「编辑」没反应。
        # 改为先把本仓 issue 的场景归属取回（issue 表千行级，几十毫秒），
        # 在 Python 侧算成两组 issue_id 下推 IN/NOT IN，实测 39.4s → 0.05s。
        if scene_filter:
            c.execute(
                f"SELECT issue_number, scene_id FROM issue WHERE repo_key IN ({_ph})",
                tuple(repo_keys))
            _same, _other = [], []
            for _num, _sid in c.fetchall():
                _sid = (_sid or "").strip()
                if _sid == scene_filter:
                    _same.append("#%s" % _num)
                elif _sid:
                    _other.append("#%s" % _num)
            _parts = []
            _params = []
            if _other:
                _parts.append(" AND e.issue_id NOT IN (%s)" % ",".join("?" * len(_other)))
                _params.extend(_other)
            if _same:
                _parts.append(" AND (e.issue_id IN (%s) OR COALESCE(e.scene_id,'') = ?)"
                              % ",".join("?" * len(_same)))
                _params.extend(_same)
            else:
                _parts.append(" AND COALESCE(e.scene_id,'') = ?")
            _params.append(scene_filter)
            _scene_clause, _scene_params = "".join(_parts), _params
        # ① 窗口：最新事件倒序，只要前 need 条
        c.execute(
            f"SELECT e.issue_id, MAX(e.seq) AS m FROM events e {_join} "
            f"WHERE e.repo_key IN ({_ph}){_exclude_clause}{_scene_clause} "
            f"GROUP BY e.issue_id ORDER BY m DESC LIMIT ?",
            (*repo_keys, *_scene_params, need))
        ordered = [r[0] for r in c.fetchall()]
        c.execute(
            f"SELECT COUNT(*) FROM (SELECT e.issue_id FROM events e {_join} "
            f"WHERE e.repo_key IN ({_ph}){_exclude_clause}{_scene_clause} "
            f"GROUP BY e.issue_id) AS total_window",

            (*repo_keys, *_scene_params))
        total = c.fetchone()[0]
        # ③ 失败集合：每个 (issue, agent) 取最新参与聚合事件后判 failed。
        # 不用窗口函数：ROW_NUMBER 是 MySQL 8.0 才有的，5.7 直接 1064，
        # 而这整块一旦抛错就退化成「全仓构建」的 fallback（见调用方 except），
        # 场景页会静默显示所有场景的流水线。NOT EXISTS 语义等价，SQLite/MySQL 5.7 都能跑。
        _pred_e, _pred_e_params = _pipeline_event_pred("e")
        _pred_e3, _pred_e3_params = _pipeline_event_pred("e3")
        c.execute(
            f"SELECT DISTINCT e.issue_id, e.agent_type FROM events e {_join} "
            f"WHERE e.repo_key IN ({_ph}){_exclude_clause} AND e.agent_type != ''"
            f"{_scene_clause} AND e.status = 'failed' AND {_pred_e}"
            # 本条失败仍是该阶段的最新参与聚合事件：同阶段重跑的新事件会覆盖失败，
            # 被覆盖的旧失败不再代表该阶段状态。
            f" AND NOT EXISTS (SELECT 1 FROM events e3"
            f"                 WHERE e3.repo_key = e.repo_key AND e3.issue_id = e.issue_id"
            f"                   AND e3.agent_type = e.agent_type AND e3.seq > e.seq"
            f"                   AND {_pred_e3})",
            (*repo_keys, *_scene_params, *_pred_e_params, *_pred_e3_params))
        failed_pairs = {(r[0], r[1]) for r in c.fetchall()}
    return ordered, total, failed_pairs


def _scene_node_tags(scene_id: str, repo_key: str, cfg_cache: dict = None) -> set:
    """场景配置里可作为 agent 匹配键的集合（节点的 tag 与 id 都收）。

    行结论 `compute_node_statuses` 既按节点 `id` 匹配事件、也回落 `tag`；失败集合
    只认其中一个键时，`id != tag` 的场景会重新出现「行 Failed、计数 0」的反向分叉。
    未知场景回落 AGENT_ORDER，与行构建时的节点兜底同口径。
    结算结果按 ("tags", scene_id) 缓存在同一个配置缓存里，缺配置也不会逐对重查。
    """
    key = ("tags", scene_id)
    if cfg_cache is not None and key in cfg_cache:
        return cfg_cache[key]
    cfg = cfg_cache.get(scene_id) if cfg_cache is not None else None
    if cfg is None and scene_id:
        try:
            from src.api.pipeline_config import get_pipeline_config
            cfg = get_pipeline_config(scene_id, repo_key=repo_key)
        except Exception as _e:
            log.warning(f"[pipeline] scene config load failed (scene={scene_id!r}): {_e}")
            cfg = None
        if cfg_cache is not None:
            cfg_cache[scene_id] = cfg
    tags = set()
    for n in ((cfg or {}).get("nodes") or []):
        if not isinstance(n, dict):
            continue
        for _k in ("tag", "id"):
            _v = str(n.get(_k) or "").strip()
            if _v:
                tags.add(_v)
    if not tags:
        tags = set(AGENT_ORDER)
    if cfg_cache is not None:
        cfg_cache[key] = tags
    return tags


def _resolve_scene_failed_ids(failed_pairs, repo_keys: list, *, repo_key: str = "",
                              cfg_cache: dict = None) -> set:
    """Issue #3961：把失败对收口到「该 issue 所属场景的节点集合」。

    失败集合原先按全仓口径取（不限定场景节点），而行结论由 compute_node_statuses
    只遍历场景节点，于是同一个响应里可以 failed_count>=1 而所有行都是 Released。
    agent 不在该 issue 场景的节点集合内，就不算这条流水线的失败。
    取不到 issue 归属（PR 伪 issue、无 issue 行）时按 AGENT_ORDER 兜底，宁可多算不漏算。
    issue 号按 500 一批查询：失败对是全仓口径，整仓一次 IN 可能越过驱动的参数上限。
    """
    pairs = set(failed_pairs or ())
    if not pairs:
        return set()

    def _num_of(issue_id) -> int | None:
        _s = str(issue_id or "")
        return int(_s[1:]) if (_s.startswith("#") and _s[1:].isdigit()) else None

    numbers = sorted({n for n in (_num_of(iid) for iid, _a in pairs) if n is not None})
    scene_of = {}
    if numbers:
        from src.kernel.session_manager import db_lock
        _ph = ",".join("?" * len(repo_keys))
        for _start in range(0, len(numbers), 500):
            _batch = numbers[_start:_start + 500]
            try:
                with db_lock:
                    c = _rt_db.cursor()
                    c.execute(
                        f"SELECT issue_number, scene_id FROM issue WHERE repo_key IN ({_ph})"
                        f" AND issue_number IN ({','.join('?' * len(_batch))})",
                        (*repo_keys, *_batch))
                    for num, sid in c.fetchall():
                        scene_of[int(num)] = str(sid or "").strip()
            except Exception as _e:
                log.warning(
                    f"[pipeline] failed-count scene lookup failed "
                    f"(offset={_start}, size={len(_batch)}): {_e}")
    # 每个场景只解析一次节点集合，避免失败对数量放大成 N 次配置查询
    agents_by_scene = {}
    for iid, agent in pairs:
        _n = _num_of(iid)
        _sid = scene_of.get(_n, "") if _n is not None else ""
        agents_by_scene.setdefault(_sid, set()).add(str(agent or ""))
    tags_by_scene = {sid: _scene_node_tags(sid, repo_key, cfg_cache) for sid in agents_by_scene}
    failed_ids = set()
    for iid, agent in pairs:
        _n = _num_of(iid)
        _sid = scene_of.get(_n, "") if _n is not None else ""
        if str(agent or "") in tags_by_scene[_sid]:
            failed_ids.add(iid)
    return failed_ids


def _attach_trace_origins(db, db_lock, events) -> None:
    """给系统留痕事件回填原事件 seq 与留痕标记（原地修改，只写展示字段）。

    装配与解析都收在 `pipeline_status.attach_trace_origins_for`：三条读路径
    （仓库流水线 / 需求详情 / 事件详情）共用一份实现，这里只做一行接线。
    """
    if not events:
        return
    from src.api.pipeline_status import attach_trace_origins_for

    attach_trace_origins_for(db, db_lock, events)


@router.get("/{owner}/{repo}", operation_id="pipeline_get", summary="Repository pipeline roadmap", description="Repository pipeline roadmap (stage/nodes/events) for the current user. Issue #542: `history_limit` (default 50) caps the returned history items (most recent first); `history_total` carries the untruncated count. Issue #1077-S: optional `scene_id` scopes the whole response (active/history/stats/history_total) to one scene, so the scene detail page is no longer limited by the repo-wide recent window.")
def get_pipeline(owner: str, repo: str,
                 history_limit: int = Query(50, ge=1, le=500, description="history 截断条数（最近优先），默认 50"),
                 history_offset: int = Query(0, ge=0, description="history 偏移量（最近优先起点，0=最新；与 history_limit 组合支持前端增量翻页拉取全量历史）"),
                 scene_id: str = Query("", max_length=128, description="Issue #1077-S：只返回该场景的流水线（含 active/history/统计口径）；空=全仓（旧行为）"),
                 repo_key_q: str = Query("", alias="repo_key", max_length=256,
                                         description="带平台前缀的仓库键（如 github:owner/repo）。给定时只查该平台仓库的数据（同名跨平台仓隔离）；缺省保持跨平台合并（历史行为）"),
                 user: dict = Depends(require_no_session_token)):
    from src.kernel.repo_key import to_repo_key
    _owner_repo = f"{owner}/{repo}"
    _rk_in = str(repo_key_q or "").strip()
    _rk_bare = _rk_in.split(":", 1)[1] if ":" in _rk_in else ""
    _rk_scoped = bool(_rk_bare) and _rk_bare.lower() == _owner_repo.lower()
    repo_key = _rk_in if _rk_scoped else to_repo_key(_owner_repo)

    from src.api.deps import check_repo_access
    check_repo_access(user, repo_key)

    import os
    if os.environ.get("GRAPE_MOCK") == "1":
        return _mock_pipeline(_owner_repo, repo_key, history_limit)

    # 同时查各平台前缀的事件（用户可能切换了 provider）
    # S104/D78：候选集卡派生（合并重同步——weekly-10 版回退成写死
    # gitcode/github 互查，gitee/gitlab 仓的流水线历史因此查不出来；
    # 恢复 weekly-08 的 repo_key_candidates 全平台候选）
    from src.kernel.repo_key import repo_key_candidates
    _repo_keys = [repo_key] if _rk_scoped else repo_key_candidates(_owner_repo)

    from src.kernel.session_manager import db_lock

    db = _rt_db
    # Issue #1077-P：先算「要构建的 issue 窗口」（SQL 聚合 + 场景过滤），
    # 再只加载/归一化这些 issue 的事件——原先 60k 事件逐条 normalize_event_time
    # （每次还做一次后端探测）单独就占 0.8s。
    _scene_filter = str(scene_id or "").strip()
    _need = 1 + max(int(history_offset or 0), 0) + int(history_limit)
    # 场景配置缓存（同仓库内 scene_id 去重，消除 get_pipeline_config N+1）；
    # 失败集合收口也要用同一份缓存，故在窗口查询之前建立。
    _pipe_cfg_cache = {}
    from src.kernel.otel import feature_span
    with feature_span("pipeline.window_pushdown",
                      {"repo_keys": len(_repo_keys), "need": _need,
                       "scene_filter": 1 if _scene_filter else 0}) as _sp_win:
        try:
            _win_ids, _issues_total, _failed_pairs = _pipeline_window(_repo_keys, _scene_filter, _need)
            _failed_ids = _resolve_scene_failed_ids(
                _failed_pairs, _repo_keys, repo_key=repo_key, cfg_cache=_pipe_cfg_cache)
            _pushdown_ok = True
        except Exception as _e:
            log.warning(f"pipeline window pushdown failed, fallback to full load: {_e}")
            _win_ids, _issues_total, _failed_ids, _pushdown_ok = [], None, None, False
        if _sp_win is not None:
            try:
                _sp_win.set_attribute("pipeline.pushdown_ok", bool(_pushdown_ok))
                _sp_win.set_attribute("pipeline.issues_total", int(_issues_total or 0))
                _sp_win.set_attribute("pipeline.window_ids", len(_win_ids or []))
            except Exception as _se:
                log.debug(f"[pipeline] span attribute failed (window): {_se}")

    with feature_span("pipeline.events_query",
                      {"repo_keys": len(_repo_keys),
                       "pushdown": 1 if _pushdown_ok else 0}) as _sp_ev:
        with db_lock:
            c = db.cursor()
            try:
                _where = ("repo_key IN ({}) AND issue_id NOT IN ('', '#0') "
                          "AND event_type <> 'admin_action'").format(",".join("?" * len(_repo_keys)))
                _params = list(_repo_keys)
                if _pushdown_ok and _win_ids:
                    _where += " AND issue_id IN ({})".format(",".join("?" * len(_win_ids)))
                    _params += list(_win_ids)
                from src.domains.runtime.schema_probe import column_exists as _col_exists
                _failed_col = ("failed_node" if _col_exists(c, "events", "failed_node")
                               else "'' AS failed_node")
                c.execute(
                    "SELECT seq, issue_id, event_type, agent_type, title, summary, status, "
                    "created_at, actor, duration, repo_key, scene_id, completed_at, " + _failed_col + " "
                    f"FROM events WHERE {_where} ORDER BY seq ASC", _params)
                rows = c.fetchall()
            except Exception as e:
                log.warning(f"[pipeline] events query failed (pushdown={_pushdown_ok}): {e}")
                try:
                    if _sp_ev is not None:
                        _sp_ev.set_attribute("pipeline.error", str(e)[:200])
                except Exception as _se:
                    log.debug(f"[pipeline] span attribute failed (error marker): {_se}")
                rows = []
        if _sp_ev is not None:
            try:
                _sp_ev.set_attribute("pipeline.event_rows", len(rows))
            except Exception as _se:
                log.debug(f"[pipeline] span attribute failed (rows): {_se}")

    events = [
        {"seq": r[0], "issue_id": r[1], "event_type": r[2], "agent_type": r[3] or "", "title": r[4],
         "status": r[6], "created_at": normalize_event_time(r[7]), "actor": r[8] or "", "payload": "",
         "duration": r[9], "repo_key": r[10] if len(r) > 10 else repo_key,
         "scene_id": r[11] if len(r) > 11 else "",
         "completed_at": normalize_event_time(r[12]) if len(r) > 12 else "",
         "failed_node": (r[13] or "") if len(r) > 13 else ""}
        for r in rows
    ]

    # 系统留痕事件（重派/停滞/阻塞）不是执行载体：给前端补上它指向的原事件 seq，
    # 并把「被重派次数」回填到原事件上，让需求时间线把它们折叠成原事件的一条
    # 备注，而不是当成一个「没有引擎」的事件平铺展示（用户投诉的误读形态）。
    _attach_trace_origins(db, db_lock, events)

    issue_ids = (_win_ids if _pushdown_ok else list(dict.fromkeys(e["issue_id"] for e in events if e["issue_id"])))

    _title_map = {}
    _stage_map = {}
    if issue_ids:
        _iss_nums = []
        for iid in issue_ids:
            if is_native_issue_ident(iid):
                _iss_nums.append(native_issue_number(iid))
        if _iss_nums:
            with feature_span("pipeline.issue_batch",
                              {"issue_nums": len(_iss_nums), "repo_keys": len(_repo_keys)}) as _sp_is:
                try:
                    with db_lock:
                        c = db.cursor()
                        c.execute(
                            "SELECT issue_number, title, stage, owner_agent, assignee, "
                            "scene_id, parent_issue_id, is_subtask_mode, status "
                            "FROM issue WHERE repo_key IN ({}) AND issue_number IN ({})".format(
                                ",".join("?" * len(_repo_keys)),
                                ",".join("?" * len(_iss_nums))
                            ),
                            (*_repo_keys, *_iss_nums)
                        )
                        for r in c.fetchall():
                            _iid = f"#{r[0]}"
                            _title_map[_iid] = r[1] or ""
                            _stage_map[_iid] = {
                                "stage": r[2] or "", "owner_agent": r[3] or "",
                                "assignee": r[4] or "", "scene_id": r[5] or "",
                                "parent_issue_id": r[6] or "", "is_subtask_mode": r[7] or 0,
                                "status": r[8] if len(r) > 8 else "",
                            }
                except Exception:
                    pass
                if _sp_is is not None:
                    try:
                        _sp_is.set_attribute("pipeline.issue_rows", len(_stage_map))
                    except Exception as _se:
                        log.debug(f"[pipeline] span attribute failed (issue rows): {_se}")

    from src.api.pipeline_config import get_pipeline_config
    def _get_pipe_cfg(scene_id):
        if scene_id not in _pipe_cfg_cache:
            _pipe_cfg_cache[scene_id] = get_pipeline_config(scene_id, repo_key=repo_key) if scene_id else None
        return _pipe_cfg_cache[scene_id]

    _bot_usernames = set()
    try:
        from src.domains.mgmt import public as _mgmt_public_bots
        # Issue #3646：repo 级 bot 之外并上全局 bot 名单（责任人过滤需要完整名单），
        # 一次查询覆盖整页，避免 _get_issue_pipeline 内部按 issue 懒加载造成 N+1。
        _bot_usernames = set(_mgmt_public_bots.repo_bot_usernames_any(_repo_keys))
        _bot_usernames |= set(_mgmt_public_bots.get_all_bot_usernames() or ())
    except Exception as _e:
        # 不静默：空集会让下方责任人推断退化为「直接显示 actor」（不区分 bot/用户），
        # 必须留可观测信号，否则展示口径错误无从发现。
        log.warning(f"[pipeline] bot_username batch query failed: {_e}")

    # 飞书用户名缓存（请求级，消除 _resolve_feishu_name N+1）
    _feishu_name_cache = {}

    _events_by_issue = {}
    for e in events:
        _events_by_issue.setdefault(e["issue_id"], []).append(e)
    # Issue #2925：窗口内占位标题「有界兜底」——只对当前页窗口内的 issue 外呼，
    # token/客户端复用 + 有限并发 + 总 deadline；写回与占位判定同口径并落已尝试
    # 标记。窗口外保持占位不触发外呼（由日志 skipped 计数显式标记未核实）。
    try:
        # 下推成功时 _win_ids 已是「最新事件倒序」的窗口；下推降级时 issue_ids 是
        # events 去重顺序，需先按最新 seq 排序，保证兜底窗口与最终展示窗口一致。
        if _pushdown_ok:
            _window_src = _win_ids
        else:
            _seq_by_id = {iid: max((e.get("seq") or 0) for e in evts)
                          for iid, evts in _events_by_issue.items()}
            _window_src = sorted(issue_ids, key=lambda x: _seq_by_id.get(x, 0),
                                 reverse=True)
        _title_map = _backfill_window_titles(
            repo_key, _repo_keys, _title_map, _window_src,
            _events_by_issue, window_size=_need)
    except Exception as e:
        log.warning(f"[pipeline] title backfill skipped (degrade to placeholder): {e}")
    _confirm_minutes = None
    try:
        from src.api.patrol import patrol_runtime_config
        _confirm_minutes = int((patrol_runtime_config() or {}).get("confirm_minutes"))
    except Exception as e:
        log.warning(f"[pipeline] confirm_minutes read failed, fallback to default: {e}")
        _confirm_minutes = None
    pipelines = [_get_issue_pipeline(
        repo_key, iid, events,
        _title_map, _stage_map, _pipe_cfg_cache, _get_pipe_cfg,
        _bot_usernames, _feishu_name_cache, _events_by_issue,
        confirm_minutes=_confirm_minutes
    ) for iid in (_win_ids if _pushdown_ok else issue_ids)]
    pipelines = [p for p in pipelines if p is not None]

    # 下推失败时 events 是按「全仓」加载的，pipelines 也就成了全仓列表——这里按场景
    # 收口，否则场景详情页会静默显示所有场景的流水线（MySQL 5.7 窗口函数 1064 时的
    # 真实表现）。收口后 history_total/today_count/failed_count 由下面的 pipelines
    # 派生，口径自动一致。
    if not _pushdown_ok and _scene_filter:
        pipelines = [p for p in pipelines if str(p.get("scene_id") or "") == _scene_filter]

    tasks_without_events = []
    # Issue #1077-P：成员判定改 set——原实现是 `_iid not in issue_ids`（list 线性查找），
    # 20 万 issue / 6 千事件编号时退化成平方级，这是 13s 耗时的主因。
    _issue_ids_set = set(issue_ids)
    try:
        with db_lock:
            c = db.cursor()
            # 索引友好写法：events(repo_key, issue_id) 等值查找，避免 20 万 issue × 全表扫描
            c.execute(
                "SELECT i.issue_number, i.title FROM issue i "
                "WHERE i.repo_key=? AND i.status IN ('active','processing') AND i.issue_number > 0 "
                "AND NOT EXISTS (SELECT 1 FROM events e "
                "                WHERE e.repo_key=i.repo_key AND e.issue_id='#'||i.issue_number) "
                "LIMIT 200",
                (repo_key,)
            )
            for r in c.fetchall():
                tasks_without_events.append({"issue_id": f"#{r[0]}", "title": r[1] or ""})
    except Exception:
        pass

    _max_seq_cache = {iid: max((e["seq"] for e in evts), default=0) for iid, evts in _events_by_issue.items()}
    # Issue #1816：PR 伪 issue 的 issue_id 已在返回体改写为展示值 PR#N，缓存键是原始 id
    # （#pr_<n>_<scene>），必须用 raw_issue_id 查，否则键恒 0 沉底并按 PR 号正序。
    pipelines.sort(key=lambda p: _max_seq_cache.get(p.get("raw_issue_id") or p["issue_id"], 0), reverse=True)


    # 执行态派生（前端 B，见 multi-issue-isolation-design.md §4.4）：由 agent_tasks 实时派生，
    # 不维护 issue_agent_session.status 双份记账，避免状态漂移
    running_issues = _running_issue_ids(_repo_keys)
    for p in pipelines:
        p["executing"] = (p.get("raw_issue_id") or p["issue_id"]) in running_issues

    active = pipelines[0] if pipelines else None
    # Issue #542：history 截断为最近 history_limit 条（前端本就客户端分页展示），
    # history_total 保留全量条数；统计口径（today/failed/active_count）仍按全量计算。
    # history_offset：前端增量翻页拉取（0=最新一段；偏移后 active 不随 offset 重复返回，
    # has_more 标识是否还有更早的历史可拉）。
    if _pushdown_ok and _issues_total is not None:
        history_total = _issues_total - 1 if _issues_total > 1 else 0
    else:
        history_total = len(pipelines) - 1 if len(pipelines) > 1 else 0
    _offset = min(max(int(history_offset or 0), 0), history_total)
    _h_start = 1 + _offset
    _h_end = _h_start + history_limit
    history = pipelines[_h_start:_h_end] if len(pipelines) > 1 else []
    _has_more = (_offset + history_limit) < history_total

    from src.api.pipeline_config import get_pipeline_config
    # 注：此前的占位局部变量与入参 scene_id 同名会互相覆盖，改为独立变量名（语义仍是「按场景取配置」）
    _scene_cfg_id = ""
    pipeline_config = get_pipeline_config(_scene_cfg_id) if _scene_cfg_id else None

    _actual_repo_key = repo_key
    if events:
        _actual_repo_key = events[0].get("repo_key", repo_key) or repo_key

    from src.kernel.repo_key import from_repo_key
    return {
        "repo": from_repo_key(_actual_repo_key),
        "repo_key": _actual_repo_key,
        "active": active,
        "history": history,
        "history_total": history_total,
        "history_limit": history_limit,
        "history_offset": _offset,
        "history_has_more": _has_more,
        "active_count": 1 if active and active["result"] in ("Processing", "Pending") else 0,
        "today_count": (_issues_total if _pushdown_ok and _issues_total is not None else len(pipelines)),
        "failed_count": (len(_failed_ids) if _pushdown_ok and _failed_ids is not None
                         else len([p for p in pipelines if p["result"] == "Failed"])),
        "scene_id": _scene_filter,
        "pipeline_config": pipeline_config,
        "tasks_without_events": tasks_without_events,
        "has_tasks_without_events": len(tasks_without_events) > 0,
    }
