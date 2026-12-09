"""接管（takeover）服务层。

设计说明：见仓库内 takeover 接口约定文档。
职责：
  · start_takeover()   —— 原子地把"正在跑的任务"转交给本地交互式会话（cancel + mark + 签 tko_ + 存会话）
  · get_takeover()     —— 重连 / 续期（重新组装 bundle，secrets 一次一发不落库）
  · finish_takeover()  —— 结束本节点：事件 completed + stage 推进 + 可选自动派发下一节点
  · abort_takeover()   —— 放弃：事件 cancelled、会话 aborted，**不重派**（防同一节点被做第二次）
  · append_takeover_messages() —— 进展写回 task_messages（actor=username）

原则（逐条对应设计文档）：
  1. 一条任务只能有一个 active 接管（takeover_sessions.active_key 唯一索引 + distributed lock）
  2. 上下文由服务端组装，复用 worker 入队同一批函数（_collect_server_env / collect_knowledge_files /
     list_task_messages_recent / get_pipeline_config）
  3. bundle_json 不落 secrets；GET 重连时重新组装（fresh env、重签 URL）
  4. abort 不重派；finish 默认派发（授权点=用户点"完成"）
  5. 接管 token = tko_ + kind='takeover' + session_key='takeover:<task_id>'
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import time
import zipfile
import zlib
from datetime import datetime, timezone
from typing import Any

from src.kernel.config import env_int, log
from src.kernel.auth_sdk.auth_token import is_takeover_session
from src.kernel.issue_ident import native_issue_number  # Issue #3055
from src.kernel.lock import acquire_lock, release_lock
from src.kernel.owner_db import db_pair
db, db_lock = db_pair("runtime")
# 会话状态
ST_ACTIVE = "active"
ST_FINISHED = "finished"
ST_ABORTED = "aborted"
ST_EXPIRED = "expired"

# Issue #3244：非 finished 终态 → (code, message)；其它未知状态走 session_not_finishable 兜底。
_NON_FINISHABLE_CONFLICTS = {
    ST_EXPIRED: ("session_expired", "接管会话已过期，本次收尾未生效；请重新发起接管或等待平台回派该节点"),
    ST_ABORTED: ("session_aborted", "接管会话已放弃，本次收尾未生效；请重新发起接管或等待平台回派该节点"),
}

_TAKEOVER_SESSION_ID_PREFIX = "tkos_"   # 资源 id（与 token 明文区分，避免日志里两者混淆）

# Issue #4361：接管租约与运行代际。
#   · 租约 = 15min 滚动续租（progress/status/renew/attach 任一心跳刷新），
#     上限恒为会话 token 的到期时间（token 一失效，租约不得越界）；
#   · 代际 = 同一事件（event_seq）的运行序号：新会话创建时 MAX+1，sweeper 回收时
#     把被回收会话 +1，旧 LocalRun 带旧代写回即 409 stale_run。
# 环境变量仅用于运维调参；默认值即验收口径。
TAKEOVER_LEASE_TTL = int(os.environ.get("GRAPE_TAKEOVER_LEASE_TTL", "900"))  # 15min
# request-finish 后的确认等待窗口（秒）：超过该窗口仍未由用户 finish，
# finish-wait sweeper 写 overdue 提醒；等待期间租约 sweeper 不回收该会话。
# Issue #4361：request-finish 等待用户确认的窗口（超窗仅提醒，不吊销不重派）。
# 1800 为内部设计默认值，人工确认响应时长未实测 →
# <undecided: request-finish 人工确认响应时长实测>（已登记 .env.example 接管收尾段）。
TAKEOVER_FINISH_WAIT = int(os.environ.get("GRAPE_TAKEOVER_FINISH_WAIT", "1800"))  # 30min
ERR_STALE_RUN = "stale_run"


class TakeoverError(Exception):
    """带 HTTP 语义的业务错误（路由层直接映射为响应）。"""

    def __init__(self, status: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = int(status)
        self.code = code
        self.message = message
        self.extra = extra or {}


# ----------------------------------------------------------------------------- helpers

def _now() -> int:
    return int(time.time())


def _user_key(v: Any) -> str:
    """账号 id 归一为字符串（D105 后 grape_accounts.id 是 uuid，历史行可能是整数）。

    空值统一成 '0'（与原 `int(x or 0)` 的哨兵口径一致），其余原样保留字符串形态，
    这样 uuid / 数字 / 字符串三种存量值都能比较，且写入 VARCHAR(36) 列不丢信息。
    """
    s = str(v if v is not None else "").strip()
    return "0" if s in ("", "None") else s


def _same_user(sess_user_id: Any, user: dict) -> bool:
    """接管会话归属校验：会话记录的用户 == 当前调用者。

    原实现用 int(...) 比较 —— 账号 id 变成 uuid 后对任意端点都会抛
    ValueError（接管接口 500 的真因），故改为字符串归一比较。
    """
    return _user_key(sess_user_id) == _user_key((user or {}).get("id"))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_dict(cursor, row) -> dict | None:
    if row is None:
        return None
    cols = [d[0] for d in cursor.description]
    return dict(zip(cols, row))


def _issue_num(issue_id: str) -> str:
    return str(issue_id or "").lstrip("#")


# ----------------------------------------------------------------------------- 租约 / 代际

def _lease_expires_at(*, now: int | None = None, token_expires_at: int | None = None) -> int:
    """租约到期 = min(now + 15min, token 到期)。token 未记录（0）时不设上限。"""
    _now_i = int(now if now is not None else _now())
    lease = _now_i + max(0, TAKEOVER_LEASE_TTL)
    _tok = int(token_expires_at or 0)
    if _tok > 0:
        lease = min(lease, _tok)
    return lease


def _sessions_generation_ceil(repo_key: str, event_seq: Any) -> int:
    """同一事件（repo_key + event_seq）已存在的最大代际；无行回 0。

    代际按事件维度单调：新会话 = MAX+1，sweeper 回收 = 被回收会话 +1。
    """
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT COALESCE(MAX(generation),0) FROM takeover_sessions "
                "WHERE repo_key=? AND event_seq=?",
                (str(repo_key or ""), int(event_seq or 0)),
            )
            row = c.fetchone()
            return int((row[0] if row else 0) or 0)
    except Exception as e:  # noqa: BLE001 - 代际查询失败降级（新会话从 1 起，不阻断接管）
        log.warning(f"takeover: generation ceil query failed (degrade): {e}")
        return 0


def next_takeover_generation(repo_key: str, event_seq: Any) -> int:
    """为即将创建的会话分配代际（同事件 MAX+1，无则 1）。"""
    return _sessions_generation_ceil(repo_key, event_seq) + 1


def renew_takeover_lease(sess: dict, *, now: int | None = None,
                         token_expires_at: int | None = None,
                         persist_token_expires_at: int | None = None) -> dict:
    """刷新会话租约（progress / status / renew / attach 四路径共用）。

    返回刷新后的 ``{lease_expires_at, last_heartbeat_at}``；非 active 会话只读返回空。
    token 到期时间可显式覆盖（renew 路径续期 token 后应以新值封顶）；传
    ``persist_token_expires_at`` 时把新 token 到期时间与租约同一条 UPDATE 原子落库
    （renew 成功分支复用本函数，避免重复实现租约计算 + 状态守卫）。

    rowcount 守卫（QA 复审判断项）：条件 UPDATE 未命中（会话已被 sweeper 回收/收尾）
    时**不得**返回伪造的续租成功——回读状态确认非 active 即返回 ``{}``，调用方据此
    知道心跳已失效。MySQL 对「值未变化」的 UPDATE 可能报 affected=0，故 rowcount=0 时
    以一次状态回读区分「未命中」与「同值更新」。
    失败只告警：心跳/续租不得阻断主业务（进展上报、状态查询）。
    """
    if not sess:
        return {}
    if str(sess.get("status") or "") != ST_ACTIVE:
        return {}
    sid = str(sess.get("id") or "")
    _now_i = int(now if now is not None else _now())
    if persist_token_expires_at is not None:
        _tok_exp = int(persist_token_expires_at)
    elif token_expires_at is not None:
        _tok_exp = int(token_expires_at)
    else:
        _tok_exp = int(sess.get("token_expires_at") or 0)
    lease = _lease_expires_at(now=_now_i, token_expires_at=_tok_exp)
    try:
        with db_lock:
            c = db.cursor()
            if persist_token_expires_at is not None:
                cur = c.execute(
                    "UPDATE takeover_sessions SET token_expires_at=?, lease_expires_at=?, "
                    "last_heartbeat_at=?, updated_at=? WHERE id=? AND status=?",
                    (_tok_exp, lease, _now_i, _now_iso(), sid, ST_ACTIVE),
                )
            else:
                cur = c.execute(
                    "UPDATE takeover_sessions SET lease_expires_at=?, last_heartbeat_at=?, "
                    "updated_at=? WHERE id=? AND status=?",
                    (lease, _now_i, _now_iso(), sid, ST_ACTIVE),
                )
            if not (getattr(cur, "rowcount", 0) or 0):
                c.execute("SELECT status FROM takeover_sessions WHERE id=?", (sid,))
                row = c.fetchone()
                db.commit()
                if not row or str(row[0] or "") != ST_ACTIVE:
                    log.info(f"takeover: lease heartbeat skipped (not active) session={sid}")
                    return {}
            db.commit()
    except Exception as e:  # noqa: BLE001 - 续租失败不阻断主业务
        log.warning(f"takeover: renew lease failed session={sess.get('id')}: {e}")
        return {}
    return {"lease_expires_at": lease, "last_heartbeat_at": _now_i}


def _claim_finish_slot(sess: dict, generation: int | None) -> dict:
    """原子收尾抢占：复核代际 + CAS 把 active 会话置 finished（在事件终态写入之前）。

    为什么必须在写事件之前：入口围栏与事件写入之间，sweeper 可能刚好把会话置 expired
    并把代际 +1。此处用单条 CAS（``status='active' AND generation=<当前代际>``）抢占：
    sweeper 抢先 → rowcount=0 → 409 stale_run，调用方据此**不写事件终态**；本函数抢先
    → 会话变 finished，sweeper 的 ``status='active'`` 条件同样失配，不会再回收。
    两侧都只靠单语句原子性，三库独立连接下同样成立（QA 复审 Spec#1）。
    返回抢占时读取的最新会话行（代际以它为准）。
    """
    sid = str(sess.get("id") or "")
    with db_lock:
        fresh = get_session(sid) or sess
        assert_run_generation(fresh, generation)
        _gen = int(fresh.get("generation") or 0)
        c = db.cursor()
        cur = c.execute(
            "UPDATE takeover_sessions SET status=?, active_key=NULL, finished_at=?, updated_at=? "
            "WHERE id=? AND status=? AND generation=?",
            (ST_FINISHED, _now_iso(), _now_iso(), sid, ST_ACTIVE, _gen),
        )
        _rc = getattr(cur, "rowcount", 0) or 0
        db.commit()
    if _rc == 0:
        raise TakeoverError(
            409, ERR_STALE_RUN,
            "会话已被回收或代际已推进，本次收尾作废（不覆盖事件）",
            {"generation": _gen},
        )
    return fresh


def _revert_finish_claim(session_id: str, sess: dict) -> None:
    """事件终态写入失败时，把已抢占的 finished 会话还原 active（允许幂等重试）。"""
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE takeover_sessions SET status=?, active_key=?, finished_at=NULL, "
                "updated_at=? WHERE id=? AND status=?",
                (ST_ACTIVE, sess.get("active_key"), _now_iso(), session_id, ST_FINISHED),
            )
            db.commit()
    except Exception as e:  # noqa: BLE001 - 还原失败仅告警；事件未写，会话待巡检
        log.warning(f"takeover: revert finish claim failed session={session_id}: {e}")


def _backfill_finished_event_terminal(sess: dict, outcome: str, *, summary: str = "",
                                      actions: list | None = None,
                                      artifacts: list | None = None,
                                      issue_summary: str = "",
                                      next_agent: str = "") -> str:
    """finished 会话的事件终态补写（Issue #4361 复审 Spec#2：kill 半状态收敛）。

    进程在 ``_claim_finish_slot`` 落下 finished 与事件终态写入之间被 kill 时，留下
    「session=finished + event=takeover」半状态；sweeper 只扫 ``status='active'``
    不会回收 finished 会话——必须由幂等 finish 分支在补派发之前先补写事件终态，
    否则事件永久悬挂且 ``_retry_handoff`` 只派发下一节点、不补写当前事件。

    返回：``"written"``（本次补写）/ ``"terminal"``（事件已终态，无需补写）/
    ``"failed"``（补写失败，调用方据此披露 partial）。
    """
    from src.api.event_store import update_event_complete

    seq = int(sess.get("event_seq") or 0)
    if not seq or str(sess.get("status") or "") != ST_FINISHED:
        return "terminal"
    try:
        snap = event_conclusion_snapshot(seq)
        if snap.get("status") in ("completed", "failed", "cancelled"):
            return "terminal"
        import json as _json
        _structured = {
            "conclusion": (summary or "")[:4000],
            "actions": [str(a)[:300] for a in (actions or [])][:30],
            "artifacts": [str(a)[:300] for a in (artifacts or [])][:30],
            "next_step": (next_agent or sess.get("next_agent") or "")[:200],
            "issue_summary": (issue_summary or summary or "")[:2000],
        }
        update_event_complete(seq, outcome, result=(summary or "")[:4000],
                              structured_output=_structured, allow_from_takeover=True)
        if outcome == "completed":
            # 与主路径同口径：补偿事件回填真实结论后改判归因（改判仅补空缺）。
            mark_backfilled_conclusion(seq, prev=snap, prev_task_status="cancelled")
        log.info(f"takeover: backfilled event {seq} terminal ({outcome}) for finished "
                 f"session {sess.get('id')} (half-state heal)")
        return "written"
    except Exception as e:  # noqa: BLE001 - 补写失败仅告警，由调用方披露 partial
        log.warning(f"takeover: backfill event terminal failed session={sess.get('id')}: {e}")
        return "failed"


def assert_run_generation(sess: dict, generation: int | None) -> None:
    """运行代际围栏：旧代写入 → 409 ``stale_run``（不落事件）。

    兼容渐进（Issue #4361 Spec）：
      · ``generation`` 未携带（None / 0）→ 不围栏；
      · 存量会话 ``generation<=0``（迁移前创建）→ 不围栏。
    两侧都携带时，要求「请求代际 == 会话代际 == 同事件当前最大代际」，
    任一不满足即说明该写入来自被取代的旧 LocalRun。
    """
    if generation is None:
        return
    try:
        _gen = int(generation)
    except (TypeError, ValueError):
        raise TakeoverError(400, "bad_request", "generation 必须是整数")
    if _gen <= 0:
        return
    _sess_gen = int(sess.get("generation") or 0)
    if _sess_gen <= 0:
        return
    _cur = _sessions_generation_ceil(sess.get("repo_key") or "", sess.get("event_seq"))
    if _gen != _sess_gen or _sess_gen < _cur:
        raise TakeoverError(
            409, ERR_STALE_RUN,
            f"运行代际已过期（请求 {_gen}，会话 {_sess_gen}，当前 {_cur or _sess_gen}）",
            {"generation": _sess_gen, "current_generation": _cur or _sess_gen},
        )


def _local_port() -> int:
    try:
        from src.kernel.prompt_builder import _local_port as _lp
        return int(_lp())
    except Exception:
        return 8000


# ----------------------------------------------------------------------------- 查询

def find_running_task(repo_key: str, issue_number: str) -> dict | None:
    """按 Issue 查活动态任务（与旧 takeover-context 同口径）。

    活动态 = running / dispatched / pending_self_report。
    `pending_self_report` 是主控停机或重启时对 REMOTE（worker 承载）任务设置的中间态：
    worker 进程还活着、平台在等它自报，30 分钟内没自报才转 timeout_failed。它和
    `running` 一样属于「正在跑」——issues_center 的 is_running 也把它算作运行中。
    早先这里只认 running/dispatched，导致「主控一重启，接管就报 no_running_task」。
    """
    issue_id = f"#{_issue_num(issue_number)}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, status, agent_type, skill, skill_id, prompt, env_extra, cwd, runtime_id, "
            "       event_seq, repo_key, issue_id, user_id, account, skill_files, server_url, created_at "
            "FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "AND status IN ('running','dispatched','pending_self_report') "
            "ORDER BY created_at DESC LIMIT 1",
            (repo_key, issue_id),
        )
        return _row_dict(c, c.fetchone())


def get_task(task_id: str) -> dict | None:
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, status, agent_type, skill, skill_id, prompt, env_extra, cwd, runtime_id, "
            "       event_seq, repo_key, issue_id, user_id, account, skill_files, server_url, created_at "
            "FROM agent_tasks WHERE id=?",
            (task_id,),
        )
        return _row_dict(c, c.fetchone())


def get_session(session_id: str) -> dict | None:
    # takeover_sessions 归运行域：本模块可能挂在 mgmt 进程，走 owner 连接
    from src.kernel.domain_db import cursor as _domain_cursor  # noqa: PLC0415
    with _domain_cursor("runtime") as c:
        c.execute("SELECT * FROM takeover_sessions WHERE id=?", (session_id,))
        return _row_dict(c, c.fetchone())


def active_takeover_for(repo_key: str, issue_id: str, agent_type: str = "",
                        *, readonly: bool = False) -> dict | None:
    """查询该 Issue（可选：该 agent 节点）是否有进行中的接管。

    自愈（Issue #3201）：token 已过期的 active 会话按不活跃处理，并与
    list_takeovers 同口径把它转成 expired，避免过期接管永久冻结 Issue。

    readonly=True 时**只读**：跳过过期会话的落库自愈（仍在 SELECT 里用
    token_expires_at 过滤，语义不变）。列表/详情这类 GET 读路径必须用只读形态——
    否则 N 个 issue 就是 N 次读路径写库（PR #1869 架构审查 M1）。
    """
    now = _now()
    where = "status='active' AND repo_key=? AND issue_id=?"
    args: list[Any] = [repo_key, issue_id]
    if agent_type:
        where += " AND agent_type=?"
        args.append(agent_type)
    # 先把匹配范围内的过期会话转 expired（与 list_takeovers 同口径），
    # 再只取未过期的 active；避免"最新一条恰好过期"时漏掉仍在有效期内的接管。
    if not readonly:
        try:
            with db_lock:
                c = db.cursor()
                c.execute(
                    f"UPDATE takeover_sessions SET status=?, active_key=NULL, updated_at=? "
                    f"WHERE {where} AND token_expires_at > 0 AND token_expires_at < ?",
                    [ST_EXPIRED, _now_iso(), *args, now],
                )
                db.commit()
        except Exception as e:
            log.warning(f"takeover: expire stale sessions failed: {e}")
    with db_lock:
        c = db.cursor()
        c.execute(
            f"SELECT * FROM takeover_sessions WHERE {where} "
            f"AND (token_expires_at = 0 OR token_expires_at >= ?) "
            f"ORDER BY created_at DESC LIMIT 1",
            [*args, now],
        )
        return _row_dict(c, c.fetchone())


def active_takeover_in_repo(repo_key: str) -> dict | None:
    """查询该仓库是否有进行中的接管（仓储级判定，Issue #3201 R2）。

    autopilot 巡检任务没有真实 Issue 关联（`_autopilot_issue_ref` 产出 `autopilot-<字母>`
    这类纯字母统计合成键），而真实接管会话的 issue_id 恒为 `#<数字>`——按 issue 维度
    永远无法命中。autopilot 是仓库级任务，故以其所属仓库是否存在 active 接管为准。

    自愈口径与 `active_takeover_for` 一致：token 已过期的 active 会话先转 expired，
    再只取仍在有效期内的那条，避免过期接管永久冻结自动派发。
    """
    if not repo_key:
        return None
    now = _now()
    where = "status='active' AND repo_key=?"
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                f"UPDATE takeover_sessions SET status=?, active_key=NULL, updated_at=? "
                f"WHERE {where} AND token_expires_at > 0 AND token_expires_at < ?",
                (ST_EXPIRED, _now_iso(), repo_key, now),
            )
            db.commit()
    except Exception as e:
        log.warning(f"takeover: expire stale sessions failed: {e}")
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                f"SELECT * FROM takeover_sessions WHERE {where} "
                f"AND (token_expires_at = 0 OR token_expires_at >= ?) "
                f"ORDER BY created_at DESC LIMIT 1",
                [repo_key, now],
            )
            return _row_dict(c, c.fetchone())
    except Exception as e:
        log.warning(f"takeover: query repo takeover failed: {e}")
        return None


def skipped_dispatch_count(sess: dict | None) -> int:
    """本次接管期间已被守门忽略的自动派发条数（events.status=skipped_takeover）。

    以溯源的 event_seq 为下界：只统计接管开始后产生的事件，历史接管的忽略记录
    不会串到本次会话。

    上界（Issue #3201 审查意见）：同 Issue 下一次接管的 event_seq。会话结束后的
    新接管产生的 skipped_takeover 不能让已结束会话的计数继续累加——否则「已忽略 N 条」
    会随后续接管无限增长。用下一会话的溯源 seq 作为边界，无需在 finish 时冻结。
    """
    if not sess:
        return 0
    repo_key = str(sess.get("repo_key") or "")
    issue_id = str(sess.get("issue_id") or "")
    event_seq = int(sess.get("event_seq") or 0)
    if not repo_key or not issue_id:
        return 0
    if not issue_id.startswith("#"):
        issue_id = f"#{issue_id}"
    next_seq = 0
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT MIN(event_seq) FROM takeover_sessions "
                "WHERE repo_key=? AND issue_id=? AND event_seq>?",
                (repo_key, issue_id, event_seq),
            )
            row = c.fetchone()
            next_seq = int(row[0] or 0) if row else 0
    except Exception as e:
        log.warning(f"takeover: query next takeover boundary failed: {e}")
    sql = ("SELECT COUNT(*) FROM events WHERE repo_key=? AND issue_id=? "
           "AND status='skipped_takeover' AND seq>?")
    params: list[Any] = [repo_key, issue_id, event_seq]
    if next_seq > 0:
        sql += " AND seq<?"
        params.append(next_seq)
    try:
        with db_lock:
            c = db.cursor()
            c.execute(sql, params)
            row = c.fetchone()
            return int(row[0] or 0) if row else 0
    except Exception as e:
        log.warning(f"takeover: count skipped dispatches failed: {e}")
        return 0


def skipped_dispatch_message(count: int) -> str:
    return f"本次接管期间已忽略 {int(count or 0)} 条自动派发"


def list_takeovers(repo_key: str, issue_id: str = "", status: str = "active",
                   limit: int = 20) -> list[dict]:
    """按仓库/Issue 查接管会话（面板刷新后仍能找到"接管中"，不依赖浏览器 localStorage）。"""
    sql = "SELECT id, task_id, event_seq, repo_key, issue_id, agent_type, username, status, " \
          "       next_agent, handoff_seq, created_at, updated_at, finished_at, " \
          "       client_session, host, summary, finish_requested_at, token_expires_at, token_issued_at, " \
          "       result_json, lease_expires_at, last_heartbeat_at, generation " \
          "FROM takeover_sessions WHERE repo_key=?"
    args: list[Any] = [repo_key]
    if issue_id:
        sql += " AND issue_id=?"
        args.append(issue_id if str(issue_id).startswith("#") else f"#{issue_id}")
    if status:
        sql += " AND status=?"
        args.append(status)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(max(1, int(limit or 20)))
    # 顺手清理过期会话：token 过期后本地会话已经不可能再发指令，
    # 留着 active_key 会让"接管中"永久挂在面板上（实测 #17 coding 就是这样卡的）
    try:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE takeover_sessions SET status=?, active_key=NULL, updated_at=? "
                      "WHERE status='active' AND token_expires_at > 0 AND token_expires_at < ?",
                      (ST_EXPIRED, _now_iso(), _now()))
            db.commit()
    except Exception as e:
        log.warning(f"takeover: expire stale sessions failed: {e}")
    with db_lock:
        c = db.cursor()
        c.execute(sql, args)
        return [_row_dict(c, r) for r in c.fetchall()]


def node_advanced_detail(repo_key: str, issue_id: str, since_seq) -> dict:
    """探测「链是否已越过本节点」：返回同 issue 里更新的 a2a_event 的 seq/agent_type。

    Issue #2517 补充发现 #2（实测 #19：start 的 cancel 与云端 agent 自然完成同秒发生）：
    下游节点在该 issue 上已开跑，本次接管与它并行。平台语义允许这种接管（finish 层有
    already_dispatched 跳过逻辑），但必须披露，否则端侧以为「链暂停在本节点」。

    时序约束（#2678 复审）：复现 trace 里下游 a2a 是 cancel 之后约 0.5s 才入库的，
    所以调用方必须在 cancel 之后探测；放在 cancel 之前查永远检不出该窗口。
    """
    try:
        since = int(since_seq or 0)
    except (TypeError, ValueError):
        since = 0
    issue_key = str(issue_id or "")
    if not (repo_key and issue_key and since):
        return {}
    if not issue_key.startswith("#"):
        issue_key = f"#{issue_key}"
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT seq, agent_type FROM events WHERE repo_key=? AND issue_id=? "
                "AND seq>? AND event_type='a2a_event' ORDER BY seq DESC LIMIT 1",
                (repo_key, issue_key, since),
            ).fetchone()
    except Exception as e:
        log.warning(f"takeover: node-advanced probe failed (allow-through): {e}")
        return {}
    if not row:
        return {}
    return {"seq": int(row[0]), "agent_type": str(row[1] or "")}


_NODE_ADVANCED_CODE = "node_already_advanced"


def attach_node_advanced(detail: dict, warnings: list, *payloads: dict) -> None:
    """把 node_already_advanced 挂到 warnings（纯 code）+ 各 payload 的 warning_details。

    为什么只追加 code（#2678 复审观察 1）：既有 warnings 元素全是稳定 code
    （skill_no_references / skill_not_found / knowledge_empty / project_info_empty ...），
    端侧按 code 映射本地化文案；把「code + 中文散文 + seq 插值」混进同一个串，端侧会落到
    未知 key 分支。结构化字段（seq / agent_type）一律走 warning_details。

    bundle 与 persist（落库版本）在 build_bundle 里共用同一个 warnings list，所以只追加
    一次即可三处同步；这里仍对各自 payload 的 warnings / warning_details 做一次幂等补齐。
    """
    if not detail:
        return
    if _NODE_ADVANCED_CODE not in warnings:
        warnings.append(_NODE_ADVANCED_CODE)
    structured = {"seq": int(detail.get("seq") or 0),
                  "agent_type": str(detail.get("agent_type") or "")}
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        details = payload.get("warning_details")
        payload["warning_details"] = {
            **(details if isinstance(details, dict) else {}),
            _NODE_ADVANCED_CODE: structured,
        }
        own = payload.get("warnings")
        if isinstance(own, list) and _NODE_ADVANCED_CODE not in own:
            own.append(_NODE_ADVANCED_CODE)


def downstream_event_exists(repo_key: str, issue_id: str, agent_type: str, since_seq: int) -> dict | None:
    """接管结束前探测：下一节点是不是**已经**被派发过。

    为什么必须有：本地会话里 agent 可能自己调了 a2a（prompt 说不要，但模型不一定听），
    这时 finish 再派一次就是同一节点双跑（实测 #18 coding→qa 出现了 999020/999023 两条）。
    """
    if not (repo_key and issue_id and agent_type):
        return None
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, status FROM events WHERE repo_key=? AND issue_id=? AND agent_type=? "
                "AND seq>? AND status IN ('pending','dispatched','running','completed') "
                "ORDER BY seq DESC LIMIT 1",
                (repo_key, issue_id if str(issue_id).startswith("#") else f"#{issue_id}",
                 agent_type, int(since_seq or 0)),
            )
            row = c.fetchone()
        return {"seq": int(row[0]), "status": str(row[1])} if row else None
    except Exception as e:
        log.warning(f"takeover: downstream probe failed: {e}")
        return None


#: 接管 finish 回填真实结论时的补偿归因触发路径（cascade.py 展示层按此区分来源）
TRIGGER_TAKEOVER_FINISH = "takeover_finish"


def _event_columns(c) -> set:
    """events 表列清单（统一走 event_store 的跨库探测，避免各处重复实现）。"""
    from src.domains.runtime.event_store import _events_columns
    return _events_columns(c)


def _mark_issue_done(repo_key: str, issue_number: str, reason: str = "takeover_done") -> None:
    """把 Issue 收敛到完成态（stage=done / status=completed），供场景链末节点复用。"""
    try:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE issue SET status='completed', stage='done', completed_at=?, "
                      "completed_reason=? WHERE repo_key=? AND issue_number=?",
                      (_now_iso(), reason, repo_key, native_issue_number(issue_number)))
            db.commit()
    except Exception as e:
        log.warning(f"takeover: mark issue done failed: {e}")


def event_conclusion_snapshot(event_seq: int) -> dict:
    """读事件在接管 finish 写入前的结论状态（用于判定是否属于级联补偿事件）。

    返回 ``{status, result, cascade_reason}``；缺列 / 查询失败降级为空值。
    """
    _out = {"status": "", "result": "", "cascade_reason": ""}
    if not event_seq:
        return _out
    try:
        with db_lock:
            c = db.cursor()
            cols = _event_columns(c)
            _has_reason = "cascade_reason" in cols
            _sel = "status, result" + (", cascade_reason" if _has_reason else "")
            row = c.execute(f"SELECT {_sel} FROM events WHERE seq=?", (int(event_seq),)).fetchone()
        if row:
            _out["status"] = str(row[0] or "")
            _out["result"] = str(row[1] or "")
            _out["cascade_reason"] = str(row[2] or "") if _has_reason and len(row) > 2 else ""
    except Exception as e:
        log.warning(f"takeover: conclusion snapshot failed seq={event_seq}: {e}")
    return _out


def mark_backfilled_conclusion(event_seq: int, *, prev: dict,
                               prev_task_status: str = "cancelled") -> bool:
    """接管 finish 交回真实结论后，把级联补偿归因改判为「已回填真实结论」。

    Issue #3834：让渡时 cancel_task 会把事件收敛成 REASON_SYNTHESIZED（合成补偿，
    is_agent_conclusion=false）。接管 finish 写入的是用户/本地 agent 的真实结论，
    等价于「原始回报丢失但结论已回填」→ 归因改为 REASON_BACKFILLED，事件重新具备
    真实 Agent 结论资格（展示层 :func:`cascade.display_meta` 据此计入 A2A 链）。
    非补偿事件（普通接管）不做任何改写。
    """
    from src.domains.runtime.engine import cascade as _cascade
    _prev_status = str((prev or {}).get("status") or "")
    _prev_result = str((prev or {}).get("result") or "")
    _prev_reason = str((prev or {}).get("cascade_reason") or "")
    _is_cascade = _cascade.is_compensation_state(event_status=_prev_status,
                                                 result_text=_prev_result,
                                                 cascade_reason=_prev_reason)
    if not (event_seq and _is_cascade):
        return False
    try:
        with db_lock:
            c = db.cursor()
            cols = _event_columns(c)
            # #3834 复审④：cascade_task_status / cascade_prev_event_status 属于
            # cancel 收敛时记录的「原始现场」，改判只补空缺、不覆盖既有值——
            # 避免把 cancel 时记录的 running/dispatched 冲成快照期的 takeover/cancelled。
            _values = (
                ("cascade_reason", _cascade.REASON_BACKFILLED),
                ("report_missing", 1),
                ("triggered_by", TRIGGER_TAKEOVER_FINISH),
                ("cascade_task_status", (prev_task_status or "")[:32]),
                ("cascade_prev_event_status", (_prev_status or "")[:32]),
            )
            _present = {}
            if "cascade_task_status" in cols and "cascade_prev_event_status" in cols:
                _prow = c.execute(
                    "SELECT cascade_task_status, cascade_prev_event_status FROM events WHERE seq=?",
                    (int(event_seq),)).fetchone()
                if _prow:
                    _present = {"cascade_task_status": str(_prow[0] or ""),
                                "cascade_prev_event_status": str(_prow[1] or "")}
            _sets, _params = [], []
            for k, v in _values:
                if k not in cols:
                    continue
                if k in _present and _present[k]:
                    continue
                _sets.append(f"{k}=?")
                _params.append(v)
            if not _sets:
                # 归因列一个都不缺时也视为成功（幂等）
                return True
            c.execute(f"UPDATE events SET {', '.join(_sets)} WHERE seq=?",
                      _params + [int(event_seq)])
            db.commit()
        log.info(f"takeover: event {event_seq} conclusion backfilled "
                 f"(prev={_prev_status or '-'}, trigger={TRIGGER_TAKEOVER_FINISH})")
        return True
    except Exception as e:
        log.warning(f"takeover: backfill conclusion attr failed seq={event_seq}: {e}")
        return False


def _next_agent_from_scene(repo_key: str, issue_number: str,
                           current_agent: str) -> tuple[str, bool]:
    """按场景节点链再解析一次下一节点（id 优先、tag 兜底两口径，覆盖非标准节点写法）。

    返回 ``(next_agent, is_done)``：末节点（``next=done``）会把 Issue 收敛为完成态并返回
    ``("done", True)``，避免「stage 推进成功却无下一节点」的静默断链。
    """
    try:
        from src.api.pipeline_config import get_next_node
        from src.api.session_store import get_issue_scene
        from src.api.pipeline_constants import DISPATCHABLE_AGENTS
        from src.domains.runtime.engine.engine_select import node_matches_agent_role
        scene_id = ""
        try:
            sc = get_issue_scene(repo_key, f"#{issue_number}")
            scene_id = (sc[0] if sc and sc[0] else "") or ""
        except Exception:
            scene_id = ""
        from src.api.pipeline_config import get_pipeline_config
        cfg = get_pipeline_config(scene_id or "default", repo_key=repo_key) or {}
        for n in cfg.get("nodes") or []:
            if not node_matches_agent_role(n, current_agent):
                continue
            _next = (n.get("next") or "").strip()
            if not _next:
                return "", False
            if _next == "done":
                _mark_issue_done(repo_key, issue_number)
                return "done", True
            nxt = get_next_node(scene_id or "default", n.get("id") or current_agent)
            _target = (_next if not nxt else (nxt.get("id") or _next))
            # #3834 复审⑤：next 字符串必须落在可派发集合（标准 agent 角色 or 本场景节点 id/tag）
            # 内才返回，否则按未解析处理——不把不存在的 agent 派出去制造静默黑洞。
            _valid = set(DISPATCHABLE_AGENTS) | {
                (x.get("id") or "").strip() for x in cfg.get("nodes") or []
            } | {(x.get("tag") or "").strip() for x in cfg.get("nodes") or []}
            if (_target or "") not in _valid:
                log.warning(f"takeover: scene next '{_target}' is not dispatchable, "
                             f"treated as unresolved")
                return "", False
            return _target, False
    except Exception as e:
        log.warning(f"takeover: scene next-agent fallback failed: {e}")
    return "", False


def assert_no_active_takeover(repo_key: str, issue_id: str, agent_type: str = "") -> None:
    """防重做守卫：接管中的节点禁止任何派发（A2A / a2a-redo / issues-resume 调用）。"""
    sess = active_takeover_for(repo_key, issue_id, agent_type)
    if sess:
        raise TakeoverError(409, "already_taken_over",
                            f"Issue {issue_id} 正被 {sess.get('username') or '用户'} 接管中（"
                            f"takeover={sess.get('id')}），禁止再次派发")


# ----------------------------------------------------------------------------- bundle

def _issue_row(repo_key: str, issue_number: str) -> dict:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT issue_number, title, status, stage, owner_agent, scene_id, assignee "
                "FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1",
                (repo_key, native_issue_number(issue_number)),
            )
            row = _row_dict(c, c.fetchone())
            return row or {}
    except Exception as e:
        log.warning(f"takeover: load issue failed: {e}")
        return {}


def _segments(repo_key: str, issue_id: str) -> list[dict]:
    try:
        from src.api.event_store import get_events
        evts = get_events(repo_key, issue_id=issue_id, limit=50) or []
        return [{"agent": e.get("agent_type") or "", "seq": e.get("seq") or 0,
                 "status": e.get("status") or ""} for e in evts]
    except Exception as e:
        log.warning(f"takeover: load events failed: {e}")
        return []


SKILL_FILE_MAX_BYTES = 512 * 1024  # 单文件上限：与 issue #5348 本地 references 预算一致
SKILL_TOTAL_BYTES_BUDGET = 512 * 1024  # 技能 references 总字节预算：与本地目录模式同口径
SKILL_MAX_FILES = 50  # references 文件条数上限：与本地目录模式同口径
def _skill_zip_max_bytes() -> int:
    """接管侧技能 zip **原始包体积**上限（与上传侧「解压后总字节」是两个物理量）。

    设计说明：此前直接复用上传侧的 `SKILL_MAX_EXTRACT_BYTES`，
    一枚 env 同时表达「解压后总量」与「压缩包原始体积」两种语义——运维为省内存调小上传
    上限，会连带把接管侧可接受的包体积压到不合理；反之调大又会放大接管侧临时文件落盘量。
    现在默认仍回落到上传侧同值（单点运维、不产生静默漂移），但可用
    `SKILL_TAKEOVER_ZIP_MAX_BYTES` 单独收紧/放宽接管侧，两种语义从此解耦。
    """
    return env_int(
        "SKILL_TAKEOVER_ZIP_MAX_BYTES",
        env_int("SKILL_MAX_EXTRACT_BYTES", 100 * 1024 * 1024,
                why="上传侧技能 zip 解压后总字节上限（zip 炸弹防护）"),
        why="接管侧技能 zip 原始包体积上限；未单独配置时沿用 SKILL_MAX_EXTRACT_BYTES")


SKILL_ZIP_MAX_BYTES = _skill_zip_max_bytes()

#: 技能资产 warnings 的**对外稳定 code 契约**（客户端按 code 映射文案，勿随意改名）。
#: 契约维护：把「客户端消费面」显式登记成单一常量，改名必须同步改这里（测试守护），
#: 而不是散落在各处字符串里靠 review 记。
SKILL_ASSET_WARNING_CODES = frozenset({
    "skill_not_found",              # 平台技能表无此技能
    "skill_inline_only",            # 只有 SKILL.md，没有 references 可交付
    "skill_no_references",          # 有文件但没有 references/
    "skill_obs_unavailable",        # OBS 不可用（storage 未配置/构造失败）
    "skill_obs_read_failed",        # OBS 取件或 zip 打开失败
    "skill_obs_multiple_keys",      # 入队包里有多个 __obs_key__，只取了第一个
    "skill_zip_too_large",          # zip 原始体积超过 SKILL_ZIP_MAX_BYTES
    "skill_files_truncated",        # 条数上限/总字节预算触发截断
    "skill_files_rejected",         # 条目路径越界（../、绝对路径等）
    "skill_files_skipped",          # 单文件超限 / 非 UTF-8 / 解码失败
    "skill_files_parse_failed",     # 入队内联 skill_files JSON 解析失败
    "skill_references_unverified",  # 只拿到 zip_url、包内容未解析，references 未核验
    "skill_assets_error",           # 未能归类的兜底失败
})


def _warn_once(warnings: list[str], code: str) -> None:
    """warnings 只放稳定 code，且同一 code 只出现一次（客户端/测试据此幂等判断）。"""
    if code not in warnings:
        warnings.append(code)


def _safe_skill_rel(name: str) -> str:
    """规范化 zip 内相对路径；拒绝绝对路径、任一父目录段和盘符前缀。"""
    rel = str(name or "").replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    parts = rel.split("/")
    if (not rel or rel.endswith("/") or rel.startswith("/")
            or any(p == ".." for p in parts) or rel.startswith("__MACOSX/")
            or ":" in parts[0]):
        return ""
    return rel


def _unwrap_skill_files(files: dict) -> dict:
    """把 worker 的 {skill: {path: content}} 包装解成 {path: content}。"""
    if (len(files) == 1 and isinstance(next(iter(files.values())), dict)
            and "__obs_key__" not in next(iter(files.values()))):
        wrapped = next(iter(files.values()))
        if wrapped and all(isinstance(v, str) for v in wrapped.values()):
            return wrapped
    return files


def _has_skill_refs(files: dict[str, str]) -> bool:
    return any(("/references/" in k) or ("/reference/" in k)
               or k.startswith("references/") or k.startswith("reference/") for k in files)


def _fetch_obs_to_temp(storage: Any, key: str, tmp_path: str, warnings: list[str]) -> bool:
    """把 OBS 对象落到临时文件；失败只留稳定 code 并返回 False（不抛给上层）。"""
    try:
        if hasattr(storage, "read_file"):
            ok = storage.read_file(key, tmp_path)
        else:  # 兼容仅实现 read_bytes 的测试桩
            raw = storage.read_bytes(key)
            ok = bool(raw)
            if ok:
                with open(tmp_path, "wb") as f:
                    f.write(raw)
    except (OSError, RuntimeError, ValueError, AttributeError) as e:
        log.warning(f"takeover: skill storage read failed key={key}: {e}")
        ok = False
    if not ok:
        _warn_once(warnings, "skill_obs_read_failed")
        return False
    return True


def _take_bytes(text: str, budget: int) -> str:
    """按 UTF-8 字节预算截断文本（本地目录与 OBS 两条链路同一口径）。

    CS1-14 设计说明：本地目录模式此前按字符截断（`text[:budget]`），
    中文 references 实际可交付约 3 倍于预算的字节量，与 OBS 路径按字节计量不一致，
    同一份技能走两条链路体积不同、预算失去约束力。统一到字节预算，常量单点定义
    `SKILL_TOTAL_BYTES_BUDGET`。
    """
    raw = text.encode("utf-8")
    if len(raw) <= budget:
        return text
    return raw[:max(budget, 0)].decode("utf-8", "ignore")


def _zip_files(zf: zipfile.ZipFile, name: str, warnings: list[str]) -> dict[str, str]:
    """从已打开的 zip 取条目：目录/越界/单文件超限/解码失败各自跳过并留稳定 code。"""
    files: dict[str, str] = {}
    budget = SKILL_TOTAL_BYTES_BUDGET
    seen = 0
    for info in zf.infolist():
        if info.is_dir():
            continue
        seen += 1
        if seen > SKILL_MAX_FILES or budget <= 0:
            _warn_once(warnings, "skill_files_truncated")
            break
        rel = _safe_skill_rel(info.filename)
        if not rel:
            _warn_once(warnings, "skill_files_rejected")
            continue
        # OBS 技能 zip 的规范根是 `{skill_name}/`；必须剥掉顶层目录，才能与
        # 内联/本地目录/`materialize_skill_files_atomic` 的扁平键契约一致。
        _parts = rel.split("/")
        if len(_parts) > 1 and _parts[0] == name:
            rel = "/".join(_parts[1:])
            if not rel:
                _warn_once(warnings, "skill_files_rejected")
                continue
        # 设计说明：zip 中央目录的 file_size 只是声明值，
        # `zf.read` 不受它约束——声明写小、实际解压大仍会把整条读进内存绕过上限。
        # 这里按「声明值与剩余预算中较小者 + 1」读取，用**实际字节数**判限。
        want = max(min(SKILL_FILE_MAX_BYTES, budget), 0)
        try:
            with zf.open(info) as fp:
                raw = fp.read(want + 1)
        except (zipfile.BadZipFile, OSError, EOFError, RuntimeError, zlib.error) as e:
            log.warning(f"takeover: skill zip entry unreadable skill={name} file={rel}: {e}")
            _warn_once(warnings, "skill_obs_read_failed")
            continue
        if len(raw) > SKILL_FILE_MAX_BYTES:
            log.warning(f"takeover: skill file too large skill={name} file={rel} bytes>{SKILL_FILE_MAX_BYTES}"
                        f" declared={info.file_size}")
            _warn_once(warnings, "skill_files_skipped")
            continue
        if len(raw) > budget:
            _warn_once(warnings, "skill_files_truncated")
            break
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as e:
            log.warning(f"takeover: skill file decode failed skill={name} file={rel}: {e}")
            _warn_once(warnings, "skill_files_skipped")
            continue
        files[rel] = text
        budget -= len(text.encode("utf-8"))
    return files


def _read_obs_skill(storage: Any, key: str, name: str, warnings: list[str]) -> dict[str, str]:
    """按 zip 解析 OBS 技能包；失败/超限退化为空，告警只留稳定 code。

    先落临时文件再打开，避免 read_bytes 把整个包读进进程内存；单文件/总预算在
    解析后按条目再裁一次（见 `_zip_files`）。
    """
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="grape-skill-", suffix=".zip")
        os.close(fd)
    except OSError as e:
        log.warning(f"takeover: create temp skill zip failed skill={name}: {e}")
        _warn_once(warnings, "skill_obs_read_failed")
        return {}
    try:
        if not _fetch_obs_to_temp(storage, key, tmp_path, warnings):
            return {}
        try:
            zip_size = os.path.getsize(tmp_path)
        except OSError as e:
            log.warning(f"takeover: stat temp skill zip failed skill={name}: {e}")
            _warn_once(warnings, "skill_obs_read_failed")
            return {}
        if zip_size > SKILL_ZIP_MAX_BYTES:
            _warn_once(warnings, "skill_zip_too_large")
            return {}
        try:
            with zipfile.ZipFile(tmp_path) as zf:
                return _zip_files(zf, name, warnings)
        except (zipfile.BadZipFile, OSError, EOFError) as e:
            log.warning(f"takeover: skill zip read failed skill={name}: {e}")
            _warn_once(warnings, "skill_obs_read_failed")
            return {}
    finally:
        try:
            os.unlink(tmp_path)
        except OSError as e:
            log.debug(f"takeover: remove temp skill zip failed path={tmp_path}: {e}")


def _flat_assets(files: dict[str, str], warnings: list[str]) -> dict:
    """把已解出的文件表转成 assets，并统一 references 告警。"""
    has_refs = _has_skill_refs(files)
    if files and not has_refs:
        _warn_once(warnings, "skill_no_references")
    return {"files": files, "has_references": has_refs, "references_verified": True}


def _inline_payload(task: dict, warnings: list[str]) -> dict | None:
    """解析入队内联包；格式非法只告警并返回 None（继续走 OBS/平台链路）。"""
    raw = task.get("skill_files") or "{}"
    try:
        files = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (json.JSONDecodeError, TypeError) as e:
        log.warning(f"takeover: inline skill_files 解析失败，改走 OBS/平台链路: {e}")
        _warn_once(warnings, "skill_files_parse_failed")
        return None
    if not isinstance(files, dict) or not files:
        return None
    return _unwrap_skill_files(files)


def _inline_assets(assets: dict, files: dict[str, str], warnings: list[str]) -> dict:
    """内联包已知内容：references 直接可判，标记已核验。"""
    assets.update({"mode": "inline", "files": files,
                   "has_references": _has_skill_refs(files), "references_verified": True})
    if not assets["has_references"]:
        _warn_once(warnings, "skill_no_references")
    return assets


def _obs_key_assets(assets: dict, files: dict, name: str, warnings: list[str]) -> dict:
    """入队降级格式 {skill: {"__obs_key__": ...}}：换券 + 解析 zip。

    非 OBS 降级格式返回 {} 且不改 assets，由调用方按普通内联包处理。
    """
    obs_keys = [str(v.get("__obs_key__") or "").strip()
                for v in files.values() if isinstance(v, dict)]
    obs_keys = [k for k in obs_keys if k]
    if not obs_keys:
        return {}
    storage, url = None, ""
    try:
        from src.domains.runtime.storage import get_skill_storage
        storage = get_skill_storage()
        url = storage.temporary_url(obs_keys[0]) if storage is not None else ""
    except (OSError, RuntimeError, ValueError, AttributeError) as e:
        log.warning(f"takeover: OBS skill url failed skill={name}: {e}")
    if len(obs_keys) > 1:
        log.warning(f"takeover: multiple OBS skill keys skill={name} count={len(obs_keys)}")
        _warn_once(warnings, "skill_obs_multiple_keys")
    obs_files = _read_obs_skill(storage, obs_keys[0], name, warnings) if storage is not None else {}
    if not (url or obs_files):
        _warn_once(warnings, "skill_obs_unavailable")
        return assets
    assets.update({"mode": "inline" if obs_files else "zip", "zip_url": url,
                   **_flat_assets(obs_files, warnings)})
    if url and not obs_files:
        # 设计说明：zip 未解析出任何文件时无从判断 references，不再凭空认定
        # 已核验。has_references 保持 True（worker 仍需下载 zip，旧行为不回退），同时显式
        # 标 references_verified=false + 稳定告警码。
        assets["has_references"] = True
        assets["references_verified"] = False
        _warn_once(warnings, "skill_references_unverified")
    return assets


def _local_skill_files(md_path: str, warnings: list[str] | None = None) -> dict[str, str]:
    """读本地目录模式的 SKILL.md + references/（预算与条数上限同 OBS 路径）。"""
    warnings = warnings if warnings is not None else []
    files: dict[str, str] = {}
    with open(md_path, "r", encoding="utf-8", errors="replace") as f:
        files["SKILL.md"] = f.read()
    ref_dir = os.path.join(os.path.dirname(md_path), "references")
    if not os.path.isdir(ref_dir):
        return files
    budget, count = SKILL_TOTAL_BYTES_BUDGET, 0
    for root, _dirs, names in os.walk(ref_dir):
        for fn in sorted(names):
            if count >= SKILL_MAX_FILES or budget <= 0:
                _warn_once(warnings, "skill_files_truncated")
                return files
            fp = os.path.join(root, fn)
            rel = os.path.relpath(fp, os.path.dirname(md_path)).replace(os.sep, "/")
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as rf:
                    text = rf.read()
            except OSError as e:
                log.debug(f"takeover: skip unreadable local reference {rel}: {e}")
                continue
            piece = _take_bytes(text, budget)
            if not piece:
                # 零字节 references 也是合法交付；不能因此中止后续文件。
                files[rel] = piece
                count += 1
                continue
            files[rel] = piece
            budget -= len(piece.encode("utf-8"))
            count += 1
    return files


def _platform_assets(task: dict, user: dict, assets: dict, name: str, warnings: list[str]) -> dict:
    """② 平台技能表（OBS zip_url + SKILL.md）→ ③ 本地目录模式。"""
    try:
        repo_key = task.get("repo_key") or ""
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT id, skill_name, agent_type, scope, skill_path, file_path "
                "FROM skill WHERE skill_name=? AND is_active=1 AND ("
                "  (scope='repo' AND owner_id=?) OR scope='official' OR (scope='user' AND owner_id=?)) "
                "ORDER BY CASE scope WHEN 'repo' THEN 1 WHEN 'user' THEN 2 ELSE 3 END LIMIT 1",
                (name, repo_key, str(user.get("id") or "")),
            )
            row = _row_dict(c, c.fetchone())
        if not row:
            warnings.append("skill_not_found")
            return assets
        from src.domains.runtime.storage import get_skill_storage, skill_md_content
        storage = get_skill_storage()
        obj_key = (row.get("file_path") or "").strip()
        if storage is not None and obj_key:
            content = skill_md_content(obj_key, name) or ""
            try:
                zip_url = storage.temporary_url(obj_key)
            except (OSError, RuntimeError, ValueError, AttributeError):
                zip_url = ""
            # 设计说明：只有 zip_url 时 references 未核验（包内条目没读过），显式标注。
            assets.update({"mode": "zip" if zip_url else "inline",
                           "files": {"SKILL.md": content} if content else {},
                           "zip_url": zip_url, "has_references": bool(zip_url),
                           "references_verified": bool(not zip_url)})
            if not zip_url:
                warnings.append("skill_inline_only")
            return assets
        md_path = _resolve_local_skill_md(name, (row.get("skill_path") or "").strip())
        if not (md_path and os.path.isfile(md_path)):
            warnings.append("skill_inline_only")
            return assets
        try:
            files = _local_skill_files(md_path, warnings)
        except OSError as e:
            log.warning(f"takeover: read local skill failed: {e}")
            files = {}
        has_refs = any(k.startswith("references/") for k in files)
        assets.update({"mode": "inline", "files": files,
                       "has_references": has_refs, "references_verified": True})
        if not has_refs:
            warnings.append("skill_no_references")
        return assets
    except Exception as e:
        log.warning(f"takeover: skill assets failed: {e}")
        warnings.append("skill_assets_error")
        return assets


def _resolve_local_skill_md(name: str, skill_path: str) -> str:
    """本地目录模式的 SKILL.md 绝对路径（官方技能按名字解析，否则按 skill_path）。"""
    try:
        from src.kernel.config import SKILLS_DIR, resolve_official_skill_path
        md_path = resolve_official_skill_path(name) or ""
        if md_path or not skill_path:
            return md_path
        cand = skill_path if os.path.isabs(skill_path) else os.path.join(
            SKILLS_DIR, skill_path.replace("/", os.sep))
        cand_md = os.path.join(cand, "SKILL.md")
        return cand_md if os.path.isfile(cand_md) else ""
    except (ImportError, OSError, ValueError):
        return ""


def _skill_assets(task: dict, user: dict, warnings: list[str]) -> dict:
    """技能交付编排：① 入队内联包 → ② 平台 OBS zip_url → ③ 本地目录。"""
    name = (task.get("skill") or "").strip()
    assets: dict[str, Any] = {"name": name, "mode": "none", "files": {}, "zip_url": "",
                              "has_references": False, "references_verified": False}
    if not name:
        return assets
    files = _inline_payload(task, warnings)
    if not files:
        return _platform_assets(task, user, assets, name, warnings)
    obs = _obs_key_assets(assets, files, name, warnings)
    if obs:  # OBS 降级格式或 OBS 不可用（assets 已被写入/告警），不再按内联处理
        return obs
    return _inline_assets(assets, files, warnings)


def _knowledge_assets(task: dict, scene_id: str, warnings: list[str]) -> dict:
    """project_info + knowledge：复用 worker 入队同一函数 collect_knowledge_files。"""
    out: dict[str, Any] = {"project_info": {"files": {}, "urls": {}, "meta": {}},
                           "knowledge": {"files": {}, "urls": {}}}
    try:
        from src.domains.runtime.engine.service import collect_knowledge_files
        collected = collect_knowledge_files(
            task.get("repo_key") or "", agent_type=task.get("agent_type") or "",
            issue_id=task.get("issue_id") or "", scene_id=scene_id or "") or {}
        pi = collected.get("project_info") or {}
        kn = collected.get("knowledge") or {}
        out["project_info"]["meta"] = collected.get("meta") or {}
        urls: dict = {}
        try:
            from src.domains.runtime.storage import get_skill_storage
            storage = get_skill_storage()
            if storage is not None and (pi or kn):
                urls = storage.generate_file_urls({**pi, **kn}) or {}
        except Exception:
            urls = {}
        for rel, item in pi.items():
            content = item.get("content") if isinstance(item, dict) else item
            out["project_info"]["files"][rel] = content or ""
        for rel, item in kn.items():
            content = item.get("content") if isinstance(item, dict) else item
            out["knowledge"]["files"][rel] = content or ""
        for rel, u in urls.items():
            target = out["project_info"] if rel in pi else out["knowledge"]
            target["urls"][rel] = u.get("url") if isinstance(u, dict) else str(u)
        if not pi:
            warnings.append("project_info_empty")
        if not kn:
            warnings.append("knowledge_empty")
    except Exception as e:
        log.warning(f"takeover: knowledge assets failed: {e}")
        warnings.append("knowledge_assets_error")
    return out


# prompt / 日志的字符预算（≈ 8k tokens 量级；实测单任务 prompt 最大 7.8k、日志最大 60k）
PROMPT_CHAR_LIMIT = 32768      # 原任务 prompt：全文，超限走「头 16k + 尾 16k」
HISTORY_CHAR_BUDGET = 32000    # 日志总预算
HISTORY_HEAD_CHARS = 8000      # 头部保留（任务怎么起步的）
HISTORY_MAX_ITEMS = 400        # 条数双上限（先到者生效）
A2A_CONTEXT_LIMIT = 3000
CARRIED_CONTEXT_LIMIT = 4000


def _clip_text(text: str, limit: int = PROMPT_CHAR_LIMIT) -> str:
    """全文优先；超过 limit 才「头一半 + 标记 + 尾一半」，保住开头约束和结尾收尾要求。"""
    if not text:
        return ""
    text = str(text)
    if len(text) <= limit:
        return text
    half = max(1, limit // 2)
    omitted = len(text) - 2 * half
    return (text[:half]
            + f"\n\n…（原文 {len(text)} 字，中间已省略 {omitted} 字）…\n\n"
            + text[-half:])


def _load_event_payload(task: dict) -> dict:
    """取任务关联事件的 payload（A2A 交办原文 / carried_context 都在里面）。"""
    seq = int(task.get("event_seq") or 0)
    if not seq:
        return {}
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT payload FROM events WHERE seq=?", (seq,))
            row = c.fetchone()
        return (json.loads(row[0] or "{}") or {}) if row else {}
    except Exception as e:
        log.warning(f"takeover: load event payload failed: {e}")
        return {}


def _msg_cost(m: dict) -> int:
    return (len(str(m.get("content") or "")) + len(str(m.get("output") or ""))
            + len(str(m.get("tool") or "")))


def _select_history(messages: list[dict], *,
                    budget: int = HISTORY_CHAR_BUDGET, head_chars: int = HISTORY_HEAD_CHARS,
                    max_items: int = HISTORY_MAX_ITEMS) -> tuple[list[dict], dict]:
    """按「字符预算 + 头尾保留」选日志，而不是「最近 200 条」硬上限。

    - 尾部优先（续接主要看最近进展），再补头部（任务起步的需求/计划）；
    - 中间不取，插一条 gap 标记，让模型知道前面还有内容；
    - 有一条超预算的大消息时至少保留它（不能让尾段空掉）。
    """
    items = [m for m in (messages or []) if isinstance(m, dict)]
    total_items = len(items)
    total_chars = sum(_msg_cost(m) for m in items)
    if total_items == 0:
        return [], {"total_items": 0, "included_items": 0, "omitted_items": 0,
                    "total_chars": 0, "included_chars": 0, "truncated": False}

    if total_items <= max_items and total_chars <= budget:
        return items, {"total_items": total_items, "included_items": total_items,
                       "omitted_items": 0, "total_chars": total_chars,
                       "included_chars": total_chars, "truncated": False}

    tail_budget = max(budget - head_chars, budget // 2)
    tail: list[dict] = []
    used = 0
    idx = total_items - 1
    while idx >= 0 and (used < tail_budget or not tail) and len(tail) < max_items:
        cost = _msg_cost(items[idx])
        if tail and used + cost > tail_budget:
            break
        tail.append(items[idx])
        used += cost
        idx -= 1
    tail.reverse()

    head: list[dict] = []
    used_head = 0
    j = 0
    while j <= idx and used_head < head_chars and (len(head) + len(tail)) < max_items:
        cost = _msg_cost(items[j])
        if head and used_head + cost > head_chars:
            break
        head.append(items[j])
        used_head += cost
        j += 1

    omitted = items[j:idx + 1]
    selected = head + [{"type": "gap",
                        "content": f"…（省略 {len(omitted)} 条 / {sum(_msg_cost(m) for m in omitted)} 字）…"}] + tail
    included_items = len(head) + len(tail)
    return selected, {
        "total_items": total_items, "included_items": included_items,
        "omitted_items": total_items - included_items,
        "total_chars": total_chars, "included_chars": used_head + used,
        "truncated": True,
    }


# --------------------------------------------------------------------------- 跨平台脚本

ENV_SCRIPT_KEYS = [
    "GRAPE_SERVER_URL", "GRAPE_CLI_MODE", "GRAPE_BOUND_SKILL", "GRAPE_ISSUE_ID",
    "GRAPE_SCENE_ID", "GRAPE_WORK_BRANCH", "ISSUE_ID", "REPO_FULL_NAME", "REPO_OWNER",
    "REPO_NAME", "ISSUE_NUMBER", "ACCOUNT", "AGENT_NAME", "GRAPE_TAKEOVER_ID",
]

SCRIPT_CWD_MARK = "{{CWD}}"


def normalize_host_os(host_os: str) -> str:
    """归一宿主 OS：windows | darwin | linux（缺省/未知一律 linux，兼容旧客户端）。"""
    v = (host_os or "").strip().lower()
    if v in ("windows", "win32", "win", "windows-nt"):
        return "windows"
    if v in ("darwin", "macos", "mac", "osx", "macosx"):
        return "darwin"
    return "linux"


def _posix_q(v: Any) -> str:
    return "'" + str(v).replace("'", "'\\''") + "'"


def _ps_q(v: Any) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _env_pairs(env: dict) -> list[tuple[str, str]]:
    return [(k, str(env[k])) for k in ENV_SCRIPT_KEYS if env.get(k) not in (None, "")]


_POSIX_REPORT = r'''#!/bin/sh
# 上报一条接管进展（tko_ 身份 → task_messages，actor=你本人）
# 用法: sh .grape-takeover-report.sh "已读完 SKILL.md，计划：1) … 2) …"
dir=$(cd "$(dirname "$0")" && pwd)
[ -f "$dir/.grape-takeover-env.sh" ] && . "$dir/.grape-takeover-env.sh"
tok=$(cat "$dir/.grape-takeover-token" 2>/dev/null || true)
[ -z "$tok" ] && { echo "缺少接管 token（.grape-takeover-token）"; exit 1; }
[ -z "$GRAPE_TAKEOVER_ID" ] && { echo "缺少 GRAPE_TAKEOVER_ID"; exit 1; }
msg=${1:-}
[ -z "$msg" ] && { echo "用法: sh .grape-takeover-report.sh 一句话进展"; exit 1; }
body=$(python3 - "$msg" <<'PY'
import json, sys
m = sys.argv[1]
print(json.dumps({"summary": m, "messages": [{"type": "text", "content": m}]}, ensure_ascii=False))
PY
)
curl -sS -X POST "$GRAPE_SERVER_URL/api/takeover/sessions/$GRAPE_TAKEOVER_ID/progress" \
  -H "content-type: application/json" \
  -H "authorization: Bearer $tok" \
  -d "$body" -o /dev/null -w "progress %{http_code}\n"
'''

_POSIX_FINISH = r'''#!/bin/sh
# 提交完成申请（agent 身份，仅记录不推进）：summary + evidence + git 改动清单
dir=$(cd "$(dirname "$0")" && pwd)
[ -f "$dir/.grape-takeover-env.sh" ] && . "$dir/.grape-takeover-env.sh"
tok=$(cat "$dir/.grape-takeover-token" 2>/dev/null || true)
[ -z "$tok" ] && { echo "缺少接管 token（可能已被用户放弃）"; exit 1; }
[ -z "$GRAPE_TAKEOVER_ID" ] && { echo "缺少 GRAPE_TAKEOVER_ID"; exit 1; }
summary=${1:-}
[ -z "$summary" ] && { echo "用法: sh .grape-takeover-request-finish.sh 一句话结论 [证据]"; exit 1; }
evidence=${2:-}
repo=""
for d in "$dir/repo" "$dir/worktree" "$dir"; do
  [ -e "$d/.git" ] && repo="$d" && break
done
files="[]"; commits="[]"; branch=""
if [ -n "$repo" ]; then
  files=$(git -C "$repo" status --porcelain 2>/dev/null | cut -c4- | grep -v __pycache__ | head -50 | python3 -c 'import json,sys;print(json.dumps([l.strip() for l in sys.stdin if l.strip()],ensure_ascii=False))')
  commits=$(git -C "$repo" log --oneline -3 2>/dev/null | python3 -c 'import json,sys;print(json.dumps([l.strip() for l in sys.stdin if l.strip()],ensure_ascii=False))')
  branch=$(git -C "$repo" rev-parse --abbrev-ref HEAD 2>/dev/null || true)
fi
body=$(python3 - "$summary" "$evidence" "$files" "$commits" "$branch" <<'PY'
import json, sys
s, e, f, c, br = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
def _load(x):
    try:
        return json.loads(x)
    except Exception:
        return []
files, commits = _load(f), _load(c)
actions = ["提交 " + x for x in commits]
if files:
    actions.append("修改 %d 个文件" % len(files))
artifacts = []
if br and br != "HEAD":
    artifacts.append("分支 " + br)
artifacts += files[:10]
artifacts += ["commit " + x.split(" ")[0] for x in commits[:5]]
print(json.dumps({"summary": s, "evidence": e, "files_written": files,
                  "actions": actions, "artifacts": artifacts}, ensure_ascii=False))
PY
)
curl -sS -X POST "$GRAPE_SERVER_URL/api/takeover/sessions/$GRAPE_TAKEOVER_ID/request-finish" \
  -H "content-type: application/json" \
  -H "authorization: Bearer $tok" \
  -d "$body" -o /dev/null -w "request-finish %{http_code}\n"
'''

_PS_REPORT = r'''param([string]$Message)
# 上报一条接管进展（tko_ 身份 -> task_messages）
# 用法: pwsh -ExecutionPolicy Bypass -File .\.grape-takeover-report.ps1 "已读完 SKILL.md，计划：1) …"
$ErrorActionPreference = 'Stop'
$dir = $PSScriptRoot
. (Join-Path $dir '.grape-takeover-env.ps1')
$tok = (Get-Content (Join-Path $dir '.grape-takeover-token') -Raw).Trim()
if (-not $tok) { Write-Error '缺少接管 token（.grape-takeover-token）'; exit 1 }
if (-not $env:GRAPE_TAKEOVER_ID) { Write-Error '缺少 GRAPE_TAKEOVER_ID'; exit 1 }
if (-not $Message) { Write-Error '用法: .\.grape-takeover-report.ps1 "一句话进展"'; exit 1 }
$body = @{ summary = $Message; messages = @(@{ type = 'text'; content = $Message }) } |
        ConvertTo-Json -Depth 4 -Compress
Invoke-RestMethod -Method Post `
  -Uri "$env:GRAPE_SERVER_URL/api/takeover/sessions/$env:GRAPE_TAKEOVER_ID/progress" `
  -Headers @{ authorization = "Bearer $tok" } `
  -ContentType 'application/json; charset=utf-8' `
  -Body ([Text.Encoding]::UTF8.GetBytes($body)) | Out-Null
Write-Host 'progress 200'
'''

_PS_FINISH = r'''param([string]$Summary, [string]$Evidence = '')
# 提交完成申请（agent 身份，仅记录不推进）：summary + evidence + git 改动清单
# 用法: pwsh -ExecutionPolicy Bypass -File .\.grape-takeover-request-finish.ps1 "一句话结论" "证据"
$ErrorActionPreference = 'Stop'
$dir = $PSScriptRoot
. (Join-Path $dir '.grape-takeover-env.ps1')
$tok = (Get-Content (Join-Path $dir '.grape-takeover-token') -Raw).Trim()
if (-not $tok) { Write-Error '缺少接管 token（可能已被用户放弃）'; exit 1 }
if (-not $env:GRAPE_TAKEOVER_ID) { Write-Error '缺少 GRAPE_TAKEOVER_ID'; exit 1 }
if (-not $Summary) { Write-Error '用法: .\.grape-takeover-request-finish.ps1 "一句话结论" [证据]'; exit 1 }

$repo = $null
foreach ($d in @((Join-Path $dir 'repo'), (Join-Path $dir 'worktree'), $dir)) {
  if (Test-Path (Join-Path $d '.git')) { $repo = $d; break }
}
$files = @(); $commits = @(); $branch = ''
if ($repo) {
  $files = @(git -C $repo status --porcelain 2>$null | ForEach-Object { $_.Substring(3).Trim() } |
             Where-Object { $_ -and $_ -notmatch '__pycache__' } | Select-Object -First 50)
  $commits = @(git -C $repo log --oneline -3 2>$null | Where-Object { $_ })
  $branch = (git -C $repo rev-parse --abbrev-ref HEAD 2>$null)
}
$actions = @($commits | ForEach-Object { "提交 $_" })
if ($files.Count -gt 0) { $actions += ("修改 {0} 个文件" -f $files.Count) }
$artifacts = @()
if ($branch -and $branch -ne 'HEAD') { $artifacts += "分支 $branch" }
$artifacts += @($files | Select-Object -First 10)
$artifacts += @($commits | Select-Object -First 5 | ForEach-Object { "commit " + ($_ -split ' ')[0] })

$body = @{ summary = $Summary; evidence = $Evidence; files_written = $files
           actions = $actions; artifacts = $artifacts } | ConvertTo-Json -Depth 5 -Compress
Invoke-RestMethod -Method Post `
  -Uri "$env:GRAPE_SERVER_URL/api/takeover/sessions/$env:GRAPE_TAKEOVER_ID/request-finish" `
  -Headers @{ authorization = "Bearer $tok" } `
  -ContentType 'application/json; charset=utf-8' `
  -Body ([Text.Encoding]::UTF8.GetBytes($body)) | Out-Null
Write-Host 'request-finish 200'
'''


def _script_posix(*, env: dict) -> list[dict]:
    env_lines = ["#!/bin/sh", "# 接管时生成：任务级环境变量（0600）"]
    for k, v in _env_pairs(env):
        env_lines.append("export %s=%s" % (k, _posix_q(v)))
    env_lines.append("export GRAPE_AUTH_FILE=%s" % _posix_q(SCRIPT_CWD_MARK + "/.grape-takeover-token"))
    return [
        {"name": "env", "filename": ".grape-takeover-env.sh", "ext": "sh", "mode": "0600",
         "exec": "source", "content": "\n".join(env_lines) + "\n"},
        {"name": "report", "filename": ".grape-takeover-report.sh", "ext": "sh", "mode": "0700",
         "exec": "sh", "content": _POSIX_REPORT},
        {"name": "request_finish", "filename": ".grape-takeover-request-finish.sh", "ext": "sh",
         "mode": "0700", "exec": "sh", "content": _POSIX_FINISH},
    ]


def _script_windows(*, env: dict) -> list[dict]:
    env_lines = ["# 接管时生成：任务级环境变量（0600）   （写文件时用 UTF-8 with BOM，PowerShell 5.1 解析中文必需）"]
    for k, v in _env_pairs(env):
        env_lines.append("$env:%s = %s" % (k, _ps_q(v)))
    env_lines.append("$env:GRAPE_AUTH_FILE = %s" % _ps_q(SCRIPT_CWD_MARK + "\\.grape-takeover-token"))
    return [
        {"name": "env", "filename": ".grape-takeover-env.ps1", "ext": "ps1", "mode": "0600",
         "exec": "dot-source", "content": "\n".join(env_lines) + "\n"},
        {"name": "report", "filename": ".grape-takeover-report.ps1", "ext": "ps1", "mode": "0700",
         "exec": "pwsh -File", "content": _PS_REPORT},
        {"name": "request_finish", "filename": ".grape-takeover-request-finish.ps1", "ext": "ps1",
         "mode": "0700", "exec": "pwsh -File", "content": _PS_FINISH},
    ]


def build_script_assets(*, host_os: str, env: dict, takeover_id: str = "") -> list[dict]:
    """按宿主 OS 生成接管脚本资产（单一事实源；插件只负责落地 + 替换 {{CWD}}）。"""
    if normalize_host_os(host_os) == "windows":
        return _script_windows(env=env)
    return _script_posix(env=env)


def script_invocation(host_os: str, name: str) -> str:
    """prompt 里给 agent 看的调用形式（与 build_script_assets 同源）。"""
    win = normalize_host_os(host_os) == "windows"
    if name == "env":
        return ". .\\.grape-takeover-env.ps1" if win else "source .grape-takeover-env.sh"
    if name == "report":
        return ('pwsh -ExecutionPolicy Bypass -File .\\.grape-takeover-report.ps1 "…"' if win
                else 'sh .grape-takeover-report.sh "…"')
    if name == "request_finish":
        return ('pwsh -ExecutionPolicy Bypass -File .\\.grape-takeover-request-finish.ps1 "…" "…"' if win
                else 'sh .grape-takeover-request-finish.sh "…" "…"')
    return ""


def render_takeover_prompt(*, repo: str, issue_number: str, agent_type: str, skill: str,
                           cancel_ok: bool, cancel_error: str, task_id: str,
                           workspace_created: bool, cwd: str, skill_ok: bool,
                           has_references: bool, messages: list[dict],
                           original_prompt: str, a2a_context: str = "",
                           carried_context: str = "", history_meta: dict | None = None,
                           project_files: list[str] | None = None,
                           knowledge_files: list[str] | None = None,
                           host_os: str = "") -> str:
    """服务端统一渲染接管 prompt（多平台单一事实源，见设计文档 §8.2）。"""
    _win = normalize_host_os(host_os) == "windows"
    _env_file = ".grape-takeover-env.ps1" if _win else ".grape-takeover-env.sh"
    _env_load = script_invocation(host_os, "env")
    _report_cmd = script_invocation(host_os, "report")
    _finish_cmd = script_invocation(host_os, "request_finish")
    _shell_hint = (r"PowerShell（脚本用 `. .\.grape-takeover-env.ps1` 载入，"
                   r"命令用 `pwsh -ExecutionPolicy Bypass -File ...`）" if _win else
                   "sh/bash（脚本用 `source .grape-takeover-env.sh` 载入）")
    lines: list[str] = [
        "## 任务接管",
        f"你接管了 Issue #{issue_number} 的 {agent_type} 任务。",
        f"仓库: {repo}",
        f"技能: {skill}",
        "接管模式: **交互式** —— 决策点先问用户，不要自行推进。",
        "仓库写操作（标签/负责人/里程碑/评论/PR）由你自己用 `grape` CLI 完成 —— "
        "接管 token（tko_）已被授予**本任务仓库**的 git-repo 权限。",
        f"收尾方式：先用 `{_finish_cmd}` 提交结论，再请用户在前端点「确认完成并交回」。"
        "**不要**直接调 /api/takeover/sessions/{id}/finish —— 那是用户的授权点，agent 调会 403。",
        (f"原任务 {task_id} 已取消，由你在本地继续。"
         if cancel_ok else
         f"原任务 {task_id} 取消失败（{cancel_error}）—— 它可能仍在远端执行，注意避免重复操作。"),
        "",
    ]

    lines += [
        "## 动手之前（重要）",
        "平台侧的取消是即时的，但 worker 要等它**下一次上报**收到 410 才真正 kill 引擎（实测可达数分钟）。",
        "所以这个工作目录里可能出现不是你做的改动：动手前先 `git status` 和 `git log --oneline -3` 看一眼；",
        "发现来历不明的改动，先向用户确认再继续 —— 不要覆盖、回滚或删除你不确定的文件。",
        "",
        "## 工作区",
        f"你的工作目录是 `{cwd}`。",
        f"1) 先 `{_env_load}` 载入任务环境变量（仓库/分支/Issue/token）；"
        "token 同时在 `.grape-takeover-token`（0600），CLI 会通过 `GRAPE_AUTH_FILE` 读取。"
        f"当前宿主环境：{_shell_hint}。",
        f"2) 若目录里**还没有代码**（接管时新建，远端产物未迁移）："
        f"`grape git clone {repo}.git .`；再看 `$GRAPE_WORK_BRANCH` 是否需要切分支"
        "（非空且不存在时从默认分支新建同名分支）。已有代码则跳过。",
        (f"3) 技能已物化到 `.grape-takeover-skills/{skill}/`（含 references/），直接读 SKILL.md 并遵守其中规则"
         f"（`.skills/` 是 worker 的目录，可能已过期或被清理，不要用；下文原始 prompt 里的 `.skills/` 路径请按此条替换）。"
         if (skill_ok and has_references) else
         f"3) 技能主文件在 `.grape-takeover-skills/{skill}/SKILL.md`；需要 references/ 而目录里没有时，"
         "用 `grape skills detail` 取回。"),
    ]
    _pf = [x for x in (project_files or []) if x]
    if _pf:
        lines.append(
            "4) 项目图谱已放在工作目录根部（由平台 codegraph 生成，**开工前先读前两个**）："
            "`project-graph.md`（架构总览 / 模块依赖图 / 核心调用链 / 后台任务与调度 / "
            "错误处理 / 鉴权 / 部署 / 关键文件清单 八段）、"
            "`project-capabilities.md`（技术栈 / 功能面 / API 面 / 集成 / 数据模型 / 配置 六段）、"
            "`.metadata.json`（含 last_commit_sha、graph_version、degraded，可判断图谱是否过期/降级）。"
            "图谱与代码不一致时以 `git log` 为准。"
        )
    lines.append("")

    # 沉淀知识：有就给清单，没有就明说（否则 agent 会以为自己漏看了目录）
    _kf = [x for x in (knowledge_files or []) if x]
    if _kf:
        lines += ["## 项目知识（已沉淀）", "以下文件已放在工作目录，按需阅读：", ""]
        lines += [f"- `{rel}`" for rel in _kf[:20]]
        if len(_kf) > 20:
            lines.append(f"- …（共 {len(_kf)} 个文件）")
        lines.append("")
    else:
        _hint = ("需要项目背景时以上面的项目图谱为准。"
                 if _pf else
                 "需要项目背景时读 README / 目录结构，或用 `grape repo` 查看仓库信息。")
        lines += [
            "## 项目知识（已沉淀）",
            "本仓库暂无已沉淀的 agent 知识（`assets.knowledge` 为空），不必在目录里翻找知识文件；"
            + _hint,
            "",
        ]

    if a2a_context or carried_context:
        lines += ["## 上一节点交办（A2A）", ""]
        if a2a_context:
            lines += [a2a_context, ""]
        if carried_context:
            lines += ["结构化交接：", "```json", carried_context, "```", ""]

    if messages:
        rendered: list[str] = []
        for m in messages:
            t = (m.get("type") or "").strip()
            who = "用户" if (m.get("actor") or "") not in ("", "agent") else ""
            tool = (m.get("tool") or "").strip()
            content = str(m.get("content") or "")[:500]
            output = str(m.get("output") or "")[:500]
            prefix = f"[{who}] " if who else ""
            if t == "step_start":
                rendered.append(f"\n--- {content} ---")
            elif t == "reasoning":
                rendered.append(f"{prefix}[思考] {content}")
            elif t == "text":
                rendered.append(f"{prefix}[回复] {content}")
            elif t == "tool_use":
                rendered.append(f"{prefix}[工具调用] {tool}{(': ' + content) if content else ''}")
            elif t == "tool_result":
                rendered.append(f"{prefix}[工具结果] {content or output}")
            elif t == "error":
                rendered.append(f"{prefix}[错误] {content}")
            elif t == "log":
                rendered.append(f"{prefix}[日志] {content}")
            elif t == "gap":
                rendered.append(f"\n{content}\n")
        if rendered:
            _hm = history_meta or {}
            _title = "## 原任务执行日志"
            if _hm.get("truncated"):
                _title += (f"（共 {_hm.get('total_items', 0)} 条，节选 {_hm.get('included_items', 0)} 条 / "
                           f"{_hm.get('included_chars', 0)} 字，中间已省略）")
            else:
                _title += f"（共 {len(messages)} 条）"
            lines += [_title, "", "\n".join(rendered), ""]
            if _hm.get("truncated"):
                lines += [f"需要更早的日志时按需拉取（不要凭空猜测）："
                          f"`grape task logs --task_id {task_id} --since 0`", ""]

    if original_prompt:
        lines += ["## 原始任务 Prompt（任务入队时的完整 prompt）", "", original_prompt, ""]

    lines += [
        f"请基于以上上下文继续处理 Issue #{issue_number}。",
        "",
        "## 进展上报（必须）",
        f"工作区里有 `{('.grape-takeover-report.ps1' if _win else '.grape-takeover-report.sh')}`，"
        "用它把关键进展写回平台（actor=你本人）：",
        f"  `{_report_cmd}`",
        "时机：① 开工第一条（一句话计划）② 每个关键步骤完成后 ③ 遇到阻塞/需要用户决策时。",
        "不要刷屏：一次一句话，写'做了什么/结果如何'，不要贴大段日志。",
        "这条通道只在接管会话内有效（tko_ 身份），不要拿它调别的接口。",
        "",
        "## 完成后的收尾",
        "1) 先把本节点该做的**仓库写入**做完（用 `grape` CLI，tko_ 已获本仓库权限）：",
        "   例：issue 节点 → 打标签 / 设负责人 / 排里程碑 / 发结论评论；coding 节点 → 推分支 / 开 PR。",
        f"2) 提交完成申请：`{_finish_cmd}`（两个参数：一句话结论 / 证据）",
        "   脚本会把 summary / evidence / 改动文件清单写回平台（仅记录，不推进流水线）。",
        "3) 向用户汇报改了哪些文件、当前状态、还有哪些待确认点，请他点「确认完成并交回」——",
        "   **推进到下一节点必须由用户授权**，不要自行 A2A，也不要自己调 finish 接口。",
        "",
    ]
    return "\n".join(lines)


def _derive_task_cwd(repo_key: str, agent_type: str, task: dict) -> str:
    """任务缺 cwd 时按平台同一规则推导（Issue #3375：含 PR 维度隔离键）。

    env_extra 可能是 dict 或 JSON 字符串（任务行快照），统一走 pr_scope 解析。
    推导失败仅告警，返回空串（保持旧行为，不阻断接管）。
    """
    try:
        from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir
        from src.kernel.pr_scope import pr_number_from_env_extra
        _pr = pr_number_from_env_extra(task.get("env_extra"))
        return get_agent_workdir(repo_key, agent_type, task.get("issue_id") or "", _pr)
    except Exception as e:
        log.warning(f"takeover: derive cwd failed: {e}")
        return ""


def build_bundle(*, task: dict, session_id: str, token: str, token_expires_at: int,
                 user: dict, platform_meta: dict | None = None,
                 cancel_ok: bool = True, cancel_error: str = "",
                 base_url: str = "", host_os: str = "") -> tuple[dict, list[str], dict]:
    """组装 bundle。返回 (bundle, warnings, persist)。

    persist = 需要落 bundle_json 的部分（去掉所有 secrets：token / AK SK / 签名 URL）。
    """
    repo_key = task.get("repo_key") or ""
    issue_number = _issue_num(task.get("issue_id") or "")
    agent_type = task.get("agent_type") or ""
    warnings: list[str] = []
    if cancel_ok:
        # 取消是即时的，但远端引擎要等下一次上报收到 410 才 kill（实测可达数分钟）→
        # 这期间它可能还在写同一个 worktree。不阻塞用户，改成显式警告 + prompt 规则。
        warnings.append("remote_may_still_run")

    if not (task.get("cwd") or "").strip():
        task["cwd"] = _derive_task_cwd(repo_key, agent_type, task)

    issue = _issue_row(repo_key, issue_number)
    scene_id = (issue.get("scene_id") or "").strip()
    if not scene_id:
        try:
            from src.api.session_store import get_issue_scene
            sc = get_issue_scene(repo_key, f"#{issue_number}")
            scene_id = (sc[0] if sc and sc[0] else "") or ""
        except Exception:
            scene_id = ""

    pipeline_cfg: dict = {}
    try:
        from src.api.pipeline_config import get_pipeline_config
        pipeline_cfg = get_pipeline_config(scene_id or "default", repo_key=repo_key) or {}
    except Exception as e:
        log.warning(f"takeover: pipeline config failed: {e}")
        warnings.append("pipeline_config_error")

    nodes = [{"id": n.get("id") or n.get("tag") or "", "tag": n.get("tag") or n.get("id") or "",
              "skill": n.get("skill") or "", "next": n.get("next") or "",
              "handoff": n.get("handoff") or "a2a"}
             for n in (pipeline_cfg.get("nodes") or [])]

    # Issue #4362：claim/takeover 前置提示（不拦截）——把当前节点的 artifacts 声明
    # 塞进 bundle，客户端在动手前就知道 finish 需要哪些产物。
    expected_artifacts = {}
    try:
        from src.domains.runtime.engine.node_artifacts import (
            parse_declaration, resolve_current_node)
        _node, _nw = resolve_current_node(task, pipeline_cfg)
        _decl = parse_declaration(_node) if _node else None
        if _decl:
            expected_artifacts = {"node": (_node.get("id") or _node.get("tag") or ""),
                                  "enforce": _decl.get("enforce"),
                                  "required": _decl.get("required") or [],
                                  "optional": _decl.get("optional") or []}
    except Exception as _ae:
        log.warning(f"takeover: expected_artifacts resolve failed (ignored): {_ae}")

    # —— env：入队快照 + 服务端 fresh env + 接管专用覆盖 ——
    env: dict[str, Any] = {}
    try:
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
        # #3770：带行 id → 存量明文行在该读点也能就地自愈（不只计数）
        env = decrypt_env_extra(task.get("env_extra"),
                                task_id=str(task.get("id") or "")) or {}  # enc:v1（#2423）
    except Exception:
        env = {}
    try:
        from src.domains.runtime.engine.service import _collect_server_env
        fresh = _collect_server_env(task.get("user_id") or 0, task.get("account") or "") or {}
        for k, v in fresh.items():
            env.setdefault(k, v)
    except Exception as e:
        log.warning(f"takeover: fresh env failed: {e}")
        warnings.append("fresh_env_error")

    # 优先用调用方实际访问的地址（request.base_url）：配置里的 worker_connect_url 是给
    # 远端 worker 的（本机常写成 3000），本地接管会话用它必然 connection refused。
    base = (base_url or "").rstrip("/") or env.get("GRAPE_SERVER_URL") or _internal_base_url(0)
    # Issue #4087：REPO_OWNER/REPO_NAME 与事件/chat/autopilot 同源——一律由
    # derive_repo_identity 派生，禁止在此用 repo_key.split 临时拼装：GitLab 子组路径
    # gitlab:grp/sub/proj 会切成 owner=grp、name=sub/proj，gitcode:owner/ 会得到空
    # REPO_NAME（正是 #4087 的 404/405 根因）。env 内已有值（入队快照）时不覆盖。
    from src.kernel.repo_key import derive_repo_identity, from_repo_key
    _tko_full, _tko_owner, _tko_name = derive_repo_identity(from_repo_key(repo_key), repo_key)
    env.update({
        "GRAPE_SERVER_URL": base,
        "GRAPE_SESSION_TOKEN": token,
        "GRAPE_CLI_MODE": "ALL",           # 人是接管者，不再继承 worker 的 WORKER
        "GRAPE_BOUND_SKILL": task.get("skill") or "",
        "REPO_FULL_NAME": env.get("REPO_FULL_NAME") or _tko_full,
        "REPO_OWNER": env.get("REPO_OWNER") or _tko_owner,
        "REPO_NAME": env.get("REPO_NAME") or _tko_name,
        "ISSUE_NUMBER": str(issue_number),
        "AGENT_NAME": agent_type,
        "ISSUE_ID": f"#{issue_number}",
        # 本地会话上报进展/回执用的会话 id（tko_ 身份只允许上报"自己这条"）
        "GRAPE_TAKEOVER_ID": session_id,
    })
    if scene_id:
        env["GRAPE_SCENE_ID"] = scene_id
    # Issue #4362：run_id 贯穿——claim 侧已生成，这里幂等回填并注入执行环境
    # （GRAPE_RUN_ID / GRAPE_GENERATION）；客户端据此写 commit trailer / PR body 标记块。
    try:
        from src.domains.runtime.engine.run_identity import inject_run_env
        inject_run_env(env, task.get("id") or "")
    except Exception as _rie:
        log.warning(f"takeover: inject run env failed (ignored): {_rie}")

    # —— history：字符预算 + 头尾保留（不是「最近 200 条」硬上限） ——
    messages: list[dict] = []
    history_meta: dict = {"total_items": 0, "included_items": 0, "omitted_items": 0,
                          "total_chars": 0, "included_chars": 0, "truncated": False}
    try:
        from src.domains.runtime.engine.service import list_task_messages_recent
        raw_msgs = list_task_messages_recent(task.get("id") or "", limit=1000) or []
        for m in raw_msgs:
            m.setdefault("actor", m.get("actor") or "agent")
        messages, history_meta = _select_history(raw_msgs)
    except Exception as e:
        log.warning(f"takeover: messages failed: {e}")
        warnings.append("history_error")

    # —— A2A 交办：从事件 payload 结构化取（prompt 里那段在长 prompt 中可能被护栏截断） ——
    payload = _load_event_payload(task)
    a2a_context = _clip_text(str(payload.get("context") or ""), A2A_CONTEXT_LIMIT)
    _cc = payload.get("carried_context")
    carried_context = ""
    if _cc:
        try:
            carried_context = _clip_text(json.dumps(_cc, ensure_ascii=False), CARRIED_CONTEXT_LIMIT)
        except Exception:
            carried_context = ""

    # —— assets ——
    skill_assets = _skill_assets(task, user, warnings)
    knowledge = _knowledge_assets(task, scene_id, warnings)

    repo_short = repo_key.split(":", 1)[-1]
    prompt = render_takeover_prompt(
        repo=repo_short, issue_number=issue_number, agent_type=agent_type,
        skill=task.get("skill") or agent_type, cancel_ok=cancel_ok,
        cancel_error=cancel_error, task_id=task.get("id") or "",
        workspace_created=bool((platform_meta or {}).get("workspace_created")),
        cwd=task.get("cwd") or "",
        skill_ok=bool(skill_assets.get("files") or skill_assets.get("zip_url")),
        has_references=bool(skill_assets.get("has_references")),
        messages=messages,
        # project_info / knowledge 的实际文件名：prompt 里要点名让 agent 去读，
        # 否则文件写进了 cwd 但没人知道（原缺口 §8 ①②）
        project_files=sorted(((knowledge.get("project_info") or {}).get("files") or {}).keys()),
        knowledge_files=sorted(((knowledge.get("knowledge") or {}).get("files") or {}).keys()),
        original_prompt=_clip_text(task.get("prompt") or ""),
        a2a_context=a2a_context, carried_context=carried_context,
        history_meta=history_meta,
        host_os=host_os,
    )
    scripts = build_script_assets(host_os=host_os, env=env, takeover_id=session_id)

    # clone 地址单点派生（平台卡 host）；过去写死 gitcode.com，非 gitcode 仓的接管
    # 会给 agent 一个错平台的 clone_url。派生失败留空优于给错地址。
    _proxy_base = str(os.environ.get("GRAPE_GIT_PROXY_BASE") or "").strip()
    try:
        from src.domains.runtime.vcs.clone_endpoint import clone_url as _clone_url
        from src.domains.runtime.vcs.clone_endpoint import proxy_clone_url as _proxy_url

        # P0-1：配置了代理地址时，客户端 clone/push 只走代理，不直连上游、不拿 bot PAT。
        _bundle_clone_url = _proxy_url(repo_key, _proxy_base) if _proxy_base else _clone_url(repo_key)
    except Exception as _clone_err:
        log.warning(f"takeover: clone endpoint resolve failed ({repo_key}): {_clone_err}")
        _bundle_clone_url = ""
    # clone 用户名：basic_password 平台（gitee）只能由本次令牌派生（Issue #6100）；
    # 失败显式留空并记录 error code，不再回退卡 bot_username / owner。
    _bundle_clone_user = ""
    try:
        from src.domains.runtime.vcs.clone_endpoint import bot_token_from_env as _bot_from_env
        from src.domains.runtime.vcs.clone_endpoint import (
            CloneEndpointError as _CloneEndpointError,
        )
        from src.domains.runtime.vcs.clone_identity import username_for_token as _user_for_token

        _bundle_clone_user, _cu_src = _user_for_token(
            (repo_key.split(":", 1)[0] if ":" in repo_key else "gitcode"),
            _bot_from_env(env, repo_key), repo_key)
        log.debug(f"takeover: clone username source={_cu_src}")
    except _CloneEndpointError as _cu_err:
        log.error(f"takeover: clone username unresolved ({repo_key}): "
                  f"code={getattr(_cu_err, 'code', '') or '-'} err={_cu_err}")
    except Exception as _cu_err:  # noqa: BLE001
        log.warning(f"takeover: clone username resolve failed ({repo_key}): {_cu_err}")
    if _proxy_base:
        # 代理 Basic Auth 的用户名固定 tko；密码就是 tko_，不暴露上游账号。
        _bundle_clone_user = "tko"
        # P0-1：代理模式下客户端不再需要上游 bot PAT；从下发 env 中剔除同类键，
        # 避免“代理已开、旧 env 仍把 PAT 带到客户端”的假收口。
        for _k in list(env):
            _ku = str(_k).upper()
            if (_ku.startswith("BOT_") or _ku.endswith("_BOT_TOKEN")
                    or _ku in ("GITCODE_TOKEN", "GITHUB_TOKEN", "GITCODE_API_TOKEN")):
                env.pop(_k, None)
    bundle = {
        "takeover_id": session_id,
        "task": {"id": task.get("id") or "", "repo_key": repo_key, "issue_number": issue_number,
                 "agent_type": agent_type, "skill": task.get("skill") or "",
                 "event_seq": task.get("event_seq") or 0, "runtime_id": task.get("runtime_id") or 0,
                 "server_url": task.get("server_url") or "",
                 "a2a_context": a2a_context, "carried_context": carried_context},
        "issue": {"number": issue_number, "title": issue.get("title") or "",
                  "stage": issue.get("stage") or "", "owner_agent": issue.get("owner_agent") or "",
                  "scene_id": scene_id, "status": issue.get("status") or "",
                  "assignee": issue.get("assignee") or ""},
        "pipeline": {"scene_id": scene_id, "scene_name": pipeline_cfg.get("display_name") or pipeline_cfg.get("name") or "",
                     "nodes": nodes, "segments": _segments(repo_key, f"#{issue_number}"),
                     "issue_stage": issue.get("stage") or ""},
        "workspace": {"repo_full_name": repo_short,
                      "clone_url": _bundle_clone_url,
                      "clone_username": _bundle_clone_user,
                      "branch_hint": env.get("GRAPE_WORK_BRANCH") or "",
                      "work_branch": env.get("GRAPE_WORK_BRANCH") or "",
                      "cwd_hint": task.get("cwd") or ""},
        "instructions": {"prompt": prompt, "mode": "interactive", "template_version": "1",
                         "finish_rules": "完成后由用户点「完成并交回流水线」；不要自行 A2A"},
        # Issue #4362：前置提示（非闸门）——expected_artifacts 只披露、不拦截；
        # 真正的权威校验在 POST /tasks/complete 的 finish 闸门。
        "expected_artifacts": expected_artifacts,
        "env": env,
        "platform": {"host_os": normalize_host_os(host_os),
                     "host_arch": (platform_meta or {}).get("arch") or "",
                     "host_shell": (platform_meta or {}).get("shell") or ""},
        "assets": {"skill": skill_assets, "scripts": scripts, **knowledge},
        "history": {"messages": messages, "window": 200,
                    "truncated": bool(history_meta.get("truncated")),
                    "meta": history_meta},
        "capabilities": {"supports_progress": True, "supports_finish": True,
                         "supports_abort": True, "token_kind": "tko_",
                         "token_expires_at": token_expires_at},
        "warnings": warnings,
    }

    # 落库版本：去掉 secrets（env 里的 token / fresh AK SK、签名 URL、messages 保留）
    safe_env = {k: v for k, v in env.items() if "TOKEN" not in k.upper() and "SECRET" not in k.upper()
                and "KEY" not in k.upper()}
    persist = {
        **{k: bundle[k] for k in ("task", "issue", "pipeline", "workspace", "instructions",
                                  "capabilities", "warnings", "platform")},
        "env": safe_env,
        "assets": {"skill": {**skill_assets, "zip_url": ""},
                   "scripts": scripts,
                   "project_info": {"files": knowledge["project_info"]["files"],
                                    "meta": knowledge["project_info"]["meta"], "urls": {}},
                   "knowledge": {"files": knowledge["knowledge"]["files"], "urls": {}}},
        "history": {"messages": messages[-50:], "window": 200,
                    "truncated": bool(history_meta.get("truncated")), "meta": history_meta},
    }
    return bundle, warnings, persist


# ----------------------------------------------------------------------------- start

def start_takeover(*, repo_key: str, issue_number: str, user: dict,
                   agent_type: str = "", platform: str = "", host: str = "", base_url: str = "",
                   client_version: str = "", supports: dict | None = None,
                   host_os: str = "", host_arch: str = "", host_shell: str = "") -> dict:
    """开始接管（原子）。返回 {session, bundle, reused}；失败抛 TakeoverError。

    错误面约定（P0-2 加固）：本函数对外只抛 TakeoverError —— 未预期异常统一兜成
    `500 internal_error` + `log.exception`（带 repo/issue/agent，日志同一行有 request_id），
    调用方据此返回 `{ok:false, code, message, request_id}`，不再出现「裸 500 + 无堆栈」。
    """
    try:
        return _start_takeover(
            repo_key=repo_key, issue_number=issue_number, user=user,
            agent_type=agent_type, platform=platform, host=host, base_url=base_url,
            client_version=client_version, supports=supports,
            host_os=host_os, host_arch=host_arch, host_shell=host_shell,
        )
    except TakeoverError:
        raise
    except Exception as exc:  # noqa: BLE001 - 兜底：对外统一错误面，异常写日志
        log.exception(
            f"takeover: unexpected failure repo={repo_key} issue=#{issue_number} "
            f"agent={agent_type or '-'}: {exc}"
        )
        raise TakeoverError(500, "internal_error",
                            "服务端内部错误（已记录日志，请附带 request_id 反馈）") from exc


def _start_takeover(*, repo_key: str, issue_number: str, user: dict,
                    agent_type: str = "", platform: str = "", host: str = "", base_url: str = "",
                    client_version: str = "", supports: dict | None = None,
                    host_os: str = "", host_arch: str = "", host_shell: str = "") -> dict:
    """start_takeover 的实现体（不对外；所有分支只抛 TakeoverError）。"""
    from src.kernel.auth_sdk.auth_token import issue_takeover_token, revoke_takeover_token
    from src.domains.runtime.engine import service as rt

    issue_number = _issue_num(issue_number)
    if not repo_key or not issue_number:
        raise TakeoverError(400, "bad_request", "需要 repo_key 与 issue_number")
    issue_id = f"#{issue_number}"

    # ① 已有进行中的接管 → 幂等返回（重新组装 fresh bundle）
    sess = active_takeover_for(repo_key, issue_id, agent_type)
    if sess:
        # 归属校验：_rebuild_for_session 会吊销原 token 并按调用者重签，
        # 不校验就会让同仓库其它用户接管他人会话并踢掉对方 token。
        if not _same_user(sess.get("user_id"), user):
            raise TakeoverError(403, "not_owner", "该接管会话不属于当前用户")
        # S-6：接管会话绑定发起主机；换 host 重连不继承旧 tko_/bundle。
        _old_host = str(sess.get("host") or "").strip()
        _new_host = str(host or "").strip()
        if _old_host and _new_host and _old_host != _new_host:
            raise TakeoverError(403, "host_mismatch",
                                f"该接管会话绑定在 host={_old_host}，当前 host={_new_host}")
        return {"reused": True, "session": sess, "bundle": _rebuild_for_session(sess, user)}

    task = find_running_task(repo_key, issue_number)
    if not task:
        raise TakeoverError(404, "no_running_task", f"没有找到 Issue #{issue_number} 正在运行的任务")
    if agent_type and task.get("agent_type") and agent_type != task.get("agent_type"):
        raise TakeoverError(409, "agent_mismatch",
                            f"该任务属于 {task.get('agent_type')} 节点，不是 {agent_type}")
    if task.get("status") not in ("running", "dispatched", "pending_self_report"):
        raise TakeoverError(409, "already_terminal", f"任务 {task.get('id')} 已终态（{task.get('status')}）")

    task_id = task["id"]
    lock_key = f"takeover:{task_id}"
    # 锁不是硬依赖：kernel 端口未绑定（PortNotBound）/锁表不可达等异常一律降级，
    # 并发窗口最终由 takeover_sessions.active_key 唯一索引兜住（冲突 → 409）。
    # 硬依赖的旧行为是锁一抛就冒泡成裸 500（会话未写、任务未取消），现象为通用「服务器内部错误」。
    lock_held = False
    lock_degraded = False
    try:
        lock_held = bool(acquire_lock(lock_key, ttl=60))
    except Exception as exc:  # noqa: BLE001 - 锁不可用不阻断接管
        lock_degraded = True
        log.warning(f"takeover: distributed lock unavailable for {lock_key}, "
                    f"degrade to active_key unique index: {exc}")
    if not lock_held and not lock_degraded:
        raise TakeoverError(409, "taken_by_other", "另一个接管请求正在处理该任务，请稍后重试")
    try:
        # ② 组装 bundle（在 cancel 之前读 prompt/env/messages，避免与 worker 的写竞争）
        session_id = _TAKEOVER_SESSION_ID_PREFIX + secrets.token_hex(12)
        tok = issue_takeover_token(task_id=task_id, repo_key=repo_key,
                                   agent_type=task.get("agent_type") or "",
                                   user_id=_user_key(user.get("id")))
        if not tok:
            raise TakeoverError(503, "token_issue_failed", "接管 token 签发失败")

        # ③ 占位：同一任务只能一个 active（唯一索引兜底跨进程）
        # Issue #4361：会话创建即写租约三字段——lease 从 now+15min 起、以 token 到期封顶；
        # last_heartbeat_at 记起点。
        _evt_seq = int(task.get("event_seq") or 0)
        _now_i = _now()
        _lease = _lease_expires_at(now=_now_i, token_expires_at=int(tok["expires_at"]))
        # Issue #4361：会话 generation 严格按同事件 MAX+1 单调分配（围栏语义，保持 base 口径）。
        _gen = next_takeover_generation(repo_key, _evt_seq)
        # Issue #4362：run_id 在 claim（start_takeover）时服务端生成（uuid4，幂等），
        # 落 agent_tasks.run_id + takeover_sessions.run_id + 执行环境 GRAPE_RUN_ID
        # （build_bundle 内注入）；agent_tasks.generation 的口径独立于会话 generation，
        # 任何异常不阻断 claim。
        _run_id = ""
        try:
            from src.domains.runtime.engine.run_identity import (
                RunIdConflictError, ensure_task_run)
            # Issue #4913：claim 侧要求 run_id 唯一；冲突显式映射 RUN_ID_CONFLICT，
            # 禁止静默降级为空 run_id 复用。
            _run_id = ensure_task_run(task_id, strict=True)[0]
        except RunIdConflictError as _rc:
            revoke_takeover_token(task_id)
            raise TakeoverError(
                409, "run_id_conflict",
                f"run_id 分配冲突（{_rc.code}），请重试接管",
                extra={"error_code": _rc.code}) from _rc
        except Exception as _re:
            log.warning(f"takeover: ensure_task_run failed task={task_id} (ignored): {_re}")
        try:
            with db_lock:
                c = db.cursor()
                c.execute(
                    "INSERT INTO takeover_sessions "
                    "(id, active_key, task_id, event_seq, repo_key, issue_id, agent_type, user_id, username, "
                    " runtime_id, platform, host, client_version, status, token_sha256, token_expires_at, "
                    " token_issued_at, bundle_json, warnings_json, created_at, updated_at, "
                    " host_os, host_arch, host_shell, "
                    " lease_expires_at, last_heartbeat_at, generation) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (session_id, task_id, task_id, _evt_seq, repo_key, issue_id,
                     task.get("agent_type") or "", _user_key(user.get("id")), user.get("username") or "",
                     int(task.get("runtime_id") or 0), platform or "", host or "", client_version or "",
                     ST_ACTIVE, tok["token_sha256"], int(tok["expires_at"]), _now_i, "", "[]",
                     _now_iso(), _now_iso(),
                     normalize_host_os(host_os), host_arch or "", host_shell or "",
                     _lease, _now_i, _gen),
                )
                db.commit()
        except Exception as e:
            revoke_takeover_token(task_id)
            msg = str(e).lower()
            if "unique" in msg or "duplicate" in msg:
                raise TakeoverError(409, "taken_by_other", "该任务已被他人接管")
            raise TakeoverError(500, "start_failed", f"接管会话写入失败：{e}")

        # S-3：接管建会话落审计（哈希链），便于按 session/task/host 追溯。
        try:
            from src.domains.mgmt.public import log_audit as _log_audit
            _log_audit("takeover_started", user_id=_user_key(user.get("id")), operator_id=_user_key(user.get("id")),
                       detail={"repo_key": repo_key, "session_id": session_id,
                               "task_id": task_id, "issue_id": issue_id,
                               "agent_type": task.get("agent_type") or "",
                               "host": host or "", "generation": _gen})
        except Exception as _ae:  # noqa: BLE001 - 审计失败不阻断接管
            log.warning(f"takeover start audit failed session={session_id}: {_ae}")

        # Issue #4362：run_id 落 takeover session（列缺失/异常静默降级，不阻断 claim）
        if _run_id:
            try:
                from src.domains.runtime.engine.run_identity import bind_takeover_session
                bind_takeover_session(session_id, _run_id)
            except Exception as _be:
                log.warning(f"takeover: bind session run_id failed (ignored): {_be}")
            # events.payload 落 run_id/generation（PR → run_id → event seq 反查链路）
            try:
                from src.domains.runtime.engine.run_identity import merge_event_run_payload
                if int(task.get("event_seq") or 0):
                    merge_event_run_payload(int(task["event_seq"]), _run_id, _gen)
            except Exception as _pe:
                log.warning(f"takeover: merge event run payload failed (ignored): {_pe}")

        # ④ 取消原任务（内部：槽位释放 / 事件级联 cancelled / 撤销 worker tk_）
        cancel_ok, cancel_err = True, ""
        try:
            _skip = rt._SKIP_TAKEOVER_ABORT_ON_CANCEL.set(True)
            try:
                rt.cancel_task(task_id)
            finally:
                rt._SKIP_TAKEOVER_ABORT_ON_CANCEL.reset(_skip)
        except Exception as e:
            cancel_ok, cancel_err = False, str(e)
            log.warning(f"takeover: cancel task {task_id} failed: {e}")

        # ⑤ 事件 → takeover（展示为"进行中"）
        mark_status = ""
        try:
            mark = rt.mark_task_takeover(task_id) or {}
            mark_status = str(mark.get("status") or "")
        except Exception as e:
            log.warning(f"takeover: mark task {task_id} failed: {e}")
            mark_status = "error"

        # ⑥ bundle（cancel_ok 决定 prompt 里的告警文案）
        meta = {"platform": platform, "workspace_created": False, "supports": supports or {},
                "arch": host_arch or "", "shell": host_shell or ""}
        bundle, warnings, persist = build_bundle(
            task=task, session_id=session_id, token=tok["token"],
            token_expires_at=int(tok["expires_at"]), user=user,
            platform_meta=meta, cancel_ok=cancel_ok, cancel_error=cancel_err,
            base_url=base_url, host_os=host_os)
        # ⑥' 竞态探测（Issue #2517 补充发现 #2 / #2678 复审）：必须在 cancel（④）之后执行。
        # 复现 trace 里下游 a2a 是 cancel 之后约 0.5s 才入库的——放在 cancel 之前查会漏掉
        # 整个窗口；这里落在 cancel → bundle 组装之后、落库之前，覆盖 start 全过程的晚到事件。
        # 残余窗口（探测之后才入库）由 finish 侧 downstream_event_exists/already_dispatched
        # 与重连时的同函数复算兜住，不硬拒（对齐平台既有语义）。
        attach_node_advanced(
            node_advanced_detail(repo_key, issue_id, task.get("event_seq")),
            warnings, bundle, persist)

        # ⑦ 回填 bundle 快照（不含 secrets）+ warnings
        try:
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE takeover_sessions SET bundle_json=?, warnings_json=?, updated_at=? WHERE id=?",
                          (json.dumps(persist, ensure_ascii=False), json.dumps(warnings, ensure_ascii=False),
                           _now_iso(), session_id))
                db.commit()
        except Exception as e:
            log.warning(f"takeover: persist bundle failed: {e}")

        sess = get_session(session_id) or {}
        log.info(f"takeover: started {session_id} task={task_id} issue={issue_id} "
                 f"cancel_ok={cancel_ok} mark={mark_status} reused=False")
        return {"reused": False, "session": sess, "bundle": bundle,
                "mark_status": mark_status, "cancel_ok": cancel_ok, "cancel_error": cancel_err}
    finally:
        if lock_held:
            try:
                release_lock(lock_key)
            except Exception as exc:  # noqa: BLE001 - 释放失败只告警：此时事务已提交，不能把成功回滚成 500
                log.warning(f"takeover: release_lock({lock_key}) failed (ignored): {exc}")


def takeover_reconnect_ttl(sess: dict, *, now: int | None = None) -> int:
    """重连可签发的 token 剩余 TTL（秒）。

    Issue #4361/P0：start 的 reused 分支会 revoke 旧 token 后重签。如果每次都按
    now + TAKEOVER_TOKEN_TTL 签发，反复重连可以无限延长，绕过 4h 硬上限。
    这里以会话首次签发时间 ``token_issued_at`` 为锚，重连 TTL 必须同时受
    1h 默认窗口和 4h 总上限约束；返回 0 表示已经达到总上限，调用方必须拒绝重连。
    """
    from src.kernel.auth_sdk.auth_token import TAKEOVER_TOKEN_MAX_TTL, TAKEOVER_TOKEN_TTL

    _now_i = int(now if now is not None else _now())
    issued = int(sess.get("token_issued_at") or 0)
    if issued <= 0:
        # 兼容历史/异常会话：没有首次签发时间时按新会话处理，不能凭空截断。
        return int(TAKEOVER_TOKEN_TTL)
    remaining = issued + int(TAKEOVER_TOKEN_MAX_TTL) - _now_i
    return max(0, min(int(TAKEOVER_TOKEN_TTL), remaining))


def _rebuild_for_session(sess: dict, user: dict) -> dict:
    """重连：重新组装 bundle（fresh env、重签 URL；secrets 只在此刻下发）。"""
    from src.kernel.auth_sdk.auth_token import issue_takeover_token, revoke_takeover_token
    task = get_task(sess.get("task_id") or "")
    if not task:
        raise TakeoverError(404, "task_missing", "原任务已不存在")
    # Issue #4361/P0：重连不是无上限续期。先按首次签发时间算剩余窗口；
    # 已到 24h 上限则拒绝，未到则只签发剩余 TTL（而不是固定 12h）。
    _ttl = takeover_reconnect_ttl(sess)
    if _ttl <= 0:
        raise TakeoverError(409, "max_ttl_reached",
                            "接管 token 已达 4h 总上限，请重新发起接管")
    # 旧 token 撤销后重签（同 session_key 会覆盖语义，简单起见直接换一把新的）
    revoke_takeover_token(task["id"])
    tok = issue_takeover_token(task_id=task["id"], repo_key=task.get("repo_key") or "",
                               agent_type=task.get("agent_type") or "",
                               user_id=_user_key(user.get("id")), ttl=_ttl)
    if not tok:
        raise TakeoverError(503, "token_issue_failed", "接管 token 续签失败")
    bundle, warnings, persist = build_bundle(
        task=task, session_id=sess["id"], token=tok["token"],
        token_expires_at=int(tok["expires_at"]), user=user,
        platform_meta={"platform": sess.get("platform") or "", "workspace_created": False})
    # 重连复算（#2678 复审 Spec 可疑 2）：build_bundle 会重新产出一份 warnings 并覆盖
    # warnings_json —— 若不在重连时重算，start 时披露的 node_already_advanced 重连即丢失，
    # 与「必须披露」的语义和 PR 正文「含持久化 warnings_json」不符。
    # 这里按当前库状态复算一次（事件只会越积越多，重算不会漏掉首次 start 的披露）。
    attach_node_advanced(
        node_advanced_detail(task.get("repo_key") or "", sess.get("issue_id") or "",
                             task.get("event_seq")),
        warnings, bundle, persist)
    # 重连同样是一次心跳：刷新租约（以重签后的 token 到期封顶，Issue #4361）。
    _hb = _now()
    _lease = _lease_expires_at(now=_hb, token_expires_at=int(tok["expires_at"]))
    try:
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE takeover_sessions SET token_sha256=?, token_expires_at=?, bundle_json=?, "
                      "warnings_json=?, lease_expires_at=?, last_heartbeat_at=?, updated_at=? WHERE id=?",
                      (tok["token_sha256"], int(tok["expires_at"]),
                       json.dumps(persist, ensure_ascii=False),
                       json.dumps(warnings, ensure_ascii=False),
                       _lease, _hb, _now_iso(), sess["id"]))
            db.commit()
    except Exception as e:
        log.warning(f"takeover: persist reconnect failed: {e}")
    return bundle


def attach_client_session(*, session_id: str, user: dict, client_session: str,
                          host: str = "", client_version: str = "") -> dict:
    """记录本地 dsh session id（面板"打开本地会话"用；多端时配合 host 区分机器）。"""
    sess = get_session(session_id)
    if not sess:
        raise TakeoverError(404, "not_found", "接管会话不存在")
    if not _same_user(sess.get("user_id"), user):
        raise TakeoverError(403, "not_owner", "该接管会话不属于当前用户")
    cs = (client_session or "").strip()[:128]
    # Issue #4361：attach 也是心跳——同一事务内刷新租约（active 会话才刷新）。
    _now_i = _now()
    _is_active = str(sess.get("status") or "") == ST_ACTIVE
    _lease = _lease_expires_at(now=_now_i,
                               token_expires_at=int(sess.get("token_expires_at") or 0))
    try:
        with db_lock:
            c = db.cursor()
            if _is_active:
                c.execute("UPDATE takeover_sessions SET client_session=?, host=COALESCE(NULLIF(?, ''), host), "
                          "client_version=COALESCE(NULLIF(?, ''), client_version), "
                          "lease_expires_at=?, last_heartbeat_at=?, updated_at=? WHERE id=?",
                          (cs, host or "", client_version or "", _lease, _now_i,
                           _now_iso(), session_id))
            else:
                c.execute("UPDATE takeover_sessions SET client_session=?, host=COALESCE(NULLIF(?, ''), host), "
                          "client_version=COALESCE(NULLIF(?, ''), client_version), updated_at=? WHERE id=?",
                          (cs, host or "", client_version or "", _now_iso(), session_id))
            db.commit()
    except Exception as e:
        raise TakeoverError(500, "attach_failed", f"记录本地会话失败：{e}")
    return {"ok": True, "client_session": cs,
            **({"lease_expires_at": _lease, "last_heartbeat_at": _now_i} if _is_active else {})}


def renew_takeover_session(*, session_id: str, user: dict) -> dict:
    """续期（剩余 <15min 且未到 4h 上限时）。不换 token，只延长 expires_at。

    Issue #4361：renew 同时是心跳路径 —— 无论 token 是否续期成功都刷新租约；
    token 续期后租约上限随新 token 到期时间抬升。
    """
    from src.kernel.auth_sdk.auth_token import (TAKEOVER_RENEW_WINDOW, TAKEOVER_TOKEN_MAX_TTL,
                                    TAKEOVER_TOKEN_TTL, renew_takeover_token)
    sess = get_session(session_id)
    if not sess:
        raise TakeoverError(404, "not_found", "接管会话不存在")
    if not _same_user(sess.get("user_id"), user):
        raise TakeoverError(403, "not_owner", "该接管会话不属于当前用户")
    if sess.get("status") != ST_ACTIVE:
        return {"renewed": False, "status": sess.get("status"), "remaining": 0}

    now = _now()
    exp = int(sess.get("token_expires_at") or 0)
    remaining = max(0, exp - now)
    if remaining > TAKEOVER_RENEW_WINDOW:
        _lease = renew_takeover_lease(sess, now=now)
        return {"renewed": False, "remaining": remaining, "expires_at": exp,
                "reason": "not_needed", **_lease}

    issued = int(sess.get("token_issued_at") or 0) or now
    new_exp = min(now + TAKEOVER_TOKEN_TTL, issued + TAKEOVER_TOKEN_MAX_TTL)
    if new_exp <= now:
        _lease = renew_takeover_lease(sess, now=now)
        return {"renewed": False, "remaining": remaining, "expires_at": exp,
                "reason": "max_ttl_reached", **_lease}

    renew_takeover_token(sess.get("task_id") or "", new_exp)
    # token 新到期时间与租约同一条 UPDATE 原子落库；复用租约函数的状态守卫 + rowcount 口径。
    _lease = renew_takeover_lease(sess, now=now, persist_token_expires_at=int(new_exp))
    if _lease:
        return {"renewed": True, "remaining": new_exp - now, "expires_at": new_exp, **_lease}
    # 会话在续期过程中被并发收尾/回收：token 已续但租约未写，如实返回未续租。
    log.info(f"takeover: renew session={session_id} raced to inactive; lease not persisted")
    return {"renewed": False, "remaining": remaining, "expires_at": exp,
            "reason": "not_active"}


# ----------------------------------------------------------------------------- finish / abort

def _advance_stage(repo_key: str, issue_number: str, current_agent: str) -> tuple[str, bool]:
    """按场景节点链推进 stage。返回 (next_agent, is_done)。"""
    from src.api.session_store import get_issue_scene, set_issue_stage
    scene_id = ""
    try:
        sc = get_issue_scene(repo_key, f"#{issue_number}")
        scene_id = (sc[0] if sc and sc[0] else "") or ""
    except Exception as _e:
        log.debug(f"takeover.py best-effort skipped: {_e}")
    nodes: list[dict] = []
    try:
        from src.api.pipeline_config import get_pipeline_config
        cfg = get_pipeline_config(scene_id or "default", repo_key=repo_key) or {}
        nodes = cfg.get("nodes") or []
    except Exception as e:
        log.warning(f"takeover: advance stage config failed: {e}")
    next_agent, handoff = "", "a2a"
    for n in nodes:
        if (n.get("id") or n.get("tag")) == current_agent:
            next_agent = n.get("next") or ""
            handoff = n.get("handoff") or "a2a"
            break
    if not next_agent:
        return "", False          # 场景里找不到该节点：不动 stage，交给人
    if next_agent == "done":
        _mark_issue_done(repo_key, issue_number)
        return "done", True
    try:
        # owner_agent 记录"现在轮到谁"，写 takeover 会让需求中心显示成不存在的 agent
        set_issue_stage(repo_key, f"#{issue_number}", next_agent, next_agent)
    except Exception as e:
        log.warning(f"takeover: set_issue_stage({next_agent}) failed: {e}")
    return next_agent, False


# 业务/general 内部基址（health-only；bundle env 的 GRAPE_SERVER_URL 回退用）。
_BUSINESS_BASE_CACHE = ""
# A2A 派发基址：只缓存「/api/health 可达 + POST /api/a2a 路由可用」双重校验通过的基址。
_A2A_DISPATCH_BASE_CACHE = ""


def _dedupe_bases(values: list[str]) -> list[str]:
    """候选基址去重（保序）；只保留 http:// / https:// 绝对地址。"""
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        b = (v or "").strip().rstrip("/")
        if b.startswith(("http://", "https://")) and b not in seen:
            seen.add(b)
            out.append(b)
    return out


