"""信号终止归因（Issue #6696）。

worker 被 SIGTERM/SIGHUP 终止时，``returncode < 0`` 只知道信号名，无法区分
升级重启、外部 kill 与静默超时。本模块把「信号 + worker 侧上下文」结构化为
可查询的 attribution，并在收口链路（failure_info / fail_task / complete_task）
透传，作为可恢复判定与幂等重派的唯一输入。

只做进程侧采集与判定：读 ``/proc``、读升级标记文件，并负责升级标记的写入与清除
（``begin_upgrade_window`` / ``end_upgrade_window``）以界定批量升级窗口；不读任务库、
不发网络请求。供 executor（采集）与 runtime（消费）共用。
"""
from __future__ import annotations

import os
import time

ATTRIBUTION_ERROR_CODE = "TERMINATION_ATTRIBUTION"

#: 父进程链采集深度（parent_chain / failure_info.worker_context 共用同一口径）。
#: <undecided: 需要 worker 父进程链长度分布与归因诊断需要实测来收敛
#: （过深采集开销增大且高层进程名无归因价值，过浅漏掉升级/调度层信号）>
#: 当前 8 为临时工作值。定案所需证据：生产环境 worker 父进程链长度分布统计 +
#: 归因诊断需要实测；定案后本注释移除 <undecided> 占位，
#: 见 docs/issue-6583/pending-values.md。
PARENT_CHAIN_DEPTH = 8

#: 可自动恢复并允许重派一次的来源。``upgrade_restart`` 只在升级窗口内产出，而收口链路
#: 在升级窗口内一律抑制重派（由升级流程自身恢复窗口内任务），故不列入此处；
#: ``external_kill`` 是外部/人工介入，同样不自动重派。
RECOVERABLE_SOURCES = frozenset({"silent_timeout_sigterm"})

_UPGRADE_ENV_FLAGS = ("GRAPE_UPGRADE_WINDOW", "GRAPE_UPGRADE_IN_PROGRESS",
                      "GRAPE_WORKER_UPGRADING")
_UPGRADE_PARENT_HINTS = ("install-worker", "install.sh", "install.ps1",
                         "grape-upgrade", "upgrade-worker", "auto-upgrade")
_UPGRADE_MARKER_NAME = "upgrade_in_progress"
_TRUE_TOKENS = frozenset({"1", "true", "yes", "y", "on"})


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in _TRUE_TOKENS


