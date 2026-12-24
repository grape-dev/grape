
from __future__ import annotations

import asyncio

import json

import os

import re

import time

from datetime import datetime, timezone, timedelta

from typing import Optional

from src.kernel.config import env_int, log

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

from src.domains.runtime.engine import failure_accounting as _failure_accounting

# Issue #3897：失败 exec 的 cause 里 agent 输出尾行截断长度（单行日志可读、可 grep）
_SCHEDULER_INTERVAL = 60

_BASE_RETRY_DELAY = 10

_MAX_RETRY_DELAY = 300

_AUTOPILOT_CAUSE_TAIL_MAX = 300
# Issue #3897 QA R1：exit_code 缺失/不可解析时的占位码（cause 里另带注记，与真实 -1 可区分）
_AUTOPILOT_EXIT_CODE_UNKNOWN = -1

# Issue #3818 复审 F4：载荷拦截告警的进程内去重键 (task_id, state)，避免每 tick 一条 ERROR。
_RUNNING_TASKS: set[int] = set()
_PAYLOAD_ALERT_SEEN: set[tuple[int, str]] = set()

# Issue #3763：autopilot_executions 归 runtime 域；缺表必须显式失败/告警，不能静默吞掉。
_AUTOPILOT_EXECUTIONS_TABLE = "autopilot_executions"
_AUTOPILOT_EXECUTIONS_DOMAIN = "runtime"


class AutopilotSchemaError(RuntimeError):
    pass


def _autopilot_executions_table_present() -> bool:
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
    if _autopilot_executions_table_present():
        return
    raise AutopilotSchemaError(
        f"{_AUTOPILOT_EXECUTIONS_TABLE} 表缺失（期望域={_AUTOPILOT_EXECUTIONS_DOMAIN}）："
        "当前库不存在该表，autopilot 无法写入执行记录。请确认 worker/event 运行在 "
        "runtime 库，并已完成 202611240003 create-autopilot-executions-table 迁移")


def _is_missing_table_error(exc: BaseException) -> bool:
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
# 「建 exec → 秒失败 → 再建一条」的空转（生产实测 1 小时 60 条 failed exec +
# 60+ 条 ERROR/WARNING，且没有任何告警）。
# 修复：环境性失败单独归类，走「指数退避 → 连续同因熔断 → 一次性告警 → 恢复自愈」。
# Issue #4445 QA 第二轮 Optional：绑定节点都健康、但 /tmp 水位 ≥ 阈值（默认 90%，可用
# 而不是「/tmp 满了」。独立错误码，文案带当前水位与阈值，与真正的 offline/stale 区分。
ERROR_ENGINE_OFFLINE = "ENGINE_OFFLINE"
ERROR_BINDING_STALE = "BINDING_STALE"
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
# Issue #6694：普通（非环境性）执行失败重试耗尽后的占位错误码。执行器未回写
# error_code 时，日志与 last_error_code 统一用它占位——空串既无法检索也无法
# 聚合告警，失败归因整条断掉。
EXEC_FAILED_UNCLASSIFIED = "EXEC_FAILED_UNCLASSIFIED"

# 轮询默认超时：必须大于排队硬阈值（queue_starve 1800s），让「排队饿死」先定案。
# Issue #6146：长尾巡检单独一档（5400s），可用环境变量覆盖。
DEFAULT_AUTOPILOT_POLL_TIMEOUT_SECONDS = 5400

# 最小运行时长保护：认领后不足该秒数一律不杀（认领即终止竞速止血）。
DEFAULT_AUTOPILOT_MIN_RUNTIME_SECONDS = 60


def _autopilot_poll_timeout() -> int:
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
# ERROR 行内必须保留这段字面子串——改名会让历史看板/告警规则失明。
_BUSY_RETRY_BUDGET = 3
_BUSY_RETRY_DELAYS = (1, 2, 4)
_BUSY_RETRY_JITTER_RATIO = 0.2
_BACKOFF_CAP_SECONDS = _failure_accounting.DEFAULT_BACKOFF_CAP_SECONDS
_BACKOFF_MIN_BASE_SECONDS = _failure_accounting.DEFAULT_BACKOFF_BASE_SECONDS
_CIRCUIT_THRESHOLD = 3
_CIRCUIT_MIN_OFFLINE_SECONDS = 300
_OFFLINE_LOG_FINGERPRINT = "all offline (Issue #259)"
# Issue #3827：`autopilot_executions.error_code` 落库失败（存量库缺列 1054）时的
# 分类兜底。本条与 `_binding_failure_code` 的 BINDING_STALE 文案同源（本模块常量），
# 仅在「列读不到 -> error_code 为空」时按稳定指纹回推分类，不让缺列把退避链路整条断掉。
_STALE_LOG_FINGERPRINT = "not found in agent_runtimes"
# Issue #4445：TMP_HEADROOM_EXHAUSTED 的文案指纹（同 #3827 口径），供存量库缺
# `error_code` 列时回推分类，不让容量不足退回「普通失败」丢失退避语义。
_TMP_HEADROOM_LOG_FINGERPRINT = "tmp headroom exhausted (Issue #4445)"


def _scheduler_now() -> datetime:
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
# Issue #6670：无会话（runtime_session_id 为空）的判活阈值与 claim 侧 sweep_no_session /
# recover-orphans 同一口径（CLAIM_NO_SESSION_FAIL_SECONDS，默认 90s）。此前这里用的是
# 600s 的 PENDING_NO_SESSION_TIMEOUT，比认领侧晚 6 倍才重派，同一坏引擎在长窗口内可反复
# 认领卡住。无会话即引擎根本没起来，90s 足够定论。
# 统一通过 failure_info.claim_no_session_fail_seconds() 读取（调用时读 env，
# 避免 import 固化后与 runtime.py / failure_info.py 分叉）。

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

# Issue #6705：服务端任务超时巡检模式。enforce（默认）按 started_at + total_budget 收口；
# shadow 只写观测诊断、不改状态（上线首轮影子观察）；off 关闭巡检。
TASK_TIMEOUT_SWEEP_MODE_ENV = "RUNTIME_TASK_TIMEOUT_SWEEP_MODE"
_TASK_TIMEOUT_SWEEP_MODES = ("enforce", "shadow", "off")

# Issue #1546：派发协程尚未 enqueue_task 落库时回收器已开跑，年轻执行（<120s）本轮跳过回收，
# 避免「回收器抢在真任务落库前判定终态」的竞态；时区解析规则同 _get_exec_agent_task。
# 窗口来源：Issue #1546 中派发链路（pick_engine → enqueue_task → 回写 execution）的落库时延，
# 120s 为留足余量的默认值；不同部署的派发链耗时差异用 env 覆盖，与相邻两个宽限常量口径一致。
ZOMBIE_YOUNG_GRACE_SECONDS = int(os.environ.get("ZOMBIE_YOUNG_GRACE_SECONDS", "120"))

_FIXED_AGENT_TYPE = "issue"

_ORG_ANALYSIS_SKILL = "org-repo-analyzer"


def _autopilot_issue_ref(task_id) -> str:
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
    s = raw.rstrip()
    while s and s[-1] in ('-', ' ', '\t', '\n', '\r'):
        s = s[:-1].rstrip()
    return s

def _heal_findings_marker(text: str) -> str:
    idx = text.find('<!-- autop')
    if idx < 0:
        return text
    fidx = text.find('findings', idx)
    if fidx < 0:
        return text
    header_end = fidx + len('findings')
    header = text[idx:header_end]
    if '\n' in header:
        text = text[:idx] + header.replace('\n', '') + text[header_end:]
        header_end = idx + len('<!-- autopilot-findings')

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

DEDUP_NOTE_MAX_CHARS = 200

DEDUP_CONFIRMED_BY_MAX_CHARS = 64

def normalize_dedup_level(raw) -> str:
    level = str(raw or "").strip().lower()
    if not level:
        return ""
    return level if level in DEDUP_LEVELS else DEDUP_LEVEL_SUSPECTED

def sanitize_dedup_note(raw) -> str:
    return " ".join(str(raw or "").split())[:DEDUP_NOTE_MAX_CHARS]

def sanitize_dedup_confirmed_by(raw) -> str:
    return " ".join(str(raw or "").split())[:DEDUP_CONFIRMED_BY_MAX_CHARS]

def dedup_auto_merge_allowed(dedup_level, dedup_confirmed: bool = False) -> bool:
    level = normalize_dedup_level(dedup_level)
    if level in ("", DEDUP_LEVEL_NOT, DEDUP_LEVEL_EXACT):
        return True
    return bool(dedup_confirmed)

def parse_findings(agent_output: str) -> dict:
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
        # 剥离 JSON 尾部残余（流式 chunk 可能在 --> 前留下 - 或 -- 残片，
            pass
        raw = _strip_trailing_garbage(raw)
        data = json.loads(raw)
        data = {k.replace('\n', '') if isinstance(k, str) else k: v for k, v in data.items()}
        findings = data.get("findings", [])
        valid = []
        for f in findings:
            if not isinstance(f, dict):
                continue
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
    parts = []
    parts.append("## 定时任务\n")
    parts.append(f"任务名称: {task['name']}\n")
    parts.append(f"仓库: {repository}\n")
    parts.append(f"任务指令:\n{_payload_guard.INSTRUCTION_BEGIN}\n{task.get('instruction', '')}\n"
                 f"{_payload_guard.INSTRUCTION_END}\n")

    skill_name = task.get("skill_name", "")
    if skill_name:
        parts.append(f"\n## Skill: {skill_name}\n")
        parts.append(f"Skill 文件：{{{{SKILL_DIR}}}}/{skill_name}/SKILL.md\n")
        parts.append("技能内容位置：环境变量 DEVOPS_SKILLS_DIR 与 {{SKILL_DIR}} 指向同一目录；"
                     f"布局为 {skill_name}/SKILL.md（主文件）与 {skill_name}/references/ 参考文件（同目录下）。\n")
        parts.append("**必须先执行**：用 read tool 读取该 SKILL.md，并严格执行其中的指令。\n")
        parts.append("若技能目录为空或文件缺失（降级下发，见 [Skill Materialization Notice]），"
                     "改用 `grape skills detail` 或平台 skills API 取回技能内容，禁止无技能继续执行。\n")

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

_AUTOPILOT_EVENT_SEQ_BASE = AUTOPILOT_EVENT_SEQ_BASE


def _autopilot_event_seq(exec_id: int) -> int:
    return _AUTOPILOT_EVENT_SEQ_BASE + int(exec_id or 0)


def _resolve_autopilot_account(task: dict, repo_key: str, exec_id: int,
                               repository: str = "") -> str:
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


def _sanitize_autopilot_repository(repository: str, repo_key: str) -> str:
    """拒绝注入的非法 ``REPO_FULL_NAME``（Issue #7350），返回应收敛到的全名。

    账号名/纯属主名按 ``repo_key`` 回退合法全名；repo_key 也拆不出时返回空串
    （拒绝注入并登记 ``grape_repo_identity_invalid_total{source="scheduler"}``），
    不再回填原非法值。合法值与空/伪仓库原样返回。
    """
    from src.kernel.repo_key import sanitize_injected_repo_full_name
    return sanitize_injected_repo_full_name(
        repository, repo_key, source="scheduler")


def _execute_autopilot_agent(repo_key: str, task: dict, exec_id: int):
    from src.kernel.repo_key import from_repo_key, split_owner_repo
    from src.domains.runtime.engine.engine_select import pick_engine, engine_name
    from src.domains.runtime.engine.instances import runtime_instance_name
    from src.domains.runtime.pipeline.event_pipeline import (
        get_agent_workdir, _materialize_direct_workdir, get_agent_display_name,
        _create_direct_task,
    )

    agent_type = _FIXED_AGENT_TYPE
    skill_name = task.get("skill_name", "")
    repository = from_repo_key(repo_key) or repo_key
    # Issue #7350：注入侧形态校验——repo_key 拆出的全名不合法（畸形的纯属主名）时
    # 拒绝注入并登记指标，repository 落空串（repo_key 也派不出时），后续三元组保持空。
    repository = _sanitize_autopilot_repository(repository, repo_key)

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

    from src.domains.runtime.engine.service import runtime_execution_kind, EXEC_MODE_DIRECT, get_execution_mode
    from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
    if engine_id:
        _kind = runtime_execution_kind(engine_id)
    else:
        # engine_id=0: plugin 模式下是广播，否则 direct
        _kind = EXEC_MODE_DIRECT if (not is_plugin_mode() or get_execution_mode() == EXEC_MODE_DIRECT) else "broadcast"
    _is_broadcast = (_kind == "broadcast")
    _is_direct = (_kind == EXEC_MODE_DIRECT)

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
    except Exception as e:
        log.warning(f"Autopilot exec {exec_id}: token config check failed: {e}")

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

    if _is_direct:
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
    try:
        with _rt_cursor_for("runtime", write=True) as _c:
            _c.execute(
                "UPDATE autopilot_executions SET agent_task_id=? WHERE id=?",
                (str(task_id), exec_id))
    except Exception as _at_e:
        log.warning(f"Autopilot exec {exec_id}: persist agent_task_id failed: {_at_e}")