def _base_is_loopback(base: str) -> bool:
    """基址是否指向本机回环（localhost / 127.0.0.0/8 / ::1）。

    本机 worker 同样 ``runtime_id>0``，其回连基址是 ``127.0.0.1:<本进程端口>``；
    这类基址旁通常还有同机其它进程（如 event 38082）可派发，必须按本机候选重选，
    不能当作远程 worker 只做 best-effort。
    """
    try:
        from urllib.parse import urlsplit
        host = (urlsplit((base or "").strip()).hostname or "").strip().lower()
    except Exception:
        return False
    if not host:
        return False
    if host in ("localhost", "::1"):
        return True
    return host.startswith("127.")


def _internal_base_url(runtime_id: int = 0) -> str:
    """内部业务自调用的基址（health-only）。

    本机任务优先 127.0.0.1；端口不能信任 config（本地实测 GRAPE_PORT 未设时 config 给 3000，
    但 uvicorn 实际跑在 8000）——所以按候选端口探活 /api/health，取第一个通的并缓存。
    A2A 派发不走这里（见 ``_a2a_dispatch_base``）：业务 API 与 A2A 可能不在同一进程。
    """
    global _BUSINESS_BASE_CACHE
    if _BUSINESS_BASE_CACHE:
        return _BUSINESS_BASE_CACHE
    if int(runtime_id or 0) <= 0:
        import httpx
        cands: list[str] = []
        for v in (os.environ.get("GRAPE_INTERNAL_URL"), os.environ.get("PORT"),
                  os.environ.get("GRAPE_PORT")):
            if v:
                cands.append(v if str(v).startswith("http") else f"http://127.0.0.1:{v}")
        try:
            cands.append(f"http://127.0.0.1:{_local_port()}")
        except Exception as _e:
            log.debug(f"takeover.py best-effort skipped: {_e}")
        cands += ["http://127.0.0.1:8000", "http://127.0.0.1:3000"]
        for base in _dedupe_bases(cands):
            try:
                # 2.5s：finish 时同进程可能正持着 db_lock（health 若查库会排队），
                # 0.8s 会把「自己在忙」误判成「端口不通」
                r = httpx.get(f"{base}/api/health", timeout=2.5)
                if r.status_code < 500:
                    _BUSINESS_BASE_CACHE = base
                    log.info(f"takeover: internal base = {base}")
                    return base
            except Exception as _e:
                log.debug(f"takeover best-effort skipped: {_e}")
                continue
        # 本机任务：探活全失败也只用本机地址，绝不回退公网/配置域名
        # （实测 config 的 worker_connect_url = http://localhost:3000，本机没人监听）
        # 兜底端口取本部署的既定端口 8000（systemd uvicorn --port 8000）。
        _BUSINESS_BASE_CACHE = "http://127.0.0.1:8000"
        log.warning(f"takeover: health probe all failed, fallback {_BUSINESS_BASE_CACHE}")
        return _BUSINESS_BASE_CACHE
    try:
        from src.kernel.prompt_builder import _resolve_server_url
        base = (_resolve_server_url(int(runtime_id or 0)) or "").rstrip("/")
    except Exception:
        base = ""
    if base:
        _BUSINESS_BASE_CACHE = base
    return base or f"http://127.0.0.1:{_local_port()}"


