"""Agent 执行器：流式子进程调度 (NDJSON)，不绑定具体后端。"""
from src.kernel.user_ids import has_user_id
import os, subprocess, json, time, signal, contextlib, contextvars, shutil, threading, tempfile, uuid
from typing import Any, Generator, AsyncGenerator
from src.domains.runtime.slotted_state import build_annotations, init_slotted
from src.kernel.config import log
# 仓库身份三元组的键集合与写回入口由 kernel（repo_key）单一维护。
from src.kernel.repo_key import (
    REPO_IDENTITY_ENV_KEYS as _REPO_IDENTITY_ENV,
    write_repo_identity_env,
)
from src.kernel.policy_metrics import record_policy_error, record_untrusted_blocked
from src.kernel.prompt_untrusted import (
    COMMAND_BLOCKED_ERROR_CODE,
    POLICY_BLOCKED_ERROR_CODE,
)
from .base import AgentBackend
from .opencode import OpencodeBackend
from .codearts import CodeArtsBackend
from .hermes import HermesBackend
from .codex import CodexBackend
from .dsh import DshBackend
from .atomcode import AtomCodeBackend
from .hwcloud import HwcloudBackend
from .aishell_acp import AishellDshACPBackend
from .mock_acp import MockACPBackend
from .codearts_acp import CodeArtsACPBackend
from ..engine.task_env_file import ENV_FILE_GLOB, ENV_FILE_PREFIX, ENV_FILE_VAR, split_task_env

_bwrap_fail_notified = False
_SESSION_AUTH_FILE_GLOB = ".grape-sess-*.tok"
# 数值五源（云沙箱策略不可用/启动失败回执的 stderr 上限）：
#   1. 取值来源：本批新增的命名预算，沿用既有 executor stderr 截断口径 500
#   2. 上游约束：下游 done/error 事件体未承诺长度上限，但过长会膨胀事件体
#   3. 影响面：过短→缺关键模块名/栈线索；过长→单条事件体膨胀
#   4. 回退路径：改值须发版，无 env 覆盖
#   5. 定案证据：<undecided: 需要 stderr 回执长度分布与事件体预算评估>
POLICY_BLOCK_STDERR_MAX_CHARS = 500  # <undecided: pending-values>
# 正常任务最长也远低于该阈值；只有崩溃后长期残留的 token 才会被清扫，
# 避免同 cwd 并发任务仍在运行时被后续任务误删。
_SESSION_AUTH_FILE_STALE_SECONDS = 6 * 60 * 60


def _has_completion_self_report(text: str, agent_type: str = "") -> bool:
    """自述是否构成完成证据（与服务收口共用 ``completion_evidence`` 判定器）。

    命中时本仓合成的失败诊断不写入 error_frames，避免把已交付任务标记为失败。
    解析失败按「无完成证据」处理，保留诊断。
    """
    try:
        from src.domains.runtime.event_store import parse_agent_output_json
        from src.domains.runtime.engine.completion_evidence import (
            evaluate_completion_evidence, COMPLETE)
        output = parse_agent_output_json(text or "")
        if not output:
            return False
        return evaluate_completion_evidence(
            structured_output=output, result_text=text or "",
            agent_type=agent_type)["state"] == COMPLETE
    except Exception:  # noqa: BLE001 - 解析失败不得阻断收尾
        return False


def _note_bwrap_fail_once(message: str) -> None:
    """issue #500：bwrap 包装失败告警只发一次（后续降 DEBUG），防逐命令刷屏。

    放在调用方模块（而非 src.domains.runtime.agents.sandbox）是因为本函数需覆盖 sandbox
    自身导入失败的场景，此时不能依赖 sandbox 内的助手。
    """
    global _bwrap_fail_notified
    if _bwrap_fail_notified:
        log.debug(message)
        return
    _bwrap_fail_notified = True
    log.warning(message)


#: 引擎空输出/零文本异常的日志等级与去重窗口。
#: 该类异常落 ERROR 以便巡检检索；同键窗口内只发一条，否则同一
#: worker/引擎/分支/退出码的重复事件会淹没巡检。
ENGINE_ANOMALY_ERROR_CODE = "ENGINE_EXECUTION_ANOMALY"
# B2 数值五源（架构守护 MR !4448 复审，Issue #7179）：
# 五源注释（pending-values 登记：docs/issue-7179/pending-values.md）：
#   1. 取值来源：本批 executor.py 新增，非既有配置迁移
#   2. 上游约束：无——本服务自管
#   3. 影响面：同键异常告警的聚合窗口=值本身（过大同键反复刷屏，过小巡检
#      采集不到首例之外的事件）
#   4. 回退路径：env GRAPE_ENGINE_ANOMALY_DEDUP_SECONDS 可覆盖
#   5. 定案证据：<undecided: 需要同 worker/引擎/分支/退出码异常复发频率实测
#      来收敛（过大淹没巡检，过小丢失重复信号）>
ENGINE_ANOMALY_DEDUP_SECONDS = float(
    os.environ.get("GRAPE_ENGINE_ANOMALY_DEDUP_SECONDS", "300") or 300)  # <undecided: pending-values>
_engine_anomaly_dedup_lock = threading.Lock()
_engine_anomaly_dedup_seen: "dict[str, float]" = {}


def _worker_identity() -> str:
    return (os.environ.get("GRAPE_WORKER_ID")
            or os.environ.get("HOSTNAME")
            or os.environ.get("COMPUTERNAME")
            or str(os.getpid()))


def _engine_anomaly_dedup_key(*, backend_name: str, exit_code) -> str:
    branch = os.environ.get("GRAPE_WORK_BRANCH", "")
    return f"{_worker_identity()}|{backend_name}|{branch}|{exit_code}"


def log_engine_anomaly(message: str, *, backend_name: str, exit_code,
                       kind: str) -> None:
    """引擎异常收口日志升 ERROR，同键窗口内只发一条。

    键为 worker/引擎/分支/退出码：同一异常在同一窗口重复出现只落 DEBUG，窗口外的
    再次出现仍落 ERROR，保证「可检索」与「不刷屏」同时成立。``kind`` 只用于日志
    区分，不参与去重——同一 -15 空输出会同时产生 empty_stderr 与 termination 两类
    文案，按 Spec 只应保留一条 ERROR。
    """
    key = _engine_anomaly_dedup_key(
        backend_name=backend_name, exit_code=exit_code)
    now = time.time()
    with _engine_anomaly_dedup_lock:
        last = _engine_anomaly_dedup_seen.get(key)
        if last is not None and now - last < ENGINE_ANOMALY_DEDUP_SECONDS:
            log.debug(f"{message} [deduped {ENGINE_ANOMALY_DEDUP_SECONDS:.0f}s "
                      f"key={key} kind={kind}]")
            return
        _engine_anomaly_dedup_seen[key] = now
        if len(_engine_anomaly_dedup_seen) > 512:
            cutoff = now - ENGINE_ANOMALY_DEDUP_SECONDS
            for _k in [k for k, ts in _engine_anomaly_dedup_seen.items() if ts < cutoff]:
                _engine_anomaly_dedup_seen.pop(_k, None)
    log.error(message)


def engine_anomaly_record(*, message: str, backend_name: str, exit_code,
                          parsed_count=0, text_count=0, tool_count=0,
                          stdout_tail: str = "", termination_attr=None,
                          retry_attempt=None, retry_outcome: str = "",
                          side_effects: str = "") -> dict:
    """构造引擎空输出/零文本收口的结构化记录。

    记录带 ``message`` 供读侧取失败原因，其余字段是机器可读诊断：退出码、解析
    行数、文本/工具计数、stdout 尾摘要、终止归因，以及重试决策与结果。
    """
    record = {
        "error_code": ENGINE_ANOMALY_ERROR_CODE,
        "message": message,
        "synthetic": True,
        "engine": backend_name,
        "exit_code": exit_code,
        "parsed_count": int(parsed_count or 0),
        "text_count": int(text_count or 0),
        "tool_count": int(tool_count or 0),
    }
    if stdout_tail:
        record["stdout_tail"] = str(stdout_tail)[-500:]
    if isinstance(termination_attr, dict) and termination_attr:
        record["termination_signal"] = termination_attr.get("termination_signal") or ""
        record["termination_source"] = termination_attr.get("termination_source") or "unknown"
        record["recoverable"] = bool(termination_attr.get("recoverable"))
    if retry_attempt is not None:
        record["retry_attempt"] = int(retry_attempt)
    if retry_outcome:
        record["retry_outcome"] = retry_outcome
    if side_effects:
        record["side_effects"] = side_effects
    return record


def _cleanup_session_auth_file(cwd: str, auth_file: "str | None",
                               task_started_at: "float | None" = None,
                               task_env_file: "str | None" = None) -> None:
    """清理本任务凭据文件，并按 mtime 清扫崩溃残留。

    只允许直接删除 prepare_env 明确返回并由 _auth_state 记录的本任务文件；cwd 下
    其他新文件可能属于重叠执行的另一任务，必须保留。SIGKILL 不会执行 finally，
    因此额外清扫超过陈旧阈值的同名前缀文件，作为后续任务的兜底。

    Issue #3424：任务级 env 文件（`.grape-task-*.env`，内含场景自定义凭据）同口径——
    本任务文件按显式路径删，其余按陈旧阈值清扫（同 cwd 并发任务的活跃文件不能误删：
    阈值 = 本任务起点 − 6h，活跃并发任务的文件 mtime 落在阈值之后即保留；早于本任务
    6h 启动且仍活跃的并发任务不在此保证内——与既有 `.tok` 清扫同边界，见
    `_SESSION_AUTH_FILE_STALE_SECONDS`）。
    """
    for _path in (auth_file, task_env_file):
        if not _path:
            continue
        if os.path.isdir(_path):
            # 钩子返回值不必是凭据文件：atomcode 的 prepare_env 返回映射后的
            # `<cwd>/.tmp` 目录（Issue #6034）。目录不是残留文件，按目录跳过，
            # 不刷「凭据文件没删掉」的假告警——真实残留告警会被这类噪声稀释。
            log.debug("cleanup: skip non-file hook path %s (directory)", _path)
            continue
        try:
            os.unlink(_path)
        except FileNotFoundError:
            pass
        except OSError as _exc:
            # 删不掉 = 凭据文件残留（可能在崩溃归档链路里被卷走），必须留痕而非静默。
            log.warning("cleanup: failed to remove task file %s: %s", _path, _exc)
    if not cwd or not os.path.isdir(cwd):
        return
    import glob as _glob
    cutoff = (task_started_at if task_started_at is not None else time.time()) \
        - _SESSION_AUTH_FILE_STALE_SECONDS
    for _stale in _glob.glob(os.path.join(cwd, _SESSION_AUTH_FILE_GLOB)) + \
            _glob.glob(os.path.join(cwd, ENV_FILE_GLOB)):
        try:
            if os.path.getmtime(_stale) < cutoff:
                os.unlink(_stale)
        except OSError:
            pass


def _call_prepare_env(prepare_env, env: dict, cwd: str,
                      task_env: "dict | None" = None):
    """调用 prepare_env；兼容尚未接收 cwd/task_env 的自定义 runtime 旧签名。

    Issue #3424：`task_env` 只在实现方签名接收时传——多数后端（codearts/mock）的
    prepare_env 没有该参数，无条件传会让它们的钩子整条 TypeError 失效。
    """
    import inspect
    try:
        params = list(inspect.signature(prepare_env).parameters.values())
    except (TypeError, ValueError):
        return prepare_env(env, cwd=cwd)
    names = {param.name for param in params}
    accepts_kwargs = any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params)
    kwargs: dict = {}
    if "cwd" in names or accepts_kwargs:
        kwargs["cwd"] = cwd
    if task_env and ("task_env" in names or accepts_kwargs):
        kwargs["task_env"] = task_env
    if not kwargs:
        return prepare_env(env)
    return prepare_env(env, **kwargs)


def _find_hermes_bin(venv_py: str = "", sandbox_mode: bool = False) -> str:
    """按优先级查找 hermes 可执行文件，返回绝对路径（最后回退为裸命令名）。

    查找顺序：
      1. 与 venv python 同目录（最可靠——venv 里 python 和 hermes 在同一个 bin/）
      2. 当前解释器同目录（覆盖未显式传 venv_py 的情况）
      3. sysconfig 的 scripts 目录
      4. PATH 中的 hermes
      5. 裸命令名 "hermes"（交给调用方 / shell 解析）

    sandbox_mode=True 时跳过 isfile/access 校验——venv_py 来自沙箱内探测，
    宿主机文件系统不存在该文件，但路径是可信的。
    """
    import sys, sysconfig
    exe_name = "hermes.exe" if os.name == "nt" else "hermes"
    candidates: list = []

    # 1) 显式传入的 venv python 同目录（仅当 venv_py 是绝对路径时）
    if venv_py and "/" in venv_py:
        candidates.append(
            os.path.join(os.path.dirname(os.path.abspath(venv_py)), exe_name)
        )

    # 2) 当前解释器同目录（非 sandbox_mode——宿主机路径）
    if not sandbox_mode and sys.executable:
        candidates.append(os.path.join(os.path.dirname(sys.executable), exe_name))

    # 3) sysconfig scripts 目录（非 sandbox_mode——宿主机路径）
    if not sandbox_mode:
        try:
            scripts_dir = sysconfig.get_path("scripts")
            if scripts_dir:
                candidates.append(os.path.join(scripts_dir, exe_name))
        except Exception:
            pass

    # 4) PATH（非 sandbox_mode——宿主机 PATH）
    if not sandbox_mode:
        which = shutil.which("hermes")
        if which:
            candidates.append(which)

    # 校验存在 + 可执行
    for c in candidates:
        if sandbox_mode:
            # 沙箱模式：venv_py 来自沙箱内探测，路径可信，不做宿主机 isfile 校验
            if c:
                return c
        else:
            if c and os.path.isfile(c) and os.access(c, os.X_OK):
                return c

    # 5) 最后回退
    return "hermes"


# discover capability token → (检查器模块, 函数)：CLI 同名防误识别的分派表。
# 新引擎 = 各自模块里落检查函数 + 本表一行 + descriptor discover.capability 同 token。
_CAPABILITY_CHECKERS: dict[str, tuple[str, str]] = {
    "acp": ("src.domains.runtime.agents.aishell_acp", "aishell_dsh_capable"),
    "codearts_acp": ("src.domains.runtime.agents.codearts_acp", "codearts_acp_capable"),
}

_BACKENDS = {
    "opencode": OpencodeBackend(),
    "codearts": CodeArtsBackend(),
    "hermes": HermesBackend(),
    "codex": CodexBackend(),
    "dsh": DshBackend(),
    "atomcode": AtomCodeBackend(),
    "hwcloud": HwcloudBackend(),
    "aishell-dsh": AishellDshACPBackend(),
    "mock-acp": MockACPBackend(),
    "codearts-acp": CodeArtsACPBackend(),
}

# 运行中的 agent 子进程注册表：供服务停机时统一终止，避免 uvicorn 优雅停机
# 等待 executor（opencode 子进程）超时被 systemd SIGKILL（grape-main timeout 重启根因，2026-08-18）。
import threading as _threading
_active_procs: set[subprocess.Popen] = set()
_active_procs_lock = _threading.Lock()


# Issue #1982：任务执行作用域。stream_agent 每轮执行创建独立 scope，记录本轮
# spawn 的所有引擎子进程；正常路径由 _untrack_proc 逐个关闭管道，异常/提前中断
# （cancel/requeue/stream 提前 break/GeneratorExit）由 scope finally 兜底 terminate
# + 关闭管道，保证 fd 不随任务数累积。
_exec_scope = _threading.local()


def _close_proc_pipes(proc, label: str = "") -> None:
    """显式关闭子进程 stdin/stdout/stderr 管道（幂等，异常吞掉）。

    仅 terminate/kill 不关闭 PIPE 时，fd 要等 Popen 对象被 GC 才释放；读线程持有
    引用会让释放更晚，长跑 worker 因此累积匿名 pipe 直至 EMFILE（Issue #1982）。
    """
    if proc is None:
        return
    for _name in ("stdin", "stdout", "stderr"):
        _stream = getattr(proc, _name, None)
        if _stream is None:
            continue
        try:
            _stream.close()
        except Exception:
            pass


def _scope_procs():
    """当前 stream_agent 作用域的进程集合（不在作用域内返回 None）。"""
    return getattr(_exec_scope, "procs", None)


def _track_reader_threads(*threads: _threading.Thread):
    """把本轮 spawn 的 stdout/stderr reader 线程登记进当前作用域。

    Issue #1982 复审：异常/cancel/requeue 路径由 _close_exec_scope 兜底时，
    reader 线程此前从未被 join——terminate+close 管道产生 EOF 后线程本应退出，
    但守护线程不被等待就无法确认回收（线程对象与队列残留至调度周期结束）。
    登记后在 scope 收尾统一 join（带超时，不阻塞任务路径）。
    """
    threads_set = getattr(_exec_scope, "reader_threads", None)
    if threads_set is not None:
        threads_set.update(t for t in threads if t is not None)


def _track_proc(proc: subprocess.Popen, backend: str = "", cwd: str = ""):
    with _active_procs_lock:
        proc._grape_backend = backend
        proc._grape_cwd = os.path.normcase(os.path.realpath(cwd)) if cwd else ""
        _active_procs.add(proc)
    procs = _scope_procs()
    if procs is not None:
        procs.add(proc)


def _untrack_proc(proc: subprocess.Popen):
    with _active_procs_lock:
        _active_procs.discard(proc)
    procs = _scope_procs()
    if procs is not None:
        procs.discard(proc)
    _close_proc_pipes(proc)


def _close_exec_scope(prev_scope):
    """结束本轮执行作用域：terminate 尚未回收的进程、关闭全部管道并 join reader 线程。

    Issue #1982 复审：join 顺序必须是 terminate → close（管道关闭产生 EOF 唤醒
    readline）→ join；先 join 再 close 会因 reader 阻塞在 readline 上无法唤醒。
    join 带 1.5s 超时，线程异常存活时仅告警不阻塞任务路径。
    """
    procs = _scope_procs()
    reader_threads = getattr(_exec_scope, "reader_threads", None)
    _exec_scope.procs = prev_scope
    _exec_scope.reader_threads = None
    for proc in list(procs or ()):
        try:
            if proc.poll() is None:
                # 流作用域收尾：本轮回合即将返回、调用方在等结果，宽限压到 3s
                # 有意窄于 PROCESS_TERM_GRACE_SECONDS（任务收尾可以等落盘）。
                _terminate_proc(proc, "stream-scope", grace_seconds=_STREAM_SCOPE_GRACE_SECONDS)
        except Exception:
            pass
        try:
            _close_proc_pipes(proc)
        except Exception:
            pass
        with _active_procs_lock:
            _active_procs.discard(proc)
    for t in list(reader_threads or ()):
        try:
            if t.is_alive():
                t.join(timeout=1.5)
            if t.is_alive():
                log.warning("stream-scope reader thread still alive after join(1.5s): "
                            f"{t.name}; daemon thread, left to finish on EOF")
        except Exception:
            pass


def active_task_processes(backend: str, cwd: str) -> list:
    """Select only live child processes owned by this executor and exact workdir."""
    key = os.path.normcase(os.path.realpath(cwd))
    with _active_procs_lock:
        return [proc for proc in _active_procs
                if getattr(proc, "_grape_backend", "") == backend
                and getattr(proc, "_grape_cwd", "") == key
                and proc.poll() is None]


def terminate_task_agents(backend: str, cwd: str) -> dict:
    """收尾作用域内的 agent 进程统一走两级清理，返回 killed/escaped/failed/escalated 汇总。"""
    totals = {"killed": 0, "escaped": 0, "failed": 0, "escalated": 0}
    for proc in active_task_processes(backend, cwd):
        # 取消路径宽限压到 3s：取消是用户主动要求尽快停下，不走 PROCESS_TERM_GRACE_SECONDS。
        facts = _terminate_proc(proc, f"{backend} task cancellation",
                              grace_seconds=_CANCEL_GRACE_SECONDS) or {}
        totals["killed"] += len(facts.get("killed") or ())
        totals["escaped"] += len(facts.get("escaped") or ())
        totals["failed"] += len(facts.get("failed") or ())
        totals["escalated"] += 1 if facts.get("escalated") else 0
        _untrack_proc(proc)
    if totals["killed"] or totals["escaped"] or totals["failed"]:
        log.info(f"terminate_task_agents backend={backend} cwd={cwd}: "
                 f"killed={totals['killed']} escaped={totals['escaped']} "
                 f"failed={totals['failed']} escalated={totals['escalated']}")
    return totals


# 流级收尾/任务取消的窄宽限（有意窄于 PROCESS_TERM_GRACE_SECONDS：取消是用户主动
# 要求尽快停下、流级收尾不必等落盘）。3 为策略性初值，无来源（同仓相邻取值同样
# 无测量）：<undecided: 流作用域/取消路径收尾时长的 P95 实测>。
_STREAM_SCOPE_GRACE_SECONDS = 3
_CANCEL_GRACE_SECONDS = 3

def terminate_active_agents(grace_seconds: int = 5):
    """服务停机时终止所有运行中的 agent 子进程（opencode 等）。

    子进程被杀 → stdout 管道 EOF → executor 线程的 reader/主循环 break → 线程结束，
    uvicorn `shutdown_default_executor()` 不再等待 → 服务快速退出，避免 stop-sigterm 超时。

    同时将 DB 中所有 running/dispatched 状态的 agent_tasks 和对应 events 标记为 failed，
    防止服务重启后留下悬空任务（status=running 但实际进程已终止）。

    graceful-shutdown-requeue-design.md Step 1：
    - 失败原因细化并**同步写进 events.result**（否则事件详情页「失败原因」会兜底显示
      summary，如 "A2A: → coding" 无意义，见 #2337）；
    - 对被 force-fail 的本机任务**统一释放 busy 槽**（release_busy_slot），杜绝每次重启漏槽；
    - REMOTE 任务（worker 承载）继续跳过。
    """
    _SHUTDOWN_EVENT_REASON = "任务被系统重启/停机中断，可能未完成，请重派"
    _SHUTDOWN_TASK_REASON = ("任务被系统重启/停机中断（server shutdown/restart）；"
                             "可能未完成或有部分产出，请人工确认后重派（redispatch）")
    with _active_procs_lock:
        procs = list(_active_procs)
        _active_procs.clear()
    for proc in procs:
        try:
            _terminate_proc(proc, "shutdown")
        except Exception:
            pass
        _close_proc_pipes(proc)
    if procs:
        log.info(f"terminate_active_agents: terminated {len(procs)} running agent subprocess(es)")
    # 标记 DB 中 running/dispatched 任务（防止重启后悬空）。
    # Issue #404 自杀修复（2026-10-15）：REMOTE 任务（worker 承载引擎，credential_id>0）的
    # 进程活在远端 worker 上，与主控进程生死无关——主控停机不等于任务死了。停机时把它们
    # 标 failed 会在部署类任务停主控时自杀（agent 通过 SSH systemctl stop grape-main →
    # 本函数把任务标 failed → worker 侧进程仍在跑但上报被幂等保护拒绝 → 任务永败）。
    # Issue #537 升级（2026-10-30）：#404 的"跳过"留下 running/dispatched 悬空——下游
    # （zombie recovery / 心跳判死 / 活跃计数）无法区分"正常跑"与"等自报"，重启窗口内
    # worker 心跳断 → 引擎被标 offline → zombie recovery 误判 failed → 终态定格（生产
    # exec incident case 误报实例）。改为显式中间态 pending_self_report + pending_since 落时刻：
    #   - worker 继续执行并自报（complete_task/fail_task 从 pending 正常转换，终态幂等
    #     只拦真终态 completed/failed/cancelled/timeout_failed）；
    #   - 超时兜底 = scheduler 每轮扫描的 pending 超时回收（默认 30min → timeout_failed）；
    #   - 悬空兜底 = worker 侧 recover-orphans + scheduler zombie recovery（引擎离线
    #     持续 > 阈值才判死，见 scheduler_loop）。
    # 只有本机 DIRECT 任务（runtime_id=0 或本机引擎 credential_id=0）的子进程确实被
    # 上面的 SIGTERM 杀掉了，照旧标 failed。
    try:
        from src.kernel.session_manager import db, db_lock
        from src.domains.runtime.event_store import update_event_complete
        import time as _time
        _now = _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime())
        with db_lock:
            c = db.cursor()
            # 查询所有 running/dispatched 任务 + 引擎归属（credential_id>0 = REMOTE worker 承载）
            c.execute(
                "SELECT t.id, t.event_seq, t.runtime_id, "
                "COALESCE(ar.credential_id, 0) "
                "FROM agent_tasks t "
                "LEFT JOIN agent_runtimes ar ON ar.id = t.runtime_id "
                "WHERE t.status IN ('running','dispatched')"
            )
            stale_tasks = c.fetchall()
            _remote_pending = 0
            # Issue #4340：真实失败数（DIRECT 分支 UPDATE 实际命中行数）。
            # 旧汇总行用 len(stale_tasks) 候选总数冒充失败数：REMOTE 任务走
            # pending_self_report 不计失败，REMOTE-only 窗口会虚报（生产 9/9 全 REMOTE、
            # 真实 failed=0），污染失败率与复盘结论。
            _failed_direct = 0
            for task_id, event_seq, runtime_id, cred_id in stale_tasks:
                # REMOTE 任务：进程在 worker 上活着 → 置 pending_self_report 等自报
                # （不释放 busy 槽——任务仍占 worker 引擎槽；事件保持 running 等自报收口）
                if runtime_id and cred_id and cred_id > 0:
                    try:
                        # pending_since 用带时区 ISO-8601 UTC（+00:00）；Issue #588/#9495 教训：
                        # 无偏移的 gmtime() 值在 MySQL 后端会被 parse_dt 按 CST(+08:00) 解释，
                        # 凭空多 8 小时 → 刚置 pending 就被判超时。
                        _now_iso = _time.strftime("%Y-%m-%dT%H:%M:%S+00:00", _time.gmtime())
                        c.execute(
                            "UPDATE agent_tasks SET status='pending_self_report', "
                            "pending_since=? WHERE id=? AND status IN ('running','dispatched')",
                            (_now_iso, task_id)
                        )
                        # 只在真正切到 pending_self_report 时计数（并发自报已终态 → 0 行不计，
                        # 与 failed_direct 同口径：汇总数字对应 DB 实况）
                        if int(c.rowcount or 0) > 0:
                            _remote_pending += 1
                            log.info(f"terminate_active_agents: REMOTE task {task_id} "
                                     f"(runtime={runtime_id}) -> pending_self_report "
                                     f"(worker-owned, awaiting self-report)")
                        else:
                            log.info(f"terminate_active_agents: REMOTE task {task_id} "
                                     f"(runtime={runtime_id}) no longer running/dispatched, skip")
                    except Exception as e:
                        log.warning(f"terminate_active_agents: mark pending_self_report "
                                    f"failed for task {task_id}: {e}")
                    continue
                try:
                    # Issue #4340：补 status 守卫，使 rowcount 反映真实判死条数——
                    # 并发自报把任务推进到终态时命中 0 行，不得计入 failed_direct，
                    # 也不得把已终态任务覆写成 failed。
                    c.execute(
                        "UPDATE agent_tasks SET status='failed', exit_code=-1, "
                        "completed_at=?, stream_ended=1, self_reported=1, errors=? "
                        "WHERE id=? AND status IN ('running','dispatched')",
                        (_now, _SHUTDOWN_TASK_REASON, task_id)
                    )
                    # MySQL 驱动 rowcount 可能为 None，按 0 计
                    if int(c.rowcount or 0) <= 0:
                        log.info(f"terminate_active_agents: stale DIRECT task {task_id} "
                                 f"(seq={event_seq}) no longer running/dispatched, skip force-fail")
                        continue
                    _failed_direct += 1
                    if event_seq:
                        # Issue #369：完整回写事件诊断字段（result/exit_code/completed_at），
                        # 对齐 event_pipeline._fail_event 语义；终态保护天然幂等（双主安全）。
                        # rebase 融合注：reason 用 _SHUTDOWN_EVENT_REASON（上游 #2337 文案；
                        # 原 cherry-pick 版引用过未定义的 _reason，此处修正）。
                        from src.domains.runtime.agents.failure_info import build_failure_info
                        update_event_complete(
                            event_seq, "failed", exit_code=-1,
                            completed_at=_now,
                            result=_SHUTDOWN_EVENT_REASON[:200],
                            failure_info=build_failure_info(
                                error_type="ServiceShutdown", phase="terminated",
                                message=_SHUTDOWN_EVENT_REASON, exit_code=-1))
                    # Step 1：统一释放 busy 槽（不漏槽，防止重启累积卡死队列）
                    if runtime_id:
                        try:
                            from src.domains.runtime.engine.service import release_busy_slot
                            release_busy_slot(runtime_id, cursor=c)
                        except Exception as _rb:
                            log.warning(f"terminate_active_agents: release_busy_slot failed {runtime_id}: {_rb}")
                    log.info(f"terminate_active_agents: marked stale DIRECT task {task_id} (seq={event_seq}) as failed")
                except Exception as e:
                    log.warning(f"terminate_active_agents: failed to mark task {task_id} as failed: {e}")
            db.commit()
            if _remote_pending:
                log.info(f"terminate_active_agents: {_remote_pending} REMOTE task(s) "
                         f"-> pending_self_report (worker-owned, awaiting self-report)")
        if stale_tasks:
            # Issue #4340：中性三字段汇总（候选数 / 真实失败数 / 等待自报数），
            # 仅凭本行即可读出实况，无需回查 agent_tasks；REMOTE-only 窗口不再出现 "as failed"。
            log.info(f"terminate_active_agents: shutdown sweep candidates={len(stale_tasks)} "
                     f"failed_direct={_failed_direct} pending_self_report={_remote_pending}")
            if _failed_direct:
                log.info(f"terminate_active_agents: marked {_failed_direct} stale task(s) as failed")
    except Exception as e:
        log.warning(f"terminate_active_agents: stale task cleanup failed: {e}")



def register_backend(name: str, backend: AgentBackend):
    """注册第三方 Agent 后端（插件接口，~20 行代码即可接入新引擎）"""
    _BACKENDS[name] = backend
    log.info(f"Backend registered: {name} -> {backend.__class__.__name__}")


def get_backend(name: str) -> AgentBackend:
    """按名取 backend，未注册显式抛错（P0-4 暗雷修复，2026-11-13 spec A4/A5）。

    历史行为是静默 fallback opencode——拼写错的引擎名会「跑错引擎」而非报错，
    descriptor 化迁移期尤其危险。显式失败语义在 get_backend_or_none 已局部存在，
    本函数扶正为主路径；消息带已注册清单便于排障。

    调用方对账（改前盘点）：裸调点仅 executor.py:918（暗雷入口，期望受益）；
    cloud_worker.py:789 已 try/except 包裹（抛错后走 fail log，语义正好成立）；
    vcs/adapter.py:49 是同名不同函数（显式 None 判定），不受影响。
    """
    if name not in _BACKENDS:
        raise KeyError(
            f"unknown agent backend: {name!r}; registered backends: "
            f"{sorted(_BACKENDS.keys())}"
        )
    return _BACKENDS[name]


def get_backend_or_none(name: str | None = "") -> AgentBackend | None:
    """[沙箱迁移] 按名取 backend，未注册返回 None（不 fallback opencode）。

    bwrap.py 的沙箱 setup 链按引擎名精确取 backend；未注册的引擎名
    返回 None 走未配置兜底。注：i7 侧 bwrap.py 一直引用本符号但从未定义
    （云沙箱路径不经过 bwrap 故未暴露），本次移植补齐定义。
    """
    if not name:
        return None
    return _BACKENDS.get(name)


_LOCAL_DISCOVERY_BYPASS = contextvars.ContextVar(
    "local_engine_discovery_bypass", default=False)


@contextlib.contextmanager
def local_discovery_bypass():
    """Worker 自身配置驱动的发现不受服务端开关约束（Issue #6736）。"""
    token = _LOCAL_DISCOVERY_BYPASS.set(True)
    try:
        yield
    finally:
        _LOCAL_DISCOVERY_BYPASS.reset(token)


