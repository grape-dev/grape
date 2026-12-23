"""事件处理管道：归一化 → 路由 → 存储 → Agent 执行"""
import hashlib, json, os, re, time, uuid, threading
from concurrent.futures import ThreadPoolExecutor, Future
from datetime import datetime, timedelta, timezone
from src.domains.runtime.slotted_state import build_annotations, init_slotted
from src.kernel.config import log, WORKSPACE_DIR, env_int
from src.kernel.log_dedupe import alert_once, alert_state
try:
    from src.kernel import prompt_builder as _pb
except ImportError:  # pragma: no cover — 裁剪场景降级,marker 回退存量中文
    _pb = None
from src.kernel.url_boundary import separate_bare_url_description
from src.domains.runtime.pipeline import scene_cache as _scene_cache
# Issue #5939：兜底 git 身份单点定义在 cli_env_guard（注入侧与启动自检侧共同引用），
# 不在本模块再维护一份字面量，避免双源漂移。
from src.domains.runtime.developer_commands import command_action, parse_developer_command
from src.domains.runtime.engine.cli_env_guard import (
    GIT_IDENTITY_FALLBACK_EMAIL as _BOT_FALLBACK_EMAIL,
    GIT_IDENTITY_FALLBACK_NAME as _BOT_FALLBACK_USERNAME,
)
from src.domains.runtime.engine.a2a_sha_authority import (
    DELIVERY_SHA_SOURCE_API,
    DELIVERY_SHA_SOURCE_ANCHOR,
)


def _apply_skill_dispatch_payload(evt: dict, res: dict) -> None:
    """把技能派发解析结果落进事件 payload（Issue #3789 降级来源可观测）。

    多条派发路径共用同一对键，新增键只改这一处；evt 无 payload 时静默跳过。
    """
    if not isinstance(evt.get("payload"), dict):
        return
    payload = evt["payload"]
    payload["skill_source"] = (res or {}).get("skill_source") or ""
    payload["skill_degrade_reason"] = (res or {}).get("degrade_reason") or ""


class _OwnedCursor:
    """自带连接的游标：close 时把连接一并关掉（每次取独立连接的收尾）。"""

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
    """把 `db.cursor()` / `db.commit()` / `db.rollback()` 代理到 runtime 域连接。

    pipeline 的表（events / event_active_guard / devops_agent_session ...）全在 runtime 域，
    但它同时被 mgmt 进程调用（建单同步触发）。三库模式下 mgmt 主库是本域库，直连会撞
    「表不存在」，于是事件插不进去、seq=0、需求永远不入队。这里按域取连接：
    own DSN 优先（每次新连接，pymysql 连接绑线程），单库/测试拓扑回落进程库并保留提交语义。
    """

    def cursor(self, *a, **kw):
        from src.kernel import db_registry
        # 本进程主库已经是 runtime 库时直接用主库：session_manager.db 是成熟的
        # MySQL 兼容层（方言翻译 + 连接池），换轻量连接只会引入方言差异。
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
        # 必须与 cursor() 的取连接分支一致：runtime 域进程走 session_manager.db 的
        # autocommit=False 线程级连接，这里若 return None 会让写事务一直悬着——行锁不释放、
        # 新写入的行（如 enqueue 的任务）对其它连接不可见，随后任何 rollback 直接丢掉。
        if db_registry.current_domain() == "runtime":
            from src.kernel.session_manager import db as _main
            return _main.commit()
        if db_registry.uses_own_dsn("runtime"):
            return None
        from src.kernel.session_manager import db as _main
        return _main.commit()

    def rollback(self):
        from src.kernel import db_registry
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

from src.domains.runtime.vcs.adapter import normalize_event, get_event_header
from src.domains.runtime.vcs.event_types import pr_update_triggers_subscription as _pr_update_triggers_subscription
from src.api.routing import NON_ISSUE_EVENT_ROUTE, PR_DEFAULT_AGENT, ISSUE_EVENT_TYPES, PR_EVENT_TYPES, ISSUE_CLOSED
from src.api.event_store import get_issue_summary
from src.kernel.session_manager import db, db_lock
from src.kernel.token_service import is_auth_401_error
# S86/D62：模块级统一导入——S75/S76 机械收口在 event_pipeline 留下多处
# 裸名 _native_issue_number 调用（cancelled 检查/关单/标题回写等），无此
# import 全部 NameError 被各自 try/except 吞成静默 no-op。别名字导入口（_nin_*）保留不动。
from src.domains.runtime.vcs.api_client import _native_issue_number
# Issue #3055：issue 编号判定/强转内核唯一入口（isdigit 门禁与 int() 强转全族收口）
from src.kernel.issue_ident import (
    is_native_issue_ident, is_actionable_issue_number, native_issue_number,
    normalize_issue_ident,
    deliverable_comment_ident,  # Issue #4065：可回帖口径（数字平台只认数字）
    is_autopilot_event_seq, is_autopilot_issue_ref,  # Issue #3908：autopilot 命名空间判据
)
# Issue #4065：结果评论投递指标（reason 限枚举 + 连续失败告警），kernel 可安装收集器
from src.kernel import comment_metrics as _comment_metrics
# Issue #6048：agent_tasks 创建/入队失败指标（fail-closed 收口的结构化观测面）
from src.kernel import create_task_metrics as _create_task_metrics
from src.kernel.self_loop_guard import SELF_LOOP_EVENT_TYPES

from src.domains.runtime.engine.direct_executor import (  # noqa: F401 — Phase 3 (#699) 迁往 direct_executor
    _DIRECT_FUTURES, _DIRECT_FUTURES_LOCK,
)
# Issue #1819：账号形态校验与 ACCOUNT_* 告警统一收敛到公共模块（canonical 路径）。
from src.domains.runtime.pipeline.account_env import (
    normalize_account as _normalize_account,
    log_account_alert as _log_account_alert,
)


def __getattr__(name: str):
    """PEP 562 惰性转发（Issue #699 Phase 3 + #3482 复审 Optional）：
    direct 执行入口唯一实现在 direct_executor，旧 import 路径
    ``from src.domains.runtime.pipeline.event_pipeline import _execute_agent ...``
    此前依赖先 import src.api.event_pipeline 兼容层才被 setattr 注入，新进程
    直接 import 抛 ImportError（单跑红、连跑绿）。此处按名转发到唯一实现并
    缓存回模块命名空间——旧路径可用、patch(ep, ...) 仍作用于同一模块对象，
    且不恢复旧副本的调用/分派（TC-3.2 源级守卫保持绿）。"""
    if (name.startswith("_execute_agent") or name.startswith("start_direct")
            or name.startswith("_DIRECT_")):
        from src.domains.runtime.engine import direct_executor as _de
        _val = getattr(_de, name)
        globals()[name] = _val
        return _val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

from src.kernel.event_scope import COMMENT_EVENT_TYPES as _COMMENT_EVENT_TYPES


CREATE_TASK_FAILED_CODE = "CREATE_TASK_FAILED"


def _exc_summary(exc) -> dict:
    """异常脱敏摘要（Issue #6048）：类型 + 模块 + 首帧 + 截断消息。

    只提取定位所需字段，消息经 create_task_metrics.redact_summary 去掉常见凭据
    形态，避免 token/密钥被写进 events.failure_info 或日志。
    """
    _type = type(exc).__name__
    _module = getattr(type(exc), "__module__", "") or ""
    _frame = ""
    try:
        import traceback
        _tb = traceback.extract_tb(exc.__traceback__)
        if _tb:
            _last = _tb[-1]
            _frame = f"{_last.filename.rsplit('/', 1)[-1]}:{_last.lineno}:{_last.name}"
            if not _module:
                _module = str(getattr(_last, "module", "") or "")
    except Exception as e:  # noqa: BLE001 - 归因失败不影响收口
        log.debug(f"pipeline: error attribution failed {_type}: {e}")
    return {
        "error_type": _type,
        "module": _module,
        "first_frame": _frame,
        "message": _create_task_metrics.redact_summary(exc, limit=200),
    }


def _observe_create_task_failure(reason: str, repo_key: str, seq, detail,
                                 phase: str = "dispatch") -> None:
    """记录创建/入队失败指标；连续达阈值时打结构化 ERROR 告警行（Issue #6048）。"""
    try:
        _obs = _create_task_metrics.observe_failure(reason, repo_key or "")
        if _obs.get("alert"):
            log.error(f"CREATE_TASK_FAILED_ALERT consecutive={_obs['consecutive']} "
                      f"threshold={_obs['threshold']} reason={_obs['reason']} "
                      f"repo={repo_key or '-'} seq={seq or '-'} phase={phase} "
                      f"detail={_create_task_metrics.redact_summary(detail, limit=300)}")
    except Exception as _oe:  # noqa: BLE001 - 观测失败不阻断收口
        log.warning(f"Pipeline: create_task failure metric failed seq={seq}: {_oe}")


def record_create_task_failure(reason: str, repo_key: str, seq, detail,
                               phase: str = "dispatch") -> None:
    """跨模块公共入口（Issue #6048 复审）：避免 routes 直接 import 私有符号。"""
    _observe_create_task_failure(reason, repo_key, seq, detail, phase=phase)


def fail_event(seq: int, reason: str, exit_code: int = 1, diag: dict = None):
    """跨模块公共入口（Issue #6048 复审）：统一 fail-closed 收口。"""
    _fail_event(seq, reason, exit_code=exit_code, diag=diag)


def block_task_env_inject_failure(seq, repo_key: str, env_extra: dict,
                                  *, where: str = "dispatch",
                                  fail_event: bool = True) -> bool:
    """Issue #6810：在 `dispatched` 之前判定 GRAPE_SERVER_URL 漏注入并阻断建 task。

    返回 True 表示已阻断，调用方必须早退、不得再 enqueue_task。判据 = 任务 env 里
    既没有可用的 `GRAPE_SERVER_URL`，也没有 degraded 标记——即派发链根本没执行注入，
    对应 worker 侧的 `server_url_missing`。带 degraded 标记的空基址属 #6700 探测失败
    分支（#6672 承接），不在此阻断，交由执行侧 fail-closed。

    注入失败指标由 env 解析侧按候选链分支记一次，本闸门只负责阻断与创建失败告警，
    不重复计数。`fail_event=False` 供不写 events 表的调用方（autopilot）使用：只阻断
    建 task，不向事件表写收口。"""
    from src.kernel.prompt_builder import (
        is_task_business_base_degraded as _is_degraded,
        SERVER_URL_MISSING_CODE as _missing_code,
    )
    env = env_extra or {}
    if str(env.get("GRAPE_SERVER_URL") or "").strip():
        return False
    if _is_degraded(env):
        return False
    message = (
        f"[{_missing_code}] 派发前注入校验失败：任务 env 未得到可用 GRAPE_SERVER_URL（{where}），"
        "已阻断建 task 而非派发后空转失败。"
        "处置：确认派发链路调用 resolve_task_server_env 注入 GRAPE_SERVER_URL，"
        "并修复 task_business_api_url / 网关路由使其可业务 API 可达；或重派任务重新注入。")
    _observe_create_task_failure("task_env_inject_failed", repo_key, seq,
                                 message, phase="dispatch")
    if fail_event and seq:
        _fail_event(seq, message, diag={
            "code": _missing_code, "phase": "dispatch",
            "module": "event_pipeline.block_task_env_inject_failure",
            "first_frame": "block_task_env_inject_failure:inject_gate"})
    return True


def _self_loop_clear_bypass_allows(evt: dict, repo_key: str, event_type: str) -> bool:
    """Issue #4965：owner 受控清除重派时，对**同一被拦事件**的一次性放行判定。

    清除与重派不能互相等待：被拦事件在入队前就 return、没有 agent_task，重派只能
    走 no-task 的 run_pipeline(replay=True)，而标记/台账尚未清除时重放必然再次命中
    同一拦截。故受控清除重派向 replay 传一次性放行坐标（repo_key + event_type），
    仅放行本次重放，不改变任何普通事件/普通重派的守卫语义。
    """
    _bp = evt.get("_self_loop_clear_bypass") or {}
    if not _bp:
        return False
    if _bp.get("repo_key") and _bp.get("repo_key") != (repo_key or ""):
        return False
    if _bp.get("event_type") and _bp.get("event_type") != (event_type or ""):
        return False
    return True


def _comment_note_text(payload: dict) -> str:
    """评论正文（GitCode/GitHub/Gitee 各 payload 形态统一取值）。"""
    if not isinstance(payload, dict):
        return ""
    _oa = payload.get("object_attributes", {}) or {}
    return str(_oa.get("note") or (payload.get("comment") or {}).get("body")
               or payload.get("body") or "")


def _note_self_dispatch_reason(repo_key: str, event_type: str, payload: dict,
                               bot_usernames) -> str:
    """PR note 事件的自派发抑制判据（Issue #6880）。返回原因码，空串=放行。

    判定必须先于 PR 订阅预匹配：预匹配会在自循环/台账守卫之前就为 bot actor 派发
    QA 审查，于是 bot 自己的 auto-comment 回执会再触发一轮。这里在入口先识别
    「我们发出的 PR 评论」：

    - 正文带 ``<!-- grape-auto-comment -->`` 标记（系统自动回帖）；
    - 评论作者命中平台 bot 账号表（账号级兜底，标记可能被平台净化）；
    - 正文以 ``[<Role> Agent]`` 开头（actor 被人格账号承载时的内容级兜底）；
    - 评论 id 命中出站台账（平台净化标记后仍可精确对账）。

    只对 ``note_hook_pr`` 生效：``issue_comment`` 的代发台账命中可能是经平台代理
    发送的用户回复，其恢复语义由下游等待态恢复优先处理，不能在此提前拦截。
    """
    if event_type != "note_hook_pr" or not isinstance(payload, dict):
        return ""
    if "<!-- grape-auto-comment -->" in _comment_note_text(payload):
        return "system_auto_comment"
    try:
        from src.api.event_rule import detect_agent_self_comment, extract_comment_author
        _author = extract_comment_author(payload)
        if _author:
            _bots = {str(u) for u in (bot_usernames or []) if u}
            if not _bots:
                from src.domains.mgmt.public import get_all_bot_usernames
                _bots = {str(u) for u in (get_all_bot_usernames() or []) if u}
            if _author in _bots:
                return f"bot_self_comment:{_author}"
        _role = detect_agent_self_comment(payload)
        if _role:
            return f"agent_self_comment_prefix:{_role}"
    except Exception as e:  # noqa: BLE001 - 判据读失败不升级为拦截
        log.warning(f"Pipeline: note self-dispatch author check failed (allow): {e}")
    try:
        from src.kernel.repo_key import parse_repo_key
        from src.kernel.outbound_ledger import extract_event_content_id, is_our_outbound
        _provider = parse_repo_key(repo_key)[0] if repo_key else ""
        _cid = extract_event_content_id(_provider, payload)
        if _cid and is_our_outbound(_provider, repo_key, "issue_comment", _cid):
            return "outbound_ledger_hit"
    except Exception as e:  # noqa: BLE001 - 台账读失败由其它守卫兜底
        log.warning(f"Pipeline: note self-dispatch ledger check failed (allow): {e}")
    return ""


def _get_issue_creator(repo_key: str, issue_number: str) -> str:
    """Issue #1668: 读取 Issue 创建人登录名（issue.created_by，建档固化）。"""
    num = str(issue_number or "").strip().lstrip("#")
    if not repo_key or not is_native_issue_ident(num):
        return ""
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT created_by FROM issue WHERE repo_key=? AND issue_number=? "
                "ORDER BY id LIMIT 1", (repo_key, num))
            row = c.fetchone()
        return (row[0] or "").strip() if row else ""
    except Exception as e:
        log.warning(f"resolve issue creator failed repo={repo_key} issue=#{num}: {e}")
        return ""


def get_issue_owner_id(repo_key: str, issue_number: str) -> str:
    """公开端口符号：Issue 当前承接人 user id（Issue #5509）。

    原 `_get_issue_owner_id` 为 runtime 私有实现，prompt_builder 经端口调用
    私有名不在契约面；这里提供稳定公开名，实现仍复用同一解析。
    """
    return _get_issue_owner_id(repo_key, issue_number)


def _get_issue_owner_id(repo_key: str, issue_number: str) -> str:
    """读取**团队组织**需求的归属用户 id（``issue.user_id``）。

    注意：该列是需求归属人口径（随 assignee/换手更新），并非不可变的 created_by；
    组织下派需要的是“当前承接人”身份，故沿用该列。
    仅团队组织需求携带用户身份；个人空间/无组织/无法确认组织类型时返回空串，
    保持个人仓库原来的“仓库身份（user_id=0）”行为不受影响。
    外部/机器人建的 Issue 没有 Grape 账号时同样返回空串，由调用方回退。
    """
    num = str(issue_number or "").strip().lstrip("#")
    if not repo_key or not is_native_issue_ident(num):
        return ""
    try:
        # 跨域/四进程：必须走 runtime public 具名查询（mgmt 进程的 _rt_db 是 mgmt 库，
        # 直接 SELECT issue 读不到 owner 域权威行 → 身份恒 0）。
        from src.domains.runtime.public import read_one_any

        row = read_one_any("issue_owner_context_row", (repo_key, num))
        uid = str((row[0] if row else "") or "").strip()
        org_id = str((row[1] if row and len(row) > 1 else "") or "").strip()
        if not uid or uid.lower() in ("0", "none", "null") or not org_id:
            return ""
        from src.domains.mgmt.public import get_org_is_personal

        # 个人空间保持原行为；判定失败时 fail-closed，不把个人任务改写成用户身份。
        if get_org_is_personal(org_id):
            return ""
        return uid
    except Exception as e:
        log.warning(f"resolve issue owner id failed repo={repo_key} issue=#{num}: {e}")
        return ""


def _scene_user_id(repo_key: str, issue_id: str, actor: str = "", scene_id: str = ""):
    """Issue 场景归属用户：优先 Issue 归属人的 Grape user_id（UUID）。

    没有 Grape 归属（外部/机器人建单）时回退原有 VCS 登录名反查，保持兼容。
    返回值可能是 UUID 字符串（D105 起 user_id 全局字符串化），调用方按原样透传。

    Issue #4486：登录名反查也落空时，最后按「目标场景归属」解析（场景 created_by
    → 用户级场景 user_id）。这条兜底让存量 scene_user_id=0 的 Issue 在派发时也能
    拿到真实归属，而不是把任务丢给 0（个人引擎池里永远认领不到）。
    """
    _owner_uid = _get_issue_owner_id(repo_key, issue_id)
    if _owner_uid:
        return _owner_uid
    _uid = 0
    try:
        from src.domains.runtime.engine.engine_select import _repo_user_id

        _uid = _repo_user_id(repo_key, issue_creator=actor) or 0
    except Exception:
        _uid = 0
    try:
        from src.kernel.user_ids import has_user_id
        if has_user_id(_uid):
            return _uid
    except Exception:
        if _uid:
            return _uid
    try:
        from src.domains.runtime.scene_owner_uid import resolve_scene_owner_uid

        _scene_uid = resolve_scene_owner_uid(repo_key, scene_id, candidates=(actor,))
        if _scene_uid:
            log.info(f"Pipeline: scene owner fallback hit -> uid={_scene_uid} "
                     f"scene={scene_id or '-'} issue={issue_id or '-'} (Issue #4486)")
            return _scene_uid
    except Exception as e:  # noqa: BLE001 - scene owner 回退失败按无回退处理
        log.debug(f"pipeline: scene owner fallback failed repo={repo_key} scene={scene_id}: {e}")
    return 0


def _resolve_account_chain(candidates: list, repo_key: str, issue_number: str,
                           event_type: str = "", repository: str = "",
                           fallback: str = "", extra: dict = None,
                           allow_owner_fallback: bool = False,
                           alert: bool = True) -> str:
    """Issue #1819: ACCOUNT 公共回退链（候选校形 → Issue creator → 结构化告警）。

    ``candidates`` 为 (来源标签, 原始值) 列表；非法候选（非空但含 ``/`` / ``\\`` /
    空白）被拒绝后继续回退，最终仍不可得则留空并输出 ``ACCOUNT_MISSING``。
    ``event_pipeline.resolve_actor_account`` 与 ``build_task_env`` 共用本实现，
    避免手写回退链与告警字段双实现漂移。

    ``allow_owner_fallback``（Issue #3905）：仅无 actor 的 autopilot 路径显式放行
    「回退仓库属主」——此时三级回退（actor → payload.account → issue_creator）全空
    才会命中，命中输出 ``ACCOUNT_OWNER_FALLBACK``（info）留审计；人工/事件驱动路径
    保持默认 False（Issue #1819 语义：禁止把仓库属主当成触发人）。

    ``alert=False``（Issue #3905）：调用方已用带事件上下文的 ``resolve_actor_account``
    做过权威解析与告警（直连/失败快照），这里只取值不再重复告警，避免同一任务两条
    ``ACCOUNT_MISSING``。
    """
    from src.domains.runtime.pipeline.account_env import owner_account_for_repo

    rejected = []
    account = ""
    for name, raw in candidates:
        value = _normalize_account(raw)
        if value:
            account = value
            break
        if str(raw or "").strip():
            rejected.append(name)

    if not account:
        account = _normalize_account(_get_issue_creator(repo_key, issue_number))

    owner_fallback_used = False
    if not account and allow_owner_fallback:
        account = owner_account_for_repo(repo_key)
        owner_fallback_used = bool(account)

    _extra = extra or {}
    if not alert:
        return account
    if rejected:
        _log_account_alert(
            "ACCOUNT_INVALID",
            event_type=event_type or "unknown",
            issue_number=issue_number,
            repository=repository,
            repo_key=repo_key,
            rejected=rejected,
            resolved=bool(account),
            **_extra,
        )
    if owner_fallback_used:
        # 审计口径：owner 回退不是「正常认人」，必须可区分（Issue #1819 安全语义）
        _log_account_alert(
            "ACCOUNT_OWNER_FALLBACK",
            level="info",
            event_type=event_type or "unknown",
            issue_number=issue_number,
            repository=repository,
            repo_key=repo_key,
            account_source="repo_owner",
            **_extra,
        )
    if not account:
        _log_account_alert(
            "ACCOUNT_MISSING",
            event_type=event_type or "unknown",
            issue_number=issue_number,
            repository=repository,
            repo_key=repo_key,
            fallback=(fallback + "->repo_owner") if allow_owner_fallback else fallback,
            owner_fallback=allow_owner_fallback,
            **_extra,
        )
    return account


def resolve_actor_account(evt: dict, repo_key: str = "",
                          allow_owner_fallback: bool | None = None) -> str:
    """Issue #1668/#1819: 统一解析 ACCOUNT/actor（a2a_event 兜底链）。

    优先级：a2a_event 为 payload.account → evt.actor → Issue creator；
    其余事件为 evt.actor → payload.account → Issue creator。
    所有候选值均过账号形态校验（非空且不含 ``/``），非法值（如仓库全名）
    被拒绝后继续回退；仍为空时输出结构化告警（event_type/issue_number），
    **禁止回退仓库属主**。

    Issue #3905：``allow_owner_fallback`` 显式控制「回退仓库属主」；
    传 None 时按事件类型自动判定——仅 ``autopilot_event``（无 actor 的定时派发）
    放行，其余事件默认禁止（保留 #1819 安全语义）。
    结果不写入 evt 缓存：Issue 建档前解析为空不应被永久缓存（下次调用会重新查库）。
    """
    if not isinstance(evt, dict):
        evt = {}
    payload = evt.get("payload") if isinstance(evt.get("payload"), dict) else {}
    event_type = str(evt.get("type") or evt.get("event_type") or "")
    if allow_owner_fallback is None:
        allow_owner_fallback = event_type.strip().lower().startswith("autopilot")
    issue_number = str(
        payload.get("issue_number")
        or evt.get("issue_id")
        or evt.get("issue_number")
        or ""
    ).strip().lstrip("#")
    if event_type == "a2a_event":
        # a2a_event 不使用 evt.account（外部归一化可能回退成仓库属主），
        # 严格按 payload.account → actor → Issue creator 解析。
        candidates = [("payload.account", payload.get("account")),
                      ("actor", evt.get("actor"))]
        fallback = "payload.account->actor->issue_creator"
    else:
        candidates = [("actor", evt.get("actor")),
                      ("payload.account", payload.get("account"))]
        fallback = "actor->payload.account->issue_creator"

    return _resolve_account_chain(
        candidates, repo_key, issue_number,
        event_type=event_type, repository=evt.get("repository", ""),
        fallback=fallback, allow_owner_fallback=allow_owner_fallback,
    )


def event_type_from_evt(evt: dict) -> str:
    """任务真实事件类型（Issue #6190）：webhook evt 用 ``type``，重派/DB 重建 evt 用
    ``event_type``。只读其一会让 a2a 复派发的任务行 event_type 落空，
    进而使 DEVOPS_EVENT_TYPE 为空。
    """
    if not isinstance(evt, dict):
        return ""
    return str(evt.get("type") or evt.get("event_type") or "").strip()


def resolve_dispatch_event_type(evt: dict, seq=None, agent_type: str = "") -> str:
    """派发侧真实事件类型（Issue #6851）：evt → events 行 → 内在来源兜底。

    direct 与 worker（入队/重派）共用的唯一取值口径。evt 缺 ``type``/``event_type``
    时按 ``seq`` 回查 events 行；chat 任务无事件行，按其内在来源回填 ``chat``，避免
    DEVOPS_EVENT_TYPE 落空让运行侧反推入口、误判身份。解析不到返回空串，交由
    executor 契约告警暴露，绝不臆造其它事件类型。

    与运行侧 ``executor._resolve_event_type`` 的分叉：派发侧在**建任务之前**能确认
    chat 任务的确无事件行，故可按其内在来源回填 ``chat``；运行侧只面对已建任务，
    无法区分「chat 且快照丢了 chat」与「非 chat 任务丢了值」，故不做该兜底。
    """
    _et = event_type_from_evt(evt)
    if _et:
        return _et
    if seq:
        try:
            from src.domains.runtime.event_store import event_type_for_seq
            _et = str(event_type_for_seq(seq) or "").strip()
        except Exception as e:  # noqa: BLE001 - 查询失败只降级，不阻断派发
            log.warning(f"resolve_dispatch_event_type: events lookup failed seq={seq}: {e}")
        if _et:
            return _et
    if str(agent_type or "").strip().lower() == "chat":
        return "chat"
    return ""


def _a2a_actor_for(evt: dict, issue_id: str, repo_key: str) -> str:
    """Issue #1668: 解析派生 a2a_event 的触发人账号。

    订阅 / PR 订阅 / VOD 重派统一走此入口：以派生 issue_id 构造临时 a2a_event，
    按 payload.account → actor → Issue creator 解析，避免三处内联构造重复与优先级漂移。
    """
    payload = evt.get("payload") if isinstance(evt.get("payload"), dict) else {}
    return resolve_actor_account(
        {"type": "a2a_event", "actor": evt.get("actor", ""),
         "issue_id": issue_id, "payload": payload},
        repo_key,
    )


def _payload_with_account(payload, account: str) -> dict:
    """Issue #1668: 复制 payload 并回填解析后的 account（落库与事件 actor 保持一致）。"""
    out = dict(payload) if isinstance(payload, dict) else {}
    out["account"] = account
    return out


def _get_task_repo_token(repo_key: str) -> str:
    """Issue #372 R2.4: 获取 task 行 repo_gitcode_token，区分 token 来源。

    Bot token（路径 A/B/C，不过期）→ 安全写入 task 行。
    用户 OAuth token（路径 D，会过期）→ 返回空，由 _get_task_token 运行时实时获取。

    优化：用 TokenResolver.resolve() 一次调用同时拿到 token + level，
    不再分别调 get_repo_token_with_refresh + _is_user_token_repo（两者内部重复查前三级 + get_host_user_id）。
    """
    if not repo_key:
        return ""
    try:
        from src.kernel.token_resolver import TokenResolver
        from src.domains.mgmt.public import create_provider_from_repo_key
        provider = create_provider_from_repo_key(repo_key)
        result = TokenResolver(provider).resolve(repo_key)
        # level == "user" → 路径 D 用户 token，不写入 task 行
        if result.token and result.level != "user":
            return result.token
        return ""  # 用户 token 或空，运行时实时获取
    except Exception as e:
        log.warning(f"_get_task_repo_token: resolve failed: {e}")
        return ""


def check_running_task(repo_key: str, issue_id: str) -> bool:
    """R20.1.8/R20.10.5: 检查该 issue 是否有正在执行的 task。

    两级查询：
    1. agent_tasks.status=running/dispatched（webhook pipeline 触发的 task）
    2. devops_agent_session.last_active_at > now-60s AND status=active
       （飞书 VOD / Chat direct 等非 webhook 执行场景，R21.7.2 窗口 60s）
    """
    if not repo_key or not issue_id:
        # R21.6.5: issue_id 为空时只走 session 兜底
        if not repo_key:
            return False
        return _check_session_active(repo_key)
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = _rt_db.cursor()
            # 1. 查 agent_tasks
            # 'queued' 计入活跃（#403 重试收口）：退避窗口内任务回 queued，
            # 若不查 queued，同 issue 新事件会建第二个任务 → 旧重试任务稍后
            # 被认领 → 双实例并发、双份评论。语义 =「该 issue 有任务在链上」。
            c.execute(
                "SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id=? "
                "AND status IN ('running','dispatched','queued') LIMIT 1",
                (repo_key, issue_id)
            )
            if c.fetchone():
                return True
        # 2. session 兜底
        return _check_session_active(repo_key)
    except Exception as e:
        log.warning(f"check_running_task: query failed: {e}")
        return False


def _check_session_active(repo_key: str) -> bool:
    """R20.10.5/R21.7.2: session 兜底查询——devops_agent_session 最近 60s 活跃。

    N1b 修复：原 `> datetime('now', '-60 seconds')` 是 SQLite 私有函数变体，
    翻译层不覆盖（MySQL 1064 被 except 吞掉 → 恒 False）。改为应用层预计算
    cutoff + 标准参数化 SQL，双方言行为一致（时间串 UTC "%Y-%m-%d %H:%M:%S"，
    与 datetime('now') 写入格式对齐，可字典序比较）。
    """
    import time as _time
    _cutoff = _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime(_time.time() - 60))
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT 1 FROM devops_agent_session WHERE repo_key=? "
                "AND status='active' AND last_active_at > ? LIMIT 1",
                (repo_key, _cutoff)
            )
            return c.fetchone() is not None
    except Exception:
        return False


def check_developer_command(note_content: str) -> bool:
    """评论正文是否是一条开发者指令（判定口径见 developer_commands）。"""
    return bool(parse_developer_command(note_content))


def _is_path_b_self_loop(repo_key: str, actor: str, event_type: str, issue_id: str) -> bool:
    """R20.1.1: 路径 B 自循环检测——四条件组合判断（fallback 路径）。

    主路径走 handler.is_self_loop_actor()，本函数是 handler 调用失败时的 fallback。

    1. 仓库是路径 B（level == "user"）
    2. actor == host_vcs_username
    3. event_type in (issue_comment, note_hook_pr, issue_updated)
    4. 该 issue 有正在执行的 task

    优化：用 TokenResolver.resolve_config_level() 判断路径 B（一次 _fetch 链），
    不再调 _is_user_token_repo / _is_github_user_token_repo（两者各自独立查前三级 + host_user_id）。
    """
    if not actor or not repo_key:
        return False
    # 条件 3: event_type 检查（与路径 A 共用同一集合，避免扩一处漏两处）
    if event_type not in SELF_LOOP_EVENT_TYPES:
        return False
    # 条件 1: 路径 B 仓库（level == "user"）
    try:
        from src.kernel.token_resolver import TokenResolver
        from src.domains.mgmt.public import create_provider_from_repo_key
        _provider = create_provider_from_repo_key(repo_key)
        _config_result = TokenResolver(_provider).resolve_config_level(repo_key)
        if _config_result.level != "user":
            return False
    except Exception:
        return False  # 查询失败降级为不检测（R20.1.7）
    # 条件 2: actor == host_vcs_username
    from src.domains.mgmt.public import get_host_vcs_username
    host_vcs_username = get_host_vcs_username(repo_key)
    if not host_vcs_username:
        return False  # R20.1.7: 查询失败降级为不检测
    if actor != host_vcs_username:
        return False  # actor 不是 host_user → 不是自循环
    # 条件 4: 该 issue 有正在执行的 task
    return check_running_task(repo_key, issue_id)


# Issue #565: bot 建单智能推荐仓级滑动窗口限流（进程内实现，不进 DB）
_BOT_OPEN_RECOMMEND_LIMIT = 5
_BOT_OPEN_RECOMMEND_WINDOW_SECONDS = 60.0
_BOT_OPEN_RECOMMEND_WINDOWS: dict = {}


class BotOpenRateLimited(Exception):
    """bot 建单推荐限流命中。

    ``retry_after`` 是窗口里最早一条过期的时间（秒，已加余量）。入队消费侧按它把
    投递放回 pending 延后重投；其余调用方（内部直调、重放）没有延后通道，维持丢弃。
    """

    def __init__(self, repo_key: str, retry_after: float, issue_id: str = ""):
        self.repo_key = repo_key
        self.retry_after = float(retry_after)
        self.issue_id = issue_id or ""
        super().__init__(
            f"bot open recommend rate limited (repo={repo_key}, "
            f"retry_after={self.retry_after:.1f}s)")


def _bot_open_recommend_rate_limited(repo_key: str) -> bool:
    """同 repo_key 60s 窗口内 bot 建单推荐超过 _BOT_OPEN_RECOMMEND_LIMIT 条 → True（超限不计数）。

    进程内 dict（repo_key → 时间戳列表）：webhook 去重层挡重投，重启丢失可接受。
    """
    import time as _time
    _now = _time.monotonic()
    _window = [t for t in (_BOT_OPEN_RECOMMEND_WINDOWS.get(repo_key) or [])
               if _now - t < _BOT_OPEN_RECOMMEND_WINDOW_SECONDS]
    if len(_window) >= _BOT_OPEN_RECOMMEND_LIMIT:
        _BOT_OPEN_RECOMMEND_WINDOWS[repo_key] = _window
        return True
    _window.append(_now)
    _BOT_OPEN_RECOMMEND_WINDOWS[repo_key] = _window
    return False


def _bot_open_recommend_retry_after(repo_key: str) -> float:
    """超限后至少要等多久才有空位（秒）：让窗口降到 LIMIT-1 的那条过期所需时间。

    只做「到点空位出现」的推算，不在这里夹最小值/最大值——下限（最小延后）与上限
    统一由收件箱侧 RATE_LIMIT_DEFER_MIN/MAX_SECONDS 一处夹取，避免同一概念散落两侧。
    末尾 +0.5s 是窗口边界余量：消费轮询 1.0s，余量取半轮，避免算到零点几秒时
    「到点仍落在窗口内」再撞一次限流。
    """
    _now = time.monotonic()
    _window = sorted(t for t in (_BOT_OPEN_RECOMMEND_WINDOWS.get(repo_key) or [])
                     if _now - t < _BOT_OPEN_RECOMMEND_WINDOW_SECONDS)
    if len(_window) < _BOT_OPEN_RECOMMEND_LIMIT:
        return 0.0
    _idx = len(_window) - _BOT_OPEN_RECOMMEND_LIMIT
    _wait = _BOT_OPEN_RECOMMEND_WINDOW_SECONDS - (_now - _window[_idx])
    return max(0.0, _wait) + 0.5


def _fail_scene_all_offline(seq: int, scene_id: str, agent_type: str, context: str = "",
                            repo_key: str = ""):
    """Issue #259 Optional：场景引擎全灭时统一置事件 failed 并告警（5 处调用点共用）。

    调用方在 return 前调用本 helper——helper 负责 log + fail，调用方负责 return / return False。

    引擎绑定真实性同步（docs/weekly-06/engine-binding-truth-sync-design.md §4.4）：
    原裸 update_event_status(seq, "failed") 无原因落库，排障需倒查日志。
    现改走 _fail_event 同款通路：人话原因写 events.result + agent_tasks.errors，
    前端 observability/issues 点开即见。文案含引擎名（engine_name 反查）。
    repo_key 必传（调用方都有）：仓库级场景查询依赖它，缺失时 get_pipeline_config
    会回退官方模板导致引擎名查不到（卡点①修复）。
    """
    _ctx = context or "Pipeline"
    log.warning(f"{_ctx}: scene={scene_id} {agent_type} engines all offline, skip (Issue #259)")
    # Issue #5208：统一走派发判定明细——逐引擎 heartbeat/health_score/阈值/失败率/
    # 命中规则；心跳正常而被健康分/失败率拒绝时不再误报「全部离线」。
    _reason = ""
    try:
        from src.domains.runtime.engine.dispatch_decision import (
            scene_dispatch_failure_detail, format_dispatch_failure_reason)
        _detail = scene_dispatch_failure_detail(
            scene_id, agent_type, repo_key=repo_key or "")
        _reason = format_dispatch_failure_reason(_detail)
    except Exception as _e:
        log.warning(f"_fail_scene_all_offline: dispatch detail failed: {_e}")
    if not _reason:
        # 兜底：反查场景绑定的引擎名列表，拼人话（旧口径）
        _engine_names = []
        try:
            from src.api.pipeline_config import get_scene_engine_ids
            _eids = get_scene_engine_ids(scene_id, agent_type, repo_key=repo_key) or []
            if _eids:
                from src.domains.runtime.engine.engine_select import engine_name as _en
                _seen = set()
                for _eid in _eids:
                    _nm = _en(int(_eid))
                    if _nm and _nm not in _seen:
                        _seen.add(_nm)
                        _engine_names.append(_nm)
        except Exception as _e:
            log.warning(f"_fail_scene_all_offline: engine name lookup failed: {_e}")
        if _engine_names:
            _reason = (f"绑定的 {len(_engine_names)} 台引擎（{', '.join(_engine_names)}）全部离线，"
                       f"任务无法派发（scene={scene_id}, agent={agent_type}）")
        else:
            _reason = f"场景绑定的引擎全部离线，任务无法派发（scene={scene_id}, agent={agent_type}）"
    _fail_event(seq, _reason)

def _scene_node_by_tag(nodes: list, tag: str):
    """首个 enabled 的指定 tag 节点（QA / SRE 节点提取的唯一口径）。

    `enabled` 缺省视为 True：存量场景节点未必写该键，缺省即启用。soul-only 节点
    也在此返回，skill/soul 的取值由调用方决定。
    """
    return next((n for n in nodes if n.get("tag") == tag and n.get("enabled", True)), None)


def _scene_qa_skill(repo_key: str, scene_id: str, matches: list) -> str:
    """取指定场景 QA 节点的 skill（或 Soul 伪键）：优先从订阅匹配列表取，查不到再读场景节点表。

    Issue #5999：soul-only QA 节点用 `soul:<sha1前8位>` 伪键参与同 skill 去重/排除。
    """
    for m in matches:
        if m[0] == scene_id and m[1]:
            return m[1]
    try:
        import json as _json
        # 场景节点归 mgmt（devops_pipeline_scene）；口径照旧「不按 is_active 过滤」——
        # 存量停用场景仍可能被 QA 节点解析命中；缓存见 scene_cache。
        _nodes_json = _scene_cache.scene_nodes_any(repo_key, scene_id)
        if _nodes_json is not None:
            nodes = _json.loads(_nodes_json or "[]")
            qa_node = _scene_node_by_tag(nodes, "qa")
            if qa_node:
                return qa_node.get("skill", "") or _node_soul_key(qa_node)
    except Exception as e:  # noqa: BLE001 - qa 节点查询失败按无节点处理
        log.debug(f"pipeline: scene qa node lookup failed repo={repo_key} scene={scene_id}: {e}")
    return ""


def _filter_pr_sub_matches(matches: list, issue_scene_id: str, bound_issue: bool = False,
                           issue_qa_skill: str = "") -> list:
    """PR 订阅匹配结果过滤（Issue #426 修复口径 + skill 级去重口径）：
    1. 仅当 PR 绑定了 Issue（bound_issue=True）时，
       排除 PR 关联 Issue 所在场景（绑 Issue 即问题已被他人解决，该场景无需再被订阅唤醒）；
       其余情况订阅场景不再因绑定关系被排除
    2. bound_issue=True 且 issue_qa_skill 非空时，排除与 Issue 场景同 skill 的场景
       （同 skill 审查重复；#426 后补）
    3. 剩余场景中 qa_skill 相同的只保留第一个（同 skill 重复审查浪费资源，#318 保留）

    matches: [(scene_id, qa_skill, qa_engine_ids, sre_skill, sre_engine_ids), ...]
    issue_scene_id: PR 关联 Issue 所在场景（空=无关联 Issue）
    bound_issue: PR 是否绑定了关联 Issue
    issue_qa_skill: Issue 所在场景 QA 节点的 skill（仅 bound_issue=True 时使用）
    """
    # 1. PR 绑定了 Issue 时排除 Issue 所在场景
    if bound_issue and issue_scene_id:
        matches = [m for m in matches if m[0] != issue_scene_id]
    # 2. PR 绑定了 Issue 时排除同 qa_skill 场景
    if bound_issue and issue_qa_skill:
        matches = [m for m in matches if m[1] != issue_qa_skill]
    # 3. 相同 qa_skill 只保留第一个
    seen_skills = set()
    deduped = []
    for m in matches:
        if m[1] not in seen_skills:
            seen_skills.add(m[1])
            deduped.append(m)
    return deduped


# ===== Issue #5984：PR 订阅派发目标场景（TARGET_SCENE_ID / TARGET_SCENE）解析 =====
TARGET_SCENE_UNRESOLVED_REASON = "target_scene_unresolved"
# 需要目标场景的回归门禁技能标识：真实回归门禁 QA 技能名以该前缀开头。
# 普通 QA 订阅不触发网络取文件与 fail-closed 留痕，避免改变既有订阅语义。
_TARGET_SCENE_REQUIRED_SKILL_MARKERS = ("scene-regression",)


def _pr_changed_paths_from_evt(evt: dict) -> list:
    """从事件已在内存中的字段提取 PR 变更文件路径（不触网）。"""
    if not isinstance(evt, dict):
        return []
    cached = evt.get("_pr_diff_files")
    if isinstance(cached, list) and cached:
        return [str(p) for p in cached if p]
    payload = evt.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            payload = {}
    if not isinstance(payload, dict):
        return []
    try:
        from src.domains.runtime.vcs.event_types import normalize_files
        files = normalize_files(payload)
    except Exception as e:
        log.warning(f"Pipeline #5984: normalize PR files failed: {e}")
        return []
    paths = []
    for bucket in ("added", "modified", "deleted"):
        for item in files.get(bucket) or []:
            p = item.get("path") if isinstance(item, dict) else item
            if p and p not in paths:
                paths.append(str(p))
    return paths


def _fetch_pr_changed_paths(repo_key: str, evt: dict) -> list:
    """PR 变更文件清单兜底：事件内无清单时按 PR 号调 provider /pulls/<n>/files。"""
    cached = evt.get("_pr_diff_files")
    if isinstance(cached, list) and cached:
        return [str(p) for p in cached if p]
    try:
        payload = evt.get("payload") or {}
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            return []
        pr_num = _pr_num_for_evt(evt)
        if not pr_num:
            return []
        from src.domains.runtime.vcs.event_types import normalize_files, has_file_changes
        from src.domains.runtime.vcs.files_enrich import fetch_files_via_api
        token = _get_repo_api_token(repo_key)
        raw = fetch_files_via_api(evt.get("source") or "", payload, repo_key, token,
                                  pr_number=pr_num)
        files = normalize_files(raw)
        if not has_file_changes(files):
            return []
        paths = []
        for bucket in ("added", "modified", "deleted"):
            for item in files.get(bucket) or []:
                p = item.get("path") if isinstance(item, dict) else item
                if p and p not in paths:
                    paths.append(str(p))
        evt["_pr_diff_files"] = paths
        return paths
    except Exception as e:
        log.warning(f"Pipeline #5984: fetch PR files failed repo={repo_key}: {e}")
        return []


def _scene_bound_skills(scene: dict) -> set:
    skills = set()
    for node in (scene or {}).get("nodes") or []:
        if not isinstance(node, dict):
            continue
        skill = str(node.get("skill") or "").strip()
        if skill:
            skills.add(skill)
    return skills


def _skills_from_changed_paths(paths: list, known_skills: set) -> set:
    """从变更路径中识别所属技能：路径段与已知技能名整段相等才算命中。"""
    matched = set()
    known = {s for s in (known_skills or set()) if s}
    for raw in paths or []:
        p = str(raw or "").replace("\\", "/").strip("/")
        if not p:
            continue
        segs = [s for s in p.split("/") if s]
        if "skills" in segs:
            segs = segs[segs.index("skills") + 1:]
        for skill in known:
            if skill in segs:
                matched.add(skill)
    return matched


def _target_scene_required(repo_key: str, sub_scene_id: str, qa_skill: str = "",
                           opts: dict = None) -> bool:
    """当前订阅是否要求目标场景（回归门禁技能 / 显式订阅开关）。

    opts 可由调用方传入已读取的高级选项，避免同一次解析里重复查库。
    """
    if any(m in str(qa_skill or "").lower() for m in _TARGET_SCENE_REQUIRED_SKILL_MARKERS):
        return True
    if opts is None:
        try:
            from src.api.session_store import get_scene_advanced_options
            opts = get_scene_advanced_options(repo_key, sub_scene_id) or {}
        except Exception:
            opts = {}
    if str(opts.get("require_target_scene", "") or "").lower() in ("1", "true", "yes"):
        return True
    return False


def _record_target_scene_unresolved(repo_key: str, evt: dict, sub_scene_id: str,
                                    detail: str) -> None:
    """fail-closed 留痕：写 event_skipped(target_scene_unresolved)，不注入猜测值。"""
    try:
        from src.api.event_store import append_skipped_event
        event_type = str((evt or {}).get("type") or (evt or {}).get("event_type") or "a2a_event")
        issue_id = str((evt or {}).get("issue_id") or "")
        append_skipped_event(
            repo_key, event_type, TARGET_SCENE_UNRESOLVED_REASON,
            detail=f"missing variable TARGET_SCENE_ID; subscription scene={sub_scene_id}; "
                   f"required: advanced_options.target_scene_id or a PR whose changed skill "
                   f"is bound by exactly one repo scene; {detail}",
            issue_id=issue_id,
        )
    except Exception as e:
        log.warning(f"Pipeline #5984: record target_scene_unresolved failed: {e}")
    log.warning(f"Pipeline #5984: target scene unresolved repo={repo_key} "
                f"scene={sub_scene_id}: {detail}")


def _resolve_pr_target_scene(repo_key: str, evt: dict, sub_scene_id: str,
                             qa_skill: str = "") -> tuple:
    """解析 PR 订阅派发的目标场景，返回 (target_scene_id, target_scene_name)。

    顺序：订阅 advanced_options.target_scene_id 显式覆盖 > PR 变更技能反查绑定场景
    （候选唯一才采用）。无法唯一确定 → 写 event_skipped(target_scene_unresolved)，
    返回空串（不注入猜测值）。
    """
    if not repo_key or not sub_scene_id:
        return "", ""
    try:
        from src.api.session_store import get_scene_advanced_options
        opts = get_scene_advanced_options(repo_key, sub_scene_id) or {}
    except Exception as e:
        log.warning(f"Pipeline #5984: read scene advanced_options failed: {e}")
        opts = {}

    explicit_id = str(opts.get("target_scene_id", "") or "").strip()
    required = _target_scene_required(repo_key, sub_scene_id, qa_skill, opts=opts)
    # 普通 PR 订阅零影响：未要求目标场景且订阅未显式配置 target_scene_id 时，
    # 直接返回空串，不反查、不注入、不写 event_skipped（保持既有订阅语义）。
    if not required and not explicit_id:
        return "", ""
    if explicit_id:
        try:
            from src.domains.mgmt import public as _mgmt
            active = _mgmt.scene_id_exists_any(explicit_id, repo_key)
        except Exception as e:
            log.warning(f"Pipeline #5984: validate target_scene_id failed: {e}")
            active = ""
        if not active:
            _record_target_scene_unresolved(
                repo_key, evt, sub_scene_id,
                f"explicit target_scene_id={explicit_id} not found or not active in repo")
            return "", ""
        name = str(opts.get("target_scene", "") or "").strip()
        if not name:
            try:
                from src.domains.mgmt import public as _mgmt
                scene = _mgmt.scene_by_id(explicit_id, repo_key=repo_key) or {}
                name = scene.get("display_name") or scene.get("name") or explicit_id
            except Exception:
                name = explicit_id
        return explicit_id, name

    paths = _pr_changed_paths_from_evt(evt)
    if not paths and required:
        paths = _fetch_pr_changed_paths(repo_key, evt)
    if not paths:
        if required:
            _record_target_scene_unresolved(
                repo_key, evt, sub_scene_id,
                "PR changed file list unavailable; cannot reverse-lookup bound scenes")
        return "", ""

    try:
        from src.domains.mgmt import public as _mgmt
        scenes = _mgmt.scene_list(repo_key=repo_key) or []
    except Exception as e:
        log.warning(f"Pipeline #5984: list repo scenes failed: {e}")
        scenes = []

    known_skills = set()
    for scene in scenes:
        known_skills.update(_scene_bound_skills(scene))
    changed_skills = _skills_from_changed_paths(paths, known_skills)
    if not changed_skills:
        _record_target_scene_unresolved(
            repo_key, evt, sub_scene_id,
            f"changed files map to no scene-bound skill; changed_paths={paths[:20]}")
        return "", ""

    candidates = []
    for scene in scenes:
        if _scene_bound_skills(scene) & changed_skills:
            sid = str(scene.get("id") or scene.get("scene_id") or "").strip()
            if sid:
                candidates.append((sid, scene.get("display_name") or scene.get("name") or sid))
    unique = {}
    for sid, name in candidates:
        unique[sid] = name
    if len(unique) != 1:
        _record_target_scene_unresolved(
            repo_key, evt, sub_scene_id,
            f"changed_skills={sorted(changed_skills)} candidates={sorted(unique)}; "
            f"unique target scene required")
        return "", ""
    sid, name = next(iter(unique.items()))
    return sid, name


def _match_pr_subscription(repo_key: str, evt: dict, event_type: str, pr_branch: str) -> list:
    """PR 无关联 Issue 时，按 PR target_branch 匹配场景 work_branch，唤醒 QA agent。

    支持多个场景命中同一 PR（多 QA 并行审查）。
    返回 [(scene_id, qa_skill, qa_engine_ids, sre_skill, sre_engine_ids), ...] 匹配列表。
    """
    if not pr_branch:
        return []
    try:
        # PR 订阅场景（mgmt 表）：只取启用订阅且在用的场景，过滤条件由 owner 侧一条语句持有；
        # 批量结果按 repo_key 进程内缓存（scene_cache），多场景粒度不被单场景口径削平。
        rows = _scene_cache.list_pr_subscription_scenes_any(repo_key)
        matches = []
        for scene_id, nodes_json, adv_opts_json in rows:
            # 匹配 work_branch
            import json as _json
            try:
                adv_opts = _json.loads(adv_opts_json or "{}")
            except Exception:
                adv_opts = {}
            work_branch = adv_opts.get("work_branch", "main") or "main"
            if work_branch != pr_branch:
                continue
            nodes = json.loads(nodes_json or "[]")
            qa_node = _scene_node_by_tag(nodes, "qa")
            # Issue #5999：QA 节点 skill 或 soul 至少其一即可参与 PR 订阅匹配；
            # soul-only 用稳定伪键（不同 Soul 不合并、同一 Soul 去重），禁止静默跳过。
            _qa_skill = (str(qa_node.get("skill") or "").strip()
                         if qa_node else "")
            if not _qa_skill:
                _qa_skill = _node_soul_key(qa_node) if qa_node else ""
            if not qa_node or not _qa_skill:
                continue
            sre_node = _scene_node_by_tag(nodes, "sre")
            sre_skill = sre_node.get("skill", "") if sre_node else ""
            sre_engine_ids = sre_node.get("engine_runtime_ids", []) if sre_node else []
            matches.append((
                scene_id, _qa_skill, qa_node.get("engine_runtime_ids", []),
                sre_skill, sre_engine_ids
            ))
        return matches
    except Exception as e:
        log.warning(f"Pipeline: PR subscription match failed: {e}")
        return []


# ===== Issue #4385：PR 订阅 fan-out 按 (repo, pr, head_sha, target_branch, skill) 短窗去重 =====
# 多 scene 并行订阅同一 PR 时，同一 head_sha + 目标分支的同 skill 审查在去重窗口内只派发一次；
# 目标分支纳入键位（R6-2）：同 head_sha 的 retarget（#4185）改目标分支 → 新键重新审查。
# 命中写 event_skipped（reason + 命中任务 seq/报告 id）+ 日志，禁止静默丢派发。
# 账本 = 独立表 `grape_t_pr_review_dedupe_keys`（(repo_key, 键哈希, event_seq) 主键，
# 每个事件各一行保留事件粒度），与事件落库同事务写入；查询按 (repo_key, 键哈希)
# 等值 + 时间窗命中，返回同键全部行，status 从 events 读（Issue #7083 迁出 payload
# LIKE 扫描；事件粒度恢复「任一活跃/完成即阻断」等价性）。
# 另配 `grape_t_pr_review_dedupe_guard` 唯一键做派发前 in-flight 原子抢占
# （见 event_store.claim_pr_review_dedupe_guard），补「判重 SELECT → 事件落库」竞态窗口。
PR_REVIEW_DEDUPE_KEY_FIELD = "_pr_review_dedupe_keys"
# 守卫 claim_token 随派发事件 payload 落库（Issue #4385 QA 第三轮 Required）：
# 终态重试的条件窃取期望值取自该登记记录，禁止读当前守卫行——SELECT 与 UPDATE
# 同锁恒相等会让「条件窃取」退化为「无条件窃取」，并发 in-flight 双派发。
PR_REVIEW_CLAIM_TOKEN_FIELD = "_pr_review_dedupe_claim_token"
PR_REVIEW_SKIP_REASON = "duplicate_pr_head"
PR_REVIEW_REUSE_REASON = "reuse_pr_report"
# 判重查询上限：窗口内同键登记行远小于该值（主键等值命中，上限仅作护栏）。
_PR_REVIEW_DEDUPE_QUERY_LIMIT = 200
# 命中即跳过的状态集：pending/queued/dispatched/running = 活跃任务；completed = 报告已产出
# （复用路径）。failed/cancelled/timeout 允许立即重派，与 a2a_dispatch_guard 失败重试口径一致。
_PR_REVIEW_DEDUPE_HIT_STATUS = ("pending", "queued", "dispatched", "running", "completed")


def _pr_review_dedupe_window_seconds() -> int:
    """去重窗口：`PR_REVIEW_DEDUPE_WINDOW_SECONDS`，默认 600s，允许 300–600 区间。

    越界值收敛到边界并告警（非法/缺省回退 600），保证配置错误不会把窗口清零
    （清零等于去重闸门整段失效，与未配置不可区分）。

    数值口径（架构闸 C-2 / 五源闸）：默认 600 与 300 下限均为 **policy bound**
    而非实测值——`<undecided: 需要同 (repo,pr,head_sha,target_branch,skill) 键
    重复 webhook 到达间隔分布的实测 + 300 下限的业务依据>`；env override 保留，
    收敛后应把实测补进 docs/issue-4385/spec.md 并回填本注释。
    """
    raw = (os.environ.get("PR_REVIEW_DEDUPE_WINDOW_SECONDS") or "").strip()
    val = 600
    if raw:
        try:
            val = int(raw)
        except ValueError:
            log.warning(f"invalid PR_REVIEW_DEDUPE_WINDOW_SECONDS {raw!r}, fallback to 600")
            val = 600
    if val < 300:
        log.warning(f"PR_REVIEW_DEDUPE_WINDOW_SECONDS {val} below floor, clamped to 300")
        return 300
    if val > 600:
        log.warning(f"PR_REVIEW_DEDUPE_WINDOW_SECONDS {val} above ceiling, clamped to 600")
        return 600
    return val


def _head_sha_slots(payload: dict):
    """按优先级产出 head sha 的定位槽：``(container, sha_keys, ref_target)``。

    读（``resolve_pr_head_sha``）与写（``_overwrite_event_head_sha``）共用这一份
    形态映射，新增 provider 形态只改这里，避免读写两处各自演进后漂移。
    ``ref_target`` 为该槽对应的分支 ref 写入位置 ``(container, key)``，无则 ``None``。
    """
    for container_name in ("pull_request", "merge_request"):
        pr_obj = payload.get(container_name)
        if not isinstance(pr_obj, dict):
            continue
        head = pr_obj.get("head")
        if isinstance(head, dict):
            yield head, ("sha",), (head, "ref")
        ref_target = ((pr_obj, "source_branch")
                      if container_name == "merge_request" else None)
        yield pr_obj, ("sha",), ref_target
    obj = payload.get("object_attributes")
    if isinstance(obj, dict):
        last = obj.get("last_commit")
        if isinstance(last, dict):
            yield last, ("id", "sha"), (obj, "source_branch")
        yield obj, ("sha",), (obj, "source_branch")
    commits = payload.get("commits")
    if isinstance(commits, list) and commits:
        last = commits[-1]
        if isinstance(last, dict):
            yield last, ("id", "sha"), None


def resolve_pr_head_sha(evt: dict) -> str:
    """PR 事件 head sha 解析（Issue #4385 T1）。

    兼容现有 payload 形态：`pull_request.head.sha`（GitCode/GitHub PR）/
    `pull_request.sha`（GitLab merge_request）/ `object_attributes.last_commit.id|.sha` /
    `object_attributes.sha` / `commits[-1].id`（update 事件 last-commit 回退）。
    结果缓存 `evt["_pr_sub_head_sha"]`，同一事件两通道（1.5 预匹配 + 主路由）口径一致。
    Issue #7397：PR 订阅闸门会先以现场 ``pulls.get`` 的 head.sha 收敛并写入该缓存，
    此时返回的是现场权威值（不是滞后的 payload 值）。取不到返回空串。
    """
    cached = str(evt.get("_pr_sub_head_sha", "") or "").strip()
    if cached:
        return cached
    payload = evt.get("payload", {}) or {}
    if not isinstance(payload, dict):
        return ""
    sha = ""
    for container, keys, _ref in _head_sha_slots(payload):
        for key in keys:
            value = str(container.get(key) or "").strip()
            if value:
                sha = value
                break
        if sha:
            break
    if sha:
        evt["_pr_sub_head_sha"] = sha
    return sha


def resolve_pr_head_ref(evt: dict) -> str:
    """PR 事件 head 分支 ref 解析（Issue #4842）。

    供 worktree 物化按 PR head sha 检出时使用 head 分支做 fetch 兜底。兼容
    ``pull_request.head.ref`` / ``merge_request.source_branch`` /
    ``object_attributes.source_branch``；取不到返回空串。
    """
    payload = evt.get("payload", {}) or {}
    from src.kernel.pr_scope import source_branch_from_payload
    return source_branch_from_payload(payload)


def _overwrite_event_head_sha(payload: dict, sha: str, ref: str = "") -> None:
    """把现场 head 写回事件 payload 中承载 head 叙事的字段（Issue #7397）。

    只覆盖原本就承载 head 的字段，不新建 ``pull_request.head`` 等结构若其不存在，
    避免改变其它消费方的解析口径。定位与读取共用 ``_head_sha_slots``；同一 payload
    同时带多个非空 head 槽时全部刷新，避免残留旧值。
    """
    for container, keys, ref_target in _head_sha_slots(payload):
        for key in keys:
            if not str(container.get(key) or "").strip():
                continue
            container[key] = sha
            if ref and ref_target:
                ref_obj, ref_key = ref_target
                ref_obj[ref_key] = ref


def _reconcile_pr_subscription_head(repo_key: str, evt: dict, event_type: str,
                                    force: bool = False) -> None:
    """PR 订阅 head 权威收敛（Issue #7397）。

    现场 ``pulls.get`` 的 ``head.sha`` 是正文 head、派发/去重锚点、注入 env 的唯一
    权威。squash 后 payload head 滞后时以现场值覆盖正文并落漂移标注（复用
    ``pr_resync`` 的 ``head_sync_fields``）；回读失败 fail-open 保留 payload 值并以
    ``payload:degraded:<reason>`` 作为 ``_pr_sub_head_sha_source`` 暴露降级来源。

    结果缓存 ``evt["_pr_sub_head_sha"]`` / ``_pr_sub_head_sha_source``，同一事件的
    去重闸门与 env 注入同源消费。仅 PR 实体事件触发；合并事件不再审查，跳过。
    ``force`` 供重派路径（事件类型已被改写为 a2a_event）从 payload 识别 PR。
    """
    try:
        payload = evt.get("payload")
        if not isinstance(payload, dict):
            return
        is_pr_event = event_type in PR_EVENT_TYPES or (
            force and _is_pr_entity_event(event_type, payload))
        if not is_pr_event or event_type == "pull_request_merged":
            return
        cached_sha = str(evt.get("_pr_sub_head_sha") or "").strip()
        if cached_sha and str(evt.get("_pr_sub_head_sha_source") or "").strip() \
                == DELIVERY_SHA_SOURCE_API:
            return
        pr_number, _ = _extract_pr_number(evt, payload, event_type)
        if not pr_number:
            return
        recorded = resolve_pr_head_sha(evt)
        head_ref = resolve_pr_head_ref(evt)
        from src.domains.runtime.vcs.pr_resync import resolve_pr_subscription_head
        result = resolve_pr_subscription_head(repo_key, pr_number, recorded, head_ref)
        sha = str(result.get("sha") or "").strip()
        source = str(result.get("source") or "").strip()
        if not sha and not recorded:
            return
        payload["head_sha_source"] = source
        if result.get("live"):
            evt["_pr_sub_head_sha"] = sha
            evt["_pr_sub_head_sha_source"] = source
            if result.get("ref"):
                evt["_pr_sub_head_ref"] = result["ref"]
            _overwrite_event_head_sha(payload, sha, str(result.get("ref") or ""))
            payload["_review_head_sha"] = sha
            stale = result.get("stale") or {}
            if stale:
                payload["head_stale"] = True
                payload["head_stale_reason"] = stale.get("head_stale_reason") or ""
                payload["recorded_head_sha"] = stale.get("recorded_head_sha") or ""
                payload["remote_head_sha"] = stale.get("remote_head_sha") or ""
                log.info(f"Pipeline: PR #{pr_number} subscription head drift corrected "
                         f"payload={recorded[:12] or '-'} live={sha[:12]} "
                         f"reason={payload['head_stale_reason']} repo={repo_key}")
        else:
            evt["_pr_sub_head_sha_source"] = source
            log.warning(f"Pipeline: PR #{pr_number} subscription live head unresolved "
                        f"({source}); keep payload head {recorded[:12] or '-'} as narrative")
    except Exception as _e:  # noqa: BLE001 - head 收敛失败不得阻断事件派发
        log.warning(f"Pipeline: PR subscription head reconcile failed "
                    f"(repo={repo_key}, type={event_type}): {_e}")


def _pr_review_dedupe_key(repo_key: str, pr_number, head_sha: str, qa_skill: str,
                          target_branch: str = "") -> str:
    """去重键（可读前缀便于排查）：repo + pr + head_sha + target_branch + skill。

    target_branch 纳入键位（Issue #4385 R6-2）：同一 head_sha 改目标分支（#4185 retarget）
    产生新键，不会被旧目标分支的窗口登记按 duplicate_pr_head 永久吞掉。
    """
    return f"prrev:{repo_key}|{pr_number}|{head_sha}|{target_branch}|{qa_skill}"


def _query_pr_review_dedupe_rows(repo_key: str, dedupe_key: str,
                                 window_seconds: int) -> list:
    """窗口内同键登记行（`grape_t_pr_review_dedupe_keys` 等值命中），返回
    ``[{seq,status,created_at,claim_token}]``（seq DESC）。

    账本按事件粒度登记：同一键被多个 fan-out 事件登记时返回**全部**行（不是只
    最新一行），闸门据此恢复旧实现「同键任一事件活跃/已完成即阻断」。status 从
    events 现读（LEFT JOIN 缺失记空、按现口径跳过），保留活跃/终态语义。
    created_at 以同形 UTC 字符串比较窗口（禁止写死时区偏移，#512 同构教训）。
    查询失败按「无登记」处理（fail-open，去重不阻断派发）。
    """
    if not dedupe_key or window_seconds <= 0:
        return []
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    from src.api.event_store import _pr_review_dedupe_hash
    cutoff = (_dt.now(_tz.utc) - _td(seconds=window_seconds)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT k.event_seq, e.status, k.created_at, k.claim_token "
                "FROM grape_t_pr_review_dedupe_keys k "
                "LEFT JOIN events e ON e.seq = k.event_seq "
                "WHERE k.repo_key=? AND k.dedupe_hash=? AND k.created_at >= ? "
                "ORDER BY k.event_seq DESC LIMIT ?",
                (repo_key, _pr_review_dedupe_hash(dedupe_key), cutoff,
                 _PR_REVIEW_DEDUPE_QUERY_LIMIT))
            rows = c.fetchall()
    except Exception as _e:
        log.warning(f"Pipeline: PR review dedupe query failed (allow-through): {_e}")
        return []
    return [{"seq": seq, "status": str(status or "").strip(),
             "created_at": created_at, "claim_token": str(token or "")}
            for seq, status, created_at, token in rows or []]


def _record_pr_review_skip(repo_key: str, event_type: str, pr_number, dedupe_key: str, hit: dict):
    """命中去重/复用的留痕（Issue #4385 T2/T3/T6）：event_skipped + 日志，字段固定。

    detail 固定含 key / reason / existing_task_seq / report_id / status；
    completed → reason=reuse_pr_report（报告复用路径），其余活跃态 → duplicate_pr_head。
    report_id 优先取命中事件的 agent_tasks.id，取不到回退事件 seq；in-flight 竞态
    （守卫抢占失败但事件尚未落库）标记 status=in_flight / report_id=unknown。
    """
    _seq = int((hit or {}).get("seq") or 0)
    _status = str((hit or {}).get("status") or "") or "in_flight"
    reason = PR_REVIEW_REUSE_REASON if _status == "completed" else PR_REVIEW_SKIP_REASON
    report_id = str(_seq) if _seq > 0 else "unknown"
    if _seq > 0:
        try:
            with db_lock:
                c = _rt_db.cursor()
                c.execute("SELECT id FROM agent_tasks WHERE repo_key=? AND event_seq=? "
                          "ORDER BY id DESC LIMIT 1", (repo_key, _seq))
                _row = c.fetchone()
                if _row and _row[0]:
                    report_id = _row[0]
        except Exception as e:  # noqa: BLE001 - report_id 反查失败仅降级为无 id
            log.debug(f"pipeline: dedupe report id lookup failed repo={repo_key} seq={_seq}: {e}")
    detail = (f"key={dedupe_key} reason={reason} existing_task_seq={_seq} "
              f"report_id={report_id} status={_status}")
    try:
        from src.api.event_store import append_skipped_event
        append_skipped_event(repo_key, event_type, reason, detail,
                             issue_id=f"#pr_{pr_number}" if pr_number else "")
    except Exception as _e:
        log.warning(f"Pipeline: PR review dedupe skip record failed: {_e}")
    log.info(f"Pipeline: PR review dedupe skip — {detail}")


def _gate_pr_review_matches(repo_key: str, evt: dict, event_type: str, matches: list) -> list:
    """PR 订阅 fan-out 派发前闸门（Issue #4385 T2）。

    逐场景计键：① 窗口内已有活跃/已完成事件 → 丢弃并留痕（skip/reuse）；
    ② 无命中 → 用 (repo, dedupe_hash) 唯一守卫原子抢占，抢不到（并发同键）同样丢弃；
    ③ 抢到 → 登记键到 evt payload（随派发事件落库即账本）。同一事件两通道复用
    claim_token，自身登记不重复留痕。head_sha / PR 号缺失或窗口非法 → 原样放行。
    """
    if not matches:
        return matches
    try:
        # Issue #7397：派发/去重锚点与正文、env 同源取现场 pulls.get head.sha。
        _reconcile_pr_subscription_head(repo_key, evt, event_type)
        head_sha = resolve_pr_head_sha(evt)
        if not head_sha:
            return matches
        payload = evt.get("payload")
        if not isinstance(payload, dict):
            return matches
        pr_obj = payload.get("pull_request", {}) or payload.get("merge_request", {}) or {}
        obj_attrs = payload.get("object_attributes", {}) or {}
        pr_number = pr_obj.get("number", pr_obj.get("iid", "")) or obj_attrs.get("iid", "")
        if not pr_number:
            return matches
        target_branch = resolve_pr_target_branch(evt)
        window = _pr_review_dedupe_window_seconds()
        if window <= 0:
            return matches
        from src.api.event_store import claim_pr_review_dedupe_guard
        # 同一事件两通道（1.5 预匹配 + 主路由）共用 claim_token；已留痕键用 list
        # 记录（list 可 JSON 序列化，evt 会被 dict() 浅拷贝进事件 JSON，禁止 set）。
        claim_token = str(evt.get("_pr_review_dedupe_claim_token") or "")
        if not claim_token:
            claim_token = uuid.uuid4().hex
            evt["_pr_review_dedupe_claim_token"] = claim_token
        _skipped_once = evt.get("_pr_review_dedupe_skipped")
        if not isinstance(_skipped_once, list):
            _skipped_once = []
            evt["_pr_review_dedupe_skipped"] = _skipped_once
        allowed = []
        for m in matches:
            qa_skill = str(m[1] or "").strip()
            if not qa_skill:
                allowed.append(m)
                continue
            key = _pr_review_dedupe_key(repo_key, pr_number, head_sha, qa_skill, target_branch)
            rows = _query_pr_review_dedupe_rows(repo_key, key, window)
            hit = next((r for r in rows if r["status"] in _PR_REVIEW_DEDUPE_HIT_STATUS), None)
            if hit:
                if key not in _skipped_once:
                    _skipped_once.append(key)
                    _record_pr_review_skip(repo_key, event_type, pr_number, key, hit)
                continue
            # 既有登记均为可重派终态（rows 非空且无命中）→ 条件窃取其守卫。
            # 期望值取自账本里最新登记事件记录的旧 claim_token（随 payload 落库），
            # 禁止读当前守卫行：SELECT 与 UPDATE 同锁恒相等 → 条件窃取退化无条件
            # 窃取 → W2 抢到守卫但事件未落库时 W3 仍能窃走（双派发，QA 第三轮 Required）。
            # 当前守卫 token ≠ 登记记录 = 并发 in-flight → 不窃取，claim 失败走 skip
            # 留痕。登记无 token（升级前落库的旧事件）同样不窃取（fail-closed，窗口后自愈）。
            expected_token = rows[0].get("claim_token") or "" if rows else ""
            claim = claim_pr_review_dedupe_guard(
                repo_key, key, window, claim_token,
                expected_claim_token=expected_token)
            if not claim.get("claimed"):
                # 并发同键已在派发（事件尚未落库）→ 视为重复，留痕后丢弃
                if key not in _skipped_once:
                    _skipped_once.append(key)
                    _record_pr_review_skip(repo_key, event_type, pr_number, key, {
                        "seq": 0, "status": "in_flight",
                        "created_at": claim.get("hit_created_at") or ""})
                continue
            allowed.append(m)
            # 键登记（幂等）：随派发事件 payload 落库，成为后续判重账本；claim_token
            # 一并落库，终态重试据此做条件窃取（不读当前守卫行）
            keys = payload.setdefault(PR_REVIEW_DEDUPE_KEY_FIELD, {})
            if isinstance(keys, dict):
                keys[qa_skill] = key
            payload[PR_REVIEW_CLAIM_TOKEN_FIELD] = claim_token
        return allowed
    except Exception as _e:
        # 闸门自身故障 fail-open：去重是优化项，不得阻断正常派发
        log.warning(f"Pipeline: PR review dedupe gate failed (allow-through): {_e}")
        return matches


# Issue #7255：PR 审查任务在 claim 完成、派发之前对 head 锚点做二次校验。派发期的
# 锚点来自事件 payload（可能已排队数分钟，期间 head 前移）；投递前重取实时 head，
# 锚点过期时用 (repo, pr, live_head, target_branch, skill) 复用 #4385 的去重账本作
# 第二道闸：已有其它事件在审该 live head → 本任务标 superseded 终止；否则把锚点
# 刷新到 live head 并登记新键，避免同一 PR 以旧 head 出报告后又被重派重复审查。
PR_REVIEW_ANCHOR_SUPERSEDED = "head_anchor_superseded"
PR_REVIEW_ANCHOR_SUPERSEDED_REASON = "pr_review_head_anchor_superseded"
# 刷新后的锚点标记：派发时交付 head 以此为权威来源（provider 详情可能滞后于分支 tip，
# Issue #5204/#7255）。仅在 revalidate 按实时 tip 刷新成功时写入，区别于事件原始锚点
# （`_pr_sub_head_sha` 可能来自滞后 payload）。
PR_REVIEW_ANCHOR_SHA_FIELD = "_pr_review_anchor_sha"


def revalidate_pr_review_anchor(repo_key: str, evt: dict,
                                qa_skill: str = "", live_sha: str = "",
                                seq: int = 0) -> dict:
    """claim 完成、真正的派发之前二次取号并校验 PR 审查 head 锚点（Issue #7255）。

    返回 ``{"status": ...}``：
    - ``skipped``：payload 非字典 / 无法定位 PR 号或技能（原样放行）；
    - ``anchor_unresolved``：缺锚点或实时 head 取不到（fail-open 放行）；
    - ``aligned``：锚点与实时 head 一致；``refreshed``：锚点前移，已刷新并登记新键；
    - ``superseded``：已有其它活跃/完成事件在审该实时 head，调用方应终止本任务。

    任何异常都 fail-open（``status=error``），去重/校验不得阻断正常派发。
    """
    try:
        anchor = resolve_pr_head_sha(evt)
        if not anchor:
            return {"status": "anchor_unresolved", "reason": "no_anchor_sha"}
        payload = evt.get("payload")
        if not isinstance(payload, dict):
            return {"status": "skipped"}
        pr_obj = payload.get("pull_request", {}) or payload.get("merge_request", {}) or {}
        obj_attrs = payload.get("object_attributes", {}) or {}
        pr_number = (pr_obj.get("number", pr_obj.get("iid", ""))
                     or obj_attrs.get("iid", ""))
        skill = str(qa_skill or "").strip()
        if not pr_number or not skill:
            return {"status": "skipped"}
        live = str(live_sha or "").strip()
        if not live:
            try:
                from src.api.git_repo_api import resolve_live_pr_head_tip
                live = str((resolve_live_pr_head_tip(repo_key, pr_number) or {}).get("sha")
                           or "").strip()
            except Exception as _le:  # noqa: BLE001 - 取号失败 fail-open
                log.warning(f"Pipeline: PR review live head resolve failed "
                            f"repo={repo_key} pr=#{pr_number}: {_le}")
                live = ""
        if not live:
            return {"status": "anchor_unresolved", "reason": "live_head_unresolved"}
        from src.kernel.sha_snapshot import same_commit
        if same_commit(anchor, live):
            return {"status": "aligned"}
        target_branch = resolve_pr_target_branch(evt)
        key = _pr_review_dedupe_key(repo_key, pr_number, live, skill, target_branch)
        window = _pr_review_dedupe_window_seconds()
        try:
            rows = _query_pr_review_dedupe_rows(repo_key, key, window) if window > 0 else []
        except Exception as _query_e:  # noqa: BLE001 - DB 故障 fail-open
            log.warning(f"Pipeline: PR review dedupe query failed "
                        f"repo={repo_key} seq={seq}: {_query_e}")
            return {"status": "error", "reason": "dedupe_query_failed",
                    "failure_info": str(_query_e)[:200]}
        hit = next((r for r in rows
                    if r["status"] in _PR_REVIEW_DEDUPE_HIT_STATUS
                    and int(r["seq"] or 0) != int(seq or 0)), None)
        if hit:
            return {"status": "superseded", "key": key, "hit": hit,
                    "from": anchor, "to": live, "pr_number": pr_number, "skill": skill}
        # 锚点前移：复用 #4385 守卫原子抢占 live head 键。两个并发 claim 只有一个能
        # 刷新派发；另一个观察到守卫已被占用，按 superseded 终止，杜绝同 live head 双派发。
        claim_token = str(evt.get(PR_REVIEW_CLAIM_TOKEN_FIELD) or "").strip()
        if not claim_token and isinstance(payload, dict):
            claim_token = str(payload.get(PR_REVIEW_CLAIM_TOKEN_FIELD) or "").strip()
        if not claim_token:
            claim_token = uuid.uuid4().hex
        # token 随事件 payload 落库：终态重试据此做条件窃取（#4385），不能只放 evt。
        evt[PR_REVIEW_CLAIM_TOKEN_FIELD] = claim_token
        if isinstance(payload, dict):
            payload[PR_REVIEW_CLAIM_TOKEN_FIELD] = claim_token
        from src.api.event_store import claim_pr_review_dedupe_guard
        expected_token = (rows[0].get("claim_token") or "") if rows else ""
        try:
            claim = claim_pr_review_dedupe_guard(
                repo_key, key, window, claim_token,
                expected_claim_token=expected_token)
        except Exception as _claim_e:  # noqa: BLE001 - DB 故障 fail-open
            log.warning(f"Pipeline: PR review dedupe claim failed "
                        f"repo={repo_key} seq={seq}: {_claim_e}")
            return {"status": "error", "reason": "dedupe_claim_failed",
                    "failure_info": str(_claim_e)[:200]}
        if not claim.get("claimed"):
            return {"status": "superseded", "key": key,
                    "hit": {"seq": 0, "status": "in_flight",
                            "created_at": claim.get("hit_created_at") or ""},
                    "from": anchor, "to": live, "pr_number": pr_number, "skill": skill}
        # 抢到 guard → 刷新事件锚点（下游 env 按新 head 检出）并登记 live head 新键，
        # 让其它订阅事件按同一 live head 命中而不再重复派发。刷新后的锚点另记权威字段，
        # 交付 sha 解析（provider 详情可能滞后）据此优先取 new head。
        evt["_pr_sub_head_sha"] = live
        evt[PR_REVIEW_ANCHOR_SHA_FIELD] = live
        if isinstance(payload, dict):
            keys = payload.setdefault(PR_REVIEW_DEDUPE_KEY_FIELD, {})
            if isinstance(keys, dict):
                keys[skill] = key
        if seq and window > 0:
            try:
                from src.api.event_store import register_pr_review_dedupe_keys
                _ok = register_pr_review_dedupe_keys(
                    repo_key,
                    {PR_REVIEW_DEDUPE_KEY_FIELD: {skill: key},
                     PR_REVIEW_CLAIM_TOKEN_FIELD: claim_token},
                    int(seq))
                if not _ok:
                    log.warning(f"Pipeline: PR review anchor key register failed "
                                f"repo={repo_key} seq={seq}")
            except Exception as _re:
                log.warning(f"Pipeline: PR review anchor key register failed "
                            f"repo={repo_key} seq={seq}: {_re}")
        log.info(f"Pipeline: PR review anchor refreshed repo={repo_key} "
                 f"pr=#{pr_number} seq={seq} from={(anchor or '-')[:12]} "
                 f"to={live[:12]} skill={skill}")
        return {"status": "refreshed", "key": key, "from": anchor, "to": live,
                "pr_number": pr_number, "skill": skill}
    except Exception as _e:
        log.warning(f"Pipeline: PR review anchor revalidate failed (allow-through): {_e}")
        return {"status": "error", "reason": str(_e)[:200],
                "failure_info": str(_e)[:200]}


def _revalidate_queued_pr_review_anchor(repo_key: str, qseq: int, agent_type: str,
                                        evt: dict, qinfo: dict) -> dict:
    """claim 之后、派发之前的 PR 审查锚点二次门：命中过期锚点返回非空结果，供 drain 终止/刷新。"""
    if str(agent_type or "").strip() != "qa":
        return {}
    if not isinstance(evt, dict):
        return {}
    dispatch_info = qinfo.get("dispatch") or {}
    if not isinstance(dispatch_info, dict):
        return {}
    skill = str(dispatch_info.get("skill_name") or "").strip()
    if not skill:
        return {}
    return revalidate_pr_review_anchor(repo_key, evt, qa_skill=skill, seq=qseq)


def is_plugin_mode() -> bool:
    """Check if pipeline is in plugin mode.

    plugin mode: uses pipelines.json + tag-based enqueue/claim
    legacy mode: uses agent-skill-mapping.json + runtime_id binding

    Priority: meta table `pipeline_mode` > env var GRAPE_PIPELINE_MODE > default (plugin)
    """
    try:
        from src.domains.mgmt.public import get_meta_value  # 跨域走 owner public
        _mode = (get_meta_value("pipeline_mode") or "").strip().lower()
        if _mode:
            return _mode == "plugin"
    except Exception as e:  # noqa: BLE001 - meta 读取失败回退 env 判定
        log.debug(f"pipeline: pipeline_mode meta read failed, fallback to env: {e}")
    return os.environ.get("GRAPE_PIPELINE_MODE", "plugin").lower() == "plugin"


def resolve_skill_from_pipeline(repo_key: str, agent_type: str, scene_id: str = "", user_id: int = 0) -> str:
    """Look up skill name from DB (plugin mode).

    scene_id 非空时优先使用（Issue 级场景），否则回退到仓库默认场景（managed_repos.dev_scene）。
    issue-39 方案 B：无「default」场景——仓库无场景时 scene_id 为空，返回空技能。
    user_id > 0 时可查用户级场景。
    Returns skill name or empty string.
    """
    try:
        from src.api.pipeline_config import get_node_by_tag
        if not scene_id:
            return ""
        node = get_node_by_tag(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
        if node:
            return node.get("skill", "")
    except Exception as e:
        log.warning(f"resolve_skill_from_pipeline failed: {e}")
    return ""


def resolve_soul_name_from_pipeline(repo_key: str, agent_type: str, scene_id: str = "",
                                    user_id: int = 0) -> str:
    """Issue #5999：读取场景节点 Soul 展示名（缺省回落节点 tag/agent_type）。"""
    try:
        from src.api.pipeline_config import get_node_by_tag
        if not scene_id:
            return ""
        node = get_node_by_tag(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
        if isinstance(node, dict):
            raw = node.get("soul_name")
            name = str(raw).strip() if isinstance(raw, str) else ""
            return name or str(node.get("tag") or node.get("id") or "").strip()
    except Exception as e:
        log.warning(f"resolve_soul_name_from_pipeline failed: {e}")
    return ""


def resolve_soul_from_pipeline_pair(repo_key: str, agent_type: str, scene_id: str = "",
                                    user_id: int = 0) -> tuple:
    """Issue #5999：一次节点读取同时返回 Soul 正文与展示名，避免成对查询重复 DB 往返。

    返回 ``(soul, soul_name)``；scene 为空 / 节点无 Soul → ``("", "")``。
    与 ``resolve_soul_name_from_pipeline`` 同口径：soul 为 trim 后正文，name 缺省回落 tag/id。
    """
    try:
        from src.api.pipeline_config import get_node_by_tag
        if not scene_id:
            return "", ""
        node = get_node_by_tag(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
        if not isinstance(node, dict):
            return "", ""
        raw = node.get("soul")
        soul = str(raw).strip() if isinstance(raw, str) else ""
        if not soul:
            return "", ""
        raw_name = node.get("soul_name")
        name = str(raw_name).strip() if isinstance(raw_name, str) else ""
        return soul, name or str(node.get("tag") or node.get("id") or "").strip()
    except Exception as e:
        log.warning(f"resolve_soul_from_pipeline_pair failed: {e}")
        return "", ""


def soul_pseudo_key(soul: str) -> str:
    """Issue #5999：Soul 去重稳定伪键 `soul:<sha1(正文) 前 8 位>`。

    不同 Soul 不同键（不得误合并），同一 Soul 重复订阅仍可去重。
    """
    body = str(soul or "").strip()
    if not body:
        return ""
    return "soul:" + hashlib.sha1(body.encode("utf-8")).hexdigest()[:8]


def _node_soul_key(node) -> str:
    """节点 Soul 伪键（非 soul 节点返回空串）。"""
    if not isinstance(node, dict):
        return ""
    raw = node.get("soul")
    return soul_pseudo_key(raw if isinstance(raw, str) else "")



def resolve_scene_node_skill_id(repo_key: str, agent_type: str,
                                scene_id: str = "", user_id: int = 0) -> int:
    """读场景节点的 skill_id（Issue #979 权威派发标识）。

    节点仅存 skill_name（老场景）或节点缺失 → 返回 0（调用方按名字降级）。
    """
    try:
        from src.api.pipeline_config import get_node_by_tag
        if not scene_id:
            return 0
        node = get_node_by_tag(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
        if node:
            return int(node.get("skill_id") or 0)
    except Exception as e:
        log.warning(f"resolve_scene_node_skill_id failed: {e}")
    return 0


_TASK_INSERT_NULLABLE_DEFAULTS = {
    # 口径随各补列迁移的 DDL（attachments_json_column.py: TEXT DEFAULT '[]'）；
    # 仅登记表侧可空且有空默认的列，未登记列缺值仍抛错。
    "attachments": "[]",
}


def _task_insert_row(_cols, **kw):
    """按 agent_tasks 列清单顺序组装 INSERT 值。

    以列清单为唯一来源，缺列先取 _TASK_INSERT_NULLABLE_DEFAULTS 登记的默认值，
    仍缺即抛错——防止列/值数目漂移
    （历史事故：_TASK_COLUMNS_LIST 扩到 39 列后，两处字面量仍 37/36 值导致 INSERT 失败，
    事件卡 running 被 sweeper 置 failed，见 docs/new-version3/agent-tasks-direct-create-binding-fix-design.md）。
    """
    missing = [c for c in _cols
               if c not in kw and c not in _TASK_INSERT_NULLABLE_DEFAULTS]
    if missing:
        raise ValueError(f"agent_tasks INSERT 缺少列值: {missing}")
    return tuple(kw[c] if c in kw else _TASK_INSERT_NULLABLE_DEFAULTS[c]
                 for c in _cols)


def _dispatch_ident(evt, repo_key: str) -> "tuple[str, str, str]":
    """Issue #21 第 2 步：派发时解析 `(user_id, source, account_name)`。

    账号解析沿用 `resolve_actor_account`（a2a_event：payload.account→actor→Issue creator；
    其它：actor→payload.account→Issue creator）；是否**真正写库**由
    `dispatch_identity` 背后的开关决定（默认 on 生效；shadow 只记日志返回空 id）。
    纯函数式、异常不外抛：认人失败不得阻断派发。
    """
    if not isinstance(evt, dict):
        return "", "", ""
    try:
        from src.domains.runtime.pipeline.dispatch_identity import identity_for_actor

        _payload = evt.get("payload") if isinstance(evt.get("payload"), dict) else {}
        _issue_number = str(
            evt.get("issue_id") or _payload.get("issue_number")
            or evt.get("issue_number") or "").strip()
        # 组织成员身份优先：Issue 创建人的 Grape user_id 随任务带入执行，
        # 否则组织流水线 Agent 的 session token 会退化成 user_id=0（非组织成员）。
        _owner_uid = _get_issue_owner_id(repo_key, _issue_number)
        account = resolve_actor_account(evt, repo_key) or ""
        uid, source = identity_for_actor(
            account, str(evt.get("actor") or ""), task_user_id=_owner_uid)
        return uid, source, account
    except Exception as e:  # noqa: BLE001 - 认人失败不得阻断派发
        log.debug(f"dispatch identity skipped: {e}")
        return "", "", ""


def _takeover_issue_id(issue_id) -> str:
    """归一化 Issue 号用于接管判定（#N；伪 Issue / #0 / 空串返回空）。"""
    value = str(issue_id or "").strip()
    if not value:
        return ""
    if not value.startswith("#"):
        value = f"#{value}"
    if value in ("#0",) or value.startswith("#pr_"):
        return ""
    return value


def _skip_dispatch_for_takeover(repo_key, seq, issue_id, agent_type) -> dict | None:
    """Issue #3201：active 接管期间统一拦截自动派发。

    命中后把事件置 ``skipped_takeover``（不建 task、不推进节点、不缓存重放），
    并释放事件活跃守卫，避免被拦事件把 Issue 永久卡在 dedup 状态。
    返回命中的接管会话；未命中返回 None。
    """
    issue_id = _takeover_issue_id(issue_id)
    if not repo_key or not issue_id:
        return None
    try:
        from src.domains.runtime.engine.takeover import active_takeover_for
        sess = active_takeover_for(repo_key, issue_id)
    except Exception as e:
        log.warning(f"Pipeline: takeover guard check failed, allow dispatch: {e}")
        return None
    if not sess:
        return None
    if seq:
        try:
            from src.api.event_store import update_event_status, _release_guard_by_seq
            update_event_status(
                int(seq), "skipped_takeover",
                result=(f"接管期间忽略自动派发（takeover={sess.get('id') or ''}，"
                        f"user={sess.get('username') or ''}）"),
            )
            _release_guard_by_seq(int(seq))
        except Exception as e:
            log.warning(f"Pipeline: mark seq={seq} skipped_takeover failed: {e}")
        # Issue #4088：接管跳过的评论事件从未真正派发，需同步释放派发守卫，
        # 否则残留守卫会让该评论在窗口内经重投/重派被判重复派发而丢失。
        # 独立 try：即使上面的状态写入失败也要尽力释放，避免残留守卫吞掉重投。
        try:
            from src.api.event_store import release_comment_dispatch_guard_by_seq
            release_comment_dispatch_guard_by_seq(int(seq))
        except Exception as e:
            log.warning(f"Pipeline: release comment dispatch guard seq={seq} failed: {e}")
    log.info(f"Pipeline: takeover={sess.get('id')} active for {repo_key}{issue_id}, "
             f"skip dispatch seq={seq} agent={agent_type}")
    return sess


def _normalize_task_event_seq_for_write(repo_key, seq, evt, runtime_id,
                                        pool_engine_ids="") -> tuple:
    """Issue #6617：建任务写入口统一 event_seq 域校验（与 ``enqueue_task`` 同口径）。

    目标判定复用 ``_enqueue_target_is_sandbox``（``runtime_id`` 与池集合
    ``pool_engine_ids`` 任一表达沙箱目标即命中）；仅目标运行时为平台托管沙箱且事件
    非 autopilot 时校验，其余入口沿用既有 seq 语义。返回 ``(存储值, 原值, 拒绝原因)``，
    探测/校验异常不阻断建任务。
    """
    if seq in (None, ""):
        return seq, None, ""
    _event_type = str((evt or {}).get("type", "") or (evt or {}).get("event_type", "") or "")
    if _event_type == "autopilot_event":
        return seq, None, ""
    try:
        from src.domains.runtime.engine.service import _enqueue_target_is_sandbox
        if not _enqueue_target_is_sandbox(runtime_id, pool_engine_ids):
            return seq, None, ""
        from src.domains.runtime.event_store import normalize_task_event_seq
        stored, original, reason = normalize_task_event_seq(repo_key, seq)
        if reason:
            log.warning(f"task write: non-live event_seq rejected task_seq={original} "
                        f"repo={repo_key or '-'} reason={reason}")
        return stored, original, reason
    except Exception as e:  # noqa: BLE001 - 校验异常不阻断建任务
        log.warning(f"task write: event_seq domain check failed repo={repo_key}: {e}")
        return seq, None, ""

def _select_online_engine_for_org(rows, repo_org_id, is_personal_org):
    """Issue #6073 F3：从按引擎优先级排好序的在线行里按 org 隔离选第一条。

    org_id 列 D105 后为 TEXT（未归属哨兵族 ''/'0'/None/整数 0，非个人组织存
    uuid 字符串）。SQL 侧 `org_id=0` 字面量在 SQLite 是 TEXT 比较（'' ≠ 0）、
    MySQL 却把 '' 转 0——经 runtime_register 落库 '' 的引擎在 SQLite 侧恒选不中，
    自动选机退化为「无可用引擎」失败任务。这里统一走 settings._org_key 口径：
    - 非个人组织：严格匹配本组织（不含未归属全局引擎）；
    - 个人组织/无组织：允许未归属哨兵族与本组织引擎（兼容全局）。
    rows 元素为 (id, name, org_id) 三元组，保持传入顺序即优先级。
    """
    from src.kernel.org_scope import normalize_org_id as _org_key  # kernel 叶子单源（替代 mgmt 路由层薄包装，QA A8）
    self_key = _org_key(repo_org_id)
    strict = bool(repo_org_id) and not is_personal_org
    for row in rows or []:
        row_key = _org_key(row[2] if len(row) > 2 else None)
        if strict:
            if row_key == self_key:
                return row
        elif row_key in ("", self_key):
            return row
    return None


def _create_direct_task(repo_key, seq, agent_type, backend, skill_name,
                        skill_path, engine_id, evt, issue_id="", skill_id=0,
                        skip_event_config=False, pool_engine_source="",
                        pool_engine_ids=""):
    """direct 执行前创建 agent_tasks + 设 started_at，防 sweeper 误杀。

    skip_event_config=True 时跳过 update_event_config（autopilot 场景：不写 events 表）。
    Issue #3790：direct 分支同样落 `pool_engine_source`（scene_missing 行可筛），
    未传保持历史空串语义。
    Issue #6617：`pool_engine_ids` 与入队透传同口径，供 event_seq 域校验判定沙箱目标
    （direct 只要池集合表达沙箱即命中，即使 engine_id 为占位 0）。
    """
    from src.domains.runtime.engine.service import _TASK_COLUMNS_LIST
    from src.api.session_store import get_or_create_agent_session
    from src.domains.runtime.engine.instances import runtime_instance_name
    from datetime import datetime, timezone

    if not issue_id:
        issue_id = evt.get("issue_id", "") or evt.get("payload", {}).get("issue_number", "") or ""

    _event_seq, _seq_original, _seq_mismatch = _normalize_task_event_seq_for_write(
        repo_key, seq, evt, engine_id, pool_engine_ids)

    # Issue #3201：建 task 的唯一出口统一守门（webhook / A2A / 重派 / autopilot）。
    if _skip_dispatch_for_takeover(repo_key, seq, issue_id, agent_type):
        return ""

    inst_name = runtime_instance_name(engine_id) or backend or ""
    now = datetime.now(timezone.utc).isoformat()

    # Issue #21 第 2 步：派发身份按 id 认人（默认 on 写派发人 id；shadow/off 保持 0）
    _dispatch_uid, _dispatch_src, _dispatch_acct = _dispatch_ident(evt, repo_key)

    # 先设 started_at/runtime/skill，让 sweeper 的 no_start 检查跳过
    # autopilot 不写 events 表，跳过这步
    if not skip_event_config:
        from src.api.event_store import update_event_config
        update_event_config(seq, inst_name, skill_name, now)

    # 查 agent_session_id
    session = get_or_create_agent_session(repo_key, agent_type, backend or "")
    agent_session_id = session.get("id", "")
    if not agent_session_id:
        log.error(f"create_direct_task: no agent_session_id for {repo_key}/{agent_type}")
        _observe_create_task_failure(
            "insert_failed", repo_key, seq, "no agent_session_id")
        if seq and not skip_event_config:
            _fail_event(seq, "任务行创建失败：无 agent_session_id", diag={
                "code": CREATE_TASK_FAILED_CODE, "phase": "dispatch",
                "module": "event_pipeline._create_direct_task",
                "first_frame": "_create_direct_task:no_session"})
        return ""

    # 更新 session 的 runtime_id 为实际执行引擎（pick_engine 结果可能与创建时不同）
    if engine_id:
        try:
            with db_lock:
                c2 = _rt_db.cursor()
                c2.execute("UPDATE devops_agent_session SET runtime_id=? WHERE id=?", (engine_id, agent_session_id))
                _rt_db.commit()
        except Exception:
            pass

    from src.domains.runtime.engine.run_identity import new_unique_task_id
    task_id = new_unique_task_id()
    from src.kernel.repo_key import from_repo_key

    # 获取 bot token（按 provider 分流：GitHub 仓库用 get_github_token）

    dispatch_lease_key = ""
    dispatch_lease = False
    if repo_key:
        # Issue #3963（复审 Required）：direct 派发与 enqueue_task 共用同一把
        # repo-dispatch 租约的获取入口 acquire_repo_dispatch_lease（预算 = TTL+5s，
        # 不再默认 0.95s 撞锁即判死）；预算耗尽抛 RepoDispatchBusyError（瞬态分类），
        # 由调用方走 #3963 瞬态通道：autopilot 记 skipped + error_code，
        # SRE 重试按 busy 指纹收口 failed 留待下一轮 claim 复试。
        from src.domains.runtime.engine.service import acquire_repo_dispatch_lease
        dispatch_lease_key, _ = acquire_repo_dispatch_lease(repo_key)
        dispatch_lease = True

    # Issue #646：任务落库前的引擎引用快照（uid + 展示名；未迁移旧库/引擎已删不阻断）
    try:
        from src.domains.mgmt.public import engine_ref_snapshot
        _snap = engine_ref_snapshot(engine_id, "")
    except Exception:
        _snap = (None, "", "")
    # Issue #3770 审查 R2：写入侧收口——direct 快照行不再落明文 "{}"（命中验收口径
    # 「非空且非 enc:v1:」）；空对象也落 enc:v1 信封，加密失败降级空串 + 计数
    # write_refused，绝不回落明文。
    #
    # Issue #3905：快照内容不再为空——direct 快照是重派 / 接管 / 超时收口等读侧的唯一
    # env 来源（worker 侧 decrypt_env_extra(task.env_extra) 直接吃这份快照），写空对象
    # 等于让整条 issue 任务链在消费端「degraded env」（ACCOUNT / GRAPE_ISSUE_ID /
    # GRAPE_WORK_BRANCH 全缺）。改为与 build_task_env 同源组装，再补事件级扩展与
    # Issue/PR 编号（含内部卡片 id），杜绝第二套实现漂移。
    # Issue #6190 / #6851：事件类型解析（type/event_type → events 行按 seq → chat 内在
    # 来源），同时用于 env 快照与任务行，避免 DEVOPS_EVENT_TYPE 随复派发丢失。
    _direct_event_type = resolve_dispatch_event_type(evt, seq, agent_type)
    _snapshot_env = {}
    try:
        from src.domains.runtime.engine.repogit import workspace_strict_from_payload as _ws_from_evt
        _snapshot_env = build_task_env(
            repo_key, agent_type, issue_id, runtime_id=engine_id or 0,
            account=_dispatch_acct, suppress_account_alerts=True,
            workspace_strict=_ws_from_evt(evt) or "",
            event_type=_direct_event_type,
        )
        _ext_env = evt.get("_env_extra") or {}
        if isinstance(_ext_env, dict):
            _snapshot_env.update(_ext_env)
        if repo_key:
            _snapshot_env.setdefault("REPO_KEY", repo_key)
        _inject_issue_pr_env(_snapshot_env, evt, repo_key, agent_type)
# Issue #5999：direct 快照同样带 soul-only 标记（接管/重派按快照恢复 env 时，
        # worker 物化侧据此跳过技能物化与 agent_type 回退）。
        if str(evt.get("_soul") or "").strip() and not str(skill_name or "").strip():
            _snapshot_env["GRAPE_SOUL_NODE"] = "1"
            _snapshot_env["GRAPE_SOUL_HASH"] = soul_pseudo_key(evt.get("_soul") or "")
        # Issue #6299：快照带任务 id，worker/executor 契约告警可按 task_id 回溯。
        _snapshot_env["GRAPE_TASK_ID"] = task_id
    except Exception as _env_e:  # noqa: BLE001 - 装配失败仍进入注入闸门，漏基址且非 degraded 才阻断
        log.warning(f"create_direct_task: env snapshot assemble failed task={task_id}: {_env_e}")
        _snapshot_env = {}
    try:
        from src.domains.runtime.engine.service import _encrypt_env_extra_for_write
        _env_sealed = _encrypt_env_extra_for_write(_snapshot_env)
    except Exception as _enc_e:
        _env_sealed = ""
        try:
            from src.domains.runtime.engine.env_extra_security import (
                record_env_extra_write_refused)
            record_env_extra_write_refused()
        except Exception as _cnt_e:
            log.debug(f"create_direct_task: 计数 write_refused 失败 task={task_id}: {_cnt_e}")
        log.error(f"create_direct_task: env_extra 加密失败，回退空串 task={task_id}: {_enc_e}")
    try:
        # Issue #6810：direct 派发不走 enqueue_task，此处补同一注入闸门——装配失败 /
        # 补注入后仍无基址且无 degraded 时不落 task，避免派发后 server_url_missing 空转。
        # autopilot（skip_event_config）不写 events 表，只阻断、不替它收口事件。
        if block_task_env_inject_failure(
                seq, repo_key, _snapshot_env, where="direct",
                fail_event=not skip_event_config):
            return ""
        # Issue #5030：直派落库写入真实 event_type（原先硬编码空串 → task.event_type 恒空
        # → worker 注入 DEVOPS_EVENT_TYPE="" → #2395 契约校验判「缺失」24h 86 条 WARNING）。
        row = _task_insert_row(_TASK_COLUMNS_LIST,
            id=task_id, agent_session_id=agent_session_id, runtime_id=engine_id,
            event_seq=_event_seq, issue_id=issue_id, repo_key=repo_key or "",
            sandbox_local_seq=_seq_original, seq_domain_mismatch=_seq_mismatch,
            event_seq_unmapped=0,
            agent_type=agent_type or "", skill=skill_name or "", skill_id=skill_id or 0,
            skill_allow_user=0,
            prompt="", cwd="", runtime_session_id="", event_type=_direct_event_type,
            user_id=(_dispatch_uid or 0),  # Issue #21 第 2 步：on 模式写派发人 id，其它模式仍 0
            account=(_dispatch_acct if _dispatch_uid else ""),
            repo_gitcode_token="",  # D101: 行值退役恒空，claim 现取,
            env_extra=_env_sealed, skill_files="{}", server_url="", sandbox_server_url="", issue_session_id="",
            project_info_files="{}", project_info_meta="{}", knowledge_files="{}",
            project_info_file_urls="{}", knowledge_file_urls="{}", attachments="[]", attempts=0,
            pool_agent_type="", affinity_runtime_id=0, pool_tag="", pool_engine_ids="",
            # Issue #646：uid 引用 + 引擎展示名快照（引擎删除后历史可读；失败不阻断任务创建）
            pool_engine_uids=_snap[2], engine_uid=_snap[0], engine_name_snapshot=_snap[1],
            # Issue #1208：direct/failed 快照行无 selector 语义（列覆盖契约，值为空）
            pool_selector="",
            # Issue #3790：来源随 direct 任务行落库（scene_missing 可筛；未传保持空串）
            pool_engine_source=pool_engine_source or "", engine_priorities="",
            # Issue #5978：快照行无池集合（pool_engine_ids 恒空）→ 非显式
            pool_explicit=0,
            status="queued", stream_ended=0, self_reported=0,
            exit_code=None, result_text="", errors="", stderr="",
            usage_json="{}", started_at=now, completed_at=None, created_at=now,
            pending_since=None,
            user_gitcode_token="",
            trace_context="")
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                f"INSERT INTO agent_tasks ({','.join(_TASK_COLUMNS_LIST)}) VALUES "
                f"({','.join(['?'] * len(_TASK_COLUMNS_LIST))})", row)
            _rt_db.commit()
        log.info(f"Direct task created: {task_id} seq={seq} engine={engine_id}({inst_name}) "
                 f"skill={skill_name} event_type={_direct_event_type or '-'}")
        if seq and not skip_event_config:
            try:
                from src.api.event_store import record_dispatch_receipt
                from src.domains.runtime.pipeline.dispatch_closure import (
                    RECEIPT_DISPATCHED)
                record_dispatch_receipt(seq, RECEIPT_DISPATCHED)
            except Exception as _re:  # noqa: BLE001 - 回执失败不阻断派发
                log.warning(f"create_direct_task: dispatch receipt failed seq={seq}: {_re}")
    except Exception as e:
        # 排障关键：这里是"任务行没落库"的唯一出口，必须 ERROR 级别带栈（2026-10-19 事故：
        # 缺 pool_engine_source 列值 → ValueError 被 warning 吞掉 → 排障断链）
        _sum = _exc_summary(e)
        log.error(f"create_direct_task failed for seq={seq} type={_sum['error_type']} "
                  f"module={_sum['module']} frame={_sum['first_frame']} "
                  f"（任务行未落库，已走 fail-closed 收口）: {_sum['message']}",
                  exc_info=True)
        # Issue #6048：此出口原为 fail-open（只 log 后 return ""，事件卡 running 等 sweeper
        # 判死）。并入统一收口：指标 + 事件结构化终态，杜绝第二个静默失败通道。
        _observe_create_task_failure("insert_failed", repo_key, seq, e)
        if seq and not skip_event_config:
            _fail_event(seq, f"任务行创建失败 {_sum['message'][:150]}", diag={
                "code": CREATE_TASK_FAILED_CODE, "phase": "dispatch",
                "module": _sum["module"], "first_frame": _sum["first_frame"]})
        return ""
    finally:
        if dispatch_lease:
            from src.kernel.lock import release_lock
            release_lock(dispatch_lease_key)
    # 方案 E：direct 任务创建即开跑 → 事件置 running（@skip_event_config 的 autopilot 不写 events 表，跳过）
    if seq and not skip_event_config:
        try:
            from src.api.event_store import update_event_status
            update_event_status(seq, "running")
        except Exception as _ee:
            log.warning(f"create_direct_task: set event {seq} running failed: {_ee}")
    try:
        _create_task_metrics.observe_success(repo_key)
    except Exception:
        pass
    return task_id


def _canonical_repo_identity(repo_key, repository, where=""):
    """Issue #3397：按仓登记回填 repo_key / full_name 的权威大小写。

    `_create_failed_task` / `_enqueue_pipeline_task` 共用（原先两处逐行重复）；
    回填失败保留原值并告警（where 标注调用方）。返回 (repo_key, repository)。
    """
    from src.kernel.repo_key import (
        canonicalize_repo_full_name as _canon_fn,
        canonicalize_repo_key as _canon_rk,
        parse_repo_key as _parse_rk,
    )
    try:
        repository = _canon_fn(repository, _parse_rk(repo_key)[0] or "gitcode") or repository
        repo_key = _canon_rk(repo_key) or repo_key
    except Exception as e:
        log.warning(f"canonicalize repo identity{where} failed (repo_key={repo_key!r}): {e}")
    return repo_key, repository


def _repo_identity_env(repo_key, repository, where=""):
    """Issue #3397：注入 env 的仓库恒等三元组（单一组装段，可直接单测）。

    `_create_failed_task` / `_enqueue_pipeline_task` 共用：按仓登记回填权威大小写后
    派生 `REPO_FULL_NAME == REPO_OWNER/REPO_NAME`。返回
    `(canonical_repo_key, {"REPO_FULL_NAME", "REPO_OWNER", "REPO_NAME"})`。
    """
    from src.kernel.repo_key import derive_repo_identity as _derive_ident
    from src.kernel.repo_key import sanitize_injected_repo_full_name as _sanitize_ident
    # Issue #7350：注入侧形态校验——账号名/纯属主名不得作为 REPO_FULL_NAME 进 env，
    # 非法取值登记指标后按 repo_key 派生，下游不再被动回退。
    repository = _sanitize_ident(repository, repo_key, source="event_pipeline")
    _env_repo_key, _env_repository = _canonical_repo_identity(
        repo_key, repository, where=where)
    _full_name, _owner, _repo_name = _derive_ident(_env_repository, _env_repo_key)
    return _env_repo_key, {
        "REPO_FULL_NAME": _full_name,
        "REPO_OWNER": _owner,
        "REPO_NAME": _repo_name,
    }


def _build_failed_snapshot_errors(repo_key, scene_id, agent_type,
                                  failure_detail=None):
    """失败快照 errors 列：结构化候选判定（Issue #6475）。

    派发失败时把每个候选 runtime 与其排除原因一并落库，避免只写一句笼统
    「无可用引擎」——误判在线引擎不可用时可直接从 errors 看到候选与门槛差距。
    明细构造异常时回退历史单行文案，保证失败快照仍落库。
    """
    try:
        from src.domains.runtime.engine.dispatch_decision import (
            build_engine_unavailable_errors, scene_dispatch_failure_detail)
        detail = failure_detail
        if detail is None and scene_id:
            detail = scene_dispatch_failure_detail(
                scene_id, agent_type, repo_key=repo_key or "")
        return build_engine_unavailable_errors(detail)
    except Exception as e:  # noqa: BLE001 - 明细构造失败不得丢失败快照
        log.warning(f"create_failed_task: build dispatch detail failed: {e}")
        import json as _json
        return _json.dumps(
            ["无可用引擎（engine_unavailable），请配置仓库/全局/本机引擎"][:500])


def _create_failed_task(repo_key, seq, agent_type, backend, skill_name,
                        skill_path, skill_id, evt, issue_id="", runtime_id=0,
                        pool_engine_source="", scene_id="", failure_detail=None,
                        pool_engine_ids=""):
    """引擎不可用时创建 failed 状态的 task 快照（供重派复用参数）。

    重派逻辑查 agent_tasks WHERE event_seq=?，无记录则报"无关联任务"。
    此函数确保引擎不可用时也有一条 failed task 记录，重派可走"终态→复用快照重建"路径。

    Issue #3790：`pool_engine_source` 由调用方（run_pipeline 门禁来源）透传——本列原先
    硬编码空串，scene_missing 的失败快照行无法按来源筛选（运营只能看到「引擎离线」）。
    Issue #6475：`scene_id` / `failure_detail` 供 errors 列落候选判定明细；缺省时
    维持历史单行文案（存量调用方与契约测试零改动）。
    Issue #6617：`pool_engine_ids` 与入队透传同口径——场景池只由池集合表达沙箱目标
    （runtime_id 可能为 0）时，event_seq 域校验仍须命中。
    """
    from src.domains.runtime.engine.service import _TASK_COLUMNS_LIST
    from src.api.session_store import get_or_create_agent_session
    from datetime import datetime, timezone
    import os

    # 查 agent_session_id（重派需要）
    session = get_or_create_agent_session(repo_key, agent_type, backend or "")
    agent_session_id = session.get("id", "")
    if not agent_session_id:
        log.warning(f"create_failed_task: no agent_session_id for {repo_key}/{agent_type}")
        return

    from src.domains.runtime.engine.run_identity import new_unique_task_id
    task_id = new_unique_task_id()
    if not issue_id:
        issue_id = evt.get("issue_id", "") or evt.get("payload", {}).get("issue_number", "") or ""

    _event_seq, _seq_original, _seq_mismatch = _normalize_task_event_seq_for_write(
        repo_key, seq, evt, runtime_id, pool_engine_ids)

    # 构建 prompt（重派复用）
    prompt = ""
    try:
        from src.kernel.prompt_builder import build_devops_agent_prompt
        # Issue #5999：重派/失败快照同样需要 Soul（快照可能由 soul-only 任务产出）。
        if skill_name and str(skill_name).startswith("soul:"):
            skill_name = ""
        _soul_text = str(evt.get("_soul") or "").strip()
        _soul_name = str(evt.get("_soul_name") or "").strip()
        _soul_scene = (evt.get("_pr_sub_scene_id") or evt.get("scene_id")
                       or evt.get("_scene_id") or "")
        if _soul_scene and not _soul_text:
            _soul_text, _pair_name = resolve_soul_from_pipeline_pair(
                repo_key, agent_type, scene_id=_soul_scene)
            if _soul_text:
                _soul_name = _pair_name
        evt["repo_key"] = repo_key
        evt["issue_id"] = issue_id
        evt["_skill_path"] = skill_path
        evt["_skill_id"] = skill_id
        _skills_arg = ([skill_name] if skill_name
                       else ([] if _soul_text else [agent_type]))
        prompt = build_devops_agent_prompt(
            evt, [], "", _skills_arg,
            skill_path=skill_path, runtime_id=runtime_id, agent_type=agent_type,
            soul=_soul_text, soul_name=_soul_name)
    except Exception as e:
        log.warning(f"create_failed_task: prompt build failed: {e}")

    # cwd（Issue #3375：PR 事件按 PR 维度隔离）
    try:
        cwd = get_agent_workdir(repo_key, agent_type, issue_id, _pr_num_for_evt(evt))
        os.makedirs(cwd, exist_ok=True)
    except Exception:
        cwd = ""

    # env_extra
    # Issue #3905：失败快照是重派/接管的唯一 env 来源，此前只含 REPO_* + ACCOUNT，
    # 缺 ISSUE_NUMBER / PR_NUMBER / GRAPE_ISSUE_ID / GRAPE_WORK_BRANCH，重派后
    # 契约三变量必然回落为空。改为与 build_task_env（重派/对话入队同源）组装，
    # 再按事件补 Issue/PR 编号与内部卡片 id，快照字段只增不减。
    _resolved_account = resolve_actor_account(evt, repo_key)
    # Issue #3905（PR #2170 复审 Optional）：装配异常必须兜底——失败快照是重派/接管的
    # 唯一 env 来源，装配抛异常会让整行失败快照丢失，重派随后命中「无关联任务」。
    # 与 _create_direct_task 同口径：装配失败降级不阻断落库，先退到最小可解析子集
    # （repo 标识 + 已解析账号 + Issue/PR 编号），保住重派侧的契约前置。
    env_extra = {}
    try:
        from src.domains.runtime.engine.repogit import workspace_strict_from_payload as _ws_from_evt
        env_extra = build_task_env(repo_key, agent_type, issue_id,
                                   runtime_id=runtime_id or 0,
                                   account=_resolved_account,
                                   suppress_account_alerts=True,
                                   workspace_strict=_ws_from_evt(evt) or "",
                                   event_type=event_type_from_evt(evt))
        if repo_key:
            env_extra.setdefault("REPO_KEY", repo_key)
        _inject_issue_pr_env(env_extra, evt, repo_key, agent_type)
        _inject_task_python_env(env_extra, agent_type)
        # Issue #4087：事件携带 REPO_FULL_NAME 时来源为 invoked（build_task_env 默认
        # 只有 repo_key → fallback），让任务终态的身份来源可审计。
        _repository = evt.get("repository", "") or ""
        if _repository:
            from src.kernel.repo_key import repo_identity_source as _ident_src
            env_extra["REPO_IDENTITY_SOURCE"] = _ident_src(_repository, repo_key)
    except Exception as _env_e:  # noqa: BLE001 - 装配失败不得丢失败快照
        log.warning(f"create_failed_task: env snapshot assemble failed seq={seq}: {_env_e}")
        env_extra = {}
        try:
            from src.kernel.repo_key import derive_repo_identity
            from src.kernel.repo_key import repo_identity_source as _ident_src
            _full_name, _repo_owner, _repo_name = derive_repo_identity(repo_key, repo_key)
            env_extra = {"REPO_FULL_NAME": _full_name or repo_key,
                         "REPO_OWNER": _repo_owner, "REPO_NAME": _repo_name,
                         "REPO_IDENTITY_SOURCE": _ident_src(evt.get("repository", "") or "",
                                                            repo_key)}
            if repo_key:
                env_extra["REPO_KEY"] = repo_key
            if _resolved_account:
                env_extra["ACCOUNT"] = _resolved_account
            _inject_issue_pr_env(env_extra, evt, repo_key, agent_type)
            _inject_task_python_env(env_extra, agent_type)
        except Exception as _min_e:  # noqa: BLE001 - 降级再失败只丢扩展项
            log.warning(f"create_failed_task: degraded env snapshot failed seq={seq}: {_min_e}")
    # Issue #6299：失败快照同样带任务 id（重派/接管读该行时告警可按 task_id 回溯）。
    env_extra["GRAPE_TASK_ID"] = task_id

    # repo_gitcode_token（按 provider 分流，用户 token 写空由运行时实时获取）

    now = datetime.now(timezone.utc).isoformat()
    _reason = _build_failed_snapshot_errors(
        repo_key, scene_id, agent_type, failure_detail=failure_detail)
    _pool_tag = agent_type or "" if is_plugin_mode() else ""
    # Issue #3770 审查 R2：失败快照行不再明文落库（failed 行不经 get_task 读，读侧自愈
    # 覆盖不到，会长期留在明文口径）——env_extra 改落 enc:v1 信封（重派读该行时经
    # decrypt_env_extra 还原）；加密失败回退空串 + 计数 write_refused，绝不回落明文。
    try:
        from src.domains.runtime.engine.service import _encrypt_env_extra_for_write
        _env_sealed = _encrypt_env_extra_for_write(env_extra)
    except Exception as _enc_e:
        _env_sealed = ""
        try:
            from src.domains.runtime.engine.env_extra_security import (
                record_env_extra_write_refused)
            record_env_extra_write_refused()
        except Exception as _cnt_e:
            log.debug(f"create_failed_task: 计数 write_refused 失败 task={task_id}: {_cnt_e}")
        log.error(f"create_failed_task: env_extra 加密失败，回退空串（快照 env 丢失，"
                  f"重派将重建 env） task={task_id}: {_enc_e}")
    try:
        # Issue #5030：失败快照/重派复用同样不得落空 event_type。取键统一 type/event_type
        # （events 表重建的 evt 只有 event_type 键），两者皆空时按 seq 回查 events。
        _failed_event_type = str(evt.get("type") or evt.get("event_type") or "").strip()
        if not _failed_event_type and seq:
            from src.domains.runtime.event_store import event_type_for_seq
            _failed_event_type = event_type_for_seq(seq)
        row = _task_insert_row(_TASK_COLUMNS_LIST,
            id=task_id, agent_session_id=agent_session_id, runtime_id=runtime_id,
            event_seq=_event_seq, issue_id=issue_id, repo_key=repo_key or "",
            sandbox_local_seq=_seq_original, seq_domain_mismatch=_seq_mismatch,
            event_seq_unmapped=0,
            agent_type=agent_type or "", skill=skill_name or "", skill_id=skill_id or 0,
            skill_allow_user=0,
            prompt=prompt, cwd=cwd, runtime_session_id="",
            event_type=_failed_event_type,
            account=_resolved_account, user_id=0,
            repo_gitcode_token="",  # D101: 行值退役恒空，claim 现取
            env_extra=_env_sealed, skill_files="{}", server_url="", sandbox_server_url="", issue_session_id="",
            project_info_files="{}", project_info_meta="{}", knowledge_files="{}",
            project_info_file_urls="{}", knowledge_file_urls="{}", attachments="[]", attempts=0,
            pool_agent_type=_pool_tag, affinity_runtime_id=0, pool_tag=_pool_tag, pool_engine_ids="",
            # Issue #646：uid 引用快照（引擎不可用时多为 NULL/空，不阻断失败快照落库）
            pool_engine_uids="", engine_uid=None, engine_name_snapshot="",
            # Issue #1208：direct/failed 快照行无 selector 语义（列覆盖契约，值为空）
            pool_selector="",
            # Issue #3790：来源随失败快照落库（scene_missing 可筛；未传保持历史空串语义）
            # Issue #3564：engine_priorities 由失败快照列清单覆盖（引擎优先级与失败无关，值空）
            pool_engine_source=pool_engine_source or "", engine_priorities="",
            # Issue #5978：快照行无池集合（pool_engine_ids 恒空）→ 非显式
            pool_explicit=0,
            status="failed", stream_ended=1, self_reported=0,
            exit_code=1, result_text="", errors=_reason, stderr="",
            usage_json="{}", started_at=now, completed_at=now, created_at=now,
            pending_since=None,
            user_gitcode_token="",
            trace_context="")
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                f"INSERT INTO agent_tasks ({','.join(_TASK_COLUMNS_LIST)}) VALUES "
                f"({','.join(['?'] * len(_TASK_COLUMNS_LIST))})", row)
            _rt_db.commit()
        log.info(f"Failed task snapshot created: {task_id} seq={seq} agent={agent_type} (engine_unavailable)")
    except Exception as e:
        # 排障关键：失败快照写不进去 = 重派无参数可复用 + 失败原因不可见（2026-10-19 事故 seq=6573/6557）
        log.error(f"create_failed_task failed for seq={seq}（失败快照未落库，重派与排障受影响）: {e}",
                  exc_info=True)


def _update_direct_task(seq, status, exit_code=0, result_text="", errors=None):
    """direct 执行完成后更新 agent_tasks 状态（通过 event_seq 反查）。

    Issue #494：失败时 errors（JSON 字符串）合并写入——旧路径不写 errors，
    超时失败任务详情零归因。None = 不动 errors 列（保持既有语义）。
    """
    try:
        from datetime import datetime, timezone
        with db_lock:
            c = _rt_db.cursor()
            if errors is not None:
                # 合并而非覆盖（与 _fail_event 的 COALESCE 口径不同：这里 done
                # errors 是权威增量，读取已有记录去重追加）
                c.execute(
                    "SELECT errors FROM agent_tasks WHERE event_seq=? "
                    "AND status IN ('queued','running','dispatched')",
                    (seq,))
                _row = c.fetchone()
                _merged = []
                if _row and _row[0]:
                    try:
                        _parsed = json.loads(_row[0])
                        _merged = ([e for e in _parsed if (isinstance(e, dict) or str(e).strip())]
                                   if isinstance(_parsed, list) else [_parsed])
                    except (json.JSONDecodeError, TypeError):
                        _merged = [_row[0]]
                try:
                    # Issue #6026：保留结构化 dict 条目（error_code 可聚合），
                    # 仅对字符串条目做空白裁剪/截断。
                    _new = []
                    for e in (json.loads(errors) if errors else []):
                        if isinstance(e, dict):
                            _new.append(e)
                        else:
                            _s = str(e).strip()[:500]
                            if _s:
                                _new.append(_s)
                except (json.JSONDecodeError, TypeError):
                    _new = []
                for _e in _new:
                    if _e not in _merged:
                        _merged.append(_e)
                c.execute(
                    "UPDATE agent_tasks SET status=?, exit_code=?, result_text=?, "
                    "completed_at=?, errors=? "
                    "WHERE event_seq=? AND status IN ('queued','running','dispatched')",
                    (status, exit_code, result_text or "",
                     datetime.now(timezone.utc).isoformat(),
                     json.dumps(_merged) if _merged else errors, seq)
                )
            else:
                c.execute(
                    "UPDATE agent_tasks SET status=?, exit_code=?, result_text=?, completed_at=? "
                    "WHERE event_seq=? AND status IN ('queued','running','dispatched')",
                    (status, exit_code, result_text or "", datetime.now(timezone.utc).isoformat(), seq)
                )
            _rt_db.commit()
    except Exception as e:
        log.warning(f"update_direct_task failed for seq={seq}: {e}")


def cancel_direct_task(seq: int) -> bool:
    """取消排队/运行中的 direct 任务。Future 在队列中 → cancel；
    已在运行 → 杀掉对应的 opencode/hermes/codearts 子进程。"""
    cancelled = False
    with _DIRECT_FUTURES_LOCK:
        future = _DIRECT_FUTURES.pop(seq, None)
    if future is not None:
        if not future.done():
            cancelled = future.cancel()
            if cancelled:
                log.info(f"cancel_direct_task: seq={seq} removed from thread pool queue")
            else:
                # Future 已在运行中 → 杀掉对应子进程（按 seq 查 task 的 cwd + engine）
                log.info(f"cancel_direct_task: seq={seq} running, killing engine subprocess")
                try:
                    from src.kernel.session_manager import db, db_lock
                    with db_lock:
                        c = _rt_db.cursor()
                        c.execute("SELECT id, runtime_id, cwd, agent_type FROM agent_tasks WHERE event_seq=? ORDER BY created_at DESC LIMIT 1", (seq,))
                        tr = c.fetchone()
                    if tr:
                        _task = {"id": tr[0], "runtime_id": tr[1], "cwd": tr[2], "agent_type": tr[3]}
                        # 推断 backend
                        from src.domains.runtime.engine.agent import _backend_for_engine, _kill_stale_engine
                        _backend = "opencode"
                        try:
                            with db_lock:
                                c2 = _rt_db.cursor()
                                c2.execute("SELECT name FROM agent_runtimes WHERE id=?", (tr[1],))
                                rn = c2.fetchone()
                            if rn:
                                _backend = _backend_for_engine(rn[0] or "")
                        except Exception:
                            pass
                        _kill_stale_engine(_task, _backend)
                        cancelled = True
                except Exception as e:
                    log.warning(f"cancel_direct_task: kill process failed for seq={seq}: {e}")
        else:
            # Future 已完成，清理
            cancelled = True
    return cancelled


def get_agent_display_name(agent_type: str) -> str:
    """从 configs/agent-description.json 读取 Agent 显示名（Issue Agent / QA Agent / Coding Agent 等）。

    注入给 agent 的环境变量 AGENT_NAME 使用（skill 中 [$AGENT_NAME]）。
    未配置时返回 agent_type 本身。
    """
    try:
        _path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "configs", "agent-description.json")
        if os.path.exists(_path):
            with open(_path, "r", encoding="utf-8") as _f:
                _data = json.load(_f)
            return (_data.get(agent_type) or {}).get("name", "") or agent_type
    except Exception as e:
        log.warning(f"get_agent_display_name failed for {agent_type}: {e}")
    return agent_type


def _is_pr_payload(payload: dict) -> bool:
    """判断是否为 PR 事件 payload（PR webhook 带 pull_request/merge_request 键）。

    Issue #89 修复：旧逻辑 `"issues" in payload` 会误判 Issue Hook（GitCode Issue Hook
    payload 可能含 issues 交叉引用键）为 PR 事件，导致 resolve_issue_id 跳过
    object_attributes 解析 → 子任务 issue_id=#0。
    改为：仅当有 pull_request/merge_request 键，或 object_attributes 含 PR 特有字段
    （source_branch/target_branch）时才判定为 PR。
    """
    if bool(payload.get("pull_request")) or bool(payload.get("merge_request")):
        return True
    obj = payload.get("object_attributes", {})
    if isinstance(obj, dict):
        if obj.get("source_branch") or obj.get("target_branch"):
            return True
        # noteable_type 明确为 Issue → 非 PR
        if obj.get("noteable_type") == "Issue":
            return False
    return False


def resolve_issue_card_id(repo_key: str, issue_number, *, strict: bool = False) -> str:
    """需求卡片 id（issue 表主键）：awaiting-input 等 --issue_id 用（≠ Issue number）。查无返回空串。

    Issue #5030：``strict=True`` 时查询失败向上抛出，供运行时契约区分「确无卡片」
    与「查询故障」；默认 ``False`` 保持既有吞异常返回空串语义。
    """
    try:
        from src.kernel.session_manager import db as _db, db_lock as _dl
        _n = str(issue_number or "").lstrip("#")
        # D102-G: 纯数字门槛删除（S75 先例——字符串 ident 平台被整族拒掉，
        # GRAPE_ISSUE_ID 恒空）；issue 表原生形态由 _native_issue_number 归一
        if not _n:
            return ""
        with _dl:
            _r = _rt_db.cursor().execute(
                "SELECT id FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1",
                (repo_key, _native_issue_number(_n))).fetchone()
        return str(_r[0]) if _r else ""
    except Exception:
        if strict:
            raise
        return ""


# Issue #6534：GRAPE_ISSUE_ID 的解析来源（随 env 下发，映射漂移可溯源）。
ISSUE_ID_SOURCE_DB_NUMBER = "db:number"
ISSUE_ID_SOURCE_DB_CARD = "db:card"
ISSUE_ID_SOURCE_DB_BACKFILL = "db:backfill"


def resolve_issue_card_id_traced(repo_key: str, issue_number,
                                 *, strict: bool = False) -> tuple[str, str]:
    """按 Issue 编号解析内部主键并返回来源；解析失败返回 `("", "")`。

    来源与主键一起返回，避免消费侧只拿到裸 id 无法判断取自编号列还是主键列。
    ``strict=True`` 透传给 ``resolve_issue_card_id``：查询故障上抛而非吞成空串，
    让调用侧区分「确无卡片」与「查询失败」。
    """
    _card_id = resolve_issue_card_id(repo_key, issue_number, strict=strict)
    return (_card_id, ISSUE_ID_SOURCE_DB_NUMBER if _card_id else "")


def read_issue_number_by_card_id(repo_key: str, card_id) -> str:
    """按内部主键回读仓库 Issue 编号；无行/查询失败返回空串。

    用于校验「主键 ↔ 编号」映射一致，也用于识别调用方把内部主键当编号传入
    （部分直连/接管任务的 issue_id 就是主键，不能据此补建编号卡行）。
    """
    try:
        from src.kernel.session_manager import db_lock as _dl
        _cid = str(card_id or "").strip().lstrip("#")
        if not repo_key or not _cid:
            return ""
        _key = int(_cid) if _cid.isdigit() else _cid
        with _dl:
            _r = _rt_db.cursor().execute(
                "SELECT issue_number FROM issue WHERE repo_key=? AND id=? LIMIT 1",
                (repo_key, _key)).fetchone()
        if not _r or _r[0] in (None, ""):
            return ""
        return str(_r[0])
    except Exception:
        return ""


def issue_card_mapping_matches(repo_key: str, issue_number, card_id,
                              source: str = "") -> bool:
    """校验内部主键回读的 Issue 编号与注入编号一致；回读不到时放行。

    不一致表示映射漂移（同一仓库内主键与编号指向不同行）：保留按编号解析出的
    主键，只告警并落 `GRAPE_ISSUE_ID_MISMATCH`，不静默用回读值覆盖。
    """
    _expected = str(_native_issue_number(str(issue_number or "").lstrip("#")) or "")
    if not _expected or not card_id:
        return True
    _actual = read_issue_number_by_card_id(repo_key, card_id)
    if not _actual:
        return True
    if str(_native_issue_number(_actual) or "") == _expected:
        return True
    log.warning(f"Pipeline env: GRAPE_ISSUE_ID mapping mismatch "
                f"issue_number={_expected} card_id={card_id} "
                f"card_issue_number={_actual} source={source or '-'}")
    return False


def resolve_dispatch_issue_id(repo_key: str, issue_number: str = "",
                              issue_id: str = "", *,
                              strict: bool = False) -> tuple[str, str, str, bool]:
    """解析任务派发要注入的 `GRAPE_ISSUE_ID`（issue 表主键）及其来源。

    `issue_number` 是真实平台 Issue 编号；`issue_id` 可能是 ``#N`` 编号锚点、
    内部主键，或 ``pr_*``/``autopilot-*`` 伪 id。带 ``#`` 的引用按编号解析；裸引用
    先按内部主键回读，回读不到再按编号解析——裸数字同时命中主键列与编号列时以
    主键语义为准，绝不按编号列猜出另一个主键。

    返回 ``(card_id, source, issue_number, mismatch)``；无 Issue 引用返回
    ``("", "", "", False)``，解析失败时 card_id 为空但 issue_number 非空。
    ``strict=True`` 透传到按编号解析：查询故障上抛，供调用侧区分「确无卡片」与
    「查询失败」。
    """
    _num = str(issue_number or "").strip().lstrip("#")
    _raw = str(issue_id or "").strip()
    _ref = _raw.lstrip("#")
    _num_ok = is_native_issue_ident(_num)
    _supplied_mismatch = False
    # 调用方同时给出真实编号与内部主键：主键回读编号一致则直接沿用。
    if _num_ok and _ref and _ref != _num and not _raw.startswith("#") \
            and is_native_issue_ident(_ref):
        _back = read_issue_number_by_card_id(repo_key, _ref)
        if is_native_issue_ident(_back):
            if str(_native_issue_number(_back)) == str(_native_issue_number(_num)):
                return _ref, ISSUE_ID_SOURCE_DB_CARD, _num, False
            _supplied_mismatch = True
            log.warning(f"Pipeline env: issue_id/issue_number mapping mismatch "
                        f"issue_number={_num} issue_id={_ref} "
                        f"issue_id_number={_back}")
    if _num_ok:
        _card, _src = resolve_issue_card_id_traced(repo_key, _num, strict=strict)
        return _card, _src, _num, _supplied_mismatch
    if not is_native_issue_ident(_ref):
        return "", "", "", False
    if not _raw.startswith("#"):
        _back = read_issue_number_by_card_id(repo_key, _ref)
        if is_native_issue_ident(_back):
            return (_ref, ISSUE_ID_SOURCE_DB_CARD,
                    str(_native_issue_number(_back)), False)
    _card, _src = resolve_issue_card_id_traced(repo_key, _ref, strict=strict)
    return _card, _src, _ref, False


def emit_issue_id_env(env: dict, repo_key: str, card_id: str, source: str,
                      issue_number: str = "", *, where: str = "",
                      mismatch: bool = False) -> bool:
    """写入 `GRAPE_ISSUE_ID` 及其溯源标记；解析失败只落失败标记，绝不写编号兜底。

    成功时清除先前路径留下的 `GRAPE_ISSUE_ID_RESOLVE_FAILED`（同一 env 可能先经
    build_task_env 再经事件级补注入）。
    """
    if card_id:
        env["GRAPE_ISSUE_ID"] = card_id
        env["GRAPE_ISSUE_ID_SOURCE"] = source
        env.pop("GRAPE_ISSUE_ID_RESOLVE_FAILED", None)
        if mismatch or (issue_number and not issue_card_mapping_matches(
                repo_key, issue_number, card_id, source=source)):
            env["GRAPE_ISSUE_ID_MISMATCH"] = "1"
        return True
    if issue_number:
        env.pop("GRAPE_ISSUE_ID", None)
        env["GRAPE_ISSUE_ID_RESOLVE_FAILED"] = "1"
        log.warning(f"{where or 'Issue id'}: GRAPE_ISSUE_ID resolve failed "
                    f"(repo={repo_key or '-'} issue_number={issue_number})")
    return False


def fill_issue_id_env(env: dict, repo_key: str, issue_number: str = "",
                      issue_id: str = "", *, where: str = "",
                      strict: bool = False) -> bool:
    """解析并写入任务 env 的 GRAPE_ISSUE_ID（派发/重派/对话/direct 共用入口）。

    ``strict=True`` 让查询故障上抛（调用侧按真故障告警），而非落成「无卡片」。
    """
    _card, _src, _num, _mismatch = resolve_dispatch_issue_id(
        repo_key, issue_number, issue_id, strict=strict)
    return emit_issue_id_env(env, repo_key, _card, _src, _num,
                             where=where, mismatch=_mismatch)


_BOT_USERNAME_SOURCE_MANAGED = "managed_repo"
_BOT_USERNAME_SOURCE_GLOBAL = "global"
_BOT_USERNAME_SOURCE_NONE = "none"
# 上层调用方已显式设置 BOT_USERNAME 时记录 explicit（Issue #3348 复审：枚举纳入契约文档）。
_BOT_USERNAME_SOURCE_EXPLICIT = "explicit"
# Issue #5939：git 提交身份来源枚举（兜底身份不写入 BOT_USERNAME，仅写 GIT_COMMIT_*）。
_BOT_USERNAME_SOURCE_FALLBACK = "fallback"

_BOT_USERNAME_REASON_OK = "ok"
_BOT_USERNAME_REASON_EMPTY = "empty"
_BOT_USERNAME_REASON_NOT_FOUND = "user_not_found"
_BOT_USERNAME_REASON_ORGANIZATION = "organization"
_BOT_USERNAME_REASON_NOT_ASSIGNABLE = "not_assignable"
_BOT_USERNAME_FAIL_OPEN_PREFIX = "fail_open:"
_BOT_USERNAME_ORG_TYPES = frozenset({"organization", "org", "group"})
_BOT_USERNAME_BLOCKED_STATES = frozenset({"blocked", "disabled", "deactivated", "banned"})
_BOT_USERNAME_FALSE_FLAGS = frozenset({"false", "0", "no"})
# 平台用户响应字段名各平台不一，按顺序取第一个非空值（Issue #3348 复审：常量化）。
_BOT_USERNAME_FIELDS_TYPE = ("type", "user_type", "account_type")
_BOT_USERNAME_FIELDS_LOGIN = ("login", "username", "name")
_BOT_USERNAME_ASSIGNABLE_FLAGS = ("assignable", "can_assign")
_BOT_USERNAME_HTTP_NOT_FOUND = 404
_BOT_USERNAME_ENV_SOURCE = "BOT_USERNAME_SOURCE"

# Issue #5939：BOT_EMAIL 注入与来源标记。BOT_USERNAME 仍只承载「真实 bot」，
# 兜底身份（GIT_IDENTITY_FALLBACK_*）仅写入 git 提交身份变量，绝不回写 BOT_USERNAME
# ——后者还被 issue assignee / coding PR reviewer 消费，占位账号会重演 #3348 的 404。
_BOT_EMAIL_ENV_SOURCE = "BOT_EMAIL_SOURCE"
_BOT_EMAIL_SOURCE_EXPLICIT = "explicit"
_BOT_EMAIL_SOURCE_MANAGED = "managed_repo"
_BOT_EMAIL_SOURCE_GLOBAL = "global"
_BOT_EMAIL_SOURCE_FALLBACK = "fallback"
_BOT_EMAIL_SOURCE_NONE = "none"
# GitCode provider 私有中转域：由真实 bot 用户名派生可提交邮箱（单点域名来自 guard 兜底邮箱）。
_BOT_EMAIL_DOMAIN = _BOT_FALLBACK_EMAIL.split("@", 1)[1]

# Issue #5939：git 提交身份变量（供 runbook / 启动自检消费）。同时写标准 GIT_AUTHOR_*/
# GIT_COMMITTER_* —— git 的 env 优先级高于 `git config user.*`，即使旧 runbook 先把
# user.name 配成空串，commit 仍使用这里的非空身份，从根上消除 `empty ident name`。
_GIT_IDENTITY_SOURCE = "GIT_COMMIT_USERNAME_SOURCE"
_GIT_IDENTITY_EMAIL_SOURCE = "GIT_COMMIT_EMAIL_SOURCE"

def _env_float(name: str, default: float) -> float:
    """可选浮点环境变量：缺省/非法返回默认值并显式告警（不静默吞）。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        log.warning(f"invalid {name} {raw!r}, fallback to {default}")
        return default


# 校验缓存 TTL 与单次查询超时：量级估算（平台 60s 内不重复探测；5s 限时避免拖住派发热路径），
# 无 spec 数值来源，按 L2 登记为待测量项，可用下列 env 覆盖。
_BOT_USERNAME_VALIDATE_TTL = _env_float("GRAPE_BOT_USERNAME_VALIDATE_TTL", 60.0)
# 复审：校验发生在派发热路径，平台变慢不能拖住派发——单次查询限时。
_BOT_USERNAME_VALIDATE_TIMEOUT = _env_float("GRAPE_BOT_USERNAME_VALIDATE_TIMEOUT", 5)
_bot_username_validation_cache = {}
_bot_username_validation_lock = threading.Lock()


def _flag_is_true(value) -> bool:
    """判断平台布尔标记：兼容 bool 与字符串 "false"/"0"/"no"（Issue #3348 复审）。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    _text = str(value).strip().lower()
    return bool(_text) and _text not in _BOT_USERNAME_FALSE_FLAGS


def _resolve_bot_username_info(repo_key: str) -> tuple[str, str]:
    """解析仓库 bot 用户名并返回来源（Issue #3348 收敛为两级来源）。

    优先级（仅机器人账号配置）：
    1. managed_repos.bot_username（repo 级，来源标记 managed_repo）；
    2. 全局 bot username（按 provider 取，来源标记 global）。

    Issue #3348：删除原第三级 host_user 的 external_login —— 该值按定义不是
    机器人账号（由该路径漂移进入并触发 404 USER_NOT_FOUND）；
    host 登录名只用于"是否为本人"判断，不得进入 BOT_USERNAME。

    全部为空 → ("", "none")（下游 skill 按空值降级，不注入占位值）。
    任何异常静默返回 ("", "none")（不阻断任务派发）。
    """
    try:
        from src.kernel.repo_key import to_repo_key
        _rk = to_repo_key(repo_key)
        from src.domains.mgmt import public as _mgmt_public_bot
        # repo 级 bot 归 mgmt（managed_repos）：只认非空值（原 SQL 的
        # bot_username!='' 口径不变），空/无行 → 落到下面的平台全局 bot。
        _bot_name = _mgmt_public_bot.repo_bot_username_any(_rk)
        if _bot_name:
            return _bot_name, _BOT_USERNAME_SOURCE_MANAGED
        # Issue #345: 不用 repo owner 兜底——owner 不是 bot，当 bot name 会导致
        # git commit 身份错乱、PR 审查人失败。改为按平台取全局 bot username。
        from src.kernel.repo_key import parse_repo_key
        _prov, _o, _r = parse_repo_key(_rk)
        # 按 provider 取名（github 独立 meta 键、gitee 专属键、其余回落并集）——
        # 原来 else 分支取全平台并集 [0]，gitee 仓库可能拿到别家平台的 bot 名，
        # 导致 git 提交身份/审查人错乱（2026-11-14 深度检查）
        from src.domains.mgmt.public import get_global_bot_usernames_for

        _us = get_global_bot_usernames_for(_prov)
        _bot_name = _us[0] if _us else ""
        if _bot_name:
            return _bot_name, _BOT_USERNAME_SOURCE_GLOBAL
        return "", _BOT_USERNAME_SOURCE_NONE
    except Exception as _re:
        # 复审：异常不能静默，否则来源收敛失败时无法定位（不阻断任务派发）。
        log.warning(f"BOT_USERNAME resolve failed: repo={repo_key} err={_re}")
        return "", _BOT_USERNAME_SOURCE_NONE


def _resolve_bot_username(repo_key: str) -> str:
    """解析仓库 bot 用户名（兼容入口，来源见 _resolve_bot_username_info）。"""
    return _resolve_bot_username_info(repo_key)[0]


def _probe_bot_username_on_platform(repo_key: str, username: str) -> tuple[bool, str]:
    """调用 VCS 平台校验用户名（存在 / 类型 User / 可被分配）。

    - 明确无效（404 / Organization / blocked）→ (False, reason)；
    - 无可用 bot token、网络异常、权限/5xx 等无法判定 → fail-open (True, "fail_open:*")，
      保留原值并告警，不阻断任务派发（Issue #3348）。
    """
    try:
        from src.kernel.token_service import get_bot_identity_token
        _token = get_bot_identity_token(repo_key) or ""
    except Exception as _te:
        log.warning(f"BOT_USERNAME validate skipped (token lookup failed): repo={repo_key} err={_te}")
        return True, f"{_BOT_USERNAME_FAIL_OPEN_PREFIX}token_lookup_error"
    if not _token:
        log.warning(f"BOT_USERNAME validate skipped (no bot token): repo={repo_key} candidate={username}")
        return True, f"{_BOT_USERNAME_FAIL_OPEN_PREFIX}no_token"
    try:
        from src.kernel.repo_key import to_repo_key
        from src.domains.runtime.vcs.api_client import create_client
        _client = create_client(to_repo_key(repo_key), _token)
        _data = _client.get_user(username, timeout=_BOT_USERNAME_VALIDATE_TIMEOUT)
    except Exception as _ne:
        log.warning(f"BOT_USERNAME validate fail-open (network error): repo={repo_key} candidate={username} err={_ne}")
        return True, f"{_BOT_USERNAME_FAIL_OPEN_PREFIX}network_error"
    if not isinstance(_data, dict):
        return True, f"{_BOT_USERNAME_FAIL_OPEN_PREFIX}unexpected_response"
    _err = str(_data.get("error") or "")
    if _err:
        _status = _data.get("status_code")
        if _status == _BOT_USERNAME_HTTP_NOT_FOUND or str(_BOT_USERNAME_HTTP_NOT_FOUND) in _err:
            return False, _BOT_USERNAME_REASON_NOT_FOUND
        log.warning(f"BOT_USERNAME validate fail-open (api error): repo={repo_key} candidate={username} err={_err}")
        return True, f"{_BOT_USERNAME_FAIL_OPEN_PREFIX}api_error:{_err}"
    # 类型：Organization/Group 不是可指派对象；字段缺失（Gitee/GitCode 部分响应）
    # 不据此否决，交由下方 login/state/可指派标记继续判定。
    _type = ""
    for _field in _BOT_USERNAME_FIELDS_TYPE:
        _type = str(_data.get(_field) or "").strip().lower()
        if _type:
            break
    if _type in _BOT_USERNAME_ORG_TYPES:
        return False, _BOT_USERNAME_REASON_ORGANIZATION
    _login = ""
    for _field in _BOT_USERNAME_FIELDS_LOGIN:
        _login = str(_data.get(_field) or "").strip()
        if _login:
            break
    if not _login:
        return False, _BOT_USERNAME_REASON_NOT_FOUND
    # 可被分配：显式标记（assignable/can_assign）优先；其次是 blocked/state。
    for _flag in _BOT_USERNAME_ASSIGNABLE_FLAGS:
        if _flag in _data:
            if not _flag_is_true(_data.get(_flag)):
                return False, _BOT_USERNAME_REASON_NOT_ASSIGNABLE
            break
    _state = str(_data.get("state") or "").strip().lower()
    # 复审：blocked 可能是字符串 "false"，bool("false") 会误判，统一走 _flag_is_true。
    if _flag_is_true(_data.get("blocked")) or _state in _BOT_USERNAME_BLOCKED_STATES:
        return False, _BOT_USERNAME_REASON_NOT_ASSIGNABLE
    return True, _BOT_USERNAME_REASON_OK


def _validate_bot_username(repo_key: str, username: str) -> tuple[bool, str]:
    """注入前平台校验（Issue #3348）：60s TTL 缓存（明确结论才缓存，fail-open 不缓存）。

    返回 (valid, reason)。reason="ok"/"organization"/"user_not_found"/"not_assignable"，
    或 fail-open 前缀（无 token / 网络异常 / API 错误）。
    """
    _name = str(username or "").strip()
    if not _name:
        return False, _BOT_USERNAME_REASON_EMPTY
    _key = (str(repo_key or ""), _name)
    _now = time.time()
    with _bot_username_validation_lock:
        _hit = _bot_username_validation_cache.get(_key)
        if _hit and _hit[0] > _now:
            return _hit[1], _hit[2]
        # Issue #3348 复审：过期项不回删会随 repo×username 组合无限增长，顺手清理。
        _expired = [k for k, v in _bot_username_validation_cache.items() if v[0] <= _now]
        for _k in _expired:
            _bot_username_validation_cache.pop(_k, None)
    _valid, _reason = _probe_bot_username_on_platform(repo_key, _name)
    # TTL 从平台调用返回后起算（复审：起点取调用前会使实际有效期偏短）。
    # 复审：fail-open 结果不缓存——瞬时网络/权限抖动不应把未校验值当作有效值用满 60s。
    if not str(_reason).startswith(_BOT_USERNAME_FAIL_OPEN_PREFIX):
        _expiry = time.time() + _BOT_USERNAME_VALIDATE_TTL
        with _bot_username_validation_lock:
            _bot_username_validation_cache[_key] = (_expiry, _valid, _reason)
    return _valid, _reason


def _configured_bot_email_info(repo_key: str, bot_username: str, bot_source: str) -> tuple[str, str]:
    """按真实 bot 身份派生提交邮箱并返回来源（Issue #5939）。

    mgmt 侧当前没有独立的 bot email 字段（managed_repos / 全局 bot 配置都只存用户名），
    因此「配置优先」落地为：已解析出的真实 bot 用户名（repo 级 / 全局 / 显式）优先，
    按其派生邮箱并把用户名来源映射为邮箱来源；无真实 bot 时不返回配置邮箱。
    """
    _name = str(bot_username or "").strip()
    if not _name:
        return "", _BOT_EMAIL_SOURCE_NONE
    _src_map = {
        _BOT_USERNAME_SOURCE_MANAGED: _BOT_EMAIL_SOURCE_MANAGED,
        _BOT_USERNAME_SOURCE_GLOBAL: _BOT_EMAIL_SOURCE_GLOBAL,
        _BOT_USERNAME_SOURCE_EXPLICIT: _BOT_EMAIL_SOURCE_EXPLICIT,
    }
    return f"{_name}@{_BOT_EMAIL_DOMAIN}", _src_map.get(bot_source, _BOT_EMAIL_SOURCE_NONE)


def _resolve_bot_email_info(repo_key: str, bot_username: str, bot_source: str) -> tuple[str, str]:
    """解析 BOT_EMAIL 并返回来源（Issue #5939）：真实 bot 派生优先，缺失时约定兜底。

    - 真实 bot（repo/全局/显式）命中 → `<username>@users.noreply.gitcode.com`，
      来源沿用用户名来源（managed_repo|global|explicit）；
    - 无真实 bot → guard 单点兜底邮箱，来源 fallback。
    """
    _email, _source = _configured_bot_email_info(repo_key, bot_username, bot_source)
    if _email:
        return _email, _source
    return _BOT_FALLBACK_EMAIL, _BOT_EMAIL_SOURCE_FALLBACK


def _resolve_git_commit_identity(bot_name: str, bot_source: str,
                                 bot_email: str, bot_email_source: str) -> tuple:
    """保证 git 提交身份非空（Issue #5939）：真实 bot 优先，否则用 guard 兜底身份。

    兜底只落到 GIT_COMMIT_*/GIT_AUTHOR_*，**不回写 BOT_USERNAME**——BOT_USERNAME 仍被
    issue assignee / PR reviewer 消费，占位账号会重演 #3348 的 404。
    """
    if bot_name:
        _name, _name_src = bot_name, bot_source
    else:
        _name, _name_src = _BOT_FALLBACK_USERNAME, _BOT_USERNAME_SOURCE_FALLBACK
    if bot_email:
        _email, _email_src = bot_email, bot_email_source
    else:
        _email, _email_src = _BOT_FALLBACK_EMAIL, _BOT_EMAIL_SOURCE_FALLBACK
    return _name, _email, _name_src, _email_src


def _inject_bot_agent_env(env_extra: dict, repo_key: str, agent_type: str,
                          agent_logs: "list | None" = None) -> str:
    """Issue #573 / #5939：BOT_USERNAME / BOT_EMAIL / AGENT_NAME / git 身份注入。

    Issue #5939 修复：coding 任务 `$BOT_USERNAME` 为空导致 runbook
    `grape git config user.name "$BOT_USERNAME"` 配成空串、commit 报 empty ident name。
    身份变量职责拆分（Spec 风险缓解：兜底仅用于 git commit 身份）：
    - BOT_USERNAME：只承载**真实 bot**（repo/全局/显式），解析/校验为空时保持空串，
      source=none，让 issue assignee / PR reviewer 等非 git 消费者按空值降级，
      绝不注入 `coding-agent` 这类占位账号（#3348 404 回归防线）。
    - BOT_EMAIL：真实 bot 派生邮箱优先，缺失时 guard 兜底邮箱（非 git 消费者不读）。
    - GIT_COMMIT_USERNAME/EMAIL：恒非空；git 任务另写标准 GIT_AUTHOR_*/GIT_COMMITTER_*
      （git env 优先级高于 `git config user.*`，空 config 也不影响 commit）。
    - AGENT_NAME：get_agent_display_name(agent_type)（agent runtime 显示名）。
    - *_SOURCE 标记写入 env_extra（随任务 env 快照落库，worker/autopilot 可查）
      + 结构化日志；agent_logs 传入时同时写事件处理记录。

    幂等：env_extra 已显式设置非空值时不覆盖。返回 BOT_USERNAME 来源标记。
    """
    _bot_source = _BOT_USERNAME_SOURCE_NONE
    _bot_name = ""
    try:
        if "BOT_USERNAME" in env_extra:
            # 仅非空预置值才算 explicit；复用 env 里残留的空串应为 none，不重新解析。
            _existing_bot = str(env_extra.get("BOT_USERNAME") or "").strip()
            _bot_name = _existing_bot
            _bot_source = (_BOT_USERNAME_SOURCE_EXPLICIT if _existing_bot
                           else _BOT_USERNAME_SOURCE_NONE)
        else:
            _resolved, _bot_source = _resolve_bot_username_info(repo_key)
            if _resolved:
                _valid, _reason = _validate_bot_username(repo_key, _resolved)
                if _valid:
                    _bot_name = _resolved
                else:
                    log.warning(
                        "BOT_USERNAME invalid, keep empty (degrade): repo_key=%s "
                        "source=%s candidate=%s reason=%s",
                        repo_key, _bot_source, _resolved, _reason)
    except Exception as _be:
        log.warning(f"BOT_USERNAME inject skipped: repo={repo_key} err={_be}")
        _bot_name, _bot_source = "", _BOT_USERNAME_SOURCE_NONE
    _bot_name = str(_bot_name or "").strip()
    if not _bot_name:
        log.warning(
            "BOT_USERNAME empty, non-git consumers degrade: repo_key=%s agent_type=%s",
            repo_key, agent_type)
    env_extra["BOT_USERNAME"] = _bot_name
    try:
        env_extra.setdefault("AGENT_NAME", get_agent_display_name(agent_type))
    except Exception:
        pass

    _bot_email = ""
    _bot_email_source = _BOT_EMAIL_SOURCE_NONE
    try:
        _existing_email = str(env_extra.get("BOT_EMAIL") or "").strip()
        if _existing_email:
            _bot_email = _existing_email
            _bot_email_source = _BOT_EMAIL_SOURCE_EXPLICIT
        else:
            _bot_email, _bot_email_source = _resolve_bot_email_info(
                repo_key, _bot_name, _bot_source)
    except Exception as _ee:
        log.warning(f"BOT_EMAIL inject skipped: repo={repo_key} err={_ee}")
        _bot_email, _bot_email_source = _BOT_FALLBACK_EMAIL, _BOT_EMAIL_SOURCE_FALLBACK
    if not _bot_email:
        _bot_email, _bot_email_source = _BOT_FALLBACK_EMAIL, _BOT_EMAIL_SOURCE_FALLBACK
    env_extra["BOT_EMAIL"] = _bot_email

    # Issue #5939：git 提交身份（真实 bot 优先，缺配置时兜底且不污染 BOT_USERNAME）。
    _git_name_src = _BOT_USERNAME_SOURCE_NONE
    _git_email_src = _BOT_EMAIL_SOURCE_NONE
    try:
        from src.domains.runtime.engine.repogit import is_git_agent as _is_git_agent
        _is_git = bool(_is_git_agent(agent_type))
    except Exception:
        _is_git = False
    if _is_git:
        _commit_name, _commit_email, _git_name_src, _git_email_src = (
            _resolve_git_commit_identity(_bot_name, _bot_source, _bot_email, _bot_email_source))
        env_extra["GIT_COMMIT_USERNAME"] = _commit_name
        env_extra["GIT_COMMIT_EMAIL"] = _commit_email
        env_extra["GIT_AUTHOR_NAME"] = _commit_name
        env_extra["GIT_AUTHOR_EMAIL"] = _commit_email
        env_extra["GIT_COMMITTER_NAME"] = _commit_name
        env_extra["GIT_COMMITTER_EMAIL"] = _commit_email
        env_extra[_GIT_IDENTITY_SOURCE] = _git_name_src
        env_extra[_GIT_IDENTITY_EMAIL_SOURCE] = _git_email_src

    # Issue #3348 复审：可观测覆盖全部注入点——env 快照（worker/autopilot 可查）
    # + 结构化服务端日志；agent_logs 仅 direct 事件执行路径可写。
    # 复审：来源直接赋值而非 setdefault——复用 env 残留的旧来源需被本次结果刷新。
    env_extra[_BOT_USERNAME_ENV_SOURCE] = _bot_source
    env_extra[_BOT_EMAIL_ENV_SOURCE] = _bot_email_source
    log.info(
        "BOT_USERNAME_SOURCE=%s BOT_EMAIL_SOURCE=%s GIT_IDENTITY_SOURCE=%s "
        "GIT_IDENTITY_EMAIL_SOURCE=%s repo_key=%s agent_type=%s",
        _bot_source, _bot_email_source, _git_name_src, _git_email_src,
        repo_key, agent_type)
    if agent_logs is not None:
        try:
            for _type, _msg in (
                ("bot_username", f"BOT_USERNAME_SOURCE={_bot_source}"),
                ("bot_email", f"BOT_EMAIL_SOURCE={_bot_email_source}"),
                ("git_identity", f"GIT_IDENTITY_SOURCE={_git_name_src}"),
                ("git_identity_email", f"GIT_IDENTITY_EMAIL_SOURCE={_git_email_src}"),
            ):
                agent_logs.append({
                    "time": datetime.utcnow().isoformat(),
                    "type": _type,
                    "msg": _msg,
                })
        except Exception:
            pass
    return _bot_source


_PR_URL_NUMBER_RE = re.compile(r"/(?:merge_requests|pulls|pull)/(\d+)(?:[#/?]|$)")


def _numeric_value(value) -> str:
    """返回去 # 前缀后的纯数字字符串；非数字/0/空返回空串（与 repogit._pr_dir_key 同口径）。"""
    from src.kernel.pr_scope import normalize_pr_number
    return normalize_pr_number(value)


def _pr_number_from_url(*values) -> str:
    """从 PR/MR 结构化 URL（.../merge_requests/<N>、.../pulls/<N>）提取编号。"""
    for value in values:
        match = _PR_URL_NUMBER_RE.search(str(value or ""))
        if match and match.group(1) != "0":
            return match.group(1)
    return ""


_PR_NOTEABLE_TYPES = {"mergerequest", "merge_request", "pullrequest", "pull_request"}


def _is_note_on_merge_request(payload: dict) -> bool:
    """payload 是否是「挂在 MR/PR 上的 Note Hook」（noteable_type=MergeRequest 等）。

    Issue #5468 复审：重派事件经 `_load_event` 重建后 event_type 恒为 `a2a_event`，
    不能只靠事件类型识别 Note Hook——必须同时按 payload 的 noteable_type 判定，
    才能沿用 noteable_iid 而非评论 id。
    """
    return _noteable_type(payload) in _PR_NOTEABLE_TYPES


def _extract_pr_number(evt: dict, payload: dict, event_type: str) -> tuple[str, str]:
    """Issue #1579：统一 PR 号解析链，note_hook_pr 与普通事件共用同一来源。

    返回 (PR 号, 来源)。来源：payload（结构化字段，含 URL 兜底）；失败返回 ("", "")。
    note_hook_pr 不使用 object_attributes.iid：Note Hook 中该字段是评论自身 id，
    误用会把评论号当成 PR 号；改为从 object_attributes.url（.../merge_requests/<N>）
    等结构化 URL 兜底。仅消费结构化字段，不从事件标题猜号——真实事件标题是 MR/Issue
    标题（如 `fix: #1412 ...`），不含 `note_hook_pr #<N>` 标记。

    Issue #1802：按事件实体类型设准入闸门。payload.pr_number / evt._pr_sub_pr_number
    是显式 PR 号来源，始终可信；pull_request / merge_request / object_attributes
    等对象结构来源只对 PR/MR 实体事件开放。Issue Hook 的 object_attributes 就是
    该 Issue 自身，其 iid 即 Issue 编号，不得落入 PR 号候选链。

    Issue #5468 复审：Note Hook 的顶层 `pr_number` 可能已被 `ensure_pr_review_meta`
    用评论 id 污染（旧事件），因此 note 上下文必须先取 `noteable_iid`，且不采信
    `object_attributes.iid`（评论 id）与旧顶层 `payload.pr_number`。
    """
    payload = _as_payload_dict(payload)
    merge_req = payload.get("merge_request")
    pull_req = payload.get("pull_request")
    obj_attrs = payload.get("object_attributes")
    merge_req = merge_req if isinstance(merge_req, dict) else {}
    pull_req = pull_req if isinstance(pull_req, dict) else {}
    obj_attrs = obj_attrs if isinstance(obj_attrs, dict) else {}

    candidates = [
        payload.get("pr_number"),
        evt.get("_pr_sub_pr_number"),
    ]
    # 单次解析只判定一次实体类型，避免重复解析（Issue #1802 复审）
    is_pr_entity = _is_pr_entity_event(event_type, payload)
    # Issue #5468：重派事件经 `_load_event` 重建后 event_type 恒为 a2a_event，Note Hook
    # 需按 payload.noteable_type 识别；而原生 note_hook_pr 的顶层 pr_number 仍是可信
    # 显式来源（Issue #1579），两者候选顺序不同。
    _note_hook_event = str(event_type or "").strip().lower() in _NOTE_HOOK_EVENT_TYPES
    note_ctx = _note_hook_event or _is_note_on_merge_request(payload)
    if is_pr_entity:
        # GitHub PR 讨论的 issue_comment 把 PR 实体放在 issue 对象里，
        # issue.number 即真实 PR 号（与 issue_id 解析刻意分离，Issue #5302 A4）。
        issue_obj = payload.get("issue")
        _issue_pr = (issue_obj.get("number", issue_obj.get("iid"))
                     if isinstance(issue_obj, dict) and issue_obj.get("pull_request")
                     else None)
        if note_ctx and not _note_hook_event:
            # Issue #5468：重建事件的顶层 pr_number 可能已被 ensure_pr_review_meta 用
            # 评论 id 污染，noteable_iid 必须先于旧顶层 pr_number。
            candidates = []
            if _noteable_type(payload) != "issue":
                candidates.append(obj_attrs.get("noteable_iid"))
            candidates.extend([
                merge_req.get("iid"),
                merge_req.get("number"),
                pull_req.get("iid"),
                pull_req.get("number"),
            ])
            candidates.extend([
                evt.get("_pr_sub_pr_number"),
                payload.get("pr_number"),
            ])
            if _issue_pr is not None:
                candidates.append(_issue_pr)
        elif note_ctx:
            # Issue #1579：原生 note_hook_pr 的顶层 pr_number 是显式可信来源，优先于结构化对象。
            if _issue_pr is not None:
                candidates.append(_issue_pr)
            candidates.extend([
                merge_req.get("iid"),
                merge_req.get("number"),
                pull_req.get("iid"),
                pull_req.get("number"),
            ])
            # noteable_type=Issue 时 noteable_iid 是 Issue 编号，永不作 PR 号来源
            if _noteable_type(payload) != "issue":
                candidates.append(obj_attrs.get("noteable_iid"))
        else:
            if _issue_pr is not None:
                candidates.append(_issue_pr)
            candidates.extend([
                pull_req.get("number"),
                pull_req.get("iid"),
                merge_req.get("number"),
                merge_req.get("iid"),
                obj_attrs.get("iid"),
            ])
    for value in candidates:
        num = _numeric_value(value)
        if num:
            return num, "payload"

    if is_pr_entity:
        url_num = _pr_number_from_url(
            obj_attrs.get("url"),
            merge_req.get("web_url"),
            merge_req.get("url"),
            pull_req.get("web_url"),
            pull_req.get("url"),
        )
        if url_num:
            return url_num, "url"
    return "", ""


# Issue #5112：review_point.references 中的 PR 引用标记（仅该字段，不扫正文）。
# 兼容 `PR #39` / `PR#39` 等书写；多个引用依次取首个有效编号。
_REVIEW_REF_PR_RE = re.compile(r"PR\s*#\s*(\d+)", re.IGNORECASE)


def _pr_number_from_review_references(references) -> str:
    """从 review_point.references 提取首个 `PR #<n>` 编号；无有效编号返回空串。

    只解析传入的 references 字段（不从 Issue 正文/标题猜号）；`PR #0` 等非法
    编号跳过，继续找下一个有效引用（Issue #5112）。
    """
    for _match in _REVIEW_REF_PR_RE.finditer(str(references or "")):
        _num = _numeric_value(_match.group(1))
        if _num:
            return _num
    return ""


def _read_review_point_references(repo_key: str, issue_number) -> str:
    """读取 Issue 聚合的在位 review_point.references（Issue #5112）。

    与 `issues detail.review_point.references` 同口径（Issue #4063）：仅
    ``status=pending_review`` 的在位审核点返回 references；非在位返回空串，
    已流转审核点的历史参考不得被当作当前 PR 上下文注入。
    """
    _n = _native_issue_number(issue_number)
    if not repo_key or not _n:
        return ""
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT status, review_refs FROM issue "
                "WHERE repo_key=? AND issue_number=?",
                (repo_key, _n))
            row = c.fetchone()
        if not row:
            return ""
        if str(row[0] or "").strip() != "pending_review":
            return ""
        return str(row[1] or "").strip()
    except Exception as e:
        log.warning(f"Pipeline env: read review_point.references failed "
                    f"(repo={repo_key}, issue=#{issue_number}): {e}")
        return ""


# Issue #5468：PR 订阅伪 issue_id（`#pr_<PR号>_<scene_id>`）反向解析 PR 号。
_PR_SUB_ISSUE_ID_NUM_RE = re.compile(r"^pr_(\d+)(?:_|$)")


def _pr_number_from_pr_sub_issue_id(value) -> str:
    """从 PR 订阅伪 issue_id 解析 PR 号（`pr_257_scene` → `257`）；非法返回空串。"""
    match = _PR_SUB_ISSUE_ID_NUM_RE.match(str(value or "").strip().lstrip("#"))
    if not match or match.group(1) == "0":
        return ""
    return match.group(1)


def _pr_sub_env_context(evt: dict, payload: dict, issue_num: str) -> bool:
    """是否 PR 订阅派发上下文（Issue #5468）。

    兼容三种形态：派发期带 `_pr_sub_scene_id`/`_pr_sub_pr_number`/`_pr_sub_linked_issue`、
    payload 持久化了 `_pr_sub_linked_issue`、以及旧派发仅有伪 issue_id（`pr_<N>_<scene>`）。
    """
    if (evt.get("_pr_sub_scene_id") or evt.get("_pr_sub_pr_number")
            or evt.get("_pr_sub_linked_issue")):
        return True
    if isinstance(payload, dict) and payload.get("_pr_sub_linked_issue") not in (None, ""):
        return True
    return str(issue_num or "").startswith("pr_")


def _pr_sub_linked_issue_num(evt: dict, payload: dict) -> str:
    """PR 订阅事件关联的真实 Issue 编号（原生 ident，无 # 前缀）；无关联返回空串。

    伪 issue_id（`pr_<PR号>_<scene>`）不承载真实 Issue，必须走显式 `_pr_sub_linked_issue`
    字段（派发期写入并随订阅事件 payload 持久化），避免把 PR 号误当 Issue 号。
    """
    for candidate in (
        evt.get("_pr_sub_linked_issue"),
        (payload or {}).get("_pr_sub_linked_issue") if isinstance(payload, dict) else "",
    ):
        value = str(candidate or "").strip().lstrip("#")
        if _is_native_issue_ident(value):
            return value
    return ""


def _repo_token_for_linked_issue(repo_key: str) -> str:
    """取仓库 bot token（仅供关联 Issue API 兜底；失败返回空串，不阻断派发）。"""
    try:
        from src.domains.mgmt.public import get_repo_token_with_refresh
        return get_repo_token_with_refresh(repo_key) or ""
    except Exception:
        return ""


def _resolve_pre_issue_id(event_type: str, payload: dict, repo_key: str,
                          evt_issue_id: str = "", api_token: str = "",
                          reason_out: dict | None = None) -> str:
    """run_pipeline 早期 issue_id 解析（skipped 审计 + PR 订阅关联 Issue）。

    PR 类事件只用 `resolve_pr_issue_id`（分支 issue-N > 声明式标题/``/issues/N`` >
    正文/commit 声明式引用 > PR 详情 / 平台关联端点唯一命中），**不用** `resolve_issue_id`：
    - Issue #5468 A：Note Hook 的 `object_attributes.iid` 是评论自身 id，
      `resolve_issue_id` 会把它当 Issue 号（`_is_pr_payload` 对纯 note payload 判 False），
      误注入 ISSUE_NUMBER 并误建 Issue 卡片；
    - Issue #5468 B：PR 事件的 issues 列表混有正文背景引用，不能当闭环目标。
    Issue 类/其它事件保持 `resolve_issue_id` 语义。

    Issue #5468 复审：重派事件经 `_load_event` 重建后 event_type 恒为 `a2a_event`
    （无 `type` 键），不能只看事件类型白名单；payload 带 PR/MR 实体结构
    （noteable_type=MergeRequest、merge_request/pull_request、source_branch 等）时
    同样走 PR 专用解析，避免 Note Hook 评论 id / issues 背景引用被当 Issue 号。
    """
    if not isinstance(payload, dict):
        payload = {}
    # Issue #6880：merged 归因只认 closing/linked 显式关联（并校验 Issue 存在），
    # 不用 resolve_pr_issue_id 的 title/issues 列表口径——正文背景引用会误归。
    if event_type == "pull_request_merged":
        try:
            return str(resolve_merged_issue_id(payload, repo_key, api_token) or "").strip()
        except Exception:
            return ""
    if event_type in PR_EVENT_TYPES or _is_pr_entity_event(event_type, payload):
        try:
            return str(resolve_pr_issue_id(payload, api_token, repo_key=repo_key,
                                           reason_out=reason_out) or "").strip()
        except Exception:
            return ""
    return str(resolve_issue_id(payload) or evt_issue_id or "").strip()
# Issue #3593：PR 订阅伪票据 id（`#pr_<PR号>_<场景id>` 去 `#` 前缀后的形态）。
# 命中即注入 GRAPE_PR_TICKET_ID（审核点载体标识），不注入 ISSUE_NUMBER/GRAPE_ISSUE_ID。
_PR_TICKET_ENV_RE = re.compile(r"pr_\d+(?:_[A-Za-z0-9._-]+)?")


def _mark_pr_issue_unlinked(env_extra: dict, reason: str = "") -> None:
    """Issue #6944：PR 无关联 Issue 时显式置空，并清掉可能残留的旧卡片 id。

    区分「无关联」与「变量缺失」：`ISSUE_NUMBER=""` + `ISSUE_NUMBER_MISSING=1`，
    并给出 `ISSUE_LINKED=0`，下游技能只按 pulls 回写。Issue #7267 追加
    `ISSUE_LINK_MISSING_REASON`，把降级原因带进任务环境——多候选歧义与确实无
    关联统一记 `missing_related_issue` 会让运维按原因检索时误判。
    """
    env_extra["ISSUE_NUMBER"] = ""
    env_extra["ISSUE_NUMBER_MISSING"] = "1"
    env_extra["ISSUE_LINKED"] = "0"
    env_extra["ISSUE_LINK_MISSING_REASON"] = reason or "missing_related_issue"
    env_extra.pop("GRAPE_ISSUE_ID", None)


def _inject_issue_pr_env(env_extra: dict, evt: dict, repo_key: str,
                         agent_type: str = "") -> None:
    """Issue #528：ISSUE_NUMBER/PR_NUMBER 仅注入纯数字值。

    PR 订阅场景（PR 无关联 Issue）事件 issue_id 为伪 id（#pr_{PR号}_{scene_id}，
    参与去重/会话键），非数字 → 不注入 ISSUE_NUMBER/GRAPE_ISSUE_ID（下游 A2A
    交办接口要求 issue_number 为数字，注入占位值会被拒）；PR 号由 PR_NUMBER
    独立承载（payload.pr_number 优先，evt._pr_sub_pr_number 兜底），非数字同样
    不注入。关联 Issue 的场景（issue_id 为真实编号）行为不变。

    Issue #595：PR 关联真实 Issue 时 webhook 原始 payload 无顶层 pr_number，
    _pr_sub_pr_number 又仅订阅分支设置 → PR_NUMBER 恒为空。增加嵌套键兜底：
    前两来源均空时依次尝试 payload.pull_request.number（GitHub/GitCode）→
    payload.merge_request.number（GitLab MR）→ payload.object_attributes.iid
    （GitLab hook），沿用 lstrip("#").isdigit() 校验。

    Issue #1579：note_hook_pr 与普通事件统一走 `_extract_pr_number` 解析链——
    payload 结构化字段优先（含 Note Hook noteable_iid），缺失时从
    object_attributes.url / merge_request、pull_request 的 URL（.../merge_requests/<N>）
    兜底；不从事件标题猜号。解析失败注入 PR_NUMBER_PARSE_FAILED=1 并告警，
    禁止用 ISSUE_NUMBER 顶替。

    Issue #1802：无真实关联 PR 时静默不注入 PR_NUMBER（不写占位值）。
    仅 PR/MR 实体事件解析失败保留 PR_NUMBER_PARSE_FAILED=1 告警；Issue 实体事件
    本就不该有 PR，不写告警，避免把「Issue 无 PR」误报成解析故障。

    Issue #5468：PR 订阅派发的伪 issue_id 不承载真实 Issue 号，关联 Issue 改由派发期
    写入并随订阅 payload 持久化的 `_pr_sub_linked_issue` 承载：有则注入数字
    ISSUE_NUMBER；无关联时显式 `ISSUE_NUMBER=""` + `ISSUE_NUMBER_MISSING=1`（区分
    「无关联」与「派发缺失」）。PR 号在 `_pr_sub_pr_number` 缺失时再由伪 issue_id
    （`pr_<PR号>_<scene>`）兜底解析，保证新旧派发都能拿到纯数字 PR_NUMBER。

    Issue #6944：关联判定收紧后，普通 PR 事件与 PR 订阅同样在无关联时显式置空
    （`ISSUE_LINKED=0`），不再保留任何旧值；ticket 载体与置空语义并行保留。
    """
    _payload = _as_payload_dict(evt.get("payload", {}))
    _event_type = str(evt.get("type", "") or evt.get("event_type", "") or "")
    _issue_num = str(evt.get("issue_id", "") or (_payload.get("issue_number", "") if isinstance(_payload, dict) else "") or "").lstrip("#")
    _pr_sub_ctx = _pr_sub_env_context(evt, _payload, _issue_num)
    _is_pr_event = _pr_sub_ctx or _is_pr_entity_event(_event_type, _payload)
    # S75：ident 归一门槛（原 isdigit 把 gitee IK* 整族拒在 ISSUE_NUMBER 门外）——
    # 纯数字照旧数字路径；IK* 字符串 ident 走 ident 路径注入；PR 伪 id 仍不注入。
    # PR 订阅伪 id 场景：真实关联 Issue 走 `_pr_sub_linked_issue`（Issue #5468）。
    _effective_issue_num = (
        _issue_num if _is_native_issue_ident(_issue_num)
        else (_pr_sub_linked_issue_num(evt, _payload) if _pr_sub_ctx else ""))
    # 关联解析失败的真实原因（多候选歧义 vs 确实无关联），由 run_pipeline 写入事件。
    _unlinked_reason = str(evt.get("_issue_link_missing_reason") or "").strip()
    if _effective_issue_num:
        env_extra["ISSUE_NUMBER"] = _effective_issue_num
        # 需求卡片 id（issue 表主键）：awaiting-input 等 --issue_id 用（≠ ISSUE_NUMBER）。
        # Issue #667：解析为空（run_pipeline step 3.2 被提前 return / 旁路失败未落行）时，
        # 先 ensure_issue_task 补建行再重解析——事件本身即 Issue 存在性证据，无需额外 VCS 校验。
        _card_id, _card_source = resolve_issue_card_id_traced(
            repo_key, _effective_issue_num)
        if not _card_id:
            try:
                from src.api.issues_center import ensure_issue_task
                _oa = (evt.get("payload", {}) or {}).get("object_attributes", {})
                _t = str(evt.get("title", "") or (isinstance(_oa, dict) and _oa.get("title", "") or "") or "")
                ensure_issue_task(repo_key, _native_issue_number(_effective_issue_num), title=_t, event_type=evt.get("event_type", ""))
                _card_id, _card_source = resolve_issue_card_id_traced(
                    repo_key, _effective_issue_num)
                if _card_id:
                    _card_source = ISSUE_ID_SOURCE_DB_BACKFILL
                    log.info(f"Pipeline env: issue #{_effective_issue_num} card row missing, backfilled id={_card_id} (Issue #667)")
            except Exception as _e:
                log.warning(f"Pipeline env: backfill issue card #{_effective_issue_num} failed: {_e}")
        # Issue #6299：解析失败时不得写入空 GRAPE_ISSUE_ID（空串会在消费侧被当作
        # 「已有键、值空」而跳过回退）。改为不写键 + 快照标记 + WARNING，让契约函数
        # 仍走解析回退，且缺失可观测。
        emit_issue_id_env(env_extra, repo_key, _card_id, _card_source,
                          _effective_issue_num, where="Pipeline env")
    elif _PR_TICKET_ENV_RE.fullmatch(_issue_num):
        # Issue #3593：PR 订阅场景（PR 无关联 Issue）没有需求卡片行——注入 PR 票据 id 作为
        # 可替代的审核点载体（非 CLI 调用可直接用；CLI 0.3.4 只收纯数字，改用 $PR_NUMBER）。
        # Issue #6944：该形态同样是无关联 PR，ISSUE_NUMBER 显式置空并标注，不再静默保留。
        env_extra["GRAPE_PR_TICKET_ID"] = _issue_num
        if _is_pr_event:
            _mark_pr_issue_unlinked(env_extra, _unlinked_reason)
        log.info(f"Pipeline env: PR subscription ticket '{_issue_num}', inject GRAPE_PR_TICKET_ID "
                 f"(ISSUE_NUMBER explicitly empty, Issue #6944)")
    elif _is_pr_event:
        # Issue #5468/#6944：无关联 Issue 显式置空并标注，避免与「变量缺失」混淆；
        # 普通 PR 事件与 PR 订阅同一口径，不保留旧值。
        _mark_pr_issue_unlinked(env_extra, _unlinked_reason)
        log.info(f"Pipeline env: PR has no linked Issue "
                 f"(issue_id='{_issue_num or '-'}', repo={repo_key}, pr_sub={_pr_sub_ctx}); "
                 f"ISSUE_NUMBER explicitly empty (Issue #5468/#6944)")
    elif _issue_num:
        log.info(f"Pipeline env: non-numeric issue_id '{_issue_num}', skip ISSUE_NUMBER/GRAPE_ISSUE_ID injection (Issue #528)")
    _pr_num, _pr_source = _extract_pr_number(evt, _payload, _event_type)
    if not _pr_num and _pr_sub_ctx:
        # Issue #5468：`_pr_sub_pr_number` 未携带时，从伪 issue_id 反解 PR 号。
        _pseudo_pr = _pr_number_from_pr_sub_issue_id(_issue_num)
        if _pseudo_pr:
            _pr_num, _pr_source = _pseudo_pr, "pr_sub_issue_id"
    if _pr_num and _pr_source == "url" and not _pr_number_exists(repo_key, _pr_num):
        log.warning(f"Pipeline env: PR #{_pr_num} resolved from event URL does not exist "
                    f"(issue=#{_issue_num or '-'} repo={repo_key}); skip PR_NUMBER injection")
        _pr_num, _pr_source = "", ""
    # Issue #5112：issue_comment 事件未从 payload 拿到 PR 号时，回退 Issue 聚合的
    # 在位 review_point.references（`PR #<n>`）。QA 等技能依赖 PR_NUMBER，此前只能
    # 自行调 issues detail 解析。仅该事件类型、仅该字段，避免影响其它事件语义。
    if not _pr_num and str(_event_type or "").strip().lower() == "issue_comment":
        _refs = _read_review_point_references(repo_key, _issue_num)
        _ref_pr = _pr_number_from_review_references(_refs)
        if _ref_pr:
            _pr_num, _pr_source = _ref_pr, "review_references"
        elif _refs:
            log.info(f"Pipeline env: issue_comment review_point.references has no usable "
                     f"PR number (issue=#{_issue_num or '-'}, repo={repo_key}); "
                     f"PR_NUMBER stays empty")
        else:
            log.info(f"Pipeline env: issue_comment has no in-place review_point.references "
                     f"(issue=#{_issue_num or '-'}, repo={repo_key}); PR_NUMBER stays empty")
    if _pr_num:
        env_extra["PR_NUMBER"] = _pr_num
        if _pr_source == "url":
            log.info(f"Pipeline env: PR #{_pr_num} resolved from event URL (Issue #1579)")
        elif _pr_source == "review_references":
            log.info(f"Pipeline env: PR #{_pr_num} resolved from issue_comment "
                     f"review_point.references (issue=#{_issue_num or '-'}, repo={repo_key})")
        elif _pr_source == "pr_sub_issue_id":
            log.info(f"Pipeline env: PR #{_pr_num} resolved from PR subscription "
                     f"pseudo issue_id (issue_id='{_issue_num}', repo={repo_key}; Issue #5468)")
        # Issue #4842：把被审 PR 的 head ref / head sha 注入任务 env。QA（及所有复核
        # 被审 PR 的 agent）物化会话 worktree 必须以该 sha 为检出锚点，不能只凭分支名
        # 复用落后本地 ref（旧树跑门禁会把未触碰文件报成 new finding）。
        #
        # Issue #5931：事件 payload 的 head 仅作**初值**。A2A 派发已把 pulls.get 解析的
        # 权威 delivery_sha 合并进 env_extra 时，不得用滞后的 payload head 覆盖；PR 订阅
        # 等未经过 A2A 派发的路径，检出方（inspector）在这里以 pulls.get:head.sha 为准。
        _head_sha = resolve_pr_head_sha(evt)
        _head_ref = resolve_pr_head_ref(evt)
        try:
            from src.domains.runtime.engine.a2a_sha_authority import (
                DELIVERY_SHA_SOURCE_API, DELIVERY_SHA_SOURCE_ANCHOR,
            )
        except Exception:  # noqa: BLE001 - 常量不可用时保持同值，不阻断 env 注入
            DELIVERY_SHA_SOURCE_API = "pulls.get:head.sha"
            DELIVERY_SHA_SOURCE_ANCHOR = "pr_review.anchor:revalidated"
        _existing_sha = str(env_extra.get("GRAPE_REVIEW_HEAD_SHA") or "").strip()
        _existing_source = str(env_extra.get("GRAPE_REVIEW_HEAD_SHA_SOURCE") or "").strip()
        # Issue #5931 QA 复审：只有显式标注为权威来源的已存在 head 才能直接信任。
        # 权威来源有两种：pulls.get 详情，或 #7255 在 claim 后按实时分支 tip 刷新的
        # 审查锚点（pr_review.anchor:revalidated）。后者比可能滞后的 provider 详情更新
        # （#5204），若丢弃它改由 inspector 重读 provider 详情，锚点会被拉回旧 head，
        # 正是 AC3 要消除的回退。SOURCE 缺失或来自非权威/旧来源时，该值可能是上一轮
        # 残留，必须由 inspector 重新解析，不能反向补标成已知核验来源（等于把未核验
        # head 伪装成已核验，与「失败需显式 degraded」目标相悖）。
        if _existing_sha and _existing_source in (
                DELIVERY_SHA_SOURCE_API, DELIVERY_SHA_SOURCE_ANCHOR):
            if _head_ref and not str(env_extra.get("GRAPE_REVIEW_HEAD_REF") or "").strip():
                env_extra["GRAPE_REVIEW_HEAD_REF"] = _head_ref
        else:
            _inspector = False
            try:
                from src.domains.runtime.engine.repogit import is_inspector_agent
                _inspector = bool(is_inspector_agent(agent_type))
            except Exception:  # noqa: BLE001 - 判定失败按非 inspector，沿用 payload
                _inspector = False
            # Issue #7397：事件级 head 权威收敛（闸门/去重同源）已把现场 pulls.get
            # 值缓存在 `_pr_sub_head_sha`；仅当该缓存完全为空才由 inspector 现场解析。
            # 降级结果同样直接采信——再次回读成功会让 env 用现场 head、而锚点/正文
            # 仍是 payload 旧 head，破坏正文与注入 env 的同源，也与「同一事件不重复
            # 外呼」相悖。
            _cached_source = str(evt.get("_pr_sub_head_sha_source") or "").strip()
            _cached_ref = str(evt.get("_pr_sub_head_ref") or "").strip()
            _live_sha = ""
            _live_ref = _cached_ref
            _head_source = _cached_source or "payload"
            if _inspector and not _cached_source:
                try:
                    from src.domains.runtime.engine.repogit import resolve_pr_head_from_api
                    _live = resolve_pr_head_from_api(repo_key, _pr_num) or {}
                    _live_sha = str(_live.get("sha") or "").strip()
                    _live_ref = str(_live.get("ref") or "").strip()
                    if _live_sha:
                        _head_source = DELIVERY_SHA_SOURCE_API
                    else:
                        _reason = str(_live.get("reason") or "no_head_sha")
                        # Issue #5931 QA 复审：pr_query_rejected/invalid_pr_number 是
                        # 真实语义结果（404/鉴权/非法号），与抖动 pr_query_failed 区分，
                        # 以 error 级日志突出。env 注入侧无法中断已入队任务（fail-open
                        # pipeline），故显式放宽为 degraded 标注而非整任务失败，理由见
                        # docs/issue-5931/spec.md「降级与失败语义」。
                        if (_reason.startswith("pr_query_rejected")
                                or _reason.startswith("invalid_pr_number")):
                            log.error(
                                f"Pipeline env: PR #{_pr_num} live head rejected "
                                f"(issue=#{_issue_num or '-'} repo={repo_key}): {_reason}; "
                                f"keep payload head {(_head_sha or '-')[:12]} as degraded")
                        else:
                            log.warning(
                                f"Pipeline env: PR #{_pr_num} live head unresolved "
                                f"(issue=#{_issue_num or '-'} repo={repo_key}): {_reason}; "
                                f"keep payload head {(_head_sha or '-')[:12]}")
                        if _existing_sha:
                            _head_source = "payload:degraded:unverified_source"
                        else:
                            _head_source = f"payload:degraded:{_reason}"
                except Exception as _he:  # noqa: BLE001 - 查询失败降级保留 payload 初值
                    if _existing_sha:
                        _head_source = "payload:degraded:unverified_source"
                    else:
                        _head_source = f"payload:degraded:pr_query_failed: {_he}"
                    log.warning(
                        f"Pipeline env: PR #{_pr_num} live head query failed "
                        f"(issue=#{_issue_num or '-'} repo={repo_key}): {_he}; "
                        f"keep payload head {(_head_sha or '-')[:12]}")
            _final_sha = _live_sha or _head_sha
            _final_ref = _live_ref or _head_ref
            if not _final_sha and _existing_sha:
                # 无实时/事件 head 可用时不再丢弃已存在值，但必须如实标记其未核验来源。
                _final_sha = _existing_sha
                _final_ref = _final_ref or str(env_extra.get("GRAPE_REVIEW_HEAD_REF") or "").strip()
                # 走到这里说明已有值既非权威、也无 payload/实时 head 可替换，只能保留
                # 但必须显式标记未核验（非 inspector 同样不得默认成 payload）。
                _head_source = "payload:degraded:unverified_source"
            if _final_sha:
                env_extra["GRAPE_REVIEW_HEAD_SHA"] = _final_sha
                env_extra["GRAPE_REVIEW_HEAD_SHA_SOURCE"] = _head_source
                # Issue #6513：记录取值时点，下游据此识别派发快照与实时 head 的时序差。
                env_extra["GRAPE_REVIEW_HEAD_SHA_RESOLVED_AT"] = (
                    datetime.now(timezone.utc).isoformat())
            if _final_ref:
                env_extra["GRAPE_REVIEW_HEAD_REF"] = _final_ref
        # Issue #5514：派发卡片目标 base sha 快照 → 任务 env，下游 non_ff/conflict
        # 以快照为基准，不再拿实时 tip 判定。payload/evt._env_extra 已有值时不覆盖。
        try:
            from src.kernel.sha_snapshot import (
                non_ff_basis, target_base_ref_from_payload,
            )
            _base_sha = (non_ff_basis(_payload)
                         or non_ff_basis(evt.get("_env_extra") or {}))
            _base_ref = (target_base_ref_from_payload(_payload)
                         or target_base_ref_from_payload(evt.get("_env_extra") or {}))
            if _base_sha:
                env_extra.setdefault("GRAPE_TARGET_BASE_SHA", _base_sha)
            if _base_ref:
                env_extra.setdefault("GRAPE_TARGET_BASE_REF", _base_ref)
        except Exception as _base_e:  # noqa: BLE001 - 快照缺失不阻断 env 组装
            log.debug(f"Pipeline env: target base sha resolve failed: {_base_e}")
    elif _is_pr_entity_event(_event_type, _payload):
        log.warning(f"Pipeline env: {_event_type or 'pr'} PR number parse failed "
                    f"(issue=#{_issue_num or '-'}, title={evt.get('title', '') or '-'})")
        env_extra["PR_NUMBER_PARSE_FAILED"] = "1"


def _validate_dispatch_env_contract(env_extra: dict, evt: dict, repo_key: str,
                                    seq="", agent_type: str = "") -> dict:
    """Issue #4819：派发阶段收敛仓库身份并校验 Issue 编号契约（不阻断，只标注）。

    派发快照是 worker 子进程 env 的事实源，缺陷一旦落快照就会被整条链路继承：
    - 仓库身份三元组「各自有值但互相矛盾」时按 ``REPO_FULL_NAME`` 收敛并留标记；
    - Issue 锚点为原生编号时 ``ISSUE_NUMBER`` 必须非空，缺失写快照标记。

    仅判定 ``ISSUE_NUMBER``，不把 REPO_* 缺失计入（仓库身份由收敛入口补齐）。
    ``ISSUE_NUMBER`` 缺失输出 ``DISPATCH_ENV_CONTRACT_MISSING``；仅仓库身份被收敛
    输出 ``DISPATCH_ENV_CONTRACT_CORRECTED``，两者都留结构化 WARNING、不阻断。
    返回 ``{"missing": [...], "corrected": [...]}`` 供测试与诊断。
    """
    missing: list = []
    corrected: list = []
    try:
        from src.kernel.repo_key import enforce_repo_identity_env
        corrected = enforce_repo_identity_env(env_extra, repo_key) or []
    except Exception as e:  # noqa: BLE001 - 收敛失败保持原值（零回归）
        log.warning(f"Pipeline env contract: repo identity enforce skipped "
                    f"(repo={repo_key or '-'}, seq={seq or '-'}): {e}")
    _issue_ref = str((evt or {}).get("issue_id") or "").lstrip("#").strip()
    if _is_native_issue_ident(_issue_ref) \
            and not str(env_extra.get("ISSUE_NUMBER") or "").strip():
        missing.append("ISSUE_NUMBER")
    if corrected:
        env_extra["REPO_IDENTITY_CORRECTED"] = "1"
    if missing:
        env_extra["GRAPE_DISPATCH_ENV_MISSING"] = ",".join(missing)
    if missing or corrected:
        # 只在「确有缺失」时用 MISSING 名，避免仅修正时按该字面量检索产生噪声；
        # 仅收敛时用 CORRECTED 名，与 REPO_IDENTITY_CORRECTED 标记同义。
        _alert_name = ("DISPATCH_ENV_CONTRACT_MISSING" if missing
                       else "DISPATCH_ENV_CONTRACT_CORRECTED")
        log.warning(
            "%s missing=%s corrected=%s repo=%s issue=%s "
            "seq=%s agent_type=%s", _alert_name, ",".join(missing) or "-",
            ",".join(corrected) or "-", repo_key or "-", _issue_ref or "-",
            seq or "-", agent_type or "-")
    return {"missing": missing, "corrected": corrected}


def _set_work_branch_env(env_extra: dict, work_branch: str) -> None:
    """写入已确定的 ``GRAPE_WORK_BRANCH`` 并清掉缺失/故障标记。

    基线一旦有确定值，解析过程中留下的 ``GRAPE_WORK_BRANCH_MISSING`` /
    ``GRAPE_WORK_BRANCH_RESOLVE_FAILED`` 都不再成立，必须同时清掉，避免快照
    同时出现「有基线」与「缺基线」两个矛盾信号。
    """
    env_extra["GRAPE_WORK_BRANCH"] = work_branch
    env_extra.pop("GRAPE_WORK_BRANCH_MISSING", None)
    env_extra.pop("GRAPE_WORK_BRANCH_RESOLVE_FAILED", None)


def _inject_work_branch_env(env_extra: dict, repo_key: str, issue_id: str = "",
                            where: str = "") -> None:
    """Issue #6299：解析并注入场景基线 ``GRAPE_WORK_BRANCH``（派发/重派/直连同源）。

    收敛此前 ``_enqueue_pipeline_task`` / ``build_task_env`` 各自内联的
    ``_read_scene_work_branch`` 组装，杜绝派发主路径 ``except: pass`` 静默吞错：

    - 解析**异常** → 不写空值，置 ``GRAPE_WORK_BRANCH_RESOLVE_FAILED=1`` + WARNING；
    - 解析返回**空**（无基线配置，属正常缺失而非故障）→ 置 ``GRAPE_WORK_BRANCH_MISSING=1``，
      不冒充 RESOLVE_FAILED，便于按标记区分「解析故障」与「未配置」；
    - 解析成功 → 写 ``GRAPE_WORK_BRANCH``，不置任何标记。
    """
    _where = f" ({where})" if where else ""
    try:
        from src.domains.runtime.engine.repogit import _read_scene_work_branch
        _wb = _read_scene_work_branch(repo_key, issue_id)
    except Exception as _wb_e:  # noqa: BLE001 - 解析失败不得阻断 env 组装
        env_extra["GRAPE_WORK_BRANCH_RESOLVE_FAILED"] = "1"
        env_extra.pop("GRAPE_WORK_BRANCH_MISSING", None)
        log.warning(f"Pipeline env{_where}: GRAPE_WORK_BRANCH resolve failed "
                    f"(repo={repo_key or '-'}, issue={issue_id or '-'}): {_wb_e}")
        return
    if _wb:
        _set_work_branch_env(env_extra, _wb)
    else:
        env_extra["GRAPE_WORK_BRANCH_MISSING"] = "1"
        env_extra.pop("GRAPE_WORK_BRANCH_RESOLVE_FAILED", None)


def _inject_baseline_resolution_env(env_extra: dict, evt: dict, repo_key: str,
                                    issue_id: str = "", agent_type: str = "",
                                    where: str = "") -> None:
    """Issue #7017：派发 env 契约统一解析基线三元并显式标注冲突。

    场景声明的需求目标交付分支、注入的 ``GRAPE_WORK_BRANCH``、派发快照的
    ``target_base_ref`` 由同一解析入口收敛：冲突/未声明/`target_base_sha` 不可解析
    都写入可区分的 ``GRAPE_BASELINE_REASON`` 并按优先级把 ``GRAPE_WORK_BRANCH``
    收敛到唯一确定性基线，禁止下游静默择一。仅 coding 交付任务消费 PR base，故只对
    coding 生效，避免给 QA/审查任务增加无关告警。
    """
    if str(agent_type or "").strip().lower() != "coding":
        return
    from src.kernel.baseline_resolution import (
        ANNOTATION_CONFLICT_FIELD, ANNOTATION_PRIORITY_FIELD, ANNOTATION_REASON_FIELD,
        ANNOTATION_SOURCE_FIELD, ANNOTATION_VALUES_FIELD, REASON_ALIGNED,
        resolve_dispatch_baseline,
    )
    _scene_wb = ""
    if repo_key:
        try:
            from src.domains.runtime.engine.repogit import _read_scene_work_branch
            _scene_wb = (_read_scene_work_branch(
                repo_key, issue_id,
                scene_id=str(env_extra.get("GRAPE_SCENE_ID") or "")) or "").strip()
        except Exception as _b_e:  # noqa: BLE001 - 场景读取失败按未声明处理
            log.debug(f"Pipeline env ({where or '-'}): scene work branch lookup "
                      f"failed repo={repo_key}: {_b_e}")
    _payload = evt.get("payload") if isinstance(evt, dict) else {}
    if not isinstance(_payload, dict):
        _payload = {}
    try:
        from src.kernel.sha_snapshot import target_base_ref_from_payload
        _target_ref = (str(env_extra.get("GRAPE_TARGET_BASE_REF") or "").strip()
                       or target_base_ref_from_payload(_payload))
    except Exception:  # noqa: BLE001 - 引用解析失败按未声明处理
        _target_ref = str(env_extra.get("GRAPE_TARGET_BASE_REF") or "").strip()
    try:
        _resolution = resolve_dispatch_baseline(
            delivery_ref=_scene_wb,
            work_branch=str(env_extra.get("GRAPE_WORK_BRANCH") or ""),
            target_base_ref=_target_ref,
            resolved_sha=str(env_extra.get("GRAPE_TARGET_BASE_SHA") or ""),
            sha_source=str(env_extra.get("GRAPE_TARGET_BASE_SHA_SOURCE") or ""),
            sha_error=str(env_extra.get("GRAPE_TARGET_BASE_SHA_ERROR") or ""))
    except Exception as _r_e:  # noqa: BLE001 - 解析失败不阻断 env 组装
        log.warning(f"Pipeline env ({where or '-'}): baseline resolve failed "
                    f"repo={repo_key or '-'}: {_r_e}")
        return
    env_extra["GRAPE_BASELINE_REASON"] = _resolution.get(ANNOTATION_REASON_FIELD, "")
    env_extra["GRAPE_BASELINE_SOURCE"] = _resolution.get(ANNOTATION_SOURCE_FIELD, "")
    env_extra["GRAPE_BASELINE_PRIORITY"] = _resolution.get(ANNOTATION_PRIORITY_FIELD, "")
    env_extra["GRAPE_BASELINE_RESOLVED_REF"] = str(
        _resolution.get("target_base_ref") or "")
    env_extra["GRAPE_BASELINE_CONFLICT"] = (
        "1" if _resolution.get(ANNOTATION_CONFLICT_FIELD) else "")
    try:
        env_extra["GRAPE_BASELINE_VALUES"] = json.dumps(
            _resolution.get(ANNOTATION_VALUES_FIELD) or {}, ensure_ascii=False)
    except Exception:  # noqa: BLE001 - 序列化失败只丢标注细节，不阻断
        pass
    _resolved_ref = env_extra["GRAPE_BASELINE_RESOLVED_REF"]
    _injected = str(env_extra.get("GRAPE_WORK_BRANCH") or "").strip()
    if _resolved_ref:
        # 收敛到唯一确定性基线；基线有值后缺失/故障标记不再成立，必须同步清掉。
        _set_work_branch_env(env_extra, _resolved_ref)
    if _resolved_ref and not _target_ref:
        env_extra["GRAPE_TARGET_BASE_REF"] = _resolved_ref
    _reason = _resolution.get(ANNOTATION_REASON_FIELD)
    if _reason in ("baseline_conflict", "baseline_undeclared"):
        log.warning(
            "DISPATCH_BASELINE_%s repo=%s seq=%s agent=%s resolved=%s "
            "delivery=%s work=%s target_base_ref=%s sha=%s error=%s",
            str(_reason or "-").upper(),
            repo_key or "-", (evt or {}).get("seq", "-") or "-",
            agent_type or "-", _resolved_ref or "-",
            _scene_wb or "-", _injected or "-", _target_ref or "-",
            str(env_extra.get("GRAPE_TARGET_BASE_SHA") or "-")[:12],
            _resolution.get("target_base_sha_error") or "-")
    elif _reason != REASON_ALIGNED:
        log.debug(
            "DISPATCH_BASELINE_%s repo=%s resolved=%s error=%s",
            str(_reason or "-").upper(), repo_key or "-", _resolved_ref or "-",
            _resolution.get("target_base_sha_error") or "-")


# Issue #5317：QA 任务执行的仓库脚本（如 `scripts/check-all.sh`）按 `GRAPE_PYTHON`
# → 部署 venv → 仓内 `.venv` → `$HOME/grape/.venv` → `python3` 挑选可
# `import fastapi` 的解释器。部署默认 python3 为 3.9，缺依赖时会把环境问题
# 误判成代码回归，故派发 qa 任务时显式注入部署 venv 解释器路径。
DEFAULT_TASK_PYTHON = "/opt/grape/.venv/bin/python"


def _resolve_task_python() -> str:
    """qa 任务门禁解释器：`GRAPE_TASK_PYTHON` → `GRAPE_PYTHON` → 部署默认 venv。"""
    for _key in ("GRAPE_TASK_PYTHON", "GRAPE_PYTHON"):
        _val = (os.environ.get(_key) or "").strip()
        if _val:
            return _val
    return DEFAULT_TASK_PYTHON


def _inject_task_python_env(env_extra: dict, agent_type: str = "") -> None:
    """向 qa 任务 env 注入 GRAPE_PYTHON（Issue #5317，不覆盖显式值）。

    仅 qa 任务需要解释器口径（静态取证脚本 / CI 复算用），避免影响其它 agent 的 env 契约。
    Issue #6890：派发侧只注入候选路径，存在性/可执行性由执行侧 ``validate_task_interpreter``
    在真正运行任务的主机上校验——派发主机与 worker/沙箱不一定是同一台，按派发主机判定会
    误回退到沙箱里不存在的路径。
    """
    if str(agent_type or "").strip().lower() != "qa":
        return
    from src.domains.runtime.pipeline.dispatch_env_declaration import (
        append_dispatch_env_audit,
        runtime_interpreter_record,
    )
    _py = (env_extra.get("GRAPE_PYTHON") or "").strip() or _resolve_task_python()
    if not _py:
        return
    env_extra.setdefault("GRAPE_PYTHON", _py)
    append_dispatch_env_audit(env_extra, runtime_interpreter_record(interpreter=_py))


def _pr_num_for_evt(evt: dict) -> str:
    """事件维度的 PR 号（Issue #3375）：统一走 _extract_pr_number 解析链。

    供 get_agent_workdir / repogit worktree 等按 PR 维度隔离的调用点使用；
    非 PR 事件返回空串（行为不变）。
    """
    evt = evt or {}
    payload = _as_payload_dict(evt.get("payload") or {})
    event_type = str(evt.get("type") or evt.get("event_type") or "")
    return _extract_pr_number(evt, payload, event_type)[0]


def _prefetch_pr_scope(evt: dict, repo_key: str) -> None:
    """note_hook_pr 事件构建期预取 PR 作用域（Issue #3375）。

    写入 evt["_pr_number"] 与 evt["_pr_diff_files"]，供 prompt_builder 输出
    「本次 PR + 本次 diff 文件清单 + 禁止引用非本次 diff」声明，避免 prompt 构建时
    再同步发起网络调用（延迟压到事件接入期）。

    payload 自带归一化 files 时直接复用；否则调 provider /pulls/<n>/files 兜底。
    fail-open：取不到清单只记录空列表并告警，不阻断事件流水线。
    """
    if str(evt.get("type") or "") != "note_hook_pr":
        return
    payload = _as_payload_dict(evt.get("payload") or {})
    pr_num = _pr_num_for_evt(evt)
    if pr_num:
        evt["_pr_number"] = pr_num
        # Issue #6880：Note Hook 载荷不含 head sha，而派发去重键需要它。在这里预取一次
        # PR head 并缓存（evt["_pr_sub_head_sha"]），使 note 事件与伴生 MR 事件按同一
        # head 建键；取不到保持空串，闸门按无键放行。
        if not resolve_pr_head_sha(evt):
            try:
                from src.domains.runtime.vcs.api_client import create_client
                _tok = _get_repo_api_token(repo_key)
                if _tok:
                    _pr_detail = create_client(repo_key, _tok).get_pr(int(pr_num))
                    if isinstance(_pr_detail, dict) and "error" not in _pr_detail:
                        _head_sha = str((_pr_detail.get("head") or {}).get("sha")
                                        or _pr_detail.get("sha") or "").strip()
                        if _head_sha:
                            evt["_pr_sub_head_sha"] = _head_sha
                        from src.domains.runtime.vcs.pr_resync import remember_pull_context
                        remember_pull_context(repo_key, pr_num, _pr_detail)
            except Exception as _hs_e:  # noqa: BLE001 - head 预取失败不阻断事件处理
                log.warning(f"Pipeline: note_hook_pr head sha prefetch failed "
                            f"(repo={repo_key}, pr=#{pr_num}): {_hs_e}")
    files: dict = {}
    try:
        from src.domains.runtime.vcs.event_types import normalize_files, has_file_changes
        from src.domains.runtime.vcs.files_enrich import fetch_files_via_api
        files = normalize_files(payload)
        if not has_file_changes(files) and pr_num:
            token = _get_repo_api_token(repo_key)
            raw = fetch_files_via_api(evt.get("source") or "", payload, repo_key, token,
                                     pr_number=pr_num)
            files = normalize_files(raw)
        paths: list = []
        for bucket in ("added", "modified", "deleted"):
            for item in files.get(bucket) or []:
                _p = item.get("path") if isinstance(item, dict) else item
                if _p and _p not in paths:
                    paths.append(_p)
        evt["_pr_diff_files"] = paths
        evt["_pr_diff_truncated"] = bool(files.get("truncated"))
        if paths:
            log.info(f"Pipeline: note_hook_pr PR #{pr_num or '-'} diff files prefetched: {len(paths)}")
        else:
            log.warning(f"Pipeline: note_hook_pr PR #{pr_num or '-'} diff files unavailable "
                        f"(repo={repo_key}); scope declared without file list")
    except Exception as e:
        evt.setdefault("_pr_diff_files", [])
        log.warning(f"Pipeline: note_hook_pr diff prefetch failed (repo={repo_key}): {e}")


def _issue_description_text(payload: dict) -> str:
    """issue_edit 读侧统一取正文：description → issue.body → changes.body.from|to。

    GitCode/GitLab 在 object_attributes.description；GitHub 在 issue.body / changes.body；
    Gitee 正文编辑两者皆可能缺，故按序回退。空值返回空串。
    """
    if not isinstance(payload, dict):
        return ""
    # D2/D3（Issue #5302）：归一化已产出 canonical_body，守卫优先读它。
    canonical_body = payload.get("_canonical_body")
    if canonical_body:
        return str(canonical_body)
    oa = payload.get("object_attributes")
    if isinstance(oa, dict):
        desc = oa.get("description")
        if desc:
            return str(desc)
    issue = payload.get("issue")
    if isinstance(issue, dict):
        body = issue.get("body")
        if body:
            return str(body)
    changes = payload.get("changes")
    if isinstance(changes, dict):
        body_change = changes.get("body")
        if isinstance(body_change, dict):
            for key in ("from", "to"):
                value = body_change.get(key)
                if value:
                    return str(value)
    return ""


def resolve_issue_id(payload: dict) -> str:
    """从事件 payload 提取 Issue 编号。

    注意：PR 事件不返回 PR 号（其 object_attributes.iid 是 PR 号，会误当 issue_id）；
    PR 事件的真实关联 Issue 用 resolve_pr_issue_id（分支/标题/正文/关联端点）。

    Issue #89 修复：Issue Hook payload 可能含 issues 交叉引用键（父任务），
    旧逻辑先查 issues 列表 → 返回父任务编号而非当前 Issue。
    修正：非 PR 事件优先查 object_attributes。
    Issue #6944：`issues` 列表混有正文背景引用，不再作为 Issue 号来源。
    """
    if not isinstance(payload, dict):
        return ""
    # A2A payload 用 issue_number 字段
    num = payload.get("issue_number", "")
    if num:
        return _norm_issue_id(num)
    # D2/D3（Issue #5302）：对象族由归一化 canonical 出口判定（GitHub issue.pull_request /
    # GitLab noteable_type / GitCode noteable_type）。PR 讨论的 issue.number 是 PR 号。
    _family = payload.get("_canonical_object_family")
    # Issue 类事件（issue_comment 等）顶层 issue 对象。
    # GitHub PR 讨论的 issue.number 是 PR 号，不是 Issue 号（Issue #5302 A4）。
    obj = payload.get("issue", {})
    if isinstance(obj, dict):
        if _family != "pr" and not obj.get("pull_request"):
            # GitCode Note Hook 把 issue 号放在 issue.iid，同时把 issue.number 显式写成 null；
            # 键存在时 dict.get 返回 None 而不是默认值，编号会读空（Issue #6570）。
            num = obj.get("number") or obj.get("iid") or ""
            if num:
                return _norm_issue_id(num)
    # Issue #89: 非 PR 事件优先查 object_attributes（当前 Issue 编号）
    # 旧逻辑先查 issues 列表 → 对含交叉引用的 Issue Hook 返回父任务编号
    _is_pr = _is_pr_payload(payload)
    if not _is_pr:
        obj = payload.get("object_attributes", {})
        if isinstance(obj, dict):
            num = obj.get("number") or obj.get("iid") or obj.get("noteable_iid") or ""
            if num:
                return _norm_issue_id(num)
    # PR 事件的 object_attributes 不查（其 iid 是 PR 号，会误当 issue_id）
    # Issue #6944：issues 列表（混有正文背景引用）不再作为 Issue 号来源
    return ""


def _comment_issue_ident(payload: dict) -> str:
    """评论事件的 issue 编号（单一口径）。

    GitCode Note Hook 把 issue 号只放在 ``issue.iid``（object_attributes 的 iid/number/
    noteable_iid 与 issue.number 全为空），手写字段链会读成空串。走 ``resolve_issue_id``
    让评论指令与主路由共用同一套编号解析。
    """
    try:
        return str(resolve_issue_id(payload) or "").lstrip("#")
    except Exception:
        return ""


def _pr_body_commit_texts(obj: dict, pr_obj: dict, payload: dict) -> list:
    """PR 正文与 commit message 文本（声明式关联引用的证据来源）。"""
    texts = []
    for source in (obj, pr_obj):
        if not isinstance(source, dict):
            continue
        for key in ("description", "body"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                texts.append(value)
    if isinstance(obj, dict) and isinstance(obj.get("last_commit"), dict):
        last = obj["last_commit"]
        for key in ("message", "title"):
            value = last.get(key)
            if isinstance(value, str) and value.strip():
                texts.append(value)
    commits = payload.get("commits") if isinstance(payload, dict) else None
    if isinstance(commits, list):
        for commit in commits:
            if not isinstance(commit, dict):
                continue
            for key in ("message", "title"):
                value = commit.get(key)
                if isinstance(value, str) and value.strip():
                    texts.append(value)
    return texts


def _declarative_issue_refs(texts, exclude_num: str = "") -> list:
    """声明式关联引用（fixes/closes/关联 #N）中的唯一编号集合。

    只看声明式写法：`参照/参见 #N` 这类背景引用不进入关联集合。
    """
    from src.domains.runtime.vcs.issue_ref_filter import extract_declarative_issue_nums

    _excl = str(exclude_num or "").strip().lstrip("#")
    _exclude_n = int(_excl) if _excl.isdigit() else None
    refs = []
    for text in texts or ():
        for number in extract_declarative_issue_nums(str(text or "")):
            if _exclude_n is not None and number == _exclude_n:
                continue
            norm = _norm_issue_id(number)
            if norm and norm not in refs:
                refs.append(norm)
    return refs


def _pr_title_issue_candidates(title: str, pr_self_num: str) -> list[str]:
    """标题里的显式关联 Issue 号（声明式关键字 + ``/issues/N`` 链接）。

    声明式 ``#N`` 与 PR 自身同号视为自引用；``/issues/N`` 链接才是显式关联。
    """
    import re
    from src.domains.runtime.vcs.issue_ref_filter import extract_explicit_issue_nums

    out: list[str] = []
    for n in extract_explicit_issue_nums(title):
        if str(n) == pr_self_num and not re.search(rf"/issues/{n}(?!\d)", title):
            continue
        out.append(f"#{n}")
    return out


def _structured_pr_issue_refs(payload: dict) -> list[str]:
    """平台结构化关联的 Issue 号集合：``inner_issue_nums``、关系列表、源分支
    ``issue-N`` 取并集（不读正文/标题文本）。

    GitCode ``inner_issue_nums`` 是创建时 ``related_issue_nums`` 的落地形态，创建侧只把
    显式关联与声明式引用（fixes/closes/关联 #N）登记进来（Issue #7267）；源分支
    ``issue-N`` 同属结构化 head 信息。两者指向不同 Issue 即歧义，交给唯一性判定
    fail-closed，不按来源短路（Issue #6615/#7267）。PR 正文与标题里的 ``#N`` 只是文本
    引用，不进入本集合。

    结构化关联即使与 PR 自身同号也保留：Issue 与 PR 编号空间独立，同号是真实关联，
    不按自引用剔除（Issue #6615）。
    """
    out: list[str] = []
    if not isinstance(payload, dict):
        return out

    def _add(value):
        norm = _norm_issue_id(value)
        if norm and norm not in out:
            out.append(norm)

    def _add_container(value):
        if isinstance(value, list):
            for item in value:
                _add(item.get("number", item.get("iid")) if isinstance(item, dict) else item)
        elif isinstance(value, dict):
            _add(value.get("number", value.get("iid")))
        elif isinstance(value, str) and "#" in value:
            for match in re.finditer(r"#(\d+)", value):
                _add(match.group(1))

    holders = [payload, payload.get("object_attributes"),
               payload.get("pull_request"), payload.get("merge_request")]
    for holder in holders:
        if not isinstance(holder, dict):
            continue
        inner = holder.get("inner_issue_nums")
        # CS1-14 跨模块：inner_issue_nums 解析复用 issue_ref_filter.parse_inner_issue_nums
        from src.domains.runtime.vcs.issue_ref_filter import parse_inner_issue_nums
        for _num in parse_inner_issue_nums(inner):
            _add(str(_num))
        # GitCode 的写入字段 close_related_issue 是布尔开关；只有关系容器/带编号的
        # 文本才是关联证据，裸整数 0/1 不当 Issue 号，避免同号误绑。
        _add_container(holder.get("close_related_issue"))
        for key in ("closing_issues", "closes_issues", "linked_issues"):
            _add_container(holder.get(key))
        branch = holder.get("source_branch") or ""
        if not branch and isinstance(holder.get("head"), dict):
            branch = (holder.get("head") or {}).get("ref") or ""
        for match in re.finditer(r"issue[-_](\d+)", str(branch), re.IGNORECASE):
            _add(match.group(1))
    return out


def _merge_issue_candidates(*sources) -> list[str]:
    """候选集合并集去重，保持首次出现顺序。"""
    out: list[str] = []
    for source in sources:
        for num in source:
            if num not in out:
                out.append(num)
    return out


def _title_issue_candidate(title: str, issues, pr_self_num: str, *,
                           source: str, repo_key: str = "",
                           pr_number: str = "") -> str | None:
    """标题显式关联与 issues 列表的唯一候选。

    无标题显式关联返回 ``None``（继续后续回退）；唯一命中返回归一编号；多候选
    冲突记录告警并返回空串（fail-closed）。
    """
    title_candidates = _pr_title_issue_candidates(title, pr_self_num)
    if not title_candidates:
        return None
    combined = _merge_issue_candidates(
        title_candidates,
        _linked_issue_candidates(issues, exclude_num=pr_self_num))
    if len(combined) == 1:
        normed = _norm_issue_id(combined[0])
        log.info(f"Pipeline: {source} linked Issue from title/issues "
                 f"repo={repo_key or '-'} pr_number={pr_number or '-'} issue={normed}")
        return normed
    log.warning(f"Pipeline: {source} title/issues conflict, not adopted "
                f"(repo={repo_key or '-'} pr_number={pr_number or '-'} "
                f"candidates={','.join(combined)} reason=multiple_candidates)")
    return ""


def _sole_structured_pr_issue(payload: dict, *, source: str, repo_key: str = "",
                              pr_number: str = "",
                              reason_out: dict | None = None) -> str | None:
    """结构化关联的唯一 Issue；``None`` = 无结构化关联，``""`` = 多候选歧义。

    ``reason_out`` 非空时写入 ``reason``，供派发侧区分「无关联」与「多候选」。
    """
    refs = _structured_pr_issue_refs(payload)
    if len(refs) == 1:
        log.info(f"Pipeline: PR linked Issue from {source} structured link "
                 f"repo={repo_key or '-'} pr_number={pr_number or '-'} issue={refs[0]}")
        return refs[0]
    if len(refs) > 1:
        if reason_out is not None:
            reason_out["reason"] = "multiple_candidates"
        log.warning(f"Pipeline: PR {source} has multiple structured Issue links, "
                    f"not adopted (repo={repo_key or '-'} pr_number={pr_number or '-'} "
                    f"candidates={','.join(refs)} reason=multiple_candidates)")
        return ""
    return None


def resolve_pr_issue_id(payload: dict, api_token: str = "", repo_key: str = "",
                        reason_out: dict | None = None) -> str:
    """从 PR 事件 payload 解析关联的 Issue 编号（只采用可确证信号）。

    证据链（Issue #7267 / #6944 收紧）：
    0. 平台结构化关联（close_related_issue / inner_issue_nums / closing/linked
       关系列表）：唯一命中采用，多候选 fail-closed——正文 #N 只作提示
    1. 分支名 issue-N（开发分支即闭环目标）
    2. PR 标题显式关联（声明式关键字与 /issues/N 链接；跳过 PR 自引用，Issue #252）
    3. PR 正文/commit 声明式引用（唯一命中；任意 #N 不参与）
    4. PR 详情 API：结构化关联 → head.ref 分支 → title → 正文/commit 声明式引用
    5. 平台关联端点 `pr_linked_issues`：仅唯一命中时采用

    无分支信号时，标题与 ``payload.issues`` 给出的号不一致即 fail-closed 返回空
    （并留可观测日志），不再取「编号最大」猜测；仅在无任何显式信号时把
    ``payload.issues`` / 详情 ``issues`` 当正文背景引用，不单独采用（Issue #6944）。
    ``/pulls/N``、``/merge_requests/N`` 属 PR 编号空间，永不计入 Issue 关联。
    Issue #252: 编号与 PR 自身相同时跳过自引用。
    Issue #680: 出口统一过 _norm_issue_id（修 ##274 双井号拼接缺陷）。
    """
    import re

    if not isinstance(payload, dict):
        return ""

    # PR 自身编号（用于自引用检测）
    _obj = payload.get("object_attributes", {})
    obj = _obj if isinstance(_obj, dict) else {}
    _pr = payload.get("pull_request", {}) or payload.get("merge_request", {})
    pr_obj = _pr if isinstance(_pr, dict) else {}
    _pr_self_num = str(obj.get("iid", obj.get("number", "")) or pr_obj.get("number", "") or pr_obj.get("iid", "")).lstrip("#")
    # Issue #5468 A：Note Hook 的 object_attributes.iid 是评论自身 id，PR 号在 noteable_iid；
    # GitCode 的评论载荷连 noteable_iid 都不填，只剩 merge_request.iid 可用。
    _is_note_hook = _noteable_type(payload) in ("mergerequest", "merge_request")
    if _is_note_hook:
        _note_pr = str(obj.get("noteable_iid", "") or pr_obj.get("iid", "") or "").lstrip("#")
        if _note_pr:
            _pr_self_num = _note_pr

    # 0. 平台结构化关联（Issue #7267）：唯一命中即绑定，多候选 fail-closed。
    # 正文里的任意 #N 只作提示，不参与绑定；结构化关联优先于任何文本信号。
    _structured = _sole_structured_pr_issue(
        payload, source="payload", repo_key=repo_key, pr_number=_pr_self_num,
        reason_out=reason_out)
    if _structured is not None:
        return _structured

    # 1. 分支名 issue-N（Issue #680 强信号）
    # GitCode 把分支放在 merge_request.source_branch（评论载荷的 object_attributes 无此键），
    # 只读 object_attributes/head.ref 会让分支信号整段失效。
    branch = obj.get("source_branch", "") or obj.get("ref", "")
    if not branch and isinstance(pr_obj.get("head"), dict):
        branch = (pr_obj.get("head") or {}).get("ref", "")
    if not branch:
        branch = pr_obj.get("source_branch", "")
    m = re.search(r'issue[-_](\d+)', str(branch))
    if m and m.group(1) != "0":
        branch_id = f"#{m.group(1)}"
        # Issue #7145：分支优先是既有设计（#680），其它显式来源给出不同号时留冲突告警。
        _branch_others = _merge_issue_candidates(
            _pr_title_issue_candidates(
                str(obj.get("title", "") or pr_obj.get("title", "") or ""), _pr_self_num),
            _linked_issue_candidates(payload.get("issues"), exclude_num=_pr_self_num))
        if any(num != branch_id for num in _branch_others):
            log.warning(f"pr issue ref conflict, branch wins: "
                        f"pr={_pr_self_num or '?'} branch={branch_id} others={_branch_others}")
        return branch_id

    # 2. 标题显式关联（Issue #7145：只认声明式关键字与 /issues/N 链接，裸 #N 不计入）。
    #    无分支信号时，标题与 ``payload.issues`` 显式列表给出不同号即 fail-closed。
    title = obj.get("title", "") or pr_obj.get("title", "")
    _title_issue = _title_issue_candidate(
        title, payload.get("issues"), _pr_self_num, source="PR",
        repo_key=repo_key or "", pr_number=_pr_self_num or "")
    if _title_issue is not None:
        return _title_issue

    # 3. 正文/commit 声明式引用（唯一命中才采用）
    refs = _declarative_issue_refs(
        _pr_body_commit_texts(obj, pr_obj, payload), exclude_num=_pr_self_num)
    if len(refs) == 1:
        log.info(f"Pipeline: PR linked Issue from body/commit reference "
                 f"repo={repo_key or '-'} pr_number={_pr_self_num or '-'} issue={refs[0]}")
        return refs[0]
    if len(refs) > 1:
        if reason_out is not None:
            reason_out["reason"] = "multiple_candidates"
        log.warning(f"Pipeline: PR body/commit has multiple Issue references, not adopted "
                    f"(repo={repo_key or '-'} pr_number={_pr_self_num or '-'} "
                    f"candidates={','.join(refs)} reason=multiple_candidates)")

    # payload.issues 只是正文背景引用（含被引用旧单），不参与关联判定，可观测即止
    _payload_candidates = _linked_issue_candidates(
        payload.get("issues"), exclude_num=_pr_self_num)
    if _payload_candidates:
        log.warning(f"Pipeline: PR payload issues are background references, not adopted "
                    f"(repo={repo_key or '-'} pr_number={_pr_self_num or '-'} "
                    f"candidates={','.join(_payload_candidates)} reason=background_reference)")

    # 4. 同步调 PR 详情 API（同规则：head.ref 分支 → 标题 → 正文 → 关联端点）
    # GitCode 的 MR 载荷把号放在 merge_request.iid，评论载荷 object_attributes 连
    # noteable_iid 都为空——缺这一档回退，API 兜底会因取不到 PR 号而完全不触发。
    pr_number = obj.get("iid", obj.get("number", "")) or pr_obj.get("number", "") or pr_obj.get("iid", "")
    if _is_note_hook:
        pr_number = obj.get("noteable_iid", "") or pr_number
    if pr_number and api_token:
        # Issue #3397：repository.full_name（VCS 实际路径）优先，project 路径回退
        repo = payload.get("repository", {})
        repo_path = repo.get("full_name", "") if isinstance(repo, dict) else ""
        if not repo_path:
            repo_path = payload.get("project", {}).get("path_with_namespace", "") if isinstance(payload.get("project"), dict) else ""
        if repo_path and "/" in repo_path:
            try:
                # D31/S51：卡驱动（VcsApiClient.get_pr，URL/鉴权按平台卡），
                # api.github.com / gitcode.com/api/v5 双平台硬编码消除
                from src.domains.runtime.vcs.api_client import create_client
                _c = create_client(repo_key or repo_path, api_token)
                try:
                    data = _c.get_pr(pr_number)
                except Exception as _detail_e:  # noqa: BLE001 - 详情失败仍尝试关联端点
                    log.warning(f"Pipeline: PR detail fetch failed, fallback to linked endpoint "
                                f"(repo={repo_key or repo_path} pr_number={_pr_self_num or pr_number} "
                                f"error={_detail_e})")
                    data = {}
                if not isinstance(data, dict) or "error" in data:
                    # 详情取数失败不跳过关联端点：唯一关联信号可能只在该端点（Issue #6944）。
                    data = {}
                # 4.0 结构化关联优先（Issue #7267）：inner_issue_nums / 关系列表。
                _structured = _sole_structured_pr_issue(
                    data, source="PR detail", repo_key=repo_key or repo_path,
                    pr_number=_pr_self_num or pr_number, reason_out=reason_out)
                if _structured is not None:
                    return _structured
                # 4.1 head.ref 分支名 issue-N（同规则优先）
                head = data.get("head", {}) or {}
                m = re.search(r'issue[-_](\d+)', str(head.get("ref", "")))
                _api_branch = f"#{m.group(1)}" if m and m.group(1) != "0" else ""
                # 4.2 标题同规则显式关联（Issue #7145：裸 #N 不计入）
                _api_title = str(data.get("title", ""))
                _api_title_nums = _pr_title_issue_candidates(_api_title, _pr_self_num)
                _api_issues = _linked_issue_candidates(
                    data.get("issues"), exclude_num=_pr_self_num)
                if _api_branch:
                    # 分支号先返回，其它来源只用于冲突告警；此处不读关联端点，
                    # 避免端点缺方法/抛异常冒泡到外层 except 吞掉已解析的分支号（Issue #7145）。
                    _api_others = _merge_issue_candidates(_api_title_nums, _api_issues)
                    if any(num != _api_branch for num in _api_others):
                        log.warning(f"pr issue ref conflict, branch wins: "
                                    f"pr={_pr_self_num or pr_number} "
                                    f"branch={_api_branch} others={_api_others}")
                    return _api_branch
                _api_title_issue = _title_issue_candidate(
                    _api_title, data.get("issues"), _pr_self_num, source="PR detail",
                    repo_key=repo_key or repo_path,
                    pr_number=_pr_self_num or pr_number)
                if _api_title_issue is not None:
                    return _api_title_issue
                # 4.3 正文/commit 声明式引用（唯一命中）
                _detail_refs = _declarative_issue_refs(
                    _pr_body_commit_texts(data, data, data),
                    exclude_num=_pr_self_num)
                if len(_detail_refs) == 1:
                    return _detail_refs[0]
                if len(_detail_refs) > 1:
                    if reason_out is not None:
                        reason_out["reason"] = "multiple_candidates"
                    log.warning(f"Pipeline: PR detail body has multiple Issue references, "
                                f"not adopted (repo={repo_key or repo_path} "
                                f"pr_number={_pr_self_num or pr_number} "
                                f"candidates={','.join(_detail_refs)} "
                                f"reason=multiple_candidates)")
                # 4.4 PR 详情 issues 同为背景引用，不参与关联判定
                _detail_candidates = _linked_issue_candidates(
                    data.get("issues"), exclude_num=_pr_self_num)
                if _detail_candidates:
                    log.warning(f"Pipeline: PR detail issues are background references, "
                                f"not adopted (repo={repo_key or repo_path} "
                                f"pr_number={_pr_self_num or pr_number} "
                                f"candidates={','.join(_detail_candidates)} "
                                f"reason=background_reference)")
                # 4.5 平台关联端点：载荷/详情不回显关联时，关联数据只在这条端点
                # （GitCode /pulls/{n}/issues）。仅唯一命中采用；多候选无法区分。
                _linked_items = _c.pr_linked_issues(pr_number)
                _linked = _linked_issue_candidates(
                    _linked_items, exclude_num=_pr_self_num)
                if len(_linked) == 1:
                    return _linked[0]
                if len(_linked) > 1:
                    if reason_out is not None:
                        reason_out["reason"] = "multiple_candidates"
                    log.warning(f"Pipeline: PR linked-issue endpoint returns multiple "
                                f"candidates, not adopted (repo={repo_key or repo_path} "
                                f"pr_number={_pr_self_num or pr_number} "
                                f"candidates={','.join(_linked)} "
                                f"reason=multiple_candidates)")
            except Exception:
                return ""
    return ""


def _explicit_closing_issue_numbers(payload: dict) -> list[str]:
    """平台载荷里显式声明的 closing/linked Issue 编号（Issue #6880）。

    只读关系字段（closing_issues / closes_issues / linked_issues），不读 body 正文，
    也不读 PR 载荷的 ``issues`` 交叉引用列表——后者含正文背景引用编号。
    """
    out: list[str] = []
    if not isinstance(payload, dict):
        return out
    holders = [payload, payload.get("object_attributes"),
               payload.get("pull_request"), payload.get("merge_request")]
    for holder in holders:
        if not isinstance(holder, dict):
            continue
        for key in ("closing_issues", "closes_issues", "linked_issues"):
            items = holder.get(key)
            if not isinstance(items, list):
                continue
            for it in items:
                num = it.get("number", it.get("iid")) if isinstance(it, dict) else it
                norm = _norm_issue_id(num)
                if norm and norm not in out:
                    out.append(norm)
    return out


def _merged_issue_exists(repo_key: str, issue_number, client=None) -> bool:
    """merged 归因的 Issue 存在性校验（Issue #6880）。

    API 明确返回实体即存在；API 失败/不支持时退回本地 Issue 卡片行。两者都取不到
    视为不存在——不把正文里提到的编号当真实 Issue。
    """
    ident = str(issue_number or "").strip().lstrip("#")
    if not is_native_issue_ident(ident):
        return False
    if client is not None:
        try:
            numeric = int(ident)
        except (TypeError, ValueError):
            numeric = 0
        if numeric > 0:
            try:
                resp = client.get_issue(numeric)
                if isinstance(resp, dict) and "error" not in resp:
                    return True
            except Exception as e:  # noqa: BLE001 - API 失败退回本地卡片核对
                log.warning(f"Pipeline: merged issue existence API check failed "
                            f"issue=#{ident}: {e}")
    try:
        from src.domains.runtime.pr_issue_auto_close import _issue_exists
        if _issue_exists(repo_key, ident):
            return True
    except Exception:  # noqa: BLE001 - 卡片读失败继续其它本地证据
        pass
    # 平台已为该编号维护 issue_state（外部建单/尚未建卡）同样视为真实 Issue。
    try:
        from src.kernel.owner_db import db_pair
        _db, _lock = db_pair("runtime")
        with _lock:
            _c = _db.cursor()
            _c.execute(
                "SELECT 1 FROM issue_state WHERE repo_key=? AND issue_id IN (?, ?) LIMIT 1",
                (repo_key, f"#{ident}", ident))
            if _c.fetchone():
                return True
    except Exception:  # noqa: BLE001 - 本地读失败按不存在处理（宁可不派不误派）
        pass
    return False


def resolve_merged_issue_id(payload: dict, repo_key: str = "",
                            api_token: str = "") -> str:
    """``pull_request_merged`` 专用归因（Issue #6880）：显式关联优先，禁读正文。

    显式关联来源（按优先级）：
    1. 载荷 closing_issues / closes_issues / linked_issues 字段；
    2. PR 关联端点 ``pr_linked_issues``（GitLab closes_issues / GitCode pulls/issues）；
    3. 建 PR 时登记的自动关闭关联（``grape_t_pr_issue_auto_close``）。

    显式关联都取不到时退回**结构化字段**（开发分支 issue-N / PR 标题 #N）——二者是
    本仓 coding PR 的常规关联方式，仍逐个校验 Issue 存在。**不**读 PR body 正文，也不读
    载荷 ``issues`` 交叉引用列表：正文背景引用会把合入事件归到与 PR 无关的 Issue
    （实证 #39802）。任一候选都校验 Issue 真实存在；全部落空返回空串，由调用方记录不派发。
    """
    if not isinstance(payload, dict):
        return ""
    obj = payload.get("object_attributes", {}) or {}
    pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
    _self = str(obj.get("iid") or obj.get("number")
                or pr_obj.get("number") or "").strip().lstrip("#")

    cands: list[str] = []

    def _add(value):
        # 关系来源（closing/linked 列表、自动关闭登记）里的编号都是 Issue；
        # 不与 PR 自身编号做数值排除——本仓 PR 与 Issue 常用同号（#6141 形态）。
        norm = _norm_issue_id(value)
        if norm and norm not in cands:
            cands.append(norm)

    for num in _explicit_closing_issue_numbers(payload):
        _add(num)

    pr_number = str(obj.get("iid") or obj.get("number")
                    or pr_obj.get("number") or "").strip().lstrip("#")
    if pr_number and repo_key:
        try:
            from src.domains.runtime.pr_issue_auto_close import registered_issue_numbers
            for num in registered_issue_numbers(repo_key, pr_number):
                _add(num)
        except Exception as e:  # noqa: BLE001 - 登记读失败不阻断其它显式来源
            log.warning(f"Pipeline: merged registered-issue read failed "
                        f"repo={repo_key} pr=#{pr_number}: {e}")

    client = None
    if pr_number and api_token:
        try:
            from src.domains.runtime.vcs.api_client import create_client
            client = create_client(repo_key, api_token)
            for it in client.pr_linked_issues(int(pr_number)) or []:
                _add(it.get("number", it.get("iid")) if isinstance(it, dict) else it)
        except Exception as e:  # noqa: BLE001 - 端点不支持/失败退回本地登记
            log.info(f"Pipeline: merged linked-issue API unavailable "
                     f"repo={repo_key} pr=#{pr_number}: {e}")
            client = None

    valid: list[str] = []
    for num in cands:
        if _merged_issue_exists(repo_key, num, client):
            valid.append(num)
        else:
            log.info(f"Pipeline: merged association rejected — issue {num} not found "
                     f"(repo={repo_key} pr=#{pr_number or '-'})")
    if valid:
        return max(valid, key=lambda n: int(n.lstrip("#")) if n.lstrip("#").isdigit() else 0)

    # 无显式关联时退回**结构化字段**：开发分支 issue-N / PR 标题 #N。二者都不是
    # body 文本，且是本仓 coding PR 的常规关联方式；仍排除载荷 issues 交叉引用列表
    # （正文背景引用的主要污染源）并逐个校验 Issue 存在。
    # Issue #7145：合入归因沿用既有裸号口径（如 `PR for #282` 仍归 #282），Spec 的
    # 显式信号收紧只作用于 PR 事件路由取号，不改变合入归因来源。
    import re as _re
    _branch = str(obj.get("source_branch", "") or "")
    if not _branch and isinstance(pr_obj.get("head"), dict):
        _branch = str((pr_obj.get("head") or {}).get("ref", "") or "")
    _title = str(obj.get("title", "") or pr_obj.get("title", "") or "")
    _structured: list[str] = []
    _m = _re.search(r"issue[-_](\d+)", _branch)
    if _m and _m.group(1) != "0":
        _structured.append(f"#{_m.group(1)}")
    if _title:
        from src.api.event_store import (
            _extract_issue_id_from_link as _mrg_issue_link,
            _extract_entity_type_from_text as _mrg_entity_text)
        _title_issue = _mrg_issue_link(_title)
        if not _title_issue:
            _bare = _re.search(r"#(\d+)", _title)
            if _bare and _bare.group(1) != "0":
                _title_issue = f"#{_bare.group(1)}"
        if _title_issue:
            _num = _title_issue.lstrip("#")
            _is_self_ref = (_mrg_entity_text(_title) == "pull_request"
                            and _self and _num == _self)
            if not _is_self_ref:
                _structured.append(f"#{_num}")
    for num in _structured:
        norm = _norm_issue_id(num)
        if not norm or norm in cands:
            continue
        if _merged_issue_exists(repo_key, norm, client):
            return norm
        log.info(f"Pipeline: merged structured association rejected — issue {norm} "
                 f"not found (repo={repo_key} pr=#{pr_number or '-'})")
    return ""


# L2 阶段分派映射表（Issue #49 §5.3）：stage × 事件类型 → Agent
# - 对应列 stage 命中 → 目标 Agent；"—" 表示该阶段下该事件不分发（返回空）
# - 特例：PR updated + stage=coding + QA 有历史 → qa（复审）
_STAGE_EVENT_AGENT_MAP = {
    "issue_opened":        {"vod": "vod", "issue": "issue", "coding": "issue", "qa": "issue", "sre": "issue", "pending_review": "", "done": ""},
    "issue_comment":       {"vod": "vod", "issue": "issue", "coding": "coding", "qa": "qa", "sre": "sre", "pending_review": "issue", "done": ""},
    # close 已由 L1 副作用短路，此处安全兜底：close 一律不分发（issue_updated 其余 action 归 issue）
    # vod 列回 vod：收敛期用户改正文（补 VOD 追问的信息）应回到 VOD；VOD 在跑时由
    # event_active_guard 以 dedup:active_vod_for_#N 吞掉，不另起 issue agent 并行分诊。
    "issue_updated":       {"vod": "vod", "issue": "issue", "coding": "issue", "qa": "issue", "sre": "issue", "pending_review": "", "done": ""},
    "issue_labeled":       {"vod": "vod", "issue": "issue", "coding": "issue", "qa": "issue", "sre": "issue", "pending_review": "", "done": ""},
    "pull_request_opened": {"vod": "issue", "issue": "issue", "coding": "coding", "qa": "qa", "sre": "sre", "pending_review": "", "done": ""},
    "pull_request_updated": {"vod": "issue", "issue": "issue", "coding": "qa", "qa": "qa", "sre": "sre", "pending_review": "", "done": ""},
    "pull_request_merged": {"vod": "issue", "issue": "issue", "coding": "coding", "qa": "sre", "sre": "sre", "pending_review": "", "done": ""},
    # note_hook_pr 在 pending_review 由审核点 owner 路由（owner 缺省 qa），映射留空。
    "note_hook_pr":        {"vod": "issue", "issue": "issue", "coding": "coding", "qa": "qa", "sre": "sre", "pending_review": "", "done": ""},
    "pull_request_review": {"vod": "issue", "issue": "issue", "coding": "coding", "qa": "qa", "sre": "sre", "pending_review": "", "done": ""},
}


def _resolve_issue_stage_agent(repo_key: str, event_type: str, payload: dict,
                               default_agent: str, pre_issue_id: str = "") -> str:
    """阶段矩阵路由（D9，见 vod-skill-upgrade-plan.md §3.0.3）——表驱动（Issue #49 §5.3）。

    - issue_opened 恒给 vod（D8）
    - 其余按 issue_state.stage × event_type 查 `_STAGE_EVENT_AGENT_MAP`
    - 特例：pull_request_updated + stage=coding + QA 有历史 → qa 复审
    - 无 issue_state / 非关联事件 → default_agent（现状 get_domain_agent 结果）
    - stage=done → 一律不分发
    """
    from src.api.session_store import get_issue_stage_read

    if event_type == "issue_opened":
        return "vod"

    if event_type not in ISSUE_EVENT_TYPES and event_type not in PR_EVENT_TYPES:
        return default_agent

    # 解析关联 issue_id：PR 类事件优先复用调用方已解析的结果（带 token，含平台
    # 关联端点），再退回 title/分支/载荷的本地解析；Issue 类用 payload 字段。
    # Issue #7145：PR 事件不再回落 `resolve_issue_id`——它在 PR 载荷里只读
    # `payload.issues`，会把 `resolve_pr_issue_id` 因冲突 fail-closed 的结果
    # 重新取号派发，绕过验收⑥的「冲突不派发」。
    if event_type in PR_EVENT_TYPES:
        issue_id = pre_issue_id or resolve_pr_issue_id(payload, repo_key=repo_key) or ""
    else:
        issue_id = resolve_issue_id(payload) or ""
    if not issue_id:
        return default_agent

    st, _stage_read_failed = get_issue_stage_read(repo_key, issue_id)
    if not st:
        # Issue #6072：评论族在没有活跃 Issue 阶段时不回退到上游 vod。旧行为
        # （无记录 → vod）会在任意一条 issue_comment 到达时补建 vod 阶段并再次
        # 唤起上游，形成“下游评论 → 上游空转”的回执链；无活跃阶段 = 该 Issue
        # 不在流水线内，评论不应凭空激活上游。其余 Issue 事件保持原 fallback。
        # 复审修正：仅「确定性无记录」才按无阶段跳过；权威读口异常（瞬时 DB/
        # provider 故障）时结果不可信，回退旧行为，避免把活跃 Issue 的评论静默
        # 丢成 no_active_stage。
        if event_type in _COMMENT_EVENT_TYPES and not _stage_read_failed:
            return ""
        # 无记录 / 读失败：issue_opened 已由上面处理；其余关联事件默认 vod（新 Issue 先审视）
        return "vod" if event_type in ISSUE_EVENT_TYPES else default_agent
    stage = st["stage"]

    # Issue #51: cancelled 任务不再分发（防止取消后 A2A 继续流转）
    from src.kernel.session_manager import db as _ck_db, db_lock as _ck_lock
    try:
        _ck_issue_num = str(issue_id).lstrip("#")
        if is_native_issue_ident(_ck_issue_num):
            with _ck_lock:
                _ck_c = _rt_db.cursor()
                _ck_c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=? AND status='cancelled' LIMIT 1",
                              (repo_key, native_issue_number(_ck_issue_num)))
                if _ck_c.fetchone():
                    return ""
    except Exception as _ck_err:
        log.warning(f"Pipeline: cancelled-task check failed for {repo_key}/{issue_id}: {_ck_err} — defaulting to no-dispatch (safe fail)")
        return ""

    # 表驱动查找；显式列缺失视为不分发
    _row = _STAGE_EVENT_AGENT_MAP.get(event_type)
    _agent = (_row or {}).get(stage, "") if _row else ""

    # pending_review → 审核点 owner（issue-comment-stage-owner-routing-design.md §3.1）：
    # 评论应回给「设审核点/当前 stage owner」的 agent（如 QA 设待审核则由 QA 收口 review-pass/reject）
    if stage == "pending_review":
        _owner = (st.get("owner_agent") or "")
        _review_owner_agents = ("vod", "issue", "coding", "qa", "sre")
        if event_type == "note_hook_pr":
            # 人工验收点的 PR 评论回给 review point owner；owner 未设置时缺省 qa。
            # 哨兵 owner（issue_closed / pipeline / bot_takeover 等非 agent 值）保持不分发，
            # 避免把已自动关单 Issue 的 QA 重新唤醒。
            if _owner in _review_owner_agents:
                _agent = _owner
            elif not _owner:
                _agent = "qa"
            else:
                _agent = ""
        elif _agent and _owner in _review_owner_agents:
            _agent = _owner
        elif event_type in _COMMENT_EVENT_TYPES and _owner and _owner not in _review_owner_agents:
            # Issue 评论遇到哨兵 owner：审核点已收敛（自动关单等），保持不分发。
            _agent = ""

    # Issue #6141/#6543：PR 合入时「阶段未到 sre 且未发布」需推进 sre。
    # - 自动关单收口成 pending_review（owner_agent=issue_closed）→ 补路由 sre；
    # - 合入发生在 coding 阶段（阶段矩阵默认回派 coding）→ 直接推进 sre，
    #   否则 sre 永不派发、后续再被自动关单收口成终态形成静默断链。
    # 已到 sre/done 或已发布时 _merged_release_pending=False，维持原路由不变。
    if event_type == "pull_request_merged" and _merged_release_pending(repo_key, issue_id, st):
        if stage == "coding" and _agent == "coding":
            _agent = "sre"
            log.info(f"Pipeline: PR merged at coding stage + release pending "
                     f"→ route sre (issue={issue_id})")
        elif not _agent and stage == "pending_review":
            _agent = "sre"
            log.info(f"Pipeline: PR merged + auto-closed issue still pending release "
                     f"→ route sre (issue={issue_id})")

    # Issue #6466：评论按内容语义分流（需求→issue / 缺陷→qa / 环境→sre）。
    # 阶段矩阵是兜底；只有语义有明确类别时才覆盖，避免把评论硬派给已终态
    # 节点形成死路。done（已关闭）不覆盖，保持既有终态不分派行为。
    # pending_review 的审核点 owner 规则优先：哨兵 owner 保持不分发，真实 owner
    # 收口复审评论，语义分类不得改派。
    if event_type in _COMMENT_EVENT_TYPES and stage not in ("done", "pending_review"):
        try:
            from src.domains.runtime.pipeline.comment_semantic_routing import (
                classify_comment,
            )
            _sem = classify_comment(_comment_note_text(payload))
            if _sem.get("category"):
                log.info(f"Pipeline: comment semantic route issue={issue_id} "
                         f"stage={stage} -> {_sem['category']} "
                         f"({_sem.get('reason') or '-'})")
                _agent = _sem["category"]
        except Exception as _sem_e:  # noqa: BLE001 - 分类失败回落阶段矩阵
            log.warning(f"Pipeline: comment semantic route failed issue={issue_id}: {_sem_e}")

    # 特例已由 _STAGE_EVENT_AGENT_MAP 表驱动处理：
    # pull_request_updated + coding → qa（weekly-02 修复 Issue #46：QA↔coding 回流闭环）
    # 无需额外 QA 历史记录检查

    return _agent


def _merged_release_pending(repo_key: str, issue_id: str, stage_info: dict | None) -> bool:
    """Issue #6141/#6543：PR merged 时该 Issue 是否仍待 sre 发布。

    放宽 merged→sre 的推进：结单侧先把 Issue「合入自动关单」（收口成
    ``pending_review`` 且 ``owner_agent=issue_closed``，或已 ``completed/issue_closed``）
    后，发布侧仍可继续推进。判定统一由 ``issues_center.issue_pending_release`` 承载
    「阶段未到 sre 且未被标记为已发布」，已到 sre/done 或已完成发布则幂等跳过。

    ``qa`` 与 ``coding`` 阶段均按待发布判定放宽（#6543 补齐 coding 阶段：合入发生在
    coding 时必须推进 sre 而非回派 coding）。普通 ``pending_review``（人工审核点、
    非自动关单）不在此放宽，维持原路由/推进逻辑。
    """
    _stage = str((stage_info or {}).get("stage") or "").strip().lower()
    _owner = str((stage_info or {}).get("owner_agent") or "").strip().lower()
    if _stage in ("sre", "done"):
        return False
    if _stage == "pending_review":
        # 仅自动关单收口（owner=issue_closed）放宽；普通审核点维持原逻辑。
        if _owner != "issue_closed":
            return False
    elif _stage not in ("qa", "coding"):
        # 保持 vod/issue 等原有路由/推进行为不变（其目标由阶段矩阵决定）。
        return False
    try:
        from src.domains.runtime.issues_center import issue_pending_release
        return issue_pending_release(repo_key, issue_id)
    except Exception as _e:  # noqa: BLE001 - 判定失败保守不放宽
        log.warning(f"Pipeline: merged release gate failed for {repo_key}/{issue_id}: {_e}")
        return False


def resolve_actor(payload: dict, evt: dict) -> str:
    """从 payload 提取执行者。

    FR-12.5: 多级 fallback 防止 actor 为空——
    evt.actor > payload.user/sender > payload.comment.user > payload.issue.user > payload.pusher > "unknown"
    """
    actor = evt.get("actor", "")
    if actor:
        return actor
    for key in ("user", "sender"):
        obj = payload.get(key, {})
        if isinstance(obj, dict):
            _login = obj.get("username", obj.get("login", ""))
            if _login:
                return _login
    # FR-12.5: comment 作者兜底
    _comment = payload.get("comment", {})
    if isinstance(_comment, dict):
        _c_user = _comment.get("user", {})
        if isinstance(_c_user, dict):
            _login = _c_user.get("username", _c_user.get("login", ""))
            if _login:
                return _login
    # FR-12.5: issue author 兜底
    _issue = payload.get("issue", {})
    if isinstance(_issue, dict):
        _i_user = _issue.get("user", {})
        if isinstance(_i_user, dict):
            _login = _i_user.get("username", _i_user.get("login", ""))
            if _login:
                return _login
    # FR-12.5: pusher 兜底
    _pusher = payload.get("pusher", "")
    if _pusher and isinstance(_pusher, str):
        return _pusher
    return "unknown"


def resolve_pr_target_branch(evt: dict) -> str:
    """从 PR 事件提取合入目标分支。

    归一化的 branch 仅 push 事件有值；PR 合入事件的目标分支需从 payload 补充。
    GitCode 按事件形态放置目标分支：MR 事件在 object_attributes.target_branch，
    评论事件只在 merge_request.target_branch（object_attributes 无此键、无 base 对象）；
    GitHub 在 pull_request.base.ref。
    """
    branch = evt.get("branch") or ""
    if branch:
        return branch
    payload = evt.get("payload", {}) or {}
    obj = payload.get("object_attributes", {}) or {}
    pr_obj = payload.get("pull_request", {}) or payload.get("merge_request", {}) or {}
    _base = pr_obj.get("base", {}) or {}
    _b = obj.get("target_branch", "") or _base.get("ref", "") or pr_obj.get("target_branch", "")
    return str(_b or "").strip()


def _match_repo_subscription(repo_key: str, event_type: str, branch: str) -> str:
    """仓库级事件订阅兜底路由（agent-event-subscription-design.md §六）。

    读取 devops_agent_session.subscribe_events（JSON 列表，元素 {event_type, branch}），
    匹配 event_type 且（订阅 branch 为空=不限分支 / 等于事件分支）→ 返回 agent_type。
    未命中返回空。仅当主路由结果为空时由 run_pipeline 调用。
    """
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT agent_type, subscribe_events FROM devops_agent_session WHERE repo_key=? AND subscribe_events IS NOT NULL AND subscribe_events!='' AND subscribe_events!='[]'",
                (repo_key,)
            )
            for row in c.fetchall():
                _agent, _raw = row[0], row[1]
                try:
                    subs = json.loads(_raw or "[]")
                except Exception:
                    continue
                if not isinstance(subs, list):
                    continue
                for s in subs:
                    if not isinstance(s, dict):
                        continue
                    if s.get("event_type") != event_type:
                        continue
                    # 分支：空=不限；逗号分隔多分支（前端输入），精确匹配任一
                    _sb = str(s.get("branch", "") or "").replace("，", ",").strip()
                    _subs = [b.strip() for b in _sb.split(",") if b.strip()] if _sb else []
                    if _subs and branch not in _subs:
                        continue
                    return _agent
    except Exception as e:
        log.warning(f"Pipeline: repo subscription match failed: {e}")
    return ""


def _dispatch_pr_subscription_extra(repo_key: str, evt: dict, event_type: str, match: tuple):
    """多场景命中同一 PR 时，为额外场景并行分发 QA 任务。

    match = (scene_id, qa_skill, qa_engine_ids, sre_skill, sre_engine_ids)
    """
    try:
        scene_id, qa_skill, qa_engine_ids, _, _ = match
        # 构造 evt 副本，写入额外场景信息
        _extra_evt = dict(evt)
        _extra_evt["_pr_sub_scene_id"] = scene_id
        _extra_evt["_pr_sub_skill"] = qa_skill
        _extra_evt["_pr_sub_engine_ids"] = qa_engine_ids
        # 提取 PR 号用于回帖
        _payload = evt.get("payload", {}) or {}
        _pr_obj = _payload.get("pull_request", {}) or _payload.get("merge_request", {}) or {}
        _obj_attrs = _payload.get("object_attributes", {}) or {}
        # Issue #5468：note hook 的 object_attributes.iid 是评论 id，PR 号取
        # noteable_iid；统一走 _extract_pr_number 避免各路径口径分叉。
        _pr_num, _ = _extract_pr_number(evt, _payload, event_type)
        if not _pr_num:
            _pr_num = _pr_obj.get("number", _pr_obj.get("iid", "")) or _obj_attrs.get("iid", "")
        if _pr_num:
            _extra_evt["_pr_sub_pr_number"] = _pr_num
        # Issue #5468：把真实关联 Issue 带进订阅派发事件（伪 issue_id 不承载编号），
        # 存量事件缺该字段时按 payload 再解析一次，保证 ISSUE_NUMBER 注入正确。
        _linked_issue = str(evt.get("_pr_sub_linked_issue") or "").strip().lstrip("#")
        if not _linked_issue:
            _linked_issue = _pr_sub_linked_issue_num(evt, _payload)
        if not _linked_issue:
            # Issue #5468 Optional C：存量事件缺字段时带 token 再解析一次，
            # 让 API-only 关联 Issue 在 extra 路径也能解析（与主路由同口径）。
            _linked_issue = str(_resolve_pre_issue_id(
                event_type, _payload, repo_key,
                api_token=_repo_token_for_linked_issue(repo_key)) or "").strip().lstrip("#")
        if _linked_issue and _is_native_issue_ident(_linked_issue):
            _extra_evt["_pr_sub_linked_issue"] = _linked_issue
        else:
            _linked_issue = ""
        # 构造伪 issue_id（带 scene_id 区分）
        _pseudo_id = f"#pr_{_pr_num}_{scene_id}" if _pr_num else ""
        # 创建事件
        from src.api.event_store import append_event
        _title = f"PR 订阅 QA: {scene_id}"
        _a2a_actor = _a2a_actor_for(evt, _pseudo_id, repo_key)
        # Issue #5034 R2：PR 订阅事件用原始 webhook payload（无顶层 pr_number/head
        # sha），补全后守卫才能按 (repo, pr) 匹配并做 head 对齐。
        from src.domains.runtime.engine.qa_verdict_dispatch_guard import ensure_pr_review_meta
        _qa_payload = ensure_pr_review_meta(
            _payload_with_account(evt.get("payload"), _a2a_actor))
        if _linked_issue:
            # 持久化到订阅事件 payload：重派/重入时仍能恢复 ISSUE_NUMBER（Issue #5468）。
            _qa_payload["_pr_sub_linked_issue"] = _linked_issue
        seq = append_event(
            repo_key=repo_key, event_type="a2a_event",
            title=_title, issue_id=_pseudo_id, source="a2a",
            agent_type="qa", actor=_a2a_actor,
            summary=f"PR 订阅并行: scene={scene_id} → qa",
            payload=_qa_payload, status="pending",
            scene_id=scene_id,
            entity_type="pull_request",
            skill=str(qa_skill or ""),
        )
        log.info(f"Pipeline: PR subscription extra dispatch seq={seq} scene={scene_id}")
        # 分派执行（Phase 3 #699）：broadcast/direct 统一 enqueue 入队，
        # 由本机引擎 local_claimer / 远端 worker 认领执行
        from src.domains.runtime.engine.engine_select import (pick_engine, engine_name,
                                                              get_scene_pool_engine_ids,
                                                              _repo_user_id)
        _engine_id = pick_engine(repo_key, "qa", fallback_runtime_id=0, scene_id=scene_id)
        if _engine_id is None:
            log.info(f"Pipeline: PR subscription extra: no engine for scene={scene_id}, mark failed")
            _fail_event(seq, f"PR 订阅派发失败：无可用引擎（scene={scene_id}, agent=qa），请检查引擎在线状态")
            return
        _be = engine_name(_engine_id) or ""
        # Phase 3 (#699)：direct 即时执行已移除，统一入队（status=queued）由本机引擎
        # local_claimer 认领执行；broadcast 与 direct 分派收敛为同一条 _enqueue_pipeline_task。
        # Issue #1208：入队三分叉 gate（selector 场景落 pool_selector，零命中 fail-closed）
        # 2026-11-19 复审：任务归属用户与主订阅路径同源（_repo_user_id），gate 与任务行
        # 同一把尺——否则 user 档候选按 user_id=0 走 fail-open，会放进永远认领不到的外档引擎。
        _sub_uid = _repo_user_id(repo_key, issue_creator=evt.get("actor", ""))
        _gm, _gp, _gf = _scene_pool_gate(scene_id, "qa", repo_key=repo_key, user_id=_sub_uid)
        if _gf:
            _fail_event(seq, _gf)
            return
        _pool_ids = _gp["pool_engine_ids"]
        if _gm != "selector" and _pool_ids is None:
            # Issue #259 fail-closed：uid/id 池场景绑定引擎全灭 → 不入队（PR 订阅路径）
            _fail_scene_all_offline(seq, scene_id, "qa", "PR 订阅派发", repo_key=repo_key)
            return
        _pool_sel = _gp["pool_selector"] if _gm == "selector" else ""
        # Issue #3790：门禁上抛来源（scene_missing）显式透传 + 回填事件 payload
        from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING as _PSM
        _pool_src = _gp.get("pool_engine_source", "")
        if _pool_src == _PSM:
            _land_scene_missing_payload(seq, repo_key, scene_id, "qa")
        # Issue #3914 A：传场景节点权威 skill_id（此前硬编码 0 → 仓级/用户级自定义 QA
        # 技能在 direct 链路丢失绑定 → #617 官方检查器兜底 → #887 门禁误拒）。
        _qa_sid = resolve_scene_node_skill_id(repo_key, "qa", scene_id=scene_id,
                                              user_id=_sub_uid)
        _qa_skill_path = ""
        if _qa_sid:
            try:
                from src.domains.mgmt.public import get_skill_path as _gsp_sub
                _qa_skill_path = _gsp_sub(_qa_sid) or ""
            except Exception as _ape:
                log.warning(f"Pipeline: PR subscription extra skill path resolve "
                            f"failed for sid={_qa_sid}: {_ape}")
        _enqueue_pipeline_task(repo_key, seq, "qa", _be, qa_skill, _extra_evt,
                               _qa_sid, _qa_skill_path, _engine_id, _pseudo_id,
                               pool_engine_ids=_pool_ids or "", user_id=_sub_uid,
                               pool_selector=_pool_sel, pool_engine_source=_pool_src,
                               pool_explicit=_gp.get("pool_explicit", 0))
    except Exception as e:
        log.warning(f"Pipeline: PR subscription extra dispatch failed: {e}")


def _dispatch_pr_subscription_redispatch(evt: dict, seq: int, scene_id: str) -> bool:
    """PR 订阅事件重派：在原事件上直接重新创建 task，不创建新事件。

    用于 redispatch 路径 — 当 PR 订阅事件的 task 派发失败（如远程 enqueue 报错）、
    需要手动重派时调用。不能走 A2A 端点（payload 是 webhook 原始格式，无 issue_number）。

    返回 True = 派发成功，False = 引擎不可用或无 QA 节点。
    """
    try:
        import json as _json

        repo_key = evt.get("repo_key", "") or ""

        # 从 devops_pipeline_scene 查 scene_id 对应的 QA 节点 skill（mgmt 表，owner 侧一条语句；
        # 仅在用场景，口径同 scene_active_nodes_any，进程内缓存见 scene_cache）
        row = _scene_cache.scene_active_nodes_any(repo_key, scene_id)
        if not row:
            log.warning(f"Pipeline: PR subscription redispatch: scene={scene_id} not found")
            return False

        nodes = json.loads(row[1] or "[]")
        qa_node = _scene_node_by_tag(nodes, "qa")
        # Issue #5999：soul-only QA 节点同样可重派（skill 为空时用 Soul 伪键）。
        qa_skill = (str(qa_node.get("skill") or "").strip() if qa_node else "")
        if not qa_skill:
            qa_skill = _node_soul_key(qa_node) if qa_node else ""
        if not qa_node or not qa_skill:
            log.warning(f"Pipeline: PR subscription redispatch: no configured QA node in scene={scene_id}")
            return False

        qa_engine_ids = qa_node.get("engine_runtime_ids", [])

        # 提取 PR 号
        _payload = evt.get("payload", {}) or {}
        if isinstance(_payload, str):
            _payload = _json.loads(_payload)
        _pr_obj = _payload.get("pull_request", {}) or _payload.get("merge_request", {}) or {}
        _obj_attrs = _payload.get("object_attributes", {}) or {}
        # Issue #5468：note hook 的 object_attributes.iid 是评论 id，PR 号取
        # noteable_iid；统一走 _extract_pr_number 避免各路径口径分叉。
        _pr_num, _ = _extract_pr_number(
            evt, _payload, str(evt.get("type", "") or evt.get("event_type", "") or ""))
        if not _pr_num:
            _pr_num = _pr_obj.get("number", _pr_obj.get("iid", "")) or _obj_attrs.get("iid", "")
        # Issue #5468：重派同样恢复真实关联 Issue（优先事件 payload 持久化值，
        # 存量事件缺失时带 token 按 payload 重新解析，走 API 兜底）。
        _linked_issue = str(evt.get("_pr_sub_linked_issue")
                            or (_payload.get("_pr_sub_linked_issue") if isinstance(_payload, dict) else "")
                            or "").strip().lstrip("#")
        if not _linked_issue:
            _linked_issue = str(_resolve_pre_issue_id(
                str(evt.get("type", "") or evt.get("event_type", "") or ""), _payload, repo_key,
                api_token=_repo_token_for_linked_issue(repo_key)) or "").strip().lstrip("#")
        if not _is_native_issue_ident(_linked_issue):
            _linked_issue = ""

        # 伪 issue_id（跟 _dispatch_pr_subscription_extra 一致）
        _pseudo_id = f"#pr_{_pr_num}_{scene_id}" if _pr_num else ""

        # 选引擎（Phase 3 #699：direct/broadcast 统一入队）
        from src.domains.runtime.engine.engine_select import pick_engine, engine_name, get_scene_pool_engine_ids
        _engine_id = pick_engine(repo_key, "qa", fallback_runtime_id=0, scene_id=scene_id)
        if _engine_id is None:
            log.info(f"Pipeline: PR subscription redispatch: no engine for scene={scene_id}")
            return False

        _be = engine_name(_engine_id) or ""
        _extra_evt = dict(evt)
        _extra_evt["payload"] = _payload  # 确保是 dict（_load_event 返回 JSON 字符串）
        # 补全 build_devops_agent_prompt 必需的字段（_load_event 不返回 repository/source）
        from src.kernel.repo_key import from_repo_key
        _extra_evt["repository"] = _extra_evt.get("repository") or from_repo_key(repo_key)
        from src.kernel.repo_key import parse_repo_key as _parse_rk_src
        _extra_evt["source"] = _extra_evt.get("source") or _parse_rk_src(repo_key)[0]
        _extra_evt["repo_key"] = repo_key
        _extra_evt["_pr_sub_scene_id"] = scene_id
        _extra_evt["_pr_sub_skill"] = qa_skill
        _extra_evt["_pr_sub_engine_ids"] = qa_engine_ids
        if _pr_num:
            _extra_evt["_pr_sub_pr_number"] = _pr_num
        if _linked_issue:
            _extra_evt["_pr_sub_linked_issue"] = _linked_issue

        # Issue #7397：重派同样以现场 pulls.get head 收敛正文/锚点/env（事件类型已是
        # a2a_event，force 从 payload 识别 PR 实体）。
        _reconcile_pr_subscription_head(
            repo_key, _extra_evt,
            str(evt.get("type") or evt.get("event_type") or ""), force=True)

        # Phase 3 (#699)：direct 即时执行已移除，统一入队（status=queued）由本机引擎
        # local_claimer 认领执行；broadcast 与 direct 分派收敛为同一条 _enqueue_pipeline_task。
        # Issue #1208：入队三分叉 gate（selector 场景落 pool_selector，零命中 fail-closed）
        # 2026-11-19 复审：与主订阅路径同源取任务归属用户，gate 与任务行同一把尺
        from src.domains.runtime.engine.engine_select import _repo_user_id as _rsub_uid_fn
        _sub_uid = _rsub_uid_fn(repo_key, issue_creator=evt.get("actor", ""))
        _gm, _gp, _gf = _scene_pool_gate(scene_id, "qa", repo_key=repo_key, user_id=_sub_uid)
        if _gf:
            _fail_event(seq, _gf)
            return
        _pool_ids = _gp["pool_engine_ids"]
        if _gm != "selector" and _pool_ids is None:
            # Issue #259 fail-closed：uid/id 池场景绑定引擎全灭 → 不入队（PR 订阅路径）
            _fail_scene_all_offline(seq, scene_id, "qa", "PR 订阅派发", repo_key=repo_key)
            return
        _pool_sel = _gp["pool_selector"] if _gm == "selector" else ""
        # Issue #3790：门禁上抛来源（scene_missing）显式透传 + 回填事件 payload
        from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING as _PSM
        _pool_src = _gp.get("pool_engine_source", "")
        if _pool_src == _PSM:
            _land_scene_missing_payload(seq, repo_key, scene_id, "qa")
        # Issue #3914 A：重派同样传场景节点权威 skill_id（与补派路径同源）
        _qa_sid = resolve_scene_node_skill_id(repo_key, "qa", scene_id=scene_id,
                                              user_id=_sub_uid)
        _qa_skill_path = ""
        if _qa_sid:
            try:
                from src.domains.mgmt.public import get_skill_path as _gsp_rsp
                _qa_skill_path = _gsp_rsp(_qa_sid) or ""
            except Exception as _ape:
                log.warning(f"Pipeline: PR subscription redispatch skill path resolve "
                            f"failed for sid={_qa_sid}: {_ape}")
        # Issue #6706：本函数就是 PR 订阅卡片的重派入口（人工/运维发起），
        # 跳过有界重试判定，保证熔断后仍可人为重开。
        _enqueue_pipeline_task(repo_key, seq, "qa", _be, qa_skill, _extra_evt,
                               _qa_sid, _qa_skill_path, _engine_id, _pseudo_id,
                               pool_engine_ids=_pool_ids or "", user_id=_sub_uid,
                               pool_selector=_pool_sel, pool_engine_source=_pool_src,
                               pool_explicit=_gp.get("pool_explicit", 0),
                               card_retry_bypass=True)

        # 重派成功：把事件状态改回 running（重派前可能是 failed）
        from src.api.event_store import update_event_status
        update_event_status(seq, "running")
        log.info(f"Pipeline: PR subscription redispatch ok, seq={seq} scene={scene_id} engine={_engine_id}")
        return True
    except Exception as e:
        log.warning(f"Pipeline: PR subscription redispatch failed: {e}")
        return False


def _dispatch_subscription_agent(repo_key: str, evt: dict, event_type: str,
                                 agent_type: str, main_agent: str):
    """订阅并行分发（event-routing-subscription-design.md §2.2）。
    为订阅命中的 Agent 创建独立事件并分派任务，不改 issue_state.stage。
    """
    try:
        from src.kernel.session_manager import db, db_lock
        backend = "opencode"
        runtime_id = 0
        skill_name = ""
        skill_id = 0
        skill_path = ""
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT runtime_id, skill, skill_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?",
                      (repo_key, agent_type))
            row = c.fetchone()
            if row:
                runtime_id = row[0] or 0
                if row[2]:
                    skill_id = row[2]
                    from src.domains.mgmt.public import get_skill_by_id  # 跨域走 owner public
                    _sk = get_skill_by_id(row[2])
                    if _sk:
                        skill_name = _sk.get("skill_name") or skill_name
                        skill_path = _sk.get("skill_path") or skill_name
                skill_name = skill_name or row[1] or ""
                if row[0]:
                    c.execute("SELECT name FROM agent_runtimes WHERE id=?", (row[0],))
                    _br = c.fetchone()
                    if _br and _br[0]:
                        backend = _br[0]
        if not skill_name:
            # Plugin mode: try pipelines.json first
            if is_plugin_mode():
                _pipe_skill = resolve_skill_from_pipeline(repo_key, agent_type)
                if _pipe_skill:
                    skill_name = _pipe_skill
                    log.info(f"Pipeline subscription (plugin): skill for {agent_type}={_pipe_skill}")
            if not skill_name:
                # Legacy fallback: agent-skill-mapping.json
                import json as _json
                _mapping_path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "configs", "agent-skill-mapping.json")
            if os.path.exists(_mapping_path):
                with open(_mapping_path, "r", encoding="utf-8") as _f:
                    _defaults = _json.load(_f)
                _scene = _defaults.get("scenes", {}).get("default", {})
                # 读仓库开发场景（managed_repos.dev_scene），按场景读映射
                try:
                    from src.domains.mgmt.public import get_repo_scene  # 跨域走 owner public
                    _scene_id = get_repo_scene(repo_key) or "default"
                    _scene = _defaults.get("scenes", {}).get(_scene_id, _defaults.get("scenes", {}).get("default", {}))
                except Exception:
                    pass
                _mapping = _scene.get("mapping", {}) if isinstance(_scene, dict) else {}
                skill_name = _mapping.get(agent_type, "")
            if not skill_name:
                log.warning(f"Pipeline subscription: no skill for agent={agent_type}, skip extra dispatch")
                from src.api.event_store import append_skipped_event
                _sub_skip_iid = resolve_issue_id(evt.get("payload", {})) or evt.get("issue_id", "")
                append_skipped_event(repo_key, evt.get("type", ""), "subscription_no_skill", agent_type,
                                     issue_id=_sub_skip_iid)
                return
        # Agent 启用检查
        from src.api.session_store import is_agent_enabled
        if not is_agent_enabled(repo_key, agent_type):
            log.info(f"Pipeline subscription: agent={agent_type} disabled, skip extra dispatch")
            from src.api.event_store import append_skipped_event
            _sub_skip_iid2 = resolve_issue_id(evt.get("payload", {})) or evt.get("issue_id", "")
            append_skipped_event(repo_key, evt.get("type", ""), "subscription_agent_disabled", agent_type,
                                 issue_id=_sub_skip_iid2)
            return
        # 创建事件
        from src.api.event_store import append_event
        issue_id = resolve_issue_id(evt.get("payload", {})) or evt.get("issue_id", "") or "#0"
        # 从 tasks 表获取 Issue 真实标题（避免 Pipeline 列表显示 "A2A (订阅): xxx"）
        _sub_title = ""
        _sub_iss_num = str(issue_id).lstrip("#")
        if is_native_issue_ident(_sub_iss_num):
            try:
                from src.api.issues_center import _get_issue_title
                _sub_title = _get_issue_title(repo_key, native_issue_number(_sub_iss_num)) or ""
            except Exception:
                pass
        if not _sub_title:
            _sub_title = f"A2A (订阅): {agent_type}"
        # Issue #252: 订阅事件继承原事件实体类型
        _sub_entity_type = "pull_request" if event_type in PR_EVENT_TYPES else ("issue" if event_type in ISSUE_EVENT_TYPES else "")
        _a2a_actor = _a2a_actor_for(evt, issue_id, repo_key)
        _sub_payload = _payload_with_account(evt.get("payload"), _a2a_actor)
        if agent_type == "qa":
            # Issue #5034 R2：订阅派发的 qa 事件同样补全顶层 pr_number/head sha。
            from src.domains.runtime.engine.qa_verdict_dispatch_guard import ensure_pr_review_meta
            _sub_payload = ensure_pr_review_meta(_sub_payload)
        seq = append_event(
            repo_key=repo_key, event_type="a2a_event",
            title=_sub_title, issue_id=issue_id, source="a2a",
            agent_type=agent_type, actor=_a2a_actor,
            summary=f"订阅触发: {event_type} → {agent_type}（主路由: {main_agent}）",
            payload=_sub_payload, status="pending",
            entity_type=_sub_entity_type,
            skill=str(skill_name or ""),
        )
        log.info(f"Pipeline subscription: event created seq={seq} agent={agent_type}")
        # 执行分派（Phase 3 #699）：direct 即时执行已移除，统一入队
        from src.domains.runtime.engine.engine_select import pick_engine, engine_name, _repo_user_id
        engine_id = pick_engine(repo_key, agent_type, fallback_runtime_id=runtime_id or 0)
        if not engine_id:
            log.info(f"Pipeline subscription: no engine for agent={agent_type}, mark failed")
            _fail_event(seq, f"订阅派发失败：无可用引擎（agent={agent_type}），请检查引擎在线状态")
            return
        _be = engine_name(engine_id) or backend
        _sub_uid = _repo_user_id(repo_key, issue_creator=evt.get("actor", ""))
        _enqueue_pipeline_task(repo_key, seq, agent_type, _be, skill_name, evt,
                               skill_id, skill_path, engine_id, issue_id, user_id=_sub_uid)
        log.info(f"Pipeline subscription: dispatched seq={seq} agent={agent_type} engine={engine_id}")
    except Exception as e:
        log.warning(f"Pipeline subscription dispatch failed: {e}")


def _scene_entry_role_node(repo_key: str, evt: dict, scene_id: str = "") -> "tuple[str, dict]":
    """场景入口角色与其节点：第一个 enabled 且角色可派发的节点。

    角色口径走 ``dispatchable_roles``（id 或 tag 命中 DISPATCHABLE_AGENTS 白名单），
    与 ``/api/a2a`` 接受的目标集合同源：org 节点按 tag 产出 vod/issue，标准场景
    按 id 产出 coding/qa/sre，展示用中文 tag 不参与匹配。

    返回 ``(role, node)``；无场景/无节点/无可派发节点/解析异常返回 ``("", {})``
    （调用方据此回落 vod）。重派路径直接取返回节点自身的 skill/skill_id，避免
    「角色由首节点决定、技能仍取 vod 兜底」的缝合任务。
    """
    try:
        from src.api.pipeline_config import get_pipeline_config
        from src.api.scene_targets import dispatchable_roles
        from src.api.session_store import get_issue_scene

        _scene_id = (scene_id or "").strip()
        if not _scene_id:
            _rid = resolve_issue_id(evt.get("payload", {}) or {}) or evt.get("issue_id", "")
            if not _rid:
                return "", {}
            _scene_id, _ = get_issue_scene(repo_key, _rid)
        if not _scene_id:
            return "", {}
        _cfg = get_pipeline_config(_scene_id, repo_key=repo_key) or {}
        for _node in (_cfg.get("nodes") or []):
            if not isinstance(_node, dict):
                continue
            if _node.get("enabled", True) is False:
                continue
            _roles = dispatchable_roles(_node)
            if _roles:
                return _roles[0], _node
        log.info(f"scene entry role unresolved: repo={repo_key} scene={_scene_id} (fallback vod)")
        return "", {}
    except Exception as e:
        log.warning(f"scene entry role resolve failed: {e}")
        return "", {}


def _scene_entry_role(repo_key: str, evt: dict, scene_id: str = "") -> str:
    """issue_opened 按场景首节点启动（原 Issue #2118「组织场景入口」放开到全场景）。

    issue_opened 默认路由 vod；但场景首节点可以是任意可派发角色——组织场景是
    org_vod(tag=vod)/org_intake(tag=issue)，标准场景可能是 sre-only、qa 开头、
    issue 开头等短链形态。首节点不是 vod 的场景，旧实现一律回落 vod，随后在
    3.4 场景节点校验被判 not_in_scene 静默丢弃（不建事件、不建任务、卡片无提示）。
    这里统一按场景首节点（第一个 enabled 且角色可派发的节点）起步。

    无场景/无节点/无可派发节点/解析异常返回空串（保持原 vod 回落行为）。

    scene_id：调用方已等待/解析到的 Issue 场景绑定。传入时直接使用，避免
    issue_opened 在 set_issue_scene 落库前二次查询再次落空（竞态回落 vod）。
    """
    return _scene_entry_role_node(repo_key, evt, scene_id=scene_id)[0]


def _resolve_issue_opened_agent(repo_key: str, evt: dict, attempts: int = 3,
                                interval: float = 0.5) -> tuple[str, str, bool]:
    """issue_opened 路由：先等待场景绑定落库，再判定组织首节点。

    Task Center 建单时 GitCode webhook 可能先于 set_issue_scene 到达；若在等待
    前判定 org 场景，会把组织 Issue 误路由到 vod（vod 不在组织场景节点内，
    后续被 not_in_scene 静默拦截）。返回 (agent_type, existing_scene, is_recommend)。
    """
    _rid = resolve_issue_id(evt.get("payload", {})) or evt.get("issue_id", "")
    _is_recommend = True
    _existing_scene = ""
    if _rid:
        import time as _time
        # 只等待「真实绑定」落库：get_issue_scene 会把 managed_repos.dev_scene 当已有
        # 场景返回，令下面的兜底分支在仓库已配 dev_scene 时永不执行，故用
        # get_issue_bound_scene（不回退 dev_scene）识别真实绑定。
        _has_bound_scene = False
        for _attempt in range(max(1, int(attempts))):
            try:
                from src.api.session_store import get_issue_bound_scene
                _existing_scene, _ = get_issue_bound_scene(repo_key, _rid)
                if _existing_scene:
                    _has_bound_scene = True
                    _is_recommend = False
                    log.info(f"Pipeline: issue_opened 已有场景 {_existing_scene}"
                             f"（attempt={_attempt + 1}），跳过推荐")
                    break
                if _attempt < int(attempts) - 1:
                    _time.sleep(interval)
            except Exception as _re:
                log.warning(f"Pipeline: issue_opened scene check failed: {_re}")
                break
        # 无真实绑定：开关开启时必须命中兜底场景，否则报错；开关关闭时走智能推荐
        # （不再用仓库 dev_scene 作隐式默认）。两条路径最终都没有可用场景时一律阻断。
        _scene_error = ""
        _scene_error_code = ""
        if not _has_bound_scene:
            try:
                from src.domains.mgmt.public import get_scene_recommend_config  # 跨域走 owner public
                _rcfg = get_scene_recommend_config(repo_key) or {}
                _switch_on = bool(_rcfg.get("use_fallback_as_default"))
            except Exception as _ce:
                log.warning(f"Pipeline: issue_opened scene switch read failed: {_ce}")
                _switch_on = None
                _scene_error = f"读取仓库默认场景开关配置失败，已阻止派发：{_ce}"
                _scene_error_code = "scene_config_unavailable"
            if not _scene_error and _switch_on:
                try:
                    from src.domains.mgmt.public import get_default_fallback_scene  # 跨域走 owner public
                    from src.api.session_store import set_issue_scene
                    _fallback = get_default_fallback_scene(repo_key)
                    if _fallback:
                        set_issue_scene(repo_key, _rid, _fallback)
                        _existing_scene = _fallback
                        _is_recommend = False
                        log.info(f"Pipeline: issue_opened default fallback scene "
                                 f"{_fallback} bound for {_rid}, skip recommend")
                    else:
                        _scene_error = ("仓库已开启默认场景开关，但兜底场景为空或已失效；"
                                        "已阻止派发（不再回退 dev_scene 或智能推荐）")
                        _scene_error_code = "fallback_scene_unavailable"
                except Exception as _fb_err:
                    log.warning(f"Pipeline: issue_opened default fallback failed: {_fb_err}")
                    _scene_error = f"兜底场景绑定失败，已阻止派发：{_fb_err}"
                    _scene_error_code = "scene_config_unavailable"
            elif not _scene_error:
                # 开关关闭：一律走智能推荐（不再用仓库 dev_scene 作隐式默认）；
                # 仓库没有任何场景时直接阻断，不派发空转的推荐。
                try:
                    from src.api.pipeline_config import get_scenes
                    _scenes = get_scenes(repo_key=repo_key)
                except Exception as _se:
                    log.warning(f"Pipeline: issue_opened scenes check failed: {_se}")
                    _scenes = []
                    _scene_error = f"读取仓库场景列表失败，已阻止派发：{_se}"
                    _scene_error_code = "scene_config_unavailable"
                if not _scene_error and not _scenes:
                    _scene_error = ("仓库没有任何可用场景；已阻止派发"
                                    "（不再执行空转的智能推荐）")
                    _scene_error_code = "no_available_scene"
        if _scene_error:
            # 还缺一个可落事件的安全通道：仍以 vod + 推荐态的形态走到 dispatch_2，
            # 建出事件后由其中的 scene_required 守卫立即 _fail_event，绝不创建任务。
            _is_recommend = True
            _existing_scene = ""
            evt["_scene_required_error"] = _scene_error
            evt["_scene_required_code"] = _scene_error_code or "scene_required"
            log.warning(f"Pipeline: issue_opened 无可用场景，将阻断派发: {_scene_error}")
    if evt.get("_scene_required_error"):
        # 报错路径不再用 dev_scene 等任何场景推导入口角色，统一走通用 slot 到派发守卫失败。
        return ("vod", "", True)
    if _is_recommend:
        # 智能推荐模式固定由 vod 启动（不再按仓库 dev_scene 推导入口角色）。
        return ("vod", "", True)
    _entry = _scene_entry_role(repo_key, evt, scene_id=_existing_scene)
    return (_entry or "vod", _existing_scene, _is_recommend)


# 状态变更型投递的“创建语义”判据：只有首次出现的新单才可能被提级。
# 600s 依据：issue 创建到 webhook 落库的观测延迟为个位数秒，取 600s 覆盖
# 重试与时钟偏差；远超该窗口的投递按老单状态变更处理。
_STATUS_CHANGED_NEW_ISSUE_WINDOW_SEC = 600


def _should_skip_self_loop(event_type: str, is_bot_actor: bool) -> bool:
    """自循环守卫判定：自家动作（bot / 主机账号）+ 评论族或状态变更族。

    ``issue_opened`` 不在集合内：bot 建单仍要走场景推荐，入口补判把
    status_changed 提级成 issue_opened 后也走这条放行路径。
    """
    return bool(is_bot_actor) and event_type in SELF_LOOP_EVENT_TYPES


def _record_self_loop_skip(repo_key: str, event_type: str, actor: str, issue_id: str = "") -> None:
    """自循环跳过：日志 + 落 event_skipped（reason=self_loop）。

    副作用集中在此，行为用例可直接断言跳过记录被写入，不必拉起整条 run_pipeline。
    """
    log.info(f"Pipeline skip: self-loop detected (actor={actor} in bot_usernames, "
             f"level-independent, repo={repo_key}, event_type={event_type})")
    from src.api.event_store import append_skipped_event
    append_skipped_event(repo_key, event_type, "self_loop", actor, issue_id=issue_id)


def _promote_status_changed_new_issue(evt: dict, repo_key: str) -> bool:
    """把“新单以状态变更动词投递”补判为 issue_opened。

    部分 VCS 方言把「新建」表达成状态迁移（action=status_changed），归一化只会落到
    默认的 issue_updated，绕过 issue_opened 的创建分支（建卡 + 场景推荐），新单因此
    拿不到场景绑定。四条同时满足才提级：

      1) payload.action == status_changed
      2) payload.issue.state == open
      3) 该 issue 在本仓没有卡片行（首次出现）
      4) payload.issue.created_at 距今 < _STATUS_CHANGED_NEW_ISSUE_WINDOW_SEC

    后两条挡住「老单补投 / 卡片行缺失」被误判为新单。

    返回是否提级；提级时改写 evt["type"]（下游路由与落库都读 evt）。
    提级后的 issue_opened 落在自循环守卫集合（kernel.SELF_LOOP_EVENT_TYPES）之外，
    由 bot 建单路径统一放行——两处边界相邻，改动任一侧都要重新核对这个交互。
    """
    from src.kernel import issue_entry_metrics as _entry_metrics

    payload = evt.get("payload") or {}
    if str(payload.get("action") or "").strip().lower() != "status_changed":
        return False
    issue = payload.get("issue") or {}
    if str(issue.get("state") or "").strip().lower() != "open":
        return False
    _num = issue.get("number")
    if _num in (None, ""):
        return False
    _num_s = str(_num).strip()
    _created = str(issue.get("created_at") or "").strip()
    if not _created:
        return False
    try:
        _c = datetime.fromisoformat(_created.replace("Z", "+00:00"))
        if _c.tzinfo is None:
            _c = _c.replace(tzinfo=timezone.utc)
        _age = (datetime.now(timezone.utc) - _c).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return False
    if _age > _STATUS_CHANGED_NEW_ISSUE_WINDOW_SEC or _age < 0:
        return False
    try:
        from src.domains.runtime.public import read_one_any
        if read_one_any("issue_card_exists", (repo_key, _num_s)):
            return False
    except Exception as _ce:  # noqa: BLE001 - 补判探针失败只能放行，不得阻断事件主链
        log.warning(f"Pipeline: issue_card_exists probe failed ({repo_key}#{_num_s}): {_ce}")
        _entry_metrics.record(_entry_metrics.OUTCOME_PROBE_FAILED)
        return False
    evt["type"] = "issue_opened"
    evt["_promoted_from_status_changed"] = True
    _entry_metrics.record(_entry_metrics.OUTCOME_PROMOTED)
    log.info(f"Pipeline: status_changed promoted to issue_opened "
             f"(new issue #{_num_s}, repo={repo_key})")
    return True


def _local_engine_hidden_5294() -> bool:
    """Issue #5294：本机引擎识别是否已关闭（自动选机与失败原因共用的单一判定入口）。"""
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    return disable_recognize_local_engine()


def _auto_pick_excl_local_sql_5294(hidden: bool | None = None) -> str:
    """Issue #5294：engine_id=0 自动选机 SQL 排除本机直连行（credential_id=0）的片段。

    开关关闭 → 空串（SQL 与现状逐字一致，默认零行为变化）；开关开启 → 追加谓词，
    使自动选机选不到本机行，由调用方走显式 engine_unavailable，不回退本机行。
    ``hidden`` 由调用方一次判定后传入，避免同一处反复读配置文件。
    """
    if hidden is None:
        hidden = _local_engine_hidden_5294()
    return " AND credential_id<>0" if hidden else ""


def _engine_unavailable_reason_5294(hidden: bool | None = None) -> str:
    """Issue #5294：engine_unavailable 的显式原因。

    开关开启时必须点明「本机引擎不参与派发」，否则用户按原提示去配本机引擎，
    拿到的仍是同一个空池（原因与结果不符）。
    """
    if hidden is None:
        hidden = _local_engine_hidden_5294()
    msg = "无可用引擎（engine_unavailable），请配置仓库/全局/本机引擎"
    if hidden:
        msg += ("；本机引擎识别已关闭（disable_recognize_local_engine），本机直连引擎"
                "不参与派发，若需该机算力请以 worker 方式注册接入")
    return msg


def _no_remote_online_engine_5294() -> bool:
    """Issue #5294：开关开启且全站已无任何「非本机」在线引擎（远端池为空）。

    用于失败文案与广播池兜底的诚实判定：开关开启后本机直连行不再认领/执行，
    「全站只剩本机在线行」等于没有可认领方——此时不能再报「引擎全部离线」或把任务
    留在 queued（黑洞），必须点明开关并显式失败。
    """
    if not _local_engine_hidden_5294():
        return False
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT COUNT(*) FROM agent_runtimes "
                      "WHERE status='online' AND credential_id<>0")
            return int((c.fetchone() or [0])[0] or 0) == 0
    except Exception as _e:
        log.warning(f"Pipeline: remote online engine count failed (assume none): {_e}")
        return False


def _maybe_autoclose_issue_closed(repo_key: str, event_type: str, evt: dict,
                                  issue_id: str) -> dict:
    """Issue #6020：``issue_closed`` 的真实入口（单一接入点）。

    canonical 归一后，close 统一为 ``issue_closed``；该事件既不在
    ``_STAGE_EVENT_AGENT_MAP``（路由为空、会在 3.2 前 return），现网 L1 规则库也无
    ``issue_closed/close`` 副作用，因此必须独立接入，不能依赖 L1/3.2 兜底。

    仅在 ``issue_closed`` 且命中自动收口（含重复事件短路）时返回 ``handled=True``；
    开关关闭 / 存在在跑节点或代码产物 / 非本事件类型一律 ``handled=False``，调用方
    继续原有逻辑，行为与现状一致。
    """
    _out = {"enabled": False, "applied": False, "skip_existing_close": False,
            "handled": False, "reason": ""}
    if event_type != ISSUE_CLOSED:
        _out["reason"] = "not_issue_closed"
        return _out
    _num = str(issue_id or "").lstrip("#")
    if not is_actionable_issue_number(_num):
        _out["reason"] = "invalid_issue"
        return _out
    try:
        from src.domains.runtime.issue_closed_autoclose import (
            handle_issue_closed_event)
        result = handle_issue_closed_event(repo_key, native_issue_number(_num), evt)
    except Exception as e:  # noqa: BLE001 - 自动收口失败降级为原逻辑，不阻塞事件
        log.warning(f"Pipeline: issue_closed autoclose failed "
                    f"{repo_key}/#{_num}: {e}")
        _out["reason"] = "error"
        return _out
    _out.update(result or {})
    _out["handled"] = bool(_out.get("skip_existing_close"))
    return _out


# 用户回复「所选分支」的标识：三段式等待确认给出 ①② 两个动作项。
_WAITING_SELECTION_MARKERS = {
    "①": "1", "②": "2", "③": "3",
    "选项一": "1", "选项二": "2", "选项三": "3",
    "选项1": "1", "选项2": "2", "选项3": "3",
    "方案一": "1", "方案二": "2", "方案三": "3",
    "方案1": "1", "方案2": "2", "方案3": "3",
}


def _waiting_selection_from_reply(text: str) -> str:
    """从用户回复中解析其选择的动作分支（①/② 或 选项1/2 等）。

    仅做显式标识识别，不猜测自然语言意图；无法识别返回空串，交由 agent 按原文理解。
    """
    _t = str(text or "").strip()
    if not _t:
        return ""
    for _marker, _value in _WAITING_SELECTION_MARKERS.items():
        if _marker in _t:
            return _value
    # 行首单独数字（1./2.）也视为选择；要求同行无其它编号，避免误读行号。
    _m = re.match(r"^\s*([123])[\.、\)]?\s*(?:\S|$)", _t)
    if _m:
        return _m.group(1)
    return ""


def _resume_issue_from_waiting_reply(repo_key: str, issue_number: int,
                                     reply_text: str) -> tuple[bool, str]:
    """处理用户在 ``awaiting_input`` 下的评论回复：解析所选分支并恢复 processing。

    返回 ``(resumed, selection)``。selection 非空表示已消费用户明确所选分支，
    调用方随事件上下文带给后续 agent；恢复只走 ``_resume_issue_waiting`` 单一实现。
    """
    if not is_actionable_issue_number(issue_number):
        return False, ""
    selection = _waiting_selection_from_reply(reply_text)
    try:
        from src.api.issues_center import _resume_issue_waiting
        resumed = _resume_issue_waiting(
            repo_key, native_issue_number(issue_number), preserve_review=True)
    except Exception as _e:
        log.warning(f"Pipeline: issue_comment resume failed: {_e}")
        return False, ""
    return bool(resumed), (selection if resumed else "")


def _resolve_transient_dispatch_retry_5098(engine_id, pool_engine_ids, scene_id,
                                           agent_type, repo_key, user_id,
                                           scene_missing):
    """Issue #5098：绑定引擎全不可达但仅有瞬时原因 → 原始绑定 id 回填池 + 引擎占位。

    仅在「场景池解析为 None」且原始绑定集合只含瞬时不可达原因（offline /
    stale_heartbeat / backend_degraded）时回填：

    - ``engine_id`` 为 None（pick_engine 无可用引擎）→ 取原始绑定首 id 作
      引擎占位，使派发继续入队重试而非提前判死；
    - ``engine_id`` 为 0（plugin broadcast）→ 保留 0，仅回填池供广播认领。

    永久错误（no_tag / scope_mismatch / engine_missing）或非场景任务返回原值，
    调用方保持 #259 立即失败语义。

    本函数不作逻辑复制，统一委托 ``engine_select.resolve_transient_dispatch_retry_5098``。
    """
    from src.domains.runtime.engine.engine_select import (
        resolve_transient_dispatch_retry_5098 as _resolve)
    return _resolve(
        engine_id, pool_engine_ids, scene_id, agent_type,
        repo_key=repo_key, user_id=user_id, scene_missing=scene_missing,
        log_prefix="Pipeline:")


def run_pipeline(raw_body: bytes, headers: dict, account: str = "",
                 repo_key_override: str = "", replay: bool = False,
                 self_loop_clear_bypass: dict = None,
                 defer_rate_limited: bool = False) -> dict:
    """事件处理管道入口：归一化 → 路由 → 存储 → 返回结果

    ``replay=True``：redispatch 重放历史事件（Issue #2381）——重放的是旧评论，
    不是新的用户输入，等待态恢复不得再次消费 pending_review 审核点。
    ``self_loop_clear_bypass``：Issue #4965 owner 受控清除重派的一次性放行坐标
    （repo_key + event_type），仅本次重放有效，用于打破「清除等重派成功、重派等
    清除标记」的死锁；普通重放传 None，守卫语义不变。
    ``defer_rate_limited=True``：bot 建单推荐限流命中时抛 ``BotOpenRateLimited``
    而不是丢弃事件——只有 webhook 收件箱消费侧有延后重投通道，其他调用方传 False。
    """
    result = {"seq": 0, "event_type": "", "skill": "", "repo_key": "", "ok": False}
    state = PipelineState(account=account, defer_rate_limited=defer_rate_limited, headers=headers, raw_body=raw_body, replay=replay, repo_key_override=repo_key_override, result=result, self_loop_clear_bypass=self_loop_clear_bypass)
    for _stage in (_stage_normalize, _stage_admit, _stage_route,
               _stage_guard, _stage_dispatch):
        tag, state = _stage(state)
        if tag is _PIPELINE_STOP:
            return state.result
    return state.result



# ── run_pipeline 段函数（机械拆分，行为不变）──
_PIPELINE_STOP = object()
_PIPELINE_GO = object()

_PIPELINE_STATE_ANNOTATIONS = dict(
    account=str,
    actor=str,
    agent_type=str,
    branch=str,
    defer_rate_limited=bool,
    event_header=str,
    event_type=str,
    evt=dict,
    headers=dict,
    issue_id=str,
    payload=dict,
    raw_body=bytes,
    replay=bool,
    repo_key=str,
    repo_key_override=str,
    repo_name=str,
    result=dict,
    runtime_id=str,
    self_loop_clear_bypass=dict,
    seq=int,
    skill_name=str,
    skill_path=str,
    source=str,
    summary=str,
    title=str,
)


class PipelineState:
    """event_pipeline 十阶段之间传递的显式状态（替代 locals() 快照与 **extra）。

    每个字段由某一阶段写入、由后续阶段读取；``None`` 表示尚未产生该值。
    新增跨阶段字段必须在此声明，未声明字段访问会直接报错，不再被兜底吞掉。
    """
    __slots__ = (
        "_ac",
        "_ac_payload",
        "_ac_pr_num",
        "_ac_pr_text",
        "_ac_res",
        "_act3",
        "_al3",
        "_allow_through",
        "_asg",
        "_asg3",
        "_be",
        "_bind_names_253",
        "_body",
        "_body_io",
        "_body_sha_5480",
        "_bot_usernames_early",
        "_c",
        "_ce_id",
        "_ce_n",
        "_ce_num",
        "_cfp_5480",
        "_changes",
        "_cid",
        "_cinfo_5480",
        "_ckind_5480",
        "_closed",
        "_cmt_read_failed",
        "_cmt_stage",
        "_comment_cid",
        "_comment_hash",
        "_config_result",
        "_content_keys",
        "_ct",
        "_d",
        "_d5208",
        "_dc",
        "_dc2",
        "_dedup_hit",
        "_dedup_ready",
        "_dedup_ts",
        "_dedup_window",
        "_default",
        "_default_skill",
        "_defaults",
        "_defaults_path",
        "_desc",
        "_desc_ed",
        "_dev_action",
        "_dev_cmd",
        "_early_dispatched",
        "_early_issue_id",
        "_edit_key",
        "_entity_type",
        "_event_payload",
        "_excl_local_5294",
        "_exempt_stage",
        "_fdd5208",
        "_first",
        "_fold_res",
        "_gate_fail",
        "_gate_mode",
        "_gate_payload",
        "_guard_row",
        "_handler",
        "_hit_4088",
        "_hit_seq",
        "_hit_seq_4088",
        "_hit_seq_5480",
        "_hit_txt_4088",
        "_hit_txt_5480",
        "_hit_unknown_4088",
        "_idem_key",
        "_iid3",
        "_inc",
        "_inc_fp",
        "_is_bot_actor",
        "_is_personal",
        "_is_pr_sub",
        "_is_scene_recommend",
        "_is_self_loop",
        "_issue_key",
        "_issue_num",
        "_issue_num_int",
        "_issue_qa_skill_early",
        "_issue_scene",
        "_issue_scene_id",
        "_issue_scene_id_early",
        "_issue_scene_uid",
        "_label_changed",
        "_local_off_5294",
        "_loop_meta",
        "_loop_payload",
        "_loop_type",
        "_mapping",
        "_mr",
        "_mr_org",
        "_mr_org_id",
        "_n3",
        "_nd_head",
        "_nd_hit",
        "_nd_info",
        "_nd_kind",
        "_nd_note",
        "_nd_pr",
        "_nd_reason",
        "_no_engine_msg_5294",
        "_node_sid",
        "_node_soul_raw",
        "_note",
        "_note_5480",
        "_note_cid",
        "_note_self_reason",
        "_num3",
        "_num_cl",
        "_num_sre",
        "_o3",
        "_oa",
        "_oa_cl",
        "_oa_ed",
        "_oa_io",
        "_obj",
        "_oc_ids",
        "_p3",
        "_pair_name",
        "_parent",
        "_payload",
        "_payload_bytes",
        "_payload_json",
        "_pes",
        "_ph253",
        "_pi_token",
        "_picked_253",
        "_pipe_skill",
        "_pool_engine_ids",
        "_pool_explicit",
        "_pool_ids_253",
        "_pool_selector",
        "_pool_source",
        "_pr_branch",
        "_pr_branch_early",
        "_pr_issue",
        "_pr_opened_exempt",
        "_pr_sub_action",
        "_pr_sub_before_filter_early",
        "_pr_sub_matches",
        "_pr_sub_matches_before_filter",
        "_pr_sub_matches_early",
        "_pr_sub_payload",
        "_pr_update_triggers",
        "_pre_issue_id",
        "_pre_linked",
        "_pre_payload",
        "_pre_pr_token",
        "_provider",
        "_provider_name",
        "_reason",
        "_reason_4088",
        "_reason_5480",
        "_reason_offline",
        "_rec_no_claimant_5294",
        "_recent_row",
        "_rel_rid",
        "_replay_reason",
        "_res",
        "_resolver",
        "_resume_applied",
        "_resumed",
        "_retry_scheduled",
        "_rid",
        "_rid2",
        "_rid_sre",
        "_rl_body",
        "_rl_payload",
        "_rl_subtask",
        "_row",
        "_same_id",
        "_scene",
        "_scene_ck",
        "_scene_id_for_event",
        "_scene_missing",
        "_scene_route_agent",
        "_selection",
        "_sender3",
        "_seq",
        "_sk",
        "_skill_cleared",
        "_skip_decision",
        "_skip_detail",
        "_snd",
        "_soul_name",
        "_soul_text",
        "_sre_api_token",
        "_sre_exempt_reason",
        "_sre_merge_exempt",
        "_st_sre",
        "_sub_agent",
        "_sub_scene",
        "_sub_sid",
        "_sub_skill",
        "_t3",
        "_tc_cid",
        "_tc_payload",
        "_tc_seq",
        "_tc_status",
        "_td_status",
        "_ts_cid",
        "_ts_payload",
        "_ts_seq",
        "_vcs_source",
        "_wait",
        "_wb",
        "_wb_pr",
        "_window_floor",
        "account",
        "actor",
        "agent_type",
        "backend",
        "bot_usernames",
        "branch",
        "brow",
        "c",
        "defer_rate_limited",
        "engine_id",
        "event_header",
        "event_type",
        "evt",
        "headers",
        "issue_id",
        "obj_attrs",
        "payload",
        "pr_num",
        "pr_obj",
        "raw_body",
        "replay",
        "repo_key",
        "repo_key_override",
        "repo_name",
        "result",
        "row",
        "runtime_id",
        "self_loop_clear_bypass",
        "seq",
        "skill_id",
        "skill_name",
        "skill_path",
        "source",
        "summary",
        "title",
    )
    __annotations__ = build_annotations(__slots__, _PIPELINE_STATE_ANNOTATIONS)
    # run_pipeline 的两个无默认入参：缺一即无法归一化，构造边界即报错。
    __required__ = frozenset({"raw_body", "headers"})

    def __init__(self, **fields):
        init_slotted(self, fields, type(self).__required__)





def _stage_normalize(state):
    # 1. 归一化
    state.event_header, state.source = get_event_header(state.headers)
    state.evt = normalize_event(state.raw_body, state.event_header, state.source)
    state.evt["account"] = state.account
    if state.self_loop_clear_bypass:
        state.evt["_self_loop_clear_bypass"] = state.self_loop_clear_bypass

    state.repo_key = state.repo_key_override or f"{state.source}:{state.evt['repository']}"
    # 统一 repo_key：带平台前缀贯穿（gitcode:owner/repo），与 DB 内部一致
    from src.kernel.repo_key import to_repo_key, split_owner_repo, canonicalize_repo_key, from_repo_key
    state.repo_key = to_repo_key(state.repo_key)
    # Issue #3397：按已存登记归一权威大小写，并回写 evt.repository —— 后续
    # derive_repo_identity 以仓登记写法为唯一事实源，保证 REPO_* 与 VCS 实际路径一致。
    try:
        state.repo_key = canonicalize_repo_key(state.repo_key) or state.repo_key
        if state.evt.get("repository") and "/" in from_repo_key(state.repo_key):
            state.evt["repository"] = from_repo_key(state.repo_key)
    except Exception as e:
        log.warning(f"run_pipeline canonicalize repo_key failed (repo_key={state.repo_key!r}): {e}")
    # Issue #1819：$ACCOUNT 必须是个人账号。入参为空或非法（含 '/'，如仓库全名）时
    # 统一走 resolve_actor_account（actor → Issue creator → 留空并告警），
    # 禁止回退为仓库 owner/全名。
    if not _normalize_account(state.account):
        state.evt["account"] = resolve_actor_account(state.evt, state.repo_key)
    state.event_type = state.evt.get("type", "unknown")

    # 状态变更型投递的“创建语义”补判必须在场景/阶段路由之前完成：否则新单会按
    # issue_updated 走更新分支，跳过建卡与场景推荐，场景绑定永远为空。
    if state.event_type == "issue_updated":
        try:
            if _promote_status_changed_new_issue(state.evt, state.repo_key):
                # 提级后的 issue_opened 不在自循环守卫集合内，由 bot 建单路径统一放行；
                # 两处边界相邻，改守卫名单时要一起核这里（见守卫处注释）。
                state.event_type = state.evt["type"]
        except Exception as _promo_e:  # noqa: BLE001 - 补判失败必须放行，保持原事件类型
            log.warning(f"Pipeline: status_changed promote check failed: {_promo_e}")
    # Issue #5204：push 到达即记录被推送分支的权威 tip。provider 的 MR 记录可能在
    # 同名 head 分支删除重建/force-push 后仍冻结旧 head.sha；记录 push tip 后，
    # 后续 `pulls get` / `pulls files` 在 provider 分支查询滞后时优先采用该 tip 重解析。
    if state.event_type == "push":
        try:
            from src.domains.runtime.vcs.pr_resync import note_push_event
            note_push_event(state.repo_key, state.evt.get("payload") or {})
        except Exception as _push_e:  # noqa: BLE001 - 记录失败不阻断 push 事件处理
            log.warning(f"Pipeline: record push tip failed repo={state.repo_key}: {_push_e}")

    # Issue #3375：note_hook_pr 事件构建期预取 PR 作用域（PR 号 + 本次 diff 文件清单），
    # 供 prompt 输出作用域声明；fail-open，取不到不影响事件处理。
    if state.event_type == "note_hook_pr":
        try:
            _prefetch_pr_scope(state.evt, state.repo_key)
        except Exception as _ps_e:
            log.warning(f"Pipeline: note_hook_pr scope prefetch failed: {_ps_e}")

    # 绑定仓库到日志上下文（事件落库前的前置日志也能带 repo_key）
    try:
        from src.kernel.config import repo_var
        if state.repo_key:
            repo_var.set(state.repo_key)
    except Exception:
        pass
    log.info(f"Pipeline: start, raw_type={state.event_header}, source={state.source}, repo={state.evt['repository']}")

    # Issue #6102：PR 合入 → 原子关闭创建阶段登记的「合入后自动关闭」关联 Issue。
    # 必须在台账/路由的早退分支之前执行（自家 merge 回流会被台账拦截，但关闭仍需落地）。
    # Issue #2075：先终结「折叠进该承载 PR」的被折叠 Issue（PR 侧 folded-in / Issue 侧
    # folded-into），再走关联 Issue 自动关闭。
    if state.event_type == "pull_request_merged":
        try:
            state._ac_payload = state.evt.get("payload", {}) or {}
            state._ac_pr_num, _ = _extract_pr_number(state.evt, state._ac_payload, state.event_type)
            if state._ac_pr_num:
                from src.domains.runtime.pr_issue_auto_close import (
                    close_pending_on_merge, finalize_folded_on_merge)
                state._ac_pr_text = ""
                for _obj_key in ("pull_request", "merge_request", "object_attributes"):
                    state._obj = state._ac_payload.get(_obj_key)
                    if not isinstance(state._obj, dict):
                        continue
                    for _body_key in ("body", "description", "content"):
                        state._body = state._obj.get(_body_key)
                        if isinstance(state._body, str) and state._body.strip():
                            state._ac_pr_text = state._body
                            break
                    if state._ac_pr_text:
                        break
                state._fold_res = finalize_folded_on_merge(state.repo_key, state._ac_pr_num,
                                                     pr_text=state._ac_pr_text)
                if state._fold_res.get("finalized"):
                    log.info(f"Pipeline: folded terminal on merge repo={state.repo_key} "
                             f"pr=#{state._ac_pr_num} result={state._fold_res}")
                state._ac_res = close_pending_on_merge(state.repo_key, state._ac_pr_num)
                if state._ac_res.get("closed") or state._ac_res.get("failed") or state._ac_res.get("skipped"):
                    log.info(f"Pipeline: pr auto-close on merge repo={state.repo_key} "
                             f"pr=#{state._ac_pr_num} result={state._ac_res}")
            else:
                log.info(f"Pipeline: pr auto-close skip — merge payload has no PR number "
                         f"repo={state.repo_key}")
        except Exception as _ac_e:  # noqa: BLE001 - 自动关闭失败不得阻断合并事件处理
            log.warning(f"Pipeline: pr auto-close on merge failed (allow-through) "
                        f"repo={state.repo_key}: {_ac_e}")

    return _PIPELINE_GO, state

def _stage_admit(state):
    # Issue #89: 提前解析 issue_id 供 skipped 事件审计（所有提前 return 路径共用）
    # Issue #5468 A/B：PR 类事件走 PR 专用解析，排除 Note Hook 评论 id / issues 列表
    # 背景引用；API 兜底带 token，确保 API-only 关联 Issue 在此也能解析。
    state._pre_payload = state.evt.get("payload", {}) or {}
    state._pre_pr_token = _repo_token_for_linked_issue(state.repo_key) if state.event_type in PR_EVENT_TYPES else ""
    _pre_reason: dict = {}
    state._pre_issue_id = _resolve_pre_issue_id(
        state.event_type, state._pre_payload, state.repo_key, state.evt.get("issue_id", ""), state._pre_pr_token,
        reason_out=_pre_reason)
    # 派发快照据此写出真实的 ISSUE_LINK_MISSING_REASON（多候选 ≠ 无关联）。
    if _pre_reason.get("reason"):
        state.evt["_issue_link_missing_reason"] = _pre_reason["reason"]
    try:
        from src.kernel.config import issue_var
        if state._pre_issue_id:
            issue_var.set(state._pre_issue_id)
    except Exception:
        pass
    # Issue #6880：merged 无显式 closing/linked 关联 → 不派发、仅留证。合入的自动关闭/
    # 折叠收口在上面按 PR 号已完成，不依赖该关联；正文里提到的编号不构成归因依据。
    if state.event_type == "pull_request_merged" and not state._pre_issue_id \
            and not state.replay and not state.evt.get("issue_id"):
        from src.api.event_store import append_skipped_event
        append_skipped_event(
            state.repo_key, state.event_type, "merged_no_explicit_issue_link",
            detail="phase=precheck reason=no_closing_or_linked_issue body_text_not_used",
            issue_id="")
        state.result["skipped"] = "merged_no_explicit_issue_link"
        log.info(f"Pipeline: pull_request_merged skipped — no explicit closing/linked issue "
                 f"(repo={state.repo_key}); body text is not used for attribution")
        return _PIPELINE_STOP, state
    # Issue #7267：PR 打开事件无结构化关联 → 显式降级并记录原因。正文 #N 只作提示，
    # 不派发 issue 场景、不按正文编号生成工作区；PR 审查仍按 PR 维度继续。
    if state.event_type == "pull_request_opened" and not state._pre_issue_id \
            and not state.evt.get("issue_id"):
        _opened_pr_num, _ = _extract_pr_number(state.evt, state._pre_payload, state.event_type)
        _opened_reason = _pre_reason.get("reason") or "missing_related_issue"
        log.warning(f"Pipeline: pull_request_opened has no structured related Issue "
                    f"(repo={state.repo_key} pr={_opened_pr_num or '-'} "
                    f"reason={_opened_reason}); body #N is hint only, "
                    f"issue scenario and issue workspace skipped")
    # Issue #6715：建单 trigger_pipeline=false 已持久化 no-dispatch 标记——VCS 回投的
    # issue_opened 回声到达派发入口时直接跳过，既不产生 events 行也不选任何默认场景。
    # 挂单显式触发会先清除标记再走内部同步触发链，因此不受此守卫影响。
    if state.event_type == "issue_opened" and state._pre_issue_id:
        try:
            from src.domains.runtime.issues_center import is_issue_dispatch_suppressed
            if is_issue_dispatch_suppressed(state.repo_key, state._pre_issue_id):
                from src.api.event_store import append_skipped_event
                append_skipped_event(
                    state.repo_key, state.event_type, "trigger_pipeline_false",
                    detail=(f"phase=dispatch reason=trigger_pipeline_false "
                            f"source={state.source} issue={state._pre_issue_id}"),
                    issue_id=state._pre_issue_id)
                state.result["skipped"] = "trigger_pipeline_false"
                log.info(f"Pipeline: issue_opened ({state._pre_issue_id}) skipped — "
                         f"trigger_pipeline=false no-dispatch marker, repo={state.repo_key}")
                return _PIPELINE_STOP, state
        except Exception as _nd_e:  # noqa: BLE001 - 标记读失败不得阻断正常派发
            log.warning(f"Pipeline: no-dispatch marker check failed (allow-through): {_nd_e}")

    # Issue #5468：PR 订阅事件的伪 issue_id 不承载真实 Issue 号，提前把关联 Issue
    # 挂到事件上，供 PR 订阅派发（含多场景 extra / 重派）注入数字 ISSUE_NUMBER。
    if state.event_type in PR_EVENT_TYPES and state._pre_issue_id:
        state._pre_linked = str(state._pre_issue_id).lstrip("#")
        if _is_native_issue_ident(state._pre_linked):
            state.evt["_pr_sub_linked_issue"] = state._pre_linked

    # sre 关闭态豁免（sre_merge_exempt 模块）：PR 合入回流既可能被 bot 自循环 /
    # 出站台账两道守卫当回声吞掉，也会因「合入时平台自己先关单」把 stage 写成
    # pending_review/done 而使阶段矩阵无路由。这里在守卫之前一次性判定，三处入口
    # （自循环、出站台账、阶段矩阵）共用同一结论，避免各写一份判据漂移。
    state._sre_merge_exempt = False
    if state.event_type == "pull_request_merged" and state._pre_issue_id:
        try:
            from src.domains.runtime.sre_merge_exempt import allow_sre_after_close
            state._sre_merge_exempt, state._sre_exempt_reason = allow_sre_after_close(
                state.repo_key, state._pre_issue_id, require_merge=False)
            state.evt["_sre_exempt_reason"] = state._sre_exempt_reason
            if state._sre_merge_exempt:
                state.evt["_sre_merge_exempt"] = True
                log.info(f"Pipeline: sre exempt-after-close applied for {state._pre_issue_id} "
                         f"repo={state.repo_key} — merge event routes to sre despite closed issue")
            else:
                log.info(f"Pipeline: sre exempt-after-close not applied for {state._pre_issue_id} "
                         f"repo={state.repo_key} reason={state._sre_exempt_reason}")
        except Exception as _se_e:
            log.warning(f"Pipeline: sre exempt-after-close precheck failed: {_se_e}")

    if not state.evt["repository"] or state.event_type == "unknown":
        log.info(f"Pipeline skipped: repository='{state.evt['repository']}' or event_type='{state.event_type}' not recognized")
        from src.api.event_store import append_skipped_event
        append_skipped_event(state.repo_key, state.event_type, "unrecognized_event", issue_id=state._pre_issue_id)
        return _PIPELINE_STOP, state
    # 提前解析 actor + bot 判定（Issue #318：1.5 预匹配需区分 bot/非 bot）
    state.actor = resolve_actor(state.evt.get("payload", {}), state.evt)
    log.info(f"Pipeline: actor={state.actor}, event_type={state.event_type}")
    state._bot_usernames_early = []
    if state.actor:
        from src.domains.mgmt.public import get_all_bot_usernames  # 跨域走 owner public
        state._bot_usernames_early = get_all_bot_usernames()
    state._is_bot_actor = state.actor in state._bot_usernames_early if state.actor else False

    # Issue #5304：PR merged 事件自动回写关联需求单状态（消除人工 confirm-done 依赖）。
    # 放在路由前且不改 stage，保留 QA→SRE 派发链路；幂等（条件 UPDATE 只命中
    # active/processing），有在跑任务节点时 noop，避免把在途单提前收口。
    if state.event_type == "pull_request_merged" and state._pre_issue_id \
            and is_actionable_issue_number(str(state._pre_issue_id).lstrip("#")):
        try:
            state._wb_pr = _extract_pr_number(state.evt, state.evt.get("payload", {}) or {}, state.event_type)[0]
            from src.domains.runtime.issues_center import writeback_issue_on_pr_merged
            state._wb = writeback_issue_on_pr_merged(
                state.repo_key, state._pre_issue_id, state._wb_pr,
                source="pull_request_merged")
            log.info(f"Pipeline: PR merged writeback repo={state.repo_key} "
                     f"issue={state._pre_issue_id} pr={state._wb_pr or '?'} -> {state._wb}")
        except Exception as _wb_e:
            log.warning(f"Pipeline: PR merged writeback failed "
                        f"repo={state.repo_key} issue={state._pre_issue_id}: {_wb_e}")

    # Issue #4170：交付终态（承载 PR 已 merged + Issue 仓库态 closed）后 issue_comment
    # 仅记录、不派发——在派发入口单点短路（早于 2.0b 的等待态恢复，避免复位审核点）。
    # 事件仍写 events(status='skipped')/event_skipped，审计可查；非终态行为不变。
    if state.event_type == "issue_comment" and state._pre_issue_id \
            and is_actionable_issue_number(state._pre_issue_id.lstrip("#")):
        try:
            from src.domains.runtime.issues_center import is_issue_delivery_terminal
            if is_issue_delivery_terminal(state.repo_key, state._pre_issue_id):
                # Issue #5304 复审：cancelled/failed 单的用户追补消息应由下方
                # 「待补投守卫」落库、resume 时补投；不能被交付终态守卫先短路，
                # 否则「已合 PR + 仓库 closed」的终态单评论永不进入补投队列。
                state._td_status = ""
                try:
                    from src.api.session_store import get_issue_status
                    state._td_status = str(get_issue_status(state.repo_key, state._pre_issue_id) or "")
                except Exception:
                    state._td_status = ""
                if state._td_status in ("cancelled", "failed"):
                    log.info(f"Pipeline: #4170 terminal guard skips {state._td_status} "
                             f"issue={state._pre_issue_id} (fall through to pending replay)")
                else:
                    state._ts_payload = state.evt.get("payload", {}) or {}
                    state._ts_cid = ""
                    try:
                        from src.kernel.repo_key import parse_repo_key
                        from src.kernel.outbound_ledger import extract_event_content_id
                        state._ts_cid = extract_event_content_id(parse_repo_key(state.repo_key)[0], state._ts_payload)
                    except Exception as _ts_ce:
                        log.warning(f"Pipeline: terminal guard comment id resolve failed: {_ts_ce}")
                    from src.api.event_store import append_terminal_suppressed_event
                    state._ts_seq = append_terminal_suppressed_event(
                        state.repo_key, event_type=state.event_type,
                        title=state.evt.get("title", "") or state.event_type,
                        issue_id=state._pre_issue_id, source=state.source, actor=state.actor,
                        summary=f"@{state.actor} 评论了 Issue {state._pre_issue_id}（交付终态，仅记录不派发）",
                        payload=state._ts_payload, entity_type="issue", comment_id=state._ts_cid)
                    state.result["seq"] = state._ts_seq if state._ts_seq > 0 else 0
                    state.result["skipped"] = "terminal_delivery_suppressed"
                    log.info(f"Pipeline: issue_comment terminal suppressed — repo={state.repo_key}, "
                             f"issue={state._pre_issue_id}, comment={state._ts_cid or '?'}, seq={state.result['seq']} "
                             f"(recorded only, no dispatch / no stage reset)")
                    return _PIPELINE_STOP, state
        except Exception as _ts_e:
            log.warning(f"Pipeline: terminal delivery guard failed (allow-through): {_ts_e}")

    # Issue #6880：PR note 自派发抑制——必须先于 1.5 PR 订阅预匹配。预匹配对 bot actor
    # 在自循环/台账守卫之前就派发 QA 审查，bot 自己带 grape-auto-comment 标记的回执
    # 会因此再触发一轮（同 head 反复复审）。重放（replay）是受控重派，不在此拦截。
    if state.event_type == "note_hook_pr" and not state.replay:
        state._note_self_reason = _note_self_dispatch_reason(
            state.repo_key, state.event_type, state.evt.get("payload", {}) or {}, state._bot_usernames_early)
        if state._note_self_reason:
            from src.api.event_store import append_skipped_event
            append_skipped_event(
                state.repo_key, state.event_type, state._note_self_reason,
                detail="phase=precheck self_generated=true reason=self_dispatch_note",
                issue_id=state._pre_issue_id)
            state.result["skipped"] = state._note_self_reason
            state._note_cid = str(((state.evt.get("payload") or {}).get("object_attributes") or {})
                            .get("id") or "")
            log.info(f"Pipeline: PR note self-dispatch suppressed ({state._note_self_reason}) "
                     f"repo={state.repo_key} issue={state._pre_issue_id or '-'} comment={state._note_cid or '?'}")
            return _PIPELINE_STOP, state
    # 1.5 PR 订阅预匹配（仅 bot actor：绕过自循环检测让 bot PR 也能触发 QA；
    #   人类用户跳过预派发，由主路由单次派发——Issue #318 修复双重派发）
    state._pr_branch_early = resolve_pr_target_branch(state.evt)
    if state._pr_branch_early and not state.evt.get("branch"):
        state.evt["branch"] = state._pr_branch_early
    if state.event_type in PR_EVENT_TYPES:
        # PR 订阅触发条件：
        # - pull_request_opened：新建 PR，必定有首次 commit → 订阅
        # - pull_request_updated：有新 commit（oldrev 非空或有 commits 字段）或目标分支变化
        #   （Issue #4185：仅改目标分支也必须按新分支重新匹配）→ 订阅；两者皆无则跳过
        # - pull_request_merged：已合并，审查无意义 → 不订阅
        state._pr_sub_payload = state.evt.get("payload", {}) or {}
        state._pr_sub_action = str(state._pr_sub_payload.get("_raw_action", "") or
                             (state._pr_sub_payload.get("object_attributes", {}) or {}).get("action", "")).lower()
        if state.event_type == "pull_request_merged" or state._pr_sub_action == "merge":
            log.info(f"Pipeline: PR subscription skip: merged (no need to review)")
            state._pr_sub_matches_early = []
        elif state._pr_sub_action == "update" and state.event_type == "pull_request_updated":
            if not _pr_update_triggers_subscription(state._pr_sub_payload):
                log.info(f"Pipeline: PR subscription skip: no_commit_on_pr_update "
                         f"(action=update, no new commit, target branch unchanged)")
                state._pr_sub_matches_early = []
            else:
                state._pr_sub_matches_early = _match_pr_subscription(state.repo_key, state.evt, state.event_type, state._pr_branch_early)
        else:
            state._pr_sub_matches_early = _match_pr_subscription(state.repo_key, state.evt, state.event_type, state._pr_branch_early)
        if state._pr_sub_matches_early:
            state._issue_scene_id_early = ""
            if state._pre_issue_id:
                try:
                    from src.api.session_store import get_issue_scene
                    state._issue_scene_id_early, _ = get_issue_scene(state.repo_key, state._pre_issue_id)
                except Exception:
                    pass
            # Issue #426：PR 绑定 Issue 即过滤同场景/同 skill 订阅场景（绑 Issue = 问题已被
            # 他人解决，无需再被订阅唤醒），其余场景并行共存
            state._issue_qa_skill_early = ""
            if state._issue_scene_id_early:
                state._issue_qa_skill_early = _scene_qa_skill(state.repo_key, state._issue_scene_id_early, state._pr_sub_matches_early)
            state._pr_sub_before_filter_early = state._pr_sub_matches_early
            state._pr_sub_matches_early = _filter_pr_sub_matches(state._pr_sub_matches_early, state._issue_scene_id_early, bool(state._issue_scene_id_early), state._issue_qa_skill_early)
            if not state._pr_sub_matches_early and state._pr_sub_before_filter_early:
                from src.api.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, "pr_sub_filtered_bound_issue",
                                     issue_id=state._pre_issue_id)
            # Issue #4385：1.5 预派发通道去重闸门（派发前按
            # (repo, pr, head_sha, skill) 短窗判重，命中丢弃并留痕）
            state._pr_sub_matches_early = _gate_pr_review_matches(
                state.repo_key, state.evt, state.event_type, state._pr_sub_matches_early)
            if state._pr_sub_matches_early:
                if state._is_bot_actor:
                    state._early_dispatched = set()
                    for _extra in state._pr_sub_matches_early:
                        _dispatch_pr_subscription_extra(state.repo_key, state.evt, state.event_type, _extra)
                        state._early_dispatched.add(_extra[0])
                    state.evt["_pr_sub_early_dispatched"] = state._early_dispatched
                    log.info(f"Pipeline: PR subscription pre-match -> scenes={[m[0] for m in state._pr_sub_matches_early]} (bot actor, before self-loop check)")
                else:
                    log.info(f"Pipeline: PR subscription pre-match skipped (actor={state.actor} not bot, deferred to main route)")

    # 2.0b 开发者指令检测（/done /cancel /resume）+ 澄清/审核回复自动恢复
    # 等待态恢复标记：用户澄清回复把 awaiting_input 翻回 processing 后，
    # 本期台账（2.0a）跳过不再成立（线段恢复 > 台账抑制，见 issue-comment-resume-outbound-ledger-fix-design.md）
    # Issue #4063：pending_review 审核点不被评论消费，故此处恢复只覆盖 awaiting_input。
    state._resume_applied = False
    # R20.6.2: 开发者指令检测移到自循环检测之前——用户指令优先处理，不因自循环检测被跳过
    # Issue #453 修复点 2（S4，审查 D1）：指令与状态变更通道身份前置校验——bot actor
    # （含 agent 引用用户原文的回声，原文里的指令关键词）不参与指令解析与澄清恢复，
    # 否则 bot 评论含"确认完成"仍会先执行 confirm_issue_done 再被 1418 入口拦截
    # （副作用已发生）。仅人类 actor 的指令语义生效。
    if state.event_type in _COMMENT_EVENT_TYPES and not state._is_bot_actor:
        try:
            state._payload = state.evt.get("payload", {}) or {}
            state._oa = state._payload.get("object_attributes", {}) or {}
            state._note = str(state._oa.get("note") or (state._payload.get("comment") or {}).get("body") or state._payload.get("body") or "")

            # Issue #51: 开发者指令检测（/done /cancel /resume）——整条评论即指令才算
            state._dev_cmd = parse_developer_command(state._note)
            state._dev_action = command_action(state._dev_cmd)
            state._issue_num = ""
            try:
                # 编号解析与主路由同源（resolve_issue_id），不再手写字段链：GitCode Note Hook
                # 只在 issue.iid 给出号，手写链读成空串会把 /done /cancel /resume 与「澄清回复
                # 自动恢复」整段静默跳过，随后按 stage 路由 no route。
                state._issue_num = _comment_issue_ident(state._payload)
            except Exception:
                pass
            if is_native_issue_ident(state._issue_num):
                # Issue #3055：数字→int、平台 ident→str（对外 int 契约保留）
                state._issue_num_int = native_issue_number(state._issue_num)
                if state._dev_action == "confirm_done":
                    from src.api.issues_center import CONFIRMABLE_ISSUE_STATUSES, confirm_issue_done
                    # extra_statuses：显式确认要连「等用户」/待审核这些在途态一起收敛，
                    # 否则 UPDATE 不命中只写 stage=done，留下 status 未变 + stage=done 的错位。
                    confirm_issue_done(state.repo_key, state._issue_num_int, confirmed_by="issue_comment",
                                       extra_statuses=CONFIRMABLE_ISSUE_STATUSES)
                    log.info(f"Issue #{state._issue_num} confirmed done via issue comment")
                    from src.api.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "user_confirm_done")
                    return _PIPELINE_STOP, state
                elif state._dev_action == "cancel_task":
                    from src.api.issues_center import cancel_issue_task
                    cancel_issue_task(state.repo_key, state._issue_num_int)
                    log.info(f"Issue #{state._issue_num} cancelled via issue comment")
                    from src.api.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "user_cancel")
                    return _PIPELINE_STOP, state
                elif state._dev_action == "resume_task":
                    # 与卡片恢复按钮共用 issue_resume_core：未命中（completed/processing）
                    # 不伪记「已恢复」，记 user_resume_noop。
                    from src.domains.runtime.issue_resume import issue_resume_core
                    state._res = issue_resume_core(state.repo_key, state._issue_num_int)
                    log.info(f"Issue #{state._issue_num} resume via issue comment: "
                             f"affected={state._res.get('affected')} "
                             f"stage={state._res.get('resume_stage') or '-'} "
                             f"dispatch={state._res.get('dispatch')} replayed={state._res.get('replayed')}")
                    from src.api.event_store import append_skipped_event
                    if state._res.get("affected"):
                        # 状态与补投已落地，但续派失败不能记成「已恢复」。
                        state._reason = ("user_resume_dispatch_failed"
                                   if state._res.get("dispatch") == "failed" else "user_resume")
                    else:
                        state._reason = "user_resume_noop"
                    append_skipped_event(state.repo_key, state.event_type, state._reason)
                    return _PIPELINE_STOP, state
            # 澄清回复自动恢复（§3.6）：非 bot 用户评论且 issue 处 awaiting_input → processing。
            # bot 自评在下方 2.0 自循环检测跳过；note_hook_pr 不适用（PR 讨论非 issue 澄清）。
            # Issue #2381：redispatch 重放旧评论（replay=True）不是新的用户输入。
            # Issue #4063：issue_comment 等**非审核事件**一律不得消费在位审核点——
            # 仅 review-pass / review-reject / 审核点内容变更可驱动 pending_review 流转，
            # 评论（含 Agent 自身评论）只追加活动记录，审核点稳定驻留。故这里恒
            # preserve_review=True（只恢复 awaiting_input，保留 pending_review）。
            if state.event_type == "issue_comment" and is_actionable_issue_number(state._issue_num):
                state._resumed, state._selection = _resume_issue_from_waiting_reply(
                    state.repo_key, state._issue_num, state._note)
                if state._resumed:
                    state._resume_applied = True  # 等待态恢复已消费用户输入 → 2.0a 台账跳过不成立
                    if state._selection:
                        # 消费用户所选分支：随事件上下文传给本次恢复派发的 agent。
                        state.evt["_awaiting_selection"] = state._selection
                    log.info(f"Pipeline: issue #{state._issue_num} awaiting_input → processing "
                             f"(issue_comment reply, pending_review preserved, "
                             f"selection={state._selection or '-'})")
        except Exception as e:
            log.warning(f"Pipeline: developer command / resume check failed: {e}")

    # Issue #5304：cancelled/failed 终态单的用户评论不丢弃，落「待补投」事件，
    # resume 时按 seq 去重补投（新单派发正常，故障面仅限终态单追补）。
    # 放在开发者指令之后：/resume 等指令仍即时生效，普通追补消息才入待补投队列。
    return _stage_admit_2(state)

def _stage_admit_2(state):
    if state.event_type == "issue_comment" and state._pre_issue_id and not state._is_bot_actor \
            and is_actionable_issue_number(str(state._pre_issue_id).lstrip("#")):
        try:
            from src.api.session_store import get_issue_status
            state._tc_status = str(get_issue_status(state.repo_key, state._pre_issue_id) or "")
            if state._tc_status in ("cancelled", "failed"):
                state._tc_payload = state.evt.get("payload", {}) or {}
                state._tc_cid = ""
                try:
                    from src.kernel.repo_key import parse_repo_key
                    from src.kernel.outbound_ledger import extract_event_content_id
                    state._tc_cid = extract_event_content_id(parse_repo_key(state.repo_key)[0], state._tc_payload)
                except Exception as _tc_ce:
                    log.warning(f"Pipeline: terminal pending comment id resolve failed: {_tc_ce}")
                from src.api.event_store import append_terminal_suppressed_event
                state._tc_seq = append_terminal_suppressed_event(
                    state.repo_key, event_type=state.event_type,
                    title=state.evt.get("title", "") or state.event_type,
                    issue_id=state._pre_issue_id, source=state.source, actor=state.actor,
                    summary=f"@{state.actor} 评论了终态 Issue {state._pre_issue_id}（待 resume 补投）",
                    payload=state._tc_payload, entity_type="issue", comment_id=state._tc_cid,
                    reason="issue_terminal_pending")
                if state._tc_seq == 0:
                    # Issue #5304 复审：events 行写入失败（仅落 event_skipped 审计）时
                    # 不得假装已入待补投队列（seq=0 却报 issue_terminal_pending = 静默
                    # 丢弃边角）。显式告警后放行后续处理，避免把失败伪装成「已排队」。
                    log.warning(f"Pipeline: issue_comment pending replay INSERT failed "
                                f"repo={state.repo_key} issue={state._pre_issue_id} status={state._tc_status} "
                                f"comment={state._tc_cid or '?'} (event_skipped audit only, "
                                f"allow-through)")
                else:
                    state.result["seq"] = state._tc_seq if state._tc_seq > 0 else abs(state._tc_seq)
                    state.result["skipped"] = "issue_terminal_pending"
                    log.info(f"Pipeline: issue_comment pending replay recorded repo={state.repo_key} "
                             f"issue={state._pre_issue_id} status={state._tc_status} seq={state.result['seq']}")
                    return _PIPELINE_STOP, state
        except Exception as _tc_e:
            log.warning(f"Pipeline: issue terminal pending guard failed (allow-through): {_tc_e}")

    # 2.0 自循环检测（R20.6.1/R18.6.8: 统一走 handler.is_self_loop_actor()）
    # 路径 A（bot token）：actor in bot_usernames → skip
    # 路径 B（user token）：四条件组合判断 → skip
    # 通过 resolve_config_level 获取配置级别，创建对应 handler 判断
    if state.actor and state.repo_key:
        # Issue #453: 评论类事件入口统一拦截——actor 命中 bot 用户名表（managed_repos.bot_username
        # + 全局 bot）即自循环，不依赖 resolve_config_level 的级别分派。背景：issue-372 的
        # read_stored_token() 会把托管人 PAT 抄写进 devops_agent_session，使新托管仓库的级别
        # 解析返回 session → SessionTokenHandler.is_self_loop_actor 降级不检测 → bot 评论闭环死循环。
        # 本拦截在 2.0b 之后（保留开发者指令/澄清恢复处理），覆盖评论族与状态变更族；
        # issue_opened 的「## 父任务」子任务豁免与 1.5 PR 订阅预匹配（pull_request_* 族）不受影响。
        # Issue #5365：账号级 bot 自写评论同样标 self_generated，与 L1 正文
        # 前缀识别口径一致（Spec 技术方案 1），便于审计区分来源。
        if state.event_type in _COMMENT_EVENT_TYPES and state._is_bot_actor:
            if isinstance(state.evt.get("payload"), dict):
                state.evt["payload"]["self_generated"] = True
                state.evt["payload"]["self_generated_role"] = str(state.actor or "")
        # 事件集合与路径 B / handler fallback 共用 kernel.SELF_LOOP_EVENT_TYPES（单一事实源）；
        # issue_opened 刻意不在集合内——入口补判把 status_changed 提级成 issue_opened 后，
        # bot 建单仍要走场景推荐。
        if _should_skip_self_loop(state.event_type, state._is_bot_actor):
            # Issue #4965：owner 受控清除重派的一次性放行只覆盖评论族；
            # 状态变更族（issue_updated / issue_closed）仍直接拦截。
            if state.event_type in _COMMENT_EVENT_TYPES and _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                log.info(f"Pipeline: self-loop guard bypassed for authorized clear redispatch "
                         f"(actor={state.actor}, repo={state.repo_key})")
            else:
                # 状态变更族（issue_updated / issue_closed）一并拦截：bot 关单/改状态后，VCS 会把
                # 该动作作为状态变更事件回投，若只拦评论族，自家关单会被当成外部事件再派一轮
                # （关单 → issue_updated → 交给 issue 角色 → 重开 + 重复答复）。
                # 状态变更不需要「开发者指令/澄清恢复」语义，直接跳过安全；issue_opened 不在
                # 名单里，bot 建单仍要走场景推荐。
                _record_self_loop_skip(state.repo_key, state.event_type, state.actor, state._pre_issue_id or "")
                return _PIPELINE_STOP, state
        try:
            from src.kernel.token_resolver import TokenResolver, create_action_handler
            from src.domains.mgmt.public import create_provider_from_repo_key
            state._provider = create_provider_from_repo_key(state.repo_key)
            state._resolver = TokenResolver(state._provider)
            state._config_result = state._resolver.resolve_config_level(state.repo_key)
            state._config_result.issue_id = state._pre_issue_id or ""
            if state._config_result.level:
                state._handler = create_action_handler(state._config_result)
                if state._handler:
                    # 多任务豁免：bot 创建的子任务 issue_opened（body 含「## 父任务」）不跳过
                    state._allow_through = False
                    if state.event_type == "pull_request_merged" and state.evt.get("_sre_merge_exempt"):
                        # sre 关闭态豁免：本仓 bot 自己合入的 PR 不是回声，而是
                        # sre 收尾的唯一触发器；只放行 merge→sre 这一条（routing 侧
                        # 已把 agent 锁到 sre），其它 agent 的回声拦截不变。
                        state._allow_through = True
                    elif state.event_type == "issue_opened" and state._is_bot_actor:
                        # Issue #565: bot 创建的建单 issue_opened 一律放行 → 进入流水线触发
                        # 智能推荐（VOD 判定场景写 scene_id）。评论族拦截（上方）不动，
                        # 防死循环最后闸门保留。
                        state._allow_through = True
                        state.evt["_bot_opened"] = True  # 推荐完成回调据此短路执行棒（不重派 VOD）
                    elif state.event_type == "issue_opened" and state._config_result.level != "user":
                        try:
                            state._payload = state.evt.get("payload", {}) or {}
                            state._oa = state._payload.get("object_attributes", {}) or {}
                            state._body = state._oa.get("description", "") or ""
                            if "## 父任务" in state._body:
                                state._allow_through = True
                        except Exception:
                            pass
                    if state._allow_through:
                        if state.evt.get("_sre_merge_exempt"):
                            log.info(f"Pipeline: self-loop guard bypassed for sre exempt-after-close "
                                     f"(actor={state.actor}, repo={state.repo_key}, merge→sre)")
                        elif state.evt.get("_bot_opened"):
                            log.info(f"Pipeline: bot={state.actor} opened issue, allow through for scene recommend (Issue #565)")
                        else:
                            log.info(f"Pipeline: bot={state.actor} created subtask issue, allow through")
                    else:
                        state._is_self_loop = state._handler.is_self_loop_actor(state.actor, state.event_type, state._config_result)
                        if state._is_self_loop:
                            state._loop_type = "self_loop_path_b" if state._config_result.level == "user" else "self_loop"
                            if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                                log.info(f"Pipeline: self-loop guard bypassed for authorized clear redispatch "
                                         f"(actor={state.actor}, level={state._config_result.level}, repo={state.repo_key})")
                            else:
                                log.info(f"Pipeline skip: self-loop detected (actor={state.actor}, level={state._config_result.level}, repo={state.repo_key})")
                                from src.api.event_store import append_skipped_event
                                append_skipped_event(state.repo_key, state.event_type, state._loop_type, state.actor, issue_id=state._pre_issue_id)
                                return _PIPELINE_STOP, state
        except Exception as _e:
            # 降级：handler 调用失败时 fallback 到原有逻辑
            log.warning(f"Pipeline: handler.is_self_loop_actor failed, fallback to legacy check: {_e}")
            # fallback: 路径 A 原有检测
            state.bot_usernames = state._bot_usernames_early
            if state.actor in state.bot_usernames:
                state._allow_through = False
                if state.event_type == "pull_request_merged" and state.evt.get("_sre_merge_exempt"):
                    # 同主路径：bot 合入回流放行给 sre（仅 merge→sre）
                    state._allow_through = True
                elif state.event_type == "issue_opened":
                    # Issue #565: bot 建单 issue_opened 一律放行（与主路径同构）→ 智能推荐
                    state._allow_through = True
                    state.evt["_bot_opened"] = True
                if state._allow_through:
                    if state.evt.get("_sre_merge_exempt"):
                        log.info(f"Pipeline: self-loop guard bypassed for sre exempt-after-close "
                                 f"(fallback, actor={state.actor}, repo={state.repo_key})")
                    else:
                        log.info(f"Pipeline: bot={state.actor} opened issue, allow through for scene recommend (fallback, Issue #565)")
                elif _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                    log.info(f"Pipeline: self-loop guard bypassed for authorized clear redispatch "
                             f"(fallback, actor={state.actor}, repo={state.repo_key})")
                else:
                    log.info(f"Pipeline skip: bot={state.actor} self-action (fallback)")
                    from src.api.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "self_loop", state.actor, issue_id=state._pre_issue_id)
                    return _PIPELINE_STOP, state
            # fallback: 路径 B 原有检测
            if _is_path_b_self_loop(state.repo_key, state.actor, state.event_type, state._pre_issue_id or ""):
                if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                    log.info(f"Pipeline: path B self-loop guard bypassed for authorized clear redispatch "
                             f"(fallback, actor={state.actor}, repo={state.repo_key})")
                else:
                    log.info(f"Pipeline skip: path B self-loop detected (fallback, actor={state.actor}, repo={state.repo_key})")
                    from src.api.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "self_loop_path_b", state.actor, issue_id=state._pre_issue_id)
                    return _PIPELINE_STOP, state
    # 2.0a 系统回帖标记检测：含 <!-- grape-auto-comment --> 的评论是系统自动回帖的回声，跳过
    # Issue #372: 标记检测在自循环检测之后——自循环检测优先处理 bot actor，标记检测处理系统回帖回声
    # Issue #453 代发台账（读侧）：查表插在 marker 检测之前——台账是主判定（精确 ID 命中），
    # marker 降级为 fallback（GitHub 等不净化 HTML 注释的平台仍有效；GitCode 必 miss）。
    # 查表异常/未命中一律放行，兜底判断（bot 名单，2.0 节已先行）接手。
    # issue_opened 特例（S16-3）：「## 父任务」多任务豁免优先于台账——我们建的子任务 issue 在台账
    # 必有记录，但多任务模式恰恰依赖"bot 建子 issue → webhook 触发子流水线"，先判豁免再查表。
    # _grape_internal_trigger：建单入口的同步直调（issue 刚入账、立即要开工）——跳过台账判定。
    if state.event_type == "issue_opened":
        try:
            state._payload = state.evt.get("payload", {}) or {}
            if not state._payload.get("_grape_internal_trigger"):
                state._oa_io = state._payload.get("object_attributes", {}) or {}
                state._body_io = str(state._oa_io.get("description") or state._payload.get("issue", {}).get("body") or "")
                if "## 父任务" not in state._body_io:
                    from src.kernel.repo_key import parse_repo_key
                    state._provider_name = parse_repo_key(state.repo_key)[0] if state.repo_key else ""
                    from src.kernel.outbound_ledger import is_our_outbound
                    state._issue_key = str(state._oa_io.get("iid") or state._oa_io.get("number")
                                     or (state._payload.get("issue", {}) or {}).get("number") or "")
                    if state._issue_key and is_our_outbound(state._provider_name, state.repo_key, "issue", state._issue_key):
                        if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                            log.info(f"Pipeline: outbound ledger guard bypassed for authorized clear "
                                     f"redispatch (issue_opened, issue={state._issue_key}, repo={state.repo_key})")
                        else:
                            log.info(f"Pipeline skip: outbound ledger hit (issue_opened, issue={state._issue_key}, repo={state.repo_key})")
                            from src.api.event_store import append_skipped_event
                            append_skipped_event(state.repo_key, state.event_type, "outbound_ledger_hit", issue_id=state._pre_issue_id or state._issue_key)
                            return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: outbound ledger issue_opened check failed (allow-through): {e}")
    # 2.0c Issue #565: bot 建单推荐仓级滑动窗口限流——放行后、路由判定前。
    # 同 repo_key 60s 内最多 5 条 bot 建单进推荐（防 bot 批量建单打爆模型调用），
    # 超限记 event_skipped(bot_open_recommend_rate_limited) 并终止（进程内 dict，不进 DB）。
    # 「## 父任务」子任务开单是多任务流水线内部通道，不占推荐配额。
    if state.event_type == "issue_opened" and state._is_bot_actor:
        state._rl_subtask = False
        try:
            state._rl_payload = state.evt.get("payload", {}) or {}
            state._rl_body = str((state._rl_payload.get("object_attributes", {}) or {}).get("description", "")
                           or (state._rl_payload.get("issue", {}) or {}).get("body") or "")
            if "## 父任务" in state._rl_body:
                state._rl_subtask = True
        except Exception:
            pass
        if not state._rl_subtask and _bot_open_recommend_rate_limited(state.repo_key):
            if state.defer_rate_limited:
                state._wait = _bot_open_recommend_retry_after(state.repo_key)
                log.info(f"Pipeline defer: bot open recommend rate limited "
                         f"(repo={state.repo_key}, actor={state.actor}, issue={state._pre_issue_id}, "
                         f"retry_after={state._wait:.1f}s)")
                raise BotOpenRateLimited(state.repo_key, state._wait, issue_id=state._pre_issue_id)
            log.info(f"Pipeline skip: bot open recommend rate limited (repo={state.repo_key}, actor={state.actor}, issue={state._pre_issue_id})")
            from src.api.event_store import append_skipped_event
            append_skipped_event(state.repo_key, state.event_type, "bot_open_recommend_rate_limited", state.actor, issue_id=state._pre_issue_id)
            return _PIPELINE_STOP, state
    # Issue #453 台账（读侧新增）：issue_closed / PR 族——关闭与 PR 事件的
    # 回流对账（老问题 3/26 顺手覆盖）。查表异常一律放行，PR 订阅预匹配（1.5 节）不受影响。
    # S19：issue_reopened / issue_assigned / issue_labeled 元数据回声——update_issue
    # 非 body 修改记 issue_meta（编号键），命中即拦（bot 接管/reopen/打标签回声）。
    # S24 精确语义（修订）：PR opened 是"新的合入请求"，一律放行给审查——不再按 actor
    # 区分。旧口径只豁免 bot actor，于是经平台代建、用发起人 token 建出来的 PR
    # （回流 actor 是人）在台账命中后被当回声吞掉，三条审查一条都不派（实测事故形态）。
    # 台账对 PR 族只保留 updated/merged 的用途：拦"纯文本编辑回声"与"我们自动合并的回流"。
    # 重复派发由派发侧承担——订阅通道按 (repo, pr, head_sha, skill) 去重闸门，主路由有
    # 阶段/活跃事件闸门，故 opened 放行不会造成同轮重复审查。
    # S26/E2 精确语义：pull_request_updated 命中台账时若有新 commit（oldrev/commits）
    # 放行给 qa 复审（Issue #46 QA↔coding 回流闭环）——拦回声（纯文本编辑）不拦流转。
    # Issue #4185：目标分支变化属人工动作（非系统回声），与「有新 commit」同等放行，
    # 否则台账会在 PR 订阅匹配前拦下，目标分支订阅仍不触发。
    # 审查 D2 修正：事件名对齐 event_types.py 真实值（pull_request_opened/updated/merged，
    # 原 pr_opened/pr_updated/pr_merged 为不存在的假名——该段曾是死代码）。
    if state.event_type in ("issue_closed", "pull_request_opened", "pull_request_updated", "pull_request_merged",
                      "issue_reopened", "issue_assigned", "issue_labeled"):
        try:
            state._payload = state.evt.get("payload", {}) or {}
            # 任何作者新开的 PR 都要送审：代建 PR 用的是发起人 token，回流 actor 是人，
            # 旧口径（仅 bot 豁免）会把这类 PR 的 opened 当回声吞掉。见上方 S24 修订说明。
            state._pr_opened_exempt = (state.event_type == "pull_request_opened")
            # Issue #4185：单点触发判定（有新 commit 或目标分支变化），与 1.5 预匹配/主路由同口径
            state._pr_update_triggers = (state.event_type == "pull_request_updated"
                                   and _pr_update_triggers_subscription(state._payload))
            if state.evt.get("_sre_merge_exempt"):
                # sre 关闭态豁免：平台代发的自合并必然命中 pr_merge 台账，但这条回流
                # 正是 sre 收尾的输入，不能当回声吞掉（只放行 merge→sre）。
                log.info(f"Pipeline: outbound ledger guard bypassed for sre exempt-after-close "
                         f"(event={state.event_type}, repo={state.repo_key})")
            if not state._pr_opened_exempt and not state._pr_update_triggers \
                    and not state.evt.get("_sre_merge_exempt"):
                from src.kernel.repo_key import parse_repo_key
                state._provider_name = parse_repo_key(state.repo_key)[0] if state.repo_key else ""
                from src.kernel.outbound_ledger import is_our_outbound
                state._oa_cl = state._payload.get("object_attributes", {}) or {}
                state._num_cl = str(state._oa_cl.get("iid") or state._oa_cl.get("number")
                              or (state._payload.get("issue", {}) or {}).get("number") or "")
                if state._num_cl:
                    if state.event_type == "issue_closed":
                        state._ct = "issue_close"
                    elif "merge" in state.event_type:
                        state._ct = "pr_merge"
                    elif state.event_type.startswith("pr") or state.event_type.startswith("pull_request"):
                        state._ct = "pr"
                    else:
                        state._ct = "issue_meta"  # reopened / assigned / labeled
                    if is_our_outbound(state._provider_name, state.repo_key, state._ct, state._num_cl):
                        if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                            log.info(f"Pipeline: outbound ledger guard bypassed for authorized clear "
                                     f"redispatch ({state._ct}, num={state._num_cl}, repo={state.repo_key})")
                        else:
                            log.info(f"Pipeline skip: outbound ledger hit ({state._ct}, num={state._num_cl}, repo={state.repo_key})")
                            from src.api.event_store import append_skipped_event
                            append_skipped_event(state.repo_key, state.event_type, "outbound_ledger_hit", issue_id=state._pre_issue_id or state._num_cl)
                            return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: outbound ledger close/pr check failed (allow-through): {e}")
    if state.event_type in _COMMENT_EVENT_TYPES:
        try:
            state._payload = state.evt.get("payload", {}) or {}
            from src.kernel.repo_key import parse_repo_key
            state._provider_name = parse_repo_key(state.repo_key)[0] if state.repo_key else ""
            from src.kernel.outbound_ledger import is_our_outbound, extract_event_content_id, content_hash_md5
            state._cid = extract_event_content_id(state._provider_name, state._payload)
            state._note = str((state._payload.get("object_attributes") or {}).get("note")
                        or (state._payload.get("comment") or {}).get("body") or state._payload.get("body") or "")
            if state._cid and is_our_outbound(state._provider_name, state.repo_key, "issue_comment", state._cid,
                                        content_hash=content_hash_md5(state._note)):
                if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                    log.info(f"Pipeline: outbound ledger guard bypassed for authorized clear "
                             f"redispatch (issue_comment id={state._cid}, repo={state.repo_key})")
                elif state.event_type == "issue_comment" and state._resume_applied:
                    # 等待态用户澄清回复已消费（awaiting_input → processing；pending_review 保留）：
                    # 台账记录源于「经 grape VCS 代理（git-repo API）代发的用户回复」，非 bot/系统自回帖，
                    # 恢复优先于台账抑制（issue-comment-resume-outbound-ledger-fix-design.md RC-A）。bot 自回帖
                    # 已在更早的 2.0 自循环检测被拦，不会走到此豁免。
                    log.info(f"Pipeline: outbound ledger hit but resume supersedes "
                             f"(user clarification reply consumed for issue={state._pre_issue_id}), allow through")
                else:
                    log.info(f"Pipeline skip: outbound ledger hit (id={state._cid}, repo={state.repo_key}, event={state.event_type})")
                    from src.api.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "outbound_ledger_hit", issue_id=state._pre_issue_id)
                    return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: outbound ledger check failed (allow-through): {e}")
        try:
            state._payload = state.evt.get("payload", {}) or {}
            state._oa = state._payload.get("object_attributes", {}) or {}
            state._note = str(state._oa.get("note") or (state._payload.get("comment") or {}).get("body") or state._payload.get("body") or "")
            if "<!-- grape-auto-comment -->" in state._note:
                if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                    log.info(f"Pipeline: auto-comment marker guard bypassed for authorized clear "
                             f"redispatch, event={state.event_type}")
                else:
                    log.info(f"Pipeline skip: system auto-comment marker detected, event={state.event_type}")
                    from src.api.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "system_auto_comment", issue_id=state._pre_issue_id)
                    return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: auto-comment marker check failed: {e}")

    # 2.0a2 R12.9: issue_updated description 编辑标记检测——agent 编辑 issue description 的回声
    # Issue #453 代发台账（读侧，S14）：编辑回声无 comment_id，按 (repo+剥离 marker 指纹) 对账；
    # 指纹不匹配只告警不拦（is_our_outbound 内部实现），ID 精确命中才拦。
    return _stage_admit_3(state)

def _stage_admit_3(state):
    if state.event_type == "issue_updated":
        try:
            state._payload = state.evt.get("payload", {}) or {}
            from src.kernel.repo_key import parse_repo_key
            state._provider_name = parse_repo_key(state.repo_key)[0] if state.repo_key else ""
            from src.kernel.outbound_ledger import is_our_outbound, content_hash_md5
            state._oa_ed = state._payload.get("object_attributes", {}) or {}
            state._desc_ed = _issue_description_text(state._payload)
            state._edit_key = str(state._oa_ed.get("iid") or state._oa_ed.get("number")
                            or (state._payload.get("issue", {}) or {}).get("number") or "")
            if state._desc_ed and state._edit_key:
                if is_our_outbound(state._provider_name, state.repo_key, "issue_edit", state._edit_key,
                                   content_hash=content_hash_md5(state._desc_ed)):
                    if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                        log.info(f"Pipeline: outbound ledger guard bypassed for authorized clear "
                                 f"redispatch (issue_edit, issue={state._edit_key}, repo={state.repo_key})")
                    else:
                        log.info(f"Pipeline skip: outbound ledger hit (issue_edit, issue={state._edit_key}, repo={state.repo_key})")
                        from src.api.event_store import append_skipped_event
                        append_skipped_event(state.repo_key, state.event_type, "outbound_ledger_hit", issue_id=state._pre_issue_id)
                        return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: outbound ledger issue_edit check failed (allow-through): {e}")
        try:
            state._payload = state.evt.get("payload", {}) or {}
            state._desc = _issue_description_text(state._payload)
            if "<!-- grape-auto-comment -->" in state._desc:
                if _self_loop_clear_bypass_allows(state.evt, state.repo_key, state.event_type):
                    log.info(f"Pipeline: auto-comment marker guard bypassed for authorized clear "
                             f"redispatch (issue_updated), event={state.event_type}")
                else:
                    log.info(f"Pipeline skip: auto-comment marker in issue_updated description, event={state.event_type}")
                    from src.api.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "system_auto_comment", issue_id=state._pre_issue_id)
                    return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: issue_updated marker check failed: {e}")

    # 2.1 issue_updated 纯标签变更（changes.labels 有变化、其余内容未动）→ bot 打标签回声，跳过
    if state.event_type == "issue_updated":
        try:
            state._payload = state.evt.get("payload", {}) or {}
            state._changes = state._payload.get("changes", {}) or {}
            state._content_keys = [k for k in ("title", "description") if k in state._changes]
            state._label_changed = "labels" in state._changes
            if state._label_changed and not state._content_keys:
                log.info(f"Pipeline skip: issue_updated with only label change (likely bot label echo)")
                from src.api.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, "label_only_change", issue_id=state._pre_issue_id)
                return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: issue_updated label-only check failed: {e}")

    # 2.15 Issue #5365：评论族环路 parent/loop 元数据 + 阈值终止。
    # 来源契约（见 event_scope 模块 docstring）：原生 note hook 不携带线程祖先，
    # 平台不臆造 loop 深度；仅当携带祖先信息的调用方在 payload/object_attributes
    # 显式提供 parent_comment_id/loop_depth 时才参与判定。常规评论无该字段 → 空
    # meta，不改变行为；达阈值者派发前终止并留痕，作为 L1 前缀过滤/派发去重之外
    # 的可选双保险。
    if state.event_type in _COMMENT_EVENT_TYPES:
        try:
            from src.kernel.event_scope import (
                comment_loop_metadata, is_comment_loop_exceeded)
            state._loop_payload = state.evt.get("payload", {}) or {}
            state._loop_meta = comment_loop_metadata(state._loop_payload)
            if state._loop_meta:
                state._loop_payload.setdefault("_loop", {}).update(state._loop_meta)
                state.evt["payload"] = state._loop_payload
                if is_comment_loop_exceeded(state._loop_meta.get("loop_depth", 0)):
                    from src.api.event_store import append_skipped_event
                    append_skipped_event(
                        state.repo_key, state.event_type, "comment_loop_exceeded",
                        detail=(f"parent_comment_id="
                                f"{state._loop_meta.get('parent_comment_id', '')} "
                                f"loop_depth={state._loop_meta.get('loop_depth', 0)}"),
                        issue_id=state._pre_issue_id)
                    state.result["skipped"] = "comment_loop_exceeded"
                    log.info(f"Pipeline skip: comment loop depth exceeded "
                             f"(event={state.event_type}, issue={state._pre_issue_id}, "
                             f"loop_depth={state._loop_meta.get('loop_depth', 0)}, repo={state.repo_key})")
                    return _PIPELINE_STOP, state
        except Exception as _loop_e:
            log.warning(f"Pipeline: comment loop metadata check failed (allow-through): {_loop_e}")

    # Issue #6020：issue_closed 的真实入口——必须在阶段路由早退（无路由）与 L1
    # 规则库之外独立接入，否则「开关开启→自动收口」在真实事件路径不可达。
    # 仅命中收口/重复事件时短路；开关关闭或存在在跑节点/代码产物时 handled=False，
    # 继续后续 L1/路由逻辑，行为与现状一致。
    # ``replay=True`` 是 redispatch 对历史事件的重放（Issue #2381）：重放旧的
    # issue_closed 会错误取消当前活跃卡片，且 cancelled 不可逆，故重放一律跳过。
    if state.event_type == ISSUE_CLOSED and not state.replay:
        state._ac = _maybe_autoclose_issue_closed(state.repo_key, state.event_type, state.evt, state._pre_issue_id)
        if state._ac.get("handled"):
            log.info(f"Pipeline: issue_closed autoclose "
                     f"{state.repo_key}/#{state._pre_issue_id} reason={state._ac.get('reason')} "
                     f"(skip remaining pipeline)")
            from src.api.event_store import append_skipped_event
            append_skipped_event(state.repo_key, state.event_type,
                                 f"issue_closed_autoclose:{state._ac.get('reason')}",
                                 issue_id=state._pre_issue_id)
            state.result["skipped"] = f"issue_closed_autoclose:{state._ac.get('reason')}"
            return _PIPELINE_STOP, state
    # 2.2 L1 事件准入过滤（Issue #49，可配置规则 event_action_filter）
    # 按 action + 操作者 + changes 判定：过滤无意义动作、edit 需 description 变更、PR update 按操作者、
    # close 副作用-only（执行关闭后短路不进入 agent）。
    # Issue #2381/#4965 并集：replay=True 是 redispatch 对历史事件的重放（清除自循环
    # 后必须真实重建派发），不是新的用户输入——L1「无变化/无意义动作」过滤只针对
    # 新 webhook 输入，重放不得在此被静默吞掉。
    if not state.replay:
        try:
            from src.api.event_rule import evaluate_event_action
            state._vcs_source = state.evt.get("source", "") or ""
            state._d = evaluate_event_action(
                state.event_type, state.evt.get("payload", {}) or {},
                vcs_source=state._vcs_source,
                # Issue #6072：复用上面已取的 bot 名单，避免评论作者过滤再查一次库。
                bot_usernames=set(state._bot_usernames_early) if state.actor else None)
            if state._d["decision"] == "skip":
                log.info(f"Pipeline skip: {state._d['reason']} (event_action_filter, actor={state._d['actor_type']})")
                from src.api.event_store import append_skipped_event
                from src.domains.runtime.pipeline.dispatch_closure import (
                    PHASE_PRECHECK, decision_skip)
                state._skip_decision = decision_skip(state._d["reason"], PHASE_PRECHECK)
                state._skip_detail = ""
                if state._d.get("self_generated"):
                    state._skip_detail = (f"self_generated=true "
                                    f"role={state._d.get('self_generated_role', '')}")
                append_skipped_event(
                    state.repo_key, state.event_type, state._d["reason"],
                    detail=(f"phase={state._skip_decision['phase']} "
                            f"reason={state._skip_decision['reason']} {state._skip_detail}").strip(),
                    issue_id=state._pre_issue_id)
                return _PIPELINE_STOP, state
            if state._d["decision"] == "side_effect":
                # 执行副作用后短路：close → close_issue_tasks
                if state._d.get("side_effect") == "close_issue_tasks":
                    try:
                        from src.api.issues_center import close_issue_tasks
                        state._ce_id = (state.evt.get("payload", {}) or {}).get("object_attributes", {}) or {}
                        state._ce_num = str(state._ce_id.get("iid") or state._ce_id.get("number") or "").lstrip("#")
                        if is_actionable_issue_number(state._ce_num):
                            state._ce_n = close_issue_tasks(state.repo_key, native_issue_number(state._ce_num))
                            log.info(f"Pipeline (L1 side_effect): closed tasks for issue #{state._ce_num} ({state._ce_n} rows)")
                    except Exception as _ce:
                        log.warning(f"Pipeline L1 side_effect close_issue_tasks failed: {_ce}")
                else:
                    log.info(f"Pipeline side_effect: {state._d['side_effect'] or 'n/a'} (event_action_filter)")
                from src.api.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, f"side_effect:{state._d.get('side_effect', '')}",
                                     issue_id=state._pre_issue_id)
                return _PIPELINE_STOP, state
        except Exception as e:
            log.warning(f"Pipeline: event_action_filter check failed: {e}")

    return _PIPELINE_GO, state

def _stage_route(state):
    # 3. 路由判定（D9 阶段矩阵 + 非 Issue 静态映射，替代 agent_type.subscribe_events，见 vod-skill-upgrade-plan §3.0.4）
    state._is_scene_recommend = False  # 智能推荐模式标记
    if state.event_type == "issue_opened":
        # Issue #627 方案 C / #5252：发布子单由发布入口直通 sre（创建时已 stage=sre +
        # 派发 sre a2a），平台 webhook 回声不再路由 vod/智能推荐，避免二次派发污染子单
        # 时间线。判定须先于 set_issue_stage / 路由。
        state._rel_rid = resolve_issue_id(state.evt.get("payload", {}) or {}) or state.evt.get("issue_id", "")
        if state._rel_rid:
            try:
                from src.domains.runtime.issues_center import is_release_subissue
                if is_release_subissue(state.repo_key, state._rel_rid):
                    log.info(f"Pipeline: release sub-issue {state._rel_rid} skip vod "
                             f"(direct sre dispatch, Issue #627 Plan C)")
                    from src.api.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "release_subissue",
                                         issue_id=state._rel_rid)
                    return _PIPELINE_STOP, state
            except Exception as _rel_e:
                log.warning(f"Pipeline: release sub-issue check failed, fallback to vod: {_rel_e}")
        # Issue #2118 复审修复：路由使用「等待后的场景绑定」结果。原先在
        # 重试等待之前判定 org 场景，Task Center 建单竞态下 scene_id 尚未落库，
        # 组织 Issue 会被当成普通 Issue 落到 vod。
        state.agent_type, _existing_scene, state._is_scene_recommend = \
            _resolve_issue_opened_agent(state.repo_key, state.evt)
        if state.agent_type != "vod":
            log.info(f"Pipeline: issue_opened scene first node -> {state.agent_type} (scene entry role)")
        else:
            log.info("Pipeline: issue_opened -> VOD (stage init)")
        # project-info 后台刷新（服务端 codegraph 生成基线，不阻塞 webhook；见 codegraph-builder-plan.md）
        # Issue #200: 传入 bot token，私有仓库 git fetch 需认证 header
        try:
            from src.domains.runtime.project_info.builder import maybe_refresh_project_info
            from src.kernel.repo import Repo
            state._pi_token = Repo(state.repo_key).bot_token
            threading.Thread(target=maybe_refresh_project_info, args=(state.repo_key, state._pi_token), daemon=True).start()
        except Exception as e:
            log.warning(f"Pipeline: project-info refresh trigger failed: {e}")
    else:
        if state.event_type in PR_EVENT_TYPES:
            state._default = PR_DEFAULT_AGENT
        elif state.event_type in ISSUE_EVENT_TYPES:
            state._default = "issue"          # Issue 类事件无关联 issue 时默认 Issue Agent（审视）
        else:
            state._default = NON_ISSUE_EVENT_ROUTE.get(state.event_type, "")
        state.agent_type = _resolve_issue_stage_agent(state.repo_key, state.event_type, state.evt.get("payload", {}) or {}, state._default,
                                                pre_issue_id=state._pre_issue_id)
        if state.evt.get("_sre_merge_exempt"):
            # 关闭态豁免：合入回流按阶段矩阵往往查不到 agent（stage=pending_review/done
            # 映射为空）。豁免判据已确认有 sre 节点且 sre 未跑过，这里只把路由锁到 sre。
            state._scene_route_agent = state.agent_type
            state.agent_type = "sre"
            log.info(f"Pipeline: sre exempt-after-close routing override "
                     f"'{state._scene_route_agent}' -> 'sre' (repo={state.repo_key})")
        log.info(f"Pipeline: routing result -> agent_type='{state.agent_type}'")
    # 合入回流重放：sre 已经跑过（或已发布）时阶段矩阵仍会把合入事件路由到 sre，
    # 再派一次等于二次部署。豁免判据已给出「已处理」结论，这里按重放跳过并留痕。
    if (state.event_type == "pull_request_merged" and state.agent_type == "sre"
            and state.evt.get("_sre_exempt_reason") in ("sre_already_ran", "release_done")):
        log.info(f"Pipeline: merge replay for {state._pre_issue_id or ''} -> skip sre dispatch "
                 f"(reason={state.evt.get('_sre_exempt_reason')})")
        from src.api.event_store import append_skipped_event
        state._replay_reason = str(state.evt.get("_sre_exempt_reason") or "sre_already_ran")
        append_skipped_event(state.repo_key, state.event_type, state._replay_reason, issue_id=state._pre_issue_id)
        return _PIPELINE_STOP, state
    # 仓库级事件订阅匹配（提前，供 fallback 与双路径共用）：
    # - 主路由为空 → 订阅兜底（现状）
    # - 主路由非空且订阅命中不同 Agent → 双路径并行（event-routing-subscription-design.md §2.2）
    state._pr_branch = resolve_pr_target_branch(state.evt)
    if state._pr_branch and not state.evt.get("branch"):
        state.evt["branch"] = state._pr_branch
    # PR 订阅与 stage matrix 路由并行共存（Issue #426：PR 关联 Issue 时不再整体放弃）：
    # - 主路由为空（PR 无关联 Issue）→ 第一个匹配作为主 agent（原行为）
    # - 主路由非空（PR 关联 Issue，stage matrix 已设 agent_type）→ 订阅场景全部走
    #   _dispatch_pr_subscription_extra 并行派发（a2a_event），与主路由 agent 互不干扰；
    #   仅当主路由已派发 QA 时跳过同场景订阅（避免同场景重复审查）
    # 1.5 预匹配仅 bot actor 时预派发（Issue #318），
    # 人类用户只走主路由单次派发。
    if state.event_type in PR_EVENT_TYPES:
        # PR 订阅触发条件（与 1.5 预匹配口径一致）：
        # - pull_request_merged：已合并，审查无意义 → 不订阅
        # - pull_request_updated：无新 commit 且目标分支未变 → 不订阅
        state._pr_sub_payload = state.evt.get("payload", {}) or {}
        state._pr_sub_action = str(state._pr_sub_payload.get("_raw_action", "") or
                             (state._pr_sub_payload.get("object_attributes", {}) or {}).get("action", "")).lower()
        if state.event_type == "pull_request_merged" or state._pr_sub_action == "merge":
            state._pr_sub_matches = []
        elif state._pr_sub_action == "update" and state.event_type == "pull_request_updated":
            state._pr_sub_matches = (_match_pr_subscription(state.repo_key, state.evt, state.event_type, state._pr_branch)
                               if _pr_update_triggers_subscription(state._pr_sub_payload) else [])
        else:
            state._pr_sub_matches = _match_pr_subscription(state.repo_key, state.evt, state.event_type, state._pr_branch)
        if state._pr_sub_matches:
            # Issue #426：仅当主路由已派发 QA 时排除同场景（原为无条件排除 Issue 场景）
            state._issue_scene_id = ""
            if state._pre_issue_id:
                try:
                    from src.api.session_store import get_issue_scene
                    state._issue_scene_id, _ = get_issue_scene(state.repo_key, state._pre_issue_id)
                except Exception:
                    pass
            # Issue #426：PR 绑定 Issue 即过滤同场景/同 skill 订阅场景
            state._pr_sub_matches_before_filter = state._pr_sub_matches
            state._pr_sub_matches = _filter_pr_sub_matches(
                state._pr_sub_matches, state._issue_scene_id, bool(state._issue_scene_id),
                (_scene_qa_skill(state.repo_key, state._issue_scene_id, state._pr_sub_matches)
                 if state._issue_scene_id else ""))
            if not state._pr_sub_matches and state._pr_sub_matches_before_filter:
                from src.api.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, "pr_sub_filtered_bound_issue",
                                     issue_id=state._pre_issue_id)
            # Issue #318 兜底去重：排除 1.5 预匹配已派发的场景（防御 bot actor 未被自循环拦截的边缘情况）
            state._early_dispatched = state.evt.get("_pr_sub_early_dispatched")
            if state._early_dispatched:
                state._pr_sub_matches = [m for m in state._pr_sub_matches if m[0] not in state._early_dispatched]
            # Issue #4385：主路由通道去重闸门（首场景主事件与 extra 补派共用，
            # 派发前按 (repo, pr, head_sha, skill) 短窗判重，命中丢弃并留痕）
            state._pr_sub_matches = _gate_pr_review_matches(
                state.repo_key, state.evt, state.event_type, state._pr_sub_matches)
            if state._pr_sub_matches:
                if not state.agent_type:
                    state._first = state._pr_sub_matches[0]
                    state.evt["_pr_sub_scene_id"] = state._first[0]
                    state.evt["_pr_sub_skill"] = state._first[1]
                    state.evt["_pr_sub_engine_ids"] = state._first[2]
                    if state._first[3]:
                        state.evt["_pr_sub_sre_skill"] = state._first[3]
                        state.evt["_pr_sub_sre_engine_ids"] = state._first[4]
                    # 多场景补派（#318 回归修复）：人类用户只走主路由，若只取 _first
                    # 则第 2+ 场景失去唯一触发通道（修复前靠 1.5 预匹配 bug 路径捎带）。
                    # 对称 bot 路径的 1.5 预派发：剩余场景走 _dispatch_pr_subscription_extra
                    # 并行派发（a2a_event）。单场景时 [1:] 为空，不产生额外事件（禁令：
                    # 单场景不得双重触发——#318 修复成果的锁死不变量）。
                    # bot actor 不可达此分支（自循环检测已 return），行为零变化。
                    for _extra in state._pr_sub_matches[1:]:
                        _dispatch_pr_subscription_extra(state.repo_key, state.evt, state.event_type, _extra)
                    state.agent_type = "qa"
                    log.info(f"Pipeline: PR subscription triggered -> scene={state._first[0]} agent=qa branch={state._pr_branch}")
                else:
                    # Issue #426：主路由已由 stage matrix 设定（PR 关联 Issue）——
                    # PR 订阅场景全部并行派发（a2a_event），主路由 agent 正常处理
                    for _extra in state._pr_sub_matches:
                        _dispatch_pr_subscription_extra(state.repo_key, state.evt, state.event_type, _extra)
                    log.info(f"Pipeline: PR subscription parallel dispatch -> scenes={[m[0] for m in state._pr_sub_matches]} (main='{state.agent_type}')")
    state._sub_agent = _match_repo_subscription(state.repo_key, state.event_type, state._pr_branch)
    if not state.agent_type:
        # 主路由为空 → 订阅兜底
        if state._sub_agent:
            state.agent_type = state._sub_agent
            log.info(f"Pipeline: repo subscription matched (fallback) -> agent_type='{state._sub_agent}'")
    elif state._sub_agent and state._sub_agent != state.agent_type:
        # 双路径并行：主路由 agent 正常处理 + 订阅 Agent 独立分派
        _dispatch_subscription_agent(state.repo_key, state.evt, state.event_type, state._sub_agent, state.agent_type)
        log.info(f"Pipeline: subscription double-path -> extra event for '{state._sub_agent}' (main='{state.agent_type}')")
    # The Issue #544 L4 fallback (dispatch sre for every merged PR with no route) is
    # removed: on prod it produced ~900 tasks a month across 52 repos, most of them
    # empty spins on weekly-XX merges. An unmatched merge now falls through to the
    # no-route branch below (event_skipped: issue_done). Repos that need
    # deploy-after-merge must configure sre in their PR / repo subscription.
    if not state.agent_type:
        state._reason = "issue_done" if (state.event_type in ISSUE_EVENT_TYPES or state.event_type in PR_EVENT_TYPES) else "no_route"
        # Issue #6072：评论族因无活跃阶段被拦时留精确 skip 原因（区别于 issue_done），
        # 便于台账区分「任务已终结」与「评论无阶段可派发」。
        if state.event_type in _COMMENT_EVENT_TYPES and state._pre_issue_id:
            try:
                from src.api.session_store import get_issue_stage_read as _gis_cmt
                state._cmt_stage, state._cmt_read_failed = _gis_cmt(state.repo_key, state._pre_issue_id)
                if not state._cmt_stage and not state._cmt_read_failed:
                    state._reason = "no_active_stage"
            except Exception as _nas_e:
                log.warning(f"Pipeline: no-active-stage reason check failed: {_nas_e}")
        log.info(f"Pipeline: no route for type={state.event_type} ({state._reason}), skip")
        from src.api.event_store import append_skipped_event
        append_skipped_event(state.repo_key, state.event_type, state._reason, issue_id=state._pre_issue_id)
        return _PIPELINE_STOP, state
    # Issue #6072：上游 Agent 唤起前的业务增量校验——评论内容 + Issue 阶段/状态
    # 未变化时视为无新增业务动作，跳过重复派发并留精确 skip 原因。放在阶段初始化
    # （3.1）之前，使用评论到达时的权威快照，避免补建阶段改写指纹。
    if state.event_type in _COMMENT_EVENT_TYPES and state._pre_issue_id and state.agent_type and not state.replay:
        try:
            from src.domains.runtime.pipeline.comment_increment import (
                evaluate_comment_increment)
            state._inc = evaluate_comment_increment(
                state.repo_key, state._pre_issue_id, state.event_type, state.agent_type,
                state.evt.get("payload", {}) or {}, actor=state.actor)
            state._inc_fp = state._inc.get("fingerprint") or {}
            if state._inc_fp and isinstance(state.evt.get("payload"), dict):
                state.evt["payload"]["_comment_increment"] = state._inc_fp
            if state._inc.get("skip"):
                from src.api.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, state._inc["reason"],
                                     detail=state._inc.get("detail", ""),
                                     issue_id=state._pre_issue_id)
                state.result["skipped"] = state._inc["reason"]
                log.info(f"Pipeline skip: {state._inc['reason']} (issue={state._pre_issue_id}, "
                         f"agent={state.agent_type}, {state._inc.get('detail', '')}, repo={state.repo_key})")
                return _PIPELINE_STOP, state
        except Exception as _inc_e:
            log.warning(f"Pipeline: comment increment check failed (allow-through): {_inc_e}")

    # 3.1 Issue 生命周期阶段初始化（D8/D9）：issue_opened 建 vod 阶段；其余命中 vod 且无记录时补建
    from src.api.session_store import set_issue_stage
    if state.event_type == "issue_opened":
        state._rid = resolve_issue_id(state.evt.get("payload", {})) or state.evt.get("issue_id", "")
        if state._rid:
            state._asg = _fetch_issue_assignee(state.repo_key, state._rid)
            # Issue #49: assignee 为空时 fallback 到 issue 创建者（actor），而非仓库 owner
            if not state._asg:
                state._asg = state.actor or ""
                if state._asg:
                    log.info(f"Pipeline: issue_assignee API empty, fallback to actor={state._asg} for {state._rid}")
            set_issue_stage(state.repo_key, state._rid, state.agent_type or "vod", state.agent_type or "vod", assignee=state._asg)
            log.info(f"Pipeline: issue_state init {state.agent_type or 'vod'} for {state._rid} assignee={state._asg or 'none'}")
            # 子任务识别：Issue body 含 "## 父任务" + Issue 链接 → 标记 parent_issue_id
            state._parent = _parse_parent_issue_from_payload(state.evt.get("payload", {}) or {})
            if state._parent:
                try:
                    from src.api.session_store import set_parent_issue
                    set_parent_issue(state.repo_key, state._rid, state._parent)
                    log.info(f"Pipeline: subtask detected, issue={state._rid} parent={state._parent}")
                except Exception:
                    pass
    elif state.agent_type == "vod":
        from src.api.session_store import get_issue_stage
        state._rid2 = resolve_issue_id(state.evt.get("payload", {}) or {}) or state.evt.get("issue_id", "")
        if state._rid2 and not get_issue_stage(state.repo_key, state._rid2):
            set_issue_stage(state.repo_key, state._rid2, "vod", "vod")
            log.info(f"Pipeline: issue_state init vod for {state._rid2}")
    # PR merged 跳过 QA 直接路由 SRE：补推 stage →sre（原由 QA A2A handoff 推进）
    # Issue #6141：推进条件由 `stage == "qa"` 放宽为「阶段未到 sre 且 Issue 未被标记
    # 为已发布」，覆盖结单侧已自动关单收口（pending_review/issue_closed、completed/
    # issue_closed）的形态；已到 sre/done 或已完成发布时 _merged_release_pending=False
    # 幂等跳过，避免重复推进/部署。
    if state.event_type == "pull_request_merged" and state.agent_type == "sre":
        # 与 1606 行路由处一致的 PR 感知解析链：merge payload 的 object_attributes.iid
        # 是 PR 号，resolve_issue_id 会跳过（其 docstring 自警告此陷阱）→ 必须先用
        # resolve_pr_issue_id（title #N / 分支 issue-N / 正文/commit 声明式引用 /
        # PR 详情与平台关联端点唯一命中）。
        try:
            from src.domains.mgmt.public import get_repo_token_with_refresh  # 跨域走 owner public
            state._sre_api_token = get_repo_token_with_refresh(state.repo_key) or ""
            state._rid_sre = resolve_pr_issue_id(state.evt.get("payload", {}) or {}, state._sre_api_token, repo_key=state.repo_key) \
                or resolve_issue_id(state.evt.get("payload", {}) or {}) \
                or state.evt.get("issue_id", "")
        except Exception:
            state._rid_sre = resolve_issue_id(state.evt.get("payload", {}) or {}) or state.evt.get("issue_id", "")
        if state._rid_sre:
            from src.api.session_store import get_issue_stage as _gis
            state._st_sre = _gis(state.repo_key, state._rid_sre)
            # 重投/重放时事件上的标记仍在，但 sre 可能已跑过：此处重新判定，避免
            # 绕过「还没发布」判断重复派发（与豁免同源，不另立口径）。
            state._exempt_stage = False
            if state.evt.get("_sre_merge_exempt"):
                try:
                    from src.domains.runtime.sre_merge_exempt import (
                        allow_sre_after_close as _allow_sre)
                    state._exempt_stage = bool(_allow_sre(state.repo_key, state._rid_sre,
                                                    require_merge=False)[0])
                except Exception as _exempt_e:  # noqa: BLE001 - 判定失败按不放行
                    log.warning(f"Pipeline: sre exempt recheck failed for {state._rid_sre}: "
                                f"{_exempt_e}")
            if (state._st_sre and _merged_release_pending(state.repo_key, state._rid_sre, state._st_sre)) or state._exempt_stage:
                # Issue #1573: PR 合并视同审核通过——qa 阶段 pending_review 时用户直接合并
                # PR 会将卡片永久留在待审核列；此处先恢复 processing，失败降级不阻断后续推进。
                if state._exempt_stage:
                    # 关闭态豁免：Issue 已关（stage 多为 pending_review/done），
                    # 走豁免专用复位（status=processing + stage=sre）。
                    try:
                        from src.domains.runtime.sre_merge_exempt import resume_card_for_sre
                        resume_card_for_sre(state.repo_key, state._rid_sre)
                    except Exception as _sre_resume_e:
                        log.warning(f"Pipeline: sre exempt resume failed for {state._rid_sre}: "
                                    f"{_sre_resume_e}")
                else:
                    try:
                        from src.api.session_store import get_issue_status as _gist
                        if _gist(state.repo_key, state._rid_sre) == "pending_review":
                            state._num_sre = str(state._rid_sre).lstrip("#")
                            if is_native_issue_ident(state._num_sre):
                                from src.api.issues_center import _resume_issue_waiting
                                if _resume_issue_waiting(state.repo_key, native_issue_number(state._num_sre)):
                                    log.info(f"Pipeline: PR merged treated as review pass, "
                                             f"pending_review→processing for {state._rid_sre}")
                    except Exception as _resume_e:
                        log.warning(f"Pipeline: PR merged resume pending_review failed "
                                    f"for {state._rid_sre}: {_resume_e}")
                set_issue_stage(state.repo_key, state._rid_sre, "sre", "sre")
                log.info(f"Pipeline: PR merged, advance stage {(state._st_sre or {}).get('stage')}→sre "
                         f"for {state._rid_sre} (release pending, exempt_after_close={state._exempt_stage})")

    # 3.2 任务中心全覆盖（task-center-issue-coverage-design.md §3-A）：
    # Issue 事件幂等建档；closed 动作自动完成对应任务（P5 webhook 兜底）。
    # 旁路：失败仅告警，不阻塞事件处理。
    try:
        from src.api.issues_center import ensure_issue_task, close_issue_tasks
        state._iid3 = resolve_issue_id(state.evt.get("payload", {}) or {}) or state.evt.get("issue_id", "") or ""
        if state._iid3:
            state._num3 = str(state._iid3).lstrip("#")
            if is_actionable_issue_number(state._num3):
                state._p3 = state.evt.get("payload", {}) or {}
                state._o3 = state._p3.get("object_attributes", {}) or {}
                state._act3 = str(state._o3.get("action", "") or "").lower()
                state._closed = state._act3 in ("close", "closed") or str(state._o3.get("state", "") or "").lower() == "closed"
                if state._closed:
                    state._n3 = close_issue_tasks(state.repo_key, native_issue_number(state._num3))
                    log.info(f"Pipeline: issue closed -> complete tasks #{state._num3} ({state._n3} rows)")
                elif state.event_type in ISSUE_EVENT_TYPES:
                    state._asg3 = ""
                    try:
                        state._al3 = state._p3.get("assignees") or []
                        if isinstance(state._al3, list) and state._al3 and isinstance(state._al3[0], dict):
                            state._asg3 = state._al3[0].get("username") or state._al3[0].get("login") or ""
                    except Exception:
                        pass
                    if not state._asg3:
                        try:
                            state._asg3 = _fetch_issue_assignee(state.repo_key, state._iid3) or ""
                        except Exception:
                            pass
                    # Issue #178: 提取 webhook 操作用户（sender）作为 assignee fallback
                    state._sender3 = ""
                    try:
                        state._snd = state._p3.get("sender") or state._p3.get("user") or {}
                        if isinstance(state._snd, dict):
                            state._sender3 = state._snd.get("username") or state._snd.get("login") or ""
                    except Exception:
                        pass
                    state._t3 = str(state._o3.get("title", "") or "") if isinstance(state._o3, dict) else ""
                    if not state._t3:
                        state._t3 = state.evt.get("title", "") or ""
                    ensure_issue_task(state.repo_key, native_issue_number(state._num3), title=state._t3, assignee=state._asg3,
                                      event_type=state.event_type, sender=state._sender3)
                    log.info(f"Pipeline: ensure task #{state._num3} assignee={state._asg3 or state._sender3 or '(owner)'}")
                    # Issue #3646：指派/更新事件把 VCS 当前 assignee 回填 Issue 卡片（仅空值回填，
                    # 人类责任人不会被覆盖）——原仅 issue_opened 初始化，A2A 推进又不带责任人，
                    # 卡片 assignee 长期为空让流水线「当前责任人」退化为内部账号推断。
                    if state._asg3:
                        try:
                            from src.api.session_store import sync_issue_assignee
                            if sync_issue_assignee(state.repo_key, state._iid3, state._asg3):
                                log.info(f"Pipeline: issue assignee backfilled #{state._num3} assignee={state._asg3}")
                        except Exception as _asg_e:
                            log.warning(f"Pipeline: issue assignee backfill skipped #{state._num3}: {_asg_e}")
    except Exception as _e:
        log.warning(f"Pipeline: task-center sync failed: {_e}")

    return _PIPELINE_GO, state

def _stage_guard(state):
    # issue_opened 无可用场景（开关开启兜底失效 / 仓库零场景）：已在解析阶段打标，
    # 必须跳过 agent/场景节点检查，直达派发入口落一条失败事件（不建任务、不空转推荐）。
    if isinstance(getattr(state, "evt", None), dict) and state.evt.get("_scene_required_error"):
        return _PIPELINE_GO, state
    # 3.3 Agent 启用检查（阶段路由后的最终 agent）
    from src.api.session_store import is_agent_enabled
    if not is_agent_enabled(state.repo_key, state.agent_type):
        log.info(f"Pipeline: agent '{state.agent_type}' disabled for repo={state.repo_key}, skip")
        from src.api.event_store import append_skipped_event
        append_skipped_event(state.repo_key, state.event_type, "agent_disabled", state.agent_type, issue_id=state._pre_issue_id)
        return _PIPELINE_STOP, state
    # 3.4 场景节点校验：webhook 事件路由的 agent 不在当前 Issue 场景的 pipeline nodes 里 → 拦截
    # 防止 issue_comment 等事件被路由到场景未配置的 agent（如"需求方案分析"场景只有 vod+issue，
    # 但评论内容含 [Coding Agent] 前缀时被路由到 coding，绕过了 A2A 的 not_in_scene 检查）。
    # 智能推荐模式例外：此时场景尚未确定（由 vod 启动推荐），不能按仓库 dev_scene
    # 做 not_in_scene 拦截，否则 dev_scene 首节点不是 vod 时会误杀推荐事件。
    if (not getattr(state, "_is_scene_recommend", False)
            and state._pre_issue_id and state.agent_type
            and state.event_type not in ("a2a_event", "cross_scene_handoff")):
        try:
            from src.domains.runtime.routes.webhook import _scene_node_check
            state._scene_ck = _scene_node_check(state.repo_key, state._pre_issue_id.lstrip("#"), state.agent_type)
            if not state._scene_ck.get("in_scene"):
                log.info(f"Pipeline: agent '{state.agent_type}' not in scene '{state._scene_ck.get('scene_id')}' for issue=#{state._pre_issue_id}, skip (event_type={state.event_type}, nodes={[n.get('id') for n in state._scene_ck.get('nodes') or []]})")
                from src.api.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, "not_in_scene", state.agent_type, issue_id=state._pre_issue_id)
                return _PIPELINE_STOP, state
        except Exception as _scene_e:
            log.warning(f"Pipeline: scene node check failed: {_scene_e}")

    return _PIPELINE_GO, state

def _stage_dispatch(state):
    # 4. 查找 Agent 配置（backend + skill），找不到则不处理
    state.backend = None
    state.runtime_id = 0
    state.skill_name = ""
    state.skill_id = 0
    state.skill_path = ""
    state.repo_name = state.repo_key  # repo_key 带平台前缀，devops_agent_session/events 统一用带前缀值
    try:
        with db_lock:
            state.c = _rt_db.cursor()
            state.c.execute("SELECT runtime_id, skill, skill_id FROM devops_agent_session WHERE repo_key=? AND agent_type=?", (state.repo_name, state.agent_type))
            state.row = state.c.fetchone()
            if state.row:
                state.runtime_id = state.row[0] or 0
                state.backend = ""
                if state.row[0]:
                    state.c.execute("SELECT name FROM agent_runtimes WHERE id=?", (state.row[0],))
                    state.brow = state.c.fetchone()
                    if state.brow and state.brow[0]:
                        state.backend = state.brow[0]
                state.skill_id = state.row[2] or 0
                state.skill_name = state.row[1] or ""
                # skill_id 优先：关联 skill 表拿 skill_name + skill_path
                if state.skill_id:
                    from src.domains.mgmt.public import get_skill_by_id  # 跨域走 owner public
                    state._sk = get_skill_by_id(state.skill_id)
                    if state._sk:
                        state.skill_name = state._sk.get("skill_name") or state.skill_name
                        state.skill_path = state._sk.get("skill_path") or state.skill_name
                log.info(f"Pipeline: agent session found, backend={state.backend}, skill={state.skill_name or '(default)'}, skill_id={state.skill_id}")
    except Exception as e:
        log.warning(f"Pipeline: agent session lookup failed: {e}")

    # 提前解析 issue_id + 场景（所有路径都需要，pick_engine 用 _issue_scene 选引擎）
    state._issue_scene = "default"
    state._issue_scene_uid = 0
    state._early_issue_id = _resolve_pre_issue_id(
        state.event_type, state.evt.get("payload", {}) or {}, state.repo_key, state.evt.get("issue_id", ""), state._pre_pr_token)
    if state._early_issue_id:
        try:
            from src.api.session_store import get_issue_scene
            state._issue_scene, state._issue_scene_uid = get_issue_scene(state.repo_key, state._early_issue_id)
            state._issue_scene = state._issue_scene or ""   # 方案 B：无「default」场景，空=无场景
        except Exception:
            pass
    # scene_user_id=0 时兜底反查（旧数据 is_join=0 导致 scene_user_id 未写入）
    # 优先 Issue 创建人的 Grape user_id；没有再按创建者登录名反查（兼容老数据）。
    if not state._issue_scene_uid:
        state._issue_scene_uid = _scene_user_id(state.repo_key, state._early_issue_id, state.actor,
                                          scene_id=state._issue_scene)
    log.info(f"Pipeline: scene resolved -> scene_id={state._issue_scene} uid={state._issue_scene_uid} issue={state._early_issue_id or '(none)'}")
    state._soul_text = ""
    state._soul_name = ""
    # PR 订阅场景：直接从场景 nodes 取 skill，不走 agent_session / issue_scene
    state._is_pr_sub = bool(state.evt.get("_pr_sub_scene_id"))
    if state._is_pr_sub:
        state._sub_skill = str(state.evt.get("_pr_sub_skill") or "")
        state._issue_scene = state.evt["_pr_sub_scene_id"]
        state.skill_id = 0
        if state._sub_skill.startswith("soul:"):
            # Issue #5999：soul-only QA 节点（匹配时用伪键参与去重），入队前还原正文，
            # skill 保持空串——不得把伪键/agent_type 当技能名物化。
            state.skill_name = ""
            state.skill_path = ""
            state._soul_text, state._soul_name = resolve_soul_from_pipeline_pair(
                state.repo_key, "qa", scene_id=state._issue_scene, user_id=state._issue_scene_uid)
        else:
            state.skill_name = state._sub_skill
            state.skill_path = state.skill_name
            # Issue #979: 节点 skill_id 权威优先；同时补传 user_id（此前 PR 订阅
            # 只传 repo_key，个人同名技能被静默跳过落到 official）
            state._sub_sid = resolve_scene_node_skill_id(state.repo_key, "qa", scene_id=state._issue_scene,
                                                   user_id=state._issue_scene_uid)
            try:
                from src.domains.mgmt.public import resolve_skill_dispatch
                state._res = resolve_skill_dispatch(state.skill_name, state._sub_sid, repo_key=state.repo_key,
                                              user_id=state._issue_scene_uid,
                                              scene_id=state._issue_scene, node_tag="qa",
                                              agent_type="qa", allow_user=False)
                state.skill_id = state._res["skill_id"]
                if state._res.get("skill_name"):
                    state.skill_name = state._res["skill_name"]
                if state._res.get("skill_path"):
                    state.skill_path = state._res["skill_path"]
                _apply_skill_dispatch_payload(state.evt, state._res)
            except Exception as _se979:
                log.warning(f"Pipeline (PR-sub): skill dispatch resolve failed: {_se979}")
            # 历史脏数据/手工 API：节点同时有 skill 与 soul → skill 为主、soul 追加。
            if state.skill_name:
                state._soul_text, state._pair_name = resolve_soul_from_pipeline_pair(
                    state.repo_key, "qa", scene_id=state._issue_scene, user_id=state._issue_scene_uid)
                if state._soul_text:
                    state._soul_name = state._pair_name
                    log.warning(f"scene_node_dual_binding agent=qa scene={state._issue_scene} "
                                f"skill={state.skill_name}: skill is primary, soul appended")
        state.backend = ""  # PR 订阅不走 agent_session，backend 置空让 pick_engine 自动选
        log.info(f"Pipeline (PR-sub): skill from scene nodes: {state.skill_name} sid={state.skill_id} "
                 f"soul={'yes' if state._soul_text else 'no'} (scene={state._issue_scene})")
    # Issue 级场景优先：scene 非 default 时，用 issue scene 的 skill 覆盖 session 的 skill
    # 智能推荐模式：跳过 skill 解析（场景未知，prompt 不用 skill）
    if state._is_scene_recommend:
        state.skill_name = ""
        state.skill_id = 0
        state.skill_path = ""
        log.info("Pipeline (plugin): 智能推荐模式, skip skill resolution")
    elif is_plugin_mode() and state._issue_scene and not state._is_pr_sub:
        # 2026-10-10：去掉 != "default" —— default 场景的 skill 改动同样生效（前端已无
        # Agent 配置页，场景 nodes 成为唯一可编辑入口），与 webhook.py a2a 路径口径一致
        state._pipe_skill = resolve_skill_from_pipeline(state.repo_key, state.agent_type, scene_id=state._issue_scene, user_id=state._issue_scene_uid)
        state._skill_cleared = False
        if not state._pipe_skill:
            # Issue #5999 修复（2026-12-10，用户口径「有 soul 即无 skill」）：
            # soul-only 节点（节点 skill 空、soul 非空）必须清空会话默认技能——
            # 会话表 skill 是旧的 agent 配置，不清掉会让 Skill 段照注入，
            # 与场景节点的单选语义冲突（scene_node_dual_binding 误报）。
            # QA BLOCKED-1 修复：模块内只有 pair 版本（返回 (text, name)），单值调用会 F821/NameError
            state._node_soul_raw = resolve_soul_from_pipeline_pair(
                state.repo_key, state.agent_type, scene_id=state._issue_scene, user_id=state._issue_scene_uid)[0]
            if state._node_soul_raw:
                state.skill_name = ""
                state.skill_id = 0
                state.skill_path = ""
                state._skill_cleared = True
                log.info(f"Pipeline (plugin): soul-only node, clear session skill "
                         f"(agent={state.agent_type} scene={state._issue_scene})")
        # 节点 skill_id 权威优先，用来锁定同名技能所在的档位；无 id 或 id 失效时
        # 按名降级（repo → official）并告警。
        # 名字、id 与路径必须取自同一条命中行：名字按节点覆盖而 id 取会话表时，
        # 物化按 id 装包、worker 按名字核对，开工自检即判任务技能不一致并拒绝执行。
        if not state._skill_cleared:
            from src.domains.mgmt.public import resolve_skill_dispatch
            state._node_sid = resolve_scene_node_skill_id(state.repo_key, state.agent_type, scene_id=state._issue_scene,
                                                    user_id=state._issue_scene_uid)
            state._res = resolve_skill_dispatch(state._pipe_skill, state._node_sid, repo_key=state.repo_key,
                                          user_id=state._issue_scene_uid,
                                          scene_id=state._issue_scene, node_tag=state.agent_type,
                                          agent_type=state.agent_type, allow_user=False)
            _apply_skill_dispatch_payload(state.evt, state._res)
            # 名字、id 与路径都从同一份解析结果取值；解析不到时结果回落到
            # 节点技能名，任务仍按该名字物化，不再保留会话表的旧技能。
            state.skill_name = state._res.get("skill_name") or state.skill_name
            state.skill_path = state._res.get("skill_path") or state.skill_path or state._pipe_skill
            state.skill_id = int(state._res.get("skill_id") or 0)
            log.info(f"Pipeline (plugin): issue scene skill override: {state.agent_type}={state._pipe_skill} sid={state.skill_id} (scene={state._issue_scene})")
    # Issue #5999：非 PR 订阅路径解析节点 Soul（soul-only 或 skill+soul 追加）。
    if state._issue_scene and not state._is_scene_recommend and not state._soul_text:
        state._soul_text, state._pair_name = resolve_soul_from_pipeline_pair(
            state.repo_key, state.agent_type, scene_id=state._issue_scene, user_id=state._issue_scene_uid)
        if state._soul_text:
            state._soul_name = state._pair_name
            if state.skill_name:
                log.warning(f"scene_node_dual_binding agent={state.agent_type} scene={state._issue_scene} "
                            f"skill={state.skill_name}: skill is primary, soul appended")
    if state._soul_text:
        state.evt["_soul"] = state._soul_text
        state.evt["_soul_name"] = state._soul_name
    if not state.backend or not state.skill_name:
        if state._is_pr_sub:
            pass  # PR 订阅已设好 skill / soul，跳过 fallback
        elif state._soul_text:
            # Issue #5999：soul-only 节点——无技能也要正常派发，禁止走 no_skill_config 跳过。
            state.backend = ""
            log.info(f"Pipeline (plugin): soul-only node, skip skill fallback "
                     f"(agent={state.agent_type} scene={state._issue_scene})")
        elif state._is_scene_recommend:
            state.skill_name = ""
            state.backend = ""
            log.info("Pipeline (plugin): 智能推荐模式, using recommender prompt (no skill)")
        elif is_plugin_mode():
            state._pipe_skill = resolve_skill_from_pipeline(state.repo_key, state.agent_type, scene_id=state._issue_scene, user_id=state._issue_scene_uid)
            if state._pipe_skill:
                state.skill_name = state._pipe_skill
                state.backend = state.backend or ""
                # 节点显式 skill_id 权威优先，无 id/失效按名降级 repo→official。
                # 回填 name/path/source 与另外两条派发分支同口径，避免目录名与 id 行漂移。
                from src.domains.mgmt.public import resolve_skill_dispatch
                state._node_sid = resolve_scene_node_skill_id(state.repo_key, state.agent_type,
                                                        scene_id=state._issue_scene,
                                                        user_id=state._issue_scene_uid)
                state._res = resolve_skill_dispatch(state._pipe_skill, state._node_sid, repo_key=state.repo_key,
                                              user_id=state._issue_scene_uid,
                                              scene_id=state._issue_scene, node_tag=state.agent_type,
                                              agent_type=state.agent_type, allow_user=False)
                if state._res.get("skill_name"):
                    state.skill_name = state._res["skill_name"]
                state.skill_id = int(state._res.get("skill_id") or 0)
                state.skill_path = state._res.get("skill_path") or state._pipe_skill
                _apply_skill_dispatch_payload(state.evt, state._res)
                log.info(f"Pipeline (plugin): skill for {state.agent_type}={state._pipe_skill} sid={state.skill_id} (scene={state._issue_scene})")
        if not state.skill_name and not state._is_scene_recommend:
            # 推荐模式不需要 skill（用 build_scene_recommender_prompt 内置 prompt），
            # 跳过 fallback 的 no_agent_session 检查，直接走引擎选择 → 广播入队
            # Legacy fallback: agent-skill-mapping.json（用 Issue 级场景）
            try:
                state._defaults_path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "configs", "agent-skill-mapping.json")
                if os.path.exists(state._defaults_path):
                    with open(state._defaults_path, "r", encoding="utf-8") as _f:
                        state._defaults = json.load(_f)
                    state._scene = state._defaults.get("scenes", {}).get(state._issue_scene, state._defaults.get("scenes", {}).get("default", {}))
                    state._mapping = state._scene.get("mapping", {}) if isinstance(state._scene, dict) else {}
                    state._default_skill = state._mapping.get(state.agent_type, "")
                    if state._default_skill:
                        state.backend = ""
                        state.skill_name = state._default_skill
                        log.info(f"Pipeline: using default skill for {state.agent_type}={state._default_skill} (scene={state._issue_scene})")
                    else:
                        log.info(f"Pipeline: no agent session and no default skill for {state.agent_type}, skip")
                        from src.api.event_store import append_skipped_event
                        append_skipped_event(state.repo_key, state.event_type, "no_skill_config", state.agent_type, issue_id=state._pre_issue_id)
                        return _PIPELINE_STOP, state
                else:
                    log.info(f"Pipeline: no agent session for repo={state.repo_name}, agent={state.agent_type}, skip")
                    from src.api.event_store import append_skipped_event
                    append_skipped_event(state.repo_key, state.event_type, "no_agent_session", state.agent_type, issue_id=state._pre_issue_id)
                    return _PIPELINE_STOP, state
            except Exception as e:
                log.warning(f"Pipeline: failed to load default skill config: {e}")
                from src.api.event_store import append_skipped_event
                append_skipped_event(state.repo_key, state.event_type, "skill_config_error", str(e)[:200], issue_id=state._pre_issue_id)
                return _PIPELINE_STOP, state
    # 4. 查找 Agent 配置（backend + skill），找不到则不处理
    state.payload = state.evt.get("payload", {})
    if state.event_type == "pull_request_merged" and isinstance(state.payload, dict):
        # Issue #7171：合入完成事件携带 landed_sha（实际落树/合并 sha）与合入时刻
        # head 的对账结果。sha 天然不同的是 squash/merge 提交，事件侧显式标
        # unverified 并把两个 sha 都留下，绝不静默当作一致；树级核对在合入网关路径。
        try:
            from src.kernel.landed_sha import event_landed_fields
            from src.kernel.landed_sha_metrics import observe_landed_status

            _landed_fields = event_landed_fields(state.payload)
            state.payload.update(_landed_fields)
            _ev_status = _landed_fields.get("landed_sha_status") or ""
            _ev_decision = ("alarmed" if _landed_fields.get("landed_sha_mismatch")
                            else _ev_status if _ev_status in ("unverified", "unknown")
                            else "passed")
            observe_landed_status(_ev_status, _ev_decision)
            if _landed_fields.get("landed_sha_mismatch"):
                log.warning(f"Issue #7171 pull_request_merged landed_sha mismatch "
                            f"repo={state.repo_key} "
                            f"landed={(_landed_fields.get('landed_sha') or '-')[:12]} "
                            f"head={(_landed_fields.get('head_sha_at_merge') or '-')[:12]}")
        except Exception as _landed_e:  # noqa: BLE001 - 事件落库不因对账字段失败而中断
            log.warning(f"Issue #7171 landed_sha enrich failed: {_landed_e}")
    if state.event_type in PR_EVENT_TYPES:
        # PR 类事件：仅用 resolve_pr_issue_id（title/分支/正文/PR 详情/关联端点唯一命中）。
        # 不用 resolve_issue_id——GitCode MR payload 的 object_attributes.iid 是 PR 号，
        # 会误当 issue_id（_is_pr_payload 只识别带 pull_request/issues 键的 payload）；
        # Note Hook 的 iid 是评论 id（Issue #5468 A/B）。
        try:
            if state.event_type == "pull_request_merged":
                # Issue #6880：合入归因只认显式关联，避免正文背景引用误归。
                state._pr_issue = resolve_merged_issue_id(state.payload, state.repo_key, state._pre_pr_token)
            else:
                state._pr_issue = resolve_pr_issue_id(state.payload, state._pre_pr_token, repo_key=state.repo_key)
            if state._pr_issue:
                state.issue_id = state._pr_issue
                log.info(f"Pipeline: PR 关联 Issue -> {state.issue_id}")
            else:
                state.issue_id = state.evt.get("issue_id", "")
                log.info(f"Pipeline: PR 无关联 Issue，issue_id={state.issue_id or '(none)'}")
        except Exception as e:
            log.warning(f"Pipeline: resolve PR issue failed: {e}")
            state.issue_id = state.evt.get("issue_id", "")
    else:
        state.issue_id = resolve_issue_id(state.payload) or state.evt.get("issue_id", "")
    # PR 订阅：用 PR 号 + scene_id 构造伪 issue_id 参与去重（区分不同场景）
    if not state.issue_id and state.evt.get("_pr_sub_scene_id"):
        state.pr_obj = state.payload.get("pull_request", {}) or state.payload.get("merge_request", {}) or {}
        state.obj_attrs = state.payload.get("object_attributes", {}) or {}
        state.pr_num, _ = _extract_pr_number(state.evt, state.payload, state.event_type)
        if not state.pr_num:
            state.pr_num = state.pr_obj.get("number", state.pr_obj.get("iid", "")) or state.obj_attrs.get("iid", "")
        if state.pr_num:
            state._sub_scene = state.evt["_pr_sub_scene_id"]
            state.issue_id = f"#pr_{state.pr_num}_{state._sub_scene}"
            state.evt["_pr_sub_pr_number"] = state.pr_num
            log.info(f"Pipeline: PR subscription pseudo issue_id={state.issue_id}")
    state.title = state.evt.get("title", "") or state.event_type
    log.info(f"Pipeline: issue_id={state.issue_id or '(none)'}, title={state.title}")

    # 5.5 构建摘要描述（纯内存操作，放在锁外）
    state.actor = state.evt.get("actor", "")
    state.branch = state.evt.get("branch", "")
    if state.event_type == "issue_opened":
        state.summary = f"新 Issue {state.issue_id}: {state.title}" if state.issue_id else f"新 Issue: {state.title}"
    elif state.event_type == "issue_updated":
        state.summary = f"Issue {state.issue_id} 已更新" if state.issue_id else "Issue 已更新"
    elif state.event_type == "issue_comment":
        state.summary = f"@{state.actor} 评论了 Issue {state.issue_id}" if state.issue_id else f"@{state.actor} 发表了评论"
    elif state.event_type == "note_hook_pr":
        state.summary = f"@{state.actor} 评论了 PR {state.issue_id}" if state.issue_id else f"@{state.actor} 评论了 PR"
    elif state.event_type == "pull_request_opened":
        state.summary = f"新 PR {state.issue_id}: {state.title}" if state.issue_id else f"新 PR: {state.title}"
    elif state.event_type == "pull_request_updated":
        state.summary = f"PR {state.issue_id} 已更新" if state.issue_id else "PR 已更新"
    elif state.event_type == "pull_request_merged":
        state.summary = f"PR {state.issue_id} 已合并: {state.title}" if state.issue_id else f"PR 已合并: {state.title}"
    elif state.event_type == "push":
        state.summary = f"@{state.actor} 推送到 {state.branch}" if state.branch else f"@{state.actor} 推送了代码"
    elif state.event_type == "tag_created":
        state.summary = f"创建标签: {state.title}" if state.title else "创建新标签"
    elif state.event_type == "release_created":
        state.summary = f"发布 Release: {state.title}" if state.title else "发布新 Release"
    elif state.event_type == "build_start":
        state.summary = "构建开始"
    elif state.event_type == "build_failure":
        state.summary = f"构建失败: {state.title}" if state.title else "构建失败"
    elif state.event_type == "deploy_start":
        state.summary = "部署开始"
    elif state.event_type == "deploy_failure":
        state.summary = "部署失败"
    elif state.event_type == "issue_labeled":
        state.summary = f"Issue {state.issue_id} 已打标签" if state.issue_id else "Issue 已打标签"
    elif state.event_type == "vod_signal":
        state.summary = f"VOD 信号: {state.title}" if state.title else "VOD 信号"
    elif state.event_type == "a2a_event":
        state.summary = f"A2A: {state.actor} → {state.agent_type}"
    else:
        state.summary = state.title or state.event_type
    log.info(f"Pipeline: summary={state.summary}")

    # Issue #252: 实体类型区分（issue vs pull_request），编号相同时不混淆
    state._entity_type = "pull_request" if state.event_type in PR_EVENT_TYPES else ("issue" if state.event_type in ISSUE_EVENT_TYPES else "")

    # 5.1+6 去重检查 + 写入事件（合并到同一个 db_lock 临界区，消除竞态窗口）
    # 原因：GitHub 对同一 Issue 创建会发多个 webhook（opened/assigned/labeled 等），
    # 如果 action 不细分会导致同一 issue 产生重复任务。
    # Issue #5119：取消 a2a_event 的无条件豁免——a2a 与 issue_updated 共用
    # event_active_guard，跨通道同阶段在跑时后到者被跳过（a2a 直派路径的抢占在
    # append_guarded_a2a_event）。
    state._scene_id_for_event = state.evt.get("_pr_sub_scene_id", "") or state._issue_scene
    state._seq = 0
    # issue_comment 豁免 webhook 去重（issue-comment-stage-owner-routing-design.md §3.3）：
    # 评论是人操作、频率低，被「同 (issue,agent) 有 running 事件」的 dedup 挡掉会导致评论丢失；
    # 改为始终新建事件 + 入队（agent_tasks），由 issue_agent_session 的串行执行自然排队，
    # 待当前事件终态后再跑，不丢弃。bot 自评回声/系统回帖已在上游过滤，不会因豁免循环触发。
    return _stage_dispatch_2(state)

def _stage_dispatch_2(state):
    if state.issue_id and state.agent_type and state.event_type not in _COMMENT_EVENT_TYPES:
        # 方案 A/C（duplicate-issue-opened-event-fix-design.md）：
        # - A：event_active_guard 唯一约束原子抢占（跨进程互斥，替代依赖进程内 db_lock 的
        #   "同 (repo,issue,agent) 无 running 事件" SELECT）；
        # - C：近 60s 同类事件（含已终态）也视为重复，处理 webhook 重发/终态后二次投递。
        # 解决 GitCode/GitHub 双 webhook 或 create_task 同步补发 + 真实 webhook 并发双投。
        # Issue #5119：a2a_event 参与原子守卫，但其自有 #1667/#4909 去重窗口更精确，
        # 不叠加通用 60s 同 event_type 窗（否则会过度拦截合法重派）。
        from src.api.event_store import (
            append_skipped_event, _utc_now_str, payload_size_guard,
            _register_pr_review_dedupe_keys,
        )
        try:
            with db_lock:
                state._dc = _rt_db.cursor()
                # ① 原子抢占守卫（跨进程唯一约束；SQLite OR IGNORE / MySQL INSERT IGNORE）
                state._dc.execute(
                    "INSERT OR IGNORE INTO event_active_guard "
                    "(repo_key, issue_id, agent_type, seq, created_at) VALUES (?,?,?,0,?)",
                    (state.repo_key, state.issue_id or "#0", state.agent_type, _utc_now_str()))
                if state._dc.rowcount == 0:
                    log.info(f"Pipeline: dedup skip — (issue,agent)=({state.issue_id},{state.agent_type}) "
                             f"guard already held (active/recent)")
                    append_skipped_event(state.repo_key, state.event_type,
                                         f"dedup:active_{state.agent_type}_for_{state.issue_id}",
                                         issue_id=state.issue_id)
                    # Issue #5119 P4：与 a2a 路径对齐返回持有者 seq（早到者可据此
                    # 复用已有执行）；seq=0 表示已抢占但事件尚未绑定（极短在途窗口）。
                    state._dc.execute(
                        "SELECT seq FROM event_active_guard WHERE repo_key=? AND issue_id=? "
                        "AND agent_type=? LIMIT 1",
                        (state.repo_key, state.issue_id or "#0", state.agent_type))
                    state._guard_row = state._dc.fetchone()
                    state.result["existing_seq"] = int(state._guard_row[0] or 0) if state._guard_row else 0
                    # Issue #5119 P4：seq=0 = 已抢占但事件尚未回填，与 webhook 门禁
                    # 同口径标注 pending_claim，调用方不把 existing_seq=0 误判为无前序。
                    state.result["pending_claim"] = state.result["existing_seq"] <= 0
                    state.result["skipped"] = "duplicate_active_task"
                    return _PIPELINE_STOP, state
                # ② 近窗去重：同 (repo,issue,agent) 且同 event_type 60s 内已存在（含已终态）→ 跳过
                # 窗口下界必须与 created_at 同源：events.created_at 由写入侧用**本地时间**
                # strftime 落库，而 _utc_now_str 返回 UTC —— UTC+8 下两者差 8 小时，字符串比较
                # 恒成立，60s 窗口实际变成 8 小时，同 issue 的任何重复触发/重派都被判「最近」而
                # 静默跳过（事件 #71/#74 重放全部 duplicate_recent_window 的根因）。
                if state.event_type != "a2a_event":
                    from datetime import datetime as _dt_local, timedelta as _td_local
                    state._window_floor = (_dt_local.now() + _td_local(seconds=-60)).strftime("%Y-%m-%d %H:%M:%S")
                    state._dc.execute(
                        "SELECT seq FROM events WHERE repo_key=? AND issue_id=? AND agent_type=? "
                        "AND event_type=? AND created_at >= ? ORDER BY seq DESC LIMIT 1",
                        (state.repo_key, state.issue_id or "#0", state.agent_type, state.event_type, state._window_floor))
                    state._recent_row = state._dc.fetchone()
                    if state._recent_row:
                        log.info(f"Pipeline: dedup skip — recent {state.event_type} event within 60s "
                                 f"for (issue,agent)=({state.issue_id},{state.agent_type})")
                        append_skipped_event(state.repo_key, state.event_type,
                                             f"dedup:recent_{state.event_type}_60s_for_{state.agent_type}",
                                             issue_id=state.issue_id)
                        state._dc.execute(
                            "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? AND agent_type=?",
                            (state.repo_key, state.issue_id or "#0", state.agent_type))
                        _rt_db.commit()
                        # Spec AC3：去重命中必须返回已有事件 seq（查询已 SELECT 到 seq），
                        # 早到者可据此复用已有执行，不再只回一个 skipped 字符串。
                        state.result["existing_seq"] = int(state._recent_row[0] or 0)
                        state.result["skipped"] = "duplicate_recent_window"
                        return _PIPELINE_STOP, state
                # ⑧ 去重通过 → 直接 INSERT（不再调 append_event 函数，避免重复加锁开销）
                # Issue #4339 R1：裸 INSERT 必须先过与 append_event 同一份字节守卫。
                # issue_opened/issue_updated/pull_request_* 带 issue_id+agent_type 时正是
                # 走这条路径，守卫若只挂在 event_store 上，超 MEDIUMTEXT 的 payload 仍会被
                # MySQL 非严格 sql_mode 静默截断成半截 JSON。
                state._payload_json = json.dumps(state.payload or {})
                state._payload_bytes = len(state._payload_json.encode("utf-8"))
                if not payload_size_guard(state._payload_bytes, state.event_type, state.repo_key,
                                          state.issue_id or "#0"):
                    # fail-closed：不写截断行、释放本次抢占的守卫行（否则同 (issue,agent)
                    # 的后续事件会被残留守卫永久挡掉），落 event_skipped 审计后直接返回。
                    state._dc.execute(
                        "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? "
                        "AND agent_type=? AND seq=0",
                        (state.repo_key, state.issue_id or "#0", state.agent_type))
                    _rt_db.commit()
                    append_skipped_event(
                        state.repo_key, state.event_type, "event_payload_rejected",
                        detail=f"bytes={state._payload_bytes}", issue_id=state.issue_id or "#0")
                    state.result["skipped"] = "event_payload_rejected"
                    return _PIPELINE_STOP, state
                from src.domains.runtime.event_store import _events_column_exists
                from src.domains.runtime.migrations.events_pr_number_column import (
                    event_pr_number_from_payload,
                )
                _ev_cols = ("repo_key, issue_id, event_type, source, agent_type, title, "
                            "actor, summary, payload, status, result, scene_id, entity_type")
                _ev_vals = [state.repo_key, state.issue_id or "#0", state.event_type,
                            state.source, state.agent_type, state.title, state.actor,
                            state.summary, state._payload_json, "pending", "",
                            state._scene_id_for_event, state._entity_type]
                if _events_column_exists(state._dc, "pr_number"):
                    _ev_cols += ", pr_number"
                    _ev_vals.append(event_pr_number_from_payload(state.payload))
                state._dc.execute(
                    f"INSERT INTO events ({_ev_cols}) "
                    f"VALUES ({','.join('?' * len(_ev_vals))})",
                    tuple(_ev_vals)
                )
                state._seq = state._dc.lastrowid or 0
                # 验证行确实写入（防止 WAL 并发写入冲突时 lastrowid 返回旧值）
                state._dc.execute("SELECT seq FROM events WHERE seq=?", (state._seq,))
                if not state._dc.fetchone():
                    _rt_db.rollback()
                    log.warning(f"Pipeline: INSERT returned lastrowid={state._seq} but row not found (WAL conflict?), repo={state.repo_key}, type={state.event_type}")
                else:
                    # Issue #7083：主路由直插与 append_event 共用同一登记原语——PR 派发
                    # 事件的去重键随事件行同事务入账本，否则闸门写入 payload 的键
                    # 在等值查询里恒查不到（复用/条件窃取语义退化）。
                    _register_pr_review_dedupe_keys(state._dc, state.repo_key, state.payload, state._seq)
                    _rt_db.commit()
                    # 守卫行回填当前事件 seq（终态释放时按 seq 精确删除）
                    state._dc.execute(
                        "UPDATE event_active_guard SET seq=? WHERE repo_key=? AND issue_id=? AND agent_type=? AND seq=0",
                        (state._seq, state.repo_key, state.issue_id or "#0", state.agent_type))
                    _rt_db.commit()
        except Exception as _de:
            log.warning(f"Pipeline: dedup+insert failed: {_de}")
            try:
                with db_lock:
                    state._dc2 = _rt_db.cursor()
                    state._dc2.execute(
                        "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? AND agent_type=? AND seq IN (0,?)",
                        (state.repo_key, state.issue_id or "#0", state.agent_type, state._seq or 0))
                    _rt_db.commit()
            except Exception:
                pass
    else:
        # 评论族或无 issue_id/agent_type：直接写入（评论族先做内容判重）。
        # Issue #5119：a2a_event 带 issue/agent 时已在上方守卫分支参与原子抢占，
        # 此分支不再承载 a2a（仅缺 issue/agent 的 a2a 才走直写）。
        from src.api.event_store import append_event
        state._comment_cid = ""
        state._idem_key = ""
        state._event_payload = state.payload
        state._comment_hash = ""
        if state.event_type in _COMMENT_EVENT_TYPES:
            try:
                from src.kernel.repo_key import parse_repo_key
                from src.kernel.outbound_ledger import extract_event_content_id
                state._provider = parse_repo_key(state.repo_key)[0] if state.repo_key else ""
                state._comment_cid = extract_event_content_id(state._provider, state.payload)
                if state._comment_cid:
                    state._idem_key = f"comment:{state._comment_cid}"
            except Exception as _ike:
                log.warning(f"Pipeline: comment idempotency key build failed: {_ike}")
            try:
                from src.api.event_store import comment_content_fingerprint
                state._comment_hash = comment_content_fingerprint(_comment_note_text(state.payload))
            except Exception as _hke:
                log.warning(f"Pipeline: comment content fingerprint failed: {_hke}")
        state._dedup_hit = {}
        state._dedup_ready = False
        state._dedup_window = 0.0
        state._dedup_ts = 0.0
        if state.event_type in _COMMENT_EVENT_TYPES and state._comment_hash and state.issue_id and state.agent_type:
            # Issue #3444：同 Issue + 同评论内容 + 邻近时间窗判重。外层
            # session_manager.db_lock（进程级主库锁）序列化「判重查询 + 落库」，
            # 消除同进程并发评论双落库（TOCTOU）；find_recent_duplicate_comment /
            # append_comment_dedup_event 内部各自持有 runtime 域 db_pair 的域级
            # RLock —— 与外层是不同锁对象（跨进程非原子为 Spec 已接受的残余风险），
            # 仅用于保护域库访问，不参与本临界区互斥。
            try:
                from src.api.event_store import (
                    DUPLICATE_COMMENT_CONTENT_REASON,
                    append_comment_dedup_event,
                    comment_dedup_now,
                    comment_dedup_window_seconds,
                    find_recent_duplicate_comment,
                )
                state._dedup_window = comment_dedup_window_seconds()
                state._dedup_ts = comment_dedup_now()
                state._event_payload = dict(state.payload or {})
                state._event_payload["_dedup"] = {
                    "content_hash": state._comment_hash,
                    "comment_id": state._comment_cid,
                    "ts": state._dedup_ts,
                }
                state._dedup_ready = True
            except Exception as _ce:
                log.warning(f"Pipeline: comment content dedup setup failed (allow-through): {_ce}")
        if state._dedup_ready:
            with db_lock:
                state._dedup_hit = find_recent_duplicate_comment(
                    state.repo_key, state.issue_id, state.event_type, state._comment_hash, state._dedup_window,
                    comment_id=state._comment_cid)
                # 同评论 id 命中不算内容去重：交由 append_event 的 comment:<id>
                # 唯一键走既有 duplicate_comment_delivery 语义（id 优先）。
                state._same_id = bool(state._comment_cid) and (
                    state._dedup_hit.get("same_id") is True
                    or str(state._dedup_hit.get("comment_id") or "") == str(state._comment_cid))
                if state._dedup_hit and not state._same_id:
                    state._seq = append_comment_dedup_event(
                        state.repo_key, event_type=state.event_type, title=state.title, issue_id=state.issue_id,
                        source=state.source, agent_type=state.agent_type, actor=state.actor,
                        scene_id=state._scene_id_for_event, entity_type=state._entity_type,
                        dedup={
                            "dedup_of_seq": state._dedup_hit.get("seq", 0),
                            "source_comment_id": state._dedup_hit.get("comment_id", ""),
                            "comment_id": state._comment_cid,
                            "content_hash": state._comment_hash,
                            "window_seconds": state._dedup_window,
                            "ts": state._dedup_ts,
                        })
                    if state._seq > 0:
                        # 留痕成功：短路返回（不建事件、不派发）
                        state.result["skipped"] = DUPLICATE_COMMENT_CONTENT_REASON
                        state.result["dedup_of_seq"] = state._dedup_hit.get("seq", 0)
                        log.info(f"Pipeline: comment content dedup skip — issue={state.issue_id}, "
                                 f"comment={state._comment_cid or '?'} matches seq={state._dedup_hit.get('seq')} "
                                 f"(source_comment={state._dedup_hit.get('comment_id') or '?'})")
                        return _PIPELINE_STOP, state
                    # 留痕写入失败不可伪装成已去重：回退正常落库（宁可重复不可丢）
                    log.warning(
                        "Pipeline: dedup evidence insert failed, fallback to normal "
                        f"append (seq={state._seq}) — issue={state.issue_id}, comment={state._comment_cid or '?'}")
                # 同 id 命中 / 无命中 / 留痕失败回退：正常落库（同 id 由
                # append_event 幂等键处理）；仍在 db_lock 内，保持判重+落库原子性
                state._seq = append_event(
                    repo_key=state.repo_key, event_type=state.event_type, title=state.title,
                    issue_id=state.issue_id or "#0", source=state.source, agent_type=state.agent_type,
                    actor=state.actor, summary=state.summary, payload=state._event_payload,
                    status="pending", scene_id=state._scene_id_for_event,
                    entity_type=state._entity_type, idempotency_key=state._idem_key)
        else:
            state._seq = append_event(
                repo_key=state.repo_key,
                event_type=state.event_type,
                title=state.title,
                issue_id=state.issue_id or "#0",
                source=state.source,
                agent_type=state.agent_type,
                actor=state.actor,
                summary=state.summary,
                payload=state._event_payload,
                status="pending",
                scene_id=state._scene_id_for_event,
                entity_type=state._entity_type,
                idempotency_key=state._idem_key,
            )
        if state._seq < 0:
            from src.api.event_store import append_skipped_event
            # Issue #4088：同 comment_id 重投（幂等键命中）出参回显命中事件 seq，
            # 调用方/Agent 侧可核对而不重复回执。
            state._hit_seq = -int(state._seq)
            append_skipped_event(state.repo_key, state.event_type, "duplicate_comment_delivery",
                                 detail=f"comment_id={state._comment_cid} idempotent_hit_seq={state._hit_seq}",
                                 issue_id=state.issue_id or "#0")
            state.result["skipped"] = "duplicate_comment_delivery"
            state.result["idempotent"] = True
            state.result["idempotent_hit_seq"] = state._hit_seq
            return _PIPELINE_STOP, state
    state.seq = state._seq
    # Issue #4339 R2：seq==0 = 事件行不存在（payload 超限被拒 / 写失败），旧实现只对
    # _seq<0 分流，seq==0 仍置 result.ok=True 并继续 pick_engine / 入队（event_seq=0），
    # 形成「事件行不存在但任务照常入队」的孤儿任务，用户侧无感 —— 等于把静默丢失搬到
    # 任务层。此处 fail-closed：不派发，落 event_skipped 审计并显式回 skipped。
    if not state.seq:
        from src.api.event_store import append_skipped_event as _append_skipped
        from src.api.event_store import payload_size_exceeded as _payload_size_exceeded
        state._payload_bytes = len(json.dumps(state.payload or {}).encode("utf-8"))
        state._reason = ("event_payload_rejected" if _payload_size_exceeded(state._payload_bytes)
                   else "event_insert_failed")
        _append_skipped(state.repo_key, state.event_type, state._reason,
                        detail=f"bytes={state._payload_bytes}", issue_id=state.issue_id or "#0")
        from src.kernel.repo_key import from_repo_key as _from_repo_key
        state.result.update({"seq": 0, "event_type": state.event_type, "skill": state.agent_type,
                       "backend": state.backend, "skill_name": state.skill_name,
                       "repo_key": _from_repo_key(state.repo_key), "ok": False,
                       "issue_id": state.issue_id, "repository": state.evt["repository"],
                       "skipped": state._reason})
        log.error(f"Pipeline: event not stored (seq=0, {state._reason}), dispatch aborted: "
                  f"repo={state.repo_key}, type={state.event_type}, agent={state.agent_type}, "
                  f"issue={state.issue_id or '#0'}, payload_bytes={state._payload_bytes}")
        return _PIPELINE_STOP, state
    # WAL checkpoint 在 db_lock 释放后执行（避免阻塞其他需要 db_lock 的操作）
    if state.seq and state.issue_id and state.agent_type and state.event_type != "a2a_event":
        try:
            db.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except Exception:
            pass
    log.info(f"Pipeline: event created, seq={state.seq}, repo_key={state.repo_key}, agent={state.agent_type}, issue_id={state.issue_id or '#0'}")

    from src.kernel.repo_key import from_repo_key
    state.result.update({"seq": state.seq, "event_type": state.event_type, "skill": state.agent_type,
                   "backend": state.backend, "skill_name": state.skill_name,
                   "repo_key": from_repo_key(state.repo_key), "ok": True, "issue_id": state.issue_id,
                   "repository": state.evt["repository"]})

    # issue_opened 无可用场景（开关开启兜底失效 / 仓库零场景）：事件已落库即直接置失败，
    # 不创建任何任务，也不走智能推荐空转。该失败同样经 _fail_event 回写 issue.status。
    _scene_required_err = str((getattr(state, "evt", None) or {}).get("_scene_required_error") or "")
    if _scene_required_err:
        _scene_required_code = str((getattr(state, "evt", None) or {}).get("_scene_required_code") or "scene_required")
        _fail_event(state.seq, _scene_required_err, diag={
            "code": _scene_required_code, "phase": "dispatch"})
        state.result.update({"ok": False, "skipped": _scene_required_code,
                             "error": _scene_required_err})
        return _PIPELINE_STOP, state

    # Issue #3201：接管守门放在分派入口，先于引擎可用性判定。
    # 否则「引擎不可用 / 场景引擎全部离线 / 自动选机失败」等早退分支仍会建 failed task，
    # 并把事件置 failed，违背「接管期间被拦事件一律 skipped_takeover、不建 task」的契约。
    if _skip_dispatch_for_takeover(state.repo_key, state.seq, state.issue_id, state.agent_type):
        state.result["skipped"] = "already_taken_over"
        return _PIPELINE_STOP, state
    # Issue #5480：评论派发语义幂等闸门——以「repo_key + issue_number + 平台评论对象
    # id + 目标 agent」为键（id 缺失回退正文 sha256），复用 a2a fingerprint 台账但用
    # 独立命名空间 ``cmtdisp:``。命中即标 skipped + event_skipped 留痕并短路，不建任务段；
    # 台账读取绑定事件状态，failed/cancelled/timeout 可立即重派、窗口过期可新一轮派发。
    if state.event_type in _COMMENT_EVENT_TYPES and state.seq > 0 and state.agent_type:
        try:
            import hashlib as _hashlib5480
            from src.api.a2a_dispatch_idempotency import (
                COMMENT_DISPATCH_DUPLICATE_REASON,
                bind_comment_dispatch_fingerprint,
                claim_comment_dispatch_fingerprint,
                compute_comment_dispatch_fingerprint,
                record_comment_dispatch_skip,
            )
            state._note_5480 = _comment_note_text(state.evt.get("payload", {}) or {})
            state._body_sha_5480 = _hashlib5480.sha256(
                str(state._note_5480 or "").encode("utf-8")).hexdigest()
            state._cfp_5480 = compute_comment_dispatch_fingerprint(
                state.repo_key, state.issue_id, state._comment_cid, state.agent_type, state._note_5480)
            state._ckind_5480, state._cinfo_5480 = claim_comment_dispatch_fingerprint(
                state.repo_key, state.issue_id, state.agent_type, state._cfp_5480)
            if state._ckind_5480 == "duplicate":
                from src.api.event_store import mark_comment_dispatch_skipped
                state._hit_seq_5480 = int((state._cinfo_5480 or {}).get("seq") or 0)
                state._hit_txt_5480 = str(state._hit_seq_5480) if state._hit_seq_5480 > 0 else "unknown"
                state._reason_5480 = (f"{COMMENT_DISPATCH_DUPLICATE_REASON}（comment="
                                f"{state._comment_cid or 'sha256'} 已派发，命中事件 seq="
                                f"{state._hit_txt_5480}，本事件 seq={state.seq} 不再新建任务段）")
                mark_comment_dispatch_skipped(state.seq, state._reason_5480)
                record_comment_dispatch_skip(
                    state.repo_key, state.issue_id, state.agent_type, state._cfp_5480, state._cinfo_5480 or {},
                    comment_id=state._comment_cid, body_sha256=state._body_sha_5480,
                    event_type=state.event_type)
                log.info(f"Pipeline: comment semantic dedup skip — issue={state.issue_id} "
                         f"comment={state._comment_cid or 'sha256'} hit_seq={state._hit_txt_5480} "
                         f"event_seq={state.seq}")
                state.result["skipped"] = COMMENT_DISPATCH_DUPLICATE_REASON
                state.result["idempotent"] = True
                if state._hit_seq_5480 > 0:
                    state.result["idempotent_hit_seq"] = state._hit_seq_5480
                else:
                    state.result["idempotent_hit_seq_unknown"] = True
                return _PIPELINE_STOP, state
            if state._ckind_5480 == "claimed":
                bind_comment_dispatch_fingerprint(state.repo_key, state._cfp_5480, state.seq,
                                                  status="running")
        except Exception as _g5480:
            # 闸门接入点异常不阻断主派发链路（fail-open）
            log.warning(f"Pipeline: comment semantic dedup check failed (allow): {_g5480}")

    # Issue #4088：派发层先查后派——(repo, agent, comment_id) 幂等守卫。
    # 覆盖幂等键变体重放（#4085 同源不同键，cid 稳定的场景）：命中已有派发记录即
    # 短路，事件标 skipped、不建任务段，出参回显 idempotent / 命中事件 seq；守卫
    # 原子抢占，并发同键仅首派建段。失败路径（引擎不可用等）保留守卫——事件行已
    # 建，唯一恢复通道是同 seq 重派（守卫同 seq 放行）。
    # ⚠️ 必须放在接管守门之后：接管期间被拦的评论事件若先抢占了守卫，随后只被
    # 标 skipped_takeover，残留守卫会让该评论在窗口内经重投/重派被判重复派发而丢失。
    return _stage_dispatch_3(state)

def _stage_dispatch_3(state):
    if state.event_type in _COMMENT_EVENT_TYPES and state._comment_cid and state.seq > 0 and state.agent_type:
        try:
            from src.api.event_store import (
                COMMENT_DISPATCH_IDEMPOTENT_REASON,
                append_skipped_event as _append_skip_4088,
                claim_comment_dispatch_guard,
                find_comment_dispatch_guard_hit,
                mark_comment_dispatch_skipped,
            )
            if not claim_comment_dispatch_guard(state.repo_key, state.agent_type, state._comment_cid,
                                                event_seq=state.seq):
                state._hit_4088 = find_comment_dispatch_guard_hit(state.repo_key, state.agent_type, state._comment_cid)
                state._hit_seq_4088 = int(state._hit_4088.get("event_seq") or 0) if state._hit_4088 else 0
                # 守卫命中但读不到命中事件 seq（守卫行已过期/读取异常）→ 回显 unknown，
                # 不写误导性的 idempotent_hit_seq=0。
                state._hit_unknown_4088 = state._hit_seq_4088 <= 0
                state._hit_txt_4088 = "unknown" if state._hit_unknown_4088 else str(state._hit_seq_4088)
                state._reason_4088 = (f"{COMMENT_DISPATCH_IDEMPOTENT_REASON}（comment_id="
                                f"{state._comment_cid} 已派发，命中事件 seq="
                                f"{state._hit_txt_4088}，本事件 seq={state.seq} 不再新建任务段）")
                mark_comment_dispatch_skipped(state.seq, state._reason_4088)
                _append_skip_4088(
                    state.repo_key, state.event_type, COMMENT_DISPATCH_IDEMPOTENT_REASON,
                    detail=f"comment_id={state._comment_cid} idempotent_hit_seq={state._hit_txt_4088} "
                           f"event_seq={state.seq}",
                    issue_id=state.issue_id or "#0")
                log.info(f"Pipeline: comment dispatch idempotent skip — issue={state.issue_id} "
                         f"comment={state._comment_cid} idempotent_hit_seq={state._hit_txt_4088} "
                         f"event_seq={state.seq}")
                state.result["skipped"] = COMMENT_DISPATCH_IDEMPOTENT_REASON
                state.result["idempotent"] = True
                if state._hit_unknown_4088:
                    state.result["idempotent_hit_seq_unknown"] = True
                else:
                    state.result["idempotent_hit_seq"] = state._hit_seq_4088
                return _PIPELINE_STOP, state
        except Exception as _g4088:
            # 守卫接入点异常不阻断主派发链路（fail-open）
            log.warning(f"Pipeline: comment dispatch guard check failed (allow): {_g4088}")

    # Issue #6880：同 note 双事件派发幂等——同一条 PR note 可能以
    # pull_request_updated（无 note id）与 note_hook_pr（带 note id）先后到达，
    # 两次都会走到这里派发审查。按 (repo, pr, head_sha, note_id, agent) 折叠为一次；
    # 携带不同 note id 的登记互不判重（同 head 的不同 note 由既有 prrev: 闸门决定）。
    if state.event_type in ("pull_request_updated", "note_hook_pr") and state.seq > 0 and state.agent_type:
        try:
            state._nd_pr, _ = _extract_pr_number(state.evt, state.payload, state.event_type)
            state._nd_head = resolve_pr_head_sha(state.evt)
            state._nd_note = ""
            if state.event_type in _COMMENT_EVENT_TYPES:
                from src.kernel.repo_key import parse_repo_key as _nd_parse_repo
                from src.kernel.outbound_ledger import (
                    extract_event_content_id as _nd_extract_cid)
                state._nd_note = _nd_extract_cid(_nd_parse_repo(state.repo_key)[0], state.payload)
            else:
                state._nd_note = str(state.payload.get("note_id")
                               or state.payload.get("comment_id") or "").strip()
            from src.domains.runtime.pr_note_dispatch_dedupe import (
                claim_pr_note_dispatch, purge_stale_pr_note_dispatch)
            state._nd_kind, state._nd_info = claim_pr_note_dispatch(
                state.repo_key, state._nd_pr, state._nd_head, state._nd_note, state.agent_type, state.seq,
                window_seconds=_pr_review_dedupe_window_seconds())
            if state._nd_kind == "duplicate":
                from src.api.event_store import (
                    append_skipped_event as _nd_append_skip,
                    mark_comment_dispatch_skipped)
                state._nd_hit = int((state._nd_info or {}).get("seq") or 0)
                state._nd_reason = (f"duplicate_pr_note_dispatch（pr=#{state._nd_pr} "
                              f"head={state._nd_head[:12]} note={state._nd_note or '-'} 已派发，"
                              f"命中事件 seq={state._nd_hit or 'unknown'}）")
                mark_comment_dispatch_skipped(state.seq, state._nd_reason)
                _nd_append_skip(
                    state.repo_key, state.event_type, "duplicate_pr_note_dispatch",
                    detail=(f"pr={state._nd_pr} head={state._nd_head} note={state._nd_note or '-'} "
                            f"agent={state.agent_type} idempotent_hit_seq={state._nd_hit or 'unknown'}"),
                    issue_id=state.issue_id or "#0")
                state.result["skipped"] = "duplicate_pr_note_dispatch"
                state.result["idempotent"] = True
                if state._nd_hit > 0:
                    state.result["idempotent_hit_seq"] = state._nd_hit
                log.info(f"Pipeline: PR note dispatch dedupe skip — repo={state.repo_key} "
                         f"pr=#{state._nd_pr} head={state._nd_head or '-'} note={state._nd_note or '-'} "
                         f"agent={state.agent_type} hit_seq={state._nd_hit or '?'}")
                return _PIPELINE_STOP, state
            purge_stale_pr_note_dispatch(_pr_review_dedupe_window_seconds())
        except Exception as _nd_e:  # noqa: BLE001 - 闸门故障 fail-open
            log.warning(f"Pipeline: PR note dispatch dedupe check failed (allow): {_nd_e}")

    # Issue #7179：a2a_event 派发幂等闸——同一 (repo, pr, head_sha) 的复审并发
    # 到达多个副本时只允许一个派发会话真正建任务；无 head 锚点的事件回落事件
    # seq 键（同一事件重派折叠，不误吞不同事件）。键在事件创建期已登记（PR+head）
    # 时本次为「消费登记」，否则本次首派直接登记。force / 显式补发 / 幂等键重派 /
    # 同 head 仅评论整改属于合法后续语义，不参与该闸。
    if state.event_type == "a2a_event" and state.seq > 0 and state.agent_type:
        try:
            from src.domains.runtime.a2a_event_dispatch_dedupe import (
                DISPATCH_KEY_PAYLOAD_FIELD,
                DUPLICATE_A2A_EVENT_DISPATCH_REASON,
                a2a_dispatch_identity,
                bind_a2a_event_dispatch,
                claim_a2a_event_dispatch,
                compute_dispatch_key_for_payload,
                purge_stale_a2a_event_dispatch,
            )
            from src.api.a2a_dispatch_idempotency import (
                detect_comment_only_rectification,
            )
            _ad_payload = state.payload if isinstance(state.payload, dict) else {}
            _ad_idem = str(_ad_payload.get("idempotency_key") or "").strip()
            _ad_exempt = (
                "-fr-" in _ad_idem
                or bool(_ad_payload.get("force") or _ad_payload.get("_reissue"))
                or bool(_ad_payload.get("compensated_by"))
                or bool(detect_comment_only_rectification(_ad_payload))
            )
            if not _ad_exempt:
                _ad_ident = a2a_dispatch_identity(_ad_payload)
                _ad_key = compute_dispatch_key_for_payload(
                    state.repo_key, _ad_payload, state.agent_type, event_seq=state.seq)
                if _ad_key:
                    # 无 head 事件（``a2aseq:`` 键）在创建期拿不到 state.seq，键只能在派发层
                    # 算出：写回事件 state.payload，供报告发布侧按同一键归到单槽。
                    if not str(_ad_payload.get(DISPATCH_KEY_PAYLOAD_FIELD) or "").strip():
                        from src.api.event_store import merge_event_payload
                        merge_event_payload(state.seq, {DISPATCH_KEY_PAYLOAD_FIELD: _ad_key})
                    _ad_kind, _ad_info = claim_a2a_event_dispatch(
                        state.repo_key, _ad_key,
                        pr_number=_ad_ident["pr_number"],
                        head_sha=_ad_ident["head_sha"],
                        agent=state.agent_type, event_seq=state.seq)
                    if _ad_kind == "duplicate":
                        from src.api.event_store import (
                            append_skipped_event as _ad_append_skip,
                            mark_comment_dispatch_skipped as _ad_mark_skipped,
                        )
                        _ad_hit = int((_ad_info or {}).get("state.seq") or 0)
                        _ad_hit_txt = str(_ad_hit) if _ad_hit > 0 else "unknown"
                        _ad_reason = (
                            f"{DUPLICATE_A2A_EVENT_DISPATCH_REASON}"
                            f"（pr=#{_ad_ident['pr_number']} "
                            f"head={(_ad_ident['head_sha'] or '-')[:12]} 已派发，"
                            f"命中事件 seq={_ad_hit_txt}，本事件 seq={state.seq} "
                            f"不再新建任务）")
                        _ad_mark_skipped(state.seq, _ad_reason)
                        _ad_append_skip(
                            state.repo_key, "a2a_event",
                            DUPLICATE_A2A_EVENT_DISPATCH_REASON,
                            detail=(f"dispatch_key={_ad_key} "
                                    f"pr={_ad_ident['pr_number']} "
                                    f"head={_ad_ident['head_sha'] or '-'} "
                                    f"agent={state.agent_type} "
                                    f"idempotent_hit_seq={_ad_hit_txt}"),
                            issue_id=state.issue_id or "#0")
                        state.result["skipped"] = DUPLICATE_A2A_EVENT_DISPATCH_REASON
                        state.result["idempotent"] = True
                        if _ad_hit > 0:
                            state.result["idempotent_hit_seq"] = _ad_hit
                        log.info(f"Pipeline: a2a event dispatch idempotent skip — "
                                 f"repo={state.repo_key} pr=#{_ad_ident['pr_number']} "
                                 f"head={_ad_ident['head_sha'] or '-'} agent={state.agent_type} "
                                 f"event_seq={state.seq} hit_seq={_ad_hit_txt}")
                        return state.result
                    if _ad_kind == "claimed":
                        bind_a2a_event_dispatch(state.repo_key, _ad_key, state.seq,
                                                status="dispatched")
                purge_stale_a2a_event_dispatch()
        except Exception as _ad_e:  # noqa: BLE001 - 闸门故障 fail-open
            log.warning(f"Pipeline: a2a event dispatch dedupe check failed (allow): {_ad_e}")

    # 执行分派：从引擎集合选引擎（专属→全局→本机，engine-selection-design.md v2）；
    # Phase 3 (#699)：所有路径统一入队（queue_remote/direct 均经 enqueue_task）。
    from src.domains.runtime.engine.engine_select import (
        pick_engine, engine_name, get_scene_pool_engine_ids, POOL_SOURCE_SCENE_MISSING,
        scene_binding_is_bound, scene_dispatch_failure_reason)
    from src.domains.runtime.engine.service import get_execution_mode, EXEC_MODE_DIRECT
    # Issue #1208：入队三分叉（selector / uid 池 / legacy id）——selector 非空走 selector
    # 路径（fail-closed 零命中不入队 + 文案分流），否则回落既有池路径（行为零变化）
    state._gate_mode, state._gate_payload, state._gate_fail = _scene_pool_gate(
        state._issue_scene, state.agent_type, repo_key=state.repo_key, user_id=state._issue_scene_uid)
    state._pool_source = ""     # Issue #3790：门禁上抛的来源（scene_missing 等），入队显式透传
    if state._gate_mode == "selector":
        state._pool_engine_ids = state._gate_payload["pool_engine_ids"]      # 恒空串（selector 任务两池列均空）
        state._pool_selector = state._gate_payload["pool_selector"]
        state._pool_source = state._gate_payload.get("pool_engine_source", "")
    elif state._gate_fail:
        # selector 零命中 fail-closed：不入队 + event failed（配置死/瞬时死文案分流）
        log.warning(f"Pipeline: scene={state._issue_scene} agent={state.agent_type} selector zero-hit, "
                    f"skip enqueue (Issue #1208): {state._gate_fail}")
        _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                            state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                            pool_engine_source=state._pool_source, scene_id=state._issue_scene or "",
                            pool_engine_ids=state._pool_engine_ids or "")
        _fail_event(state.seq, state._gate_fail)
        return _PIPELINE_STOP, state
    else:
        state._pool_engine_ids = state._gate_payload["pool_engine_ids"]
        state._pool_selector = ""
        state._pool_source = state._gate_payload.get("pool_engine_source", "")
    # Issue #3790：场景未在仓内 scene pool 登记 → 立即回填事件 payload，后续失败文案
    # 也带原因码（运营可区分「场景未注册」与「引擎离线」）
    # Issue #5978：门禁产出的显式集合标记（selector/无绑定恒 0）随入队透传
    state._pool_explicit = (state._gate_payload or {}).get("pool_explicit", 0) if state._gate_mode in ("selector", "pool") else 0
    state._scene_missing = state._pool_source == POOL_SOURCE_SCENE_MISSING
    if state._scene_missing:
        _land_scene_missing_payload(state.seq, state.repo_key, state._issue_scene, state.agent_type)
    try:
        state.engine_id = pick_engine(state.repo_key, state.agent_type, fallback_runtime_id=state.runtime_id or 0,
                                scene_id=state._issue_scene, user_id=state._issue_scene_uid)
        log.info(f"Pipeline: pick_engine returned engine_id={state.engine_id} for repo={state.repo_key} agent={state.agent_type} seq={state.seq}")
    except Exception as _pe:
        log.warning(f"Pipeline: pick_engine exception: {_pe}")
        state.engine_id = None
    # Issue #5098：场景池为 None（绑定引擎全不可达）且仅有瞬时原因 → 用原始绑定
    # id 回填池并取首 id 作引擎占位，避免 pick_engine=None 提前判死；永久错误
    # （no_tag/scope_mismatch/engine_missing）保持下方 #259 立即失败语义。
    state.engine_id, state._pool_engine_ids = _resolve_transient_dispatch_retry_5098(
        state.engine_id, state._pool_engine_ids, state._issue_scene or "", state.agent_type, state.repo_key,
        state._issue_scene_uid, state._scene_missing)
    if state.engine_id is None:
        log.info(f"Pipeline: no available engine for repo={state.repo_key} agent={state.agent_type}, seq={state.seq}, skip")
        # 创建 failed 状态的 task 快照（供重派复用参数，否则重派报"无关联任务"）
        _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                            state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                            pool_engine_source=state._pool_source, scene_id=state._issue_scene or "",
                            pool_engine_ids=state._pool_engine_ids or "")
        # Issue #3790：场景未登记必须先报「仓内不存在（scene_missing）」，不能笼统报
        # 「无可用引擎」——否则运营只能看到「引擎离线」，丢失真实原因
        if state._scene_missing:
            _fail_event(state.seq, _scene_missing_failure_reason(state._issue_scene, state.agent_type, state.repo_key))
        elif state._issue_scene and scene_binding_is_bound(
                state._issue_scene, state.agent_type, repo_key=state.repo_key, user_id=state._issue_scene_uid):
            # Issue #5938：绑定场景失败必须给出阶段化原因（deregistered/tag_filtered/
            # heartbeat/all_offline），不再笼统报 engine_unavailable。
            _fail_event(state.seq, scene_dispatch_failure_reason(
                state._issue_scene, state.agent_type, repo_key=state.repo_key, user_id=state._issue_scene_uid))
        else:
            _fail_event(state.seq, _engine_unavailable_reason_5294())
        return _PIPELINE_STOP, state
    # Plugin 模式 + engine_id=0：无主池任务（广播），多个引擎通过 claim_by_tag 竞争认领。
    # 非 direct 模式均走广播（queue_remote + auto）；仅 direct 模式走本机 direct（自动选引擎）。
    # 场景 engine_runtime_ids 限定广播范围（写入 pool_engine_ids 字段）。
    # Issue #112 修复：所有模式都获取 pool_engine_ids，确保场景引擎绑定生效
    # Issue #259：写入前已按健康过滤（get_scene_pool_engine_ids 内部）。
    # Issue #1208：池解析已由上方 _scene_pool_gate 三分叉统一完成（selector 场景
    # _pool_selector 承载圈池语义、_pool_engine_ids 恒空；pool 场景语义不变），不再重复解析。
    if state._pool_engine_ids is None:
        # 方案A：场景绑定的引擎全部离线/失联 → 不入队，事件置 failed 并明确提示
        log.warning(f"Pipeline: scene={state._issue_scene} agent={state.agent_type} engines all offline, skip (Issue #259)")
        _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                            state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                            pool_engine_source=state._pool_source, scene_id=state._issue_scene or "",
                            pool_engine_ids=state._pool_engine_ids or "")
# Issue #5938：绑定场景池解析为空时输出阶段化原因（deregistered/tag_filtered/
        # heartbeat/all_offline）；诊断函数异常时降级为通用文案（catch 真正兜住异常）。
        try:
            state._reason_offline = scene_dispatch_failure_reason(
                state._issue_scene, state.agent_type, repo_key=state.repo_key, user_id=state._issue_scene_uid)
        except Exception as _e5938:
            log.warning(f"Pipeline: scene stage reason resolve failed: {_e5938}")
            state._reason_offline = ""
        if not state._reason_offline:
            state._reason_offline = (f"场景绑定的引擎全部离线（scene={state._issue_scene}, "
                               f"agent={state.agent_type}），请检查引擎在线状态")
        # Issue #5294：开关开启后本机直连行不再参与派发/认领——若全站已无远端在线引擎，
        # 「全部离线」与「请配置本机引擎」都是误导（用户照做仍拿到同一个空池），点明开关。
        if _no_remote_online_engine_5294():
            state._reason_offline += ("；本机引擎识别已关闭（disable_recognize_local_engine），"
                                "本机直连引擎不参与派发，请配置 worker 引擎后重派")
        # Issue #5208：逐引擎判定明细（心跳/健康分/阈值/失败率/命中规则）；
        # 心跳正常而被健康分/失败率拒绝时不得报「全部离线」。阶段化文案已含明细时跳过。
        try:
            from src.domains.runtime.engine.dispatch_decision import (
                scene_dispatch_failure_detail, format_dispatch_failure_reason)
            state._d5208 = scene_dispatch_failure_detail(
                state._issue_scene or "", state.agent_type, repo_key=state.repo_key or "")
            state._fdd5208 = format_dispatch_failure_reason(state._d5208, "")
            if state._fdd5208 and state._fdd5208 not in state._reason_offline:
                state._reason_offline = f"{state._reason_offline}；{state._fdd5208}"
        except Exception as _e5208:
            log.warning(f"Pipeline: dispatch detail build failed (Issue #5208): {_e5208}")
        # Issue #3790：场景未登记时不得归档成「引擎全部离线」，先报仓内不存在（原因码 scene_missing）
        if state._scene_missing:
            state._reason_offline = _scene_missing_failure_reason(state._issue_scene, state.agent_type, state.repo_key)
        # Issue #496：PR merged → sre 收尾链路（merge webhook 一次性投递，无二次触发机会）
        # 保留 #259 即时终态语义的同时追加派发级自动重试（引擎恢复后自动重派）。
        if state.event_type == "pull_request_merged" and state.agent_type == "sre":
            state._retry_scheduled = False
            try:
                from src.api.pr_merged_sre_retry import schedule_pr_merged_sre_retry
                state._retry_scheduled = schedule_pr_merged_sre_retry(
                        state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name or "",
                        state.skill_id or 0, state.skill_path or "", state.evt, issue_id=state.issue_id or "",
                        runtime_id=state.runtime_id or 0, scene_id=state._issue_scene or "",
                        scene_uid=state._issue_scene_uid or 0)
                if state._retry_scheduled:
                    state._reason_offline += "；已安排自动重试（引擎恢复后自动重派，Issue #496）"
            except Exception as _e496:
                log.warning(f"Pipeline: schedule #496 sre merge retry failed: {_e496}")
            if not state._retry_scheduled:
                # Issue #544 L4：未安排上自动重试（参数不全/异常）→ 断链即时提示 Issue
                try:
                    from src.api.pr_merged_sre_retry import _notify_issue_broken_chain
                    _notify_issue_broken_chain(state.repo_key, state.issue_id or "", state._reason_offline)
                except Exception as _ne544:
                    log.warning(f"Pipeline: #544 broken-chain notify failed: {_ne544}")
        _fail_event(state.seq, state._reason_offline)
        return _PIPELINE_STOP, state
    if state.engine_id == 0 and is_plugin_mode() and get_execution_mode() != EXEC_MODE_DIRECT:
        state._be = state.backend or "opencode"
        # 智能推荐模式：强制限定 opencode 引擎认领（推荐任务轻量，opencode 最快）
        state._rec_no_claimant_5294 = False
        # [族匹配修正 12-03] 原 SQL `name='opencode'` 只圈裸名（本机直装引擎），
        # 云沙箱引擎名形如 `opencode:tpl:cred:provider`（冒号长名）全被排除——
        # 白名单只含本机引擎，一旦它无对应角色标签（claim 不可达）任务即
        # #1487 硬失败（实测 issue #35 t_9fda3e12134e）。改按引擎名前缀圈
        # opencode 全族，长名云引擎与裸名本机引擎同池竞争。
        if state._is_scene_recommend:
            try:
                import json as _json
                # Issue #5294：本机直连行（credential_id=0）在开关开启后停止认领，
                # 广播池必须同源排除——否则任务写进池子无人认领，永停 queued。
                state._local_off_5294 = _local_engine_hidden_5294()
                state._excl_local_5294 = _auto_pick_excl_local_sql_5294(state._local_off_5294)
                with db_lock:
                    state.c = _rt_db.cursor()
                    state.c.execute("SELECT id FROM agent_runtimes "
                              "WHERE (name='opencode' OR name LIKE 'opencode:%') "
                              f"AND status='online'{state._excl_local_5294}")
                    state._oc_ids = [r[0] for r in state.c.fetchall()]
                if state._oc_ids:
                    state._pool_engine_ids = _json.dumps(state._oc_ids)
                    log.info(f"Pipeline (plugin broadcast): 智能推荐限定 opencode engines={state._oc_ids}")
                elif state._local_off_5294 and _no_remote_online_engine_5294():
                    # 无远端 opencode 且全站只剩本机在线行 → 「兜底放行」也是黑洞
                    state._rec_no_claimant_5294 = True
                    log.warning("Pipeline (plugin broadcast): 智能推荐无远端可认领引擎 "
                                "(disable_recognize_local_engine=on), seq=%s", state.seq)
                else:
                    log.info("Pipeline (plugin broadcast): 智能推荐无 online opencode，不限定（兜底放行）")
            except Exception as _oe:
                log.warning(f"Pipeline: 智能推荐 opencode 过滤失败: {_oe}")
        if state._rec_no_claimant_5294:
            _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                                state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                                pool_engine_source=state._pool_source,
                                pool_engine_ids=state._pool_engine_ids or "")
            _fail_event(state.seq, "无可用引擎（engine_unavailable）：智能推荐任务无远端引擎可认领"
                             "（本机引擎识别已关闭 disable_recognize_local_engine，"
                             "本机直连引擎不参与派发），请配置 worker 引擎后重派")
            return _PIPELINE_STOP, state
        log.info(f"Pipeline (plugin broadcast): engine_id=0 pool_tag={state.agent_type} pool_engine_ids={state._pool_engine_ids} seq={state.seq}")
        if state._be and state.seq > 0 and (state.skill_name or state._is_scene_recommend):
            # local-claimer 设计：场景绑定 → 'scene'（#253 硬约束，全灭不降级）；
            # 智能推荐的 opencode 限定是系统自动选择 → 'auto'（全灭时同样诚实失败）
            # Issue #3790：门禁上抛的来源优先（scene_missing 不得被改写为 scene）
            state._pes = state._pool_source or ("auto" if state._is_scene_recommend else "scene")
            _rec_6913 = _reconcile_scene_plugin_declarations(
                state.seq, state._issue_scene, state.agent_type, state.repo_key, state.engine_id, state._pool_engine_ids,
                user_id=state._issue_scene_uid)
            if _rec_6913.get("declared_not_loaded"):
                state.result["plugin_declared_not_loaded"] = _rec_6913["declared_not_loaded"]
            _enqueue_pipeline_task(state.repo_key, state.seq, state.agent_type, state._be, state.skill_name, state.evt,
                                   state.skill_id, state.skill_path, state.engine_id, state.issue_id,
                                   pool_engine_ids=state._pool_engine_ids, user_id=state._issue_scene_uid,
                                   is_scene_recommend=state._is_scene_recommend,
                                   pool_engine_source=state._pes,
                                   pool_selector=state._pool_selector,
                                   pool_explicit=state._pool_explicit)
        return _PIPELINE_STOP, state
    # backend 必须取已注册引擎的类型名（不沿用会话/字面默认），确保执行 CLI 与选中引擎一致
    state._be = engine_name(state.engine_id) or state.backend
    # 智能推荐模式 backend 被清空 → 兜底 opencode（auto-select 会覆盖为实际引擎名）
    if not state._be and state._is_scene_recommend:
        state._be = "opencode"
    if not state._be or state.seq <= 0:
        return _PIPELINE_STOP, state
    # 智能推荐模式允许 skill_name 为空（纯 prompt，不用 skill 文件）
    if not state.skill_name and not state._is_scene_recommend:
        return _PIPELINE_STOP, state
    # engine_id=0：plugin direct/auto 兜底 → 自动选一个本机在线引擎执行
    return _stage_dispatch_4(state)

def _stage_dispatch_4(state):
    if not state.engine_id:
        # Issue #5294：开关开启（不识别本机引擎）→ 自动选机一律排除本机直连行
        # （credential_id=0）。执行侧 local_claimer 在开关开启时已停止认领，选中本机行
        # 只会把任务留在 queued（无人认领的黑洞）；与读路径同源，选不到即走显式
        # engine_unavailable 失败，不回退本机行、不静默改派。
        state._local_off_5294 = _local_engine_hidden_5294()
        state._excl_local_5294 = _auto_pick_excl_local_sql_5294(state._local_off_5294)
        state._no_engine_msg_5294 = _engine_unavailable_reason_5294(state._local_off_5294)
        # Issue #253 改动4：有显式绑定时 direct 自动选机只允许在绑定集合内挑（宁失败不跑飞）。
        # 原行为：全站 online/healthy 查询（opencode>codearts>其他），hermes 等池外引擎可被选中。
        state._pool_ids_253 = []
        if state._pool_engine_ids:
            try:
                import json as _json253
                state._pool_ids_253 = [int(x) for x in _json253.loads(state._pool_engine_ids) if x]
            except Exception:
                state._pool_ids_253 = []
        if state._pool_ids_253:
            # 绑定集合内选在线健康引擎；全灭 → failed + 人话原因，不碰全站
            state._bind_names_253 = []
            try:
                from src.domains.runtime.engine.engine_select import engine_name as _en253
                state._bind_names_253 = [_en253(int(x)) or str(x) for x in state._pool_ids_253]
            except Exception:
                state._bind_names_253 = [str(x) for x in state._pool_ids_253]
            state._picked_253 = 0
            try:
                from src.kernel.session_manager import db as _db, db_lock as _dbl
                with _dbl:
                    state._c = _rt_db.cursor()
                    state._ph253 = ",".join("?" * len(state._pool_ids_253))
                    state._c.execute(
                        f"SELECT id, name FROM agent_runtimes WHERE status='online' AND healthy=1 "
                        f"AND id IN ({state._ph253}){state._excl_local_5294} "
                        f"ORDER BY CASE name WHEN 'opencode' THEN 0 WHEN 'codearts' THEN 1 ELSE 2 END LIMIT 1",
                        tuple(state._pool_ids_253))
                    state._row = state._c.fetchone()
                if state._row:
                    state._picked_253 = state._row[0]
                    state.engine_id = state._row[0]
                    state._be = state._row[1] or state._be
                    log.info(f"Pipeline: direct auto-select within scene binding {list(set(state._bind_names_253))} "
                             f"-> id={state.engine_id} name={state._be}, seq={state.seq} (grape#253)")
            except Exception as _e:
                log.warning(f"Pipeline: binding-constrained engine query failed: {_e}, seq={state.seq}")
            if not state._picked_253:
                log.info(f"Pipeline: scene binding {list(set(state._bind_names_253))} all offline for direct "
                         f"auto-select, seq={state.seq}, skip (grape#253)")
                _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                                    state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                                    pool_engine_source=state._pool_source,
                                    scene_id=state._issue_scene or "",
                                    pool_engine_ids=state._pool_engine_ids or "")
                _fail_event(state.seq, f"场景绑定的引擎（{', '.join(sorted(set(state._bind_names_253)))}）"
                                 f"全部不可用，direct 模式无法选机（grape#253）"
                                 + ("；本机引擎识别已关闭（disable_recognize_local_engine），"
                                    "本机直连引擎不参与派发" if state._local_off_5294 else ""))
                return _PIPELINE_STOP, state
        else:
            # 无绑定（空 pool）→ 原全站自动选机行为不变
            log.info(f"Pipeline: engine_id=0, auto-selecting local engine for seq={state.seq}")
            # 尝试取一个本机在线引擎（优先 opencode，其次 codearts，最后 hermes）
            # org_id 隔离：从 managed_repos 推断仓库 org_id，非个人组织只选该组织引擎
            from src.domains.mgmt.public import get_meta_value as _gmv  # 跨域走 owner public
            try:
                from src.kernel.session_manager import db as _db, db_lock as _dbl
                from src.domains.mgmt.public import is_org_personal
                log.info(f"Pipeline: acquiring db_lock for engine query, seq={state.seq}")
                from src.domains.mgmt import public as _mgmt_public_org
                with _dbl:
                    state._c = _rt_db.cursor()
                    # 仓库 org_id 归 mgmt（managed_repos）：owner 侧一条语句，自有 DSN/单库同一份。
                    # repo_key 是唯一键，原语句的 ORDER BY org_id DESC 不改变结果集。
                    state._mr_org = _mgmt_public_org.repo_org_id_any(state.repo_key)
                    state._mr = (state._mr_org,) if state._mr_org else None
                    state._mr_org_id = (state._mr[0] if state._mr and state._mr[0] else 0)
                    state._is_personal = is_org_personal(state._mr_org_id) if state._mr_org_id else True
                    # Issue #6073 F3：org 隔离比较不再写 SQL 字面量 org_id=0/org_id=?，
                    # 改 Python 侧 _org_key 同源归一（SQLite TEXT '' vs MySQL ''→0 分叉）。
                    state._c.execute(f"SELECT id, name, org_id FROM agent_runtimes WHERE status='online' AND healthy=1{state._excl_local_5294} ORDER BY CASE name WHEN 'opencode' THEN 0 WHEN 'codearts' THEN 1 ELSE 2 END")
                    state._row = _select_online_engine_for_org(state._c.fetchall(), state._mr_org_id, state._is_personal)
                log.info(f"Pipeline: engine query done, row={state._row}, seq={state.seq}")
                if state._row:
                    state.engine_id = state._row[0]
                    state._be = state._row[1] or state._be
                    log.info(f"Pipeline: auto-selected local engine id={state.engine_id} name={state._be}, seq={state.seq}")
                else:
                    log.info(f"Pipeline: engine_id=0 no online engine, seq={state.seq}, skip")
                    _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                                        state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                                        pool_engine_source=state._pool_source,
                                        scene_id=state._issue_scene or "",
                                        pool_engine_ids=state._pool_engine_ids or "")
                    _fail_event(state.seq, state._no_engine_msg_5294)
                    return _PIPELINE_STOP, state
            except Exception as _e:
                log.warning(f"Pipeline: auto-select engine failed: {_e}")
                _create_failed_task(state.repo_key, state.seq, state.agent_type, state.backend or "", state.skill_name,
                                    state.skill_path, state.skill_id, state.evt, state.issue_id, state.runtime_id or 0,
                                    pool_engine_source=state._pool_source,
                                    scene_id=state._issue_scene or "",
                                    pool_engine_ids=state._pool_engine_ids or "")
                _fail_event(state.seq, state._no_engine_msg_5294)
                return _PIPELINE_STOP, state
    try:
        # Issue #372 §12.7: dispatch 段包 try/except，异常时 _fail_event 释放 guard
        # Phase 3 (#699)：direct 即时执行已移除，remote/direct 统一
        # 入队（status=queued）；本机引擎任务由 local_claimer 确定性认领（≤3s），
        # 广播/远端任务由 worker 认领。智能推荐模式 skill_name 可为空（纯 prompt）。
        if state._be and state.seq > 0 and (state.skill_name or state._is_scene_recommend):
            _rec_6913 = _reconcile_scene_plugin_declarations(
                state.seq, state._issue_scene, state.agent_type, state.repo_key, state.engine_id, state._pool_engine_ids,
                user_id=state._issue_scene_uid)
            if _rec_6913.get("declared_not_loaded"):
                state.result["plugin_declared_not_loaded"] = _rec_6913["declared_not_loaded"]
            _enqueue_pipeline_task(state.repo_key, state.seq, state.agent_type, state._be, state.skill_name, state.evt,
                                   state.skill_id, state.skill_path, state.engine_id, state.issue_id,
                                   pool_engine_ids=state._pool_engine_ids, user_id=state._issue_scene_uid,
                                   is_scene_recommend=state._is_scene_recommend,
                                   pool_engine_source=state._pool_source,
                                   pool_explicit=state._pool_explicit)
            log.info(f"Pipeline: enqueued agent execution, seq={state.seq}, repo={state.repo_key}, agent={state.agent_type}, engine={state.engine_id}")
    except Exception as _de:
        log.warning(f"Pipeline: dispatch exception for seq={state.seq}: {_de}")
        _fail_event(state.seq, f"pipeline dispatch exception: {_de}")

    return _PIPELINE_STOP, state


# ====== VCS provider 分流辅助 ======


# 段函数集合：源码级守卫按段扫描（run_pipeline 仅保留编排壳）。
PIPELINE_STAGE_FUNCS = (_stage_normalize, _stage_admit, _stage_admit_2,
                        _stage_admit_3, _stage_route, _stage_guard,
                        _stage_dispatch, _stage_dispatch_2, _stage_dispatch_3,
                        _stage_dispatch_4)

def _is_github_repo(repo_key: str) -> bool:
    """判断 repo_key 是否为 GitHub 仓库（provider 前缀 github:）。"""
    return bool(repo_key) and repo_key.startswith("github:")


def _get_repo_api_token(repo_key: str) -> str:
    """根据 repo_key 的 provider 获取对应 VCS API token。

    GitHub → get_github_token；GitCode → get_repo_token_with_refresh。
    """
    if _is_github_repo(repo_key):
        try:
            from src.domains.mgmt.public import get_github_token  # 跨域走 owner public
            return get_github_token(repo_key=repo_key) or ""
        except Exception:
            return ""
    try:
        from src.domains.mgmt.public import get_repo_token_with_refresh  # 跨域走 owner public
        return get_repo_token_with_refresh(repo_key) or ""
    except Exception:
        return ""


def _github_fetch_issue(owner: str, repo: str, issue_num: str, token: str) -> dict:
    """通过 GitHub API 获取 Issue 详情。失败抛异常。"""
    from src.domains.mgmt.public import _github_req
    return _github_req("GET", f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_num}", token=token)


def _github_list_issue_comments(owner: str, repo: str, issue_num: str, token: str) -> list:
    """通过 GitHub API 获取 Issue 评论列表。失败抛异常。"""
    from src.domains.mgmt.public import _github_req
    result = _github_req("GET", f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_num}/comments?per_page=100", token=token)
    return result if isinstance(result, list) else []


def _github_post_issue_comment(owner: str, repo: str, issue_num: str, body: str, token: str) -> dict:
    """通过 GitHub API 发 Issue 评论。失败抛异常。"""
    from src.domains.mgmt.public import _github_req
    return _github_req("POST", f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_num}/comments", token=token, body={"body": body})


def _ledger_record_comment(provider: str, repo_key: str, repository: str, issue_num, body: str, resp,
                           content_type: str = "issue_comment", origin_task: str = "") -> None:
    """Issue #453 代发台账（S12 写入点3/4）：系统发评论成功后记账。best-effort 不抛异常。

    - provider: gitcode / github（分平台只影响 ID 提取字段）
    - resp: VCS 响应（dict 带 id）；GitHub 路径由 _github_post_issue_comment 返回 dict；
      GitCode 裸 urllib 路径由调用方读响应 JSON 后传入
    - 指纹记剥离 marker 后正文的 md5（仅用于旁路告警核对，不参与拦截）
    """
    try:
        from src.kernel.outbound_ledger import record_outbound, extract_content_id, content_hash_md5
        _rk = repo_key or ""
        if not _rk and repository:
            from src.kernel.repo_key import to_repo_key
            _rk = to_repo_key(repository, provider)
        _cid = extract_content_id(resp, content_type) if isinstance(resp, dict) else ""
        if not _cid:
            from src.kernel.config import log as _log
            _log.warning(f"outbound_ledger: comment response carries no content ID "
                         f"(provider={provider}, repo={repo_key}, issue={issue_num}) — silent-miss risk, "
                         f"check provider response field mapping")
        record_outbound(provider, _rk, content_type, _cid, issue_number=str(issue_num or ""),
                        origin_channel="webhook", origin_task=origin_task,
                        content_hash=content_hash_md5(body))
    except Exception as e:
        log.warning(f"outbound_ledger record comment failed (non-blocking): {e}")


def _fetch_issue_assignee(repo_key: str, issue_id: str) -> str:
    """调 VCS API 获取 Issue 责任人（assignee.login）。失败返回空。

    读路径统一走卡驱动命令层 `_vcs_get_issue`（D18/S28：github/gitcode/gitee/
    gitlab 同一条代码路径）——此前的 "github 否则 gitcode v5" 二分会让
    gitee/gitlab 仓打成 gitcode API（读不到数据）。
    无 token / 网络异常 / 404 一律降级返回空串（不抛异常）。
    用于 pipeline 责任人显示（issue_state.assignee），取代"从事件 payload 猜 assignee"。
    """
    num = _issue_num_from(issue_id)
    if not num:
        return ""
    _state, _d = _vcs_get_issue(repo_key, num)
    if _state == "unknown":
        # FR-12.1: 无法核实（无 token / 网络异常）时记 warning，不静默
        log.warning(f"_fetch_issue_assignee: no resolvable token or VCS API error for "
                    f"{repo_key}#{num}, assignee resolution degraded")
        return ""
    if not isinstance(_d, dict):
        return ""
    asg = _d.get("assignee") or {}
    login = asg.get("login", "") if isinstance(asg, dict) else ""
    return login or ""


def _issue_num_from(issue_id: str) -> str:
    s = (issue_id or "").strip().lstrip("#")
    return s if s and s != "0" else ""


def _env_number(name: str, default, lo, hi, cast=float):
    """Issue #2925：环境变量取数值并夹到 [lo, hi]；非法/缺失回落默认值。"""
    try:
        raw = os.environ.get(name)
        if raw is None or str(raw).strip() == "":
            return default
        v = cast(str(raw).strip())
        return max(lo, min(hi, v))
    except Exception:
        return default


# Issue #2925：pipeline 窗口内标题兜底的执行边界（默认 8 并发 / 4s 总 deadline /
# 3.5s 单请求超时）。可配置是为了压测与线上限流时无需发版：并发越高越逼近 VCS
# 限流阈值，deadline 保证冷请求上限，单请求超时保证线程最迟在 deadline 附近退出。
#
# 数值来源（架构闸 C-1 补齐）：
#   · 并发 8 / 范围 1~16：`docs/issue-2925/spec.md` 验收项 2 与 `plan.md` §三层收敛
#     明确要求「有限并发」；8 是「97 条在 4s 内跑完」的最小并发
#     （97×0.22s/8 ≈ 2.7s），上限 16 给压测留一倍余量。
#   · 总 deadline 4.0s / 范围 0.5~30：spec 验收项 2 要求冷请求 ≤5s，4s 留 1s 给
#     响应组装；0.5 为避免误配成 0 秒让功能整体失效。
#   · 单请求超时 3.5s：略小于总 deadline（须在 deadline 附近退出），
#     issue 实测单次 issue 详情 0.44s，3.5s ≈ 8 倍余量。
#   · 上界 30.0s（deadline / timeout）：与「单次 HTTP 请求不可超过 30s」同量级，
#     超过即等同本请求不返回，无业务意义。
def _title_fetch_concurrency() -> int:
    return _env_number("GRAPE_PIPELINE_TITLE_FETCH_CONCURRENCY", 8, 1, 16, int)


def _title_fetch_deadline() -> float:
    return _env_number("GRAPE_PIPELINE_TITLE_FETCH_DEADLINE", 4.0, 0.5, 30.0)


def _title_fetch_timeout() -> float:
    return _env_number("GRAPE_PIPELINE_TITLE_FETCH_TIMEOUT", 3.5, 0.5, 30.0)


def _resolve_issue_read_token(repo_key: str) -> str:
    """Issue #2925：Issue 读路径 token 解析（口径与 `_vcs_get_issue` 完全一致），
    供批量兜底在单次请求内只解析一次，杜绝逐条 token 查询。"""
    if _is_github_repo(repo_key):
        from src.domains.mgmt.public import get_github_token  # 跨域走 owner public
        return get_github_token(repo_key=repo_key) or ""
    from src.domains.mgmt.public import get_repo_token_with_refresh  # 跨域走 owner public
    return get_repo_token_with_refresh(repo_key) or ""


def _build_issue_read_client(repo_key: str, token: str):
    """Issue #2925：单次请求内复用的 VcsApiClient（卡驱动 api_base/auth 语义不变）。"""
    from src.domains.runtime.vcs.api_client import VcsApiClient
    from src.kernel.repo_key import to_repo_key, split_owner_repo, parse_repo_key
    _rk = to_repo_key(repo_key)
    owner, rname = split_owner_repo(_rk)
    _prov, _o, _r = parse_repo_key(_rk)
    return VcsApiClient(_prov, token, owner, rname)


def _fetch_issue_title_via_api(repo_key: str, issue_id: str) -> str:
    """调 VCS API 获取 Issue 标题。失败返回空。

    读路径统一走卡驱动命令层 `_vcs_get_issue`（同 `_fetch_issue_assignee`）：
    取代 "github 否则 gitcode v5" 二分，gitee/gitlab 仓不再打成 gitcode API。
    无法核实 / 404 一律返回空串（不抛异常）。

    Issue #2925：pipeline 列表主路径已改为窗口内批量兜底
    （`fetch_issue_titles_batch`），本函数不再从列表路径调用，也不再负责回写；
    仅保留给需要单条标题的场景（如任务详情）复用。
    """
    num = _issue_num_from(issue_id)
    if not num:
        return ""
    _state, _d = _vcs_get_issue(repo_key, num)
    if _state != "exists" or not isinstance(_d, dict):
        return ""
    return _d.get("title", "") or ""


def fetch_issue_titles_batch(repo_key: str, issue_ids, max_workers: int = None,
                             deadline_seconds: float = None,
                             timeout: float = None, stats: dict = None) -> dict:
    """Issue #2925：窗口内占位标题的批量兜底（有界可收敛）。

    与逐条 `_fetch_issue_title_via_api` 的差别在「执行有界」：
      - token 与 `VcsApiClient` 单次请求只解析/构建一次，多线程共享（客户端无状态）；
      - 有限并发（默认 8，可配 `GRAPE_PIPELINE_TITLE_FETCH_CONCURRENCY`）；
      - 总 deadline（默认 4s，可配 `GRAPE_PIPELINE_TITLE_FETCH_DEADLINE`）到点即停，
        未完成的 future 直接放弃——单个 issue 的网络慢/失败不阻塞列表返回。

    返回 {issue_id: title}，只收录非空标题（是否占位由调用方按同一口径复核）。
    无 token / 客户端构建失败 / 上游异常一律降级为空结果，绝不抛出。

    `stats`（可选出参）：写入 `attempted`（真正开始执行的条数）、
    `attempted_ids`（真正开始执行的 issue_id 集合）与 `submitted`（成功提交到线程池
    的条数）。调用方据此区分「确实发起过上游请求但没拿到」与「没 token / 排队中被
    deadline 取消」——后者不得落负缓存标记，否则一次临时 token 缺失或超时会把这些
    issue 锁 6h 不再重试。`submitted - attempted` 即被 deadline 取消、从未外呼的条数。
    """
    from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
    # 总 deadline 从入口开始计时：token 解析 / 客户端构建也计入预算，避免刷新慢时
    # 穿透调用方传入的共享剩余时间（多组累计仍应 ≤ 请求级预算）。
    _deadline = max(0.1, float(deadline_seconds or _title_fetch_deadline()))
    _expire_at = time.monotonic() + _deadline
    # 只记录真正开始执行的任务：被 cancel_futures 取消的排队任务从未发请求。
    _started_ids: set = set()
    _submitted = 0
    if stats is not None:
        stats["attempted"] = 0
        stats["attempted_ids"] = _started_ids
        stats["submitted"] = 0
    _num_by_id: dict = {}
    for _iid in (issue_ids or []):
        _iid = str(_iid)
        _num = _issue_num_from(_iid)
        # issue 表的 issue_number 是数值列，PR 伪 id（#pr_*）与非法标识不参与兜底
        if _num and _num.isdigit():
            _num_by_id[_iid] = _num
    if not _num_by_id:
        return {}
    token = _resolve_issue_read_token(repo_key)
    if not token:
        log.warning(f"[pipeline] title backfill skipped: no VCS token for {repo_key} "
                    f"(candidates={len(_num_by_id)})")
        return {}
    # token 刷新可能访问 DB/网络，必须在发起任何请求前扣减总预算。
    _remain = _expire_at - time.monotonic()
    if _remain <= 0:
        log.warning(f"[pipeline] title backfill skipped: deadline exhausted during "
                    f"token resolution for {repo_key} "
                    f"(candidates={len(_num_by_id)})")
        return {}
    try:
        client = _build_issue_read_client(repo_key, token)
    except Exception as e:
        log.warning(f"[pipeline] title backfill skipped: client init failed for "
                    f"{repo_key}: {e}")
        return {}
    _remain = _expire_at - time.monotonic()
    if _remain <= 0:
        log.warning(f"[pipeline] title backfill skipped: deadline exhausted during "
                    f"client init for {repo_key} "
                    f"(candidates={len(_num_by_id)})")
        return {}
    _conc = max(1, int(max_workers or _title_fetch_concurrency()))
    # 单请求超时不得超过剩余总预算。
    _timeout = max(0.1, min(float(timeout or _title_fetch_timeout()), _remain))
    _out: dict = {}
    try:
        # 不用 with：退出时 shutdown(wait=True) 会等所有排队任务跑完，deadline 失去意义。
        _ex = ThreadPoolExecutor(max_workers=min(_conc, len(_num_by_id)),
                                 thread_name_prefix="pipeline-title")
        try:
            def _run_one(_iid, _num):
                # wrapper 置位：只有线程真正开始执行，才算「尝试过上游请求」。
                _started_ids.add(_iid)
                return _vcs_get_issue(repo_key, _num, client, _timeout)

            _futs = {}
            try:
                for iid, num in _num_by_id.items():
                    _futs[_ex.submit(_run_one, iid, num)] = iid
                    _submitted += 1
            except Exception as e:
                log.warning(f"[pipeline] title backfill submit failed for {repo_key} "
                            f"(submitted={_submitted}/{len(_num_by_id)}): {e}")
            _pending = set(_futs)
            while _pending:
                _remain = _expire_at - time.monotonic()
                if _remain <= 0:
                    break
                _done, _pending = wait(_pending, timeout=_remain,
                                       return_when=FIRST_COMPLETED)
                if not _done:
                    break
                for _f in _done:
                    _iid = _futs[_f]
                    try:
                        _state, _d = _f.result()
                    except Exception:
                        continue
                    if _state != "exists" or not isinstance(_d, dict):
                        continue
                    _title = _d.get("title", "") or ""
                    if _title:
                        _out[_iid] = _title
        finally:
            _ex.shutdown(wait=False, cancel_futures=True)
    except Exception as e:
        log.warning(f"[pipeline] title backfill batch failed for {repo_key}: {e}")
    finally:
        if stats is not None:
            stats["attempted"] = len(_started_ids)
            stats["submitted"] = _submitted
    return _out


def fetch_issue_via_vcs(repo_key: str, issue_number) -> tuple:
    """Issue #667：按 repo_key + issue_number 调 VCS API 核实 Issue 存在性并取详情。

    返回 (state, data)：
    - ("exists", {issue dict})：VCS 侧存在（data 至少含 title，可能为空标题）
    - ("missing", {})：VCS 侧明确 404（Issue 已删除/不存在）
    - ("unknown", {})：无法核实（无 token / 网络异常 / 非法编号），调用方按降级语义处理

    D18/S28 follow-up：实现收敛到卡驱动 `_vcs_get_issue`（返回契约同源）。
    此前的 "github 否则 gitcode v5" 二分会让 gitee/gitlab/gitee-类原生标识
    （如 IKUG2T）仓的核实恒为 unknown。
    """
    return _vcs_get_issue(repo_key, _issue_num_from(str(issue_number or "")))


def _parse_parent_issue_from_payload(payload: dict) -> str:
    """Parse parent issue ID from Issue body."""
    import re
    body = ""
    obj = payload.get("object_attributes") or payload.get("issue") or {}
    if isinstance(obj, dict):
        body = obj.get("description") or obj.get("body") or ""
    if not body and isinstance(payload, dict):
        body = payload.get("description") or payload.get("body") or ""
    if not body:
        return ""
    m = re.search(r'父任务.{0,30}?#?(\d+)', body, re.I | re.S)
    if m:
        return f"#{m.group(1)}"
    m2 = re.search(r'parent.?issue.{0,30}?#?(\d+)', body, re.I | re.S)
    if m2:
        return f"#{m2.group(1)}"
    return ""


def get_agent_workdir(repo_key: str, agent_type: str, issue_id: str = "",
                      pr_number: str = "") -> str:
    """Agent 工作目录（按 Issue/PR 双维度隔离，见 workdir-issue-centric-design.md §二）。

    - 有关联 Issue 且无 PR：#5 → {provider}/{owner}/{repo}/issues/5/{agent_type}/
    - 有关联 Issue 且有 PR（同 Issue 多 PR 隔离）：
      issues/5/pr-12/{agent_type}/
    - 无关联 Issue 的 PR 事件：#452 → {provider}/{owner}/{repo}/prs/452/{agent_type}/
    - 无 Issue 无 PR（push/#0）→ {provider}/{owner}/{repo}/{agent_type}-agent（兼容现状）

    Issue #3375：PR 维度隔离键消除「issue-less PR 共用 {agent_type}-agent、
    同 Issue 多 PR 共用 issues/<n>/<agent_type>」导致的跨 PR 产物/会话复用污染。
    pr_number 非数字/为空时行为与旧实现一致。
    """
    from src.kernel.repo_key import workspace_repo_dir
    _base = workspace_repo_dir(repo_key)
    num = _issue_num_from(issue_id)
    pr = _numeric_value(pr_number)
    if num:
        if pr:
            return os.path.join(_base, "issues", num, f"pr-{pr}", agent_type)
        return os.path.join(_base, "issues", num, agent_type)
    if pr:
        return os.path.join(_base, "prs", pr, agent_type)
    return os.path.join(_base, f"{agent_type}-agent")


def _rollback_auto_advance_stage(seq: int) -> None:
    """Issue #2118 复审：自动推进事件失败 → 回滚被提前推进的 stage。

    plugin/queue_remote 等异步路径下 stage 可能在派发尚未确认前就被写到下游；
    一旦该下游 A2A 事件最终 failed，就应把 stage 退回原节点，避免「stage 指向
    从未运行的下游」的静默断链。仅当事件携带 auto-advance `stage_guard`，且当前
    stage 仍等于 `guard.to` 时回滚（幂等：stage 已被其它路径推进/收敛则不动）。

    Issue #4375：events 归 runtime 域，原实现用 `session_manager.db` 直查 —— 三库
    拓扑下 mgmt 进程解析到 mgmt 库，恒 `1146 Table 'grape_prod_mgmt.events' doesn't
    exist` 且被 `except` 吞成 WARNING，回滚永不执行。现改走 runtime 域 public 只读口
    （`event_routing_payload`，游标由 `db_registry.cursor_for("runtime")` 路由），
    失败升 ERROR 并带连接事实串，便于分流「旧进程未重启」与「仍打错库」。
    """
    if not seq:
        return
    try:
        _seq = int(seq)
    except (TypeError, ValueError):
        return
    _issue_hint = ""
    _guard_hint = ""
    try:
        from src.domains.runtime import public as _rt_public
        evt = _rt_public.event_routing_payload(_seq)
        if not evt:
            return
        repo_key, issue_id = evt.get("repo_key") or "", evt.get("issue_id") or ""
        _issue_hint = str(issue_id)
        payload = evt.get("payload")
        if not isinstance(payload, dict):
            return
        guard = payload.get("stage_guard")
        if not isinstance(guard, dict):
            return
        from_stage = str(guard.get("from") or "").strip()
        to_stage = str(guard.get("to") or "").strip()
        _guard_hint = f"{from_stage}->{to_stage}" if (from_stage or to_stage) else ""
        if (not from_stage or not to_stage or from_stage == to_stage
                or not repo_key or not issue_id):
            return
        from src.api.session_store import get_issue_stage, set_issue_stage
        cur = (get_issue_stage(repo_key, issue_id) or {}).get("stage") or ""
        if cur != to_stage:
            return
        set_issue_stage(repo_key, issue_id, from_stage, from_stage)
        log.info(f"Pipeline: auto-advance rollback seq={seq} "
                 f"stage {to_stage}->{from_stage} issue={issue_id}")
    except Exception as e:
        # Issue #4375：每小时 5 条被 WARNING 吞掉，巡检查不到断链；升 ERROR 并带
        # `route/target_db/pid/host`（脱敏事实串，Issue #3909 同款），验收可分流根因。
        from src.kernel import db_registry
        log.error(
            f"Pipeline: auto-advance stage rollback failed seq={seq} "
            f"issue={_issue_hint or '-'} stage_guard={_guard_hint or '-'} "
            f"{db_registry.conn_facts('runtime')}: {e}"
        )


def _fail_event(seq: int, reason: str, exit_code: int = 1, diag: dict = None):
    """事件入队/启动失败 → 立即置 failed 终态（防卡 running 僵尸）。

    事件在 append_event 时即为 running，若后续入队/启动失败而不更新，
    事件将永远 running（无任务支撑、无详细记录）。所有失败路径统一走这里收口。
    同步更新 agent_tasks 表 status=failed（防止 events 已 failed 但 agent_tasks 仍 running）。

    Issue #418：补 exit_code 形参（默认 1，兼容既有调用点），webhook.py A2A
    早退分支统一走本入口，回写 result/exit_code/completed_at 三字段。
    Issue #476：扩展 diag 诊断上下文——
    - result 内嵌机器可读错误码前缀 `[<code>] <reason>`（免表结构变更，前端可解析）；
    - diag 字典（code/target_stage/phase/ref_seq 等）合并写入 events.payload._fail_diag，
      幂等：已存在 _fail_diag 的终态事件不被二次覆盖（与 result 终态保护同语义）。
    幂等：update_event_complete 自带终态保护（terminal→terminal 跳过），
    agent_tasks 更新限定 status IN ('running','queued','dispatched')，
    重复触发同一 seq 早退不覆盖已写入的终态诊断字段（双主安全）。
    """
    if not seq:
        return
    try:
        from datetime import datetime, timezone
        from src.api.event_store import update_event_complete
        from src.domains.runtime.agents.failure_info import build_failure_info
        # Issue #6586：带结构化 diag 的失败路径补齐目标节点/建议动作，空原因兜底可读文案；
        # diag-less 旧调用方保持错误类推断与原 result 载荷不变，避免非 A2A 渠道载荷漂移。
        if not str(reason or "").strip():
            reason = "任务异常中断，未捕获到原始报错"
        diag = dict(diag or {})
        _has_diag = bool(diag)
        _phase = str(diag.get("phase") or "dispatch")
        _code = str(diag.get("code") or "").strip()
        if _has_diag:
            diag["phase"] = _phase
            if _code:
                diag["code"] = _code
            diag.setdefault("target_node", str(diag.get("target_stage") or ""))
            if not diag.get("suggested_action"):
                diag["suggested_action"] = (
                    "确认目标节点/引擎可用后使用同一 payload 重试；"
                    "持续失败请按 suggested_command 人工重派")
        _result = reason
        if _code:
            _result = f"[{_code}] {reason}"
        # Issue #6003：仅「已尝试补偿且仍失败」才渲染「自动补偿已用尽」；
        # 未尝试补偿的路径（blocked/unknown/入口异常）保留人工重派标记但不谎称耗尽。
        _manual_redispatch = bool((diag or {}).get("manual_redispatch_required"))
        _comp_attempted = bool((diag or {}).get("compensation_attempted"))
        _comp_exhausted = bool((diag or {}).get("compensation_exhausted"))
        _suggested_command = str((diag or {}).get("suggested_command") or "")
        if _manual_redispatch and not _suggested_command:
            try:
                from src.domains.runtime.engine.a2a_dispatch_compensate import (
                    manual_redispatch_hint)
                _suggested_command = manual_redispatch_hint(seq)
                diag["suggested_command"] = _suggested_command
            except Exception:  # noqa: BLE001 - 建议命令生成失败不阻断失败落库
                _suggested_command = ""
        if _manual_redispatch:
            if _comp_exhausted:
                _suffix = "；需人工重派（自动补偿已用尽）"
            elif _comp_attempted:
                _suffix = "；需人工重派（自动补偿未成功）"
            else:
                _suffix = "；需人工重派（未尝试自动补偿）"
            if _suggested_command:
                _suffix += f"，建议命令: {_suggested_command}"
            _result = f"{_result}{_suffix}"
        _error_type = _code or {
            "prompt": "PromptBuildError",
            "dispatch": "DispatchError",
            "exception": "DispatchException",
        }.get(_phase, "DispatchError")
        # Issue #4887：diag 可携带归因字段（模块名/端口名/堆栈首帧），失败详情直接可查。
        _fi = build_failure_info(
            error_type=_error_type, phase=_phase, message=_result, exit_code=exit_code,
            module=str((diag or {}).get("module") or ""),
            port=str((diag or {}).get("port") or ""),
            first_frame=str((diag or {}).get("first_frame") or ""),
            # Issue #6586：可重试性与建议动作随结构化失败原因落库，前端/巡检可直接分流。
            retryable=diag.get("retryable"),
            suggested_action=str(diag.get("suggested_action") or ""),
            # Issue #6048：机器可读失败码落 failure_info.error_code，前端/巡检可直接分流
            # CREATE_TASK_FAILED / NO_TASK_ROW，不再只能靠 error_type=DispatchError 猜。
            error_code=_code,
            manual_redispatch_required=_manual_redispatch,
            compensation_attempted=_comp_attempted,
            compensation_exhausted=_comp_exhausted,
            suggested_command=_suggested_command,
            failure_category=str((diag or {}).get("root_cause") or ""))
        # Issue #6586：diag 未显式给可重试性时沿用 build_failure_info 的按错误类/消息
        # 推断结果回填，供 payload._fail_diag 与 failure_info 单一口径暴露，不盲目标可重试。
        if _has_diag and diag.get("retryable") is None and "retryable" in _fi:
            diag["retryable"] = _fi["retryable"]
        _now = datetime.now(timezone.utc).isoformat()
        # Issue #6048：终态写库自身失败是第二层 fail-open——重试后仍失败必须补偿直写
        # 最小终态 + ERROR + 指标，绝不让事件停在 running 等 sweeper 用无归因文案判死。
        _write_err = None
        for _attempt in range(3):
            try:
                update_event_complete(seq, "failed", exit_code=exit_code,
                                      completed_at=_now, result=_result,
                                      failure_info=_fi, raise_on_error=True)
                _write_err = None
                break
            except Exception as _we:  # noqa: BLE001 - 重试后补偿
                _write_err = _we
                if _attempt < 2:
                    try:
                        import time as _time
                        _time.sleep(0.05 * (_attempt + 1))
                    except Exception:
                        pass
        if _write_err is not None:
            # R1（复审）：低层 write 可能真实抛错（raise_on_error=True），此处读库也必须
            # 用 runtime 域连接 + 同一把域锁，避免 own-DSN 拓扑下锁与连接不同源。
            from src.domains.runtime.event_store import db as _es_db, db_lock as _es_lock
            _repo_key = ""
            try:
                with _es_lock:
                    _rc = _es_db.cursor()
                    _rc.execute("SELECT repo_key FROM events WHERE seq=?", (seq,))
                    _rr = _rc.fetchone()
                    _repo_key = (_rr[0] or "") if _rr else ""
            except Exception:
                pass
            _obs = _create_task_metrics.observe_failure(
                "fail_event_write_failed", _repo_key)
            log.error(f"CREATE_TASK_FAILED_ALERT consecutive={_obs['consecutive']} "
                      f"threshold={_obs['threshold']} reason=fail_event_write_failed "
                      f"repo={_repo_key or '-'} seq={seq} "
                      f"detail={_create_task_metrics.redact_summary(_write_err, limit=300)}")
            # 补偿：绕过终态收尾胶水直写最小可读终态，保证事件不悬停 running。
            try:
                with _es_lock:
                    _cc = _es_db.cursor()
                    _cc.execute(
                        "UPDATE events SET status='failed', exit_code=?, completed_at=?, "
                        "result=? WHERE seq=? AND status IN ('pending','running','dispatched')",
                        (exit_code, _now, _result, seq))
                    _es_db.commit()
                    if _cc.rowcount > 0:
                        log.error(f"Pipeline: _fail_event compensated seq={seq} -> failed "
                                  f"after write retries exhausted")
            except Exception as _ce:
                log.error(f"Pipeline: _fail_event compensation failed seq={seq}: {_ce}")
        # Issue #476：诊断上下文写入 events.payload._fail_diag（幂等：已存在不覆盖）
        if diag:
            try:
                from src.domains.runtime.event_store import db as _es_db, db_lock as _es_lock
                with _es_lock:
                    c = _es_db.cursor()
                    c.execute("SELECT status, payload FROM events WHERE seq=?", (seq,))
                    _cur = c.fetchone()
                    if _cur and _cur[0] == "failed":
                        _payload = {}
                        try:
                            _payload = json.loads(_cur[1] or "{}") if _cur[1] else {}
                            if not isinstance(_payload, dict):
                                _payload = {}
                        except Exception:
                            _payload = {}
                        if "_fail_diag" not in _payload:
                            _payload["_fail_diag"] = dict(diag)
                            c.execute("UPDATE events SET payload=? WHERE seq=?",
                                      (json.dumps(_payload, ensure_ascii=False), seq))
                            _es_db.commit()
            except Exception as _de:
                log.warning(f"Pipeline: _fail_event diag write failed seq={seq}: {_de}")
        # 同步更新 agent_tasks 表（如果有关联的 task）
        from src.domains.runtime.event_store import db as _es_db, db_lock as _es_lock
        with _es_lock:
            c = _es_db.cursor()
            c.execute(
                "UPDATE agent_tasks SET status='failed', completed_at=?, "
                "exit_code=COALESCE(exit_code, ?), "
                "errors=COALESCE(errors, ?) "
                "WHERE event_seq=? AND status IN ('running','queued','dispatched')",
                (_now, exit_code,
                 json.dumps([_result][:500]) if _result else None, seq)
            )
            _es_db.commit()
            if c.rowcount > 0:
                log.info(f"Pipeline: synced agent_tasks event_seq={seq} -> failed")
        # Issue #4238：失败终态回写需求——无其它在跑节点时 issue.status -> failed。
        # 与 event_store 共用同一胶水（mark_issue_failed_after_event），避免重复实现与口径漂移。
        try:
            from src.domains.runtime.event_store import (
                db as _es_db, db_lock as _es_lock, mark_issue_failed_after_event,
            )
            with _es_lock:
                _fk = _es_db.cursor()
                _fk.execute("SELECT repo_key, issue_id, agent_type FROM events WHERE seq=?", (seq,))
                _fr = _fk.fetchone()
            if _fr:
                mark_issue_failed_after_event(
                    _fr[0] or "", _fr[1] or "", int(seq), (_fr[2] or "") if _fr else "")
                # Issue #5206：skill_mismatch 守卫拦截后统一失败收敛
                # （失败评论含缺失文件清单 + 状态收敛 awaiting_input/failed + seq 留痕）。
                from src.domains.runtime.engine.skill_mismatch_converge import (
                    converge_skill_mismatch_failure, is_skill_mismatch_reason)
                if is_skill_mismatch_reason(_result, diag):
                    converge_skill_mismatch_failure(
                        _fr[0] or "", _fr[1] or "", int(seq), _result,
                        diag=dict(diag or {}, agent_type=str((diag or {}).get("agent_type") or "")),
                        agent_type=str((diag or {}).get("agent_type") or ""))
        except Exception as _ife:
            log.warning(f"Pipeline: _fail_event issue writeback failed seq={seq}: {_ife}")
        # Issue #2118 复审：自动推进事件失败时回滚被提前推进的 stage（幂等）。
        _rollback_auto_advance_stage(seq)
        log.info(f"Pipeline: event {seq} -> failed ({_result[:80]})")
    except Exception as e:
        log.error(f"Pipeline: _fail_event failed for seq={seq}: {e}")


# `_A2A_DRAIN_LOCK` 是**短锁**（仅覆盖取数阶段）：投递在锁外执行，锁不再覆盖派发，
# 因此不能再靠「重入拿不到锁」短路「终态钩子 → drain → 派发失败 _fail_event → 再次
# 终态 → 钩子」的递归链。改由线程级重入标记 `_drain_reentry` 在这条同线程递归链上
# 短路（见 `_in_a2a_drain`）；跨线程并发 drain/reconcile 不受影响，同 seq 只派发一次
# 仍由抢占 UPDATE（rowcount==1）保证。
_A2A_DRAIN_LOCK = threading.Lock()
_drain_reentry = threading.local()
# 仍视为「前序未结束」的状态：排队事件只在这些前序终态后才应派发。
_A2A_PRIOR_ACTIVE = ("running", "dispatched", "queued")


def _in_a2a_drain() -> bool:
    """当前线程是否已在一次 drain/reconcile 的派发阶段（同线程递归短路判据）。"""
    return bool(getattr(_drain_reentry, "active", False))


def _rt_claim_stage_guard(c, repo_key: str, issue_id: str, agent_type: str,
                          allow_seq: int = 0):
    """在 runtime 域连接上原子抢占阶段守卫（事件派发层不自持跨域读）。

    返回 ``(True, 0)`` 抢占成功/同一事件重入；``(False, holder_seq)`` 同阶段在跑。
    抢占/回读/陈旧回收复用 ``event_store.claim_stage_guard_on_cursor`` 单一原语
    （与全局 ``claim_stage_guard`` 同一实现与终态常量），此处仅做返回形态适配。
    """
    from src.domains.runtime.event_store import claim_stage_guard_on_cursor
    _ok, _holder = claim_stage_guard_on_cursor(
        c, repo_key, issue_id, agent_type, allow_seq=allow_seq,
        now=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    if _ok:
        return True, 0
    return False, int((_holder or {}).get("seq") or 0)


def _aggregate_recheck_max_attempts() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_ORG_AGGREGATE_MAX_ATTEMPTS", "3")))
    except Exception:
        return 3


def _not_before_ready(payload: dict) -> bool:
    """排队事件是否已到可派发时间（Issue #5434）。

    ``_requeue_queued_event`` 把超时/未确认派发的 running 事件回滚为 queued 并写入
    ``_not_before`` 退避；**所有** queued claim 前必须在同一处校验到期，否则被回滚
    的事件（通常带 blocking_seqs）会在下一次同 Issue 终态 drain 或巡检时被立即重派，
    退避形同虚设。缺省/解析失败按「立即到期」处理（兼容历史行）。
    """
    if not isinstance(payload, dict):
        return True
    _raw = payload.get("_not_before")
    if not _raw:
        return True
    try:
        due = datetime.fromisoformat(str(_raw).replace("Z", "+00:00"))
    except Exception:
        return True
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) >= due


def _delayed_recheck_due(payload: dict) -> bool:
    """排队事件是否携带到点的 `_not_before` 延迟派发标记（Issue #2118 复审）。"""
    if not isinstance(payload, dict) or not payload.get("_not_before"):
        return False
    return _not_before_ready(payload)


def _delayed_recheck_should_skip(repo_key: str, issue_id: str, agent_type: str,
                                 payload: dict) -> bool:
    """延迟重排事件到点后仍要复核：人工已改 stage 或 Issue 已收敛则不再补派。"""
    if not isinstance(payload, dict) or not payload.get("aggregate_recheck"):
        return False
    # Issue #2266：组织聚合复核事件是跨节点收口（org_aggregate），组织 Issue 的
    # stage 是 intake/owner（issue），不是 qa；按 stage != agent_type 判定会把它
    # 永久跳过 → 复核事件一直 queued，组织流水线看起来「卡住」。
    # 仅对普通 Issue 的延迟重排做 stage 漂移保护，组织聚合复核不参与该判定。
    if payload.get("org_id") and payload.get("dispatch_id"):
        return False
    try:
        from src.api.session_store import get_issue_stage
        cur = (get_issue_stage(repo_key, issue_id) or {}).get("stage") or ""
        if agent_type and cur and cur != agent_type:
            log.info(f"a2a queue reconcile: delayed recheck skip issue={issue_id} "
                     f"(stage='{cur}' != '{agent_type}')")
            return True
    except Exception:
        pass
    try:
        from src.api.patrol import issue_terminal
        if issue_terminal(repo_key, issue_id or ""):
            log.info(f"a2a queue reconcile: delayed recheck skip issue={issue_id} (terminal)")
            return True
    except Exception:
        pass
    return False


def _requeue_or_degrade_aggregate_recheck(qseq: int, repo_key: str, agent_type: str,
                                          issue_id: str, payload: dict, reason: str,
                                          code: str) -> None:
    """组织聚合重排事件派发失败：按退避重排，超过上限则转人工审核（Issue #2118 复审）。

    - 重排：把事件置回 queued 并推后 `_not_before`，由巡检 reconcile 补派（持久化真源）；
    - 降级：达到上限仍失败 → stage 置 pending_review 并 `_fail_event` 留痕，
      避免组织 Issue 静默停在 qa（无引擎/异常路径都有可查询终态）。
    """
    try:
        attempts = int((payload or {}).get("aggregate_attempt") or 0) + 1
    except Exception:
        attempts = 1
    max_attempts = _aggregate_recheck_max_attempts()
    if attempts <= max_attempts:
        backoff = min(300, 30 * attempts)
        next_at = (datetime.now(timezone.utc) + timedelta(seconds=backoff)).isoformat()
        new_payload = dict(payload or {})
        new_payload["aggregate_attempt"] = attempts
        new_payload["_not_before"] = next_at
        try:
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE events SET status='queued', payload=? WHERE seq=?",
                          (json.dumps(new_payload, ensure_ascii=False), int(qseq)))
                db.commit()
            log.warning(f"a2a queue drain: aggregate recheck requeued seq={qseq} "
                        f"attempt={attempts}/{max_attempts} backoff={backoff}s reason={reason[:120]}")
        except Exception as _re:
            log.warning(f"a2a queue drain: aggregate recheck requeue failed seq={qseq}: {_re}")
            _fail_event(qseq, f"组织聚合重排失败（requeue 失败）：{str(reason)[:150]}",
                        diag={"code": code, "phase": "aggregate_requeue"})
        return
    # 重试耗尽 → 转人工审核并留痕，保证有可查询终态
    try:
        from src.api.session_store import set_issue_stage
        if repo_key and issue_id:
            set_issue_stage(repo_key, issue_id, "pending_review", agent_type or "qa")
    except Exception as _se:
        log.warning(f"a2a queue drain: aggregate recheck pending_review failed seq={qseq}: {_se}")
    _fail_event(qseq, f"组织聚合重排多次失败，已转人工审核：{str(reason)[:150]}",
                diag={"code": code, "phase": "aggregate_exhausted",
                      "attempts": attempts, "max_attempts": max_attempts})


def _is_engine_unreachable_queue(payload: dict, qinfo: dict) -> bool:
    """Issue #5418：判断排队行是否因「目标引擎不可达」入队（无阻塞前序，靠恢复续投）。"""
    if not isinstance(qinfo, dict):
        return False
    if str(qinfo.get("queue_kind") or "") == "engine_unreachable":
        return True
    return str(qinfo.get("reason") or "") == "engine_unreachable"


def _is_rate_limited_queue(payload: dict, qinfo: dict) -> bool:
    """Issue #6407：判断排队行是否因「出站派发限流」入队（无阻塞前序，按批间隔续投）。"""
    if not isinstance(qinfo, dict):
        return False
    return str(qinfo.get("queue_kind") or "") == "rate_limited"


def _expire_engine_unreachable_queue(qseq: int, payload: dict, qinfo: dict,
                                     reason: str = "") -> None:
    """超过 TTL 的队列事件写 expired 流转后置 failed（留痕、不无限滞留）。

    Issue #6407：``queue_kind`` 区分 engine_unreachable / rate_limited，过期文案与
    诊断原因随排队类型走，避免限流排队被误标成引擎不可达。
    """
    from src.domains.runtime.event_store import mark_a2a_queue_expired
    _kind = str((qinfo or {}).get("queue_kind") or "engine_unreachable")
    _ttl_reason = (f"A2A 队列事件超过 TTL 仍未投递（{_kind}，"
                   f"attempts={int((qinfo or {}).get('attempts') or 0)}）："
                   f"{str(reason or (qinfo or {}).get('last_error') or '')[:160]}")
    mark_a2a_queue_expired(qseq, _ttl_reason)
    _fail_event(qseq, _ttl_reason, diag={
        "code": "a2a_queue_ttl_expired",
        "phase": "queue_expired",
        "reason": _kind,
        "attempts": int((qinfo or {}).get("attempts") or 0),
        "expires_at": (qinfo or {}).get("expires_at") or "",
    })


def _retry_engine_unreachable_queue(qseq: int, payload: dict, qinfo: dict,
                                    reason: str) -> None:
    """Issue #5418：续投仍不可达 → 回 queued + 退避；超过 TTL 则转终态失败。"""
    from src.domains.runtime.event_store import mark_a2a_queue_retry
    _updated = mark_a2a_queue_retry(qseq, reason=reason)
    if not _updated:
        # 已非 running（并发终态/被其它路径处置）→ 不再改动。
        return
    if _updated.get("expired"):
        _expire_engine_unreachable_queue(qseq, payload, _updated, reason)


def _requeue_queued_event(qseq: int, reason: str, backoff_seconds: int = 30) -> bool:
    """Issue #5434：派发超时/未确认 → 把已认领的 running 事件回滚为 queued。

    只回滚仍为 running 的事件（已被别处收敛则不动），写 ``_not_before`` 退避，
    由巡检 ``reconcile_queued_a2a`` 或下一次终态 drain 补派，避免「已认领无人派发」
    的空洞，也避免超时后立刻原地重试形成忙循环。

    幂等判据（Issue #5434 复审）：``asyncio.wait_for`` 超时只表示调用被取消，
    不能确认 ``bus.emit`` 未落库。若该 queued 事件 seq 已物化出 ``agent_tasks``
    （派发已开始/已完成），则**不 requeue**——否则回滚后 reconcile 会二次派发同一
    seq 的事件，造出重复任务。此时保持 running，由 listener/claimer 正常收敛。
    """
    if not qseq:
        return False
    try:
        _now = datetime.now(timezone.utc)
        _next_at = (_now + timedelta(seconds=max(1, int(backoff_seconds)))).isoformat()
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT payload, repo_key, agent_type FROM events "
                "WHERE seq=? AND status='running'", (int(qseq),))
            _row = c.fetchone()
            if not _row:
                return False
            _repo_key = _row[1] or ""
            c.execute(
                "SELECT 1 FROM agent_tasks WHERE repo_key=? AND event_seq=? LIMIT 1",
                (_repo_key, int(qseq)))
            if c.fetchone():
                log.warning(f"a2a queue drain: seq={qseq} dispatch already materialized "
                            f"(agent_tasks exists), keep running instead of requeue "
                            f"reason={str(reason)[:120]}")
                return False
            try:
                _payload = json.loads(_row[0] or "{}")
            except Exception:
                _payload = {}
            if not isinstance(_payload, dict):
                _payload = {}
            _payload["_not_before"] = _next_at
            _payload["_requeue_reason"] = str(reason)[:200]
            c.execute(
                "UPDATE events SET status='queued', payload=? WHERE seq=? AND status='running'",
                (json.dumps(_payload, ensure_ascii=False), int(qseq)))
            _ok = c.rowcount == 1
            _rt_db.commit()
        if _ok:
            log.warning(f"a2a queue drain: requeued seq={qseq} backoff={backoff_seconds}s "
                        f"reason={str(reason)[:120]}")
        return _ok
    except Exception as _re:
        log.warning(f"a2a queue drain: requeue seq={qseq} failed: {_re}")
        return False


def _claim_and_dispatch_queued(qseq: int, repo_key: str, agent_type: str, issue_id: str,
                               payload: dict, qinfo: dict, prior_seq: int) -> bool:
    """原子抢占一条排队事件（queued→running）并派发；返回是否成功派发。

    Issue #2508：本路径不重复做「事件终态」判定——排队事件自身必为 queued（非
    终态、尚无 agent_tasks），且 ``events(repo_key, idempotency_key)`` 唯一索引已在
    入队时阻止创建「终态事件的排队副本」；drain 又只在全部 blocking 前序不再活跃
    （`_active_prior_seqs` 为空）后才补派。因此按排队事件 seq 或幂等键双检恒不
    命中，终态重放拦截统一由 ``run_a2a_dispatch`` 在真正投递前完成。

    Issue #5434：本函数是**所有** queued claim 的唯一收口（drain / reconcile /
    dispatch_delayed_recheck 都经由此处），``_not_before`` 退避必须在这里统一校验；
    未到期则保持 queued，等巡检下一轮到期后补派，不得被任一派发入口绕过。
    """
    from src.domains.runtime.engine.a2a_dispatch_compensate import (
        is_dispatch_cancelled, record_dispatch_cancelled)
    if not _not_before_ready(payload):
        log.info(f"a2a queue claim: seq={qseq} not due yet (_not_before="
                 f"{(payload or {}).get('_not_before')}), keep queued")
        return False
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        with db_lock:
            c = _rt_db.cursor()
            # Issue #5119：补派前与直派共用同阶段守卫，避免在 issue_updated 在跑时
            # 由 drain 再起第二个 runtime；抢不到保持 queued，等下一轮巡检补派。
            _guard_ok, _holder_seq = _rt_claim_stage_guard(
                c, repo_key, issue_id, agent_type, allow_seq=qseq)
            _rt_db.commit()
            if not _guard_ok:
                log.info(
                    f"a2a queue drain: stage guard held by seq={_holder_seq} "
                    f"(issue={issue_id} agent={agent_type}); keep queue_seq={qseq} queued")
                return False
            c.execute(
                "UPDATE events SET status='running', started_at=? "
                "WHERE seq=? AND status='queued'", (now_iso, qseq))
            claimed = c.rowcount == 1
            if claimed:
                qinfo["dispatched_at"] = now_iso
                payload["_a2a_queue"] = qinfo
                c.execute("UPDATE events SET payload=? WHERE seq=?",
                          (json.dumps(payload, ensure_ascii=False), qseq))
                c.execute(
                    "UPDATE event_active_guard SET seq=? WHERE repo_key=? AND issue_id=? "
                    "AND agent_type=? AND seq=0",
                    (qseq, repo_key, issue_id or "#0", agent_type))
            else:
                # 未抢到事件（已被其它路径派发/终态）：释放本次可能新占的守卫占位。
                c.execute(
                    "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? "
                    "AND agent_type=? AND seq=0",
                    (repo_key, issue_id or "#0", agent_type))
            _rt_db.commit()
    except Exception as _ce:
        log.warning(f"a2a queue drain: claim failed queue_seq={qseq}: {_ce}")
        return False
    if not claimed:
        return False
    dispatch_info = qinfo.get("dispatch") or {}
    if not isinstance(dispatch_info, dict):
        dispatch_info = {}
    skill_id = dispatch_info.get("skill_id") or 0
    try:
        skill_id = int(skill_id)
    except Exception:
        skill_id = 0
    runtime_id = dispatch_info.get("runtime_id") or 0
    try:
        runtime_id = int(runtime_id)
    except Exception:
        runtime_id = 0
    _issue_number = str(payload.get("issue_number") or (issue_id or "")).lstrip("#")
    evt = dispatch_info.get("evt") or {}
    if not isinstance(evt, dict):
        evt = {}
    # Issue #2816 复审（Spec）：队列行 payload 里的载体提示（pr_number/carrier_pr）
    # 必须在 evt.payload 缺失时透传给派发入口，否则派发阶段会丢掉显式载体优先级、
    # 回退到 Issue 文本派生的旧载体。
    if isinstance(payload, dict):
        _evt_payload = evt.get("payload")
        _evt_payload = dict(_evt_payload) if isinstance(_evt_payload, dict) else {}
        _merged = False
        for _hint_key in ("pr_number", "carrier_pr"):
            if not _evt_payload.get(_hint_key) and payload.get(_hint_key):
                _evt_payload[_hint_key] = payload.get(_hint_key)
                _merged = True
        # Issue #6675：drain 侧 QA 复审去重需要轮次/指纹维度——队列行顶层字段
        # （显式 idempotency_key / dispatch_fingerprint）透传进派发 evt payload。
        for _hint_key in ("idempotency_key", "dispatch_fingerprint", "fingerprint"):
            if not _evt_payload.get(_hint_key) and payload.get(_hint_key):
                _evt_payload[_hint_key] = payload.get(_hint_key)
                _merged = True
        if _merged:
            evt = dict(evt, payload=_evt_payload)
    # Issue #7255：claim 完成、派发之前的 head 锚点二次校验。排队期间 head 前移时，
    # 已刷新锚点（继续按新 head 派发）或判为已被其它事件覆盖（终止本任务，不留旧 head
    # 重复审查）。superseded 是终止而非派发，返回 False 不计入 dispatched。
    _anchor_eval = _revalidate_queued_pr_review_anchor(repo_key, qseq, agent_type,
                                                       evt, qinfo)
    if _anchor_eval.get("status") == "superseded":
        _hit = _anchor_eval.get("hit") or {}
        _detail = (f"key={_anchor_eval.get('key')} from={_anchor_eval.get('from')} "
                   f"to={_anchor_eval.get('to')} existing_task_seq={_hit.get('seq')} "
                   f"status={_hit.get('status')}")
        try:
            from src.domains.runtime.event_store import append_skipped_event
            append_skipped_event(repo_key, "a2a_event",
                                 PR_REVIEW_ANCHOR_SUPERSEDED_REASON, detail=_detail,
                                 issue_id=f"#pr_{_anchor_eval.get('pr_number')}")
        except Exception as _se:
            log.warning(f"a2a queue drain: anchor superseded skip record failed: {_se}")
        try:
            from src.domains.runtime.event_store import update_event_status
            update_event_status(qseq, "superseded",
                                result=(f"{PR_REVIEW_ANCHOR_SUPERSEDED}: head 锚点已过期，"
                                        f"改由审同一 head 的事件覆盖"))
        except Exception as _ce:
            log.warning(f"a2a queue drain: anchor superseded cancel failed seq={qseq}: {_ce}")
        log.info(f"a2a queue drain: queue_seq={qseq} superseded by live-head review "
                 f"({_detail})")
        return False
    try:
        from src.api.a2a_dispatch import run_a2a_dispatch, A2ADispatchTimeout
        # Issue #6407：限流排队行补派必须重新过准入窗口，否则一轮 drain 会把所有
        # 到期行整批放行、绕过窗口上限，重演下游集中取消；未被准入者由
        # run_a2a_dispatch 原地回 queued 延后（见下）。引擎不可达等其它排队已由
        # 其自身退避节流，维持不占窗口。
        _admit_dispatch = _is_rate_limited_queue(payload, qinfo)
        result = run_a2a_dispatch(
            repo_key, qseq, agent_type or "", evt,
            skill_name=dispatch_info.get("skill_name") or (agent_type or ""),
            skill_id=skill_id,
            skill_path=dispatch_info.get("skill_path") or "",
            runtime_id=runtime_id,
            backend=dispatch_info.get("backend") or "",
            issue_number=_issue_number,
            repository=payload.get("repository") or "",
            ref_seq=int(payload.get("ref_seq") or 0),
            # Issue #4360：排队 drain 不加 hold 窗口（事件已被抢占为 running，
            # hold 会留下无人补派的占位）；接管窗口只走显式 /api/a2a 请求。
            allow_queue=False,
            # Issue #6586：排队行由本 drain 负责续投/退避/TTL，不在派发入口二次排队。
            from_queue_drain=True,
            admit=_admit_dispatch,
        )
        if isinstance(result, dict) and result.get("status") == "queued":
            # Issue #6407：准入窗口仍满 → run_a2a_dispatch 已把事件原地回 queued
            # 并写新延后时点，本行留到下轮巡检，不计入已派发。
            log.info(f"a2a queue drain: queue_seq={qseq} rate limited, re-queued")
            return False
        if isinstance(result, dict) and result.get("status") == "skipped":
            # Issue #2816 复审：派发入口终态短路命中的排队事件不是失败，也不是
            # 「已派发」——事件已由 run_a2a_dispatch 落 cancelled 并写 event_skipped。
            log.info(f"a2a queue drain: queue_seq={qseq} skipped "
                     f"({result.get('skipped') or 'guard skip'})")
            return True
        if not isinstance(result, dict) or result.get("status") == "failed" or not result.get("seq"):
            _reason = (result or {}).get("error") if isinstance(result, dict) else ""
            if isinstance(payload, dict) and payload.get("aggregate_recheck"):
                _requeue_or_degrade_aggregate_recheck(
                    qseq, repo_key, agent_type, issue_id, payload,
                    str(_reason or "dispatch returned no task"),
                    "a2a_queue_dispatch_failed")
                return False
            if _is_engine_unreachable_queue(payload, qinfo):
                # Issue #5418：目标引擎仍未恢复 → 回 queued 等下一轮巡检，TTL 内持续重试。
                _retry_engine_unreachable_queue(
                    qseq, payload, qinfo,
                    str(_reason or "dispatch returned no task"))
                return False
            # Issue #6407：下游取消不是执行失败 → 收敛 cancelled + retryable，
            # 与 listener 路径同口径，避免已排队事件补派遇取消时误落 failed。
            if is_dispatch_cancelled(_reason):
                record_dispatch_cancelled(
                    qseq, f"A2A 排队补派被下游取消（queue_seq={qseq}）："
                          f"{str(_reason or '')[:200]}",
                    target_agent=agent_type or "")
                return False
            _fail_event(qseq, f"A2A 排队派发失败（queue_seq={qseq}，前序 seq={prior_seq}）: "
                              f"{str(_reason or 'dispatch returned no task')[:200]}",
                        diag={"code": "a2a_queue_dispatch_failed",
                              "phase": "queue_drain", "ref_seq": prior_seq})
            return False
        if _is_engine_unreachable_queue(payload, qinfo):
            # Issue #5418：成功补派 → 记录 queued → delivered 状态流转（事件随后由任务终态收口）。
            from src.domains.runtime.event_store import mark_a2a_queue_delivered
            mark_a2a_queue_delivered(qseq)
        log.info(f"a2a queue drain: dispatched queue_seq={qseq} "
                 f"agent={agent_type} prior_seq={prior_seq}")
        return True
    except A2ADispatchTimeout as _dto:
        # Issue #5434：派发超时 = 未确认派发（可能卡在 db_lock 上）→ 回滚 queued 退避补派，
        # 不判死；已认领的 running 行不能留成无人派发空洞。
        _requeue_queued_event(qseq, f"A2A 排队派发超时: {str(_dto)[:150]}")
        return False
    except Exception as _de:
        log.warning(f"a2a queue drain: dispatch exception queue_seq={qseq}: {_de}")
        if isinstance(payload, dict) and payload.get("aggregate_recheck"):
            _requeue_or_degrade_aggregate_recheck(
                qseq, repo_key, agent_type, issue_id, payload,
                str(_de)[:150], "a2a_queue_dispatch_exception")
            return False
        if _is_engine_unreachable_queue(payload, qinfo):
            _retry_engine_unreachable_queue(qseq, payload, qinfo, str(_de)[:200])
            return False
        if is_dispatch_cancelled(str(_de)):
            record_dispatch_cancelled(
                qseq, f"A2A 排队补派异常（下游取消，queue_seq={qseq}）：{str(_de)[:200]}",
                target_agent=agent_type or "")
            return False
        try:
            _fail_event(qseq, f"A2A 排队派发异常（queue_seq={qseq}，前序 seq={prior_seq}）: "
                              f"{str(_de)[:150]}",
                        diag={"code": "a2a_queue_dispatch_exception",
                              "phase": "queue_drain", "ref_seq": prior_seq})
        except Exception:
            pass
        return False


def _parse_queued_row(row):
    """把 events 行解析为 (qseq, repo_key, agent_type, issue_id, payload, qinfo, linked_seqs)。

    Issue #1973（复审 a/b）：``blocking_seqs`` 记录入队时全部阻塞前序（多个下游活跃
    事件 + 目标 agent 自身活跃事件），补派必须等全部终态；历史行仅 ``existing_seq``
    时退化为单元素列表，保持兼容。
    """
    qseq, repo_key, agent_type, issue_id, payload_raw = row
    if not qseq or not repo_key:
        return None
    try:
        payload = json.loads(payload_raw or "{}")
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    qinfo = payload.get("_a2a_queue") or {}
    if not isinstance(qinfo, dict):
        qinfo = {}
    _linked_seqs = []
    _raw_seqs = qinfo.get("blocking_seqs")
    if isinstance(_raw_seqs, (list, tuple)):
        for _s in _raw_seqs:
            try:
                _v = int(_s or 0)
            except Exception:
                _v = 0
            if _v > 0 and _v not in _linked_seqs:
                _linked_seqs.append(_v)
    if not _linked_seqs:
        try:
            _linked_seq = int(qinfo.get("existing_seq") or 0)
        except Exception:
            _linked_seq = 0
        if _linked_seq > 0:
            _linked_seqs = [_linked_seq]
    _linked_seqs.sort()
    return qseq, repo_key, agent_type, issue_id or "", payload, qinfo, _linked_seqs


def _active_prior_seqs(seqs) -> set:
    """返回给定 seq 中仍处于活跃状态（running/dispatched/queued）的集合。"""
    _seqs = sorted({int(s) for s in (seqs or []) if s})
    if not _seqs:
        return set()
    _ph = ",".join("?" * len(_seqs))
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(f"SELECT seq, status FROM events WHERE seq IN ({_ph})",
                      tuple(_seqs))
            rows = c.fetchall() or []
    except Exception as _e:
        log.warning(f"a2a queue drain: prior status query failed seqs={_seqs}: {_e}")
        # 查询失败按「仍活跃」保守处理，避免误补派
        return set(_seqs)
    _active = set()
    for _s, _st in rows:
        if str(_st or "").strip() in _A2A_PRIOR_ACTIVE:
            _active.add(int(_s))
    return _active


def dispatch_delayed_recheck(seq: int) -> bool:
    """Issue #2118 复审：按 seq 抢占并派发一条延迟重排的 queued 事件。

    供聚合重排的内存定时器「低延迟快派」使用；真源是持久化事件，巡检 reconcile
    会兜底补派。未处于 queued（已被派发/失败）则直接跳过，保证只派发一次。
    """
    if not seq:
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, repo_key, agent_type, issue_id, payload FROM events "
                "WHERE seq=? AND event_type='a2a_event' AND status='queued' LIMIT 1",
                (int(seq),))
            row = c.fetchone()
        if not row:
            return False
        parsed = _parse_queued_row(row)
        if not parsed:
            return False
        qseq, repo_key, agent_type, issue_id, payload, qinfo, _linked = parsed
        return _claim_and_dispatch_queued(qseq, repo_key, agent_type, issue_id,
                                          payload, qinfo, 0)
    except Exception as _e:
        log.warning(f"a2a delayed recheck dispatch failed seq={seq}: {_e}")
        return False


def drain_queued_a2a(prior_seq: int) -> list:
    """Issue #1667：前序 A2A 事件终态后，派发等待在其后的排队 A2A 事件。

    queue=true 的请求在命中活跃事件时先落一条 status='queued' 的 a2a_event
    （payload._a2a_queue.blocking_seqs 关联全部阻塞前序，existing_seq 为兼容字段），
    本函数在前序事件进入终态时取出这些排队事件，且仅当全部阻塞前序不再活跃时
    原子置 running 并复用 run_a2a_dispatch 派发。

    - 原子 UPDATE（status='queued' → 'running'）保证并发终态回调下「仅派发一次」；
    - 派发失败 → _fail_event 置 failed（不无限重试，避免排障黑洞）；
    - 查询按前序事件的 (repo, issue) 收窄（不再全仓扫描，审查修复④）；
      Issue #1948 / #1973：不再按 agent 收窄——下游 qa 打回上游 coding 的排队事件
      agent 与前序不同，须按 issue 维度取出后由 `_a2a_queue.blocking_seqs`
      精确匹配前序 seq；
    - `_A2A_DRAIN_LOCK` 是**短锁**，仅覆盖取数阶段；投递在锁外执行，故第二条 drain
      不会因前一条的慢投递被跳过。释放锁后并发 drain/reconcile 可能同时派发不同
      seq；同 seq 只派发一次由抢占 UPDATE（`rowcount==1`）保证，**不同 seq 之间不
      保证按 seq 顺序投递**（下游若需同 issue 严格串行需另加按 issue 的串行化）；
    - 无排队记录或查询失败 → 返回空列表，不影响终态写入主流程；
    - 同线程重入（派发失败 _fail_event 触发二次终态钩子再次 drain）由线程级标记
      `_drain_reentry` 短路 `_in_a2a_drain`，不靠持锁挡递归（短锁已不覆盖派发段）。
    """
    if not prior_seq:
        return []
    if _in_a2a_drain():
        log.info(f"a2a queue drain: re-entrant call skipped prior_seq={prior_seq}")
        return []
    if not _A2A_DRAIN_LOCK.acquire(blocking=False):
        log.info(f"a2a queue drain: another drain in progress, skip prior_seq={prior_seq}")
        return []
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT repo_key, issue_id, agent_type FROM events WHERE seq=? LIMIT 1",
                      (prior_seq,))
            _prior = c.fetchone()
        if not _prior:
            return []
        _prior_repo, _prior_issue = _prior[0] or "", _prior[1] or ""
        if not _prior_repo:
            return []
        _clauses = ["repo_key=?", "event_type='a2a_event'", "status='queued'"]
        _params = [_prior_repo]
        if _prior_issue:
            _clauses.append("issue_id=?")
            _params.append(_prior_issue)
        # Issue #1948 / #1973：不再按 agent 收窄——下游 qa 打回上游 coding 的排队事件
        # agent 与前序不同，加 agent 过滤会让补派永远扫不到（arch 移植残留，已删）。
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT seq, repo_key, agent_type, issue_id, payload FROM events WHERE "
                + " AND ".join(_clauses) + " ORDER BY seq ASC", tuple(_params))
            rows = c.fetchall() or []
    except Exception as _e:
        # 契约：查询失败 → 返回空列表，不把 DB 异常冒泡进终态写入主流程。
        log.warning(f"a2a queue drain: query failed prior_seq={prior_seq}: {_e}")
        return []
    finally:
        # 取数后立即放锁：`_claim_and_dispatch_queued` 内的远端投递是慢操作，
        # 不得持有 drain 锁（否则一条慢投递让后续 drain/reconcile 全部跳过或排队）。
        _A2A_DRAIN_LOCK.release()
    dispatched = []
    # 派发阶段标记线程级重入：本线程内 _fail_event 触发的二次终态钩子再次 drain 时
    # `_in_a2a_drain` 直接返回 []，避免逐层递归重查。
    _prev_reentry = getattr(_drain_reentry, "active", False)
    _drain_reentry.active = True
    try:
        for row in rows:
            parsed = _parse_queued_row(row)
            if not parsed:
                continue
            qseq, repo_key, agent_type, issue_id, payload, qinfo, _linked_seqs = parsed
            if int(prior_seq) not in _linked_seqs:
                continue
            # 同 Issue 可能有多个阻塞前序：仅当其余前序也全部终态时才补派，
            # 否则会在更早/其它下游仍 running 时提前派发（#1973 复审 a/b）。
            _others = [s for s in _linked_seqs if s != int(prior_seq)]
            if _active_prior_seqs(_others):
                continue
            # 放锁后到抢占前，同一 seq 可能被另一入口抢占：由原子的
            # `... WHERE seq=? AND status='queued'` 抢占 UPDATE（rowcount==1）兜底，
            # rowcount=0 即跳过，保证同 seq 只派发一次。
            if _claim_and_dispatch_queued(qseq, repo_key, agent_type, issue_id,
                                          payload, qinfo, prior_seq):
                dispatched.append(qseq)
        return dispatched
    except Exception as _e:
        log.warning(f"a2a queue drain: query/dispatch failed prior_seq={prior_seq}: {_e}")
        return dispatched
    finally:
        _drain_reentry.active = _prev_reentry


def reconcile_queued_a2a(repo_key: str = "") -> list:
    """Issue #1667：排队滞留兜底对账扫描（Spec 风险表要求）。

    覆盖两类 drain 钩子触达不到的场景（审查修复①）：
    - 前序事件经直接 SQL 写终态的旁路（runtime/service 任务级联、issues admin 确认）；
    - 「活跃判定 → 排队落库」之间的竞态窗口：前序在间隙内完成，排队行落库时
      已无「终态回调」可触发。

    谓词：queued 事件的 `_a2a_queue.blocking_seqs`（兼容 existing_seq）指向的
    全部事件**都不再活跃**（不在 running/dispatched/queued，或已不存在）
    → 立即按 drain 同样的原子抢占派发。查询失败 → 返回空列表（同 drain 契约，
    不影响终态写入主流程）。同线程重入由 `_in_a2a_drain` 短路（与 drain 一致）。
    """
    if _in_a2a_drain():
        log.info(f"a2a queue reconcile: re-entrant call skipped repo={repo_key or '*'}")
        return []
    if not _A2A_DRAIN_LOCK.acquire(blocking=False):
        log.info("a2a queue reconcile: another drain/reconcile in progress, skip")
        return []
    try:
        with db_lock:
            c = _rt_db.cursor()
            if repo_key:
                c.execute(
                    "SELECT seq, repo_key, agent_type, issue_id, payload FROM events "
                    "WHERE repo_key=? AND event_type='a2a_event' AND status='queued' "
                    "ORDER BY seq ASC", (repo_key,))
            else:
                c.execute(
                    "SELECT seq, repo_key, agent_type, issue_id, payload FROM events "
                    "WHERE event_type='a2a_event' AND status='queued' ORDER BY seq ASC")
            rows = c.fetchall() or []
    except Exception as _e:
        log.warning(f"a2a queue reconcile: query failed repo={repo_key or '*'}: {_e}")
        return []
    finally:
        # 取数后立即放锁：候选判定与 `_claim_and_dispatch_queued` 的远端投递都是慢操作，
        # 放锁后并发 reconcile/drain 由抢占 UPDATE（rowcount==1）保证同 seq 只派发一次。
        _A2A_DRAIN_LOCK.release()
    _prev_reentry = getattr(_drain_reentry, "active", False)
    try:
        parsed_rows = [p for p in (_parse_queued_row(r) for r in rows) if p]
        if not parsed_rows:
            return []
        _drain_reentry.active = True
        _prior_seqs = sorted({s for p in parsed_rows for s in p[6]})
        _prior_active = _active_prior_seqs(_prior_seqs)
        dispatched = []
        for qseq, _repo, agent_type, issue_id, payload, qinfo, _linked_seqs in parsed_rows:
            if not _linked_seqs:
                # Issue #5418：引擎不可达入队的行没有阻塞前序，TTL 内按退避时点持续续投。
                # 无阻塞前序的续投队列：限流（#6407，按窗口逐批放行）与引擎不可达
                # （#5418，按退避重投）均为「TTL 内到点续投」，共用一个分支。
                if _is_rate_limited_queue(payload, qinfo) or \
                        _is_engine_unreachable_queue(payload, qinfo):
                    from src.domains.runtime.event_store import (
                        a2a_queue_is_expired, a2a_queue_retry_due)
                    if a2a_queue_is_expired(qinfo):
                        _expire_engine_unreachable_queue(qseq, payload, qinfo)
                        continue
                    if not a2a_queue_retry_due(qinfo):
                        continue
                    if _claim_and_dispatch_queued(qseq, _repo, agent_type, issue_id,
                                                  payload, qinfo, 0):
                        dispatched.append(qseq)
                    continue
                # 无关联前序（历史/异常行）：无法判定，交由人工排障，不盲目派发。
                # Issue #2118 复审例外：组织聚合「延迟重排」事件到点后由巡检补派——
                # 持久化事件是重试真源，不依赖进程内定时器。
                if _delayed_recheck_due(payload):
                    if _delayed_recheck_should_skip(_repo, issue_id, agent_type, payload):
                        continue
                    if _claim_and_dispatch_queued(qseq, _repo, agent_type, issue_id,
                                                  payload, qinfo, 0):
                        dispatched.append(qseq)
                continue
            if any(s in _prior_active for s in _linked_seqs):
                continue
            _prior = _linked_seqs[0]
            if _claim_and_dispatch_queued(qseq, _repo, agent_type, issue_id,
                                          payload, qinfo, _prior):
                dispatched.append(qseq)
        if dispatched:
            log.info(f"a2a queue reconcile: dispatched {len(dispatched)} stranded queued "
                     f"event(s) repo={repo_key or '*'}")
        return dispatched
    except Exception as _e:
        log.warning(f"a2a queue reconcile failed repo={repo_key or '*'}: {_e}")
        return []
    finally:
        _drain_reentry.active = _prev_reentry


# _pool_only_local_direct（方案B/方案A self-run 兜底）已随 self-run 块一并移除
# （local-claimer 设计第二个 PR）。本机 direct 引擎的发现逻辑由
# src/domains/runtime/engine/local_claimer.py 的 _local_direct_engine_ids 承接。


def _scene_pool_gate(scene_id: str, agent_type: str, repo_key: str = "",
                     user_id: int = 0, issue_creator: str = "") -> tuple:
    """Issue #1208：入队三分叉单点收口（selector / uid 池 / legacy id）。

    分叉判据（§2.1）：engine_selector 非空 → selector 路径（fail-closed 即时校验，
    零命中不入队 + 文案分流）；否则回落 get_scene_pool_engine_ids（uids 优先回落
    ids 的既有池路径，行为零变化）。

    返回 (mode, payload, fail_reason)：
    - ("selector", {"pool_selector": <json>, "pool_engine_ids": ""}, None)：入队，
      任务行落 pool_selector、两池列置空；
    - ("pool", {"pool_engine_ids": <既有三方语义>, "pool_engine_source": <来源或"">}, None)：
      uid/id 池路径原语义；
    - (None, None, <reason>)：selector 零命中 fail-closed，调用方不入队 + event failed。

    Issue #3790：pool 路径把 get_scene_pool_engine_ids 的上抛来源（scene_missing）一并
    返回，调用方必须显式传给 _enqueue_pipeline_task —— 否则「带 scene 上下文 → 推导为
    scene」会覆盖缺失来源，运营仍无法区分「场景未注册」与「引擎离线」。
    """
    import json as _sj
    from src.domains.runtime.engine.engine_select import (get_scene_engine_selector,
                                           selector_enqueue_failure_reason,
                                           get_scene_pool_engine_ids)
    try:
        sel = get_scene_engine_selector(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
    except Exception as _se:
        log.warning(f"_scene_pool_gate: selector lookup failed: {_se}")
        sel = None
    if sel and (sel.get("tags") or []):
        reason = selector_enqueue_failure_reason(sel, agent_type, repo_key=repo_key, user_id=user_id)
        if reason:
            return None, None, reason
        return ("selector",
                {"pool_selector": _sj.dumps(sel, ensure_ascii=False), "pool_engine_ids": "",
                 "pool_engine_source": "", "pool_explicit": 0},
                None)
    _src: dict = {}
    # Issue #3790 审查 R1：`issue_creator` 与既有直调口径一致（user_id=0 时按创建人
    # 反查场景 user scope），使门禁取代各入口的重复池解析后语义逐字不变。
    pool = get_scene_pool_engine_ids(scene_id, agent_type, repo_key=repo_key, user_id=user_id,
                                     issue_creator=issue_creator or "", source_out=_src)
    # Issue #5978：门禁是场景池语义的唯一解析口——非空池只可能来自场景 node 显式绑定，
    # 在此打上显式集合标记，调用方随 pool_engine_ids 一并透传入队（不能靠「非空即显式」
    # 在认领侧猜：标签广播同样可能非空）。
    return "pool", {"pool_engine_ids": pool,
                    "pool_engine_source": _src.get("pool_engine_source", ""),
                    "pool_explicit": 1 if (isinstance(pool, str) and pool.strip()) else 0}, None


def _mark_scene_recommend_event(seq) -> bool:
    """回填「本事件是智能推荐派发」的标记到事件 payload。

    智能推荐任务（issue_opened 无显式场景 → vod 判定 scene_id）的交接不由 agent
    完成：任务收尾后平台在 `_redispatch_vod_after_recommend` 里补建 a2a_event。
    handoff guard 若按普通节点要求 agent 交棒，判定时事件通常还没落库（实测差
    0.9~2 秒），每一单都会误报未交接。标记落库后 guard 直接按「平台代交棒」跳过；
    推荐完成但始终没有重派的异常仍由巡检确认窗（10 分钟）兜底。

    回填失败只留痕，不影响派发（与 `_land_scene_missing_payload` 同口径）。
    """
    try:
        _seq = int(seq or 0)
    except (TypeError, ValueError):
        return False
    if _seq <= 0:
        return False
    try:
        from src.domains.runtime.event_store import merge_event_payload

        ok = merge_event_payload(_seq, {"scene_recommend": True})
        if not ok:
            log.warning(f"Pipeline: land scene_recommend payload skipped seq={_seq}")
        return bool(ok)
    except Exception as _e:  # noqa: BLE001 - 只影响 guard 跳过判定，最坏退回旧行为
        log.warning(f"Pipeline: land scene_recommend payload failed seq={_seq}: {_e}")
        return False


def _land_scene_missing_payload(seq, repo_key: str, scene_id: str, agent_type: str) -> bool:
    """Issue #3790：把 scene_missing 结构化来源回填到派发事件 payload。

    事件在门禁之前已 INSERT，来源解析后只能回填；事件中心按 payload 字段筛选
    （pool_engine_source / scene_id / repo_key / agent_type）即可区分「场景未注册」
    与「引擎真离线」。回填失败只留痕，不影响派发。
    """
    from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING
    try:
        from src.domains.runtime.event_store import merge_event_payload
        ok = merge_event_payload(seq, {
            "pool_engine_source": POOL_SOURCE_SCENE_MISSING,
            "scene_id": scene_id or "",
            "repo_key": repo_key or "",
            "agent_type": agent_type or "",
        })
        if not ok:
            log.warning(f"Pipeline: land scene_missing payload skipped seq={seq}")
        return bool(ok)
    except Exception as _e:
        log.warning(f"Pipeline: land scene_missing payload failed seq={seq}: {_e}")
        return False


def _scene_missing_failure_reason(scene_id: str, agent_type: str, repo_key: str) -> str:
    """Issue #3790：场景未登记时的派发失败文案（带原因码，可区分「未注册 / 离线」）。"""
    from src.domains.runtime.engine.engine_select import (POOL_SOURCE_SCENE_MISSING,
                                                          scene_dispatch_failure_reason)
    _reason = ""
    try:
        _reason = scene_dispatch_failure_reason(scene_id, agent_type, repo_key=repo_key) or ""
    except Exception as _e:
        log.warning(f"Pipeline: scene_missing failure reason resolve failed: {_e}")
    if not _reason:
        _reason = (f"场景 {scene_id} 未在仓库 {repo_key} 的 scene pool 登记，"
                   f"派发已跳过全局模板回退（Issue #541）")
    return f"{_reason}（原因码：{POOL_SOURCE_SCENE_MISSING}）"


def _resolve_pool_engine_source(pool_engine_ids, pool_engine_source: str, evt: dict) -> str:
    """pool_engine_source 单点推导（local-claimer 设计 + Issue #3790）。

    - 显式来源（scene / auto / directed / scene_missing）原样保留：上游门禁上抛的
      scene_missing 绝不能被「带 scene 上下文 → 推导为 scene」覆盖；
    - 未显式传且带 pool_engine_ids 时按 evt 场景上下文推导：有 scene → scene，否则 auto；
    - 无 pool_engine_ids 且无来源 → ""（历史未标记语义）。
    """
    from src.domains.runtime.engine.engine_select import POOL_SOURCE_AUTO, POOL_SOURCE_SCENE
    if pool_engine_source:
        return pool_engine_source
    if not pool_engine_ids:
        return ""
    _scene_ctx = (evt or {}).get("scene_id") or (evt or {}).get("_scene_id") or ""
    return POOL_SOURCE_SCENE if _scene_ctx else POOL_SOURCE_AUTO


def _coding_target_repo_gate(repo_key, issue_id, scene_id=""):
    """Issue #6101：coding 派发前目标实现仓门禁兜底（单一判官）。

    覆盖 events redispatch / 订阅 / 排队 drain 等非 /api/a2a 入口，防止绕过
    webhook 门禁。未声明目标实现仓（回退宿主仓）返回 ``None``（旧场景零改动）；
    声明则返回 ``evaluate_coding_target_dispatch`` 结果 dict（含 action/reason）。
    读取/探测异常上抛，由调用方降级标记后继续派发（fail-open 可观测）。
    """
    from src.domains.runtime.engine.target_repo_dispatch import (
        evaluate_coding_target_dispatch, fetch_latest_spec_text,
        resolve_dispatch_context,
    )
    ctx = resolve_dispatch_context(repo_key, issue_id, scene_id or "")
    target = (ctx or {}).get("target") or {}
    repo = str(target.get("repo_key") or "")
    if not repo or repo == str(repo_key or "").strip():
        return None
    spec = fetch_latest_spec_text(repo_key, issue_id)
    return evaluate_coding_target_dispatch(
        repo_key, issue_id, (ctx or {}).get("scene_id") or "", spec, None, ctx)

def _ensure_qa_review_diff_files(evt, repo_key) -> bool:
    """Issue #6104 复审：qa 入队前补取 PR 变更文件清单（A2A / 重派路径无预取）。

    ``note_hook_pr`` 事件构建期已预取 ``_pr_diff_files``；A2A / redispatch 从 DB
    载入的 payload 不含文件清单 → 产物兜底信号缺失、分流恒判 unknown。此处按
    PR 号 best-effort 拉取一次并回填 evt，失败 fail-open（不阻断派发）。
    """
    if not isinstance(evt, dict):
        return False
    if any(p for p in (evt.get("_pr_diff_files") or [])):
        return True
    pr_num = _pr_num_for_evt(evt)
    if not pr_num:
        return False
    try:
        from src.domains.runtime.vcs.event_types import normalize_files
        from src.domains.runtime.vcs.files_enrich import fetch_files_via_api
        token = _get_repo_api_token(repo_key)
        if not token:
            return False
        payload = _as_payload_dict(evt.get("payload") or {})
        raw = fetch_files_via_api(evt.get("source") or "", payload, repo_key, token,
                                  pr_number=pr_num)
        files = normalize_files(raw)
        paths: list = []
        for bucket in ("added", "modified", "deleted"):
            for item in files.get(bucket) or []:
                _p = item.get("path") if isinstance(item, dict) else item
                if _p and _p not in paths:
                    paths.append(_p)
        if paths:
            evt["_pr_diff_files"] = paths
            log.info(f"Pipeline: qa review diff files backfilled PR #{pr_num} "
                     f"({len(paths)} files, repo={repo_key})")
            return True
    except Exception as e:  # noqa: BLE001 - 补取失败不阻断派发
        log.warning(f"Pipeline: qa review diff files backfill failed "
                    f"(repo={repo_key}): {e}")
    return False


def _apply_qa_review_skill_routing(repo_key, seq, agent_type, skill_name,
                                   skill_id, skill_path, evt):
    """Issue #6104：QA 复审技能按被审对象类型分流（唯一入队口统一生效）。

    非技能产物（``platform_skill=false`` 或 diff 无 skill 产物）且当前绑定为
    skill 检查器（``grape-skill-validator`` 等）时改绑通用 PR-review 技能；
    技能类目标与信号缺失保持原绑定（技能校验语义不变）。分流命中时把
    ``skill_id`` 归零，避免场景节点权威 skill_id 又把检查器绑回来。

    返回 ``(skill_name, skill_id, skill_path)``；失败 fail-open 返回原值。
    """
    if str(agent_type or "").strip().lower() != "qa":
        return skill_name, skill_id, skill_path
    try:
        from src.domains.runtime.engine.qa_review_skill_routing import (
            TARGET_UNKNOWN, extract_review_signals, route_qa_review_skill,
        )
        signals = extract_review_signals(evt)
        # A2A / 重派等路径事件 payload 不含 diff 清单：补取一次再判，避免恒 unknown。
        if signals.get("platform_skill") is None and not signals.get("changed_files"):
            if _ensure_qa_review_diff_files(evt, repo_key):
                signals = extract_review_signals(evt)
        decision = route_qa_review_skill(
            skill_name,
            platform_skill=signals.get("platform_skill"),
            changed_files=signals.get("changed_files"),
        )
        _route_record = {
            "target": decision.get("target") or "",
            "reason": decision.get("reason") or "",
            "configured_skill": decision.get("configured_skill") or "",
            "bound_skill": decision.get("skill_name") or "",
            "routed": bool(decision.get("routed")),
        }
        if isinstance(evt, dict):
            _payload = evt.get("payload")
            if isinstance(_payload, dict):
                _payload["qa_skill_route"] = _route_record
        # 审计落库只在有实质判定（显式 target / 已改绑）时写，避免 unknown 热路径
        # 每轮多一次 DB 写（Issue #6104 复审：审计留痕写放大）。
        if seq and (decision.get("routed")
                    or (decision.get("target") or "") != TARGET_UNKNOWN):
            try:
                from src.domains.runtime.event_store import merge_event_payload
                merge_event_payload(seq, {"qa_skill_route": _route_record})
            except Exception as _mp_e:  # noqa: BLE001 - 审计留痕失败不阻断派发
                log.warning(f"Pipeline: qa skill route audit skipped seq={seq}: {_mp_e}")
        if decision.get("routed"):
            log.info(f"Pipeline: qa review skill routed to generic target="
                     f"{decision.get('target')} reason={decision.get('reason')} "
                     f"from={decision.get('configured_skill')} "
                     f"to={decision.get('skill_name')} seq={seq} repo={repo_key}")
            return decision["skill_name"], 0, decision["skill_name"]
    except Exception as e:  # noqa: BLE001 - 分流故障不得阻断派发
        log.warning(f"Pipeline: qa review skill routing failed seq={seq} "
                    f"repo={repo_key}: {e}")
    return skill_name, skill_id, skill_path

def _prompt_build_failure_fields(repo_key, seq, issue_id, agent_type, evt, e):
    """入队 prompt 构建失败的定位字段（Issue #6204）。

    此前日志只有裸异常文本（KeyError 形如 `'payload'`），现场无法归因到具体
    仓库 / 任务 / 事件。本函数把定位维度收敛为单一出处，供
    `_enqueue_pipeline_task` 的失败分支打点与回归测试断言；``missing_key``
    对 KeyError 取 ``e.args[0]``（缺失键名），非 KeyError 记为 ``-``。
    """
    miss_key = str(e.args[0]) if isinstance(e, KeyError) and e.args else ""
    return {
        "repo_key": repo_key,
        "issue_id": issue_id,
        "seq": seq,
        "event_type": evt.get("type") or evt.get("event_type") or "-",
        "agent_type": agent_type or "-",
        "error": type(e).__name__,
        "missing_key": miss_key or "-",
    }


def _is_pr_sub_card_node(issue_id, evt) -> bool:
    """本次派发是否落在 PR 订阅卡片节点（伪卡片或带订阅场景上下文的卡片）。"""
    _iid = str(issue_id or (evt or {}).get("issue_id") or "").strip()
    if _iid.startswith("#pr_"):
        return True
    return bool(str((evt or {}).get("_pr_sub_scene_id") or "").strip())


# 连败现算取哪些终态行：节点执行的全部终态（failed/timeout 计入连败，其余表示复位）。
_CARD_NODE_TERMINAL_STATUSES = ("failed", "timeout", "completed", "cancelled", "superseded")


def _card_node_failure_rows(repo_key, card_id, agent_type, before_seq, window=None):
    """取同卡片同节点在当前事件之前（``seq <``）的节点终态行，供连败现算。

    扫描窗口内只允许真实节点行（:func:`card_node_retry.node_rows_filter`）：拦截行与
    回执行不占窗口，否则持续拦截会把真实失败行挤出去、连败归零后熔断失效。
    """
    if not repo_key or not card_id or not agent_type:
        return []
    from src.domains.runtime.pipeline import card_node_retry as _cnr
    _window = int(window or _cnr.scan_window(_cnr.retry_limit()))
    _node_filter, _node_params = _cnr.node_rows_filter()
    try:
        _ph = ",".join("?" for _ in _CARD_NODE_TERMINAL_STATUSES)
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT seq, status, failure_info, completed_at, event_type FROM events "
                "WHERE repo_key=? AND issue_id=? AND agent_type=? AND seq<? "
                f"AND status IN ({_ph}) AND {_node_filter} "
                "ORDER BY seq DESC LIMIT ?",
                (repo_key, card_id, agent_type, int(before_seq or 0))
                + tuple(_CARD_NODE_TERMINAL_STATUSES)
                + _node_params
                + (_window,))
            return [{"seq": r[0], "status": r[1] or "", "failure_info": r[2] or "",
                     "completed_at": r[3] or "", "event_type": r[4] or ""}
                    for r in c.fetchall()]
    except Exception as e:  # noqa: BLE001 - 读账失败按无历史处理（不拦派发）
        log.warning(f"Pipeline: card node retry account read failed seq={before_seq} "
                    f"card={card_id} node={agent_type}: {e}")
        return []


def _declare_circuit_awaiting_input(repo_key, card_id, text) -> None:
    """熔断的真实卡片落 ``awaiting_input``（伪卡片没有 issue 行，状态由事件流承载）。

    上一次节点失败已把需求置 failed，而 ``awaiting_input`` 只接受 active/processing；
    因此先把 failed 恢复为 processing，再交给 ``awaiting_input``。
    """
    _cid = str(card_id or "")
    if not _cid or _cid.startswith("#pr_"):
        return
    try:
        _num = int(_cid.lstrip("#") or 0)
    except ValueError:
        _num = 0
    if _num <= 0:
        return
    try:
        from src.domains.runtime.issues_center import (
            declare_issue_awaiting_input, resume_issue_from_failed)
        resume_issue_from_failed(repo_key, _num)
        _res = declare_issue_awaiting_input(repo_key, _num, questions=text)
        if not _res.get("changed") and _res.get("reason") not in ("", "already_awaiting_input"):
            log.warning(f"Pipeline: card node circuit awaiting_input skipped card={card_id} "
                        f"reason={_res.get('reason')}")
    except Exception as e:  # noqa: BLE001 - 状态迁移失败不影响熔断结论
        log.warning(f"Pipeline: card node circuit awaiting_input failed card={card_id}: {e}")


def _land_card_node_retry_rejection(repo_key, seq, card_id, agent_type, decision):
    """被有界重试拦下的那次派发：等待人工恢复 + 事件收口 + 可见回执。

    拦下的事件本身带 ``CARD_RETRY_*`` 失败类别，计数侧按 error_code 排除它——否则
    「没派发」会被当成又一次失败，把连败链越推越长。

    人工恢复入口必须先于事件收口：收口会把需求置 failed，之后再落 ``awaiting_input``
    就不可迁移（failed 不在 active/processing 之内）。
    """
    from src.domains.runtime.pipeline import card_node_retry as _cnr
    _circuit = bool(decision.get("circuit"))
    _code = (_cnr.GATE_ERROR_CODE_CIRCUIT if _circuit
             else _cnr.GATE_ERROR_CODE_BACKOFF)
    _text = _cnr.rejection_text(card_id, agent_type, decision)
    _info = {
        "error_code": _code,
        "phase": "dispatch_gate",
        # failure_info 的字段集由 agents.failure_info 收口重建，自定义键会被丢弃；
        # 因此机器可读的计数/退避明细随 whitelisted 的 recovery（恢复指引）落库，
        # 与 result 里的人类可读文案一起供事件中心与值班定位。
        "recovery": (f"consecutive_failures={int(decision.get('consecutive') or 0)} "
                     f"limit={int(decision.get('limit') or 0)} "
                     f"retry_after_seconds={int(decision.get('retry_after_seconds') or 0)} "
                     f"backoff_until={str(decision.get('backoff_until') or '') or '-'} "
                     f"last_error_code={str(decision.get('last_error_code') or '') or '-'}"),
    }
    if _circuit:
        _declare_circuit_awaiting_input(repo_key, card_id, _text)
    try:
        from src.domains.runtime.event_store import update_event_status
        update_event_status(seq, "failed", result=_text, failure_info=_info,
                            repo_key=repo_key, issue_id=card_id)
    except Exception as e:  # noqa: BLE001 - 收口失败仍要拦住派发
        log.warning(f"Pipeline: card node retry gate close event failed seq={seq}: {e}")
    try:
        from src.domains.runtime.pipeline_failure_notify import record_terminal_receipt
        record_terminal_receipt(repo_key, card_id, agent_type, seq, kind="failed", reason=_text)
    except Exception as e:  # noqa: BLE001 - 回执失败不影响拦截结论
        log.warning(f"Pipeline: card node retry gate receipt failed seq={seq}: {e}")
    log.error(
        f"Pipeline: card node retry gate blocked seq={seq} card={card_id} "
        f"node={agent_type} reason={decision.get('reason')} "
        f"consecutive_failures={decision.get('consecutive')} "
        f"limit={decision.get('limit')} "
        f"retry_after_seconds={decision.get('retry_after_seconds')} "
        f"last_error_code={decision.get('last_error_code') or '-'}")


def _card_node_retry_decision(repo_key, seq, agent_type, issue_id, evt):
    """派发前的有界重试判定：``None`` = 放行，否则是这次拦截的结论。

    只作用于 PR 订阅卡片节点：其它域的失败记账（autopilot 执行重试）有自己的状态机，
    不在此叠加。判定异常按放行处理——门禁自身故障不得阻断正常派发。
    """
    try:
        from src.domains.runtime.pipeline import card_node_retry as _cnr
        card_id = str(issue_id or (evt or {}).get("issue_id") or "").strip()
        if not card_id or not _is_pr_sub_card_node(card_id, evt):
            return None
        _limit = _cnr.retry_limit()
        if _limit <= 0:
            return None
        account = _cnr.account_from_rows(_card_node_failure_rows(
            repo_key, card_id, agent_type, seq, window=_cnr.scan_window(_limit)))
        decision = _cnr.evaluate(account, limit=_limit)
        if decision.get("allow"):
            if int(account.get("consecutive") or 0) > 0:
                log.info(f"Pipeline: card node retry gate allow seq={seq} card={card_id} "
                         f"node={agent_type} consecutive_failures={account['consecutive']} "
                         f"limit={_limit}")
            return None
        return decision
    except Exception as e:  # noqa: BLE001 - 门禁异常放行，不阻断派发
        log.warning(f"Pipeline: card node retry gate skipped (degraded) seq={seq}: {e}")
        return None


#: 到点重派待办：同一 (repo, 卡片, 节点) 只挂一条，避免同一节点叠出多条 timer。
_card_node_retry_pending: set = set()
_card_node_retry_pending_lock = threading.Lock()


def _card_node_retry_key(params: dict) -> tuple:
    return (str((params or {}).get("repo_key") or ""),
            str((params or {}).get("issue_id") or ""),
            str((params or {}).get("agent_type") or ""))


def _card_node_event_superseded(repo_key, card_id, agent_type, seq) -> bool:
    """是否已有更晚的同卡片同节点事件：有则本次到点重派已被取代。

    读不到就按「已取代」处理——盲目重派一个已收敛的卡片，会比少派一次更难收场。
    """
    from src.domains.runtime.pipeline import card_node_retry as _cnr
    _node_filter, _node_params = _cnr.node_rows_filter()
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute(
                "SELECT 1 FROM events WHERE repo_key=? AND issue_id=? AND agent_type=? "
                f"AND seq>? AND {_node_filter} LIMIT 1",
                (repo_key, card_id, agent_type, int(seq or 0)) + _node_params)
            return bool(c.fetchone())
    except Exception as e:  # noqa: BLE001 - 读不到按已取代处理（fail-closed）
        log.warning(f"Pipeline: card node retry supersede check failed seq={seq}: {e}")
        return True


def _schedule_card_node_backoff_retry(params: dict, delay_seconds) -> bool:
    """退避未过被拦下的派发：到点按原始参数重派一次。

    timer 在进程内：进程重启后本次到点重派丢失，下一次派发仍会按 events 里的连败账
    重新判定。重派再次被拦时由门禁自己排下一轮，因此这里只挂一次。
    """
    _delay = int(delay_seconds or 0)
    if _delay <= 0 or not (params or {}).get("seq"):
        return False
    _key = _card_node_retry_key(params)
    with _card_node_retry_pending_lock:
        if _key in _card_node_retry_pending:
            return False
        _card_node_retry_pending.add(_key)
    _t = threading.Timer(_delay + 1, _run_card_node_backoff_retry, args=(dict(params),))
    _t.daemon = True
    _t.start()
    log.info(f"Pipeline: card node backoff retry scheduled seq={params.get('seq')} "
             f"card={params.get('issue_id')} node={params.get('agent_type')} "
             f"delay={_delay + 1}s")
    return True


def _run_card_node_backoff_retry(params: dict) -> bool:
    """到点的退避重派：抢占事件后按原始派发参数重放，门禁按当时的连败账重新判定。"""
    with _card_node_retry_pending_lock:
        _card_node_retry_pending.discard(_card_node_retry_key(params))
    repo_key = str(params.get("repo_key") or "")
    issue_id = str(params.get("issue_id") or "")
    agent_type = str(params.get("agent_type") or "")
    try:
        seq = int(params.get("seq") or 0)
    except (TypeError, ValueError):
        seq = 0
    if not seq:
        return False
    if _card_node_event_superseded(repo_key, issue_id, agent_type, seq):
        log.info(f"Pipeline: card node backoff retry skip seq={seq} card={issue_id} "
                 f"node={agent_type} (superseded)")
        return False
    try:
        from src.domains.runtime.pr_merged_sre_retry import claim_for_redispatch
        _claimed = claim_for_redispatch(seq)
    except Exception as e:  # noqa: BLE001 - 抢占失败保持 failed，等下一次派发判定
        log.warning(f"Pipeline: card node backoff retry claim failed seq={seq}: {e}")
        return False
    if not _claimed:
        log.info(f"Pipeline: card node backoff retry skip seq={seq} (not failed-idle)")
        return False
    try:
        _enqueue_pipeline_task(**params)
    except Exception as e:  # noqa: BLE001 - 重放失败已由派发链路自身收口
        log.warning(f"Pipeline: card node backoff retry dispatch failed seq={seq}: {e}")
        return False
    return True

def _reconcile_scene_plugin_declarations(seq, scene_id, agent_type, repo_key,
                                         engine_id, pool_engine_ids, user_id=0):
    """把场景节点声明的插件合并进本次派发目标 runtime 的期望插件列（Issue #6913）。

    必须在引擎/池最终确定之后调用：智能推荐路径的池在推荐分支才派生，提前调用会
    漏掉推荐派发的目标。合并幂等且走 CAS，失败不阻断派发主链。目标集为空（默认
    未绑定场景）时由 reconcile 按角色广播候选解析。返回显式信号
    ``{"reconciled", "declared_not_loaded"}``，供派发结果留痕。
    """
    out = {"reconciled": 0, "declared_not_loaded": []}
    if not scene_id:
        return out
    ids = []
    try:
        from src.domains.runtime.engine.plugin_state import (
            parse_runtime_ids, reconcile_declared_plugins)
        # parse_runtime_ids 自身接受 JSON 串/列表且丢弃脏条目，不抛异常；
        # 非法的 engine_id 解析为空后回落 pool_engine_ids，不静默丢掉池目标。
        if engine_id:
            ids = parse_runtime_ids([engine_id])
        if not ids and pool_engine_ids:
            ids = parse_runtime_ids(pool_engine_ids)
        rec = reconcile_declared_plugins(
            ids, scene_id, repo_key=repo_key, agent_type=agent_type, user_id=user_id)
        out["reconciled"] = rec.get("reconciled") or 0
        out["declared_not_loaded"] = rec.get("declared_not_loaded") or []
        if out["reconciled"]:
            log.info(f"Pipeline: scene plugins reconciled seq={seq} scene={scene_id} "
                     f"agent={agent_type} runtimes={ids} added={out['reconciled']}")
        if out["declared_not_loaded"]:
            log.warning(f"Pipeline: scene plugins declared-not-loaded seq={seq} "
                        f"scene={scene_id} agent={agent_type} "
                        f"plugins={out['declared_not_loaded']}")
    except Exception as _rec_e:  # noqa: BLE001 - 插件 reconcile 失败不得阻断派发
        log.warning(f"Pipeline: scene plugin reconcile failed (allow) seq={seq}: {_rec_e}")
    return out


def _enqueue_pipeline_task(repo_key, seq, agent_type, backend, skill_name, evt,
                           skill_id, skill_path, runtime_id, issue_id="", pool_engine_ids="", user_id=0,
                           is_scene_recommend=False, pool_engine_source="", pool_selector="",
                           scene_id="", pool_explicit=None,
                           takeover_placeholder=False, placeholder_engine_ids="",
                           card_retry_bypass=False):
    """init_event_json -> enqueue_task (deterministic routing runtime_id).
    Local worker / remote RuntimeAgent consume.

    Issue #4360：``takeover_placeholder=True`` 时创建「接管占位 task」——
    status=queued、绑定 pool_engine_ids=[本机]、event_type=__takeover_placeholder__，
    默认对 claim_by_tag 不可见，只有 allow_queue=True 的认领路径能纳入。

    Plugin mode (GRAPE_PIPELINE_MODE=plugin): sets pool_tag on enqueue
    so workers with matching engine tags can claim via claim_by_tag.

    pool_engine_source（local-claimer 设计）：pool_engine_ids 来源标记。
    取值四态 —— 'scene'（场景绑定）/ 'auto'（引擎自动选择）/ 'directed'
    （Issue #2791：`engine_config.runtime_id` 定向锁定，pool 收敛为单元素）/
    'scene_missing'（Issue #3790：场景未在仓内 scene pool 登记，#541 同源）；
    空=未标记（历史语义，降级判定按 scene 保守处理）。调用方未显式传时：
    带 pool_engine_ids 且 evt 带 scene 上下文 → 'scene'，否则 'auto'。
    词汇常量在 engine_select.POOL_SOURCE_*，与 db schema 注释同步。

    Issue #3790：显式传入的来源（尤其 scene_missing）优先于上下文推导，并随
    enqueue_task 落到 agent_tasks.pool_engine_source；scene_missing 同时回填事件
    payload，供事件中心按字段筛选。`scene_id` 为可选显式场景（A2A/事件驱动 evt
    可能不带 scene_id 键），用于 payload 回填时补齐事件中心筛选维度。

    ``card_retry_bypass=True``：本次派发是运维/重派入口发起的人工恢复，跳过
    Issue #6706 的有界重试判定——熔断后必须留一条人为重开的路，否则卡片积压无解。
    """
    # Issue #6706：卡片节点重派的有界重试——本函数是所有派发路径的唯一漏斗，
    # 连败达上限/退避未过即在此拦下（事件收口 + 回执），不再落到 enqueue_task；
    # 退避未到的那一次按原始参数排到点重派，不靠外部再产生一条派发事件。
    if seq and not card_retry_bypass:
        _retry_decision = _card_node_retry_decision(repo_key, seq, agent_type, issue_id, evt)
        if _retry_decision:
            _land_card_node_retry_rejection(
                repo_key, seq, str(issue_id or (evt or {}).get("issue_id") or "").strip(),
                agent_type, _retry_decision)
            if _retry_decision.get("reason") == "backoff":
                _schedule_card_node_backoff_retry({
                    "repo_key": repo_key, "seq": seq, "agent_type": agent_type,
                    "backend": backend, "skill_name": skill_name, "evt": evt,
                    "skill_id": skill_id, "skill_path": skill_path,
                    "runtime_id": runtime_id, "issue_id": issue_id,
                    "pool_engine_ids": pool_engine_ids, "user_id": user_id,
                    "is_scene_recommend": is_scene_recommend,
                    "pool_engine_source": pool_engine_source,
                    "pool_selector": pool_selector, "scene_id": scene_id,
                    "pool_explicit": pool_explicit,
                    "takeover_placeholder": takeover_placeholder,
                    "placeholder_engine_ids": placeholder_engine_ids,
                }, _retry_decision.get("retry_after_seconds"))
            return ""
    # Issue #5999：Soul 解析与归一（集中入口，PR 订阅 soul-only 的伪键也在此还原为正文）。
    # - PR 订阅匹配用 `soul:<sha1前8位>` 伪键参与同 skill 去重/排除；
    # - 到入队侧必须还原成正文并清空 skill_name（skill 为空即 soul-only，不把 agent_type 当技能）。
    _soul_text = str(evt.get("_soul") or "").strip()
    _soul_name = str(evt.get("_soul_name") or "").strip()
    if skill_name and str(skill_name).startswith("soul:"):
        skill_name = ""
    _soul_scene = (evt.get("_pr_sub_scene_id") or scene_id
                   or evt.get("scene_id") or evt.get("_scene_id") or "")
    if _soul_scene and not _soul_text:
        _soul_text, _pair_name = resolve_soul_from_pipeline_pair(
            repo_key, agent_type, scene_id=_soul_scene, user_id=user_id)
        if not _soul_name:
            _soul_name = _pair_name
    elif _soul_scene and _soul_text and not _soul_name:
        _soul_name = resolve_soul_name_from_pipeline(
            repo_key, agent_type, scene_id=_soul_scene, user_id=user_id)
    if _soul_text:
        evt["_soul"] = _soul_text
        evt["_soul_name"] = _soul_name
        if skill_name:
            # Issue #5999：历史脏数据/手工 API 同时给了 skill 与 soul → skill 为主路径，
            # soul 作为追加段；记一条警告，不阻断派发。
            log.warning(f"scene_node_dual_binding agent={agent_type} scene={_soul_scene} "
                        f"skill={skill_name}: skill is primary, soul appended")

    # 智能推荐任务：交棒由平台在任务结束后补建 a2a_event（_redispatch_vod_after_recommend），
    # agent 本身没有交接动作。把标记回填到派发事件 payload，handoff guard 据此跳过交接义务，
    # 避免「流结束瞬间事件还没落库」造成的必然误报（课题：智能推荐任务误报未交接）。
    if is_scene_recommend:
        _mark_scene_recommend_event(seq)
    # Issue #6233：A2A context 点名 / 随单显式指定技能是操作者显式指令，优先于
    # #6104 按被审对象类型自动分流（否则点名检查器技能会被自动改绑覆盖）。
    _explicit_skill_origin = str((evt or {}).get("_skill_origin") or "").strip()
    if not _explicit_skill_origin:
        _evt_pl_6233 = (evt or {}).get("payload")
        if isinstance(_evt_pl_6233, dict):
            _explicit_skill_origin = str(_evt_pl_6233.get("skill_origin") or "").strip()
    if _explicit_skill_origin not in ("context_named", "explicit"):
        # Issue #6104：QA 复审技能按被审对象类型分流（所有入队路径唯一生效点）。
        skill_name, skill_id, skill_path = _apply_qa_review_skill_routing(
            repo_key, seq, agent_type, skill_name, skill_id, skill_path, evt)
    # Issue #657/#1758：派发前统一 scope 门禁（单一判官）。
    # 所有派发路径（issue / PR 订阅 / fallback / vod / 订阅）都经由本函数入队，
    # 在此兜底校验；arch 移植版只搬了 _evaluate_skill_scope/_fail_skill_resolve_event
    # 两个 helper，没有接调用点 → user 档技能会被当成"显式授权"放行（979 用例）。
    # Issue #6499：scope 门禁按配置降级放行后，必须把「允许 user 档」结论贯穿后续
    # 物化校验与入队（否则按名 user 技能 skill_id=0 仍被 allow_user=False 判死）。
    _scope_degraded_allow_user = False
    if skill_name:
        try:
            # Issue #3788：门禁场景从「只看 evt」改成三态解析（evt → Issue 真实绑定
            # → 仓库默认场景），确认无场景时显式传 scene_scope=None 放行。
            _gate_scene, _gate_scope = _gate_scene_context(
                repo_key, evt, issue_id or "")
            _ev_gate = _evaluate_skill_scope(
                skill_name, repo_key, skill_id=int(skill_id or 0),
                node_tag=agent_type or "", scene_id=_gate_scene or "",
                scene_scope=_gate_scope, operator_id=user_id or "")
            if _ev_gate.get("source") == "no_scene":
                # 决策可观测（事件中心/日志可按 decision=no_scene 与 skill_resolve_failed 区分）
                log.info(
                    f"Pipeline: skill scope gate decision=no_scene, "
                    f"skill={skill_name} actual_scope="
                    f"{_ev_gate.get('actual_scope') or '-'} scene_id='' "
                    f"agent={agent_type or '-'} seq={seq} (Issue #3788)")
            if not _ev_gate["ok"]:
                # Issue #6499：scope 不匹配可按配置降级为一次性告警放行（默认 deny 仍阻断）。
                from src.api.scene_skill_scope import should_degrade_skill_scope_mismatch
                if should_degrade_skill_scope_mismatch(_ev_gate):
                    _scope_degraded_allow_user = True
                    _alert_skill_scope_mismatch_once(
                        repo_key, skill_name, _gate_scene, agent_type or "", _ev_gate)
                else:
                    return _fail_skill_resolve_event(
                        repo_key, skill_name, _gate_scene, agent_type or "",
                        _ev_gate["reason"], issue_id=issue_id or "", seq=seq or 0,
                        scope_info=_ev_gate)
        except Exception as _gate_e:
            log.warning(f"Pipeline: skill scope gate check failed: {_gate_e}")

    # Issue #6101：coding 派发前目标实现仓门禁兜底（覆盖 events redispatch /
    # 订阅 / 排队 drain 等非 /api/a2a 入口，防止绕过 webhook 门禁）。
    # webhook 已过门禁的事件带 `_target_repo_gated=True`，此处不重复探测。
    _tg_issue = issue_id or evt.get("issue_id") or ""
    if agent_type == "coding" and _tg_issue and not evt.get("_target_repo_gated"):
        try:
            _tg_gate = _coding_target_repo_gate(repo_key, _tg_issue, scene_id or "")
            if _tg_gate and _tg_gate.get("action") in ("block", "fallback_issue"):
                _tg_repo = str(_tg_gate.get("target_repo") or "")
                _tg_reason = str(_tg_gate.get("reason")
                                 or "target_repo_capability_mismatch")
                try:
                    from src.api.a2a_dispatch_guard import record_skip
                    record_skip(repo_key, _tg_issue, agent_type, _tg_reason,
                                detail=(f"target_repo={_tg_repo} "
                                        f"missing_languages="
                                        f"{','.join(_tg_gate.get('missing_languages') or []) or '-'} "
                                        f"missing_modules="
                                        f"{','.join(_tg_gate.get('missing_modules') or []) or '-'}"))
                except Exception as _skip_e:
                    log.warning(f"Pipeline: target repo skip record failed: {_skip_e}")
                _fail_event(
                    seq,
                    ("目标实现仓不满足 Spec 声明能力，未派发 coding；请检查场景高级选项 "
                     "target_repo / required_languages / required_modules，或回退 issue "
                     "补充配置后重试。"),
                    diag={"code": _tg_reason, "phase": "dispatch",
                          "target_repo": _tg_repo,
                          "missing_languages": _tg_gate.get("missing_languages") or [],
                          "missing_modules": _tg_gate.get("missing_modules") or [],
                          "unverified_modules": _tg_gate.get("unverified_modules") or []})
                log.warning(f"Pipeline: coding target-repo gate blocked "
                            f"repo={repo_key} issue={_tg_issue} seq={seq} "
                            f"reason={_tg_reason}")
                return ""
        except Exception as _tg_e:  # noqa: BLE001 - 门禁自身异常降级标记后继续派发
            log.warning(f"Pipeline: target-repo gate skipped (degraded) "
                        f"repo={repo_key} issue={_tg_issue}: {_tg_e}")

    from src.api.event_archive import init_event_json
    from src.domains.runtime.engine.service import (
        TaskEnvInjectBlocked, enqueue_task, get_execution_mode,
    )
    from src.domains.runtime.engine.instances import runtime_instance_name
    from src.kernel.repo_key import from_repo_key
    import os as _os

    # Issue #2791（P1-8）：`engine_config.runtime_id` 定向派发——统一入队口单点解析。
    # 命中：锁定该引擎（确定性路由 runtime_id）+ pool 收敛为单元素，跳过池选择；
    # 未命中：保持既有路由/池选择，但留结构化 WARN（runtime_id / 回落原因 / 最终选中引擎），
    # 不静默换引擎。解析/打点/收敛实现单点在 engine_select（各派发入口共用，不复制格式）。
    from src.domains.runtime.engine.engine_select import (
        POOL_SOURCE_DIRECTED, POOL_SOURCE_SCENE_MISSING,
        directed_pool_engine_ids, log_directed_fallback, resolve_directive_engine,
    )
    _directive = None
    # 上游命中时已解析并锁定（pool_engine_source=directed）→ 这里不再重复查库/重复打点
    if pool_engine_source != POOL_SOURCE_DIRECTED:
        try:
            _directive = resolve_directive_engine(
                (evt.get("payload") or {}).get("engine_config"), repo_key, agent_type)
        except Exception as _dir_err:
            log.warning(f"Pipeline enqueue: resolve engine_config directive failed: {_dir_err}")
            _directive = None
    if _directive and _directive.get("hit"):
        runtime_id = _directive["runtime_id"]
        pool_engine_ids = directed_pool_engine_ids(runtime_id)
        pool_engine_source = POOL_SOURCE_DIRECTED
        log.info(f"Pipeline enqueue (directed): engine_config.runtime_id={runtime_id} "
                 f"({_directive.get('engine_name') or '-'}) locked, pool selection skipped, seq={seq}")
    elif _directive and _directive.get("requested") and not evt.get("_directed_warned"):
        # 结构化 WARN：runtime_id + 回落原因 + 最终选中引擎（Spec 验收可观测项）
        try:
            log_directed_fallback(_directive, runtime_id, pool_engine_ids,
                                  repo_key, agent_type, seq)
            evt["_directed_warned"] = True
        except Exception as _warn_err:
            log.warning(f"dispatch_directed: warn log failed: {_warn_err}")

    # local-claimer 设计：未显式指定时按上下文推导来源（带场景上下文的绑定 = scene）
    pool_engine_source = _resolve_pool_engine_source(pool_engine_ids, pool_engine_source, evt)
    # Issue #5978：显式集合标记（1=用户/场景显式圈定的实例集合）。调用方（场景池门禁
    # / 定向派发）已知语义时直接传；未传时按来源 + 场景上下文推导，保证「显式集合」与
    # 「无约束广播」在任务行上可区分（broadcast_enabled=0 的引擎只认领前者）。
    try:
        from src.domains.runtime.engine.engine_select import resolve_pool_explicit as _rpe_5978
        pool_explicit = _rpe_5978(pool_engine_ids, pool_engine_source,
                                  scene_id=scene_id, hint=pool_explicit)
    except Exception as _rpe_e:
        log.warning(f"Pipeline enqueue: resolve pool_explicit failed seq={seq}, default 0: {_rpe_e}")
        pool_explicit = 0

    # Issue #3790：场景未登记来源已显式传入 → 回填事件 payload（事件中心可筛）
    if pool_engine_source == POOL_SOURCE_SCENE_MISSING:
        _land_scene_missing_payload(
            seq, repo_key,
            scene_id or evt.get("scene_id") or evt.get("_scene_id") or "",
            agent_type or "")

    issue_id = issue_id or evt.get("issue_id", "") or "#0"
    # Issue #3201：webhook / 订阅 / 排队补派等所有入队路径统一守门；
    # 命中 active 接管时不建 task，事件置 skipped_takeover（不重放）。
    # 返回空串供调用方（A2A dispatch）识别「已跳过」，不得当作派发成功。
    if _skip_dispatch_for_takeover(repo_key, seq, issue_id, agent_type):
        return ""
    # 1) 路由判定：
    #    runtime_id>0 → 确定性路由（指定引擎）
    #    runtime_id=0 + plugin 模式 → 无主池任务（广播），设 pool_agent_type 让引擎竞争认领
    #    runtime_id=0 + 传统模式 → 派发失败
    _pool_agent_type = ""
    if not runtime_id:
        if is_plugin_mode():
            _pool_agent_type = agent_type
            log.info(f"Pipeline enqueue (broadcast): runtime_id=0 pool_agent_type={agent_type} seq={seq}")
        else:
            # Phase 3 (#699)：legacy 模式 runtime_id=0（原 direct 即时执行路径的兜底语义：
            # 未绑定引擎也落本机执行）→ 回退本机 direct 引擎确定性入队，由 local_claimer 认领
            _local_ids = []
            try:
                from src.domains.runtime.engine.local_claimer import _local_direct_engine_ids
                _local_ids = _local_direct_engine_ids()
            except Exception:
                _local_ids = []
            if _local_ids:
                runtime_id = _local_ids[0]
                log.info(f"Pipeline enqueue: legacy runtime_id=0 -> local direct engine {runtime_id} seq={seq}")
            else:
                _observe_create_task_failure(
                    "enqueue_failed", repo_key, seq, "no available engine (runtime_id=0)")
                _fail_event(seq, "入队失败：无可用引擎（runtime_id 为空）", diag={
                    "code": CREATE_TASK_FAILED_CODE, "phase": "dispatch",
                    "module": "event_pipeline._enqueue_pipeline_task",
                    "first_frame": "_enqueue_pipeline_task:no_engine"})
                return ""
    # Issue #630：技能物化完整性校验门禁（enqueue 前，fail-fast）——配置了技能但
    # 内容源全缺失（空壳技能行，如 sid=3276 vod-cli-crossrepo）时显式告警并阻断派发，
    # 不静默降级；技能未配置（推荐模式/无 skill）不阻断，official 内置包兜底放行。
    if skill_name:
        from src.domains.runtime.engine.service import verify_skill_materializable
        # Issue #4040：场景管线门禁与派发同口径——按名只认 repo→official，
        # 同名个人技能不得被物化门禁放行。Issue #6499：scope 门禁已按配置降级
        # 放行时，物化门禁沿用同一 allow_user 结论，否则按名 user 技能仍在此判死。
        _gate_ok, _gate_reason, _gate_sid = verify_skill_materializable(
            skill_name, skill_id=skill_id or 0, repo_key=repo_key, user_id=user_id,
            allow_user=_scope_degraded_allow_user)
        if not _gate_ok:
            log.warning(f"Pipeline skill gate BLOCKED seq={seq} agent={agent_type} "
                        f"skill={skill_name} sid={_gate_sid}: {_gate_reason}")
            _fail_event(seq, f"技能物化校验未通过，已阻断派发（skill={skill_name}）: "
                             f"{_gate_reason[:200]}",
                        diag={"code": "skill_gate",
                              "skill": skill_name,
                              "skill_id": _gate_sid,
                              "actual": "",
                              "agent_type": agent_type,
                              "reason": str(_gate_reason or "")[:300],
                              "missing_files": [f"{skill_name}/SKILL.md（技能内容源缺失）"],
                              "recoverable": True})
            return ""
    # 引擎实例名（`{type}-{device}`，与 UI 同源）：runtime_id 反查，查不到回退类型名。
    # 注意：engine_select v2 派发已选定具体引擎（runtime_id>0），无 pool_mode 路径；
    # 历史 pool 模式（runtime_id=0 + pool_agent_type）由 service.claim 兼容处理。
    inst_name = runtime_instance_name(runtime_id) or backend or ""
    # 2) event.json 骨架（#0 跳过，见 event_archive._extract_num）
    _evt_copy = dict(evt)
    _evt_copy["issue_id"] = issue_id
    init_event_json(repo_key, seq, _evt_copy, agent_type, runtime=inst_name, skill=skill_name)

    repository = evt.get("repository", from_repo_key(repo_key))
    # Issue #3375：PR 事件按 PR 维度隔离工位（issue-less → prs/<pr>/，同 Issue 多 PR 增 pr 子键）
    ws = get_agent_workdir(repo_key, agent_type, issue_id, _pr_num_for_evt(evt))
    _os.makedirs(ws, exist_ok=True)

    # 3) 会话：配置会话（repo+agent）+ 执行会话（Issue 级，串行粒度，见 multi-issue-isolation-design.md §3.3）
    #    每 Issue 独立 session（见 vod-agent-hang-rootcause-fix.md 方案 A）：有关联 Issue 只用 Issue 会话；
    #    repo 级会话仅用于无关联 Issue（push/#0）。
    from src.api.session_store import get_or_create_agent_session, get_or_create_issue_session, guard_issue_session_pointer
    from src.api.event_store import update_event_config
    update_event_config(seq, inst_name, skill_name, datetime.now(timezone.utc).isoformat())
    session = get_or_create_agent_session(repo_key, agent_type, backend or "")
    # 更新 session 的 runtime_id 为实际执行引擎
    if runtime_id:
        try:
            with db_lock:
                _c = _rt_db.cursor()
                _c.execute("UPDATE devops_agent_session SET runtime_id=? WHERE id=?", (runtime_id, session.get("id","")))
                _rt_db.commit()
        except Exception:
            pass
    oc_session_id = ""
    issue_session_id = ""
    if _issue_num_from(issue_id):
        # Issue #3375：会话按 PR 维度隔离（同 Issue 多 PR 不共享 oc_session_id）
        _isess = get_or_create_issue_session(repo_key, agent_type, issue_id,
                                             _pr_num_for_evt(evt))
        issue_session_id = _isess.get("id") or ""
        # session 引擎守卫：runtime_id>0（确定性路由）时校验指针引擎与目标引擎同家，
        # 跨引擎指针弃用（hermes resume opencode 会话号会静默挂死）；广播/查不到 → 放行，
        # 由 worker 侧执行时兜底校验。
        _cur_engine = ""
        if runtime_id:
            from src.domains.runtime.engine.instances import engine_type_of_runtime
            _cur_engine = engine_type_of_runtime(runtime_id)
        oc_session_id = guard_issue_session_pointer(_isess, _cur_engine)
    # repo 级 devops_agent_session.runtime_session_id 已废弃（无消费方），不再回退读取。


    # 4) 构建 prompt（含技能占位符化，见 skill-delivery-remote.md）
    try:
        evt["repo_key"] = repo_key
        evt["issue_id"] = issue_id
        evt["_skill_path"] = skill_path
        if is_scene_recommend:
            from src.kernel.prompt_builder import build_scene_recommender_prompt
            prompt = build_scene_recommender_prompt(evt, repo_key)
        else:
            from src.kernel.prompt_builder import build_devops_agent_prompt
            # Issue #5999：soul-only 不把 agent_type 当技能名传入，也不产出 Skill 段。
            _skills_arg = ([skill_name] if skill_name
                           else ([] if _soul_text else [agent_type]))
            prompt = build_devops_agent_prompt(
                evt, [], "", _skills_arg,
                skill_path=skill_path, runtime_id=runtime_id, agent_type=agent_type,
                soul=_soul_text, soul_name=_soul_name)
    except Exception as e:
        # Issue #6204：入队失败日志必须可定位——补 repo_key / issue_id / seq /
        # event_type / agent_type 与 KeyError 的缺失键名。此前只有裸异常文本
        # （形如 `'payload'`），现场无法归因到具体仓库与任务。
        _fail_fields = _prompt_build_failure_fields(repo_key, seq, issue_id, agent_type, evt, e)
        log.warning(
            "Pipeline enqueue: prompt build failed: repo_key=%s issue_id=%s seq=%s "
            "event_type=%s agent_type=%s error=%s missing_key=%s detail=%s",
            _fail_fields["repo_key"], _fail_fields["issue_id"], _fail_fields["seq"],
            _fail_fields["event_type"], _fail_fields["agent_type"],
            _fail_fields["error"], _fail_fields["missing_key"], e)
        _observe_create_task_failure("prompt_failed", repo_key, seq, e, phase="prompt")
        _miss_key = _fail_fields["missing_key"]
        _fail_event(seq, f"入队失败：prompt 构建异常 {_fail_fields['error']}: {str(e)[:130]}"
                         + (f" missing_key={_miss_key}" if _miss_key != "-" else ""))
        return ""

    from src.kernel.prompt_builder import resolve_task_server_env
    # Issue #1660：REPO_OWNER/REPO_NAME 由 REPO_FULL_NAME 派生（缺失回退 repo_key 并告警），
    # REPO_FULL_NAME 归一（剥 provider 前缀）与 owner/name 同源口径。
    # Issue #3397：注入前按仓登记回填权威大小写（公共 helper，防双实现漂移）。
    _, _ident_env2 = _repo_identity_env(
        repo_key, repository, where=" (enqueue)")
    _resolved_account = resolve_actor_account(evt, repo_key)
    from src.kernel.repo_key import repo_identity_source as _ident_src2
    env_extra = {
        **_ident_env2,
        # Issue #4087：任务终态可见的身份来源（invoked/fallback）。
        "REPO_IDENTITY_SOURCE": _ident_src2(repository, repo_key),
        "ACCOUNT": _resolved_account,
        # Issue #1577：GRAPE_SERVER_URL 承载业务 API 基址（issues/git-repo 全量端点），
        # worker runtime / A2A 回连基址由 RUNTIME_SERVER_URL 独立承载（语义拆分）。
        # 统一复用 resolve_task_server_env，与 build_task_env / chat 入队同源，防双实现漂移。
        **resolve_task_server_env(runtime_id),
    }
    # 注入场景环境变量（scene_id / work_branch / custom_fields；值不暴露在 prompt 文本里）
    # Issue #427：PR 订阅任务（evt 带 _pr_sub_scene_id）场景按订阅场景注入——
    # PR 有关联 Issue 时 issue_id 是真实编号，按其解析会拿到 Issue 场景，
    # 订阅场景 custom_fields（口令/IP）全丢；无关联 Issue 时 override 与伪 id
    # 正则解析结果同值，行为不变；普通任务无该键 → 空串回退。
    # Issue #6299：派发主路径与 build_task_env 统一走共享 helper——基线解析异常
    # 不再 ``except: pass`` 静默吞掉，改为 WARNING + 快照标记（不写空值）。
    _inject_work_branch_env(env_extra, repo_key, issue_id, where="enqueue")
    _pr_sub_scene_id = str(evt.get("_pr_sub_scene_id", "") or "")
    _pr_target_scene_id = ""
    _pr_target_scene_name = ""
    if _pr_sub_scene_id:
        _pr_target_scene_id = str(evt.get("_pr_target_scene_id", "") or "")
        _pr_target_scene_name = str(evt.get("_pr_target_scene_name", "") or "")
        if not evt.get("_pr_target_scene_resolved"):
            _pr_target_scene_id, _pr_target_scene_name = _resolve_pr_target_scene(
                repo_key, evt, _pr_sub_scene_id, qa_skill=skill_name)
            evt["_pr_target_scene_id"] = _pr_target_scene_id
            evt["_pr_target_scene_name"] = _pr_target_scene_name
            evt["_pr_target_scene_resolved"] = True
    _inject_scene_env(env_extra, repo_key, issue_id, agent_type,
                      scene_id_override=_pr_sub_scene_id,
                      target_scene_id=_pr_target_scene_id,
                      target_scene_name=_pr_target_scene_name)
    # Issue #2266：组织聚合复核事件需要 DISPATCH_ID / ORG_ISSUE_NUMBER 供
    # org-aggregate-cli 读取（技能输入契约）；此前技能只能从文本里猜。
    try:
        _payload_in = evt.get("payload") if isinstance(evt.get("payload"), dict) else evt
        _disp_id = (evt.get("dispatch_id") or (_payload_in.get("dispatch_id") if isinstance(_payload_in, dict) else 0))
        if _disp_id:
            env_extra["DISPATCH_ID"] = str(_disp_id)
        _issue_num_in = (evt.get("issue_number") or (_payload_in.get("issue_number") if isinstance(_payload_in, dict) else ""))
        if _issue_num_in:
            env_extra["ORG_ISSUE_NUMBER"] = str(_issue_num_in).lstrip("#")
    except Exception:
        pass
    # Issue #242: 注入关联仓库列表（coding agent 读取后初始化多仓库 worktree）
    # Issue #6101：场景声明了与宿主仓分离的目标实现仓时，把目标仓并入 linked_repos
    # 并注入 GRAPE_TARGET_REPO*，direct / worker 同源（复用既有 worktree 初始化链路）。
    try:
        _linked_repos = _task_linked_repos(repo_key, issue_id, evt)
        if _linked_repos:
            env_extra["GRAPE_LINKED_REPOS"] = json.dumps(_linked_repos, ensure_ascii=False)
            # Issue #466: 关联仓 token 随 env 分发（worker 端本地无库，纯本地解析必为空）
            _inject_linked_repo_tokens(env_extra, env_extra["GRAPE_LINKED_REPOS"])
    except Exception:
        pass
    # 事件级扩展环境变量（evt["_env_extra"] 通用机制；onboarding 已不使用，Issue #46）
    _evt_ext = evt.get("_env_extra") or {}
    if isinstance(_evt_ext, dict):
        env_extra.update(_evt_ext)
    # Issue #6233：目标技能来源随任务 env 下发（worker 侧技能来源标注区分
    # context_named / explicit / bound，不误标为场景节点绑定）。
    _skill_origin = str(evt.get("_skill_origin") or "").strip()
    if _skill_origin and not str(env_extra.get("GRAPE_SKILL_ORIGIN") or "").strip():
        env_extra["GRAPE_SKILL_ORIGIN"] = _skill_origin
    # Issue #4429：a2a payload 的 workspace_strict 也透传进任务 env（_env_extra 未显式
    # 携带时兜底；非法值保持默认，不静默降级）。
    try:
        from src.domains.runtime.engine.repogit import workspace_strict_from_payload as _ws_from_evt
        _ws_strict = _ws_from_evt(evt)
        if _ws_strict is not None:
            env_extra["GRAPE_WORKSPACE_STRICT"] = _ws_strict
    except Exception as _ws_e:
        log.debug(f"Pipeline enqueue: workspace_strict resolve failed: {_ws_e}")
    # Issue #573：BOT_USERNAME/AGENT_NAME 注入全部 devops agent（原仅 coding 注 BOT_USERNAME，
    # issue-runbook Step 4 机器人接管 assignee 拿不到值）；源/兜底见 _inject_bot_agent_env。
    _inject_bot_agent_env(env_extra, repo_key, agent_type)
    _inject_issue_pr_env(env_extra, evt, repo_key, agent_type)
    # Issue #4819：派发快照是子进程 env 的事实源，装配末尾收敛仓库身份并校验编号契约。
    _validate_dispatch_env_contract(env_extra, evt, repo_key, seq=seq,
                                    agent_type=agent_type)
    # Issue #7017：基线三元统一解析入口（与 a2a 派发同源），冲突时显式标注并收敛。
    _inject_baseline_resolution_env(env_extra, evt, repo_key, issue_id, agent_type,
                                    where="enqueue")
    _inject_task_python_env(env_extra, agent_type)
    # Issue #5999：soul-only 任务标记（worker/direct 物化侧据此显式跳过技能物化与
    # #617 agent_type 回退）；task.skill 保持空串。短哈希仅作任务侧留痕（不建表）。
    if _soul_text and not skill_name:
        env_extra["GRAPE_SOUL_NODE"] = "1"
        env_extra["GRAPE_SOUL_HASH"] = soul_pseudo_key(_soul_text)

    # 方案 D 防御：有关联 Issue 时，Issue 级会话指针不得指向其他 Issue 的 workdir（防 cwd/session 错位回归）
    try:
        _num = _issue_num_from(issue_id)
        if _num and oc_session_id:
            from src.kernel.repo_key import workspace_repo_dir
            _expected_ws = os.path.join(workspace_repo_dir(repo_key), "issues", _num, agent_type)
            if ws != _expected_ws:
                log.warning(f"Pipeline enqueue: cwd/session mismatch, issue={issue_id} ws={ws} expected={_expected_ws}")
    except Exception:
        pass

    try:
        _pool_tag = agent_type if is_plugin_mode() else ""
        # Issue #5030 / #6190：取键口径统一 type / event_type——从 events 表重建的 evt
        # 只有 event_type 键，单读 type 会让直派/重派的任务行 event_type 落空，进而使
        # DEVOPS_EVENT_TYPE 为空（enqueue_task 内部另有按 event_seq 兜底，两者互补）。
        # Issue #6851：改用统一解析（evt → events 行 → chat 内在来源），把真值同时写进
        # 任务行与 env 快照，使 direct 与 worker 同源——快照带值后即使任务行/回查都落空，
        # 运行侧仍能拿到事件类型，不再反推入口。
        _task_event_type = resolve_dispatch_event_type(evt, seq, agent_type)
        if takeover_placeholder:
            # Issue #4360：接管占位 task——绑定本机引擎的 queued 占位。
            # 占位创建本身就是「显式 allow_queue 请求」的落点（调用方已校验），
            # 这里不再二次读环境变量，避免请求显式开启却被默认关的 env 拦掉。
            from src.domains.runtime.engine.takeover_window import (
                PLACEHOLDER_EVENT_TYPE, TAKEOVER_PLACEHOLDER_POOL_SOURCE,
            )
            runtime_id = 0
            _pool_agent_type = agent_type
            _pool_tag = agent_type
            pool_engine_ids = placeholder_engine_ids or ""
            pool_engine_source = TAKEOVER_PLACEHOLDER_POOL_SOURCE
            # Issue #5978：占位绑定的是本机引擎（显式单实例集合），按显式集合标记
            pool_explicit = 1
            _task_event_type = PLACEHOLDER_EVENT_TYPE
        # P0 (#596) 对称补齐：execution_mode=direct 且选中的是本机直连引擎时，
        # 本机引擎只能被 local_claimer 以 claim_by_tag 认领（只认 runtime_id=0 + pool_tag），
        # 远端 worker 又只轮询自己的 runtime_id —— 两边都不认领会让任务永久 queued。
        # 这里改写成广播入队，认领后交给 local_claimer 执行。
        try:
            from src.domains.runtime.engine.service import (
                runtime_execution_kind as _rek,
                get_execution_mode as _gem,
                EXEC_MODE_DIRECT as _EMD,
            )
            if runtime_id and is_plugin_mode() and _gem() == _EMD and _rek(runtime_id) == _EMD:
                log.info(f"Pipeline: direct engine {runtime_id} -> enqueue as broadcast "
                         f"(pool_tag={agent_type}) seq={seq}，交给 local_claimer 认领")
                _pool_agent_type = _pool_agent_type or agent_type
                _pool_tag = _pool_tag or agent_type
                runtime_id = 0
        except Exception as _re:
            log.warning(f"Pipeline: direct-engine broadcast rewrite failed seq={seq}: {_re}")
        # Issue #6851：任务行与 env 快照同源写入真实事件类型（空值不写空串，交由
        # executor 契约告警），worker/direct 直接从快照读取，无需再反查。接管占位
        # 任务用的是占位事件类型而非真实来源，不写入快照。
        if _task_event_type and not takeover_placeholder:
            env_extra["DEVOPS_EVENT_TYPE"] = _task_event_type
        tid = enqueue_task(
            agent_session_id=session.get("id") or "",
            runtime_id=runtime_id,
            event_seq=seq, issue_id=issue_id,
            repo_key=repo_key, agent_type=agent_type, skill=skill_name,
            prompt=prompt, cwd=ws,
            runtime_session_id=oc_session_id,
            issue_session_id=issue_session_id,
            event_type=_task_event_type,
            account=_resolved_account,
            user_id=user_id,
            repo_gitcode_token="",  # D101: 行值退役恒空，claim 现取
            env_extra=env_extra,
            skill_path=skill_path,
            skill_id=skill_id,
            pool_tag=_pool_tag,
            pool_agent_type=_pool_agent_type,
            pool_engine_ids=pool_engine_ids,
            pool_selector=pool_selector,
            # Issue #3790：来源必须随入队落 agent_tasks.pool_engine_source——
            # 此前此处漏传，scene/auto/directed/scene_missing 全部落成空串（降级判定
            # 只能按 scene 保守处理，运营无法按来源筛选）。
            pool_engine_source=pool_engine_source or "",
            # Issue #5978：显式集合标记（broadcast_enabled=0 的引擎据此在集合内放行）
            pool_explicit=pool_explicit,
            # Issue #4040：场景管线按名解析禁个人档；口径随任务落
            # agent_tasks.skill_allow_user，claim 物化/zip 必须沿用同一口径。
            # Issue #6499：scope 门禁降级放行后沿用 allow_user=True，与入队前物化口径一致。
            allow_user=_scope_degraded_allow_user,
        )
    except TaskEnvInjectBlocked:
        # Issue #6810：enqueue_task 单点闸门已 _fail_event（server_url_missing）并告警，
        # 事件已置 failed，不再重复记 enqueue_failed。
        return ""
    except Exception as e:
        _sum = _exc_summary(e)
        log.error(f"Pipeline enqueue: enqueue_task failed for seq={seq} "
                  f"type={_sum['error_type']} module={_sum['module']} "
                  f"frame={_sum['first_frame']}: {_sum['message']}")
        _observe_create_task_failure("enqueue_failed", repo_key, seq, e)
        _fail_event(seq, f"enqueue_task error {_sum['error_type']}: {_sum['message'][:150]}", diag={
            "code": CREATE_TASK_FAILED_CODE, "phase": "dispatch",
            "module": _sum["module"], "first_frame": _sum["first_frame"]})
        return ""
    _mode_tag = "plugin" if is_plugin_mode() else "legacy"
    # Issue #6048：成功入队清零该仓库连续创建失败计数（告警只在连续失败时触发）
    try:
        _create_task_metrics.observe_success(repo_key)
    except Exception:
        pass
    log.info(f"Pipeline: enqueued task={tid} seq={seq} repo={repo_key} agent={agent_type} engine={runtime_id} issue_session={issue_session_id or '-'} mode={get_execution_mode()} dispatch={_mode_tag} pool_tag={_pool_tag or '-'}")
    if seq:
        try:
            from src.api.event_store import record_dispatch_receipt
            from src.domains.runtime.pipeline.dispatch_closure import RECEIPT_DISPATCHED
            record_dispatch_receipt(seq, RECEIPT_DISPATCHED)
        except Exception as _re:  # noqa: BLE001 - 回执失败不阻断派发
            log.warning(f"Pipeline enqueue: dispatch receipt failed seq={seq}: {_re}")

    # 方案 B self-run 兜底已移除（local-claimer 设计第二个 PR，2026-10-14 issue #6 复发后）：
    # 本机 direct 引擎现由 local_claimer_loop 以一等认领者身份参与广播（与远端 worker 同一条
    # claim_by_tag 检查链：白名单/健康分/满载/scope 全约束）。此处的 self-run 会在入队同一毫秒
    # 抢跑绑定引擎的任务（2026-10-14 pvs-zombies-demo2 issue #4/#6 两轮事故根因），不再需要。
    return tid or ""


def _resolve_scene_id(repo_key: str, issue_id: str = "") -> str:
    """兼容入口：委托 session_store.resolve_scene_id（Issue #1753 统一场景解析口径）。

    保留函数名供现有调用方/测试引用，内部不再重复实现「issue 卡片 → 仓库默认场景」查询；
    Issue #1745 的失效场景回退语义已下沉到 session_store.resolve_scene_id。
    """
    from src.api.session_store import resolve_scene_id
    return resolve_scene_id(repo_key, issue_id)


def _apply_dispatch_declaration_tail(env_extra: dict, *, repo_key: str, issue_id: str,
                                     agent_type: str, scene_id: str, fields) -> None:
    """Issue #6890：在场景注入之后统一执行「声明→注入→校验→审计」。

    部署/模型声明来自场景 custom_fields；组织成对注入按场景归属判定。
    审计记录（仅变量名/状态）并入同一份快照，任务详情无需回查场景即可展示。
    """
    from src.domains.runtime.pipeline.dispatch_env_declaration import (
        append_dispatch_env_audit,
        apply_dispatch_env_declarations,
        apply_org_env,
    )
    try:
        records = apply_dispatch_env_declarations(
            env_extra, repo_key=repo_key, agent_type=agent_type,
            custom_fields=fields)
    except Exception as _de:
        log.warning(f"dispatch env declaration apply failed repo={repo_key or '-'}: {_de}")
        records = []
    org_scoped = False
    org_id = ""
    if scene_id:
        try:
            from src.api.pipeline_config import scene_is_org_scoped
            org_scoped = bool(scene_is_org_scoped(scene_id))
            if org_scoped:
                from src.domains.mgmt.public import get_org_id_by_repo_key
                org_id = get_org_id_by_repo_key(repo_key) or ""
        except Exception as _oe:
            log.warning(f"dispatch env org resolve failed scene={scene_id}: {_oe}")
    try:
        records = list(records) + apply_org_env(
            env_extra, org_scoped=org_scoped, org_id=org_id, issue_number=issue_id)
    except Exception as _oae:
        log.warning(f"dispatch env org apply failed scene={scene_id}: {_oae}")
    append_dispatch_env_audit(env_extra, records)
    # 组装出的 AI_MODELS 携带密钥组件，名字不带敏感后缀，hermes ACP 白名单不会按
    # GRAPE_/REPO_ 前缀放行；登记到注入侧 allow 清单才能到达执行侧。
    if env_extra.get("AI_MODELS"):
        try:
            import json as _allow_json
            from src.kernel.scene_custom_env import CUSTOM_ENV_ALLOW_KEY
            raw = env_extra.get(CUSTOM_ENV_ALLOW_KEY)
            allow = _allow_json.loads(raw) if raw else {}
            if not isinstance(allow, dict):
                allow = {}
            allow["AI_MODELS"] = env_extra["AI_MODELS"]
            env_extra[CUSTOM_ENV_ALLOW_KEY] = _allow_json.dumps(
                allow, ensure_ascii=False)
        except Exception as _ae:  # noqa: BLE001 - allow list failure must not block dispatch
            log.warning(f"dispatch env AI_MODELS allow-list failed scene={scene_id}: {_ae}")


def _inject_scene_env(env_extra: dict, repo_key: str, issue_id: str = "",
                      agent_type: str = "", scene_id_override: str = "",
                      target_scene_id: str = "", target_scene_name: str = "") -> None:
    """注入场景相关环境变量：GRAPE_SCENE_ID + 高级选项 custom_fields（Issue #236 直接注入）。

    值不暴露在 prompt 文本里，agent 通过 printenv / os.environ 直接读取。
    - GRAPE_SCENE_ID：当前 Issue 绑定的场景标识；未选定注入空串（不回落 default，agent 判「未判定」）。
    - TARGET_SCENE_ID / TARGET_SCENE（Issue #5984）：PR 订阅派发解析出的「本次回归要验证
      的目标场景」，仅非空时注入；普通 Issue 派发不传这两个参数 → 不注入，语义不变。
    - custom_fields：以自定义变量名（name）直接作为环境变量名注入（如 MY_API_KEY=xxx）。
      注入前做二次冲突/大写校验（兜底存量或旁路数据），冲突项跳过并告警。
      scope 过滤：字段 scope 含 "all" 或含当前 agent_type 才注入；scope 为空/未传
      agent_type 时全量注入（保持现状行为）。
    - scene_id_override（Issue #427）：PR 订阅派发任务的订阅场景。PR 有关联 Issue 时
      issue_id 会解析为真实 Issue 编号，场景被误判为 Issue 场景，订阅场景 custom_fields
      （口令/IP 等）全部丢失；显式传入订阅场景（evt._pr_sub_scene_id）短路 issue_id
      解析。空串/未传 → 回退现有 _resolve_scene_id 逻辑，普通任务零破坏。
    Issue #6007：订阅场景被重建/删除后，override 旧 id 同样会 404。此处先经注册表
    统一入口复核并接续同名替代；无法接续时回退普通 Issue 场景解析，绝不注入旧 id。
    （`reconcile_task_scene_env` 仍跳过 PR 订阅任务：订阅场景语义由订阅配置决定，
    不按 Issue 归属改写，属本 Issue 范围外的显式豁免，见同名回归用例。）
    """
    scene_id = ""
    fields: list = []
    try:
        if scene_id_override:
            try:
                from src.api.pipeline_config import resolve_registered_scene_id
                scene_id = resolve_registered_scene_id(scene_id_override, repo_key) \
                    or _resolve_scene_id(repo_key, issue_id)
            except Exception:
                scene_id = scene_id_override
        else:
            scene_id = _resolve_scene_id(repo_key, issue_id)
        env_extra["GRAPE_SCENE_ID"] = scene_id
        # Issue #5984：目标场景仅非空时注入，禁止把空串/猜测值写给技能。
        if target_scene_id:
            env_extra["TARGET_SCENE_ID"] = str(target_scene_id)
            if target_scene_name:
                env_extra["TARGET_SCENE"] = str(target_scene_name)
        if not scene_id:
            _apply_dispatch_declaration_tail(
                env_extra, repo_key=repo_key, issue_id=issue_id,
                agent_type=agent_type, scene_id="", fields=[])
            return
        # Issue #2266：组织流水线技能需要 org 上下文（org-intake/org-dispatch 读 ORG_ID）。
        # 成对注入统一在 _apply_dispatch_declaration_tail 的 apply_org_env 单点完成，此处不再
        # 重复解析，否则同一份 ORG_ID/GRAPE_ORG_ID 会被写两次、口径分散。
        from src.kernel.scene_custom_env import (
            audit_custom_field_injection,
            is_upper_name,
            is_reserved_name,
            log_injection_audit,
            normalize_scope,
            normalize_bind_repo,
            companion_repo_name,
            CUSTOM_ENV_ALLOW_KEY,
        )
        from src.api.session_store import get_scene_advanced_options, get_scene_work_branch
        import json as _json
        # Issue #6419：GRAPE_WORK_BRANCH 与 GRAPE_SCENE_ID 同源，都取自本场景配置的
        # work_branch（派发评论的基线声明由同一份字段渲染），杜绝两处口径漂移。
        # 复用 get_scene_work_branch 的哨兵过滤，不在此处重复判定 local-* 方言。
        # 场景未声明时不写空串，交由运行时读取处做缺失/不一致的显式告警。
        _declared_wb = get_scene_work_branch(repo_key, scene_id=scene_id)
        if _declared_wb:
            env_extra["GRAPE_WORK_BRANCH"] = _declared_wb
            # 场景声明已给出实际基线，清除此前解析留下的缺失/故障标记，避免快照
            # 同时出现「有基线」与「缺基线」的矛盾信号（#6299 标记 / #6419 注入）。
            env_extra.pop("GRAPE_WORK_BRANCH_MISSING", None)
            env_extra.pop("GRAPE_WORK_BRANCH_RESOLVE_FAILED", None)
        # 读 advanced_options 的 custom_fields（统一口径，避免重复裸 SQL）
        opts = get_scene_advanced_options(repo_key, scene_id)
        if not opts:
            _apply_dispatch_declaration_tail(
                env_extra, repo_key=repo_key, issue_id=issue_id,
                agent_type=agent_type, scene_id=scene_id, fields=[])
            return
        fields = [f for f in (opts.get("custom_fields", []) or []) if f.get("name")]
        _audited_fields = []
        _injected_custom = []
        # 收集绑定仓库（Issue #5221）：bind_repo 声明变量所属仓库
        bound_repos = {}
        for f in fields:
            name = (f.get("name") or "").strip()
            if not name:
                continue
            if not is_upper_name(name) or is_reserved_name(name):
                log.warning(f"scene custom env '{name}' rejected: reserved or not uppercase")
                continue
            # scope 多选过滤：["all"] 或包含当前 agent 才注入
            scope = normalize_scope(f.get("scope"))
            if agent_type and "all" not in scope and agent_type not in scope:
                # scope 不适用的字段不属于「注入丢失」，不纳入本次任务审计。
                continue
            # 适用于当前 agent 的合法字段纳入审计（平台覆盖仍以最终 env 值判定）。
            _audited_fields.append(f)
            # Issue #4066：平台已注入的键（如按事件/组织注入的 GRAPE_ORG_ID）优先，
            # 场景 custom_fields 不得覆盖平台上下文（白名单变量放开后的安全边界）。
            if name in env_extra:
                continue
            env_extra[name] = str(f.get("value", ""))
            _injected_custom.append(name)
            bind = normalize_bind_repo(f.get("bind_repo") if isinstance(f, dict) else None)
            if bind:
                bound_repos[name] = {"repo": bind, "branch": str(f.get("value", ""))}
                comp = companion_repo_name(name)
                if comp not in env_extra and is_upper_name(comp) and not is_reserved_name(comp):
                    env_extra[comp] = bind
        # Issue #5456：字段级注入审计（服务端侧）。仅记录变量名/状态/原因码，
        # 不记录任何值；密文与非密同构。丢失项（已配置但最终 env 无值）升级为
        # WARNING，便于区分「未配置」与「注入链路丢失」。
        _audit = audit_custom_field_injection(None, _audited_fields, env_extra)
        log_injection_audit(
            log,
            f"scene custom env injection scene={scene_id} agent={agent_type or '-'}",
            _audit)
        if _injected_custom:
            # Issue #6146：显式记录本次注入的自定义变量名，供 hermes ACP 环境白名单
            # 放行 is_secret=true 字段（自定义名不受 REPO_/GRAPE_ 前缀约束）。
            # QA P3：登记 name→value 映射，executor 只取登记值，不回读 proc_env 同名键。
            import json as _allow_json
            try:
                _prev_raw = _allow_json.loads(env_extra.get(CUSTOM_ENV_ALLOW_KEY) or "{}")
            except Exception:
                _prev_raw = {}
            if isinstance(_prev_raw, list):
                _prev_allow = {str(n): env_extra.get(str(n), "")
                               for n in _prev_raw if n}
            elif isinstance(_prev_raw, dict):
                _prev_allow = {str(k): v for k, v in _prev_raw.items() if k}
            else:
                _prev_allow = {}
            _prev_allow.update({str(n): env_extra.get(str(n), "")
                                for n in _injected_custom if n})
            env_extra[CUSTOM_ENV_ALLOW_KEY] = _allow_json.dumps(
                _prev_allow, ensure_ascii=False)
        if bound_repos:
            env_extra["GRAPE_SCENE_REPO_BINDINGS"] = _json.dumps(bound_repos, ensure_ascii=False)
            # 绑定仓库 vs origin 一致性：不一致时输出显式信号（可编程消费）
            from src.kernel.repo_key import from_repo_key, to_repo_key as _to_rk
            from src.domains.runtime.engine.repogit import _scene_binding_origin
            _origin = (from_repo_key(_scene_binding_origin(repo_key, "")) or "")
            if _origin:
                _mismatch = [n for n, info in bound_repos.items()
                             if info["repo"].lower() != _origin.lower()]
                if _mismatch:
                    env_extra["GRAPE_SCENE_REPO_BINDING_MISMATCH"] = "1"
                    log.warning(f"scene custom env repo binding mismatch: "
                                f"bound={[bound_repos[n]['repo'] for n in _mismatch]} origin={_origin}")
            # 注入绑定仓凭据（对齐 Issue #466 GRAPE_LINKED_REPO_TOKENS 模式）
            tokens = {}
            for n, info in bound_repos.items():
                rk = _to_rk(info["repo"])
                try:
                    from src.kernel.token_service import get_repo_bot_token
                    tok = get_repo_bot_token(rk)
                except Exception as _tok_e:
                    tok = ""
                    log.debug(f"scene custom env token read failed: {_tok_e}")
                if tok:
                    tokens[rk] = tok
            _merge_linked_repo_tokens(env_extra, tokens)
    except Exception as _e:
        # 注意：本函数内不得再写 `from src.kernel.config import log`——局部 import
        # 会把 log 变成整个函数的局部变量，循环内的 log.warning 触发
        # UnboundLocalError，导致首个被拒字段后所有 custom_fields 全部丢失。
        log.warning(f"inject scene env failed: {_e}")
        fields = []
    _apply_dispatch_declaration_tail(
        env_extra, repo_key=repo_key, issue_id=issue_id, agent_type=agent_type,
        scene_id=scene_id, fields=fields)


def _merge_linked_repo_tokens(env: dict, tokens: dict) -> None:
    """合并关联仓 token 进 env 的 GRAPE_LINKED_REPO_TOKENS（读 existing→update→dumps）。"""
    if not tokens:
        return
    import json as _json
    existing = {}
    raw = env.get("GRAPE_LINKED_REPO_TOKENS")
    if raw:
        try:
            existing = _json.loads(raw)
        except Exception:
            existing = {}
    if isinstance(existing, dict):
        existing.update(tokens)
        env["GRAPE_LINKED_REPO_TOKENS"] = _json.dumps(existing, ensure_ascii=False)
    else:
        env["GRAPE_LINKED_REPO_TOKENS"] = _json.dumps(tokens, ensure_ascii=False)


def _inject_linked_repo_tokens(env: dict, linked_repos_json: str) -> None:
    """Issue #466 断点二: 服务端解析各关联仓 bot token 随 env 分发。

    worker 端本地 sqlite 无 managed_repos 数据（无 MySQL），Repo(rk).bot_token
    必为空 → 关联仓 worktree 全部 skip。服务端托管着有效 token，此处按
    GRAPE_LINKED_REPOS 逐仓解析注入 GRAPE_LINKED_REPO_TOKENS（JSON
    {repo_key: token}），与 GRAPE_SESSION_TOKEN 同一 env 分发链路。
    token 只进 env_extra（随 agent_tasks 存储与任务同生命周期），不进
    prompt / 日志 / 落盘。解析失败或无 token 的仓不入 map（worker 端回退
    本地解析）。
    """
    if not linked_repos_json:
        return
    import json as _json
    try:
        linked = _json.loads(linked_repos_json)
    except Exception:
        return
    if not isinstance(linked, list):
        return
    tokens = {}
    for lr in linked:
        rk = (lr or {}).get("repo_key") or "" if isinstance(lr, dict) else ""
        if not rk:
            continue
        try:
            from src.kernel.token_service import get_repo_bot_token
            tok = get_repo_bot_token(rk)
        except Exception as _tok_e:
            tok = ""
            log.debug(f"inject linked repo token read failed {rk}: {_tok_e}")
        if tok:
            tokens[rk] = tok
    _merge_linked_repo_tokens(env, tokens)


def _read_scene_linked_repos(repo_key: str, issue_id: str = "") -> list:
    """读取场景关联仓库列表（Issue #242）。

    优先读 issue_state.scene_id 对应场景的 linked_repos 列，
    空则读 advanced_options JSON 中的 linked_repos。
    返回 [{repo_key, branch}] 列表。
    """
    try:
        scene_id = _resolve_scene_id(repo_key, issue_id)
        if not scene_id:
            return []
        import json as _json
        from src.domains.mgmt import public as _mgmt_public_lr
        # 场景关联仓库归 mgmt（devops_pipeline_scene）：只认在用场景，列序照旧
        # (linked_repos, advanced_options)，两种存量写法（独立列 / JSON 字段）都保留。
        row = _mgmt_public_lr.scene_linked_repos_any(scene_id, repo_key)
        if not row:
            return []
        # 优先读独立列
        if row[0]:
            try:
                return _json.loads(row[0]) or []
            except Exception:
                pass
        # 回退读 advanced_options JSON
        if row[1]:
            try:
                opts = _json.loads(row[1])
                return opts.get("linked_repos", []) or []
            except Exception:
                pass
        return []
    except Exception:
        return []


def _issue_implementation_repo(repo_key: str, issue_id: str) -> dict:
    """读取 Issue carried_context 声明的实现仓库（Issue #4996）。"""
    if not repo_key or not issue_id:
        return {}
    try:
        from src.domains.runtime import public as _rt_public_impl
        # CS2-01：只读 carried_context 这一列（具名查询），不用 card[10] 位置索引。
        card = _rt_public_impl.read_one_any(
            "issue_carried_context_row", (repo_key, issue_id.lstrip("#")))
        if not card or not card[0]:
            return {}
        from src.kernel.carried_repo import parse_implementation_repo
        return parse_implementation_repo(card[0])
    except Exception:
        return {}


def _task_linked_repos(repo_key: str, issue_id: str, evt: dict,
                       context: dict | None = None) -> list:
    """任务授权仓库集合：场景 linked_repos + Issue 声明实现仓 + 场景目标实现仓（Issue #4996/#6471）。

    ``context`` 传入已解析的 dispatch context 时复用它，避免同一次调用内重复解析场景。
    """
    linked = list(_read_scene_linked_repos(repo_key, issue_id) or [])
    implementation = _issue_implementation_repo(repo_key, issue_id)
    if implementation:
        linked.append(implementation)
    carried_implementation = _issue_implementation_repo_from_evt(evt)
    if carried_implementation:
        linked = [item for item in linked
                  if item.get("repo_key") != carried_implementation.get("repo_key")]
        linked.append(carried_implementation)
    # Issue #6471：场景声明的目标实现仓必须并入 linked_repos 并带 target 标记，
    # 否则 worker/direct 的开工前置不会在目标仓物化 worktree、也不会按目标仓取凭据，
    # 跨仓任务仍退化为只读 + patch 降级。目标仓 = 宿主仓时 augment 内部直接跳过。
    try:
        from src.domains.runtime.engine.target_repo_dispatch import (
            augment_linked_repos_with_target,
            resolve_dispatch_context,
        )
        _ctx = context if context is not None else resolve_dispatch_context(
            repo_key, issue_id, "",
            carried=carried_implementation or implementation)
        linked = augment_linked_repos_with_target(
            linked, (_ctx or {}).get("target") or {}, repo_key)
    except Exception as _te:  # noqa: BLE001 - 目标仓解析失败不阻断派发，回退普通关联仓
        log.warning(f"target repo augment skipped repo={repo_key} "
                    f"issue={issue_id}: {_te}")
    return linked


def _issue_implementation_repo_from_evt(evt: dict) -> dict:
    """从 A2A carried_context 读取显式声明实现仓（Issue #4996）。"""
    from src.kernel.carried_repo import implementation_repo_from_event
    return implementation_repo_from_event(evt)


def build_task_env(repo_key: str, agent_type: str, issue_id: str, runtime_id: int = 0,
                   account: str = "", issue_number: str = "", pr_number: str = "",
                   scene_id_override: str = "", suppress_account_alerts: bool = False,
                   workspace_strict: str = "", event_type: str = "") -> dict:
    """构建任务完整 env_extra（正常入队/重派/对话入队共用，防重派丢变量）。

    2026-10-10 事故：events.py 重派路径 enqueue_task(env_extra={}) 丢了
    GRAPE_SERVER_URL（远程 worker 上 CLI 落 localhost:8000，A2A 交办全连不上），
    同时丢 GRAPE_WORK_BRANCH / GRAPE_SCENE_ID / custom_fields / GRAPE_LINKED_REPOS
    （worktree 建错分支、场景自定义变量失效）。本函数对齐 _enqueue_pipeline_task
    （原 L2243-2293）的 env 组装，重派处调用方按 old.runtime_id 重建。

    与正常入队的差异（调用方已持有或无意义的不重复注入）：
    - ISSUE_NUMBER/PR_NUMBER：参数传入则注入
    - BOT_USERNAME/AGENT_NAME（Issue #573）：与正常入队同逻辑（全部 devops agent）
    - evt._env_extra 事件级扩展：重派无 evt，无法还原（快照已在 prompt 里），不注入
    - event_type（Issue #6190）：任务真实事件类型。重派/失败快照是 agent 运行的唯一
      env 来源，这里一并写入 DEVOPS_EVENT_TYPE，避免任务行 event_type 为空时该变量随
      复派发丢失（空串不写，交由执行侧既有契约兜底）
    - scene_id_override（Issue #427）：重派 PR 订阅任务时传旧任务/事件的订阅场景，
      防止 env 被重新解析回 Issue 场景；空串回退 issue_id 解析（普通任务零破坏）
    - suppress_account_alerts（Issue #3905）：直连/失败快照的调用方已用
      resolve_actor_account（带事件上下文）做过权威解析与告警，这里不再重复告警，
      避免每个 direct 任务多两条 ACCOUNT_MISSING 噪声。
    """
    import json as _json
    env = {}
    # ── 仓库/服务地址基础四项 ──
    # Issue #1660：REPO_FULL_NAME/OWNER/NAME 统一由派生入口产出；重派只有 repo_key，
    # 以其无前缀全名作为 REPO_FULL_NAME 事实源（不再出现 REPO_NAME 为空却回退带前缀全名）。
    from src.kernel.repo_key import derive_repo_identity as _derive_env
    from src.kernel.repo_key import from_repo_key as _from_rk_env
    from src.kernel.repo_key import canonicalize_repo_key as _canon_env_rk
    from src.kernel.repo_key import repo_identity_source as _ident_src_env
    # Issue #3397：重派只有 repo_key，注入前按仓登记回填权威大小写。
    try:
        _canon_env_key = _canon_env_rk(repo_key) or repo_key
    except Exception as e:
        log.warning(f"canonicalize repo_key (build_task_env) failed (repo_key={repo_key!r}): {e}")
        _canon_env_key = repo_key
    _full_name, _owner, _repo_name = _derive_env(_from_rk_env(_canon_env_key), _canon_env_key)
    env["REPO_FULL_NAME"] = _full_name or _canon_env_key

    env["REPO_OWNER"] = _owner
    env["REPO_NAME"] = _repo_name
    # Issue #4087：重派/对话入队只有 repo_key，来源口径为 fallback（无 REPO_FULL_NAME 事实源）。
    env["REPO_IDENTITY_SOURCE"] = _ident_src_env("", repo_key)
    # Issue #1819：重派/对话入队复用公共回退链（候选校形 → Issue creator → 告警），
    # 禁止把仓库全名注入 $ACCOUNT，也避免与 resolve_actor_account 双实现漂移。
    env["ACCOUNT"] = _resolve_account_chain(
        [("account", account)], repo_key, issue_number or issue_id,
        event_type="build_task_env", fallback="account->issue_creator",
        extra={"issue_id": issue_id},
        alert=not suppress_account_alerts,
    )
    from src.kernel.prompt_builder import resolve_task_server_env
    # Issue #1577：GRAPE_SERVER_URL=业务 API 基址，RUNTIME_SERVER_URL=worker runtime 基址。
    env.update(resolve_task_server_env(runtime_id))

    # ── 场景环境（work_branch / scene_id / custom_fields / linked_repos）──
    # Issue #6299：与 _enqueue_pipeline_task 统一走共享 helper——解析异常 WARNING +
    # RESOLVE_FAILED 标记，返回空（未配置）另置 MISSING 标记，两者区分且不写空值。
    _inject_work_branch_env(env, repo_key, issue_id, where="build_task_env")
    _inject_scene_env(env, repo_key, issue_id, agent_type,
                      scene_id_override=scene_id_override)
    # Issue #7017：重派/重建 env 走同一基线三元解析入口，口径与 enqueue 一致。
    _inject_baseline_resolution_env(env, {}, repo_key, issue_id, agent_type,
                                    where="build_task_env")
    try:
        # Issue #6471：与 direct/webhook 同源，resolve→augment→inject 收敛到单一
        # helper（coding 才注入 GRAPE_TARGET_REPO*）；解析一次同时喂给 linked 集合
        # 与注入，消除同一次 build_task_env 内重复解析场景。
        from src.domains.runtime.engine.target_repo_dispatch import (
            augment_and_inject_target,
            resolve_dispatch_context,
        )
        # Issue #6853：Issue 级实现仓声明（carried_context）也要成为目标落点。
        _tctx = resolve_dispatch_context(
            repo_key, issue_id, "", carried=_issue_implementation_repo(repo_key, issue_id))
        _linked = _task_linked_repos(repo_key, issue_id, {}, _tctx)
        _tres = augment_and_inject_target(
            repo_key, issue_id, agent_type, env, _linked, "", _tctx)
        _linked = _tres.get("linked_repos") or _linked
        if _linked:
            env["GRAPE_LINKED_REPOS"] = _json.dumps(_linked, ensure_ascii=False)
            # Issue #466: 关联仓 token 随 env 分发（worker 端本地无库，纯本地解析必为空）
            _inject_linked_repo_tokens(env, env["GRAPE_LINKED_REPOS"])
    except Exception:
        pass
    # Issue #4429：请求级 workspace_strict 透传（优先级：请求 > worker 进程 env > 默认 1）。
    try:
        from src.domains.runtime.engine.repogit import normalize_workspace_strict
        _ws_strict = normalize_workspace_strict(workspace_strict)
        if _ws_strict is not None:
            env["GRAPE_WORKSPACE_STRICT"] = _ws_strict
    except Exception as _ws_e:
        log.debug(f"build_task_env: workspace_strict normalize failed: {_ws_e}")
    # ── Issue #573：BOT_USERNAME/AGENT_NAME 注入全部 devops agent（原仅 coding 注 BOT_USERNAME）──
    _inject_bot_agent_env(env, repo_key, agent_type)
    # ── issue/pr 编号（Issue #528/#3055：issue 走内核 ident 判据——纯数字与平台
    #    字符串 ident 均注入；伪 id/占位值仍不注入。PR 号维持纯数字口径）──
    _in = str(issue_number or "").lstrip("#")
    if is_native_issue_ident(_in):
        env["ISSUE_NUMBER"] = _in
    # Issue #6534：注入 GRAPE_ISSUE_ID（issue 表主键），绝不把编号当主键；解析失败
    # 落失败标记，重派/对话/direct 走此入口时同样可观测。
    fill_issue_id_env(env, repo_key, _in, issue_id, where="build_task_env")
    _pn = str(pr_number or "").lstrip("#")
    if _pn.isdigit():
        env["PR_NUMBER"] = _pn
    # Issue #6190：事件类型随统一 env 组装落快照，重派/失败快照是执行侧唯一 env 来源。
    _et = str(event_type or "").strip()
    if _et:
        env["DEVOPS_EVENT_TYPE"] = _et
    _inject_task_python_env(env, agent_type)
    return env


def get_prompt_context(repo_key: str) -> str:
    """构建 Prompt 用的 Issue 聚类上下文"""
    summary = get_issue_summary(repo_key)
    if not summary:
        return ""
    return f"\n\n[Event History]\n{summary}\n"


def _direct_repull_skill(skill_dir: str, skill_name: str, *,
                         evidence: dict, materialize_result: dict) -> dict:
    """direct 侧按注册源重拉绑定技能（Issue #6695）。

    取包通道取自本次物化解析出的注册源证据（``evidence``：注册表 ``file_path`` 键 / 存量行
    的 ``_skill_obs_key`` / 注册目录），不新增通道，也不再重跑一遍来源解析——主物化取
    一次包，重拉用同一把键再取一次：这次取包即它的重试。取包瞬时失败返回可重试原因码，
    供失败归类判为派发错误（换引擎/worker 重派）；只有连注册源记录都没有才判绑定非法。
    """
    from src.domains.runtime.engine.skill_materialize import (
        build_repull_fetch, repull_registered_skill)
    from src.domains.runtime.storage import get_skill_zip_bytes
    evidence = evidence or {}
    _out = repull_registered_skill(
        skill_dir, skill_name,
        skill_id=int(evidence.get("skill_id") or 0),
        scope=str(evidence.get("scope") or ""),
        fetch_zip=build_repull_fetch(obs_key=str(evidence.get("obs_key") or ""),
                                     fetch_key=get_skill_zip_bytes),
        source_dir=str(evidence.get("source_dir") or ""),
        meta=materialize_result if isinstance(materialize_result, dict) else {},
        stage="direct")
    log.warning(f"direct skill re-pull {skill_name}: status={_out.get('status')} "
                f"source={_out.get('source') or '-'} attempts={_out.get('attempts')} "
                f"cause={_out.get('cause') or '-'} "
                f"detail={(_out.get('detail') or '-')[:200]}")
    return _out


def _materialize_direct_workdir(ws: str, repo_key: str, agent_type: str, skill_name: str,
                                evt: dict, issue_id: str, prompt: str,
                                engine_name: str = "") -> str:
    """组件4：direct 端统一物化 project-info / skill / knowledge 到工位 ws 下。

    替代旧的「占位符替换为服务端绝对路径（仓库级 project-info 原件 / 全局 SKILLS_DIR）」，
    使 direct 端与 worker 端 cwd 布局一致（.project-info/.skills/.knowledge 均在 ws 内），
    后续 bwrap 锁只需挂 ws，无需放行仓库级目录或全局 SKILLS_DIR。

    与 worker 端 _execute_task 物化语义对齐：
    - .project-info/  ← load_project_info + member_files_pi + agent_files（rel 相对 project-info）
    - .skills/{skill}/ ← OBS zip 解压 或 本地技能目录 copytree
    - .knowledge/      ← knowledge_files（rel 相对 WORKSPACE_DIR，与 worker 原样一致）

    任一步失败仅告警并跳过（不抛异常、不阻断执行），保留其它占位符继续替换。
    """
    _issue = issue_id or evt.get("issue_id", "") or (evt.get("payload") or {}).get("issue_number", "") or ""

    # 1) project-info + knowledge 物化（Issue #95：统一调 collect_knowledge_files）
    proj_dir = os.path.join(ws, ".project-info")
    know_dir = os.path.join(ws, ".knowledge")
    org_dir = os.path.join(ws, ".org-context")
    try:
        from src.domains.runtime.engine.service import collect_knowledge_files
        _collected = collect_knowledge_files(repo_key, agent_type=agent_type, issue_id=_issue)
        # project-info 物化（baseline + member）
        for rel, meta in (_collected.get("project_info") or {}).items():
            if rel == ".metadata.json":
                continue
            _dest = os.path.join(proj_dir, rel)
            try:
                os.makedirs(os.path.dirname(_dest), exist_ok=True)
                _content = meta.get("content", "") if isinstance(meta, dict) else str(meta)
                with open(_dest, "w", encoding="utf-8") as f:
                    f.write(_content)
            except Exception:
                pass
        prompt = prompt.replace("{{PROJECT_INFO_DIR}}", proj_dir)
        # knowledge 物化（agent 沉淀知识）；org-context/ 单独落到 .org-context/
        for rel, meta in (_collected.get("knowledge") or {}).items():
            _is_org = str(rel).startswith("org-context/")
            _dest = os.path.join(org_dir, str(rel)[len("org-context/"):]) if _is_org \
                else os.path.join(know_dir, rel)
            try:
                os.makedirs(os.path.dirname(_dest), exist_ok=True)
                _content = meta.get("content", "") if isinstance(meta, dict) else str(meta)
                with open(_dest, "w", encoding="utf-8") as f:
                    f.write(_content)
            except Exception:
                pass
        prompt = prompt.replace("{{KNOWLEDGE_DIR}}", know_dir)
        prompt = prompt.replace("{{ORG_CONTEXT_DIR}}", org_dir)
    except Exception as e:
        log.warning(f"direct knowledge materialize failed for {repo_key}: {e}")

    # 1.5) Issue #4555：附件物化到 {ws}/attachments/（在建树之后、prompt 最终注入之前）。
    # 优先消费派发 payload 的附件清单；存量/直连 evt 缺失时按 Issue 回查 _attach_list。
    att_dir = os.path.join(ws, "attachments")
    try:
        from src.domains.runtime.engine.attachment_materialize import (
            apply_attachment_prompt, materialize_attachments, parse_attachments,
        )
        _atts = parse_attachments(evt.get("attachments"))
        if agent_type not in ("vod", "issue", "coding"):
            _atts = []
        if not _atts:
            # 角色门控由 collect_task_attachments 统一承担：qa/sre 等非附件角色不回查。
            from src.domains.runtime.issues_center import collect_task_attachments
            _atts = collect_task_attachments(repo_key, _issue, agent_type)
        if _atts:
            _att_res = materialize_attachments(_atts, att_dir)
            if _att_res.get("degraded"):
                log.warning(f"direct attachments degraded: "
                            f"{[d.get('filename') for d in _att_res['degraded']]}")
        prompt, _att_missing = apply_attachment_prompt(
            prompt, att_dir, _atts,
            log_prefix="direct attachment prompt self-check")
        if _att_missing:
            log.warning(f"direct attachment path self-check missing: {_att_missing}")
    except Exception as e:
        log.warning(f"direct attachment materialize failed for {repo_key}: {e}")

    # 2) skill 物化（OBS zip / 本地技能目录 / skill_path → ws/.skills/{skill_name}/）
    #    Issue #564：原子物化（tmp+rename）+ 完整性校验（SKILL.md+references 按定义清单）
    #    + 官方技能包回退 + 降级标注（evt._skill_materialize / prompt 降级说明），不静默空注入。
    skill_dir = os.path.join(ws, ".skills")
    # Issue #6523：soul-only 任务物化职责 CLI 命令卡并追加一行指针；skill 节点
    # 自带 references、老场景无 Soul，均不进入本分支，保持既有行为逐字节不变。
    from src.domains.runtime.engine.skill_materialize import (
        SKILL_CONSISTENCY_KEY,
        emit_cli_card_pointer,
        is_soul_only_task,
        verify_skill_execution_consistency,
    )
    if is_soul_only_task(skill_name, evt=evt):
        try:
            # Issue #6722（CS1-14 四点收口）：soul-only 无条件发卡，单一出口共用。
            prompt = emit_cli_card_pointer(prompt, skill_dir, agent_type)
            prompt = prompt.replace("{{SKILL_DIR}}", skill_dir)
            # 绑定技能为空：无技能可跑偏，仅落 unbound 结论供执行前门禁消费。
            evt[SKILL_CONSISTENCY_KEY] = verify_skill_execution_consistency(
                "", skill_dir)
        except Exception as e:
            log.warning(f"soul-only cli reference materialize failed: {e}")
        return prompt
    try:
        # Issue #1635：记录主渠道技能来源（skill_id/scope），供漂移校验惰性取值。
        # 基线物化链路不带来源 meta（#1635 能力缺口），此处为「基线行为保留 + 我方
        # 能力增量」：只新增 meta 采集与传参，不改基线物化/回退判定。
        _primary_meta = {}

        def _skill_primary():
            _skill_local = ""  # 本地技能根目录（非空则 copytree）
            from src.domains.mgmt.public import get_skill_by_id, get_skill_path  # 跨域走 owner public
            _skill_id = evt.get("_skill_id") or 0
            if _skill_id:
                _sk = get_skill_by_id(_skill_id)
                if _sk:
                    _primary_meta["skill_id"] = int(_skill_id)
                    _primary_meta["scope"] = _sk.get("scope") or ""
                    _okey = _sk.get("file_path") or ""
                    if _okey:
                        # OBS 技能：zip 根 = {skill_name}/，原子解压到 ws/.skills/
                        # 键同时记进 meta：物化没落地时重拉要用同一把键（不再解析一次
                        # 来源，避免同一把键在一次门禁里被取两次包）。
                        _primary_meta["obs_key"] = str(_okey)
                        from src.domains.runtime.storage import get_skill_zip_bytes
                        _zip = get_skill_zip_bytes(_okey)
                        if _zip:
                            return ("zip", _zip)
                        return ("none", f"skill zip unavailable: {_okey}")
                    _full = get_skill_path(_skill_id)
                    if _full and os.path.exists(_full):
                        _skill_local = os.path.dirname(_full)
                        _primary_meta["source_dir"] = _skill_local
            else:
                # Issue #3914 C：direct evt 只带任务行的 __obs_key__（存量行 skill_id=0）
                # 时复用既有 OBS 取包通道（get_skill_zip_bytes，与 worker 同源），
                # 不新增通道；无键 → 保持「按名找官方目录」既有降级。
                _okey_bridge = evt.get("_skill_obs_key") or ""
                if _okey_bridge:
                    # Issue #6695：任务行写明的 OBS 键本身就是「注册源里有这个技能」的
                    # 证据（存量行 skill_id=0，注册表查不到行）。记进 meta，重拉才能用
                    # 同一把键代拉；否则取包瞬时失败没有证据可依，会被判成绑定非法落终态。
                    _primary_meta["obs_key"] = str(_okey_bridge)
                    from src.domains.runtime.storage import get_skill_zip_bytes
                    _zip = get_skill_zip_bytes(_okey_bridge)
                    if _zip:
                        return ("zip", _zip)
                    # 行为变化（review 确认项）：任务行已写明 OBS 键但拉取失败 → 直接
                    # ("none", ...) 交给物化回退链（degraded/FALLBACK.md 指引），**不再**
                    # 退化为「按名找官方目录」——按名找回的是另一份内容，属静默换源。
                    return ("none", f"skill zip unavailable: {_okey_bridge}")
                from src.kernel.config import resolve_official_skill_path as _resolve_skill_path
                _real_skill_md = _resolve_skill_path(skill_name or "")
                if _real_skill_md:
                    # review：按名命中官方路径须置 scope=official，否则漂移校验被跳过
                    _primary_meta["scope"] = "official"
                if not _real_skill_md:
                    _sp = evt.get("_skill_path", "") or ""
                    if _sp and os.path.isfile(_sp):
                        _real_skill_md = _sp
                    elif _sp and os.path.isfile(os.path.join(_sp, "SKILL.md")):
                        _real_skill_md = os.path.join(_sp, "SKILL.md")
                if _real_skill_md:
                    _skill_local = os.path.dirname(_real_skill_md)
            if _skill_local and skill_name and os.path.isdir(_skill_local):
                return ("dir", _skill_local)
            return ("none", f"skill source not found for {skill_name}")

        if skill_name:
            from src.domains.runtime.engine.skill_materialize import (
                materialize_skill_with_fallback, write_skill_fallback)

            def _agent_type_checker_resolver(at):
                # Issue #617：按名未命中 → 按 agent_type 回退官方检查器（DB 侧解析）
                try:
                    from src.domains.mgmt.public import (
                        resolve_official_checker_skill, get_skill_path)
                    _fb = resolve_official_checker_skill(at)
                    if not _fb:
                        return None
                    _p = get_skill_path(_fb.get("id")) or _fb.get("skill_path") or ""
                    _d = os.path.dirname(_p) if _p and os.path.isfile(_p) else ""
                    if not _d:
                        return None
                    return {"skill_name": _fb.get("skill_name"),
                            "skill_id": _fb.get("id") or 0, "skill_dir": _d}
                except Exception:
                    return None

            # Issue #1635 review：_primary_meta 由 _skill_primary() 执行时才写入，
            # 参数在调用前求值会恒得空值；改为传取值 callable，primary 执行后再解析。
            _mat = materialize_skill_with_fallback(
                skill_dir, skill_name, _skill_primary,
                agent_type=agent_type, agent_type_fallback=_agent_type_checker_resolver,
                scope=lambda: _primary_meta.get("scope") or "",
                skill_type=agent_type, skill_id=lambda: _primary_meta.get("skill_id") or 0)
            # 降级标注写入 evt（_execute_agent_inner 落事件 agent_logs）
            evt["_skill_materialize"] = _mat
            # Issue #6695：官方包回退也失败 → 按注册源再拉一次（限速）。拉到即重新
            # 物化，缺失结论不再成立；拉不到则原因码留给一致性门禁与失败归类，
            # 由派发侧换引擎/worker 重派，而不是记一次任务内容错误。
            if _mat.get("status") == "degraded":
                _rp = _direct_repull_skill(skill_dir=skill_dir, skill_name=skill_name,
                                           evidence=_primary_meta,
                                           materialize_result=_mat)
                evt["_skill_repull"] = _rp
                if _rp.get("status") == "ok":
                    _mat = dict(_mat)
                    _mat.update({"status": "recovered",
                                 "detail": f"re-pulled from registry ({_rp.get('source')})",
                                 "repull": {k: _rp.get(k) for k in
                                            ("source", "attempts", "cause")}})
                    evt["_skill_materialize"] = _mat
            if _mat.get("status") in ("fallback", "degraded"):
                _id_hint = ""
                if _mat.get("skill_id"):
                    _id_hint = (f" (fallback checker: "
                                f"`grape skills detail --skill_id {_mat.get('skill_id')}`)")
                _note = (f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={skill_dir} "
                         f"({_mat.get('status')}): {_mat.get('detail')}.{_id_hint} "
                         f"If skill files under this path are missing, fetch the skill via "
                         f"`grape skills detail` or the platform skills API before proceeding.")
                prompt += _note
                log.warning(f"direct skill materialize {skill_name}: {_mat.get('status')} "
                            f"({_mat.get('detail')})")
                # Issue #607：官方包回退也失败（degraded）→ 写 FALLBACK.md 降级指引，
                # 与 worker 端兜底口径一致（grape skills detail 权威取回）。
                if _mat.get("status") == "degraded":
                    write_skill_fallback(skill_dir, skill_name,
                                         _mat.get("detail", ""), stage="direct")
            else:
                log.info(f"direct skill materialize {skill_name}: ok")
            # Issue #6722：技能物化成功的外部 skill（未自带 CLI 指导文件）补发职责
            # 命令卡，与 worker 链同判据、同留痕口径。CS5-16：判定入参用实际落盘的
            # 有效技能名（#617 异名回退时 _mat["skill_name"] ≠ 请求名）。
            if _mat.get("status") in ("ok", "fallback"):
                prompt = emit_cli_card_pointer(
                    prompt, skill_dir, agent_type,
                    skill_name=_mat.get("skill_name") or skill_name)
        elif str(evt.get("_soul") or "").strip():
            # Issue #5999：soul-only 节点显式跳过技能物化，且不触发 #617 agent_type 回退
            # （agent_type_fallback 仅在 `if skill_name:` 分支内安装）。
            log.info(f"soul_node_skip_materialize agent={agent_type} "
                     f"scene={evt.get('_pr_sub_scene_id') or evt.get('scene_id') or '-'} "
                     f"reason=node has soul but no skill")
        prompt = prompt.replace("{{SKILL_DIR}}", skill_dir)
        # Issue #887：direct 端执行前一致性校验（fail-fast 判定落 evt，_execute_agent
        # 拒绝派发引擎）+ 来源标注（agent_logs）。绑定未物化且本地缓存存在其它技能 →
        # ok=False（缓存不得覆盖绑定，拒绝执行）。键为 SKILL_CONSISTENCY_KEY 契约常量
        # （scheduler direct 端同键消费，物化后判定，口径一致）。
        _extra_dirs: list[str] = []
        try:
            from src.domains.runtime.engine.agent import _backend_for_engine
            from src.domains.runtime.engine.os_adapter import engine_skill_dirs as _esd
            _extra_dirs = _esd(_backend_for_engine(engine_name))
        except Exception as _ede:
            log.warning(f"direct skill consistency: engine skill dirs resolve "
                        f"failed for engine '{engine_name}': {_ede}")
        try:
            from src.domains.runtime.engine.skill_materialize import (
                verify_skill_execution_consistency, SKILL_CONSISTENCY_KEY,
                apply_repull_verdict)
            # Issue #3914 D：与 worker 侧同口径——本次物化走了明示回退（#617 官方检查器）
            # 时把替身技能名传给门禁（declared_fallback），否则门禁会按「本地缓存残留」拒绝，
            # 而 worker 侧同样场景是靠 task["skill_fallback"] 放行的（口径不一致 → QA 断链）。
            # degraded（真缺失）不传 → 既有 fail-fast（[skill_mismatch]）保持不变。
            # ⚠️ 物化结果一律从 evt 取（已在上方写入）：skill_name 为空时本次不物化，
            # 此时不能引用 `if skill_name:` 块内的局部变量（否则 NameError 被下方 except
            # 吞掉 → 一致性结论不落 evt → 门禁退化为 verdict missing）。
            _mat = evt.get("_skill_materialize") or {}
            _mat_fb = None
            if (isinstance(_mat, dict) and _mat.get("status") == "fallback"
                    and _mat.get("skill_name")):
                _mat_fb = {"skill_name": _mat["skill_name"],
                           "skill_id": _mat.get("skill_id") or 0}
            _sv = verify_skill_execution_consistency(
                skill_name or "", skill_dir, skill_fallback=_mat_fb,
                extra_scan_dirs=_extra_dirs,
                skill_origin=str(evt.get("_skill_origin") or ""))
            # Issue #6695：注册源在、本轮没落地 → 判定带上可重试原因码，拒执行文案
            # 才能被失败归类认成派发错误（换引擎/worker 重派）；绑定非法不带码。
            _sv = apply_repull_verdict(_sv, evt.get("_skill_repull"))
            evt[SKILL_CONSISTENCY_KEY] = _sv
            # Issue #6862：判定事实按 worker 门禁同一条日志行留痕（来源含
            # materialized/rematerialized 与等待重试次数），双路径对外只此一口径。
            from src.domains.runtime.engine.task_log_stream import (
                build_skill_source_message)
            log.info(f"direct skill consistency [Agent:{agent_type}|repo:{repo_key}]: "
                     + str((build_skill_source_message(
                         _sv.get("bound", ""), _sv.get("actual", ""),
                         _sv.get("source", ""), ok=_sv.get("ok", True),
                         reason=_sv.get("reason", ""),
                         source_info=(_mat or {}).get("source") or None,
                         drift=(_mat or {}).get("drift") or None).get("data") or {}
                     ).get("text") or ""))
        except Exception as _sc_e:
            log.warning(f"direct skill consistency verify failed: {_sc_e}")
    except Exception as e:
        log.warning(f"direct skill materialize failed for {skill_name}: {e}")
        evt["_skill_materialize"] = {"status": "degraded", "detail": str(e), "skill_dir": ""}

    return prompt


def _submit_direct_linked_prs(env_extra: dict, repo_key: str, issue_id: str,
                              repo_gitcode_token: str = "", task_id: str = ""):
    """Issue #242: direct 模式 coding agent 完成后，向关联仓库提交 PR。

    与 worker 端 _submit_linked_repo_prs 等价：遍历 GRAPE_LINKED_WORKTREES，
    对每个有改动的关联仓库 worktree 执行 push + create_pr_for_repo。
    失败只告警，不阻塞任务完成与主仓库 PR 流程。
    """
    import json as _json
    import os as _os
    import subprocess as _sp
    from src.domains.runtime.engine import repogit
    from src.kernel.config import log as _log

    # Issue #6189 QA 复审：交付入口显式清理基线补推幂等缓存，避免长驻 worker
    # 跨交付沿用旧探测状态。
    repogit.clear_baseline_push_cache()
    _linked_wt_json = env_extra.get("GRAPE_LINKED_WORKTREES", "")
    if not _linked_wt_json:
        return
    try:
        _wts = _json.loads(_linked_wt_json)
    except Exception:
        return
    if not _wts or not isinstance(_wts, list):
        return

    _issue_num = repogit.issue_num_from(issue_id)
    if not _issue_num:
        _log.warning("direct linked PR: cannot determine issue_num, skip")
        return

    _wt_branch = f"feat/issue-{_issue_num}"
    _bot_name = env_extra.get("BOT_USERNAME") or "grape_bot"
    _results = []

    for wt in _wts:
        if not isinstance(wt, dict):
            continue
        _rk = wt.get("repo_key") or ""
        _wt_dir = wt.get("dir") or ""
        _base_branch = wt.get("branch") or "main"
        if not _rk or not _wt_dir or not _os.path.isdir(_wt_dir):
            _log.warning(f"direct linked PR: skip invalid worktree: rk={_rk} dir={_wt_dir}")
            continue

        # 0. 分支护栏：检查当前分支是否是 feat/issue-{N}，禁止直推基线分支
        from src.domains.runtime.engine.repogit import ensure_feature_branch
        ensure_feature_branch(_wt_dir, _wt_branch, _base_branch, logger=_log)

        try:
            # 1. git identity（防 commit 被拒）
            _sp.run(["git", "-C", _wt_dir, "config", "user.name", _bot_name],
                    capture_output=True, text=True, timeout=10)
            _sp.run(["git", "-C", _wt_dir, "config", "user.email",
                     f"{_bot_name}@noreply.git.com"],
                    capture_output=True, text=True, timeout=10)

            # 2/3. stage 未提交改动并剔除平台自产物（Issue #6063：双通道共用 repogit
            # helper；Issue #6036：helper 内同时剔除敏感/运行时路径并做凭据 fail-closed）
            _stage = repogit.stage_linked_worktree_changes(
                _wt_dir, session_token=env_extra.get("GRAPE_SESSION_TOKEN", ""))
            if not _stage.get("ok"):
                _why = _stage.get("reason") or "stage_failed"
                _log.warning(f"direct linked PR: staging blocked for {_rk}: {_why} "
                             f"hits={_stage.get('hits') or []} "
                             f"error={_stage.get('error') or ''}")
                _results.append({"repo_key": _rk, "status": "failed",
                                 "reason": f"credential/staging guard: {_why}"})
                continue
            _has_staged = _stage["has_staged"]

            # 4. 检查是否有领先于 base 分支的提交
            _r_ahead = _sp.run(
                ["git", "-C", _wt_dir, "rev-list", "--count",
                 f"origin/{_base_branch}..HEAD"],
                capture_output=True, text=True, timeout=15)
            _ahead = 0
            if _r_ahead.returncode == 0:
                try:
                    _ahead = int((_r_ahead.stdout or "0").strip() or "0")
                except ValueError:
                    _ahead = 0
            else:
                _ahead = 1  # origin/{base} 不存在 → 保守认为有改动

            if not _has_staged and _ahead == 0:
                _detail = ("staged only platform assets: "
                           + ", ".join(_stage["assets"][:5])) if _stage["assets"] else "no changes"
                _log.info(f"direct linked PR: no-change skip in {_rk} ({_detail})")
                _results.append({"repo_key": _rk, "status": "skipped", "reason": "no changes"})
                continue

            # 5. commit staged changes
            if _has_staged:
                _msg = f"feat: #{_issue_num} linked repo changes"
                _r_commit = _sp.run(["git", "-C", _wt_dir, "commit", "-m", _msg],
                                    capture_output=True, text=True, timeout=60)
                if _r_commit.returncode != 0:
                    _log.warning(f"direct linked PR: commit failed {_rk}: {(_r_commit.stderr or '')[:200]}")
                    _results.append({"repo_key": _rk, "status": "failed", "reason": "commit failed"})
                    continue

            # 6. push（统一受控入口：分支租约 + preflight + 基线补推，Issue #6189）
            # R20.26.3: 关联仓库独立获取 token
            from src.kernel.repo import Repo
            _linked_token = Repo(_rk).bot_token
            if not _linked_token:
                _log.warning(f"direct linked PR: no token for {_rk}, skip push")
                _results.append({"repo_key": _rk, "status": "failed", "reason": "no token (expired or not configured)"})
                continue
            from src.domains.runtime.engine import branch_guard
            with branch_guard.branch_lease(_rk, _wt_branch) as _lease:
                if not _lease.get("ok"):
                    _why = _lease.get("reason") or "branch_locked"
                    _log.warning(f"direct linked PR: branch lease rejected "
                                 f"{_rk}:{_wt_branch}: {_why}")
                    _results.append({"repo_key": _rk, "status": "failed",
                                     "reason": f"branch lease: {_why}"})
                    continue
                _r_push = branch_guard.guarded_push(
                    _rk, _wt_branch, _wt_dir, token=_linked_token,
                    requested_branch=_base_branch)
            if not _r_push.get("ok"):
                _err = _r_push.get("message") or "git push failed"
                _log.warning(f"direct linked PR: push failed {_rk}: {_err}")
                from src.domains.runtime.engine.repo_archive_watch import (
                    build_push_failure_entry)
                _entry = build_push_failure_entry(
                    _rk, _r_push, _err, evidence=f"linked-pr push {_wt_branch}",
                    warn=_log.warning)
                _results.append(_entry)
                continue

            # 7. create PR（Issue #6063：主仓字段用真实主仓 repo_key，不用关联仓 _rk）
            from src.domains.runtime.vcs.api_client import create_pr_for_repo
            _pr_title = f"feat: #{_issue_num} linked repo ({_rk})"
            _pr_body = (f"跨仓库需求开发 PR（Issue #{_issue_num}）\n\n"
                        f"由 coding agent 自动提交，关联主仓库 {repo_key}。\n\n"
                        f"Closes #{_issue_num}")
            _pr_result = create_pr_for_repo(
                repo_key=_rk, token=_linked_token,
                title=_pr_title, head=_wt_branch, base=_base_branch,
                body=_pr_body, origin_task=task_id)
            if isinstance(_pr_result, dict) and "error" not in _pr_result:
                _pr_num = _pr_result.get("number") or ""
                _pr_url = _pr_result.get("html_url") or ""
                _log.info(f"direct linked PR: created #{_pr_num} for {_rk}: {_pr_url}")
                _results.append({"repo_key": _rk, "status": "created",
                                 "pr_number": _pr_num, "pr_url": _pr_url})
            else:
                _err = _pr_result.get("error", "unknown") if isinstance(_pr_result, dict) else "unknown"
                _log.warning(f"direct linked PR: create_pr failed {_rk}: {_err}")
                _results.append({"repo_key": _rk, "status": "failed", "reason": f"PR create: {_err}"})
        except Exception as e:
            _log.warning(f"direct linked PR: error for {_rk}: {e}")
            _results.append({"repo_key": _rk, "status": "error", "reason": str(e)[:200]})

    _created = [r for r in _results if r.get("status") == "created"]
    _skipped = [r for r in _results if r.get("status") == "skipped"]
    _failed = [r for r in _results if r.get("status") in ("failed", "error")]
    _log.info(f"direct linked PR summary: {len(_created)} created, {len(_skipped)} skipped, {len(_failed)} failed")


def _cleanup_direct_workdir(repo_key: str, agent_type: str, issue_id: str = "",
                            task_id: str = "", pr_number: str = ""):
    """direct 端任务级工位清理：删轻文件（.skills/.project-info/.knowledge）+ 安全卸载 worktree。

    在 _execute_agent 的 finally 中调用，覆盖正常/失败/异常全部路径且幂等。
    清理失败只告警，不影响事件结果上报。

    Issue #242: coding agent 多仓库时，同步清理关联仓库 worktree。
    Issue #2514: task_id 透传给终态清理，证据存档按任务命名（workspace-<task_id>*.patch）。
    Issue #3375: 传 pr_number 时清理同一 PR 维度工位（与入队 get_agent_workdir 对称）。
    """
    try:
        ws = get_agent_workdir(repo_key, agent_type, issue_id or "", pr_number)
        import shutil as _shutil
        for _sub in (".skills", ".project-info", ".knowledge", ".org-context", "attachments"):
            _p = os.path.join(ws, _sub)
            try:
                if os.path.isdir(_p):
                    _shutil.rmtree(_p, ignore_errors=True)
            except Exception:
                pass
        from src.domains.runtime.engine import repogit
        _num = repogit.issue_num_from(issue_id or "")
        _pr = _numeric_value(pr_number)
        if _num:
            _token = ""
            try:
                from src.kernel.repo import Repo
                _token = Repo(repo_key).bot_token
            except Exception:
                pass
            repogit.remove_issue_worktree_if_pushed(repo_key, agent_type, _num,
                                                    token=_token, task_id=task_id,
                                                    pr_number=_pr)
            # Issue #242: 清理关联仓库 worktree（coding agent 多仓库）
            # 关联 worktree 路径由 repogit.issue_dir_for(repo_key, "coding", issue_num) 推导，
            # 通过查询场景 linked_repos 获取关联仓库列表（与初始化路径对称）
            if agent_type == "coding":
                try:
                    _linked_repos = _read_scene_linked_repos(repo_key, issue_id)
                    for lr in (_linked_repos or []):
                        if not isinstance(lr, dict):
                            continue
                        _lrk = lr.get("repo_key") or ""
                        if _lrk:
                            repogit.remove_issue_worktree_if_pushed(
                                _lrk, "coding", _num, token=_token, task_id=task_id,
                                pr_number=_pr)
                except Exception as _le:
                    log.warning(f"direct linked worktree cleanup failed: {_le}")
        elif _pr:
            # Issue #3375：issue-less PR 无 Issue 号 → 清理 prs/<pr>/<agent> 工位
            _token = ""
            try:
                from src.kernel.repo import Repo
                _token = Repo(repo_key).bot_token
            except Exception:
                pass
            repogit.cleanup_pr_worktree(repo_key, agent_type, _pr,
                                        token=_token, task_id=task_id,
                                        reason="direct_terminal")
        # 连空 ws 目录一起删（non-git agent 删完物化文件后为空；git agent 的 worktree 已被整目录删掉）
        if os.path.isdir(ws) and not os.listdir(ws):
            _shutil.rmtree(ws, ignore_errors=True)
    except Exception as e:
        log.warning(f"direct workdir cleanup failed for {repo_key}/{agent_type}: {e}")



def _extract_deploy_url(result_text: str) -> str:
    """Issue #468/#482: 从 result_text 提取并校验部署 URL（双登记路径共享）。

    提取策略：结构化优先（artifacts / issue_summary 中的 `deploy_url: <url>` 条目），
    回落全文完整 URL 正则（保留资源路径不截断）。
    校验 http(s) 前缀 + 长度 ≤512；未命中/拒绝返回空串。
    """
    text = (result_text or "").strip()
    if not text:
        return ""
    url = ""
    # ① 结构化优先：result_text 为 JSON 时，在 artifacts / issue_summary 中找 deploy_url: 条目
    try:
        _parsed = json.loads(text)
        if isinstance(_parsed, dict):
            for _key in ("artifacts", "issue_summary"):
                _val = _parsed.get(_key)
                _candidates = [str(x) for x in _val] if isinstance(_val, list) else ([_val] if isinstance(_val, str) else [])
                for _cand in _candidates:
                    _m = re.search(r"deploy_url:\s*(https?://\S+)", _cand)
                    if _m:
                        url = _m.group(1)
                        break
                if url:
                    break
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    # ② 回落：全文完整 URL 正则（保留资源路径，不截断）
    if not url:
        _urls = re.findall(r'https?://[^\s"\'\)\]，。]+', text)
        if _urls:
            url = _urls[0]
    url = (url or "").strip().rstrip('.,;')
    # ③ 校验：http(s) 前缀 + 长度 ≤512（沿用 #446 规则）
    if not url or not url.lower().startswith(("http://", "https://")) or len(url) > 512:
        return ""
    return url


def register_sre_deploy_url(repo_key: str, result_text: str) -> str:
    """Issue #468: SRE 完成后从 result_text 提取部署 URL 登记到 managed_repos.deploy_url。

    直连 _execute_agent_inner 与远程 worker complete_task() 两条收尾路径统一调用。
    提取校验逻辑见 _extract_deploy_url；成功打日志并返回登记到的 URL；
    未登记（无 URL / 校验拒绝 / repo 不存在）返回空串。
    """
    url = _extract_deploy_url(result_text)
    if not url:
        return ""
    # P3-5a：managed_repos 是 mgmt 基表，runtime 进程写入走 mgmt lib + 幂等意图
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_sru
    _mg_sru = _mgmt_lib_sru(foreign_only=True)
    if _mg_sru is not None:
        try:
            import hashlib as _hl_sru
            from src.kernel import cross_write as _xw_sru
            _out_sru: dict = {}

            def _apply_sru() -> None:
                _out_sru["changed"] = _mg_sru.set_repo_fields(repo_key, {"deploy_url": url})

            _key_sru = _xw_sru.unique_key(
                f"repo-deploy-url:{repo_key}:"
                f"{_hl_sru.sha1(url.encode('utf-8')).hexdigest()[:12]}")
            _res_sru = _xw_sru.submit(
                "mgmt", "repo_field_update", _key_sru,
                {"repo_key": repo_key, "fields": {"deploy_url": url}}, _apply_sru)
            if _res_sru.get("status") == "failed":
                log.warning(f"SRE deploy_url register queued for retry: {_res_sru.get('error')}")
                return ""
            if int(_out_sru.get("changed") or 0) > 0:
                log.info(f"SRE deploy_url auto-registered: {url} for {repo_key}")
                return url
            return ""
        except Exception as _e:
            log.warning(f"SRE deploy_url register via lib failed, fallback to owner primitive: {_e}")
    # 登记（repo 不存在时 rowcount=0，不写库）；写归属 mgmt，runtime 不留 SQL
    try:
        from src.domains.mgmt import public as _mgmt_public_sru
        if _mgmt_public_sru.set_repo_deploy_url_any(url, repo_key) > 0:
            log.info(f"SRE deploy_url auto-registered: {url} for {repo_key}")
            return url
    except Exception as _e:
        log.warning(f"SRE deploy_url extraction failed: {_e}")
    return ""


def register_scene_deploy_url(repo_key: str, issue_id: str, result_text: str) -> str:
    """Issue #482: SRE 完成后把部署 URL 登记到需求绑定场景的 devops_pipeline_scene.deploy_url。

    与 register_sre_deploy_url（仓库级，#468）并列，双收尾路径统一调用：
    - 场景定位：get_issue_scene 读 issue 绑定 scene_id（Issue 级快照），
      仅更新该绑定场景（scene_id+repo_key+is_active=1），无绑定跳过不报错；
    - 提取校验：复用 _extract_deploy_url；
    - UPDATE 幂等覆盖（与手动 PUT /api/scenes/{scene_id}/deploy-url 同语义，后写为准）；
    - 登记失败仅记日志，不影响任务收尾主流程；未登记返回空串。
    """
    scene_id = ""
    try:
        from src.api.session_store import get_issue_scene
        scene_id, _ = get_issue_scene(repo_key, issue_id)
    except Exception as _e:
        log.warning(f"scene deploy_url register: resolve issue scene failed: {_e}")
        return ""
    if not scene_id:
        return ""
    url = _extract_deploy_url(result_text)
    if not url:
        return ""
    # P3-4b：场景表是 mgmt 基表，runtime 进程写入走 mgmt lib + 幂等意图；
    # lib 不可用（开关未开/DSN 未配）时回落原本地 SQL，行为与原路径一致。
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_sdu
    _mg_sdu = _mgmt_lib_sdu(foreign_only=True)
    if _mg_sdu is not None:
        try:
            import hashlib as _hl_sdu
            from src.kernel import cross_write as _xw_sdu
            _out_sdu: dict = {}

            def _apply_sdu() -> None:
                _out_sdu["changed"] = _mg_sdu.set_scene_deploy_url(
                    url, scene_id=scene_id, repo_key=repo_key, require_active=True)

            _key_sdu = _xw_sdu.unique_key(
                f"scene-deploy-url:{scene_id}:{repo_key}:"
                f"{_hl_sdu.sha1(url.encode('utf-8')).hexdigest()[:12]}")
            _res_sdu = _xw_sdu.submit(
                "mgmt", "scene_deploy_url", _key_sdu,
                {"url": url, "scene_id": scene_id, "repo_key": repo_key}, _apply_sdu)
            if _res_sdu.get("status") == "failed":
                log.warning(f"scene deploy_url register queued for retry: {_res_sdu.get('error')}")
                return ""
            if int(_out_sdu.get("changed") or 0) > 0:
                log.info(f"scene deploy_url auto-registered: {url} for scene {scene_id} ({repo_key})")
                return url
            return ""
        except Exception as _e:
            log.warning(f"scene deploy_url register via lib failed, fallback to owner primitive: {_e}")
    try:
        from src.domains.mgmt import public as _mgmt_public_sdu
        # 只在用场景行（is_active=1）登记：口径与原 SQL 逐字一致，行数为 0 即未登记
        if _mgmt_public_sdu.set_scene_deploy_url_any(url, scene_id, repo_key) > 0:
            log.info(f"scene deploy_url auto-registered: {url} for scene {scene_id} ({repo_key})")
            return url
    except Exception as _e:
        log.warning(f"scene deploy_url register failed: {_e}")
    return ""


# ===== Issue #1545: agent 产出回帖策略（阻止引擎报错文本外泄到 Issue/PR） =====
_ERROR_TEXT_PATTERNS = (
    "model not found", "model_not_found", "traceback (most recent call last)",
    "econnrefused", "etimedout", "rate limit", "quota exceeded",
    "sockettimeout", "upstream", "bad gateway", "service unavailable",
)
_RESULT_POST_POLICY_WARNED = False


def _looks_like_error_text(text: str) -> bool:
    """Issue #1545 B1：判断文本是否为引擎/上游报错文本（固定规则集，不得增删）。"""
    t = text or ""
    lower = t.lower()
    if re.search(r"http\s*[45]\d\d", t, re.IGNORECASE):
        return True
    if any(p in lower for p in _ERROR_TEXT_PATTERNS):
        return True
    if t.lstrip().startswith("\u274c"):
        return True
    if "exit_code=" in lower:
        return True
    if "http 401" in lower or "http 403" in lower:
        return True
    return False


def _result_post_policy() -> str:
    """Issue #1545 B2：读取 GRAPE_RESULT_POST_POLICY（strict 默认 / clean / off）。

    非法值回落 strict，进程内只告警一次；有效值不缓存，便于运行时与测试切换。
    """
    global _RESULT_POST_POLICY_WARNED
    raw = (os.environ.get("GRAPE_RESULT_POST_POLICY") or "").strip().lower()
    if raw in ("strict", "clean", "off"):
        return raw
    if raw and not _RESULT_POST_POLICY_WARNED:
        log.warning(f"invalid GRAPE_RESULT_POST_POLICY={raw!r}, fallback to strict")
        _RESULT_POST_POLICY_WARNED = True
    return "strict"


def _parse_task_errors(raw):
    """把 agent_tasks.errors 原始值解析为列表（兼容历史纯字符串）。"""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return [str(raw)]
    if isinstance(parsed, list):
        return parsed
    return [parsed]


def _locate_task_errors_row(c, task_id, seq, repo_key, issue_ident):
    """定位要追加留痕的 agent_tasks 行 → (where_col, where_val, existing_records)。

    无行时返回 ("", None, None)。优先级：task_id → event_seq → repo_key+issue 兜底。
    Issue #4065：从 `_record_post_suppressed` 提取，供跳过/卡片兜底留痕共用同一套定位。
    """
    if task_id:
        c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
        if row:
            return ("id", task_id, _parse_task_errors(row[0]))
    elif seq is not None:
        c.execute(
            "SELECT errors FROM agent_tasks WHERE event_seq=? "
            "ORDER BY created_at DESC LIMIT 1", (seq,))
        row = c.fetchone()
        if row:
            return ("event_seq", seq, _parse_task_errors(row[0]))
    else:
        _issue_num = str(issue_ident or "").lstrip("#")
        c.execute(
            "SELECT id, errors FROM agent_tasks WHERE repo_key=? AND "
            "(issue_id=? OR issue_id=? OR issue_id LIKE ?) "
            "ORDER BY created_at DESC LIMIT 1",
            (repo_key or "", str(issue_ident or ""), _issue_num, f"%{_issue_num}%"))
        row = c.fetchone()
        if row:
            return ("id", row[0], _parse_task_errors(row[1]))
    return ("", None, None)


def _record_post_suppressed(task_id, seq, repo_key, issue_number, agent_type, reason, raw_text):
    """Issue #1545 C1/C2：把一次结果回帖抑制留痕写入 agent_tasks.errors。

    复用既有 errors JSON 去重追加通路，不新增列。幂等键 = 同 issue + raw_text 前 200 字；
    DB 异常只告警，绝不影响任务终态与主流程。
    """
    try:
        _rec = {
            "error_code": "RESULT_POST_SUPPRESSED",
            "policy": _result_post_policy(),
            "reason": reason,
            "agent_type": agent_type or "",
            "issue_number": str(issue_number or ""),
            "raw_text": (raw_text or "")[:500],
            "at": datetime.now(timezone.utc).isoformat(),
        }
        _idem_key = (raw_text or "")[:200]
        _where_col = ""
        _where_val = None
        _existing = None
        with db_lock:
            c = _rt_db.cursor()
            _where_col, _where_val, _existing = _locate_task_errors_row(
                c, task_id, seq, repo_key, issue_number)
            if _where_col and _existing is not None:
                for e in _existing:
                    if (isinstance(e, dict) and e.get("error_code") == "RESULT_POST_SUPPRESSED"
                            and (e.get("raw_text") or "")[:200] == _idem_key
                            and str(e.get("issue_number") or "") == _rec["issue_number"]):
                        return
                _existing = [e for e in _existing if str(e).strip()]
                _existing.append(_rec)
                if len(_existing) > 5:
                    _existing = _existing[:1] + _existing[1:][-4:]
                c.execute(f"UPDATE agent_tasks SET errors=? WHERE {_where_col}=?",
                          (json.dumps(_existing, ensure_ascii=False), _where_val))
                _rt_db.commit()
                return
        log.warning(f"record_post_suppressed: no task row for {repo_key}#{issue_number}")
    except Exception as e:
        log.warning(f"record_post_suppressed failed: {e}")


def _append_task_error_record(record, task_id, seq, repo_key, issue_ident, idem_key) -> bool:
    """幂等追加一条结构化留痕到 agent_tasks.errors（Issue #4065 通用通路）。

    幂等键 = (error_code, idem_key)；5 条上限 + 首条保护式（同 UC7-3 家族）。
    DB 异常只告警，不影响任务终态与主流程。返回是否成功写入。
    """
    if not task_id and seq is None:
        # 无任务上下文（系统通知/子任务汇总等）：没有可挂靠的任务行，不追加留痕也不查库
        return False
    try:
        with db_lock:
            c = _rt_db.cursor()
            _col, _val, _existing = _locate_task_errors_row(c, task_id, seq, repo_key, issue_ident)
            if not _col or _existing is None:
                log.warning(f"task_error_record: no task row for {repo_key}#{issue_ident} "
                            f"({record.get('error_code')})")
                return False
            for e in _existing:
                if (isinstance(e, dict) and e.get("error_code") == record["error_code"]
                        and str(e.get("idem_key") or "") == str(idem_key or "")):
                    return False
            _rec = dict(record)
            _rec["idem_key"] = str(idem_key or "")
            _existing = [e for e in _existing if str(e).strip()]
            _existing.append(_rec)
            if len(_existing) > 5:
                _existing = _existing[:1] + _existing[1:][-4:]
            c.execute(f"UPDATE agent_tasks SET errors=? WHERE {_col}=?",
                      (json.dumps(_existing, ensure_ascii=False), _val))
            _rt_db.commit()
            return True
    except Exception as e:
        log.warning(f"task_error_record failed ({record.get('error_code')}): {e}")
        return False


def _record_result_comment_skipped(reason, repo_key, issue_ident, agent_type, task_id, seq):
    """Issue #4065：非数字 ident 跳过结果回帖 → 结构化记录 + 指标，零远程请求。

    行格式对齐生产检索口径：`RESULT_COMMENT_SKIPPED reason=<enum> ident=<ident> repo=<rk> task_id=<id>`。
    """
    _rk = repo_key or ""
    _ident = str(issue_ident or "")
    _reason = _comment_metrics.observe_skipped(reason, _rk)
    log.warning(f"RESULT_COMMENT_SKIPPED reason={_reason} ident={_ident} repo={_rk} "
                f"task_id={task_id or '-'} seq={seq if seq is not None else '-'} "
                f"agent={agent_type or '-'}")
    _append_task_error_record(
        {"error_code": "RESULT_COMMENT_SKIPPED", "reason": _reason,
         "issue_ident": _ident, "repo_key": _rk, "agent_type": agent_type or "",
         "at": datetime.now(timezone.utc).isoformat()},
        task_id, seq, _rk, _ident, idem_key=f"skip:{_reason}:{_ident}")


def _record_result_card_fallback(conclusion, repo_key, issue_ident, agent_type, task_id, seq,
                                 reason="no_deliverable_issue_number", detail="",
                                 event_seq=None):
    """Issue #4065/#6026：评论无法投递时把结果落卡片/事件流（留痕可读）。

    结果正文本身已由 `update_event_complete(result=...)` 写入 events.result；
    这里补一条任务级留痕（结论截断 500 字 + 失败原因 + 事件链接），任务中心/
    事件流可直接看到「结果去哪了」。Issue #6026 起，上游投递失败（含账号安全
    策略拦截）也走此兜底，不再只打一行 WARNING 丢掉结论。
    """
    _rk = repo_key or ""
    _ident = str(issue_ident or "")
    _event_seq = event_seq if event_seq not in (None, "") else seq
    log.warning(f"RESULT_CARD_FALLBACK ident={_ident} repo={_rk} task_id={task_id or '-'} "
                f"reason={reason} agent={agent_type or '-'}")
    _rec = {"error_code": "RESULT_CARD_FALLBACK", "reason": reason,
            "issue_ident": _ident, "repo_key": _rk, "agent_type": agent_type or "",
            "conclusion": (conclusion or "")[:500],
            "at": datetime.now(timezone.utc).isoformat()}
    if detail:
        _rec["detail"] = str(detail)[:500]
    if _event_seq not in (None, ""):
        _rec["event_seq"] = _event_seq
        # 深链必须复用仓库唯一约定 handoff_guard.event_detail_url()：
        # /app/<owner>/<repo>/#event/<seq>。裸 hash 会被登录/仓库上下文吞掉落到首页。
        try:
            from src.domains.runtime.handoff_guard import event_detail_url
            _url = event_detail_url({"event_seq": _event_seq, "repo_key": _rk})
            if _url:
                _rec["event_url"] = _url
        except Exception as _ue:  # noqa: BLE001 - 链接缺失不影响结论留痕
            log.debug(f"RESULT_CARD_FALLBACK event_url skipped: {_ue}")
    _append_task_error_record(
        _rec, task_id, seq, _rk, _ident,
        idem_key=f"fallback:{reason}:{_ident}:{_event_seq or ''}")


def _task_real_issue_number(task_id, seq, repo_key) -> str:
    """Issue #4065 双保险：从任务/事件记录解析**可回帖的真实** issue_number。

    合成键任务（`autopilot-<字母>`）本身不是 issue 号；但同一条记录的事件 payload
    往往带着真实号（`issue_number` / `issue.number` / `number`）。取第一个可投递候选，
    使「有真实号就凭真实号回帖」不依赖调用方有没有改签名。
    解析失败/无候选一律返回 ""（交由上层走卡片/事件流兜底）。
    """
    _evt_seq = 0
    _row = None
    try:
        with db_lock:
            c = _rt_db.cursor()
            if task_id:
                c.execute("SELECT event_seq FROM agent_tasks WHERE id=?", (task_id,))
                _trow = c.fetchone()
                if _trow and _trow[0]:
                    _evt_seq = int(_trow[0])
            elif seq is not None:
                c.execute("SELECT event_seq FROM agent_tasks WHERE event_seq=? "
                          "ORDER BY created_at DESC LIMIT 1", (seq,))
                _trow = c.fetchone()
                if _trow and _trow[0]:
                    _evt_seq = int(_trow[0])
            if not _evt_seq and seq is not None:
                _evt_seq = int(seq)
            if not _evt_seq:
                return ""
            c = db.cursor()
            c.execute("SELECT issue_id, payload FROM events WHERE seq=?", (_evt_seq,))
            _row = c.fetchone()
    except Exception as e:
        log.warning(f"resolve real issue number failed (task={task_id} seq={seq}): {e}")
        return ""
    if not _row:
        return ""
    _cands = [_row[0]]
    try:
        _pl = json.loads(_row[1] or "{}")
    except (json.JSONDecodeError, TypeError):
        _pl = {}
    if isinstance(_pl, dict):
        _cands.append(_pl.get("issue_number"))
        _issue = _pl.get("issue")
        if isinstance(_issue, dict):
            _cands.append(_issue.get("number"))
        _cands.append(_pl.get("number"))
    _provider = _provider_of_repo_key(repo_key)
    for _cand in _cands:
        _ident = deliverable_comment_ident(_cand, _provider)
        if _ident:
            return _ident
    return ""


def _attach_test_evidence_section(text: str, parsed, agent_type: str) -> str:
    """Issue #4419：若结构化产出携带 test_evidence，则追加同源统计段。

    PR / QA 报告都从同一证据记录渲染，audience 只影响标题标签；无证据或解析
    失败时原样返回，不猜测数字。
    """
    if not isinstance(parsed, dict) or not parsed.get("test_evidence"):
        return text
    try:
        from src.domains.runtime.engine.test_evidence import (
            merge_report_section, render_report_section,
        )
    except Exception as _e:  # noqa: BLE001
        log.debug(f"test evidence section unavailable: {_e}")
        return text
    audience = "qa" if str(agent_type or "").lower().startswith("qa") else "pr"
    section = render_report_section(
        parsed.get("test_evidence"),
        audience=audience,
        counterpart=parsed.get("counterpart_test_evidence"),
    )
    return merge_report_section(text, section)


def _apply_agent_result_policy(result_text: str, structured_conclusion: str, plain_text: str,
                               task_id, seq, repo_key, issue_number, agent_type):
    """Issue #1545 A3/B3：对 agent 产出套用回帖策略。

    返回应当发布的文本；返回空串表示抑制（已留痕）。仅 agent_result=True 时调用。
    """
    _policy = _result_post_policy()
    if _policy == "off":
        # 修复（2026-11-09）：off 的语义是「关闭抑制、恢复照贴」，原实现记录 policy_off 后
        # 返回空串＝照样全量抑制，与开关含义相反（QA 复核发现）。
        return structured_conclusion or (plain_text or "")[:3000]
    if _policy == "strict" and not structured_conclusion:
        _record_post_suppressed(task_id, seq, repo_key, issue_number, agent_type,
                                "strict_no_conclusion", result_text)
        log.info(f"Exec agent: suppress result comment by policy=strict (no structured conclusion) "
                 f"({repo_key}#{issue_number})")
        return ""
    if _policy == "clean" and not structured_conclusion and _looks_like_error_text(plain_text):
        _record_post_suppressed(task_id, seq, repo_key, issue_number, agent_type,
                                "clean_error_text", result_text)
        log.info(f"Exec agent: suppress result comment by policy=clean (error text) "
                 f"({repo_key}#{issue_number})")
        return ""
    # Issue #1545 B3：无结构化 conclusion 时沿用既有 3000 字截断，避免长正文整段外发。
    return structured_conclusion or (plain_text or "")[:3000]


# 同步工具把回执写进同一个 Issue 时正文不带 `[X Agent]` 署名；只认署名的查重会
# 把它当成「agent 没发过评论」，同一结果于是再补发一条。回执是 Issue 级记录，
# 同一 Issue 的后续运行也会看到它，因此只认本任务开始之后写的那条，否则下一次
# 运行的结论会被上一次的回执误判成「已发」而丢掉。
_AGENT_SYNC_ACK_MARKER = "<!-- grape-sync:ack:"


def _iso_ts(raw) -> "float | None":
    if not raw:
        return None
    try:
        _dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if _dt.tzinfo is None:
            _dt = _dt.replace(tzinfo=timezone.utc)
        return _dt.timestamp()
    except Exception:
        return None


def _task_started_ts(task_id) -> "float | None":
    if not task_id:
        return None
    try:
        with db_lock:
            c = _rt_db.cursor()
            c.execute("SELECT started_at FROM agent_tasks WHERE id=?", (task_id,))
            _row = c.fetchone()
        return _iso_ts(_row[0]) if _row else None
    except Exception:
        return None


def _agent_already_posted_comment(comment, agent_type: str, task_start_ts=None) -> bool:
    """已有评论是否出自本次 agent：署名标签，或本任务运行期间的同步工具回执。"""
    _body = ((comment.get("body") if isinstance(comment, dict) else comment) or "").lower()
    if not _body:
        return False
    if agent_type and agent_type.lower() in _body and "agent]" in _body:
        return True
    if _AGENT_SYNC_ACK_MARKER in _body:
        _ts = _iso_ts(comment.get("created_at") or comment.get("createdAt")) \
            if isinstance(comment, dict) else None
        return _ts is not None and task_start_ts is not None and _ts >= task_start_ts
    return False


def _report_slot_key_for_event(repo_key: str, seq) -> str:
    """Issue #7179：事件 payload 上的报告单槽键（a2a 派发键）；无则空串。"""
    try:
        _seq = int(seq or 0)
    except (TypeError, ValueError):
        _seq = 0
    if not (repo_key and _seq):
        return ""
    try:
        from src.api.event_store import find_event_by_seq
        ev = find_event_by_seq(repo_key, _seq) or {}
        raw = ev.get("payload")
        if isinstance(raw, str):
            payload = json.loads(raw or "{}")
        else:
            payload = raw or {}
        if not isinstance(payload, dict):
            return ""
        from src.domains.runtime.a2a_event_dispatch_dedupe import (
            DISPATCH_KEY_PAYLOAD_FIELD)
        return str(payload.get(DISPATCH_KEY_PAYLOAD_FIELD) or "").strip()
    except Exception as _e:  # noqa: BLE001 - 报告兜底失败不阻断回帖
        log.debug(f"report slot key resolve failed seq={seq}: {_e}")
        return ""


def _begin_report_slot(comment: str, repo_key: str, seq, scope: str, number) -> tuple:
    """Issue #7179：系统回帖前抢占报告单槽并附 marker。

    返回 ``(comment, slot)``；``slot`` 为 ``{}`` 表示无槽位。命中已发布返回
    ``slot={"skip": True}``（不重复回帖）；正在发布返回 ``slot={"busy": True}``。
    """
    _key = _report_slot_key_for_event(repo_key, seq)
    if not _key:
        return comment, {}
    try:
        from src.domains.runtime.report_slot_merge import (
            attach_report_marker, claim_report_slot,
        )
        _kind, _info = claim_report_slot(
            repo_key, _key, comment_scope=scope, target_number=number)
        if _kind == "published":
            return comment, {"key": _key, "skip": True, "info": _info or {}}
        if _kind == "in_progress":
            return comment, {"key": _key, "busy": True, "info": _info or {}}
        if _kind != "claimed":
            return comment, {}
        return attach_report_marker(comment, _key), {"key": _key, "claimed": True}
    except Exception as _e:  # noqa: BLE001
        log.warning(f"report slot precheck failed seq={seq}: {_e}")
        return comment, {}


def _bind_report_slot_from_resp(repo_key: str, slot: dict, resp, scope: str, number) -> None:
    if not isinstance(slot, dict) or not slot.get("claimed"):
        return
    try:
        from src.kernel.outbound_ledger import extract_content_id
        from src.domains.runtime.report_slot_merge import bind_report_slot
        _cid = extract_content_id(resp, "issue_comment") if isinstance(resp, dict) else ""
        if _cid:
            bind_report_slot(repo_key, slot.get("key", ""), _cid,
                             comment_scope=scope, target_number=number)
    except Exception as _e:  # noqa: BLE001
        log.warning(f"report slot bind failed key={slot.get('key')}: {_e}")


def _release_report_slot_for(repo_key: str, slot: dict) -> None:
    if not isinstance(slot, dict) or not slot.get("claimed"):
        return
    try:
        from src.domains.runtime.report_slot_merge import release_report_slot
        release_report_slot(repo_key, slot.get("key", ""))
    except Exception as _e:  # noqa: BLE001
        log.debug(f"report slot release failed key={slot.get('key')}: {_e}")


def _post_result_to_issue(repository: str, issue_number, result_text: str, bot_token: str, agent_type: str,
                          repo_key: str = "", *, agent_result: bool = False, task_id: str = "", seq=None):
    """Agent 执行完成后，将结果作为评论发回 VCS Issue。

    根据 repo_key provider 分流 GitHub/GitCode。
    方案 B：先 GET Issue 评论列表，若已有 agent 发的评论则跳过系统回帖，
    避免与 agent 自己发的评论重复（"一鱼两吃"问题）。
    agent 忘了发评论时系统补发，保证 Issue 不会静悄悄。

    Issue #1545：`agent_result` 区分「agent 产出」（True，套用回帖策略，
    阻止引擎/上游报错文本外泄）与「系统通知」（False，行为不变——D29/S49
    卡驱动语义，缺省 False 保持 weekly-08 原线调用形态兼容）。
    """
    if not repository or not issue_number or not bot_token:
        return
    # 跳过场景推荐结果（借 VOD 身份做的推荐，非真正工作产出，不应发到 Issue）
    try:
        import json as _json
        _parsed = _json.loads(result_text)
        if isinstance(_parsed, dict) and _parsed.get("scene_id") and _parsed.get("reason") and not _parsed.get("conclusion"):
            log.info(f"Skip posting scene recommendation result to issue {issue_number}")
            return
    except Exception:
        pass
    # 过滤：优先提取结构化 conclusion，避免思考过程/JSON 块泄漏到 Issue 评论
    _conclusion = ""
    _parsed_out = None
    try:
        from src.api.event_store import parse_agent_output_json
        _parsed_out = parse_agent_output_json(result_text)
        _parsed = _parsed_out
        if _parsed and _parsed.get("conclusion"):
            _conclusion = _parsed["conclusion"]
    except Exception:
        pass
    _structured_conclusion = _conclusion
    _plain_text = ""
    # conclusion 提取失败时：保留有效 result_text（纯文本），避免思考过程/JSON 块泄漏到 Issue 评论；
    # result_text 为空或纯 JSON 时无内容可发，直接跳过回帖（Issue #679：不发占位文案）
    if not _conclusion:
        _stripped = (result_text or "").replace("<!-- grape-auto-comment -->", "").strip()
        if _stripped and not _stripped.startswith("{") and not _stripped.startswith("["):
            _plain_text = _stripped
            _conclusion = _stripped[:3000]
        else:
            if agent_result and (result_text or "").strip():
                _record_post_suppressed(task_id, seq, repo_key, issue_number, agent_type,
                                        "no_conclusion", result_text)
            log.info(f"Exec agent: skip system comment, no conclusion or valid text to post to {repository}/issues/{issue_number}")
            return
    # Issue #4065：投递前 ident 归一一律按 provider 判定，非数字 ident（autopilot-*/pr_*/IK* 于
    # 数字平台）绝不落远程 400；有真实号（任务记录/事件 payload）则凭真实号回帖（双保险）。
    _rk = repo_key or repository
    _deliver_ident = deliverable_comment_ident(issue_number, _provider_of_repo_key(_rk))
    if not _deliver_ident:
        _real_num = _task_real_issue_number(task_id, seq, _rk)
        if _real_num:
            log.info(f"Exec agent: resolved real issue number {_real_num} for ident "
                     f"'{issue_number}' ({_rk}); posting to the real issue")
            _deliver_ident = _real_num
    if not _deliver_ident:
        # 无有效号 → 结果不落评论，落卡片/事件流（结构化留痕，看板/任务中心可读）
        _record_result_comment_skipped("non_numeric_ident", _rk, issue_number, agent_type,
                                       task_id, seq)
        _record_result_card_fallback(_conclusion, _rk, issue_number, agent_type, task_id, seq)
        return False
    if agent_result:
        _conclusion = _apply_agent_result_policy(
            result_text, _structured_conclusion, _plain_text,
            task_id, seq, repo_key, issue_number, agent_type)
        if not _conclusion:
            return False

    # D29/S49：评论投递统一走卡驱动（gitcode/github/gitee/gitlab 同路径）
    _report_slot = {}  # 状态契约 #7688：异常兜底读不到时按无槽位处理，不用 locals()
    try:
        # 先查 Issue 已有评论，若已有 agent 评论则跳过（方案 B）
        _existing = _list_issue_comments_card(repo_key, repository, _deliver_ident, bot_token)
        _task_start_ts = _task_started_ts(task_id)
        for _c in _existing:
            if _agent_already_posted_comment(_c, agent_type, _task_start_ts):
                log.info(f"Exec agent: skip system comment, agent already posted to {repository}/issues/{_deliver_ident}")
                _comment_metrics.observe_delivered(_rk)
                return True
        # agent 没发评论，系统补发（只发 conclusion，不发原始 result_text）
        _comment = f"[{agent_type.upper()} Agent] {_conclusion}"
        _comment = _attach_test_evidence_section(_comment, _parsed_out, agent_type)
        _comment += "\n<!-- grape-auto-comment -->"
        # Issue #7179：同一 a2a 派发键的报告按 marker 单槽合并（并发只落一条）。
        _comment, _report_slot = _begin_report_slot(
            _comment, _rk, seq, "issues", _deliver_ident)
        if _report_slot.get("skip"):
            log.info(f"Exec agent: report slot already published, skip duplicate "
                     f"comment to {repository}/issues/{_deliver_ident}")
            _comment_metrics.observe_delivered(_rk)
            return True
        if _report_slot.get("busy"):
            log.info(f"Exec agent: report slot publishing in progress, skip duplicate "
                     f"comment to {repository}/issues/{_deliver_ident}")
            return False
        _posted = _post_issue_comment_ledgered(
            repository, _deliver_ident, _comment, bot_token, repo_key=repo_key,
            on_posted=(lambda _r: _bind_report_slot_from_resp(
                _rk, _report_slot, _r, "issues", _deliver_ident))
            if _report_slot.get("claimed") else None)
        if not _posted:
            # 底层再次归一失败（纵深防御）→ 同样落卡片/事件流，不留半截
            _release_report_slot_for(_rk, _report_slot)
            _record_result_card_fallback(_conclusion, _rk, issue_number, agent_type, task_id, seq)
            return False
        _comment_metrics.observe_delivered(_rk)
        log.info(f"Exec agent: posted system comment (agent did not post) to {repository}/issues/{_deliver_ident}")
        return True
    except Exception as e:
        log.warning(f"Exec agent: failed to post result comment: {e}")
        try:
            _release_report_slot_for(_rk, _report_slot or {})
        except Exception:
            pass
        # Issue #4065：失败不再只有一条 WARNING——reason 枚举指标 + 连续失败达阈值告警
        _fail = _comment_metrics.observe_failure(
            _comment_metrics.classify_failure(e), _rk)
        if _fail["alert"]:
            log.error(f"RESULT_COMMENT_ALERT consecutive={_fail['consecutive']} "
                      f"threshold={_fail['threshold']} reason={_fail['reason']} repo={_rk} "
                      f"ident={issue_number} task_id={task_id or '-'} detail={e}")
        # Issue #6026：主身份/机器人身份皆投递失败 → 结论落平台内可见记录并给事件链接，
        # 不再静默丢结论（详情页可读结论 + 失败原因 + 动作）。
        _fb_reason = "post_failed"
        try:
            from src.kernel.account_security import is_account_security_blocked
            if is_account_security_blocked(None, str(e)):
                _fb_reason = "account_security_blocked"
        except Exception:
            pass
        _record_result_card_fallback(
            _conclusion, _rk, issue_number, agent_type, task_id, seq,
            reason=_fb_reason, detail=str(e)[:500], event_seq=seq)
        return False


def _post_subtask_completion_to_parent(repository: str, sub_issue_num: str, parent_issue_num: str,
                                        result_text: str, bot_token: str, repo_key: str = ""):
    """子任务完成后，在父 Issue 评论登记完成情况。"""
    try:
        from src.api.event_store import parse_agent_output_json
        _out = parse_agent_output_json(result_text)
        _summary = (_out.get("conclusion", "") if _out else "") or result_text[:200]
        _comment = f"### \u5b50\u4efb\u52a1 #{sub_issue_num} \u5df2\u5b8c\u6210\n\n{_summary}\n\n---\n\u5b50\u4efb\u52a1\u6d41\u6c34\u7ebf\u5df2\u5168\u90e8\u5b8c\u6210\u3002"
        _comment += "\n<!-- grape-auto-comment -->"
        # D29/S49：父 issue 回帖唯一走卡驱动（github/gitcode/gitee/gitlab 同路径）
        _post_issue_comment_ledgered(repository, parent_issue_num, _comment, bot_token,
                                      repo_key=repo_key)
        log.info(f"Subtask #{sub_issue_num} completion posted to parent #{parent_issue_num}")
    except Exception as e:
        log.warning(f"Post subtask completion failed: {e}")


def _post_all_subtasks_done(repository: str, parent_issue_num: str, subtasks: list, bot_token: str,
                            repo_key: str = ""):
    """所有子任务完成后，在父 Issue 发汇总报告。"""
    try:
        _lines = [f"### \u5168\u90e8\u5b50\u4efb\u52a1\u5df2\u5b8c\u6210\n"]
        for s in subtasks:
            _sid = s.get("issue_id", "?")
            _stage = s.get("stage", "?")
            _status = "\u2705" if _stage == "done" else "\u274c"
            _lines.append(f"- {_status} {_sid} ({_stage})")
        _lines.append(f"\n\u7236\u4efb\u52a1 #{parent_issue_num} \u7684\u6240\u6709\u5b50\u4efb\u52a1\u5df2\u5b8c\u6210\u3002")
        _comment = "\n".join(_lines)
        _comment += "\n<!-- grape-auto-comment -->"
        # D29/S49：父 issue 回帖唯一走卡驱动（github/gitcode/gitee/gitlab 同路径）
        _post_issue_comment_ledgered(repository, parent_issue_num, _comment, bot_token,
                                      repo_key=repo_key)
        log.info(f"All subtasks done summary posted to parent #{parent_issue_num}")
    except Exception as e:
        log.warning(f"Post all subtasks done failed: {e}")


def _post_result_to_issue_from_exec_done(repository, issue_id, result_text, repo_gitcode_token,
                                         agent_type, repo_key, task_id, seq, evt):
    """执行完成 → 自动回帖 Issue（从 _execute_agent_inner 收尾段抽出，Issue #4065 QA R1）。

    Issue #4065 双保险接线：调用 _post_result_to_issue 必须带 task_id/seq——
    合成键任务（issue_id=autopilot-*）本身不是 issue 号，但任务/事件记录
    （events.payload）往往带真实 issue_number；不传则 _task_real_issue_number
    直接返回 ""，生产上永远解析不到真实号，结果只能落卡片/事件流兜底。
    PR 订阅的伪 issue_id（#pr_123_scene_id）不是真实 Issue，跳过 Issue 回帖。
    """
    _issue_num = _issue_num_from(issue_id)
    if not (_issue_num and repo_gitcode_token):
        return
    try:
        # 直连执行路径无结构化 agent_result：#1545 策略按无结论处理
        _post_result_to_issue(repository, _issue_num, result_text, repo_gitcode_token, agent_type, repo_key,
                              agent_result=False, task_id=task_id, seq=seq)
    except Exception as _pe:
        # R20.3.2: _post_result_to_issue 失败时 append RESULT_POST_FAILED
        log.warning(f"Exec agent: post result to issue failed: {_pe}")
        if task_id:
            try:
                with db_lock:
                    c = _rt_db.cursor()
                    c.execute("SELECT errors FROM agent_tasks WHERE id=?", (task_id,))
                    _row = c.fetchone()
                    _errs = []
                    if _row and _row[0]:
                        try:
                            _errs = json.loads(_row[0])
                            if not isinstance(_errs, list):
                                _errs = [str(_row[0])]
                        except (json.JSONDecodeError, TypeError):
                            _errs = [str(_row[0])]
                    _has_rpf = any(isinstance(e, dict) and e.get("error_code") == "RESULT_POST_FAILED" for e in _errs)
                    if not _has_rpf:
                        _errs.append({"error_code": "RESULT_POST_FAILED", "message": "result posted but issue comment failed"})
                        # 首条保护式（同 UC7-3 家族）：头部诊断不被挤掉
                        _errs = _errs[:1] + _errs[1:][-4:] if len(_errs) > 5 else _errs
                        c.execute("UPDATE agent_tasks SET errors=? WHERE id=?", (json.dumps(_errs), task_id))
                        _rt_db.commit()
            except Exception:
                pass
        # R20.3.3: 回帖失败不影响 task 状态（task 仍标记 completed）


def _post_result_to_pr(repository: str, pr_number: str, result_text: str, bot_token: str,
                        agent_type: str, repo_key: str = "", *, agent_result: bool = False,
                        task_id: str = "", seq=None):
    """PR 订阅场景：Agent 执行完成后，将结果作为评论发回 PR。

    GitCode: POST /repos/{owner}/{repo}/pulls/{pr_number}/comments
    GitHub:  POST /repos/{owner}/{repo}/issues/{pr_number}/comments（PR 共用 Issue 评论 API）

    Issue #1545：`agent_result` 区分「agent 产出」与「系统通知」，语义同 Issue 回帖
    （缺省 False = D29/S49 卡驱动旧行为，兼容 weekly-08 原线调用形态）。
    """
    if not repository or not pr_number:
        return
    _rk = repo_key or repository
    # 回帖身份：PR 评论同样必须来自 bot（路径 B 仓库的执行链 token 可能是用户 token）。
    # Issue #5981：先解析 bot 身份 token 再判空——direct 路径没有执行链 token（传 ""），
    # 旧顺序会在解析前就 return，导致兜底回帖 no-op 却被误报成功。
    try:
        from src.kernel.token_service import get_bot_identity_token
        _bot_tok_pr = get_bot_identity_token(_rk) or ""
        if _bot_tok_pr:
            bot_token = _bot_tok_pr
    except Exception as _e:  # noqa: BLE001
        log.debug(f"PR 回帖 bot 身份解析失败 ({_rk}): {_e}")
    if not bot_token:
        return
    # 提取 conclusion
    _conclusion = ""
    _parsed_out = None
    try:
        from src.api.event_store import parse_agent_output_json
        _parsed_out = parse_agent_output_json(result_text)
        _parsed = _parsed_out
        if _parsed and _parsed.get("conclusion"):
            _conclusion = _parsed["conclusion"]
    except Exception:
        pass
    _structured_conclusion = _conclusion
    _plain_text = ""
    if not _conclusion:
        # Issue #679：无 conclusion 时保留有效纯文本正文；为空或纯 JSON 时跳过发帖（不发占位文案）
        _stripped = (result_text or "").replace("<!-- grape-auto-comment -->", "").strip()
        if _stripped and not _stripped.startswith("{") and not _stripped.startswith("["):
            _plain_text = _stripped
            _conclusion = _stripped[:3000]
        else:
            if agent_result and (result_text or "").strip():
                _record_post_suppressed(task_id, seq, repo_key, pr_number, agent_type,
                                        "no_conclusion", result_text)
            log.info(f"Exec agent: skip PR comment, no conclusion to post to {repository}/pulls/{pr_number}")
            return
    if agent_result:
        _conclusion = _apply_agent_result_policy(
            result_text, _structured_conclusion, _plain_text,
            task_id, seq, repo_key, pr_number, agent_type)
        if not _conclusion:
            return
    _comment = f"[{agent_type.upper()} Agent] {_conclusion}"
    _comment = _attach_test_evidence_section(_comment, _parsed_out, agent_type)
    _comment += "\n<!-- grape-auto-comment -->"
    # Issue #6835：PR 回帖与 Issue 回帖共用同一条 URL/中文说明边界，避免平台
    # autolink 把说明文字收进 href。
    _comment = separate_bare_url_description(_comment)
    # Issue #7179：同一 a2a 派发键的报告按 marker 单槽合并（并发只落一条）。
    _comment, _report_slot = _begin_report_slot(
        _comment, _rk, seq, "pulls", pr_number)
    if _report_slot.get("skip"):
        log.info(f"Exec agent: report slot already published, skip duplicate "
                 f"comment to {repository}/pulls/{pr_number}")
        return True
    if _report_slot.get("busy"):
        log.info(f"Exec agent: report slot publishing in progress, skip duplicate "
                 f"comment to {repository}/pulls/{pr_number}")
        return False
    try:
        # D29/S49：PR 评论路径按卡派生（不比 provider 名）：
        # query_token 系（Gitee v5 家族）→ /pulls/{n}/comments；
        # gitlab 方言 → /merge_requests/{n}/notes；
        # 其余（github 系）→ PR 共用 Issue 评论 API /issues/{n}/comments
        from src.domains.runtime.vcs.api_client import create_client
        _c = create_client(_rk, bot_token)
        _card = _c._platform_card()
        if _card is not None and _card.api_auth == "query_token":
            _path = f"/repos/{_c.owner}/{_c.repo}/pulls/{pr_number}/comments"
        elif _card is not None and _card.dialect == "gitlab":
            # 子组仓库（grp/sub/proj）必须整体编码：半编码会拼出
            # /projects/grp%2Fsub/proj → 404（回帖被吞成 warning）。复用客户端同一实现。
            _path = (f"/projects/{_c._project_path}/merge_requests/{pr_number}/notes")
        else:
            _path = f"/repos/{_c.owner}/{_c.repo}/issues/{pr_number}/comments"
        _resp = _c._request("POST", _path, {"body": _comment})
        # Issue #453 台账（审查 P1-1 补漏，写点9）：qa 审查结论回帖 PR → note_hook_pr 回流对账。
        # 原先响应丢弃不入账；PR 评论与 issue 评论 ID 同值域，按 issue_comment 键记。
        try:
            _ledger_record_comment(_provider_of_repo_key(_rk),
                                   repo_key, repository, pr_number, _comment,
                                   _resp if isinstance(_resp, dict) else {})
        except Exception as _le:
            log.warning(f"outbound_ledger record (_post_result_to_pr) failed: {_le}")
        _bind_report_slot_from_resp(_rk, _report_slot,
                                    _resp if isinstance(_resp, dict) else {},
                                    "pulls", pr_number)
        log.info(f"PR-sub: posted result comment to {repository}/pulls/{pr_number}")
    except Exception as e:
        # Issue #754：GitCode 已 merged PR 评论 405（not allowed to be reviewed after being
        # merged）→ 等价留痕通道回写兜底：按关联解析（结构化信号并集 + 标题 #N、排除自身
        # 编号，与待合入扫描同口径）取唯一 Issue，写 /issues/{linked}/comments；无关联/多义
        # fail-closed，不写同号 Issue（Issue #6615）。
        _code754 = getattr(e, "code", None)
        _eurl754 = getattr(e, "url", "") or str(e)
        if _code754 == 405 and "/pulls/" in _eurl754 and "gitcode.com" in _eurl754:
            try:
                from src.domains.runtime.vcs.api_client import create_client as _cc754
                from src.domains.runtime.vcs.issue_ref_filter import (
                    unique_linked_issue,
                )
                _c754 = _cc754(repo_key or repository, bot_token)
                _detail754 = _c754.get_pr(int(pr_number))
                _linked754 = unique_linked_issue(
                    _detail754 if isinstance(_detail754, dict) else {})
                if _linked754 is None:
                    log.warning(f"PR-sub: 405 fallback aborted — PR #{pr_number} has no "
                                f"unambiguous linked Issue; refusing to write to "
                                f"the same-number Issue")
                    _release_report_slot_for(_rk, _report_slot)
                    return
                _resp = _c754._request("POST",
                    f"/repos/{_c754.owner}/{_c754.repo}/issues/{_linked754}/comments",
                    {"body": _comment})
                try:
                    _ledger_record_comment(_provider_of_repo_key(repo_key or repository),
                                           repo_key, repository, _linked754, _comment,
                                           _resp if isinstance(_resp, dict) else {})
                except Exception as _le:
                    log.warning(f"outbound_ledger record (_post_result_to_pr 405-fallback) failed: {_le}")
                _bind_report_slot_from_resp(_rk, _report_slot,
                                            _resp if isinstance(_resp, dict) else {},
                                            "issues", _linked754)
                log.info(f"PR-sub: posted result comment via issue-channel fallback to "
                         f"{repository}/issues/{_linked754} (pr={pr_number}, Issue #6615)")
                return
            except Exception as e2:
                log.warning(f"PR-sub: post result comment failed (405 fallback also failed): {e2}")
                _release_report_slot_for(_rk, _report_slot)
                return
        _release_report_slot_for(_rk, _report_slot)
        log.warning(f"PR-sub: post result comment failed: {e}")


def _sync_issue_comments_to_conversation(repo_key: str, issue_number, bot_token: str,
                                         agent_type: str = "", repository: str = ""):
    """从 VCS Issue 拉取 agent 发的评论，去重后同步到任务会话。

    根据 repo_key provider 分流 GitHub/GitCode。
    VOD 等 agent 通过技能 curl 直接在 Issue 上发澄清追问评论，这些评论内容
    不会出现在 result_text（结构化输出摘要）中。此函数补拉 Issue 上的实际评论，
    与会话已有消息去重后写入，确保 Chat Agent「去对话」可见完整内容。

    agent_type 为空时同步所有 agent 前缀评论（用于打开会话时全量补拉）。
    """
    import re
    try:
        from src.kernel.repo_key import to_repo_key
        from src.kernel.session_manager import db as _db, db_lock as _dl, add_message as _am, get_messages as _get_msgs
    except Exception:
        return

    rk = to_repo_key(repo_key)

    # 1) 查关联的 task conversation
    try:
        with _dl:
            c = _rt_db.cursor()
            c.execute("SELECT conversation_id FROM issue WHERE repo_key=? AND issue_number=? AND conversation_id!='' LIMIT 1",
                      (rk, issue_number))
            row = c.fetchone()
        if not row or not row[0]:
            return
        conv_id = row[0]
    except Exception as e:
        log.warning(f"Sync issue comments: find conversation failed: {e}")
        return

    # 2) 从 VCS API 拉取 Issue 评论
    comments = []
    try:
        # D29/S49：评论读取唯一走卡驱动（github/gitcode/gitee/gitlab 同路径），
        # 取代 "github 否则 gitcode v5" 二分（gitee/gitlab 仓原路径读不到评论）。
        if not repository:
            from src.kernel.repo_key import from_repo_key
            repository = from_repo_key(rk)
        comments = _list_issue_comments_card(rk, repository, str(issue_number), bot_token)
    except Exception as e:
        log.warning(f"Sync issue comments: fetch from VCS failed: {e}")
        return

    if not comments:
        return

    # 3) 获取会话已有消息，提取内容指纹用于去重
    try:
        existing_msgs = _get_msgs(conv_id, limit=100)
    except Exception:
        existing_msgs = []
    existing_sigs = set()
    # 匹配 [XXX Agent] 标记（可能在引用块 > 之后出现，不要求在 body 开头）
    _agent_tag_re = re.compile(r'\[([A-Za-z_]+)\s+Agent\]', re.IGNORECASE)
    # 系统回帖标记——统一过滤，确保 existing_sigs 和新评论指纹生成方式一致
    _auto_comment_marker = "<!-- grape-auto-comment -->"
    for m in existing_msgs:
        content = m.get("content", "")
        # 统一过滤系统标记 + 去掉 [XXX Agent] 标记后取前 80 字符做指纹
        content = content.replace(_auto_comment_marker, "").rstrip()
        sig = _agent_tag_re.sub("", content).strip()[:80].lower()
        existing_sigs.add(sig)

    # 4) 筛选含 [XXX Agent] 标记的评论，去重后写入会话
    synced = 0
    for cm in comments:
        body = cm.get("body", "")
        if not body:
            continue
        # 过滤系统标记，避免在 Chat 页面显示
        body = body.replace(_auto_comment_marker, "").rstrip()
        # 评论中必须包含 [XXX Agent] 标记（可能在引用块之后）
        tag_match = _agent_tag_re.search(body)
        if not tag_match:
            continue
        # 如果指定了 agent_type，只同步该 agent 的评论
        if agent_type:
            if tag_match.group(1).upper() != agent_type.upper():
                continue
        # 去重：去掉 [XXX Agent] 标记后取前 80 字符做指纹（大小写不敏感）
        sig = _agent_tag_re.sub("", body).strip()[:80].lower()
        if sig in existing_sigs:
            continue
        try:
            _am(conv_id, "agent", body[:4000])
            synced += 1
        except Exception:
            pass

    if synced > 0:
        log.info(f"Sync issue comments: synced {synced} comments to conversation {conv_id} (issue #{issue_number})")


def _redispatch_vod_after_recommend(repo_key: str, issue_id: str, vod_skill: str,
                                     evt: dict, runtime_id: int) -> "str | None":
    """智能推荐完成后，按场景入口角色重派任务（入口节点技能）。

    入口角色口径同 ``_scene_entry_role``：第一个 enabled 且可派发的节点；解析失败
    回落 vod，技能取入口节点自身 skill（``vod_skill`` 仅兜底）。返回实际派发角色，
    早退路径返回 None。

    R20.29.2: 移除 repo_gitcode_token 参数（冗余，pipeline 内部通过 _get_task_repo_token 重新获取）。
    R20.29.4: redispatch 时 token 短路返回空 → 新 task 行 repo_gitcode_token=空 → agent 运行时实时获取。
    Issue #565: bot 建单只做场景判定（scene_id 已写库），不进执行棒——evt 带 _bot_opened
    标记时短路，不重派 VOD 执行流（不派 issue/coding 棒）。
    2026-11-04 反转：默认放开（GRAPE_BOT_OPENED_FULL_PIPELINE=1），bot 建单推荐完成后
    照常重派 VOD 跑完整流水线；仅当开关显式置 0 时回退旧的 scene-only 短路。
    """
    from src.kernel.config import GRAPE_BOT_OPENED_FULL_PIPELINE as _bot_full_pipeline
    if evt.get("_bot_opened") and not _bot_full_pipeline:
        log.info(f"智能推荐完成: bot-opened issue {issue_id}, scene-only, skip redispatch (Issue #565, "
                 f"GRAPE_BOT_OPENED_FULL_PIPELINE=0)")
        return None
    if evt.get("_bot_opened"):
        log.info(f"智能推荐完成: bot-opened issue {issue_id}, full pipeline enabled "
                 f"(GRAPE_BOT_OPENED_FULL_PIPELINE=1), redispatch entry role")
    from src.api.event_store import append_event
    from src.domains.runtime.engine.engine_select import pick_engine, engine_name
    from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode

    # 场景与入口角色先解析：重派按场景入口角色（口径同 _scene_entry_role）派发。
    # 首节点非 vod 的短链场景（如 coding→qa）不再落成「vod 角色 + 首节点技能」的
    # 缝合任务；入口解析失败回落 vod，保持现网（vod 首场景）行为。
    from src.api.session_store import get_issue_scene
    _scene_id, _scene_uid = get_issue_scene(repo_key, issue_id)
    _scene_id = _scene_id or "default"
    if not _scene_uid:
        from src.domains.runtime.engine.engine_select import _repo_user_id
        _scene_uid = _repo_user_id(repo_key, issue_creator=evt.get("actor", ""))
    _entry_role, _entry_node = _scene_entry_role_node(repo_key, evt, scene_id=_scene_id)
    _role = _entry_role or "vod"
    # 入队技能取入口节点自身 skill；vod_skill 仅兜底（入口不可解析 / 节点未配 skill）。
    _entry_skill = str((_entry_node or {}).get("skill") or "").strip() or vod_skill

    # 获取 Issue 标题
    _title = ""
    _issue_num = str(issue_id).lstrip("#")
    try:
        from src.api.issues_center import _get_issue_title
        _title = _get_issue_title(repo_key, native_issue_number(_issue_num)) or ""
    except Exception:
        pass
    if not _title:
        _title = f"{_role} redispatch: {_entry_skill}"

    # 创建新 event
    _a2a_actor = _a2a_actor_for(evt, issue_id, repo_key)
    seq = append_event(
        repo_key=repo_key,
        event_type="a2a_event",
        title=_title,
        issue_id=issue_id,
        source="a2a",
        agent_type=_role,
        actor=_a2a_actor,
        summary=f"智能推荐完成 → {_role.upper()} ({_entry_skill})",
        payload={"repository": evt.get("repository", ""), "issue_number": _issue_num,
                 "account": _a2a_actor,
                 "context": "智能推荐完成，重派执行完整工作流"},
        status="pending",
        entity_type="issue",
        skill=_entry_skill,
    )
    log.info(f"智能推荐重派: event created, seq={seq}, role={_role}")

    # skill 解析：判官只对显式 skill_id 放行个人档，节点绑定必须原样带过去；
    # 无 id 或行已失效才按名降级 repo→official（Issue #4040）。
    from src.domains.mgmt.public import resolve_skill_dispatch
    from src.domains.mgmt.user.db import SkillDispatchBindingError
    _node_sid = int((_entry_node or {}).get("skill_id") or 0) or resolve_scene_node_skill_id(
        repo_key, _role, scene_id=_scene_id, user_id=_scene_uid)
    try:
        _res = resolve_skill_dispatch(_entry_skill, _node_sid, repo_key=repo_key,
                                      user_id=_scene_uid, scene_id=_scene_id,
                                      node_tag=_role, agent_type=_role,
                                      allow_user=False)
    except SkillDispatchBindingError as _be:
        # 本函数在解析前已建事件；错档若继续上抛只会落调用方日志、事件悬挂 pending。
        # 把该事件收敛为可读失败，派发链才有终态可查。
        _fail_event(seq, str(_be), diag={"code": _be.error_code,
                                        "phase": "dispatch",
                                        "target_stage": _role})
        return None
    skill_id = int(_res.get("skill_id") or 0)
    skill_path = _res.get("skill_path") or _entry_skill

    # 事件在解析前已建，降级来源只能回填；与其余派发路径写入同一对 payload 键。
    try:
        from src.domains.runtime.event_store import merge_event_payload
        merge_event_payload(seq, {
            "skill_source": _res.get("skill_source") or "",
            "skill_degrade_reason": _res.get("degrade_reason") or "",
        })
    except Exception as _e:
        log.warning(f"智能推荐重派: land skill dispatch payload failed seq={seq}: {_e}")

    # 构建 evt 副本（_enqueue_pipeline_task 内部会构建 prompt）
    evt_copy = dict(evt)
    evt_copy["repo_key"] = repo_key
    evt_copy["_skill_path"] = skill_path
    evt_copy["issue_id"] = issue_id

    # 选引擎
    engine_id = pick_engine(repo_key, _role, fallback_runtime_id=runtime_id or 0,
                            scene_id=_scene_id, user_id=_scene_uid)
    if engine_id is None:
        log.warning(f"智能推荐重派: no engine available, skip")
        _fail_event(seq, "无可用引擎（engine_unavailable）")
        return None

    _be = engine_name(engine_id) or "opencode"

    # 入队（Phase 3 #699）：direct 即时执行已移除，统一 _enqueue_pipeline_task
    # 入队（status=queued），由本机引擎 local_claimer / 远端 worker 认领执行。
    _pool_eids = ""
    _pool_sel_role = ""
    _pool_src_role = ""
    # Issue #5978（复审 F5）：显式集合标记三态——None = 不表态，交给入队侧单点推导；
    # 0/1 = 门禁已判定。此处不能统一传 0 顶掉推导：本函数下游还会命中
    # engine_config 定向锁定（directed 单元素集合本应 explicit=1），传 0 会把定向集合
    # 压成广播语义（本条与 claim 侧「显式但空集合不放行」互为反面，方向须一致）。
    _pool_exp_role = None
    if is_plugin_mode():
        # Issue #1208：智能推荐重派同走三分叉 gate（selector 场景落 pool_selector）
        _gm3, _gp3, _gf3 = _scene_pool_gate(_scene_id, _role, repo_key=repo_key, user_id=_scene_uid)
        if _gf3:
            _fail_event(seq, _gf3)
            return None
        _pool_eids = _gp3["pool_engine_ids"]
        _pool_sel_role = _gp3["pool_selector"] if _gm3 == "selector" else ""
        # Issue #3790：门禁上抛来源显式透传（避免被推导覆盖）+ 回填事件 payload
        from src.domains.runtime.engine.engine_select import POOL_SOURCE_SCENE_MISSING as _PSM_ROLE
        _pool_src_role = _gp3.get("pool_engine_source", "")
        if _pool_src_role == _PSM_ROLE:
            _land_scene_missing_payload(seq, repo_key, _scene_id, _role)
        # Issue #259：None = 场景引擎全灭（方案A，不入队）
        if _pool_eids is None:
            _fail_scene_all_offline(seq, _scene_id, _role, "智能推荐重派", repo_key=repo_key)
            return None
        # Issue #5978（复审 F5）：门禁产出的显式集合标记必须随池一起透传。本入口的 evt
        # 不带场景上下文，池来源会被 _resolve_pool_engine_source 推成 auto（非显式来源），
        # resolve_pool_explicit 因此回落 0 → 任务落成「runtime_id=0 +
        # pool_engine_ids=[...] + pool_explicit=0」的广播形态，broadcast_enabled=0 的引擎
        # 按 #5326 不认领、900s 后按广播文案判死（#5978 缺陷在该重派路径残留）。
        # 门禁是场景池语义的唯一解析口，只有 pool 分支有显式语义（selector 分支交推导）。
        if _gm3 == "pool":
            _pool_exp_role = _gp3.get("pool_explicit", 0)
    _enqueue_pipeline_task(repo_key, seq, _role, _be, _entry_skill, evt_copy,
                           skill_id, skill_path, engine_id, issue_id,
                           pool_engine_ids=_pool_eids, user_id=_scene_uid,
                           is_scene_recommend=False, pool_selector=_pool_sel_role,
                           pool_engine_source=_pool_src_role,
                           # Issue #5978：场景上下文与显式标记一并透传（前者回填事件 payload /
                           # 兼容「门禁未标来源」推导，后者让关闭广播的引擎可认领集合内任务）
                           scene_id=_scene_id, pool_explicit=_pool_exp_role)
    log.info(f"智能推荐重派: enqueued {_role} task, seq={seq}, skill={_entry_skill}")
    return _role


def _notify_scene_precheck_failure(repo_key: str, issue_id: str, problems: list,
                                   trace_id: str = "") -> None:
    """Issue #1245: webhook 侧场景预校验失败 → 在 Issue 评论原因（best-effort）。"""
    num = _issue_num_from(issue_id)
    if not num:
        return
    lines = ["场景可用性预校验未通过，已跳过流水线启动（Issue 已正常创建，无需重复建单）。", ""]
    for p in (problems or [])[:8]:
        node = p.get("node_tag") or "-"
        code = p.get("reason_code") or ""
        msg = p.get("message") or ""
        suggestion = p.get("suggestion") or ""
        lines.append(f"- 节点 `{node}`：{msg}（reason_code: {code}）")
        if suggestion:
            lines.append(f"  - 建议：{suggestion}")
    if trace_id:
        lines.append("")
        lines.append(f"trace_id: {trace_id}")
    lines.append("")
    lines.append("修复场景配置或启动引擎后重新触发即可。")
    body = "\n".join(lines)
    try:
        from src.kernel.repo_key import split_owner_repo
        from src.kernel.token_service import get_repo_bot_token
        owner, rname = split_owner_repo(repo_key)
        token = get_repo_bot_token(repo_key) or ""
        if not token:
            log.warning(f"scene_precheck notify: no bot token for {repo_key}, skip comment")
            return
        # D29/S49：回帖唯一走卡驱动（github/gitcode/gitee/gitlab 同路径）
        _post_issue_comment_ledgered(f"{owner}/{rname}", num, body, token,
                                     repo_key=repo_key)
        log.info(f"scene_precheck notify: posted reason comment to {repo_key}#{num}")
    except Exception as e:
        log.warning(f"scene_precheck notify: comment failed for {repo_key}#{num}: {e}")

_PR_EXISTS_TTL = 60.0

# PR 存在性查询缓存（60s TTL，上限 _PR_EXISTS_MAX 条）
_PR_EXISTS_CACHE: dict = {}
_PR_EXISTS_MAX = 128

def _pr_number_exists(repo_key: str, pr_num: str) -> bool:
    """PR 号是否真实存在（仓库内）。仅 URL 来源调用，结果 60s 缓存。

    只有明确的 404/未找到才判不存在；网络异常、无 token、其它错误一律按「存在」处理，
    避免把一次抖动变成「PR_NUMBER 消失」的新故障。
    """
    if not repo_key or not str(pr_num or "").isdigit():
        return True
    key = (repo_key, str(pr_num))
    now = time.time()
    cached = _PR_EXISTS_CACHE.get(key)
    if cached and now - cached[0] < _PR_EXISTS_TTL:
        return cached[1]
    exists = True
    try:
        from src.domains.mgmt.public import get_gitcode_token
        from src.domains.runtime.vcs.api_client import create_client
        token = get_gitcode_token(repo_key=repo_key) or ""
        if token:
            resp = create_client(repo_key, token).get_pr(int(pr_num))
            if not isinstance(resp, dict) or not resp:
                exists = False
            elif "error" in resp:
                err = str(resp.get("error") or "").lower()
                exists = not any(m in err for m in ("404", "not found", "不存在"))
    except Exception as e:
        log.info(f"Pipeline env: PR #{pr_num} existence check skipped ({e})")
        exists = True
    if len(_PR_EXISTS_CACHE) >= _PR_EXISTS_MAX:
        for _k in list(_PR_EXISTS_CACHE.keys())[:_PR_EXISTS_MAX // 2]:
            _PR_EXISTS_CACHE.pop(_k, None)
    _PR_EXISTS_CACHE[key] = (now, exists)
    return exists

_PR_ENTITY_EVENT_TYPES = set(PR_EVENT_TYPES)

_PR_OBJECT_ATTR_KEYS = ("source_branch", "target_branch", "merge_status")

_NOTE_HOOK_EVENT_TYPES = {"note_hook_pr", "pr_comment"}

def _noteable_type(payload: dict) -> str:
    """取 object_attributes.noteable_type 归一化小写；缺失/非法返回空串。"""
    if not isinstance(payload, dict):
        return ""
    obj_attrs = payload.get("object_attributes")
    if not isinstance(obj_attrs, dict):
        return ""
    return str(obj_attrs.get("noteable_type") or "").strip().lower()

def _is_pr_entity_event(event_type: str, payload: dict) -> bool:
    """Issue #1802：判定事件实体是否为 PR/MR。

    准入 = 事件类型白名单 **或** payload 带 PR/MR 实体结构特征。目的是把
    「Issue 事件的 object_attributes.iid」挡在 PR 号候选链之外，避免 Issue 编号
    被当成不存在的 PR 编号注入。

    Issue 实体优先：`object_attributes.noteable_type == Issue` 一律判 False，
    不再被 note_hook_pr 等事件白名单短路。已知 Issue 事件（`ISSUE_EVENT_TYPES`）
    即使携带 `source_branch` 等结构键也判 False——此处是 PR_NUMBER 的严格准入，
    与 `_is_pr_payload`（服务 `resolve_issue_id`、对结构键从宽判 PR）分工不同。
    """
    noteable = _noteable_type(payload)
    if noteable == "issue":
        return False
    et = str(event_type or "").strip().lower()
    if et in _PR_ENTITY_EVENT_TYPES:
        return True
    if et.startswith(("pull_request", "merge_request", "pr_")):
        return True
    if not isinstance(payload, dict):
        return False
    if isinstance(payload.get("pull_request"), dict) or isinstance(payload.get("merge_request"), dict):
        return True
    if noteable in ("mergerequest", "pullrequest"):
        return True
    if et in ISSUE_EVENT_TYPES:
        # 已知 Issue 实体事件：object_attributes 属于 Issue 自身，结构键不可作 PR 依据
        return False
    obj_attrs = payload.get("object_attributes")
    if isinstance(obj_attrs, dict) and any(k in obj_attrs for k in _PR_OBJECT_ATTR_KEYS):
        return True
    return False

def _as_payload_dict(value) -> dict:
    """把 events.payload（可能是 JSON 字符串）归一为 dict；非法值返回空 dict。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}

def _norm_issue_id(s) -> str:
    """Issue #680: issue_id 规范化——入口/出口统一调用。

    修复双井号拼接缺陷：payload/标题里的编号可能已带 `#`（如 `#274`），
    旧逻辑直接 `f"#{num}"` 会拼出 `##274`。规范化规则：
    去首尾空白 → 剥掉全部前导 `#` → 纯数字统一单 `#` 前缀；
    Issue-ident（IKTVZQ 改造，合并重同步恢复）：IK* 字符串编号同样统一
    单 `#` 前缀保留——旧 isdigit-only 口径把 IK* 全部丢成空串，事件侧
    场景关联断链（webhook 回声读不到 set_issue_scene 写入的场景，智能
    推荐兜底选错引擎池；创建触发事件 issue_id=#0 → 预校验回落 default
    场景被 SRE 节点拦截）。
    其余非数字 / 编号为 0 / 空值 → 返回 ""。
    """
    if s is None:
        return ""
    # Issue #3055：归一判定转发内核唯一实现（保留 #0/空 → "" 的历史出口语义）
    t = normalize_issue_ident(s)
    if not t or t == "0":
        return ""
    return f"#{t}"

def _is_native_issue_ident(value) -> bool:
    """S75/#3055：issue ident 门槛——转发内核唯一判据
    `src.kernel.issue_ident.is_native_issue_ident`（纯数字或平台字符串
    ident；空值 / pr_* 订阅伪 id / 含文本形态为假）。本函数只保留旧名
    供既有调用点与测试锚使用，禁止在此复制判据。"""
    return is_native_issue_ident(value)

def _linked_issue_candidates(issues, exclude_num: str = "") -> list:
    """issues 列表中的候选 Issue 编号（去重保序）。

    exclude_num：PR 自身编号（issues 列表里可能混入 PR 号，跳过）。
    非数字的 exclude_num（Issue #528 已证实存在 non-numeric pr_number）安全跳过，不抛异常。
    """
    _excl = str(exclude_num or "").strip().lstrip("#")
    _exclude_n = int(_excl) if _excl.isdigit() else None
    out = []
    if isinstance(issues, list):
        for it in issues:
            if not isinstance(it, dict):
                continue
            # GitCode Note Hook 的 number 可能显式为 null，需回退 iid（Issue #6570 同类）
            norm = _norm_issue_id(it.get("number") or it.get("iid", ""))
            if not norm or norm in out:
                continue
            if _exclude_n is not None and int(norm.lstrip("#")) == _exclude_n:
                continue
            out.append(norm)
    return out


def _sole_linked_issue(issues, exclude_num: str = "") -> str:
    """Issue #6944：候选唯一时才返回编号；零个或多个候选一律返回空串。

    `issues` 列表混有正文背景引用，多候选无法区分闭环目标，不能按编号大小猜。
    """
    candidates = _linked_issue_candidates(issues, exclude_num=exclude_num)
    return candidates[0] if len(candidates) == 1 else ""

def _resolve_event_issue_id(evt: dict, repo_key: str, api_token: str = "") -> str:
    """Issue #680: 事件级 issue_id 统一解析入口（每事件只解析一次）。

    背景：原 7 处调用点各自调 resolve_pr_issue_id / resolve_issue_id，带 token
    与不带 token 的口径分裂（旧 issues 列表启发式在不同调用点可能解析出不同
    issue），导致场景校验与 SRE 推进用的编号不一致。本入口把结果挂在
    evt["_resolved_issue_id"]，全链复用同一值：

    - PR 类事件：resolve_pr_issue_id（分支 → 标题 → 正文/commit → PR 详情/关联端点唯一命中）→ resolve_issue_id 兜底
    - Issue 类/其它事件：resolve_issue_id（object_attributes/issue_number 等）
    - 最终兜底 evt["issue_id"]（归一化层已解析的值）

    token 补偿：首次无 token 解析为空、后续调用带 token 时允许补一次 PR 详情
    API 兜底（非空结果一经产生即锁定，不再重算）——"只计算一次"指非空结果
    单一来源；全空场景的 API 兜底是唯一例外且结果同样写回缓存。
    """
    if not isinstance(evt, dict):
        return ""
    cached = evt.get("_resolved_issue_id")
    if cached:
        return cached
    # 已带 token 尝试过仍为空 → 不再重算（避免重复 PR 详情 API 调用）
    if evt.get("_resolved_issue_id_token_tried"):
        return ""
    event_type = evt.get("type", "") or ""
    payload = evt.get("payload", {}) or {}
    issue_id = ""
    if event_type in PR_EVENT_TYPES:
        issue_id = resolve_pr_issue_id(payload, api_token, repo_key=repo_key) or resolve_issue_id(payload) or ""
    else:
        issue_id = resolve_issue_id(payload) or ""
    if not issue_id:
        # QA review: 缓存的 evt["issue_id"] 可能缺 # 前缀，统一过 _norm_issue_id
        issue_id = _norm_issue_id(evt.get("issue_id", ""))
    if api_token:
        evt["_resolved_issue_id_token_tried"] = True
    evt["_resolved_issue_id"] = issue_id or ""
    return evt["_resolved_issue_id"]

def _gate_scene_context(repo_key: str, evt: dict,
                        issue_id: str = "") -> tuple:
    """派发门禁的场景三态解析（Issue #3788），返回 ``(scene_id, scene_scope)``。

    修复背景：`normalize_event()` 不写 `scene_id`，门禁原先只看 `evt` → 恒为空串；
    再叠上判官 `expected_scope = scene_scope or "repo"` 的回落，无场景 issue 的
    session 级 user 档技能必然 mismatch（1 小时 11 条 `skill_resolve_failed`）。
    因此「有没有场景」必须在门禁内可靠判定——否则「无场景放行」等于把
    #1722/#1758 的派发期保护整体关掉。

    三态口径（只有**确认未绑定**才表达「无场景」，即 `scene_scope=None`）：
    - `evt` 已带场景（`scene_id` / `_scene_id`）→ 原样返回 + repo 口径；
    - `evt` 缺失 → 回读 Issue 真实绑定（`_issue_authoritative_scene`）；非空 → repo 口径；
    - 仍未绑定 → 再看仓库默认场景（`_repo_dev_scene`，与 `resolve_scene_id` 同源）；
    - 两级都**确认**为空 → `("", None)`，由判官走 `source="no_scene"` 放行；
    - 任一查询异常（未判定，helper 返回 `None`）→ `("", "repo")`，不放行（fail-closed）。
    """
    from src.api.scene_skill_scope import SCENE_SCOPE_REPO
    _evt = evt if isinstance(evt, dict) else {}
    _scene = _evt.get("scene_id") or _evt.get("_scene_id") or ""
    if _scene:
        return _scene, SCENE_SCOPE_REPO
    _bound = _issue_authoritative_scene(repo_key, issue_id or "")
    if _bound is None:
        log.info(f"Pipeline: gate scene undetermined (issue binding lookup failed), "
                 f"keep repo policy: repo={repo_key} issue={issue_id or '-'}")
        return "", SCENE_SCOPE_REPO
    if _bound:
        return _bound, SCENE_SCOPE_REPO
    _dev = _repo_dev_scene(repo_key)
    if _dev is None:
        log.info(f"Pipeline: gate scene undetermined (dev_scene lookup failed), "
                 f"keep repo policy: repo={repo_key} issue={issue_id or '-'}")
        return "", SCENE_SCOPE_REPO
    if _dev:
        return _dev, SCENE_SCOPE_REPO
    return "", None


# Issue #6499：派发侧 scope 不匹配一次性告警的进程内去重状态。
# 带 TTL + 容量上限回收，避免模块级 set 无界增长；多进程 worker 各自独立，
# 每个进程对同一场景告警至多一次（跨进程唯一性需平台级共享存储，不在本单范围）。
# 五源（_SKILL_SCOPE_MISMATCH_ALERT_TTL / _SKILL_SCOPE_MISMATCH_ALERT_MAX_KEYS）：
#   Spec=暂用值声明（去重窗口与容量上限，防无界增长）；
#   实测=<undecided: scope 不匹配告警在 1h 窗口内的去重命中率实测>；
#   推导=3600s TTL 覆盖单轮任务派发窗口，512 keys 覆盖单进程常驻场景数上限；
#   默认=0 / 512（去重默认关闭——实测缺位，禁止生产路径静默采用未测量默认值；
#           TTL=0 即每次都告警，去重关）；
#   覆盖=GRAPE_SKILL_SCOPE_MISMATCH_ALERT_TTL（env 可覆盖；设 >0 开启去重）。
_SKILL_SCOPE_MISMATCH_ALERTED: dict[str, float] = alert_state("skill_scope_mismatch")
# 与引擎侧同一套 env_int 解析（Issue #6828 F3 收敛的另一半）：配错值回退默认并
# 告警，不在 import 期抛 ValueError；同一枚 env 两处解析结果一致。
_SKILL_SCOPE_MISMATCH_ALERT_TTL = env_int(
    "GRAPE_SKILL_SCOPE_MISMATCH_ALERT_TTL", 0, minimum=0,
    why="skill_scope_mismatch 告警去重窗口，0=每次都告警")
_SKILL_SCOPE_MISMATCH_ALERT_MAX_KEYS = 512


def _alert_skill_scope_mismatch_once(repo_key: str, skill_name: str,
                                     scene_id: str, agent_type: str,
                                     result: dict) -> bool:
    """派发侧 scope 不匹配一次性告警（Issue #6499）。

    进程内按 ``repo/skill/scene/node`` 去重（TTL + 容量回收），重复派发直接放行，
    避免同一场景反复失败刷屏。返回是否首次告警。
    """
    key = "|".join((repo_key or "", skill_name or "",
                    scene_id or "", agent_type or ""))
    if not alert_once("skill_scope_mismatch", key,
                      _SKILL_SCOPE_MISMATCH_ALERT_TTL,
                      _SKILL_SCOPE_MISMATCH_ALERT_MAX_KEYS):
        return False
    log.warning(
        f"Pipeline: skill scope mismatch degraded to warn (Issue #6499), "
        f"skill={skill_name}, repo={repo_key}, scene={scene_id or '-'}, "
        f"agent={agent_type or '-'}, actual={result.get('actual_scope') or '-'}, "
        f"reason={str(result.get('reason') or '')[:200]}")
    return True


def _evaluate_skill_scope(skill_name: str, repo_key: str, skill_id: int = 0,
                          node_tag: str = "", scene_id: str = "",
                          scene_scope: str | None = "repo",
                          operator_id: str | int = "") -> dict:
    """派发门禁统一 scope 判定（Issue #1758）：直接调用单一判官。

    ``scene_scope`` 默认 ``"repo"``（既有调用口径不变）；**仅**派发侧确认 Issue
    无任何场景绑定时传 ``None``（Issue #3788「无场景」显式语义，判官返回
    ``source="no_scene"``）。其余入口（保存/体检/详情/预检）不得传该入参。
    """
    from src.api.scene_skill_scope import evaluate
    return evaluate({"skill": skill_name, "skill_id": skill_id,
                     "tag": node_tag or "", "id": node_tag or ""},
                    repo_key, scene_scope, scene_id=scene_id,
                    operator_id=operator_id)

def _fail_skill_resolve_event(repo_key: str, skill_name: str, scene_id: str,
                              agent_type: str, reason: str,
                              issue_id: str = "", seq: int = 0,
                              scope_info: dict | None = None) -> dict:
    """派发前技能解析失败 fail-fast（Issue #657）。

    - seq>0（事件已创建）→ 走 _fail_event 同款通路：既有事件置 failed、
      agent_tasks 同步 failed（result 带 [skill_resolve_failed] 前缀 + diag）；
    - seq=0（事件尚未创建）→ 落 skill_resolve_failed 错误事件
      （status=failed，result 带 [skill_resolve_failed] 前缀文案，
      含场景/节点/技能名/原因）。

    返回 result 字典（调用方直接 return，不再派发 → 替代
    pending_self_report 1800s timeout_failed 静默超时）。
    """
    _scope = scope_info or {}
    _skill_scope = _scope.get("actual_scope") or ""
    _scene_scope = _scope.get("expected_scope") or "repo"
    _rebind = list(_scope.get("rebind_candidates") or [])
    # Issue #6249：根因标记 + 至少一条可执行修复路径（与环境类失败区分）。
    _root_cause = ""
    _repair = []
    if _scope:
        try:
            from src.api.scene_skill_scope import failure_root_cause, repair_paths
            _root_cause = failure_root_cause(_scope)
            _repair = repair_paths(_scope)
        except Exception as _rp_e:  # noqa: BLE001 - 修复路径构建失败不阻断留痕
            log.warning(f"Pipeline: repair path build failed: {_rp_e}")
    _repair_hint = ("；修复路径：" + "；".join(_repair)) if _repair else ""
    _result = {"seq": seq, "event_type": "skill_resolve_failed", "skill": skill_name,
               "repo_key": repo_key, "ok": False, "status": "failed",
               "skill_resolve_failed": True,
               "skill_scope": _skill_scope, "scene_scope": _scene_scope,
               "root_cause": _root_cause, "repair_paths": _repair,
               "rebind_candidates": _rebind}
    _msg = f"[skill_resolve_failed] {reason}{_repair_hint}"
    try:
        if seq:
            _fail_event(seq, _msg, diag={
                "code": "skill_resolve_failed", "skill": skill_name,
                "scene_id": scene_id, "agent_type": agent_type,
                "skill_scope": _skill_scope, "scene_scope": _scene_scope,
                "root_cause": _root_cause, "repair_paths": _repair,
                "rebind_candidates": _rebind,
                "reason": reason[:300]})
        if True:
            # 无论原事件是否已创建，都补一条 skill_resolve_failed 事件：
            # 一是让"派发被拦"在事件中心可见可筛（原事件只是 failed，看不出原因类型），
            # 二是 IM/命令层与非流水线派发（seq=0）共用同一观测口径。
            from src.api.event_store import append_event
            from src.domains.runtime.vcs.event_types import SKILL_RESOLVE_FAILED
            _seq = append_event(
                repo_key=repo_key, event_type=SKILL_RESOLVE_FAILED,
                title=f"技能解析失败: {skill_name}",
                issue_id=issue_id, agent_type=agent_type, source="pipeline",
                summary=reason[:200],
                payload={"skill": skill_name, "scene_id": scene_id,
                         "agent_type": agent_type, "reason": reason[:500],
                         "skill_scope": _skill_scope, "scene_scope": _scene_scope,
                         "root_cause": _root_cause, "repair_paths": _repair,
                         "rebind_candidates": _rebind},
                status="failed", result=_msg, scene_id=scene_id)
            _result["seq"] = _seq or 0
            if _seq and _seq > 0:
                # Issue #3433：failed 观测事件同样补结构化归因（原主事件经 _fail_event 覆盖）。
                # 直接补列而非走 update_event_status，避免重复触发失败终态通知。
                try:
                    from src.api.event_store import (
                        _events_column_exists, failure_info_json)
                    from src.domains.runtime.agents.failure_info import build_failure_info
                    with db_lock:
                        _fc = _rt_db.cursor()
                        if _events_column_exists(_fc, "failure_info"):
                            _fi = build_failure_info(
                                error_type="SkillResolveError", phase="dispatch",
                                message=_msg, exit_code=1,
                                # Issue #6249：根因标记落 failure_category，
                                # 便于把 scope 配置类失败同环境类失败区分。
                                failure_category=_root_cause)
                            _fc.execute(
                                "UPDATE events SET failure_info=? WHERE seq=?",
                                (failure_info_json(_fi), _seq))
                            _rt_db.commit()
                except Exception as _fe:
                    log.warning(f"Pipeline: _fail_skill_resolve_event failure_info "
                                f"backfill failed for seq={_seq}: {_fe}")
    except Exception as e:
        log.warning(f"Pipeline: _fail_skill_resolve_event failed: {e}")
    log.warning(f"Pipeline: skill resolve failed (fail-fast), skill={skill_name}, "
                f"scene={scene_id}, agent={agent_type}: {reason[:200]}")
    return _result

def _issue_authoritative_scene(repo_key: str, issue_id: str = ""):
    """Issue 真实归属场景（`issues detail.scene_id` 同源，Issue #1745）。

    与 `_resolve_scene_id` 的区别：只读真实绑定（issue_state → issue 单表），
    空时**不**回退仓库默认场景，用于识别 `GRAPE_SCENE_ID` 与 Issue 归属的
    不一致（诊断/执行前校正）。PR 订阅伪 id（`#pr_<PR号>_<scene_id>`）由
    `get_issue_bound_scene` 统一解析，不在此处重复手写。

    返回值三态（Issue #1745 复审修复）：
    - 非空字符串：Issue 已绑定该场景（权威真值）；
    - 空字符串：查询成功且确认 Issue 未绑定场景（调用方按「未选定=空串」处理）；
    - `None`：查询异常/缺少 issue_id，**未判定**——调用方必须跳过校正，
      不得把正确的 GRAPE_SCENE_ID 误清空。
    """
    _iid = str(issue_id or "")
    if not _iid:
        return None
    try:
        from src.api.session_store import get_issue_bound_scene
        _sid, _ = get_issue_bound_scene(repo_key, _iid)
    except Exception:
        log.warning(f"[scene-env] authoritative scene lookup failed: "
                    f"issue={_iid} repo={repo_key}")
        return None
    if not _sid:
        return ""
    # Issue #1745 复审修复：绑定场景已删除时不得继续注入幽灵 scene_id
    # （agent 拿它调 scenes detail 必 404，症状与原报障相同）→ 优先按注册表
    # 同名映射接续重建后的新 id（Issue #6007），否则按「未绑定」处理。
    if not _scene_binding_valid(repo_key, _sid):
        try:
            # Issue #6007 QA：必须与 session_store 共用同一解析入口，替代 id 经注册表
            # 复核后才返回（旧实现直接返回同名替代，org 模板注入后 scenes detail 仍 404）。
            from src.api.pipeline_config import resolve_registered_scene_id
            _replacement = resolve_registered_scene_id(_sid, repo_key)
        except Exception:
            _replacement = ""
        if _replacement:
            log.info(f"[scene-env] issue binding scene rebuilt "
                     f"(old={_sid} new={_replacement} issue={_iid} repo={repo_key}); "
                     f"use replacement")
            return _replacement
        log.warning(f"[scene-env] issue binding points to a deleted scene "
                    f"(scene={_sid} issue={_iid} repo={repo_key}); treat as unbound")
        return ""
    return _sid

def _scene_binding_valid(repo_key: str, scene_id: str) -> bool:
    """绑定场景是否在当前注册表中仍然可用（Issue #1745 / #6007）。

    判据收敛到 `scene_registration_status` 单一来源：
    - 存在场景行但全部 is_active=0（软删除/停用）→ 失效；
    - 注册表所有来源（repo/全局场景行、market 官方模板、pipelines.json）
      都没有该 id → 失效（场景重建后的旧 id 即此类，旧实现「行不存在算有效」
      会把幽灵 id 一路注入到 `scenes detail` 404，Issue #6007 根因）；
    - 查询异常（unknown）→ 按有效处理，不因 DB 抖动误清空场景。

    内置/官方场景仍通过 market / pipelines.json 来源判定为有效，不破坏 #568 契约。
    """
    if not scene_id:
        return False
    try:
        from src.api.pipeline_config import (
            scene_registration_status, scene_registration_is_active)
        _status = scene_registration_status(scene_id, repo_key)
    except Exception as e:
        log.warning(f"[scene-env] scene registration check failed (treat as valid): "
                    f"scene={scene_id} repo={repo_key}: {e}")
        return True
    return scene_registration_is_active(_status)

def _repo_dev_scene(repo_key: str):
    """仓库默认开发场景（managed_repos.dev_scene）；查询异常返回 None（未判定）。"""
    if not repo_key:
        return None
    try:
        from src.domains.mgmt import public as _mgmt_public_ds
        # 仓库默认场景归 mgmt（managed_repos.dev_scene）：无行/空值 → owner 侧返回空串
        return _mgmt_public_ds.repo_dev_scene(repo_key)
    except Exception as e:
        log.warning(f"[scene-env] dev_scene lookup failed for {repo_key}: {e}")
        return None

def scene_env_mismatch_diagnostic(injected: str, authoritative: str) -> str:
    """场景注入值与 Issue 真实归属不一致时的可操作诊断（Issue #1745，不阻断）。"""
    return (
        "场景环境诊断：GRAPE_SCENE_ID 与 Issue 真实归属场景不一致，"
        f"注入值={injected or '(空)'}，真实值={authoritative or '(空)'}。"
        "请以 `grape issues detail` 返回的 scene_id 为准执行 "
        "`grape scenes detail --scene_id <真实值>` 重取节点后重试；"
        "仅当真实场景确实不含目标节点时才进入待确认。"
    )

_PR_SUB_ISSUE_ID_RE = re.compile(r"^#?pr_\d+_")

_PR_SUB_PROMPT_MARKERS = (
    "本任务来自 PR 订阅场景", "## PR 审查任务",
    *((_pb.PR_REVIEW_TASK_TITLE, _pb.PR_SUB_PROMPT_CONTRIBUTION) if _pb is not None else ()),
)  # F1(A14): 后两项与组装端共用真源

def _is_autopilot_task(issue_id: str = "", event_seq: int = 0) -> bool:
    """判定任务是否来自 autopilot 调度（Issue #3744）。

    autopilot 任务使用合成 issue_id（`autopilot-<字母>`）与高位合成 event_seq
    （`_AUTOPILOT_EVENT_SEQ_BASE + exec_id`），设计上不写 events 表
    （`skip_event_config=True`）。因此场景校正必须在入口按来源短路，不得查询 events
    （否则每次必然查空并产生 WARNING）。

    识别口径（常量单一来源 = kernel.issue_ident，禁止硬编码观测值）：
    - 主判据：`agent_tasks.issue_id` 为合成键 `autopilot-<字母>`（任务级权威标记）；
    - 辅助判据：`event_seq >= AUTOPILOT_EVENT_SEQ_BASE`（高位命名空间兜底），
      仅当 issue_id 不是真实 Issue 编号时成立——Issue #3908：autopilot 命名空间 +
      真实 Issue 绑定的任务必须继续走正常场景校正。
    """
    _issue = str(issue_id or "")
    if is_autopilot_issue_ref(_issue):
        return True
    if is_native_issue_ident(_issue):
        return False
    return is_autopilot_event_seq(event_seq)

def _pr_subscription_state(issue_id: str = "", event_seq: int = 0,
                           event_type: str = "", title: str = "",
                           prompt: str = "", task_id: str = "",
                           repo_key: str = ""):
    """判定任务是否属于 PR 订阅场景，返回三态（Issue #1745 复审修复）。

    - `True`：确认是 PR 订阅任务；
    - `False`：确认不是（普通 Issue/A2A/评论任务）；
    - `None`：未判定（events 查询异常/事件行缺失），调用方应保守跳过校正。

    命中路径（Issue #427 语义）：
    1. issue_id 为 PR 订阅伪 id（`#pr_<PR号>_<scene_id>`）；
    2. event_type 为 PR 事件类型（PR 关联 Issue 的主路由订阅任务）；
    3. 事件标题为「PR 订阅」派发（真实关联 Issue 号 + a2a_event 的既有形态）；
    4. 关联 events 行的 event_type / title 命中 2/3；
    5. 事件行不可用（event_seq=0/缺失）时，回退任务 prompt 快照中的订阅标记。

    Issue #3908：autopilot 合成 seq（`>= AUTOPILOT_EVENT_SEQ_BASE`）在 events 表必然
    不存在，进入查询前直接判 False（明确「非 PR 订阅」），不查表、不打 missing WARNING。

    `task_id` / `repo_key` 仅用于缺行告警的可定位字段（Issue #3744），不参与判定。
    """
    if _PR_SUB_ISSUE_ID_RE.match(str(issue_id or "")):
        return True
    try:
        from src.api.routing import PR_EVENT_TYPES
    except Exception:
        return None
    if (event_type or "") in PR_EVENT_TYPES:
        return True
    if str(title or "").startswith("PR 订阅"):
        return True
    if any(_m in str(prompt or "") for _m in _PR_SUB_PROMPT_MARKERS):
        return True
    if is_autopilot_event_seq(event_seq):
        return False
    if event_seq:
        try:
            from src.kernel.session_manager import db, db_lock
            with db_lock:
                _row = _rt_db.cursor().execute(
                    "SELECT event_type, title FROM events WHERE seq=?",
                    (event_seq,)).fetchone()
        except Exception:
            log.warning(f"[scene-env] events lookup failed for seq={event_seq} "
                        f"task_id={task_id or '-'} event_seq={event_seq} "
                        f"repo_key={repo_key or '-'}, "
                        f"skip scene reconcile conservatively")
            return None
        if not _row:
            log.warning(f"[scene-env] events row missing for seq={event_seq} "
                        f"task_id={task_id or '-'} event_seq={event_seq} "
                        f"repo_key={repo_key or '-'}, "
                        f"skip scene reconcile conservatively")
            return None
        if (_row[0] or "") in PR_EVENT_TYPES:
            return True
        if str(_row[1] or "").startswith("PR 订阅"):
            return True
        return False
    return False

def _is_pr_subscription_task(issue_id: str = "", event_seq: int = 0,
                             event_type: str = "", title: str = "",
                             prompt: str = "", task_id: str = "",
                             repo_key: str = "") -> bool:
    """判断任务是否属于 PR 订阅场景（Issue #427 语义，Issue #1745 唯一判定入口）。

    保守口径：未判定（`None`）也视为 PR 订阅/需保留订阅场景，避免 PR 订阅任务被
    误校正为 Issue 场景而重现 #427。详见 `_pr_subscription_state` 三态说明。
    """
    return _pr_subscription_state(
        issue_id, event_seq, event_type, title, prompt,
        task_id, repo_key) is not False

def reconcile_task_scene_env(task_id: str, env: dict) -> str:
    """执行前用 Issue 归属场景校正任务快照中的 GRAPE_SCENE_ID（Issue #1745）。

    worker 执行前拉取服务端最新 env（`GET /runtimes/{id}/tasks/{task_id}/env`），
    此前只同步 AK/SK 与会话 token，`GRAPE_SCENE_ID` 仍是入队时快照。跨场景转交后，
    转交前入队的任务（或重派沿用了源事件场景的任务）会拿到源场景。此处在执行前按
    `agent_tasks → issue 当前归属场景`（`get_issue_bound_scene`，与
    `issues detail.scene_id` 同源且不回退 dev_scene）重算并覆盖陈旧快照；
    PR 订阅任务保持订阅场景语义不校正；Issue 未绑定场景时按「未选定=空串」口径处理；
    autopilot 任务（合成回链键 `autopilot-<字母>`，设计上不写 events 表）按来源短路并
    保留快照（Issue #3744 / #3908）；autopilot 高位合成 seq + 真实 Issue 编号的任务仍走
    正常校正（Issue #3908，`_pr_subscription_state` 已按命名空间判 False，不查 events）；
    PR 订阅判定未定（events 查询异常/事件行缺失）或 Issue 归属查询异常时一律跳过，
    不覆盖快照，避免误清空正确的 GRAPE_SCENE_ID。

    返回校正后的 scene_id（无需校正时为快照原值）。
    """
    if not isinstance(env, dict):
        return ""
    _snapshot = str(env.get("GRAPE_SCENE_ID") or "")
    try:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            _row = _rt_db.cursor().execute(
                "SELECT repo_key, issue_id, event_seq, event_type, prompt "
                "FROM agent_tasks WHERE id=?",
                (task_id,)).fetchone()
    except Exception:
        return _snapshot
    if not _row:
        return _snapshot
    _repo_key = _row[0] or ""
    _issue_id = _row[1] or ""
    _event_seq = _row[2] or 0
    _event_type = _row[3] or ""
    _prompt = _row[4] or ""
    if is_autopilot_issue_ref(_issue_id):
        # Issue #3908：合成回链键不对应真实 Issue，静默跳过（设计内常态，debug 级）
        log.debug(f"[scene-env] skip scene reconcile: autopilot task={task_id} "
                  f"issue={_issue_id or '-'} event_seq={_event_seq} "
                  f"scene_reconciled=false reason=autopilot_source "
                  f"snapshot_scene={_snapshot or '-'}")
        return _snapshot
    if not _repo_key or not _issue_id:
        if is_autopilot_event_seq(_event_seq):
            # 高位命名空间但无 Issue 绑定：同样按 autopilot 来源短路，不查 events
            log.debug(f"[scene-env] skip scene reconcile: autopilot task={task_id} "
                      f"issue={_issue_id or '-'} event_seq={_event_seq} "
                      f"scene_reconciled=false reason=autopilot_event_seq "
                      f"snapshot_scene={_snapshot or '-'}")
        return _snapshot
    if _pr_subscription_state(_issue_id, _event_seq, _event_type,
                              prompt=_prompt, task_id=task_id,
                              repo_key=_repo_key) is not False:
        return _snapshot
    _authoritative = _issue_authoritative_scene(_repo_key, _issue_id)
    if _authoritative is None:
        return _snapshot
    if not _authoritative:
        # Issue #1745 复审修复：未绑定场景时与 DIRECT(`_resolve_scene_id`) 同源，
        # 回退仓库默认场景（dev_scene），不再把快照清成空串——否则同一任务
        # 本机执行拿 dev_scene、远端 worker 拿空串，出现口径分裂。
        _dev = _repo_dev_scene(_repo_key)
        if _dev is None:
            return _snapshot
        _authoritative = _dev
    if _authoritative != _snapshot:
        env["GRAPE_SCENE_ID"] = _authoritative
        log.info(scene_env_mismatch_diagnostic(_snapshot, _authoritative) +
                 f" [scene-env reconcile] task={task_id} issue={_issue_id} repo={_repo_key}")
        return _authoritative
    return _snapshot

# Phase 3 (#699) 收尾 + Issue #3482 复审：direct 执行的池/Future 表/提交入口的
# 唯一实现统一在 engine/direct_executor（本模块仅保留模块级导入的共享 Future 表
# 供 cancel_direct_task 消费）。此处原有的旧副本（第二池 + 影子锁 + 同名提交入口）
# 会与 direct_executor 的池/锁分叉：旧入口把 Future 登记进共享表时用的是另一把
# 锁，与 cancel 路径存在竞态，且绕过 #3482 的顺序修复——已删除。旧 import 路径
# （src.api.event_pipeline 兼容层 / direct_executor 直连）不受影响。

_PI_REFRESH_GATE = threading.Lock()

# D45/S67：单飞 in-flight 集合（合并裁定重同步：weekly-08 原定义行在
# merge 中丢失，致 _spawn_project_info_refresh NameError，S67 守卫测试复跑红后恢复）
_PI_REFRESH_INFLIGHT: set = set()

_PI_REFRESH_MAX_CONCURRENT = 4

def _spawn_project_info_refresh(repo_key: str, token: str) -> None:
    """单飞 + 并发上限的后台 project-info 刷新派发（零危害：跳过即返回）。"""
    with _PI_REFRESH_GATE:
        if repo_key in _PI_REFRESH_INFLIGHT:
            return
        if len(_PI_REFRESH_INFLIGHT) >= _PI_REFRESH_MAX_CONCURRENT:
            return
        _PI_REFRESH_INFLIGHT.add(repo_key)

    def _run():
        try:
            from src.domains.runtime.project_info.builder import maybe_refresh_project_info
            maybe_refresh_project_info(repo_key, token)
        except Exception as e:
            log.warning(f"Pipeline: project-info refresh failed {repo_key}: {e}")
        finally:
            with _PI_REFRESH_GATE:
                _PI_REFRESH_INFLIGHT.discard(repo_key)

    threading.Thread(target=_run, daemon=True, name="pi-refresh").start()

def wait_pi_refresh_drain(timeout: float = 30.0) -> bool:
    """等待在飞的 project-info 刷新线程排空（D45/S67：供测试 teardown 用）。

    返回 True=已排空；False=超时仍有在飞（调用方自行决定继续/告警）。
    用途：换出/关闭共享 sqlite 连接的测试 fixture 必须先排空后台刷新
    线程，否则在飞线程的 DB 语句与连接 close 并发 → sqlite C 层 UAF
    （实测 SIGSEGV，faulthandler 现场两次复现）。
    """
    import time as _time
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        with _PI_REFRESH_GATE:
            if not _PI_REFRESH_INFLIGHT:
                return True
        _time.sleep(0.05)
    with _PI_REFRESH_GATE:
        remaining = len(_PI_REFRESH_INFLIGHT)
    return remaining == 0

def _provider_of_repo_key(repo_key: str) -> str:
    """从 repo_key 前缀派生 provider 标签（无前缀=存量默认 gitcode）。

    D29/S49：评论投递族原先的 "github"/"gitcode" 字面量统一收敛到此。
    """
    # S104/D78：统一 parse_repo_key（手写 split 内联回潮收口）
    from src.kernel.repo_key import parse_repo_key
    return parse_repo_key(repo_key or "")[0]

def _post_issue_comment_ledgered(repository: str, issue_num, comment: str, bot_token: str,
                                  repo_key: str = "", origin_task: str = "",
                                  on_posted=None) -> bool:
    """卡驱动发 Issue 评论 + 记账（D29/S49：消灭评论投递族的平台二分）。

    供 _post_result_to_issue / _post_subtask_completion_to_parent /
    _post_all_subtasks_done 共用。鉴权与路径按平台卡（VcsApiClient._request，
    存量 gitcode/github/gitee/gitlab 同一条代码路径）；成功后走既有
    _ledger_record_comment 入账（provider 标签由 repo_key 前缀派生）。
    失败抛异常（调用方原有 try/except 兜底）。

    Issue #4065：入口先按 provider 归一 ident——非数字 ident（autopilot-*/
    pr_*/数字平台上的 IK*）**不发起任何远程请求**，直接落
    `RESULT_COMMENT_SKIPPED` 结构化记录并返回 False。此前直接字符串插值进
    `/issues/{ident}/comments`，生产上恒 400「参数类型错误」并被上层吞成 WARNING。
    """
    from src.domains.runtime.vcs.api_client import create_client
    # Issue #6835：裸 URL 与中文括号说明在写出前断开，平台上 autolink 不会把说明
    # 收进 href（链路：agent 结论 → 系统回帖 → GitCode 渲染）。
    comment = separate_bare_url_description(comment)
    # 回帖身份：一律优先 bot（仓库 bot → 全局 bot）。调用方传进来的可能是用户 token
    # （执行链在路径 B 仓库会解析到用户 token），直接用会导致 agent 评论挂在用户名下。
    _rk = repo_key or repository
    _ident = deliverable_comment_ident(issue_num, _provider_of_repo_key(_rk))
    if not _ident:
        _record_result_comment_skipped("non_numeric_ident", _rk, issue_num, "", "", None)
        return False
    try:
        from src.kernel.token_service import get_bot_identity_token
        _bot_tok = get_bot_identity_token(_rk) or ""
    except Exception as _e:  # noqa: BLE001
        _bot_tok = ""
        log.debug(f"bot identity token resolve failed for {_rk}: {_e}")
    _caller_token = bot_token or ""
    if _bot_tok:
        bot_token = _bot_tok
    elif bot_token:
        log.warning(
            f"回帖未用 bot 身份（{_rk}）：未取到 bot token，回退调用方 token，"
            f"该评论会以该 token 所属账号发出——请配置仓库 bot 凭据或 "
            f"global_bot_<provider>_token")
    # Issue #6026：降级发布链——优先机器人身份；机器人身份被账号安全策略拦截时，
    # 再尝试调用方身份（若不同），仍失败由上层落平台内记录 + 事件链接。
    _candidates = []
    if _bot_tok:
        _candidates.append(("bot", _bot_tok))
    if _caller_token and _caller_token != _bot_tok:
        _candidates.append(("caller", _caller_token))
    if not _candidates:
        _candidates.append(("auto", ""))
    _last_resp = None
    for _src, _tok in _candidates:
        _c = create_client(_rk, _tok)
        _resp = _c._request("POST", _c._generic_path(
            f"/repos/{_c.owner}/{_c.repo}/issues/{_ident}/comments",
            f"/issues/{_ident}/notes"), {"body": comment})
        if isinstance(_resp, dict) and "error" not in _resp:
            _ledger_record_comment(_provider_of_repo_key(repo_key or repository),
                                   _rk, repository, _ident, comment, _resp,
                                   origin_task=origin_task)
            if on_posted is not None:
                try:
                    on_posted(_resp)
                except Exception as _op_e:  # noqa: BLE001 - 回调失败不改变已成功回帖
                    log.warning(f"post comment on_posted callback failed: {_op_e}")
            return True
        _last_resp = _resp
        _is_security = False
        try:
            from src.kernel.account_security import is_account_security_blocked
            _is_security = is_account_security_blocked(
                (_resp or {}).get("status_code"), str((_resp or {}).get("detail") or _resp))
        except Exception:
            _is_security = False
        if _is_security and (_src != _candidates[-1][0]):
            log.warning(f"结果回帖被账号安全策略拦截（{_rk}，身份={_src}），"
                        f"尝试降级身份继续发布")
            continue
        raise RuntimeError(f"post issue comment failed: {_resp}")
    # 循环内要么 return 成功，要么 raise；此行为防御性兜底（不可达）。
    raise RuntimeError(f"post issue comment failed: {_last_resp}")


def post_issue_comment_ledgered(repository: str, issue_num, comment: str, bot_token: str,
                                repo_key: str = "", origin_task: str = "") -> bool:
    """卡驱动发 Issue 评论 + 记账的**公开**入口（供其他域复用，避免直取私有名）。"""
    return _post_issue_comment_ledgered(
        repository, issue_num, comment, bot_token,
        repo_key=repo_key, origin_task=origin_task)


def _list_issue_comments_card(repo_key: str, repository: str, issue_num, bot_token: str) -> list:
    """卡驱动拉取 Issue 评论列表（D29/S49）。失败抛异常，返回 list。

    Issue #4065：入口同样先归一；不可回帖的 ident 直接返回 []（= 无既有评论），
    不再发起必 400 的预检请求——此前预检先炸、异常上抛，`_post_result_to_issue`
    连补发都不会执行（结果彻底丢失）。
    """
    from src.domains.runtime.vcs.api_client import create_client
    _rk = repo_key or repository
    _ident = deliverable_comment_ident(issue_num, _provider_of_repo_key(_rk))
    if not _ident:
        _comment_metrics.observe_skipped("non_numeric_ident", _rk)
        log.warning(f"RESULT_COMMENT_SKIPPED reason=non_numeric_ident ident={issue_num} "
                    f"repo={_rk} stage=precheck")
        return []
    _c = create_client(_rk, bot_token or "")
    _resp = _c._request("GET", _c._generic_path(
        f"/repos/{_c.owner}/{_c.repo}/issues/{_ident}/comments?per_page=100",
        f"/issues/{_ident}/notes?per_page=100&sort=created&direction=asc"))
    return _resp if isinstance(_resp, list) else []

def _vcs_get_issue(repo_key: str, num: str, client=None, timeout: float = 30.0) -> "tuple[str, dict]":
    """D18/S28：统一命令层读 Issue——(state, data)。

    state ∈ exists / missing / unknown；token 解析语义与旧实现一致
    （github=get_github_token，其余=get_repo_token_with_refresh），
    请求走 VcsApiClient（卡驱动 api_base/auth——gitee 自动 query_token，
    gitcode 不再错配 Bearer header）。404→missing 映射保持。

    Issue #2925：可选 `client` / `timeout` 供批量兜底复用同一 token 与客户端，
    避免逐条重建（客户端无状态，多线程共享安全）；不传时行为与旧实现一致。
    """
    from src.kernel.repo_key import to_repo_key, split_owner_repo
    _rk = to_repo_key(repo_key)
    owner, rname = split_owner_repo(_rk)
    if not owner or not rname or not num:
        return ("unknown", {})
    # Issue #4343：负缓存预检放在 token 解析之前——命中直接 missing，杜绝
    # 命中路径的 token 解析告警与上游 1.3s 空转（token-missing 类必然失败
    # 不再逐候选触发 GlobalBotToken 告警）。ident 走 native 归一，与
    # VcsApiClient.get_issue 的缓存键保持一致（#4343 QA 一致性要点）。
    from src.domains.runtime.vcs.api_client import get_cached_ref_404
    if get_cached_ref_404(_rk, _native_issue_number(num)) is not None:
        return ("missing", {})
    # Issue #3759：仓库级熔断——上游已确认该仓库不存在时，逐 issue 读直接短路为
    # missing（0 上游请求），避免孤儿仓库卡的 404 轮询无限放大；退避到点由
    # `allow_read` 原子占位，只放行一个调用方去探测（8 并发批量复核不会整批打上游）。
    # 该链路读与探测用同一平台仓储凭据，因此「读不到 issue」与「看不到仓库」同源，
    # 结论写仓库级台账才成立（QA 复审 Required 1/2）。
    #
    # ⚠️ 顺序：先解析凭据再判熔断。无 token 是「无法核实」（unknown，调用方 fail-open），
    # 不能被熔断改写成 missing——熔断只替代**真的会打上游**的那次读。
    # ⚠️ 凭据解析/客户端构建必须在 try 内（QA 复审 Required 2）：本函数对外契约是
    # 「不抛异常」（`_fetch_issue_assignee` / `_fetch_issue_title_via_api` docstring：
    # 无法核实一律降级空串），而调用方（`event_pipeline.py` 的标题/责任人回填、
    # `routes/issues.py` 的 awaiting-input 兜底）都没有 try 包裹——token 刷新撞上
    # DB 抖动/凭据刷新异常时，裸抛会把 pipeline 读路径打成 5xx，与 fail-open 相反。
    if client is None:
        try:
            tok = _resolve_issue_read_token(_rk)
            if not tok:
                return ("unknown", {})
            client = _build_issue_read_client(_rk, tok)
        except Exception as e:  # noqa: BLE001 - 凭据/客户端构建失败一律降级为 unknown
            log.warning(f"_vcs_get_issue: credential resolution failed for {_rk}#{num}: "
                        f"{type(e).__name__}: {e} — degraded to unknown (fail-open)")
            return ("unknown", {})
    from src.domains.runtime.vcs import issue_poll_breaker as _breaker
    try:
        _allowed, _st = _breaker.allow_read(_rk)
    except Exception:  # noqa: BLE001 - 熔断层读失败一律 fail-open（不短路）
        _allowed, _st = True, {}
    if not _allowed:
        log.debug(f"_vcs_get_issue: {_rk}#{num} short-circuited "
                  f"(vcs_missing since {_st.get('vcs_missing_since') or '?'})")
        return ("missing", {})
    # Issue #6814：调用方**凭据域**永久失败（401/403/422）后按 (repo_key, operation)
    # 退避 1h，退避期返回 unknown（fail-open 语义不变），不再按原节拍重打上游。
    # 404/410 是资源级，由下方 ``note_permanent_failure`` 走仓库台账分支，不建该退避
    # （一条不存在 issue 不得把整仓其它 issue 读短路）。
    try:
        if not _breaker.allow_caller_read(_rk, operation="issue_read"):
            log.debug(f"_vcs_get_issue: {_rk}#{num} short-circuited "
                      f"(caller permanent failure backoff)")
            return ("unknown", {})
    except Exception:  # noqa: BLE001 - 退避层读失败一律放行
        pass
    try:
        d = client.get_issue(_native_issue_number(num), timeout=timeout)
        if isinstance(d, dict) and "error" not in d:
            try:
                _breaker.note_recovery(_rk, operation="issue_read")
                _breaker.note_caller_recovery(_rk, operation="issue_read")
            except Exception:  # noqa: BLE001
                pass
            return ("exists", d)
        if isinstance(d, dict) and str(d.get("status_code", "")) == "404":
            try:
                _breaker.note_permanent_failure(_rk, 404, operation="issue_read")
            except Exception:  # noqa: BLE001
                pass
            return ("missing", {})
        # 401/403 等同为不可自愈的归属/权限错配，仍按「未知」返回（调用方 fail-open）；
        # 台账只记「最近错误码/时间」供运维定位，不探测、不置仓库级 vcs_missing
        # （403 只说明这一方凭据没有权限，不构成仓库不存在的事实）。
        _code = d.get("status_code") if isinstance(d, dict) else None
        try:
            if _breaker.is_permanent_status(_code):
                _breaker.note_permanent_failure(_rk, _code, operation="issue_read")
        except Exception:  # noqa: BLE001
            pass
        return ("unknown", {})
    except Exception:
        return ("unknown", {})



# Phase 3 (#699) 收尾 + Issue #3482 复审：direct 执行入口（顶层包装 + 内层实现）
# 的唯一实现在 engine/direct_executor.py，本模块不再保留同名/同序副本（旧副本
# 是 #3482 顺序缺陷在 a2a/redispatch 入口复活的根源）。旧 import 路径由
# src/api/event_pipeline 兼容层注入同对象，调用方已同步改为 direct_executor 直连。