def _dispatch_base_candidates() -> list[str]:
    """A2A 派发基址候选（显式内部地址 > 服务端口映射 > 注册表 > 本进程端口 > 兜底）。

    服务端口映射/环境变量名与 ``src.kernel.gsb.client`` 同源（直接导入
    ``_FALLBACK_PORT`` / ``_ENV_URL_MAP``，不另存一份表），避免两处漂移；注册表来源
    复用 ``list_instances()``。本函数只补充 A2A 派发特有的环境变量优先级与角色遍历
    顺序。角色顺序优先取 A2A 实际挂载角色（event），避免本进程（如 mgmt）的 health-only
    候选抢在正确端口之前命中，导致 POST /api/a2a 拿 405。
    """
    cands: list[str] = []
    for v in (os.environ.get("GRAPE_INTERNAL_URL"),
              os.environ.get("GRAPE_A2A_PORT"), os.environ.get("GRAPE_EVENT_PORT"),
              os.environ.get("EVENT_PORT")):
        if v:
            cands.append(v if str(v).startswith("http") else f"http://127.0.0.1:{v}")
    try:
        from src.kernel.gsb.client import _ENV_URL_MAP as _role_env_urls
        from src.kernel.gsb.client import _FALLBACK_PORT as _role_ports
    except Exception:
        _role_env_urls, _role_ports = {}, {}
    roles = ("event", "runtime", "worker", "mgmt", "insight")
    for role in roles:
        env_key = _role_env_urls.get(role)
        v = os.environ.get(env_key) if env_key else None
        if v:
            cands.append(v if str(v).startswith("http") else f"http://127.0.0.1:{v}")
        port = _role_ports.get(role)
        if port:
            cands.append(f"http://127.0.0.1:{port}")
    for role in roles:
        try:
            from src.kernel.gsb.registry import list_instances
            for row in list_instances(role):
                base = (row.get("base_url") or "").rstrip("/")
                if base:
                    cands.append(base)
        except Exception as _e:
            log.debug(f"takeover.py best-effort skipped: {_e}")
            break
    for v in (os.environ.get("PORT"), os.environ.get("GRAPE_PORT")):
        if v:
            cands.append(v if str(v).startswith("http") else f"http://127.0.0.1:{v}")
    try:
        cands.append(f"http://127.0.0.1:{_local_port()}")
    except Exception as _e:
        log.debug(f"takeover.py best-effort skipped: {_e}")
    cands += ["http://127.0.0.1:8000", "http://127.0.0.1:3000"]
    return _dedupe_bases(cands)