def discover_backends() -> list[dict]:
    """动态发现本地已安装的 Agent 引擎（跨平台）。

    Unix: shutil.which() 查 PATH。
    Windows: shutil.which() 查 PATH（含 PATHEXT）+ os_adapter 额外查找常见安装目录。
    [P0b B3] 引擎清单单源=engine/descriptors/*.json（discover_map 派生），
    drift 守卫 scripts/engine_descriptor_drift.py 对账——新增引擎只落 descriptor。

    Issue #6736：``disable_recognize_local_engine`` 开启时在入口返回空集，候选
    扫描与能力探测都不发生（能力探测会跑 ``acp --help``，GUI 宿主因此被拉起）。
    Worker 注册走 ``local_discovery_bypass()``，按自身配置发现。
    """
    if not _LOCAL_DISCOVERY_BYPASS.get():
        from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
        if disable_recognize_local_engine():
            return []
    from src.domains.runtime.engine.os_adapter import find_cli_candidates
    from src.domains.runtime.engine.descriptor import get_registry
    known = get_registry().discover_map()
    results = []
    for name, info in known.items():
        # PR #2272 F1：候选序扫描（与执行侧 _capable_cli_path 同源）。
        # find_cli 只取第一个命中（PATH 优先），双版本宿主上会拿外部版做单点
        # 能力判定——内部版明明放行 acp，discover 却报 installed=False，引擎行
        # 永不上报（任务无处派发）。改为逐候选跑能力探测，取第一个 capable 命中。
        candidates = find_cli_candidates(info["cli"])
        cli_path = candidates[0] if candidates else ""
        installed = bool(cli_path)
        # CLI 同名防误识别（2026-11-10 实证）：`aishell` 不是 dsh 发行版的独占名——
        # 其它 aishell 工具（如 DevSpace 镜像内同名 CLI）同样命中 find_cli。能力判别走
        # descriptor discover.capability token → 专项检查器（quirk 实现留在各引擎模块，
        # 本表只登记 token → (模块, 函数)，不写引擎名分支）：
        #   "acp"          → aishell_dsh_capable：dsh 发行版独有 `acp` 子命令
        #   "codearts_acp" → codearts_acp_capable：内部版 codearts 放行 `acp` 子命令
        #     （公网 26.x BLOCKED_COMMANDS2 封禁 → installed=False，防假引擎行注册——
        #      服务端 register 会把上报的引擎行点亮 online，假行 = 派单黑洞）
        # 候选级语义：任一候选 capable 即 installed，cli_path 取该 capable 候选
        # （探测按 cli_path 缓存，多候选只各付一次 --help 成本）。
        _cap = info.get("capability")
        if candidates and _cap:
            _checker = _CAPABILITY_CHECKERS.get(_cap)
            if _checker:
                import importlib
                _mod = importlib.import_module(_checker[0])
                _capable = ""
                for _path in candidates:
                    if getattr(_mod, _checker[1])(_path):
                        _capable = _path
                        break
                if _capable:
                    cli_path = _capable
                else:
                    installed = False
        # 反能力闸门（PR #2272 过渡）：同一 CLI 双 descriptor（codearts/codearts-acp）
        # 期间，强形态（acp）可用的二进制不得同时注册弱形态（ndjson）引擎行——
        # 实证内部 2.02 同时放行 `acp` 与 `run`，双行注册 = 同一 CLI 出两个引擎，
        # 选择面歧义 + 探活双份 + 并发治理翻倍（modes spec §2.1 反模式）。
        # 判据复用 codearts_acp_capable（共享缓存，探测成本零增量）：
        #   内部 2.02（acp 放行）→ codearts 不识别，只出 codearts-acp；
        #   公网 26.x（acp 封禁）→ 仅识别 codearts。
        # PR #2272 F1：闸门同样吃候选序——任一候选放行 acp 即拒绝弱形态行
        # （双版本宿主上不能因 PATH 命中恰是公网版就保留弱形态）。
        # modes 落地后 codearts-acp descriptor 并入 modes、本闸门随之废除。
        _reject = info.get("reject_capability")
        if installed and _reject:
            _checker = _CAPABILITY_CHECKERS.get(_reject)
            if _checker:
                import importlib
                _mod = importlib.import_module(_checker[0])
                for _path in candidates:
                    if getattr(_mod, _checker[1])(_path):
                        installed = False
                        break
        results.append({
            "name": name,
            "installed": installed,
            "cli": info["cli"],
            "cli_path": cli_path if installed else "",
            "pip_package": info["pip"],
        })
    return results


def _redact(text, tokens):
    """将文本中的敏感 token 替换为 [REDACTED]（用于日志/事件脱敏）

    [沙箱迁移] P1-8: 内部委托 RedactEngine，支持精确值 + 正则模式两层令牌化。
    向后兼容：签名不变，tokens 参数转为 RedactEngine.secret_values。
    每次调用创建临时引擎——stream_agent 路径无法共享实例。
    """
    if not text:
        return text if text else ""
    from src.domains.runtime.agents.sandbox.redact import RedactEngine
    if not tokens:
        return RedactEngine().redact(str(text)).text
    engine = RedactEngine(secret_values=tokens)
    result = engine.redact(str(text)).text
    engine.clear()  # 确定性清除，不依赖 GC
    return result


def _redact_argv(argv, prompt, tokens) -> list:
    """退出证据用 argv 脱敏：先抹掉内联 prompt，再抹敏感 token，最后限长。

    部分引擎（如 codearts）把 prompt 作为独立 argv 元素传入；只对 token 脱敏会
    让整段 prompt 原文落盘。prompt 先替换为占位符，再做 RedactEngine 令牌化。
    """
    prompt = str(prompt or "")
    out = []
    for arg in argv or []:
        s = str(arg)
        if prompt and prompt in s:
            s = s.replace(prompt, "<<prompt:redacted>>")
        s = _redact(s, tokens)
        if len(s) > 4096:
            s = s[:4096] + "...(truncated)"
        out.append(s)
    return out


def _mask_prompt_arg(text: str, prompt: str) -> str:
    """把 token 里的 prompt 正文换成「长度 + 首段」。

    归一的选项值形态把 prompt 合成进单个 token（``-q=PROMPT``），prompt 只是
    token 的一部分——按包含判定，否则正文原样进错误记录。
    """
    if not prompt or prompt not in text:
        return text
    return text.replace(prompt, f"<prompt {len(prompt)} chars: {prompt[:PROMPT_EVIDENCE_HEAD_CHARS]!r}>")


def _argv_evidence(cmd, prompt: str, tokens) -> str:
    """失败取证的 argv：prompt 只留首段，整体脱敏截断。

    引擎启动失败时 CLI 只打印 usage，argv 是唯一能看出「prompt 被当成了选项」
    的现场；prompt 本体不进取证，避免把任务内容写进错误记录。
    """
    parts = [_mask_prompt_arg(str(arg), prompt) for arg in (cmd or [])]
    evidence = _redact(" ".join(parts), tokens)
    return (evidence if len(evidence) <= ARGV_EVIDENCE_MAX_CHARS
            else evidence[:ARGV_EVIDENCE_MAX_CHARS] + "…")


def _done_evidence(done_errors, identity_errors) -> dict:
    """wrapper done 事件的证据分列。

    wrapper 自报的 exit/stderr/argv 是引擎一手证据，进 ``error_frames``；
    「沙箱跑的是不是本次写入的那份 wrapper」是本仓的启动自检诊断，标
    ``synthetic`` 后单列。两者同标合成会让一手失败被下游按合成诊断降权
    （``completion_evidence`` 只把非合成帧算作真失败证据）。
    """
    done = [str(e) for e in (done_errors or []) if str(e or "").strip()]
    ident = [str(e) for e in (identity_errors or []) if str(e or "").strip()]
    return {
        "errors": done + ident,
        "error_frames": [{"message": e} for e in done],
        "diagnostics": [{"message": e, "synthetic": True} for e in ident],
    }


def _terminate_proc(proc, label: str = "", grace_seconds: float | None = None) -> dict:
    """两级终止 agent 进程树，返回本轮事实 {killed, escaped, failed, escalated}。

    SIGTERM 覆盖进程组与 cwd 反查出的逃逸孙进程（自行 setsid 后 killpg 收不到），宽限
    到点仍未退出即 SIGKILL 收敛；随后 proc.wait() 确认回收。Windows 使用 taskkill /T /F
    终止整个进程树，杀不掉则抛 RuntimeError。
    grace_seconds 缺省取 os_adapter.TERM_GRACE_SECONDS（与 sweeper 巡检同一个配置项），
    调用方显式传值时以传入值为准——短收尾路径（流作用域 / 任务取消）用更窄的宽限。
    """
    facts = {"killed": [], "escaped": [], "failed": [], "escalated": False}
    if proc.poll() is not None:
        return facts
    from src.domains.runtime.engine.os_adapter import (
        TERM_GRACE_SECONDS, is_windows, terminate_process_tree)
    if grace_seconds is None:
        grace_seconds = TERM_GRACE_SECONDS
    if is_windows():
        # Killing only the npm/.cmd launcher can leave the native CLI and tools
        # running. Use the owned PID and wait for its process tree to be killed.
        facts = terminate_process_tree(proc.pid, force=True)
        if not facts.get("killed") and proc.poll() is None:
            raise RuntimeError(f"{label}: failed to terminate process tree pid={proc.pid}")
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            log.warning(f"{label} process tree pid={proc.pid} still alive 5s after taskkill")
        return facts
    facts = terminate_process_tree(
        proc.pid, grace_seconds=grace_seconds,
        workspace=getattr(proc, "_grape_cwd", "") or None)
    try:
        proc.wait(timeout=5)
    except Exception:
        pass
    _killed = len(facts.get("killed") or ())
    _escaped = len(facts.get("escaped") or ())
    _failed = len(facts.get("failed") or ())
    if facts.get("escalated"):
        log.warning(f"{label} force killed (SIGKILL) after grace {grace_seconds}s: "
                    f"killed={_killed} escaped={_escaped} failed={_failed}")
    else:
        log.info(f"{label} terminated gracefully (SIGTERM): "
                 f"killed={_killed} escaped={_escaped} failed={_failed}")
    return facts


def _safe_terminate(proc, label: str = "", grace_seconds: float | None = None) -> bool:
    """容错版 _terminate_proc：终止失败只记日志，不向上抛。

    Windows 下 taskkill /T /F 失败会抛 RuntimeError（_terminate_proc 新语义）。
    杀不掉引擎不该让 worker 整体退出，也不该覆盖调用方正在处理的原始异常
    （如 finally 块里覆盖 try 内的真实错误）。返回是否成功终止。
    """
    try:
        _terminate_proc(proc, label, grace_seconds=grace_seconds)
        return True
    except Exception as _te:
        log.warning(f"{label} terminate failed: {_te}")
        return False


def _terminated_exit_code(proc) -> int:
    """executor 主动终止后的归因退出码。

    取进程实际 returncode（被信号终止即 -15/-9，落 killed 桶）；终止失败拿不到
    returncode 时按 SIGTERM 归，避免把 worker 自己的终止记成引擎 crash。
    """
    code = getattr(proc, "returncode", None)
    if code is not None:
        return int(code)
    return -signal.SIGTERM


# ── 引擎异常退出遗言采集与自愈（issue #317）──
# 已观测 seq 10353/10392：引擎 exit 1、stderr 空、result 截断，事后零线索无法定位。
_LOG_TAIL_MAX_LINES = 50
_LOG_TAIL_MAX_BYTES = 4096
_OOM_KEYWORDS = ("out of memory", "oom-killer", "oom_reaper", "killed process")

# ── stderr 尾采环形缓冲（issue #416）──
# 旧逻辑只保留 stderr 前 200/500 字节，崩溃栈在末尾被截断丢光（E7：hermes
# 启动即死零诊断）。改为保留末尾 ≥2000 字节，可用 HERMES_STDERR_TAIL_BYTES 调整。
STDERR_TAIL_BYTES_DEFAULT = 2000


def _stderr_tail_bytes_for(env: dict | None = None) -> int:
    """stderr 尾采字节上限（HERMES_STDERR_TAIL_BYTES 可调，默认 2000，下限 200）。"""
    _src = (env or {}).get("HERMES_STDERR_TAIL_BYTES") or \
        os.environ.get("HERMES_STDERR_TAIL_BYTES", str(STDERR_TAIL_BYTES_DEFAULT))
    try:
        return max(int(float(_src)), 200)
    except Exception:
        return STDERR_TAIL_BYTES_DEFAULT


class _StderrTailBuffer:
    """stderr 尾采环形缓冲：仅保留末尾 max_bytes 字节（崩溃栈在末尾，issue #416）。

    内存有界：累计超过 2×max_bytes 时折叠为末尾 max_bytes；text() 恒返回末尾
    ≤ max_bytes 字节，头部日志（启动横幅等低价值信息）自然淘汰。
    """

    __slots__ = ("max_bytes", "_chunks", "_total")

    def __init__(self, max_bytes: int = STDERR_TAIL_BYTES_DEFAULT):
        self.max_bytes = max(int(max_bytes), 200)
        self._chunks: list[str] = []
        self._total = 0

    def append(self, s: str):
        if not s:
            return
        self._chunks.append(s)
        self._total += len(s)
        if self._total > self.max_bytes * 2:
            joined = "".join(self._chunks)
            keep = joined[-self.max_bytes:]
            self._chunks = [keep]
            self._total = len(keep)

    def text(self) -> str:
        joined = "".join(self._chunks)
        return joined[-self.max_bytes:] if len(joined) > self.max_bytes else joined


ENGINE_EXIT_STDERR_MAX_BYTES_DEFAULT = 1024 * 1024


class _StderrFullBuffer:
    """保留完整 stderr 供退出证据落盘（超过上限时保留尾部，标记截断）。

    与 ``_StderrTailBuffer`` 分工：后者是 done 事件里的短尾采（口径不动），
    本类只为 artifacts 保留尽可能完整的 stderr。
    """

    __slots__ = ("max_bytes", "_chunks", "_total", "truncated")

    def __init__(self, max_bytes: int | None = None):
        if max_bytes is None:
            max_bytes = ENGINE_EXIT_STDERR_MAX_BYTES_DEFAULT
        self.max_bytes = max(int(max_bytes), 4096)
        self._chunks: list[str] = []
        self._total = 0
        self.truncated = False

    def append(self, s: str):
        if not s:
            return
        self._chunks.append(s)
        self._total += len(s)
        if self._total > self.max_bytes * 2:
            joined = "".join(self._chunks)
            keep = joined[-self.max_bytes:]
            self._chunks = [keep]
            self._total = len(keep)
            self.truncated = True

    def text(self) -> str:
        joined = "".join(self._chunks)
        if len(joined) > self.max_bytes:
            self.truncated = True
            return joined[-self.max_bytes:]
        return joined


STDERR_LOG_HEAD_CHARS = 120
STDERR_LOG_TAIL_CHARS = 800
# 失败取证截断：
# ARGV_EVIDENCE_MAX_CHARS 绑定 TAIL（取证整体体积与 stderr 摘要共用口径）。
# PROMPT_EVIDENCE_HEAD_CHARS 是「prompt 首段脱敏宽度」的**独立语义**，不绑 stderr 常量
# （绑上去后调 stderr 截断会静默改变脱敏宽度，故独立）；数值来源 =
# #7158 失败取证设计「能定位 prompt 被当选项即可，不进正文全文」——120 字符足以容纳
# 首行选项语义（含前导 `-` 与换行），不取全文。沙箱副本（_ndjson_common，自包含文件
# 不能 import 本模块）取同值，两侧等宽由
# tests/runtime/test_issue_7158_prompt_argv.py 的守卫用例钉住。
ARGV_EVIDENCE_MAX_CHARS = STDERR_LOG_TAIL_CHARS
PROMPT_EVIDENCE_HEAD_CHARS = 120


def stderr_log_excerpt(text: str, head: int = STDERR_LOG_HEAD_CHARS,
                       tail: int = STDERR_LOG_TAIL_CHARS) -> str:
    """失败日志保留 stderr 首尾：usage 头与真正的报错行同屏可见。

    只取前 N 字符时，yargs 类引擎「Usage…」占满头部，末尾的
    `Unknown argument: -…` 被切掉，失败归因看不到根因。超过 head+tail
    时中间省略并标注删除量，避免日志体积无界。
    """
    s = text or ""
    if len(s) <= head + tail:
        return s
    return f"{s[:head]}…[{len(s) - head - tail} chars omitted]…{s[-tail:]}"


def _push_log_tail(tail: list, line: str):
    """维护引擎 stdout 遗言尾部缓冲：末 50 行 / 累计 4KB 截断。"""
    if not line:
        return
    tail.append(line)
    while tail and (len(tail) > _LOG_TAIL_MAX_LINES
                    or sum(len(_l) for _l in tail) > _LOG_TAIL_MAX_BYTES):
        tail.pop(0)


def _push_exit_tail(tail: list, line: str):
    """退出证据用 stdout 尾采：裁剪口径由 artifacts 模块单点持有。

    与 ``_log_tail``（50 行/4KB，只服务 errors 文案）分开——证据落盘需要更宽的
    尾部，且不得让 artifacts 口径倒逼 errors 文案膨胀。
    """
    if not line:
        return
    tail.append(line)
    from src.domains.runtime.engine.engine_exit_evidence import cap_stdout_tail
    cap_stdout_tail(tail)


def _oom_kill_evidence() -> bool:
    """启发式检查系统日志中是否有内核 OOM killer 记录（仅 POSIX；5s 超时，异常静默）。"""
    if not hasattr(os, "getpgid"):
        return False
    # ① dmesg / journalctl（容器内可能无权限，逐项降级）
    for cmd in (["dmesg"], ["journalctl", "-k", "--no-pager", "-n", "200"]):
        try:
            _out = subprocess.run(cmd, capture_output=True, timeout=5).stdout
            _txt = _out.decode("utf-8", "replace").lower()
            if any(k in _txt for k in _OOM_KEYWORDS):
                return True
        except Exception:
            continue
    # ② 内核/系统日志文件兜底（读尾部 4KB）
    for _path in ("/var/log/syslog", "/var/log/messages", "/var/log/kern.log"):
        try:
            with open(_path, "rb") as _f:
                _f.seek(0, 2)
                _size = _f.tell()
                _f.seek(max(0, _size - _LOG_TAIL_MAX_BYTES))
                _txt = _f.read().decode("utf-8", "replace").lower()
            if any(k in _txt for k in _OOM_KEYWORDS):
                return True
        except Exception:
            continue
    return False


def _attach_session_tmpdir_guard(env: dict, cwd: str, label: str) -> str:
    """Issue #7320：为无 file-channel 落盘钩子的引擎生成任务环境文件并下发每调用复校验。

    返回生成的任务环境文件路径（供调用方登记收尾回收），未生成时为空串。BASH_ENV 走
    快路径，非 bash 解释器（sh/dash/zsh/ksh）由 PATH 垫片覆盖；任一步失败只告警不阻断。
    """
    guard_path = ""
    if not (env.get(ENV_FILE_VAR) or "").strip() and (
            env.get("TASK_TMPDIR") or env.get("SESSION_DIR")):
        try:
            from ..engine.task_env_file import apply_task_env_channel
            path = apply_task_env_channel(env, cwd, {})
            if path and os.path.basename(path).startswith(ENV_FILE_PREFIX):
                guard_path = path
        except Exception as _gfe:
            log.warning(f"{label}session tmpdir guard attach failed: {_gfe}")
    try:
        from ..engine.session_tmpdir import install_shell_guards
        install_shell_guards(env, workspace=cwd)
    except Exception as _sge:
        log.warning(f"{label}session tmpdir shell guard install failed: {_sge}")
    return guard_path


def _engine_startup_gate(*, label: str, backend_name: str, binary: str,
                         repo: str, task_id: str = "",
                         session_id: str = "") -> dict | None:
    """适配层启动健康检查：启动即失败 → 打点/落盘后返回提前收口的 done。

    返回 ``None`` 表示可以继续执行（ok / skip / 探活自身异常）。探活只把「启动
    即失败」提前暴露，二进制缺失仍由 find_cli 的报错负责，两条路径不互相顶替。
    """
    try:
        from src.domains.runtime.engine import engine_exit_evidence as eee
        health = eee.engine_startup_health_check(binary)
    except Exception as exc:
        log.debug(f"{label}engine startup health check skipped: {exc}")
        return None
    if health.get("status") != "fail":
        if health.get("status") == "ok" and health.get("version"):
            log.info(f"{label}{backend_name} startup health check ok "
                     f"(version={health['version']})")
        return None
    detail = str(health.get("detail") or "")[:500]
    log.error(f"{label}{backend_name} startup health check failed: {detail} "
              f"— engine fails at startup, fail fast instead of mid-task")
    try:
        eee.record_engine_exit(
            -1, backend=backend_name, binary=binary, repo=repo,
            agent_type=_runtime_agent_type(label), task_id=task_id,
            session_id=session_id, stderr=detail, stdout_tail=[], argv=[binary])
    except Exception as exc:
        log.debug(f"{label}startup health exit evidence skipped: {exc}")
    return {"exit_code": -1, "text": "", "oc_session_id": session_id,
            "errors": [f"{backend_name} startup health check failed: {detail}"],
            "stderr": detail, "error_frames": []}


def _acp_exit_evidence(done: dict) -> tuple[str, list, dict]:
    """从 ACP done 里取可落盘的退出证据，附带各字段的取证口径。

    ACP 走协议层：引擎原始 stdout/stderr 管道不经过 worker，能拿到的一手证据只有
    process_results 的工具输出尾部、done.stderr 与 done.errors。三者都空时返回空
    文本并在 ``capture_basis`` 注明，避免把「协议层不回传」读成「引擎无遗言」。
    """
    stderr_text = str(done.get("stderr") or "")
    stderr_basis = "done_stderr" if stderr_text.strip() else ""
    lines: list = []
    for proc_result in (done.get("process_results") or []):
        if not isinstance(proc_result, dict):
            continue
        for key in ("stdout_tail", "stderr_tail"):
            lines.extend(str(proc_result.get(key) or "").splitlines())
        if not stderr_basis:
            tail_err = str(proc_result.get("stderr_tail") or "")
            if tail_err.strip():
                stderr_text, stderr_basis = tail_err, "process_results_stderr_tail"
    if not stderr_basis:
        errors_text = "\n".join(str(e) for e in (done.get("errors") or [])
                                if str(e).strip())
        if errors_text:
            stderr_text, stderr_basis = errors_text, "done_errors"
    stdout_basis = "process_results" if lines else ""
    if not lines:
        text = str(done.get("text") or "")
        if text.strip():
            lines, stdout_basis = text.splitlines(), "done_text"
    if not stderr_basis:
        stderr_basis = "acp_protocol_no_raw_stderr"
    if not stdout_basis:
        stdout_basis = "acp_protocol_no_raw_stdout"
    return stderr_text, lines, {"stderr": stderr_basis, "stdout": stdout_basis}


def _stream_acp(prompt, cwd, session_id, event_type, backend,
                account, user_id, env_extra, bot_token, user_token,
                agent_name, agent_label, max_exec_seconds,
                repo_key: str = "", event_seq: int = 0) -> Generator:
    """ACP 引擎统一入口（P0a A3，2026-11-13 spec：三份同构 _stream_*_acp 收敛）。

    分派判定 = backend 自报 acp_backend() 能力钩子（与引擎名解耦，duck-typed；
    不用 protocol 属性——云沙箱路径已用其判定 hermes 专用 ACP 云分支，本机
    分派不得连带改变云路径语义）。引擎 quirk 全部经钩子注入：
    - env 组装：acp.get_env（各引擎自带凭据/环境注入）；
    - prepare_env（可选，aishell 形态）：env_extra 合并后落 0600 token 文件，
      结束时清 cwd 下 .grape-sess-*.tok（含 kill 后残留的 glob 兜底）；
    - 事件流：acp.stream_execute（hermes/hwcloud/aishell 的差异已收编到
      各自客户端薄子类，见 acp_client.py）。
    脱敏/占位符/事件收口与原三函数逐行同构（等价性由 C02-C04 E2E 闸门守护）。
    """
    acp = backend.acp_backend()

    label = f"{agent_label} " if agent_label else ""

    _acp_agent_cmd = ""
    try:
        from src.domains.runtime.engine.os_adapter import find_cli as _find_cli_acp
        _acp_agent_cmd = _find_cli_acp(getattr(backend, "binary", "") or "") or ""
    except Exception:
        _acp_agent_cmd = ""
    _acp_health_fail = _engine_startup_gate(
        label=label, backend_name=(getattr(backend, "name", "") or ""),
        binary=_acp_agent_cmd, repo=repo_key or "", session_id=session_id or "")
    if _acp_health_fail is not None:
        yield ("done", _acp_health_fail)
        return

    # 基线清理 helper 的 cutoff 锚（只清本任务窗口内创建的 token 文件，不误删并发任务文件）
    task_started_at = time.time()

    env = acp.get_env(account=account, user_id=user_id)
    env["DEVOPS_EVENT_TYPE"] = event_type

    # P2：平台 VCS token（BOT_*/USER_*）不再注入 agent env，收口到 grape CLI + GRAPE_SESSION_TOKEN。
    # _assemble_env 仅注入机制元数据（VCS_API_BASE/VCS_NAME）与用户云凭据（openai 等）。
    _assemble_env(env, kind=("chat" if event_type == "chat" else "devops"),
                  label=label, bot_token=bot_token, user_token=user_token,
                  user_id=user_id, repo_key=repo_key)
    if agent_name:
        env["AGENT_NAME"] = agent_name
    # Issue #7320：临时目录事件按引擎归属；引擎名随任务 env 下传，session_tmpdir
    # 的事件不依赖调用方额外传参。
    env.setdefault("GRAPE_ENGINE_NAME", getattr(acp, "name", "") or "")
    # Issue #3424：命中 dsh 清洗正则 /KEY|PASSWORD|SECRET|TOKEN/i 的任务级变量（场景自定义
    # 变量，如 VOD_API_TOKEN）不能并入 agent 父进程 env——那是 dsh 的 ambient 层，会被
    # scrubbedParentEnv() 抹成"不存在"，技能读到空串后整步跳过、流水线被末节点自动结单
    # （#3347/#3385/#3386/#3387/#3390/#3394 实证）。引擎自报 task_env_file_channel 时才分离：
    # 走任务级 env 文件通道（prepare_env 落 0600 文件 → GRAPE_TASK_ENV_FILE 下发）；
    # 不命中正则的键原样进 env（零回归）。
    _task_env_items: dict = {}
    # 只有"自报通道 + 真有 prepare_env 落盘钩子"同时成立才分离：否则值既不进 agent env
    # 也不落文件 → 静默丢失（#3424 审查 Medium）。当前仅 aishell 自报且自带 prepare_env。
    _file_channel = bool(getattr(acp, "task_env_file_channel", False)
                         and callable(getattr(acp, "prepare_env", None)))
    # 子进程凭据通道：自报 auth_file_channel 的后端（dsh 系）把 token 落成文件、父 env 的
    # GRAPE_SESSION_TOKEN 会被 scrub → 就绪只能在该文件落盘之后发布。
    _auth_file_channel = _backend_auth_file_channel(acp)
    if _file_channel:
        env_extra, _task_env_items = split_task_env(env_extra)
    if env_extra:
        env.update(env_extra)
    if _file_channel:
        # Issue #6872：会话临时目录决策并入任务环境文件，跨调用事实源与每调用复校验尾段
        # 都靠这份文件经 BASH_ENV 生效；同时让 finally 按「本任务文件」口径回收它。
        # 仅 file-channel（dsh 系，每次 bash 工具调用独立命名空间）需要逐调用复校验；
        # 其余引擎（hermes/hwcloud/codearts/opencode）由两处既有机制覆盖：① prepare 阶段
        # 的 ensure/verify（agent.py / direct_executor.py / scheduler.py，与引擎名无关）
        # 已把不可持久声明切到工作区 .tmp；② 同一个 agent 进程内 /tmp 是同一份——bwrap
        # 引擎在进程启动时一次性 `--tmpfs /tmp`（sandbox/_compat_module.build_bwrap_cmd），
        # 非 bwrap 引擎直接共享宿主 /tmp，多次 bash 调用读同一目录，声明路径跨调用不变。
        try:
            from ..engine.session_tmpdir import session_tmpdir_fact_items
            # split_task_env 已把敏感名（含 GRAPE_SESSION_TMP_KEY）挪进 _task_env_items，
            # 以 items 打底 + env 覆盖才能拿到完整决策视图。
            _fact_src = dict(_task_env_items)
            _fact_src.update(env)
            for _k, _v in session_tmpdir_fact_items(_fact_src).items():
                _task_env_items.setdefault(_k, _v)
        except Exception as _sfe:
            log.warning(f"{label}session tmpdir fact items failed: {_sfe}")
    # Issue #4479：引擎子进程 env 剥离 PYTHONHOME/PYTHONPATH（env_extra 可能显式下发或
    # 由 os.environ 继承）——否则 agent shell 里的 grape 启动即 SRE module mismatch。
    from src.domains.runtime.engine.cli_env_guard import sanitize_engine_env
    sanitize_engine_env(env)
    _apply_runtime_env_contract(env, event_type=event_type, account=account,
                                repo_key=repo_key, label=label,
                                backend_name=(getattr(backend, "name", "") or ""),
                                event_seq=event_seq)

    # 任务级 env 合并完成后的收尾钩子（aishell 形态；同原通用 CLI 路径语义）：
    # aishell（dsh 框架）会 scrub env 里 /TOKEN/i 变量，prepare_env 把
    # GRAPE_SESSION_TOKEN 落成 0600 临时文件 + GRAPE_AUTH_FILE 穿透。
    # 必须在 env_extra 之后：token 是任务级的，此刻才进 env。
    _auth_file = None
    _task_env_file = None
    _prepare_env = getattr(acp, "prepare_env", None)
    _has_prepare_env = callable(_prepare_env)
    if _has_prepare_env:
        try:
            # 传 cwd：bwrap 沙箱 /tmp 为私有 tmpfs，token 文件须落工位目录才沙箱内可见
            _auth_file = _call_prepare_env(_prepare_env, env, cwd, _task_env_items)
        except Exception as _pe:
            log.warning(f"{label}prepare_env failed: {_pe}")
        # Issue #3424：任务级 env 文件由 prepare_env 落盘并经该变量下发；记下**本任务**的
        # 路径供 finally 显式删。只认本任务文件：本次确有过分离 + 前缀一致 + mtime 不早于
        # 本任务起点——单看 env 变量会被继承/嵌套场景里别人的路径骗到，删掉不属于本任务的
        # 文件（审查 CS5-16）。
        _task_env_file = None
        _candidate = env.get(ENV_FILE_VAR) or ""
        if _candidate and os.path.basename(_candidate).startswith(ENV_FILE_PREFIX):
            try:
                # 1s 容差：mtime 是秒级精度（且部分文件系统写入延迟抖动），
                # 与本任务起点同秒内的文件仍算「本任务落盘」，避免误判为他人文件而不删。
                if os.path.getmtime(_candidate) >= task_started_at - 1:
                    _task_env_file = _candidate
            except OSError as _mtime_err:
                # 文件不在了（写失败/已被清理）→ 无需再删；但不能静默：
                # 静默 except 会越过 tests/silent_except_baseline.json 的 ratchet
                #（executor.py 基线 18），且排查「env 文件没删掉」时看不到这一跳。
                log.debug(f"task env file mtime probe skipped: {type(_mtime_err).__name__}: {_mtime_err}")

    # Issue #7320：没有 file-channel 落盘钩子的引擎（hermes/codearts/opencode/atomcode）
    # 也要拿到跨调用事实源与每调用复校验：在执行入口统一生成任务环境文件并下发。
    _guard_path = _attach_session_tmpdir_guard(env, cwd, label)
    if _guard_path:
        _task_env_file = _guard_path

    # Issue #6851：prepare_env 之后才记录，清单才包含它落盘的
    # GRAPE_AUTH_FILE / GRAPE_TASK_ENV_FILE 等最终注入键。
    _log_task_env_keys(env, label=label,
                       backend_name=(getattr(backend, "name", "") or ""))

    # Issue #6562：唯一发布点——只认 prepare_env 的返回值（不回读 env），
    # 避免 prepare_env 失败时把 ambient/上一任务残留的合规文件当凭据。
    _publish_auth_ready(env, cwd=cwd, file_channel=_auth_file_channel,
                        auth_file=_auth_file, label=label,
                        backend_name=(getattr(backend, "name", "") or ""))
    # Issue #6562：发布后立即自检认证契约（AUTH_FILE / AUTH_READY / token 三通道），不满足只告警不阻断。
    _check_auth_env_contract(env, file_channel=_auth_file_channel, label=label,
                             backend_name=(getattr(backend, "name", "") or ""))

    # 技能路径占位符替换（direct 模式：按 skills/<agent_type>/<skill>/ 的结构解析）
    try:
        from src.kernel.config import replace_skill_dir_placeholders
        prompt = replace_skill_dir_placeholders(prompt)
    except Exception:
        pass

    # 脱敏 token 列表
    _tokens = [t for t in (bot_token, user_token) if t]

    def _redact_text(text):
        if not text or not _tokens:
            return text
        s = str(text)
        for t in _tokens:
            if t:
                s = s.replace(t, "[REDACTED]")
        return s

    try:
        for evt_type, data in acp.stream_execute(
            prompt, cwd, session_id=session_id, env=env,
            max_exec_seconds=max_exec_seconds, agent_label=label,
        ):
            if evt_type == "text":
                yield ("text", _redact_text(data))
            elif evt_type == "tool_use":
                if isinstance(data, dict):
                    data["input"] = _redact_text(json.dumps(data.get("input", {}), ensure_ascii=False, default=str))
                yield ("tool_use", data)
            elif evt_type == "tool_result":
                yield ("tool_result", _redact_text(data))
            elif evt_type == "tool_finish":
                # issue #3819：dict 契约（text/tool/tool_call_id）逐字段脱敏；
                # 旧 str 路径同样走 _redact_text，两层防线一致（审查 Optional）。
                if isinstance(data, dict):
                    data["text"] = _redact_text(data.get("text", ""))
                    data["tool"] = _redact_text(data.get("tool", ""))
                    # Issue #5054：长命令尾部回显字段同源脱敏（stdout/stderr 可能含 token）。
                    for _k in ("stdout_tail", "stderr_tail", "summary"):
                        if _k in data:
                            data[_k] = _redact_text(data.get(_k, ""))
                else:
                    data = _redact_text(data)
                yield ("tool_finish", data)
            elif evt_type == "done":
                if isinstance(data, dict):
                    data["text"] = _redact_text(data.get("text", ""))
                    data["stderr"] = _redact_text(data.get("stderr", ""))
                    # Issue #5054：done.process_results 里的尾部输出逐项脱敏。
                    for _pr in (data.get("process_results") or []):
                        if isinstance(_pr, dict):
                            _pr["stdout_tail"] = _redact_text(_pr.get("stdout_tail", ""))
                            _pr["stderr_tail"] = _redact_text(_pr.get("stderr_tail", ""))
                            if "summary" in _pr:
                                _pr["summary"] = _redact_text(_pr.get("summary", ""))
                    # ACP 退出证据落盘（Issue #6743）
                    try:
                        from src.domains.runtime.engine import engine_exit_evidence as _eee
                        _acp_stderr, _acp_tail, _acp_basis = _acp_exit_evidence(data)
                        _eee.record_engine_exit(
                            data.get("exit_code", 0),
                            backend=(getattr(backend, "name", "") or ""),
                            binary=_acp_agent_cmd,
                            repo=(env.get("REPO_FULL_NAME") or repo_key or ""),
                            agent_type=_runtime_agent_type(label),
                            task_id=str(env.get("GRAPE_TASK_ID") or ""),
                            session_id=(data.get("oc_session_id") or session_id or ""),
                            stderr=_redact_text(_acp_stderr),
                            stdout_tail=[_redact_text(_ln) for _ln in _acp_tail],
                            argv=[_acp_agent_cmd], capture_basis=_acp_basis)
                    except Exception as _acp_rec_e:
                        log.debug(f"{label}ACP engine exit evidence skipped: {_acp_rec_e}")
                yield ("done", data)
            else:
                yield (evt_type, _redact_text(data) if isinstance(data, str) else data)
    finally:
        _cleanup_session_auth_file(cwd, _auth_file, task_started_at, _task_env_file)


