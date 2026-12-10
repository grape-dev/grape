"""Autopilot 定时调度引擎 v3.0

重构要点（v3.0）：
- 不再创建 Issue 触发完整流水线，改为直接执行单个 agent
- 不走 run_pipeline / build_devops_agent_prompt / 事件系统
- prompt 在 _build_autopilot_prompt 中直接构建（巡检指令 + findings 格式模板）
- 底层复用 pick_engine / get_agent_workdir / _materialize_direct_workdir / stream_devops_agent
- 执行结果独立存储在 autopilot_executions，不写 issue 表 / events 表
- agent 产出中解析问题列表(findings)，用户可手动派发为真实 Issue 走完整流水线
- event_seq 用 900_000_000 + autopilot_executions.id（高位命名空间，避开真实 events 序号；见 _autopilot_event_seq）
"""

from __future__ import annotations

import asyncio

import json

import os

import re

import time

from datetime import datetime, timezone, timedelta

from typing import Optional

from src.kernel.config import log

from src.kernel.issue_ident import (
    AUTOPILOT_EVENT_SEQ_BASE, SYNTHETIC_CARD_PREFIX,
)

from src.kernel.session_manager import db, db_lock

# Issue #3733：空指令 → 显式不可派发状态。状态值与原因文案的单一事实源在 mgmt 域
# （`src/domains/mgmt/autopilot_state.py`，纯常量模块、零依赖，不会引入环）；
# 本模块禁止另写一份字符串，否则界面原因与调度器状态会漂移。
from src.domains.mgmt.autopilot_state import (  # noqa: E402
    AUTOPILOT_EMPTY_INSTRUCTION_REASON as _MGMT_EMPTY_INSTRUCTION_REASON,
    AUTOPILOT_STATE_BLOCKED_EMPTY_INSTRUCTION as _MGMT_STATE_BLOCKED_EMPTY_INSTRUCTION,
    AUTOPILOT_STATE_BLOCKED_PAYLOAD as _MGMT_STATE_BLOCKED_PAYLOAD,
    AUTOPILOT_STATE_BLOCKED_PAYLOAD_REPEAT as _MGMT_STATE_BLOCKED_PAYLOAD_REPEAT,
)

# Issue #3818：派发前载荷审查（规则/脱敏）与同载荷重复投递熔断台账。
from src.domains.runtime.engine import payload_guard as _payload_guard  # noqa: E402
from src.domains.runtime.engine import payload_dispatch_guard as _payload_guard_ledger  # noqa: E402

# Issue #6146 QA P2：活跃任务状态与 kernel 单一事实源对齐，禁止本模块另写一份。
from src.kernel.task_states import ACTIVE_TASK_STATUSES  # noqa: E402

# autopilot_executions 归 runtime 域（configs/table_ownership.json）。三库拓扑下
# 手动触发跑在 mgmt 进程（grape-server），进程库（session_manager.db）是 mgmt 库，
# 表不在 → 1146「Table doesn't exist」，execution 永远建不出来（定时触发在 worker
# 进程不受影响）。凡操作 autopilot_executions 一律走 db_registry.cursor_for("runtime")：
# 域路由（own DSN）→ runtime 域连接（autocommit，写后无需 commit）；
# 本地路由（本域进程/单库）→ 进程库 + write=True 自动 commit。
# 写路径禁止再显式 db.commit()——那会提交进程（mgmt）连接上其它线程
# 的未完成事务（架构守护 3.0 B1：撕裂事务 / sqlite 下写丢）。
from src.kernel.db_registry import cursor_for as _rt_cursor_for

_SCHEDULER_INTERVAL = 60  # 秒：调度器扫描间隔

_BASE_RETRY_DELAY = 10    # 秒：指数退避基数

_MAX_RETRY_DELAY = 300    # 秒：退避上限

# Issue #3897：失败 exec 的 cause 里 agent 输出尾行截断长度（单行日志可读、可 grep）
_AUTOPILOT_CAUSE_TAIL_MAX = 300
# Issue #3897 QA R1：exit_code 缺失/不可解析时的占位码（cause 里另带注记，与真实 -1 可区分）
_AUTOPILOT_EXIT_CODE_UNKNOWN = -1

_RUNNING_TASKS: set[int] = set()  # 内存互斥锁：正在执行的 task_id 集合
# Issue #3818 复审 F4：载荷拦截告警的进程内去重键 (task_id, state)，避免每 tick 一条 ERROR。
_PAYLOAD_ALERT_SEEN: set[tuple[int, str]] = set()

# Issue #3763：autopilot_executions 归 runtime 域；缺表必须显式失败/告警，不能静默吞掉。
_AUTOPILOT_EXECUTIONS_TABLE = "autopilot_executions"
_AUTOPILOT_EXECUTIONS_DOMAIN = "runtime"


class AutopilotSchemaError(RuntimeError):
    """autopilot_executions 缺表（拓扑/迁移缺陷）——必须 fail-fast，不得被普通 except 吞掉。"""


def _autopilot_executions_table_present() -> bool:
    """探测 autopilot_executions 是否存在于 runtime owner 库。

    探针走 runtime 域游标（#2075）：三库拓扑下取 runtime 自有 DSN，mgmt 进程
    手动触发时也能看到 owner 库里的真实表状态，不会把进程库缺表误判为迁移缺失。
    探针自身异常按「存在」处理（fail-safe）：连接抖动不应被误判成缺表而停机；
    真正缺表时 INSERT 仍会报 1146，由 _create_execution 兜底包装为 AutopilotSchemaError。
    """
    try:
        from src.kernel.session_manager import _is_mysql_backend
        with _rt_cursor_for("runtime") as c:
            if _is_mysql_backend():
                row = c.execute(
                    "SELECT 1 FROM information_schema.tables "
                    "WHERE table_schema=DATABASE() AND table_name=?",
                    (_AUTOPILOT_EXECUTIONS_TABLE,)).fetchone()
            else:
                row = c.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (_AUTOPILOT_EXECUTIONS_TABLE,)).fetchone()
        return bool(row)
    except Exception as e:  # noqa: BLE001
        log.warning(f"Autopilot: autopilot_executions presence probe failed: {e}")
        return True


def _assert_autopilot_executions_table() -> None:
    """缺表 → 抛 AutopilotSchemaError（含表名与期望域），供启动/每 tick 显式告警。"""
    if _autopilot_executions_table_present():
        return
    raise AutopilotSchemaError(
        f"{_AUTOPILOT_EXECUTIONS_TABLE} 表缺失（期望域={_AUTOPILOT_EXECUTIONS_DOMAIN}）："
        "当前库不存在该表，autopilot 无法写入执行记录。请确认 worker/event 运行在 "
        "runtime 库，并已完成 202611240003 create-autopilot-executions-table 迁移")


def _is_missing_table_error(exc: BaseException) -> bool:
    """识别本表的「表不存在」错误（MySQL 1146 / SQLite no such table），避免误包其它 DB 错误。"""
    text = str(exc).lower()
    if "no such table" in text:
        return True
    return (
        _AUTOPILOT_EXECUTIONS_TABLE in text
        and any(k in text for k in ("1146", "doesn't exist", "does not exist"))
    )


# 进程内「已经知道这个任务处于该不可派发状态」的记忆：只用于省掉重复 DB 往返 /
# 重复留痕，**不是判重权威**（权威是库内 `dispatch_state`，跨进程/跨重启可见）。
_NOT_DISPATCHABLE_SEEN: dict[int, str] = {}

# ── Issue #3800：环境性失败（绑定引擎离线/悬空）分类 + 退避 + 熔断 ────────────
#
# 缺陷：任务绑定的引擎全部离线时，健康过滤为空的路径直接写 failed 返回，而
# `_execute_task` 之后无条件推进 next_run_at —— 60s cron 下形成
# 「建 exec → 秒失败 → 再建一条」的空转（生产实测 1 小时 60 条 failed exec +
# 60+ 条 ERROR/WARNING，且没有任何告警）。
# 修复：环境性失败单独归类，走「指数退避 → 连续同因熔断 → 一次性告警 → 恢复自愈」。
ERROR_ENGINE_OFFLINE = "ENGINE_OFFLINE"   # 绑定引擎全部离线（环境性，重试无意义）
ERROR_BINDING_STALE = "BINDING_STALE"     # 绑定 uid/id 在 agent_runtimes 中查无此行（需重绑）
# Issue #4445 QA 第二轮 Optional：绑定节点都健康、但 /tmp 水位 ≥ 阈值（默认 90%，可用
# <10%）→ 容量不足。原实现折进 `healthy` 后被记成 ENGINE_OFFLINE，排查会指向「节点挂了」
# 而不是「/tmp 满了」。独立错误码，文案带当前水位与阈值，与真正的 offline/stale 区分。
ERROR_TMP_HEADROOM_EXHAUSTED = "TMP_HEADROOM_EXHAUSTED"
_ENV_FAILURE_CODES = (ERROR_ENGINE_OFFLINE, ERROR_BINDING_STALE,
                      ERROR_TMP_HEADROOM_EXHAUSTED)

# Issue #6146：autopilot 轮询超时的三类归因错误码。
# - queue_wait_timeout：从未被认领（排队饿死），由 queue_starve 硬阈值或轮询兜底收口；
# - tool_call_hung：已认领且 tool_exec 阶段无返回，工具调用卡死；
# - task_runtime_timeout：已认领并真实跑满轮询时长。
ERROR_QUEUE_WAIT_TIMEOUT = "queue_wait_timeout"
ERROR_TOOL_CALL_HUNG = "tool_call_hung"
ERROR_TASK_RUNTIME_TIMEOUT = "task_runtime_timeout"

# 轮询默认超时：必须大于排队硬阈值（queue_starve 1800s），让「排队饿死」先定案。
# Issue #6146：长尾巡检单独一档（5400s），可用环境变量覆盖。
DEFAULT_AUTOPILOT_POLL_TIMEOUT_SECONDS = 5400

# 最小运行时长保护：认领后不足该秒数一律不杀（认领即终止竞速止血）。
DEFAULT_AUTOPILOT_MIN_RUNTIME_SECONDS = 60


def _autopilot_poll_timeout() -> int:
    """轮询超时（秒）：允许部署级环境变量覆盖，非法值回退默认。"""
    raw = (os.environ.get("AUTOPILOT_POLL_TIMEOUT_SECONDS") or "").strip()
    if raw:
        try:
            v = int(float(raw))
            if v > 0:
                return v
        except Exception as e:  # noqa: BLE001 - 非法覆盖值回退默认并留痕
            log.debug(
                f"autopilot: invalid AUTOPILOT_POLL_TIMEOUT_SECONDS={raw!r}: {e}")
    return DEFAULT_AUTOPILOT_POLL_TIMEOUT_SECONDS


def _autopilot_min_runtime() -> int:
    """最小运行时长保护窗口（秒），允许环境变量覆盖。"""
    raw = (os.environ.get("AUTOPILOT_MIN_RUNTIME_SECONDS") or "").strip()
    if raw:
        try:
            v = int(float(raw))
            if v >= 0:
                return v
        except Exception as e:  # noqa: BLE001 - 非法覆盖值回退默认并留痕
            log.debug(
                f"autopilot: invalid AUTOPILOT_MIN_RUNTIME_SECONDS={raw!r}: {e}")
    return DEFAULT_AUTOPILOT_MIN_RUNTIME_SECONDS

# ── Issue #3963：repo-dispatch 租约争用（同仓 enqueue busy）归类为「瞬态」──────────
#
# 语义与 `_ENV_FAILURE_CODES` 严格分开：环境性失败要 60s 起指数退避 + 连续 3 次熔断
# （任务停用），而 busy 是**秒级**争用，等/重试几秒即可。若复用环境通道，会把一次
# 排队冲突升级成任务被暂停，恰是本单要消灭的「定时任务丢失」。
# 瞬态通道：独立预算（不消耗 max_retry 的 attempt）、短退避 1/2/4s、预算耗尽 requeue
# 下一 tick（execution 记 skipped + error_code，不置 failed、不推进失败计数）。
# 复审（#3963 Optional 落地）：错误码与文案指纹改为从 service 共享（同源防漂移）——
# service 抛出方（RepoDispatchBusyError）与本模块判定方各自维护字面量时，文案
# 漂移会让「存量库缺 error_code 列」的指纹回推静默失效。本地名保持不变，引用零改动。
from src.domains.runtime.engine.service import (
    REPO_DISPATCH_BUSY as ERROR_REPO_DISPATCH_BUSY,
    REPO_DISPATCH_BUSY_LOG_FINGERPRINT as _BUSY_LOG_FINGERPRINT)
_BUSY_RETRY_BUDGET = 3                                 # 同 tick 内的瞬态重试次数
_BUSY_RETRY_DELAYS = (1, 2, 4)                         # 秒：短退避基数
_BUSY_RETRY_JITTER_RATIO = 0.2                         # 抖动：避免多实例同刻齐抢
_BACKOFF_CAP_SECONDS = 1800               # 退避封顶 30min
_BACKOFF_MIN_BASE_SECONDS = 60            # 退避基数下限（cron 周期更短时按 60s 起算）
_CIRCUIT_THRESHOLD = 3                    # 连续同因失败 → 熔断
_CIRCUIT_MIN_OFFLINE_SECONDS = 300        # 熔断附加门槛：离线持续 ≥5min（防健康抖动误停）
# 既有 Loki 查询按该指纹聚合（生产 Grafana：`|= "all offline (Issue #259)"`），
# ERROR 行内必须保留这段字面子串——改名会让历史看板/告警规则失明。
_OFFLINE_LOG_FINGERPRINT = "all offline (Issue #259)"
# Issue #3827：`autopilot_executions.error_code` 落库失败（存量库缺列 1054）时的
# 分类兜底。本条与 `_binding_failure_code` 的 BINDING_STALE 文案同源（本模块常量），
# 仅在「列读不到 -> error_code 为空」时按稳定指纹回推分类，不让缺列把退避链路整条断掉。
_STALE_LOG_FINGERPRINT = "not found in agent_runtimes"
# Issue #4445：TMP_HEADROOM_EXHAUSTED 的文案指纹（同 #3827 口径），供存量库缺
# `error_code` 列时回推分类，不让容量不足退回「普通失败」丢失退避语义。
_TMP_HEADROOM_LOG_FINGERPRINT = "tmp headroom exhausted (Issue #4445)"


def _scheduler_now() -> datetime:
    """调度侧「当前时间」唯一 seam（aware local datetime）。

    cron 计算、退避/熔断判定、运行时间回写全部走这里——假时钟测试只 patch 这一个
    函数，就能把 1 小时的空转窗口压成毫秒级回归（Issue #3800）。
    """
    return datetime.now().astimezone()


# Issue #537：pending_self_report 超时（worker 未自报）→ timeout_failed 兜底阈值；
# zombie 判死离线宽限（停双主/重启 master 的短暂离线不误判 failed）。
# Issue #1071：默认 1800→5400——部署类任务（打包+生产部署全流程约 40-50 分钟）按设计
# 在执行中重启主控，重启瞬间 pending_since 重置，1800s 窗口实际退化为「重启后 30 分钟」，
# 剩余工序经常超 30 分钟被误判 timeout_failed；配合判死前活跃流豁免（见 sweep）双保险。
PENDING_SELF_REPORT_TIMEOUT_SECONDS = int(os.environ.get("PENDING_SELF_REPORT_TIMEOUT_SECONDS", "5400"))

# 「认领了但从没执行」的短阈值（默认 10 分钟）：pending_self_report 且 runtime_session_id 为空，
# 说明引擎会话根本没建起来，等 90 分钟自报窗口毫无意义。2026-11-15 实测：116 上残留的
# 旧代码 agent 抢到任务后不建会话、不产出消息，事件层 sweeper 30 分钟就判 failed，任务却要
# 挂满 90 分钟，需求在「处理中」多躺一小时，且覆盖 sweeper 的终态归因。
PENDING_NO_SESSION_TIMEOUT_SECONDS = int(
    os.environ.get("PENDING_NO_SESSION_TIMEOUT_SECONDS", "600"))

# 自报已到、引擎流结束信号丢失时的收敛：没有额外宽限数值，判据就是「执行流已静默超过活跃窗」。
# 设计上任务终态由 stream_end 定案、self_report 只记结论（tasks.py /tasks/complete 返回
# pending_finalize=true）。worker 的 stream_end 一丢（ACP 桥断开、网关 5xx、进程被杀），
# 任务就只剩「自报在、流没结束」这一种状态，没人再写终态，只能等超时判死 —— 实测
# 2026-11-24 issue #5：self_reported=1、42 条消息、结论齐全，仍被 PENDING_NO_SESSION_TIMEOUT
# 判 timeout_failed。收敛条件只复用既有信号：self_reported=1 且最后一条执行消息已经超过
# _PENDING_STREAM_ACTIVE_WINDOW_SECONDS（与豁免同一窗口）。这同时保证「自报后仍在产出」
# 的任务不会被提前定案：任何新消息都会把静默计时清零。

ZOMBIE_OFFLINE_GRACE_SECONDS = int(os.environ.get("ZOMBIE_OFFLINE_GRACE_SECONDS", "300"))

# Issue #3772：no_progress 扫描连续失败计数（成功即清零）。
# 扫描异常此前只打一条 WARNING 后 return 0 —— 检测停摆不可观测；连续 5 次
# （扫描周期 60s，约 5 分钟）升级 ERROR，并配合 grape_no_progress_scan_failures_total。
_NO_PROGRESS_SCAN_FAILURE_STREAK = 0
_NO_PROGRESS_SCAN_FAILURE_ALERT_THRESHOLD = 5

# Issue #1546：派发协程尚未 enqueue_task 落库时回收器已开跑，年轻执行（<120s）本轮跳过回收，
# 避免「回收器抢在真任务落库前判定终态」的竞态；时区解析规则同 _get_exec_agent_task。
# 窗口来源：Issue #1546 中派发链路（pick_engine → enqueue_task → 回写 execution）的落库时延，
# 120s 为留足余量的默认值；不同部署的派发链耗时差异用 env 覆盖，与相邻两个宽限常量口径一致。
ZOMBIE_YOUNG_GRACE_SECONDS = int(os.environ.get("ZOMBIE_YOUNG_GRACE_SECONDS", "120"))

# agent_type 固定为 'issue'，不再由用户选择
_FIXED_AGENT_TYPE = "issue"

# 组织仓库 AI 分析受管任务使用的 skill（与 mgmt.org_analysis.ANALYSIS_SKILL 同值）。
# 跨域不直接 import mgmt 常量，避免 runtime→mgmt 依赖；仅用于 prompt 输出要求判定。
_ORG_ANALYSIS_SKILL = "org-repo-analyzer"