def _probe_dispatchable(base: str, timeout: float = 2.5) -> tuple[bool, str]:
    """双重校验候选基址：``/api/health`` 可达 且 ``POST /api/a2a`` 路由存在。

    只有 POST 能区分「无路由 404/405」与「端点存在但缺参 400」。辅助进程的
    health 可能 200 但没有 a2a 路由（如 mgmt / insight），这类候选必须排除。
    返回 ``(是否可派发, 诊断串)``，诊断串含端口/状态码，供 warning 观测。
    """
    import httpx
    base = (base or "").rstrip("/")
    if not base:
        return False, "empty base"
    try:
        h = httpx.get(f"{base}/api/health", timeout=timeout)
        h_code = int(h.status_code)
    except Exception as e:
        return False, f"health unreachable: {e}"
    if h_code >= 500:
        return False, f"health HTTP {h_code}"
    try:
        # 空 payload：真实端点返回 400（端点存在、不落账），无路由返回 404/405。
        p = httpx.post(f"{base}/api/a2a", json={}, timeout=min(timeout, 1.5))
        p_code = int(p.status_code)
    except Exception as e:
        return False, f"health HTTP {h_code}; a2a unreachable: {e}"
    if p_code in (404, 405):
        return False, f"health HTTP {h_code} but a2a route missing HTTP {p_code}"
    if 300 <= p_code < 400:
        return False, f"health HTTP {h_code} but a2a redirected HTTP {p_code}"
    if p_code >= 500:
        return False, f"health HTTP {h_code} but a2a route error HTTP {p_code}"
    return True, f"health HTTP {h_code}, a2a HTTP {p_code}"