def _assemble_env(env: dict, *, kind: str, label: str = "",
                  bot_token: str = "", user_token: str = "", user_id: int = 0,
                  repo_key: str = "", username: str = "") -> None:
    """组装 agent 执行环境（P2：平台 VCS token 不再注入 agent env）。

    - **BOT_GITCODE_TOKEN / BOT_GITHUB_TOKEN / USER_GITCODE_TOKEN / USER_GITHUB_TOKEN / BOT_TOKEN
      一律不再注入**（vcs-env-token-boundary-audit-design.md P2）：平台长期凭据只在服务端
      进程内流转，agent 侧统一经 `grape git/git-repo/issues`（携带 GRAPE_SESSION_TOKEN=tk_）转发。
    - 机制元数据（VCS_API_BASE / VCS_NAME）仍注入，供技能判断平台。
    - 用户云凭据（非 VCS 平台 token：openai/custom 等）仍按 user_id 注入——这些是
      chat/任务需要的模型凭据，与 VCS 平台 token 无关。
    - 参数 bot_token/user_token 仅用于日志脱敏（_tokens 列表），不再写入 env。
    """
    # user_id 类型归一：chat 链路传 str（user["id"]），devops 链路传 int——
    # 在汇点统一转 int（str 不可比 int，未归一会 TypeError 中断整个任务）。
    # 归一失败静默为 0 会让 scope=user worker 认领不到（仓库规则：任务 user_id
    # 必须正确），故失败必须留痕（QA #1230 I3：静默降级不可接受）。
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        log.warning(f"_assemble_env: user_id not int-coercible ({user_id!r}), "
                    f"degrading to 0 — user-scoped credential injection disabled")
        user_id = 0
    # grape CLI PATH 注入（Windows 部署缺口：install-worker.ps1 未像 install-worker.sh:615
    # 把 worker venv bin 注册进 PATH，agent shell 里 `grape` 找不到——2026-11-07 真任务
    # 实证 event 1）。目录存在才前缀注入；机器级 PATH 修复后此注入自然冗余无害。
    # agent 调用继续用裸 `grape`，无需绝对路径/prompt 模板改动。
    #
    # 为什么不用「Linux 同等方法」（把 venv bin 注册进用户/机器 PATH）——四个实测/结构性风险：
    #   1. 影子命令：worker venv Scripts 里有 python.exe/pip.exe 等，注册进用户 PATH 会
    #      shadow 全机 python/pip（真机 ls 实证 12 个 exe）；
    #   2. setx 1024 字符截断：用户 PATH 超长被静默截断，直接损坏；
    #   3. 非幂等：重复安装/升级重复追加，卸载通常不清理 → PATH 残骸累积；
    #   4. 作用域错位：Linux unit Environment 仅服务进程可见，Windows 用户 PATH 全局生效
    #      且已运行进程不重启不生效。
    # 正规部署修复应注册「只含 grape 启动器 shim 的专用目录」（不含 python/pip），见
    # plan 文档 §5 TODO；本注入与该修复可并存。
    try:
        from src.domains.runtime.engine.os_adapter import default_install_dir
        _gbin = os.path.join(default_install_dir(), ".venv",
                             "Scripts" if os.name == "nt" else "bin")
        _gexe = "grape.exe" if os.name == "nt" else "grape"
        if os.path.isfile(os.path.join(_gbin, _gexe)):
            env["PATH"] = _gbin + os.pathsep + env.get("PATH", "")
    except Exception:
        pass
    # 平台 VCS token 不再注入（P2）。bot_token/user_token 保留仅作日志脱敏用途，
    # 若确需在此记录是否持有，仅 print 长度摘要即可，值绝不进 env。
    # Issue #344: 改用带预刷新的 token 获取函数，避免拿到过期 token。
    if kind == "chat":
        if not user_token and has_user_id(user_id):
            try:
                # D37/S57：repo 上下文按 repo_key 前缀派生 provider；无 repo_key 时
                # 按用户已绑定身份的第一条（由数据决定，代码不写平台名）
                from src.api.deps import get_user_token_for, get_user_token_for_repo
                from src.domains.mgmt.public import get_grape_account_by_id
                _acc = get_grape_account_by_id(user_id)
                if _acc:
                    if repo_key:
                        user_token = get_user_token_for_repo(repo_key, _acc["username"],
                                                             user_id=user_id) or ""
                    else:
                        from src.domains.mgmt.public import list_platform_links
                        # A 批：兜底平台也要覆盖"只有 PAT、无 OAuth 身份行"的账号
                        _ids = list_platform_links(str(user_id)) or []
                        _prov = str((_ids[0] or {}).get("provider") or "") if _ids else ""
                        user_token = (get_user_token_for(_acc["username"], user_id=user_id,
                                                         provider=_prov) or "") if _prov else ""
            except Exception as e:
                log.warning(f"Fallback resolve user platform token failed: {e}")
                user_token = ""
        if user_token:
            log.info(f"{label}chat task: user token present (len={len(user_token)}), NOT injecting into env (P2)")
        else:
            log.warning(f"{label}NO user platform token available for chat; VCS ops go through grape CLI + session token")
        # chat env 兜底（Issue #1757 / #4363）：仅补缺失键，env_extra 显式值优先，绝不覆盖。
        # Issue #1757 复审：仓库身份统一走 derive_repo_identity（与 chat_repo_env / 事件链同源），
        # 不再自己调 split_owner_repo，避免两份派生逻辑漂移。
        # Issue #4363：逐变量 setdefault 补齐，不再以「REPO_OWNER 是否存在」为整块闸门
        # （OWNER 有值、NAME 缺失时旧闸门整块跳过，runbook 的 --repo "$REPO_NAME" 全空）。
        if repo_key and not repo_key.startswith("chat:"):
            # #4363：chat 的 env_extra 是用户显式值，只补缺失、不收敛（不覆盖显式 REPO_NAME）。
            _fill_repo_identity_env(env, repo_key=repo_key, label=label, converge=False)
        if "GRAPE_SERVER_URL" not in env:
            try:
                from src.kernel.prompt_builder import _local_port
                env["GRAPE_SERVER_URL"] = f"http://127.0.0.1:{_local_port()}"
            except Exception as e:
                log.warning(f"{label}chat env fallback server url failed: {e}")
    elif bot_token:
        log.info(f"{label}devops event task: bot token present (len={len(bot_token)}), NOT injecting into env (P2)")
        # GitHub bot token 不再注入（agent 侧一律 grape CLI 转发）

    # Issue #1858：旧快照/旁路路径三面基址兜底（仅补缺失键，不覆盖显式值）。
    # A2A 回退 worker 回连基址（控制面语义），不与业务基址混用。
    if env.get("GRAPE_SERVER_URL"):
        env.setdefault("GRAPE_VCS_BASE_URL", env["GRAPE_SERVER_URL"])
        env.setdefault("GRAPE_ISSUE_BASE_URL", env["GRAPE_SERVER_URL"])
        env.setdefault("GRAPE_A2A_BASE_URL",
                       env.get("RUNTIME_SERVER_URL") or env["GRAPE_SERVER_URL"])

    # VCS API base URL + 名称注入（skill 中 $VCS_API_BASE 引用，适配多 VCS provider）
    if repo_key:
        try:
            from src.kernel.prompt_builder import _vcs_api_base, _vcs_name
            env["VCS_API_BASE"] = _vcs_api_base(repo_key)
            env["VCS_NAME"] = _vcs_name(repo_key)
        except Exception as e:
            log.warning(f"Failed to inject VCS_API_BASE: {e}")

    # 用户云凭据注入（devops 的 user_id=仓库归属用户，见 event_pipeline _issue_scene_uid）
    # #219：huawei_cloud / codearts 的 AK-SK 不再经 env 注入（按需获取或自定义场景变量），跳过。
    if has_user_id(user_id):
        try:
            from src.domains.mgmt.public import get_credentials
            for c in get_credentials(user_id):
                provider = c.get("provider", "")
                cfg = c.get("config", {})
                if provider in ("huawei_cloud", "codearts"):
                    continue
                for k, v in cfg.items():
                    k_upper = k.upper()
                    # 防御：任何以 *_TOKEN / *_KEY / *_SECRET / *_PASSWORD 结尾的云凭据
                    # 仍属于敏感凭据，但它们是模型云凭据（openai/api_key 等），
                    # chat 任务确实需要——与 VCS 平台 token 边界不同，按 P2 范围保留。
                    env[k_upper] = str(v)
                # provider=openai: api_key → OPENAI_API_KEY（codex 读此变量）
                if provider == "openai" and cfg.get("api_key"):
                    env["OPENAI_API_KEY"] = str(cfg["api_key"])
        except Exception as e:
            from src.kernel.db_errors import missing_schema
            if missing_schema(e):
                # worker 本地库 user_credentials 缺 kind 列：任务照常跑（token 由
                # claim 现取注入），只记 debug，不再每个任务刷一条 WARNING。
                log.debug(f"user credential injection skipped (no local schema): {e}")
            else:
                log.warning(f"Failed to inject user credentials: {e}")

# ── 运行时环境变量注入契约（Issue #2395 / #4363）──────────────────────────
# 变量在 VOD/Issue/Coding/QA 各引擎路径必须口径一致：
#   DEVOPS_EVENT_TYPE  真实事件类型（唯一口径 = executor.stream_agent 的 event_type 参数）
#   ACCOUNT            触发人账号（不是仓库名/仓库全名，历史 Issue #1746）
#   GRAPE_ISSUE_ID     平台内部需求卡片 id（issue 表主键，历史 Issue #667；≠ ISSUE_NUMBER）
#   GRAPE_WORK_BRANCH  场景开发基线分支（服务端场景/Issue 快照解析，历史 Issue #2322）
#   REPO_FULL_NAME/REPO_OWNER/REPO_NAME  仓库身份三元组（Issue #4363）：runbook 的
#     --repo "$REPO_NAME" 依赖此三元组，缺失会让技能命令整条失效。三者由
#     derive_repo_identity 同源派生（REPO_FULL_NAME 权威、缺失回退 repo_key），
#     逐变量补齐（不得以「REPO_OWNER 是否存在」代表三者齐备）。
# 各引擎 get_env() 不再预置空串；任务级 env_extra 合并后由本函数统一补齐/覆盖，
# 缺失时输出可诊断告警（仅变量名与引擎标识，不打印值），并降级继续执行不阻断任务。
_RUNTIME_CONTRACT_ENV = (
    "DEVOPS_EVENT_TYPE",
    "ACCOUNT",
    "GRAPE_ISSUE_ID",
    "GRAPE_WORK_BRANCH",
    "REPO_FULL_NAME",
    "REPO_OWNER",
    "REPO_NAME",
)

# Issue #3905：issue 任务的三变量（DEVOPS_EVENT_TYPE 恒有值，不参与「全缺」判定）
_RUNTIME_CONTRACT_ISSUE_VARS = ("ACCOUNT", "GRAPE_ISSUE_ID", "GRAPE_WORK_BRANCH")

# Issue #5030：按适用性降级的条件变量——GRAPE_ISSUE_ID 在 PR 伪卡片（PR 域任务、
# 事件无 issue 行）/ 卡片未建时确无卡片 id 可取。GRAPE_WORK_BRANCH 的「无场景基线」
# 已由 Issue #6419 的声明一致性告警接管（显式告警、以声明为准补齐），不再降级。
_RUNTIME_CONTRACT_NOT_APPLICABLE_ENV = ("GRAPE_ISSUE_ID",)

# Issue #6664：PR 事件卸载掉了 GRAPE_ISSUE_ID——PR 订阅以 `#pr_*` 伪号或无 Issue 的
# 派发标记（GRAPE_PR_TICKET_ID / ISSUE_NUMBER_MISSING）承载审核点，没有 issue 表卡片主键。
_RUNTIME_CONTRACT_PR_EVENT_ENV = tuple(
    _v for _v in _RUNTIME_CONTRACT_ENV if _v != "GRAPE_ISSUE_ID")
_RUNTIME_CONTRACT_CHAT_ENV = ("DEVOPS_EVENT_TYPE", "ACCOUNT")
_RUNTIME_CONTRACT_SCOPE_ENV = {
    "non_issue": _RUNTIME_CONTRACT_CHAT_ENV,
    "pr_event": _RUNTIME_CONTRACT_PR_EVENT_ENV,
    "issue": _RUNTIME_CONTRACT_ENV,
}

# 连续「三变量全缺」的告警阈值：单条任务缺变量只是 WARNING（24h 949 条淹没在噪声里），
# 连续 N 次全缺说明派发侧整条链路丢 env（正是 #3905 的生产形态），必须升级为 ERROR。
RUNTIME_CONTRACT_STREAK_ALERT = int(os.environ.get("GRAPE_ENV_CONTRACT_STREAK_ALERT", "10") or 10)


def _model_retry_backoff_base() -> int:
    """Issue #6009 瞬时失败退避基数：GRAPE_CHAT_MODEL_RETRY_BACKOFF_BASE，缺省/非法/<1 → 2。

    2 为经验值（未命中五源），登记 docs/issue-6009/pending-values.md。
    """
    try:
        return max(1, int(os.environ.get("GRAPE_CHAT_MODEL_RETRY_BACKOFF_BASE", "2") or 2))
    except (TypeError, ValueError):
        return 2


def _model_retry_backoff_max() -> float:
    """Issue #6009 瞬时失败退避上限（秒）：GRAPE_CHAT_MODEL_RETRY_BACKOFF_MAX，缺省/非法/<=0 → 8。

    8 为经验值（未命中五源），登记 docs/issue-6009/pending-values.md。
    """
    try:
        val = float(os.environ.get("GRAPE_CHAT_MODEL_RETRY_BACKOFF_MAX", "8") or 8)
    except (TypeError, ValueError):
        return 8.0
    return val if val > 0 else 8.0


_contract_streak: dict = {}
_contract_streak_lock = threading.Lock()


def reset_runtime_env_contract_streak() -> None:
    """清空连续全缺计数（测试 seam / 进程内告警重置）。"""
    with _contract_streak_lock:
        _contract_streak.clear()


def _runtime_label_head(label: str) -> tuple:
    """拆分执行标签首个 ``|`` 段为 ``(kind, agent_type)``（Issue #6299）。

    标签形如 ``"[Agent:coding|repo:o/r]"`` / ``"[Autopilot:issue|repo:o/r]"``：
    kind = ``:`` 前的种类（agent/autopilot/chat/event-conv…，小写），
    agent_type = ``:`` 后的值。两者共用同一份解析，避免 GoF Duplicated Code 漂移。
    """
    try:
        s = (label or "").strip()
        if s.startswith("["):
            s = s[1:]
        head = s.split("|", 1)[0]
        if ":" in head:
            kind, agent = head.split(":", 1)
            # 截断 40 与 insight.observability 的 backend/agent_type 标签同口径。
            _kind = (kind or "").strip()[:40].lower() or "unknown"
            _agent = (agent or "").strip()[:40] or "unknown"
            return _kind, _agent
    except Exception:
        pass
    return "unknown", "unknown"


def _runtime_agent_type(label: str) -> str:
    """从执行标签解析 agent_type（低基数维度）。失败归 ``unknown``。

    Issue #7005：标签尾部的 ``]`` 一并剥掉（``[Agent:coding]`` 解析出
    ``coding]`` 会让按 agent_type 的域分级判据永远 miss）。
    """
    return _runtime_label_head(label)[1].strip("]").strip()


def _record_contract_missing(missing: list, backend_name: str, label: str,
                             issue_scoped: bool = True, dims: str = "") -> None:
    """Issue #3905：契约缺失结构化计数 + 连续全缺升级告警（观测不得拖垮任务）。

    ``issue_scoped``（PR #2170 复审 Optional）：只有 Issue 域任务参与「连续全缺」计数。
    autopilot / chat 任务本就没有 ISSUE 变量，此前任一条非 issue 任务以
    ``full_missing=false`` 就把进程级单计数清零、且跨 backend/agent_type 混合累计，
    混合流量下「连续 N 次三变量全缺」可能永不触发。改为按 ``(backend, agent_type)``
    分桶、非 issue 域直接跳过。

    Issue #5030（PR 审查 Optional）：全缺判定只用 ``missing``（真缺失）。按适用性降级的
    条件变量已由调用方从 ``missing`` 排除，不能再以「所有空值变量」凑 full_missing，
    否则 PR 伪卡片/无场景任务的「结构性不适用」会误触连续全缺 ERROR。
    """
    agent_type = _runtime_agent_type(label)
    try:
        from src.domains.insight.observability import record_runtime_env_contract_missing
        for _name in missing:
            record_runtime_env_contract_missing(backend_name, agent_type, _name)
    except Exception as _obs_e:  # noqa: BLE001 - 指标失败只降级 debug
        log.debug(f"runtime env contract metric forward failed: {_obs_e}")
    if not issue_scoped:
        return
    full_missing = all(name in missing for name in _RUNTIME_CONTRACT_ISSUE_VARS)
    key = (backend_name or "", agent_type)
    with _contract_streak_lock:
        if full_missing:
            _contract_streak[key] = _contract_streak.get(key, 0) + 1
        else:
            _contract_streak[key] = 0
        streak = _contract_streak[key]
    limit = max(1, RUNTIME_CONTRACT_STREAK_ALERT)
    if full_missing and streak >= limit and streak % limit == 0:
        _dims = dims or ("backend=" + (backend_name or "-") + ", agent=" + agent_type)
        log.error(f"{label}runtime env contract missing on {streak} consecutive tasks: "
                  f"missing={','.join(missing)} ({_dims}); "
                  f"dispatch path is dropping env — check agent_tasks.env_extra snapshot "
                  f"(Issue #3905)")


def _runtime_label_kind(label: str) -> str:
    """从执行标签解析前缀种类（agent / autopilot / chat / event-conv…）。

    标签形如 ``"[Agent:coding|repo:o/r]"`` / ``"[Autopilot:issue|repo:o/r]"``；
    取 ``[`` 后首个 ``:`` 之前的一段，用于 Issue #6299 的显式域分级——
    autopilot 标签内层是 issue，单看 ``_runtime_agent_type`` 会误判为 Issue 域。
    """
    return _runtime_label_head(label)[0]


def _record_contract_not_applicable(skipped: list, backend_name: str, label: str) -> None:
    """Issue #5030（PR 架构复审 F1）：不适用变量独立结构化计数。

    分级把「结构性不适用」降到 debug 后，它与「真缺失被误降级」在生产日志上不可区分
    （日志等级 ≥ INFO 时 debug 不入 Loki）。这里按与 missing 相同的
    (backend, agent_type, var) 维度计数，让两类分布可对比观测；指标失败只降级 debug。
    """
    if not skipped:
        return
    agent_type = _runtime_agent_type(label)
    try:
        from src.domains.insight.observability import (
            record_runtime_env_contract_not_applicable,
        )
        for _name in skipped:
            record_runtime_env_contract_not_applicable(backend_name, agent_type, _name)
    except Exception as _obs_e:  # noqa: BLE001 - 指标失败只降级 debug
        log.debug(f"runtime env contract not-applicable metric forward failed: {_obs_e}")


def _runtime_contract_scope(env: dict, event_type: str, agent_type: str = "",
                            label_kind: str = "") -> tuple:
    """Issue #3905 / #6299：本次任务实际适用的契约变量集合。

    非 Issue 域任务（autopilot 定时任务 / chat）本就没有 Issue 编号：
    ``GRAPE_ISSUE_ID``（卡片 id）与 ``GRAPE_WORK_BRANCH``（场景基线）不适用，
    继续按「缺失」告警会让 Loki 的 24h 计数永远无法归零（每任务一条噪声）。

    Issue #6299：改为**显式** ``agent_type``（+ 标签前缀/事件类型）分级，不再用
    「env 里是否带 ISSUE_NUMBER」推断是否为 Issue 域——派发侧丢号时会把 issue 任务
    误降为 chat 域，形成假阴性。chat / autopilot 仅校验 DEVOPS_EVENT_TYPE + ACCOUNT；
    其它 / 未知 agent_type 走 Issue 必需集，兼容旧标签。
    """
    _et = (event_type or "").strip().lower()
    _at = (agent_type or "").strip().lower()
    _lk = (label_kind or "").strip().lower()
    _non_issue = _at == "chat" or _lk == "chat" or _et == "chat" \
        or _at.startswith("autopilot") or _lk.startswith("autopilot") \
        or _et.startswith("autopilot")
    _pr_carrier = _et.startswith("pull_request") or _et.startswith("note_hook_pr") \
        or bool(str(env.get("GRAPE_PR_TICKET_ID") or "").strip()) \
        or bool(str(env.get("ISSUE_NUMBER_MISSING") or "").strip())
    _pr_exempt = _pr_carrier \
        and not str(env.get("GRAPE_ISSUE_ID") or "").strip() \
        and not str(env.get("GRAPE_ISSUE_ID_RESOLVE_FAILED") or "").strip()
    if _non_issue:
        _scope = "non_issue"
    elif _pr_exempt:
        _scope = "pr_event"
    else:
        _scope = "issue"
    return _RUNTIME_CONTRACT_SCOPE_ENV[_scope]

def _canonicalize_repo_identity_env(env: dict, *, repo_key: str = "") -> list:
    """仓库改名后把 REPO_* 三元组改写为上游规范名（Issue #5407）。

    背景：`repo_key` 是任务创建时的仓库身份，仓库在 VCS 侧改名后长期停留旧名，
    技能按 `--repo "$REPO_NAME"` 拼出的命令全命中旧名。上游 3xx 跟随成功与改名
    webhook 都会把「旧名→新名」写入 `kernel.repo_rename`（仓库 id 主键），这里在
    注入前按它回写三元组，保证新任务拿到的就是新名。

    只改 `REPO_FULL_NAME`/`REPO_OWNER`/`REPO_NAME`：`REPO_KEY` 是平台内凭据与登记
    的主键，登记行尚未迁移时改写它会让 bot 凭据查找落空（改名 webhook 负责落库迁移）。

    返回被改写的变量名列表（仅用于日志/诊断，不含任何敏感值）。
    """
    full = (env.get("REPO_FULL_NAME") or "").strip()
    rk = (repo_key or env.get("REPO_KEY") or "").strip()
    if not full and not rk:
        return []
    try:
        from src.kernel.repo_rename import canonical_full_name, canonical_repo_key

        canonical = canonical_full_name("", full) if full else ""
        if not canonical and rk:
            _new_key = canonical_repo_key(rk)
            if _new_key:
                canonical = _new_key.split(":", 1)[1]
        if not canonical and full and ":" in rk:
            # 无前缀裸名 + 带前缀 repo_key：用 repo_key 的平台前缀再查一次
            canonical = canonical_full_name(rk.split(":", 1)[0], full)
        if not canonical or "/" not in canonical:
            return []
        owner, _, name = canonical.partition("/")
        if not owner or not name:
            return []
    except Exception as e:  # noqa: BLE001 - 改名映射不可用时保持原值（零回归）
        log.debug(f"runtime env contract: repo rename canonicalize skipped: {e}")
        return []
    changed = write_repo_identity_env(env, canonical, owner, name)
    if changed:
        # 只打变量名与新值（仓库名本身不是敏感信息），便于排查改名同步是否生效
        log.info(f"runtime env contract: REPO_* canonicalized to {canonical} "
                 f"(changed={','.join(changed)})")
    return changed


def _fill_repo_identity_env(env: dict, *, repo_key: str = "", label: str = "",
                            backend_name: str = "", converge: bool = True) -> list:
    """逐变量补齐仓库身份三元组，按需收敛到同一仓库（Issue #4363 / #4819）。

    以 ``REPO_FULL_NAME``（缺失回退 ``repo_key``）经 ``derive_repo_identity`` 派生
    三元组：补齐步骤只填**缺失**的键；``converge=True`` 时补齐后做一致性收敛，把
    指向其它仓库的键改写为派生值。改名回写（``_canonicalize_repo_identity_env``）
    先于收敛，按规范名覆盖三元组。

    chat 兜底块传 ``converge=False``：不做一致性收敛，保留 env_extra 显式值
    （chat 的显式 REPO_NAME 视为用户意图）。返回被收敛改写的键名；被改写时写
    ``REPO_IDENTITY_CORRECTED`` 标记并输出结构化告警。
    """
    rk = (repo_key or "").strip()
    if rk.startswith("chat:"):
        return []
    # Issue #7350：注入侧形态校验——REPO_FULL_NAME 剥前缀后不是 owner/name（账号名/
    # 纯属主名）时拒绝该值，登记 grape_repo_identity_invalid_total 并按 repo_key 派生。
    _injected_full = (env.get("REPO_FULL_NAME") or "").strip()
    if _injected_full:
        from src.kernel.repo_key import sanitize_injected_repo_full_name
        _sanitized_full = sanitize_injected_repo_full_name(
            _injected_full, rk, source="executor")
        if _sanitized_full != _injected_full:
            env["REPO_FULL_NAME"] = _sanitized_full
    # Issue #5407：改名后三元组可能「齐但旧」——补齐判据之前先按规范名回写。
    _canonicalize_repo_identity_env(env, repo_key=rk)
    if not all((env.get(k) or "").strip() for k in _REPO_IDENTITY_ENV):
        repository = (env.get("REPO_FULL_NAME") or "").strip()
        if repository or rk:
            try:
                from src.kernel.repo_key import derive_repo_identity
                full_name, owner, name = derive_repo_identity(repository, rk)
            except Exception as e:
                log.warning(f"{label}runtime env contract: repo identity derive failed "
                            f"(backend={backend_name or '-'}): {e}")
            else:
                for key, value in zip(_REPO_IDENTITY_ENV, (full_name, owner, name)):
                    if value and not (env.get(key) or "").strip():
                        env[key] = value
    if not converge:
        return []
    # Issue #4819：三键各自有值却指向不同仓库时按 REPO_FULL_NAME 收敛，否则技能用
    # --owner/--repo 拼出的命令会命中错误仓库（403/404）。
    _identity_before = {k: (env.get(k) or "").strip() for k in _REPO_IDENTITY_ENV}
    try:
        from src.kernel.repo_key import enforce_repo_identity_env
        changed = enforce_repo_identity_env(env, rk) or []
    except Exception as e:  # noqa: BLE001 - 收敛失败保持原值（零回归）
        log.warning(f"{label}runtime env contract: repo identity enforce skipped "
                    f"(backend={backend_name or '-'}): {e}")
        return []
    if changed:
        env["REPO_IDENTITY_CORRECTED"] = "1"
        _identity_after = {k: (env.get(k) or "").strip() for k in _REPO_IDENTITY_ENV}
        log.warning(
            f"{label}runtime env contract: REPO_IDENTITY_INCONSISTENT "
            f"(changed={','.join(changed)} from={_identity_before} "
            f"to={_identity_after} repo_key={rk or '-'} "
            f"backend={backend_name or '-'}); converged to REPO_FULL_NAME")
    return changed


def _grade_contract_vars(env: dict, scope, not_applicable,
                        *, repo_key: str = "") -> tuple[list[str], list[str]]:
    """按适用性对契约变量分级，返回 ``(missing, skipped)``。

    - ``missing``：真正缺失、须 WARNING 并计入缺失指标；
    - ``skipped``：条件不适用（PR 伪卡片 / 卡片未建的 GRAPE_ISSUE_ID），只打
      debug 并计入独立「不适用」计数；
    无仓库上下文的通用 chat 任务不把仓库三变量视为必需；仓库三变量在有仓库上下文时
    仍属必需，缺失进 ``missing``。
    """
    _has_repo_context = bool(
        any((env.get(k) or "").strip() for k in _REPO_IDENTITY_ENV)
        or ((repo_key or "").strip()
            and not (repo_key or "").strip().startswith("chat:"))
    )
    absent = []
    missing = []
    for name in scope:
        if (env.get(name) or "").strip():
            continue
        if name in _REPO_IDENTITY_ENV and not _has_repo_context:
            continue
        absent.append(name)
        if name in _RUNTIME_CONTRACT_NOT_APPLICABLE_ENV and name in not_applicable:
            continue
        missing.append(name)
    skipped = [n for n in absent if n not in missing]
    return missing, skipped


def _resolve_event_type(event_type: str, env: dict, event_seq: int = 0) -> str:
    """Issue #6851：任务真实事件类型的统一取值口径（入参 → env 快照 → events 行）。

    派发快照（env_extra）已是同源真值来源，worker 传参为空时不得把它一并抹成空串；
    两者皆空再按 ``event_seq`` 回查 events 行，覆盖「任务行 event_type 为空」的遗留任务。
    仍取不到返回空串，交由契约告警暴露，绝不臆造其它事件类型。

    与派发侧 ``event_pipeline.resolve_dispatch_event_type`` 的分叉：本函数运行在已建好
    任务之后，只认入参/快照/events 行这些可核对来源，不做 chat 内在来源兜底——此刻
    丢失的 event_type 也可能是非 chat 任务（快照未持久化），据 agent_type 臆造 chat 会把
    「派发丢值」伪装成正常；chat 的真实来源由派发侧在建任务时按内在来源写入快照。
    """
    _et = str(event_type or "").strip()
    if not _et:
        _et = str((env or {}).get("DEVOPS_EVENT_TYPE") or "").strip()
    if not _et and event_seq:
        try:
            from src.domains.runtime.event_store import event_type_for_seq
            _et = str(event_type_for_seq(event_seq) or "").strip()
        except Exception as exc:  # noqa: BLE001 - 查询失败只降级，不阻断任务
            log.debug(f"event_type resolve skipped (seq={event_seq}): "
                      f"{type(exc).__name__}: {exc}")
    return _et


def _log_task_env_keys(env: dict, label: str = "", backend_name: str = "") -> None:
    """Issue #6851：任务启动日志记录注入的 env 键集合，供 agent/运维核对派发口径。

    只列键名，敏感键也只留名字、绝不打印值；不阻断执行。缺失契约变量的诊断由
    ``_apply_runtime_env_contract`` 的告警行负责，本函数只提供可对账的键清单。
    """
    if not env:
        return
    try:
        from src.domains.runtime.engine.task_env_file import is_sensitive_name
        keys = sorted(str(k) for k in env.keys())
        sensitive = [k for k in keys if is_sensitive_name(k)]
        plain = [k for k in keys if k not in sensitive]
        log.info(f"{label}task env keys (backend={backend_name or '-'}): "
                 f"plain={','.join(plain) or '-'} sensitive={','.join(sensitive) or '-'}")
    except Exception as exc:  # noqa: BLE001 - 诊断日志失败不阻断执行
        log.debug(f"{label}task env keys log skipped: {type(exc).__name__}: {exc}")