def _refuse_autopilot_skill_consistency(exec_id: int, task_id: str, sv: dict) -> str:
    """在 autopilot 直发终态面消费技能一致性判定。

    判定带可重派的重拉原因码时交瞬时派发通道（任务换引擎/worker 回队），与 worker、
    direct-executor 两面同口径；不带原因码则保持 #887 的拒执行终态。
    """
    from src.domains.runtime.engine.skill_materialize import (
        SKILL_REPULL_CAUSE, skill_mismatch_error)
    _sv_err = skill_mismatch_error(sv)
    if str((sv or {}).get("cause") or "") == SKILL_REPULL_CAUSE:
        try:
            from src.domains.runtime.engine.transient_retry import retry_transient_task
            if retry_transient_task(task_id, 1, _sv_err):
                log.warning(f"Autopilot exec {exec_id}: skill materialize retryable "
                            f"({SKILL_REPULL_CAUSE}); task requeued for another "
                            f"engine/worker dispatch")
                return "requeued"
        except Exception as _re:
            log.warning(f"Autopilot exec {exec_id}: skill re-pull retry dispatch "
                        f"failed: {_re}")
    log.error(f"Autopilot exec {exec_id}: skill consistency refused: {_sv_err}")
    _finalize_autopilot_task(task_id, exec_id, 1, _sv_err)
    return "failed"


def _execute_autopilot_direct(repo_key, task, exec_id, agent_type, skill_name,
                              engine_id, backend, inst_name, ws, prompt,
                              repo_token, agent_display_name, env_extra, repository,
                              evt=None):
    from src.domains.runtime.pipeline.event_pipeline import _create_direct_task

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
                _outcome = _refuse_autopilot_skill_consistency(exec_id, task_id, _sv)
                _update_execution_result(
                    exec_id, "skipped" if _outcome == "requeued" else "failed",
                    error=skill_mismatch_error(_sv))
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
            SessionTmpdirFallbackError, ensure_session_tmpdir, verify_session_tmpdir)
        # Issue #7320：初始化/切换事件按引擎归属构建。
        env_extra.setdefault("GRAPE_ENGINE_NAME", backend or "")
        ensure_session_tmpdir(env_extra, f"autopilot-{exec_id}", workspace=ws)
        # Issue #6285 执行前校验：执行前再比一次工作区期望令牌与声明探针，块间清空即回退。
        verify_session_tmpdir(env_extra, workspace=ws)
    except SessionTmpdirFallbackError as _tmp_e:
        # Issue #7320：临时根声明失效且全部回退档不可用——任务无法在可用临时目录上执行。
        # 置 failed 并回写执行结果，不再把已消失/不可写的 TASK_TMPDIR 交给下游工具调用。
        _tmp_msg = f"[session_tmpdir_unavailable] 任务临时目录不可用：{_tmp_e}"
        log.error(f"Autopilot exec {exec_id}: {_tmp_msg}")
        _finalize_autopilot_task(task_id, exec_id, 1, _tmp_msg)
        _update_execution_result(exec_id, "failed", error=_tmp_msg)
        return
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

    try:
        from src.domains.runtime.engine.session_tmpdir import cleanup_session_tmpdir
        cleanup_session_tmpdir(env_extra)
    except Exception as _tmp_e:
        log.warning(f"Autopilot exec {exec_id}: session tmpdir cleanup failed: {_tmp_e}")
    _finalize_autopilot_task(task_id, exec_id, exit_code, final_text)
    try:
        _mu.finish(session_id="")
    except Exception as _ue:
        log.warning(f"Autopilot exec {exec_id}: usage finish failed: {_ue}")

def _execute_autopilot_remote(repo_key, task, exec_id, agent_type, skill_name,
                              engine_id, backend, inst_name, ws, prompt,
                              repo_token, agent_display_name, env_extra, repository, evt):
    from src.domains.runtime.engine.service import enqueue_task
    from src.domains.runtime.engine.engine_select import POOL_SOURCE_DIRECTED as _PS_DIRECTED
    from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir as _gaw
    from src.api.session_store import get_or_create_agent_session, get_or_create_issue_session
    from src.kernel.prompt_builder import _resolve_server_url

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
                _update_execution_result(exec_id, "failed", error=_msg, error_code=_code)
                return

    log.info(f"Autopilot exec {exec_id}: enqueuing remote agent={agent_type} engine={inst_name} pool_tag={_pool_tag}")

    # Issue #287/#4040：入队前预解析 skill_id。场景/自动化是仓库级共享配置，
    # 名字解析禁个人档（allow_user=False，只认 repo→official）；同名 user 技能
    # 不得被自动绑到 autopilot 任务。解析不中时降级 skill_id=0 + warning，不阻断入队。
    _skill_id = 0
    if skill_name:
        try:
            from src.domains.mgmt.public import resolve_skill_id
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
            user_id=task.get("created_by") or 0,
            repo_gitcode_token="",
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
    if exit_code is None:
        return _AUTOPILOT_EXIT_CODE_UNKNOWN, "exit_code unavailable: executor reported None"
    try:
        return int(exit_code), ""
    except (TypeError, ValueError):
        return (_AUTOPILOT_EXIT_CODE_UNKNOWN,
                f"exit_code unavailable: non-numeric {str(exit_code)[:40]!r}")


def _autopilot_failure_cause(exit_code, final_text: str, note: str = "") -> str:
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
    exit_code, _code_note = _coerce_exit_code(exit_code)
    try:
        from src.domains.runtime.engine.service import update_task_status
        update_task_status(
            task_id,
            "completed" if exit_code == 0 else "failed",
            exit_code=exit_code,
            result_text=final_text[:5000],
            completed_at=datetime.now(timezone.utc).isoformat(),
            cascade_trigger="sweeper",
        )
    except Exception as e:
        log.warning(f"Autopilot exec {exec_id}: update agent_tasks failed: {e}")

    findings_result = parse_findings(final_text)

    # result 只存 summary（不存原始工作日志），解析失败时降级存最后 500 字
    if findings_result["summary"]:
        _result_summary = findings_result["summary"]
    else:
        _result_summary = final_text[-500:] if final_text else ""

    status = "success" if exit_code == 0 else "failed"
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
            _ev_error = (f"deploy_evidence: {_evd.get('reason', '部署证据校验未通过')}; "
                         f"{_autopilot_failure_cause(exit_code, final_text, _code_note)}")
            log.info(f"Autopilot exec {exec_id}: deploy evidence failed -> {status} ({_evd.get('reason')})")
    _update_execution_result(exec_id, status,
                             result=_result_summary,
                             error=_ev_error,
                             findings_json=json.dumps(findings_result, ensure_ascii=False) if findings_result["findings"] else "")

    log.info(f"Autopilot exec {exec_id}: completed status={status} findings={len(findings_result['findings'])}")

    _notify_subscribers(_exec_task_id(exec_id), exec_id, status,
                        _result_summary, findings_result)

# result 判级 → 卡片模板色（§5.3）；执行失败/取消不查 result 直接红
_RESULT_TEMPLATE = {"ok": "green", "warning": "yellow", "error": "red", "": "grey"}

_RESULT_TITLE = {"ok": "✅ 任务执行完成", "warning": "⚠️ 任务执行完成（有需关注事项）",
                 "error": "❌ 任务执行需处理", "": "✅ 任务执行完成"}

_SEVERITY_EMOJI = {"high": "🔴", "medium": "🟡", "low": "🟢"}

def _autopilot_result_level(status: str, findings_result: dict) -> str:
    if status in ("failed", "cancelled"):
        return "error"
    _r = (findings_result or {}).get("result", "")
    return _r if _r in ("ok", "warning", "error") else ""