def _select_local_a2a_base(preferred: list[str] | None,
                           excluded: set[str]) -> str:
    """本机扫描 A2A 候选并重选（只缓存双重校验通过的基址）。

    命中进程级缓存/``preferred``（本机 worker 的回连基址）优先，其次扫描
    ``_dispatch_base_candidates()``；405/404 候选排除并输出 warning；全部不可派发时
    不缓存错误基址，仅本次回退本机既定端口，由调用方按失败语义上报。
    """
    global _A2A_DISPATCH_BASE_CACHE
    cached = (_A2A_DISPATCH_BASE_CACHE or "").rstrip("/")
    if cached and cached not in excluded:
        return cached
    for base in _dedupe_bases(list(preferred or []) + _dispatch_base_candidates()):
        if base in excluded:
            continue
        ok, detail = _probe_dispatchable(base)
        if ok:
            _A2A_DISPATCH_BASE_CACHE = base
            log.info(f"takeover: a2a dispatch base = {base} ({detail})")
            return base
        log.warning(f"takeover: skip a2a dispatch candidate {base} ({detail})")
    fallback = f"http://127.0.0.1:{_local_port()}"
    if fallback.rstrip("/") in excluded:
        fallback = "http://127.0.0.1:8000"
    log.warning(f"takeover: no dispatchable a2a candidate; fallback {fallback} (not cached)")
    return fallback