def _apply_runtime_env_contract(env: dict, *, event_type: str = "", account: str = "",
                                repo_key: str = "", label: str = "",
                                backend_name: str = "", event_seq: int = 0) -> dict:
    """任务级 env 合并后统一补齐运行时契约变量（Issue #2395 / #4363 / #5030）。

    - DEVOPS_EVENT_TYPE 以本次真实 event_type 为权威值（覆盖 env_extra 中的空串/旧值）；
    - ACCOUNT 缺失时回退调用方 account，但拒绝把仓库标识（含 `/`/`:`）误当账号；
    - GRAPE_ISSUE_ID 缺失时按 ISSUE_NUMBER（仓库 Issue 编号）解析内部卡片 id，
      语义与 ISSUE_NUMBER 区分：前者是 issue 表主键，后者是仓库 Issue 编号；
    - GRAPE_WORK_BRANCH 缺失/不一致时以场景声明为准补齐并显式告警（Issue #6419，
      见 ``_injected_wb``/``_declared_wb`` 一致性校验；查询故障经 strict=True 上抛）；
    - REPO_FULL_NAME/REPO_OWNER/REPO_NAME 逐变量 setdefault 补齐（derive_repo_identity
      同源派生，不再以 REPO_OWNER 存在性为整块闸门）。
    - GRAPE_AUTH_READY 不在本函数推导：就绪标记统一由装配入口在凭据就绪后发布
      （``_publish_auth_ready``），避免同一判据多处实现、语义分叉（#6562）。
    任一必需变量仍缺失 → WARNING（只列变量名 + 引擎/agent 标签，不打印值），不阻断；
    Issue #3905 / #6299：非 Issue 域任务（autopilot / chat）只校验 DEVOPS_EVENT_TYPE +
    ACCOUNT（见 ``_runtime_contract_scope`` 显式 agent_type/label_kind 分级），缺失同时
    进结构化指标，连续三变量全缺升级 ERROR。
    Issue #5030：**告警按适用性分级**——GRAPE_ISSUE_ID 在 PR 伪卡片（PR 域任务、事件
    无 issue 行）/卡片未建时视为「不适用」，只打 debug、不计缺失，另记独立结构化计数；
    其余变量（DEVOPS_EVENT_TYPE / ACCOUNT / 仓库三元组 / GRAPE_WORK_BRANCH）缺失仍打
    WARNING，文案带 seq / task_id / issue / backend 便于定位。
    """
    # Issue #6851：本次真实 event_type 优先，其次 env 快照、最后 events 行按 seq 回查；
    # 解析结果回写 env，保证 direct 与 worker 两条路径同源同口径。
    event_type = _resolve_event_type(event_type, env, event_seq)
    if event_type:
        env["DEVOPS_EVENT_TYPE"] = event_type
    if not (env.get("ACCOUNT") or "").strip():
        candidate = (account or "").strip()
        if candidate and "/" not in candidate and ":" not in candidate:
            env["ACCOUNT"] = candidate
    # Issue #5030：两个「条件适用」变量的不适用标记——只有确实无从取值时才置位，
    # 解析异常（真故障）保持 applicable，继续按缺失告警。
    _not_applicable = set()
    if not (env.get("GRAPE_ISSUE_ID") or "").strip():
        issue_number = str(env.get("ISSUE_NUMBER") or "").lstrip("#").strip()
        if issue_number and repo_key:
            try:
                from src.domains.runtime.pipeline.event_pipeline import fill_issue_id_env
                # Issue #6534：只写按编号解析出的内部主键；解析失败落标记 + WARNING，
                # 绝不把 ISSUE_NUMBER 当 GRAPE_ISSUE_ID 兜底写入。
                # Issue #5030（PR 审查 Required）：strict=True 让查询故障抛到外层 except
                # 走 WARNING；仅「查无卡片」返回 False 才置 not_applicable，不得把真故障
                # 静默成 debug。
                if not fill_issue_id_env(
                        env, repo_key, issue_number,
                        where=f"{label}runtime env contract", strict=True):
                    # 事件无 issue 行（PR 伪卡片 / 卡片未建）→ 卡片 id 不适用
                    _not_applicable.add("GRAPE_ISSUE_ID")
            except Exception as exc:
                log.warning(f"{label}runtime env contract: GRAPE_ISSUE_ID resolve failed "
                            f"(backend={backend_name or '-'}): {exc}")
        elif str(env.get("PR_NUMBER") or "").strip():
            # PR 域任务（PR 伪卡片）：事件本身没有 issue 行，卡片 id 不适用
            _not_applicable.add("GRAPE_ISSUE_ID")
    # Issue #6419：GRAPE_WORK_BRANCH 与派发声明（场景配置 work_branch）的一致性校验。
    # 派发侧已按场景配置注入；这里以同一份场景声明复核，缺失/不一致时显式告警并以
    # 声明为准补齐——绝不静默回退仓库默认分支，也不让注入值与声明口径漂移。
    _injected_wb = (env.get("GRAPE_WORK_BRANCH") or "").strip()
    _issue_ctx = bool(str(env.get("ISSUE_NUMBER") or "").strip()) or \
        bool(str(env.get("GRAPE_ISSUE_ID") or "").strip())
    _declared_wb = ""
    if repo_key:
        try:
            from src.domains.runtime.engine.repogit import _read_scene_work_branch
            # R1（PR #1460 审查）：_read_scene_work_branch 的 issue_id 形参按
            # issue 表 issue_number（仓库 Issue 编号）索引，与 direct_executor 同口径；
            # 传 GRAPE_ISSUE_ID（内部卡片 id）会命中恒错键，回退查询恒空。
            # Issue #6419 R2：GRAPE_SCENE_ID 是派发侧生效场景（PR 订阅任务为 override
            # 订阅场景），声明基线必须按该场景解析；无场景 id 才回退 ISSUE_NUMBER 的
            # Issue 绑定场景——否则订阅任务会用 Issue 场景基线覆盖订阅声明。
            _scene_id = str(env.get("GRAPE_SCENE_ID") or "").strip()
            if _scene_id:
                _declared_wb = (_read_scene_work_branch(
                    repo_key, env.get("ISSUE_NUMBER") or "",
                    scene_id=_scene_id) or "").strip()
            else:
                _declared_wb = (_read_scene_work_branch(
                    repo_key, env.get("ISSUE_NUMBER") or "") or "").strip()
        except Exception as exc:
            log.warning(f"{label}runtime env contract: GRAPE_WORK_BRANCH declared lookup failed "
                        f"(backend={backend_name or '-'}): {exc}")
    _agent_type = _runtime_agent_type(label)
    if _issue_ctx:
        if _declared_wb and not _injected_wb:
            log.warning(f"{label}runtime env contract: GRAPE_WORK_BRANCH missing from dispatch; "
                        f"using declared scene baseline '{_declared_wb}' instead of repo default "
                        f"branch (backend={backend_name or '-'})")
            env["GRAPE_WORK_BRANCH"] = _declared_wb
            env.pop("GRAPE_WORK_BRANCH_SOURCE", None)
        elif _declared_wb and _injected_wb != _declared_wb:
            log.warning(f"{label}runtime env contract: GRAPE_WORK_BRANCH inconsistent "
                        f"(dispatch='{_injected_wb}', declared='{_declared_wb}'); "
                        f"using declared scene baseline (backend={backend_name or '-'})")
            env["GRAPE_WORK_BRANCH"] = _declared_wb
            env.pop("GRAPE_WORK_BRANCH_SOURCE", None)
        elif not _declared_wb and not _injected_wb:
            # 双缺失不再静默回落：实际分支落点写入结构化字段供下游（技能/事件摘要/
            # 观测）追溯；coding/qa 是基线敏感域（默认分支上提交会误改主干），保留
            # WARNING；vod/spec 等无基线需求域降级 info，消除每任务一条的噪声。
            env["GRAPE_WORK_BRANCH_SOURCE"] = "repo_default"
            _fallback_note = (f"{label}runtime env contract: no declared scene baseline and no "
                             f"GRAPE_WORK_BRANCH injected; worktree will fall back to repo "
                             f"default branch (work_branch_source=repo_default, "
                             f"backend={backend_name or '-'})")
            if _agent_type in ("coding", "qa"):
                log.warning(_fallback_note)
            else:
                log.info(_fallback_note)
    elif _declared_wb and not _injected_wb:
        # 非 Issue 域任务（autopilot/chat）沿用原场景回退，缺失不告警噪声。
        env["GRAPE_WORK_BRANCH"] = _declared_wb
        env.pop("GRAPE_WORK_BRANCH_SOURCE", None)
    # Issue #4363 / #4819：仓库身份三变量逐变量补齐（同源 derive_repo_identity），
    # 不覆盖 env_extra 显式值；补齐后由同一入口做一致性收敛并留告警/标记。
    # chat 的显式 REPO_* 视为用户意图（#4363），不参与收敛。
    _agent_type = _runtime_agent_type(label)
    # Issue #6890：解释器路径按「执行侧主机」校验，派发主机与 worker/沙箱可能不同。
    if _agent_type.strip().lower() == "qa":
        try:
            from src.domains.runtime.pipeline.dispatch_env_declaration import (
                validate_task_interpreter,
            )
            validate_task_interpreter(env, agent_type="qa")
        except Exception as exc:  # noqa: BLE001 - interpreter check must not block execution
            log.warning(f"{label}runtime env contract: GRAPE_PYTHON validation failed: {exc}")
    _is_chat_context = ((event_type or "").strip().lower() == "chat"
                        or _agent_type == "chat"
                        or _runtime_label_kind(label) == "chat")
    _fill_repo_identity_env(env, repo_key=repo_key, label=label,
                            backend_name=backend_name,
                            converge=not _is_chat_context)
    _scope = _runtime_contract_scope(env, event_type, agent_type=_agent_type,
                                     label_kind=_runtime_label_kind(label))
    _missing, _skipped = _grade_contract_vars(env, _scope, _not_applicable,
                                              repo_key=repo_key)
    # Issue #6299：告警行携带 task_id / issue_id / repo / backend / agent_type / event_type，
    # 让「哪个任务、哪条 Issue、哪个后端」可按结构化字段回溯（此前只能靠日志文本 grep）。
    # 仍不进 Prometheus 标签（repo/issue 高基数，指标维度只放 backend/agent_type/var）。
    # Issue #5030：另带 event_seq，与 worker 侧回填日志同键可对账。
    _alert_task_id = str(env.get("GRAPE_TASK_ID") or "").strip()
    _alert_issue_id = str(env.get("GRAPE_ISSUE_ID") or "").strip()
    _alert_repo = str(env.get("REPO_FULL_NAME") or repo_key or "").strip()
    _alert_event_type = str(event_type or env.get("DEVOPS_EVENT_TYPE") or "").strip()
    _alert_dims = (f"seq={event_seq or '-'} task_id={_alert_task_id or '-'} "
                   f"issue_id={_alert_issue_id or '-'} repo={_alert_repo or '-'} "
                   f"backend={backend_name or '-'} agent_type={_agent_type} "
                   f"event_type={_alert_event_type or '-'}")
    # Issue #6851：DEVOPS_EVENT_TYPE 是运行侧入口分档的唯一权威来源，缺值不再静默——
    # 单独打一条稳定可检索的告警（marker=DEVOPS_EVENT_TYPE_MISSING + 任务/事件定位），
    # 便于按 marker 聚合「哪条派发链路丢了事件类型」。该变量的缺失计数由下方
    # _record_contract_missing 按 _missing 统一上报，此处不得再单独计数——否则
    # grape_runtime_env_contract_missing_total{var="DEVOPS_EVENT_TYPE"} 每次 +2。
    # Issue #6664：PR 事件契约口径切换为 pr_event 时打 INFO（GRAPE_ISSUE_ID 豁免可追溯）。
    if _scope == _RUNTIME_CONTRACT_PR_EVENT_ENV:
        log.info(f"{label}runtime env contract scope=pr_event ({_alert_dims}); "
                 f"GRAPE_ISSUE_ID exempt")
    _event_type_missing = not (env.get("DEVOPS_EVENT_TYPE") or "").strip()
    if _event_type_missing:
        log.warning(f"{label}DEVOPS_EVENT_TYPE_MISSING: task continues with empty event "
                    f"type, entry inference degraded ({_alert_dims})")
    if _skipped:
        # Issue #5030：不适用变量只留 debug（不参与 WARNING / 缺失计数）；
        # F1：另记独立结构化计数，保证「不适用」与「真缺失」在监控上可区分。
        log.debug(f"{label}runtime env contract not applicable: {','.join(_skipped)} "
                  f"({_alert_dims})")
        _record_contract_not_applicable(_skipped, backend_name, label)
    if _missing:
        # DEVOPS_EVENT_TYPE 缺失已由上面的 marker 行告警，通用缺失行不再重复列出，
        # 避免同一缺值打两条同义 WARNING；指标与连续全缺判定仍用完整 _missing。
        _listed_missing = ([n for n in _missing if n != "DEVOPS_EVENT_TYPE"]
                           if _event_type_missing else _missing)
        if _listed_missing:
            log.warning(f"{label}runtime env contract missing: "
                        f"missing={','.join(_listed_missing)} "
                        f"({_alert_dims}); task continues with degraded env")
        # Issue #3905：单行 WARNING 无法聚合/告警 → 结构化计数（backend/agent_type/var）
        # + 连续三变量全缺升级 ERROR（派发侧整链丢 env 的确定性信号）。
        # 连续计数只统计 Issue 域任务（autopilot/chat 无 ISSUE 变量，不得稀释告警）。
        # Issue #5030（PR 审查 Optional）：全缺判定只用 missing（真缺失），条件不适用
        # 变量已从 missing 排除——若用 absent，PR 伪卡片任务会凑出误报 ERROR，
        # 稀释「派发整链丢 env」主信号。
        _record_contract_missing(_missing, backend_name, label,
                                 issue_scoped=(_scope == _RUNTIME_CONTRACT_ENV),
                                 dims=_alert_dims)
    # Issue #6562：认证就绪记号由装配入口在凭据真正就绪后统一发布（见 _publish_auth_ready）；
    # 契约层不再自行推导——避免同一判据在三处实现、语义相反。
    return env


_AUTH_FILE_PREFIX = ".grape-sess-"
_AUTH_FILE_LEGACY_PREFIX = "grape-sess-"   # 旧 fallback 产物（无前导点），过渡期兼容
# Issue #6562：同一个 backend 连续多少次契约失败才升级为上报 fail（整机隔离）。
# 单次要降级 unknown，免得一次落盘抖动把整台 worker 隔离 24h。
def _env_positive_int(name: str, default: int) -> int:
    try:
        _v = int(str(os.environ.get(name, default)).strip())
        return _v if _v >= 1 else default
    except (TypeError, ValueError):
        return default


# 连续多少次 fail 才升级为整机隔离；可运维覆盖（来源：单次落盘抖动不应隔离整机，
# 3 次≈3 个任务窗口，与 claim 轮询节奏同量级）。
_ENV_VIS_FAIL_STREAK = _env_positive_int("GRAPE_ENV_VIS_FAIL_STREAK", 3)

_AUTH_FILE_SUFFIX = ".tok"


# 权限位校验是否按 POSIX 语义执行（Windows 无 POSIX mode，见 _auth_file_usable）。
_POSIX_MODE_CHECK = (os.name != "nt")


@contextlib.contextmanager
def _env_vis_file_lock(d: str, name: str):
    """同一 backend 的结论文件读-改-写互斥（多任务并发同机时防丢计数）。

    POSIX 用 flock；Windows 没有 fcntl，退化为无锁（单 worker 并发写窗口极小，
    这里只防计数丢失，不影响判定本身）。
    """
    if os.name == "nt":
        yield
        return
    try:  # pragma: no cover - 仅平台差异
        import fcntl
    except Exception:  # pragma: no cover
        yield
        return
    fh = None
    try:
        fh = open(os.path.join(d, f".{name}.lock"), "a+", encoding="utf-8")
        fcntl.flock(fh, fcntl.LOCK_EX)
    except Exception:
        if fh:
            fh.close()
        fh = None
    try:
        yield
    finally:
        if fh is not None:
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
            finally:
                fh.close()