def build_exec_card(task_name: str, repo_key: str, exec_id: int, status: str,
                    result_summary: str, findings_result: dict, web_url: str) -> dict:
    _lvl = _autopilot_result_level(status, findings_result)
    _findings = (findings_result or {}).get("findings", [])
    _summary = (result_summary or "").strip() or (findings_result or {}).get("summary", "")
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
    body_elements = (
        [{"tag": "div", "text": {"tag": "lark_md", "content": _summary or notify_text[:200]}}]
        + _lark_findings_elements(_findings)
        + [{"tag": "hr"}]
        + [{"tag": "div", "fields": [
            {"is_short": True, "text": {"tag": "lark_md", "content": f"**仓库**\n{repo_key or '-'}"}},
            {"is_short": True, "text": {"tag": "lark_md", "content": f"**产出问题**\n{len(_findings)} 个"}}]}]
        + ([{"tag": "button", "text": {"tag": "plain_text", "content": "查看问题详情"},
             "type": "primary", "behaviors": [{"type": "callback", "value": {
                 "cmd": "/finding-list", "exec_id": exec_id}}]}] if _findings else [])
        + ([{"tag": "button", "text": {"tag": "plain_text", "content": "网页详情 ↗"},
             "behaviors": [{"type": "open_url", "default_url": web_url}]}] if web_url else [])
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
        # 抢占通知权（幂等）：失败=已通知或表缺列
    try:
        with _rt_cursor_for("runtime", write=True) as c:
            cur = c.execute("UPDATE autopilot_executions SET notified=1 WHERE id=? AND notified=0",
                            (exec_id,)).rowcount
        if not cur:
            return
        from src.domains.mgmt import public as _mgmt_public
        rows = _mgmt_public.autopilot_subscribers_any(task_id)
        if not rows:
            return
        _task_name = rows[0][1] or f"task-{task_id}"
        _repo_key = rows[0][2] or ""
        _web_url = ""
        try:
            from src.kernel.prompt_builder import _resolve_server_url
            _web_url = f"{_resolve_server_url(0)}/autopilot"
        except Exception:
            pass
        card = build_exec_card(_task_name, _repo_key, exec_id, status,
                               result_summary, findings_result, _web_url)
        # 触达链：本人 bot + open_id（复用 issues_center 既有函数，不回落他人 bot）
        from src.domains.runtime.issues_center import _get_feishu_open_id_by_user_id, _resolve_user_chat_bot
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
                api = feishu_api(ctx.app_id) if ctx is not None else None
                _coro = _run_autopilot_notify(ctx, api, user_id, open_id,
                                              card, task_id, exec_id)
                if _loop is not None:
                    _loop.create_task(_coro)
                else:
                    asyncio.run(_coro)
            except Exception as e:
                log.warning(f"[autopilot-notify] task={task_id} exec={exec_id} user={user_id} "
                            f"resolve failed: {e}")
    except Exception as e:
        log.warning(f"[autopilot-notify] task={task_id} exec={exec_id} notify failed: {e}")

def _update_execution_result(exec_id: int, status: str, result: str = "",
                             error: str = "", findings_json: str = "", error_code: str = ""):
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
    _code = getattr(exc, "error_code", "") or ""
    if _code:
        return str(_code)
    if _BUSY_LOG_FINGERPRINT in str(exc or ""):
        return ERROR_REPO_DISPATCH_BUSY
    return ""


def _classify_env_error(error_code: str, error: str) -> str:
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
    _now = now if now is not None else _scheduler_now()
    delay = _failure_accounting.compute_backoff_seconds(
        max(int(consecutive_failures or 1), 1),
        _cron_period_seconds(cron_expr), _BACKOFF_CAP_SECONDS)
    return (_now + timedelta(seconds=delay)).isoformat()


def _json_list(raw) -> list:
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
        _tmp_blocked: list = []
        out["healthy"] = _filter_by_tmp_headroom(
            [m for m in out["members"] if _health_ok(m)], blocked=_tmp_blocked)
        out["tmp_blocked"] = _tmp_blocked
        out["engine_ids"] = [m.get("runtime_id") for m in out["members"]]
    except Exception as e:
        out["error"] = str(e)
        log.warning(f"Autopilot: probe task binding failed: {e}")
    return out


def _binding_failure_code(probe: dict) -> tuple[str, str]:
    if not probe or probe.get("error") or not probe.get("mode") or probe.get("healthy"):
        return ("", "")
    _blocked = [b for b in probe.get("tmp_blocked") or [] if b]
    _members = [m for m in probe.get("members") or [] if m]
    _blocked_ids = {b[0] for b in _blocked if b}
    _member_ids = {m.get("runtime_id") for m in _members if m}
    _all_tmp_blocked = bool(_member_ids) and _member_ids <= _blocked_ids
    if _members and _blocked and _all_tmp_blocked:
        _worst = max((float(b[1]) for b in _blocked if len(b) > 1), default=0.0)
        _threshold = max((float(b[2]) for b in _blocked if len(b) > 2), default=0.9)
        _label = probe.get("uids") if probe.get("mode") == "uid" else probe.get("ids")
        return (ERROR_TMP_HEADROOM_EXHAUSTED,
                f"task engines {_label} /tmp usage {_worst:.1%} >= {_threshold:.0%} "
                f"(available <{max(1 - _threshold, 0.0):.0%}), dispatch refused; "
                f"{_TMP_HEADROOM_LOG_FINGERPRINT}")
    if probe.get("members"):
        _is_uid = probe.get("mode") == "uid"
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
    uids = _json_list(task.get("engine_runtime_uids")) if task else []
    if uids:
        return json.dumps([str(u) for u in uids if str(u or "").strip()])
    ids = _json_list(task.get("engine_runtime_ids")) if task else []
    return json.dumps(ids) if ids else "[]"


def _backoff_active(task: dict, now=None) -> bool:
    until = _parse_iso_aware(task.get("backoff_until") or "")
    if until is None:
        return False
    return (now if now is not None else _scheduler_now()) < until

_EXEC_TERMINAL_STATUSES = ("success", "failed", "cancelled", "skipped")

# 库级单飞 MySQL 命名锁（连接级 GET_LOCK）等待上限。并发主控同时到点派发时，
# 后者在这一步串行等待前者「查重+插入」完成，而不是各自快照读后重复插入。
_AUTOPILOT_SINGLE_FLIGHT_LOCK_TIMEOUT = 10


def _autopilot_run_active_clause(alias: str = "e") -> str:
    return (f"{alias}.status NOT IN (" +
            ",".join("?" * len(_EXEC_TERMINAL_STATUSES)) + ")")


def _active_autopilot_run(task_id: int) -> dict:
    """同任务是否还有未收口的执行（与库级单飞同一判据）。

    单飞在派发协程里拒绝时，触发接口早已返回成功，用户既看不到新记录、也不知道是谁
    占着槽位；把同一判据前移到触发入口，才能把占用方直接告诉调用方。

    两张表都归 runtime 域（configs/table_ownership.json：agent_tasks / autopilot_executions），
    一律走 `_rt_cursor_for("runtime")` 与 `_single_flight_insert` 同源；三库拓扑下进程库
    没有 agent_tasks，走进程库会查空/1146，探测永远落空。

    探针仅作提示：两次读不在同一快照内，窗口期间新建的执行仍由派发侧库级单飞
    （`_single_flight_insert`）权威拒绝；探测失败同样 fail-open 交回单飞。
    """
    _exec_ph = ",".join("?" * len(_EXEC_TERMINAL_STATUSES))
    _task_ph = ",".join("?" * len(ACTIVE_TASK_STATUSES))
    try:
        with _rt_cursor_for("runtime") as c:
            row = c.execute(
                "SELECT id, status, started_at, created_at FROM autopilot_executions "
                f"WHERE task_id=? AND status NOT IN ({_exec_ph}) "
                "ORDER BY id DESC LIMIT 1",
                (int(task_id), *_EXEC_TERMINAL_STATUSES)).fetchone()
    except Exception as e:
        log.warning(f"Autopilot: active-run probe failed for task {task_id}: {e}")
        return {}
    if row:
        return {"kind": "execution", "id": int(row[0]), "status": row[1] or "",
                "since": row[2] or row[3] or ""}
    try:
        with _rt_cursor_for("runtime") as c:
            at = c.execute(
                "SELECT id, status, started_at FROM agent_tasks "
                f"WHERE issue_id=? AND status IN ({_task_ph}) "
                "ORDER BY created_at DESC LIMIT 1",
                (f"{_AUTOPILOT_ISSUE_ID_PREFIX}{int(task_id)}", *ACTIVE_TASK_STATUSES)
            ).fetchone()
    except Exception as e:
        log.warning(f"Autopilot: active agent-task probe failed for task {task_id}: {e}")
        return {}
    if at:
        return {"kind": "agent_task", "id": str(at[0]), "status": at[1] or "",
                "since": at[2] or ""}
    return {}


# 「YYYY-MM-DDTHH:MM:SS」前 19 字符即秒精度时间戳（去掉微秒/时区尾巴供提示展示）
_ISO_TS_SECONDS_LEN = 19


def _active_run_message(active: dict) -> str:
    """未收口运行的对外文案（前端直接展示在触发失败的提示里）。"""
    _since = str(active.get("since") or "")[:_ISO_TS_SECONDS_LEN].replace("T", " ")
    _who = (f"agent 任务 {active.get('id')}" if active.get("kind") == "agent_task"
            else f"执行记录 {active.get('id')}")
    _tail = f"，开始于 {_since}" if _since else ""
    return (f"该任务仍有未结束的运行（{_who}，状态 {active.get('status') or '未知'}{_tail}）；"
            "等它结束或先终止后再触发")


def _single_flight_lock_name(task_id: int) -> str:
    return f"grape:autopilot:exec:single_flight:{int(task_id)}"


def _single_flight_insert(task_id: int, agent_type: str, params_json: str,
                          now_str: str) -> int:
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
    now_str = datetime.now().astimezone().isoformat()
    _assert_autopilot_executions_table()
    try:
        if single_flight:
            return _single_flight_insert(task_id, agent_type, params_json, now_str)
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
    _update_execution_result(exec_id, status, result=result, error=error)

def _update_task_run_info(task_id: int, next_run: str):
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
    if error_code not in _ENV_FAILURE_CODES:
        # Issue #6694：普通失败无「离线时长」语义——硬套 0s 会让值守读成刚掉线。
        return "unknown", "不适用（非环境性失败）"
    secs = int(offline_seconds)
    if error_code == ERROR_BINDING_STALE and secs <= 0:
        return "unknown", "未知（绑定失效，无在线时长）"
    return str(secs), f"{secs}s"


def _alert_task_failure(task: dict, exec_id: int, error_code: str, error: str,
                        consecutive_failures: int, circuit_paused: bool,
                        offline_seconds: float = 0.0) -> None:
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
    elif error_code in _ENV_FAILURE_CODES:
        guidance = ("请恢复绑定引擎（启动 worker / 修复引擎健康）后任务会自动解除暂停并续跑")
    else:
        # Issue #6694：普通失败（EXEC_FAILED_UNCLASSIFIED 等）误导成「恢复引擎」
        # 会让排查方向整体跑偏——指引去看 execution 失败详情。
        guidance = ("非环境性执行失败：请查看该任务最近一条 execution 的失败详情定位原因"
                    "（任务指令/依赖/上游服务）")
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
    except Exception as e:
        log.warning(f"[autopilot-alert] task={task_id} exec={exec_id} notify failed: {e}")


def _next_consecutive(task: dict, error_code: str) -> int:
    """同因失败计数归一：与上次 last_error_code 同因则 +1，否则重新从 1 起。

    计算委托 ``failure_accounting.next_consecutive``（与卡片节点重派共用唯一实现）。
    """
    return _failure_accounting.next_consecutive(
        task.get("last_error_code") or "",
        task.get("consecutive_failures") or 0,
        error_code)


def _record_failure_state(task: dict, error_code: str, consecutive: int, offline_since: str,
                          circuit_paused: bool, now) -> dict:
    """失败记账共享内核：五键失败状态（含退避 next_run）写库并回写内存 task。

    计数已由调用方经 `_next_consecutive` 归一；circuit 判定与离线语义因失败类别
    而异，各自算好传入，这里只负责一次性写齐（库与内存 task 同值，不出半写）。
    """
    task_id = task.get("id") or 0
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
    return state


def _handle_environmental_failure(task: dict, exec_id: int, error_code: str, error: str) -> dict:
    task_id = task.get("id") or 0
    now = _scheduler_now()
    same_cause = (task.get("last_error_code") or "") == error_code
    consecutive = _next_consecutive(task, error_code)
    offline_since = (task.get("offline_since") or "") if same_cause else ""
    offline_since = offline_since or now.isoformat()
    _since = _parse_iso_aware(offline_since)
    offline_seconds = max((now - _since).total_seconds(), 0.0) if _since else 0.0
    was_paused = bool(task.get("circuit_paused"))
    circuit_paused = was_paused or (
        consecutive >= _CIRCUIT_THRESHOLD
        and (error_code == ERROR_BINDING_STALE
             or offline_seconds >= _CIRCUIT_MIN_OFFLINE_SECONDS))
    state = _record_failure_state(task, error_code, consecutive, offline_since,
                                  circuit_paused, now)
    next_run = state["backoff_until"]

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


def _handle_normal_failure(task: dict, exec_id: int, error_code: str, error: str) -> dict:
    """Issue #6694：普通（非环境性）执行失败重试耗尽后的统一记账。

    与 `_handle_environmental_failure` 共享 `_next_consecutive` /
    `_record_failure_state` 记账内核（计数 / last_error_code / 退避 / 熔断 / 告警
    同构）。差异点：不追踪 offline_since 与离线时长（普通失败的原因不在引擎
    在线性上，告警文案走非环境性口径）；熔断只看连续同因计数达
    `_CIRCUIT_THRESHOLD`（无绑定悬空/离线时长条件）；告警在熔断跃迁那一刻恰好
    一次。`error_code` 由调用方兜底为 `EXEC_FAILED_UNCLASSIFIED`，保证恒非空、
    可聚合。恢复与环境性共用 `_try_resume_task` 的绑定健康自愈。
    """
    task_id = task.get("id") or 0
    now = _scheduler_now()
    consecutive = _next_consecutive(task, error_code)
    was_paused = bool(task.get("circuit_paused"))
    circuit_paused = was_paused or consecutive >= _CIRCUIT_THRESHOLD
    state = _record_failure_state(task, error_code, consecutive, "", circuit_paused, now)
    next_run = state["backoff_until"]
    log.error(
        f"Autopilot task={task_id} exec={exec_id} status=failed error_code={error_code} "
        f"engine_ids={_task_binding_label(task)} consecutive_failures={consecutive} "
        f"circuit_paused={int(bool(circuit_paused))} backoff_until={next_run} "
        f"error={error or '(no detail)'}")
    if circuit_paused and not was_paused:
        _alert_task_failure(task, exec_id, error_code, error or "", consecutive, circuit_paused)
    return state


def _try_resume_task(task: dict) -> bool:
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
    task_id = task.get("id") or 0
    if task.get("circuit_paused"):
        if not _try_resume_task(task):
            return "paused"
    if not _is_cron_due(task.get("cron") or "", last_run):
        return "not-due"
    if _backoff_active(task):
        log.info(
            f"Autopilot: task {task_id} in failure backoff until "
            f"{task.get('backoff_until')} (error_code={task.get('last_error_code')}, "
            f"consecutive_failures={task.get('consecutive_failures')}), skip this tick")
        return "backoff"
    log.info(f"Autopilot: cron due for task {task_id} ('{task.get('name')}')")
    return "dispatch"

def _payload_scan_state(task: dict) -> tuple[str, str]:
    _instr = task.get("instruction") or ""
    _kinds = _payload_guard.blocked_kinds(_instr)
    if not _kinds:
        return ("", "")
    return (_MGMT_STATE_BLOCKED_PAYLOAD, "payload_rejected:" + ",".join(_kinds))


def _payload_dispatch_gate(task: dict) -> dict:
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
    return {
        "status": row[1] or "",
        "result_text": row[2] or "",
        "skill": row[4] or "",
        "env_extra": row[5] or "",
        "runtime_id": row[6] or 0,
    }

def _get_exec_agent_task(c, exec_id, agent_task_id="", started_at="", created_at=""):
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
        # Issue #6694：普通失败重试耗尽的收口标记（exec_id, 兜底错误码, 原因）——
        # 非空即走统一失败记账，计数不清零。
        _normal_failure = None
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

            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, _execute_autopilot_agent, task["repo_key"], task, exec_id)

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
                # Issue #6694：空 error_code 用 EXEC_FAILED_UNCLASSIFIED 占位（日志与
                # last_error_code 同一兜底口径），并标记普通失败交统一记账收口。
                _n_code = exec_error_code or EXEC_FAILED_UNCLASSIFIED
                _normal_failure = (exec_id, _n_code, exec_error)
                # 评审 CS3-05：统一记账在 _handle_normal_failure 内打汇总 ERROR，
                # 循环内此处只保留 WARNING 级明细，避免同次失败双 ERROR。
                log.warning(
                    f"Autopilot task={task_id} exec={exec_id} status={exec_status} "
                    f"error_code={_n_code} engine_ids={_task_binding_label(task)} "
                    f"consecutive_failures={int(task.get('consecutive_failures') or 0)} "
                    f"attempts={attempt + 1}/{max_retry + 1} max_retry={max_retry} "
                    f"retry_skip=\"{_retry_skip_reason(max_retry, attempt, exec_error_code)}\" "
                    f"error={exec_error or '<no cause recorded by executor>'}")
                break

        if _env_failure is not None:
            _env_exec_id, _env_code, _env_error = _env_failure
            _handle_environmental_failure(task, _env_exec_id, _env_code, _env_error)
        elif _normal_failure is not None:
            # Issue #6694：普通失败重试耗尽 → 统一失败记账（计数/退避/熔断/告警）。
            _n_exec_id, _n_code, _n_error = _normal_failure
            _handle_normal_failure(task, _n_exec_id, _n_code, _n_error)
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
            # 成功/跳过/取消/busy requeue → 清空退避与熔断状态。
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
    return _qbs_set_fragment()


def _has_no_session_redispatch(errs: list) -> bool:
    for e in errs:
        if isinstance(e, dict) and e.get("error_code") == NO_SESSION_REDISPATCH_CODE:
            return True
    return False