def _a2a_internal_base(runtime_id: int = 0, exclude: set[str] | None = None) -> str:
    """内部派发基址（只缓存双重校验通过的基址）。

    ``runtime_id > 0`` 既可能是远程 worker，也可能是本机 worker（``last_ip=127.0.0.1``
    或 ``credential_id=0``）。判据组合 ``_runtime_is_local()`` 与回连基址是否回环：
    - 本机 worker：与 ``runtime_id=0`` 一致，把回连基址并进本机候选做 health + POST
      双重校验并重选（405 后排除坏基址也能换到同机 event 端口）；
    - 真远程 worker：本机 127.0.0.1 候选不可达，只校验回连基址，通过则缓存，
      不可派发则 warning 并最佳努力返回该基址（不缓存），由外层按失败上报。
    """
    global _A2A_DISPATCH_BASE_CACHE
    excluded = {(b or "").rstrip("/") for b in (exclude or set())}
    if int(runtime_id or 0) > 0:
        try:
            from src.kernel.prompt_builder import (_resolve_server_url,
                                                   _runtime_is_local)
            base = (_resolve_server_url(int(runtime_id)) or "").rstrip("/")
            local = _runtime_is_local(int(runtime_id))
        except Exception:
            base, local = "", None
        # locality 未知（None）时以回环地址为判据，避免把本机 worker 误当远程。
        is_local_worker = bool(local) or _base_is_loopback(base)
        if not is_local_worker:
            if base:
                if base in excluded:
                    # 405 重选时被排除：远程没有其它 A2A 进程可换，返回原基址让调用方上报
                    log.warning(f"takeover: no alternative remote a2a base; keep {base}")
                    return base
                ok, detail = _probe_dispatchable(base)
                if ok:
                    _A2A_DISPATCH_BASE_CACHE = base
                    log.info(f"takeover: a2a dispatch base = {base} ({detail})")
                    return base
                log.warning(f"takeover: skip a2a dispatch candidate {base} ({detail})")
                # 远程 worker：本机 127.0.0.1 候选不可达，仍按回连基址最佳努力派发（不缓存）
                log.warning(f"takeover: a2a dispatch base {base} unverified; "
                            "best-effort use remote server_url (not cached)")
                return base
            return f"http://127.0.0.1:{_local_port()}"
        # 本机 worker 回环：回连基址并入候选，扫描重选而不是 best-effort 打坏地址
        return _select_local_a2a_base([base] if base else [], excluded)
    return _select_local_a2a_base([], excluded)


def _a2a_dispatch_base(runtime_id: int = 0, exclude: set[str] | None = None) -> str:
    """A2A 派发基址：显式配置可信，``server_url`` 回退必须双重校验。

    与开放 PR !2020 协同：保留其「task_a2a_api_url > 网关 /a2a 前缀 >
    server_base_url」显式优先顺序。差异（Issue #3910）：
    - ``explicit_a2a_api_url`` / ``gateway_prefix_a2a`` 可信任，直接返回；
    - ``runtime_server_url_fallback`` 不可信任（四进程下常是本进程 mgmt 端口），
      本机需做 health + POST /api/a2a 双重校验，不可派发则 warning 并排除后扫描候选；
      ``runtime_id>0`` 同样交由 ``_a2a_internal_base`` 区分本机 worker（回环基址，
      扫描重选）与真远程 worker（仅校验回连基址、best-effort）。
    ``exclude`` 用于 405 后排除坏基址重选。

    Issue #4345：候选编排已下沉 ``src.api.a2a_dispatch.resolve_a2a_dispatch_target``，
    与人工「重派」共用同一解析器（单向依赖，避免两份实现再次漂移）；本函数保留为
    返回 ``base`` 的兼容入口，探测原语（``_probe_dispatchable`` /
    ``_a2a_internal_base`` / 进程级缓存）仍是本模块唯一实现。
    """
    try:
        from src.api.a2a_dispatch import resolve_a2a_dispatch_target
        return resolve_a2a_dispatch_target(int(runtime_id or 0),
                                           exclude=exclude)["base"]
    except Exception as _e:  # noqa: BLE001 — 共享解析器异常仍须回退本机候选
        log.debug(f"takeover: shared a2a resolver unavailable: {_e}")
        return _a2a_internal_base(int(runtime_id or 0), exclude=exclude)