def _read_proc_text(pid: int, name: str) -> str:
    try:
        with open(f"/proc/{pid}/{name}", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except (OSError, ValueError):
        return ""


def _read_proc_int(pid: int, name: str) -> "int | None":
    raw = _read_proc_text(pid, name).strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def _proc_comm(pid: int) -> str:
    comm = _read_proc_text(pid, "comm").strip()
    if comm:
        return comm
    # comm 不可读时退回 /proc/<pid>/stat 的第一个括号字段
    stat = _read_proc_text(pid, "stat")
    if "(" in stat and ")" in stat:
        return stat[stat.index("(") + 1:stat.index(")")].strip()
    return ""


def _parent_pid(pid: int) -> int:
    stat = _read_proc_text(pid, "stat")
    if ")" not in stat:
        return 0
    fields = stat[stat.index(")") + 2:].split()
    try:
        return int(fields[1])
    except (IndexError, ValueError):
        return 0


def parent_chain(pid: "int | None" = None, limit: int = PARENT_CHAIN_DEPTH) -> list[str]:
    """从当前进程向上收集最多 ``limit`` 个父进程名（采集失败返回已收集部分）。"""
    cur = int(pid or os.getpid())
    chain: list[str] = []
    for _ in range(max(0, limit)):
        cur = _parent_pid(cur)
        if cur <= 1:
            break
        name = _proc_comm(cur)
        if name:
            chain.append(name)
    return chain


def upgrade_marker_path() -> str:
    override = os.environ.get("GRAPE_UPGRADE_MARKER", "").strip()
    if override:
        return override
    return os.path.join(os.path.expanduser("~"), ".grape", _UPGRADE_MARKER_NAME)


def upgrade_marker_ttl_seconds() -> float:
    # QA B2（Issue #6583）：升级标记 TTL——当前为临时工作值，定案需实测收敛。
    # 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
    #   1. 取值来源：本批新增（Issue #6696 升级标记 TTL），非既有配置迁移
    #   2. 上游约束：无——本服务自管，不透传上游参数
    #   3. 影响面：升级标记有效期（标记期内抑制「非升级重启」误判与重派）
    #   4. 回退路径：env GRAPE_UPGRADE_MARKER_TTL_SECONDS 可覆盖（下限 60s）
    #   5. 定案证据：<undecided: 需要升级窗口持续时间分布实测来收敛 TTL
    #      （过短→升级未完成标记已失效导致误判非升级重启，过长→升级后标记残留抑制重派）>
    try:
        return max(60.0, float(os.environ.get("GRAPE_UPGRADE_MARKER_TTL_SECONDS", "3600")))
    except (TypeError, ValueError):
        return 3600.0


def begin_upgrade_window() -> str:
    """升级开始前落标记；进程被重启也不会残留成永久抑制（读取侧按 TTL 失效）。"""
    path = upgrade_marker_path()
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(_now_iso())
        return path
    except OSError as exc:
        _log_marker_failure(exc)
        return ""


def end_upgrade_window() -> None:
    try:
        os.unlink(upgrade_marker_path())
    except OSError:
        pass


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _log_marker_failure(exc) -> None:
    try:
        import logging
        logging.getLogger("devops-bot").warning(
            "upgrade marker write failed: %s", exc)
    except Exception:  # noqa: BLE001 - 日志不可用不影响归因
        pass


def _marker_fresh(path: str) -> bool:
    try:
        age = time.time() - os.path.getmtime(path)
    except OSError:
        return False
    return 0 <= age <= upgrade_marker_ttl_seconds()


def upgrade_window_active(chain: "list[str] | None" = None) -> bool:
    """升级窗口判定：显式环境标记 > 新鲜升级标记文件 > 父进程链含升级器。

    任一命中即视为批量升级窗口；收口链路据此暂停可恢复判定，避免重派风暴。
    """
    if any(_truthy(os.environ.get(flag)) for flag in _UPGRADE_ENV_FLAGS):
        return True
    if _marker_fresh(upgrade_marker_path()):
        return True
    joined = " ".join(chain if chain is not None else parent_chain()).lower()
    return any(hint in joined for hint in _UPGRADE_PARENT_HINTS)


def worker_code_version() -> str:
    try:
        from src.kernel.worker_package import worker_code_version as _wcv
        return str(_wcv() or "")
    except Exception:  # noqa: BLE001 - 版本采集降级为空，不影响归因
        return str(os.environ.get("GRAPE_WORKER_VERSION", "") or "")


def collect_worker_context(pid: "int | None" = None,
                           chain: "list[str] | None" = None) -> dict:
    """采集可查询的 worker 上下文（取不到的字段显式 None，不伪造）。"""
    _pid = int(pid or os.getpid())
    _chain = list(chain) if chain is not None else parent_chain(_pid)
    return {
        "worker_version": worker_code_version(),
        "upgrade_window": upgrade_window_active(_chain),
        "oom_score": _read_proc_int(_pid, "oom_score"),
        "parent_chain": _chain,
    }


def _signal_name(returncode) -> str:
    try:
        import signal as _signal
        return _signal.Signals(-int(returncode)).name
    except (TypeError, ValueError, ImportError):
        return ""


def classify_termination_source(returncode, *, context: "dict | None" = None,
                                had_output: bool = False,
                                elapsed_seconds: "float | None" = None,
                                silent_timeout_seconds: "float | None" = None) -> str:
    """把负数退出码归类为可查询的终止来源。

    优先级：SIGKILL（外部/OOM）> 升级窗口 > 静默超时特征 > unknown。
    SIGKILL 先判，避免升级窗口把进程被强杀误标成 ``upgrade_restart`` 污染来源统计；
    升级窗口内其余信号归 ``upgrade_restart``，由收口链路按窗口抑制重派。
    输入只有 executor 可采集事实（返回码、产出、耗时、worker 上下文）。
    """
    try:
        code = int(returncode)
    except (TypeError, ValueError):
        return "unknown"
    if code >= 0:
        return "unknown"
    if code == -9:
        return "external_kill"
    ctx = context or {}
    if ctx.get("upgrade_window"):
        return "upgrade_restart"
    threshold = silent_timeout_seconds
    if threshold is None:
        # QA B2（Issue #6583）：静默终止阈值——当前为临时工作值，定案需实测收敛。
        # 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
        #   1. 取值来源：本批新增（Issue #6696 静默终止判定），非既有配置迁移
        #   2. 上游约束：无——本服务自管
        #   3. 影响面：worker 无输出被判 silent_timeout_sigterm 的耗时阈值
        #   4. 回退路径：env GRAPE_SILENT_TERM_SECONDS 可覆盖
        #   5. 定案证据：<undecided: 需要 worker 无输出静默终止的耗时分布实测来收敛阈值
        #      （过短→正常慢启动被误判静默超时，过长→真正卡死任务拖延收敛）>
        try:
            threshold = float(os.environ.get("GRAPE_SILENT_TERM_SECONDS", "600"))
        except (TypeError, ValueError):
            threshold = 600.0
    if (not had_output and elapsed_seconds is not None
            and float(elapsed_seconds) >= float(threshold)):
        return "silent_timeout_sigterm"
    return "unknown"


def build_termination_attribution(returncode, *, context: "dict | None" = None,
                                  had_output: bool = False,
                                  elapsed_seconds: "float | None" = None) -> dict:
    """构造 attribution（可恢复性随来源确定，下游据此决定是否重派）。"""
    ctx = context if context is not None else collect_worker_context()
    source = classify_termination_source(
        returncode, context=ctx,
        had_output=had_output, elapsed_seconds=elapsed_seconds)
    sig = _signal_name(returncode) or f"signal({returncode})"
    return {
        "termination_signal": sig,
        "termination_source": source,
        "recoverable": source in RECOVERABLE_SOURCES,
        "worker_context": ctx,
    }


def attribution_entry(attribution: "dict | None") -> "dict | None":
    """把 attribution 转成 agent_tasks.errors / error_frames 的结构化条目。"""
    if not isinstance(attribution, dict):
        return None
    entry = {"error_code": ATTRIBUTION_ERROR_CODE}
    entry.update({k: v for k, v in attribution.items() if k != "error_code"})
    return entry


def extract_attribution(*sources) -> "dict | None":
    """从 error_frames / errors 中取出 attribution 条目（结构化优先）。"""
    for source in sources:
        for entry in (source or []):
            if not isinstance(entry, dict):
                continue
            if (entry.get("error_code") != ATTRIBUTION_ERROR_CODE
                    and not entry.get("termination_source")):
                continue
            out = {k: v for k, v in entry.items() if k != "error_code"}
            if out.get("termination_source"):
                return out
    return None


def attribution_summary(attribution: "dict | None") -> str:
    """失败摘要里的一行归因（不暴露内部路径，只给可查询字段与取值）。"""
    if not isinstance(attribution, dict):
        return ""
    ctx = attribution.get("worker_context") or {}
    parts = [
        f"termination_signal={attribution.get('termination_signal') or '-'}",
        f"termination_source={attribution.get('termination_source') or 'unknown'}",
        f"recoverable={'true' if attribution.get('recoverable') else 'false'}",
    ]
    version = str(ctx.get("worker_version") or "").strip()
    if version:
        parts.append(f"worker_version={version}")
    if ctx.get("upgrade_window") is not None:
        parts.append(f"upgrade_window={'true' if ctx.get('upgrade_window') else 'false'}")
    return " ".join(parts)