def _autopilot_issue_ref(task_id) -> str:
    """P8-consistency：autopilot 任务（agent_type='issue'）的 issue 统计回链键。

    autopilot 巡检任务没有真实 issue 关联，但 agent_tasks.issue_id 是 dashboard issue
    统计/时间线的分组键（src/domains/insight/routes/dashboard.py:565 按 issue_id IS NOT
    NULL 回链分组）——创建入队时不落 issue_id，失败任务就整体丢出 issue 统计，导致三页面
    数字对不上。本函数在任务创建时即产出确定性合成键（同一 autopilot 任务每次触发相同），
    使直接模式与远端入队模式（含失败路径）的 agent_tasks 行都带回链。

    为什么必须无数字：issue_id 的下游解析链
    - engine/service.py `_issue_num`（re 搜任意数字）→ collect_knowledge_files 按真实
      issue 号过滤成员知识；
    - engine/agent.py / repogit.py worktree 分支派生。
    含数字的合成 id（如 autopilot-12）会被 `_issue_num` 误挂到真实 issue #12。纯字母键使
    `_issue_num`→0、get_issue_scene 查不到场景行（回退 default），worktree 门
    （issue 型非 _GIT_AGENTS）天然短路——合成键只作为统计分组键生效，不驱动任何 issue
    号解析行为。串行锁继续走 issue_session_id（合成会话 autopilot-<id>），与本键无关。
    """
    try:
        n = int(task_id or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(ord("a") + r) + s
    return f"{_AUTOPILOT_ISSUE_ID_PREFIX}{s}"


def _skip_autopilot_for_takeover(repo_key, task, exec_id) -> bool:
    """Issue #3201：接管 active 期间 autopilot 派发同样统一拦截。

    autopilot 巡检任务没有真实 Issue 维度（`_autopilot_issue_ref` 是纯字母统计合成键，
    与真实接管会话的 `#<数字>` 永远不可能命中），因此按**仓库**判定：该仓库存在任一
    active 接管（`active_takeover_in_repo`）即冻结自动派发。命中后执行记录置
    ``skipped``、不建 task、不消耗重试次数，并日志留痕。
    返回 True 表示本次派发已被拦截，调用方须立即 return。
    """
    if not repo_key:
        return False
    try:
        from src.domains.runtime.engine.takeover import active_takeover_in_repo
        sess = active_takeover_in_repo(repo_key)
    except Exception as e:
        log.warning(f"Autopilot exec {exec_id}: takeover guard check failed (allow): {e}")
        return False
    if not sess:
        return False
    log.info(f"Autopilot exec {exec_id}: skipped — takeover {sess.get('id')} active in repo "
             f"{repo_key} for {sess.get('issue_id')} (agent={sess.get('agent_type')})")
    _update_execution_result(exec_id, "skipped", error="接管进行中，自动派发已拦截")
    return True


_FINDINGS_PATTERN = re.compile(
    r'<!--\s*autopilot-findings\s*(.*?)\s*-->',
    re.DOTALL
)

# 宽松匹配：不要求结尾完整 -->，-- 即可（chunk 可能拆断 --> 为 --\n>）
_FINDINGS_PATTERN_LOOSE = re.compile(
    r'<!--\s*autopilot-findings\s*(.*?)(?:\s*-->|\s*--\s*$)',
    re.DOTALL
)

_FINDINGS_FORMAT_TEMPLATE = """\
请在执行结果的末尾输出任务产出列表，用 HTML 注释标记包裹（必须严格按以下格式，不要在标记头或 JSON 的 key 中插入换行符）：

<!-- autopilot-findings
{"result":"ok","summary":"执行结论：整体判定 + 关键产出和需关注事项，2-4 句","findings":[{"id":"f1","title":"问题标题","severity":"high","category":"security","description":"问题描述和建议","suggested_assignee":"coding","suggested_skill":"implementation"}]}
-->

规则：
- 标记头必须是 <!-- autopilot-findings，中间不能有空格或换行
- JSON 必须是单行紧凑格式，key 和 value 之间不要加换行符
- result: ok/warning/error 三档整体判定 —— ok=任务目标达成且无需关注事项；warning=任务完成但存在需要关注的事项；error=任务未能达成目标或发现需立即处理的问题
- summary 是结论性概览：先给整体判定（对应 result 的中文描述），再概括关键产出和需要关注的事项，2-4 句，不要罗列所有 finding
- severity: high/medium/low
- category: security/quality/documentation/performance/other
- findings 为空数组表示未发现问题
- 即使未发现问题也要包含空数组：{"result":"ok","summary":"任务执行完成，未发现问题","findings":[]}"""

def _strip_trailing_garbage(raw: str) -> str:
    """剥离 JSON 尾部非 JSON 残余字符。

    ACP 流式 chunk 边界可能在 --> 前留下 - 或 -- 残片，
    _ensure_closed 只补闭合括号不剥这类垃圾 → json.loads 报 Extra data。
    策略：从尾部往前扫，跳过空白和 - 字符，找到最后一个 } 为止。
    """
    s = raw.rstrip()
    while s and s[-1] in ('-', ' ', '\t', '\n', '\r'):
        s = s[:-1].rstrip()
    return s

def _heal_findings_marker(text: str) -> str:
    """修复 ACP 流式输出在标记头中插入的换行符。

    流式 chunk 边界可能在 <!-- autopilot-findings 中插入 \\n，
    如 <!-- autop\\nilot-findings，导致正则匹配失败。
    """
    idx = text.find('<!-- autop')
    if idx < 0:
        return text
    fidx = text.find('findings', idx)
    if fidx < 0:
        return text
    header_end = fidx + len('findings')
    header = text[idx:header_end]
    if '\n' in header:
        # 标记头被插换行（如 <!-- autop\nilot-findings），拼回去
        text = text[:idx] + header.replace('\n', '') + text[header_end:]
        header_end = idx + len('<!-- autopilot-findings')

    # 修复流式 chunk 边界拆断结尾 --> 的情况（如 --\n> / --\n\n>）：
    # 仅当整个文本找不到完整 --> 时才归一，避免误伤正文里恰好出现的 --\n>
    if '-->' not in text:
        _TAIL_BROKEN = re.compile(r'--[ \t]*\n+[ \t]*>')
        m = _TAIL_BROKEN.search(text, header_end)
        if m:
            text = text[:m.start()] + '-->' + text[m.end():]
    return text

DEDUP_LEVEL_EXACT = "exact_duplicate"

DEDUP_LEVEL_SUSPECTED = "suspected_duplicate"

DEDUP_LEVEL_NOT = "not_duplicate"

DEDUP_LEVELS = (DEDUP_LEVEL_EXACT, DEDUP_LEVEL_SUSPECTED, DEDUP_LEVEL_NOT)

# 写入公开 Issue 描述 / 确认人字段的限长（防 LLM 长文注入公开面）
DEDUP_NOTE_MAX_CHARS = 200

DEDUP_CONFIRMED_BY_MAX_CHARS = 64

def normalize_dedup_level(raw) -> str:
    """判定级别归一（fail-closed）。

    合法枚举原样返回；空串=LLM 未分类（保持既有放行行为）；
    非法/拼错的非空级别一律降级为 suspected_duplicate，杜绝漏发/拼错绕过 409 门禁。
    """
    level = str(raw or "").strip().lower()
    if not level:
        return ""
    return level if level in DEDUP_LEVELS else DEDUP_LEVEL_SUSPECTED

def sanitize_dedup_note(raw) -> str:
    """dedup_note 压平换行 + 限长（写入公开 Issue 描述前调用）。"""
    return " ".join(str(raw or "").split())[:DEDUP_NOTE_MAX_CHARS]

def sanitize_dedup_confirmed_by(raw) -> str:
    """dedup_confirmed_by 压平 + 限长（确认人身份字段，非自由文本）。"""
    return " ".join(str(raw or "").split())[:DEDUP_CONFIRMED_BY_MAX_CHARS]

def dedup_auto_merge_allowed(dedup_level, dedup_confirmed: bool = False) -> bool:
    """并入挂靠门禁：exact 允许；未分类（空）保持既有行为允许；疑似/未知需 owner 确认。"""
    level = normalize_dedup_level(dedup_level)
    if level in ("", DEDUP_LEVEL_NOT, DEDUP_LEVEL_EXACT):
        return True
    return bool(dedup_confirmed)

def parse_findings(agent_output: str) -> dict:
    """从 agent 产出中解析问题列表。

    返回: {"summary": str, "findings": list, "parse_error": str}
    解析失败时 findings 为空列表。
    """
    # 修复 ACP 流式输出在标记头中插入的换行符（如 autop\nilot → autopilot）
    _text = _heal_findings_marker(agent_output or "")

    # 宽松匹配：允许 autopilot 和 -findings 之间有换行/空格，标记头后换行或同行均接受
    # 先尝试严格匹配（结尾 -->），再降级宽松匹配（结尾 --，chunk 可能拆断 --> 为 --\n>）
    match = re.search(
        r'<!--\s*autopilot[\s\-]*findings\s*(.*?)\s*-->',
        _text,
        re.DOTALL
    )
    if not match:
        match = re.search(
            r'<!--\s*autopilot[\s\-]*findings\s*(.*?)(?:\s*-->|\s*--\s*$)',
            _text,
            re.DOTALL
        )
    if not match:
        return {"summary": "", "findings": [], "parse_error": "no findings block found"}

    try:
        raw = match.group(1).strip()
        # 复用 hermes_acp 的 JSON 修复函数（兜底：hermes ACP flush 边界导致字段名断裂等）
        try:
            from src.domains.runtime.agents.hermes_acp import _fix_json_newlines, _ensure_closed
            raw = _fix_json_newlines(raw)
            raw = _ensure_closed(raw)
        except ImportError:
            pass  # hermes_acp 不可用时回退原有容错
        # 剥离 JSON 尾部残余（流式 chunk 可能在 --> 前留下 - 或 -- 残片，
        # _ensure_closed 不处理非括号垃圾 → json.loads 报 Extra data）
        raw = _strip_trailing_garbage(raw)
        data = json.loads(raw)
        # 修复流式输出在 JSON key 中插入的换行符（如 "description\n" → "description"）
        data = {k.replace('\n', '') if isinstance(k, str) else k: v for k, v in data.items()}
        findings = data.get("findings", [])
        valid = []
        for f in findings:
            if not isinstance(f, dict):
                continue
            # 同上，修复 finding 对象 key 中的换行符
            f = {k.replace('\n', '') if isinstance(k, str) else k: v for k, v in f.items()}
            if not f.get("id") or not f.get("title") or not f.get("description"):
                continue
            f.setdefault("severity", "medium")
            f.setdefault("suggested_assignee", "coding")
            f.setdefault("suggested_skill", "implementation")
            # Issue #697：判定级别与差异说明透传（exact_duplicate/suspected_duplicate/not_duplicate）；
            # 级别在解析层即归一 fail-closed（漏发/拼错的非空级别按疑似重复处理，杜绝绕过 409 门禁）
            f["dedup_level"] = normalize_dedup_level(f.get("dedup_level"))
            f["dedup_note"] = sanitize_dedup_note(f.get("dedup_note"))
            valid.append(f)
        return {
            "result": data.get("result", ""),
            "summary": data.get("summary", ""),
            "findings": valid,
            "parse_error": "" if valid else "no valid findings"
        }
    except json.JSONDecodeError as e:
        return {"summary": "", "findings": [], "parse_error": str(e)}

def _build_autopilot_prompt(task: dict, repo_key: str, repository: str) -> str:
    """构建定时任务的 prompt。不依赖 issue/scene/pipeline 上下文。"""
    parts = []
    parts.append("## 定时任务\n")
    parts.append(f"任务名称: {task['name']}\n")
    parts.append(f"仓库: {repository}\n")
    parts.append(f"任务指令:\n{_payload_guard.INSTRUCTION_BEGIN}\n{task.get('instruction', '')}\n"
                 f"{_payload_guard.INSTRUCTION_END}\n")

    # skill 注入（可选）
    skill_name = task.get("skill_name", "")
    if skill_name:
        parts.append(f"\n## Skill: {skill_name}\n")
        parts.append(f"Skill 文件：{{{{SKILL_DIR}}}}/{skill_name}/SKILL.md\n")
        parts.append("技能内容位置：环境变量 DEVOPS_SKILLS_DIR 与 {{SKILL_DIR}} 指向同一目录；"
                     f"布局为 {skill_name}/SKILL.md（主文件）与 {skill_name}/references/ 参考文件（同目录下）。\n")
        parts.append("**必须先执行**：用 read tool 读取该 SKILL.md，并严格执行其中的指令。\n")
        parts.append("若技能目录为空或文件缺失（降级下发，见 [Skill Materialization Notice]），"
                     "改用 `grape skills detail` 或平台 skills API 取回技能内容，禁止无技能继续执行。\n")

    # 环境变量提示（custom_fields + work_branch）
    env_lines = []
    wb = task.get("work_branch", "")
    if wb:
        env_lines.append("- GRAPE_WORK_BRANCH")
    cf_raw = task.get("custom_fields", "")
    if cf_raw:
        try:
            cf_list = json.loads(cf_raw) if isinstance(cf_raw, str) else cf_raw
            for f in cf_list:
                fname = (f.get("name") or "").strip()
                if fname:
                    env_lines.append(f"- {fname}")
        except Exception:
            pass
    if env_lines:
        parts.append("\n## 环境变量\n")
        parts.append("以下环境变量已注入，执行前请先读取（printenv）:")
        parts.extend(env_lines)
        parts.append("")

    _run_params = task.get("_run_params") or {}
    # 组织分析任务不再用 custom_fields 里的 GRAPE_MANAGED_BY 标记（GRAPE_* 是保留
    # 环境变量，前端不可保存、执行侧也不注入）。受管身份改由 skill 判定。
    _is_org_analysis = str(task.get("skill_name") or "") == _ORG_ANALYSIS_SKILL
    if _run_params:
        parts.append("\n## 本次运行参数（JSON）\n")
        parts.append("```json")
        parts.append(json.dumps(_run_params, ensure_ascii=False, indent=2))
        parts.append("```")
    parts.append("\n请执行以上任务指令，分析仓库代码/依赖/文档/配置等。")
    if _is_org_analysis:
        parts.append("\n## 输出要求\n")
        parts.append("严格按 org-repo-analyzer 技能执行：通过平台 API 获取上下文并回传结构化 JSON；"
                     "不要输出 findings 列表，不要修改仓库代码，不要创建 Issue/PR。")
    else:
        parts.append("\n## 输出格式要求\n")
        parts.append(_FINDINGS_FORMAT_TEMPLATE)
    parts.append("\n## 项目知识\n")
    parts.append("项目知识文档位于工作目录中，存在则用 read tool 读取。")
    return "\n".join(parts)

# Autopilot 任务来源标记（Issue #3744）：agent_tasks.issue_id 合成键前缀。
# 与下方 event_seq 高位命名空间同为「任务来源」单一判定依据，供场景校正入口短路。
# Issue #3908：前缀/命名空间常量下沉 kernel 单点，这里保留符号为别名，既有
# 静态守护用例（test_autopilot_event_seq_namespace.py）继续有效。
_AUTOPILOT_ISSUE_ID_PREFIX = SYNTHETIC_CARD_PREFIX

# Autopilot 不使用 events 表，但 agent_tasks.event_seq 需要非 0 且不能与真实事件
# 序号碰撞（历史实现直接传 exec_id，重放/已有 events 的库会命中旧事件状态，
# 被 executor 误判为 event:failed 而提前 kill）。用高位命名空间隔离。
_AUTOPILOT_EVENT_SEQ_BASE = AUTOPILOT_EVENT_SEQ_BASE


def _autopilot_event_seq(exec_id: int) -> int:
    return _AUTOPILOT_EVENT_SEQ_BASE + int(exec_id or 0)


def _resolve_autopilot_account(task: dict, repo_key: str, exec_id: int,
                               repository: str = "") -> str:
    """Issue #3905：autopilot 任务 $ACCOUNT 解析（任务创建者 → 仓库属主兜底）。

    autopilot 无事件触发人，三级事件回退链（actor → payload.account → issue_creator）
    对它恒空。此前只取「任务创建者」（autopilot_tasks.created_by）且硬编码
    ``owner_fallback=False``，created_by=0 的历史任务必然落空 → 生产日 2,762 条
    ACCOUNT_MISSING。本函数在创建者缺失时**显式为 autopilot 放行**仓库属主回退
    （人工/事件驱动路径仍禁止，Issue #1819 语义不变），并留结构化审计：
    ``ACCOUNT_OWNER_FALLBACK``（命中）/ ``ACCOUNT_MISSING``（仍不可得，owner_fallback=true）。
    """
    from src.domains.runtime.pipeline.account_env import (
        log_account_alert, owner_account_for_repo, task_creator_account)

    account = task_creator_account(task.get("created_by") or 0)
    if account:
        return account
    owner = owner_account_for_repo(repo_key)
    if owner:
        # 语义是属主兜底而非本次触发人，必须可审计（#1819 安全语义）
        log_account_alert(
            "ACCOUNT_OWNER_FALLBACK", level="info",
            event_type="autopilot",
            repository=repository or repo_key,
            repo_key=repo_key,
            exec_id=exec_id,
            account_source="repo_owner",
        )
        return owner
    # created_by=0 的历史任务属常态，按 info 记录以免稀释真实 warning 信号。
    log_account_alert(
        "ACCOUNT_MISSING", level="info",
        event_type="autopilot",
        repository=repository or repo_key,
        repo_key=repo_key,
        exec_id=exec_id,
        fallback="autopilot_created_by->repo_owner->none",
        owner_fallback=True,
        account_source="task_creator",
    )
    return ""


def _execute_autopilot_agent(repo_key: str, task: dict, exec_id: int):
    """执行单个 autopilot agent（在线程池中运行）。

    不走 _execute_agent_inner / build_devops_agent_prompt / 事件系统。
    直接构建 prompt → 物化 workdir → 调 stream_devops_agent。
    """
    from src.kernel.repo_key import from_repo_key, split_owner_repo
    from src.domains.runtime.engine.engine_select import pick_engine, engine_name
    from src.domains.runtime.engine.instances import runtime_instance_name
    from src.domains.runtime.pipeline.event_pipeline import (
        get_agent_workdir, _materialize_direct_workdir, get_agent_display_name,
        _create_direct_task,
    )

    agent_type = _FIXED_AGENT_TYPE  # 固定 'issue'，不再从 task 读取
    skill_name = task.get("skill_name", "")
    repository = from_repo_key(repo_key) or repo_key

    # 1. 选引擎
    engine_id = pick_engine(repo_key, agent_type, fallback_runtime_id=0)
    # legacy 模式 / 无场景绑定时，按任务级 engine_runtime_ids 随机选健康引擎。
    # 组织 AI 分析任务通过该路径实现「随机可用运行时」，不依赖场景绑定。
    if engine_id is None:
        try:
            _raw_ids = task.get("engine_runtime_ids") or ""
            _ids = json.loads(_raw_ids) if isinstance(_raw_ids, str) else _raw_ids
            if isinstance(_ids, list) and _ids:
                from src.domains.runtime.engine.engine_select import (
                    _engines_by_ids, _health_ok, _norm_repo, load_engine_selection,
                    _filter_by_tmp_headroom,
                )
                _members = _engines_by_ids(
                    [int(x) for x in _ids if str(x).strip().isdigit()],
                    _norm_repo(repo_key), load_engine_selection())
                # Issue #4445：任务级绑定随机选机同样受 /tmp 水位门约束
                _healthy = _filter_by_tmp_headroom(
                    [m for m in _members if _health_ok(m)])
                if _healthy:
                    import random as _random
                    engine_id = _random.choice(_healthy)["runtime_id"]
                    log.info(f"Autopilot exec {exec_id}: picked random task engine "
                             f"id={engine_id} from {len(_healthy)} healthy")
        except Exception as _se:
            log.warning(f"Autopilot exec {exec_id}: task engine pick failed: {_se}")
    if engine_id is None:
        # Issue #3800：任务级绑定全灭 / 绑定悬空属于环境性失败——写 error_code 交给收口段
        # 走退避/熔断通道，而不是记一条「无可用引擎」后每 tick 重来一次。
        _probe = _probe_task_binding(task, repo_key)
        _code, _msg = _binding_failure_code(_probe)
        if _code:
            _update_execution_result(exec_id, "failed", error=_msg, error_code=_code)
            return
        log.warning(f"Autopilot exec {exec_id}: no engine for {agent_type}")
        _update_execution_result(exec_id, "failed", error="无可用引擎")
        return

    inst_name = runtime_instance_name(engine_id) or engine_name(engine_id) or ""
    backend = inst_name

    # 判断执行模式：DIRECT（本机）或 REMOTE（远端 worker）/ 广播
    from src.domains.runtime.engine.service import runtime_execution_kind, EXEC_MODE_DIRECT, get_execution_mode
    from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
    if engine_id:
        _kind = runtime_execution_kind(engine_id)
    else:
        # engine_id=0: plugin 模式下是广播，否则 direct
        _kind = EXEC_MODE_DIRECT if (not is_plugin_mode() or get_execution_mode() == EXEC_MODE_DIRECT) else "broadcast"
    _is_broadcast = (_kind == "broadcast")
    _is_direct = (_kind == EXEC_MODE_DIRECT)

    # 2. 工作目录
    ws = get_agent_workdir(repo_key, agent_type, "")
    os.makedirs(ws, exist_ok=True)

    # 3. bot token 校验（D101 方案二 W5，评审 v2 第 3 点）：传输值退役恒空，
    # 校验只取来源级别（resolve_config_level 纯读，不检查过期不触发 refresh，
    # 禁消费 .token）——空启动守卫语义保留（无任何 bot 配置 → 不启动），
    # token 值传输职责移交 claim 唯一注入点。
    repo_token = ""
    try:
        from src.kernel.token_service import resolve_repo_config_level
        _lvl = resolve_repo_config_level(repo_key).level or ""
        if _lvl == "":
            log.warning(f"Autopilot exec {exec_id}: no bot token configured for {repo_key} (empty short-circuit)")
        elif _lvl == "user":
            log.warning(f"Autopilot exec {exec_id}: repo {repo_key} is user-level (claim-time injection)")
        # repo_token 不再赋值传输——恒空进 enqueue（行值退役）
    except Exception as e:
        log.warning(f"Autopilot exec {exec_id}: token config check failed: {e}")

    # 4. 构建 prompt
    prompt = _build_autopilot_prompt(task, repo_key, repository)

    # 5. 物化 workdir（project-info + skill 如果有）
    # ⚠️ 仅 DIRECT 模式做服务端物化 + {{SKILL_DIR}} 替换（占位符换成服务端本机 ws/.skills 路径）。
    #    REMOTE/广播模式保留 {{SKILL_DIR}} 占位符——worker 认领后在自己的工位物化技能
    #    （agent.py: prompt.replace("{{SKILL_DIR}}", skill_dir)），技能内容则由 enqueue_task
    #    按 skill_name + repo_key 解析打包随任务下发。
    #    历史 bug（2026-10-13 task 16 两次失败根因）：REMOTE 也走了服务端替换，把服务端的
    #    /root/grape-workspaces/... 绝对路径烧进 prompt，远端非 root worker（如 0005 liufei 用户）
    #    读 /root 被拒 → "SKILL.md 无法访问（权限被拒）"。10-12 exec 350 成功纯属 agent 自行
    #    glob 搜到 /home/{user} 副本自救，不可依赖。
    evt = {"type": "autopilot_event", "repo_key": repo_key, "issue_id": "", "payload": {}}
    if _is_direct:
        prompt = _materialize_direct_workdir(ws, repo_key, agent_type, skill_name, evt, "",
                                             prompt, engine_name=inst_name or backend or "")

    # 6. 环境变量（定时任务不需要场景/issue相关变量）
    agent_display_name = get_agent_display_name(agent_type)
    from src.kernel.prompt_builder import resolve_task_server_env
    # Issue #1660：REPO_OWNER/REPO_NAME 由 REPO_FULL_NAME 派生（缺失回退 repo_key）。
    from src.kernel.repo_key import derive_repo_identity
    from src.kernel.repo_key import repo_identity_source
    _full_name, _repo_owner, _repo_name = derive_repo_identity(repository, repo_key)
    # Issue #1819：autopilot 无事件 actor，不得把仓库全名（owner/repo）注入 $ACCOUNT。
    # Issue #3905：解析顺序 = 任务创建者（task_creator_account，autopilot_tasks.created_by
    # → user_accounts.username）→ 仓库属主兜底（仅 autopilot 放行）→ 仍不可得 ACCOUNT_MISSING
    # （level=info，owner_fallback=true 留审计）。解析/审计细节见 _resolve_autopilot_account。
    _autopilot_account = _resolve_autopilot_account(task, repo_key, exec_id, repository)
    env_extra = {
        "REPO_FULL_NAME": _full_name or repository,
        "REPO_OWNER": _repo_owner,
        "REPO_NAME": _repo_name,
        # Issue #4087：任务终态可见的身份来源（invoked/fallback）。
        "REPO_IDENTITY_SOURCE": repo_identity_source(repository, repo_key),
        "ACCOUNT": _autopilot_account,
        # Issue #1577：与事件/chat 同源注入两项服务基址，远端 autopilot worker
        # 的业务命令免 --base-url 可用（direct 模式注入本机回环同样正确）。
        **resolve_task_server_env(engine_id),
    }
    # 注入 custom_fields（自定义环境变量）和 work_branch
    # Issue #4066：不再逐条 WARNING（一条执行会把整批 custom_fields 刷成多行噪声），
    # 改为一次执行一条 info 汇总（injected/skipped + 变量名）。非法/保留项写侧已 400
    # 拒绝，这里只兜底存量数据；平台已注入的键（如 GRAPE_ORG_ID）不由任务覆盖。
    _task_custom_fields = task.get("custom_fields") or ""
    if _task_custom_fields:
        _cf_injected: list = []
        _cf_skipped: list = []
        try:
            _cf_list = json.loads(_task_custom_fields) if isinstance(_task_custom_fields, str) else _task_custom_fields
            from src.kernel.scene_custom_env import (
                audit_custom_field_injection,
                is_upper_name,
                is_reserved_name,
                log_injection_audit,
            )
            _cf_audited: list = []
            for _f in (_cf_list or []):
                _fname = (_f.get("name") or "").strip() if isinstance(_f, dict) else ""
                if not _fname or not is_upper_name(_fname) or is_reserved_name(_fname):
                    _cf_skipped.append(_fname)
                    continue
                # 合法字段纳入审计（即使被平台键覆盖，也应以最终 env 值判定为已注入）。
                _cf_audited.append(_f)
                if _fname in env_extra:
                    _cf_skipped.append(_fname)
                    continue
                env_extra[_fname] = str(_f.get("value", ""))
                _cf_injected.append(_fname)
            # Issue #5456：字段级注入审计——密文与非密同口径；只记录变量名/状态，
            # 不记录值。已配置但最终 env 无值 → 注入链路丢失，单条 WARNING 可定位。
            _audit = audit_custom_field_injection(None, _cf_audited, env_extra)
            log_injection_audit(log, f"Autopilot exec {exec_id}", _audit)
        except Exception as _e:
            log.warning(f"Autopilot exec {exec_id}: inject custom_fields failed: {_e}")
        if _cf_injected:
            # Issue #6146：显式记录本次注入的自定义变量名，供 hermes ACP 环境白名单
            # 放行 is_secret=true 字段（自定义名不受 REPO_/GRAPE_ 前缀约束）。
            try:
                from src.kernel.scene_custom_env import CUSTOM_ENV_ALLOW_KEY
                _prev_allow = {}
                try:
                    _prev_raw = json.loads(env_extra.get(CUSTOM_ENV_ALLOW_KEY) or "{}")
                except Exception:
                    _prev_raw = {}
                if isinstance(_prev_raw, list):
                    _prev_allow = {str(n): env_extra.get(str(n), "")
                                   for n in _prev_raw if n}
                elif isinstance(_prev_raw, dict):
                    _prev_allow = {str(k): v for k, v in _prev_raw.items() if k}
                # 新版清单登记 name→value，executor 只取登记值，不再回读 proc_env
                # 同名键（防止未注入的大写敏感键被清单名顺带带进沙箱，Issue #6146 QA）。
                _prev_allow.update({str(n): env_extra.get(str(n), "")
                                    for n in _cf_injected if n})
                env_extra[CUSTOM_ENV_ALLOW_KEY] = json.dumps(
                    _prev_allow, ensure_ascii=False)
            except Exception as _allow_e:
                log.warning(f"Autopilot exec {exec_id}: write custom env allow-list failed: {_allow_e}")
        if _cf_injected or _cf_skipped:
            log.info(
                f"Autopilot exec {exec_id}: custom env injected={len(_cf_injected)} "
                f"skipped={len(_cf_skipped)} names={','.join(_cf_injected)} "
                f"skipped_names={','.join(n for n in _cf_skipped if n)}")
    # 自动化任务（autopilot）默认给最长档 max（超时 7200s / 静默 2400s）：
    # 巡检、报表聚合、批量分析类自动化常需 >1h，默认 3600 会拦腰截断。
    # 注入放在 custom_fields 合并之后：同名 custom_field 由运维显式配置时
    # 覆盖本默认值（setdefault 语义），不会被当成重复键静默丢弃。
    env_extra.setdefault("RUNTIME_TIMEOUT_TIER", "max")
    _task_work_branch = task.get("work_branch") or ""
    if _task_work_branch:
        env_extra["GRAPE_WORK_BRANCH"] = _task_work_branch
    # Issue #2225：会话级唯一暂存目录（同一自动化任务每次触发独立目录，避免并发互覆写）。
    try:
        from src.domains.runtime.engine.session_tmpdir import inject_session_tmpdir_env
        inject_session_tmpdir_env(env_extra, f"autopilot-{exec_id}")
    except Exception as _tmp_e:
        log.warning(f"Autopilot exec {exec_id}: inject session tmpdir failed: {_tmp_e}")

    # Issue #1811：定时调度与 event_pipeline 同源注入 bot 身份，单点覆盖 DIRECT/REMOTE。
    # 函数内延迟 import，避免 scheduler ↔ event_pipeline 模块级循环依赖。
    from src.domains.runtime.pipeline.event_pipeline import _inject_bot_agent_env
    _inject_bot_agent_env(env_extra, repo_key, agent_type)
    if not env_extra.get("BOT_USERNAME"):
        log.warning(
            f"Autopilot exec {exec_id}: BOT_USERNAME unresolved for repo={repository}; "
            "skill author filtering will degrade"
        )

    # 7. 分流执行
    if _is_direct:
        # DIRECT 模式：本机执行
        _execute_autopilot_direct(repo_key, task, exec_id, agent_type, skill_name,
                                  engine_id, backend, inst_name, ws, prompt,
                                  repo_token, agent_display_name, env_extra, repository,
                                  evt)
    else:
        # REMOTE / 广播模式：入队让远端 worker 认领
        _execute_autopilot_remote(repo_key, task, exec_id, agent_type, skill_name,
                                  engine_id, backend, inst_name, ws, prompt,
                                  repo_token, agent_display_name, env_extra, repository, evt)

def _persist_execution_agent_task_id(exec_id: int, task_id) -> None:
    """Issue #5456：回写 autopilot_executions.agent_task_id（direct/remote 同口径）。

    agent_task_id 是字段级审计反查任务侧 custom_fields 的唯一权威关联；direct 模式
    历史只在 enqueue 后就绪，直发从未回写 → 已配置且已注入字段被误报未配置。
    回写失败只告警，不影响派发主流程（历史空值行另有受约束兜底）。
    """
    try:
        with _rt_cursor_for("runtime", write=True) as _c:
            _c.execute(
                "UPDATE autopilot_executions SET agent_task_id=? WHERE id=?",
                (str(task_id), exec_id))
    except Exception as _at_e:
        log.warning(f"Autopilot exec {exec_id}: persist agent_task_id failed: {_at_e}")


def _execute_autopilot_direct(repo_key, task, exec_id, agent_type, skill_name,
                              engine_id, backend, inst_name, ws, prompt,
                              repo_token, agent_display_name, env_extra, repository,
                              evt=None):
    """DIRECT 模式：本机 stream_devops_agent 执行。"""
    from src.domains.runtime.pipeline.event_pipeline import _create_direct_task

    # Issue #3201：接管 active 期间不建 task、不起 agent（执行记录置 skipped）。
    if _skip_autopilot_for_takeover(repo_key, task, exec_id):
        return

    # 创建 agent_tasks 记录（用 autopilot 专属 seq 命名空间，skip_event_config=True 不写 events 表）
    # P8-consistency：issue 回链键创建即落（无数字合成键，失败路径不丢统计），
    # 串行锁/工作目录/知识过滤均不受影响（见 _autopilot_issue_ref）。
    # Issue #3963（复审 Required）：direct 派发撞 repo-dispatch 租约时
    # _create_direct_task 抛 RepoDispatchBusyError（瞬态）——与 REMOTE 入队同口径
    # 落 skipped + error_code，交给 _execute_task 瞬态通道（不消耗 attempt /
    # 超预算 requeue 下一 tick），不再「创建任务记录失败」记 failed（撞锁即判死）。
    # Issue #3905（PR #2170 复审 Required）：传给 _create_direct_task 的 evt 必须带
    # autopilot 事件类型——_create_direct_task → _dispatch_ident → resolve_actor_account
    # 靠 evt["type"] 判定 allow_owner_fallback（仅 autopilot* 自动放行「仓库属主回退」，
    # event_pipeline.resolve_actor_account:246-247）；传无 type 的字面 evt 会让 direct
    # 快照的 ACCOUNT 恒空（重派/接管读侧仍 degraded）。
    # 复用 _execute_autopilot_agent 已构造的 typed evt（含物化写入的 SKILL_CONSISTENCY_KEY /
    # _skill_materialize），并附本次执行真实的 env_extra：快照 = 现场 env，杜绝第二套解析。
    _dispatch_evt = dict(evt) if isinstance(evt, dict) else {}
    _dispatch_evt.setdefault("type", "autopilot_event")
    _dispatch_evt.setdefault("repo_key", repo_key)
    _dispatch_evt.setdefault("issue_id", "")
    _dispatch_evt.setdefault("payload", {})
    # 空值不覆盖 build_task_env 的解析结果（ACCOUNT 两条链同源，空即真不可得）
    _dispatch_evt["_env_extra"] = {k: v for k, v in (env_extra or {}).items()
                                   if str(v or "").strip()}
    try:
        task_id = _create_direct_task(
            repo_key, _autopilot_event_seq(exec_id), agent_type, backend, skill_name,
            "", engine_id, _dispatch_evt,
            issue_id=_autopilot_issue_ref(task.get("id")), skill_id=0, skip_event_config=True,
        )
    except Exception as _dt_e:
        _dt_code = _enqueue_failure_code(_dt_e)
        _dt_status = "skipped" if _dt_code == ERROR_REPO_DISPATCH_BUSY else "failed"
        if _dt_code == ERROR_REPO_DISPATCH_BUSY:
            log.warning(f"Autopilot exec {exec_id}: direct dispatch busy (transient, retryable): {_dt_e}")
        else:
            log.error(f"Autopilot exec {exec_id}: _create_direct_task failed: {_dt_e}")
        _update_execution_result(exec_id, _dt_status, error=f"直发建任务异常: {_dt_e}",
                                 error_code=_dt_code)
        return
    if not task_id:
        log.warning(f"Autopilot exec {exec_id}: _create_direct_task failed")
        _update_execution_result(exec_id, "failed", error="创建任务记录失败")
        return

    # Issue #5456：直发模式与远端同口径回写 agent_task_id，供审计反查任务侧配置。
    _persist_execution_agent_task_id(exec_id, task_id)

    log.info(f"Autopilot exec {exec_id}: starting direct agent={agent_type} engine={inst_name}")

    # Issue #887（QA 修复）：direct 端执行前技能一致性硬校验——复用 _materialize_direct_workdir
    # 物化后写入 evt 的判定结果（SKILL_CONSISTENCY_KEY），与 event_pipeline._execute_agent_inner
    # 口径一致（物化后校验，残留缓存+绑定未物化才拒绝），不再在物化前另起一套 verify
    # （旧实现与物化时序/口径不一致，存在误拒）；拒绝消息经 skill_mismatch_error 单一实现。
    try:
        from src.domains.runtime.engine.skill_materialize import (SKILL_CONSISTENCY_KEY,
                                                   skill_mismatch_error)
        from src.domains.runtime.engine.task_log_stream import build_skill_source_message
        _sv = (evt or {}).get(SKILL_CONSISTENCY_KEY) or {}
        _sk_mat = (evt or {}).get("_skill_materialize") or {}
        if not _sv:
            # 判定缺失（物化异常等）→ 显式降级放行 + 告警，不静默当作通过
            log.warning(f"Autopilot exec {exec_id}: skill consistency verdict missing "
                        f"(materialize degraded); degraded pass")
        else:
            _src_line = build_skill_source_message(
                _sv.get("bound", ""), _sv.get("actual", ""), _sv.get("source", ""),
                ok=_sv.get("ok", True), reason=_sv.get("reason", ""),
                source_info=_sk_mat.get("source") or None,
                drift=_sk_mat.get("drift") or None)["data"]["text"]
            log.info(f"Autopilot exec {exec_id}: skill source {_src_line}")
            if _sv.get("ok") is False:
                _sv_err = skill_mismatch_error(_sv)
                log.error(f"Autopilot exec {exec_id}: skill consistency refused: {_sv_err}")
                _finalize_autopilot_task(task_id, exec_id, 1, _sv_err)
                _update_execution_result(exec_id, "failed", error=_sv_err)
                return
    except Exception as _sc_e:
        log.warning(f"Autopilot exec {exec_id}: skill consistency verify failed: {_sc_e}")

    exit_code = -1
    final_text = ""

    # 用量采集（审计 2026-10-17）：autopilot DIRECT 模式跑在主控进程里，以前不记 token
    from src.domains.insight.public import master_usage_for_task as _master_for_task
    _mu = _master_for_task(task_id, backend, cwd=ws, session_id="", seq=exec_id,
                           repo_key=repo_key, agent_type=agent_type,
                           engine_id=int(engine_id or 0))
    _mu.start()

    try:
        from src.domains.runtime.engine.session_tmpdir import (
            ensure_session_tmpdir, verify_session_tmpdir)
        ensure_session_tmpdir(env_extra, f"autopilot-{exec_id}", workspace=ws)
        # Issue #6285 执行前校验：执行前再比一次工作区期望令牌与声明探针，块间清空即回退。
        verify_session_tmpdir(env_extra, workspace=ws)
    except Exception as _tmp_e:
        log.warning(f"Autopilot exec {exec_id}: ensure session tmpdir failed: {_tmp_e}")
    try:
        from src.domains.runtime.engine.executor import stream_devops_agent
        for evt_type, data in stream_devops_agent(
            prompt, ws, session_id="",
            event_type="autopilot_event",
            account=repository, bot_token=repo_token,
            agent_name=agent_display_name,
            agent_label=f"[Autopilot:{agent_type}|repo:{repository}|engine:{inst_name}]",
            env_extra=env_extra,
            repo_key=repo_key,
        ):
            _mu.feed(evt_type, data)
            if evt_type == "done":
                d = data
                exit_code = d.get("exit_code", -1)
                final_text = d.get("text", "")
                log.info(f"Autopilot exec {exec_id}: done exit={exit_code} text_len={len(final_text)}")
    except Exception as e:
        log.error(f"Autopilot exec {exec_id}: agent execution crashed: {e}")
        final_text = f"执行异常: {e}"
        exit_code = 1

    # Issue #2225：direct 自动化任务结束清理自身暂存目录。
    try:
        from src.domains.runtime.engine.session_tmpdir import cleanup_session_tmpdir
        cleanup_session_tmpdir(env_extra)
    except Exception as _tmp_e:
        log.warning(f"Autopilot exec {exec_id}: session tmpdir cleanup failed: {_tmp_e}")
    # 更新 agent_tasks 状态（用 task_id 精确更新）
    _finalize_autopilot_task(task_id, exec_id, exit_code, final_text)
    # 用量落台账：放在任务终态之后（引擎已退出、账本已落盘），失败只打日志
    try:
        _mu.finish(session_id="")
    except Exception as _ue:
        log.warning(f"Autopilot exec {exec_id}: usage finish failed: {_ue}")

def _execute_autopilot_remote(repo_key, task, exec_id, agent_type, skill_name,
                              engine_id, backend, inst_name, ws, prompt,
                              repo_token, agent_display_name, env_extra, repository, evt):
    """REMOTE / 广播模式：入队让远端 worker 认领执行。"""
    from src.domains.runtime.engine.service import enqueue_task
    from src.domains.runtime.engine.engine_select import POOL_SOURCE_DIRECTED as _PS_DIRECTED
    from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir as _gaw
    from src.api.session_store import get_or_create_agent_session, get_or_create_issue_session
    from src.kernel.prompt_builder import _resolve_server_url

    # 获取会话
    session = get_or_create_agent_session(repo_key, agent_type, backend or "")
    agent_session_id = session.get("id", "")
    if not agent_session_id:
        log.warning(f"Autopilot exec {exec_id}: no agent_session_id for {repo_key}/{agent_type}")
        _update_execution_result(exec_id, "failed", error="无 agent 会话")
        return

    # Autopilot 独立串行槽：合成 issue_id（autopilot-<任务id>，同一任务每次触发相同），
    # 复用 issue_agent_session 机制。同任务运行中时 D9 串行锁自动拦截二次触发（防误触）；
    # 不同 autopilot 任务各持独立会话，互不排队。每次触发前清空续接指针 → 全新上下文开始。
    # 注意：清空必须走直接 UPDATE（update_issue_session 的空指针不覆盖），且只影响合成会话行，
    # 不触碰真实 issue 的会话（主流程不受影响）。
    _synthetic_issue = f"{_AUTOPILOT_ISSUE_ID_PREFIX}{task.get('id') or ''}"
    _isess = get_or_create_issue_session(repo_key, agent_type, _synthetic_issue)
    _autopilot_issue_session_id = _isess.get("id") or ""
    if _autopilot_issue_session_id:
        try:
            with db_lock:
                c = db.cursor()
                c.execute(
                    "UPDATE issue_agent_session SET runtime_session_id='' "
                    "WHERE id=? AND issue_id=?",
                    (_autopilot_issue_session_id, _synthetic_issue)
                )
                db.commit()
        except Exception as _ce:
            log.warning(f"Autopilot exec {exec_id}: clear synthetic session pointer failed: {_ce}")

    # 广播模式设 pool_tag
    _pool_tag = agent_type if engine_id == 0 else ""

    # 任务级引擎限定：uid 模式（engine_runtime_uids 非空）优先 → uid 池路径；
    # legacy id 路径（engine_runtime_ids）行为不变——三分支判据不混装（Issue #1011）
    # Issue #259：写入前按健康过滤（复用 engine_select 的 _engines_by_ids + _health_ok）
    # Issue #3800：两条路径共用 `_probe_task_binding` 一次探测，健康过滤为空统一落
    # error_code（ENGINE_OFFLINE / BINDING_STALE），由 `_execute_task` 收口改走退避/熔断，
    # 不再在此处直接写一句中文 failed 让下一 tick 重来。
    # Issue #5978：任务级 engine_runtime_ids/uids = 用户在任务上显式圈定的引擎实例集合
    # （与 engine_config 定向同属「显式」）。入队必须同时落 pool_explicit=1 + 来源标记，
    # 否则入队侧按「无来源」推导成 0，broadcast_enabled=0 的引擎在 claim/claim_by_tag
    # 的显式分支（service.py:3076/4110）认领不到任务级绑定任务 → 自动化任务恒 queued
    # 直至判死（D06 第 6 面）。只有 _pool_engine_ids 非空才置显式（空集合=无约束广播，
    # 与认领侧「显式 + 集合非空」同一把尺子）。
    _pool_engine_ids = ""
    _pool_engine_source = ""
    _pool_explicit = 0
    if engine_id == 0:
        _probe = _probe_task_binding(task, repo_key)
        if _probe.get("mode") and _probe.get("error"):
            # 探测本身失败（DB 抖动）：不分类（避免把瞬时抖动记成「绑定悬空」触发重绑
            # 告警），也绝不回落到广播池——任务级绑定必须被尊重，宁可按普通失败留痕。
            log.warning(f"Autopilot exec {exec_id}: probe task engines failed: {_probe['error']}")
            _update_execution_result(
                exec_id, "failed",
                error=f"任务级引擎探测失败，未派发（{_probe['error']}）")
            return
        if _probe.get("mode"):
            if _probe.get("healthy"):
                _pool_engine_ids = json.dumps([m["runtime_id"] for m in _probe["healthy"]])
                _pool_engine_source = _PS_DIRECTED
                _pool_explicit = 1
                log.info(f"Autopilot exec {exec_id}: task 级限定（{_probe['mode']} 模式）"
                         f"engines={_pool_engine_ids} pool_explicit=1")
            else:
                _code, _msg = _binding_failure_code(_probe)
                # 单条结构化行由 `_handle_environmental_failure` 在收口段输出（含指纹），
                # 此处不再另发 WARNING/ERROR，避免「ERROR 无因 + WARNING 有因」割裂。
                _update_execution_result(exec_id, "failed", error=_msg, error_code=_code)
                return

    log.info(f"Autopilot exec {exec_id}: enqueuing remote agent={agent_type} engine={inst_name} pool_tag={_pool_tag}")

    # Issue #287/#4040：入队前预解析 skill_id。场景/自动化是仓库级共享配置，
    # 名字解析禁个人档（allow_user=False，只认 repo→official）；同名 user 技能
    # 不得被自动绑到 autopilot 任务。解析不中时降级 skill_id=0 + warning，不阻断入队。
    _skill_id = 0
    if skill_name:
        try:
            from src.domains.mgmt.public import resolve_skill_id  # 跨域走 owner public
            _skill_id = resolve_skill_id(skill_name, repo_key=repo_key,
                                         user_id=task.get("created_by") or 0,
                                         allow_user=False)
            if not _skill_id:
                log.warning(f"Autopilot exec {exec_id}: skill '{skill_name}' not resolved for "
                            f"creator={task.get('created_by')}, enqueue without skill files")
        except Exception as _se:
            log.warning(f"Autopilot exec {exec_id}: pre-resolve skill '{skill_name}' failed: {_se}")

    # Issue #3201：接管 active 期间不建 task（执行记录置 skipped，不消耗重试）。
    if _skip_autopilot_for_takeover(repo_key, task, exec_id):
        return

    try:
        task_id = enqueue_task(
            agent_session_id=agent_session_id,
            runtime_id=engine_id,
            prompt=prompt,
            cwd=ws,
            runtime_session_id="",
            event_type="autopilot_event",
            account=repository,
            user_id=task.get("created_by") or 0,  # Issue #432: 写任务创建者，user scope 引擎才能认领（原硬编码 0 导致个人级引擎绑定的自动化任务永久 queued）
            repo_gitcode_token="",  # D101: 行值退役恒空，claim 现取（W5）
            user_gitcode_token="",
            env_extra=env_extra,
            event_seq=_autopilot_event_seq(exec_id),
            issue_id=_autopilot_issue_ref(task.get("id")),
            # P8-consistency：issue 回链键创建即落（无数字合成键 autopilot-<letters>）。
            # 旧注释顾虑已由键的形态消除：纯字母键使 service._issue_num→0、
            # get_issue_scene 查不到行（回退 default），不会按 issue 号解析场景/成员知识/
            # 工作目录，也不会误挂真实 issue；串行锁只看 issue_session_id（不变）。
            repo_key=repo_key,
            agent_type=agent_type,
            skill=skill_name,
            skill_path="",
            skill_id=_skill_id,
            # Issue #4040：预解析已禁个人档，入队按名回退必须同口径（allow_user=False），
            # 否则 service 默认 allow_user=True 会重新绑定同名 user 技能并写回任务行。
            allow_user=False,
            server_url=_resolve_server_url(engine_id),
            issue_session_id=_autopilot_issue_session_id,
            pool_agent_type=_pool_tag,
            pool_tag=_pool_tag,
            pool_engine_ids=_pool_engine_ids,
            # Issue #5978：任务级显式集合必须带来源标记 + explicit=1（空集合不置显式）。
            pool_engine_source=_pool_engine_source,
            pool_explicit=_pool_explicit,
        )
        if not task_id:
            log.warning(f"Autopilot exec {exec_id}: enqueue_task failed")
            _update_execution_result(exec_id, "failed", error="入队失败")
            return

        # Issue #1546：执行记录直接持有 agent_tasks.id，反查不再依赖 event_seq 撞号。
        # 回写失败只告警，不影响派发主流程（历史空值行走受约束兜底）。
        # Issue #5456：与 direct 模式共用同一回写口径。
        _persist_execution_agent_task_id(exec_id, task_id)

        log.info(f"Autopilot exec {exec_id}: enqueued task_id={task_id}, waiting for worker...")

        # 远端执行是异步的，worker 认领后执行完会通过 report_messages/task_complete 回调更新 agent_tasks
        # autopilot_executions 状态需要轮询 agent_tasks 的状态来更新
        # 这里标记为 "dispatched"，后续由轮询或手动检查更新终态
        _update_execution_result(exec_id, "dispatched",
                                 result=f"已入队 task_id={task_id}，等待 worker 执行")

    except Exception as e:
        # Issue #3963：入队异常按分类落库。租约争用（busy）是瞬态，记 `skipped` +
        # error_code（非 failed：管理台/统计按 error_code 区分「排队冲突 / 执行失败」），
        # 由 `_execute_task` 的瞬态通道决定「同 tick 重试」还是「requeue 下一 tick」。
        _code = _enqueue_failure_code(e)
        _status = "skipped" if _code == ERROR_REPO_DISPATCH_BUSY else "failed"
        if _code == ERROR_REPO_DISPATCH_BUSY:
            # 瞬态争用不是执行失败：WARNING 级留痕（ERROR 面会被失败率类告警误计）
            log.warning(f"Autopilot exec {exec_id}: enqueue busy (transient, retryable): {e}")
        else:
            log.error(f"Autopilot exec {exec_id}: enqueue failed: {e}")
        _update_execution_result(exec_id, _status, error=f"入队异常: {e}", error_code=_code)

def _coerce_exit_code(exit_code) -> tuple[int, str]:
    """归一化 exec 的 exit_code：None/非法值 → ``(-1, 注记)``。

    Issue #3897 QA R1：上游 done 事件的 exit_code 可能为 None（`CommandResult.exit_code`
    初值，见 src/domains/runtime/agents/executor.py:2632），也可能被序列化成字符串。
    原先 `int(exit_code)` 直接抛 TypeError，从 `_finalize_autopilot_task` 无 try 包裹的
    收尾路径逃逸 → exec 行停留 running，结果/订阅/用量收尾全被跳过。
    返回 ``(code, note)``：note 非空表示「退出码未上报/不可解析」，让 cause 可区分
    「agent 明确返回 -1」与「根本没拿到退出码」。
    """
    if exit_code is None:
        return _AUTOPILOT_EXIT_CODE_UNKNOWN, "exit_code unavailable: executor reported None"
    try:
        return int(exit_code), ""
    except (TypeError, ValueError):
        return (_AUTOPILOT_EXIT_CODE_UNKNOWN,
                f"exit_code unavailable: non-numeric {str(exit_code)[:40]!r}")


def _autopilot_failure_cause(exit_code, final_text: str, note: str = "") -> str:
    """失败 exec 的结构化 cause（恒非空）：`exit_code=<n>; output=<agent 输出尾行>`。

    Issue #3897（生产 Loki：`Autopilot: task 83 exec <id> failed after 0 retries`）：
    此前 `_finalize_autopilot_task` 失败时只写 status、`error` 留空，调度收口日志回落到
    字面量 `failed after N retries` —— 既没有失败原因，也不解释为什么 max_retry=0
    一次都不重试。本函数保证「失败必有 cause」：输出为空时也给出可辨识的空输出标记，
    让日志能直接区分「agent 报错」与「agent 什么都没产出」。

    ``note`` 由调用方传入已归一化的注记（如 None → -1）；直接传入原始值也可——
    内部同样走 `_coerce_exit_code`，绝不因 None/非数字退出码抛异常。
    """
    _lines = [ln.strip() for ln in str(final_text or "").splitlines() if ln.strip()]
    tail = _lines[-1] if _lines else ""
    if not tail:
        tail = "<no output: agent produced no stdout/stderr>"
    if len(tail) > _AUTOPILOT_CAUSE_TAIL_MAX:
        tail = tail[:_AUTOPILOT_CAUSE_TAIL_MAX] + "…"
    _code, _note = _coerce_exit_code(exit_code)
    _note = note or _note
    _head = f"exit_code={_code}"
    if _note:
        _head += f" ({_note})"
    return f"{_head}; output={tail}"


def _retry_skip_reason(max_retry: int, attempt: int, error_code: str) -> str:
    """解释「为什么 0 重试」（Issue #3897）：环境性失败 / 任务配置 / 已达上限。

    收口日志用该字段替代原来的裸 `failed after {max_retry} retries` —— 后者在
    max_retry=0 时是一句同义反复，读日志的人无法判断「配置就是 0」还是「代码没重试」。
    """
    if error_code in _ENV_FAILURE_CODES:
        return (f"environmental failure error_code={error_code}: retry is pointless "
                f"(handed to backoff/circuit)")
    _max = int(max_retry or 0)
    if _max <= 0:
        return "max_retry=0 (task config): no retry scheduled"
    if int(attempt) >= _max:
        return f"reached max_retry={_max} after {int(attempt) + 1} attempt(s)"
    return f"retries available ({int(attempt)}/{_max} used)"


def _finalize_autopilot_task(task_id: str, exec_id: int, exit_code, final_text: str):
    """执行完成后更新 agent_tasks + autopilot_executions + 解析 findings。

    Issue #3897 QA R1：入参 exit_code 允许为 None（done 事件 exit_code 可为 None）。
    本函数是先落终态再发通知的收尾路径，中途异常会让 exec 永远停留 running，
    故先归一化（None/非法 → -1 + 注记），再走原有逻辑。
    """
    exit_code, _code_note = _coerce_exit_code(exit_code)
    # 更新 agent_tasks 状态（用 task_id 精确更新）
    # L1（2026-10-17）：改为统一终态入口 update_task_status，其内部完成
    #   release_busy_slot（防 busy_slots 泄漏 → 本机引擎误判满载）＋ events 状态同步。
    # 直接 UPDATE agent_tasks 会绕过统一递减（见 local-engine-busy-slots-zombie-fix-design.md §九）。
    try:
        from src.domains.runtime.engine.service import update_task_status
        update_task_status(
            task_id,
            "completed" if exit_code == 0 else "failed",
            exit_code=exit_code,
            result_text=final_text[:5000],
            completed_at=datetime.now(timezone.utc).isoformat(),
            # Issue #1938：补偿归因——该路径由 scheduler 收尾，非任务自报
            cascade_trigger="sweeper",
        )
    except Exception as e:
        log.warning(f"Autopilot exec {exec_id}: update agent_tasks failed: {e}")

    # 解析 findings
    findings_result = parse_findings(final_text)

    # result 只存 summary（不存原始工作日志），解析失败时降级存最后 500 字
    if findings_result["summary"]:
        _result_summary = findings_result["summary"]
    else:
        _result_summary = final_text[-500:] if final_text else ""

    # 更新 autopilot_executions
    status = "success" if exit_code == 0 else "failed"
    # Issue #3897：失败必须落 cause（exit_code + agent 输出尾行）。此前失败行 error 恒为空，
    # 调度收口只能打 `failed after N retries`，生产 task 83 每分钟一条、无法自诊断。
    _ev_error = ("" if status == "success"
                 else _autopilot_failure_cause(exit_code, final_text, _code_note))
    if status == "success":
        # Issue #537 P1-1：部署类任务收口前做落地证据校验（版本指纹/健康检查）。
        # 校验失败 → 收口 failed 带 evidence 详情（纵深防御，防 false-success 也防 false-failed）。
        # QA R1 三表终态一致性取舍：仅 autopilot_executions 判 failed；agent_tasks/events 保留
        # completed——worker 确实完成执行，部署落地矛盾由 exec.error 承载；不回翻任务/事件侧
        # 终态（update_task_status 终态幂等，也不应把已完成任务后改为 failed）。
        try:
            from src.domains.runtime.engine.service import get_task
            from src.domains.runtime.engine.deploy_evidence import check_deploy_evidence
            _evd = check_deploy_evidence(get_task(task_id) or {})
        except Exception:
            _evd = {"checked": False}
        if _evd.get("checked") and not _evd.get("passed"):
            status = "failed"
            # Issue #3897：证据失败也是失败，cause 同时带证据原因与 agent 输出尾行。
            _ev_error = (f"deploy_evidence: {_evd.get('reason', '部署证据校验未通过')}; "
                         f"{_autopilot_failure_cause(exit_code, final_text, _code_note)}")
            log.info(f"Autopilot exec {exec_id}: deploy evidence failed -> {status} ({_evd.get('reason')})")
    _update_execution_result(exec_id, status,
                             result=_result_summary,
                             error=_ev_error,
                             findings_json=json.dumps(findings_result, ensure_ascii=False) if findings_result["findings"] else "")

    log.info(f"Autopilot exec {exec_id}: completed status={status} findings={len(findings_result['findings'])}")

    # 飞书订阅通知（autopilot-feishu-subscription-design.md §4.4）：终态挂载点①（worker 回调收尾）
    # 与 _poll_dispatched_completion 挂载点②以 notified 列互斥，先到者发
    _notify_subscribers(_exec_task_id(exec_id), exec_id, status,
                        _result_summary, findings_result)

# result 判级 → 卡片模板色（§5.3）；执行失败/取消不查 result 直接红
_RESULT_TEMPLATE = {"ok": "green", "warning": "yellow", "error": "red", "": "grey"}

_RESULT_TITLE = {"ok": "✅ 任务执行完成", "warning": "⚠️ 任务执行完成（有需关注事项）",
                 "error": "❌ 任务执行需处理", "": "✅ 任务执行完成"}

_SEVERITY_EMOJI = {"high": "🔴", "medium": "🟡", "low": "🟢"}

def _autopilot_result_level(status: str, findings_result: dict) -> str:
    """终态 → 判级：执行失败/取消直接 error；成功取 findings 的 result 字段（旧数据缺省空）。"""
    if status in ("failed", "cancelled"):
        return "error"
    _r = (findings_result or {}).get("result", "")
    return _r if _r in ("ok", "warning", "error") else ""

def build_exec_card(task_name: str, repo_key: str, exec_id: int, status: str,
                    result_summary: str, findings_result: dict, web_url: str) -> dict:
    """构建第一段推送卡（§5.1）。

    纯函数：发卡与（未来的）更新共用同一渲染，输入即 findings_json 同源数据。
    返回 send_card_to_user 参数组（1.0 参数 + 2.0 完整卡，发送侧择优）。
    """
    _lvl = _autopilot_result_level(status, findings_result)
    _findings = (findings_result or {}).get("findings", [])
    _summary = (result_summary or "").strip() or (findings_result or {}).get("summary", "")
    # findings 以列表呈现：每条 severity emoji + 类别 + 标题
    text_parts = []
    if _summary:
        text_parts.append(_summary)
    if _findings:
        text_parts.append("")
        text_parts.append("**产出问题**")
        for f in _findings[:10]:
            _sev = (f.get("severity") or "medium").lower()
            text_parts.append(f"{_SEVERITY_EMOJI.get(_sev, '⚪')} **{f.get('title', '')}** "
                              f"<font color='grey'>{f.get('category', '-')}</font>")
        if len(_findings) > 10:
            text_parts.append(f"<font color='grey'>其余 {len(_findings) - 10} 个见详情</font>")
    notify_text = "\n".join(text_parts) or ("任务执行完成。" if status == "success" else "任务执行失败。")
    fields = [{"is_short": True, "text": {"tag": "lark_md", "content": f"**仓库**\n{repo_key or '-'}"}},
              {"is_short": True, "text": {"tag": "lark_md", "content": f"**产出问题**\n{len(_findings)} 个"}}]
    actions = [{"tag": "button", "text": {"tag": "plain_text", "content": "📋 查看问题详情"},
                "value": {"cmd": "/finding-list", "exec_id": exec_id}}]
    if web_url:
        actions.append({"tag": "button", "text": {"tag": "plain_text", "content": "查看网页详情 ↗"},
                        "url": web_url})
    # 卡片 2.0 完整 JSON（2.0 支持 font 灰字；按钮走 behaviors.callback.value，
    # cmd 同 1.0 解析链）
    body_elements = (
        [{"tag": "div", "text": {"tag": "lark_md", "content": _summary or notify_text[:200]}}]
        + _lark_findings_elements(_findings)
        + [{"tag": "hr"}]
        + [{"tag": "div", "fields": [
            {"is_short": True, "text": {"tag": "lark_md", "content": f"**仓库**\n{repo_key or '-'}"}},
            {"is_short": True, "text": {"tag": "lark_md", "content": f"**产出问题**\n{len(_findings)} 个"}}]}]
        # 有 findings 时才放「查看问题详情」按钮（空 findings 点进去只看到"无产出"，没意义）
        + ([{"tag": "button", "text": {"tag": "plain_text", "content": "查看问题详情"},
             "type": "primary", "behaviors": [{"type": "callback", "value": {
                 "cmd": "/finding-list", "exec_id": exec_id}}]}] if _findings else [])
        + ([{"tag": "button", "text": {"tag": "plain_text", "content": "网页详情 ↗"},
             "behaviors": [{"type": "open_url", "default_url": web_url}]}] if web_url else [])
        # 有 findings 时才放引导脚注
        + ([{"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md",
                                    "content": "<font color='grey'>点击「查看问题详情」可逐条派发为 Issue</font>"}}]
           if _findings else [])
    )
    return {
        "title": f"{_RESULT_TITLE.get(_lvl, _RESULT_TITLE[''])} · {task_name}",
        "template": _RESULT_TEMPLATE.get(_lvl, "grey"),
        "text": notify_text,
        "actions": actions,
        "fields": fields,
        "note": "点击「查看问题详情」可逐条派发为 Issue",
        "card_v2": {
            "schema": "2.0",
            "header": {"title": {"tag": "plain_text",
                                 "content": f"{_RESULT_TITLE.get(_lvl, _RESULT_TITLE[''])} · {task_name}"},
                       "template": _RESULT_TEMPLATE.get(_lvl, "grey")},
            "body": {"elements": body_elements},
        },
    }