def _dispatch_next(*, repo_key: str, issue_number: str, next_agent: str, context: str,
                   runtime_id: int, auth_headers: dict | None,
                   base_url: str = "") -> dict:
    """派发下一节点（内部 HTTP 调 /api/a2a，与 resume 同路径；失败可重试）。

    目标地址取 ``_a2a_dispatch_base()``：显式 A2A 配置优先，回退路径做
    health + POST /api/a2a 双重校验（避免命中无 a2a 路由的辅助服务端口）。
    405 命中时清缓存、在候选集内排除坏基址重选并重试一次。
    调用方传入的 base_url 来自 ``request.base_url``，可被 Host 头伪造，
    用作 SSRF 跳板会把调用方凭据发给攻击者控制的主机，因此这里显式忽略。
    """
    global _A2A_DISPATCH_BASE_CACHE
    import httpx
    base = _a2a_dispatch_base(int(runtime_id or 0)).rstrip("/")
    url = f"{base.rstrip('/')}/api/a2a"
    body = {"agent": next_agent,
            "payload": {"repository": repo_key.split(":", 1)[-1],
                        "issue_number": str(issue_number),
                        "context": (context or "")[:800]}}
    headers = {"content-type": "application/json"}
    for k, v in (auth_headers or {}).items():
        headers.setdefault(k, v)
    last_err = ""
    for attempt in (1, 2):
        try:
            r = httpx.post(url, json=body, headers=headers, timeout=15.0)
            if r.status_code < 400:
                data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                seq = 0
                try:
                    seq = int((data.get("response") or {}).get("seq") or data.get("seq") or 0)
                except Exception:
                    seq = 0
                return {"ok": True, "seq": seq, "status": r.status_code}
            last_err = f"HTTP {r.status_code}: {r.text[:200]}"
            if int(r.status_code) == 405 and attempt == 1:
                # 缓存/竞态导致仍命中无 a2a 路由的基址：清缓存，排除坏基址后重选重试一次
                _A2A_DISPATCH_BASE_CACHE = ""
                new_base = _a2a_dispatch_base(int(runtime_id or 0),
                                              exclude={base}).rstrip("/")
                if new_base and new_base != base:
                    log.warning(f"takeover: a2a dispatch 405 at {base}; "
                                f"retry with reselected base {new_base}")
                    base = new_base
                    url = f"{base}/api/a2a"
                    continue
                log.warning(f"takeover: a2a dispatch 405 at {base}; no alternative candidate")
        except Exception as e:
            last_err = str(e)
        if attempt == 1:
            time.sleep(1)
    return {"ok": False, "error": last_err}


def request_finish(*, session_id: str, user: dict, summary: str = "", evidence: str = "",
                   files_written: list | None = None, actions: list | None = None,
                   artifacts: list | None = None, next_step: str = "",
                   issue_summary: str = "", generation: int | None = None) -> dict:
    """本地 agent 提交"完成申请"（不推进流水线，派发仍由用户点确认）。

    为什么要这一步：finish 是 user_scope（tko_ 调不动，403），而 agent 才是知道
    这次接管具体做了什么的人。所以把"提交内容"和"授权推进"拆开：
      agent（tko_）→ request-finish 写 summary/evidence/files；
      用户（user_scope）→ finish 才做事件终态 + stage 推进 + 派发。
    """
    sess = get_session(session_id)
    if not sess:
        raise TakeoverError(404, "not_found", "接管会话不存在")
    if is_takeover_session(user):
        from src.kernel.auth_sdk.auth_token import takeover_session_key as _tko_key
        if str(user.get("session_key") or "") != _tko_key(sess.get("task_id") or ""):
            raise TakeoverError(403, "not_owner", "该接管 token 不属于此会话")
    elif not _same_user(sess.get("user_id"), user):
        raise TakeoverError(403, "not_owner", "该接管会话不属于当前用户")
    # Issue #4361：旧代写完成内容同样拒收（围栏在状态判定之前，被 sweeper 回收的旧代
    # 也返回 stale_run 而不是笼统 not_active）。
    assert_run_generation(sess, generation)
    if sess.get("status") != ST_ACTIVE:
        raise TakeoverError(409, "not_active", f"接管会话已结束（{sess.get('status')}）")

    import json as _json
    files = [str(f)[:256] for f in (files_written or [])][:50]
    # 结构化结论（与 worker 的 POST /api/tasks/complete 同构）：
    #   conclusion / actions / artifacts / next_step / issue_summary
    # agent 没显式给 actions/artifacts 时，从 evidence 按行拆出来兜底，保证详情页不是一片空白。
    _acts = [str(a)[:300] for a in (actions or [])][:30]
    if not _acts and evidence:
        _acts = [ln.strip(" -•\t")[:300] for ln in str(evidence).splitlines() if ln.strip()][:30]
    _arts = [str(a)[:300] for a in (artifacts or [])][:30]
    if not _arts:
        _arts = [f[:200] for f in files][:30]
    result_json = _json.dumps({
        "conclusion": (summary or "")[:4000],
        "actions": _acts,
        "artifacts": _arts,
        "next_step": (next_step or "")[:200],
        "issue_summary": (issue_summary or summary or "")[:2000],
    }, ensure_ascii=False)
    try:
        with db_lock:
            c = db.cursor()
            # Issue #4361/P1：request-finish 之后进入“等用户确认”窗口。
            # 把租约至少延长到 FINISH_WAIT（封顶 token 到期），避免 15min
            # 租约 sweeper 把还在等用户确认的会话当成失联重派。
            _now_i = _now()
            _tok_exp = int(sess.get("token_expires_at") or 0)
            _finish_lease = _now_i + max(0, TAKEOVER_FINISH_WAIT)
            if _tok_exp > 0:
                _finish_lease = min(_finish_lease, _tok_exp)
            c.execute("UPDATE takeover_sessions SET summary=?, evidence=?, finish_files=?, "
                      "result_json=?, finish_requested_at=?, lease_expires_at=?, "
                      "last_heartbeat_at=?, updated_at=? WHERE id=?",
                      ((summary or "")[:8000], (evidence or "")[:4000],
                       _json.dumps(files, ensure_ascii=False), result_json,
                       _now_i, _finish_lease, _now_i, _now_iso(), session_id))
            db.commit()
    except Exception as e:
        raise TakeoverError(500, "request_finish_failed", f"记录完成申请失败：{e}")
    log.info(f"takeover: request-finish {session_id} summary={len(summary or '')}chars files={len(files)}")
    return {"ok": True, "session": get_session(session_id)}


def finish_takeover(*, session_id: str, user: dict, outcome: str = "completed",
                    summary: str = "", evidence: str = "", files_written: list | None = None,
                    handoff: str = "a2a", next_agent: str = "",
                    actions: list | None = None, artifacts: list | None = None,
                    issue_summary: str = "",
                    generation: int | None = None,
                    auth_headers: dict | None = None, base_url: str = "") -> dict:
    from fastapi import HTTPException
    from src.kernel.auth_sdk.auth_token import revoke_takeover_token
    from src.api.event_store import update_event_complete

    sess = get_session(session_id)
    if not sess:
        raise TakeoverError(404, "not_found", "接管会话不存在")
    if not _same_user(sess.get("user_id"), user):
        raise TakeoverError(403, "not_owner", "该接管会话不属于当前用户",
                            {"required_auth": "user", "session_id": session_id})
    # Issue #4361：代际围栏必须在任何事件/会话写入之前（含幂等分支之前）：
    # 被新 run / sweeper 取代的旧代 finish = 409 stale_run，绝不覆盖事件。
    assert_run_generation(sess, generation)

    # Issue #3201：本次接管期间被守门忽略的自动派发条数（面板可观测）。
    _skipped_count = skipped_dispatch_count(sess)
    _skipped_message = skipped_dispatch_message(_skipped_count)

    # agent 已经用 request-finish 提交过内容 → 用户点确认时直接沿用（不被空 body 覆盖）
    if not summary and sess.get("summary"):
        summary = str(sess.get("summary") or "")
    if not evidence and sess.get("evidence"):
        evidence = str(sess.get("evidence") or "")
    import json as _json
    if not files_written and sess.get("finish_files"):
        try:
            files_written = _json.loads(str(sess.get("finish_files") or "[]"))
        except Exception:
            files_written = []
    # 结构化结论：沿用 agent 在 request-finish 里提交的 actions/artifacts（缺失才用本地采集）
    _stored: dict = {}
    if sess.get("result_json"):
        try:
            _stored = _json.loads(str(sess.get("result_json") or "{}")) or {}
        except Exception:
            _stored = {}
    if not actions:
        actions = _stored.get("actions") or []
    if not artifacts:
        artifacts = _stored.get("artifacts") or []
    if not issue_summary:
        issue_summary = str(_stored.get("issue_summary") or "")
    if not next_agent:
        next_agent = str(_stored.get("next_step") or "")

    # 幂等：已结束 → 先补写事件终态（kill 半状态收敛，复审 Spec#2），再按需补派发。
    # 「无接管中悬挂」：sweeper 只扫 active 不回收 finished，半状态只能在此收敛。
    if sess.get("status") != ST_ACTIVE:
        _bf_outcome = (outcome or "completed").lower()
        if _bf_outcome not in ("completed", "failed"):
            raise TakeoverError(400, "bad_request", "outcome 只能是 completed / failed")
        # Issue #3244：仅 finished 会话可走幂等成功；expired/aborted 等非法终态
        # 必须返回结构化冲突错误与恢复指引，不得零动作假成功（客户端据此误判已交回）。
        _status = str(sess.get("status") or "")
        if _status != ST_FINISHED:
            _recovery = {
                "status": _status,
                "recovery": "restart_takeover",
                "recovery_hint": "请重新发起接管（takeover_start）或等待平台回派该节点",
            }
            _code, _message = _NON_FINISHABLE_CONFLICTS.get(
                _status,
                ("session_not_finishable",
                 f"接管会话当前状态为 {_status or 'unknown'}，无法收尾；请重新发起接管或等待平台回派该节点"),
            )
            raise TakeoverError(409, _code, _message, _recovery)
        _terminal_backfill = _backfill_finished_event_terminal(
            sess, _bf_outcome, summary=summary, actions=actions, artifacts=artifacts,
            issue_summary=issue_summary, next_agent=next_agent)
        retry = (sess.get("status") == ST_FINISHED and handoff == "a2a" and not sess.get("handoff_seq"))
        if not retry:
            _sess_view = dict(sess)
            _sess_view["skipped_dispatches"] = _skipped_count
            out = {"ok": True, "changed": False, "status": sess.get("status"),
                   "session": _sess_view,
                   "skipped_dispatches": _skipped_count,
                   "skipped_message": _skipped_message,
                   "event_terminal_backfill": _terminal_backfill}
            if _terminal_backfill == "failed":
                # 事件仍非终态：不得呈现为干净成功（半状态未收敛，需人工/后续重试）
                out["partial"] = True
                out["warnings"] = ["event_terminal_backfill_failed"]
            return out
        retry_ok = _retry_handoff(sess, user, next_agent=next_agent, summary=summary,
                                  auth_headers=auth_headers, base_url=base_url)
        _sess_view = get_session(session_id) or sess
        _sess_view = dict(_sess_view)
        _sess_view["skipped_dispatches"] = _skipped_count
        out = {"ok": bool(retry_ok), "changed": False, "status": sess.get("status"),
               "session": _sess_view,
               "skipped_dispatches": _skipped_count,
               "skipped_message": _skipped_message,
               "event_terminal_backfill": _terminal_backfill}
        if not retry_ok:
            # 补派发失败：不得呈现为干净成功（Spec 验收：handoff.ok=false 时不伪装 ok:true）
            out["partial"] = True
            out["warnings"] = ["handoff_retry_failed"]
        elif _terminal_backfill == "failed":
            out["partial"] = True
            out["warnings"] = ["event_terminal_backfill_failed"]
        return out

    outcome = (outcome or "completed").lower()
    if outcome not in ("completed", "failed"):
        raise TakeoverError(400, "bad_request", "outcome 只能是 completed / failed")

    # Issue #4361（QA 复审 Spec#1）：先把会话以 CAS 抢占为 finished 再写事件终态——
    # 与 sweeper 抢占互斥，保证「旧代 finish 不覆盖新 run 事件」在窄竞态窗口内也成立。
    sess = _claim_finish_slot(sess, generation)

    repo_key = sess.get("repo_key") or ""
    issue_number = _issue_num(sess.get("issue_id") or "")
    event_seq = int(sess.get("event_seq") or 0)
    agent_type = sess.get("agent_type") or ""

    # 结构化结论：与 worker 的 POST /api/tasks/complete 同构
    # （事件详情页「Agent 处理记录与答复结论」读 events.structured_output，
    #   routes/events.py:153 → data.archive.output，前端 _evBuildStructuredHtml 渲染五行）
    _structured = {
        "conclusion": (summary or "")[:4000],
        "actions": [str(a)[:300] for a in (actions or [])][:30],
        "artifacts": [str(a)[:300] for a in (artifacts or [])][:30],
        "next_step": (next_agent or sess.get("next_agent") or "")[:200],
        "issue_summary": (issue_summary or summary or "")[:2000],
    }

    # ① 事件终态
    # 先快照让渡阶段的补偿状态：finish 写入真实结论后据此把归因改判为「已回填」
    _pre_conclusion = event_conclusion_snapshot(event_seq) if event_seq else {}
    event_status = ""
    _backfilled = False
    if event_seq:
        try:
            update_event_complete(event_seq, outcome, result=(summary or "")[:4000],
                                  structured_output=_structured,
                                  allow_from_takeover=True)
            event_status = outcome
        except Exception as e:
            # 事件未写成功 → 还原会话抢占，允许幂等重试（不留「已收尾但事件未终态」半状态）。
            _revert_finish_claim(session_id, sess)
            raise TakeoverError(500, "event_finalize_failed", f"事件终态写入失败：{e}")
        if outcome == "completed":
            # Issue #3834：让渡补偿事件不再以「系统合成补偿（is_agent_conclusion=false）」身份
            # 留在链上——真实结论由接管 finish 回填，归因改判 REASON_BACKFILLED。
            # 复审⑥：结果可观测——非补偿事件为 False（无需改判）；补偿事件改判失败也如实
            # 返回 False，调用方/审计可据此发现「completed 但归因仍 synthesized」的半状态。
            _backfilled = bool(mark_backfilled_conclusion(
                event_seq, prev=_pre_conclusion, prev_task_status="cancelled"))

    # ② stage 推进 / Issue 完成（stage 写入与派发目标必须同源）
    next_agent_resolved, is_done = "", False
    if outcome == "completed":
        next_agent_resolved, is_done = _advance_stage(repo_key, issue_number, agent_type)
        # 场景节点写法非标准（id/tag 对不上）时补一次节点链解析，避免 stage 推进成功
        # 却因为没有下一节点而静默断链（Issue #3834 断链点）；末节点会在此收敛为完成。
        if not next_agent_resolved and not is_done:
            next_agent_resolved, is_done = _next_agent_from_scene(repo_key, issue_number, agent_type)
        # 场景链与请求都无目标时才回落到请求 next_agent；一旦回落，stage 与派发目标同步落库。
        if not next_agent_resolved and not is_done:
            _req_target = (next_agent or "").strip()
            if _req_target and _req_target != "done":
                next_agent_resolved = _req_target
        if next_agent_resolved and not is_done:
            try:
                from src.api.session_store import set_issue_stage
                set_issue_stage(repo_key, f"#{issue_number}", next_agent_resolved,
                                next_agent_resolved)
            except Exception as e:
                log.warning(f"takeover: set_issue_stage({next_agent_resolved}) failed: {e}")
    # next_step 只有推进后才知道 → 补一次 events.structured_output（update_event_complete
    # 对终态事件是幂等跳过，不能二次覆盖，所以这里直接改结构化列）
    if event_seq and next_agent_resolved and _structured.get("next_step") != next_agent_resolved:
        try:
            _structured["next_step"] = next_agent_resolved[:200]
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE events SET structured_output=? WHERE seq=?",
                          (_json.dumps(_structured, ensure_ascii=False), event_seq))
                db.commit()
        except Exception as e:
            log.warning(f"takeover: patch structured_output next_step failed: {e}")

    # ③ 回填会话结论（状态/active_key/finished_at 已由 ② 前的 CAS 抢占落下）——
    # 必须先落 finished 再派发，否则会被"接管中禁止派发"守卫挡住。
    try:
        with db_lock:
            c = db.cursor()
            _rj = _structured
            c.execute("UPDATE takeover_sessions SET summary=?, evidence=?, "
                      "next_agent=?, result_json=?, updated_at=? WHERE id=?",
                      ((summary or "")[:8000], (evidence or "")[:4000],
                       (next_agent_resolved or next_agent or "")[:32],
                       _json.dumps(_rj, ensure_ascii=False) if _rj else "",
                       _now_iso(), session_id))
            db.commit()
    except Exception as e:
        raise TakeoverError(500, "finish_failed", f"会话收尾失败：{e}")
    revoke_takeover_token(sess.get("task_id") or "")

    # ④ 可选派发下一节点
    handoff_result: dict = {"ok": False, "skipped": True}
    handoff_attempted = False
    handoff_target = ""
    if outcome == "completed" and not is_done and handoff == "a2a":
        target = (next_agent_resolved or "").strip()
        handoff_target = target
        if not target:
            handoff_result = {"ok": False, "skipped": True, "reason": "next_agent_unresolved"}
            log.warning(f"takeover: finish {session_id} advanced but no next agent resolved "
                        f"(agent={agent_type or '-'})")
        existing = downstream_event_exists(repo_key, issue_number, target, int(sess.get("event_seq") or 0)) if target else None
        if existing:
            log.info(f"takeover: skip handoff to {target} — already dispatched seq={existing['seq']} "
                     f"status={existing['status']}")
            handoff_result = {"ok": True, "skipped": True, "reason": "already_dispatched",
                              "seq": existing["seq"]}
        if not handoff_result.get("seq") and target:
            ctx = (f"由用户 {user.get('username') or ''} 在本机接管完成节点 {agent_type}；"
                   f"summary: {summary or ''}；evidence: {evidence or ''}；"
                   f"files: {', '.join(files_written or [])}")
            handoff_attempted = True
            handoff_result = _dispatch_next(repo_key=repo_key, issue_number=issue_number,
                                            next_agent=target, context=ctx,
                                            runtime_id=int(sess.get("runtime_id") or 0),
                                            auth_headers=auth_headers, base_url=base_url)
            if not handoff_result.get("ok"):
                log.warning(f"takeover: handoff to {target} failed: {handoff_result.get('error')}")
        # 派发成功 或 "下游已自己派发过" 都把真实 seq 记下来（幂等键 & 审计）
        if handoff_result.get("ok") and int(handoff_result.get("seq") or 0):
            try:
                with db_lock:
                    c = db.cursor()
                    c.execute("UPDATE takeover_sessions SET handoff_seq=? WHERE id=?",
                              (int(handoff_result.get("seq") or 0), session_id))
                    db.commit()
            except Exception as _e:
                log.debug(f"takeover.py best-effort skipped: {_e}")

    # ⑤ 外层失败语义：真实派发失败时不得返回干净成功（降级 partial + 强 warnings）
    out_warnings: list[str] = []
    out_ok = True
    if handoff_attempted and not handoff_result.get("ok"):
        out_ok = False
        err = str(handoff_result.get("error") or "unknown")[:300]
        out_warnings.append(f"handoff_failed:target={handoff_target or '-'};error={err}")
        log.warning(f"takeover: finished PARTIAL {session_id} — handoff to "
                    f"{handoff_target or '-'} failed: {err}")

    log.info(f"takeover: finished {session_id} event={outcome} next={next_agent_resolved or '-'} "
             f"handoff_ok={handoff_result.get('ok')} done={is_done} skipped={_skipped_count}")
    _sess_view = get_session(session_id) or sess
    _sess_view = dict(_sess_view)
    _sess_view["skipped_dispatches"] = _skipped_count
    out = {"ok": out_ok, "changed": True, "status": ST_FINISHED,
           "event_status": event_status, "issue_stage": ("done" if is_done else next_agent_resolved),
           "next_agent": next_agent_resolved or next_agent,
           "backfilled": _backfilled,
           "handoff": handoff_result, "session": _sess_view,
           "skipped_dispatches": _skipped_count,
           "skipped_message": _skipped_message}
    if out_warnings:
        out["partial"] = True
        out["warnings"] = out_warnings
    return out


def _retry_handoff(sess: dict, user: dict, *, next_agent: str = "", summary: str = "",
                   auth_headers: dict | None = None, base_url: str = "") -> bool:
    """finish 之后补派发（幂等键 = session_id + next_agent）。返回是否派发成功。"""
    target = (sess.get("next_agent") if sess.get("next_agent") else "") or next_agent
    if not target:
        target, _ = _advance_stage(sess.get("repo_key") or "", _issue_num(sess.get("issue_id") or ""),
                                   sess.get("agent_type") or "")
    if not target:
        target, _ = _next_agent_from_scene(sess.get("repo_key") or "",
                                           _issue_num(sess.get("issue_id") or ""),
                                           sess.get("agent_type") or "")
    if not target or target == "done":
        return True
    ctx = f"由用户 {user.get('username') or ''} 接管完成节点 {sess.get('agent_type')}；summary: {summary}"
    res = _dispatch_next(repo_key=sess.get("repo_key") or "", issue_number=_issue_num(sess.get("issue_id") or ""),
                         next_agent=target, context=ctx,
                         runtime_id=int(sess.get("runtime_id") or 0), auth_headers=auth_headers,
                         base_url=base_url)
    if res.get("ok"):
        seq = int(res.get("seq") or 0)
        if seq > 0:
            # 只有真实 seq 才算派发进展：seq=0 无进展，若落库会让幂等键误以为已交接。
            with db_lock:
                c = db.cursor()
                c.execute("UPDATE takeover_sessions SET handoff_seq=? WHERE id=?", (seq, sess["id"]))
                db.commit()
        return True
    log.warning(f"takeover: retry handoff to {target} failed: {res.get('error')}")
    return False