def _persist_env_visibility(state: dict, backend_name: str = "") -> dict:
    """把认证契约结论按 backend 落盘（Issue #6562 生产者，best-effort）。

    - **按 backend 分文件**：一台 worker 上有多个引擎（dsh / aishell / opencode…），
      单文件"最后写入胜出"会让一个后端的瞬时失败盖掉其它后端的结论；
    - **连续失败计数**：同一个 backend 连续 ``_ENV_VIS_FAIL_STREAK`` 次 fail 才上报
      ``verdict=fail``（整机会被派发准入隔离）；首次/偶发失败降级为 ``unknown``，
      避免一次落盘抖动把整机隔离 24h；
    - 只存键名与判定，不存任何令牌值。

    返回实际上报的字典（调用方据此记指标/日志）。
    """
    reported = {"channel": state.get("channel", ""),
                "channel_ok": bool(state.get("channel_ok")),
                "ready": bool(state.get("ready")),
                "verdict": state.get("verdict", "unknown"),
                "backend": backend_name or "",
                "at": int(time.time())}
    try:
        import re as _re
        base = os.environ.get("GRAPE_WORKER_CONFIG_DIR") or os.path.expanduser("~/.grape")
        d = os.path.join(base, "env_visibility")
        os.makedirs(d, exist_ok=True)
        name = _re.sub(r"[^A-Za-z0-9_.-]", "_", backend_name or "default") or "default"
        path = os.path.join(d, f"{name}.json")
        _tmp_tag = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
        # 读-改-写整段加锁：并发任务同 backend 时，两个进程各自读到旧计数会互相覆盖，
        # 连续失败永远到不了阈值（隔离失效）。临时文件名带 pid+随机，杜绝互相踩写。
        with _env_vis_file_lock(d, name):
            prev: dict = {}
            try:
                with open(path, encoding="utf-8") as f:
                    prev = json.load(f) or {}
            except Exception:
                prev = {}
            fails = int(prev.get("consecutive_fails") or 0)
            fails = fails + 1 if reported["verdict"] == "fail" else 0
            reported["consecutive_fails"] = fails
            if reported["verdict"] == "fail" and fails < _ENV_VIS_FAIL_STREAK:
                # 单次失败不足以隔离整机：降级 unknown，累积到阈值才升级
                reported["verdict"] = "unknown"
                reported["pending_fail"] = True
            tmp = os.path.join(d, f".{name}.{_tmp_tag}.json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(reported, f, ensure_ascii=False)
            os.replace(tmp, path)
            tmp2 = os.path.join(d, f".latest.{_tmp_tag}.json.tmp")
            with open(tmp2, "w", encoding="utf-8") as f:
                json.dump(reported, f, ensure_ascii=False)
            os.replace(tmp2, os.path.join(d, "latest.json"))
    except Exception as exc:  # noqa: BLE001 - 诊断落盘失败不阻断任务
        log.debug(f"env_visibility persist skipped: {type(exc).__name__}")
    return reported


def _check_auth_env_contract(env: dict, *, file_channel: bool = False,
                             label: str = "", backend_name: str = "") -> dict:
    """Issue #6562：认证就绪的对外契约自检（诊断，不阻断任务）。

    - 通道按后端形态判定：file 通道必须有 ``GRAPE_AUTH_FILE``；env 通道必须有
      ``GRAPE_SESSION_TOKEN``（两者任一为空即"消费者读不到凭据"）；
    - ``GRAPE_AUTH_READY`` 必须为 ``1``（由唯一发布点 ``_publish_auth_ready`` 保证）。
    - 结论写盘供注册上报（``env_visibility`` 生产者），把派发准入从"休眠"变可达。

    返回诊断字典（供指标/探针消费）；不满足时 WARNING（只列变量名与引擎，不打印值）。
    """
    channel_var = "GRAPE_AUTH_FILE" if file_channel else "GRAPE_SESSION_TOKEN"
    channel_ok = bool((env.get(channel_var) or "").strip())
    # 本任务到底有没有被签发凭据。父 env 的三样东西都算「签发了」的证据：
    #   · env 通道：GRAPE_SESSION_TOKEN（dsh 只在子进程里 scrub，父进程仍可见）；
    #   · file 通道：GRAPE_AUTH_FILE（0600 文件路径）+ GRAPE_AUTH_READY=1。
    # 判据写成显式三通道，别再依赖「父 env 一定留着 token」这条隐式契约（QA HR-1）。
    ready = (env.get("GRAPE_AUTH_READY") or "").strip() == "1"
    has_credential = bool((env.get("GRAPE_SESSION_TOKEN") or "").strip()) or (
        bool(file_channel) and (bool((env.get("GRAPE_AUTH_FILE") or "").strip()) or ready))
    # 没有签发 → 无凭据任务（chat/静态分析/离线任务），必须 unknown；否则连续 3 次无凭据
    # 任务会累积成 fail，把整台 worker 隔离 24h——正是 #6562 要修的反向故障。
    # 先定最终 verdict，再一次性落盘——否则"先写 fail 再改 unknown"会把无凭据任务
    # （chat / 无会话）的 fail 留在盘上，经注册上报后被派发准入当成整机不可用。
    if channel_ok and ready:
        verdict = "ok"
    elif not file_channel:
        # env 通道缺失：无凭据任务本来就不该有通道，形态上无法区分"任务不需要"
        # 与"平台没发"，按 unknown 处理（只有声明了 file 通道却拿不到文件才是 fail）。
        verdict = "unknown"
    elif not channel_ok and not has_credential:
        verdict = "unknown"   # 本任务没有签发凭据：无凭据任务不构成整机不可用证据
    elif not channel_ok:
        verdict = "fail"      # 声明了 file 通道、凭据也签发了却没文件 = 消费者确实读不到凭据
    else:
        verdict = "unknown"   # 有文件但 READY 未发布 = 发布点异常，不据此隔离整机
    state = {"channel": channel_var, "channel_ok": channel_ok, "ready": ready,
             "verdict": verdict}
    state = _persist_env_visibility(state, backend_name)
    if state.get("verdict") == "ok":
        return state
    _log = log.warning if state.get("verdict") == "fail" else log.debug
    _log(f"{label}auth env contract not ok (backend={backend_name or '-'}, "
         f"channel={channel_var}, channel_ok={channel_ok}, ready={ready}, "
         f"verdict={state.get('verdict')}) — consumers may misread auth state")
    return state


def _auth_file_usable(path: str, cwd: str = "") -> bool:
    """本任务落盘的会话凭据文件是否可信（Issue #6562）。

    只认 ``prepare_env`` 的产物：命名 ``.grape-sess-*.tok``（兼容旧 fallback 的
    ``grape-sess-*.tok``）、权限 0600（无组/其他位、owner 可读）、非空、且位于
    本任务 cwd 或系统临时目录下（cwd 不可写时 prepare_env 落 /tmp）。
    任意存在的路径（/etc/passwd）、组可读、owner 不可读、零字节均不算凭据。
    """
    if not path or not os.path.isfile(path):
        return False
    base = os.path.basename(path)
    if not (path.endswith(_AUTH_FILE_SUFFIX)
            and (base.startswith(_AUTH_FILE_PREFIX) or base.startswith(_AUTH_FILE_LEGACY_PREFIX))):
        return False
    try:
        st = os.stat(path)
    except OSError as e:
        log.debug(f"auth file stat skipped: {type(e).__name__}")
        return False
    if _POSIX_MODE_CHECK:
        # Windows 的 os.stat().st_mode 不呈现 POSIX 0600（普通可写文件是 0o666），
        # 按 0o077 判定会把已由 ACL 收紧的凭据文件一律判不可用 → READY 永不发布，
        # 正好回到 #6562 要修的「worker 模式被误判未认证」。ACL 收紧由落盘侧保证，
        # Windows 只校验存在/命名/非空/范围。
        if st.st_mode & 0o077:          # 组/其他任何权限
            return False
        if not (st.st_mode & 0o400):    # owner 不可读 → CLI 读不出
            return False
    if st.st_size <= 0:             # 空文件不是凭据
        return False
    if cwd:
        try:
            _p = os.path.realpath(path)
            _roots = [os.path.realpath(cwd), os.path.realpath(tempfile.gettempdir())]
            if not any(os.path.commonpath([_r, _p]) == _r for _r in _roots):
                return False
        except ValueError:
            return False
    return True


def _publish_auth_ready(env: dict, *, cwd: str = "", file_channel: bool = False,
                        auth_file: str | None = None, label: str = "",
                        backend_name: str = "") -> bool:
    """唯一发布点：先撤销外部预置值，再按本任务凭据推导 ``GRAPE_AUTH_READY``。

    - ``file_channel``（dsh 系）：只认 ``prepare_env`` 的**返回值**（``auth_file``），
      不回读 env——否则 prepare_env 失败时会把 ambient/上一任务残留的合规文件当凭据；
    - 直连/env 注入模式：只认本任务 ``GRAPE_SESSION_TOKEN``，并撤销 ambient
      ``GRAPE_AUTH_FILE``（CLI 先读文件后回落 token，残留文件会盖掉有效 token）；
    - 父进程/任务 env 预置的 ``GRAPE_AUTH_READY`` 一律不保留；
    - 无凭据时不设置、不输出 ``0``/``false``；语义是「凭据已注入」，不保证可用，
      消费者仍需以 CLI 调用结果兜底。
    """
    env.pop("GRAPE_AUTH_READY", None)
    env.pop("GRAPE_AUTH_FILE", None)
    if file_channel:
        _candidate = (auth_file or "").strip()
        if not _candidate:
            ready, reason = False, "file_not_returned"
        elif _auth_file_usable(_candidate, cwd):
            ready, reason = True, "ok"
            env["GRAPE_AUTH_FILE"] = _candidate
        else:
            ready, reason = False, "file_unusable"
        _channel = "file"
    else:
        ready = bool((env.get("GRAPE_SESSION_TOKEN") or "").strip())
        reason, _channel = ("ok" if ready else "no_token"), "env"
    if ready:
        env["GRAPE_AUTH_READY"] = "1"
    log.debug(f"{label}auth-ready channel={_channel} ready={ready} reason={reason}")
    try:
        from src.domains.insight.observability import record_runtime_auth_ready
        record_runtime_auth_ready(backend_name, _runtime_agent_type(label), _channel, reason)
    except Exception as _obs_e:  # noqa: BLE001 - 指标失败只降级 debug
        log.debug(f"auth-ready metric forward failed: {_obs_e}")
    return ready


def _backend_auth_file_channel(backend) -> bool:
    """后端凭据通道：会 scrub 父 env 的后端必然只能走文件通道（#6562）。

    能力位自洽守卫：自报 ``scrubs_parent_env`` 却漏声明 ``auth_file_channel`` 时按文件
    通道处理并告警——否则会被当成直连模式，凭据已被 scrub 却仍发布 READY（假就绪）。
    """
    _declared = bool(getattr(backend, "auth_file_channel", False))
    if not _declared and getattr(backend, "scrubs_parent_env", False):
        log.warning(f"backend {getattr(backend, 'name', '') or '?'} scrubs parent env but "
                    f"does not declare auth_file_channel; treating it as a file channel")
        _declared = True
    return _declared


def _publish_cloud_auth_ready(env: dict, *, backend, cwd: str = "", label: str = "") -> bool:
    """云沙箱路径的就绪发布入口（#6562）。

    通道由**后端能力位**派生，不硬编码 env：云沙箱不调 ``prepare_env``、不会产生
    ``GRAPE_AUTH_FILE``；若某条会 scrub 父 env 的后端（dsh 系）出现在云路径，按 file
    通道交给 ``_publish_auth_ready`` fail-closed（``file_not_returned``），绝不据箱内
    ``GRAPE_SESSION_TOKEN`` 置位——否则消费者读到「已认证」却拿不到凭据，正是 #6562
    要修的故障反向复发。
    """
    _file_channel = _backend_auth_file_channel(backend)
    if _file_channel and getattr(backend, "scrubs_parent_env", False):
        # 可见化：此路径不落盘，scrub 后端在本路径必然拿不到凭据文件
        log.warning(f"{label}cloud sandbox with scrubbing backend "
                    f"{getattr(backend, 'name', '') or '?'}: prepare_env is not on this path "
                    f"→ GRAPE_AUTH_READY stays unset")
    return _publish_auth_ready(env, cwd=cwd, file_channel=_file_channel,
                               auth_file=None, label=label,
                               backend_name=(getattr(backend, "name", "") or ""))


def stream_chat_agent(prompt: str, cwd: str, session_id: str = "",
                      account: str = "", user_id: int = 0,
                      user_token: str = "",
                      env_extra: dict | None = None,
                      agent_name: str = "",
                      agent_label: str = "",
                      backend_name: str = "",
                      repo_key: str = "",
                      max_exec_seconds: int = 600,
                      model_retry_max: int = 0) -> Generator:
    """chat 语义专用执行器：以用户身份运行（P2：不注入平台 token，VCS 走 grape CLI + 会话 token）。

    与 stream_devops_agent 隔离：本函数签名不含 bot_token，从调用方层面杜绝
    「以仓库 bot token 冒充用户身份」可能（§十 写操作隔离）。
    """
    yield from stream_agent(
        prompt, cwd, session_id=session_id, event_type="chat",
        backend_name=backend_name, account=account, user_id=user_id,
        env_extra=env_extra, bot_token="", user_token=user_token,
        agent_name=agent_name, agent_label=agent_label,
        repo_key=repo_key,
        max_exec_seconds=max_exec_seconds,
        model_retry_max=model_retry_max,
    )


def stream_devops_agent(prompt: str, cwd: str, session_id: str = "",
                        event_type: str = "",
                        account: str = "", repo_user_id: int = 0,
                        bot_token: str = "",
                        env_extra: dict | None = None,
                        agent_name: str = "",
                        agent_label: str = "",
                        backend_name: str = "",
                        repo_key: str = "",
                        max_exec_seconds: int = 600,
                        event_seq: int = 0) -> Generator:
    """devops 事件语义专用执行器：以仓库身份运行（P2：不注入 VCS 平台 token）。

    repo_user_id 为仓库归属用户（仅用于注入云凭据），与 chat 用户 token 严格分离——
    事件任务无法以用户身份写 GitCode（§十 写操作隔离）。签名不含 user_token。
    """
    yield from stream_agent(
        prompt, cwd, session_id=session_id, event_type=event_type or "issue_opened",
        backend_name=backend_name, account=account, user_id=repo_user_id,
        env_extra=env_extra, bot_token=bot_token, user_token="",
        agent_name=agent_name, agent_label=agent_label,
        repo_key=repo_key,
        max_exec_seconds=max_exec_seconds,
        event_seq=event_seq,
    )


def stream_agent(prompt: str, cwd: str, session_id: str = "",
                 event_type: str = "", backend_name: str = "",
                 account: str = "", user_id: int = 0,
                 env_extra: dict | None = None,
                 bot_token: str = "", user_token: str = "",
                 agent_name: str = "",
                 agent_label: str = "",
                 repo_key: str = "",
                 max_exec_seconds: int = 600,
                 model_retry_max: int = 0,
                 event_seq: int = 0) -> Generator:
    """流式执行 Agent（public wrapper）。

    dsh 在通用 CLI 分支创建的 token 文件必须在整个生成器生命周期结束后清理，
    包括正常完成、异常退出和调用方提前关闭生成器的路径。

    Issue #1982：为本轮所有引擎子进程建立 fd 收口作用域——正常结束由
    _untrack_proc 关闭管道；异常/cancel/requeue/消费方提前中断/GeneratorExit
    由 finally 兜底 terminate + 关闭 stdin/stdout/stderr，避免 pipe fd 泄漏。
    """
    _auth_state: dict = {"started_at": time.time()}
    prev_scope = _scope_procs()
    _exec_scope.procs = set()
    _exec_scope.reader_threads = set()
    try:
        yield from _stream_agent_impl(
            prompt, cwd, session_id=session_id, event_type=event_type,
            backend_name=backend_name, account=account, user_id=user_id,
            env_extra=env_extra, bot_token=bot_token, user_token=user_token,
            agent_name=agent_name, agent_label=agent_label,
            repo_key=repo_key, max_exec_seconds=max_exec_seconds,
            model_retry_max=model_retry_max,
            _auth_state=_auth_state, event_seq=event_seq,
        )
    finally:
        if _auth_state.get("prepare_env_attempted") or _auth_state.get("task_env_file"):
            _cleanup_session_auth_file(
                cwd, _auth_state.get("auth_file"), _auth_state.get("started_at"),
                _auth_state.get("task_env_file"))
        _close_exec_scope(prev_scope)


def _policy_blocked_text(message: str,
                         error_code: str = POLICY_BLOCKED_ERROR_CODE) -> str:
    """Explicit result text for a deterministic policy rejection.

    Empty result text made the event store backfill signal termination from a
    negative exit code; a non-empty marked text plus exit_code=1 keeps the
    outcome a platform policy block on every downstream reader.  Command-guard
    denials use COMMAND_BLOCKED instead of POLICY_BLOCKED so machine readers can
    distinguish the two policy sources.
    """
    return f"{error_code}: {message}"


def _policy_denied_done(session_id: str, message: str,
                        error_code: str = POLICY_BLOCKED_ERROR_CODE,
                        stderr: str = "") -> dict:
    """Single source for the fail-closed policy-denied ``done`` payload."""
    return {
        "exit_code": 1,
        "text": _policy_blocked_text(message, error_code),
        "error_code": error_code,
        "oc_session_id": session_id or "",
        "errors": [message],
        "stderr": str(stderr or "")[:POLICY_BLOCK_STDERR_MAX_CHARS],
    }


def _stream_agent_impl(prompt: str, cwd: str, session_id: str = "",
                       event_type: str = "", backend_name: str = "",
                       account: str = "", user_id: int = 0,
                       env_extra: dict | None = None,
                       bot_token: str = "", user_token: str = "",
                       agent_name: str = "",
                       agent_label: str = "",
                       repo_key: str = "",
                       max_exec_seconds: int = 600,
                       model_retry_max: int = 0,
                       _auth_state: dict | None = None,
                       event_seq: int = 0) -> Generator:
    """流式执行 Agent，yield 事件。agent_label 用于日志区分（如 [Agent:issue|repo:owner/repo]）。

    **会话失效自动重建**：当 opencode 会话在服务端已不存在（如被清理/误删）时，
    opencode 会以 exit=1 + stderr "Session not found" 快速失败。
    本函数检测到该情况自动降级为「不带 session」重跑一次，用新会话继续，
    避免 agent 因旧 session 失效而整体失败（无回复）。

    **hermes ACP 模式**：hermes 后端走 ACP JSON-RPC 协议（hermes_acp.py），
    不走旧的 build_args/parse_output CLI 文本解析。ACP 模式下 hermes 内部
    线程模型更简单，不触发 CLI 模式的 futex 死锁。
    """
    label = f"{agent_label} " if agent_label else ""
    # P0 security: the local/CLI/ACP path must enforce the same prompt policy as
    # the cloud-sandbox path. Issue/comment prompts are untrusted input; a
    # detector denial stops the agent before any tool or shell is started.
    try:
        from src.domains.runtime.agents.policy import ensure_policy_manager
        from src.domains.runtime.agents.policy.types import InputDecision
        _policy = ensure_policy_manager()
        _input_result = _policy.check_input(prompt, task_id=session_id or "")
        if _input_result.decision is InputDecision.DENY:
            record_untrusted_blocked()
            _msg = f"prompt injection detected: {_input_result.detail}"
            log.error(f"{label}{backend_name or 'agent'} blocked: {_msg}")
            yield ("done", _policy_denied_done(session_id, _msg))
            return
    except ImportError as _ie:
        record_policy_error("prompt_injection")
        _msg = f"prompt policy unavailable (fail-closed): {type(_ie).__name__}"
        log.error(f"{label}{backend_name or 'agent'} blocked: {_msg}")
        yield ("done", _policy_denied_done(session_id, _msg))
        return
    except Exception as _pe:  # noqa: BLE001 - security policy failure must not break the generator
        record_policy_error("prompt_injection")
        _msg = f"prompt policy check failed (fail-closed): {type(_pe).__name__}"
        log.error(f"{label}{backend_name or 'agent'} blocked: {_msg}")
        yield ("done", _policy_denied_done(session_id, _msg))
        return
    backend = get_backend(backend_name)
    # text_separator 是 AgentRuntime 基类的新增能力；自定义后端可能没有——缺失按换行拼接。
    _text_sep = getattr(backend, "text_separator", "\n")

    # ── ACP 引擎统一路径（P0a A3：按 backend 自报 acp_backend() 能力分派，不按引擎名）──
    # 新接入 ACP 引擎 = 薄 backend 子类（含 quirk）+ _BACKENDS 一行注册，零 executor 改动。
    _acp_factory = getattr(backend, "acp_backend", None)
    if callable(_acp_factory):
        yield from _stream_acp(
            prompt, cwd, session_id, event_type, backend,
            account, user_id, env_extra, bot_token, user_token,
            agent_name, agent_label, max_exec_seconds,
            repo_key=repo_key, event_seq=event_seq,
        )
        return

    env = backend.get_env(account=account, user_id=user_id)
    env["DEVOPS_EVENT_TYPE"] = event_type
    # P2：平台 VCS token（BOT_*/USER_*/BOT_TOKEN）不再注入 agent env——
    # VCS 操作统一走 grape CLI（携带 GRAPE_SESSION_TOKEN），平台长期凭据只在服务端进程内流转。
    _assemble_env(env, kind=("chat" if event_type == "chat" else "devops"),
                  label=label, bot_token=bot_token, user_token=user_token,
                  user_id=user_id, repo_key=repo_key)
    # Agent 显示名（skill 中 [$AGENT_NAME] 使用，如 "Issue Agent" / "QA Agent"）
    if agent_name:
        env["AGENT_NAME"] = agent_name
    if env_extra:
        env.update(env_extra)
    # Issue #7320：临时目录事件按引擎归属。
    env.setdefault("GRAPE_ENGINE_NAME", getattr(backend, "name", "") or "")
    # Issue #4479：引擎子进程 env 剥离 PYTHONHOME/PYTHONPATH（同 aishell 路径口径）。
    from src.domains.runtime.engine.cli_env_guard import sanitize_engine_env
    sanitize_engine_env(env)
    _auth_file_channel = _backend_auth_file_channel(backend)
    _apply_runtime_env_contract(env, event_type=event_type, account=account,
                                repo_key=repo_key, label=label,
                                backend_name=(getattr(backend, "name", "") or ""),
                                event_seq=event_seq)

    # 任务级 env 合并完成后的收尾钩子（可选，backend 自行实现）。
    # dsh 在这里把 GRAPE_SESSION_TOKEN 落成 0600 临时文件 + GRAPE_AUTH_FILE，
    # 绕过它 subprocess 服务的 /TOKEN/i scrub。必须放在 env_extra 之后：
    # token 是任务级的，get_env() 执行时它还不在 env 里（#948 曾写在 get_env 里，
    # 读到的永远是空串，临时文件从未生成）。
    _auth_file = None
    try:
        _prepare_env = getattr(backend, "prepare_env", None)
        if callable(_prepare_env):
            if _auth_state is not None:
                _auth_state["prepare_env_attempted"] = True
            _auth_file = _call_prepare_env(_prepare_env, env, cwd)
            if _auth_state is not None:
                _auth_state["auth_file"] = _auth_file
    except Exception as _pe:
        log.warning(f"{label}prepare_env failed: {_pe}")

    # Issue #6851：prepare_env 之后才记录，清单才包含它落盘的
    # GRAPE_AUTH_FILE / GRAPE_TASK_ENV_FILE 等最终注入键。
    _log_task_env_keys(env, label=label,
                       backend_name=(getattr(backend, "name", "") or ""))

    # Issue #6562：唯一发布点（同 _stream_acp）；只认 prepare_env 返回值。
    _publish_auth_ready(env, cwd=cwd, file_channel=_auth_file_channel,
                        auth_file=_auth_file, label=label,
                        backend_name=(getattr(backend, "name", "") or ""))
    # Issue #6562：发布后立即自检认证契约（AUTH_FILE / AUTH_READY / token 三通道），不满足只告警不阻断。
    _check_auth_env_contract(env, file_channel=_auth_file_channel, label=label,
                             backend_name=(getattr(backend, "name", "") or ""))

    # Issue #7320：无 file-channel 钩子的引擎（opencode/codex/atomcode/codearts）在
    # 执行入口生成任务环境文件并下发复校验；BASH_ENV 快路径 + 非 bash 解释器 PATH 垫片。
    _guard_path = _attach_session_tmpdir_guard(env, cwd, label)
    if _guard_path and _auth_state is not None:
        _auth_state["task_env_file"] = _guard_path

    # 技能路径占位符：worker 侧已在物化时把 {{SKILL_DIR}} 替换为随任务下发的目录；
    # direct（服务端本地）执行在此按 skills/<agent_type>/<skill>/ 结构解析，使 read tool 能找到技能文件。
    try:
        from src.kernel.config import replace_skill_dir_placeholders
        prompt = replace_skill_dir_placeholders(prompt)
    except Exception:
        pass

    # 需要脱敏的 token 列表（用于日志/事件输出；_assemble_env 已把 token/凭据注入 env）
    _tokens = [t for t in (bot_token, user_token) if t]

    # codearts 方案E2: serve 启动移到 _run_once 内部（每次执行启动自己的 serve，避免单例并发串号）
    # pre_exec/post_exec 由 _run_once 内部调用，serve 信息用局部变量

    # issue #351: 统一走 os_adapter.find_cli（Windows exe 优先），
    # 移除 shutil.which(binary + ".cmd") 主动查找（cmd 壳会截断多行提示词）。
    from src.domains.runtime.engine.os_adapter import find_cli, is_shell_wrapper
    agent_cmd = find_cli(backend.binary)
    if not agent_cmd:
        log.error(f"{label}{backend.name} CLI not found in PATH")
        yield ("done", {
            "exit_code": -1, "text": "", "oc_session_id": session_id,
            "errors": [f"{backend.name} not found"], "stderr": ""
        })
        return
    # issue #351: cmd/bat 壳兜底降级为 WARN——Windows 上 .cmd/.bat 隐式经
    # cmd.exe 执行，argv 中的换行符被视为命令分隔符，多行提示词会被截断成第一行。
    if is_shell_wrapper(agent_cmd):
        log.warning(
            f"{label}{backend.name} CLI resolved to shell wrapper '{agent_cmd}' "
            f"(.cmd/.bat): multi-line prompts may be truncated on Windows "
            f"(issue #351); prompt_via_stdin={backend.prompt_via_stdin}; "
            f"prefer installing the engine's .exe"
        )

    _health_fail = _engine_startup_gate(
        label=label, backend_name=backend.name, binary=agent_cmd,
        repo=(env.get("REPO_FULL_NAME") or repo_key or ""),
        task_id=str(env.get("GRAPE_TASK_ID") or ""), session_id=session_id or "")
    if _health_fail is not None:
        yield ("done", _health_fail)
        return

    _exit_evidence: dict = {"binary": agent_cmd, "argv": [], "stderr_full": "",
                            "stdout_tail": [], "stderr_truncated": False}

    def _record_engine_exit_for(done_payload):
        """最终收口：分类打点 + 证据落盘 + 空 stderr 告警 + 同仓连续升级（每单一次）。"""
        if not isinstance(done_payload, dict):
            return
        exit_code = done_payload.get("exit_code", 0)
        try:
            from src.domains.runtime.engine import engine_exit_evidence as _eee
            _eee.record_engine_exit(
                exit_code, backend=backend.name,
                binary=_exit_evidence.get("binary") or agent_cmd,
                repo=(env.get("REPO_FULL_NAME") or repo_key or ""),
                agent_type=_runtime_agent_type(label),
                task_id=str(env.get("GRAPE_TASK_ID") or ""),
                session_id=(done_payload.get("oc_session_id") or session_id or ""),
                stderr=_exit_evidence.get("stderr_full") or done_payload.get("stderr", ""),
                stdout_tail=_exit_evidence.get("stdout_tail") or [],
                argv=_exit_evidence.get("argv") or [],
                stderr_truncated=bool(_exit_evidence.get("stderr_truncated")))
        except Exception as _eee_e:
            log.debug(f"{label}engine exit evidence skipped: {_eee_e}")

    # 单次进程执行：返回 (full_text, new_session_id, exit_code, stderr, error_events)
    def _run_once(use_session_id: str):
        # prepare_prompt 是 AgentRuntime 基类的新增能力；自定义后端（不继承基类）
        # 可能没有——缺失时退化为原行为，不让执行直接崩。
        _prepare = getattr(backend, "prepare_prompt", None)
        if _prepare is None:
            with contextlib.nullcontext(prompt) as invocation_prompt:
                yield from _run_once_impl(use_session_id, invocation_prompt, _text_sep=_text_sep, _tokens=_tokens, agent_cmd=agent_cmd, backend=backend, cwd=cwd, env=env, label=label, max_exec_seconds=max_exec_seconds, prompt=prompt)
        else:
            with _prepare(prompt, cwd) as invocation_prompt:
                yield from _run_once_impl(use_session_id, invocation_prompt, _text_sep=_text_sep, _tokens=_tokens, agent_cmd=agent_cmd, backend=backend, cwd=cwd, env=env, label=label, max_exec_seconds=max_exec_seconds, prompt=prompt)

    # 执行一次；若因会话失效失败，降级重跑一次（不带 session）。
    # 判定覆盖两种情况：
    #  1. stderr 显式含 "session not found"（旧版 opencode 行为）；
    #  2. 带 session 启动但进程"无任何输出即失败"（exit!=0 且 text/stderr 均为空）——
    #     新版 opencode（≥1.17）对失效 session 静默 EOF exit=1，不再打印 Session not found。
    # 注意：run 内部产生的 done 不立即转发，先判定是否需重跑；避免调用方收到多个 done
    run_gen = _run_once(session_id)
    done = None
    _forwarded_done = False
    for evt_type, data in run_gen:
        if evt_type == "done":
            done = data
        else:
            yield (evt_type, data)
    if done is None:
        return

    _stderr = (done.get("stderr") or "").lower()
    _errors = " ".join(done.get("errors") or []) or ""
    # 新版 opencode 对失效 session 静默失败：exit!=0 且无 text/stderr，
    # 但 stdout 读到过 ≥1 个被解析的事件后即断流（比对 raw=0 parsed=1 的日志形态）。
    # 用 parsed_count 区分：真实错误（裸行非 NDJSON）parsed_count=0 → 不重跑。
    _stale_fail = (
        done.get("exit_code", 0) != 0
        and not (done.get("text") or "").strip()
        and not (done.get("stderr") or "").strip()
        and backend.name == "opencode"
        and (done.get("parsed_count") or 0) >= 1
    )
    session_missing = (
        backend.name != "atomcode"
        and session_id
        and done.get("exit_code", 0) != 0
        and ("session not found" in _stderr or "session not found" in _errors.lower() or _stale_fail)
    )
    if session_missing:
        _first_session_run = done
        log_engine_anomaly(
            f"{label}{backend.name} session {session_id[:20]}... invalid/not-found "
            f"(exit={done.get('exit_code')} empty-out), retrying without session",
            backend_name=backend.name, exit_code=done.get("exit_code"),
            kind="session_retry")
        run_gen2 = _run_once("")
        done2 = None
        for evt_type, data in run_gen2:
            if evt_type == "done":
                done2 = data
            else:
                yield (evt_type, data)
        if done2 is not None:
            done = done2
            _session_outcome = (
                "recovered"
                if (done.get("exit_code", 0) == 0 or (done.get("text") or "").strip())
                else "still_failed")
            _session_rec = engine_anomaly_record(
                message=(f"{backend.name} session invalid, retry without session "
                         f"{_session_outcome}"),
                backend_name=backend.name,
                exit_code=_first_session_run.get("exit_code"),
                parsed_count=_first_session_run.get("parsed_count"),
                text_count=_first_session_run.get("text_count"),
                tool_count=_first_session_run.get("tool_count"),
                stdout_tail=_first_session_run.get("stdout_tail", ""),
                retry_attempt=1, retry_outcome=_session_outcome)
            done.setdefault("diagnostics", [])
            done["diagnostics"] = list(done["diagnostics"]) + [_session_rec]
            log_engine_anomaly(
                f"{label}{backend.name} session retry {_session_outcome} "
                f"(final exit={done.get('exit_code')})",
                backend_name=backend.name, exit_code=done.get("exit_code"),
                kind="session_retry_result")

    # ── 引擎异常退出自愈（issue #317）：exit!=0 且 stderr 为空的"无遗言"死亡 ──
    # 触发条件收紧为"引擎产出过事件后死亡"（parsed_count>=1，即 result 截断形态，
    # 如 seq 10353/10392），避免对"启动即裸行报错"（parsed_count=0，如权限错误）盲目重跑。
    # 幂等性：重试仍在本事件执行内进行——pipeline 已通过 event_active_guard 原子抢占
    # (repo,issue,agent) 守卫并持有至终态，重试不产生重复事件/重复调度；
    # 且与上方 session_missing 重跑共享"每流最多一次重试"额度（session_missing=True
    # 时本分支不再触发），防止叠加双跑产生重复评论。
    _abrupt_exit = (
        backend.name != "atomcode"
        and done.get("exit_code", 0) != 0
        and not (done.get("stderr") or "").strip()
        and (done.get("parsed_count") or 0) >= 1
        and not session_missing
    )
    if _abrupt_exit:
        _first_run = done
        log_engine_anomaly(
            f"{label}{backend.name} abrupt exit={done.get('exit_code')} with empty stderr "
            f"(truncated output, parsed={done.get('parsed_count')}), "
            f"retrying once without session",
            backend_name=backend.name, exit_code=done.get("exit_code"),
            kind="abrupt_retry")
        run_gen_ar = _run_once("")
        done_ar = None
        for evt_type, data in run_gen_ar:
            if evt_type == "done":
                done_ar = data
            else:
                yield (evt_type, data)
        if done_ar is not None:
            # 重试恢复成功时保留首跑的 OOM/SIGKILL 判定标记（事件可追溯，issue #317 验收项）
            _abrupt_notes = [e for e in (done.get("errors") or [])
                             if e.startswith(("suspected OOM", "killed by SIGKILL"))]
            done = done_ar
            _retry_outcome = ("recovered" if done.get("exit_code", 0) == 0
                              else "still_failed")
            _retry_rec = engine_anomaly_record(
                message=(f"{backend.name} abrupt exit={_first_run.get('exit_code')} with empty "
                         f"stderr, auto-retry {_retry_outcome}"),
                backend_name=backend.name, exit_code=_first_run.get("exit_code"),
                parsed_count=_first_run.get("parsed_count"),
                text_count=_first_run.get("text_count"),
                tool_count=_first_run.get("tool_count"),
                stdout_tail=_first_run.get("stdout_tail", ""),
                termination_attr=_first_run.get("termination_attribution"),
                retry_attempt=1, retry_outcome=_retry_outcome)
            done.setdefault("diagnostics", [])
            done["diagnostics"] = list(done["diagnostics"]) + [_retry_rec]
            done.setdefault("errors", [])
            done["errors"] = list(done["errors"]) + [
                f"auto-retry after abrupt exit {_retry_outcome} "
                f"(first run exit={_first_run.get('exit_code')})"]
            if _retry_outcome == "recovered" and _abrupt_notes:
                done["errors"] = list(done["errors"]) + [
                    f"recovered after auto-retry (first run: {n})" for n in _abrupt_notes]
            log_engine_anomaly(
                f"{label}{backend.name} abrupt exit retry {_retry_outcome} "
                f"(first exit={_first_run.get('exit_code')}, "
                f"final exit={done.get('exit_code')})",
                backend_name=backend.name, exit_code=done.get("exit_code"),
                kind="abrupt_retry_result")

    # ── Issue #6009：公共池模型瞬时失败（上游超时 / 流式网络中断）有限退避重试 ──
    # 仅 chat 调用显式开启（model_retry_max>0）；同一 session 重跑以保留会话上下文，
    # 用户侧不感知中断。额度类不重试（classify 已判非 retryable），有部分文本产出时
    # 不盲目重跑（避免重复输出），交给会话续跑。
    if (model_retry_max > 0 and not session_missing and not _abrupt_exit
            and done.get("exit_code", 0) != 0
            and not (done.get("text") or "").strip()):
        try:
            from src.domains.runtime.engine.model_failure import (
                RETRYABLE_CATEGORIES, classify_model_failure, log_failure)
            _mf_retry = classify_model_failure(
                _errors + " " + (done.get("stderr") or ""),
                done.get("exit_code"))
        except Exception as _mfce:
            _mf_retry = {"category": "unknown", "retryable": False}
            log.warning(f"{label}model failure classify failed: {_mfce}")
        if _mf_retry.get("category") in RETRYABLE_CATEGORIES:
            # Issue #6009 退避数值五源化：基数 2 / 上限 8s 均为经验值（未命中五源），已
            # env 化为 GRAPE_CHAT_MODEL_RETRY_BACKOFF_BASE/_MAX（与 GRAPE_CHAT_MODEL_RETRY_MAX
            # 同族），登记 docs/issue-6009/pending-values.md。
            # <undecided: 需要公共池上游瞬时失败恢复时间的分布实测来收敛退避基数与上限>。
            _backoff_base = _model_retry_backoff_base()
            _backoff_max = _model_retry_backoff_max()
            for _ra in range(1, int(model_retry_max) + 1):
                _delay = min(_backoff_base ** (_ra - 1), _backoff_max)
                log.warning(
                    f"{label}{backend.name} transient model failure "
                    f"(category={_mf_retry.get('category')}), retrying "
                    f"{_ra}/{model_retry_max} in {_delay}s (session preserved)")
                try:
                    log_failure(_mf_retry, session_id=session_id or "",
                                model=backend.name, attempts=_ra,
                                source="executor_retry")
                except Exception:
                    pass
                time.sleep(_delay)
                run_gen_tr = _run_once(session_id)
                done_tr = None
                for evt_type, data in run_gen_tr:
                    if evt_type == "done":
                        done_tr = data
                    else:
                        yield (evt_type, data)
                if done_tr is None:
                    break
                done = done_tr
                if (done.get("text") or "").strip() or done.get("exit_code", 0) == 0:
                    done["errors"] = list(done.get("errors") or []) + [
                        f"recovered after transient model retry {_ra}/{model_retry_max}"]
                    break
                try:
                    _mf_retry = classify_model_failure(
                        " ".join(done.get("errors") or []) + " " + (done.get("stderr") or ""),
                        done.get("exit_code"))
                except Exception:
                    break
                if _mf_retry.get("category") not in RETRYABLE_CATEGORIES:
                    break

    # ── 假完成识别（issue-P5：引擎 exit 0 但零产出）──
    # 场景：模型流挂死后引擎静默收场（codearts #9635）或空 end_turn（opencode #9662）。
    # 分级处理：
    #  a) 0 text + 0 tool → 零副作用 → 自动重跑一次（复用 session 失效重跑通道形状）；
    #  b) 0 text + tool>0 → 副作用状态未知（可能已发评论/PR/A2A）→ 仍重跑一次（Issue #7169
    #     要求零文本完成必须给重试机会），并显式标 side_effects=unknown；二次仍零文本落
    #     terminal failed。
    def _is_invalid_completion(d: dict) -> bool:
        """引擎 exit 0 但最终 text 去空白为空（假完成）。二次判定复用同一口径。

        空白 text 事件同样累加 text_count，因此只以最终 text 是否为空判定，
        不以 text_count 豁免。
        """
        return (
            d.get("exit_code", 0) == 0
            and (d.get("text") or "").strip() == ""
        )

    _invalid_done = _is_invalid_completion(done)

    def _record_invalid_retry(target, first, *, retry_outcome, side_effects):
        record = engine_anomaly_record(
            message=(f"{backend.name} invalid completion (exit=0, empty text) - "
                     f"auto-retry {retry_outcome}"
                     + (f", side_effects={side_effects}" if side_effects else "")),
            backend_name=backend.name, exit_code=first.get("exit_code"),
            parsed_count=first.get("parsed_count"),
            text_count=first.get("text_count"),
            tool_count=first.get("tool_count"),
            stdout_tail=first.get("stdout_tail") or first.get("text") or "",
            retry_attempt=1, retry_outcome=retry_outcome,
            side_effects=side_effects)
        target.setdefault("diagnostics", [])
        target["diagnostics"] = list(target["diagnostics"]) + [record]

    if _invalid_done and not session_missing:
        if backend.name == "atomcode":
            # Preserve the session and fail explicitly; never silently start a
            # fresh conversation when the model returns an empty completion.
            done["exit_code"] = 1
            done.setdefault("errors", []).append("AtomCode completed without a text response; session preserved")
            _record_engine_exit_for(done)
            yield ("done", done)
            return
        _tc = done.get("text_count") or 0
        _kc = done.get("tool_count") or 0
        _first_invalid = done
        if _tc == 0:
            _side_effects = "unknown" if _kc > 0 else "none"
            log_engine_anomaly(
                f"{label}{backend.name} invalid completion: exit=0 with 0 text/{_kc} tool, "
                f"retrying once without session (side_effects={_side_effects})",
                backend_name=backend.name, exit_code=0, kind="invalid_completion_retry")
            run_gen3 = _run_once("")
            done3 = None
            for evt_type, data in run_gen3:
                if evt_type == "done":
                    done3 = data
                else:
                    yield (evt_type, data)
            if done3 is not None:
                _still_invalid = _is_invalid_completion(done3)
                _outcome = "still_invalid" if _still_invalid else "recovered"
                _record_invalid_retry(done3, _first_invalid,
                                      retry_outcome=_outcome,
                                      side_effects=_side_effects)
                if _still_invalid:
                    done3.setdefault("errors", []).append(
                        "invalid completion: engine exited 0 with empty output after "
                        "one auto-retry (model stream anomaly)")
                    # 二次仍零文本 = 明确未完成，落 terminal failed（不再等关卡B 兜底）。
                    done3["exit_code"] = 1
                    log_engine_anomaly(
                        f"{label}{backend.name} invalid completion retry still empty, "
                        f"marking terminal failure (side_effects={_side_effects})",
                        backend_name=backend.name, exit_code=1,
                        kind="invalid_completion_retry_result")
                done = done3
        else:
            # text_count>0 但全文为空：空 text 事件而非零文本完成，保留原不重试口径，
            # 但仍升 ERROR 并落结构化记录，事件结论不再留空。
            done.setdefault("errors", []).append(
                f"engine exited 0 with empty text after {_tc} text/{_kc} tool events "
                f"(suspected model stream anomaly, manual re-dispatch advised)")
            record = engine_anomaly_record(
                message=(f"{backend.name} invalid completion: exit=0 with empty text "
                         f"after {_tc} text/{_kc} tool events, no auto-retry"),
                backend_name=backend.name, exit_code=0,
                parsed_count=done.get("parsed_count"), text_count=_tc, tool_count=_kc,
                stdout_tail=done.get("stdout_tail") or "",
                retry_outcome="no-retry")
            done.setdefault("diagnostics", [])
            done["diagnostics"] = list(done["diagnostics"]) + [record]
            log_engine_anomaly(
                f"{label}{backend.name} invalid completion: exit=0 with empty text "
                f"after {_tc} text/{_kc} tool events, no auto-retry",
                backend_name=backend.name, exit_code=0,
                kind="invalid_completion_no_retry")
            log.warning(f"{label}{backend.name} invalid completion: exit=0 with 0 text/{_kc} tools, "
                        f"no auto-retry (side effects unknown)")
    _record_engine_exit_for(done)
    yield ("done", done)




_EXEC_CONTEXT_ANNOTATIONS = dict(
    _cmd=list,
    _halt=bool,
    _popen_kwargs=dict,
    _serve_env=dict,
    _serve_port=int,
    _text_sep=str,
    _tokens=dict,
    agent_cmd=list,
    args=list,
    collected_text=list,
    cwd=str,
    diagnostics=list,
    env=dict,
    error_events=list,
    error_frames=list,
    invocation_prompt=str,
    label=str,
    new_session_id=str,
    prompt=str,
    step_count=int,
    use_session_id=str,
)


class ExecutionContext:
    """executor 五段之间传递的显式执行上下文（替代 ``_ctx`` 字典与 locals() 快照）。

    每段只读写自己声明的字段；未声明的字段访问直接报错，缺少无法启动一次执行的必需字段时构造边界即报错，其余尚未产生的字段为 ``None``。
    """
    __slots__ = (
        "_can_extend",
        "_cap_exhausted",
        "_cmd",
        "_completion_self_report",
        "_diag",
        "_done_text",
        "_exit_attr",
        "_exit_code",
        "_explicit_silent",
        "_final_errors",
        "_grace_exit",
        "_grace_tail",
        "_halt",
        "_heartbeat_age",
        "_heartbeat_enabled",
        "_heartbeat_interval",
        "_killed",
        "_last_heartbeat",
        "_last_output",
        "_last_reasoning",
        "_last_tool_call",
        "_line_queue",
        "_line_queue_lock",
        "_log_tail",
        "_now",
        "_parsed",
        "_parsed_count",
        "_pgid",
        "_policy",
        "_policy_silent",
        "_popen_kwargs",
        "_proc_alive",
        "_proc_env",
        "_progress_snapshot",
        "_progress_window",
        "_raw_count",
        "_reader_done",
        "_reader_thread",
        "_reader_total",
        "_record_error",
        "_rg_surv",
        "_run_started_at",
        "_sbx_on",
        "_serve_env",
        "_serve_port",
        "_serve_proc",
        "_silence_reason",
        "_silent_before_hb",
        "_silent_extend_cap",
        "_silent_extend_total",
        "_silent_window",
        "_snapshot_text",
        "_stderr_reader",
        "_stderr_tail",
        "_stderr_thread",
        "_stdin",
        "_stdout_reader",
        "_terminal_seen",
        "_termination_attr",
        "_text_count",
        "_text_sep",
        "_timeout_detail",
        "_timeout_tier",
        "_timeout_txt",
        "_tok",
        "_tokens",
        "_tool_count",
        "_tp",
        "_txt",
        "_usage_fallback",
        "_usage_seen",
        "_verdict",
        "_wrap",
        "agent_cmd",
        "args",
        "backend",
        "build_bwrap_cmd",
        "build_termination_attribution",
        "collected_text",
        "cwd",
        "diagnostics",
        "elapsed_silent",
        "env",
        "error_events",
        "error_frames",
        "et",
        "frame",
        "full_text",
        "invocation_prompt",
        "label",
        "max_exec_seconds",
        "new_session_id",
        "parsed",
        "proc",
        "process_exit_attribution",
        "prompt",
        "raw_lines",
        "serve_info",
        "stderr_output",
        "stdin_pipe",
        "stdout_remainder",
        "step_count",
        "timeout_error_text",
        "use_session_id",
    )
    __annotations__ = build_annotations(__slots__, _EXEC_CONTEXT_ANNOTATIONS)
    # _run_once_impl 的两个无默认入参：缺一即无法启动一次执行，构造边界即报错。
    __required__ = frozenset({"invocation_prompt", "use_session_id"})

    def __init__(self, **fields):
        init_slotted(self, fields, type(self).__required__)



def _run_once_env(ctx):
    yield from ()
    ctx._serve_port = 0
    ctx._serve_proc = None
    if hasattr(ctx.backend, "pre_exec") and callable(ctx.backend.pre_exec):
        try:
            ctx.serve_info = ctx.backend.pre_exec(cwd=ctx.cwd, env=dict(ctx.env))
            ctx._serve_port = ctx.serve_info.get("port", 0)
            ctx._serve_proc = ctx.serve_info.get("proc")
            ctx._serve_env = ctx.serve_info.get("env", ctx.env)
            # 临时存 port 供 build_args 读取（同一线程内，_run_once 串行执行无并发）
            ctx.backend._serve_port = ctx._serve_port
        except Exception as _pe_err:
            # serve 启动失败（codearts 二进制缺失/配置错误/30s 超时）：
            # 不能让异常传播到 _stream_runtime_async 线程（会导致 done=None →
            # 上层误报"task timed out after 1800s"，掩盖真实根因）。
            # yield 明确的 done event，把错误信息传回。
            log.error(f"{ctx.label}{ctx.backend.name} pre_exec failed: {_pe_err}")
            yield ("done", {
                "exit_code": -1, "text": "", "oc_session_id": ctx.use_session_id,
                "errors": [f"{ctx.backend.name} engine startup failed: {_pe_err}"],
                "stderr": str(_pe_err)[:POLICY_BLOCK_STDERR_MAX_CHARS],
            })
            ctx._halt = True
            
            return
    else:
        ctx._serve_env = ctx.env

    ctx.args = ctx.backend.build_args(ctx.invocation_prompt, ctx.use_session_id)
    log.info(f"{ctx.label}{ctx.backend.name} args: {' '.join(ctx.args)[:2000]}...")
    log.info(f"{ctx.label}{ctx.backend.name} cwd: {ctx.cwd}")

    ctx.stdin_pipe = subprocess.PIPE if ctx.backend.prompt_via_stdin else subprocess.DEVNULL
    ctx._popen_kwargs = {}
    if hasattr(os, "getpgid"):  # POSIX：独立进程组，便于整组优雅终止
        ctx._popen_kwargs["start_new_session"] = True

    # hermes CLI iso-home 隔离块已删（P0b 死代码清理）：P0a A3 后 hermes
    # 本机执行恒走 ACP（acp_backend 能力钩子在 CLI 段前 return），本块不可达。
    ctx._proc_env = ctx._serve_env  # codearts 方案E2: 用 pre_exec 返回的 env（含 CODEARTS_SERVER_PASSWORD）

    # 组件2：文件系统隔离（issue #500：GRAPE_AGENT_SANDBOX 关闭时先短路，
    # 不进入 sandbox 导入/包装/告警路径，杜绝 wrap failed 刷屏噪音）
    

def _run_once_start(ctx):
    yield from ()
    _rg_surv = ctx._rg_surv
    _sbx_on = ctx._sbx_on
    build_bwrap_cmd = ctx.build_bwrap_cmd
    ctx._cmd = [ctx.agent_cmd] + ctx.args
    try:
        from src.kernel.config import GRAPE_AGENT_SANDBOX as _sbx_on
    except Exception:
        _sbx_on = False
    if _sbx_on:
        try:
            from src.domains.runtime.agents.sandbox import build_bwrap_cmd
            ctx._wrap = build_bwrap_cmd(ctx.cwd, backend_name=ctx.backend.name)
            if ctx._wrap:
                if ctx.backend.name == "atomcode":
                    # bwrap hides host /tmp. Expose only this invocation's
                    # prompt, outside the checkout and read-only.
                    ctx._wrap = ctx._wrap[:-1] + ["--ro-bind", ctx.invocation_prompt, ctx.invocation_prompt, "--"]
                ctx._cmd = ctx._wrap + ctx._cmd
                log.info(f"{ctx.label}{ctx.backend.name} sandboxed via bwrap (cwd={ctx.cwd})")
        except Exception as _bw_e:
            _note_bwrap_fail_once(
                f"{ctx.label}{ctx.backend.name} bwrap wrap failed, running unsandboxed: {_bw_e}")

    # 纯管道启动（与 main 一致；script 包装为临时对照，已按分析移除）
    ctx.proc = subprocess.Popen(
        ctx._cmd,
        stdin=ctx.stdin_pipe, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=ctx.cwd, env=ctx._proc_env, bufsize=0, **ctx._popen_kwargs
    )
    _track_proc(ctx.proc, backend=ctx.backend.name, cwd=ctx.cwd)
    # Issue #6472：登记引擎进程组为工作区存活引用。任务派生的后台子进程（长门禁等）
    # 未退出时，即使任务先到终态，工作区也不被回收，避免门禁中途 `cd` 失败。
    try:
        from src.domains.runtime.engine import repogit as _rg_surv
        if hasattr(os, "getpgid"):
            _rg_surv.register_workspace_child_pgid(ctx.cwd, os.getpgid(ctx.proc.pid))
    except Exception as _cs_e:
        log.debug(f"{ctx.label}workspace child survival register skipped: {_cs_e}")
    # issue #351: prompt 经 stdin 传输（不进 argv，规避 cmd 壳多行截断）
    ctx._rg_surv = _rg_surv
    ctx._sbx_on = _sbx_on
    ctx.build_bwrap_cmd = build_bwrap_cmd

def _run_once_stream(ctx):
    yield from ()
    _tp = ctx._tp
    ctx._stdin = getattr(ctx.proc, "stdin", None)
    if ctx.backend.prompt_via_stdin and ctx._stdin is not None:
        ctx._stdin.write(ctx.prompt.encode("utf-8"))
        ctx._stdin.close()

    ctx.collected_text = []
    ctx.new_session_id = ctx.use_session_id
    ctx.error_events = []
    # Issue #6445：turn/stream 级 error 帧与 errors 分列——帧保留引擎分类码
    # （error_kind/retriable），errors 只存文本，供日志与任务诊断展示。
    ctx.error_frames = []
    # 本仓合成的诊断条目（terminate failed / 退出码标注 / OOM 推断 / 尾部采集）
    # 与引擎一手错误帧结构分列，收口不等同于一手失败证据。
    ctx.diagnostics = []

    def _record_error(entry, synthetic: bool = False) -> None:
        """登记一条错误条目：文本进 errors，引擎一手帧进 error_frames。

        ``entry`` 为引擎 parse_output 产出的 error 帧 dict 时保留其分类码；
        本仓合成的收尾诊断以 ``synthetic=True`` 标记后进 diagnostics，不进
        error_frames（否则收口会把诊断误当一手失败证据）。
        """
        if isinstance(entry, dict):
            text = _redact(str(entry.get("message") or ""), ctx._tokens)
            ctx.frame: dict = {"message": text}
            if entry.get("error_kind"):
                ctx.frame["error_kind"] = str(entry["error_kind"])
            if entry.get("retriable"):
                ctx.frame["retriable"] = True
        else:
            text = _redact(str(entry or ""), ctx._tokens)
            ctx.frame = text
        ctx.error_events.append(text)
        if synthetic:
            if not isinstance(ctx.frame, dict):
                ctx.frame = {"message": ctx.frame}
            ctx.frame["synthetic"] = True
            ctx.diagnostics.append(ctx.frame)
        else:
            ctx.error_frames.append(ctx.frame)
    ctx._terminal_seen = False
    # atomcode 用量兜底：正常路径每轮 usage 事件直报；若进程被提前终止导致
    # usage 事件缺失，退回 turn.completed 的整轮汇总（同一口径，不重复计入）。
    ctx._usage_seen = False
    ctx._usage_fallback = None
    # issue #317：引擎遗言尾部缓冲（exit!=0 且 stderr 空时补采进 errors）
    ctx._log_tail = []
    ctx.step_count = 0
    ctx._last_output = time.time()
    ctx._run_started_at = time.time()
    # 工具调用 / 推理事件最近时刻：静默判死的双阈值进度信号（#6791）。
    # 初值 None：从未上报该事件的旧引擎不进入双阈值，回落 process_alive+heartbeat
    # 原判据；一旦有事件才按年龄判活，避免「无事件也白拿一份进度豁免」。
    ctx._last_tool_call = None
    ctx._last_reasoning = None
    _reader_total = 0
    ctx._text_count = 0      # 本次执行 text 事件数（假完成判定用，issue-P5）
    ctx._tool_count = 0      # 本次执行 tool_use 事件数（假完成判定用，issue-P5）
    # 静默超时窗口：首个无输出窗口。与 hermes ACP _SILENT_TIMEOUT=600s 对齐，
    # 可用 AGENT_SILENT_WINDOW 环境变量覆盖（模型流挂死 10 分钟即感知，不再干等 20min）。
    # Issue #378: 优先读任务级 env dict（含 env_extra，由 _execute_task 按 agent_type 注入
    # coding/qa=1200s），os.environ 次之（手动调参/测试），默认 min(600, max_exec_seconds)。
    # Issue #5165：静默窗口与心跳周期同源于 timeout_policy。任务 env 显式值最高优先
    # （agent.py 已按档位注入 AGENT_SILENT_WINDOW）；未注入时用策略派生值，
    # 并对测试缩放的小 max_exec_seconds 取 min 兜底。
    try:
        from src.domains.runtime.engine import timeout_policy as _tp
        # 任务级 env 最高优先、进程级 os.environ 兜底、档位派生收口，一次解析：
        # resolve_policy_for_injection 合并 os.environ + 任务 env，extend_cap 不再
        # 由本处重复实现优先级（#6791 复审）。
        ctx._policy = _tp.resolve_policy_for_injection(task=None, task_env=ctx.env)
        ctx._policy_silent = float(ctx._policy["silent_window"])
        ctx._explicit_silent = ctx.env.get("AGENT_SILENT_WINDOW") or os.environ.get(
            "AGENT_SILENT_WINDOW")
        if ctx._explicit_silent:
            ctx._silent_window = float(ctx._explicit_silent)
        else:
            ctx._silent_window = min(ctx._policy_silent, float(ctx.max_exec_seconds))
        ctx._heartbeat_interval = _tp.derive_heartbeat_interval(
            ctx._silent_window, ctx.env.get("RUNTIME_HEARTBEAT_INTERVAL")
            or os.environ.get("RUNTIME_HEARTBEAT_INTERVAL"))
        ctx._timeout_tier = str(ctx._policy.get("tier") or "standard")
    except Exception:
        _tp = None
        ctx._silent_window = float(ctx.env.get("AGENT_SILENT_WINDOW",
            os.environ.get("AGENT_SILENT_WINDOW", str(min(600, ctx.max_exec_seconds)))))
        ctx._heartbeat_interval = 0.0
        ctx._timeout_tier = "standard"
    # 仅生产量级窗口启用心跳重置判活：亚秒级窗口是测试缩放产物，保持旧口径。
    ctx._heartbeat_enabled = ctx._heartbeat_interval >= 1.0
    ctx._last_heartbeat = time.time()
    # 进程存活但无输出的累计延长上限（防长命令/长思考无上限；超硬上限仍强杀，见 #501 修复）
    # 与 AGENT_SILENT_WINDOW 同源：任务级 env > 进程 env > 档位派生已由
    # resolve_policy 收口（apply_policy_env 注入任务级值），这里不再重复实现优先级；
    # 仅单次执行预算以 max_exec_seconds 收口。_tp 不可用时回落 env 直读。
    ctx._silent_extend_total = 0.0
    if _tp is not None:
        ctx._silent_extend_cap = min(float(ctx._policy.get("extend_cap", ctx.max_exec_seconds)),
                                 float(ctx.max_exec_seconds))
    else:
        ctx._silent_extend_cap = float(
            ctx.env.get("AGENT_SILENT_EXTEND_CAP")
            or ctx.env.get("AGENT_SILENT_LIMIT")
            or os.environ.get("AGENT_SILENT_EXTEND_CAP")
            or os.environ.get("AGENT_SILENT_LIMIT")
            or ctx.max_exec_seconds)
    # 在途工具/推理的静默豁免阈值：须显著大于进程存活续期的实际判死点，
    # 否则判死分支进入时 age 恒超阈值、双阈值不可达（#6791 复审）。
    if _tp is not None:
        ctx._progress_window = _tp.progress_inflight_threshold(
            ctx._silent_window, ctx._silent_extend_cap)
    else:
        ctx._progress_window = max(ctx._silent_window * 3.0,
                               ctx._silent_window + 2.0 * ctx._silent_extend_cap)
    # 超时总账（issue-P1）：单次执行最坏 ≈ _silent_window + _silent_extend_cap + grace 10s；
    # RUNTIME_TASK_TIMEOUT=3600s 需 ≥ 2×(单次最坏) 才能容纳一次无效完成自动重跑。
    # 600 + 600 + 10 = 1210s → 2 次 ≈ 2420s < 3600s，安全。

    ctx._reader_total = _reader_total
    ctx._record_error = _record_error
    ctx._tp = _tp

def _run_once_stream_2(ctx):
    yield from ()
    _reader_done = ctx._reader_done
    _reader_total = ctx._reader_total
    _record_error = ctx._record_error
    _stderr_reader = ctx._stderr_reader
    _stdout_reader = ctx._stdout_reader
    _tp = ctx._tp
    timeout_error_text = ctx.timeout_error_text
    import threading
    ctx._line_queue = []
    ctx._line_queue_lock = threading.Lock()
    _reader_done = False

    def _stdout_reader():
        nonlocal _reader_done, _reader_total
        try:
            for raw_line in iter(ctx.proc.stdout.readline, b""):
                _reader_total += 1
                with ctx._line_queue_lock:
                    ctx._line_queue.append(raw_line)
        except Exception as e:
            log.warning(f"{ctx.label}{ctx.backend.name} reader exception: {e}")
        finally:
            log.info(f"{ctx.label}{ctx.backend.name} reader EOF, total_lines={_reader_total}")
            _reader_done = True

    ctx._reader_thread = threading.Thread(target=_stdout_reader, daemon=True)
    ctx._reader_thread.start()

    # stderr reader 线程：持续排空 stderr 管道，防止 Windows 管道缓冲区满导致死锁；
    # 尾采环形缓冲（issue #416）：仅保留末尾 ≥2000 字节，崩溃栈在末尾不丢
    ctx._stderr_tail = _StderrTailBuffer(_stderr_tail_bytes_for(ctx.env))
    def _stderr_reader():
        try:
            for raw_line in iter(ctx.proc.stderr.readline, b""):
                ctx._stderr_tail.append(raw_line.decode("utf-8", errors="replace"))
        except Exception:
            pass
    ctx._stderr_thread = threading.Thread(target=_stderr_reader, daemon=True)
    ctx._stderr_thread.start()
    # Issue #1982 复审：reader 线程登记进作用域，异常/cancel/requeue 兜底路径
    # （_close_exec_scope）在 terminate+close 产生 EOF 后统一 join 回收。
    _track_reader_threads(ctx._reader_thread, ctx._stderr_thread)

    ctx._raw_count = 0
    ctx._parsed_count = 0
    while True:
        with ctx._line_queue_lock:
            if ctx._line_queue:
                ctx.raw_lines = ctx._line_queue[:]
                ctx._line_queue.clear()
            else:
                ctx.raw_lines = []
        if ctx.raw_lines:
            ctx._last_output = time.time()
            for raw_line in ctx.raw_lines:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                _push_log_tail(ctx._log_tail, line)
                ctx.parsed = ctx.backend.parse_output(line)
                if ctx.parsed is None:
                    ctx._raw_count += 1
                    # opencode 会话失效错误经 stdout 以 ANSI 原始行输出（非 NDJSON），
                    # 计入 error_events 使下方 session_missing 检测能命中（重跑无 session）
                    if "session not found" in line.lower():
                        _record_error(line)
                        yield ("raw", _redact(line, ctx._tokens))
                    continue
                ctx._parsed_count += 1
                ctx._terminal_seen = ctx._terminal_seen or ctx.parsed.get("terminal", False)
                if ctx.backend.name == "atomcode" and ctx.parsed.get("usage_total"):
                    ctx._usage_fallback = ctx.parsed["usage_total"]
                ctx.et = ctx.parsed["type"]
                if ctx.et == "step_start":
                    ctx.step_count += 1
                    if ctx.parsed.get("sessionID"):
                        ctx.new_session_id = ctx.parsed["sessionID"]
                    yield ("step_start", f"Step {ctx.step_count} started (session: {ctx.new_session_id})")
                elif ctx.et == "text":
                    ctx.collected_text.append(ctx.parsed["text"])
                    ctx._text_count += 1
                    yield ("text", _redact(ctx.parsed["text"], ctx._tokens))
                elif ctx.et == "reasoning":
                    ctx._last_reasoning = time.time()
                    yield ("reasoning", _redact(ctx.parsed["text"], ctx._tokens))
                elif ctx.et == "tool_use":
                    ctx._tool_count += 1
                    ctx._last_tool_call = time.time()
                    # M1 结构化：yield dict（tool/input），供 evaluate 与档案记录使用
                    yield ("tool_use", {
                        "tool": ctx.parsed.get("tool", ""),
                        "input": _redact(json.dumps(ctx.parsed.get("input", {}), ensure_ascii=False, default=str), ctx._tokens),
                    })
                elif ctx.et == "step_finish":
                    if ctx.backend.name == "atomcode" and ctx.parsed.get("usage"):
                        ctx._usage_seen = True
                        yield ("usage", ctx.parsed["usage"])
                    ctx._tok = ctx.parsed.get("tokens", "")
                    yield ("step_finish", f"Step {ctx.step_count} done" + (f", tokens={ctx._tok}" if ctx._tok else ""))
                elif ctx.et == "error":
                    _record_error(ctx.parsed)
                    yield ("error", _redact(ctx.parsed["message"], ctx._tokens))
                elif ctx.et in ("tool_finish", "tool_result", "api_call", "api_response", "session"):
                    # Hermes verbose 模式新事件类型：直接转发 text 字段
                    ctx._txt = ctx.parsed.get("text", "")
                    if ctx._txt:
                        yield (ctx.et, _redact(ctx._txt, ctx._tokens))
                    # session 事件提取 sessionID
                    if ctx.et == "session" and ctx.parsed.get("sessionID"):
                        ctx.new_session_id = ctx.parsed["sessionID"]
                else:
                    yield ("other", ctx.et)
        elif _reader_done:
            log.info(f"{ctx.label}{ctx.backend.name} loop break on reader EOF: raw={ctx._raw_count} parsed={ctx._parsed_count} total_lines={_reader_total}")
            break
        else:
            ctx._now = time.time()
            ctx._proc_alive = ctx.proc.poll() is None
            # Issue #5165：结构化心跳（默认 30s）——进程存活期周期上报心跳事件，
            # 落 task_messages 后服务端 sweep 以「进程存活 / 心跳 / stdout」双轨判活，
            # 不再把「长命令无 stdout」误判无进展。
            # 复审：心跳只代表**进程存活**，不得重置 _last_output（真实进展）——
            # 否则生产窗口 ≥10s 时 elapsed_silent 永不超窗，-9 分支不可达，且心跳
            # 绕过 _silent_extend_cap 硬上限。心跳仅作为有界续期信号计入 extend_total。
            ctx._heartbeat_age = (None if not ctx._heartbeat_enabled
                              else ctx._now - ctx._last_heartbeat)
            if (ctx._heartbeat_enabled and ctx._proc_alive
                    and ctx._now - ctx._last_heartbeat >= ctx._heartbeat_interval):
                ctx._silent_before_hb = ctx._now - ctx._last_output
                ctx._last_heartbeat = ctx._now
                ctx._heartbeat_age = 0.0
                yield ("heartbeat", {
                    "ts": round(ctx._now, 3),
                    "silent_sec": round(ctx._silent_before_hb, 3),
                    "heartbeat_interval": ctx._heartbeat_interval,
                    "tier": ctx._timeout_tier,
                    "step_count": ctx.step_count,
                    "tool_count": ctx._tool_count,
                })
            ctx.elapsed_silent = ctx._now - ctx._last_output
            if ctx.elapsed_silent > ctx._silent_window:
                # 若 opencode 进程仍存活（长 bash 命令/长思考中，如 pip install），
                # 不立即判超时——重置静默计时继续等待，避免长命令被误杀（见 #501 修复）。
                # 但累计延长受硬上限约束（AGENT_SILENT_EXTEND_CAP，默认 3×max_exec_seconds），
                # 防止进程活着的死循环永久挂起。
                ctx._cap_exhausted = ctx._silent_extend_total >= ctx._silent_extend_cap
                if _tp is not None:
                    ctx._verdict = _tp.silence_verdict(
                        silent_elapsed=ctx.elapsed_silent,
                        silent_window=ctx._silent_window,
                        last_heartbeat_age=ctx._heartbeat_age,
                        heartbeat_interval=(ctx._heartbeat_interval
                                            if ctx._heartbeat_interval > 0 else None),
                        process_alive=ctx._proc_alive,
                        extension_exhausted=ctx._cap_exhausted,
                        last_tool_call_age=(None if ctx._last_tool_call is None
                                            else ctx._now - ctx._last_tool_call),
                        last_reasoning_age=(None if ctx._last_reasoning is None
                                            else ctx._now - ctx._last_reasoning),
                        progress_threshold=ctx._progress_window)
                    ctx._can_extend = bool(ctx._verdict.get("active") and ctx._proc_alive)
                    ctx._silence_reason = ctx._verdict.get("reason") or ""
                else:
                    ctx._can_extend = bool(ctx._proc_alive and not ctx._cap_exhausted)
                    ctx._silence_reason = ("silence_extend_cap_exhausted"
                                       if ctx._cap_exhausted else "no_output")
                if ctx._can_extend:
                    ctx._silent_extend_total += ctx.elapsed_silent
                    log.info(f"{ctx.label}{ctx.backend.name} silent {ctx.elapsed_silent:.0f}s but process alive, "
                             f"extending window (long cmd/reasoning, total_extend={ctx._silent_extend_total:.0f}s)")
                    ctx._last_output = ctx._now
                    time.sleep(0.1)
                    continue
                log.warning(f"{ctx.label}{ctx.backend.name} no output for {ctx._silent_window:.0f}s"
                            f"(extend_total={ctx._silent_extend_total:.0f}s, "
                            f"reason={ctx._silence_reason}), terminating")
                # 先 SIGTERM 给 agent 收尾窗口（_terminate_proc 缺省走 os_adapter.TERM_GRACE_SECONDS 的宽限）
                # 终止失败不吞掉 done 事件：收尾窗口照常走，失败原因进 errors
                if not _safe_terminate(ctx.proc, f"{ctx.label}{ctx.backend.name}"):
                    _record_error(f"{ctx.backend.name} terminate failed", synthetic=True)
                # 收尾窗口内尝试读取 SIGTERM 后 opencode 冲刷的最终输出（避免把已产出的收尾当卡死）
                ctx._grace_tail = ""
                try:
                    ctx.proc.stdout.settimeout(3)
                    while True:
                        try:
                            line = ctx.proc.stdout.readline()
                        except Exception:
                            break
                        if not line:
                            break
                        ctx._grace_tail += line.decode("utf-8", errors="replace")
                        ctx._last_output = time.time()
                except Exception:
                    pass
                for _gl in ctx._grace_tail.strip().split("\n"):
                    _gl = _gl.strip()
                    if not _gl:
                        continue
                    ctx._parsed = ctx.backend.parse_output(_gl)
                    if ctx._parsed:
                        ctx._parsed_count += 1
                        if ctx.backend.name == "atomcode":
                            ctx._terminal_seen = ctx._terminal_seen or ctx._parsed.get("terminal", False)
                            if ctx._parsed.get("usage_total"):
                                ctx._usage_fallback = ctx._parsed["usage_total"]
                            if ctx._parsed["type"] == "error":
                                _record_error(ctx._parsed)
                        if ctx._parsed["type"] == "text":
                            ctx.collected_text.append(ctx._parsed["text"])
                        elif ctx._parsed["type"] == "tool_use":
                            pass
                # 若收尾窗口内收到输出，视为 agent 已收尾（exit 以进程实际状态为准，不再强制 -9）
                ctx._killed = "-9" if ctx._grace_tail.strip() == "" else "grace"
                ctx._grace_exit = -9 if not ctx._grace_tail.strip() else (ctx.proc.returncode if ctx.proc.returncode is not None else -1)
                if ctx.backend.name == "atomcode":
                    if not ctx._terminal_seen:
                        _record_error("AtomCode JSONL ended without a terminal event", synthetic=True)
                    if ctx.error_events and ctx._grace_exit == 0:
                        ctx._grace_exit = 1
                log.info(f"{ctx.label}{ctx.backend.name} hang fallback: tail_chars={len(ctx._grace_tail)} outcome={ctx._killed}")
                # Issue #494：静默超时强杀必须带明确归因（不再只写英文 killed 短语）
                from src.domains.runtime.agents.failure_attribution import timeout_error_text
                # Issue #5165：超时收尾带可续跑工作快照（worktree diff / todo / 最后步骤）
                try:
                    ctx._progress_snapshot = _tp.build_progress_snapshot(
                        ctx.cwd, ctx._text_sep.join(ctx.collected_text), ctx.step_count, ctx._tool_count)
                except Exception as e:  # noqa: BLE001 - 快照降级不阻断超时收尾
                    ctx._progress_snapshot = None
                    # 快照缺失会让续跑丢掉已完成的工具工作，降级本身必须可检索。
                    log.warning(
                        f"{ctx.label}{ctx.backend.name} progress snapshot skipped on silent "
                        f"timeout (cwd={ctx.cwd}, tool_count={ctx._tool_count}): {e}")
                ctx._timeout_detail = (
                    f"{ctx.backend.name} 无输出静默超时被终止"
                    f"（tier={ctx._timeout_tier}, silent_window={ctx._silent_window:.0f}s, "
                    f"heartbeat={ctx._heartbeat_interval:.0f}s）")
                if ctx.backend.name == "atomcode" and not ctx._usage_seen and ctx._usage_fallback:
                    yield ("usage", ctx._usage_fallback)
                ctx._timeout_txt = (timeout_error_text(
                    ctx._silent_window, ctx._timeout_detail)
                    if ctx._grace_tail.strip() == "" else "")
                # #6791：静默强杀只带 collected_text 时 result 只剩开头片段；
                # 把可续跑进度快照并入终态文本，保证判死事件 result 含完整/结构化终态。
                ctx._done_text = ctx._text_sep.join(ctx.collected_text)
                try:
                    ctx._snapshot_text = _tp.render_progress_snapshot_text(
                        ctx._progress_snapshot) if _tp is not None else ""
                except Exception:
                    ctx._snapshot_text = ""
                if ctx._snapshot_text and ctx._snapshot_text not in ctx._done_text:
                    ctx._done_text = (f"{ctx._done_text}\n{ctx._snapshot_text}"
                                  if ctx._done_text.strip() else ctx._snapshot_text)
                yield ("done", {
                    "exit_code": ctx._grace_exit,
                    "text": _redact(ctx._done_text, ctx._tokens),
                    "oc_session_id": ctx.new_session_id,
                    "errors": ctx.error_events + ([ctx._timeout_txt] if ctx._timeout_txt else []),
                    # Issue #5281：turn/stream 级 error 帧单列上报，收口按一手证据
                    # 写 failure_info.message（与合成/超时条目分开，避免证据被稀释）。
                    "error_frames": list(ctx.error_frames),
                    # 超时文案是本仓合成诊断，不并入一手错误帧。
                    "diagnostics": list(ctx.diagnostics) + (
                        [{"message": ctx._timeout_txt, "synthetic": True}]
                        if ctx._timeout_txt else []),
                    "stderr": _redact(ctx._stderr_tail.text(), ctx._tokens),
                    "backend": ctx.backend.name, "parsed_count": ctx._parsed_count,
                    "text_count": ctx._text_count, "tool_count": ctx._tool_count,
                    "progress_snapshot": ctx._progress_snapshot,
                    "timeout_tier": ctx._timeout_tier,
                })
                _untrack_proc(ctx.proc)
                # codearts 方案E2: 超时也要杀 serve
                if ctx._serve_proc and ctx._serve_proc.poll() is None:
                    try:
                        if hasattr(os, "getpgid"):
                            os.killpg(os.getpgid(ctx._serve_proc.pid), signal.SIGTERM)
                        else:
                            ctx._serve_proc.terminate()
                        ctx._serve_proc.wait(timeout=3)
                    except Exception:
                        try:
                            if hasattr(os, "getpgid"):
                                os.killpg(os.getpgid(ctx._serve_proc.pid), signal.SIGKILL)
                            else:
                                ctx._serve_proc.kill()
                        except Exception: ctx._serve_proc.kill()
                ctx._halt = True
                ctx._reader_done = _reader_done
                ctx._reader_total = _reader_total
                ctx._record_error = _record_error
                ctx._stderr_reader = _stderr_reader
                ctx._stdout_reader = _stdout_reader
                ctx._tp = _tp
                ctx.timeout_error_text = timeout_error_text
                return
            time.sleep(0.1)

    ctx._reader_done = _reader_done
    ctx._reader_total = _reader_total
    ctx._record_error = _record_error
    ctx._stderr_reader = _stderr_reader
    ctx._stdout_reader = _stdout_reader
    ctx._tp = _tp
    ctx.timeout_error_text = timeout_error_text

def _run_once_terminal(ctx):
    yield from ()
    _diag = ctx._diag
    _reader_total = ctx._reader_total
    _record_error = ctx._record_error
    _tp = ctx._tp
    build_termination_attribution = ctx.build_termination_attribution
    process_exit_attribution = ctx.process_exit_attribution
    try:
        ctx.proc.wait(timeout=120)
    except subprocess.TimeoutExpired:
        log.warning(f"{ctx.label}{ctx.backend.name} did not exit after stdout EOF, terminating")
        if not _safe_terminate(ctx.proc, f"{ctx.label}{ctx.backend.name}"):
            _record_error(f"{ctx.backend.name} terminate failed", synthetic=True)
        ctx._reader_thread.join(timeout=5)
        # Issue #1982 复审：terminate+close 已产生 EOF，stderr reader 同步 join 回收
        ctx._stderr_thread.join(timeout=2)
        _untrack_proc(ctx.proc)
        # codearts 方案E2: 超时也要杀 serve
        if ctx._serve_proc and ctx._serve_proc.poll() is None:
            try:
                os.killpg(os.getpgid(ctx._serve_proc.pid), signal.SIGTERM)
                ctx._serve_proc.wait(timeout=3)
            except Exception:
                try: os.killpg(os.getpgid(ctx._serve_proc.pid), signal.SIGKILL)
                except Exception: ctx._serve_proc.kill()
        yield ("done", {
            "exit_code": -1, "text": "", "oc_session_id": ctx.new_session_id,
            "errors": [f"{ctx.backend.name} timed out"], "stderr": "",
            # Issue #5281：进程超时无引擎 error 帧可采 → 收口走 process_exit 兜底口径。
            "error_frames": [],
            "diagnostics": [{"message": f"{ctx.backend.name} timed out",
                             "synthetic": True}],
        })
        ctx._halt = True
        ctx._diag = _diag
        ctx._reader_total = _reader_total
        ctx._record_error = _record_error
        ctx._tp = _tp
        ctx.build_termination_attribution = build_termination_attribution
        ctx.process_exit_attribution = process_exit_attribution
        return
    ctx._reader_thread.join(timeout=5)
    # Issue #1982 复审：正常结束路径 stdout 已 EOF，stderr reader 同步 join 回收
    ctx._stderr_thread.join(timeout=2)

    ctx.stdout_remainder = ""
    try:
        ctx.stdout_remainder = ctx.proc.stdout.read().decode("utf-8", errors="replace")
    except Exception:
        pass

    if ctx.stdout_remainder:
        for line in ctx.stdout_remainder.strip().split("\n"):
            line = line.strip()
            if not line:
                continue
            ctx.parsed = ctx.backend.parse_output(line)
            if ctx.parsed and ctx.backend.name == "atomcode":
                ctx._terminal_seen = ctx._terminal_seen or ctx.parsed.get("terminal", False)
                if ctx.parsed.get("usage_total"):
                    ctx._usage_fallback = ctx.parsed["usage_total"]
                if ctx.parsed["type"] == "error":
                    _record_error(ctx.parsed)
                elif ctx.parsed["type"] == "step_start" and ctx.parsed.get("sessionID"):
                    ctx.new_session_id = ctx.parsed["sessionID"]
                elif ctx.parsed.get("usage"):
                    yield ("usage", ctx.parsed["usage"])
            if ctx.parsed and ctx.parsed["type"] == "text":
                ctx.collected_text.append(ctx.parsed["text"])

    ctx.full_text = ctx._text_sep.join(ctx.collected_text)
    # issue #416：stderr 尾巴（末尾 ≥2000B，崩溃栈在末尾），不再保头 500B
    ctx.stderr_output = ctx._stderr_tail.text()

    log.info(f"{ctx.label}{ctx.backend.name} done: exit={ctx.proc.returncode} text_len={len(ctx.full_text)} stderr={stderr_log_excerpt(ctx.stderr_output)!r}")
    _untrack_proc(ctx.proc)

    # codearts 方案E2: 杀掉 per-task codearts serve 子进程，释放内存
    if ctx._serve_proc and ctx._serve_proc.poll() is None:
        try:
            ctx._pgid = os.getpgid(ctx._serve_proc.pid)
            os.killpg(ctx._pgid, signal.SIGTERM)
            ctx._serve_proc.wait(timeout=5)
        except Exception:
            try:
                ctx._pgid = os.getpgid(ctx._serve_proc.pid)
                os.killpg(ctx._pgid, signal.SIGKILL)
            except Exception:
                ctx._serve_proc.kill()
        log.info(f"{ctx.label}codearts serve (pid={ctx._serve_proc.pid}) killed, RSS released")

    # hermes iso-home 临时目录清理已随隔离块删除（P0b 死代码清理，同上）。

    # ── 异常退出遗言补采（issue #317）──
    # exit!=0 且 stderr 为空 = 引擎"无遗言"死亡：补采 stdout 尾部进 errors；
    # returncode==-9（外部 SIGKILL，非本 executor 超时杀——那条路径已自带 done）
    # 结合系统日志启发式判定 OOM。
    ctx._exit_code = ctx.proc.returncode
    ctx._final_errors = list(ctx.error_events)
    # 只有正向非零退出可被完成证据覆盖。负数退出是信号终止，其终态归属由
    # termination_redispatch 专链按归因判定；此处不抑制其诊断（OOM/SIGKILL/尾部），
    # 保证失败归因不被清空。
    ctx._completion_self_report = bool(
        ctx._exit_code > 0 and not ctx.error_frames
        and _has_completion_self_report(ctx.full_text, _runtime_agent_type(ctx.label)))
    # 143 = 128+SIGTERM：shell 包装把信号折成正向退出码，语义仍是信号终止。
    # 归因只需信号身份，这里折回 -15 交给既有分类，避免 143 落入「普通非零退出」。
    _attr_code = -15 if ctx._exit_code == 143 else ctx._exit_code
    ctx._termination_attr = None
    if isinstance(_attr_code, int) and _attr_code < 0:
        from src.domains.runtime.agents.termination_attribution import (
            build_termination_attribution)
        ctx._termination_attr = build_termination_attribution(
            _attr_code,
            had_output=bool(ctx.full_text.strip()),
            elapsed_seconds=time.time() - ctx._run_started_at)

    def _diag(text: str) -> None:
        """合成诊断：进展示 errors 与结构化 diagnostics。"""
        ctx._final_errors.append(text)
        ctx.diagnostics.append({"message": text, "synthetic": True})

    if ctx.backend.name == "atomcode":
        if not ctx._terminal_seen:
            _diag("AtomCode JSONL ended without a terminal event")
        if ctx._final_errors and ctx._exit_code == 0:
            ctx._exit_code = 1
    # Issue #494：超时类死亡显式归因——returncode=124（timeout 命令）/ -15（SIGTERM）
    # 时 stderr 常为空，尾采拿不到原因，直接构造「执行超时」文案进 errors。
    if not ctx._completion_self_report:
        from src.domains.runtime.agents.failure_attribution import process_exit_attribution
        ctx._exit_attr = process_exit_attribution(ctx._exit_code)
        if ctx._exit_attr:
            _diag(ctx._exit_attr)
        # issue #416（E7）：进程退出码非 0 且无文本 → errors 写明 `<引擎> exited rc=N`，
        # 不再让失败任务 errors 为空（旧形态：exit_code=-1、errors 空、stderr 截断）
        if ctx._exit_code != 0 and not ctx.full_text.strip():
            _diag(f"{ctx.backend.name} exited rc={ctx._exit_code}")
        if ctx._exit_code != 0:
            if ctx._exit_code == -9:
                if _oom_kill_evidence():
                    _diag(
                        "suspected OOM (SIGKILL, kernel oom-killer evidence in system logs)")
                else:
                    _diag(
                        "killed by SIGKILL (no oom-killer evidence in system logs)")
            if not ctx.stderr_output.strip():
                _tail_text = _redact("\n".join(ctx._log_tail), ctx._tokens)
                if ctx._log_tail:
                    _diag(
                        "agent_logs tail (last 50 lines/4KB):\n" + _tail_text)
                ctx.diagnostics.append(engine_anomaly_record(
                    message=(f"{ctx.backend.name} exited rc={ctx._exit_code} with empty stderr "
                             f"(no engine last words)"),
                    backend_name=ctx.backend.name, exit_code=ctx._exit_code,
                    parsed_count=ctx._parsed_count, text_count=ctx._text_count,
                    tool_count=ctx._tool_count, stdout_tail=_tail_text,
                    termination_attr=ctx._termination_attr,
                    retry_outcome="no-retry"))
                log_engine_anomaly(
                    f"{ctx.label}{ctx.backend.name} abnormal exit={ctx._exit_code} with empty stderr, "
                    f"parsed={ctx._parsed_count} text={ctx._text_count} tool={ctx._tool_count}, "
                    f"supplemented errors from stdout tail ({len(ctx._log_tail)} lines)",
                    backend_name=ctx.backend.name, exit_code=ctx._exit_code, kind="empty_stderr")
            # prompt 被 CLI 当成选项时 stderr 只剩 usage，argv 是唯一现场。
            _diag(f"{ctx.backend.name} argv: {_argv_evidence(ctx._cmd or (), ctx.prompt or '', ctx._tokens)}")
    if ctx._completion_self_report:
        # 自述已给出完成结论且无一手错误帧：合成诊断（rc/OOM/尾部）不成立，
        # 清空以免与完成证据冲突。
        ctx._final_errors = []
        ctx.diagnostics.clear()

    if ctx.backend.name == "atomcode" and not ctx._usage_seen and ctx._usage_fallback:
        yield ("usage", ctx._usage_fallback)
    # Issue #6445：provider 空内容整轮失败（如 atomcode ProviderError exit=1）
    # 也要带出已完成工作快照，checkpoint 续跑时保留 tool_count，避免整单丢弃。
    ctx._progress_snapshot = None
    if _tp is None:
        log.debug(f"{ctx.label}{ctx.backend.name} progress tracker unavailable; "
                  f"failure exit={ctx._exit_code} carries no resumable snapshot")
    else:
        try:
            ctx._progress_snapshot = _tp.build_progress_snapshot(
                ctx.cwd, ctx._text_sep.join(ctx.collected_text), ctx.step_count, ctx._tool_count)
        except Exception as e:  # noqa: BLE001 - 快照降级不阻断收口
            # 失败收口丢弃已完成工具进度会改变恢复结果，降级本身必须可检索。
            log.warning(
                f"{ctx.label}{ctx.backend.name} progress snapshot skipped on failure "
                f"exit={ctx._exit_code} (cwd={ctx.cwd}, tool_count={ctx._tool_count}): {e}")
    if ctx._termination_attr:
        from src.domains.runtime.agents.termination_attribution import (
            attribution_entry, attribution_summary)
        # 下游 extract_attribution / termination_redispatch 只读 error_frames 与
        # errors，归因不进这两处等于丢弃；error_frames 供专链消费，errors 给读侧
        # 一行可读摘要（不写 dict，调用方会 join errors 文本）。
        _attr_entry = attribution_entry(ctx._termination_attr)
        if _attr_entry:
            ctx.error_frames.append(_attr_entry)
            ctx._final_errors.append(attribution_summary(ctx._termination_attr))
        if not ctx.full_text.strip():
            log_engine_anomaly(
                f"{ctx.label}{ctx.backend.name} terminated by "
                f"{ctx._termination_attr.get('termination_signal')} "
                f"(exit={ctx._exit_code}, source={ctx._termination_attr.get('termination_source')}) "
                f"with empty output",
                backend_name=ctx.backend.name, exit_code=ctx._exit_code, kind="termination")
        else:
            log.info(f"{ctx.label}{ctx.backend.name} termination attribution: "
                     f"signal={ctx._termination_attr.get('termination_signal')} "
                     f"source={ctx._termination_attr.get('termination_source')}")

    yield ("done", {
        "exit_code": ctx._exit_code, "text": _redact(ctx.full_text, ctx._tokens),
        "oc_session_id": ctx.new_session_id,
        "errors": ctx._final_errors, "stderr": _redact(ctx.stderr_output, ctx._tokens),
        "progress_snapshot": ctx._progress_snapshot,
        # Issue #5281：turn/stream 级 error 帧（引擎 JSONL 解析产出）单列上报，
        # 收口据此写 failure_info.message，优先于任务自述进度叙述。
        "error_frames": list(ctx.error_frames),
        # 本仓合成的诊断条目与一手错误帧分列，收口不把诊断当一手失败证据。
        "diagnostics": list(ctx.diagnostics),
        # 引擎遗言尾部：空 stderr 异常时收口拼进结构化记录，便于定位崩溃上下文。
        "stdout_tail": _redact("\n".join(ctx._log_tail), ctx._tokens),
        # Issue #6696：信号终止归因随 done 上报，收口据此判定是否可恢复重派。
        "termination_attribution": ctx._termination_attr,
        "backend": ctx.backend.name, "reader_total": _reader_total, "parsed_count": ctx._parsed_count,
        "text_count": ctx._text_count, "tool_count": ctx._tool_count,
    })
    ctx._diag = _diag
    ctx._reader_total = _reader_total
    ctx._record_error = _record_error
    ctx._tp = _tp
    ctx.build_termination_attribution = build_termination_attribution
    ctx.process_exit_attribution = process_exit_attribution

# 五段执行函数：单参 ctx 传递，_run_once_impl 按序执行；契约门禁据此清单校验签名。
EXEC_CONTEXT_STAGE_FUNCS = (_run_once_env, _run_once_start, _run_once_stream,
                            _run_once_stream_2, _run_once_terminal)


def _run_once_impl(use_session_id, invocation_prompt, _text_sep=None, _tokens=None, agent_cmd=None, backend=None, cwd=None, env=None, label=None, max_exec_seconds=None, prompt=None):
    ctx = ExecutionContext(_text_sep=_text_sep, _tokens=_tokens, agent_cmd=agent_cmd, backend=backend, cwd=cwd, env=env, invocation_prompt=invocation_prompt, label=label, max_exec_seconds=max_exec_seconds, prompt=prompt, use_session_id=use_session_id)
    
    for _seg in EXEC_CONTEXT_STAGE_FUNCS:
        yield from _seg(ctx)
        if ctx._halt:
            ctx._halt = False
            return




def stream_opencode(prompt, cwd, oc_session_id, event_type="", bot_token="", agent_name=""):
    """向后兼容包装器，默认使用 opencode 后端。"""
    yield from stream_agent(prompt, cwd, oc_session_id, event_type, backend_name="opencode", bot_token=bot_token, agent_name=agent_name)


async def consume_stream_async(prompt: str, cwd: str, session_id: str = "",
                               event_type: str = "", backend_name: str = "opencode",
                               account: str = "", user_id: int = 0,
                               env_extra: dict | None = None,
                               bot_token: str = "", user_token: str = "",
                               agent_name: str = "", agent_label: str = "",
                               repo_key: str = "") -> AsyncGenerator:
    """async 桥接：在线程池中消费 stream_agent 生成器，逐事件桥接回 event loop。

    避免 agent 的同步生成器阻塞整个 event loop（否则 WS ping 超时掉线、其他消息/API 全卡住）。
    stream_agent 内部的"无输出 10 分钟优雅终止"保护在后台线程中照常生效。

    repo_key（R2，PR #1460 审查）：必须与 stream_agent 同口径透传。运行时四变量契约里
    GRAPE_ISSUE_ID / GRAPE_WORK_BRANCH 的补齐都依赖 repo_key；不透传则该解析整体跳过
    （VOD direct 路径会静默拿不到这两个变量）。
    """
    import asyncio
    q = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def _run():
        try:
            for evt_type, data in stream_agent(
                prompt, cwd, session_id=session_id, event_type=event_type,
                backend_name=backend_name, account=account, user_id=user_id,
                env_extra=env_extra, bot_token=bot_token, user_token=user_token,
                agent_name=agent_name, agent_label=agent_label,
                repo_key=repo_key,
            ):
                loop.call_soon_threadsafe(q.put_nowait, (evt_type, data))
        except Exception as e:
            loop.call_soon_threadsafe(q.put_nowait, ("error", str(e)))
        finally:
            loop.call_soon_threadsafe(q.put_nowait, (None, None))

    loop.run_in_executor(None, _run)
    while True:
        evt_type, data = await q.get()
        if evt_type is None:
            break
        yield evt_type, data
# _dispatch_execution — 统一执行分叉入口（P2-1 复活）
#
# cloud_worker 调 _dispatch_execution，传入自己创建的 sandbox + backend + prompt。
# 内部按 is_cloud_sandbox(sandbox) 判断：
#   - 云沙箱 → _run_cloud_sandbox（SDK 远程执行，yield 事件）
#   - bwrap/null → stream_agent（本地 Popen，yield 事件）
#
# stream_agent 的 is_cloud_sandbox 分支已删除（云沙箱不走 stream_agent），
# 所以 _dispatch_execution 当前只服务 cloud_worker。
# hermes_acp.py 仍保留自己的 is_cloud_sandbox 分支（独立 ACP 协议路径），暂不动。
# ============================================================================


def is_cloud_sandbox(sandbox) -> bool:
    """判断沙箱是否为云沙箱（CLOUD_SDK 模式）。

    统一判断入口，避免 stream_agent / hermes_acp 各写一份 hasattr 检查。
    """
    return getattr(sandbox, "execution_mode", None) == _ExecutionMode.CLOUD_SDK

from typing import cast as _cast, Iterator as _Iterator
from src.domains.runtime.agents.sandbox.types import (
    ExecutionMode as _ExecutionMode,
    CommandResult as _CommandResult,
    ExecHandle as _ExecHandleProtocol,
    UnsupportedCapability as _UnsupportedCapability,
    Capability as _Capability,
)


class _PtyExecHandleAdapter:
    """适配 CubeSandbox PtyHandle 为 ExecHandle 协议。

    PtyHandle 迭代 yield bytes，没有 stream_stdout()/wait(timeout)。
    适配后让 _run_cloud_sandbox 后续代码统一处理。

    PTY 分支改用 wrapper 方案后，wrapper 输出 NDJSON 事件流。
    iter_events() 按行解析 NDJSON，yield 事件 dict。
    非 JSON 行（stty raw 前的 shell 提示符等噪声）丢弃 + debug 日志。
    """

    def __init__(self, pty_handle):
        self._pty = pty_handle
        self._collected = []  # 收集所有原始输出
        self._exit_code = None

    def stream_stdout(self):
        """迭代 PTY 输出，yield str（向后兼容，非 PTY-wrapper 路径用）。"""
        for chunk in self._pty:
            if isinstance(chunk, bytes):
                text = chunk.decode("utf-8", errors="replace")
            else:
                text = str(chunk)
            # PTY raw 模式可能有 \r\n，统一替换
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            self._collected.append(text)
            yield text

    def iter_events(self):
        """迭代 PTY 输出，按行解析 NDJSON，yield 事件 dict。

        wrapper stdout 是 NDJSON（每行一个 JSON 事件）。
        stty raw -echo 之前的 shell 提示符等噪声行不是合法 JSON，丢弃。
        """
        import json as _json
        buf = ""
        for chunk in self._pty:
            if isinstance(chunk, bytes):
                text = chunk.decode("utf-8", errors="replace")
            else:
                text = str(chunk)
            # PTY raw 模式可能有 \r\n，统一替换
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            self._collected.append(text)
            buf += text
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    event = _json.loads(line)
                    yield event
                except _json.JSONDecodeError:
                    log.debug(f"non-json pty line: {line!r}")

    def wait(self, timeout=None):
        """阻塞直到 PTY 退出，返回类 CommandResult。

        SDK 的 PtyHandle.wait() 在 wrapper 退出码非 0 时会抛 CubeSandboxError。
        这里捕获异常，提取退出码，不抛——让上层根据 exit_code 判断成功/失败。
        """
        try:
            self._exit_code = self._pty.wait()
        except Exception as e:
            # SDK 在 wrapper exit_code != 0 时抛 "PTY exited with error: exit status N"
            # 提取退出码，不中断流程
            err_str = str(e)
            log.warning(f"PTY wait returned error: {err_str}")
            # 尝试从错误消息提取 exit code
            import re
            m = re.search(r'exit (?:status|code) (\d+)', err_str)
            self._exit_code = int(m.group(1)) if m else -1
        from src.domains.runtime.agents.sandbox.types import CommandResult
        return CommandResult(
            exit_code=self._exit_code,
            stdout="".join(self._collected),
            stderr="",
        )

    def kill(self):
        self._pty.kill()

    @property
    def pid(self):
        return self._pty.pid

    @property
    def exit_code(self):
        return self._exit_code


# Issue #4427：上下文变量改为谓词式放行——REPO_*/GRAPE_* 前缀即透传，
# 不再手写键名枚举（此前漏 REPO_OWNER/REPO_KEY，沙箱任务里按技能约定
# 直接使用 $REPO_OWNER 的 runbook 全部失败）。新增注入变量零改动本文件。
_ACP_CONTEXT_ENV_PREFIXES = ("REPO_", "GRAPE_")

# 敏感后缀拒绝表：前缀只是上下文约定，凭据形状的键不得被前缀带进沙箱。
# 2026-11-25 QA 复审（PR #2289 S1）：初版只列 `_TOKEN/_SECRET/_PASSWORD/_CREDENTIAL`，
# 实测 `GRAPE_LINKED_REPO_TOKENS`（关联仓 bot token 的明文 JSON，event_pipeline.py:5505）、
# `GRAPE_API_KEY`、`GRAPE_DB_ENCRYPTION_KEY`、`GRAPE_CREDENTIAL_KEYS` 都被前缀放行。
# 补复数 `_TOKENS/_KEYS` 与 `_KEY` 家族（`_KEY` 同时覆盖 `_API_KEY`/`_ENCRYPTION_KEY`）。
# 2026-11-26 架构守护复审 M1：此前口径与仓内权威判定 scene_custom_env.is_secret_name
# （_SECRET_SUFFIXES：_KEY/_SK/_SECRET/_TOKEN/_PASSWORD/_PWD/_CREDENTIALS）不同源——
# 缺 _SK/_PWD/_CREDENTIALS，且各自漂移互不可见。收敛为同源：后缀表直接引用
# is_secret_name 判定，本文件不再维护平行清单。
def _is_sensitive_env_name(name: str) -> bool:
    # 权威口径单源：src/kernel/scene_custom_env.is_secret_name（大小写不敏感、
    # 后缀匹配）。复数 _TOKENS/_KEYS 不在权威表内，但实测有明文 JSON 撞名
    # （GRAPE_LINKED_REPO_TOKENS），作为 ACP 侧增量显式补在权威判定之后。
    from src.kernel.scene_custom_env import is_secret_name
    if is_secret_name(name):
        return True
    # ACP 侧增量（权威表之外，历史拒绝表已有/实测撞名，收敛不缩小拒绝面）：
    # _CREDENTIAL 单数（旧表口径）、_TOKENS/_KEYS 复数（明文 JSON 撞名实测）。
    return str(name or "").upper().endswith(("_CREDENTIAL", "_TOKENS", "_KEYS"))


# 显式豁免：`REPO_KEY` 是仓库标识（`gitcode:owner/repo`）而非密钥，只是名字以
# `_KEY` 结尾撞上拒绝表；Issue #4427 验收 1 要求沙箱内 `echo "$REPO_KEY"` 有值，
# 故按精确键名放行，不靠谓词「意外」通过。
_ACP_CONTEXT_ENV_EXEMPT_KEYS = (
    "REPO_KEY",
)


def is_acp_context_env(name: str) -> bool:
    """是否 ACP 上下文环境变量（REPO_*/GRAPE_* 前缀且不带敏感后缀）。

    与 vcs.clone_endpoint.is_vcs_token_env 同风格：键名是平台契约，
    按谓词判定而非枚举，新增平台/变量不再改白名单。
    """
    _n = str(name or "")
    if not _n.startswith(_ACP_CONTEXT_ENV_PREFIXES):
        return False
    # Issue #6146 QA P3：放行清单本身是 name→value（含自定义明密文），只供本函数
    # 上游 `_build_acp_envs` 读取；不得作为上下文变量整包注入沙箱。
    from src.kernel.scene_custom_env import CUSTOM_ENV_ALLOW_KEY
    if _n == CUSTOM_ENV_ALLOW_KEY:
        return False
    if _n in _ACP_CONTEXT_ENV_EXEMPT_KEYS:
        return True
    return not _is_sensitive_env_name(_n)


# 非前缀键沿用枚举放行；带敏感后缀的契约键（GRAPE_SESSION_TOKEN）
# 无法被前缀谓词覆盖，也必须显式枚举。
_ACP_CONTEXT_ENV_KEYS = (
    "GRAPE_SESSION_TOKEN", "ACCOUNT", "ISSUE_NUMBER", "ORG_ISSUE_NUMBER",
    "PR_NUMBER", "DEVOPS_EVENT_TYPE", "AGENT_NAME", "GIT_ASKPASS",
    # Issue #3905：hermes ACP 子进程白名单此前独缺 GRAPE_ISSUE_ID——即使契约函数
    # 解析成功，backend=hermes 的 issue 任务在子进程里也读不到内部卡片 id
    # （pending-review / issues detail 依赖它）。前缀谓词已覆盖，保留枚举项
    # 供 #3905 源级守卫（tests/runtime/test_issue_3905_env_contract_completion.py）
    # 锁定该键不回退。
    "GRAPE_ISSUE_ID",
    # Issue #3593：PR 订阅任务的审核点载体标识（PR 无关联 Issue 时替代 GRAPE_ISSUE_ID）。
    # 前缀谓词已覆盖 GRAPE_*，此处显式枚举供源级守卫锁定该键不被裁剪。
    "GRAPE_PR_TICKET_ID",
    # Issue #6562：认证就绪标记（非敏感、不含 token 值）。前缀谓词已覆盖（GRAPE_
    # 且无敏感后缀），显式枚举供源级守卫锁定该键不被后续白名单裁剪。
    "GRAPE_AUTH_READY",
)

_ACP_PLAIN_ENV_KEYS = ("NO_COLOR", "TERM", "HERMES_YOLO_MODE", "PYTHONUNBUFFERED")


def _drop_long_lived_vcs_tokens(env: dict) -> None:
    """short 出口不变量：就地剔除 env 中的全部长期 VCS 凭据键。"""
    from src.domains.runtime.vcs.clone_endpoint import is_long_lived_vcs_token_env
    for _k in [k for k in env if is_long_lived_vcs_token_env(k)]:
        env.pop(_k, None)


def _build_acp_envs(sandbox_envs: dict, proc_env: dict, label: str = "") -> dict:
    """hermes ACP 进程环境：沙箱基础 env + 上下文变量 + 长期 VCS 凭据。

    历史坑（2026-11-22）：这里曾把 VCS 凭据枚举成 BOT_GITCODE_TOKEN /
    BOT_GITHUB_TOKEN 两个键，后加的 gitee/gitlab 即便在 proc_env 里有值也会被裁掉，
    沙箱里 askpass 回声为空 → push 401。凭据键是平台知识，必须按谓词转发：
    任何 BOT_<PROVIDER>_TOKEN / USER_<PROVIDER>_TOKEN（含末级 BOT_TOKEN）都放行，
    新增平台不再改本文件。

    长期凭据是否放行由 ``GRAPE_VCS_TOKEN_MODE`` 三态决定：``legacy`` / ``dual``
    照常转发；``short`` 出口按 ``is_long_lived_vcs_token_env`` 剔除全部长期 VCS
    凭据（含沙箱初值），git 操作改走 CLI 会话/短时券通道。
    """
    from src.domains.runtime.vcs.clone_endpoint import is_vcs_token_env
    from src.kernel.vcs_token_mode import MODE_SHORT, resolve_vcs_token_mode

    env = dict(sandbox_envs or {})
    for _k in _ACP_PLAIN_ENV_KEYS:
        if _k in proc_env:
            env[_k] = proc_env[_k]
    # Issue #6146：任务自定义变量显式放行清单（由调度/事件注入侧生成，用户不可写）。
    # 自定义字段名如 REPORT_PAT 不带 REPO_/GRAPE_ 前缀、且 is_secret=true 会撞敏感
    # 后缀拒绝表；它们必须进入任务环境（否则注入侧 fail-closed）。
    # QA P3 收紧：只认「本次注入侧显式登记」的键——新版清单是 {name: value} 映射，
    # 直接取登记值；旧版 name 数组仅作兼容。两种形态都排除系统保留名，避免清单被
    # 污染后把 proc_env 中任意大写敏感键（PATH / *_PASSWORD / BOT_* 等）送进沙箱。
    try:
        import json as _json_allow
        from src.kernel.scene_custom_env import (
            CUSTOM_ENV_ALLOW_KEY, is_upper_name, is_reserved_name)
        _raw_allow = proc_env.get(CUSTOM_ENV_ALLOW_KEY) if proc_env else None
        _allow_data = _json_allow.loads(_raw_allow or "[]")
        if isinstance(_allow_data, dict):
            for _k, _v in _allow_data.items():
                _k = str(_k or "")
                if _k and is_upper_name(_k) and not is_reserved_name(_k):
                    env[_k] = _v
        elif isinstance(_allow_data, list):
            for _k in _allow_data:
                _k = str(_k or "")
                if (_k and is_upper_name(_k) and not is_reserved_name(_k)
                        and _k in proc_env):
                    env[_k] = proc_env[_k]
    except Exception as _allow_e:  # noqa: BLE001 - 清单坏掉只丢自定义字段，不阻断启动
        log.warning(
            f"{label}ACP custom env allow-list unusable, skip custom fields: {_allow_e}")
    # Issue #4427：上下文变量按前缀谓词放行（REPO_*/GRAPE_*，敏感后缀拒绝）
    for _k, _v in (proc_env or {}).items():
        if is_acp_context_env(_k):
            env[_k] = _v
    for _k in _ACP_CONTEXT_ENV_KEYS:
        if _k in proc_env:
            env[_k] = proc_env[_k]
    if resolve_vcs_token_mode(proc_env) != MODE_SHORT:
        for _k, _v in (proc_env or {}).items():
            if is_vcs_token_env(_k):
                env[_k] = _v
    else:
        # short 是出口不变量：sandbox_envs 初值可能自带命中键，同样剔除。
        _drop_long_lived_vcs_tokens(env)
    # 裁剪可观测（Issue #4427）：服务端已注入但未被放行的 REPO_*/GRAPE_*
    # 上下文键，每任务 WARNING 一次（仅键名 + 任务标签，不打印值）。
    _dropped = sorted(
        _k for _k in (proc_env or {})
        if _k.startswith(_ACP_CONTEXT_ENV_PREFIXES) and _k not in env
    )
    if _dropped:
        log.warning(
            f"{label}ACP env whitelist dropped injected context keys: {_dropped}"
        )
    return env


def _build_cloud_sandbox_env(proc_env: dict, bot_token: str, *,
                             sandbox_creds: dict | None = None,
                             sandbox_envs: dict | None = None) -> dict:
    """云沙箱 NDJSON 执行环境（Issue #7455）。

    ``short`` 模式下必须与 ``_build_acp_envs`` 同口径：不携带任何长期 VCS 凭据，
    git 操作改走 CLI 会话/短时券通道。``_LLM_`` 前缀键始终过滤（防 API Key 泄漏）。
    长期凭据剔除与 ACP 出口共用 ``is_long_lived_vcs_token_env``，``GIT_BOT_TOKEN``
    （askpass helper 读取）同样命中，不会在云沙箱路径漏掉。

    ``sandbox_creds`` / ``sandbox_envs`` 为仅关键字参数：两者都是对初始环境的
    覆盖层，按名传参避免相邻同类型 dict 的位置顺序歧义。``sandbox_envs`` 最后合并。
    """
    from src.kernel.vcs_token_mode import MODE_SHORT, resolve_vcs_token_mode

    env = {k: v for k, v in (proc_env or {}).items() if not k.startswith("_LLM_")}
    if bot_token:
        env["GIT_BOT_TOKEN"] = bot_token
    env.update(sandbox_creds or {})
    env.update(sandbox_envs or {})
    if resolve_vcs_token_mode(proc_env) == MODE_SHORT:
        _drop_long_lived_vcs_tokens(env)
    return env


def _run_cloud_sandbox(sandbox, backend, prompt, cwd, proc_env, session_id,
                       label, max_exec_seconds, use_session_id):
    """云沙箱执行路径——通过 SDK run_command 在远端沙箱内执行 agent。

    替代 bwrap 的 Popen 路径：
    - 构建 agent 启动命令
    - 调 sandbox.run_command() → ExecHandle
    - 后台线程定期 refresh 防超时
    - 流式读 stdout → yield 事件
    - wait() 拿 exit_code → yield done
    """
    # BUG-8 修复：云沙箱路径命令预检 + 提示注入检测（与 _run_acp_session 入口一致）
    try:
        from src.domains.runtime.agents.policy import ensure_policy_manager
        from src.domains.runtime.agents.policy.errors import CommandBlocked
        from src.domains.runtime.agents.policy.types import Decision, InputDecision
        _policy = ensure_policy_manager()
        # cloud_worker calls dispatch_execution directly and never traverses
        # _stream_agent_impl, so the input gate must also run at this entry.
        _input_result = _policy.check_input(prompt, task_id=session_id or "")
        if _input_result.decision is InputDecision.DENY:
            record_untrusted_blocked()
            raise CommandBlocked(
                f"prompt injection detected: {_input_result.detail}",
                kind="prompt_injection")
        _acp_cmd = [getattr(backend, "binary", "agent"), "acp"]
        _guard_result = _policy.check_command(_acp_cmd, task_id=session_id or "")
        if _guard_result.decision is Decision.DENY:
            raise CommandBlocked(
                f"dangerous command: {_guard_result.reason}",
                kind="command_guard")
    except CommandBlocked as _e:
        log.error(f"{label}cloud sandbox blocked: {_e}")
        _msg = str(_e)
        _code = (POLICY_BLOCKED_ERROR_CODE
                 if getattr(_e, "kind", "") == "prompt_injection"
                 else COMMAND_BLOCKED_ERROR_CODE)
        yield ("done", _policy_denied_done(session_id, _msg, _code))
        return
    except ImportError as _ie:
        record_policy_error("prompt_injection")
        log.error(f"{label}cloud sandbox blocked: policy unavailable (fail-closed): {_ie}")
        _msg = f"policy unavailable (fail-closed): {_ie}"
        yield ("done", _policy_denied_done(
            session_id, _msg, stderr=str(_ie)[:POLICY_BLOCK_STDERR_MAX_CHARS]))
        return

    import time as _time
    import threading as _threading
    from src.domains.runtime.agents.backend_protocol import ProtocolAware, CloudBackendProvider, PTYAware, SessionStaleDetector

    # 后台 refresh 线程——防止 agent 长时间执行时沙箱超时
    _refresh_stop = _threading.Event()

    # [Issue #4453 W3 租约 + 硬上限] 续租语义三件套（仅云沙箱分支，普通 worker 不进这里）：
    #   ① 租期 900s、每 180s 续一次（5x 余量），并写盘上账本 lease_expires_at——
    #      服务端/收割线程据此判活（「没有连接」不等于死，CubeSandbox 是常驻 microVM）；
    #   ② 硬上限 CLOUD_WORKER_SANDBOX_MAX_LIFETIME（默认 4h）：超时即 kill 箱并置位，
    #      由主循环以「lease hard deadline exceeded」明确 fail 任务，不再无限续命；
    #   ③ 续租失败只留痕（平台抖动不该把正常任务杀掉），硬上限才是唯一的强制终止。
    def _lease_env_int(name: str, default: int) -> int:
        try:
            return max(1, int(os.environ.get(name, str(default))))
        except Exception:  # noqa: BLE001 - 脏值按默认
            return default

    _lease_ttl = _lease_env_int("CLOUD_WORKER_SANDBOX_LEASE_TTL", 900)
    _refresh_period = _lease_env_int("CLOUD_WORKER_SANDBOX_REFRESH_INTERVAL", 180)
    _hard_deadline_default = time.time() + _lease_env_int(
        "CLOUD_WORKER_SANDBOX_MAX_LIFETIME", 14400)
    _hard_deadline_hit = _threading.Event()
    _sb_sid = getattr(sandbox, "_sandbox_id", "") or ""

    def _ledger_or_none():
        """盘上账本（无实例锚时 None——记账跳过不报错，红线 X4/W3）。"""
        try:
            from src.domains.runtime.agents.sandbox.ledger import get_ledger
            return get_ledger()
        except Exception as _le:  # noqa: BLE001
            log.debug(f"{label}ledger unavailable: {_le}")
            return None

    def _refresh_loop():
        while not _refresh_stop.wait(_refresh_period):
            _lg = _ledger_or_none()
            _rec = _lg.get(sandbox_id=_sb_sid) if (_lg is not None and _sb_sid) else None
            try:
                _hard_deadline = float((_rec or {}).get("hard_deadline") or _hard_deadline_default)
            except Exception:  # noqa: BLE001 - 脏值按本地默认
                _hard_deadline = _hard_deadline_default
            if time.time() > _hard_deadline:
                log.error(f"{label}sandbox lease hard deadline exceeded "
                          f"({int(time.time() - _hard_deadline)}s over), killing {_sb_sid}")
                _kill_ok = False
                try:
                    sandbox.kill()
                    _kill_ok = True
                except Exception as _ke:  # noqa: BLE001
                    log.warning(f"{label}hard-deadline kill failed: {_ke}")
                if _lg is not None and _sb_sid:
                    try:
                        if _kill_ok:
                            _lg.set_state(_sb_sid, "killed",
                                          last_error="lease hard deadline exceeded")
                        else:
                            _lg.bump_kill_attempts(_sb_sid, "hard-deadline kill failed")
                    except Exception:  # noqa: BLE001 - 记账失败不影响终止
                        pass
                _hard_deadline_hit.set()
                return
            try:
                sandbox.refresh(duration=_lease_ttl)
                log.debug(f"{label}cloud sandbox refreshed (lease {_lease_ttl}s)")
                if _lg is not None and _sb_sid:
                    try:
                        _lg.renew(_sb_sid, ttl=_lease_ttl)
                    except Exception as _re:  # noqa: BLE001 - 记账失败不阻断续租
                        log.debug(f"{label}ledger renew failed: {_re}")
            except Exception as e:
                log.warning(f"{label}cloud sandbox refresh failed: {e}")

    # 从 proc_env 补充仓库参数（manager.prepare 没传这些）
    # 平台必须来自带前缀的 REPO_KEY：REPO_FULL_NAME 是剥前缀裸名（runbook 用），
    # 单独用它会让 parse_repo_key 默认 provider=gitcode（gitee 仓被 clone 到 gitcode.com，
    # 令牌键也回落 BOT_GITCODE_TOKEN）。与 sandbox_context 同一判定顺序。
    repo_full_name = proc_env.get("REPO_KEY") or proc_env.get("REPO_FULL_NAME", "")
    # bot token 键按平台派生（过去写死 BOT_GITCODE_TOKEN：gitee 仓在沙箱里恒空 → 不 clone）
    try:
        from src.domains.runtime.vcs.clone_endpoint import bot_token_from_env as _bot_from_env

        bot_token = _bot_from_env(proc_env, repo_full_name)
    except Exception as _bt_err:
        log.warning(f"{label}bot token env derive failed: {_bt_err}")
        from src.domains.runtime.vcs.clone_endpoint import bot_token_from_env as _fallback_bot
        bot_token = _fallback_bot(proc_env, repo_full_name)
    work_branch = proc_env.get("GRAPE_WORK_BRANCH", "")

    # 通过通用接口配置仓库（不直接设私有属性，不 isinstance 分叉）
    if repo_full_name and bot_token:
        # clone 三要素（地址/鉴权形态/用户名）单点派生：这里过去写死
        # https://gitcode.com/{repo}.git，gitee/github/gitlab 仓会被当成 gitcode
        # 仓去 clone，失败与"仓库不存在"不可区分。
        try:
            from src.domains.runtime.vcs.clone_endpoint import (
                CloneEndpointError,
                clone_params,
            )

            # Issue #6100：basic_password 用户名由本次令牌派生（token_derived），
            # 失败显式报错，不再回退平台卡 bot_username / owner。
            _cp = clone_params(repo_full_name, bot_token)
            repo_url = _cp["clone_url"]
            _clone_username = _cp["username"]
            log.info(f"{label}clone username source={_cp.get('username_source') or '-'}")
        except CloneEndpointError as e:
            log.error(f"{label}clone username/endpoint unresolved for {repo_full_name}: "
                      f"code={getattr(e, 'code', '') or '-'} err={e}")
            repo_url, _clone_username = "", ""
        except Exception as e:
            log.warning(f"{label}clone endpoint resolve failed for {repo_full_name}: {e}")
            repo_url, _clone_username = "", ""
        try:
            sandbox.configure_repo(
                repo_url=repo_url,
                bot_token=bot_token,
                work_branch=work_branch,
                username=_clone_username,
            )
        except Exception as e:
            # Issue #5452 复审 F1：repo ensure 失败（如工作分支切换失败）必须显式失败，
            # 禁止只 warning 后让沙箱在旧分支上继续执行（状态静默）。
            log.error(f"{label}cloud sandbox repo ensure failed: {e}")
            yield ("done", {"exit_code": -1, "text": "", "oc_session_id": session_id,
                            "errors": [f"repo ensure failed: {e}"], "stderr": ""})
            return

    # skill 下载已由 DefaultMaterializer → SkillMaterializer 在 cloud_worker 外层完成
    # {{SKILL_DIR}} 替换也已在 cloud_worker 外层完成

    # 续租线程在 repo/资产就绪之后启动：ensure 失败的上方早退不经过任何 cleanup，
    # 线程一旦先启动就会每 180s 对着已 kill 的箱 refresh，在长驻 worker 上累积。
    _refresh_thread = _threading.Thread(target=_refresh_loop, daemon=True)
    _refresh_thread.start()

    # 修正 cwd 为沙箱内路径
    if sandbox.repo_dir:
        cwd = sandbox.repo_dir
    else:
        # git clone 失败 → repo_dir 为空 → cwd 是 task 下发的本机路径（不存在于沙箱）
        # fallback 到 /tmp 防止 PTY create 报 invalid_argument: cwd does not exist
        log.warning(f"{label}sandbox.repo_dir empty (git clone failed?), cwd fallback to /tmp")
        cwd = "/tmp"
    # {{SKILL_DIR}} 替换已由 SkillMaterializer 在 cloud_worker 外层完成

    # 根因修复：cwd 不存在时 EnvD 报 fork/exec /bin/bash: no such file or directory（误导性错误）
    # 确保 cwd 目录存在，不存在则 fallback 到 /tmp
    import shlex as _shlex
    if cwd:
        try:
            _cwd_check = sandbox.run_command(f"test -d {_shlex.quote(cwd)} && echo exists", timeout=5, background=False)
            if hasattr(_cwd_check, 'stdout') and 'exists' not in (_cwd_check.stdout or ''):
                log.warning(f"{label}cwd {cwd} not found, falling back to /tmp")
                cwd = "/tmp"
        except Exception:
            cwd = "/tmp"

    # Issue #6889：仓库自声明的 E2E/前端验收 env——云沙箱的仓在箱内，宿主侧只能经
    # 沙箱文件接口读；合并进 proc_env 后随 ACP 放行清单与 run_command env 下发给
    # agent 及其拉起的 webServer 子进程。声明文件可选，缺文件按无声明处理。
    def _read_declaration(path: str) -> str:
        exists = getattr(sandbox, "file_exists", None)
        if callable(exists):
            try:
                if not exists(path):
                    return ""
            except Exception as _exists_err:  # noqa: BLE001 - 探存在失败则直接尝试读
                log.debug(f"{label}declaration exists probe failed: {_exists_err}")
        return sandbox.read_file(path)

    try:
        from src.domains.runtime.engine.task_env_declaration import apply_declared_env
        apply_declared_env(proc_env, cwd, label=label, read_text=_read_declaration)
    except Exception as _declared_err:
        log.warning(f"{label}repo declared env skipped: {_declared_err}")

    # 构建 agent 命令——职责下沉到 backend（build_remote_invocation）
    # opencode/codearts: 命令行传 prompt，无 stdin
    # hermes ACP: 命令行只传 hermes acp，stdin 传 JSON-RPC
    import shlex as _shlex
    # backend 替换——isinstance 检查能力，不按名字判断
    # HermesRuntime.cloud_backend() 返回 HermesACPBackend()（无状态，每次 new）
    # 其他引擎默认返回 self（AgentRuntime 基类）
    if isinstance(backend, CloudBackendProvider):
        backend = backend.cloud_backend()

    # ── 协议分叉——按 protocol 属性，不按引擎名 ──
    # ACP（hermes）：DevBox → DevBoxTransport，CubeSandbox → CubeSandboxTransport
    # NDJSON（opencode/codearts/codex）：走 PTY wrapper 或 run_command 路径
    if isinstance(backend, ProtocolAware) and backend.protocol == "acp":
        from src.domains.runtime.agents.hermes_acp import _run_acp_session
        from src.domains.runtime.agents.hermes_acp import _detect_structured_output, _robust_join_json, _detect_findings_block, _robust_join_findings
        # {{SKILL_DIR}} 替换已由 SkillMaterializer 在 cloud_worker 外层完成
        # hermes_bin 查找——多级回退，不靠字符串切割猜路径
        _sandbox_envs = getattr(sandbox, '_init_envs', None) or {}
        _venv_py = _sandbox_envs.get("_HERMES_VENV_PYTHON", "")
        # [沙箱迁移] _HERMES_BIN 是安装时算好的绝对路径（readlink -f which hermes）——
        # PTY 启动脚本非 login shell 不读 ~/.bashrc，裸命令名会 not found
        _hermes_bin = _sandbox_envs.get("_HERMES_BIN", "") or _find_hermes_bin(_venv_py, sandbox_mode=True)
        log.info(f"{label}hermes bin: venv_py={_venv_py!r} hermes_bin={_hermes_bin!r} _init_envs_keys={list(_sandbox_envs.keys())}")

        # 脱敏——和 PTY/run_command 路径一致
        from src.domains.runtime.vcs.clone_endpoint import vcs_token_values as _vcs_tokens
        _tokens = _vcs_tokens(proc_env)
        _redact_engine = None
        if _tokens:
            from src.domains.runtime.agents.sandbox.redact import RedactEngine
            _redact_engine = RedactEngine(secret_values=_tokens)
        def _redact_text(text):
            if not text or not _redact_engine:
                return text
            return _redact_engine.redact(str(text)).text

        # 构建 hermes acp 进程环境变量：沙箱基础 env + 上下文变量 + 任意平台 VCS 凭据
        _acp_envs = _build_acp_envs(_sandbox_envs, proc_env, label)
        # Issue #6562：云沙箱 ACP 路径同样发布就绪信号，通道按后端能力位派生，
        # 见 `_publish_cloud_auth_ready`。
        _publish_cloud_auth_ready(_acp_envs, backend=backend, cwd=cwd, label=label)

        # [USP] Transport 分派收编——adapter.build_transport 注册表分派，
        # supports_pty() if-else 分叉消失（平台自决 PTY vs 文件轮询）
        from src.domains.runtime.agents.sandbox.backends import get_adapter as _get_adapter
        _adapter = _get_adapter(getattr(sandbox, "platform", ""))
        if _adapter is None:
            raise RuntimeError(f"no platform adapter registered for {sandbox.platform!r}")
        _transport = _adapter.build_transport(sandbox, hermes_bin=_hermes_bin, envs=_acp_envs)
        log.info(f"{label}using {type(_transport).__name__} (via adapter.build_transport)")

        _transport.start()
        try:
            # P1-5 修复：DevBox 路径也传 on_message 回调，支持 chat 检测
            # 和 bwrap 路径（hermes_acp.py:746-756）逻辑一致
            _is_chat_task = proc_env.get("DEVOPS_EVENT_TYPE", "") == "chat_message"
            _chat_first_text_time = 0.0
            _chat_last_text_time = 0.0
            _CHAT_STABLE_SECONDS = 10.0
            _CHAT_IDLE_SECONDS = 3.0
            import threading as _chat_threading
            _chat_prompt_done = _chat_threading.Event()
            def _on_message(msg_type, content, prompt_done_event):
                nonlocal _chat_first_text_time, _chat_last_text_time
                if msg_type == "text" and _is_chat_task and not prompt_done_event.is_set():
                    if _chat_first_text_time == 0:
                        _chat_first_text_time = time.time()
                    _chat_last_text_time = time.time()
                    _stable = (time.time() - _chat_first_text_time) >= _CHAT_STABLE_SECONDS
                    _idle = (time.time() - _chat_last_text_time) >= _CHAT_IDLE_SECONDS
                    if _stable and _idle:
                        log.info(f"{label}hermes ACP chat task text stable for {_CHAT_IDLE_SECONDS}s, assuming done")
                        prompt_done_event.set()
            # session_mode：DevBox 路径暂不 resume（沙箱内 state.db 路径不确定）
            # [看门狗 2026-11-12] ACP 会话 tool 静默超时接通任务级 env——
            # agent.py #378 的 HERMES_SILENT_TIMEOUT 注入(coding/qa=1200)此前在这条
            # 调用路径断链(未传参, 恒为默认 300s). 仅放宽 tool_idle(判死);
            # text_idle(判完成/response lost)保持 300 不动, 不影响 chat 完成检测.
            from src.domains.runtime.agents.hermes_acp import _silent_timeout_for as _acp_silent_for
            _acp_tool_silent = _acp_silent_for(proc_env)
            for evt_type, evt_data in _run_acp_session(
                transport=_transport,
                prompt=prompt,
                cwd=cwd,
                session_id=use_session_id or session_id,
                label=label,
                max_exec_seconds=max_exec_seconds,
                session_mode="new",
                tool_idle_timeout=_acp_tool_silent,
                on_message=_on_message,
            ):
                if evt_type == "done":
                    # 文本后处理（JSON 鲁棒拼接）——和 bwrap 路径一致
                    full_text = evt_data.get("text", "")
                    if _detect_structured_output(full_text):
                        _fixed = _robust_join_json(full_text.split("\n"))
                        if _fixed and _detect_structured_output(_fixed):
                            full_text = _fixed
                    elif _detect_findings_block(full_text):
                        _fixed = _robust_join_findings(full_text.split("\n"))
                        if _fixed and _detect_findings_block(_fixed):
                            full_text = _fixed
                    evt_data["text"] = _redact_text(full_text)
                    # 补充 sandbox_id + backend（协议层不包含）
                    evt_data["sandbox_id"] = getattr(sandbox, "_sandbox_id", "")
                    evt_data["backend"] = "hermes"
                    if _redact_engine:
                        _redact_engine.clear()
                elif isinstance(evt_data, str):
                    evt_data = _redact_text(evt_data)
                yield (evt_type, evt_data)
        finally:
            _refresh_stop.set()  # BUG-4 修复：确保异常时也停止 refresh 线程
        return  # ACP 路径已完成，不走后续 CLI fallback

    if hasattr(backend, 'build_remote_invocation'):
        cmd_list, stdin_payload = backend.build_remote_invocation(prompt, session_id)
    else:
        cmd_list = backend.build_args(prompt, session_id)
        stdin_payload = None
        # [E-02 exit=127 修复 2026-11-13] build_args 契约=「不含 binary 的参数列表」
        # （本地链 executor:1116 是 _cmd = [find_cli(backend.binary)] + args——binary
        # 由调用方前置）。云沙箱链此前直接 join build_args → opencode 的首参
        # "run" 被当命令头 → /bin/bash: run: command not found exit=127（E3/E-02
        # 实证 t_4b1116ff9922 / t_e4b767a016aa）。hermes 不受影响（走
        # build_remote_invocation 返回完整 [binary, "acp"]）。
        if isinstance(cmd_list, list) and cmd_list and str(cmd_list[0]) not in (
                _binary := getattr(backend, 'binary', ''), getattr(backend, 'name', '')) \
                and _binary:
            cmd_list = [_binary] + cmd_list
        # [E-02 prompt 丢失修复 2026-11-13] prompt_via_stdin 引擎（opencode 等）
        # 的 prompt 不在 argv——本地链由 Popen stdin 喂；云沙箱链此前 stdin_payload
        # 恒 None → 沙箱跑 `opencode run` 无输入 → exit=1 "You must provide a
        # message or a command"（实证 t_8fad23936b99）。build_remote_invocation
        # 路径（hermes ACP）不受影响——其 stdin_payload 已含协议初始化帧。
        if stdin_payload is None and getattr(backend, 'prompt_via_stdin', False) and prompt:
            stdin_payload = prompt

    if isinstance(cmd_list, list):
        cmd_str = " ".join(_shlex.quote(str(arg)) for arg in cmd_list)
    else:
        cmd_str = str(cmd_list)

    # PATH 确保 /tmp/pylibs/bin 在路径中（grape wrapper 装在这里）
    # hermes 的 PATH 由 _post_install 写入 ~/.bashrc，login shell 自动获取
    cmd_str = f"export PATH=$PATH:/tmp/pylibs/bin && {cmd_str}"

    log.info(f"{label}cloud sandbox run_command: {cmd_str[:200]}")

    # prompt 已通过 build_remote_invocation 处理（命令行或 stdin）

    # 执行——C-2 修复：过滤 _LLM_ 前缀的 key，不注入沙箱环境变量（防止 API Key 泄漏）
    # git credential helper 从 GIT_BOT_TOKEN env 读 token（不落盘 ~/.git-credentials）
    # 合并沙箱 bind_credential 绑定的环境变量（LLM API key 等）
    # _apply_engine_config 里 bind_credential 存到 _init_envs/_credentials，
    # 这些需要注入到执行环境里，否则引擎配置里的 ${ENV_VAR} 引用无法解析
    _safe_env = _build_cloud_sandbox_env(
        proc_env, bot_token,
        sandbox_creds=getattr(sandbox, '_credentials', None) or {},
        sandbox_envs=getattr(sandbox, '_init_envs', None) or {},
    )
    # Issue #6562：云沙箱 NDJSON 路径同样发布，通道按后端能力位派生。
    _publish_cloud_auth_ready(_safe_env, backend=backend, cwd=cwd, label=label)

    # PTY 分派——isinstance 检查能力，零引擎名 if-else
    # PTYAware 引擎声明 wrapper 文件名 + 公共模块依赖 + stdin_payload 需求 + env 注入
    from src.domains.runtime.agents.sandbox import wrapper_identity as _wid
    _identity_expected = None
    _identity_reported = None
    _identity_errors: list[str] = []
    _use_pty = (
        sandbox.supports_pty()
        and isinstance(backend, PTYAware)
        and isinstance(cmd_list, list) and len(cmd_list) > 0
    )
    if _use_pty:
        _wrapper_name = backend.pty_wrapper_name()
        if _wrapper_name is None:
            _use_pty = False
        elif backend.pty_needs_stdin_payload():
            # ACP 协议需要 stdin_payload + cmd == [binary, "acp"]
            _use_pty = bool(stdin_payload) and cmd_list == [backend.binary, "acp"]

    if _use_pty:
        log.info(f"{label}using PTY with {_wrapper_name} (CubeSandbox)")
        try:
            # 1. 注入 wrapper 脚本到沙箱
            from pathlib import Path as _Path
            _wrapper_path = _Path(__file__).parent / "sandbox" / "wrappers" / _wrapper_name
            try:
                _wrapper_code = _wrapper_path.read_text()
            except Exception as _e:
                log.error(f"{label}failed to read {_wrapper_name}: {_e}")
                raise RuntimeError(f"{_wrapper_name} not found: {_e}")
            sandbox.write_file(f"/tmp/{_wrapper_name}", _wrapper_code)

            # NDJSON 类 wrapper 需要公共模块
            if backend.pty_use_ndjson_common():
                _common_path = _Path(__file__).parent / "sandbox" / "wrappers" / "_ndjson_common.py"
                try:
                    _common_code = _common_path.read_text()
                    sandbox.write_file("/tmp/_ndjson_common.py", _common_code)
                except Exception as _e:
                    log.error(f"{label}failed to read _ndjson_common.py: {_e}")
                    raise RuntimeError(f"_ndjson_common.py not found: {_e}")
                _identity_expected = _wid.expected_identity(
                    _wrapper_name, _wrapper_code, _common_code)

            # 2. 传 prompt 和 cwd 给 wrapper（通过环境变量，避免 argv 长度限制 + shell 转义）
            _safe_env["GRAPE_TASK_PROMPT"] = prompt
            # Issue #5452 复审 F5：repo 目录缺省值统一取 asset_paths.REPO_DIR
            # （单一事实源），不再散落字面量。
            from src.domains.runtime.agents.materializer.asset_paths import REPO_DIR as _ASSET_REPO_DIR
            _safe_env["GRAPE_TASK_CWD"] = cwd or _ASSET_REPO_DIR
            _safe_env["GRAPE_TASK_TIMEOUT"] = str(max_exec_seconds)
            backend.pty_prepare_env(_safe_env, session_id)

            # 3. PTY 创建 → stty raw -echo → 启动 wrapper; exit
            #    ; exit 确保 wrapper 结束后 shell 退出 → PTY 关闭
            #    timeout=None：PTY 会话永不超时，完全依赖 wrapper 自己管命令超时
            # [USP] PTY 收编：SDK 私有对象穿透 → ExecSession 契约
            # （PTYSize/Sdk handle 封装进 backends/cubesandbox.pty_create）
            _pty_handle = sandbox.pty_create(
                rows=50, cols=200,
                cwd=cwd or None,
                envs=_safe_env,
                timeout=None,  # 会话永不超时，wrapper 内部管命令超时
            )
            # raw 模式——关回显 + 关 ONLCR
            _pty_handle.send_stdin("stty raw -echo\n")
            time.sleep(0.3)  # 等 stty 生效
            # 启动 wrapper（; exit 确保 shell 退出 → PTY 关闭）
            _pty_handle.send_stdin(f"python3 /tmp/{_wrapper_name}; exit\n")
            # 创建适配器——iter_events() 解析 NDJSON 事件流
            handle = _PtyExecHandleAdapter(_pty_handle)
        except Exception as e:
            log.error(f"{label}PTY wrapper setup failed: {e}")
            # BUG-B 修复：不调 sandbox.__exit__——让 cloud_worker finally 统一处理 kill + exit
            yield ("done", {
                "exit_code": -1, "text": "", "oc_session_id": session_id,
                "errors": [f"PTY wrapper setup failed: {e}"], "stderr": "",
                "sandbox_id": getattr(sandbox, "_sandbox_id", ""),
            })
            return
    else:
        # commands.run 的 stdin 是空实现：prompt 交到这里就丢了，引擎随后以
        # 「没有 message」的 CLI usage 文本 exit=1，与 wrapper 版本问题无法区分。
        if stdin_payload and _Capability.INTERACTIVE_STDIN not in sandbox.capabilities:
            _provider = getattr(sandbox, "provider_name", "") or "cloud sandbox"
            _msg = (f"prompt delivery failed: {_provider} command channel has no stdin "
                    f"({_Capability.INTERACTIVE_STDIN.value} absent), "
                    f"{backend.name} prompt dropped before engine start")
            log.error(f"{label}{_msg}")
            yield ("done", {
                "exit_code": -1, "text": "", "oc_session_id": session_id,
                "errors": [_msg], "stderr": "",
                "sandbox_id": getattr(sandbox, "_sandbox_id", ""),
            })
            return
        try:
            handle = sandbox.run_command(
                cmd_str,
                envs=_safe_env,
                cwd=cwd,
                stdin=True,
                background=True,
                timeout=max_exec_seconds,
            )
            # 非 PTY 路径：stdin 交付判据只有上面那一处能力位声明；handle 缺
            # send_stdin 即契约缺失，异常由本函数的错误通道报出，不按属性探测放行。
            if stdin_payload:
                handle.send_stdin(stdin_payload)
                try:
                    handle.close_stdin()
                except Exception:
                    # 关闭是收尾而非交付判据：DevBox CloseStdin 可能报 500
                    # （file already closed），不影响已交付的正文。
                    pass
        except Exception as e:
            log.error(f"{label}cloud sandbox run_command failed: {e}")
            # BUG-B 修复：不调 sandbox.__exit__——让 cloud_worker finally 统一处理 kill + exit
            yield ("done", {
                "exit_code": -1, "text": "", "oc_session_id": session_id,
                "errors": [f"cloud sandbox execution failed: {e}"], "stderr": "",
                "sandbox_id": getattr(sandbox, "_sandbox_id", ""),
            })
            return

    # 脱敏——和 bwrap 路径一致（RedactEngine）
    from src.domains.runtime.vcs.clone_endpoint import vcs_token_values as _vcs_tokens2
    _tokens = _vcs_tokens2(proc_env)
    _redact_engine = None
    if _tokens:
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        _redact_engine = RedactEngine(secret_values=_tokens)

    def _redact_text(text):
        if not text or not _redact_engine:
            return text
        return _redact_engine.redact(str(text)).text

    # 流式读 stdout（脱敏后 yield）+ BUG-4 修复：静默超时 300s
    # 用独立线程读 stream_stdout/iter_events，主线程轮询检查静默超时
    # 解决 agent 完全 hang 时 for 循环不 yield 导致超时检查不触发的问题
    import queue as _queue
    import threading as _threading

    collected_text = []
    _last_output = time.time()
    _SILENT_TIMEOUT = 300  # 5 分钟无输出 → kill
    _stream_q = _queue.Queue()
    _stream_done = _threading.Event()

    # PTY wrapper 路径用 iter_events（NDJSON 事件），非 PTY 路径用 stream_stdout（裸文本）
    _use_iter_events = hasattr(handle, 'iter_events')

    # [云非PTY NDJSON 修复 2026-12-01] 跨 chunk 行缓冲 + 逐行 parse_output
    # （与本地链 1553 同语义；返回事件列表供 yield，collected_text 只收 text 事件）
    _ndjson_buf = [""]

    def _parse_cli_line(line: str):
        _ln = (line or "").strip()
        if not _ln:
            return []
        _out = []
        try:
            _p = backend.parse_output(_ln)
        except Exception:
            _p = None
        if _p is None:
            # 非 JSON 行（引擎提示/错误原文）——按 raw 文本透传
            _red = _redact_text(_ln)
            collected_text.append(_red)
            _out.append(("text", _red))
            return _out
        _et = _p.get("type", "")
        if _et == "text":
            _red = _redact_text(_p.get("text", ""))
            collected_text.append(_red)
            _out.append(("text", _red))
        elif _et == "reasoning":
            _out.append(("reasoning", _redact_text(_p.get("text", ""))))
        elif _et == "error":
            _msg = _redact_text(_p.get("message", ""))
            _out.append(("error", _msg))
        elif _et == "step_start":
            _out.append(("step_start", _p.get("sessionID", "")))
        elif _et == "step_finish":
            _tok = _p.get("tokens", "")
            _out.append(("step_finish", f"tokens={_tok}" if _tok else ""))
        elif _et in ("tool_use", "tool_finish", "tool_result"):
            _txt = _p.get("text", "") or _p.get("message", "")
            if _txt:
                _out.append((_et, _redact_text(_txt)))
        # 其余事件类型静默跳过（不进 collected_text）
        return _out

    def _stream_worker():
        """后台线程：读输出，放入队列。PTY 路径放事件 dict，非 PTY 放文本 str。"""
        try:
            if _use_iter_events:
                for event in handle.iter_events():
                    _stream_q.put(event)
            else:
                for chunk in handle.stream_stdout():
                    _stream_q.put(chunk)
        except Exception as e:
            _stream_q.put(e)
        finally:
            _stream_done.set()

    _stream_t = _threading.Thread(target=_stream_worker, daemon=True)
    _stream_t.start()

    # PTY wrapper 路径：done 事件从 NDJSON 流中提取（不需要 wait()）
    _pty_done_extracted = False

    try:
        while not _stream_done.is_set():
            # [Issue #4453 W3 硬上限] 续租线程判定超 hard_deadline 后在这里收口：
            # 先 kill 远端进程，再把任务以**明确错误** fail（此前是无限续命 → 残留）。
            if _hard_deadline_hit.is_set():
                log.error(f"{label}cloud sandbox lease hard deadline exceeded, aborting task")
                try:
                    handle.kill()
                except Exception:  # noqa: BLE001
                    pass
                _refresh_stop.set()
                yield ("done", {
                    "exit_code": -1, "text": "".join(collected_text),
                    "oc_session_id": session_id,
                    "errors": ["lease hard deadline exceeded "
                               f"({os.environ.get('CLOUD_WORKER_SANDBOX_MAX_LIFETIME', '14400')}s)"],
                    "stderr": "",
                    "sandbox_id": _sb_sid,
                })
                return
            try:
                item = _stream_q.get(timeout=5)  # 5s 轮询间隔
            except _queue.Empty:
                # 没有输出——检查静默超时
                if time.time() - _last_output > _SILENT_TIMEOUT:
                    log.warning(f"{label}cloud sandbox silent timeout {_SILENT_TIMEOUT}s, killing")
                    try:
                        handle.kill()  # 先 kill 远端进程
                    except Exception:
                        pass
                    # BUG-B 修复：不调 sandbox.__exit__——让 cloud_worker finally 统一处理 kill + exit
                    yield ("done", {
                        "exit_code": -1, "text": "".join(collected_text),
                        "oc_session_id": session_id,
                        "errors": [f"silent timeout after {_SILENT_TIMEOUT}s"],
                        "stderr": "",
                        "sandbox_id": getattr(sandbox, "_sandbox_id", ""),
                    })
                    return
                continue

            if isinstance(item, Exception):
                log.warning(f"{label}cloud sandbox stream error: {item}")
                break

            # PTY wrapper 路径：item 是 NDJSON 事件 dict
            if _use_iter_events and isinstance(item, dict):
                evt_type = item.get("type", "")
                if not evt_type:
                    continue
                _last_output = time.time()

                if evt_type == "text":
                    content = item.get("content", "")
                    redacted = _redact_text(content)
                    collected_text.append(redacted)
                    yield ("text", redacted)
                elif evt_type == "reasoning":
                    yield ("reasoning", _redact_text(item.get("content", "")))
                elif evt_type == "tool_use":
                    # issue #3819：透传 tool_call_id（acp_wrapper NDJSON 契约）
                    yield ("tool_use", {"tool": item.get("tool", ""),
                                        "input": item.get("input", {}),
                                        "tool_call_id": item.get("tool_call_id", "")})
                elif evt_type == "tool_finish":
                    # issue #3819：str → dict 契约（text/tool/tool_call_id），与
                    # 三适配器 tool_finish 事件一致，供日志/前端按 id 关联 tool_use。
                    yield ("tool_finish", {
                        "text": _redact_text(item.get("content", "")),
                        "tool": item.get("tool", ""),
                        "tool_call_id": item.get("tool_call_id", ""),
                    })
                elif evt_type == "tool_result":
                    yield ("tool_result", _redact_text(item.get("content", "")))
                elif evt_type == "error":
                    # 引擎报错——yield 给上层，不丢弃
                    _err_msg = _redact_text(item.get("content", ""))
                    log.warning(f"{label}engine error event: {_err_msg[:200]}")
                    yield ("text", f"[engine error] {_err_msg}")
                elif evt_type == "step_start":
                    yield ("step_start", item.get("sessionID", ""))
                elif evt_type == "step_finish":
                    yield ("step_finish", item.get("tokens", 0))
                elif evt_type == _wid.IDENTITY_EVENT:
                    # 启动自检：沙箱实际执行的 wrapper 与公共模块是不是本次写入的那份。
                    # 期望指纹只在本次写了这两份正文时才有，没有期望值就不判。
                    _identity_reported = item
                    if _identity_expected is not None:
                        _problem = _wid.mismatch(backend.name, _identity_expected, item)
                        if _problem:
                            log.error(f"{label}{_problem}")
                            _identity_errors.append(_problem)
                        else:
                            log.info(f"{label}wrapper identity verified: wrapper="
                                     f"{item.get('wrapper_digest')} "
                                     f"common={item.get('common_digest')}")
                elif evt_type == "done":
                    # wrapper 输出的最终结果——提取 exit_code/session_id
                    _pty_done_extracted = True
                    _done_exit = item.get("exit_code", -1)
                    _done_stop = item.get("stop_reason", "")
                    _done_sid = item.get("session_id", "")
                    _done_errors = item.get("errors", [])
                    if _identity_expected is not None and _identity_reported is None:
                        # 未上报身份 = 沙箱执行的是不认识该协议的旧版 wrapper：
                        # worker 发布未覆盖本次修法，任务才会以 usage 文本失败。
                        _problem = _wid.mismatch(backend.name, _identity_expected, None)
                        log.error(f"{label}{_problem}")
                        _identity_errors.append(_problem)
                    _evidence_fields = _done_evidence(_done_errors, _identity_errors)
                    # 如果有 collected_text，用 collected_text 作为 final_text
                    final_text = _redact_text("".join(collected_text))
                    _refresh_stop.set()
                    if _redact_engine:
                        _redact_engine.clear()
                    _sandbox_id = getattr(sandbox, "_sandbox_id", "")
                    log.info(f"{label}cloud sandbox done (wrapper): exit={_done_exit}, text_len={len(final_text)}")
                    yield ("done", {
                        "exit_code": _done_exit,
                        "text": final_text,
                        "oc_session_id": _done_sid or session_id,
                        **_evidence_fields,
                        "stderr": "",
                        "sandbox_id": _sandbox_id,
                    })
                    return
                # 未知事件类型——记日志丢弃
                else:
                    # P2-15 修复：未知事件类型提升到 warning，便于发现协议变更
                    log.warning(f"{label}unknown ndjson event type: {evt_type}")
            else:
                # 非 PTY 路径：item 是裸文本 str
                # [云非PTY NDJSON 修复 2026-12-01] DevBox 无 PTY 时 CLI 引擎（opencode
                # --format json）的 NDJSON 流此前被整段当文本回传（text=原始 JSON 流，
                # chat 侧看到 14349 字节 JSON 而非答案）。与本地链 1553 同语义：按行
                # parse_output，只收集解析出的 text 部分，其余事件正常转发。
                if item:
                    _last_output = time.time()
                    _ndjson_buf[0] += item
                    while "\n" in _ndjson_buf[0]:
                        _ln, _ndjson_buf[0] = _ndjson_buf[0].split("\n", 1)
                        for _evt, _data in _parse_cli_line(_ln):
                            yield (_evt, _data)

        # 线程结束——消费剩余队列
        while not _stream_q.empty():
            item = _stream_q.get_nowait()
            if isinstance(item, Exception):
                break
            if _use_iter_events and isinstance(item, dict):
                evt_type = item.get("type", "")
                if evt_type == "text":
                    redacted = _redact_text(item.get("content", ""))
                    collected_text.append(redacted)
                    yield ("text", redacted)
                elif evt_type == "done":
                    _pty_done_extracted = True
            elif item:
                _ndjson_buf[0] += item
                while "\n" in _ndjson_buf[0]:
                    _ln, _ndjson_buf[0] = _ndjson_buf[0].split("\n", 1)
                    for _evt, _data in _parse_cli_line(_ln):
                        yield (_evt, _data)
        # 缓冲残行（无尾换行的最后一段输出）——收尾前解析掉
        if _ndjson_buf[0].strip():
            for _evt, _data in _parse_cli_line(_ndjson_buf[0]):
                yield (_evt, _data)
            _ndjson_buf[0] = ""
    except Exception as e:
        log.warning(f"{label}cloud sandbox stream outer error: {e}")

    # PTY wrapper 路径：done 事件已从 NDJSON 流提取，不需要 wait()
    if _pty_done_extracted:
        _refresh_stop.set()
        if _redact_engine:
            _redact_engine.clear()
        return

    # 非 PTY 路径：等待完成（超时 kill 远程进程）
    try:
        result = handle.wait(timeout=max(max_exec_seconds - 60, 60))
        exit_code = result.exit_code
        # [云非PTY NDJSON 修复 2026-12-01] collected_text 已是解析后的纯文本——
        # 优先于 result.stdout（后者是未解析的原始 NDJSON，仅作回退）
        final_text = _redact_text("".join(collected_text) or result.stdout or "")
        stderr = _redact_text(result.stderr or "")
    except Exception as e:
        log.error(f"{label}cloud sandbox wait failed: {e}, killing remote process")
        try:
            handle.kill()  # 超时杀远端进程
        except Exception:
            pass
        exit_code = -1
        final_text = _redact_text("".join(collected_text))
        stderr = str(e)

    # 停止 refresh 线程
    _refresh_stop.set()

    # 撤销 proxy token——cloud_worker finally 已统一处理，此处不重复撤销

    # 清理脱敏引擎
    if _redact_engine:
        _redact_engine.clear()

    # 每环节新建——sandbox_id 放入 done event，kill 由 cloud_worker finally 统一处理
    _sandbox_id = getattr(sandbox, '_sandbox_id', '')

    log.info(f"{label}cloud sandbox done: exit={exit_code}, text_len={len(final_text)}")
    if exit_code != 0:
        log.warning(f"{label}cloud sandbox exit={exit_code} text={final_text[:300]!r} stderr={stderr[:300]!r}")
    yield ("done", {
        "exit_code": exit_code,
        "text": final_text,
        "oc_session_id": session_id,
        "errors": [] if exit_code == 0 else [stderr[:POLICY_BLOCK_STDERR_MAX_CHARS]],
        "stderr": stderr,
        "sandbox_id": _sandbox_id,
    })

def dispatch_execution(sandbox, backend, prompt: str, cwd: str,
                        proc_env: dict, session_id: str = "",
                        label: str = "", max_exec_seconds: int = 600,
                        use_session_id: str = "",
                        ) -> Generator:
    """云沙箱执行分叉入口。sandbox 必须已 __enter__。

    只服务 cloud_worker 和 hermes_acp。bwrap 路径不走这里
    （stream_agent 自己 Popen，已删 cloud 分支）。
    非 cloud sandbox 传入时 raise（fail-fast）。

    Args:
        sandbox: 已 __enter__ 的 CloudSandbox 实例
        backend: AgentBackend 实例（hermes/opencode/codearts）
        prompt: agent prompt
        cwd: 沙箱内工作目录
        proc_env: 环境变量（含 _LLM_* / BOT_GITCODE_TOKEN 等）
        session_id: agent 会话 ID
        label: 日志前缀
        max_exec_seconds: 最大执行时间
        use_session_id: 覆盖 session_id

    Yields:
        tuple[str, dict]: ("text", chunk) / ("done", result_dict) / ("error", msg)
    """
    if not is_cloud_sandbox(sandbox):
        raise RuntimeError(f"dispatch_execution only for cloud sandbox, got {type(sandbox).__name__}")
    proc_env["GRAPE_SANDBOX_MODE"] = "cloud_sdk"
    log.info(f"{label}{backend.name} sandboxed via cloud SDK (mode=cloud_sdk)")
    yield from _run_cloud_sandbox(
        sandbox, backend, prompt, cwd, proc_env, session_id,
        label, max_exec_seconds, use_session_id or session_id,
    )


# deprecated alias——减少一次性破坏，新代码用 dispatch_execution
_dispatch_execution = dispatch_execution


async def dispatch_execution_async(sandbox, backend, prompt, cwd, proc_env,
                                   session_id="", label="", max_exec_seconds=600,
                                   use_session_id=""):
    """异步桥接：后台线程跑 dispatch_execution 同步生成器，事件经队列回到事件循环。

    同步生成器的 readline() 阻塞移到后台线程，事件循环持续调度 claim/heartbeat；
    消费端 await 队列，任务取消即传播到本生成器，不靠超时轮询。

    Args:
        sandbox: 已 __enter__ 的 CloudSandbox 实例
        backend: AgentBackend 实例
        prompt: agent prompt
        cwd: 沙箱内工作目录
        proc_env: 环境变量
        session_id: agent 会话 ID
        label: 日志前缀
        max_exec_seconds: 最大执行时间

    Yields:
        tuple[str, Any]: 事件类型 + 数据
    """
    import asyncio
    import threading as _threading

    class _ProducerClosed(Exception):
        """消费端已退出，生产者不必再投递事件。"""

    _loop = asyncio.get_running_loop()
    # 生产者线程 → 事件循环的事件桥。put 经 run_coroutine_threadsafe 阻塞回压，消费端
    # await 队列即可随任务取消，不占默认线程池、也无超时节律可轮询。
    q: "asyncio.Queue" = asyncio.Queue(maxsize=256)
    sentinel = object()
    _closed = _threading.Event()

    def _put(item) -> None:
        if _closed.is_set():
            raise _ProducerClosed
        asyncio.run_coroutine_threadsafe(q.put(item), _loop).result(timeout=30)

    def _produce():
        try:
            for evt in dispatch_execution(
                sandbox, backend, prompt, cwd, proc_env,
                session_id=session_id, label=label,
                max_exec_seconds=max_exec_seconds,
                use_session_id=use_session_id,
            ):
                _put(evt)
        except _ProducerClosed:
            pass
        except Exception as e:
            log.warning(f"dispatch_execution producer error: {e}")
            try:
                _put(("error", str(e)))
            except Exception:
                pass
        finally:
            try:
                _put(sentinel)
            except Exception:
                pass

    _t = _threading.Thread(target=_produce, daemon=True)
    _t.start()
    try:
        while True:
            evt = await q.get()
            if evt is sentinel:
                break
            yield evt
    finally:
        # 消费端提前退出：排空队列，唤醒阻塞在回压 put 上的生产者，下一条事件即退出。
        _closed.set()
        while not q.empty():
            q.get_nowait()