def _lark_findings_elements(findings: list) -> list:
    """findings → 2.0 卡片元素列表（div 列表——emoji 分级 + 标题 + 灰字类别）。空列表返回空。"""
    if not findings:
        return []
    lines = ["**产出问题**"]
    for f in findings[:10]:
        _sev = (f.get("severity") or "medium").lower()
        _mark = _SEVERITY_EMOJI.get(_sev, "⚪")
        _cat = f.get("category", "-")
        lines.append(f"{_mark} **{f.get('title', '')}** <font color='grey'>{_cat}</font>")
    if len(findings) > 10:
        lines.append(f"<font color='grey'>其余 {len(findings) - 10} 个见详情</font>")
    return [{"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)[:1800]}}]

async def _run_autopilot_notify(ctx, api, user_id: int, open_id: str,
                                card: dict, task_id: int, exec_id: int):
    """单订阅者发送（仅静态卡片，不触发 ChatAgent/LLM）。"""
    try:
        if open_id and api and ctx:
            # 优先 2.0 卡（card_v2 字段）；无则回退 1.0 参数组
            if card.get("card_v2"):
                await api.send_card_to_user(ctx, open_id, "", card_v2=card["card_v2"])
            else:
                await api.send_card_to_user(
                    ctx, open_id, card["text"], title=card["title"],
                    template=card["template"], actions=card["actions"],
                    fields=card["fields"], note=card.get("note"))
        else:
            log.warning(f"[autopilot-notify] skip task={task_id} exec={exec_id} user={user_id} "
                        f"reason={'no_openid' if not open_id else ('no_ctx' if not ctx else 'no_api')}")
    except Exception as e:
        log.warning(f"[autopilot-notify] task={task_id} exec={exec_id} user={user_id} send failed: {e}")

def _exec_task_id(exec_id: int) -> int:
    """exec_id → task_id 反查（通知挂载点用）；查不到返回 0（_notify_subscribers 内 JOIN 不到行 → noop）。"""
    try:
        with _rt_cursor_for("runtime") as c:
            row = c.execute("SELECT task_id FROM autopilot_executions WHERE id=?",
                            (exec_id,)).fetchone()
        return row[0] if row else 0
    except Exception as e:
        log.warning(f"Autopilot: exec task id lookup failed {exec_id}: {e}")
        return 0

def _notify_subscribers(task_id: int, exec_id: int, status: str,
                        result_summary: str, findings_result: dict):
    """终态通知订阅者（§4.4）。全 try 包裹：任何故障不炸调度循环——通知失败不影响执行结果已落库。

    幂等护栏：autopilot_executions.notified 列，UPDATE ... WHERE notified=0 抢占成功才发
    （两个终态挂载点先到者发，后到者 noop）。
    表结构保障：notified/订阅表缺失（迁移失败的极端场景）时 SELECT/UPDATE 抛错 → 记日志跳过，
    不影响主流程。
    """
    try:
        # 抢占通知权（幂等）：失败=已通知或表缺列
        with _rt_cursor_for("runtime", write=True) as c:
            cur = c.execute("UPDATE autopilot_executions SET notified=1 WHERE id=? AND notified=0",
                            (exec_id,)).rowcount
        if not cur:
            return
        # 查订阅者 + 任务信息（JOIN 取 name/repo_key；订阅表缺失时抛错被外层捕获）
        # mgmt 归属原语：订阅表与任务表同属 mgmt，JOIN 不跨域；SQL 只在归属域留一份，
        # 任意拓扑可用（自有 DSN → mgmt 连接；单库 → 进程主库）。
        from src.domains.mgmt import public as _mgmt_public
        rows = _mgmt_public.autopilot_subscribers_any(task_id)
        if not rows:
            return
        _task_name = rows[0][1] or f"task-{task_id}"
        _repo_key = rows[0][2] or ""
        # Web 详情页 URL（前端 autopilot 页路由）
        _web_url = ""
        try:
            from src.kernel.prompt_builder import _resolve_server_url
            _web_url = f"{_resolve_server_url(0)}/autopilot"
        except Exception:
            pass
        card = build_exec_card(_task_name, _repo_key, exec_id, status,
                               result_summary, findings_result, _web_url)
        # 触达链：本人 bot + open_id（复用 issues_center 既有函数，不回落他人 bot）
        from src.api.issues_center import _get_feishu_open_id_by_user_id, _resolve_user_chat_bot
        from src.domains.runtime.im.engine_wiring import feishu_api
        _loop = None
        try:
            _loop = asyncio.get_running_loop()
        except RuntimeError:
            _loop = None
        for user_id, _, _ in rows:
            try:
                open_id = _get_feishu_open_id_by_user_id(user_id) or ""
                ctx = _resolve_user_chat_bot(None, user_id)
                # 旧 IM 下线 A2 M2：api 不再来自 BotManager，按本人 bot 的 app_id 取共享客户端
                api = feishu_api(ctx.app_id) if ctx is not None else None
                _coro = _run_autopilot_notify(ctx, api, user_id, open_id,
                                              card, task_id, exec_id)
                if _loop is not None:
                    _loop.create_task(_coro)
                else:
                    # 无运行中 loop 时 create_task 的 task 永不执行（通知静默丢失）；
                    # 这条路径常在地线程/同步上下文里被调用，直接跑完再说。
                    asyncio.run(_coro)
            except Exception as e:
                log.warning(f"[autopilot-notify] task={task_id} exec={exec_id} user={user_id} "
                            f"resolve failed: {e}")
    except Exception as e:
        log.warning(f"[autopilot-notify] task={task_id} exec={exec_id} notify failed: {e}")

def _update_execution_result(exec_id: int, status: str, result: str = "",
                             error: str = "", findings_json: str = "", error_code: str = ""):
    """更新 autopilot_executions 执行结果。

    Issue #3800：`error_code` 记录失败分类（`ENGINE_OFFLINE` / `BINDING_STALE` / 空=普通失败），
    调度收口据此改走退避/熔断通道。列缺失（迁移未跑的极端场景）时降级为不写该列，
    保证结果回写本身不因新列而失败。
    （PR #2075：连接走 cursor_for("runtime", write=True)——mgmt 进程手动触发路径
    下进程库里没有 autopilot_executions；本地路由由 write=True 自动提交。）
    """
    def _write(with_code: bool) -> None:
        fields = ["status=?"]
        vals = [status]
        if result:
            fields.append("result=?")
            vals.append(result)
        if error:
            fields.append("error=?")
            vals.append(error)
        if findings_json:
            fields.append("findings_json=?")
            vals.append(findings_json)
        if with_code and error_code:
            fields.append("error_code=?")
            vals.append(error_code)
        if status in ("success", "failed", "cancelled"):
            fields.append("completed_at=?")
            vals.append(datetime.now(timezone.utc).isoformat())
        vals.append(exec_id)
        with _rt_cursor_for("runtime", write=True) as c:
            # 终态幂等：已 success/failed/cancelled 的执行不再覆盖——
            # 用户杀死(cancelled)后，轮询/迟到的完成回写不得把状态洗掉
            _cur = c.execute("SELECT status FROM autopilot_executions WHERE id=?", (exec_id,)).fetchone()
            if _cur and _cur[0] in ("success", "failed", "cancelled"):
                return
            c.execute(
                f"UPDATE autopilot_executions SET {', '.join(fields)} WHERE id=?",
                vals
            )
    try:
        _write(with_code=bool(error_code))
    except Exception as e:
        if error_code:
            try:
                _write(with_code=False)
                log.warning(f"Autopilot: exec {exec_id} error_code column unavailable (1054?), "
                            f"result written without it: {e}")
                return
            except Exception as e2:
                log.warning(f"Autopilot: update execution {exec_id} failed: {e2}")
                return
        log.warning(f"Autopilot: update execution {exec_id} failed: {e}")


def _mark_not_dispatchable(task_id: int, state: str, reason: str,
                           db_state: str = "") -> bool:
    """把任务标记为「不可派发」（库内状态为跨进程权威），返回**状态是否真的变更**。

    Issue #3733：拦截语义不变，但「拦截」不能再只靠每 tick 一条 WARNING 表达——
    线上 1 小时 240 条 ≈ 每 15s 一条，而扫描间隔常量是 60s，说明有多个持调度器副本，
    仅进程内去重会按副本数残留噪音。因此：

    - `db_state` = 本 tick 刚读到的库内状态。已是目标状态 → **不写库**、**不打 WARNING**
      （只在本进程首次观察到时记一条 INFO，便于排查「谁标的」）；
    - 否则调 `set_autopilot_dispatch_state_any`，其返回值本身就是「变更行数」：
      `>0` = 真的从别的状态转进来 → 返回 True，调用方留痕一次；`0` = 并发副本抢先写过；
    - 进程内 `_NOT_DISPATCHABLE_SEEN` 只在「库内已一致」时省掉 DB 往返，
      **不阻断**「用户补齐指令后又清空」的重新标记（那条路径 db_state 会变回空串）。

    指令补齐后（库内不再是空指令）本函数不再被调用，状态由 mgmt 路由清空，cron 派发恢复。
    """
    tid = int(task_id)
    if db_state == state:
        if _NOT_DISPATCHABLE_SEEN.get(tid) != state:
            _NOT_DISPATCHABLE_SEEN[tid] = state
            log.info(f"Autopilot: task {tid} is not dispatchable ({state}): {reason}")
        return False
    try:
        from src.domains.mgmt import public as _mgmt_public
        changed = int(_mgmt_public.set_autopilot_dispatch_state_any(
            tid, state, reason) or 0) > 0
    except Exception as _e:  # noqa: BLE001 状态写失败不得阻断调度
        # 写失败仍要「每 tick 重试」（下面不短路写路径），但**只留痕一次**——
        # 否则库不可写时又会退回每 tick 一条 WARNING 的老毛病。
        if _NOT_DISPATCHABLE_SEEN.get(tid) != state:
            _NOT_DISPATCHABLE_SEEN[tid] = state
            log.warning(f"Autopilot: task {tid} dispatch state write failed: {_e}")
        return False
    _NOT_DISPATCHABLE_SEEN[tid] = state
    return changed


def _enqueue_failure_code(exc: BaseException) -> str:
    """入队异常 → 失败分类（Issue #3963）。

    - 结构化异常（`RepoDispatchBusyError.error_code`）优先：显式分类永远可信；
    - 旧写入方/跨进程序列化丢了属性时，按 service 侧稳定文案指纹回推 busy；
    - 其它异常返回空串（普通失败，保持原语义）。
    """
    _code = getattr(exc, "error_code", "") or ""
    if _code:
        return str(_code)
    if _BUSY_LOG_FINGERPRINT in str(exc or ""):
        return ERROR_REPO_DISPATCH_BUSY
    return ""


def _classify_env_error(error_code: str, error: str) -> str:
    """Issue #3827：`error_code` 为空时按稳定指纹回推环境性失败分类。

    仅用于「列缺失/旧写入方没写 error_code」的存量库兜底：显式分类永远优先，
    普通失败（文案不含环境性指纹）保持原样。指纹是本模块 `_binding_failure_code`
    自己产出的字面子串（Loki 看板同源），不是随手解析的第三方文案。
    """
    if error_code:
        return error_code
    _err = error or ""
    if _OFFLINE_LOG_FINGERPRINT in _err:
        return ERROR_ENGINE_OFFLINE
    if _STALE_LOG_FINGERPRINT in _err:
        return ERROR_BINDING_STALE
    if _TMP_HEADROOM_LOG_FINGERPRINT in _err:
        return ERROR_TMP_HEADROOM_EXHAUSTED
    # Issue #3963：存量库缺 `error_code` 列时，busy 同样要靠文案指纹回推——否则瞬态
    # 通道会在老库上整条断掉，又退回「0 重试即 failed」。
    if _BUSY_LOG_FINGERPRINT in _err:
        return ERROR_REPO_DISPATCH_BUSY
    return ""


def _read_exec_state(exec_id: int) -> tuple[str, str, str]:
    """读执行记录终态三元组 (status, error, error_code)；老库缺 error_code 列时回落。

    缺列回落路径不再把分类丢弃（Issue #3827）：`error_code` 缺失时按稳定指纹从
    `error` 回推 ENGINE_OFFLINE / BINDING_STALE，保证退避/熔断链路不被缺列整条断掉。
    """
    try:
        with _rt_cursor_for("runtime") as c:
            try:
                row = c.execute(
                    "SELECT status, error, error_code FROM autopilot_executions WHERE id=?",
                    (exec_id,)).fetchone()
            except Exception:
                row = c.execute(
                    "SELECT status, error FROM autopilot_executions WHERE id=?",
                    (exec_id,)).fetchone()
                _err = (row[1] if row else "") or ""
                return ((row[0] if row else "unknown"), _err,
                        _classify_env_error("", _err))
        _err = (row[1] if row else "") or ""
        _code = (row[2] if len(row) > 2 else "") or ""
        return ((row[0] if row else "unknown"), _err, _classify_env_error(_code, _err))
    except Exception as e:
        log.warning(f"Autopilot: read execution {exec_id} state failed: {e}")
        return ("unknown", "", "")


def _get_enabled_tasks() -> list[dict]:
    """获取所有启用的 autopilot 任务（空指令任务被跳过并标记为「不可派发」）。"""
    # autopilot_tasks 归 mgmt：走归属域任意拓扑原语（列序与原查询逐字一致，
    # Issue #3733 的状态三列追加在末尾；Issue #3800 的五列在其前面：r[13..17]，
    # 故状态三列按 r[18..20] 定位）
    from src.domains.mgmt import public as _mgmt_public
    rows = _mgmt_public.list_enabled_autopilot_tasks_any()
    tasks = []
    for r in rows:
        # 指令为空的任务不能派发：创建端已经拒收空指令（mgmt 路由 instruction_not_empty），
        # 但存量行（历史数据/直接改库）仍然 enabled，调度器不拦的话会按 cron 反复生成
        # 空壳 execution 与空壳 agent_task（实测每 30 分钟一次，且执行必然空转失败）。
        # Issue #3733：跳过时把「不可派发」写成库内状态，只在状态变更那一刻留痕一次。
        if not (r[4] or "").strip():
            if _mark_not_dispatchable(
                    r[0], _MGMT_STATE_BLOCKED_EMPTY_INSTRUCTION,
                    _MGMT_EMPTY_INSTRUCTION_REASON,
                    r[18] if len(r) > 18 else ""):
                log.warning(
                    f"Autopilot: task {r[0]}({r[1]}) enabled but has empty instruction, "
                    f"marked as not dispatchable（补齐指令即恢复 cron 派发）")
            continue
        tasks.append({
            "id": r[0], "name": r[1], "repo_key": r[2],
            "agent_type": r[3], "instruction": r[4], "skill_name": r[5],
            "cron": r[6], "max_retry": r[7], "created_by": r[8] if len(r) > 8 else 0,
            "engine_runtime_ids": r[9] if len(r) > 9 else "",
            "custom_fields": r[10] if len(r) > 10 else "",
            "work_branch": r[11] if len(r) > 11 else "",
            # Issue #1011 姊妹字段：uid 绑定（非空优先，ids legacy 只读回落）
            "engine_runtime_uids": r[12] if len(r) > 12 else "",
            # Issue #3800：退避/熔断状态（列序见 mgmt `autopilot_tasks_enabled_full`）
            "consecutive_failures": int(r[13] or 0) if len(r) > 13 else 0,
            "last_error_code": (r[14] or "") if len(r) > 14 else "",
            "offline_since": (r[15] or "") if len(r) > 15 else "",
            "backoff_until": (r[16] or "") if len(r) > 16 else "",
            "circuit_paused": 1 if (len(r) > 17 and r[17]) else 0,
            # Issue #3733：不可派发状态（库内权威，用于判重与出参原因）
            "dispatch_state": r[18] if len(r) > 18 else "",
        })
    return tasks

def _is_cron_due(cron_expr: str, last_run: str) -> bool:
    """判断 cron 表达式是否在当前时间窗口（最近 60s）内到期。"""
    try:
        from croniter import croniter
        now = _scheduler_now()
        if last_run:
            try:
                last_dt = datetime.fromisoformat(last_run.replace(" ", "T"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.astimezone()
            except Exception:
                last_dt = now
            cron = croniter(cron_expr, last_dt)
            next_fire = cron.get_next(datetime)
            if next_fire.tzinfo is None:
                next_fire = next_fire.astimezone()
            return next_fire <= now
        else:
            cron = croniter(cron_expr, now)
            prev_fire = cron.get_prev(datetime)
            if prev_fire.tzinfo is None:
                prev_fire = prev_fire.astimezone()
            delta = (now - prev_fire).total_seconds()
            return delta < _SCHEDULER_INTERVAL
    except Exception as e:
        log.warning(f"Autopilot: cron parse failed '{cron_expr}': {e}")
        return False

def _compute_next_run(cron_expr: str) -> str:
    """计算 cron 表达式的下次触发时间（本地时区，ISO 格式）。"""
    try:
        from croniter import croniter
        now_local = _scheduler_now()
        cron = croniter(cron_expr, now_local)
        nxt = cron.get_next(datetime)
        if nxt.tzinfo is None:
            nxt = nxt.astimezone()
        return nxt.isoformat()
    except Exception:
        return ""


def _cron_period_seconds(cron_expr: str) -> int:
    """cron 周期秒数（相邻两次触发差）；解析失败按调度扫描周期兜底。"""
    try:
        from croniter import croniter
        cron = croniter(cron_expr or "", _scheduler_now())
        first = cron.get_next(datetime)
        second = cron.get_next(datetime)
        period = int(round((second - first).total_seconds()))
        if period > 0:
            return max(period, _BACKOFF_MIN_BASE_SECONDS)
    except Exception as e:
        log.warning(f"Autopilot: cron period parse failed '{cron_expr}': {e}")
    return _SCHEDULER_INTERVAL


def _compute_backoff_next_run(cron_expr: str, consecutive_failures, now=None) -> str:
    """环境性失败的指数退避：`now + min(base·2^(n-1), 1800s)`。

    base = max(cron 周期, 60s)：60s cron 下退避序列为 60/120/240/480/960 → 封顶 1800s，
    1 小时内环境性失败最多产生 4 条 exec（Issue #3800 验收），而不是 60 条。
    """
    _now = now if now is not None else _scheduler_now()
    n = max(int(consecutive_failures or 1), 1)
    base = _cron_period_seconds(cron_expr)
    delay = min(base * (2 ** (n - 1)), _BACKOFF_CAP_SECONDS)
    return (_now + timedelta(seconds=delay)).isoformat()


def _json_list(raw) -> list:
    """宽松解析 JSON 数组列（已是 list 则原样返回；非法/空 → 空列表）。"""
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        return list(raw)
    try:
        data = json.loads(raw)
    except Exception:
        return []
    return list(data) if isinstance(data, list) else []


def _probe_task_binding(task: dict, repo_key: str | None = None) -> dict:
    """任务级引擎绑定探测（Issue #3800 唯一 seam，派发侧与自愈侧共用）。

    返回：
      - `mode`：`"uid"`（`engine_runtime_uids` 非空，生态优先）/ `"ids"`（legacy）/ `""`（无任务级绑定）
      - `uids` / `ids`：原绑定值
      - `members`：`agent_runtimes` 中命中的行（**不看健康**——查无此行才是「悬空绑定」）
      - `healthy`：`members` 中健康可达者（复用 engine_select._health_ok 单一真尺子）
      - `engine_ids`：命中的 runtime_id 列表（日志/告警里的 `engine_ids`）

    分叉判据沿用 #1011：uids 非空优先，ids 仅在 uids 为空时回落。
    """
    out = {"mode": "", "uids": [], "ids": [], "members": [], "healthy": [],
           "engine_ids": [], "tmp_blocked": [], "error": ""}
    if not task:
        return out
    raw_uids = _json_list(task.get("engine_runtime_uids"))
    raw_ids = _json_list(task.get("engine_runtime_ids"))
    uids = [str(u).strip() for u in raw_uids if str(u or "").strip()]
    ids = [int(str(x).strip()) for x in raw_ids if str(x).strip().isdigit()]
    if not uids and not ids:
        return out
    repo = repo_key if repo_key is not None else (task.get("repo_key") or "")
    try:
        from src.domains.runtime.engine.engine_select import (
            _engines_by_ids, _engines_by_uids, _health_ok, _norm_repo, load_engine_selection,
            _filter_by_tmp_headroom,
        )
        _repo = _norm_repo(repo)
        if uids:
            out["mode"] = "uid"
            out["uids"] = uids
            out["members"] = _engines_by_uids(uids, _repo, load_engine_selection()) or []
        else:
            out["mode"] = "ids"
            out["ids"] = ids
            out["members"] = _engines_by_ids(ids, _repo, load_engine_selection()) or []
        # Issue #4445：/tmp 已见底的节点不算可派发（独立错误码 TMP_HEADROOM_EXHAUSTED，
        # 不折进 ENGINE_OFFLINE —— 那会让「/tmp 满了」被读成「节点挂了」）
        _tmp_blocked: list = []
        out["healthy"] = _filter_by_tmp_headroom(
            [m for m in out["members"] if _health_ok(m)], blocked=_tmp_blocked)
        out["tmp_blocked"] = _tmp_blocked
        out["engine_ids"] = [m.get("runtime_id") for m in out["members"]]
    except Exception as e:  # 探测失败不判死：交回原有「无可用引擎」路径
        out["error"] = str(e)
        log.warning(f"Autopilot: probe task binding failed: {e}")
    return out


def _binding_failure_code(probe: dict) -> tuple[str, str]:
    """绑定探测结果 → 环境性失败分类 `(error_code, error_msg)`；可派发时返回 `("", "")`。

    - 绑定存在且至少一个健康引擎 → 可派发；
    - 绑定存在但全不健康 → `ENGINE_OFFLINE`（环境性，重试无意义）；
    - 绑定 uid/id 在 `agent_runtimes` 中查无此行 → `BINDING_STALE`（需重绑，不是等引擎上线）；
    - 探测本身失败（DB 异常，`probe["error"]` 非空）→ 返回 `("", "")` 不分类：
      一次瞬时抖动不该被记成「绑定悬空」并触发重绑告警，交回原有「无可用引擎」路径。
    """
    if not probe or probe.get("error") or not probe.get("mode") or probe.get("healthy"):
        return ("", "")
    _blocked = [b for b in probe.get("tmp_blocked") or [] if b]
    _members = [m for m in probe.get("members") or [] if m]
    # QA 第三轮 Optional：「部分引擎真离线 + 部分 /tmp 见底」是混合失败，不能整体记成
    # 容量不足——真离线节点会被误诊为「/tmp 满了」，且报文丢掉 ENGINE_OFFLINE 指纹
    # （存量库缺 error_code 列时按指纹回推分类也随之失真）。只有**全部成员**都被
    # /tmp 拦下才算纯容量不足，混合场景沿用 ENGINE_OFFLINE 并在报文里并列两类原因。
    _blocked_ids = {b[0] for b in _blocked if b}
    _member_ids = {m.get("runtime_id") for m in _members if m}
    _all_tmp_blocked = bool(_member_ids) and _member_ids <= _blocked_ids
    if _members and _blocked and _all_tmp_blocked:
        # 引擎都健康、只是目标节点 /tmp 见底 → 容量不足，不是「引擎离线」
        _worst = max((float(b[1]) for b in _blocked if len(b) > 1), default=0.0)
        _threshold = max((float(b[2]) for b in _blocked if len(b) > 2), default=0.9)
        _label = probe.get("uids") if probe.get("mode") == "uid" else probe.get("ids")
        return (ERROR_TMP_HEADROOM_EXHAUSTED,
                f"task engines {_label} /tmp usage {_worst:.1%} >= {_threshold:.0%} "
                f"(available <{max(1 - _threshold, 0.0):.0%}), dispatch refused; "
                f"{_TMP_HEADROOM_LOG_FINGERPRINT}")
    if probe.get("members"):
        _is_uid = probe.get("mode") == "uid"
        # 报文里报「用户绑的是什么」（uids/ids 原值），不是命中的 runtime_id——
        # 排查者对着任务配置能立刻对上号。
        label = probe.get("uids") if _is_uid else probe.get("ids")
        kind = "uid" if _is_uid else ""
        # 混合失败时并列两类原因：分类锚定 ENGINE_OFFLINE（保住指纹与存量库回推口径），
        # 值守仍需看到「几个真离线 / 几个 /tmp 见底」。
        _mixed = ""
        if _blocked:
            _tmp_n = len(_blocked_ids & _member_ids)
            _off_n = max(len(_member_ids) - _tmp_n, 0)
            _worst = max((float(b[1]) for b in _blocked if len(b) > 1), default=0.0)
            _threshold = max((float(b[2]) for b in _blocked if len(b) > 2), default=0.9)
            _mixed = (f" ({_off_n}/{len(_member_ids)} bound engines offline, "
                      f"{_tmp_n}/{len(_member_ids)} blocked by /tmp usage "
                      f"{_worst:.1%} >= {_threshold:.0%})")
        return (ERROR_ENGINE_OFFLINE,
                f"task engines{'(' + kind + ')' if kind else ''} {label} "
                f"{_OFFLINE_LOG_FINGERPRINT}{_mixed}")
    if probe.get("mode") == "uid":
        return (ERROR_BINDING_STALE,
                f"bound engine uids {probe.get('uids')} not found in agent_runtimes; "
                f"please rebind task engines")
    return (ERROR_BINDING_STALE,
            f"bound engine ids {probe.get('ids')} not found in agent_runtimes; "
            f"please rebind task engines")


def _task_binding_label(task: dict) -> str:
    """任务绑定标签（日志用，零 DB 开销）：uid 优先，回落 legacy ids。"""
    uids = _json_list(task.get("engine_runtime_uids")) if task else []
    if uids:
        return json.dumps([str(u) for u in uids if str(u or "").strip()])
    ids = _json_list(task.get("engine_runtime_ids")) if task else []
    return json.dumps(ids) if ids else "[]"


def _backoff_active(task: dict, now=None) -> bool:
    """退避窗口是否仍然有效（`backoff_until` 未到 → 本 tick 不派发）。"""
    until = _parse_iso_aware(task.get("backoff_until") or "")
    if until is None:
        return False
    return (now if now is not None else _scheduler_now()) < until

# 终态集合：NOT IN 本集合即「非终态/活跃」。#6146 QA：变量名原为 _EXEC_ACTIVE_*
# 但存的是终态，名实不符易误用，改按实义命名。
_EXEC_TERMINAL_STATUSES = ("success", "failed", "cancelled", "skipped")

# 库级单飞 MySQL 命名锁（连接级 GET_LOCK）等待上限。并发主控同时到点派发时，
# 后者在这一步串行等待前者「查重+插入」完成，而不是各自快照读后重复插入。
_AUTOPILOT_SINGLE_FLIGHT_LOCK_TIMEOUT = 10


def _autopilot_run_active_clause(alias: str = "e") -> str:
    return (f"{alias}.status NOT IN (" +
            ",".join("?" * len(_EXEC_TERMINAL_STATUSES)) + ")")


def _single_flight_lock_name(task_id: int) -> str:
    return f"grape:autopilot:exec:single_flight:{int(task_id)}"


def _single_flight_insert(task_id: int, agent_type: str, params_json: str,
                          now_str: str) -> int:
    """库级单飞插入；返回 execution_id，0 = 已有非终态执行/活跃 agent_task。

    方言：外层 `FROM (SELECT 1 AS _one) AS _rows` 派生表——MySQL 的 WHERE 依附表
    表达式，`INSERT ... SELECT ... WHERE NOT EXISTS` 无 FROM 会报 1064；派生表带别名
    在 MySQL/MariaDB/SQLite 上均成立（SQLite 虽容忍无 FROM 的 WHERE，但不作为门禁口径）。

    并发：MySQL 上 NOT EXISTS 是快照读，仅靠它无法阻止双主控同时插入。先取
    **连接级命名锁** `GET_LOCK(task_id)`，再在同一连接内「查重+插入」，把两个主控
    串行化；SQLite 由调度协程与 db_lock 串行，无需命名锁。锁/连接都是池外专用，
    finally 必释放并真关，避免会话残留持锁。
    """
    _synthetic_issue = f"{_AUTOPILOT_ISSUE_ID_PREFIX}{task_id}"
    _guard_sql = (
        "INSERT INTO autopilot_executions "
        "(task_id, status, retry_count, started_at, created_at, agent_type, params_json) "
        "SELECT ?, 'running', 0, ?, ?, ?, ? "
        "FROM (SELECT 1 AS _one) AS _rows "
        "WHERE NOT EXISTS ("
        "SELECT 1 FROM autopilot_executions e WHERE e.task_id=? AND " +
        _autopilot_run_active_clause("e") + ") "
        "AND NOT EXISTS ("
        "SELECT 1 FROM agent_tasks t WHERE t.issue_id=? AND t.status IN ("
        + ",".join("?" * len(ACTIVE_TASK_STATUSES)) + "))"
    )
    _params = (task_id, now_str, now_str, agent_type, params_json or "",
               task_id, *_EXEC_TERMINAL_STATUSES, _synthetic_issue,
               *ACTIVE_TASK_STATUSES)

    from src.kernel.mysql_compat import get_db_backend
    if get_db_backend() != "mysql":
        with _rt_cursor_for("runtime", write=True) as c:
            c.execute(_guard_sql, _params)
            if int(c.rowcount or 0) <= 0:
                log.info(
                    f"Autopilot: task {task_id} single-flight blocked "
                    f"(active execution or agent_task exists), refuse new execution")
                return 0
            return int(c.lastrowid or 0)

    from src.kernel import db_registry as _db_reg
    _lock = _single_flight_lock_name(task_id)
    # Issue #6146 QA P1：按 route 取池外专用连接。只有 runtime 域自有 DSN 时才允许
    # new_connection；单库 MySQL（仅 DEVOPS_DB_*、无 GRAPE_DSN_RUNTIME）里该调用会
    # 抛 RuntimeError: domain 'runtime' 无自有 DSN，autopilot 每 tick 建不出 execution。
    # 单库/本域回落进程库专用连接（GET_LOCK 仍需与 INSERT 同一物理连接），并显式 commit。
    if _db_reg.uses_own_dsn("runtime"):
        _conn = _db_reg.new_connection("runtime", autocommit=True, pooled=False)
        _autocommit = True
    else:
        from src.kernel.session_manager import db as _pdb
        _conn = _pdb.dedicated_connection()
        _autocommit = False
    try:
        _cur = _conn.cursor()
        _cur.execute("SELECT GET_LOCK(?, ?)",
                     (_lock, _AUTOPILOT_SINGLE_FLIGHT_LOCK_TIMEOUT))
        _got = _cur.fetchone()
        if not _got or int(_got[0] or 0) != 1:
            log.warning(
                f"Autopilot: task {task_id} single-flight lock not acquired "
                f"(another master creating execution), refuse new execution")
            return 0
        try:
            _cur.execute(_guard_sql, _params)
            if int(_cur.rowcount or 0) <= 0:
                log.info(
                    f"Autopilot: task {task_id} single-flight blocked "
                    f"(active execution or agent_task exists), refuse new execution")
                return 0
            _exec_id = int(_cur.lastrowid or 0)
            if not _autocommit:
                _conn.commit()
            return _exec_id
        finally:
            try:
                _cur.execute("SELECT RELEASE_LOCK(?)", (_lock,))
            except Exception as _re:  # noqa: BLE001 - 释放失败不掩盖业务结果
                log.debug(f"Autopilot: release single-flight lock failed: {_re}")
    finally:
        try:
            _conn.close()
        except Exception as _ce:  # noqa: BLE001 - 释放失败不掩盖业务结果
            log.debug(f"Autopilot: close conn failed: {_ce}")


def _create_execution(task_id: int, agent_type: str, params_json: str = "",
                      *, single_flight: bool = False) -> int:
    """创建执行记录，返回 execution_id。params_json 记录本次一次性触发参数。

    Issue #3763：缺表属拓扑/迁移缺陷，必须 fail-fast（AutopilotSchemaError，含表名与
    期望域），并 `from` 保留原始异常；不得以普通运行期异常被 _execute_task 外层吞掉。

    Issue #6146：``single_flight=True`` 时在**入库语句内**按同一 autopilot task_id
    做库级单飞——存在非终态 execution（或同任务仍有活跃 agent_task）则不插入、返回 0。
    进程内 ``_RUNNING_TASKS`` 在多主控/重启窗口失效；MySQL 侧再叠加连接级命名锁
    （见 `_single_flight_insert`）保证跨进程并行安全。
    """
    now_str = datetime.now().astimezone().isoformat()
    _assert_autopilot_executions_table()
    try:
        if single_flight:
            return _single_flight_insert(task_id, agent_type, params_json, now_str)
        # 写路径走 runtime 域游标（#2075）：三库拓扑取 runtime 自有 DSN（autocommit）；
        # 本地路由由 write=True 自动提交，禁止再显式 db.commit()。
        with _rt_cursor_for("runtime", write=True) as c:
            c.execute(
                "INSERT INTO autopilot_executions "
                "(task_id, status, retry_count, started_at, created_at, agent_type, params_json) "
                "VALUES (?, 'running', 0, ?, ?, ?, ?)",
                (task_id, now_str, now_str, agent_type, params_json or "")
            )
            return c.lastrowid
    except Exception as e:
        if _is_missing_table_error(e):
            raise AutopilotSchemaError(
                f"{_AUTOPILOT_EXECUTIONS_TABLE} 表缺失（期望域="
                f"{_AUTOPILOT_EXECUTIONS_DOMAIN}）：创建执行记录失败；原始异常: {e}"
            ) from e
        raise

def _update_execution(exec_id: int, status: str, result: str = "", error: str = "",
                      retry_count: Optional[int] = None):
    """更新执行记录状态（兼容旧调用，内部转 _update_execution_result）。"""
    _update_execution_result(exec_id, status, result=result, error=error)

def _update_task_run_info(task_id: int, next_run: str):
    """更新任务最近运行时间和下次预计运行时间。"""
    now_str = _scheduler_now().isoformat()
    # P3-5d：autopilot_tasks 是 mgmt 基表；runtime 进程写入走 mgmt lib + 幂等意图
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_ri
    _mg_ri = _mgmt_lib_ri(foreign_only=True)
    if _mg_ri is not None:
        try:
            from src.kernel import cross_write as _xw_ri
            _res_ri = _xw_ri.submit(
                "mgmt", "autopilot_run_info_set",
                _xw_ri.unique_key(f"autopilot-run:{task_id}:{now_str}"),
                {"task_id": int(task_id), "last_run_at": now_str, "next_run_at": next_run},
                lambda: _mg_ri.set_autopilot_run_info(int(task_id), now_str, next_run))
            if _res_ri.get("status") == "failed":
                log.warning(f"_update_task_run_info queued for retry: {_res_ri.get('error')}")
            return
        except Exception as _e_ri:
            log.warning(f"_update_task_run_info lib path failed, fallback to local SQL: {_e_ri}")
    # 兜底：归属域任意拓扑原语（三库拓扑 → mgmt 连接；单库 → 进程主库 + db_lock）
    from src.domains.mgmt import public as _mgmt_public
    _mgmt_public.set_autopilot_run_info_any(task_id, now_str, next_run)

def _parse_iso_aware(value):
    """解析 ISO 时间串为 aware datetime（无时区按 UTC 补齐），失败返回 None。"""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace(" ", "T"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _write_failure_state(task_id: int, consecutive_failures, last_error_code: str,
                         offline_since: str, backoff_until: str, circuit_paused,
                         updated_at: str) -> None:
    """写回「运行时间 + 退避/熔断状态」（Issue #3800，跨域写 mgmt 基表）。

    一次 UPDATE 同时落 `last_run_at/next_run_at` 与失败状态，避免两次跨域写出现
    「状态写了、下次运行时间没写」的半写；通道与 `_update_task_run_info` 一致
    （mgmt lib 意图优先，归属域任意拓扑原语兜底）。
    """
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_fs
    _mg_fs = _mgmt_lib_fs(foreign_only=True)
    if _mg_fs is not None and hasattr(_mg_fs, "set_autopilot_failure_state"):
        try:
            from src.kernel import cross_write as _xw_fs
            _res_fs = _xw_fs.submit(
                "mgmt", "autopilot_failure_state_set",
                _xw_fs.unique_key(f"autopilot-fail:{task_id}:{updated_at}"),
                {"task_id": int(task_id), "consecutive_failures": int(consecutive_failures or 0),
                 "last_error_code": last_error_code or "", "offline_since": offline_since or "",
                 "backoff_until": backoff_until or "",
                 "circuit_paused": 1 if circuit_paused else 0, "updated_at": updated_at},
                lambda: _mg_fs.set_autopilot_failure_state(
                    int(task_id), int(consecutive_failures or 0), last_error_code or "",
                    offline_since or "", backoff_until or "",
                    1 if circuit_paused else 0, updated_at))
            if _res_fs.get("status") == "failed":
                log.warning(f"autopilot failure state queued for retry: {_res_fs.get('error')}")
            return
        except Exception as _e_fs:
            log.warning(f"_write_failure_state lib path failed, fallback to local SQL: {_e_fs}")
    from src.domains.mgmt import public as _mgmt_public_fs
    _mgmt_public_fs.set_autopilot_failure_state_any(
        task_id, consecutive_failures, last_error_code, offline_since, backoff_until,
        circuit_paused, updated_at)


def _clear_failure_state(task_id: int, next_run: str) -> None:
    """清空退避/熔断状态并推进正常 `next_run_at`（环境性失败已恢复）。"""
    now_str = _scheduler_now().isoformat()
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_cs
    _mg_cs = _mgmt_lib_cs(foreign_only=True)
    if _mg_cs is not None and hasattr(_mg_cs, "clear_autopilot_failure_state"):
        try:
            from src.kernel import cross_write as _xw_cs
            _res_cs = _xw_cs.submit(
                "mgmt", "autopilot_failure_state_clear",
                _xw_cs.unique_key(f"autopilot-clear:{task_id}:{now_str}"),
                {"task_id": int(task_id), "next_run_at": next_run, "updated_at": now_str},
                lambda: _mg_cs.clear_autopilot_failure_state(int(task_id), next_run, now_str))
            if _res_cs.get("status") == "failed":
                log.warning(f"autopilot failure state clear queued for retry: {_res_cs.get('error')}")
            return
        except Exception as _e_cs:
            log.warning(f"_clear_failure_state lib path failed, fallback to local SQL: {_e_cs}")
    from src.domains.mgmt import public as _mgmt_public_cs
    _mgmt_public_cs.clear_autopilot_failure_state_any(task_id, next_run, now_str)


def _offline_duration_pair(error_code: str, offline_seconds: float) -> tuple[str, str]:
    """离线时长出口口径（Issue #3823）：悬空绑定没有可度量的在线时长。

    `BINDING_STALE` 首派时 `offline_since` 被重置为 now，差值为 0；直接把 `0` 输出
    会被值守读成「刚掉线」，而绑定可能已悬空数小时。该路径显式输出 unknown/未知，
    其余错误码仍输出秒数，既有 `offline_seconds=` 数字口径不变。
    """
    secs = int(offline_seconds)
    if error_code == ERROR_BINDING_STALE and secs <= 0:
        return "unknown", "未知（绑定失效，无在线时长）"
    return str(secs), f"{secs}s"


def _alert_task_failure(task: dict, exec_id: int, error_code: str, error: str,
                        consecutive_failures: int, circuit_paused: bool,
                        offline_seconds: float = 0.0) -> None:
    """一次性结构化告警（Issue #3800 / #3823）：ERROR 结构化行 + 订阅者通知。

    只在「跨越门槛的那一刻」被调用（`BINDING_STALE` 首派 / `ENGINE_OFFLINE` 熔断），
    因此同一 episode 只发一次；卡片侧幂等仍由 `_notify_subscribers` 的
    `notified=0` 抢占保证（同一 exec 不会重复发送）。

    Issue #3823：告警须同时带 `task id` / `引擎 id` / `离线时长`，值守才能判断引擎
    已经掉了多久、是否需要人工介入；`offline_seconds` 与主 ERROR 行同源。
    `BINDING_STALE` 首派没有可度量的在线时长，按 `_offline_duration_pair` 输出
    「未知（绑定失效，无在线时长）」，不伪报 0s。
    """
    task_id = task.get("id") or 0
    # 报文里的 engine_ids 一律是「用户绑定了什么」（uid 优先、回落 legacy ids），
    # 与 `_task_binding_label` 同一口径：收到告警的人对着任务配置就能对上号，
    # 而 runtime_id 是命中行才有的内部编号（悬空绑定时根本没有）。
    engine_ids = _json_list(task.get("engine_runtime_uids")) or _json_list(
        task.get("engine_runtime_ids"))
    if error_code == ERROR_BINDING_STALE:
        guidance = ("绑定引擎在引擎列表中已不存在（常见于引擎重注册换了 uid）："
                    "请在自动化任务配置中重新绑定引擎")
    elif error_code == ERROR_TMP_HEADROOM_EXHAUSTED:
        guidance = ("绑定引擎可用，但节点 /tmp（tmpfs）使用率已过阈值、可用空间不足："
                    "请清理该节点 /tmp 残留（tmp janitor / 手工）或换绑其它引擎")
    else:
        guidance = ("请恢复绑定引擎（启动 worker / 修复引擎健康）后任务会自动解除暂停并续跑")
    _state = "已自动暂停（熔断）" if circuit_paused else "已进入退避"
    _off_log, _off_text = _offline_duration_pair(error_code, offline_seconds)
    log.error(
        f"[autopilot-alert] task={task_id} error_code={error_code} engine_ids={engine_ids} "
        f"consecutive_failures={consecutive_failures} circuit_paused={int(bool(circuit_paused))} "
        f"offline_seconds={_off_log} error={error or '(no detail)'}")
    summary = (f"错误码 {error_code}；连续失败 {consecutive_failures} 次；绑定引擎 {engine_ids}；"
               f"离线时长 {_off_text}；{_state}。原因：{error or '无'}。{guidance}")
    try:
        _notify_subscribers(task_id, exec_id, "failed", summary, {})
    except Exception as e:  # 通知失败不影响状态已落库
        log.warning(f"[autopilot-alert] task={task_id} exec={exec_id} notify failed: {e}")


def _handle_environmental_failure(task: dict, exec_id: int, error_code: str, error: str) -> dict:
    """环境性失败收口（Issue #3800）：计数 → 退避 → 熔断 → 一次性告警，返回状态快照。

    离线时长取 `offline_since`（落库，进程重启后仍生效）而非引擎 `last_seen_at`：
    熔断判据是「本任务持续撞同一面墙」而不是「某引擎心跳断了多久」。
    """
    task_id = task.get("id") or 0
    now = _scheduler_now()
    prev_code = task.get("last_error_code") or ""
    prev_n = int(task.get("consecutive_failures") or 0)
    same_cause = (prev_code == error_code)
    consecutive = (prev_n + 1) if same_cause else 1
    offline_since = (task.get("offline_since") or "") if same_cause else ""
    offline_since = offline_since or now.isoformat()
    _since = _parse_iso_aware(offline_since)
    offline_seconds = max((now - _since).total_seconds(), 0.0) if _since else 0.0
    was_paused = bool(task.get("circuit_paused"))
    circuit_paused = was_paused or (
        consecutive >= _CIRCUIT_THRESHOLD
        and (error_code == ERROR_BINDING_STALE
             or offline_seconds >= _CIRCUIT_MIN_OFFLINE_SECONDS))
    next_run = _compute_backoff_next_run(task.get("cron") or "", consecutive, now)
    state = {
        "consecutive_failures": consecutive,
        "last_error_code": error_code,
        "offline_since": offline_since,
        "backoff_until": next_run,
        "circuit_paused": 1 if circuit_paused else 0,
    }
    _write_failure_state(task_id, consecutive, error_code, offline_since, next_run,
                         circuit_paused, now.isoformat())
    task.update(state)

    # 告警恰好一次：悬空绑定首派即告警（等下 3 次太晚，用户需要重绑指引）；
    # 全离线则等到「跨越熔断门槛」那一刻，避免抖动刷屏。
    should_alert = ((error_code == ERROR_BINDING_STALE and consecutive == 1)
                    or (error_code in (ERROR_ENGINE_OFFLINE,
                                       ERROR_TMP_HEADROOM_EXHAUSTED)
                        and circuit_paused and not was_paused))
    _error_line = error or ""
    if error_code == ERROR_ENGINE_OFFLINE and _OFFLINE_LOG_FINGERPRINT not in _error_line:
        _error_line = f"{_error_line} {_OFFLINE_LOG_FINGERPRINT}".strip()
    _off_log, _ = _offline_duration_pair(error_code, offline_seconds)
    log.error(
        f"Autopilot task={task_id} exec={exec_id} status=failed error_code={error_code} "
        f"engine_ids={_task_binding_label(task)} n={consecutive} "
        f"consecutive_failures={consecutive} "
        f"offline_seconds={_off_log} circuit_paused={int(bool(circuit_paused))} "
        f"backoff_until={next_run} error={_error_line or '(no detail)'}")
    if should_alert:
        _alert_task_failure(task, exec_id, error_code, _error_line, consecutive, circuit_paused,
                            offline_seconds)
    return state


def _try_resume_task(task: dict) -> bool:
    """熔断自愈（Issue #3800）：绑定引擎恢复健康 / 悬空绑定重新存在 → 解除暂停。

    无任务级绑定的任务（广播池）不参与熔断，直接放行（健康由派发侧判定）。
    """
    probe = _probe_task_binding(task)
    if probe.get("mode") and not probe.get("healthy"):
        return False
    task_id = task.get("id") or 0
    _prev_code = task.get("last_error_code") or ""
    next_run = _compute_next_run(task.get("cron") or "")
    try:
        _clear_failure_state(task_id, next_run)
    except Exception as e:
        log.warning(f"Autopilot: task {task_id} clear failure state failed: {e}")
        return False
    task.update({"consecutive_failures": 0, "last_error_code": "", "offline_since": "",
                 "backoff_until": "", "circuit_paused": 0})
    log.info(
        f"Autopilot: task {task_id} engine binding recovered (was error_code={_prev_code}, "
        f"engines={probe.get('engine_ids')}) -> circuit closed, resume on next due tick")
    return True


def _scan_task_once(task: dict, last_run: str) -> str:
    """单任务单轮派发裁决（scheduler_loop 与假时钟测试共用的同一条判定路径）。

    返回：`dispatch` / `paused`（熔断未解除）/ `backoff`（退避窗口内）/ `not-due`。
    """
    task_id = task.get("id") or 0
    if task.get("circuit_paused"):
        if not _try_resume_task(task):
            return "paused"
    if not _is_cron_due(task.get("cron") or "", last_run):
        return "not-due"
    if _backoff_active(task):
        log.info(
            f"Autopilot: task {task_id} in engine-offline backoff until "
            f"{task.get('backoff_until')} (error_code={task.get('last_error_code')}, "
            f"consecutive_failures={task.get('consecutive_failures')}), skip this tick")
        return "backoff"
    log.info(f"Autopilot: cron due for task {task_id} ('{task.get('name')}')")
    return "dispatch"

def _payload_scan_state(task: dict) -> tuple[str, str]:
    """指令载荷静态审查（不写库）。

    返回 ``(state, reason)``：命中高危规则 → blocked_payload；否则空串。
    ``reason`` 是稳定 code（规则名逗号分隔，不含指令原文），供出参与审计。
    """
    _instr = task.get("instruction") or ""
    _kinds = _payload_guard.blocked_kinds(_instr)
    if not _kinds:
        return ("", "")
    return (_MGMT_STATE_BLOCKED_PAYLOAD, "payload_rejected:" + ",".join(_kinds))


def _payload_dispatch_gate(task: dict) -> dict:
    """派发前的载荷审查 + 同载荷重复投递熔断（Issue #3818）。

    在建 execution 之前调用：命中任一条件即返回拦截状态，调用方**不得**建 exec。
    台账故障按 Spec fail-open（不阻断正常派发），但审查命中一律硬拒。
    """
    _state, _reason = _payload_scan_state(task)
    if _state:
        return {"state": _state, "reason": _reason,
                "payload_hash": _payload_guard.payload_hash_prefix(task.get("instruction") or ""),
                "dispatch_count": 0}
    _instr = task.get("instruction") or ""
    _decision = _payload_guard_ledger.record_dispatch(
        _payload_guard.payload_hash(_instr),
        task_id=task.get("id") or 0, repo_key=task.get("repo_key") or "")
    if _decision.get("allowed", True):
        return {}
    return {"state": _MGMT_STATE_BLOCKED_PAYLOAD_REPEAT,
            "reason": _decision.get("reason") or _payload_guard_ledger.REASON_REPEAT_REJECTION,
            "payload_hash": _payload_guard.payload_hash_prefix(_instr),
            "dispatch_count": int(_decision.get("dispatch_count") or 0)}


def _refuse_payload_task(task: dict, gate: dict) -> None:
    """拦截派发：写不可派发状态（库内跨进程权威）+ 一次性结构化告警。"""
    task_id = task.get("id") or 0
    _state = gate.get("state") or _MGMT_STATE_BLOCKED_PAYLOAD
    _reason = gate.get("reason") or "payload_rejected"
    changed = _mark_not_dispatchable(
        task_id, _state, _reason, task.get("dispatch_state") or "")
    # Issue #3818 复审 F4：告警一次性。被拦截任务每 tick 都会走到这里，无条件 ERROR
    # 等于 1 条/分钟/任务的日志噪音（#3733 已治理过同类问题）；仅状态变化或进程内
    # 首次命中时 ERROR，其余降 debug。
    _alert_key = (int(task_id or 0), str(_state))
    _first_in_process = _alert_key not in _PAYLOAD_ALERT_SEEN
    if changed or _first_in_process:
        if len(_PAYLOAD_ALERT_SEEN) > 2048:
            _PAYLOAD_ALERT_SEEN.clear()
        _PAYLOAD_ALERT_SEEN.add(_alert_key)
        log.error(
            f"[autopilot-alert] task={task_id} code=AUTOPILOT_PAYLOAD_BLOCKED "
            f"state={_state} reason={_reason} repo_key={task.get('repo_key') or ''} "
            f"payload_hash={gate.get('payload_hash') or ''} "
            f"dispatch_count={gate.get('dispatch_count') or 0} "
            f"changed={int(bool(changed))}")
    else:
        log.debug(
            f"Autopilot: task {task_id} still refused by payload guard "
            f"({_state}/{_reason}); alert already emitted")
    if changed:
        log.warning(
            f"Autopilot: task {task_id} refused by payload guard ({_state}/{_reason})"
            f"（已标记为不可派发；修改指令即换新 payload hash 恢复派发）")


_AGENT_TASK_SELECT = "id, status, result_text, exit_code, skill, env_extra, runtime_id"

def _agent_task_view(row):
    """将 agent_tasks 行（`_AGENT_TASK_SELECT` 列序）映射为 evidence 校验用 dict。"""
    return {
        "status": row[1] or "",
        "result_text": row[2] or "",
        "skill": row[4] or "",
        "env_extra": row[5] or "",
        "runtime_id": row[6] or 0,
    }

def _get_exec_agent_task(c, exec_id, agent_task_id="", started_at="", created_at=""):
    """按执行记录解析对应 agent_tasks 行（Issue #1546）。

    入参为执行记录的显式字段（调用方按列名取值后传入，避免行内魔数下标契约）：
    `exec_id`（= events 序列旁路关联键）、`agent_task_id`、`started_at`、`created_at`。

    - `agent_task_id` 非空：按任务主键 `id` 直查（唯一权威关联）；
    - 为空（历史行）：受约束兜底 `event_seq=? AND event_type='autopilot_event'
      AND created_at >= exec.started_at`（started_at 空则用 created_at，aware
      比较；started_at/created_at 为空或解析失败均视为不匹配）；
    - 两路皆无 → 返回 None（调用方跳过，禁止退回裸 event_seq）。

    返回列序：id, status, result_text, exit_code, skill, env_extra, runtime_id。
    """
    _atid = str(agent_task_id or "").strip()
    if _atid:
        try:
            return c.execute(
                f"SELECT {_AGENT_TASK_SELECT} FROM agent_tasks WHERE id=? LIMIT 1",
                (_atid,)).fetchone()
        except Exception as e:
            log.warning(f"Autopilot: lookup agent_task {_atid} failed: {e}")
            return None

    if started_at:
        _since = _parse_iso_aware(started_at)
    else:
        _since = _parse_iso_aware(created_at)
    if _since is None:
        return None
    try:
        _rows = c.execute(
            f"SELECT {_AGENT_TASK_SELECT}, created_at FROM agent_tasks "
            "WHERE event_seq=? AND event_type='autopilot_event' "
            "ORDER BY created_at DESC LIMIT 5",
            (exec_id,)).fetchall()
    except Exception as e:
        log.warning(f"Autopilot: legacy agent_task fallback failed for exec {exec_id}: {e}")
        return None
    for _r in _rows:
        _seen = _parse_iso_aware(_r[7])
        if _seen is not None and _seen >= _since:
            return _r
    return None

def _classify_poll_timeout(c, exec_id: int, task_id, status: str,
                           started_at: str, created_at: str,
                           timeout: int) -> dict:
    """Issue #6146：轮询超时三类归因 + 文案（排队秒数/候选引擎数/静默秒数）。

    返回 ``{error_code, text, runtime_sec, recent_claim}``：
    - 从未认领（queued/dispatched 或 started_at 空）→ ``queue_wait_timeout``；
    - 已认领但最后一条有效消息是 tool_use（tool_exec 无返回）→ ``tool_call_hung``；
    - 其余已跑满 → ``task_runtime_timeout``。
    """
    import time as _time
    _now = _time.time()
    _started = _parse_iso_aware(started_at)
    if not started_at or str(status or "") in ("queued", "dispatched"):
        _created = _parse_iso_aware(created_at)
        _waited = max(0.0, _now - _created.timestamp()) if _created else float(timeout)
        _probe_row = None
        try:
            _probe_row = c.execute(
                "SELECT pool_tag, pool_agent_type, repo_key, user_id, created_at "
                "FROM agent_tasks WHERE id=?", (str(task_id),)).fetchone()
        except Exception:
            _probe_row = None
        _tag = ""
        _repo = ""
        _uid = 0
        if _probe_row:
            _tag = (_probe_row[0] or _probe_row[1] or "").strip()
            _repo = _probe_row[2] or ""
            # Issue #6147 回归（PR 3112 followup）：user_id 可能是 UUID 字符串（D105），
            # 裸 int() 抛 ValueError 会被下方 queue_starve 探测的整段 except 吞成
            # warning，导致归因提前中断、_stuck_task_id 保持 None。与 queue_starve
            # 已修口径一致：直接把原始串传给 probe_claim_candidates（其内部
            # _safe_uid 安全整型化，UUID 归 0 并保留原串供 scope=user 匹配）。
            _uid = _probe_row[3] or 0
            _created2 = _parse_iso_aware(_probe_row[4])
            if _created2:
                _waited = max(0.0, _now - _created2.timestamp())
        _text = (f"排队未认领达到轮询超时 {int(timeout)}s："
                 f"waited_seconds={int(_waited)} reason_code={ERROR_QUEUE_WAIT_TIMEOUT}")
        try:
            from src.domains.runtime.engine import queue_starve as _qs
            _probe = _qs.probe_claim_candidates(
                c, pool_tag=_tag, repo_key=_repo, user_id=_uid)
            # 文案里的「硬阈值」必须是排队硬阈值（默认 1800s），不能拿轮询超时
            # （默认 5400s）冒充——两者分属不同层，错位会让「排队饿死」的处置
            # 指向错误阈值（Issue #6146 QA P2）。
            _hard_cancel = int(_qs.thresholds()[1])
            _text = _qs.timeout_text(_probe, _waited, _hard_cancel)
        except Exception as _qe:  # noqa: BLE001 - 候选探测失败仍保留基础文案
            log.debug(f"Autopilot poll exec {exec_id}: probe candidates failed: {_qe}")
        return {"error_code": ERROR_QUEUE_WAIT_TIMEOUT, "text": _text,
                "runtime_sec": 0.0, "recent_claim": False}
    _runtime_sec = max(0.0, _now - _started.timestamp()) if _started else 0.0
    _last_type = ""
    _last_at = ""
    try:
        _msg = c.execute(
            "SELECT type, created_at FROM task_messages WHERE task_id=? "
            "AND type IN ('tool_use','tool_result','text','reasoning','step_finish','done','error') "
            "ORDER BY seq DESC LIMIT 1", (str(task_id),)).fetchone()
        if _msg:
            _last_type = str(_msg[0] or "")
            _last_at = str(_msg[1] or "")
    except Exception as _me:  # noqa: BLE001
        log.debug(f"Autopilot poll exec {exec_id}: read last progress failed: {_me}")
    if _last_type == "tool_use":
        _last_ts = _parse_iso_aware(_last_at)
        _silent = max(0.0, _now - _last_ts.timestamp()) if _last_ts else _runtime_sec
        return {"error_code": ERROR_TOOL_CALL_HUNG,
                "text": (f"工具调用卡死：tool_exec 阶段连续静默 {int(_silent)}s "
                         f"（任务运行 {int(_runtime_sec)}s，轮询超时 {int(timeout)}s）"),
                "runtime_sec": _runtime_sec, "recent_claim": False}
    return {"error_code": ERROR_TASK_RUNTIME_TIMEOUT,
            "text": (f"任务运行超时：已运行 {int(_runtime_sec)}s 达到轮询超时 "
                     f"{int(timeout)}s"),
            "runtime_sec": _runtime_sec, "recent_claim": False}


async def _poll_dispatched_completion(exec_id: int, timeout: int = 3600,
                                     poll_interval: float = 10.0) -> str:
    """轮询 dispatched 状态的 exec 等待 worker 完成执行。

    通过 agent_task_id 直连优先、历史空值按 event_type+started_at 兜底解析任务，
    据其状态推断 autopilot_executions 终态：
    - agent_tasks status=completed/success → exec success（部署类任务先过 evidence 校验）
    - agent_tasks status=failed → exec failed
    - agent_tasks status=timeout_failed → exec failed（带超时说明，不等自身 3600s）
    - agent_tasks status 仍为 queued/dispatched/running/pending_self_report → 继续等
      （pending_self_report 为 Issue #537 主控停机中间态，视同 running 等待 worker 自报）
    - 超时 → exec failed (timeout)
    """
    import time as _time
    _start = _time.time()
    # PR #2160 复审 Required：记住本轮轮询期间首次观察到的任务执行（started_at）。
    # agent_tasks.started_at 是 claim 时刻、exec.started_at 是派发时刻，两者本就不同值，
    # 不能做相等比较；改用「轮询内同一执行」判据——超时时任务当前 started_at 必须仍是
    # 轮询期间看到的那个值，否则说明任务已被 `_requeue_no_progress` 回炉并重新 claim，
    # 新一轮执行不得被旧 exec 的超时终止误杀。
    _pinned_started_at = None
    while _time.time() - _start < timeout:
        await asyncio.sleep(poll_interval)
        try:
            # agent_tasks 同归 runtime：域游标下 exec 行与 agent_tasks 反查同库，
            # _get_exec_agent_task 复用同一游标（mgmt 进程手动触发时两表都只在
            # runtime 库——旧代码这里在 mgmt 进程下同样会 1146）。
            with _rt_cursor_for("runtime") as c:
                _erow = c.execute(
                    "SELECT agent_task_id, started_at, created_at "
                    "FROM autopilot_executions WHERE id=?",
                    (exec_id,)).fetchone()
                if _erow is None:
                    row = None
                else:
                    _atid, _started, _created = _erow
                    # Issue #1546：优先按 agent_task_id 直连，历史行受约束兜底；无命中跳过
                    row = _get_exec_agent_task(c, exec_id, _atid, _started, _created)
                    if row and _pinned_started_at is None:
                        try:
                            _pin = c.execute(
                                "SELECT started_at FROM agent_tasks WHERE id=?",
                                (row[0],)).fetchone()
                        except Exception:
                            _pin = None
                        if _pin and _pin[0]:
                            _pinned_started_at = str(_pin[0])
            if not row:
                continue
            _at_status = row[1] or ""
            _result_text = row[2] or ""
            _exit_code = row[3]
            _at_task = _agent_task_view(row)

            if _at_status in ("completed", "success"):
                # 部署类任务收口前证据校验（Issue #537 P1-1 纵深防御）
                # QA R1 三表终态一致性取舍：同 finalize——evidence 判失败仅 exec 侧 failed，
                # 任务/事件侧保留 completed（worker 已完成），错误详情写入 exec.error。
                try:
                    from src.domains.runtime.engine.deploy_evidence import check_deploy_evidence
                    _evd = check_deploy_evidence(_at_task)
                except Exception:
                    _evd = {"checked": False}
                if _evd.get("checked") and not _evd.get("passed"):
                    _update_execution_result(exec_id, "failed",
                                             result=_result_text[:5000],
                                             error=f"部署证据校验未通过: {_evd.get('reason', '')}")
                    log.info(f"Autopilot poll exec {exec_id}: -> failed (deploy evidence: {_evd.get('reason')})")
                    return "failed"
                # worker 完成，同步终态到 autopilot_executions
                findings_result = parse_findings(_result_text)
                # result 只存 summary（不存原始工作日志），解析失败时降级存最后 500 字
                if findings_result["summary"]:
                    _result_summary = findings_result["summary"]
                else:
                    _result_summary = _result_text[-500:] if _result_text else ""
                _update_execution_result(exec_id, "success",
                                         result=_result_summary,
                                         findings_json=json.dumps(findings_result, ensure_ascii=False) if findings_result["findings"] else "")
                _notify_subscribers(_exec_task_id(exec_id), exec_id, "success",
                                    _result_summary, findings_result)
                return "success"
            elif _at_status == "cancelled":
                # 用户杀死：原样同步 cancelled（不翻译成 failed）
                _update_execution_result(exec_id, "cancelled",
                                         result=_result_text[:5000],
                                         error="用户手动终止")
                _notify_subscribers(_exec_task_id(exec_id), exec_id, "cancelled",
                                    _result_text[:500], {})
                return "cancelled"
            elif _at_status == "failed":
                _update_execution_result(exec_id, "failed",
                                         result=_result_text[:5000],
                                         error="agent_tasks status=failed")
                _notify_subscribers(_exec_task_id(exec_id), exec_id, "failed",
                                    _result_text[:500], {})
                return "failed"
            elif _at_status == "timeout_failed":
                # Issue #537：pending_self_report 超时兜底终态 → poll 快速收口 failed
                _update_execution_result(exec_id, "failed",
                                         result=_result_text[:5000],
                                         error="agent_tasks status=timeout_failed（worker 未自报超时）")
                return "failed"
            elif _at_status in ("running", "pending_self_report"):
                # worker 已认领并开始执行（pending_self_report = 主控停机等自报），
                # 同步 autopilot_executions 为 running
                _update_execution_result(exec_id, "running")
            # queued/dispatched → 继续等
        except Exception as e:
            log.warning(f"Autopilot poll exec {exec_id}: query failed: {e}")

    # 超时：Issue #3741——先把仍活跃的 agent_task 收口并释放引擎槽位，再写 exec failed。
    # 旧实现只写 exec failed，任务仍 running → 独占引擎被空转任务长期占用（报告 1.5h）。
    # Issue #6146：收口前先按形态归因（排队饿死 / 工具卡死 / 真跑满），并加最小运行
    # 时长保护（认领后 <60s 不杀，避免认领与轮询终止竞速）。
    _stuck_task_id = None
    _expected_started_at = ""
    _timeout_profile = {"error_code": ERROR_TASK_RUNTIME_TIMEOUT,
                        "text": f"任务运行超时达到轮询上限 {int(timeout)}s",
                        "runtime_sec": float(timeout), "recent_claim": False}
    try:
        with _rt_cursor_for("runtime") as c:
            _erow = c.execute(
                "SELECT agent_task_id, started_at, created_at "
                "FROM autopilot_executions WHERE id=?", (exec_id,)).fetchone()
            if _erow:
                _row = _get_exec_agent_task(c, exec_id, _erow[0], _erow[1], _erow[2])
                if _row and (_row[1] or "") in _STUCK_ACTIVE_STATUSES:
                    try:
                        _cur = c.execute(
                            "SELECT status, started_at, created_at "
                            "FROM agent_tasks WHERE id=?",
                            (_row[0],)).fetchone()
                    except Exception:
                        _cur = None
                    _cur_status = str(_cur[0]) if _cur and _cur[0] else (_row[1] or "")
                    _cur_started = str(_cur[1]) if _cur and _cur[1] else ""
                    _cur_created = str(_cur[2]) if _cur and _cur[2] else ""
                    _timeout_profile = _classify_poll_timeout(
                        c, exec_id, _row[0], _cur_status, _cur_started,
                        _cur_created, int(timeout))
                    # 同轮判据（PR #2160 复审 Required）②：轮询期间曾观察到的
                    # started_at 与当前不一致 → 任务已被回炉重派，新一轮由它自己的
                    # exec/巡检负责，旧 exec 只写 failed 不终止任务。
                    if _pinned_started_at and _cur_started and _cur_started != _pinned_started_at:
                        log.info(f"Autopilot poll exec {exec_id}: task {_row[0]} re-claimed "
                                 f"(started_at {_pinned_started_at} -> {_cur_started}), "
                                 f"skip terminate")
                    elif not _cur_started:
                        # 未认领（queued/dispatched 或 `_requeue_no_progress` 回炉置
                        # started_at=NULL）不在此终止：此时 expected_started_at 为空，
                        # 终止会丧失 started_at 乐观条件，归因后瞬间被 worker 认领就会
                        # 误杀新执行（正是本 Issue 要治的「认领/终止竞速」）。排队饿死
                        # 交由 queue_starve 硬阈值统一收口，本处只写 exec failed 诊断。
                        log.info(
                            f"Autopilot poll exec {exec_id}: task {_row[0]} not claimed "
                            f"(started_at empty), skip terminate; defer to queue_starve "
                            f"hard threshold (Issue #6146)")
                    else:
                        # Issue #6146：最小运行时长保护——认领后不足 N 秒不杀。
                        _min_runtime = _autopilot_min_runtime()
                        _age = _timeout_profile.get("runtime_sec") or 0.0
                        if _age < float(_min_runtime):
                            _timeout_profile["recent_claim"] = True
                            log.info(
                                f"Autopilot poll exec {exec_id}: task {_row[0]} claimed "
                                f"{int(_age)}s ago (< min_runtime {_min_runtime}s), "
                                f"skip terminate (Issue #6146)")
                        else:
                            _stuck_task_id = _row[0]
                            _expected_started_at = _cur_started
    except Exception as e:
        log.warning(f"Autopilot poll exec {exec_id}: timeout task lookup failed: {e}")
    if _stuck_task_id and not _task_no_progress_gate(_stuck_task_id):
        # Issue #3741（PR #2160 审查 ③）：本单新增的终止路径必须可整体回滚——
        # no_progress_enabled=false 时只留 exec failed 诊断，不动仍活跃的任务。
        log.info(f"Autopilot poll exec {exec_id}: no_progress_enabled=false, "
                 f"skip terminating task {_stuck_task_id} (diagnostic only)")
        _stuck_task_id = None
    if _stuck_task_id:
        try:
            _term_status = ("cancelled" if _timeout_profile.get("error_code")
                            == ERROR_QUEUE_WAIT_TIMEOUT else "failed")
            if _terminate_stuck_agent_task(
                    _stuck_task_id, _timeout_profile.get("text") or f"autopilot poll timeout {timeout}s",
                    status=_term_status,
                    error_code=_timeout_profile.get("error_code") or ERROR_TASK_RUNTIME_TIMEOUT,
                    expected_started_at=_expected_started_at):
                log.warning(f"Autopilot poll exec {exec_id}: terminated stuck task "
                            f"{_stuck_task_id} ({_timeout_profile.get('error_code')}) "
                            f"and released its engine slot")
        except Exception as e:
            log.warning(f"Autopilot poll exec {exec_id}: terminate stuck task failed: {e}")
    _reason = _timeout_profile.get("text") or f"任务运行超时达到轮询上限 {int(timeout)}s"
    _update_execution_result(exec_id, "failed", error=_reason,
                             error_code=_timeout_profile.get("error_code") or "")
    _notify_subscribers(_exec_task_id(exec_id), exec_id, "failed", _reason, {})
    return "failed"

async def _execute_task(task: dict):
    """执行单个 autopilot 任务（含重试逻辑）。"""
    task_id = task["id"]
    if not (task.get("instruction") or "").strip():
        # 手动触发也走这里：空指令不可能产出有意义的任务，直接拒绝并落库状态，
        # 不要建 execution/agent_task 再在 agent 侧空转（见 _get_enabled_tasks 同名守卫）。
        # Issue #3733：拒绝不再只靠 WARNING 表达——写状态（幂等）+ 只在状态变更时留痕一次，
        # 且**不写 last_run_at、不建 execution**（本函数在守卫之前没有副作用）。
        if _mark_not_dispatchable(
                task_id, _MGMT_STATE_BLOCKED_EMPTY_INSTRUCTION,
                _MGMT_EMPTY_INSTRUCTION_REASON, task.get("dispatch_state") or ""):
            log.warning(
                f"Autopilot: task {task_id} has empty instruction, refuse to dispatch"
                f"（已标记为不可派发，补齐指令即恢复）")
        else:
            log.debug(f"Autopilot: task {task_id} still not dispatchable (empty instruction)")
        return
    if task_id in _RUNNING_TASKS:
        log.info(f"Autopilot: task {task_id} already running, skip")
        return
    # Issue #3818：派发前载荷闸门必须早于 `_create_execution`（含重试循环的每一次
    # 建 exec）——熔断台账只在真正要投递时累加，撞上「已在运行」不计次数。
    _gate = _payload_dispatch_gate(task)
    if _gate:
        _refuse_payload_task(task, _gate)
        return
    _RUNNING_TASKS.add(task_id)
    # 触发即写 last_run_at/next_run_at（防执行窗口内主控重启导致 cron 重新判定到期：
    # _is_cron_due 用 last_run_at 推算，若只在任务结束后写，执行期间的 20 分钟窗口内
    # 服务重启会丢失 _RUNNING_TASKS 内存互斥 → 同一 cron 被再次触发 → 自触发循环。
    # 2026-09-28 实际发生：8 次重启 + 17 个僵尸 execution + 生产被误停一轮）
    try:
        _early_next = _compute_next_run(task["cron"])
        _update_task_run_info(task_id, _early_next)
    except Exception as _e:
        log.warning(f"Autopilot: task {task_id} early next_run write failed: {_e}")
    try:
        max_retry = task["max_retry"]
        agent_type = _FIXED_AGENT_TYPE

        _run_params = task.get("_run_params") or {}
        _params_json = json.dumps(_run_params, ensure_ascii=False) if _run_params else ""
        # Issue #3800：环境性失败（绑定引擎离线/悬空）单独收口——不消耗重试、不推进 cron，
        # 交给退避/熔断状态机。`_env_failure` 为本次派发的分类结果（空=普通失败路径）。
        _env_failure = None
        # Issue #3963：repo-dispatch 租约争用走独立瞬态通道——`busy_deferred` 非空表示
        # 同 tick 内的瞬态预算已耗尽，本次不判 failed，requeue 到下一 tick 重投。
        _busy_retries = 0
        _busy_deferred = None
        attempt = 0
        while attempt <= max_retry:
            exec_id = _create_execution(task_id, agent_type, _params_json, single_flight=True)
            if not exec_id:
                # Issue #6146：库级单飞拦下（同任务已有非终态 execution/agent_task）。
                # 不消耗重试、不推进 cron —— 本轮由已在跑的执行负责收口。
                log.info(f"Autopilot: task {task_id} skipped by single-flight, stop this tick")
                return
            log.info(f"Autopilot: executing task {task_id} ('{task['name']}'), exec_id={exec_id}, attempt={attempt}")

            # 在线程池中执行 agent（不阻塞事件循环）
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, _execute_autopilot_agent, task["repo_key"], task, exec_id)

            # 检查执行结果（status/error/error_code 一并取出：error_code 是 #3800 的分类依据）
            exec_status, exec_error, exec_error_code = _read_exec_state(exec_id)

            # REMOTE 模式下状态为 "dispatched"，需要轮询等待 worker 完成
            if exec_status == "dispatched":
                log.info(f"Autopilot: task {task_id} exec {exec_id} dispatched, polling worker completion...")
                exec_status = await _poll_dispatched_completion(exec_id, timeout=_autopilot_poll_timeout())
                # 轮询收口后重读原因/错误码（轮询侧的失败写可能带 error_code）
                _, exec_error, exec_error_code = _read_exec_state(exec_id)

            if exec_status == "success":
                log.info(f"Autopilot: task {task_id} exec {exec_id} success (attempt {attempt})")
                break
            if exec_error_code == ERROR_REPO_DISPATCH_BUSY:
                # Issue #3963：同仓 enqueue 撞租约——瞬态争用，不消耗 attempt。
                # 预算内按 1/2/4s（+抖动）在同 tick 重试；耗尽则 requeue 下一 tick。
                # 判定顺序在 skipped/cancelled 之前：busy 的 execution 行本身就是 skipped。
                if _busy_retries < _BUSY_RETRY_BUDGET:
                    _delay = _BUSY_RETRY_DELAYS[min(_busy_retries, len(_BUSY_RETRY_DELAYS) - 1)]
                    if _BUSY_RETRY_JITTER_RATIO > 0:
                        import random as _random
                        _delay *= 1.0 + _random.uniform(-_BUSY_RETRY_JITTER_RATIO, _BUSY_RETRY_JITTER_RATIO)
                    _busy_retries += 1
                    log.warning(
                        f"Autopilot: task {task_id} exec {exec_id} {_BUSY_LOG_FINGERPRINT} "
                        f"(transient, attempt={attempt} untouched, retry {_busy_retries}/"
                        f"{_BUSY_RETRY_BUDGET} in {_delay:.1f}s)")
                    await asyncio.sleep(max(0.0, _delay))
                    continue
                _busy_deferred = (exec_id, exec_error)
                break
            if exec_status == "skipped":
                # Issue #3201：接管守门拦截 → 非失败，立即终止，不重试、不消耗执行次数
                log.info(f"Autopilot: task {task_id} exec {exec_id} skipped under active takeover, stop")
                break
            if exec_status == "cancelled":
                # 用户杀死：立即停止，不再重试
                log.info(f"Autopilot: task {task_id} exec {exec_id} cancelled by user, stop")
                break
            if exec_error_code in _ENV_FAILURE_CODES:
                # 环境性失败（D4）：重试无意义（任务 83 即 max_retry=0 仍每 tick 建 exec），
                # 直接跳出重试循环进入退避/熔断裁决。
                log.warning(
                    f"Autopilot: task {task_id} exec {exec_id} environmental failure "
                    f"error_code={exec_error_code}, hand over to backoff/circuit: {exec_error} "
                    f"attempts={attempt + 1}/{max_retry + 1} max_retry={max_retry} "
                    f"retry_skip=\"{_retry_skip_reason(max_retry, attempt, exec_error_code)}\"")
                _env_failure = (exec_id, exec_error_code, exec_error)
                break
            if attempt < max_retry:
                error_msg = exec_error or "unknown"
                delay = min(_BASE_RETRY_DELAY * (2 ** attempt), _MAX_RETRY_DELAY)
                log.warning(f"Autopilot: task {task_id} exec {exec_id} attempt {attempt} failed ({exec_status}), "
                            f"retrying in {delay}s: {error_msg}")
                await asyncio.sleep(delay)
                attempt += 1
            else:
                # Issue #3897：此前是 `error=failed after {max_retry} retries`——max_retry=0 时
                # 既无原因也不解释为何不重试。现在恒带 cause + attempts（含首次执行）+ retry_skip
                # （环境性失败/任务配置 max_retry=0/已达上限三种可读原因）。
                log.error(
                    f"Autopilot task={task_id} exec={exec_id} status={exec_status} "
                    f"error_code={exec_error_code or ''} engine_ids={_task_binding_label(task)} "
                    f"consecutive_failures={int(task.get('consecutive_failures') or 0)} "
                    f"attempts={attempt + 1}/{max_retry + 1} max_retry={max_retry} "
                    f"retry_skip=\"{_retry_skip_reason(max_retry, attempt, exec_error_code)}\" "
                    f"error={exec_error or '<no cause recorded by executor>'}")
                break

        if _env_failure is not None:
            _env_exec_id, _env_code, _env_error = _env_failure
            _handle_environmental_failure(task, _env_exec_id, _env_code, _env_error)
        else:
            if _busy_deferred is not None:
                # Issue #3963：瞬态预算耗尽 → requeue 下一 tick。execution 行已是
                # skipped（非终态，可二次写入），补一句「已重投」说明供管理台/排查；
                # 不置 failed、不推进 consecutive_failures/backoff/熔断，定时任务不丢。
                _b_exec_id, _b_error = _busy_deferred
                _b_msg = (f"{_BUSY_LOG_FINGERPRINT} {task['repo_key']}（排队冲突，瞬态预算已耗尽，"
                          f"已 requeue 下一 tick 重投）")
                log.warning(
                    f"Autopilot: task {task_id} exec {_b_exec_id} repo dispatch busy after "
                    f"{_BUSY_RETRY_BUDGET} transient retries, requeue next tick: {_b_error}")
                _update_execution_result(_b_exec_id, "skipped", error=_b_msg,
                                         error_code=ERROR_REPO_DISPATCH_BUSY)
            next_run = _compute_next_run(task["cron"])
            # 环境性失败已恢复（本轮成功/跳过/普通失败/busy requeue）→ 清空退避与熔断状态。
            if task.get("circuit_paused") or int(task.get("consecutive_failures") or 0):
                _clear_failure_state(task_id, next_run)
                task.update({"consecutive_failures": 0, "last_error_code": "",
                             "offline_since": "", "backoff_until": "", "circuit_paused": 0})
            _update_task_run_info(task_id, next_run)
    except AutopilotSchemaError as e:
        log.error(f"Autopilot: task {task_id} FAIL-FAST（拓扑/迁移缺陷）: {e}")
    except Exception as e:
        log.error(f"Autopilot: task {task_id} execution exception: {e}")
    finally:
        _RUNNING_TASKS.discard(task_id)

def _offline_duration_seconds(last_seen_at: str):
    """引擎已离线秒数；last_seen_at 缺失/解析失败 → None（信息不足，不判死）。

    parse_dt 返回 epoch 秒（float），兼容 datetime 分支。
    """
    if not last_seen_at:
        return None
    try:
        from src.domains.runtime.engine.health import parse_dt
        _ts = parse_dt(last_seen_at)
        if not _ts:
            return None
        if isinstance(_ts, (int, float)):
            _secs = datetime.now(timezone.utc).timestamp() - float(_ts)
        else:
            _dt = _ts
            if _dt.tzinfo is None:
                _dt = _dt.replace(tzinfo=timezone.utc)
            _secs = (datetime.now(timezone.utc) - _dt).total_seconds()
        return max(_secs, 0.0)
    except Exception:
        return None

# Issue #1071：活跃流豁免窗口——pending 任务 task_messages 最新写入距 now < 窗口视为
# 「执行中」（worker 还在产出执行流），跳过本轮判死。窗口与事件侧 sweeper 共用同一份定义
# （`liveness.PENDING_STREAM_ACTIVE_WINDOW_SECONDS`，默认 600s，env 可覆盖）——两处各写一份
# 会在运维调 env 后分叉成「任务判死、事件还 running」。
from src.domains.runtime.engine.liveness import (  # noqa: E402
    PENDING_STREAM_ACTIVE_WINDOW_SECONDS as _PENDING_STREAM_ACTIVE_WINDOW_SECONDS,
    stream_active as _stream_active,
)

def _pending_self_report_stream_active(cursor, task_id: str) -> bool:
    """活跃流豁免判据（Issue #1071）：task_messages 最新一条写入距 now < 活跃窗 → True。

    返回 False（回退原判死逻辑，Spec：数据缺失不豁免，宁可误回收不留死任务）：
    - 该任务在 task_messages 无任何记录（执行流从未产出，无法证明在跑）；
    - created_at 缺失/无法解析（parse_dt 失败）；
    - 查询异常（表缺失等）。
    """
    try:
        row = cursor.execute(
            "SELECT created_at FROM task_messages WHERE task_id=? "
            "ORDER BY id DESC LIMIT 1",
            (task_id,)).fetchone()
        if not row or not (row[0] or "").strip():
            return False
        from src.domains.runtime.engine.health import parse_dt
        _ts = parse_dt(row[0])
        if _ts is None:
            return False
        _age = datetime.now(timezone.utc).timestamp() - float(_ts)
        return _stream_active(_age)
    except Exception as _e:
        log.warning(f"pending stream activity check failed for task {task_id}: {_e}")
        return False

def _task_has_execution_trace(cursor, task_id: str, runtime_session_id: str,
                              issue_session_id: str = "") -> bool:
    """任务是否真的建立过引擎会话（判「从未执行」的唯一判据）。

    历史实现只看 `agent_tasks.runtime_session_id`，但这一列在 pipeline/ACP 链路上**不写**：
    实测全库 21375 条任务只有 4575 条非空，issue 类 3325 条只有 228 条非空 —— 于是
    「有 42 条执行消息、结论齐全」的任务照样被当成「从未建立会话」，走 600s 短窗判死
    （2026-11-24 issue #5）。判据改为三选一，任一成立即算有执行痕迹：

    1. agent_tasks.runtime_session_id 非空（非 ACP 引擎的常规写法）；
    2. task_messages 有该任务的任何一条记录（执行流本身，最可靠）；
    3. issue_agent_session.runtime_session_id 非空（会话指针落在 issue 会话上）。
    """
    if str(runtime_session_id or "").strip():
        return True
    try:
        cursor.execute(
            "SELECT 1 FROM task_messages WHERE task_id=? LIMIT 1", (task_id,))
        if cursor.fetchone():
            return True
    except Exception as _e:
        log.warning(f"session trace: task_messages probe failed for {task_id}: {_e}")
    _isid = str(issue_session_id or "").strip()
    if _isid:
        try:
            cursor.execute(
                "SELECT runtime_session_id FROM issue_agent_session WHERE id=?",
                (_isid,))
            row = cursor.fetchone()
            if row and str(row[0] or "").strip():
                return True
        except Exception as _e2:
            log.warning(f"session trace: issue session probe failed for {task_id}: {_e2}")
    return False


def _parse_pending_since(value: str) -> float | None:
    """pending_since → epoch 秒。

    历史坑（#588 / #9495）：executor 曾用 gmtime() 写**无时区**的 "YYYY-MM-DDTHH:MM:SS"，
    而 health.parse_dt 在 MySQL 后端把无时区值按 CST(+08:00) 解释，凭空多 8 小时 →
    刚置 pending 就被判超时。这里单独解析：
    - 带偏移/Z：直接按偏移；
    - 含 "T" 但无偏移：本仓库写入语义是 UTC（executor gmtime）→ 按 UTC；
    - 空格分隔的旧格式：沿用 parse_dt（MySQL=CST 历史口径 / SQLite=UTC）。
    """
    s = (value or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        from src.domains.runtime.engine.health import parse_dt
        return parse_dt(s)
    if dt.tzinfo is None:
        if "T" in s:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            from src.domains.runtime.engine.health import parse_dt
            return parse_dt(s)
    return dt.timestamp()

# Issue #3635：600s「认领后无会话」判死前自动重派一次（限 1 次，审计留痕）。
# 幂等载体是 agent_tasks.errors 的结构化条目（无 schema 变更，沿用 #2793/#3339 惯例）。
NO_SESSION_REDISPATCH_CODE = "NO_SESSION_REDISPATCH"
NO_SESSION_REDISPATCH_MAX = 1


# Issue #3635 / PR #2440（A8）：900s 硬窗口计时基线片段收敛为单一来源。
from src.domains.runtime.engine.queued_baseline import (  # noqa: E402
    agent_task_columns as _scheduler_agent_task_columns,
    queued_baseline_set_fragment as _qbs_set_fragment,
    queued_baseline_clear_fragment as _qbs_clear_fragment,
)


def _queued_baseline_set_fragment() -> tuple[str, tuple]:  # noqa: F811
    """Issue #3635：900s 硬窗口计时基线 SET 片段（A8 单一来源，见 queued_baseline.py）。"""
    return _qbs_set_fragment()


def _has_no_session_redispatch(errs: list) -> bool:
    """是否已经历过「无会话自动重派」（同 task 只允许一次）。"""
    for e in errs:
        if isinstance(e, dict) and e.get("error_code") == NO_SESSION_REDISPATCH_CODE:
            return True
    return False


def _redispatch_no_session_task(c, tid: str, rid, evt_seq, pool_tag: str,
                                pool_type: str, agent_type: str, errs: list,
                                original_reason: str) -> bool:
    """Issue #3635：600s 无会话原地重派一次（原子、可审计）。

    把 pending_self_report 任务复位回 queued：清 started_at/pending_since、归零 runtime_id、
    复位 stream/self_report/exit_code/result，回填 pool_tag/pool_agent_type 防永久 queued
    （对齐 _requeue_no_progress 的重派复位惯例），并把审计条目写入 errors：
    ``redispatch_attempt=1`` + 原判死原因 + 重派目标。归还 busy slot、事件回 pending。

    关键点（PR #2353 复审）：
    - 计数只增 ``no_session_redispatch_count`` 专用列，**不碰通用 attempts**——后者会被
      dispatched/running 回收与 _do_requeue 无关自增，复用会把自动重派误抑制；
    - 清空 ``pool_engine_ids`` / ``pool_engine_uids``（pool_engine_source 标 degraded），
      降级为广播——否则池绑定任务重派后仍只能由原（故障）引擎认领。
    返回 True = 本次成功重派；False = 并发下已被其它路径处理（不覆盖终态）。
    """
    from src.domains.runtime.engine.transient_retry import TASK_ERROR_SLOTS
    _now = datetime.now(timezone.utc).isoformat()
    _tag = (pool_tag or agent_type or "").strip()
    _ptype = (pool_type or agent_type or "").strip()
    _entry = {
        "error_code": NO_SESSION_REDISPATCH_CODE,
        "redispatch_attempt": 1,
        "reason": "PENDING_NO_SESSION_TIMEOUT",
        "original_reason": (original_reason or "")[:200],
        "target_pool_tag": _tag,
        "target_pool_agent_type": _ptype,
        "at": _now,
    }
    # 旧库/精简测试 schema 可能尚无新列：逐列探测，缺列时回退旧列（生产库由迁移
    # 202611260017 补齐后走专用列/清池广播）。
    _cols = _scheduler_agent_task_columns()
    _rc_assign = ("no_session_redispatch_count=COALESCE(no_session_redispatch_count,0)+1"
                  if (not _cols or "no_session_redispatch_count" in _cols)
                  else "attempts=COALESCE(attempts,0)+1")
    _pool_reset = []
    if not _cols or "pool_engine_ids" in _cols:
        _pool_reset.append("pool_engine_ids=''")
    if not _cols or "pool_engine_uids" in _cols:
        _pool_reset.append("pool_engine_uids=''")
    if not _cols or "pool_engine_source" in _cols:
        _pool_reset.append("pool_engine_source='degraded'")
    _pool_reset_sql = (", " + ", ".join(_pool_reset)) if _pool_reset else ""
    # Issue #3635：重派回 queued 同步刷新 900s 硬窗口计时基线。
    _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
    try:
        cur = c.execute(
            "UPDATE agent_tasks SET status='queued', started_at=NULL, pending_since=NULL, "
            f"runtime_id=0, {_rc_assign}, stream_ended=0, self_reported=0, "
            "exit_code=NULL, result_text='', pool_tag=?, pool_agent_type=?, created_at=?"
            f"{_pool_reset_sql}, "
            "errors=?"
            f"{_qbs_sql} WHERE id=? AND status='pending_self_report'",
            (_tag, _ptype, _now,
             json.dumps((list(errs) + [_entry])[-TASK_ERROR_SLOTS:], ensure_ascii=False))
            + _qbs_param + (tid,))
        if not (getattr(cur, "rowcount", 0) or 0):
            return False
        if rid and int(rid) > 0:
            try:
                from src.domains.runtime.engine.service import release_busy_slot
                release_busy_slot(int(rid), cursor=c)
            except Exception as _re:
                log.warning(f"sweeper: release busy slot {rid} failed: {_re}")
        if evt_seq:
            try:
                c.execute("UPDATE events SET status='pending' "
                          "WHERE seq=? AND status IN ('running','pending')", (evt_seq,))
            except Exception as _ee:
                log.warning(f"sweeper: reset event {evt_seq} to pending failed: {_ee}")
        try:
            db.commit()
        except Exception:
            pass
        log.info(f"sweeper: task {tid} no engine session after "
                 f"{PENDING_NO_SESSION_TIMEOUT_SECONDS}s -> redispatched once "
                 f"(pool_tag={_tag or '-'}, pool_type={_ptype or '-'}, Issue #3635)")
        return True
    except Exception as _e:
        log.warning(f"sweeper: redispatch no-session task {tid} failed: {_e}")
        try:
            db.rollback()
        except Exception:
            pass
        return False


def _sweep_pending_self_report_timeouts() -> int:
    """pending_self_report 超时兜底（Issue #537 P0-1）：worker 未在阈值内自报 → timeout_failed。

    主控停机时 REMOTE 任务被置 pending_self_report；正常路径是 worker 继续执行并
    complete_task/fail_task 自报。若 worker 失联/永远不自报，超过
    PENDING_SELF_REPORT_TIMEOUT_SECONDS（默认 90min，Issue #1071 放宽）→ 判
    timeout_failed（带说明的终态，区别于 plain failed），并同步 events=failed +
    autopilot_executions=failed。

    Issue #1071 活跃流豁免：部署类长任务（打包+生产部署约 40-50 分钟）按设计在执行中
    重启主控，重启瞬间 pending_since 重置；判死前先查 task_messages 最新一条写入时间，
    距 now < 600s 说明 worker 仍在执行（执行流持续产出），跳过本轮判死、下轮再评估；
    无消息/解析失败回退原判死逻辑（数据缺失不豁免）。
    """
    from src.domains.runtime.engine.service import update_task_status
    from src.api.event_store import update_event_complete
    _cutoff_ts = datetime.now(timezone.utc).timestamp() - PENDING_SELF_REPORT_TIMEOUT_SECONDS
    # 「从未真正执行」的短阈值：pending_self_report + runtime_session_id 为空
    # （引擎会话从没建起来）说明任务被认领后根本没跑，不必等 90 分钟自报窗口。
    # 实测：116 上残留的旧代码 agent 抢到任务后既不建会话也不产出消息，事件层 sweeper
    # 30 分钟就判 failed，而任务要挂 90 分钟 —— 需求在「处理中」白白多躺一小时。
    _cutoff_short = datetime.now(timezone.utc).timestamp() - PENDING_NO_SESSION_TIMEOUT_SECONDS
    _now = datetime.now(timezone.utc).isoformat()
    _reason = (f"[PENDING_SELF_REPORT_TIMEOUT] worker 在 {PENDING_SELF_REPORT_TIMEOUT_SECONDS}s 内未自报完成/失败"
               f"且执行流静默超 {_PENDING_STREAM_ACTIVE_WINDOW_SECONDS}s"
               f"（pending_self_report 超时），判 timeout_failed")
    _reason_no_session = (f"[PENDING_NO_SESSION_TIMEOUT] 任务认领后没有留下任何执行痕迹"
                          f"（runtime_session_id/issue 会话指针为空、task_messages 无记录），"
                          f"{PENDING_NO_SESSION_TIMEOUT_SECONDS}s 内无任何进展，判 timeout_failed"
                          f" —— 通常意味着认领方跑的是旧代码或引擎 spawn 失败")
    # Issue #3635：已自动重派一次仍无会话 → 终态（不再重派，审计可追溯）。
    _reason_no_session_after_redispatch = (
        f"[PENDING_NO_SESSION_TIMEOUT] 任务认领后无执行痕迹，已按 Issue #3635 自动重派 "
        f"{NO_SESSION_REDISPATCH_MAX} 次仍无任何进展（再次超过 "
        f"{PENDING_NO_SESSION_TIMEOUT_SECONDS}s），判 timeout_failed")
    _reason_self_reported = (f"[SELF_REPORTED_STREAM_LOST] agent 已自报结构化结论，但引擎流结束"
                             f"信号（stream_end）未送达且执行流已静默超 "
                             f"{_PENDING_STREAM_ACTIVE_WINDOW_SECONDS}s，按自报结论收敛为 completed"
                             f"（保留 agent 原始 result_text）")
    marked = 0
    _ended = []
    _self_reported_only = []
    try:
        _pending_rows = []
        _second_strike = set()
        _redispatched = []
        _full_window_expired = set()
        with db_lock:
            c = db.cursor()
            # 旧库/精简测试 schema 缺新列时回退 attempts（仅兼容旧库，生产库有专用列）。
            _cols = _scheduler_agent_task_columns()
            _rc_sel = ("no_session_redispatch_count"
                       if (not _cols or "no_session_redispatch_count" in _cols) else "attempts")
            c.execute(
                "SELECT id, event_seq, runtime_id, pending_since, runtime_session_id, "
                "self_reported, issue_session_id, errors, pool_tag, pool_agent_type, agent_type, "
                f"{_rc_sel} "
                "FROM agent_tasks "
                "WHERE status='pending_self_report' AND pending_since IS NOT NULL "
                "AND pending_since != ''"
            )
            # 数值比较（parse_dt→epoch）：兼容停机写入的 "%Y-%m-%d %H:%M:%S"（executor）与
            # ISO8601（测试/新写入）混合格式——字符串比较会因 ' '(0x20) < 'T'(0x54)
            # 把停机写入的 pending 误判为已过期（超时窗口形同虚设）。
            from src.domains.runtime.engine.health import parse_dt
            from src.domains.runtime.engine.transient_retry import parse_task_errors
            for _r in c.fetchall():
                try:
                    _ts = _parse_pending_since(_r[3])
                except Exception:
                    _ts = None
                if not _ts:
                    continue
                # 「是否真的跑过」看执行痕迹（消息/会话指针），不看单列 runtime_session_id
                _has_session = _task_has_execution_trace(c, _r[0], _r[4], _r[6])
                # 活跃流豁免（Issue #1071）：执行流 <600s 内仍在写入 → 任务在跑，
                # 跳过判死等下轮（同一事务内查询，不加额外锁、每候选一条主键查询开销小）。
                if _pending_self_report_stream_active(c, _r[0]):
                    continue
                # 执行流已正常收尾（最后一条是 end_turn）→ agent 干完了，只是那次自报
                # 没送达。判 completed 并保留它原本写入的 result，避免把完成的工作
                # 记成 timeout_failed（2026-11-15 #85/#84：148/27 条消息、结论齐全却判死）。
                try:
                    from src.domains.runtime.engine.stream_ended import stream_ended_normally
                    _ended_ok = stream_ended_normally(c, _r[0])
                except Exception:
                    _ended_ok = False
                if _ended_ok:
                    _ended.append(_r[0])
                    continue
                # 自报已在、只是 stream_end 丢了 → 按自报结论收敛（worker 的 ACP 桥断开时
                # self_report 能过、stream_end 过不来，任务只能干等判死；实测 2026-11-24
                # issue #5）。走到这里已满足「执行流静默超活跃窗」，不再引入额外宽限数值；
                # 自报后又产出新消息会回到上面的活跃流豁免，不会被提前定案。
                if (_r[5] or 0) == 1:
                    _self_reported_only.append(_r[0])
                    continue
                _limit = _cutoff_ts if _has_session else max(_cutoff_ts, _cutoff_short)
                if float(_ts) > _limit:
                    continue
                _errs = parse_task_errors(_r[7])
                try:
                    _redispatch_count = int(_r[11] or 0)
                except (TypeError, ValueError):
                    _redispatch_count = 0
                # 专用计数（只数 no_session_redispatch_count + errors 标记），不复用全局
                # attempts——attempts 会被 dispatched/running 回收与 _do_requeue 无关自增，
                # 用它当闸门会让「无会话」任务永远拿不到 AC3 的自动重派机会。
                _already_redispatched = (
                    _has_no_session_redispatch(_errs)
                    or _redispatch_count >= NO_SESSION_REDISPATCH_MAX)
                # Issue #3635：600s 无会话先自动重派一次；重派仍无会话才终态。
                # 仅当尚在完整自报窗口（< PENDING_SELF_REPORT_TIMEOUT）内才重派——
                # 已挂满 90 分钟的任务重派也无意义，直接按原逻辑判死。
                # 只对带 issue_session_id 的流水线任务重派：无会话标识的历史/直连任务
                # 无法按会话语义重建执行，保持既有判死语义。
                if (not _has_session and not _already_redispatched
                        and _redispatch_count < NO_SESSION_REDISPATCH_MAX
                        and float(_ts) > _cutoff_ts
                        and str(_r[6] or "").strip()):
                    if _redispatch_no_session_task(
                            c, _r[0], _r[2], _r[1], _r[8] or "", _r[9] or "", _r[10] or "",
                            _errs, _reason_no_session):
                        _redispatched.append(_r[0])
                        continue
                    # 返回 False = 并发下已被其它路径处理（可能已 requeue）；
                    # 不能再把本行塞进 _pending_rows，否则会用 timeout_failed 覆盖它。
                    continue
                if float(_ts) <= _cutoff_ts:
                    _full_window_expired.add(_r[0])
                if not _has_session and _already_redispatched:
                    _second_strike.add(_r[0])
                # 下游按 4 元组解包；把「无会话」标记塞进第 4 位之外的 map
                _pending_rows.append((_r[0], _r[1], _r[2], _r[3], _has_session))
            rows = _pending_rows
        # 先按「执行流正常收尾」收敛：这些任务不需要等自报，直接 completed
        for _etid in _ended:
            try:
                update_task_status(_etid, "completed", exit_code=0,
                                   errors="[STREAM_ENDED_OK] 执行流已正常收尾（end_turn）但自报丢失，按完成收敛",
                                   completed_at=_now, cascade_trigger="sweeper")
                marked += 1
                log.info(f"sweeper: task {_etid} stream ended normally -> completed (self-report was lost)")
            except Exception as _ee:
                log.warning(f"sweeper: converge ended task {_etid} failed: {_ee}")
        # 自报已在、stream_end 丢失、执行流已静默超活跃窗 → 按自报结论收敛（不动 result_text）
        for _rtid in _self_reported_only:
            try:
                update_task_status(_rtid, "completed", exit_code=0,
                                   errors=json.dumps([_reason_self_reported], ensure_ascii=False),
                                   completed_at=_now, cascade_trigger="sweeper")
                marked += 1
                log.info(f"sweeper: task {_rtid} self-reported, stream_end missing "
                         f"-> completed (stream silent > {_PENDING_STREAM_ACTIVE_WINDOW_SECONDS}s)")
            except Exception as _re:
                log.warning(f"sweeper: converge self-reported task {_rtid} failed: {_re}")
        rows = [r for r in rows
                if r[0] not in set(_ended) and r[0] not in set(_self_reported_only)]
        _reasons = {
            # Issue #3635：无会话任务优先 no_session/重派文案——即使已挂满完整自报
            # 窗口（_full_window_expired），排障也应指向「无会话」而非「worker 未自报」。
            _r[0]: (
                _reason if _r[4] else (
                    _reason_no_session_after_redispatch if _r[0] in _second_strike
                    else _reason_no_session)
            )
            for _r in rows
        }
        for tid, evt_seq, _rt_id, _ps, _hs in rows:
            _why = _reasons.get(tid, _reason)
            try:
                update_task_status(tid, "timeout_failed", exit_code=-1,
                                   errors=json.dumps([_why], ensure_ascii=False),
                                   completed_at=_now,
                                   # Issue #1938：补偿归因（sweeper 超时兜底）
                                   cascade_trigger="sweeper")
                if evt_seq:
                    try:
                        from src.domains.runtime.agents.failure_info import build_failure_info
                        from src.domains.runtime.engine.finish_reason import (
                            FINISH_TIMEOUT,
                        )
                        _fi = build_failure_info(
                            error_type="TimeoutError", phase="timeout",
                            message=_why, exit_code=-1)
                        # Issue #4902：超时截断必须显式落终态语义，不得靠
                        # exit_code/-1 之外的字段缺失让读取侧误判为 completed。
                        _fi.update({"finish_reason": FINISH_TIMEOUT, "terminal": True,
                                    "stalled": False})
                        update_event_complete(
                            evt_seq, "failed", exit_code=-1,
                            completed_at=_now, result=_why[:200],
                            failure_info=_fi)
                    except Exception as _ee:
                        log.warning(f"pending timeout: event sync failed seq={evt_seq}: {_ee}")
                    try:
                        _update_execution_result(evt_seq, "failed", error=_reason)
                    except Exception as _ee2:
                        log.warning(f"pending timeout: autopilot sync failed exec={evt_seq}: {_ee2}")
                log.info(f"pending_self_report timeout: task {tid} -> timeout_failed")
                marked += 1
            except Exception as e:
                log.warning(f"pending timeout: mark timeout_failed failed for task {tid}: {e}")
        if _redispatched:
            # Issue #4933：自动重派后强制轮换任务级 tk_——重派进程不得继承旧/已失效
            # 的 session token（否则 a2a/自报持续 Invalid or expired）。
            for _rtid_task in _redispatched:
                try:
                    from src.domains.runtime.engine.service import sync_task_session_token
                    _new_tk = sync_task_session_token(_rtid_task, force=True)
                    if not _new_tk:
                        log.warning(f"sweeper: no-session redispatch token reissue "
                                    f"returned empty for task {_rtid_task}")
                except Exception as _tke:  # noqa: BLE001 - 换发失败不阻断判死主流程
                    log.warning(f"sweeper: no-session redispatch token reissue failed "
                                f"for task {_rtid_task}: {_tke}")
            log.info(f"sweeper: redispatched {len(_redispatched)} no-session task(s) once "
                     f"(Issue #3635): {', '.join(_redispatched)}")
        return marked
    except Exception as e:
        log.warning(f"sweep pending_self_report timeouts failed: {e}")
        return 0


REQUEUE_WORKSPACE_NOT_READY_CODE = "REQUEUE_WORKSPACE_NOT_READY"


_SKILL_FALLBACK_MARKER = ".grape_skill_fallback.json"


def _read_skill_fallback(skill_root: str, skill_name: str) -> str:
    """读取「已声明 fallback」标记（Issue #5161 QA R2 低项）。

    物化声明 fallback 后把映射原子写入 `.skills/.grape_skill_fallback.json`，
    下次预检即使任务行不带 fallback 信息，也不会把已达成的 fallback 工位判成
    未就绪而每轮重复物化。
    """
    if not skill_root or not skill_name:
        return ""
    try:
        import json as _json
        with open(os.path.join(skill_root, _SKILL_FALLBACK_MARKER),
                  "r", encoding="utf-8") as f:
            data = _json.load(f)
        if isinstance(data, dict):
            return str(data.get(skill_name) or "").strip()
    except Exception:
        return ""
    return ""


def _write_skill_fallback(skill_root: str, skill_name: str, fallback_name: str) -> None:
    """原子登记本次物化声明的 fallback 技能名（bound → fallback）。"""
    if not (skill_root and skill_name and fallback_name):
        return
    try:
        import json as _json
        os.makedirs(skill_root, exist_ok=True)
        path = os.path.join(skill_root, _SKILL_FALLBACK_MARKER)
        data = {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = _json.load(f)
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        data[skill_name] = fallback_name
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001 - 标记写入失败只影响跳过优化，不阻断预检
        log.warning(f"no_progress: requeue preflight fallback marker write failed: {e}")


def _skill_materialized_ready(skill_root: str, skill_name: str,
                              fallback_name: str = "") -> bool:
    """技能是否已物化就绪（就绪即跳过，防重复物化/双重覆盖）。

    Issue #5161（QA 复审 S1）：只接受**绑定技能名**或**本次物化声明的替身技能名**
    （`materialize_skill_with_fallback` 返回的 `skill_name`，如按 agent_type 回退的
    官方检查器）。绝不能以「`.skills/` 下任意子目录含 SKILL.md」兜底——否则绑定技能
    实际缺失、目录里只剩异名/stale 技能时会被误判就绪而跳过物化，重排实例继续降级。
    Issue #5161（QA R2）：任务行不携带 fallback 时，从工位标记读取上次声明的 fallback，
    避免对 fallback 工位每轮重物化。
    """
    if not (skill_name or "").strip():
        return True
    if not os.path.isdir(skill_root):
        return False
    if os.path.isfile(os.path.join(skill_root, skill_name, "SKILL.md")):
        return True
    _fb = (fallback_name or "").strip() or _read_skill_fallback(skill_root, skill_name)
    if _fb and os.path.isfile(os.path.join(skill_root, _fb, "SKILL.md")):
        return True
    return False


def _assert_requeue_workspace_ready(ws: str, *, is_git: bool, skill_root: str,
                                    skill_name: str, base: str = "",
                                    skill_fallback: str = "") -> list:
    """重排拉起前的「工作区/技能就绪」目录存在性断言（Issue #5161）。

    返回缺失项列表（空 = 就绪）。AGENTS.md 只在该仓库 HEAD 存在 AGENTS.md 时才要求
    工作区里也必须存在——避免对没有该文件的仓库误报。生产共享基线是 bare 仓，
    ``base/AGENTS.md`` 文件不存在，必须判对象库 ``HEAD:AGENTS.md``（QA R2）。
    """
    missing = []
    if not os.path.isdir(ws or ""):
        missing.append("cwd")
    if is_git:
        if not os.path.exists(os.path.join(ws or "", ".git")):
            missing.append("worktree_gitdir")
        if base and not os.path.isfile(os.path.join(ws or "", "AGENTS.md")):
            try:
                from src.domains.runtime.engine import repogit as _rg_agents
                _base_has_agents = _rg_agents.read_agents_md(base) is not None
            except Exception:
                _base_has_agents = False
            if _base_has_agents:
                missing.append("AGENTS.md")
    if (skill_name or "").strip() and not _skill_materialized_ready(
            skill_root, skill_name, fallback_name=skill_fallback):
        missing.append(".skills/" + skill_name)
    return missing


def _requeue_task_token(repo_key: str, task_id: str) -> str:
    """重排预检取建树凭据（失败返回空，由建树/凭据归因兜底）。"""
    try:
        from src.domains.mgmt.public import task_token
        return task_token({"repo_key": repo_key, "id": task_id}) or ""
    except Exception as e:  # noqa: BLE001 - 凭据解析失败不阻断预检（建树会显式失败）
        log.warning(f"no_progress: requeue preflight token resolve failed: {e}")
        return ""


def _requeue_workspace_preflight(*, task_id: str, repo_key: str, agent_type: str,
                                 issue_id: str, skill: str = "", skill_id: int = 0,
                                 skill_files: str = "", cwd: str = "",
                                 env_extra: str = "", exec_mode: str = "") -> dict:
    """Issue #5161：重排拉起执行实例前重建工作区（cwd/AGENTS.md）并重新物化绑定技能。

    复用既有入口（不另起一套）：
    - 工作区/AGENTS.md ← `repogit.ensure_issue_worktree`（与 direct/worker 同源建树，
      检出即包含仓库 AGENTS.md）；
    - `.skills` ← `event_pipeline._materialize_direct_workdir`（与 direct 端同源物化）。

    语义：
    - **就绪即跳过**：cwd/.git/.skills 均就绪时不重复建树/物化（防双重覆盖）；
    - **不破坏活工位**：工作区已存在时只补 `.skills`，不 rebuild worktree（旧执行仍可能
      在使用该目录，避免重建清空现场）；
    - **远端执行不在调度宿主重建**（QA R2）：部署未共享卷，worker 用 `_remap_cwd`
      映射到各自 home；对 `exec_mode=queue_remote` 直接返回 deferred，由 worker
      `_execute_task_impl` 在 claim 侧建树/物化并补 AGENTS.md（同源 helper），
      避免在调度宿主准备一个远端 claim 根本用不到的工位；
    - **共享基线缺失时延期**：无法在不拉网的前提下重建时返回 deferred，交给执行期
      （worker/direct）照常建树，预检不阻塞调度；
    - **失败显式告警**：返回 not_ready + 结构化诊断，不静默降级。

    Returns: {"status": ready|rebuilt|deferred|skipped|not_ready, "cwd", "detail", "missing"}
    """
    import json as _json

    out = {"status": "skipped", "cwd": cwd or "", "detail": "", "missing": []}
    try:
        from src.domains.runtime.engine import repogit
        # 远端 claim 的环境准备在执行侧（worker），调度宿主目录不共享（QA R2）。
        if (exec_mode or "").strip() == "queue_remote":
            out.update(status="deferred", cwd=cwd or "",
                       detail="remote runtime: workspace rebuild deferred to claim/execution side")
            return out
        _num = 0
        try:
            _num = repogit.issue_num_from(issue_id or "")
        except Exception:
            _num = 0
        try:
            _is_git = bool(_num and repogit.is_git_agent(agent_type or ""))
        except Exception:
            _is_git = False
        # 只处理 git agent 的 Issue 级任务（其余由执行期负责，避免在调度线程做无关 IO）
        if not _is_git:
            out["detail"] = "not a git issue task; execution path prepares workspace"
            return out
        env = {}
        try:
            if env_extra:
                # agent_tasks.env_extra 落库为 enc:v1 信封（#2423）；直接 json.loads
                # 会解信封失败退化为 {}，导致 PR_NUMBER/GRAPE_REVIEW_HEAD_* 丢失、
                # requeue 重建不进 PR 维度（#6038 QA）。与 agent.py 同口径先解密。
                from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
                env = decrypt_env_extra(env_extra, task_id=task_id,
                                        agent_type=agent_type) or {}
        except Exception as _env_e:
            log.warning(f"no_progress: requeue preflight env_extra decrypt failed "
                        f"task={task_id}: {_env_e}")
            env = {}
        _pr = str(env.get("PR_NUMBER") or env.get("pr_number") or "")
        ws = (cwd or "").strip()
        if not ws:
            try:
                from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir
                ws = get_agent_workdir(repo_key, agent_type, issue_id or "", _pr)
            except Exception as _gaw_e:
                log.warning(f"no_progress: requeue preflight cwd resolve failed: {_gaw_e}")
                ws = ""
        out["cwd"] = ws
        if not ws:
            out.update(status="not_ready", detail="cwd unresolved")
            return out
        try:
            base = repogit.repo_base_dir(repo_key)
        except Exception:
            base = ""
        skill_root = os.path.join(ws, ".skills")
        # 就绪即跳过（不重复建树/物化）；技能只认绑定名（异名/stale 缓存不得冒充就绪）
        if not _assert_requeue_workspace_ready(
                ws, is_git=_is_git, skill_root=skill_root, skill_name=skill,
                base=base):
            out["status"] = "ready"
            out["detail"] = "workspace and skill already ready; skip"
            return out
        # 共享基线缺失 → 不在调度线程拉网，延期到执行期 rebuild
        if not base or not os.path.isdir(base):
            out["status"] = "deferred"
            out["detail"] = "repo base absent; defer rebuild to execution path"
            return out
        # 1) 工作区：缺失才重建，已存在的活工位不重建（避免破坏仍可能被旧执行使用的目录）
        _rebuilt = False
        if not (os.path.isdir(ws) and os.path.exists(os.path.join(ws, ".git"))):
            _token = _requeue_task_token(repo_key, task_id)
            _delivery_info: dict = {}
            # Issue #6038：重建 PR 维度 coding 工位时同样带上被审 PR head，保证
            # 就绪后 HEAD == PR head.sha（只看 PR_NUMBER 会重建在基线 tip 上）。
            _delivery_ctx = bool(repogit.is_inspector_agent(agent_type)
                                 or agent_type == "coding")
            _wt = repogit.ensure_issue_worktree(
                repo_key, agent_type, _num, token=_token,
                work_branch=env.get("GRAPE_WORK_BRANCH", "") or env.get("WORK_BRANCH", ""),
                task_id=task_id, pr_number=_pr,
delivery_info=_delivery_info if _delivery_ctx else None,
                delivery_sha=(env.get("GRAPE_REVIEW_HEAD_SHA") or "").strip()
                if (_delivery_ctx or _pr) else "",
                delivery_ref=(env.get("GRAPE_REVIEW_HEAD_REF") or "").strip()
                if (_delivery_ctx or _pr) else "",
                author_pr_head=bool(agent_type == "coding" and _pr))
            if not _wt:
                out.update(status="not_ready", detail="ensure_issue_worktree returned no workspace")
                return out
            ws = _wt
            out["cwd"] = ws
            skill_root = os.path.join(ws, ".skills")
            _rebuilt = True
        else:
            try:
                os.makedirs(ws, exist_ok=True)
            except Exception as _me:
                out.update(status="not_ready", detail=f"cwd mkdir failed: {_me}")
                return out
        # 1b) 活工位缺 AGENTS.md：从对象库 HEAD:AGENTS.md 补回（bare 基线没有工作树文件，
        #     不能按 base/AGENTS.md 判存在，Issue #5161 QA R2）。与执行侧共用 helper。
        _agents = repogit.ensure_agents_md_present(ws, source_dirs=(base,))
        if _agents.get("restored"):
            _rebuilt = True
            log.info(f"no_progress: requeue preflight restored AGENTS.md for task {task_id} "
                     f"(source={_agents.get('source') or '-'})")
        elif _agents.get("base_has") and not _agents.get("present"):
            out.update(status="not_ready", missing=["AGENTS.md"],
                       detail=_agents.get("detail") or "AGENTS.md restore failed")
            return out
        # 2) 重新物化绑定技能（复用 direct 端同源物化入口；绑定名已就绪则跳过）
        _fallback_name = ""
        if (skill or "").strip() and not _skill_materialized_ready(skill_root, skill):
            evt = {"issue_id": issue_id or "", "_skill_id": int(skill_id or 0)}
            # Issue #6233：requeue 预检自建 evt 也要带上技能来源，否则一致性校验
            # 的 source 回退 bound，覆盖 context_named/explicit 标注。来源随
            # event_pipeline 落库到任务 env（GRAPE_SKILL_ORIGIN）。
            _skill_origin = str(env.get("GRAPE_SKILL_ORIGIN") or "").strip()
            if _skill_origin:
                evt["_skill_origin"] = _skill_origin
            try:
                _sf = _json.loads(skill_files or "{}")
                for _sn, _files in (_sf or {}).items():
                    if isinstance(_files, dict) and "__obs_key__" in _files:
                        evt["_skill_obs_key"] = _files["__obs_key__"]
                        break
            except Exception:
                pass
            try:
                from src.domains.runtime.pipeline.event_pipeline import (
                    _materialize_direct_workdir)
                _materialize_direct_workdir(
                    ws, repo_key, agent_type, skill, evt, issue_id or "", "",
                    engine_name="")
            except Exception as _mat_e:
                out.update(status="not_ready", missing=[".skills/" + skill],
                           detail=f"skill materialize failed: {_mat_e}")
                return out
            # 物化入口不抛异常，真实结果在 evt["_skill_materialize"]——必须消费，不能丢。
            _mat = evt.get("_skill_materialize") or {}
            _mat_status = str(_mat.get("status") or "")
            out["skill_materialize_status"] = _mat_status or "unknown"
            if _mat_status == "fallback" and _mat.get("skill_name"):
                _fallback_name = str(_mat["skill_name"])
                # 登记 fallback，下一次预检据此判就绪，不再重复物化（QA R2 低项）。
                _write_skill_fallback(skill_root, skill, _fallback_name)
            elif _mat_status == "degraded":
                out.update(status="not_ready", missing=[".skills/" + skill],
                           detail=("skill materialize degraded: "
                                   f"{_mat.get('detail') or 'binding skill unavailable'}"))
                return out
            _rebuilt = True
            # 2b) 与 direct/worker 同口径的一致性门禁：只接受绑定名/声明 fallback 名；
            # 本地只剩异名/stale 缓存 → ok=False（拒绝静默跑错技能）。
            try:
                from src.domains.runtime.engine.skill_materialize import (
                    verify_skill_execution_consistency)
                _sv = verify_skill_execution_consistency(
                    skill, skill_root,
                    skill_fallback=({"skill_name": _fallback_name} if _fallback_name else None),
                    taskbook_check=(_mat.get("taskbook") or None),
                    skill_origin=str((evt or {}).get("_skill_origin") or ""))
                out["skill_source"] = _sv.get("source") or ""
                if not _sv.get("ok"):
                    out.update(status="not_ready", missing=[".skills/" + skill],
                               detail=f"skill consistency rejected: {_sv.get('reason') or ''}")
                    return out
            except Exception as _sv_e:
                log.warning(f"no_progress: requeue preflight skill consistency "
                            f"verify failed task {task_id}: {_sv_e}")
        # 3) 就绪断言（目录存在性；accept declared fallback name）
        missing = _assert_requeue_workspace_ready(
            ws, is_git=_is_git, skill_root=skill_root, skill_name=skill, base=base,
            skill_fallback=_fallback_name)
        if missing:
            out.update(status="not_ready", missing=missing,
                       detail="workspace/skill not ready: " + ", ".join(missing))
            return out
        out.update(status="rebuilt" if _rebuilt else "ready",
                   cwd=ws, detail="workspace/skill rebuilt before requeue claim")
        return out
    except Exception as e:  # noqa: BLE001 - 预检失败必须显式告警，不静默
        out.update(status="not_ready", detail=f"preflight exception: {e}")
        return out


def _record_requeue_preflight(task_id: str, result: dict) -> None:
    """重排预检结果落审计：失败写显式告警 + 结构化诊断（不静默降级）。"""
    _status = (result or {}).get("status") or "skipped"
    if _status not in ("not_ready",):
        if _status in ("rebuilt", "deferred"):
            log.info(f"no_progress: requeue preflight task {task_id} status={_status} "
                     f"cwd={(result or {}).get('cwd') or '-'} "
                     f"detail={(result or {}).get('detail') or '-'}")
        return
    log.warning(f"no_progress: requeue preflight task {task_id} "
                f"code={REQUEUE_WORKSPACE_NOT_READY_CODE} "
                f"cwd={(result or {}).get('cwd') or '-'} "
                f"missing={','.join((result or {}).get('missing') or []) or '-'} "
                f"detail={(result or {}).get('detail') or '-'}")
    try:
        from src.domains.runtime.engine.transient_retry import _append_task_error
        _append_task_error(task_id, {
            "error_code": REQUEUE_WORKSPACE_NOT_READY_CODE,
            "task_id": task_id,
            "cwd": (result or {}).get("cwd") or "",
            "missing": (result or {}).get("missing") or [],
            "detail": ((result or {}).get("detail") or "")[:300],
            "note": "workspace/skill not ready before requeue claim; explicit warning",
        })
    except Exception as e:  # noqa: BLE001 - 审计写入失败不得影响回炉结果
        log.warning(f"no_progress: record requeue preflight failed task {task_id}: {e}")


def _peek_requeue_row(task_id, started_at):
    """Issue #5161：锁内只读快照当前 running 任务行（供锁外预检取任务视图）。

    不写库、不占锁做 IO：预检所需字段先在此读出，随后锁外重建工作区/技能，
    最后再进入回炉事务做乐观条件更新。
    """
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT event_seq, errors, runtime_id, pool_tag, pool_agent_type, agent_type, "
            "repo_key, issue_id, skill, skill_id, skill_files, cwd, env_extra "
            "FROM agent_tasks WHERE id=? AND status='running' "
            "AND (started_at=? OR (started_at IS NULL AND ? IS NULL))",
            (task_id, started_at, started_at)).fetchone()
        db.commit()
    return row


def _last_runtime_id_from_errors(errs) -> int:
    """Issue #4846：从 errors 诊断槽解析「最后执行引擎」（last_runtime_id 键）。

    `_requeue_no_progress` 归零 runtime_id 前把原值写入该键；重派后未被再认领时
    该值是任务唯一可靠的引擎归属（收口回填与失败指标上报都从这取）。
    """
    for e in reversed(errs or []):
        if isinstance(e, dict):
            v = e.get("last_runtime_id")
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
            if v > 0:
                return v
    return 0


def _requeue_no_progress(task_id, started_at, diagnostic, exec_mode: str = "") -> bool:
    """Issue #2793：原子回炉一次假死任务（仅当仍是同一 running 执行）。

    对齐 transient_retry._do_requeue 的重派复位惯例（service.py 实测教训）：
    归零 runtime_id 后必须回填 pool_tag/pool_agent_type，否则池匹配不命中、
    定向 claim 失配 → 任务永久 queued；同时 attempts+1、复位 stream_ended/
    self_reported/exit_code/result_text，避免旧执行信号污染新一轮。

    - `started_at=?` 条件更新 = 乐观并发：worker 在此期间已自报终态/已被其它路径
      回收时 rowcount=0，不覆盖终态（防新旧执行同时写终态）；
    - 置 started_at=NULL 即「旧执行 superseded」——started_at 是 worker run_token，
      旧实例迟到上报会被 validate_run_token 判 stale 拒收；
    - 释放 busy slot、事件同步回 pending，诊断写入 errors（NO_PROGRESS_REQUEUE）。
    - Issue #5161：工作区/技能预检先于置 queued/pending 完成（锁内只读快照 → 锁外
      建树/物化 → 回炉事务），事件提交后才可被 claim，保证「拉起前」工作区已就绪。
    """
    from src.domains.runtime.engine.transient_retry import (
        TASK_ERROR_SLOTS, parse_task_errors,
    )
    try:
        from src.domains.runtime.engine.service import release_busy_slot
    except Exception:
        release_busy_slot = None
    # Issue #5006：重派前对 repo_base 做完整性检查，**仅损坏时**清理，避免下一轮
    # clone 命中半成品目录；有效缓存保持不动（远端 worker 本地无该目录时自然 no-op）。
    try:
        with db_lock:
            _rk_row = db.cursor().execute(
                "SELECT repo_key FROM agent_tasks "
                "WHERE id=? AND status='running' AND started_at=?",
                (task_id, started_at)).fetchone()
        _repo_key = (_rk_row[0] if _rk_row else "") or ""
        if _repo_key:
            from src.domains.runtime.engine import repogit as _repogit_heal
            _heal = _repogit_heal.heal_repo_base_for_requeue(_repo_key)
            if _heal.get("action") in ("cleaned", "cleanup_failed"):
                log.warning(f"no_progress: repo_base check task={task_id} "
                            f"repo={_repo_key} action={_heal.get('action')} "
                            f"reason={((_heal.get('info') or {}).get('reason') or '-')}")
    except Exception as _he:
        log.warning(f"no_progress: repo_base check before requeue failed task={task_id}: {_he}")
    try:
        # Issue #5161（QA 复审 M2）：预检必须先于「置 queued/事件 pending」，否则
        # 多进程下 pending 事件提交瞬间即可被其它 runtime/worker claim，预检与 claim
        # 并发，「拉起前重建」无原子保证。这里先锁内只读快照任务视图，锁外完成
        # 建树/物化，再进入回炉事务——提交后事件才可被 claim，此时工作区已就绪。
        _snapshot = _peek_requeue_row(task_id, started_at)
        if not _snapshot:
            return False
        # Issue #5273：回炉闸门（CAS 复核：仍是同一 running 执行代次）先于终止——回炉被
        # 跳过时不得 abort active 接管 / bump generation / 广播 terminated。确认后终止旧实例，
        # 仍必须早于 #5161 工作区预检/回炉事务（保持「终止 → 重建 → 回炉」顺序），
        # 否则重建期间旧实例仍持权可写。异常不阻断重派主路径。
        _gate = _peek_requeue_row(task_id, started_at)
        if not _gate:
            return False
        from src.domains.runtime.engine.takeover import terminate_for_requeue_safe
        terminate_for_requeue_safe(task_id, reason="no_progress_requeue",
                                   actor="scheduler/no_progress",
                                   expected_started_at=started_at)
        (_p_evt_seq, _p_errors, _p_rt_id, _p_pool_tag, _p_pool_agent_type, _p_agent_type,
         _p_repo_key, _p_issue_id, _p_skill, _p_skill_id, _p_skill_files, _p_cwd,
         _p_env_extra) = _snapshot
        _pf = _requeue_workspace_preflight(
            task_id=task_id, repo_key=_p_repo_key or "",
            agent_type=_p_agent_type or "", issue_id=_p_issue_id or "",
            skill=_p_skill or "", skill_id=_p_skill_id or 0,
            skill_files=_p_skill_files or "", cwd=_p_cwd or "",
            env_extra=_p_env_extra or "", exec_mode=exec_mode or "")
        _record_requeue_preflight(task_id, _pf)
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT event_seq, errors, runtime_id, pool_tag, pool_agent_type, agent_type, "
                "repo_key, issue_id, skill, skill_id, skill_files, cwd, env_extra "
                "FROM agent_tasks WHERE id=? AND status='running' "
                "AND (started_at=? OR (started_at IS NULL AND ? IS NULL))",
                (task_id, started_at, started_at)).fetchone()
            if not row:
                db.commit()
                return False
            (_evt_seq, _errors, _rt_id, _pool_tag, _pool_agent_type, _agent_type,
             _repo_key, _issue_id, _skill, _skill_id, _skill_files, _cwd,
             _env_extra) = row
            errs = parse_task_errors(_errors)
            # Issue #4846：归零 runtime_id 前保留「最后执行引擎」到 errors 诊断槽
            # （last_runtime_id 键）——重派复位惯例不变（避免旧执行信号污染），
            # 但重派后未被再认领、sweeper 收口时，凭据/设备聚合与失败指标仍可
            # 按该引擎归属，任务不再从统计口径中消失。原值为 0（从未被认领）时
            # 沿用前一轮诊断槽里的旧值，多轮重派不丢归属。
            _rq_entry = dict(diagnostic)
            _rq_entry["last_runtime_id"] = int(_rt_id or 0) or _last_runtime_id_from_errors(errs)
            errs.append(_rq_entry)
            _tag = _pool_tag or (_agent_type or "")
            _pool_type = _pool_agent_type or (_agent_type or "")
            # Issue #3635：回炉到 queued 同步刷新 900s 硬窗口计时基线。
            _qbs_sql, _qbs_param = _queued_baseline_set_fragment()
            c.execute(
                "UPDATE agent_tasks SET status='queued', started_at=NULL, runtime_id=0, "
                "attempts=COALESCE(attempts,0)+1, stream_ended=0, self_reported=0, "
                "exit_code=NULL, result_text='', pool_tag=?, pool_agent_type=?, "
                "created_at=?, errors=?"
                f"{_qbs_sql} "
                "WHERE id=? AND status='running' "
                "AND (started_at=? OR (started_at IS NULL AND ? IS NULL))",
                (_tag, _pool_type, datetime.now(timezone.utc).isoformat(),
                 json.dumps(errs[-TASK_ERROR_SLOTS:], ensure_ascii=False))
                + _qbs_param
                + (task_id, started_at, started_at))
            if c.rowcount <= 0:
                db.commit()
                return False
            if _rt_id and release_busy_slot:
                try:
                    release_busy_slot(_rt_id, cursor=c)
                except Exception as _re:
                    log.warning(f"no_progress: release_busy_slot {_rt_id} failed: {_re}")
            if _evt_seq:
                try:
                    c.execute(
                        "UPDATE events SET status='pending', result=? "
                        "WHERE seq=? AND status IN ('running','pending')",
                        ("NO_PROGRESS_REQUEUE: 无进展假死，已自动重派一次"
                         f"（静默 {diagnostic.get('silent_sec')}s / 阈值 {diagnostic.get('threshold')}s）",
                         _evt_seq))
                except Exception as _ee:
                    log.warning(f"no_progress: sync event pending failed seq={_evt_seq}: {_ee}")
            db.commit()
        return True
    except Exception as e:
        log.warning(f"no_progress: requeue task {task_id} failed: {e}")
        return False


# Issue #3741：exec 已终态但 agent_task 仍活跃的反向残留 sweep 宽限（秒）。
# 正常链路里 exec 终态与任务终态几乎同时写入；留 60s 给轮询/完成回写收敛，
# 超时仍未收敛才判定为僵尸残留。
TERMINAL_EXEC_REVERSE_GRACE_SECONDS = int(
    os.environ.get("TERMINAL_EXEC_REVERSE_GRACE_SECONDS", "60"))

# 仍处于「可继续执行/等待上报」的任务状态——这些状态下才会被终止。
_STUCK_ACTIVE_STATUSES = ("queued", "dispatched", "running", "pending_self_report")

# Issue #3741（PR #2160 复审 Required）：判定「exec 与任务当前执行是否同一轮」的时间容差。
# agent_tasks.started_at 是 claim 时刻、autopilot_executions.started_at 是派发时刻，
# 同一轮两者本就相差数秒且不相等；容差只用来吸收这两个时钟的落库间隔，不用于放宽
# 「重派后新执行」的识别（重派/重新 claim 相隔至少一个 no_progress 阈值，远大于 5s）。
_ROUND_CLOCK_TOLERANCE_SECONDS = 5.0


def _exec_and_task_same_round(exec_started_at, exec_terminal_at, task_started_at) -> bool:
    """Issue #3741：exec 与其关联任务的「当前执行」是否属于同一轮。

    `agent_task_id` 与 `autopilot_executions` 是 1:N：`_requeue_no_progress` 把同一个 task
    置 queued/started_at=NULL 后会被重新 claim，旧 exec 的终态不能用来终止新一轮执行。
    判据（时间区间包含，而非相等——两者时间戳语义不同，见上方常量注释）：

    - `task_started_at` 为空：queued/尚未 claim → 无本轮执行身份，返回 False；
    - 任务 claim 时刻早于 exec 派发时刻（超出容差）→ 属于更早的执行，返回 False；
    - 任务 claim 时刻晚于 exec 终态时刻（超出容差）→ 旧 exec 结束后才开始的重新 claim，
      属于新一轮，返回 False；
    - 其余（落在 [exec.started_at, exec.terminal_at] 内）→ 同一轮，返回 True。

    时间不可解析时保守返回 False（宁可下一轮再判，也不误杀）。
    """
    _task = _parse_iso_aware(task_started_at)
    if _task is None:
        return False
    _begin = _parse_iso_aware(exec_started_at)
    if _begin is None:
        return False
    _tol = timedelta(seconds=_ROUND_CLOCK_TOLERANCE_SECONDS)
    if _task < _begin - _tol:
        return False
    _end = _parse_iso_aware(exec_terminal_at)
    if _end is not None and _task > _end + _tol:
        return False
    return True


def _terminate_stuck_agent_task(task_id, reason: str, *, status: str = "failed",
                                error_code: str = "", cascade_trigger: str = "sweeper",
                                cancel_origin: str = "", expected_started_at: str = "") -> bool:
    """Issue #3741：把仍活跃的 agent_task 收口为终态（failed/cancelled）。

    收敛口径与 `terminate_active_agents` 一致：`update_task_status` 内部负责
    释放 busy 槽（TASK_TERMINAL_STATUSES + runtime_id>0）、事件级联终态与会话 token 失效；
    这里只补一条带 error_code 的结构化诊断，让「为什么被终止」在任务详情/exec cause 可查。

    乐观条件（PR #2160 审查 ⑤，与 plan.md「风险与回滚」一致）：
    - 状态面：只有 queued/dispatched/running/pending_self_report 才动，已终态返回 False，
      避免覆盖 worker 真实自报结果（终态幂等由 update_task_status 再次兜底）；
    - 执行面：`started_at` 也必须仍是本次观察到的那个执行——终态写入带上
      `expect_started_at=?`，重派（复位 started_at）后条件不成立 → 放弃写入并返回 False。
    REMOTE 任务终止后，worker 侧 sid watchdog 会在 ≤60s 内发现服务端终态并杀掉引擎进程。
    """
    from src.domains.runtime.engine.transient_retry import (
        TASK_ERROR_SLOTS, parse_task_errors,
    )
    try:
        from src.domains.runtime.engine.service import update_task_status
    except Exception as e:
        log.warning(f"terminate_stuck: import update_task_status failed: {e}")
        return False
    _tid = str(task_id)
    try:
        with db_lock:
            row = db.cursor().execute(
                "SELECT status, errors, started_at FROM agent_tasks WHERE id=?",
                (_tid,)).fetchone()
    except Exception as e:
        log.warning(f"terminate_stuck: read task {_tid} failed: {e}")
        return False
    if not row:
        return False
    _cur_status, _raw_errors, _cur_started_at = row
    if (_cur_status or "") not in _STUCK_ACTIVE_STATUSES:
        return False
    if expected_started_at and str(_cur_started_at or "") != str(expected_started_at):
        log.info(f"terminate_stuck: task {_tid} execution changed "
                 f"(started_at {expected_started_at} -> {_cur_started_at}), skip")
        return False
    errs = parse_task_errors(_raw_errors)
    errs.append({
        "error_code": error_code or "TASK_TERMINATED_STUCK",
        "task_id": _tid,
        "previous_status": _cur_status,
        "reason": reason,
    })
    try:
        update_task_status(
            _tid, status, exit_code=-1,
            completed_at=datetime.now(timezone.utc).isoformat(),
            errors=json.dumps(errs[-TASK_ERROR_SLOTS:], ensure_ascii=False),
            cascade_trigger=cascade_trigger,
            cancel_origin=cancel_origin,
            expect_started_at=_cur_started_at)
    except Exception as e:
        log.warning(f"terminate_stuck: finalize task {_tid} failed: {e}")
        return False
    # 并发确认：读取活跃到调用终态之间 worker 可能已自报 completed，update_task_status
    # 的终态幂等会跳过 → 此时不得报告「已终止」（否则调用方会误同步 exec/打点）。
    try:
        with db_lock:
            _after = db.cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (_tid,)).fetchone()
    except Exception:
        return False
    return bool(_after and (_after[0] or "") == status)


def _fail_exec_for_agent_task(task_id, error: str, error_code: str = "") -> int:
    """Issue #3741：按 agent_task_id 反查仍在运行/dispatched 的 autopilot exec 并收口 failed。

    无进展收口发生在巡检线程，轮询协程可能还停在 running；把 exec 一并收口，
    避免 exec 侧再等 3600s 才失败（报告中的「failed 但仍在跑」反向残留）。
    """
    _tid = str(task_id)
    try:
        with _rt_cursor_for("runtime") as c:
            rows = c.execute(
                "SELECT id FROM autopilot_executions "
                "WHERE agent_task_id=? AND status IN ('running', 'dispatched') "
                "ORDER BY id DESC LIMIT 5", (_tid,)).fetchall()
    except Exception as e:
        log.warning(f"no_progress: reverse lookup exec for task {_tid} failed: {e}")
        return 0
    marked = 0
    for (_eid,) in rows or []:
        try:
            _update_execution_result(_eid, "failed", error=error, error_code=error_code)
            _notify_subscribers(_exec_task_id(_eid), _eid, "failed", error[:500], {})
            marked += 1
        except Exception as e:
            log.warning(f"no_progress: mark exec {_eid} failed for task {_tid} failed: {e}")
    return marked


def _finalize_no_progress(task_id, started_at, diagnostic) -> bool:
    """Issue #3741：重派上限耗尽后把无进展任务收口为 failed（不再无限留 running）。

    与 `_requeue_no_progress` 共用乐观并发条件（status='running' AND started_at=?），
    保证只收口「本轮观察到的那个执行」；rowcount=0 表示执行已被 worker 自报/被其它
    路径收口，直接放弃，不覆盖真实终态。

    收口顺序：先写任务终态（update_task_status 内释放 busy 槽 + 事件级联），再同步
    autopilot exec——exec 的终态幂等不会阻断任务侧资源释放。
    """
    from src.domains.runtime.engine.transient_retry import (
        TASK_ERROR_SLOTS, parse_task_errors,
    )
    try:
        from src.domains.runtime.engine.service import update_task_status
    except Exception as e:
        log.warning(f"no_progress: import update_task_status failed: {e}")
        return False
    try:
        with db_lock:
            row = db.cursor().execute(
                "SELECT errors, runtime_id FROM agent_tasks "
                "WHERE id=? AND status='running' "
                "AND (started_at=? OR (started_at IS NULL AND ? IS NULL))",
                (task_id, started_at, started_at)).fetchone()
            if not row:
                return False
            _raw_errors, _runtime_id = row
            errs = parse_task_errors(_raw_errors)
            errs.append(dict(diagnostic))
            # Issue #4846：收口归属 = 当前 runtime_id（仍在引擎上执行时）优先，
            # 否则回退重派时保留在 errors 诊断槽的 last_runtime_id——重派归零后
            # 未被再认领的任务据此回填，凭据/设备两聚合视图可见、失败指标归因非 0。
            _last_rid = int(_runtime_id or 0) or _last_runtime_id_from_errors(errs)
    except Exception as e:
        log.warning(f"no_progress: finalize task {task_id} read failed: {e}")
        return False
    try:
        # Issue #4902：无进展收口落 stalled 终态语义；若 errors 含确定性写权限
        # 阻断证据，finish_reason 由终端推导归入 blocked_permission。
        update_task_status(
            task_id, "failed", exit_code=-1,
            completed_at=datetime.now(timezone.utc).isoformat(),
            errors=json.dumps(errs[-TASK_ERROR_SLOTS:], ensure_ascii=False),
            failure_phase="stalled",
            cascade_trigger="sweeper",
            # 与扫描条件同源的乐观条件：本轮观察到的执行（started_at）仍是当前执行才收口
            # [ghost-running] started_at 缺失的幽灵态用 IS NULL 语义匹配，传
            # `started_at=?`（None）在 SQL 里恒假，收口会静默失败、行永远留着。
            expect_started_at=(None if not str(started_at or "").strip() else started_at),
            expect_started_at_is_null=(not str(started_at or "").strip()))
    except Exception as e:
        log.warning(f"no_progress: finalize task {task_id} failed: {e}")
        return False
    # 并发确认：worker 在「读到 running」与「写终态」之间完成时，update_task_status
    # 的终态幂等会跳过 → 不得再把对应的 success exec 误改为 failed。
    try:
        with db_lock:
            _after = db.cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    except Exception:
        return False
    if not _after or (_after[0] or "") != "failed":
        return False
    if diagnostic.get("repeats"):
        _err_text = (f"NO_PROGRESS(repeated_step): tool={diagnostic.get('tool', '')} "
                     f"fingerprint={diagnostic.get('step_fingerprint', '')} "
                     f"repeats={diagnostic.get('repeats')} "
                     f"skipped={diagnostic.get('repeat_skipped', 0)} "
                     f"steps={diagnostic.get('first_seq')}-{diagnostic.get('last_seq')}")
    else:
        # 复审：文案必须与真实触发判据一致——仅心跳缺失触发时不能写 no_activity。
        _reason = str(diagnostic.get("reason") or "no_progress")
        if _reason == "heartbeat_missing":
            _err_text = (f"NO_PROGRESS(heartbeat_missing): heartbeat_age="
                         f"{diagnostic.get('heartbeat_age')}s "
                         f"stall={diagnostic.get('stall_reason', '')}")
        else:
            _err_text = (f"NO_PROGRESS({_reason}): silent {diagnostic.get('silent_sec')}s >= "
                         f"threshold {diagnostic.get('threshold')}s")
    _fail_exec_for_agent_task(task_id, _err_text, error_code="NO_PROGRESS")
    # Issue #4846：收口成功后回填「最后执行引擎」到任务行——只补 runtime_id=0
    # 的 failed 行，不改正常 claim 路径语义；update_task_status 的 busy 槽释放在
    # 终态写入时已按当时 runtime_id 完成（重派路径已在回炉时释放过槽位），这里
    # 仅为聚合读口与指标补归属。
    if _last_rid and not int(_runtime_id or 0):
        try:
            with _rt_cursor_for("runtime", write=True) as c:
                c.execute(
                    "UPDATE agent_tasks SET runtime_id=? WHERE id=? "
                    "AND status='failed' AND COALESCE(runtime_id,0)=0",
                    (_last_rid, task_id))
        except Exception as _be:
            log.warning(f"no_progress: backfill last_runtime_id task={task_id} "
                        f"rid={_last_rid} failed: {_be}")
    try:
        from src.domains.insight.public import record_task_failed
        record_task_failed(str(task_id), "autopilot", _last_rid, "no_progress")
    except Exception as _me:
        log.debug(f"no_progress: record_task_failed metric failed: {_me}")
    return True


def _record_no_progress_scan_failure(exc: Exception) -> None:
    """记录一次扫描失败：指标累加 + 连续计数，达到阈值升级 ERROR（Issue #3772）。"""
    global _NO_PROGRESS_SCAN_FAILURE_STREAK
    _NO_PROGRESS_SCAN_FAILURE_STREAK += 1
    try:
        from src.domains.insight.public import record_no_progress_scan_failure
        record_no_progress_scan_failure()
    except Exception as _me:
        # 指标上报失败不得影响扫描主流程，但要留可诊断痕迹（非静默吞噬）。
        log.debug(f"no_progress: record scan failure metric failed: {_me}")
    if _NO_PROGRESS_SCAN_FAILURE_STREAK == _NO_PROGRESS_SCAN_FAILURE_ALERT_THRESHOLD:
        log.error(
            "no_progress: scan failed %d consecutive times; NO_PROGRESS detection is down "
            "(last error: %s)", _NO_PROGRESS_SCAN_FAILURE_STREAK, exc)


def _reset_no_progress_scan_failure_streak() -> None:
    """扫描成功即清零连续失败计数。"""
    global _NO_PROGRESS_SCAN_FAILURE_STREAK
    _NO_PROGRESS_SCAN_FAILURE_STREAK = 0


def _no_progress_repeat_window(threshold, repeat_steps, explicit_window=0) -> float:
    """Issue #3741：指纹判据的参与窗口（秒）——与 `no_progress_timeout_sec` **解耦**。

    窗口原本直接复用 `no_progress_timeout_sec`（默认 600s）：115s/步的真实空转节奏下
    窗口内最多只有约 5 条连续命中，`no_progress_repeat_steps=8` 永远达不到 → 主场景
    （死循环空转）根本没被识别（PR #2160 审查 ①）。

    取值：显式窗口 > 0 → 直接采用；否则 `max(threshold, repeat_steps × 每步预算)`，
    保证「阈值要判的步数」能被窗口完整覆盖。窗口只决定往回看多远，不改变判据语义。
    """
    from src.domains.runtime.engine.task_timeout import REPEAT_STEP_BUDGET_SECONDS
    _explicit = float(explicit_window or 0)
    if _explicit > 0:
        return _explicit
    return max(float(threshold), float(repeat_steps or 0) * REPEAT_STEP_BUDGET_SECONDS)


def _no_progress_termination_enabled(task) -> bool:
    """Issue #3741：新增终止路径的放行判定（复用 #2793 的 no_progress_enabled 配置链）。

    本单新增两类「终止仍活跃任务」的路径（poll 超时收口、反向残留 sweep），它们都会
    直接杀任务 + 释放引擎槽位，必须可整体回滚：`no_progress_enabled=false`
    （任务 env > per_skill > per_repo > 顶层 > 进程 env）→ 只留诊断、不动任务，
    与 docs/issue-3741/plan.md「风险与回滚」一致。配置读取异常按默认放行。
    """
    from src.domains.runtime.engine import task_timeout as tt
    try:
        return tt.no_progress_enabled(task or {}, tt.load_timeout_config())
    except Exception:
        return True


def _task_no_progress_gate(task_id) -> bool:
    """按任务 id 解析 no_progress 终止门禁（skill/repo_key/env_extra 决定覆盖值）。"""
    task = None
    try:
        # 与同函数内 _get_exec_agent_task 一致走 runtime 游标短查询：本门禁在
        # _poll_dispatched_completion（async）里调用，不额外持有 db_lock 抢库锁。
        with _rt_cursor_for("runtime") as c:
            _r = c.execute(
                "SELECT skill, repo_key, env_extra FROM agent_tasks WHERE id=?",
                (str(task_id),)).fetchone()
        if _r:
            task = {"skill": _r[0] or "", "repo_key": _r[1] or "",
                    "env_extra": _r[2] or "{}"}
    except Exception as e:
        log.warning(f"no_progress gate: read task {task_id} failed: {e}")
        return True
    return _no_progress_termination_enabled(task)


def _heartbeat_trustworthy(runtime_id, exec_mode=None) -> bool:
    """心跳判据是否可信：仅远端（EXEC_MODE_REMOTE）任务采信 ``last_seen_at``。

    Issue #4902 复审：远端引擎失联会降级本机 direct，但 ``agent_tasks.runtime_id``
    仍指向失联 runtime；若继续采信心跳，健康的本机长任务会被误判 heartbeat_missing
    回炉/收口。direct/降级路径一律返回 False（心跳按 unknown 处理），只保留
    task_messages 进展判据。
    """
    if not runtime_id:
        return False
    try:
        from src.domains.runtime.engine.service import (
            runtime_execution_kind, EXEC_MODE_REMOTE,
        )
    except Exception as _e:
        log.debug(f"no_progress: import execution kind failed: {_e}")
        return False
    if exec_mode is not None:
        return exec_mode == EXEC_MODE_REMOTE
    try:
        return runtime_execution_kind(runtime_id) == EXEC_MODE_REMOTE
    except Exception as _e:
        log.debug(f"no_progress: resolve execution kind failed runtime={runtime_id}: {_e}")
        return False


def _task_stall_verdict(cursor, task_id, runtime_id, now_epoch, exec_mode=None, ts=None):
    """读取任务最近心跳/进展并调用 ``liveness.stall_verdict``（双判据单一来源）。

    Issue #4902 复审：双判据不能只停在定义/单测——生产 no-progress sweeper 每轮
    用同一份判定。远端任务心跳缺失（runtime.last_seen_at 超窗）或无进展
    （``classify_progress`` 判 stalled）任一命中即 stalled；direct/降级任务不采信心跳，
    避免失联 runtime 的陈旧 last_seen_at 误杀健康长任务。

    Issue #5222 收敛：进展侧不再自己取「最后活动时间」，改读
    ``task_activity.progress_timestamps`` 的四类时间戳并交给
    ``liveness.stall_verdict`` → ``classify_progress``（reasoning 有界豁免在此生效）。

    窗口口径：心跳窗取 ``liveness.heartbeat_stall_window_seconds()``；进展窗取全局
    ``liveness.progress_stall_window_seconds()``（LIVENESS_* 配置）。本函数只负责
    **诊断与 legacy 兼容判定**；判死/重派的权威结论由 sweeper 直接调用
    ``classify_progress`` 给出（按任务生效的 ``no_progress_timeout_sec``，被
    ``timeout_policy.stale_window`` 只收紧不放宽），因此这里刻意不接收任务阈值——
    避免同一失败路径上出现两个从不同来源取值、都可能被误当权威的进展窗口。
    """
    from src.domains.runtime.engine import liveness
    from src.domains.runtime.engine.task_activity import epoch_of, progress_timestamps

    # Issue #5165 复审：进展判据排除 heartbeat 事件——四类时间戳里
    # last_effective_progress_at 只认工具调用/消息产出，不会把周期心跳洗成进展。
    # Issue #5222 复审 F2：sweeper 同一轮已读过四类时间戳，复用传入值——
    # 重复调用会让每任务每轮多 4 次 SELECT，running 任务多时拉长 db_lock 临界区。
    _ts = ts if ts is not None else progress_timestamps(cursor, task_id)
    last_heartbeat = None
    if _heartbeat_trustworthy(runtime_id, exec_mode):
        try:
            row = cursor.execute(
                "SELECT last_seen_at FROM agent_runtimes WHERE id=?",
                (runtime_id,)).fetchone()
            if row and row[0]:
                last_heartbeat = epoch_of(row[0])
        except Exception as _e:
            log.debug(f"no_progress: heartbeat read failed task={task_id}: {_e}")
    return liveness.stall_verdict(
        now_epoch=now_epoch,
        last_heartbeat_epoch=last_heartbeat,
        last_progress_epoch=_ts.get("last_effective_progress_at"),
        last_activity_epoch=_ts.get("last_activity_at"),
        last_reasoning_epoch=_ts.get("last_reasoning_at"),
    )


def _no_progress_reason(repeated, no_activity, stall) -> str:
    """诊断 reason 与实际触发判据一致（Issue #4902 复审）。

    仅心跳缺失触发时不得误标 no_activity；指纹命中优先 repeated_step，
    其余取 ``stall_reason`` 的首个判据（heartbeat_missing / no_progress）。
    Issue #5222：``no_activity`` 的语义是「有效进展判据（classify_progress）判 stalled」，
    文案保持不变（运维既有告警规则按该字符串匹配）。
    """
    if repeated:
        return "repeated_step"
    if no_activity:
        return "no_activity"
    stall_reason = str((stall or {}).get("stall_reason") or "")
    return stall_reason.split("+", 1)[0] if stall_reason else "no_activity"


def _sweep_no_progress_tasks(now_epoch=None) -> int:
    """Issue #2793：running 无新日志/无进展超时自愈巡检。

    判据（Issue #5222 起）：status='running' ∧ started_at 距今 ≥ no_progress_timeout_sec ∧
    **有效进展**超窗（工具调用/消息产出，见 `task_activity.progress_timestamps`）∧ 无豁免。
    有效进展判定由 `liveness.classify_progress` 单点给出（与事件侧 sweeper 同一把尺子，
    与 Issue #4902 的心跳判据组合成 `liveness.stall_verdict`，优先级见该函数文档）：

    - `progress`：窗口内有有效进展 → 不动作；
    - `reasoning_idle`：只有 reasoning 在输出、无工具调用/无产出，且仍在豁免上限内 →
      只写一次 `NO_PROGRESS_REASONING_IDLE` 诊断（reasoning 空转可观测，不判死）；
    - `stalled`：无有效进展且无豁免 → 走下面的重派/收口路径，诊断里带
      `stall_kind`（stream_silent / reasoning_idle_exhausted / engine_heartbeat_without_progress /
      no_progress_data）与四类时间戳（见 `liveness.DIAGNOSTIC_FIELD_NAMES`）。

    命中 stalled 后：
      1. 未达 `no_progress_retries` 上限 → 写 NO_PROGRESS_REQUEUE 诊断并原子回炉一次
         （按 _do_requeue 惯例复位 runtime_id/attempts/信号字段并回填 pool_tag，
         先置旧执行 superseded 再排队，防新旧执行同时写终态）；
      2. 已达上限（含 `no_progress_retries=0`）→ 写 NO_PROGRESS_EXHAUSTED 诊断后由
         `_finalize_no_progress` **直接收口** failed(reason=no_progress)（不再「交给原
         失败路径」等 3600s 超时，期间会一直占用独占引擎）；
      3. `no_progress_enabled=false`（全局/per_skill/per_repo/任务 env）→ 仅写一次
         NO_PROGRESS_DISABLED 诊断，不重派、不收口（文档承诺的「只留诊断」）。
    判据为「有效进展超窗」与「连续相同 tool+input 指纹」并列命中即算无进展；指纹判据的
    参与窗口由 `_no_progress_repeat_window` 与 `no_progress_timeout_sec` 解耦推导。
    阈值/次数非法值由 task_timeout 配置链静默回退默认，坏配置不拖垮主链路。
    重派计数存于 errors 槽位，配置上限按 TASK_ERROR_SLOTS 截断，防计数被截断丢失后无限重派。
    返回本轮成功重派次数。
    """
    from src.domains.runtime.engine import task_timeout as tt
    from src.domains.runtime.engine import liveness as lv
    from src.domains.runtime.engine.task_activity import (
        progress_timestamps, repeated_tool_steps, last_heartbeat_epoch,
    )
    from src.domains.runtime.engine.transient_retry import (
        TASK_ERROR_SLOTS, _append_task_error, parse_task_errors,
    )
    now = time.time() if now_epoch is None else float(now_epoch)
    try:
        cfg = tt.load_timeout_config()
    except Exception:
        cfg = {}
    # Issue #5165 复审：开关与策略模块提到任务循环外；心跳间隔按任务配置缓存，
    # 避免每行任务重复 resolve_policy（触发配置加载/解密）。
    _tpol = None
    _enforce_heartbeat = False
    try:
        from src.domains.runtime.engine import timeout_policy as _tpol
        _enforce_heartbeat = _tpol.heartbeat_enforce_after()
    except Exception:
        _tpol = None
        _enforce_heartbeat = False
    # Issue #5165（QA 五轮 S1）：缓存的是整份 policy dict（含 stale_window），
    # 不是单纯的心跳间隔；命名随之更正，避免误导。
    _hb_policy_cache: dict = {}
    try:
        with db_lock:
            c = db.cursor()
            # 仅按 status 过滤，时间比较全部在 Python 侧（不在 SQL 内对时间列做函数运算）。
            # 显式 fetchall（不依赖 cursor 隐式迭代协议）：MySQLCompatCursor 曾缺
            # __iter__ → list(cursor) 在 MySQL 后端必抛 TypeError，扫描整体失效（Issue #3772）。
            c.execute(
                "SELECT id, event_seq, runtime_id, started_at, created_at, "
                "skill, repo_key, env_extra, errors, agent_type "
                "FROM agent_tasks WHERE status='running'")
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"no_progress: scan running tasks failed: {e}")
        _record_no_progress_scan_failure(e)
        return 0
    _reset_no_progress_scan_failure_streak()
    requeued = 0
    for row in rows or []:
        # Issue #6049：agent_type 纳入任务视图，供阈值配置链按 agent 放宽长任务。
        # 兼容测试替身/旧桩只返回 9 列的场景（缺列按空 agent_type 处理）。
        (tid, evt_seq, _rt_id, started_at, created_at, skill, repo_key,
         env_extra, errors) = tuple(row)[:9]
        agent_type = row[9] if len(row) > 9 else ""
        task = {"skill": skill or "", "repo_key": repo_key or "",
                "env_extra": env_extra or "{}", "agent_type": agent_type or ""}
        try:
            enabled = tt.no_progress_enabled(task, cfg)
            threshold, _src = tt.no_progress_timeout_sec(task, cfg)
            limit = tt.no_progress_retries(task, cfg)
            repeat_steps = tt.no_progress_repeat_steps(task, cfg)
            repeat_window_cfg = tt.no_progress_repeat_window_sec(task, cfg)
        except Exception:
            continue
        _started = _parse_iso_aware(started_at)
        # [ghost-running] started_at 缺失的 running 行不得再被跳过：它既可能无引擎
        # （重派复位 runtime_id=0）也无计时起点，跳过就等于永久放弃回收，而 claim 的
        # 串行子查询仍把它当「同 Issue 正在执行」，该 Issue 后续任务永远排不上。
        # 兜底口径：用 created_at（重派时会被刷新为回炉时刻）计时，并在诊断里标注。
        _started_missing = False
        if _started is None:
            _started = _parse_iso_aware(created_at)
            if _started is None:
                continue  # started_at 与 created_at 都不可解析，信息不足不判死
            _started_missing = True
        silent_sec = now - _started.timestamp()
        if silent_sec < threshold:
            continue
        # Issue #3741：进展判据与活跃度判据并列——空转任务每 ~115s 仍写一条 tool_use，
        # 活跃度恒为 true，只有「连续 N 步 tool+input 指纹相同」才能识别。
        # 参与窗口与 threshold 解耦：115s/步时 600s 窗口只装得下约 5 步，8 步阈值永不命中。
        repeat_window = _no_progress_repeat_window(threshold, repeat_steps, repeat_window_cfg)
        repeated = None
        progress = None
        try:
            with db_lock:
                _cursor = db.cursor()
                # Issue #4902：心跳判据的来源（仅远端任务采信 runtime.last_seen_at；
                # direct/降级按 unknown，见 _heartbeat_trustworthy）。
                _exec_mode = None
                if _rt_id:
                    try:
                        from src.domains.runtime.engine.service import runtime_execution_kind
                        _exec_mode = runtime_execution_kind(_rt_id)
                    except Exception as _ee:
                        log.debug(f"no_progress: execution kind resolve failed for {tid}: {_ee}")
                # Issue #5165：结构化心跳（worker 无 stdout 时周期上报）是新增「进程存活」
                # 信号，与「有效进展」两轨独立；无心跳字段（旧 worker）返回 None → 回退旧口径。
                _task_hb_epoch = last_heartbeat_epoch(_cursor, tid)
                # 新 worker（有心跳字段）用 timeout_policy 的 stale 阈值（默认 3× 心跳
                # = 90s）；旧 worker 仍用既有 no_progress 阈值，避免升级期口径突变。
                _eff_threshold = float(threshold)
                _heartbeat_alive = False
                try:
                    if _tpol is not None and _task_hb_epoch is not None:
                        _hb_key = (skill or "", repo_key or "", env_extra or "{}")
                        _hb_pol = _hb_policy_cache.get(_hb_key)
                        if _hb_pol is None:
                            _hb_pol = _tpol.resolve_policy(task=task, cfg=cfg)
                            _hb_policy_cache[_hb_key] = _hb_pol
                        # Issue #5165（QA 复审 S2）：stale 阈值直接取 resolve_policy 的
                        # stale_window（已含显式 RUNTIME_STALE_WINDOW），不再用
                        # derive_stale_window(heartbeat) 重算，否则服务端显式配置失效。
                        # resolve_policy 恒返回 float；显式 stale 大于 no_progress
                        # 阈值时由 min 钳制（设计如此：先满足 no_progress 阈值才进入
                        # 本分支，stale 只能收紧不能放宽）。
                        _stale = _hb_pol["stale_window"]
                        _eff_threshold = min(float(threshold), float(_stale))
                except Exception:
                    _eff_threshold = float(threshold)
                if _task_hb_epoch is not None:
                    _heartbeat_alive = (now - float(_task_hb_epoch)) <= _eff_threshold
                # Issue #5222：有效进展判据的单一来源——四类时间戳由 task_activity 读，
                # 三态判定由 liveness.classify_progress 单点给出（任务侧/事件侧同一把尺子）。
                # 窗口取生效值 _eff_threshold（= no_progress 阈值，被 stale 只收紧不放宽）。
                _ts = progress_timestamps(_cursor, tid)
                progress = lv.classify_progress(
                    now_epoch=now, since_epoch=_started.timestamp(), threshold=_eff_threshold,
                    last_activity_at=_ts.get("last_activity_at"),
                    last_tool_call_at=_ts.get("last_tool_call_at"),
                    last_reasoning_at=_ts.get("last_reasoning_at"),
                    last_effective_progress_at=_ts.get("last_effective_progress_at"),
                    exemption_max_seconds=lv.reasoning_exemption_max(_eff_threshold))
                # Issue #4902 组合关系：stall_verdict = 心跳判据（heartbeat_missing）
                # + classify_progress 的有效进展判据（no_progress），同一份时间戳；
                # 仅用于诊断的 stall_reason/heartbeat_age 与 legacy 兼容窗口判定。
                # （权威判死结论取上面的 progress，窗口是该任务生效阈值。）
                _stall = _task_stall_verdict(_cursor, tid, _rt_id, now,
                                             exec_mode=_exec_mode, ts=_ts)
                _progress_age = _stall.get("progress_age")
                # Issue #5222：「无有效进展」取 classify_progress 的结论，不再用
                # 「最后活动时间」——reasoning 空转不算进展（有界豁免另有 handling）。
                no_activity = progress["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
                if not no_activity and repeat_steps > 0:
                    repeated = repeated_tool_steps(
                        _cursor, tid, repeat_window, repeat_steps, now_epoch=now)
        except Exception as _sweep_err:  # noqa: BLE001 - 单任务排障失败不得拖垮整批扫描
            # 不能静默 continue：判据签名/数据漂移会伪装成「本任务无需回炉」
            #（Issue #2793 用例曾因 ts 参数漂移整批返回 0，却看不到任何痕迹）。
            log.warning(f"no-progress sweep skipped task {tid}: "
                        f"{type(_sweep_err).__name__}: {_sweep_err}")
            continue
        _verdict = (progress or {}).get("progress_verdict")
        if _verdict == lv.PROGRESS_VERDICT_PROGRESS and repeated is None:
            continue
        if _verdict == lv.PROGRESS_VERDICT_REASONING_IDLE and repeated is None:
            # Issue #5222：执行流仍在输出 reasoning 但长时间无工具调用/无产出 → 只诊断、
            # 不判死（reasoning 空转的诊断信号）。豁免有上限（见 liveness.reasoning_exemption_max），
            # 超上限后 verdict 转 stalled 走原重派/收口路径，不会无限推迟判死。
            errs = parse_task_errors(errors)
            if not enabled:
                # 开关关闭时连 reasoning_idle 诊断也不写，只留一次 DISABLED（Spec-1）。
                if not any(isinstance(e, dict) and e.get("error_code") == "NO_PROGRESS_DISABLED"
                           for e in errs):
                    try:
                        _append_task_error(tid, {
                            "error_code": "NO_PROGRESS_DISABLED",
                            "task_id": tid,
                            "silent_sec": round(silent_sec),
                            "threshold": threshold,
                            "note": "no_progress_enabled=false: diagnostic only, no requeue"})
                    except Exception as _de:
                        log.warning(f"no_progress: disabled diagnostic failed for {tid}: {_de}")
                continue
            if not any(isinstance(e, dict) and e.get("error_code") == "NO_PROGRESS_REASONING_IDLE"
                       for e in errs):
                try:
                    _append_task_error(tid, {
                        "error_code": "NO_PROGRESS_REASONING_IDLE",
                        "task_id": tid,
                        "silent_sec": round(silent_sec),
                        "threshold": threshold,
                        "note": "reasoning keeps streaming without effective progress; "
                                "diagnostic only (bounded exemption, no requeue)",
                        **lv.diagnostic_fields(progress)})
                except Exception as _re:
                    log.warning(f"no_progress: reasoning-idle diagnostic failed for {tid}: {_re}")
            log.info(f"no_progress: task {tid} reasoning-idle (no effective progress "
                     f"{progress.get('last_effective_progress_sec')}s / "
                     f"exemption {progress.get('reasoning_exemption_max_sec')}s) "
                     f"-> diagnostic only")
            continue
        # Issue #5165 双轨判活：仅「无有效进展」且「无新心跳」才判无进展回炉。
        # 心跳字段缺失（旧 worker，_task_hb_epoch None）时 _heartbeat_alive=False，
        # 兼容窗口（HEARTBEAT_ENFORCE_AFTER 默认关闭）退化为旧 stdout 口径。
        # 窗口结束（开关打开）后恢复 #4902 语义：runtime 心跳缺失也算 stalled——
        # 这是有意的口径收敛：旧 `not _stall.get("stalled")` 短路在兼容窗口内会把
        # 「缺心跳字段」误当 stalled，与 AC4 冲突；现改由开关控制、默认关闭。
        _legacy_heartbeat_stall = bool(
            _enforce_heartbeat and _task_hb_epoch is None and _stall.get("stalled"))
        if (repeated is None
                and not (no_activity and not _heartbeat_alive)
                and not _legacy_heartbeat_stall):
            continue
        errs = parse_task_errors(errors)
        if not enabled:
            # Spec-1：开关关闭时文档承诺「只留诊断」——写一次即可，避免每轮刷屏。
            if not any(isinstance(e, dict) and e.get("error_code") == "NO_PROGRESS_DISABLED"
                       for e in errs):
                try:
                    _append_task_error(tid, {
                        "error_code": "NO_PROGRESS_DISABLED",
                        "task_id": tid,
                        "silent_sec": round(silent_sec),
                        "threshold": threshold,
                        "note": "no_progress_enabled=false: diagnostic only, no requeue"})
                except Exception as _de:
                    log.warning(f"no_progress: disabled diagnostic failed for {tid}: {_de}")
            continue
        prior = [e for e in errs if isinstance(e, dict)
                 and e.get("error_code") == "NO_PROGRESS_REQUEUE"]
        # 重派计数存于 errors 槽位：上限按槽位数截断（超配上限后计数会被截断丢失 → 无限重派）
        limit = min(limit, TASK_ERROR_SLOTS)
        if len(prior) >= limit:
            if not any(isinstance(e, dict) and e.get("error_code") == "NO_PROGRESS_EXHAUSTED"
                       for e in errs):
                try:
                    _append_task_error(tid, {
                        "error_code": "NO_PROGRESS_EXHAUSTED",
                        "task_id": tid,
                        "silent_sec": round(silent_sec),
                        "threshold": threshold,
                        "requeues": len(prior),
                        "limit": limit,
                        # PR #2160 复审 Nit：这里只是「准备收口」的意图记录，finalize 可能
                        # 因执行已被替换而返回 False（见 `_finalize_no_progress` 乐观条件）；
                        # note 必须中性，不得预先写死「已 finalized」与事实相反。
                        "note": "no-progress requeue limit reached; no further requeue, "
                                "finalizing as failed(reason=no_progress)",
                        **lv.diagnostic_fields(progress)})
                except Exception as _ae:
                    log.warning(f"no_progress: exhausted diagnostic failed for {tid}: {_ae}")
            # Issue #3741：重派上限耗尽后不再「留给原失败路径」——原路径要等 3600s 超时，
            # 期间空转任务继续占用独占引擎。此处直接收口 failed(reason=no_progress)。
            _final_diag = {
                "error_code": "NO_PROGRESS_FAILED",
                "task_id": tid,
                "reason": _no_progress_reason(repeated, no_activity, _stall),
                "silent_sec": round(silent_sec),
                "threshold": threshold,
                "requeues": len(prior),
                "limit": limit,
                "started_at_missing": _started_missing,
                "stall_reason": _stall.get("stall_reason", ""),
                "heartbeat_age": _stall.get("heartbeat_age"),
                "progress_age": _stall.get("progress_age"),
                "note": "no-progress requeue limit reached; "
                        "task finalized as failed(reason=no_progress)",
                **lv.diagnostic_fields(progress),
            }
            if repeated:
                _final_diag.update({
                    "repeats": repeated["repeats"],
                    "repeat_threshold": repeat_steps,
                    "repeat_window": round(repeat_window),
                    "tool": repeated["tool"],
                    "step_fingerprint": repeated["fingerprint"],
                    "repeat_skipped": repeated.get("skipped", 0),
                    "first_seq": repeated["first_seq"],
                    "last_seq": repeated["last_seq"],
                })
            if _finalize_no_progress(tid, started_at, _final_diag):
                _detail = (f"steps={_final_diag.get('first_seq')}-{_final_diag.get('last_seq')} "
                           f"repeats={_final_diag.get('repeats')}"
                           if repeated else
                           f"silent={_final_diag.get('silent_sec')}s")
                log.warning(
                    f"no_progress: task {tid} finalized as failed(reason=no_progress) "
                    f"after {len(prior)} requeue(s); "
                    f"reason={_no_progress_reason(repeated, no_activity, _stall)} {_detail}")
            continue
        diagnostic = {
            "error_code": "NO_PROGRESS_REQUEUE",
            "task_id": tid,
            "reason": _no_progress_reason(repeated, no_activity, _stall),
            "silent_sec": round(silent_sec),
            "threshold": threshold,
            "attempt": len(prior) + 1,
            "limit": limit,
            "started_at_missing": _started_missing,
            "stall_reason": _stall.get("stall_reason", ""),
            "heartbeat_age": _stall.get("heartbeat_age"),
            "progress_age": _stall.get("progress_age"),
            "superseded_started_at": started_at,
            "note": "running task showed no progress within threshold; old execution "
                    "superseded (started_at reset) and requeued once",
            **lv.diagnostic_fields(progress),
        }
        if repeated:
            diagnostic.update({
                "repeats": repeated["repeats"],
                "repeat_threshold": repeat_steps,
                "repeat_window": round(repeat_window),
                "tool": repeated["tool"],
                "step_fingerprint": repeated["fingerprint"],
                "repeat_skipped": repeated.get("skipped", 0),
                "first_seq": repeated["first_seq"],
                "last_seq": repeated["last_seq"],
            })
        if _requeue_no_progress(tid, started_at, diagnostic, exec_mode=_exec_mode or ""):
            requeued += 1
            log.info(f"no_progress: task {tid} silent {silent_sec:.0f}s >= {threshold:.0f}s "
                     f"-> requeued (attempt {len(prior) + 1}/{limit})")
    return requeued


def _reap_zombie_executions() -> None:
    """僵尸执行回收：主控重启后 _poll_dispatched_completion 协程被杀，
    autopilot_executions 卡在 running/dispatched，但 agent_tasks 可能已完成。
    每轮扫描顺带检查并同步终态（幂等自愈）。

    Issue #537 增强（生产 exec incident case 误报根因修复）：
    - engine 离线判死加宽限（ZOMBIE_OFFLINE_GRACE_SECONDS，默认 5min）——
      停双主/重启 master 的短暂离线不误判 failed；last_seen 信息缺失也不判死；
    - pending_self_report 不判死（等 worker 自报，超时由 _sweep_pending_self_report_timeouts 兜底）；
    - 收口 success 前对部署类任务做 evidence 校验（版本指纹/健康检查，见 deploy_evidence.py）。
    """
    try:
        with _rt_cursor_for("runtime") as c:
            c.execute(
                "SELECT id, agent_task_id, started_at, created_at "
                "FROM autopilot_executions "
                "WHERE status IN ('running', 'dispatched') "
                "ORDER BY id DESC LIMIT 20"
            )
            stuck = c.fetchall()
        for row in stuck:
            _exec_id, _exec_atid, _exec_started, _exec_created = row
            # Issue #1546 D1：年轻度保护——派发协程尚未 enqueue 落库时回收器已开跑，
            # started_at/created_at 距今 < 120s 的执行本轮跳过，避免误判历史同号行。
            # 时区解析规则同 C1：started_at 空则用 created_at，为空或解析失败均跳过。
            if _exec_started:
                _ref_ts = _parse_iso_aware(_exec_started)
            else:
                _ref_ts = _parse_iso_aware(_exec_created)
            if _ref_ts is None:
                continue
            _age = datetime.now(timezone.utc).timestamp() - _ref_ts.timestamp()
            if _age < ZOMBIE_YOUNG_GRACE_SECONDS:
                continue
            with db_lock:
                c2 = db.cursor()
                # Issue #1546：agent_task_id 直连优先，历史空值受约束兜底；无命中跳过
                at_row = _get_exec_agent_task(
                    c2, _exec_id, _exec_atid, _exec_started, _exec_created)
            if not at_row:
                continue
            _at_id = at_row[0]
            _at_status = at_row[1] or ""
            _result_text = at_row[2] or ""
            _at_task = _agent_task_view(at_row)
            if _at_status in ("completed", "success"):
                # 部署类任务收口前证据校验（Issue #537 P1-1）
                # QA R1 三表终态一致性取舍：同 finalize——evidence 判失败仅 exec 侧 failed，
                # 任务/事件侧保留 completed，错误详情写入 exec.error。
                try:
                    from src.domains.runtime.engine.deploy_evidence import check_deploy_evidence
                    _evd = check_deploy_evidence(_at_task)
                except Exception:
                    _evd = {"checked": False}
                if _evd.get("checked") and not _evd.get("passed"):
                    _update_execution_result(_exec_id, "failed",
                        result=_result_text[:5000],
                        error=f"部署证据校验未通过: {_evd.get('reason', '')}")
                    log.info(f"Autopilot zombie recovery: exec {_exec_id} -> failed "
                             f"(deploy evidence: {_evd.get('reason')})")
                    continue
                findings_result = parse_findings(_result_text)
                _summary = findings_result["summary"] or (_result_text[-500:] if _result_text else "")
                _update_execution_result(_exec_id, "success",
                    result=_summary,
                    findings_json=json.dumps(findings_result, ensure_ascii=False) if findings_result["findings"] else "")
                log.info(f"Autopilot zombie recovery: exec {_exec_id} -> success (agent_task completed)")
            elif _at_status == "cancelled":
                _update_execution_result(_exec_id, "cancelled",
                    result=_result_text[:5000], error="用户手动终止")
                log.info(f"Autopilot zombie recovery: exec {_exec_id} -> cancelled")
            elif _at_status == "failed":
                _update_execution_result(_exec_id, "failed",
                    result=_result_text[:5000], error="agent_tasks status=failed")
                log.info(f"Autopilot zombie recovery: exec {_exec_id} -> failed")
            elif _at_status == "timeout_failed":
                # Issue #537：pending 超时兜底终态 → 僵尸 exec 同步 failed（带说明）
                _update_execution_result(_exec_id, "failed",
                    result=_result_text[:5000],
                    error="agent_tasks status=timeout_failed（worker 未自报超时）")
                log.info(f"Autopilot zombie recovery: exec {_exec_id} -> failed (timeout_failed)")
            # running/queued/dispatched -> 引擎离线超阈值才判死，否则跳过，等下一轮。
            # Issue #404 自杀修复配套（2026-10-15）：主控停机不再把 REMOTE 任务标
            # failed（terminate_active_agents 跳过 worker 承载任务）。正常路径是
            # worker 继续跑完 → agent_tasks 变 completed → 上面分支同步 success。
            # Issue #537：离线判死加 5min 宽限（重启窗口短暂离线不误判 failed）；
            # pending_self_report 一律不判死（等 worker 自报，超时由 sweep 兜底）。
            elif _at_status in ("running", "dispatched"):
                try:
                    _rt_row = None
                    with db_lock:
                        c3 = db.cursor()
                        c3.execute(
                            "SELECT t.runtime_id, ar.status, ar.last_seen_at FROM agent_tasks t "
                            "LEFT JOIN agent_runtimes ar ON ar.id = t.runtime_id "
                            "WHERE t.id=? LIMIT 1",
                            (_at_id,)
                        )
                        _rt_row = c3.fetchone()
                    _rt_id = (_rt_row[0] or 0) if _rt_row else 0
                    _rt_status = (_rt_row[1] or "") if _rt_row else ""
                    _rt_last_seen = (_rt_row[2] or "") if _rt_row else ""
                    if _rt_id and _rt_status and _rt_status != "online":
                        _offline_secs = _offline_duration_seconds(_rt_last_seen)
                        if _offline_secs is None or _offline_secs <= ZOMBIE_OFFLINE_GRACE_SECONDS:
                            # 重启窗口内短暂离线 / last_seen 信息缺失 → 不判死，等下一轮
                            continue
                        _update_execution_result(_exec_id, "failed",
                            error=f"worker 引擎离线 (runtime={_rt_id}) 超过 {_offline_secs:.0f}s，任务无法完成")
                        # 同步 agent_tasks 判死（任务实际已不可能自报，终态对齐全链路）
                        try:
                            from src.domains.runtime.engine.service import update_task_status
                            update_task_status(_at_id, "failed", exit_code=-1,
                                errors=json.dumps([f"worker 引擎离线超过 {_offline_secs:.0f}s，任务无法完成"],
                                                  ensure_ascii=False),
                                # Issue #1938：补偿归因（sweeper 僵尸回收判死）
                                cascade_trigger="sweeper")
                        except Exception as _tk:
                            log.warning(f"Autopilot zombie recovery: task {_at_id} mark failed failed: {_tk}")
                        log.info(f"Autopilot zombie recovery: exec {_exec_id} -> failed "
                                 f"(agent_task {_at_status}, engine {_rt_id} offline {_offline_secs:.0f}s)")
                    # 引擎在线 → 活任务，等下一轮
                except Exception as _oe:
                    log.warning(f"Autopilot zombie recovery offline-check failed for exec {_exec_id}: {_oe}")
            # pending_self_report → 等待（不判死）；超时由 _sweep_pending_self_report_timeouts 兜底
    except Exception as _ze:
        log.warning(f"Autopilot zombie recovery error: {_ze}")

def _reap_terminal_exec_running_tasks() -> int:
    """Issue #3741：反向僵尸回收——exec 已终态（failed/cancelled）但 agent_task 仍活跃。

    既有 `_reap_zombie_executions` 只扫 exec 在 running/dispatched 的行，做
    `agent_tasks → exec` 单向同步；exec 一旦 failed 就退出扫描范围，
    「exec failed + agent_tasks running」的反向残留无人处理（报告中的空转 36 分钟）。

    判据与保护：
    - 仅匹配 `agent_task_id` 非空的执行（历史空值行无法权威关联，跳过）；
    - exec 终态时间距今 ≥ TERMINAL_EXEC_REVERSE_GRACE_SECONDS（默认 60s）才动，
      避免与正常收口链路（poll/complete 回写）抢；
    - 任务状态必须仍是 queued/dispatched/running/pending_self_report；
    - exec 终态语义映射：cancelled → 任务 cancelled（用户终止），failed → 任务 failed；
    - 整体可回滚：`no_progress_enabled=false`（含 per_skill/per_repo/任务 env）不放行本 sweep。

    返回本轮收口的任务数。
    """
    try:
        with _rt_cursor_for("runtime") as c:
            # JOIN 活跃任务做预过滤：避免 LIMIT 被大量正常终态 exec 占满而饿死老残留。
            # PR #2160 复审 Required：一个 agent_task_id 可对应多条 exec（重派/重新 claim），
            # 只取该任务**最新**一条 exec——否则旧 exec 的失败会误伤新一轮执行。
            # queued 且 started_at 为空 = 已回炉但尚未被 claim，不属于任何 exec 的本轮执行，
            # 从活跃集里排除（等它重新 claim 后由新 exec/巡检负责）。
            rows = c.execute(
                "SELECT e.id, e.agent_task_id, e.status, e.completed_at, "
                "e.created_at, e.started_at, t.skill, t.repo_key, t.env_extra, t.runtime_id, "
                "t.started_at "
                "FROM autopilot_executions e "
                "JOIN agent_tasks t ON t.id = e.agent_task_id "
                "WHERE e.status IN ('failed', 'cancelled') "
                "AND e.agent_task_id IS NOT NULL AND e.agent_task_id <> '' "
                "AND t.status IN ('queued', 'dispatched', 'running', 'pending_self_report') "
                "AND NOT (t.status = 'queued' AND (t.started_at IS NULL OR t.started_at = '')) "
                "AND e.id = (SELECT MAX(e2.id) FROM autopilot_executions e2 "
                "            WHERE e2.agent_task_id = e.agent_task_id) "
                "ORDER BY e.id DESC LIMIT 50").fetchall()
    except Exception as e:
        log.warning(f"terminal-exec reverse sweep: scan failed: {e}")
        return 0
    _now = datetime.now(timezone.utc)
    reaped = 0
    for (_exec_id, _atid, _exec_status, _done, _created, _started,
         _t_skill, _t_repo_key, _t_env_extra, _t_runtime_id, _t_started) in rows or []:
        _ref = (_parse_iso_aware(_done) or _parse_iso_aware(_created)
                or _parse_iso_aware(_started))
        # 时间不可解析 → 保守跳过（无法确认是否已过宽限，宁可下一轮再判）
        if _ref is None:
            continue
        if (_now - _ref).total_seconds() < TERMINAL_EXEC_REVERSE_GRACE_SECONDS:
            continue
        # PR #2160 复审 Required：先确认任务当前执行仍是这条 exec 的那一轮。
        # queued(未 claim)/重新 claim 的新执行都不匹配 → 旧 exec 的终态不得终止它。
        if not _exec_and_task_same_round(
                _started or _created, _done or _created or _started, _t_started):
            log.info(f"terminal-exec reverse sweep: task {_atid} is not on the same "
                     f"execution round as exec {_exec_id}, skip (diagnostic only)")
            continue
        _target = "cancelled" if _exec_status == "cancelled" else "failed"
        if _target == "failed" and not _no_progress_termination_enabled({
                "skill": _t_skill or "", "repo_key": _t_repo_key or "",
                "env_extra": _t_env_extra or "{}"}):
            # Issue #3741（PR #2160 审查 ③）：failed exec 的反向回收受 no_progress_enabled
            # 门禁，关闭时只留日志、不动任务。用户取消（cancelled）的传播不随该开关关闭——
            # 「exec 已取消但任务仍活跃」本身就是本单要治的残留，不能因止血开关留下。
            log.info(f"terminal-exec reverse sweep: no_progress_enabled=false, "
                     f"skip task {_atid} of exec {_exec_id} (diagnostic only)")
            continue
        _reason = (f"autopilot execution {_exec_id} 已 {_exec_status}，"
                   "但任务仍在活跃；反向僵尸回收终止任务并释放引擎槽位")
        try:
            if not _terminate_stuck_agent_task(
                    _atid, _reason, status=_target,
                    error_code="TERMINAL_EXEC_RUNNING_TASK",
                    # Issue #4933 复审：exec cancelled → 任务 cancelled 属**用户终止**，
                    # 显式标注来源，禁止被写成 resume-from-cascade 可复活标记。
                    cancel_origin=("user" if _target == "cancelled" else ""),
                    expected_started_at=str(_t_started or "")):
                continue
            reaped += 1
            log.warning(f"terminal-exec reverse sweep: exec {_exec_id} ({_exec_status}) "
                        f"still had active task {_atid} -> terminated as {_target}")
            try:
                from src.domains.insight.public import record_task_failed
                # PR #2160 审查 ⑤：runtime_id 走 JOIN 出来的 t.runtime_id，
                # 写 0 会让失败指标丢失引擎归因（与 _finalize_no_progress 口径一致）。
                _rt_id = int(_t_runtime_id or 0)
                record_task_failed(str(_atid), "autopilot", _rt_id,
                                   "terminal_exec_running_task")
            except Exception as _me:
                log.debug(f"terminal-exec reverse sweep: metric failed: {_me}")
        except Exception as e:
            log.warning(f"terminal-exec reverse sweep: task {_atid} failed: {e}")
    return reaped


# Issue #4444：env_extra 存量明文行的周期增量重加密。调度循环每 tick 检查是否到期，
# 到期后抢分布式锁执行（四台主控只允许一台跑，避免重复扫描），单轮有界批。
# 不依赖进程重启——启动迁移 202611220003 盖章后新出现的明文行也能被自动修复。
_ENV_EXTRA_REENCRYPT_INTERVAL_SEC = 3600
_last_env_extra_reenencrypt_at = 0.0


def _env_extra_reenencrypt_due(now: float | None = None) -> bool:
    """到期判定并登记时间戳（先登记再抢锁：抢锁失败/无锁也不每 tick 重试）。"""
    global _last_env_extra_reenencrypt_at
    ts = time.time() if now is None else now
    if (_last_env_extra_reenencrypt_at
            and ts - _last_env_extra_reenencrypt_at < _ENV_EXTRA_REENCRYPT_INTERVAL_SEC):
        return False
    _last_env_extra_reenencrypt_at = ts
    return True


async def scheduler_loop():
    """Autopilot 调度主循环——每 60 秒扫描到期任务。

    P1-D (Issue #357): Distributed lock ensures only one worker runs the
    scheduler loop when uvicorn uses --workers N (prevents duplicate task dispatch).
    Issue #3742: 锁 CM 不跳过 body，未拿到锁必须在此消费 `acquired` 跳过本轮扫描，
    否则每个 worker 都会对同一批到期任务各派发一次。
    """
    from src.domains.runtime.engine.task_lock import run_with_distributed_lock
    log.info("Autopilot scheduler loop started (60s interval)")
    while True:
        # Issue #3763：每 tick 先做表存在性自检；缺表 → 显式 ERROR（含表名/期望域）并跳过本轮，
        # 不再进入派发后被 _create_execution 的 1146 吞成普通 ERROR。
        try:
            await asyncio.to_thread(_assert_autopilot_executions_table)
        except AutopilotSchemaError as _se:
            log.error(f"Autopilot tick aborted — 拓扑/迁移缺陷: {_se}")
            await asyncio.sleep(_SCHEDULER_INTERVAL)
            continue
        try:
            async with run_with_distributed_lock("autopilot_scheduler", ttl=120) as acquired:
                if acquired:
                    # 这些调用都是同步 pymysql：直接在事件循环里跑会把整个 worker 卡住
                    # （health 不响应、心跳落不了库、引擎被判失联）。2026-11-15 实测：
                    # MainThread 停在 _reap_zombie_executions，本机 worker 38083 全部端点超时，
                    # 远端心跳经网关落到它身上一起挂住，表现为该凭据失联。
                    tasks = await asyncio.to_thread(_get_enabled_tasks)
                    for task in tasks:
                        task_id = task["id"]
                        if task_id in _RUNNING_TASKS:
                            continue
                        # autopilot_tasks 归 mgmt：last_run 走归属域任意拓扑原语
                        from src.domains.mgmt import public as _mgmt_public
                        row = await asyncio.to_thread(
                            _mgmt_public.autopilot_task_last_run_any, task_id)
                        last_run = row[0] if row else ""
                        # Issue #3800：派发裁决（熔断自愈 / cron 到期 / 退避闸门）抽成
                        # `_scan_task_once`，生产循环与假时钟回归走同一条判定路径。
                        try:
                            decision = await asyncio.to_thread(_scan_task_once, task, last_run)
                        except Exception as _de:
                            log.warning(f"Autopilot: task {task_id} dispatch decision failed: {_de}")
                            continue
                        if decision == "dispatch":
                            asyncio.ensure_future(_execute_task(task))
                else:
                    log.debug("Autopilot scheduler: skipped scan, another worker holds the lock")
        except Exception as e:
            log.warning(f"Autopilot scheduler loop error: {e}")

        # 僵尸执行回收：主控重启后 _poll_dispatched_completion 协程被杀，
        # autopilot_executions 卡在 running/dispatched，但 agent_tasks 可能已完成。
        # 每轮扫描顺带检查并同步终态（幂等自愈）。
        try:
            await asyncio.to_thread(_reap_zombie_executions)
        except Exception as _ze2:
            log.warning(f"Autopilot zombie recovery error: {_ze2}")
        # Issue #3741：反向残留——exec 已终态但 agent_task 仍活跃 → 终止任务、释放槽位
        try:
            await asyncio.to_thread(_reap_terminal_exec_running_tasks)
        except Exception as _rte:
            log.warning(f"Autopilot terminal-exec reverse sweep error: {_rte}")
        # pending_self_report 超时兜底（Issue #537 P0-1）：worker 未在阈值内自报 → timeout_failed
        try:
            await asyncio.to_thread(_sweep_pending_self_report_timeouts)
        except Exception as _se2:
            log.warning(f"Autopilot pending timeout sweep error: {_se2}")
        # Issue #2793：running 无新日志/无进展假死 → 超时自愈重派（有上限，可开关回滚）
        try:
            await asyncio.to_thread(_sweep_no_progress_tasks)
        except Exception as _np:
            log.warning(f"Autopilot no-progress sweep error: {_np}")
        # Issue #4444：周期增量重加密 env_extra 存量明文行（不依赖启动迁移）。
        try:
            if _env_extra_reenencrypt_due():
                async with run_with_distributed_lock("env_extra_reencrypt", ttl=600) as _env_acq:
                    if _env_acq:
                        from src.domains.runtime.engine.service import (
                            sweep_env_extra_plaintext_rows as _sweep_env_extra)
                        _env_res = await asyncio.to_thread(_sweep_env_extra)
                        if (_env_res.get("healed") or _env_res.get("failed")
                                or _env_res.get("remaining")):
                            log.info("env_extra re-encrypt sweep: %s", _env_res)
        except Exception as _ee:
            log.warning(f"Autopilot env_extra re-encrypt sweep error: {_ee}")
        # Issue #4412：静默停摆可观测性巡检——按有效进展信号判 stalled 并留痕/通知，
        # 不重派（重派由上面的 #2793 巡检负责，两者职责分离）。
        try:
            from src.domains.runtime.engine.stall_observe import sweep_stall_observability
            await asyncio.to_thread(sweep_stall_observability)
        except Exception as _so:
            log.warning(f"Autopilot stall observability sweep error: {_so}")
        # Issue #5119：同 Issue 同阶段并发 running/dispatched 窗口检测——写
        # event_skipped 审计 + WARNING 告警，便于事后核对重复产物；只观测不改状态。
        try:
            from src.domains.runtime.event_store import detect_concurrent_running_overlaps
            _overlaps = await asyncio.to_thread(detect_concurrent_running_overlaps)
            if _overlaps:
                log.warning(
                    "Autopilot concurrent-running sweep: %s overlapping group(s) audited",
                    len(_overlaps))
        except Exception as _ov:
            log.warning(f"Autopilot concurrent-running sweep error: {_ov}")

        await asyncio.sleep(_SCHEDULER_INTERVAL)

_scheduler_task: Optional[asyncio.Task] = None

def start_scheduler():
    """启动 Autopilot 调度器（在 FastAPI lifespan 中调用）。"""
    global _scheduler_task
    if _scheduler_task and not _scheduler_task.done():
        log.info("Autopilot scheduler already running")
        return
    # Issue #3763：启动期显式自检；缺表只影响 autopilot 子系统，不阻断 worker 其它任务，
    # 因此记录 ERROR 后仍启动 loop（迁移补齐后下一 tick 自愈）。
    try:
        _assert_autopilot_executions_table()
    except AutopilotSchemaError as e:
        log.error(f"Autopilot startup schema check failed: {e}")
    _scheduler_task = asyncio.ensure_future(scheduler_loop())
    log.info("Autopilot scheduler started")

async def stop_scheduler():
    """停止 Autopilot 调度器（在 FastAPI lifespan shutdown 中调用）。"""
    global _scheduler_task
    if _scheduler_task:
        _scheduler_task.cancel()
        try:
            await asyncio.wait_for(_scheduler_task, timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        _scheduler_task = None
        log.info("Autopilot scheduler stopped")

async def trigger_task_now(task_id: int, params: dict | None = None) -> dict:
    """手动触发任务执行（异步入口）。params 作为本次一次性运行参数注入 prompt。"""
    # autopilot_tasks 归 mgmt：单行全列走归属域任意拓扑原语。
    # 原 lib 分支写的是 `c = lib.read_one(...).fetchone()`（元组再取 fetchone → AttributeError，
    # 且错赋给 c 让 row 未绑定），lib 可用时手动触发恒抛错——本批一并修正。
    from src.domains.mgmt import public as _mgmt_public
    row = _mgmt_public.autopilot_task_row_any(task_id)
    if not row:
        return {"ok": False, "message": "task not found"}
    task = {
        "id": row[0], "name": row[1], "repo_key": row[2],
        "agent_type": row[3], "instruction": row[4], "skill_name": row[5],
        "cron": row[6], "max_retry": row[7], "created_by": row[8] if len(row) > 8 else 0,
        "engine_runtime_ids": row[9] if len(row) > 9 else "",
        "custom_fields": row[10] if len(row) > 10 else "",
        "work_branch": row[11] if len(row) > 11 else "",
        # Issue #1011 姊妹字段：uid 绑定（非空优先）
        "engine_runtime_uids": row[12] if len(row) > 12 else "",
        # Issue #3800：退避/熔断状态（列序见 mgmt `autopilot_task_full_row`）
        "consecutive_failures": int(row[13] or 0) if len(row) > 13 else 0,
        "last_error_code": (row[14] or "") if len(row) > 14 else "",
        "offline_since": (row[15] or "") if len(row) > 15 else "",
        "backoff_until": (row[16] or "") if len(row) > 16 else "",
        "circuit_paused": 1 if (len(row) > 17 and row[17]) else 0,
        # Issue #3733：不可派发状态（库内权威，用于判重与出参原因）
        "dispatch_state": row[18] if len(row) > 18 else "",
    }
    if not (task["instruction"] or "").strip():
        # Issue #3733：手动触发拒绝必须「有状态、有原因」，而不是每次调用一条 WARNING。
        # 在建协程之前返回 → 不建 execution、不写 last_run_at（两者都在 _execute_task 里）。
        # 路由按 result["ok"]=False 转 409，界面直接展示 message。
        if _mark_not_dispatchable(
                task["id"], _MGMT_STATE_BLOCKED_EMPTY_INSTRUCTION,
                _MGMT_EMPTY_INSTRUCTION_REASON, task.get("dispatch_state") or ""):
            log.warning(
                f"Autopilot: task {task['id']} has empty instruction, refuse manual trigger"
                f"（已标记为不可派发，补齐指令即恢复）")
        return {"ok": False, "message": _MGMT_EMPTY_INSTRUCTION_REASON}
    _scan_state, _scan_reason = _payload_scan_state(task)
    if _scan_state:
        # Issue #3818：手动触发同一道载荷闸门（只审查、不累计投递次数——计数在
        # `_execute_task` 内做，避免一次触发算两次）。命中即拒绝，不建 execution。
        _gate = {"state": _scan_state, "reason": _scan_reason,
                 "payload_hash": _payload_guard.payload_hash_prefix(task["instruction"] or ""),
                 "dispatch_count": 0}
        _refuse_payload_task(task, _gate)
        return {"ok": False, "message": _scan_reason}
    if task["id"] in _RUNNING_TASKS:
        return {"ok": False, "message": "task already running"}
    task["_run_params"] = dict(params or {})
    asyncio.create_task(_execute_task(task))
    return {"ok": True, "message": "task triggered"}