def abort_active_takeover_for_task(task_id: str, *, reason: str = "task_cancelled") -> bool:
    """任务被外部取消/终止时，主动回收它的 active 接管会话。

    Issue #4361/P1：``cancel_task`` 只改 ``agent_tasks``；如果本地 agent 已经接管，
    session 仍是 active、tko_ 仍有效，直到 12h TTL 才懒过期。这里由取消入口统一收口：
    吊销 token → session aborted → 代际 +1（迟到写入 409 stale_run），不再交给 TTL。
    返回是否真的收口了一条 active 会话；没有 active 会话是正常路径。
    """
    from src.kernel.auth_sdk.auth_token import revoke_takeover_token

    sid = ""
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT id, repo_key, issue_id, event_seq, agent_type "
                "FROM takeover_sessions WHERE task_id=? AND status=? LIMIT 1",
                (str(task_id or ""), ST_ACTIVE),
            )
            row = c.fetchone()
            sid = str((row[0] if row else "") or "")
            sess_ctx = dict(zip(
                ("id", "repo_key", "issue_id", "event_seq", "agent_type"),
                row if row else ("", "", "", 0, ""),
            ))
    except Exception as e:  # noqa: BLE001 - 回收失败不阻断取消主路径
        log.warning(f"takeover: external cancel lookup failed task={task_id}: {e}")
        return False
    if not sid:
        return False
    # 先吊销 token：即使后面的 session UPDATE 失败，token 也不能继续用。
    try:
        revoke_takeover_token(task_id)
    except Exception as e:  # noqa: BLE001
        log.warning(f"takeover: external cancel revoke failed task={task_id}: {e}")
    try:
        payload = json.dumps({"cancelled_reason": str(reason or "task_cancelled")[:200],
                              "cancelled_by": "system/task_cancel"}, ensure_ascii=False)
        with db_lock:
            c = db.cursor()
            cur = c.execute(
                "UPDATE takeover_sessions SET status=?, active_key=NULL, "
                "generation=COALESCE(generation,0)+1, result_json=?, finished_at=?, updated_at=? "
                "WHERE id=? AND status=?",
                (ST_ABORTED, payload, _now_iso(), _now_iso(), sid, ST_ACTIVE),
            )
            db.commit()
        if getattr(cur, "rowcount", 0):
            log.info(f"takeover: external cancel aborted session={sid} task={task_id} reason={reason}")
            # QA round-9 F3（C3）：外部取消回收与租约过期回收（sweep_takeover_lease
            # 的 _audit_reclaim）同口径补 admin_action 审计——回收类状态迁移必须可查。
            try:
                from src.domains.runtime.event_store import append_event
                _issue_id = str(sess_ctx.get("issue_id") or "")
                append_event(
                    repo_key=str(sess_ctx.get("repo_key") or ""),
                    event_type="admin_action",
                    title=f"Admin takeover_external_cancel: task #{task_id}",
                    issue_id=_issue_id if _issue_id.startswith("#") else "",
                    agent_type="",
                    source="system",
                    actor="system/task_cancel",
                    summary=(f"任务取消回收 active 接管会话 {sid}"
                             f"（reason={reason}, generation+1, tko_ 已吊销）"),
                    payload={
                        "action": "takeover_external_cancel",
                        "actor": "system/task_cancel",
                        "session_id": sid,
                        "task_id": str(task_id),
                        "cancelled_reason": str(reason or "task_cancelled")[:200],
                        "target_event_seq": sess_ctx.get("event_seq"),
                    },
                )
                # S-3：除事件流外，再落 mgmt audit_logs（哈希链、180 天），便于安全审计按 session/task 检索。
                from src.domains.mgmt.public import log_audit as _log_audit
                _log_audit(
                    "takeover_aborted", user_id=0, operator_id=0,
                    detail={"repo_key": str(sess_ctx.get("repo_key") or ""),
                            "session_id": sid, "task_id": str(task_id),
                            "event_seq": sess_ctx.get("event_seq"),
                            "reason": str(reason or "task_cancelled")[:200],
                            "actor": "system/task_cancel"})
            except Exception as e:  # noqa: BLE001 - 审计失败不阻断回收主路径
                log.warning(f"takeover: external cancel audit failed session={sid}: {e}")
            return True
    except Exception as e:  # noqa: BLE001
        log.warning(f"takeover: external cancel persist failed session={sid}: {e}")
    return False


# Issue #5273：非人工重派/接管路径的终止原因（审计/事件 payload 可查询）。
REQUEUE_TERMINATE_ACTION = "takeover_requeue_terminate"
REQUEUE_TERMINATE_DEFAULT_REASON = "requeue_redispatch"


def _requeue_terminate_wait() -> float:
    """调用时读取本机旧引擎进程退出等待上限（秒）；0=不等待。

    Issue #5273 QA 复审：原为 import 时求值的模块级常量，运行期改
    ``GRAPE_REQUEUE_TERMINATE_WAIT`` 不生效（可测性/运维判断项）→ 改为调用时读取。
    """
    try:
        return float(os.environ.get("GRAPE_REQUEUE_TERMINATE_WAIT", "2"))
    except Exception:
        return 2.0


#: 仍可能持有执行权的任务状态；已终态/queued 不再终止（避免误伤人工接管或补报）。
_REQUEUE_ACTIVE_STATUSES = ("dispatched", "running", "pending_self_report")


class _ExpectNoGeneration:
    """``expected_started_at`` sentinel：期望任务当前「无执行代次」（``started_at`` 为空）。

    用于 ``dispatched``/force 等 ``started_at=NULL`` 的回炉路径——与「不校验」（``None``）
    区分：若回炉窗口内任务已被新 worker 重新 claim（``started_at`` 变为非空），视为
    执行代次已变，跳过终止（不得吊销新执行 tk_/abort 其 takeover/bump generation）。
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "EXPECT_NO_GENERATION"


EXPECT_NO_GENERATION = _ExpectNoGeneration()


def _engine_backend(engine_name: str) -> str:
    name = str(engine_name or "").lower()
    for backend in ("hermes", "codearts", "codex", "dsh", "hwcloud", "atomcode"):
        if backend in name:
            return backend
    return "opencode"


def _terminate_local_engine(cwd: str, engine_name: str) -> tuple[bool, bool | None]:
    """尽力终止本机上旧任务的引擎进程并等待其退出。

    返回 ``(killed, exited)``：``exited=None`` 表示本机未观测到该 cwd 的进程（旧实例可能
    在远端 worker，无法在本机判定退出，只能由即时吊销 token + 回炉 run_token 失效兜底）。
    """
    if not cwd:
        return False, None
    try:
        from src.domains.runtime.engine.os_adapter import (
            find_process_by_cwd, kill_process_tree,
        )
        backend = _engine_backend(engine_name)
        pids = find_process_by_cwd(backend, cwd)
        if not pids:
            return False, None
        for pid in pids:
            kill_process_tree(pid, force=False)
        deadline = time.monotonic() + max(0.0, _requeue_terminate_wait())
        while time.monotonic() < deadline:
            if not find_process_by_cwd(backend, cwd):
                return True, True
            time.sleep(0.1)
        for pid in find_process_by_cwd(backend, cwd):
            kill_process_tree(pid, force=True)
        return True, not bool(find_process_by_cwd(backend, cwd))
    except Exception as e:  # noqa: BLE001 - 本机 reap 失败不阻断重派
        log.warning(f"takeover: requeue terminate local engine reap failed cwd={cwd}: {e}")
        return False, None


def terminate_for_requeue(task_id: str, *, reason: str = REQUEUE_TERMINATE_DEFAULT_REASON,
                          actor: str = "system/requeue", revoke_worker: bool = True,
                          expected_started_at: str | None = None) -> dict:
    """Issue #5273：重派/接管写前显式终止旧实例并广播（同一 task 单写者）。

    与 ``abort_active_takeover_for_task`` 的职责差异：
      - abort_*：面向「外部取消」，只收口 active 接管会话；
      - 本函数：面向「非人工的重排/重派路径」，在把任务写回 queued **之前**显式终止旧执行：
        即时吊销接管 token（``tko_``）与旧 worker 会话 token（``tk_``，无 180s 宽限）、
        尽力终止本机旧引擎进程并等待退出、接管会话置 aborted 并 ``generation+1``
        （旧 run 迟到写入被 ``validate_run_token`` 判 stale 拒收）、把 scratch 快照登记为
        显式交接（``checkpoint.record_handoff``），最后落一条可查询的 ``takeover`` 事件。

    ``expected_started_at``：回炉闸门已确认的执行代次。与当前 ``started_at`` 不一致时说明
    任务已被新执行取代/已终态，**不做任何副作用**（不 abort 接管、不 bump generation、
    不广播），避免「回炉被跳过仍 broadcast terminated」的假审计。传
    ``EXPECT_NO_GENERATION`` 表示快照时任务无代次（``started_at=NULL``），要求当前仍无代次；
    传 ``None`` 表示调用方不校验代次（兼容既有直调）。

    幂等：无 active 接管时跳过会话收口；worker token 撤销本身幂等（会话不存在为 no-op）。
    任何异常都不阻断调用方重派主路径。返回终止摘要 dict。
    """
    out: dict = {
        "task_id": str(task_id or ""),
        "reason": str(reason or REQUEUE_TERMINATE_DEFAULT_REASON)[:200],
        "terminated": False,
        "skipped": "",
        "takeover_session_id": "",
        "generation": None,
        "worker_token_revoked": False,
        "process_killed": False,
        "process_exited": None,
        "handoff_path": "",
        "event_seq": 0,
    }
    tid = str(task_id or "")
    if not tid:
        return out
    # 1) 锁内只读：任务视图 + active 接管会话（不持有锁做 IO/外部调用）。
    sess_ctx: dict = {}
    task_ctx: dict = {}
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT repo_key, issue_id, agent_type, event_seq, status, started_at, "
                "cwd, engine_name_snapshot FROM agent_tasks WHERE id=?",
                (tid,)).fetchone()
            task_ctx = dict(zip(("repo_key", "issue_id", "agent_type", "event_seq",
                                 "status", "started_at", "cwd", "engine_name_snapshot"),
                                row)) if row else {}
            srow = c.execute(
                "SELECT id, repo_key, issue_id, event_seq, agent_type, generation "
                "FROM takeover_sessions WHERE task_id=? AND status=? LIMIT 1",
                (tid, ST_ACTIVE)).fetchone()
            sess_ctx = dict(zip(("id", "repo_key", "issue_id", "event_seq", "agent_type",
                                 "generation"), srow)) if srow else {}
    except Exception as e:  # noqa: BLE001 - 只读失败不阻断重派
        log.warning(f"takeover: requeue terminate lookup failed task={tid}: {e}")
        return out
    if not task_ctx:
        return out
    _cur_status = str(task_ctx.get("status") or "")
    _cur_started = task_ctx.get("started_at")
    # 闸门复核：执行代次已变 / 任务已终态 → 不产生任何终止副作用。
    # - ``EXPECT_NO_GENERATION``：回炉快照时任务无代次（started_at=NULL），要求当前仍无代次；
    # - ``None``：调用方不校验代次（兼容既有直调）；
    # - 字符串：要求当前 started_at 与该代次一致。
    if expected_started_at is EXPECT_NO_GENERATION:
        if _cur_started not in (None, ""):
            out["skipped"] = "execution_changed"
            log.info(f"takeover: requeue terminate skipped task={tid} (task was claimed "
                     f"after no-generation snapshot, started_at -> {_cur_started})")
            return out
    elif expected_started_at is not None and str(_cur_started or "") != str(expected_started_at):
        out["skipped"] = "execution_changed"
        log.info(f"takeover: requeue terminate skipped task={tid} (started_at changed "
                 f"{expected_started_at} -> {_cur_started})")
        return out
    if _cur_status not in _REQUEUE_ACTIVE_STATUSES:
        out["skipped"] = f"status_{_cur_status or 'unknown'}"
        return out
    repo_key = str((sess_ctx or task_ctx).get("repo_key") or "")
    issue_id = str((sess_ctx or task_ctx).get("issue_id") or "")
    agent_type = str((sess_ctx or task_ctx).get("agent_type") or "")
    event_seq = (sess_ctx or task_ctx).get("event_seq") or 0
    sid = str(sess_ctx.get("id") or "")
    # 2) 接管会话收口：吊销 tko_ → aborted + active_key=NULL + generation+1。
    if sid:
        try:
            from src.kernel.auth_sdk.auth_token import revoke_takeover_token
            revoke_takeover_token(tid)
        except Exception as e:  # noqa: BLE001
            log.warning(f"takeover: requeue terminate revoke tko_ failed task={tid}: {e}")
        try:
            payload = json.dumps({"cancelled_reason": out["reason"],
                                  "cancelled_by": actor}, ensure_ascii=False)
            with db_lock:
                c = db.cursor()
                cur = c.execute(
                    "UPDATE takeover_sessions SET status=?, active_key=NULL, "
                    "generation=COALESCE(generation,0)+1, result_json=?, finished_at=?, "
                    "updated_at=? WHERE id=? AND status=?",
                    (ST_ABORTED, payload, _now_iso(), _now_iso(), sid, ST_ACTIVE))
                db.commit()
                if getattr(cur, "rowcount", 0):
                    grow = c.execute(
                        "SELECT generation FROM takeover_sessions WHERE id=?", (sid,)).fetchone()
                    out["terminated"] = True
                    out["takeover_session_id"] = sid
                    out["generation"] = (int(grow[0]) if grow and grow[0] is not None
                                         else int(sess_ctx.get("generation") or 0) + 1)
                    log.info(f"takeover: requeue terminate aborted session={sid} task={tid} "
                             f"reason={out['reason']}")
        except Exception as e:  # noqa: BLE001
            log.warning(f"takeover: requeue terminate persist failed session={sid}: {e}")
    # 3) 即时吊销旧 worker 会话 token（tk_）——不给 180s 宽限，旧实例平台调用立即失效。
    if revoke_worker:
        try:
            from src.kernel.auth_sdk.auth_token import revoke_session_token_immediate
            out["worker_token_revoked"] = bool(revoke_session_token_immediate(tid))
        except Exception as e:  # noqa: BLE001
            log.warning(f"takeover: requeue terminate revoke tk_ failed task={tid}: {e}")
    # 4) 尽力终止本机旧引擎进程并等待退出（远端 worker 由 token/run_token 失效兜底）。
    if revoke_worker:
        out["process_killed"], out["process_exited"] = _terminate_local_engine(
            str(task_ctx.get("cwd") or ""), str(task_ctx.get("engine_name_snapshot") or ""))
    # 5) scratch 显式交接：把旧实例快照登记为交接来源，供新实例 load_handoff 显式读取。
    try:
        from src.domains.runtime.engine.checkpoint import record_handoff
        handoff = record_handoff(
            tid, source_task_id=tid, source_session_id=sid, reason=out["reason"],
            repo_key=repo_key, issue_id=issue_id, agent_type=agent_type)
        if handoff:
            out["handoff_path"] = str(handoff.get("snapshot_path") or "")
    except Exception as e:  # noqa: BLE001
        log.warning(f"takeover: requeue terminate scratch handoff failed task={tid}: {e}")
    # 6) 广播可查询 takeover 事件（agent_type 留空 → 不参与流水线最新态查询）。
    if repo_key:
        try:
            from src.domains.runtime.event_store import append_event
            # 幂等键绑定「执行代次」（started_at）而非 event_seq：event_seq=0 时不再因
            # 同一个 0 把后续接管/重派的审计事件全部吃掉；同一代次重复调用仍只一条。
            _exec_key = str(_cur_started or event_seq or "")
            out["event_seq"] = int(append_event(
                repo_key=repo_key,
                event_type="takeover",
                title=f"Takeover requeue terminate: task {tid}",
                issue_id=issue_id if str(issue_id).startswith("#") else "",
                agent_type="",
                source="system",
                actor=actor,
                summary=(f"重派前终止旧实例（reason={out['reason']}, "
                         f"takeover_session={sid or 'none'}, generation={out['generation']}, "
                         f"worker_tk_revoked={out['worker_token_revoked']}, "
                         f"process_exited={out['process_exited']}）"),
                payload={
                    "action": REQUEUE_TERMINATE_ACTION,
                    "actor": actor,
                    "task_id": tid,
                    "target_event_seq": event_seq,
                    "takeover_session_id": sid,
                    "generation": out["generation"],
                    "reason": out["reason"],
                    "worker_token_revoked": out["worker_token_revoked"],
                    "process_killed": out["process_killed"],
                    "process_exited": out["process_exited"],
                    "scratch_handoff_path": out["handoff_path"],
                },
                status="completed",
                idempotency_key=f"{REQUEUE_TERMINATE_ACTION}:{tid}:{_exec_key}",
            ) or 0)
            if out["event_seq"] < 0:
                out["event_seq"] = abs(out["event_seq"])
        except Exception as e:  # noqa: BLE001 - 审计失败不阻断重派
            log.warning(f"takeover: requeue terminate broadcast failed task={tid}: {e}")
    return out


def terminate_for_requeue_safe(task_id: str, *, reason: str = REQUEUE_TERMINATE_DEFAULT_REASON,
                               actor: str = "system/requeue", revoke_worker: bool = True,
                               expected_started_at: str | None = None) -> dict:
    """``terminate_for_requeue`` 的单一安全入口：吞掉异常并留日志，供 4 条重派路径复用。"""
    try:
        return terminate_for_requeue(
            task_id, reason=reason, actor=actor, revoke_worker=revoke_worker,
            expected_started_at=expected_started_at)
    except Exception as e:  # noqa: BLE001 - 终止失败不阻断调用方重派主路径
        log.warning(f"takeover: terminate_for_requeue_safe failed task={task_id}: {e}")
        return {"task_id": str(task_id or ""), "terminated": False, "skipped": "error",
                "error": str(e)}


def abort_takeover(*, session_id: str, user: dict, reason: str = "", redispatch: bool = True) -> dict:
    """放弃接管：会话 aborted + 吊销 token；节点默认**交还流水线重新派发**。

    为什么默认重派（2026-11-10 用户决策）：放弃 = "我不接了，还是让平台 agent 干"。
    不重派的话事件停在 cancelled、没有任务在跑，整条流水线就死在这个节点上。
    红线仍然守住：重派是**平台自己的重派语义**（redispatch 新建任务、事件回到 running），
    不是"把接管过的内容自动重跑一遍"——本地改动留在同一 cwd，重派的 agent 会看到并自行处理。
    需要"只停不重派"的调用方显式传 redispatch=False（例如接管期间已经手工推了分支）。
    """
    from fastapi import HTTPException
    from src.kernel.auth_sdk.auth_token import revoke_takeover_token
    from src.api.event_store import update_event_complete

    sess = get_session(session_id)
    if not sess:
        raise TakeoverError(404, "not_found", "接管会话不存在")
    if not _same_user(sess.get("user_id"), user):
        raise TakeoverError(403, "not_owner", "该接管会话不属于当前用户")
    if sess.get("status") != ST_ACTIVE:
        return {"ok": True, "changed": False, "status": sess.get("status"), "session": sess}

    event_seq = int(sess.get("event_seq") or 0)
    if event_seq:
        try:
            update_event_complete(event_seq, "cancelled", result=(reason or "")[:2000],
                                  allow_from_takeover=True)
        except Exception as e:
            log.warning(f"takeover: abort event finalize failed: {e}")

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE takeover_sessions SET status=?, active_key=NULL, summary=?, finished_at=?, updated_at=? "
                  "WHERE id=?",
                  (ST_ABORTED, (reason or "")[:8000], _now_iso(), _now_iso(), session_id))
        db.commit()
    revoke_takeover_token(sess.get("task_id") or "")

    # 交还流水线：用平台既有的 redispatch 语义重新派发该节点（新建任务、事件回 running）
    redispatch_info: dict = {}
    if redispatch and event_seq:
        try:
            from src.domains.runtime.routes.events import redispatch_event_internal
            res = redispatch_event_internal(event_seq, user) or {}
            redispatch_info = {"ok": True, **{k: res.get(k) for k in ("status", "task_id", "event_seq")}}
            log.info(f"takeover: aborted {session_id} → redispatch seq={event_seq} "
                     f"task={redispatch_info.get('task_id')} status={redispatch_info.get('status')}")
        except HTTPException as e:  # noqa: F821  (imported below)
            redispatch_info = {"ok": False, "error": str(getattr(e, "detail", e))[:500]}
            log.warning(f"takeover: abort redispatch failed for seq={event_seq}: {e}")
        except Exception as e:
            redispatch_info = {"ok": False, "error": str(e)[:500]}
            log.warning(f"takeover: abort redispatch failed for seq={event_seq}: {e}")

    log.info(f"takeover: aborted {session_id} issue={sess.get('issue_id')} reason={reason[:120]} "
             f"redispatch={redispatch}")
    out = {"ok": True, "changed": True, "status": ST_ABORTED, "session": get_session(session_id)}
    # Issue #2517 / #2678：重派结果顶层披露，且四态可区分——只看 redispatched=false 无法区分
    # 「我没要求重派」「没有事件可重派」「重派失败、链已断」。端侧据此决定是提示「无需处理」
    # 还是显著告警「链未恢复，请手动重派」。
    if not redispatch:
        out["redispatch_status"] = "not_requested"
    elif not event_seq:
        out["redispatch_status"] = "no_event"
    elif redispatch_info.get("ok"):
        out["redispatch_status"] = "redispatched"
    else:
        out["redispatch_status"] = "failed"
        out["redispatch_error"] = str(redispatch_info.get("error") or "")[:500]
    # redispatched 保留给既有端侧（grape-kit 等）消费，语义收敛为「本次回执确实恢复了链」
    out["redispatched"] = out["redispatch_status"] == "redispatched"
    if redispatch_info:
        out["redispatch"] = redispatch_info
    return out


# ----------------------------------------------------------------------------- progress

def append_takeover_messages(*, task_id: str, entries: list[dict], actor: str) -> dict:
    """把本地会话的进展写进 task_messages（actor=username）。

    - 与 worker 共用同一张日志表（设计文档 §5.3）：UI/SSE/增量拉取零改造即复用；
    - seq 在 db_lock 内用 MAX+1 分配，UNIQUE(task_id,seq) 冲突时整体重试一次；
    - 截断规则与 worker 一致（单条 4KB / output 8KB / 单批 ≤50）。
    """
    from src.domains.runtime.engine.service import peek_next_seq
    if not task_id:
        raise TakeoverError(400, "bad_request", "缺少 task_id")
    items = [m for m in (entries or []) if isinstance(m, dict)][:50]
    if not items:
        return {"count": 0, "seq_start": 0, "seq_end": 0}

    def _ins() -> dict:
        with db_lock:
            c = db.cursor()
            base = peek_next_seq(task_id)
            for i, m in enumerate(items):
                c.execute(
                    "INSERT INTO task_messages (task_id, seq, type, tool, content, input_json, output, actor) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (task_id, base + i, str(m.get("type") or "text")[:32], str(m.get("tool") or "")[:64],
                     str(m.get("content") or "")[:4096], "", str(m.get("output") or "")[:8192],
                     (actor or "user")[:128]),
                )
            db.commit()
            return {"count": len(items), "seq_start": base, "seq_end": base + len(items) - 1}

    try:
        return _ins()
    except Exception as e:
        msg = str(e).lower()
        if "unique" in msg or "duplicate" in msg:
            log.warning(f"takeover: seq conflict on task {task_id}, retrying once")
            return _ins()
        raise TakeoverError(500, "progress_failed", f"progress 写入失败：{e}")