def _redispatch_no_session_task(c, tid: str, rid, evt_seq, pool_tag: str,
                                pool_type: str, agent_type: str, errs: list,
                                original_reason: str) -> bool:
    from src.domains.runtime.engine.transient_retry import TASK_ERROR_SLOTS
    from src.domains.runtime.agents.failure_info import claim_no_session_fail_seconds
    _CLAIM_NO_SESSION_FAIL_SECONDS = claim_no_session_fail_seconds()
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
    # Issue #6670：pending_self_report 无会话重派同样并入统一恢复预算，并拉黑上次
    # 认领引擎——否则该路径既不吃共享预算，回池后同一坏引擎还能再认领。
    from src.domains.runtime.engine.recovery_budget import recovery_increment_sql
    _recovery_inc = recovery_increment_sql(_cols)
    if rid and int(rid) > 0:
        try:
            from src.domains.runtime.engine.backend_health import (
                note_no_session_blacklist)
            note_no_session_blacklist(
                c, int(rid),
                detail=f"task {tid} no engine session for "
                       f">{_CLAIM_NO_SESSION_FAIL_SECONDS}s (pending_self_report)")
        except Exception as _be:
            log.debug(f"sweeper: no-session blacklist runtime {rid} failed: {_be}")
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
            f"runtime_id=0, {_rc_assign}{_recovery_inc}, stream_ended=0, self_reported=0, "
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
                 f"{_CLAIM_NO_SESSION_FAIL_SECONDS}s -> redispatched once "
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
    from src.domains.runtime.engine.service import update_task_status
    from src.domains.runtime.event_store import update_event_complete
    from src.domains.runtime.agents.failure_info import claim_no_session_fail_seconds
    _CLAIM_NO_SESSION_FAIL_SECONDS = claim_no_session_fail_seconds()
    _cutoff_ts = datetime.now(timezone.utc).timestamp() - PENDING_SELF_REPORT_TIMEOUT_SECONDS
    # 「从未真正执行」的短阈值：pending_self_report + runtime_session_id 为空
    # （引擎会话从没建起来）说明任务被认领后根本没跑，不必等 90 分钟自报窗口。
    # 实测：116 上残留的旧代码 agent 抢到任务后既不建会话也不产出消息，事件层 sweeper
    # 30 分钟就判 failed，而任务要挂 90 分钟 —— 需求在「处理中」白白多躺一小时。
    _cutoff_short = datetime.now(timezone.utc).timestamp() - _CLAIM_NO_SESSION_FAIL_SECONDS
    _now = datetime.now(timezone.utc).isoformat()
    _reason = (f"[PENDING_SELF_REPORT_TIMEOUT] worker 在 {PENDING_SELF_REPORT_TIMEOUT_SECONDS}s 内未自报完成/失败"
               f"且执行流静默超 {_PENDING_STREAM_ACTIVE_WINDOW_SECONDS}s"
               f"（pending_self_report 超时），判 timeout_failed")
    _reason_no_session = (f"[PENDING_NO_SESSION_TIMEOUT] 任务认领后没有留下任何执行痕迹"
                          f"（runtime_session_id/issue 会话指针为空、task_messages 无记录），"
                          f"{_CLAIM_NO_SESSION_FAIL_SECONDS}s 内无任何进展，判 timeout_failed"
                          f" —— 通常意味着认领方跑的是旧代码或引擎 spawn 失败")
    # Issue #3635：已自动重派一次仍无会话 → 终态（不再重派，审计可追溯）。
    _reason_no_session_after_redispatch = (
        f"[PENDING_NO_SESSION_TIMEOUT] 任务认领后无执行痕迹，已按 Issue #3635 自动重派 "
        f"{NO_SESSION_REDISPATCH_MAX} 次仍无任何进展（再次超过 "
        f"{_CLAIM_NO_SESSION_FAIL_SECONDS}s），判 timeout_failed")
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
            from src.domains.runtime.engine.recovery_budget import (
                has_recovery_budget, max_recovery_attempts, recovery_select_expr)
            _recovery_available = has_recovery_budget(_cols)
            _recovery_sel = recovery_select_expr(_cols)
            c.execute(
                "SELECT id, event_seq, runtime_id, pending_since, runtime_session_id, "
                "self_reported, issue_session_id, errors, pool_tag, pool_agent_type, agent_type, "
                f"{_rc_sel}, {_recovery_sel} "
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
                _has_session = _task_has_execution_trace(c, _r[0], _r[4], _r[6])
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
                # 无会话任务按短阈值（90s）先重派，不等完整 660s 自报窗口；有会话
                # 才用长窗口（执行流可能仍在跑，早判死会误杀）。
                _limit = _cutoff_ts if _has_session else _cutoff_short
                if float(_ts) > _limit:
                    continue
                _errs = parse_task_errors(_r[7])
                try:
                    _redispatch_count = int(_r[11] or 0)
                except (TypeError, ValueError):
                    _redispatch_count = 0
                try:
                    _recovery_used = int(_r[12] or 0)
                except (TypeError, ValueError):
                    _recovery_used = 0
                _already_redispatched = (
                    _has_no_session_redispatch(_errs)
                    or _redispatch_count >= NO_SESSION_REDISPATCH_MAX)
                # 统一恢复预算：no-progress 已消耗的额度同样限制本路径重派。
                _budget_ok = (not _recovery_available
                              or _recovery_used < max_recovery_attempts())
                # Issue #3635：600s 无会话先自动重派一次；重派仍无会话才终态。
                # 仅当尚在完整自报窗口（< PENDING_SELF_REPORT_TIMEOUT）内才重派——
                # 已挂满 90 分钟的任务重派也无意义，直接按原逻辑判死。
                # 只对带 issue_session_id 的流水线任务重派：无会话标识的历史/直连任务
                # 无法按会话语义重建执行，保持既有判死语义。
                if (not _has_session and not _already_redispatched and _budget_ok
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
                    # Issue #6573：事件终态写不得复用他任务 seq。任务自身（同仓库/同 Issue/
                    # 同角色）才可写；历史错位行在 update_task_status 已跳过级联，此处同样
                    # 跳过，避免把本任务的 timeout 写进另一台引擎的事件。
                    _owns_evt = True
                    try:
                        from src.domains.runtime.engine.service import (
                            get_task as _gt,
                            event_seq_owned_by_other_task as _own_chk,
                        )
                        _t = _gt(tid) or {}
                        with db_lock:
                            _occ = _own_chk(
                                db.cursor(), evt_seq,
                                repo_key=_t.get("repo_key") or "",
                                issue_id=_t.get("issue_id") or "",
                                agent_type=_t.get("agent_type") or "",
                                exclude_task_id=tid)
                        if _occ:
                            _owns_evt = False
                            log.warning(
                                "pending timeout: event_seq unmapped, skip event sync "
                                f"task_id={tid} event_seq={evt_seq} "
                                f"occupied_task_id={_occ.get('task_id') or '-'} "
                                "(seq owned by another task; not reusing it, Issue #6573)")
                    except Exception as _owe:
                        log.warning(f"pending timeout: ownership guard skipped seq={evt_seq}: {_owe}")
                    if _owns_evt:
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
                                        "stalled": False, "completion_reason": "timeout"})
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
    import json as _json

    out = {"status": "skipped", "cwd": cwd or "", "detail": "", "missing": []}
    try:
        from src.domains.runtime.engine import repogit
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
        if not base or not os.path.isdir(base):
            out["status"] = "deferred"
            out["detail"] = "repo base absent; defer rebuild to execution path"
            return out
        _rebuilt = False
        if not (os.path.isdir(ws) and os.path.exists(os.path.join(ws, ".git"))):
            _token = _requeue_task_token(repo_key, task_id)
            _delivery_info: dict = {}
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
                _write_skill_fallback(skill_root, skill, _fallback_name)
            elif _mat_status == "degraded":
                out.update(status="not_ready", missing=[".skills/" + skill],
                           detail=("skill materialize degraded: "
                                   f"{_mat.get('detail') or 'binding skill unavailable'}"))
                return out
            _rebuilt = True
            # 2b) 一致性门禁直接消费物化入口写回 evt 的结论（direct/worker 同一判定入口）。
            # 此处不再另起一次 verify：那样会漏传引擎原生缓存目录，绑定技能只落在引擎缓存
            # 时就被判 not_ready，每次重派复现同一个假失败。
            try:
                from src.domains.runtime.engine.skill_materialize import (
                    SKILL_CONSISTENCY_KEY)
                _sv = evt.get(SKILL_CONSISTENCY_KEY) or {}
                if not _sv:
                    log.warning(f"no_progress: requeue preflight skill consistency "
                                f"verdict missing task {task_id}; degraded pass")
                    # 物化异常未写结论时无可就地 verify——留痕任务级 errors，
                    # 静默放行要可审计。
                    try:
                        from src.domains.runtime.engine.transient_retry import (
                            _append_task_error)
                        _append_task_error(task_id, {
                            "code": "skill_consistency_verdict_missing",
                            "message": "requeue preflight passed without a skill "
                                       "consistency verdict (materialize entry "
                                       "did not write a conclusion)",
                        })
                    except Exception as _ae:  # noqa: BLE001 - 留痕失败不阻断放行
                        log.warning(f"no_progress: verdict-missing error entry "
                                     f"write failed task {task_id}: {_ae}")
                out["skill_source"] = _sv.get("source") or ""
                if _sv.get("ok") is False:
                    out.update(status="not_ready", missing=[".skills/" + skill],
                               detail=f"skill consistency rejected: {_sv.get('reason') or ''}")
                    return out
            except Exception as _sv_e:
                log.warning(f"no_progress: requeue preflight skill consistency "
                            f"verdict read failed task {task_id}: {_sv_e}")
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


def _switch_target_claimable(runtime_id) -> bool:
    """重派换引擎的候选必须在线健康且通过认领闸门（熔断/会话）。

    探测失败按不可认领处理：宁可交回池派发，也不把任务钉到可能无人认领的引擎上。
    """
    try:
        rid = int(runtime_id or 0)
        if rid <= 0:
            return False
        from src.domains.runtime.engine.engine_select import (
            _engines_by_ids, _health_ok, _norm_repo, load_engine_selection,
        )
        members = _engines_by_ids([rid], _norm_repo(""), load_engine_selection())
        if not members or not _health_ok(members[0]):
            return False
        from src.domains.runtime.engine import backend_health as _bh
        return bool(_bh.claim_allowed(rid))
    except Exception as e:  # noqa: BLE001 - 探测失败退回池派发，不阻断重派
        log.debug(f"no_progress: switch target claimability probe failed for "
                  f"{runtime_id}: {e}")
        return False


def _requeue_no_progress(task_id, started_at, diagnostic, exec_mode: str = "",
                         switch_to: int = 0) -> bool:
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
        # Issue #6720：已产出交棒（handoff status=ok）的任务跳过回炉——交棒落库后
        # 进程可能仍在收尾，回炉会打断已完成的执行并重复派发下游。判据走结构化
        # 交接事件，不匹配文案。
        try:
            from src.domains.runtime.handoff_guard import (
                check_task_handoff, STATUS_OK as _HG_STATUS_OK)
            _handoff_task = {
                "id": task_id,
                "event_seq": _snapshot[0],
                "agent_type": _snapshot[5],
                "repo_key": _snapshot[6],
                "issue_id": _snapshot[7],
                "skill": _snapshot[8],
                "started_at": started_at,
            }
            if str(check_task_handoff(_handoff_task).get("status") or "") == _HG_STATUS_OK:
                log.info(f"no_progress: task {task_id} already produced handoff, "
                         f"skip requeue (Issue #6720)")
                return False
        except Exception as _he:  # noqa: BLE001 - 判定失败退回既有回炉口径
            log.debug(f"no_progress: handoff check skipped task={task_id}: {_he}")
        # Issue #5273：回炉闸门（CAS 复核：仍是同一 running 执行代次）先于终止——回炉被
        # 跳过时不得 abort active 接管 / bump generation / 广播 terminated。确认后终止旧实例，
        # 仍必须早于 #5161 工作区预检/回炉事务（保持「终止 → 重建 → 回炉」顺序），
        # 否则重建期间旧实例仍持权可写。异常不阻断重派主路径。
        _gate = _peek_requeue_row(task_id, started_at)
        if not _gate:
            return False
        from src.domains.runtime.engine.takeover import terminate_for_requeue_safe
        _terminate_out = terminate_for_requeue_safe(
            task_id, reason="no_progress_requeue",
            actor="scheduler/no_progress",
            expected_started_at=started_at)
        # Issue #7006：重签失败必须可见——token_reissued=False 时记录快照清空结果，
        # 供上游确认本次回炉后执行侧会自愈补签，或在不带废 token 起跑时由 runtime_blocked 归因。
        if _terminate_out.get("token_reissued") is False:
            log.warning(f"no_progress: task {task_id} requeue reissue failed; "
                        f"token_snapshot={_terminate_out.get('token_snapshot') or 'unknown'}, "
                        "next execution self-heals via env sync or fails fast")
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
            errs = [e for e in errs
                    if not (isinstance(e, dict)
                            and e.get("error_code") == "NO_PROGRESS_HEARTBEAT_ALIVE")]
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
            # Issue #6670：no-progress 重派同样消耗统一恢复预算（no-session 共用）。
            _rq_cols = _scheduler_agent_task_columns()
            from src.domains.runtime.engine.recovery_budget import (
                recovery_increment_sql)
            _recovery_sql = recovery_increment_sql(_rq_cols)
            # Issue #6792：重派优先换到另一台引擎（仅显式引擎集合时由 select_switch_engine
            # 给出具体 id）；未给目标时回 0，交回原「广播/任领」派发路径。
            _target_rid = int(switch_to or 0)
            c.execute(
                "UPDATE agent_tasks SET status='queued', started_at=NULL, runtime_id=?, "
                "attempts=COALESCE(attempts,0)+1, stream_ended=0, self_reported=0, "
                "exit_code=NULL, result_text='', pool_tag=?, pool_agent_type=?, "
                "created_at=?, errors=?"
                f"{_recovery_sql}{_qbs_sql} "
                "WHERE id=? AND status='running' "
                "AND (started_at=? OR (started_at IS NULL AND ? IS NULL))",
                (_target_rid, _tag, _pool_type, datetime.now(timezone.utc).isoformat(),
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

_STUCK_ACTIVE_STATUSES = ("queued", "dispatched", "running", "pending_self_report")

# Issue #3741（PR #2160 复审 Required）：判定「exec 与任务当前执行是否同一轮」的时间容差。
# agent_tasks.started_at 是 claim 时刻、autopilot_executions.started_at 是派发时刻，
# 同一轮两者本就相差数秒且不相等；容差只用来吸收这两个时钟的落库间隔，不用于放宽
# 「重派后新执行」的识别（重派/重新 claim 相隔至少一个 no_progress 阈值，远大于 5s）。
_ROUND_CLOCK_TOLERANCE_SECONDS = 5.0


def _exec_and_task_same_round(exec_started_at, exec_terminal_at, task_started_at) -> bool:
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


def _finalize_running_task(task_id, started_at, diagnostic, *, status,
                           failure_phase, log_tag, result_text=None):
    """乐观 started_at 收口公共核：读 running 行→追加诊断→CAS 写终态→落库后二次确认。

    返回 ``(runtime_id, errs)`` 表示本次确为终态写者；返回 ``None`` 表示该执行
    已被并发收口（或读/写失败），调用方不得再做后续 exec/指标副作用。
    """
    from src.domains.runtime.engine.transient_retry import (
        TASK_ERROR_SLOTS, parse_task_errors,
    )
    try:
        from src.domains.runtime.engine.service import update_task_status
    except Exception as e:
        log.warning(f"{log_tag}: import update_task_status failed: {e}")
        return None
    try:
        with db_lock:
            row = db.cursor().execute(
                "SELECT errors, runtime_id FROM agent_tasks "
                "WHERE id=? AND status='running' "
                "AND (started_at=? OR (started_at IS NULL AND ? IS NULL))",
                (task_id, started_at, started_at)).fetchone()
            if not row:
                return None
            _raw_errors, _runtime_id = row
            errs = parse_task_errors(_raw_errors)
            errs.append(dict(diagnostic))
    except Exception as e:
        log.warning(f"{log_tag}: finalize task {task_id} read failed: {e}")
        return None
    try:
        update_task_status(
            task_id, status, exit_code=-1,
            completed_at=datetime.now(timezone.utc).isoformat(),
            errors=json.dumps(errs[-TASK_ERROR_SLOTS:], ensure_ascii=False),
            # 只有真给了文案才写：传 None 时保持既有 result_text 不动（架构复审 O1）。
            **({} if result_text is None else {"result_text": result_text}),
            failure_phase=failure_phase,
            cascade_trigger="sweeper",
            # 与扫描条件同源的乐观条件：本轮观察到的执行（started_at）仍是当前执行才收口
            # [ghost-running] started_at 缺失的幽灵态用 IS NULL 语义匹配，传
            # `started_at=?`（None）在 SQL 里恒假，收口会静默失败、行永远留着。
            expect_started_at=(None if not str(started_at or "").strip() else started_at),
            expect_started_at_is_null=(not str(started_at or "").strip()))
    except Exception as e:
        log.warning(f"{log_tag}: finalize task {task_id} failed: {e}")
        return None
    # 并发确认：worker 在「读到 running」与「写终态」之间完成时，update_task_status
    # 的终态幂等会跳过 → 不得再把对应的 success exec 误改为 failed。
    try:
        with db_lock:
            _after = db.cursor().execute(
                "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    except Exception:
        return None
    if not _after or (_after[0] or "") != status:
        return None
    return _runtime_id, errs


def _no_progress_result_text(diagnostic) -> str:
    """无进展收口的 result 文案：一句话说清「按哪条判据、等了多久、还差什么」。

    只取诊断槽里已有的字段（`reason` / `stall_kind` / 各类年龄 / 重派轮次），不重新
    读库、不重新判定——收口文案必须与写进 errors 的那条诊断同源，否则两处口径会漂移。
    """
    _d = diagnostic or {}

    def _age(key):
        _v = _d.get(key)
        return "-" if _v is None else f"{_v}s"

    return (
        f"NO_PROGRESS({_d.get('reason') or 'no_progress'}): "
        f"stall_kind={_d.get('stall_kind') or '-'} "
        f"silent={_age('silent_sec')} threshold={_age('threshold')} "
        f"last_effective_progress={_age('last_effective_progress_sec')} "
        f"last_tool_call={_age('last_tool_call_sec')} "
        f"last_reasoning={_age('last_reasoning_sec')} "
        f"tool_open={_age('last_tool_open_sec')} "
        f"heartbeat={_age('heartbeat_age')} "
        f"requeues={_d.get('requeues', _d.get('attempt', '-'))}/{_d.get('limit', '-')}")


def _finalize_no_progress(task_id, started_at, diagnostic) -> bool:
    # Issue #4902：无进展收口落 stalled 终态语义；若 errors 含确定性写权限
    # 阻断证据，finish_reason 由终端推导归入 blocked_permission。
    _final = _finalize_running_task(
        task_id, started_at, diagnostic,
        status="failed", failure_phase="stalled", log_tag="no_progress",
        result_text=_no_progress_result_text(diagnostic))
    if _final is None:
        return False
    _runtime_id, errs = _final
    # Issue #4846：收口归属 = 当前 runtime_id（仍在引擎上执行时）优先，
    # 否则回退重派时保留在 errors 诊断槽的 last_runtime_id——重派归零后
    # 未被再认领的任务据此回填，凭据/设备两聚合视图可见、失败指标归因非 0。
    _last_rid = int(_runtime_id or 0) or _last_runtime_id_from_errors(errs)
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
    global _NO_PROGRESS_SCAN_FAILURE_STREAK
    _NO_PROGRESS_SCAN_FAILURE_STREAK = 0


def _no_progress_repeat_window(threshold, repeat_steps, explicit_window=0) -> float:
    from src.domains.runtime.engine.task_timeout import REPEAT_STEP_BUDGET_SECONDS
    _explicit = float(explicit_window or 0)
    if _explicit > 0:
        return _explicit
    return max(float(threshold), float(repeat_steps or 0) * REPEAT_STEP_BUDGET_SECONDS)


def _no_progress_termination_enabled(task) -> bool:
    from src.domains.runtime.engine import task_timeout as tt
    try:
        return tt.no_progress_enabled(task or {}, tt.load_timeout_config())
    except Exception:
        return True


def _task_no_progress_gate(task_id) -> bool:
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
    from src.domains.runtime.engine import liveness
    from src.domains.runtime.engine.task_activity import epoch_of, progress_timestamps

    # Issue #5165 复审：进展判据排除 heartbeat 事件——四类时间戳里
    # last_effective_progress_at 只认工具调用/消息产出，不会把周期心跳洗成进展。
    # Issue #5222 复审 F2：sweeper 同一轮已读过四类时间戳，复用传入值——
    # 重复调用会让每任务每轮多 4 次 SELECT，运行任务多时拉长整轮扫描。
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
    if repeated:
        return "repeated_step"
    if no_activity:
        return "no_activity"
    stall_reason = str((stall or {}).get("stall_reason") or "")
    return stall_reason.split("+", 1)[0] if stall_reason else "no_activity"


def _append_non_lethal_diagnostic(tid, *, code, silent_sec, threshold, errs, payload,
                                  log_msg: str = "") -> None:
    """非致命 verdict 的「只诊断」路径：按 error_code 去重写一条诊断 + 一条 log.info。

    reasoning 豁免（#6726）、工具在飞（#6614）、子进程活动（#6466）三处骨架曾逐字
    复制，再加一种非致命 verdict 就会多一份拷贝，漏改一处即诊断口径分叉（复审
    CS1-14）。开关关闭时的 NO_PROGRESS_DISABLED 由调用方先处理——它只留一次且不写
    业务诊断，口径不同。
    """
    from src.domains.runtime.engine.transient_retry import _append_task_error

    if not any(isinstance(e, dict) and e.get("error_code") == code for e in errs):
        try:
            _append_task_error(tid, {
                "error_code": code,
                "task_id": tid,
                "silent_sec": round(silent_sec),
                "threshold": threshold,
                **(payload or {})})
        except Exception as _nle:  # noqa: BLE001 - 诊断写入失败不得拖垮巡检
            log.warning(f"no_progress: {code} diagnostic failed for {tid}: {_nle}")
    if log_msg:
        log.info(log_msg)


def _append_disabled_diagnostic(tid, silent_sec, threshold, errs) -> None:
    """no_progress_enabled=false：每个任务只留一条 DISABLED 诊断，不重派不动状态。"""
    if any(isinstance(e, dict) and e.get("error_code") == "NO_PROGRESS_DISABLED"
           for e in errs):
        return
    from src.domains.runtime.engine.transient_retry import _append_task_error
    try:
        _append_task_error(tid, {
            "error_code": "NO_PROGRESS_DISABLED",
            "task_id": tid,
            "silent_sec": round(silent_sec),
            "threshold": threshold,
            "note": "no_progress_enabled=false: diagnostic only, no requeue"})
    except Exception as _de:
        log.warning(f"no_progress: disabled diagnostic failed for {tid}: {_de}")


#: 单任务耗时护栏（秒）：逐任务判定（含可选 repeated_tool_steps 查询）超预算即本轮
#: 跳过该任务并打点；批量时间戳读取按同一预算计时，超预算只打点提示。
_NO_PROGRESS_TASK_QUERY_BUDGET_ENV = "RUNTIME_NO_PROGRESS_TASK_QUERY_BUDGET_SECONDS"
_NO_PROGRESS_TASK_QUERY_BUDGET_DEFAULT = 2.0


def _no_progress_task_query_timeout() -> float:
    raw = os.environ.get(_NO_PROGRESS_TASK_QUERY_BUDGET_ENV)
    if raw is None or not str(raw).strip():
        return _NO_PROGRESS_TASK_QUERY_BUDGET_DEFAULT
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        log.warning(f"{_NO_PROGRESS_TASK_QUERY_BUDGET_ENV}={raw!r} 不是合法秒数，"
                    f"回落默认 {_NO_PROGRESS_TASK_QUERY_BUDGET_DEFAULT}")
        return _NO_PROGRESS_TASK_QUERY_BUDGET_DEFAULT
    return value if value > 0 else _NO_PROGRESS_TASK_QUERY_BUDGET_DEFAULT


def _sweep_no_progress_tasks(now_epoch=None) -> int:
    from src.domains.runtime.engine import task_timeout as tt
    from src.domains.runtime.engine import liveness as lv
    from src.domains.runtime.engine import no_progress_policy as _npp
    from src.domains.runtime.engine import timeout_policy as _tpol
    from src.domains.runtime.engine.task_activity import (
        progress_timestamps, repeated_tool_steps, last_heartbeat_epoch,
        collect_task_timestamps,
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
    _enforce_heartbeat = False
    try:
        _enforce_heartbeat = _tpol.heartbeat_enforce_after()
    except Exception:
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
            _np_cols = _scheduler_agent_task_columns()
            from src.domains.runtime.engine.recovery_budget import recovery_select_expr
            _np_recovery = recovery_select_expr(_np_cols)
            # Issue #6792：重派换引擎需要任务显式圈定的引擎集合；缺列时按空集降级，
            # 不阻断扫描（老库/测试替身）。
            _np_eids = ("pool_engine_ids" if "pool_engine_ids" in _np_cols else "NULL")
            c.execute(
                "SELECT id, event_seq, runtime_id, started_at, created_at, "
                "skill, repo_key, env_extra, errors, agent_type, "
                f"{_np_recovery}, {_np_eids} FROM agent_tasks WHERE status='running'")
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"no_progress: scan running tasks failed: {e}")
        _record_no_progress_scan_failure(e)
        return 0
    _reset_no_progress_scan_failure_streak()
    requeued = 0
    # Issue #7137：锁内只保留上面的 running 快照；逐任务读 task_messages 全部搬到
    # 锁外免锁读通道（bulk_read.reader：SQLite 短连接 WAL 并发读，MySQL 域连接不占
    # 进程锁）。先在锁外一次批量取回所有候选任务的时间戳，再逐任务做纯计算与短事务
    # 写入；个别任务读超护栏即本轮跳过并打点。
    candidates = []
    for row in rows or []:
        # Issue #6049：agent_type 纳入任务视图，供阈值配置链按 agent 放宽长任务。
        # 兼容测试替身/旧桩只返回 9 列的场景（缺列按空 agent_type 处理）。
        (tid, evt_seq, _rt_id, started_at, created_at, skill, repo_key,
         env_extra, errors) = tuple(row)[:9]
        agent_type = row[9] if len(row) > 9 else ""
        recovery_used = int(row[10] or 0) if len(row) > 10 else 0
        pool_engine_ids = row[11] if len(row) > 11 else None
        task = {"skill": skill or "", "repo_key": repo_key or "",
                "env_extra": env_extra or "{}", "agent_type": agent_type or "",
                "pool_engine_ids": pool_engine_ids}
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
                continue
            _started_missing = True
        silent_sec = now - _started.timestamp()
        if silent_sec < threshold:
            continue
        # Issue #3741：进展判据与活跃度判据并列——空转任务每 ~115s 仍写一条 tool_use，
        # 活跃度恒为 true，只有「连续 N 步 tool+input 指纹相同」才能识别。
        # 参与窗口与 threshold 解耦：115s/步时 660s 窗口只装得下约 5 步，8 步阈值永不命中。
        repeat_window = _no_progress_repeat_window(threshold, repeat_steps, repeat_window_cfg)
        candidates.append({
            "tid": tid, "evt_seq": evt_seq, "rt_id": _rt_id,
            "started_at": started_at, "started_ts": _started.timestamp(),
            "started_missing": _started_missing, "silent_sec": silent_sec,
            "task": task, "hb_key": (skill or "", repo_key or "", env_extra or "{}"),
            "errors": errors, "agent_type": agent_type,
            "recovery_used": recovery_used, "pool_engine_ids": pool_engine_ids,
            "enabled": enabled, "threshold": threshold, "limit": limit,
            "repeat_steps": repeat_steps, "repeat_window": repeat_window,
        })
    if not candidates:
        _npp.refresh_redispatch_success_metric(now)
        return 0
    from src.kernel.bulk_read import reader
    _query_budget = _no_progress_task_query_timeout()
    with reader("runtime") as _rc:
        _batch_t0 = time.monotonic()
        _batch = collect_task_timestamps(_rc, [c["tid"] for c in candidates])
        _batch_elapsed = time.monotonic() - _batch_t0
        if _batch_elapsed > _query_budget:
            log.warning(
                f"no_progress: batch timestamp read exceeded budget "
                f"({_batch_elapsed:.2f}s > {_query_budget:.2f}s)")
        if _batch is None:
            log.warning("no_progress: batch timestamp read failed -> fall back to "
                        "per-task reads")
        for _cand in candidates:
            tid = _cand["tid"]
            started_at = _cand["started_at"]
            _rt_id = _cand["rt_id"]
            _started_missing = _cand["started_missing"]
            silent_sec = _cand["silent_sec"]
            task = _cand["task"]
            errors = _cand["errors"]
            agent_type = _cand["agent_type"]
            recovery_used = _cand["recovery_used"]
            enabled = _cand["enabled"]
            threshold = _cand["threshold"]
            limit = _cand["limit"]
            repeat_steps = _cand["repeat_steps"]
            repeat_window = _cand["repeat_window"]
            repeated = None
            progress = None
            _t0 = time.monotonic()
            try:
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
                _batch_row = _batch.get(str(tid)) if _batch is not None else None
                if _batch_row and not _batch_row.get("needs_fallback"):
                    _task_hb_epoch = _batch_row.get("last_heartbeat_at")
                    _ts = _batch_row
                elif _batch is not None and _batch_row is None:
                    # 批量结果里没有该任务 = 本轮窗口内没有任何 task_messages；时间戳
                    # 全空是确定事实，不必再为它逐任务重查（否则零消息任务又退回 N 次查询）。
                    _task_hb_epoch = None
                    _ts = {}
                else:
                    _task_hb_epoch = last_heartbeat_epoch(_rc, tid)
                    _ts = progress_timestamps(_rc, tid)
                # 新 worker（有心跳字段）用 timeout_policy 的 stale 阈值（默认 3× 心跳
                # = 90s）；旧 worker 仍用既有 no_progress 阈值，避免升级期口径突变。
                _eff_threshold = float(threshold)
                _heartbeat_alive = False
                try:
                    if _task_hb_epoch is not None:
                        _hb_key = _cand["hb_key"]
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
                # Issue #7159：判据入口换成 enforcement_due（内含 classify_progress，
                # progress_verdict/stall_kind 仍是权威判死结论），心跳存活时的执法门
                # 由它给出的 due 决定——心跳只证明进程活着，不构成无限期豁免。
                progress = lv.enforcement_due(
                    now_epoch=now, since_epoch=_cand["started_ts"], threshold=_eff_threshold,
                    last_activity_at=_ts.get("last_activity_at"),
                    last_tool_call_at=_ts.get("last_tool_call_at"),
                    last_reasoning_at=_ts.get("last_reasoning_at"),
                    last_effective_progress_at=_ts.get("last_effective_progress_at"),
                    tool_open_since=_ts.get("tool_open_since"),
                    exemption_max_seconds=lv.reasoning_exemption_max(_eff_threshold),
                    # 执法下限以配置阈值为基数：_eff_threshold 被心跳 stale 窗收紧到心跳
                    # 周期量级，下限低于阈值等于阈值一到就执法（长任务在自己的合法静默里判死）。
                    enforce_floor_seconds=threshold)
                # Issue #4902 组合关系：stall_verdict = 心跳判据（heartbeat_missing）
                # + classify_progress 的有效进展判据（no_progress），同一份时间戳；
                # 仅用于诊断的 stall_reason/heartbeat_age 与 legacy 兼容窗口判定。
                # （权威判死结论取上面的 progress，窗口是该任务生效阈值。）
                _stall = _task_stall_verdict(_rc, tid, _rt_id, now,
                                             exec_mode=_exec_mode, ts=_ts)
                _progress_age = _stall.get("progress_age")
                # Issue #6614（REQ-D03）：可信心跳超窗时，`tool_running` 的有界豁免
                # 不得盖过心跳判据——两类豁免只豁免进展判据、不豁免心跳判据。
                _heartbeat_dead = bool(
                    _task_hb_epoch is not None
                    and not _heartbeat_alive
                    and _heartbeat_trustworthy(_rt_id, _exec_mode))
                no_activity = progress["progress_verdict"] == lv.PROGRESS_VERDICT_STALLED
                if not no_activity and repeat_steps > 0:
                    repeated = repeated_tool_steps(
                        _rc, tid, repeat_window, repeat_steps, now_epoch=now)
                # 护栏观测的是单个候选的判定耗时（读取已发生，无法中断）；超预算
                # 即本轮跳过该候选，防止后续写入拖长整轮扫描。
                _elapsed = time.monotonic() - _t0
                if _elapsed > _query_budget:
                    log.warning(
                        f"no_progress: task {tid} query budget exceeded "
                        f"({_elapsed:.2f}s > {_query_budget:.2f}s) -> skip this round")
                    continue
            except Exception as _sweep_err:  # noqa: BLE001 - 单任务排障失败不得拖垮整批扫描
                # 不能静默 continue：判据签名/数据漂移会伪装成「本任务无需回炉」
                #（Issue #2793 用例曾因 ts 参数漂移整批返回 0，却看不到任何痕迹）。
                log.warning(f"no-progress sweep skipped task {tid}: "
                            f"{type(_sweep_err).__name__}: {_sweep_err}")
                continue
            _verdict = (progress or {}).get("progress_verdict")
            if _verdict == lv.PROGRESS_VERDICT_PROGRESS and repeated is None:
                continue
            # Issue #6726：reasoning 持续流式（reasoning_active=true）是唯一豁免——不重派 /
            # 不耗尽 / 不判死。「无 reasoning 流」是判死三条件之一，指纹重复步（#3741）在
            # reasoning 仍流式时让位于任务总时长预算，否则会把长推理流误杀成 NO_PROGRESS_FAILED。
            # 豁免上限只决定诊断口径（reasoning_idle：窗内；reasoning_held：已超上限），
            # 收口交给 task_timeout。
            # Issue #6792：hold/redispatch/finalize 由公共层 stall_disposition 裁决。hold 即
            # reasoning 豁免，只落诊断不重派；其余裁决在后续分支执行重派或收口。
            errs = parse_task_errors(errors)
            # 重派计数存于 errors 槽位：上限按槽位数截断（超配上限后计数会被截断丢失 → 无限重派）
            limit = min(limit, TASK_ERROR_SLOTS)
            prior = [e for e in errs if isinstance(e, dict)
                     and e.get("error_code") == "NO_PROGRESS_REQUEUE"]
            _disposition = _npp.stall_disposition(progress, requeues=len(prior), limit=limit)
            if _disposition == _npp.DISPOSITION_HOLD:
                _reasoning_code = ("NO_PROGRESS_REASONING_HELD"
                                   if _verdict == lv.PROGRESS_VERDICT_STALLED
                                   else "NO_PROGRESS_REASONING_IDLE")
                if not enabled:
                    _append_disabled_diagnostic(tid, silent_sec, threshold, errs)
                    continue
                _append_non_lethal_diagnostic(
                    tid, code=_reasoning_code, silent_sec=silent_sec, threshold=threshold,
                    errs=errs,
                    payload={
                        "note": ("reasoning keeps streaming beyond exemption; held without "
                                 "requeue (kill requires no reasoning stream)"
                                 if _reasoning_code == "NO_PROGRESS_REASONING_HELD" else
                                 "reasoning keeps streaming without effective progress; "
                                 "diagnostic only (within exemption window, no requeue)"),
                        **lv.diagnostic_fields(progress)},
                    log_msg=(f"no_progress: task {tid} reasoning-active "
                             f"(no effective progress "
                             f"{progress.get('last_effective_progress_sec')}s / exemption "
                             f"{progress.get('reasoning_exemption_max_sec')}s) "
                             f"-> {_reasoning_code} (no requeue)"))
                continue
            # Issue #6466：无有效进展但任务仍有子进程活动（npm install 等长命令）
            # 时不回炉。任务总超时仍由 timeout sweep 收口，本豁免不延长寿命。
            if no_activity:
                try:
                    from src.domains.runtime.engine.child_activity import (
                        child_activity_active,
                    )

                    if child_activity_active(tid, now):
                        _append_non_lethal_diagnostic(
                            tid, code="NO_PROGRESS_CHILD_ACTIVE", silent_sec=silent_sec,
                            threshold=threshold, errs=parse_task_errors(errors),
                            payload={"note": ("child process active; stall requeue skipped "
                                               "this round (bounded by task timeout)")},
                            log_msg=(f"no_progress: task {tid} has child process activity "
                                     f"(silent {round(silent_sec)}s) -> skip requeue"))
                        continue
                except Exception as _ca_probe_e:  # noqa: BLE001 - 探测失败保持旧判据
                    log.debug(f"no_progress: child activity probe failed for {tid}: "
                              f"{_ca_probe_e}")
            # Issue #6614：工具在飞（引擎正在等一条长命令/长终端输出）是云沙箱与
            # opencode 这类长命令分支唯一的非致命信号——这些分支没有 executor 的进程
            # 心跳，工具在飞期间也没有任何新进展。只写诊断、不重派；超过在飞上限后
            # verdict 转 stalled，回到原判死/重派路径（有界豁免，不是永不判死）。
            if (_verdict == lv.PROGRESS_VERDICT_TOOL_RUNNING and repeated is None
                    and not _heartbeat_dead):
                errs = parse_task_errors(errors)
                if not enabled:
                    _append_disabled_diagnostic(tid, silent_sec, threshold, errs)
                    continue
                _append_non_lethal_diagnostic(
                    tid, code="NO_PROGRESS_TOOL_RUNNING", silent_sec=silent_sec,
                    threshold=threshold, errs=errs,
                    payload={"note": ("a tool call is in flight; no effective progress "
                                       "yet (bounded exemption, no requeue)"),
                             **lv.diagnostic_fields(progress)},
                    log_msg=(f"no_progress: task {tid} tool-in-flight "
                             f"({progress.get('last_tool_open_sec')}s / cap "
                             f"{progress.get('tool_in_flight_max_sec')}s) "
                             f"-> diagnostic only, no requeue"))
                continue
            # Issue #5165 双轨判活：仅「无有效进展」且「无新心跳」才判无进展回炉。
            # 心跳字段缺失（旧 worker，_task_hb_epoch None）时 _heartbeat_alive=False，
            # 兼容窗口（HEARTBEAT_ENFORCE_AFTER 默认关闭）退化为旧 stdout 口径。
            # 窗口结束（开关打开）后恢复 #4902 语义：runtime 心跳缺失也算 stalled——
            # 这是有意的口径收敛：旧 `not _stall.get("stalled")` 短路在兼容窗口内会把
            # 「缺心跳字段」误当 stalled，与 AC4 冲突；现改由开关控制、默认关闭。
            _legacy_heartbeat_stall = bool(
                _enforce_heartbeat and _task_hb_epoch is None and _stall.get("stalled"))
            # Issue #6705 / #7159：心跳只证明执行流活着，不证明有产出。心跳存活且有效进展
            # 冻结到时间下限（enforcement_due 的 due）→ 先跑确认轮次留诊断，轮次用尽后按
            # stall_disposition 重派（重派预算 limit 次），预算用尽才收口。下限之前的合法
            # 静默（长命令/长构建只发心跳）一轮都不执法——下限自最后一次有效进展起算，
            # 与扫描次数无关。
            _eff_progress_age = progress.get("last_effective_progress_sec")
            _exemption_cap = float(progress.get("enforce_max_sec")
                                   or lv.enforcement_max_seconds(threshold))
            _heartbeat_enforce_due = bool(repeated is None and no_activity
                                         and _heartbeat_alive and progress.get("due"))
            if (repeated is None
                    and not (no_activity and not _heartbeat_alive)
                    and not _legacy_heartbeat_stall
                    and not _heartbeat_enforce_due
                    and not _heartbeat_dead):
                continue
            if not enabled:
                _append_disabled_diagnostic(tid, silent_sec, threshold, errs)
                continue
            if _heartbeat_enforce_due:
                # Issue #6705 / #7159：确认轮次——逐轮留诊断，轮次用尽后进入下方 stall_disposition
                # （先重派、预算用尽才收口）。不在这轮直接判死，避免把仍在心跳的执行当死任务。
                _esc_code = "NO_PROGRESS_HEARTBEAT_ALIVE"
                _esc_prior = [e for e in errs if isinstance(e, dict)
                              and e.get("error_code") == _esc_code]
                _esc_limit = max(1, limit)
                if len(_esc_prior) < _esc_limit:
                    try:
                        _append_task_error(tid, {
                            "error_code": _esc_code,
                            "root_cause": _tpol.ROOT_CAUSE_NO_PROGRESS_HEARTBEAT_ALIVE,
                            "task_id": tid,
                            "silent_sec": round(silent_sec),
                            "threshold": threshold,
                            "effective_progress_sec": _eff_progress_age,
                            "exemption_max_sec": round(_exemption_cap),
                            "enforce_trigger": progress.get("trigger") or "",
                            "heartbeat_alive": True,
                            "task_heartbeat_age": (None if _task_hb_epoch is None
                                                   else round(now - float(_task_hb_epoch))),
                            "attempt": len(_esc_prior) + 1,
                            "limit": _esc_limit,
                            "note": ("heartbeat alive but no effective progress beyond the "
                                     "enforcement bound; diagnostic only this round, requeue "
                                     "once the confirmation rounds are spent"),
                            **lv.diagnostic_fields(progress)})
                    except Exception as _he:
                        log.warning(f"no_progress: heartbeat-alive diagnostic failed for {tid}: {_he}")
                    log.info(f"no_progress: task {tid} heartbeat alive, effective progress "
                             f"{_eff_progress_age}s >= enforcement bound {_exemption_cap:.0f}s -> "
                             f"confirmation {len(_esc_prior) + 1}/{_esc_limit} (diagnostic only)")
                    continue
            from src.domains.runtime.engine.recovery_budget import max_recovery_attempts
            _recovery_exhausted = bool(recovery_used) and recovery_used >= max_recovery_attempts()
            # Issue #6792：stall_disposition 的 finalize 裁决在此执行；恢复预算耗尽独立触发
            # 收口。心跳存活零进展（#7159）不在此收口——它在确认轮次用尽后先走重派，只有
            # 重派预算用尽时 stall_disposition 才给出 FINALIZE。
            if (_disposition == _npp.DISPOSITION_FINALIZE
                    or _recovery_exhausted):
                _final_root_cause = _tpol.root_cause_for_no_progress(
                    heartbeat_alive=_heartbeat_alive,
                    runtime_heartbeat_age=_stall.get("heartbeat_age"),
                    heartbeat_window=_eff_threshold)
                _hb_alive_final = (repeated is None
                                   and _final_root_cause
                                   == _tpol.ROOT_CAUSE_NO_PROGRESS_HEARTBEAT_ALIVE)
                # 心跳存活零进展的终态 reason 与 #6705 的诊断口径保持一致，根因仍可区分
                # timeout / engine_death / worker_death / heartbeat_alive。指纹重复步（#3741）
                # 的收口依据是重复本身：心跳同时存活也不改写成 heartbeat_alive_no_progress，
                # 否则同一条件在重派诊断里是 repeated_step、终态却是心跳口径。
                _final_reason = ("heartbeat_alive_no_progress" if _hb_alive_final
                                 else _no_progress_reason(repeated, no_activity, _stall))
                if not any(isinstance(e, dict) and e.get("error_code") == "NO_PROGRESS_EXHAUSTED"
                           for e in errs):
                    try:
                        _append_task_error(tid, {
                            "error_code": "NO_PROGRESS_EXHAUSTED",
                            "root_cause": _final_root_cause,
                            "task_id": tid,
                            "silent_sec": round(silent_sec),
                            "threshold": threshold,
                            "effective_progress_sec": _eff_progress_age,
                            "requeues": len(prior),
                            "limit": limit,
                            "note": ("heartbeat-alive no-progress requeue budget spent; "
                                     "finalizing as failed(reason=no_progress)"
                                     if _hb_alive_final else
                                     "no-progress requeue limit reached; no further requeue, "
                                     "finalizing as failed(reason=no_progress)"),
                            **lv.diagnostic_fields(progress)})
                    except Exception as _ae:
                        log.warning(f"no_progress: exhausted diagnostic failed for {tid}: {_ae}")
                # Issue #3741：重派上限耗尽后不再「留给原失败路径」——原路径要等 3600s 超时，
                # 期间空转任务继续占用独占引擎。此处直接收口 failed(reason=no_progress)。
                _final_diag = {
                    "error_code": "NO_PROGRESS_FAILED",
                    "root_cause": _final_root_cause,
                    "task_id": tid,
                    # Issue #6745：终态诊断自带结构化三元组，补偿路径无需再从文案猜阶段。
                    "phase": tt.NO_PROGRESS_FAILURE_PHASE,
                    "stalled": True,
                    "retryable": True,
                    "reason": _final_reason,
                    "silent_sec": round(silent_sec),
                    "threshold": threshold,
                    "requeues": len(prior),
                    "limit": limit,
                    "recovery_attempts": recovery_used,
                    "started_at_missing": _started_missing,
                    "stall_reason": _stall.get("stall_reason", ""),
                    "heartbeat_age": _stall.get("heartbeat_age"),
                    "progress_age": _stall.get("progress_age"),
                    "note": ("heartbeat-alive no-progress requeue budget spent; "
                             "task finalized as failed(reason=no_progress)"
                             if _hb_alive_final else
                             "no-progress requeue limit reached; "
                             "task finalized as failed(reason=no_progress)"),
                    "enforce_trigger": progress.get("trigger") or "",
                    "heartbeat_alive": bool(_heartbeat_alive),
                    "task_heartbeat_age": (None if _task_hb_epoch is None
                                           else round(now - float(_task_hb_epoch))),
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
                        f"reason={_final_reason} {_detail}")
                continue
            # Issue #6792：停摆先重派+换引擎。仅在任务显式圈定引擎集合时选具体替代引擎，
            # 且候选需在线可认领（离线/熔断目标不钉扎，退回池派发），切换目标写入诊断供观测。
            _switch_to = _npp.select_switch_engine(task, _rt_id, attempt=len(prior) + 1,
                                                   claimable=_switch_target_claimable)
            diagnostic = {
                "error_code": "NO_PROGRESS_REQUEUE",
                "root_cause": _tpol.root_cause_for_no_progress(
                    heartbeat_alive=_heartbeat_alive,
                    runtime_heartbeat_age=_stall.get("heartbeat_age"),
                    heartbeat_window=_eff_threshold),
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
                "stall_tier": _npp.task_tier(task),
                "redispatch_count": len(prior) + 1,
                "engine_switch_from": int(_rt_id or 0),
                "engine_switch_to": int(_switch_to or 0),
                "enforce_trigger": progress.get("trigger") or "",
                "heartbeat_alive": bool(_heartbeat_alive),
                "task_heartbeat_age": (None if _task_hb_epoch is None
                                       else round(now - float(_task_hb_epoch))),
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
            if _requeue_no_progress(tid, started_at, diagnostic, exec_mode=_exec_mode or "",
                                    switch_to=_switch_to):
                requeued += 1
                _npp.record_redispatch(engine_switched=bool(
                    _rt_id and _switch_to and int(_switch_to) != int(_rt_id)))
                log.info(f"no_progress: task {tid} silent {silent_sec:.0f}s >= {threshold:.0f}s "
                         f"-> requeued (attempt {len(prior) + 1}/{limit}, "
                         f"tier={diagnostic.get('stall_tier')}, "
                         f"engine {int(_rt_id or 0)}->{int(_switch_to or 0)})")
    _npp.refresh_redispatch_success_metric(now)
    return requeued


def _finalize_task_timeout(task_id, started_at, diagnostic) -> bool:
    """服务端超时巡检收口：与 no-progress 同用乐观 started_at 条件，避免互踩。"""
    _final = _finalize_running_task(
        task_id, started_at, diagnostic,
        status="timeout_failed", failure_phase="timeout", log_tag="timeout sweep")
    if _final is None:
        return False
    _runtime_id, _ = _final
    _err_text = (f"task timed out after {diagnostic.get('renewed_task_timeout') or diagnostic.get('task_timeout')}s "
                 f"(TASK_TIMEOUT: elapsed {diagnostic.get('elapsed_sec')}s >= "
                 f"deadline {diagnostic.get('renewed_task_timeout')}s, "
                 f"total_budget {diagnostic.get('total_budget')}s, "
                 f"task_timeout={diagnostic.get('task_timeout')}s, "
                 f"renewal_count={diagnostic.get('renewal_count', 0)}, "
                 f"source={diagnostic.get('total_budget_source') or '-'})")
    _fail_exec_for_agent_task(task_id, _err_text, error_code="TASK_TIMEOUT")
    try:
        from src.domains.insight.public import record_task_failed
        record_task_failed(str(task_id), "autopilot", int(_runtime_id or 0), "timeout")
    except Exception as _me:
        log.debug(f"timeout sweep: record_task_failed metric failed: {_me}")
    return True


def _sweep_task_timeout(now_epoch=None) -> int:
    """Issue #6705：按 started_at + total_budget 独立收口 running 任务。

    不依赖引擎事件循环——引擎在 yield 处挂起或 worker 进程死亡时，本巡检仍按
    墙上时间判死。与 no-progress 巡检共用乐观 started_at 条件，后到者收口返回 False。
    """
    from src.domains.runtime.engine import task_timeout as tt
    from src.domains.runtime.engine import timeout_policy as _tp
    from src.domains.runtime.engine.task_activity import (
        completed_pipeline_nodes, last_effective_progress_epoch,
    )
    from src.domains.runtime.engine.transient_retry import (
        _append_task_error, parse_task_errors,
    )
    # Issue #6705 Spec AC 要求服务端巡检开箱独立收口，故默认 enforce；shadow/off 由运维
    # 显式设置。未知取值按 enforce 处理，避免拼写错误让巡检静默停摆、超时任务无人收口。
    _mode = str(os.environ.get(TASK_TIMEOUT_SWEEP_MODE_ENV, "enforce") or "enforce").strip().lower()
    if _mode not in _TASK_TIMEOUT_SWEEP_MODES:
        _mode = "enforce"
    if _mode == "off":
        return 0
    now = time.time() if now_epoch is None else float(now_epoch)
    try:
        cfg = tt.load_timeout_config()
    except Exception:
        cfg = {}
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT id, event_seq, runtime_id, started_at, created_at, "
                "skill, repo_key, env_extra, agent_type, errors, event_type, issue_id "
                "FROM agent_tasks WHERE status='running'")
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"timeout sweep: scan running tasks failed: {e}")
        return 0
    finalized = 0
    for row in rows or []:
        (tid, _evt_seq, _rt_id, started_at, created_at, skill, repo_key,
         env_extra, agent_type, errors, event_type, issue_id) = tuple(row)
        task = {"id": tid, "skill": skill or "", "repo_key": repo_key or "",
                "env_extra": env_extra or "{}", "agent_type": agent_type or "",
                "event_type": event_type or ""}
        _started = _parse_iso_aware(started_at)
        _started_missing = False
        if _started is None:
            # [ghost-running] 与 no-progress 同口径：缺开始时间用 created_at 兜底，
            # 否则既无计时起点又无引擎归属的行永远无人回收。
            _started = _parse_iso_aware(created_at)
            if _started is None:
                continue
            _started_missing = True
        try:
            policy = _tp.resolve_policy(task=task, cfg=cfg)
        except Exception as _pe:
            log.warning(f"timeout sweep: resolve policy task {tid} failed: {_pe}")
            continue
        try:
            _budget = float(policy.get("total_budget") or 0)
        except (TypeError, ValueError):
            _budget = 0.0
        if _budget <= 0:
            continue
        elapsed = now - _started.timestamp()
        _base_timeout = float(policy.get("task_timeout") or 0)
        if elapsed < _base_timeout:
            continue
        _last_progress = None
        if _base_timeout > 0:
            try:
                with db_lock:
                    _last_progress = last_effective_progress_epoch(db.cursor(), tid)
            except Exception as _pre:
                log.debug(f"timeout sweep: progress read failed task={tid}: {_pre}")
        _last_progress_elapsed = (
            _last_progress - _started.timestamp() if _last_progress is not None else None)
        _renewal = _tp.resolve_renewal(
            policy, last_progress_elapsed=_last_progress_elapsed)
        _deadline = min(float(_renewal["renewed_task_timeout"]), _budget)
        if elapsed < _deadline:
            continue
        try:
            with db_lock:
                _completed_nodes = completed_pipeline_nodes(
                    db.cursor(), repo_key, issue_id, _evt_seq)
        except Exception:
            _completed_nodes = []
        diagnostic = {
            "error_code": "TASK_TIMEOUT",
            "root_cause": _tp.ROOT_CAUSE_TIMEOUT,
            "task_id": tid,
            # Issue #6745：超时终态自带阶段三元组，补偿归因可直接读。
            "phase": tt.TIMEOUT_FAILURE_PHASE,
            "stalled": False,
            "elapsed_sec": round(elapsed),
            "total_budget": round(_budget),
            "total_budget_source": policy.get("total_budget_source", ""),
            "task_timeout": round(_base_timeout),
            "renewal_count": _renewal["renewal_count"],
            "renewal_cap": round(_renewal["renewal_cap"]),
            "renewed_task_timeout": round(_renewal["renewed_task_timeout"]),
            "last_effective_progress_at": (
                datetime.fromtimestamp(_last_progress, timezone.utc).isoformat()
                if _last_progress is not None else ""),
            "completed_nodes": _completed_nodes,
            "started_at_missing": _started_missing,
            "note": "server sweep: elapsed >= renewed task_timeout/total_budget; "
                    "finalize timeout_failed",
        }
        if _mode == "shadow":
            try:
                _errs = parse_task_errors(errors)
                if not any(isinstance(e, dict) and e.get("error_code") == "TASK_TIMEOUT_SHADOW"
                           for e in _errs):
                    _append_task_error(tid, {
                        **diagnostic,
                        "error_code": "TASK_TIMEOUT_SHADOW",
                        "note": "shadow mode: observed only, task left running"})
            except Exception as _de:
                log.warning(f"timeout sweep: shadow diagnostic failed for {tid}: {_de}")
            log.warning(f"timeout sweep (shadow): task {tid} elapsed {elapsed:.0f}s >= "
                        f"deadline {_deadline:.0f}s; not finalized")
            continue
        if _finalize_task_timeout(tid, started_at, diagnostic):
            finalized += 1
            log.warning(f"timeout sweep: task {tid} elapsed {elapsed:.0f}s >= "
                        f"deadline {_deadline:.0f}s -> timeout_failed")
    return finalized


def _reap_zombie_executions() -> None:
    try:
        with _rt_cursor_for("runtime") as c:
            c.execute(
                "SELECT id, agent_task_id, started_at, created_at "
                "FROM autopilot_executions "
                "WHERE status IN ('running', 'dispatched') "
                "ORDER BY id DESC LIMIT 20"
            )
            stuck = c.fetchall()
        # Issue #6864 审查 CS4-13 / CS7-02：原实现每行各进一次 db_lock 取关联任务、
        # 判死后又为取 runtime 再进一次锁——LIMIT 20 时最多 40 次进程级锁获取，
        # 积压场景把「db_lock 内等待有界化」的收益抵消掉。改为一次进锁批量取：
        # agent_task_id 直连行走单条 IN 查询，历史空值行维持原兜底（数量少），
        # runtime 信息与关联任务同一次锁内一并取出；逐行写回仍各自收口（写路径不变）。
        _eligible = []
        for row in stuck:
            _exec_id, _exec_atid, _exec_started, _exec_created = row
            if _exec_started:
                _ref_ts = _parse_iso_aware(_exec_started)
            else:
                _ref_ts = _parse_iso_aware(_exec_created)
            if _ref_ts is None:
                continue
            _age = datetime.now(timezone.utc).timestamp() - _ref_ts.timestamp()
            if _age < ZOMBIE_YOUNG_GRACE_SECONDS:
                continue
            _eligible.append(row)
        _at_by_exec = {}
        _rt_by_atid = {}
        if _eligible:
            with db_lock:
                c2 = db.cursor()
                # Issue #1546：agent_task_id 直连优先，历史空值受约束兜底；无命中跳过
                _direct_ids = [str(r[1]).strip() for r in _eligible if str(r[1] or "").strip()]
                _at_by_id = {}
                if _direct_ids:
                    _ph = ",".join(["?"] * len(_direct_ids))
                    # 批量取数失败只跳过本行来源：异常隔离在单次查询内，不让一次
                    # 查询故障中断整轮回收（下轮重试），避免扩大回收延迟（Issue #6864 审查 F6）。
                    try:
                        _rows = c2.execute(
                            f"SELECT {_AGENT_TASK_SELECT} FROM agent_tasks "
                            f"WHERE id IN ({_ph})", tuple(_direct_ids)).fetchall()
                    except Exception as _e:  # noqa: BLE001
                        log.warning(f"zombie reap batch agent_tasks query failed: {_e}")
                        _rows = []
                    for _r in _rows:
                        _at_by_id[str(_r[0])] = _r
                for row in _eligible:
                    _exec_id, _exec_atid, _exec_started, _exec_created = row
                    _direct = str(_exec_atid or "").strip()
                    if _direct:
                        _at_row = _at_by_id.get(_direct)
                    else:
                        _at_row = _get_exec_agent_task(
                            c2, _exec_id, _exec_atid, _exec_started, _exec_created)
                    if _at_row:
                        _at_by_exec[_exec_id] = _at_row
                _at_ids = sorted({str(r[0]) for r in _at_by_exec.values()})
                if _at_ids:
                    _ph = ",".join(["?"] * len(_at_ids))
                    try:
                        _rt_rows = c2.execute(
                            "SELECT t.id, t.runtime_id, ar.status, ar.last_seen_at "
                            "FROM agent_tasks t "
                            "LEFT JOIN agent_runtimes ar ON ar.id = t.runtime_id "
                            "WHERE t.id IN (" + _ph + ")", tuple(_at_ids)).fetchall()
                    except Exception as _e:  # noqa: BLE001
                        log.warning(f"zombie reap batch runtime query failed: {_e}")
                        _rt_rows = []
                    for _r in _rt_rows:
                        # 保持与原逐行查询一致的取值序：(runtime_id, status, last_seen_at)
                        _rt_by_atid[str(_r[0])] = (_r[1], _r[2], _r[3])
        for row in _eligible:
            _exec_id, _exec_atid, _exec_started, _exec_created = row
            at_row = _at_by_exec.get(_exec_id)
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
                    # Issue #6864 审查 CS4-13：runtime 归属/在线状态已在上面同一次
                    # db_lock 内批量取出，这里不再为每行单独进一次进程级锁。
                    _rt_row = _rt_by_atid.get(str(_at_id))
                    _rt_id = (_rt_row[0] or 0) if _rt_row else 0
                    _rt_status = (_rt_row[1] or "") if _rt_row else ""
                    _rt_last_seen = (_rt_row[2] or "") if _rt_row else ""
                    if _rt_id and _rt_status and _rt_status != "online":
                        _offline_secs = _offline_duration_seconds(_rt_last_seen)
                        if _offline_secs is None or _offline_secs <= ZOMBIE_OFFLINE_GRACE_SECONDS:
                            # 重启窗口内短暂离线 / last_seen 信息缺失 → 不判死，等下一轮
                            continue
                        # Issue #6705：离线判死同样落结构化 root_cause，供事件视图区分
                        # worker 死亡与执行流停止；runtime 行显式 offline 记 worker_death，
                        # 其它非 online 状态（引擎侧异常）记 engine_death。
                        from src.domains.runtime.engine import timeout_policy as _tpo
                        _death_cause = (_tpo.ROOT_CAUSE_WORKER_DEATH if _rt_status == "offline"
                                        else _tpo.ROOT_CAUSE_ENGINE_DEATH)
                        _offline_msg = (f"worker 引擎离线超过 {_offline_secs:.0f}s，任务无法完成")
                        _update_execution_result(_exec_id, "failed",
                            error=f"worker 引擎离线 (runtime={_rt_id}) 超过 {_offline_secs:.0f}s，任务无法完成")
                        try:
                            from src.domains.runtime.engine.service import update_task_status
                            update_task_status(_at_id, "failed", exit_code=-1,
                                errors=json.dumps([{
                                    "error_code": "WORKER_OFFLINE",
                                    "root_cause": _death_cause,
                                    "task_id": _at_id,
                                    "runtime_id": _rt_id,
                                    "offline_sec": round(_offline_secs),
                                    "message": _offline_msg,
                                }], ensure_ascii=False),
                                cascade_trigger="sweeper")
                        except Exception as _tk:
                            log.warning(f"Autopilot zombie recovery: task {_at_id} mark failed failed: {_tk}")
                        log.info(f"Autopilot zombie recovery: exec {_exec_id} -> failed "
                                 f"(agent_task {_at_status}, engine {_rt_id} offline {_offline_secs:.0f}s)")
                except Exception as _oe:
                    log.warning(f"Autopilot zombie recovery offline-check failed for exec {_exec_id}: {_oe}")
            # pending_self_report → 等待（不判死）；超时由 _sweep_pending_self_report_timeouts 兜底
    except Exception as _ze:
        log.warning(f"Autopilot zombie recovery error: {_ze}")

def _reap_terminal_exec_running_tasks() -> int:
    try:
        with _rt_cursor_for("runtime") as c:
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
    global _last_env_extra_reenencrypt_at
    ts = time.time() if now is None else now
    if (_last_env_extra_reenencrypt_at
            and ts - _last_env_extra_reenencrypt_at < _ENV_EXTRA_REENCRYPT_INTERVAL_SEC):
        return False
    _last_env_extra_reenencrypt_at = ts
    return True


# Issue #6562：运行中会话 token 的滑动续期（10 分钟一轮）。把 TTL 收短后仍能覆盖
# 长任务：只推后 expires_at、不轮换值，运行中的 shell 继续可用。


# 续期轮询间隔；10min 对应 TTL≥60min 时每轮把到期时间推后 60min，可运维覆盖。
_TOKEN_EXTEND_INTERVAL_SEC = env_int("GRAPE_TOKEN_EXTEND_INTERVAL_SECONDS", 600,
                                    why="运行中会话 token 的续期轮询间隔")
_last_token_extend_at = 0.0


def _token_extend_due(now: float | None = None) -> bool:
    """到点判断只读不写：真正跑完（拿到分布式锁）后再调 ``_mark_token_extend``。

    旧写法在判断时就把时间戳推后：多主控竞争时没拿到锁的那些也会把窗口占掉，
    等于把「10 分钟一轮」稀释成「20 分钟一轮」。
    """
    ts = time.time() if now is None else now
    return not (_last_token_extend_at
                and ts - _last_token_extend_at < _TOKEN_EXTEND_INTERVAL_SEC)


def _mark_token_extend(now: float | None = None) -> None:
    global _last_token_extend_at
    _last_token_extend_at = time.time() if now is None else now


async def scheduler_loop():
    from src.domains.runtime.engine.task_lock import run_with_distributed_lock
    log.info("Autopilot scheduler loop started (60s interval)")
    while True:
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
        try:
            await asyncio.to_thread(_reap_terminal_exec_running_tasks)
        except Exception as _rte:
            log.warning(f"Autopilot terminal-exec reverse sweep error: {_rte}")
        # pending_self_report 超时兜底（Issue #537 P0-1）：worker 未在阈值内自报 → timeout_failed
        try:
            await asyncio.to_thread(_sweep_pending_self_report_timeouts)
        except Exception as _se2:
            log.warning(f"Autopilot pending timeout sweep error: {_se2}")
        # Issue #6705：running 任务超过生效超时 → 服务端独立收口（不依赖引擎事件循环）。
        # 先于 no-progress 巡检：超预算任务直接 timeout 归因，不再等待假死判据。
        try:
            await asyncio.to_thread(_sweep_task_timeout)
        except Exception as _tts:
            log.warning(f"Autopilot task-timeout sweep error: {_tts}")
        # Issue #2793：running 无新日志/无进展假死 → 超时自愈重派（有上限，可开关回滚）
        try:
            await asyncio.to_thread(_sweep_no_progress_tasks)
        except Exception as _np:
            log.warning(f"Autopilot no-progress sweep error: {_np}")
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
        # Issue #6562：运行中会话 token 滑动续期（只延长期限，不轮换值）
        try:
            if _token_extend_due():
                # 锁 15 分钟：最多 500 条逐条 UPDATE 也留足余量；锁态超时会让两台主控
                # 同时续期（幂等但浪费，且日志无法归因）。
                async with run_with_distributed_lock("session_token_extend", ttl=900) as _tk_acq:
                    if _tk_acq:
                        _mark_token_extend()
                        from src.domains.runtime.engine.service import (
                            sweep_extend_running_session_tokens as _sweep_tk)
                        _tk_res = await asyncio.to_thread(_sweep_tk)
                        if _tk_res.get("extended") or _tk_res.get("failed"):
                            log.info("session token extend sweep: %s", _tk_res)
        except Exception as _tke:
            log.warning(f"session token extend sweep error: {_tke}")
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
        try:
            from src.domains.runtime.event_store import detect_stale_running_events
            _stale = await asyncio.to_thread(detect_stale_running_events)
            if _stale:
                log.warning(
                    "Autopilot stale-running sweep: %s event(s) alerted, %s reclaimed",
                    len(_stale), sum(1 for e in _stale if e.get("reclaimed")))
        except Exception as _sr:
            log.warning(f"Autopilot stale-running sweep error: {_sr}")

        await asyncio.sleep(_SCHEDULER_INTERVAL)

_scheduler_task: Optional[asyncio.Task] = None

def start_scheduler():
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
        if _mark_not_dispatchable(
                task["id"], _MGMT_STATE_BLOCKED_EMPTY_INSTRUCTION,
                _MGMT_EMPTY_INSTRUCTION_REASON, task.get("dispatch_state") or ""):
            log.warning(
                f"Autopilot: task {task['id']} has empty instruction, refuse manual trigger"
                f"（已标记为不可派发，补齐指令即恢复）")
        return {"ok": False, "message": _MGMT_EMPTY_INSTRUCTION_REASON}
    _scan_state, _scan_reason = _payload_scan_state(task)
    if _scan_state:
        _gate = {"state": _scan_state, "reason": _scan_reason,
                 "payload_hash": _payload_guard.payload_hash_prefix(task["instruction"] or ""),
                 "dispatch_count": 0}
        _refuse_payload_task(task, _gate)
        return {"ok": False, "message": _scan_reason}
    if task["id"] in _RUNNING_TASKS:
        return {"ok": False, "message": "task already running"}
    _active = _active_autopilot_run(task["id"])
    if _active:
        _msg = _active_run_message(_active)
        log.info(f"Autopilot: task {task['id']} manual trigger refused: {_msg}")
        return {"ok": False, "message": _msg}
    task["_run_params"] = dict(params or {})
    asyncio.create_task(_execute_task(task))
    return {"ok": True, "message": "task triggered"}
