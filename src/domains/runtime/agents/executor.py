"""Runtime/worker 任务执行器。

数值来源（Issue  B2 台账）：
- _reap_and_close_proc 的 proc.wait(timeout=1) 默认 1s：来源=五源登记：<undecided: 缺子进程退出后 reap 收尾耗时实测>；待决策占位，非最终策略值；
- _terminate_proc 进程组宽限轮询 0.05s 起步指数退避至 0.5s：来源=五源登记：<undecided: 缺进程组清空耗时分布实测>；待决策占位，非最终策略值；
- _ATOMCODE_VERSION_PROBE_TIMEOUT_SEC 负责 atomcode 版本探针的 3s 上限：来源=厂商 CLI 行为+实测（版本探针为本地亚秒级调用，3s 为卡死兜底；超时即回退空版本，不阻断执行）。
- ENGINE_DIAG_TAIL_CHARS（GRAPE_ENGINE_DIAG_TAIL_CHARS）：未配置=回退既有结构上界 failure_info.MAX_MESSAGE；来源=五源登记：<undecided: 需测量崩溃现场 stderr/stdout 尾部所需诊断长度分布>；待决策占位（docs/issue-8330/pending-values.md）；
- ENGINE_DIAG_STDOUT_TAIL_CHARS（GRAPE_ENGINE_DIAG_STDOUT_TAIL_CHARS）：未配置=回退既有结构上界 failure_info.MAX_MESSAGE；来源=五源登记：<undecided: 需测量崩溃现场 stdout 尾部所需诊断长度分布>；待决策占位；
- ENGINE_DIAG_TOOL_INPUT_CHARS（GRAPE_ENGINE_DIAG_TOOL_INPUT_CHARS）：未配置=回退既有结构上界 failure_info.MAX_MESSAGE；来源=五源登记：<undecided: 需测量最近工具调用输入长度>；待决策占位；
- ENGINE_DIAG_TOOL_NAME_CHARS（GRAPE_ENGINE_DIAG_TOOL_NAME_CHARS）：未配置=回退既有结构上界 failure_info.MAX_MESSAGE；来源=五源登记：<undecided: 需测量最近工具调用名称长度>；待决策占位；
- ENGINE_DIAG_ERROR_CHARS（GRAPE_ENGINE_DIAG_ERROR_CHARS）：未配置=回退既有结构上界 failure_info.MAX_MESSAGE；来源=五源登记：<undecided: 需确认诊断展示字段长度约束或测量实际错误文本长度>；待决策占位；
- GRAPE_OPENCODE_STATE_PROBE_MAX_BYTES：未配置=跳过状态库探测；来源=五源登记：<undecided: 需测量 opencode 状态库大小分布与探测耗时>；待决策占位；
- GRAPE_OPENCODE_STATE_PROBE_TIMEOUT_SECONDS：未配置=不传 sqlite timeout（None）；来源=五源登记：<undecided: 需测量各部署盘型下状态库探测时延>；待决策占位。
"""
from src.kernel.user_ids import has_user_id
import os, subprocess, json, time, signal, contextlib, contextvars, re, shutil, tempfile, threading, uuid, random
from typing import Any, Generator, AsyncGenerator
from src.domains.runtime.slotted_state import build_annotations, init_slotted
from src.kernel.config import log
from src.kernel.repo_key import (
    REPO_IDENTITY_ENV_KEYS as _REPO_IDENTITY_ENV,
    write_repo_identity_env,
)
from src.kernel.policy_metrics import record_policy_error, record_untrusted_blocked
from src.kernel.prompt_untrusted import (
    COMMAND_BLOCKED_ERROR_CODE,
    POLICY_BLOCKED_ERROR_CODE,
)
from src.kernel.host_identity import engine_host  # F2：引擎/设备身份唯一入口
from .base import AgentBackend
from .failure_info import (
    ENGINE_ANOMALY_ERROR_CODE,
    ENGINE_FAILURE_ACTION_FAIL_FAST,
    ENGINE_FAILURE_ACTION_REDISPATCH,
    ENGINE_FAILURE_ACTION_RETRY_ONCE,
    ENGINE_FAILURE_CATEGORY_ENGINE_CRASH,
    ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY,
    ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR,
    MAX_ENGINES,
    MAX_MESSAGE,
    signal_name_for_exit,
)
from .npm_global_path import finalize_agent_path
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
from .sandbox import env_policy
from ..engine.finish_reason_terms import FINISH_PROVIDER_EMPTY_RESPONSE
from ..engine.task_env_file import ENV_FILE_GLOB, ENV_FILE_PREFIX, ENV_FILE_VAR, split_task_env
from ..engine.child_process_ownership import (
    register_popen,
    release_popen,
    spawn_popen,
)
from ..engine.session_token_env import (
    AUTH_SHIM_GLOB,
    audit_credential_file_event,
    ensure_auth_file_shell_shim,
    normalize_session_token_env,
)
from ..engine.acp_bootstrap import (
    preflight_acp_session_token,
    session_token_format_ok,
    session_token_preflight_required,
)

_bwrap_fail_notified = False
_SESSION_AUTH_FILE_GLOB = ".grape-sess-*.tok"
POLICY_BLOCK_STDERR_MAX_CHARS = 500
_SESSION_AUTH_FILE_STALE_SECONDS = 6 * 60 * 60


def _has_completion_self_report(text: str, agent_type: str = "") -> bool:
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
    except Exception:
        return False


def _note_bwrap_fail_once(message: str) -> None:
    global _bwrap_fail_notified
    if _bwrap_fail_notified:
        log.debug(message)
        return
    _bwrap_fail_notified = True
    log.warning(message)


def _env_int_optional(name: str) -> "int | None":
    """Optional positive int env: unset/invalid = no explicit measurement value.

    Issue  / B2: pending five-source evidence, see
    docs/issue-8330/pending-values.md.  Explicit env values override the
    structural diagnostics bounds; when unset the serialization boundary still
    applies the existing failure_info.MAX_MESSAGE bound so diagnostics and
    done payloads stay bounded under the default deployment.
    """
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        log.warning("invalid %s %r, feature disabled (pending measurement)", name, raw)
        return None
    return value if value > 0 else None


def _truncate_tail(text: str, limit: "int | None") -> str:
    if not limit:
        return text
    return text[-limit:]


def _truncate_head(text: str, limit: "int | None") -> str:
    if not limit:
        return text
    return text[:limit]


ENGINE_DIAG_TAIL_CHARS = _env_int_optional("GRAPE_ENGINE_DIAG_TAIL_CHARS")
ENGINE_DIAG_STDOUT_TAIL_CHARS = _env_int_optional("GRAPE_ENGINE_DIAG_STDOUT_TAIL_CHARS")
ENGINE_DIAG_TOOL_INPUT_CHARS = _env_int_optional("GRAPE_ENGINE_DIAG_TOOL_INPUT_CHARS")
ENGINE_DIAG_TOOL_NAME_CHARS = _env_int_optional("GRAPE_ENGINE_DIAG_TOOL_NAME_CHARS")
ENGINE_DIAG_ERROR_CHARS = _env_int_optional("GRAPE_ENGINE_DIAG_ERROR_CHARS")


def _engine_diag_limit(configured: "int | None") -> int:
    """Explicit env override wins; unset falls back to failure_info.MAX_MESSAGE."""
    return int(configured) if configured else int(MAX_MESSAGE)


def _engine_diag_tail_limit() -> int:
    return _engine_diag_limit(ENGINE_DIAG_TAIL_CHARS)


def _engine_diag_stdout_tail_limit() -> int:
    return _engine_diag_limit(ENGINE_DIAG_STDOUT_TAIL_CHARS)


def _engine_diag_tool_input_limit() -> int:
    return _engine_diag_limit(ENGINE_DIAG_TOOL_INPUT_CHARS)


def _engine_diag_tool_name_limit() -> int:
    return _engine_diag_limit(ENGINE_DIAG_TOOL_NAME_CHARS)


def _engine_diag_error_limit() -> int:
    return _engine_diag_limit(ENGINE_DIAG_ERROR_CHARS)


def _diag_max_items() -> int:
    return max(0, int(MAX_ENGINES))


def _bound_diag_text(text, *, limit: int, tail: bool = False) -> str:
    value = "" if text is None else str(text)
    limit = max(0, int(limit))
    if len(value) <= limit:
        return value
    return value[-limit:] if tail and limit else value[:limit]


def _bound_diag_value(value, key: str = "", depth: int = 0):
    if depth > 4:
        return _bound_diag_text(value, limit=MAX_MESSAGE)
    if isinstance(value, str):
        if key == "stdout_tail":
            return _bound_diag_text(
                value, limit=_engine_diag_stdout_tail_limit(), tail=True)
        if key == "stderr_tail":
            return _bound_diag_text(
                value, limit=_engine_diag_tail_limit(), tail=True)
        if key == "input":
            return _bound_diag_text(
                value, limit=_engine_diag_tool_input_limit())
        if key == "tool":
            return _bound_diag_text(
                value, limit=_engine_diag_tool_name_limit())
        if key in ("error", "probe_error", "integrity"):
            return _bound_diag_text(
                value, limit=_engine_diag_error_limit())
        return _bound_diag_text(value, limit=MAX_MESSAGE)
    if isinstance(value, dict):
        return {k: _bound_diag_value(v, key=str(k), depth=depth + 1)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        limit = _diag_max_items()
        items = list(value)[-limit:] if limit else []
        return [_bound_diag_value(v, key=key, depth=depth + 1) for v in items]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _bound_diag_text(value, limit=MAX_MESSAGE)


def _bound_diag_record(record):
    return _bound_diag_value(record, depth=0)


def _bound_diagnostics(records) -> list:
    """Bound diagnostics list length and every field before serialization."""
    if not isinstance(records, (list, tuple)):
        return []
    limit = _diag_max_items()
    items = list(records)[-limit:] if limit else []
    return [_bound_diag_value(r, depth=0) for r in items]
_OPENCODE_STATE_PROBE_MAX_BYTES_ENV = "GRAPE_OPENCODE_STATE_PROBE_MAX_BYTES"
_OPENCODE_STATE_PROBE_TIMEOUT_ENV = "GRAPE_OPENCODE_STATE_PROBE_TIMEOUT_SECONDS"
_ENGINE_PROMPT_PARAM_RE = re.compile(
    r"(?:^|\n|\s)(?:error:\s*)?(?:unknown|invalid|unrecognized)\s+"
    r"(?:option|argument|parameter|flag|subcommand)"
    r"|\busage:\s+\S"
    r"|missing\s+required\s+(?:argument|option|parameter)"
    r"|prompt\s+(?:is\s+)?too\s+long"
    r"|prompt\s+(?:too\s+)?(?:large|exceeds?|max(?:imum)?\s+(?:length|tokens?))",
    re.I)
_ENGINE_CRASH_SIGNALS = frozenset({"SIGSEGV", "SIGABRT", "SIGBUS", "SIGILL", "SIGFPE"})

#: 引擎空输出/零文本异常的日志等级与去重窗口。
#: 该类异常落 ERROR 以便巡检检索；同键窗口内只发一条，否则同一
#: worker/引擎/分支/退出码的重复事件会淹没巡检。
ENGINE_ANOMALY_ERROR_CODE = "ENGINE_EXECUTION_ANOMALY"
_FRAME_STRUCTURED_KEYS = (
    "error_kind", "error_class", "upstream_gateway",
    "upstream_http_status", "upstream_retry_attempts", "upstream_retry_max",
)
# B2 数值五源（架构守护 MR !4448 复审，）：
# 五源注释（pending-values 登记：docs/issue-7179/pending-values.md）：
#   1. 取值来源：本批 executor.py 新增，非既有配置迁移
#   2. 上游约束：无——本服务自管
#   3. 影响面：同键异常告警的聚合窗口=值本身（过大同键反复刷屏，过小巡检
#      采集不到首例之外的事件）
#   4. 回退路径：env GRAPE_ENGINE_ANOMALY_DEDUP_SECONDS 可覆盖
#   5. 定案证据：<undecided: 需要同 worker/引擎/分支/退出码异常复发频率实测
#      来收敛（过大淹没巡检，过小丢失重复信号）>
ENGINE_ANOMALY_DEDUP_SECONDS = float(
    os.environ.get("GRAPE_ENGINE_ANOMALY_DEDUP_SECONDS", "300") or 300)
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


def _opencode_state_probe_max_bytes() -> "int | None":
    return _env_int_optional(_OPENCODE_STATE_PROBE_MAX_BYTES_ENV)


def _opencode_state_probe_timeout() -> "float | None":
    raw = (os.environ.get(_OPENCODE_STATE_PROBE_TIMEOUT_ENV) or "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        log.warning(f"invalid {_OPENCODE_STATE_PROBE_TIMEOUT_ENV} {raw!r}, "
                    f"probe timeout disabled (pending measurement)")
        return None
    if val <= 0:
        log.warning(f"{_OPENCODE_STATE_PROBE_TIMEOUT_ENV}={val} must be positive, "
                    f"probe timeout disabled (pending measurement)")
        return None
    return val


def _probe_opencode_state_db() -> dict:
    out: dict = {}
    max_bytes = _opencode_state_probe_max_bytes()
    if max_bytes is None:
        log.debug(
            "opencode state probe skipped: "
            f"{_OPENCODE_STATE_PROBE_MAX_BYTES_ENV} unset "
            "(pending measurement, docs/issue-8330/pending-values.md)")
        return {"skipped": "unconfigured"}
    try:
        from src.domains.runtime.engine import opencode_state_maintenance as _oc
        db_path = _oc.opencode_db_path()
        backup_dir = _oc.backup_dir_default()
    except Exception as e:
        log.debug(f"opencode state probe path failed: {type(e).__name__}: {e}")
        return {}
    try:
        out["db_exists"] = os.path.isfile(db_path)
        out["db_bytes"] = int(os.path.getsize(db_path)) if out["db_exists"] else 0
    except OSError as e:
        out["db_exists"] = False
        out["db_bytes"] = 0
        out["error"] = _truncate_head(f"db probe failed: {e}", _engine_diag_error_limit())
    try:
        out["wal_bytes"] = int(os.path.getsize(db_path + "-wal"))
    except OSError as e:
        out["wal_bytes"] = 0
        log.debug(f"opencode state probe wal size failed: {type(e).__name__}: {e}")
    try:
        out["backup_exists"] = os.path.isdir(backup_dir)
    except OSError as e:
        out["backup_exists"] = False
        prev = str(out.get("error") or "")
        out["error"] = _truncate_head(
            (f"{prev} backup probe failed: {e}").strip(), _engine_diag_error_limit())
    if out.get("db_exists"):
        if int(out.get("db_bytes") or 0) > max_bytes:
            out["integrity"] = "skipped_large"
        else:
            try:
                from urllib.parse import quote
                import sqlite3
            except ImportError as e:
                out["probe_error"] = _truncate_head(
                    f"unavailable: {type(e).__name__}: {e}", _engine_diag_error_limit())
                return out
            try:
                timeout_val = _opencode_state_probe_timeout()
                connect_kwargs = {"uri": True}
                if timeout_val is not None:
                    connect_kwargs["timeout"] = timeout_val
                conn = sqlite3.connect(
                    f"file:{quote(db_path)}?mode=ro", **connect_kwargs)
                try:
                    conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                finally:
                    conn.close()
                out["integrity"] = "ok"
            except sqlite3.OperationalError as e:
                out["probe_error"] = _truncate_head(
                    f"unavailable: {type(e).__name__}: {e}", _engine_diag_error_limit())
            except sqlite3.DatabaseError as e:
                out["integrity"] = _truncate_head(
                    f"error: {type(e).__name__}: {e}", _engine_diag_error_limit())
            except OSError as e:
                out["probe_error"] = _truncate_head(
                    f"unavailable: {type(e).__name__}: {e}", _engine_diag_error_limit())
    return out


def _effective_signal_name(code: int, signal_name: str) -> str:
    if signal_name:
        return signal_name
    if code < 0:
        return signal_name_for_exit(code)
    if 128 < code <= 192:
        return signal_name_for_exit(-(code - 128))
    return ""


def _probe_corrupt(probe: dict) -> bool:
    return str(probe.get("integrity") or "").strip().lower().startswith("error")


def classify_engine_failure(*, exit_code, stderr="", errors="",
                            parsed_count=0, text_count=0,
                            state_db_probe=None, signal_name="",
                            has_output=None) -> dict:
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        code = 0
    stderr_text = str(stderr or "")
    errors_text = str(errors or "")
    probe = state_db_probe if isinstance(state_db_probe, dict) else {}
    signal_text = _effective_signal_name(code, str(signal_name or ""))
    model_output = int(parsed_count or 0) >= 1 or int(text_count or 0) > 0
    if code < 0:
        if signal_text in _ENGINE_CRASH_SIGNALS:
            return {"category": ENGINE_FAILURE_CATEGORY_ENGINE_CRASH,
                    "action": ENGINE_FAILURE_ACTION_REDISPATCH,
                    "reason": "crash_signal"}
        if not stderr_text.strip() and model_output:
            return {"category": ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY,
                    "action": ENGINE_FAILURE_ACTION_RETRY_ONCE,
                    "reason": "truncated_output"}
        return {"category": "", "action": "", "reason": ""}
    if _probe_corrupt(probe):
        return {"category": ENGINE_FAILURE_CATEGORY_ENGINE_CRASH,
                "action": ENGINE_FAILURE_ACTION_REDISPATCH,
                "reason": "state_db_corrupt"}
    if code > 0:
        if signal_text in _ENGINE_CRASH_SIGNALS:
            return {"category": ENGINE_FAILURE_CATEGORY_ENGINE_CRASH,
                    "action": ENGINE_FAILURE_ACTION_REDISPATCH,
                    "reason": "crash_signal"}
        if (code == 2 and not model_output
                and _ENGINE_PROMPT_PARAM_RE.search(f"{stderr_text}\n{errors_text}")):
            return {"category": ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR,
                    "action": ENGINE_FAILURE_ACTION_FAIL_FAST,
                    "reason": "prompt_param_error"}
        if not stderr_text.strip():
            if model_output:
                return {"category": ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY,
                        "action": ENGINE_FAILURE_ACTION_RETRY_ONCE,
                        "reason": "truncated_output"}
            return {"category": ENGINE_FAILURE_CATEGORY_ENGINE_CRASH,
                    "action": ENGINE_FAILURE_ACTION_REDISPATCH,
                    "reason": "no_output_crash"}
        return {"category": "", "action": "", "reason": ""}
    if has_output is not True and int(text_count or 0) == 0:
        return {"category": ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY,
                "action": ENGINE_FAILURE_ACTION_RETRY_ONCE,
                "reason": "empty_output"}
    return {"category": "", "action": "", "reason": ""}


def _engine_diag_fields(source, **overrides) -> dict:
    out = {}
    if isinstance(source, dict):
        for key in ("stdout_tail", "stderr_tail", "signal", "state_db_probe",
                    "recent_tool_call", "engine_failure_category",
                    "engine_failure_action"):
            if key in source:
                out[key] = source.get(key)
    out.update(overrides)
    return out


def engine_anomaly_record(*, message: str, backend_name: str, exit_code,
                          parsed_count=0, text_count=0, tool_count=0,
                          stdout_tail: str = "", termination_attr=None,
                          retry_attempt=None, retry_outcome: str = "",
                          side_effects: str = "", diagnostics=None,
                          error_class: str = "",
                          retriable: bool = False) -> dict:
    diag = diagnostics if isinstance(diagnostics, dict) else {}
    record = {
        "error_code": ENGINE_ANOMALY_ERROR_CODE,
        "message": message,
        "synthetic": True,
        "engine": backend_name,
        "exit_code": exit_code,
        "parsed_count": int(parsed_count or 0),
        "text_count": int(text_count or 0),
        "tool_count": int(tool_count or 0),
        "stdout_tail": _bound_diag_text(
            str(diag.get("stdout_tail") or ""),
            limit=_engine_diag_stdout_tail_limit(), tail=True),
        "stderr_tail": _bound_diag_text(
            str(diag.get("stderr_tail") or ""),
            limit=_engine_diag_tail_limit(), tail=True),
        "signal": str(diag.get("signal") or ""),
    }
    if isinstance(termination_attr, dict) and termination_attr:
        record["termination_signal"] = termination_attr.get("termination_signal") or ""
        record["termination_source"] = termination_attr.get("termination_source") or "unknown"
        record["recoverable"] = bool(termination_attr.get("recoverable"))
    state_db_probe = diag.get("state_db_probe")
    if isinstance(state_db_probe, dict) and state_db_probe:
        record["state_db_probe"] = state_db_probe
    recent_tool_call = diag.get("recent_tool_call")
    if isinstance(recent_tool_call, dict) and recent_tool_call:
        record["recent_tool_call"] = recent_tool_call
    engine_failure_category = str(diag.get("engine_failure_category") or "")
    if engine_failure_category:
        record["engine_failure_category"] = engine_failure_category
    engine_failure_action = str(diag.get("engine_failure_action") or "")
    if engine_failure_action:
        record["engine_failure_action"] = engine_failure_action
    if retry_attempt is not None:
        record["retry_attempt"] = int(retry_attempt)
    if retry_outcome:
        record["retry_outcome"] = retry_outcome
    if side_effects:
        record["side_effects"] = side_effects
    if error_class:
        record["error_class"] = error_class
    if retriable:
        record["retriable"] = True
    return _bound_diag_record(record)


def _merge_completion_counts(first: dict, retry: dict | None = None) -> tuple[int, int]:
    retry = retry or {}
    return (int(first.get("text_count") or 0) + int(retry.get("text_count") or 0),
            int(first.get("tool_count") or 0) + int(retry.get("tool_count") or 0))


def _side_effects_from_counts(text_count: int, tool_count: int) -> str:
    return "unknown" if (text_count > 0 or tool_count > 0) else "none"


def _run_once_passthrough(run_once, session_id: str):
    run_gen = run_once(session_id)
    done = None
    for evt_type, data in run_gen:
        if evt_type == "done":
            done = data
        else:
            yield (evt_type, data)
    return done


def _record_invalid_retry(target, first, *, backend_name: str, retry_outcome: str,
                          side_effects: str, retry: dict | None = None,
                          details: dict | None = None, text_count=None,
                          tool_count=None, retry_attempt=1) -> dict:
    if text_count is None:
        text_count = first.get("text_count") or 0
    if tool_count is None:
        tool_count = first.get("tool_count") or 0
    record = engine_anomaly_record(
        message=(f"{backend_name} invalid completion (exit=0, empty text)"
                 f" - auto-retry {retry_outcome}"
                 + (f", side_effects={side_effects}" if side_effects else "")),
        backend_name=backend_name, exit_code=first.get("exit_code"),
        parsed_count=first.get("parsed_count"),
        text_count=text_count, tool_count=tool_count,
        diagnostics={"stdout_tail": (first.get("stdout_tail")
                                     or first.get("text") or "")},
        retry_attempt=retry_attempt, retry_outcome=retry_outcome,
        side_effects=side_effects)
    if retry is not None:
        record["first_text_count"] = int(first.get("text_count") or 0)
        record["first_tool_count"] = int(first.get("tool_count") or 0)
        record["retry_text_count"] = int(retry.get("text_count") or 0)
        record["retry_tool_count"] = int(retry.get("tool_count") or 0)
        record["retry_exit_code"] = retry.get("exit_code")
    if details:
        record.update(details)
    target["diagnostics"] = list(target.get("diagnostics") or []) + [record]
    return record


def _finalize_atomcode_empty_completion(done: dict, first_invalid: dict, *,
                                        backend_name: str, label: str,
                                        retry_done: dict | None,
                                        retry_outcome: str, side_effects: str,
                                        text_total: int, tool_total: int) -> None:
    from src.domains.runtime.engine.provider_check import (
        extract_upstream_error_details)
    details = extract_upstream_error_details(
        " ".join(str(e) for e in (done.get("errors") or []))
        + " " + (done.get("stderr") or ""))
    if retry_outcome == "still_failed":
        done.setdefault("errors", [])
        log_msg = (f"{label}{backend_name} invalid completion retry failed "
                   f"(exit={done.get('exit_code')}, side_effects={side_effects})")
        log_kind = "atomcode_invalid_completion_retry_failed"
    else:
        msg = "AtomCode completed without a text response; session preserved"
        if details:
            msg += " (" + " ".join(
                f"{key}={val}" for key, val in sorted(details.items())) + ")"
        done["exit_code"] = 1
        done.setdefault("errors", [])
        if not any("AtomCode completed without a text response" in str(e)
                   for e in done["errors"]):
            done["errors"] = list(done["errors"]) + [msg]
        frame = {"message": msg,
                 "error_kind": FINISH_PROVIDER_EMPTY_RESPONSE,
                 "retriable": True}
        frame.update(details)
        done.setdefault("error_frames", [])
        done["error_frames"] = list(done["error_frames"]) + [frame]
        log_msg = (f"{label}{backend_name} invalid completion still empty after retry, "
                   f"marking terminal failure (side_effects={side_effects})")
        log_kind = "atomcode_invalid_completion_result"
    _record_invalid_retry(
        done, first_invalid, backend_name=backend_name,
        retry_outcome=retry_outcome, side_effects=side_effects,
        retry=retry_done, details=details,
        text_count=text_total, tool_count=tool_total,
        retry_attempt=(1 if retry_outcome != "no-retry" else None))
    log_engine_anomaly(log_msg, backend_name=backend_name,
                       exit_code=done.get("exit_code"), kind=log_kind)


def _cleanup_session_auth_file(cwd: str, auth_file: "str | None",
                               task_started_at: "float | None" = None,
                               task_env_file: "str | None" = None,
                               task_id: str = "") -> None:
    for _path in (auth_file, task_env_file):
        if not _path:
            continue
        if os.path.isdir(_path):
            log.debug("cleanup: skip non-file hook path %s (directory)", _path)
            continue
        try:
            os.unlink(_path)
        except FileNotFoundError:
            pass
        except OSError as _exc:
            log.warning("cleanup: failed to remove task file %s: %s", _path, _exc)
            audit_credential_file_event("cleanup_remove", source="cleanup",
                                        task_id=task_id, path=_path,
                                        result="failed", detail=type(_exc).__name__)
        else:
            audit_credential_file_event("cleanup_remove", source="cleanup",
                                        task_id=task_id, path=_path, result="ok")
        # ：shim 与凭据文件同 stem（<auth>.sh），随本任务文件一并收口。
        if _path.endswith(".tok"):
            _shim = _path[:-4] + ".sh"
            try:
                os.unlink(_shim)
            except FileNotFoundError:
                pass
            except OSError as _exc:
                log.warning("cleanup: failed to remove auth shim %s: %s", _shim, _exc)
                audit_credential_file_event("shim_remove", source="cleanup",
                                            task_id=task_id, path=_shim,
                                            result="failed",
                                            detail=type(_exc).__name__)
            else:
                audit_credential_file_event("shim_remove", source="cleanup",
                                            task_id=task_id, path=_shim,
                                            result="ok")
    if not cwd or not os.path.isdir(cwd):
        return
    import glob as _glob
    cutoff = (task_started_at if task_started_at is not None else time.time()) \
        - _SESSION_AUTH_FILE_STALE_SECONDS
    for _stale in _glob.glob(os.path.join(cwd, _SESSION_AUTH_FILE_GLOB)) + \
            _glob.glob(os.path.join(cwd, AUTH_SHIM_GLOB)) + \
            _glob.glob(os.path.join(cwd, ENV_FILE_GLOB)):
        try:
            if os.path.getmtime(_stale) >= cutoff:
                continue
        except FileNotFoundError:
            continue
        except OSError as _exc:
            log.warning("cleanup: failed to stat stale candidate %s: %s", _stale, _exc)
            audit_credential_file_event("stale_remove", source="cleanup",
                                        task_id=task_id, path=_stale,
                                        result="failed",
                                        detail=type(_exc).__name__)
            continue
        try:
            os.unlink(_stale)
        except FileNotFoundError:
            pass
        except OSError as _exc:
            log.warning("cleanup: failed to remove stale file %s: %s", _stale, _exc)
            audit_credential_file_event("stale_remove", source="cleanup",
                                        task_id=task_id, path=_stale,
                                        result="failed",
                                        detail=type(_exc).__name__)
        else:
            audit_credential_file_event("stale_remove", source="cleanup",
                                        task_id=task_id, path=_stale, result="ok")


def _call_prepare_env(prepare_env, env: dict, cwd: str,
                      task_env: "dict | None" = None):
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
    import sys, sysconfig
    exe_name = "hermes.exe" if os.name == "nt" else "hermes"
    candidates: list = []

    if venv_py and "/" in venv_py:
        candidates.append(
            os.path.join(os.path.dirname(os.path.abspath(venv_py)), exe_name)
        )

    if not sandbox_mode and sys.executable:
        candidates.append(os.path.join(os.path.dirname(sys.executable), exe_name))

    if not sandbox_mode:
        try:
            scripts_dir = sysconfig.get_path("scripts")
            if scripts_dir:
                candidates.append(os.path.join(scripts_dir, exe_name))
        except Exception:
            pass

    if not sandbox_mode:
        which = shutil.which("hermes")
        if which:
            candidates.append(which)

    for c in candidates:
        if sandbox_mode:
            if c:
                return c
        else:
            if c and os.path.isfile(c) and os.access(c, os.X_OK):
                return c

    return "hermes"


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

import threading as _threading
_active_procs: set[subprocess.Popen] = set()
_active_procs_lock = _threading.Lock()


_exec_scope = _threading.local()


def _close_proc_pipes(proc, label: str = "") -> None:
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
    return getattr(_exec_scope, "procs", None)


def _track_reader_threads(*threads: _threading.Thread):
    threads_set = getattr(_exec_scope, "reader_threads", None)
    if threads_set is not None:
        threads_set.update(t for t in threads if t is not None)


def _record_spawn_pgid(proc) -> "int | None":
    """Issue #5048：spawn 时记录进程组 id（此时 leader 必然存活，getpgid 不会 ESRCH）。"""
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return None
    pgid = None
    if hasattr(os, "getpgid"):
        try:
            pgid = os.getpgid(pid)
        except Exception:
            pgid = None
    if not isinstance(pgid, int) or pgid <= 1:
        pgid = pid
    return pgid


def _record_spawn_session(proc) -> None:
    """记录 spawn 时的 session id 与 leader 启动时刻；无 session 语义的平台不记录。"""
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 0 or not hasattr(os, "getsid"):
        return
    sid = None
    try:
        sid = os.getsid(pid)
    except Exception:
        sid = pid
    if not isinstance(sid, int) or sid <= 1:
        return
    proc._grape_sid = sid
    try:
        from src.domains.runtime.engine.os_adapter import _proc_start_ticks
        proc._grape_sid_birth = _proc_start_ticks(pid)
    except Exception:
        proc._grape_sid_birth = None
    _enable_child_subreaper()


def _track_proc(proc: subprocess.Popen, backend: str = "", cwd: str = ""):
    register_popen(proc)
    with _active_procs_lock:
        proc._grape_backend = backend
        proc._grape_cwd = os.path.normcase(os.path.realpath(cwd)) if cwd else ""
        proc._grape_pgid = _record_spawn_pgid(proc)
        _record_spawn_session(proc)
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
    release_popen(proc)


def _reap_and_close_proc(proc, label: str = "", grace_seconds: float | None = None) -> bool:
    if proc is None:
        return False
    if proc.poll() is None:
        _safe_terminate(proc, label, grace_seconds=grace_seconds)
    if proc.poll() is None:
        return False
    try:
        proc.wait(timeout=1)
    except Exception:
        pass
    _untrack_proc(proc)
    return True


def _close_exec_scope(prev_scope):
    procs = _scope_procs()
    reader_threads = getattr(_exec_scope, "reader_threads", None)
    _exec_scope.procs = prev_scope
    _exec_scope.reader_threads = None
    for proc in list(procs or ()):
        try:
            _terminate_proc(proc, "stream-scope", grace_seconds=_STREAM_SCOPE_GRACE_SECONDS)
        except Exception:
            pass
        try:
            _close_proc_pipes(proc)
        except Exception:
            pass
        with _active_procs_lock:
            _active_procs.discard(proc)
        release_popen(proc)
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
    key = os.path.normcase(os.path.realpath(cwd))
    with _active_procs_lock:
        return [proc for proc in _active_procs
                if getattr(proc, "_grape_backend", "") == backend
                and getattr(proc, "_grape_cwd", "") == key
                and proc.poll() is None]


def terminate_task_agents(backend: str, cwd: str) -> dict:
    totals = {"killed": 0, "escaped": 0, "failed": 0, "escalated": 0}
    for proc in active_task_processes(backend, cwd):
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


_STREAM_SCOPE_GRACE_SECONDS = 3
_CANCEL_GRACE_SECONDS = 3

def terminate_active_agents(grace_seconds: int = 5):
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
        release_popen(proc)
    if procs:
        log.info(f"terminate_active_agents: terminated {len(procs)} running agent subprocess(es)")
    try:
        from src.kernel.session_manager import db, db_lock
        from src.domains.runtime.event_store import update_event_complete
        import time as _time
        _now = _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime())
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT t.id, t.event_seq, t.runtime_id, "
                "COALESCE(ar.credential_id, 0) "
                "FROM agent_tasks t "
                "LEFT JOIN agent_runtimes ar ON ar.id = t.runtime_id "
                "WHERE t.status IN ('running','dispatched')"
            )
            stale_tasks = c.fetchall()
            _remote_pending = 0
            _failed_direct = 0
            for task_id, event_seq, runtime_id, cred_id in stale_tasks:
                if runtime_id and cred_id and cred_id > 0:
                    try:
                        _now_iso = _time.strftime("%Y-%m-%dT%H:%M:%S+00:00", _time.gmtime())
                        c.execute(
                            "UPDATE agent_tasks SET status='pending_self_report', "
                            "pending_since=? WHERE id=? AND status IN ('running','dispatched')",
                            (_now_iso, task_id)
                        )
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
                    c.execute(
                        "UPDATE agent_tasks SET status='failed', exit_code=-1, "
                        "completed_at=?, stream_ended=1, self_reported=1, errors=? "
                        "WHERE id=? AND status IN ('running','dispatched')",
                        (_now, _SHUTDOWN_TASK_REASON, task_id)
                    )
                    if int(c.rowcount or 0) <= 0:
                        log.info(f"terminate_active_agents: stale DIRECT task {task_id} "
                                 f"(seq={event_seq}) no longer running/dispatched, skip force-fail")
                        continue
                    _failed_direct += 1
                    if event_seq:
                        from src.domains.runtime.agents.failure_info import build_failure_info
                        update_event_complete(
                            event_seq, "failed", exit_code=-1,
                            completed_at=_now,
                            result=_SHUTDOWN_EVENT_REASON[:200],
                            failure_info=build_failure_info(
                                error_type="ServiceShutdown", phase="terminated",
                                message=_SHUTDOWN_EVENT_REASON, exit_code=-1))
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
            log.info(f"terminate_active_agents: shutdown sweep candidates={len(stale_tasks)} "
                     f"failed_direct={_failed_direct} pending_self_report={_remote_pending}")
            if _failed_direct:
                log.info(f"terminate_active_agents: marked {_failed_direct} stale task(s) as failed")
    except Exception as e:
        log.warning(f"terminate_active_agents: stale task cleanup failed: {e}")



def register_backend(name: str, backend: AgentBackend):
    _BACKENDS[name] = backend
    log.info(f"Backend registered: {name} -> {backend.__class__.__name__}")


def get_backend(name: str) -> AgentBackend:
    if name not in _BACKENDS:
        raise KeyError(
            f"unknown agent backend: {name!r}; registered backends: "
            f"{sorted(_BACKENDS.keys())}"
        )
    return _BACKENDS[name]


def get_backend_or_none(name: str | None = "") -> AgentBackend | None:
    if not name:
        return None
    return _BACKENDS.get(name)


_LOCAL_DISCOVERY_BYPASS = contextvars.ContextVar(
    "local_engine_discovery_bypass", default=False)


@contextlib.contextmanager
def local_discovery_bypass():
    token = _LOCAL_DISCOVERY_BYPASS.set(True)
    try:
        yield
    finally:
        _LOCAL_DISCOVERY_BYPASS.reset(token)


def discover_backends() -> list[dict]:
    """Discover local agent engines; wrapped with A13 span/profile.

    Issue #6651: excluded engines are skipped before any candidate/capability
    probe runs, so an excluded CLI never spawns.
    """
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("runtime.engine.discover", {"entry": "discover"}), \
            feature_profile({"feature": "runtime.engine", "operation": "discover"}):
        return _discover_backends_impl()


def _discover_backends_impl() -> list[dict]:
    if not _LOCAL_DISCOVERY_BYPASS.get():
        from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
        if disable_recognize_local_engine():
            return []
    from src.domains.runtime.engine.os_adapter import find_cli_candidates
    from src.domains.runtime.engine.descriptor import get_registry
    from src.domains.runtime.engine.engine_exclude import is_engine_excluded
    known = get_registry().discover_map()
    results = []
    for name, info in known.items():
        if is_engine_excluded(name, entry="discover"):
            continue
        candidates = find_cli_candidates(info["cli"])
        cli_path = candidates[0] if candidates else ""
        installed = bool(cli_path)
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
    if not text:
        return text if text else ""
    from src.domains.runtime.agents.sandbox.redact import RedactEngine
    if not tokens:
        return RedactEngine().redact(str(text)).text
    engine = RedactEngine(secret_values=tokens)
    result = engine.redact(str(text)).text
    engine.clear()
    return result


def _redact_progress_snapshot(snapshot, tokens):
    """Issue #7639：progress_snapshot 的字符串字段可能携带原始文本中的 token，
    需逐字段脱敏；非 dict 或无匹配字段时原样返回。"""
    if not isinstance(snapshot, dict):
        return snapshot
    _snap = dict(snapshot)
    for _k in ("last_step", "last_text", "summary"):
        if _k in _snap:
            _snap[_k] = _redact(_snap.get(_k, ""), tokens)
    return _snap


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
    if not prompt or prompt not in text:
        return text
    return text.replace(prompt, f"<prompt {len(prompt)} chars: {prompt[:PROMPT_EVIDENCE_HEAD_CHARS]!r}>")


def _argv_evidence(cmd, prompt: str, tokens) -> str:
    parts = [_mask_prompt_arg(str(arg), prompt) for arg in (cmd or [])]
    evidence = _redact(" ".join(parts), tokens)
    return (evidence if len(evidence) <= ARGV_EVIDENCE_MAX_CHARS
            else evidence[:ARGV_EVIDENCE_MAX_CHARS] + "…")


def _done_evidence(done_errors, identity_errors) -> dict:
    done = [str(e) for e in (done_errors or []) if str(e or "").strip()]
    ident = [str(e) for e in (identity_errors or []) if str(e or "").strip()]
    return {
        "errors": done + ident,
        "error_frames": [{"message": e} for e in done],
        "diagnostics": [{"message": e, "synthetic": True} for e in ident],
    }


def _pgid_member_ids(pgid: int):
    if not pgid or pgid <= 1:
        return set()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return None
    out: set = set()
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == os.getpid():
            continue
        try:
            if os.getpgid(pid) != pgid:
                continue
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
                raw = f.read()
        except OSError:
            continue
        parts = raw.rsplit(") ", 1)[-1].split(" ")
        state = parts[0] if parts else ""
        if state in ("Z", "X", "x"):
            continue
        start = parts[19] if len(parts) > 19 else ""
        out.add((pid, start))
    return out


_PR_SET_CHILD_SUBREAPER = 36
_subreaper_enabled = None


def _enable_child_subreaper() -> bool:
    """按 GRAPE_AGENT_CHILD_SUBREAPER 开关启用 Linux child subreaper，可重复调用。"""
    global _subreaper_enabled
    if _subreaper_enabled is not None:
        return _subreaper_enabled
    _subreaper_enabled = False
    flag = str(os.environ.get("GRAPE_AGENT_CHILD_SUBREAPER", "")).strip().lower()
    if flag not in ("1", "true", "yes", "on"):
        return _subreaper_enabled
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_CHILD_SUBREAPER) failed")
        _subreaper_enabled = True
        log.info("child subreaper enabled; orphaned grandchildren reparent to this worker")
    except Exception as e:
        log.warning(f"PR_SET_CHILD_SUBREAPER unavailable, stray zombies stay with init: {e}")
    return _subreaper_enabled


def _proc_sid(proc) -> "int | None":
    """取 spawn 时记录的 session id；缺失且 leader 仍存活时回退 os.getsid。"""
    sid = getattr(proc, "_grape_sid", None)
    if isinstance(sid, int) and sid > 0:
        return sid
    if hasattr(os, "getsid"):
        try:
            if proc.poll() is None:
                return os.getsid(proc.pid)
        except Exception:
            return None
    return None


def _reap_killed_child(pid: int) -> None:
    for _ in range(20):
        try:
            reaped, _status = os.waitpid(pid, os.WNOHANG)
        except Exception:
            return
        if reaped == pid:
            return
        time.sleep(0.01)


def _kill_session_leftovers(sid, label: str = "", exclude_pids=(),
                            sid_birth=None) -> int:
    """SIGKILL 同 session 的存活进程；拒绝 worker 自身 session 与已复用的 session id。"""
    if not isinstance(sid, int) or sid <= 0:
        return 0
    if not hasattr(os, "killpg") or not os.path.isdir("/proc"):
        return 0
    try:
        if sid == os.getsid(0):
            log.warning(f"{label} session sweep refused: sid {sid} is worker's own session")
            return 0
    except Exception:
        return 0
    from src.domains.runtime.engine.os_adapter import (
        _proc_start_ticks, iter_proc_pids, proc_session)
    uid = os.getuid() if hasattr(os, "getuid") else None
    started_at = _proc_start_ticks(sid)
    if isinstance(sid_birth, int) and sid_birth >= 0:
        if started_at is not None and started_at != sid_birth:
            if proc_session(sid) == sid:
                log.info(f"{label} session sweep refused: sid={sid} leader start changed (reused)")
                return 0
            started_at = None
        birth = sid_birth
    else:
        birth = started_at
    excluded = {os.getpid(), *(pid for pid in exclude_pids
                               if isinstance(pid, int) and pid > 0)}
    killed = 0
    for pid in iter_proc_pids():
        if pid in excluded or proc_session(pid) != sid:
            continue
        if uid is not None:
            try:
                if os.stat(f"/proc/{pid}").st_uid != uid:
                    continue
            except OSError:
                continue
        start = _proc_start_ticks(pid)
        if start is None or (birth is not None and start < birth):
            continue
        if not _pid_alive(pid):
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
            log.info(f"{label} killed stray session process pid={pid} sid={sid}")
        except ProcessLookupError:
            pass
        except Exception as e:
            log.debug(f"{label} session sweep skip pid={pid}: {e}")
            continue
        _reap_killed_child(pid)
    if killed:
        log.info(f"{label} session sweep killed {killed} stray process(es) sid={sid}")
    return killed


def active_proc_pids() -> list:
    with _active_procs_lock:
        out = []
        for proc in _active_procs:
            try:
                if proc.poll() is None:
                    out.append(proc.pid)
            except Exception:
                continue
        return out


def _terminate_proc(proc, label: str = "", grace_seconds: float | None = None) -> dict:
    """终止 agent 进程树（Issue #5048 必达回收语义）。

    流程（POSIX）：killpg(SIGTERM) 整组（leader 存活与否都发）→ 宽限
    ≤ grace_seconds → 无条件 killpg(SIGKILL) → killpg(pgid, 0) 复核清空，
    再按 spawn 记录的 session id SIGKILL 同 session 的逃逸进程。
    Windows 使用 taskkill /T /F 终止整个进程树（语义保持不变，含 leader 已退出的早退）。
    """
    facts = {"killed": [], "escaped": [], "failed": [], "escalated": False}
    from src.domains.runtime.engine.os_adapter import (
        TERM_GRACE_SECONDS, _proc_start_ticks, is_windows, kill_process_tree)
    if grace_seconds is None:
        grace_seconds = TERM_GRACE_SECONDS
    if is_windows():
        if proc.poll() is not None:
            return facts
        if not kill_process_tree(proc.pid, force=True) and proc.poll() is None:
            raise RuntimeError(f"{label}: failed to terminate process tree pid={proc.pid}")
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            log.warning(f"{label} process tree pid={proc.pid} still alive 5s after taskkill")
        facts["killed"] = [proc.pid]
        return facts
    pgid = getattr(proc, "_grape_pgid", None)
    recorded = isinstance(pgid, int) and pgid > 1
    leader_alive = proc.poll() is None
    sid = _proc_sid(proc)
    sid_birth = getattr(proc, "_grape_sid_birth", None)
    if not isinstance(sid_birth, int) and sid is not None and leader_alive and sid == proc.pid:
        sid_birth = _proc_start_ticks(proc.pid)
    if not recorded:
        pgid = None
        if hasattr(os, "getpgid") and leader_alive:
            try:
                pgid = os.getpgid(proc.pid)
            except Exception:
                pgid = None
        if isinstance(pgid, int) and pgid > 1:
            recorded = True
    my_pgid = os.getpgrp() if hasattr(os, "getpgrp") else None
    group_ok = recorded and pgid != my_pgid
    initial_ids = _pgid_member_ids(pgid) if group_ok else set()

    def _kill_group(sig, stage: str) -> str:
        if not group_ok:
            return "denied"
        try:
            os.killpg(pgid, sig)
            return "sent"
        except ProcessLookupError:
            return "gone"
        except PermissionError as _pe:
            log.warning(f"{label} killpg(pgid={pgid}, {stage}) permission denied: {_pe}; "
                        f"falling back to proc-level signal")
            return "denied"
        except OSError as _oe:
            log.warning(f"{label} killpg(pgid={pgid}, {stage}) failed: {_oe}; "
                        f"falling back to proc-level signal")
            return "denied"

    def _group_alive() -> bool:
        if not group_ok:
            return False
        try:
            os.killpg(pgid, 0)
            return True
        except Exception:
            return False

    term_state = _kill_group(signal.SIGTERM, "SIGTERM")
    if term_state == "denied":
        try:
            proc.terminate()
        except Exception:
            pass
    elif term_state == "gone" and leader_alive:
        try:
            proc.terminate()
        except Exception:
            pass
    if term_state == "sent":
        facts["killed"].append(proc.pid)
        if group_ok:
            deadline = time.monotonic() + float(grace_seconds)
            delay = 0.05
            while True:
                ids = _pgid_member_ids(pgid)
                alive = _group_alive() if ids is None else bool(ids)
                if not alive:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if leader_alive:
                    try:
                        proc.poll()
                    except Exception:
                        pass
                time.sleep(min(delay, remaining))
                delay = min(delay * 2, 0.5)
        elif leader_alive:
            try:
                proc.wait(timeout=grace_seconds)
            except Exception:
                pass
    if group_ok and term_state != "denied":
        current_ids = _pgid_member_ids(pgid)
        if current_ids is not None and not current_ids:
            kill_state = "gone"
        elif current_ids is not None and initial_ids and not (current_ids & initial_ids):
            kill_state = "reused"
            log.warning(f"{label} skip group SIGKILL: pgid={pgid} reused by new group "
                        f"ids={sorted(current_ids)[:5]}")
        elif current_ids is None and not _group_alive():
            kill_state = "gone"
        else:
            kill_state = _kill_group(signal.SIGKILL, "SIGKILL")
    else:
        kill_state = _kill_group(signal.SIGKILL, "SIGKILL")
    if kill_state == "denied":
        try:
            proc.kill()
        except Exception:
            pass
    if kill_state == "sent":
        facts["escalated"] = True
        if proc.pid not in facts["killed"]:
            facts["killed"].append(proc.pid)
    if group_ok and _group_alive():
        log.warning(f"{label} process group pgid={pgid} still has live members "
                    f"after SIGKILL (unreapable members or pgid reuse)")
    if sid is not None:
        try:
            _kill_session_leftovers(sid, label, exclude_pids=(proc.pid,),
                                    sid_birth=sid_birth)
        except Exception as e:
            log.warning(f"{label} session sweep failed: {e}")
    if leader_alive:
        try:
            proc.wait(timeout=5)
        except Exception:
            log.warning(f"{label} process pid={proc.pid} still alive 5s after group kill")
    if kill_state == "sent":
        log.warning(f"{label} force killed (SIGKILL) after grace {grace_seconds}s "
                    f"(pgid={pgid})")
    else:
        log.info(f"{label} terminated gracefully (SIGTERM, pgid={pgid})")
    return facts


def _safe_terminate(proc, label: str = "", grace_seconds: float | None = None) -> bool:
    try:
        _terminate_proc(proc, label, grace_seconds=grace_seconds)
        return True
    except Exception as _te:
        log.warning(f"{label} terminate failed: {_te}")
        return False


def _proc_rss_bytes(pid: int) -> int:
    """读 /proc/<pid>/status 的 VmRSS（字节）；不可读返回 0。"""
    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
                    return 0
    except Exception:
        return 0
    return 0


def _norm_cwd_key(cwd: str) -> str:
    """归一 cwd：realpath + normcase（沙箱/软链统一形态，Issue #5048 风险表）。"""
    try:
        return os.path.normcase(os.path.realpath(cwd))
    except Exception:
        return os.path.normcase(cwd)


def _pid_alive(pid) -> bool:
    """pid 是否仍存活（判不了按存活处理：宁可漏报，不制造误报）。

    僵尸（Z/X/x）算死——崩溃 worker 的进程等待收尸时不应继续视作存活。
    生产（活跃工位登记校验）与 tests/runtime/issue5048_helpers.py 共用本实现。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return True
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
            state = f.read().rsplit(") ", 1)[-1].split(" ", 1)[0]
        return state not in ("Z", "X", "x")
    except Exception:
        return True


def _wait_group_gone(pgid: int, deadline: float, step: float = 0.1) -> bool:
    """退避步进轮询进程组是否清空（killpg(pgid, 0) → ESRCH）。

    返回 True=组已清空；False=到点仍存活或信号异常（EPERM 等——按存活处理，
    交由调用方升级 SIGKILL）。_terminate_proc 宽限与 sweep 宽限共用
    （QA 复审 Standards：两处重复轮询收敛为一个 helper）。
    """
    delay = min(step, 0.02)
    while True:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, step)








_ACTIVE_MARKER_SUBDIR = ".grape-active-tasks"

# ── ：引擎协议失败证据与运行时健康 ──
# 零输出瞬退（exit!=0、parsed=0、stderr 空、短耗时）与有帧无终态是两种可处置动作；
# 同 runtime 窗口内连续命中零输出形态 → runtime_health=degraded 并告警。
_RUNTIME_HEALTH_LOCK = threading.Lock()
_RUNTIME_ZERO_OUTPUT_HITS: dict[str, list[float]] = {}
_RUNTIME_HEALTH_WINDOW_DEFAULT = 600.0
_RUNTIME_HEALTH_THRESHOLD_DEFAULT = 3


def _env_float(name: str, default: float) -> float:
    """可选浮点环境变量：缺省/非法回退默认值并告警（不阻断模块导入）。

    与 ``failure_info._env_int`` 同款兜底：运维把窗口写成 ``10m`` 之类时只回退默认，
    绝不因 ValueError/TypeError 打断 ``executor`` 模块导入（否则进程内全部 agent 执行不可用）。
    """
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        log.warning("invalid %s %r, fallback to %s", name, raw, default)
        return default
    if value <= 0:
        log.warning("non-positive %s %r, fallback to %s", name, raw, default)
        return default
    return value


def _env_int(name: str, default: int) -> int:
    """可选整数环境变量：缺省/非法回退默认值并告警（不阻断模块导入）。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        log.warning("invalid %s %r, fallback to %d", name, raw, default)
        return default


_RUNTIME_HEALTH_WINDOW_SEC = _env_float(
    "GRAPE_RUNTIME_ZERO_OUTPUT_WINDOW", _RUNTIME_HEALTH_WINDOW_DEFAULT)
_RUNTIME_HEALTH_THRESHOLD = max(
    1, _env_int("GRAPE_RUNTIME_ZERO_OUTPUT_THRESHOLD", _RUNTIME_HEALTH_THRESHOLD_DEFAULT))
_ATOMCODE_VERSION_CACHE: dict[str, str] = {}
# Vendor CLI behavior: ``atomcode --version`` is a local version probe; measured sub-second
# on target hosts, 3s cap bounds worst-case startup without blocking task execution.
_ATOMCODE_VERSION_PROBE_TIMEOUT_SEC = 3

# 复审 F3（REQ-C2/C3）：degraded 只写不读 → 补 Prometheus 指标（ probe 先例）
# 供 /metrics 与告警规则消费。worker 包闭包内无 prometheus_client/insight → 首次命中时
# 惰性构造；仅 import/registry 不可用时永久降级为 None（不阻断执行），并发首调由锁保护。
_RUNTIME_ZERO_OUTPUT_DEGRADED_ANCHOR = "_grape_runtime_zero_output_degraded_total"
_runtime_zero_output_degraded_total = None
_runtime_zero_output_degraded_unavailable = False
_RUNTIME_ZERO_OUTPUT_DEGRADED_LOCK = threading.Lock()
_DEGRADED_COUNTER_NAMES = (
    "grape_runtime_zero_output_degraded_total",
    "grape_runtime_zero_output_degraded",
)


def _find_existing_degraded_counter(_reg):
    """复用 registry 中已有的同名 Counter（并发首调/重复注册场景）。"""
    for _name in (_RUNTIME_ZERO_OUTPUT_DEGRADED_ANCHOR,) + _DEGRADED_COUNTER_NAMES:
        _got = getattr(_reg, _name, None)
        if _got is not None:
            return _got
    _mapping = getattr(_reg, "_names_to_collectors", None)
    if isinstance(_mapping, dict):
        for _name in _DEGRADED_COUNTER_NAMES:
            _got = _mapping.get(_name)
            if _got is not None:
                return _got
    _collectors = getattr(_reg, "_collector_to_names", None)
    if isinstance(_collectors, dict):
        for _collector, _names in _collectors.items():
            if any(n in _DEGRADED_COUNTER_NAMES for n in (_names or ())):
                return _collector
    return None


def _degraded_metric():
    global _runtime_zero_output_degraded_total, _runtime_zero_output_degraded_unavailable
    with _RUNTIME_ZERO_OUTPUT_DEGRADED_LOCK:
        if _runtime_zero_output_degraded_total is not None or _runtime_zero_output_degraded_unavailable:
            return _runtime_zero_output_degraded_total
        try:
            from src.domains.insight import public as _obs_public
            _reg = _obs_public.prometheus_registry()
            from prometheus_client import Counter
        except Exception as _e:  # noqa: BLE001 - worker 闭包无 prometheus/insight
            _runtime_zero_output_degraded_unavailable = True
            _runtime_zero_output_degraded_total = None
            log.warning(
                f"runtime zero-output degraded metric unavailable: {type(_e).__name__}: {_e}")
            return None
        _existing = _find_existing_degraded_counter(_reg)
        if _existing is not None:
            _runtime_zero_output_degraded_total = _existing
            return _existing
        try:
            _counter = Counter(
                "grape_runtime_zero_output_degraded_total",
                "Runtime zero-output transient exits per runtime identity within the health window "
                "(issue #5362); a window reaching the threshold marks runtime_health=degraded.",
                ["runtime"], registry=_reg)
        except ValueError as _dup_e:
            _existing = _find_existing_degraded_counter(_reg)
            if _existing is not None:
                _runtime_zero_output_degraded_total = _existing
                return _existing
            log.warning(
                f"runtime zero-output degraded metric duplicate registration: {type(_dup_e).__name__}")
            return None
        except Exception as _e:  # noqa: BLE001 - 指标构造失败不阻断执行，也非永久不可用
            log.warning(
                f"runtime zero-output degraded metric build failed: {type(_e).__name__}")
            return None
        try:
            setattr(_reg, _RUNTIME_ZERO_OUTPUT_DEGRADED_ANCHOR, _counter)
        except Exception as _anchor_e:  # noqa: BLE001 - 只读 registry 时退化为原行为
            log.debug(f"obs counter anchor unavailable: {type(_anchor_e).__name__}: {_anchor_e}")
        _runtime_zero_output_degraded_total = _counter
        return _runtime_zero_output_degraded_total


def _runtime_health_key(env: dict | None = None) -> str:
    """健康窗口身份键：``engine_host()``（GRAPE_HOSTNAME 优先）+ ``GRAPE_RUNTIME_ID``（同源判据）。

    Issue  复审 F2（REQ-D14/C1）：身份必须复用 ``src/kernel/host_identity.engine_host()``
    （容器/Pod 重建后 GRAPE_HOSTNAME 保持不变），不得自建 HOSTNAME/uname 回退链；同 host 上
    多 runtime 并跑时必须靠平台运行态身份 ``GRAPE_RUNTIME_ID`` 区分计数。两来源均为
    「任务 env 优先、进程 env 同源兜底」，不读非同一来源的第三套 host 判据。
    """
    e = env if isinstance(env, dict) else {}
    rid = str(e.get("GRAPE_RUNTIME_ID") or os.environ.get("GRAPE_RUNTIME_ID") or "").strip()
    host = str(e.get("GRAPE_HOSTNAME") or "").strip() or engine_host()
    host = host or "unknown"
    return f"{host}:{rid}" if rid else host


def reset_runtime_health_state() -> None:
    """清空窗口计数（测试隔离；生产不调用）。"""
    with _RUNTIME_HEALTH_LOCK:
        _RUNTIME_ZERO_OUTPUT_HITS.clear()


def runtime_health_snapshot(now: float | None = None) -> dict:
    """当前窗口内各 runtime 的零输出命中数（可查询面；只读，不改变状态）。

    Issue  复审 F3（REQ-C2）：degraded 此前只剩一条 ``log.warning``，进程内亦无可查询
    入口；本函数让运维/巡检可直接读取窗口态，与 ``grape_runtime_zero_output_degraded_total``
    指标（跨进程汇总）互补。
    """
    ts = float(now if now is not None else time.time())
    runtimes: dict[str, dict] = {}
    with _RUNTIME_HEALTH_LOCK:
        for key, hits in list(_RUNTIME_ZERO_OUTPUT_HITS.items()):
            live = [t for t in hits if ts - t < _RUNTIME_HEALTH_WINDOW_SEC]
            if not live:
                continue
            runtimes[key] = {
                "zero_output_hits": len(live),
                "runtime_health": ("degraded" if len(live) >= _RUNTIME_HEALTH_THRESHOLD
                                   else "normal"),
            }
    return {
        "window_sec": int(_RUNTIME_HEALTH_WINDOW_SEC),
        "threshold": _RUNTIME_HEALTH_THRESHOLD,
        "runtimes": runtimes,
    }


def record_runtime_zero_output(env: dict | None = None,
                               now: float | None = None) -> dict:
    """登记一次零输出瞬退，返回窗口内命中次数与健康标记。

    Issue ：同一 runtime 在 10 分钟内累计 3 次命中 → ``runtime_health=degraded``
    并写告警日志。每次命中都会登记（即使受控重试成功），因为瞬退本身是运行时
    不稳定的信号，需要可见。
    """
    key = _runtime_health_key(env)
    ts = float(now if now is not None else time.time())
    with _RUNTIME_HEALTH_LOCK:
        for _stale_key in list(_RUNTIME_ZERO_OUTPUT_HITS):
            if _stale_key == key:
                continue
            if not any(ts - t < _RUNTIME_HEALTH_WINDOW_SEC
                       for t in _RUNTIME_ZERO_OUTPUT_HITS.get(_stale_key, [])):
                _RUNTIME_ZERO_OUTPUT_HITS.pop(_stale_key, None)
        hits = [t for t in _RUNTIME_ZERO_OUTPUT_HITS.get(key, [])
                if ts - t < _RUNTIME_HEALTH_WINDOW_SEC]
        hits.append(ts)
        _RUNTIME_ZERO_OUTPUT_HITS[key] = hits
        count = len(hits)
    degraded = count >= _RUNTIME_HEALTH_THRESHOLD
    if degraded:
        log.warning(
            f"runtime health degraded: runtime={key} zero-output exits={count}"
            f" within {_RUNTIME_HEALTH_WINDOW_SEC:.0f}s"
            f" (threshold={_RUNTIME_HEALTH_THRESHOLD})")
        _metric = _degraded_metric()
        if _metric is not None:
            try:
                _metric.labels(runtime=key).inc()
            except Exception as _me:  # noqa: BLE001 - 指标失败不阻断执行
                log.debug(f"runtime zero-output degraded metric bump failed: {_me}")
    return {
        "runtime": key,
        "zero_output_hits": count,
        "window_sec": int(_RUNTIME_HEALTH_WINDOW_SEC),
        "runtime_health": "degraded" if degraded else "normal",
    }


def _atomcode_cli_version(env: dict | None = None, binary: str = "atomcode") -> str:
    """采集 atomcode CLI 版本（失败路径尽力而为，不阻断执行）。"""
    env = env or {}
    explicit = (env.get("ATOMCODE_VERSION") or env.get("ATOMCODE_CLI_VERSION")
                or os.environ.get("ATOMCODE_VERSION") or "")
    if explicit:
        return str(explicit)[:120]
    if env.get("ATOMCODE_TEST_MODE") or os.environ.get("ATOMCODE_TEST_MODE"):
        return ""
    cache_key = str(binary or "")
    if cache_key in _ATOMCODE_VERSION_CACHE:
        return _ATOMCODE_VERSION_CACHE[cache_key]
    version = ""
    try:
        proc = subprocess.run(
            [binary, "--version"], capture_output=True, text=True,
            timeout=_ATOMCODE_VERSION_PROBE_TIMEOUT_SEC,
            stdin=subprocess.DEVNULL)
        if proc.returncode == 0:
            version = (proc.stdout or proc.stderr or "").strip().splitlines()[0][:120]
    except Exception:  # noqa: BLE001 - 版本采集失败只留空
        version = ""
    _ATOMCODE_VERSION_CACHE[cache_key] = version
    return version


def _classify_atomcode_failure(*, exit_code, parsed_count: int,
                               terminal_seen: bool) -> tuple[str, str]:
    """按退出码/解析帧数/终态标记判定引擎协议失败面；非失败返回 ('','')."""
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        code = -1
    if code == 0 or terminal_seen:
        return "", ""
    if parsed_count <= 0:
        return "ENGINE_EXITED_NO_OUTPUT", "EngineProtocolError"
    return "ENGINE_NO_TERMINAL_EVENT", "EngineProtocolError"


def _redact_failure_text(value, tokens, *, field: str) -> str:
    """Fail-closed 脱敏：脱敏异常时绝不回退未脱敏明文。"""
    try:
        return _redact(value, tokens)
    except Exception as _e:  # noqa: BLE001 - 脱敏失败返回占位符
        log.warning(
            f"failure evidence redaction failed for {field}: {type(_e).__name__}")
        return "[REDACTED]"


def _build_failure_evidence(*, exit_code, duration_ms, reader_total: int,
                            parsed_count: int, stderr_output: str,
                            log_tail: list, launch_args, tokens,
                            terminal_seen: bool, atomcode_version: str = "",
                            attempt: int = 1, error_code: str = "",
                            runtime_health: str = "") -> dict:
    """构造退出证据包（stderr/JSONL 尾采、计数、耗时、脱敏启动参数等）。

    文本统一走 ``_redact``（脱敏 token），JSONL 尾采复用既有的末 50 行/4KB 环形
    缓冲；该函数无条件采集，不再依赖「stderr 为空」这一单一触发条件。
    脱敏异常时 fail-closed 返回占位符，绝不把未脱敏明文写入 failure_info。
    """
    stderr_text = _redact_failure_text(
        stderr_output or "", tokens, field="stderr_tail")
    jsonl_tail = "\n".join(list(log_tail or [])[-_LOG_TAIL_MAX_LINES:])
    jsonl_tail = _redact_failure_text(
        jsonl_tail[:_LOG_TAIL_MAX_BYTES], tokens, field="jsonl_tail")
    launch = _redact_failure_text(
        " ".join(str(a) for a in (launch_args or [])), tokens, field="launch_args")
    return {
        "exit_code": exit_code,
        "duration_ms": int(duration_ms),
        "reader_total": int(reader_total),
        "parsed_count": int(parsed_count),
        "stderr_bytes": len(str(stderr_output or "").encode("utf-8")),
        "terminal_seen": bool(terminal_seen),
        "attempt": int(attempt),
        "stderr_tail": stderr_text,
        "jsonl_tail": jsonl_tail,
        "launch_args": launch[:2048],
        "atomcode_version": atomcode_version,
        "error_code": error_code,
        "runtime_health": runtime_health,
    }





def _active_marker_dir() -> "str | None":
    """活跃工位登记目录（WORKSPACE_DIR/<.grape-active-tasks>）；取不到返回 None。"""
    try:
        from src.kernel.config import WORKSPACE_DIR
    except Exception:
        return None
    if not WORKSPACE_DIR:
        return None
    return os.path.join(WORKSPACE_DIR, _ACTIVE_MARKER_SUBDIR)


def _marker_name(task_id: str) -> str:
    """登记文件名：task_id 清洗（只留字母数字 . _ -）+ 截断，防路径穿越。"""
    import re as _re
    safe = _re.sub(r"[^\w.-]", "_", str(task_id))[:120]
    return f"{safe or 'task'}.json"


def note_task_active(task_id: str, cwd: str) -> None:
    """登记活跃任务工位（任务开始调用；QA 复审 Spec#1）。

    登记内容 {task_id, pid, cwd}——pid 仍存活期间，该 cwd 子树受跨 worker 活跃
    护栏保护（_orphan_candidates 读取）。写入失败只告警，绝不影响任务执行。
    """
    if not task_id or not cwd:
        return
    d = _active_marker_dir()
    if not d:
        return
    try:
        os.makedirs(d, exist_ok=True)
        payload = json.dumps(
            {"task_id": str(task_id), "pid": os.getpid(),
             "cwd": str(cwd), "ts": time.time()})
        final = os.path.join(d, _marker_name(task_id))
        tmp = f"{final}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, final)
    except OSError as e:
        log.warning(f"note_task_active({task_id}) failed: {e}")


def note_task_done(task_id: str) -> None:
    """注销活跃任务工位（任务终态收尾调用；幂等，缺失即 no-op）。"""
    if not task_id:
        return
    d = _active_marker_dir()
    if not d:
        return
    try:
        os.unlink(os.path.join(d, _marker_name(task_id)))
    except OSError:
        pass


def _marker_active_cwds() -> list:
    """扫描活跃工位登记，返回 pid 仍存活的任务 cwd 列表（顺带清理陈旧登记）。

    崩溃 worker 的登记（pid 已死/僵尸）就地剪除；坏 JSON 同样按陈旧清理。
    """
    d = _active_marker_dir()
    if not d or not os.path.isdir(d):
        return []
    out = []
    try:
        names = os.listdir(d)
    except OSError:
        return []
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(d, name)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            pid = int(data.get("pid") or 0)
            cwd = str(data.get("cwd") or "")
        except Exception:
            pid, cwd = 0, ""
        if pid > 0 and cwd and _pid_alive(pid):
            out.append(cwd)
            continue
        try:
            os.unlink(path)
        except OSError:
            pass
    return out


def _orphan_candidates(workspace_root: str, active_cwds=None):
    """扫描 workspace 根下同 uid 的残留进程候选（只读，不杀）。

    返回 (targets, skipped)：targets={pgid: [{pid, rss_bytes, cwd}]}（同 pgid
    去重、整组处置），skipped=被活跃护栏排除的进程数（供 skip_active 计数）。
    """
    from src.domains.runtime.engine.os_adapter import is_windows
    if not workspace_root or is_windows() or not os.path.isdir("/proc"):
        return {}, 0
    root = _norm_cwd_key(workspace_root)
    if not root:
        return {}, 0
    my_pid = os.getpid()
    my_pgid = os.getpgrp() if hasattr(os, "getpgrp") else None
    uid = os.getuid() if hasattr(os, "getuid") else None

    active_pids: set = set()
    active_pgids: set = set()
    with _active_procs_lock:
        for proc in list(_active_procs):
            _pid = getattr(proc, "pid", None)
            if not isinstance(_pid, int) or _pid <= 0:
                continue
            try:
                if proc.poll() is not None:
                    continue
            except Exception:
                continue
            active_pids.add(_pid)
            active_pgids.add(getattr(proc, "_grape_pgid", None) or _pid)
    active_pids.add(my_pid)
    if my_pgid:
        active_pgids.add(my_pgid)
    active_cwd_norms = {_norm_cwd_key(c) for c in (active_cwds or ()) if c}




    for _mcwd in _marker_active_cwds():
        _mn = _norm_cwd_key(_mcwd)
        if _mn and _mn != root:
            active_cwd_norms.add(_mn)

    targets: dict = {}
    skipped = 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return {}, 0
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue
        if uid is not None:
            try:
                if os.stat(f"/proc/{pid}").st_uid != uid:
                    continue
            except OSError:
                continue
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            continue

        if cwd.endswith(" (deleted)"):
            cwd = cwd[: -len(" (deleted)")]
        cwd_norm = _norm_cwd_key(cwd)
        if cwd_norm != root and not cwd_norm.startswith(root + os.sep):
            continue


        if pid in active_pids or any(
                cwd_norm == _a or cwd_norm.startswith(_a + os.sep)
                for _a in active_cwd_norms):
            skipped += 1
            continue
        try:
            pgid = os.getpgid(pid)
        except OSError:
            continue
        if pgid <= 1 or pgid == my_pgid or pgid in active_pgids:
            skipped += 1
            continue
        targets.setdefault(pgid, []).append(
            {"pid": pid, "rss_bytes": _proc_rss_bytes(pid), "cwd": cwd_norm})
    return targets, skipped


def _pgid_live_members(pgid: int, uid) -> list:
    """重扫 /proc：返回 pgid 组内存活成员 (pid, cwd_norm) 列表（僵尸剔除）。

    cwd 不可读的存活成员 cwd=None（调用方按「不在根内」保守处置——reuse 场景
    宁可不杀）。sweep 在 SIGKILL 升级前调用（QA 复审 Spec#3）：宽限期组身份
    可能被复用，凭重扫结果决定是否仍发组级 SIGKILL，防误杀复用到该 pgid 的
    无关新组。
    """
    if not pgid or pgid <= 1:
        return []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    out = []
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == os.getpid():
            continue
        if uid is not None:
            try:
                if os.stat(f"/proc/{pid}").st_uid != uid:
                    continue
            except OSError:
                continue
        try:
            if os.getpgid(pid) != pgid:
                continue
        except OSError:
            continue
        if not _pid_alive(pid):
            continue
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            out.append((pid, None))
            continue
        if cwd.endswith(" (deleted)"):
            cwd = cwd[: -len(" (deleted)")]
        out.append((pid, _norm_cwd_key(cwd)))
    return out


def find_orphan_processes(workspace_root: str, active_cwds=None) -> list:
    """只读扫描：返回 workspace 根下的残留孤儿进程列表（指标采样用，不杀）。

    每项形如 {pid, rss_bytes, cwd}。
    """
    targets, _skipped = _orphan_candidates(workspace_root, active_cwds)
    return [entry for procs in targets.values() for entry in procs]


def sweep_orphan_processes(workspace_root: str, active_cwds=None,
                           grace_seconds: float = 3.0) -> dict:
    """Issue #5048 B：兜底回收 workspace 根下的残留孤儿进程。

    对候选（同 pgid 去重后的组）依次 SIGTERM → 宽限（组清空提前结束）→ 复核
    组内仍根内成员 → SIGKILL。返回 {sigterm, sigkill, skip_active} 计数（供 C
    的 counter 消费）。调用点：任务收尾（后台线程）、任务开始、worker 启动
    （engine/agent.py）。

    计数口径（QA 复审 Spec#5，文档化）：
    - **整组口径**：sigterm/sigkill 按**本轮扫描到的组内成员数**计数（deadline
      到点升级 SIGKILL 时全组记 sigkill，含实际死于 SIGTERM 的成员）；
    - 宽限内组清空（killpg ESRCH）或复核后组内已无存活成员（僵尸剔除）→
      全组记 sigterm；
    - SIGKILL 升级前复核（Spec#3）：仍有存活成员但均不在根前缀下（pgid 复用 /
      成员移出根）→ 跳过 SIGKILL 且**不计**（处置不确定，宁缺勿滥）；
    - SIGKILL 发出时恰逢组已消失（ESRCH）**不计**（宽限轮询未观测到清空的
      竞态窗口）。
    活跃护栏：_orphan_candidates 的本进程活跃集合 + 跨 worker 活跃工位登记
    （note_task_active；含其子目录，前缀语义）。
    """
    counts = {"sigterm": 0, "sigkill": 0, "skip_active": 0}
    try:
        targets, skipped = _orphan_candidates(workspace_root, active_cwds)
    except Exception as e:
        log.warning(f"sweep_orphan_processes scan failed (root={workspace_root}): {e}")
        return counts
    counts["skip_active"] = skipped
    if not targets:
        return counts
    root_norm = _norm_cwd_key(workspace_root)
    uid = os.getuid() if hasattr(os, "getuid") else None
    for pgid, procs in sorted(targets.items()):
        pids = [entry["pid"] for entry in procs]
        rss_total = sum(entry.get("rss_bytes") or 0 for entry in procs)
        log.info(f"sweep_orphan_processes: reaping pgid={pgid} pids={pids} "
                 f"rss={rss_total} root={workspace_root}")
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        except (PermissionError, OSError) as e:
            log.warning(f"sweep_orphan_processes killpg(pgid={pgid}, SIGTERM) failed: {e}")
            continue


        deadline = time.monotonic() + max(float(grace_seconds), 0.0)
        gone = _wait_group_gone(pgid, deadline)
        if gone:
            counts["sigterm"] += len(pids)
            continue




        members = _pgid_live_members(pgid, uid)
        if not members:
            counts["sigterm"] += len(pids)
            continue
        under_root = any(
            _cwd and (_cwd == root_norm or _cwd.startswith(root_norm + os.sep))
            for _pid, _cwd in members)
        if not under_root:
            log.warning(f"sweep_orphan_processes: pgid={pgid} has no live members "
                        f"under root={workspace_root} at SIGKILL escalation "
                        f"(group reused or members moved out); skip SIGKILL")
            continue
        try:
            os.killpg(pgid, signal.SIGKILL)
            counts["sigkill"] += len(pids)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    try:
        from src.domains.insight.observability.orphan_processes import record_orphan_reaped
        for _reason, _n in counts.items():
            if _n:
                record_orphan_reaped(_reason, _n)
    except Exception:
        pass
    return counts



_LOG_TAIL_MAX_LINES = 50
_LOG_TAIL_MAX_BYTES = 4096

STDERR_TAIL_BYTES_DEFAULT = 2000


def _stderr_tail_bytes_for(env: dict | None = None) -> int:
    _src = (env or {}).get("HERMES_STDERR_TAIL_BYTES") or \
        os.environ.get("HERMES_STDERR_TAIL_BYTES", str(STDERR_TAIL_BYTES_DEFAULT))
    try:
        return max(int(float(_src)), 200)
    except Exception:
        return STDERR_TAIL_BYTES_DEFAULT


class _StderrTailBuffer:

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
ARGV_EVIDENCE_MAX_CHARS = STDERR_LOG_TAIL_CHARS
PROMPT_EVIDENCE_HEAD_CHARS = 120


def stderr_log_excerpt(text: str, head: int = STDERR_LOG_HEAD_CHARS,
                       tail: int = STDERR_LOG_TAIL_CHARS) -> str:
    s = text or ""
    if len(s) <= head + tail:
        return s
    return f"{s[:head]}…[{len(s) - head - tail} chars omitted]…{s[-tail:]}"


def _push_log_tail(tail: list, line: str):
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


def _verifiable_oom_evidence(termination_attr) -> "dict | None":
    if not isinstance(termination_attr, dict):
        return None
    ctx = termination_attr.get("worker_context")
    if not isinstance(ctx, dict):
        return None
    cg = ctx.get("cgroup")
    if not isinstance(cg, dict):
        return None
    events = cg.get("memory_events")
    if not isinstance(events, dict):
        return None
    oom_kill = events.get("oom_kill")
    if isinstance(oom_kill, bool) or not isinstance(oom_kill, int):
        return None
    baseline = cg.get("oom_kill_baseline")
    if isinstance(baseline, bool) or not isinstance(baseline, int):
        return None
    if oom_kill > baseline:
        return {
            "oom_kill": oom_kill - baseline,
            "oom_kill_total": oom_kill,
            "oom_kill_baseline": baseline,
        }
    return None


def _attach_session_tmpdir_guard(env: dict, cwd: str, label: str) -> str:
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
    from src.domains.runtime.agents.failure_info import (
        SESSION_START_SPAWN_FAILED, session_start_failure_entry)
    _entry = session_start_failure_entry(
        SESSION_START_SPAWN_FAILED,
        f"{backend_name} startup health check failed: {detail}")
    return {"exit_code": -1, "text": "", "oc_session_id": session_id,
            "errors": [_entry["message"]],
            "stderr": detail, "error_frames": [],
            "error_code": SESSION_START_SPAWN_FAILED,
            "diagnostics": [_entry]}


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

    task_started_at = time.time()

    env = acp.get_env(account=account, user_id=user_id)
    env["DEVOPS_EVENT_TYPE"] = event_type

    _assemble_env(env, kind=("chat" if event_type == "chat" else "devops"),
                  label=label, bot_token=bot_token, user_token=user_token,
                  user_id=user_id, repo_key=repo_key)
    if agent_name:
        env["AGENT_NAME"] = agent_name
    env.setdefault("GRAPE_ENGINE_NAME", getattr(acp, "name", "") or "")
    _task_env_items: dict = {}
    _file_channel = bool(getattr(acp, "task_env_file_channel", False)
                         and callable(getattr(acp, "prepare_env", None)))
    _auth_file_channel = _backend_auth_file_channel(acp)
    _require_token = session_token_preflight_required(env_extra, event_seq)
    _strip_ambient_auth_env(env, env_extra, _require_token)
    if _file_channel:
        env_extra, _task_env_items = split_task_env(env_extra)
    if env_extra:
        env.update(env_extra)
    if _file_channel:
        try:
            from ..engine.session_tmpdir import session_tmpdir_fact_items
            _fact_src = dict(_task_env_items)
            _fact_src.update(env)
            for _k, _v in session_tmpdir_fact_items(_fact_src).items():
                _task_env_items.setdefault(_k, _v)
        except Exception as _sfe:
            log.warning(f"{label}session tmpdir fact items failed: {_sfe}")
    # ：仅注入 GRAPE_AUTH_FILE 时归一导出 GRAPE_SESSION_TOKEN（显式 token 优先）。
    normalize_session_token_env(env, source=f"{label}task env", cwd=cwd,
                                task_id=str(env.get("GRAPE_TASK_ID") or ""))
    from src.domains.runtime.engine.cli_env_guard import sanitize_engine_env
    sanitize_engine_env(env)
    _apply_runtime_env_contract(env, event_type=event_type, account=account,
                                repo_key=repo_key, label=label,
                                backend_name=(getattr(backend, "name", "") or ""),
                                event_seq=event_seq)
    _wb_block = _work_branch_missing_block_payload(
        env, label=label, backend_name=(getattr(backend, "name", "") or ""),
        event_type=event_type, event_seq=event_seq, repo_key=repo_key)
    if _wb_block:
        yield ("done", _wb_block)
        return

    _auth_file = None
    _task_env_file = None
    _prepare_env = getattr(acp, "prepare_env", None)
    _has_prepare_env = callable(_prepare_env)
    if _has_prepare_env:
        try:
            _auth_file = _call_prepare_env(_prepare_env, env, cwd, _task_env_items)
        except Exception as _pe:
            log.warning(f"{label}prepare_env failed: {_pe}")
        _task_env_file = None
        _candidate = env.get(ENV_FILE_VAR) or ""
        if _candidate and os.path.basename(_candidate).startswith(ENV_FILE_PREFIX):
            try:
                if os.path.getmtime(_candidate) >= task_started_at - 1:
                    _task_env_file = _candidate
            except OSError as _mtime_err:
                log.debug(f"task env file mtime probe skipped: {type(_mtime_err).__name__}: {_mtime_err}")

    _guard_path = _attach_session_tmpdir_guard(env, cwd, label)
    if _guard_path:
        _task_env_file = _guard_path

    # ：prepare_env 之后才记录，清单才包含它落盘的
    # GRAPE_AUTH_FILE / GRAPE_TASK_ENV_FILE 等最终注入键。
    _log_task_env_keys(env, label=label,
                       backend_name=(getattr(backend, "name", "") or ""))

    # ：唯一发布点——只认 prepare_env 的返回值（不回读 env），
    # 避免 prepare_env 失败时把 ambient/上一任务残留的合规文件当凭据。
    _publish_auth_ready(env, cwd=cwd, file_channel=_auth_file_channel,
                        auth_file=_auth_file, label=label,
                        backend_name=(getattr(backend, "name", "") or ""))
    # ：发布后立即自检认证契约（AUTH_FILE / AUTH_READY / token 三通道），不满足只告警不阻断。
    _auth_contract = _check_auth_env_contract(
        env, file_channel=_auth_file_channel, label=label,
        backend_name=(getattr(backend, "name", "") or ""), required=_require_token)
    if _auth_file:
        ensure_auth_file_shell_shim(env, cwd, source=f"{label}task env",
                                    task_id=str(env.get("GRAPE_TASK_ID") or ""))
    try:
        from src.kernel.config import replace_skill_dir_placeholders
        prompt = replace_skill_dir_placeholders(prompt)
    except Exception:
        pass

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
        _gate = _session_preflight_gate(env, _require_token, _auth_contract)
        if _gate is not None:
            log.error(f"{label}{getattr(backend, 'name', '') or 'agent'} {_gate['reason']}")
            yield ("done", _session_preflight_failed_done(
                session_id, _gate["error_code"], _gate["reason"]))
            return
        for evt_type, data in acp.stream_execute(
            prompt, cwd, session_id=session_id, env=env,
            max_exec_seconds=max_exec_seconds, agent_label=label,
        ):
            if evt_type == "text":
                yield ("text", _redact_text(data))
            elif evt_type == "tool_use":
                if isinstance(data, dict):
                    _denied, _deny_reason = _runtime_tool_denial(
                        data, str((env or {}).get("GRAPE_TASK_ID") or session_id or ""), label)
                    if _denied:
                        yield ("done", _policy_denied_done(
                            session_id, f"dangerous command: {_deny_reason}",
                            COMMAND_BLOCKED_ERROR_CODE))
                        return
                    data["input"] = _redact_text(json.dumps(data.get("input", {}), ensure_ascii=False, default=str))
                yield ("tool_use", data)
            elif evt_type == "tool_result":
                # ：dict 契约（text/tool/tool_call_id）逐字段脱敏并保持
                # dict 透传；直接 str() 会丢 tool_call_id 且把 output 落成字典 repr。
                if isinstance(data, dict):
                    for _k in ("text", "content", "tool", "stdout_tail",
                               "stderr_tail", "summary"):
                        if _k in data:
                            data[_k] = _redact_text(data.get(_k, ""))
                else:
                    data = _redact_text(data)
                yield ("tool_result", data)
            elif evt_type == "tool_finish":
                if isinstance(data, dict):
                    data["text"] = _redact_text(data.get("text", ""))
                    data["tool"] = _redact_text(data.get("tool", ""))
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
                    for _pr in (data.get("process_results") or []):
                        if isinstance(_pr, dict):
                            _pr["stdout_tail"] = _redact_text(_pr.get("stdout_tail", ""))
                            _pr["stderr_tail"] = _redact_text(_pr.get("stderr_tail", ""))
                            if "summary" in _pr:
                                _pr["summary"] = _redact_text(_pr.get("summary", ""))
                    # ：progress_snapshot.last_step 等字段可能携带
                    # 原始文本中的 token，需逐字段脱敏。
                    _ps = data.get("progress_snapshot")
                    if isinstance(_ps, dict):
                        for _k in ("last_step", "last_text", "summary"):
                            if _k in _ps:
                                _ps[_k] = _redact_text(_ps.get(_k, ""))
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
        _cleanup_session_auth_file(
            cwd, _auth_file, task_started_at, _task_env_file,
            task_id=str(env.get("GRAPE_TASK_ID") or ""))


def _assemble_env(env: dict, *, kind: str, label: str = "",
                  bot_token: str = "", user_token: str = "", user_id: int = 0,
                  repo_key: str = "", username: str = "") -> None:
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        log.warning(f"_assemble_env: user_id not int-coercible ({user_id!r}), "
                    f"degrading to 0 — user-scoped credential injection disabled")
        user_id = 0
    try:
        from src.domains.runtime.engine.os_adapter import default_install_dir
        _gbin = os.path.join(default_install_dir(), ".venv",
                             "Scripts" if os.name == "nt" else "bin")
        _gexe = "grape.exe" if os.name == "nt" else "grape"
        if os.path.isfile(os.path.join(_gbin, _gexe)):
            env["PATH"] = _gbin + os.pathsep + env.get("PATH", "")
    except Exception:
        pass
    if kind == "chat":
        if not user_token and has_user_id(user_id):
            try:
                from src.api.deps import get_user_token_for, get_user_token_for_repo
                from src.domains.mgmt.public import get_grape_account_by_id
                _acc = get_grape_account_by_id(user_id)
                if _acc:
                    if repo_key:
                        user_token = get_user_token_for_repo(repo_key, _acc["username"],
                                                             user_id=user_id) or ""
                    else:
                        from src.domains.mgmt.public import list_platform_links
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
        if repo_key and not repo_key.startswith("chat:"):
            _fill_repo_identity_env(env, repo_key=repo_key, label=label, converge=False)
        if "GRAPE_SERVER_URL" not in env:
            try:
                from src.kernel.prompt_builder import _local_port
                env["GRAPE_SERVER_URL"] = f"http://127.0.0.1:{_local_port()}"
            except Exception as e:
                log.warning(f"{label}chat env fallback server url failed: {e}")
    elif bot_token:
        log.info(f"{label}devops event task: bot token present (len={len(bot_token)}), NOT injecting into env (P2)")

    if env.get("GRAPE_SERVER_URL"):
        env.setdefault("GRAPE_VCS_BASE_URL", env["GRAPE_SERVER_URL"])
        env.setdefault("GRAPE_ISSUE_BASE_URL", env["GRAPE_SERVER_URL"])
        env.setdefault("GRAPE_A2A_BASE_URL",
                       env.get("RUNTIME_SERVER_URL") or env["GRAPE_SERVER_URL"])

    if repo_key:
        try:
            from src.kernel.prompt_builder import _vcs_api_base, _vcs_name
            env["VCS_API_BASE"] = _vcs_api_base(repo_key)
            env["VCS_NAME"] = _vcs_name(repo_key)
        except Exception as e:
            log.warning(f"Failed to inject VCS_API_BASE: {e}")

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
                    env[k_upper] = str(v)
                if provider == "openai" and cfg.get("api_key"):
                    env["OPENAI_API_KEY"] = str(cfg["api_key"])
        except Exception as e:
            from src.kernel.db_errors import missing_schema
            if missing_schema(e):
                log.debug(f"user credential injection skipped (no local schema): {e}")
            else:
                log.warning(f"Failed to inject user credentials: {e}")

_RUNTIME_CONTRACT_ENV = env_policy.RUNTIME_CONTRACT_ENV_KEYS

_RUNTIME_CONTRACT_ISSUE_VARS = ("ACCOUNT", "GRAPE_ISSUE_ID", "GRAPE_WORK_BRANCH")

# / ：按适用性降级的条件变量——GRAPE_ISSUE_ID 在 PR 伪卡片（PR 域任务、
# 事件无 issue 行）/ 卡片未建时确无卡片 id 可取；GRAPE_WORK_BRANCH 在无场景声明且无
# 注入/回退基线的 PR 任务或派发侧标不适用的推荐任务上降级，只打 debug 并计独立
# not-applicable；有场景声明时仍按声明补齐并告警不一致。
_RUNTIME_CONTRACT_NOT_APPLICABLE_ENV = ("GRAPE_ISSUE_ID", "GRAPE_WORK_BRANCH")

RUNTIME_CONTRACT_STREAK_ALERT = int(os.environ.get("GRAPE_ENV_CONTRACT_STREAK_ALERT", "10") or 10)


def _model_retry_backoff_base() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_CHAT_MODEL_RETRY_BACKOFF_BASE", "2") or 2))
    except (TypeError, ValueError):
        return 2


def _model_retry_backoff_max() -> float:
    try:
        val = float(os.environ.get("GRAPE_CHAT_MODEL_RETRY_BACKOFF_MAX", "8") or 8)
    except (TypeError, ValueError):
        return 8.0
    return val if val > 0 else 8.0


_contract_streak: dict = {}
_contract_streak_lock = threading.Lock()


def reset_runtime_env_contract_streak() -> None:
    with _contract_streak_lock:
        _contract_streak.clear()


def _runtime_label_head(label: str) -> tuple:
    try:
        s = (label or "").strip()
        if s.startswith("["):
            s = s[1:]
        head = s.split("|", 1)[0]
        if ":" in head:
            kind, agent = head.split(":", 1)
            _kind = (kind or "").strip()[:40].lower() or "unknown"
            _agent = (agent or "").strip()[:40] or "unknown"
            return _kind, _agent
    except Exception:
        pass
    return "unknown", "unknown"


def _runtime_agent_type(label: str) -> str:
    return _runtime_label_head(label)[1].strip("]").strip()


def _record_contract_missing(missing: list, backend_name: str, label: str,
                             issue_scoped: bool = True, dims: str = "") -> None:
    agent_type = _runtime_agent_type(label)
    try:
        from src.domains.insight.observability import record_runtime_env_contract_missing
        for _name in missing:
            record_runtime_env_contract_missing(backend_name, agent_type, _name)
    except Exception as _obs_e:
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
    return _runtime_label_head(label)[0]


def _record_contract_not_applicable(skipped: list, backend_name: str, label: str) -> None:
    if not skipped:
        return
    agent_type = _runtime_agent_type(label)
    try:
        from src.domains.insight.observability import (
            record_runtime_env_contract_not_applicable,
        )
        for _name in skipped:
            record_runtime_env_contract_not_applicable(backend_name, agent_type, _name)
    except Exception as _obs_e:
        log.debug(f"runtime env contract not-applicable metric forward failed: {_obs_e}")


def _runtime_contract_scope(env: dict, event_type: str, agent_type: str = "",
                            label_kind: str = "") -> tuple:
    _et = (event_type or "").strip().lower()
    _at = (agent_type or "").strip().lower()
    _lk = (label_kind or "").strip().lower()
    if _at == "chat" or _lk == "chat" or _et == "chat" \
            or _at.startswith("autopilot") or _lk.startswith("autopilot") \
            or _et.startswith("autopilot"):
        return ("DEVOPS_EVENT_TYPE", "ACCOUNT")
    if _at and _at != "unknown":
        return _RUNTIME_CONTRACT_ENV
    _issue_scoped = bool(str(env.get("ISSUE_NUMBER") or "").strip()) or \
        bool(str(env.get("GRAPE_ISSUE_ID") or "").strip())
    if not _issue_scoped and (_et.startswith("autopilot") or _et == "chat"):
        return ("DEVOPS_EVENT_TYPE", "ACCOUNT")
    return _RUNTIME_CONTRACT_ENV

def _canonicalize_repo_identity_env(env: dict, *, repo_key: str = "") -> list:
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
            canonical = canonical_full_name(rk.split(":", 1)[0], full)
        if not canonical or "/" not in canonical:
            return []
        owner, _, name = canonical.partition("/")
        if not owner or not name:
            return []
    except Exception as e:
        log.debug(f"runtime env contract: repo rename canonicalize skipped: {e}")
        return []
    changed = write_repo_identity_env(env, canonical, owner, name)
    if changed:
        log.info(f"runtime env contract: REPO_* canonicalized to {canonical} "
                 f"(changed={','.join(changed)})")
    return changed


def _fill_repo_identity_env(env: dict, *, repo_key: str = "", label: str = "",
                            backend_name: str = "", converge: bool = True) -> list:
    rk = (repo_key or "").strip()
    if rk.startswith("chat:"):
        return []
    _injected_full = (env.get("REPO_FULL_NAME") or "").strip()
    if _injected_full:
        from src.kernel.repo_key import sanitize_injected_repo_full_name
        _sanitized_full = sanitize_injected_repo_full_name(
            _injected_full, rk, source="executor")
        if _sanitized_full != _injected_full:
            env["REPO_FULL_NAME"] = _sanitized_full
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
    _identity_before = {k: (env.get(k) or "").strip() for k in _REPO_IDENTITY_ENV}
    try:
        from src.kernel.repo_key import enforce_repo_identity_env
        changed = enforce_repo_identity_env(env, rk) or []
    except Exception as e:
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


def _work_branch_not_applicable(env: dict, issue_ctx: bool,
                                declared_wb: str, injected_wb: str) -> bool:
    """Issue #7751：GRAPE_WORK_BRANCH 在结构上无场景基线的任务上不适用。

    有声明或注入/回退基线时始终适用，继续补齐与不一致告警；否则只认派发侧显式
    不适用标记与无 Issue 上下文的 PR 票据结构形态。缺显式标记且非 PR 票据形态的
    任务始终按适用处理，由缺失告警暴露。
    """
    from src.domains.runtime.pipeline.event_pipeline import WORK_BRANCH_NOT_APPLICABLE_ENV
    if injected_wb or declared_wb:
        return False
    if str(env.get(WORK_BRANCH_NOT_APPLICABLE_ENV) or "").strip():
        return True
    if (not issue_ctx
            and (str(env.get("PR_NUMBER") or "").strip()
                 or str(env.get("GRAPE_PR_TICKET_ID") or "").strip())):
        return True
    return False


def _grade_contract_vars(env: dict, scope, not_applicable,
                        *, repo_key: str = "") -> tuple[list[str], list[str]]:
    """按适用性对契约变量分级，返回 ``(missing, skipped)``。

    - ``missing``：真正缺失、须 WARNING 并计入缺失指标；
    - ``skipped``：条件不适用（PR 伪卡片 / 卡片未建的 GRAPE_ISSUE_ID、无场景基线的
      PR 伪卡片/scene_recommend GRAPE_WORK_BRANCH），只打 debug 并计入独立「不适用」计数；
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


_WORK_BRANCH_MISSING_ERROR_CODE = "WORK_BRANCH_MISSING"


def _work_branch_missing_custom_field(env: dict, repo_key: str, name: str) -> str:
    _val = str((env or {}).get(name) or "").strip()
    if _val:
        return _val
    _scene_id = str((env or {}).get("GRAPE_SCENE_ID") or "").strip()
    if _scene_id and repo_key:
        try:
            from src.api.session_store import get_scene_advanced_options
            from src.kernel.scene_custom_env import normalize_scope
            _opts = get_scene_advanced_options(repo_key, _scene_id) or {}
            for _f in (_opts.get("custom_fields") or []):
                if not isinstance(_f, dict):
                    continue
                if str(_f.get("name") or "").strip() != name:
                    continue
                _scope = normalize_scope(_f.get("scope"))
                if "coding" not in _scope and "all" not in _scope:
                    continue
                return str(_f.get("value") or "").strip()
        except Exception as _ce:
            log.debug(f"work branch missing override lookup skipped ({name}): {_ce}")
    return str(os.environ.get(name) or "").strip()


def _work_branch_missing_exempt(env: dict, repo_key: str = "") -> str:
    _allow = _work_branch_missing_custom_field(
        env, repo_key, "GRAPE_WORK_BRANCH_MISSING_ALLOW")
    if _allow == "1":
        return "GRAPE_WORK_BRANCH_MISSING_ALLOW"
    _exempt = _work_branch_missing_custom_field(
        env, repo_key, "GRAPE_WORK_BRANCH_EXEMPT_REPOS")
    if not _exempt:
        return ""
    _names = set()
    if repo_key:
        _names.add(str(repo_key).strip().lower())
        try:
            from src.kernel.repo_key import from_repo_key
            _full = str(from_repo_key(repo_key) or "").strip().lower()
            if _full:
                _names.add(_full)
        except Exception:
            pass
    _full_env = str((env or {}).get("REPO_FULL_NAME") or "").strip().lower()
    if _full_env:
        _names.add(_full_env)
    _entries = {x.strip().lower() for x in _exempt.split(",") if x.strip()}
    if _names & _entries:
        return "repo_allowlist"
    return ""


def _work_branch_missing_block_payload(env: dict, *, label: str = "",
                                       backend_name: str = "",
                                       event_type: str = "",
                                       event_seq: int = 0,
                                       repo_key: str = "") -> dict:
    if str((env or {}).get("GRAPE_WORK_BRANCH_BLOCKED") or "").strip() != "1":
        return {}
    _agent_type = _runtime_agent_type(label)
    _declared = str((env or {}).get("GRAPE_WORK_BRANCH_DECLARED") or "").strip()
    _injected = str((env or {}).get("GRAPE_WORK_BRANCH_INJECTED") or "").strip()
    _event_type = str(event_type or (env or {}).get("DEVOPS_EVENT_TYPE") or "").strip()
    _repo = str((env or {}).get("REPO_FULL_NAME") or repo_key or "").strip()
    _msg = (
        f"{_WORK_BRANCH_MISSING_ERROR_CODE}: coding node blocked before execution; "
        f"no declared scene baseline and no GRAPE_WORK_BRANCH injected; "
        f"refusing to fall back to repo default branch "
        f"(work_branch_source=missing, declared='{_declared}', injected='{_injected}', "
        f"event_type={_event_type or '-'}, backend={backend_name or '-'}, "
        f"agent_type={_agent_type or '-'}, repo={_repo or '-'})"
    )
    _entry = {
        "error_code": _WORK_BRANCH_MISSING_ERROR_CODE,
        "phase": "dispatch",
        "error_type": "WorkBranchMissing",
        "message": _msg,
        "work_branch_source": "missing",
        "work_branch_declared": _declared,
        "work_branch_injected": _injected,
        "event_type": _event_type,
        "backend": backend_name or "",
        "agent_type": _agent_type or "",
        "repo": _repo,
    }
    _issue_num = str((env or {}).get("ISSUE_NUMBER") or "").strip().lstrip("#")
    if not _issue_num or not _issue_num.isdigit():
        _issue_num = ""
    if _issue_num and repo_key:
        try:
            from src.domains.runtime.issues_center import declare_issue_awaiting_input
            _aw = declare_issue_awaiting_input(
                repo_key, int(_issue_num), questions=_msg, notify=True)
            log.info(f"{label}issue #{_issue_num} awaiting_input declared "
                     f"changed={_aw.get('changed')} reason={_aw.get('reason') or 'ok'}")
        except Exception as _ae:
            log.warning(f"{label}declare awaiting_input for work branch missing failed: {_ae}")
    log.info(
        f"{label}runtime env contract: GRAPE_WORK_BRANCH missing blocked coding "
        f"(task_id={(env or {}).get('GRAPE_TASK_ID') or '-'}, "
        f"issue_id={(env or {}).get('GRAPE_ISSUE_ID') or _issue_num or '-'}, "
        f"seq={event_seq or '-'}, repo={_repo or '-'}, "
        f"backend={backend_name or '-'}, event_type={_event_type or '-'})")
    return {
        "exit_code": 1,
        "text": _msg,
        "error_code": _WORK_BRANCH_MISSING_ERROR_CODE,
        "oc_session_id": "",
        "errors": [_entry],
        "error_frames": [_entry],
        "stderr": "",
    }



def _resolve_import_failure_detail(exc: Exception) -> str:
    if isinstance(exc, ImportError):
        _missing = str(getattr(exc, "name", "") or "").strip()
        _available: list[str] = []
        try:
            import pkgutil
            from src import api as _api_pkg
            _available = sorted(m.name for m in pkgutil.iter_modules(_api_pkg.__path__))
        except Exception as _e:
            log.debug(f"runtime env contract: available api modules probe failed: "
                      f"{type(_e).__name__}: {_e}")
        _detail = f"missing_module={_missing or '-'}"
        if _available:
            _detail += f" available_api_modules={','.join(_available)}"
        return _detail
    return f"{type(exc).__name__}: {exc}"


def _apply_pnpm_store_env_contract(env: dict, *, label: str = "",
                                   backend_name: str = "", event_seq: int = 0) -> dict:
    """会话可写 pnpm store 注入 + 启动探活（Issue #7600）。

    pnpm 默认存储根是 ``$PNPM_HOME/store``（未设时 ``~/.local/share/pnpm/store``），worker
    上该挂载只读，`pnpm -r typecheck|test` 首次 mkdir 即 ENOENT 全批失败。任务暂存目录可写
    且随会话清理，故按 setdefault 语义把 store/home 落到那里：显式 ``env_extra`` 值一律保留。
    探活不可写 → 结构化告警 + 降级提示（fail-open，不阻断任务）。
    """
    try:
        from src.domains.runtime.engine.workspace_cache_env import (
            inject_pnpm_store_env, probe_pnpm_store,
        )
        from src.domains.runtime.engine.dependency_check import (
            PNPM_STORE_READONLY_DEGRADE_HINT,
        )
    except Exception as exc:  # noqa: BLE001 - 契约模块缺失不阻断任务
        log.warning(f"{label}runtime env contract: pnpm store contract import failed "
                    f"(backend={backend_name or '-'}): {exc}")
        return env
    try:
        inject_pnpm_store_env(env)
    except Exception as exc:  # noqa: BLE001 - 注入失败不阻断任务
        log.warning(f"{label}runtime env contract: pnpm store inject failed "
                    f"(backend={backend_name or '-'}): {exc}")
    try:
        _probe = probe_pnpm_store(env)
    except Exception as exc:  # noqa: BLE001 - 探活失败不阻断任务
        log.warning(f"{label}runtime env contract: pnpm store probe failed "
                    f"(backend={backend_name or '-'}): {exc}")
        return env
    if not _probe.get("readonly"):
        return env
    log.warning(f"{label}runtime env contract: pnpm store not writable "
                f"(seq={event_seq or '-'} store={_probe.get('path') or '?'} "
                f"reason={_probe.get('reason') or 'read-only'} backend={backend_name or '-'}); "
                f"task continues fail-open. {PNPM_STORE_READONLY_DEGRADE_HINT}")
    return env


def _apply_runtime_env_contract(env: dict, *, event_type: str = "", account: str = "",
                                repo_key: str = "", label: str = "",
                                backend_name: str = "", event_seq: int = 0) -> dict:
    """任务级 env 合并后统一补齐运行时契约变量（Issue #2395 / #4363 / #5030）。

    - DEVOPS_EVENT_TYPE 以本次真实 event_type 为权威值（覆盖 env_extra 中的空串/旧值）；
    - ACCOUNT 缺失时回退调用方 account，但拒绝把仓库标识（含 `/`/`:`）误当账号；
    - GRAPE_ISSUE_ID 缺失时按 ISSUE_NUMBER（仓库 Issue 编号）解析内部卡片 id，
      语义与 ISSUE_NUMBER 区分：前者是 issue 表主键，后者是仓库 Issue 编号；
    - GRAPE_WORK_BRANCH 缺失/不一致时以场景声明为准补齐并显式告警（Issue ，
      见 ``_injected_wb``/``_declared_wb`` 一致性校验；查询故障经 strict=True 上抛）；
    - REPO_FULL_NAME/REPO_OWNER/REPO_NAME 逐变量 setdefault 补齐（derive_repo_identity
      同源派生，不再以 REPO_OWNER 存在性为整块闸门）；
    - pnpm store/home 按 setdefault 落到会话暂存目录并当场探活可写性（Issue ，
      见 ``_apply_pnpm_store_env_contract``；不属于下方缺失评级集合）。
    - GRAPE_AUTH_READY 不在本函数推导：就绪标记统一由装配入口在凭据就绪后发布
      （``_publish_auth_ready``），避免同一判据多处实现、语义分叉（）。
    任一必需变量仍缺失 → WARNING（只列变量名 + 引擎/agent 标签，不打印值），不阻断；
    Issue  / ：非 Issue 域任务（autopilot / chat）只校验 DEVOPS_EVENT_TYPE +
    ACCOUNT（见 ``_runtime_contract_scope`` 显式 agent_type/label_kind 分级），缺失同时
    进结构化指标，连续三变量全缺升级 ERROR。
    Issue  / ：**告警按适用性分级**——GRAPE_ISSUE_ID 在 PR 伪卡片（PR 域
    任务、事件无 issue 行）/卡片未建时视为「不适用」；GRAPE_WORK_BRANCH 在 PR 伪卡片 /
    场景未选定的推荐任务上无场景基线且无可回退基线时同样不适用，只打 debug、不计缺失，
    另记独立结构化计数；其余变量（DEVOPS_EVENT_TYPE / ACCOUNT / 仓库三元组 / 有场景
    声明的 GRAPE_WORK_BRANCH）缺失仍打 WARNING，文案带 seq / task_id / issue / backend
    便于定位。
    """
    # ：本次真实 event_type 优先，其次 env 快照、最后 events 行按 seq 回查；
    # 解析结果回写 env，保证 direct 与 worker 两条路径同源同口径。
    event_type = _resolve_event_type(event_type, env, event_seq)
    if event_type:
        env["DEVOPS_EVENT_TYPE"] = event_type
    if not (env.get("ACCOUNT") or "").strip():
        candidate = (account or "").strip()
        if candidate and "/" not in candidate and ":" not in candidate:
            env["ACCOUNT"] = candidate
    # / ：条件适用变量的不适用标记——只有确实无从取值时才置位，
    # 解析异常（真故障）保持 applicable，继续按缺失告警。
    _task_id = str(env.get("GRAPE_TASK_ID") or "").strip()
    _task_tag = f"[task {_task_id}] " if _task_id else ""
    _not_applicable = set()
    if not (env.get("GRAPE_ISSUE_ID") or "").strip():
        issue_number = str(env.get("ISSUE_NUMBER") or "").lstrip("#").strip()
        if issue_number and repo_key:
            try:
                from src.domains.runtime.pipeline.event_pipeline import fill_issue_id_env
                if not fill_issue_id_env(
                        env, repo_key, issue_number,
                        where=f"{label}runtime env contract", strict=True):
                    _not_applicable.add("GRAPE_ISSUE_ID")
            except Exception as exc:
                from src.kernel import issue_id_resolve_metrics as _issue_id_metrics
                from src.domains.runtime.pipeline.event_pipeline import emit_issue_id_env
                _msg = (f"{label}runtime env contract: GRAPE_ISSUE_ID resolve failed "
                        f"{_task_tag}seq={event_seq or '-'} "
                        f"backend={backend_name or '-'} repo={repo_key or '-'} "
                        f"issue_number={issue_number}: {_resolve_import_failure_detail(exc)}")
                _issue_id_metrics.report_exception(log, exc, _msg)
                if not emit_issue_id_env(
                        env, repo_key, "", "resolve_failed",
                        issue_number, where=f"{label}runtime env contract"):
                    _not_applicable.add("GRAPE_ISSUE_ID")

        elif str(env.get("PR_NUMBER") or "").strip():
            _not_applicable.add("GRAPE_ISSUE_ID")
    _injected_wb = (env.get("GRAPE_WORK_BRANCH") or "").strip()
    _agent_type = _runtime_agent_type(label)
    _issue_ctx = bool(str(env.get("ISSUE_NUMBER") or "").strip()) or \
        bool(str(env.get("GRAPE_ISSUE_ID") or "").strip())
    _declared_wb = ""
    _declared_lookup_failed = False
    if repo_key:
        try:
            from src.domains.runtime.engine.repogit import _read_scene_work_branch
            _scene_id = str(env.get("GRAPE_SCENE_ID") or "").strip()
            if _scene_id:
                _declared_wb = (_read_scene_work_branch(
                    repo_key, env.get("ISSUE_NUMBER") or "",
                    scene_id=_scene_id) or "").strip()
            else:
                _declared_wb = (_read_scene_work_branch(
                    repo_key, env.get("ISSUE_NUMBER") or "") or "").strip()
        except Exception as exc:
            _declared_lookup_failed = True
            log.warning(f"{label}runtime env contract: GRAPE_WORK_BRANCH declared lookup failed "
                        f"(backend={backend_name or '-'}): {exc}")
    _wb_not_applicable = _work_branch_not_applicable(
        env, _issue_ctx, _declared_wb, _injected_wb)
    if _wb_not_applicable:
        _not_applicable.add("GRAPE_WORK_BRANCH")
    elif _declared_wb and not _injected_wb:
        log.warning(f"{label}runtime env contract: GRAPE_WORK_BRANCH missing from dispatch; "
                    f"using declared scene baseline '{_declared_wb}' instead of repo default "
                    f"branch (backend={backend_name or '-'})")
        env["GRAPE_WORK_BRANCH"] = _declared_wb
    elif _declared_wb and _injected_wb != _declared_wb:
        log.warning(f"{label}runtime env contract: GRAPE_WORK_BRANCH inconsistent "
                    f"(dispatch='{_injected_wb}', declared='{_declared_wb}'); "
                    f"using declared scene baseline (backend={backend_name or '-'})")
        env["GRAPE_WORK_BRANCH"] = _declared_wb
    elif _issue_ctx and not _injected_wb:
        log.warning(f"{label}runtime env contract: no declared scene baseline and no "
                    f"GRAPE_WORK_BRANCH injected; worktree will fall back to repo default "
                    f"branch (backend={backend_name or '-'})")
    # / ：仓库身份三变量逐变量补齐（同源 derive_repo_identity），
    # 不覆盖 env_extra 显式值；补齐后由同一入口做一致性收敛并留告警/标记。
    # chat 的显式 REPO_* 视为用户意图（），不参与收敛。
    # ：解释器路径按「执行侧主机」校验，派发主机与 worker/沙箱可能不同。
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
    _apply_pnpm_store_env_contract(env, label=label, backend_name=backend_name,
                                   event_seq=event_seq)
    _scope = _runtime_contract_scope(env, event_type, agent_type=_agent_type,
                                     label_kind=_runtime_label_kind(label))
    _missing, _skipped = _grade_contract_vars(env, _scope, _not_applicable,
                                              repo_key=repo_key)
    if _missing and str(env.get("GRAPE_WORK_BRANCH_MISSING") or "").strip() == "1":
        _missing = [n for n in _missing if n != "GRAPE_WORK_BRANCH"]
    _alert_task_id = str(env.get("GRAPE_TASK_ID") or "").strip()

    _alert_issue_id = str(env.get("GRAPE_ISSUE_ID") or "").strip()
    _alert_repo = str(env.get("REPO_FULL_NAME") or repo_key or "").strip()
    _alert_event_type = str(event_type or env.get("DEVOPS_EVENT_TYPE") or "").strip()
    _alert_dims = (f"seq={event_seq or '-'} task_id={_alert_task_id or '-'} "
                   f"issue_id={_alert_issue_id or '-'} repo={_alert_repo or '-'} "
                   f"backend={backend_name or '-'} agent_type={_agent_type} "
                   f"event_type={_alert_event_type or '-'}")
    # ：DEVOPS_EVENT_TYPE 是运行侧入口分档的唯一权威来源，缺值不再静默——
    # 单独打一条稳定可检索的告警（marker=DEVOPS_EVENT_TYPE_MISSING + 任务/事件定位），
    # 便于按 marker 聚合「哪条派发链路丢了事件类型」。该变量的缺失计数由下方
    # _record_contract_missing 按 _missing 统一上报，此处不得再单独计数——否则
    # grape_runtime_env_contract_missing_total{var="DEVOPS_EVENT_TYPE"} 每次 +2。
    _event_type_missing = not (env.get("DEVOPS_EVENT_TYPE") or "").strip()
    if _event_type_missing:
        log.warning(f"{label}DEVOPS_EVENT_TYPE_MISSING: task continues with empty event "
                    f"type, entry inference degraded ({_alert_dims})")
    if _skipped:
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
        # ：单行 WARNING 无法聚合/告警 → 结构化计数（backend/agent_type/var）
        # + 连续三变量全缺升级 ERROR（派发侧整链丢 env 的确定性信号）。
        # 连续计数只统计 Issue 域任务（autopilot/chat 无 ISSUE 变量，不得稀释告警）。
        # （PR 审查 Optional）：全缺判定只用 missing（真缺失），条件不适用
        # 变量已从 missing 排除——若用 absent，PR 伪卡片任务会凑出误报 ERROR，
        # 稀释「派发整链丢 env」主信号。
        _record_contract_missing(_missing, backend_name, label,
                                 issue_scoped=(_scope == _RUNTIME_CONTRACT_ENV),
                                 dims=_alert_dims)
    return env


_AUTH_FILE_PREFIX = ".grape-sess-"
_AUTH_FILE_LEGACY_PREFIX = "grape-sess-"
def _env_positive_int(name: str, default: int) -> int:
    try:
        _v = int(str(os.environ.get(name, default)).strip())
        return _v if _v >= 1 else default
    except (TypeError, ValueError):
        return default


_ENV_VIS_FAIL_STREAK = _env_positive_int("GRAPE_ENV_VIS_FAIL_STREAK", 3)

_AUTH_FILE_SUFFIX = ".tok"


_POSIX_MODE_CHECK = (os.name != "nt")


@contextlib.contextmanager
def _env_vis_file_lock(d: str, name: str):
    if os.name == "nt":
        yield
        return
    try:
        import fcntl
    except Exception:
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
    reported = {"channel": state.get("channel", ""),
                "channel_ok": bool(state.get("channel_ok")),
                "ready": bool(state.get("ready")),
                "verdict": state.get("verdict", "unknown"),
                "backend": backend_name or "",
                "at": int(time.time())}
    if state.get("warning"):
        reported["warning"] = str(state.get("warning"))
    if state.get("missing"):
        reported["missing"] = list(state.get("missing") or [])
    try:
        import re as _re
        base = os.environ.get("GRAPE_WORKER_CONFIG_DIR") or os.path.expanduser("~/.grape")
        d = os.path.join(base, "env_visibility")
        os.makedirs(d, exist_ok=True)
        name = _re.sub(r"[^A-Za-z0-9_.-]", "_", backend_name or "default") or "default"
        path = os.path.join(d, f"{name}.json")
        _tmp_tag = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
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
    except Exception as exc:
        log.debug(f"env_visibility persist skipped: {type(exc).__name__}")
    return reported


def _strip_ambient_auth_env(env: dict, env_extra: dict | None,
                            require_token: bool) -> None:
    if env_extra is not None or require_token:
        for key in ("GRAPE_SESSION_TOKEN", "GRAPE_AUTH_FILE", "GRAPE_AUTH_READY"):
            env.pop(key, None)


def _check_auth_env_contract(env: dict, *, file_channel: bool = False,
                             label: str = "", backend_name: str = "",
                             required: bool = False) -> dict:
    """认证就绪的对外契约自检。

    - 通道按后端形态判定：file 通道必须有 ``GRAPE_AUTH_FILE``；env 通道必须有
      ``GRAPE_SESSION_TOKEN`` 且通过统一格式判据；
    - ``GRAPE_AUTH_READY`` 必须为 ``1``（由唯一发布点 ``_publish_auth_ready`` 保证）；
    - ``required=True`` 时缺失/无效会携带 ``warning``/``missing`` 并告警，且该结果
      与 ``_session_preflight_gate`` 共同决定 ACP 会话是否启动。

    返回诊断字典（供指标/探针消费）；不满足时 WARNING（只列变量名与引擎，不打印值）。
    """
    channel_var = "GRAPE_AUTH_FILE" if file_channel else "GRAPE_SESSION_TOKEN"
    _channel_raw = str(env.get(channel_var) or "").strip()
    channel_ok = bool(_channel_raw) if file_channel else session_token_format_ok(_channel_raw)
    # 本任务到底有没有被签发凭据。父 env 的三样东西都算「签发了」的证据：
    #   · env 通道：GRAPE_SESSION_TOKEN（dsh 只在子进程里 scrub，父进程仍可见）；
    #   · file 通道：GRAPE_AUTH_FILE（0600 文件路径）+ GRAPE_AUTH_READY=1。
    # 判据写成显式三通道，别再依赖「父 env 一定留着 token」这条隐式契约（QA HR-1）。
    ready = (env.get("GRAPE_AUTH_READY") or "").strip() == "1"
    has_credential = bool((env.get("GRAPE_SESSION_TOKEN") or "").strip()) or (
        bool(file_channel) and (bool((env.get("GRAPE_AUTH_FILE") or "").strip()) or ready))
    if channel_ok and ready:
        verdict = "ok"
    elif not file_channel:
        verdict = "unknown"
    elif not channel_ok and not has_credential:
        verdict = "unknown"
    elif not channel_ok:
        verdict = "fail"
    else:
        verdict = "unknown"   # 有文件但 READY 未发布 = 发布点异常，不据此隔离整机
    warning = ""
    missing_value = ""
    if not channel_ok:
        missing_value = channel_var
        if required or has_credential:
            if channel_var == "GRAPE_SESSION_TOKEN":
                warning = ("session_token_invalid" if _channel_raw
                           else "session_token_missing")
            else:
                warning = "auth_file_missing"
    elif not ready:
        missing_value = "GRAPE_AUTH_READY"
        if required or has_credential:
            warning = "auth_ready_missing"
    state = {"channel": channel_var, "channel_ok": channel_ok, "ready": ready,
             "verdict": verdict}
    if warning:
        state["warning"] = warning
        if warning != "session_token_invalid":
            state["missing"] = [missing_value]
    state = _persist_env_visibility(state, backend_name)
    if state.get("verdict") == "ok" and not warning:
        return state
    if warning:
        log.warning(f"{label}auth env contract alert (backend={backend_name or '-'}, "
                    f"channel={channel_var}, channel_ok={channel_ok}, ready={ready}, "
                    f"missing={missing_value}, warning={warning}, "
                    f"verdict={state.get('verdict')})")
        return state
    _log = log.warning if state.get("verdict") == "fail" else log.debug
    _log(f"{label}auth env contract not ok (backend={backend_name or '-'}, "
         f"channel={channel_var}, channel_ok={channel_ok}, ready={ready}, "
         f"verdict={state.get('verdict')}) — consumers may misread auth state")
    return state


def _auth_file_usable(path: str, cwd: str = "") -> bool:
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
        if st.st_mode & 0o077:
            return False
        if not (st.st_mode & 0o400):
            return False
    if st.st_size <= 0:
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
    try:
        finalize_agent_path(env, cwd=cwd, label=label)
    except Exception as _np_e:  # noqa: BLE001 - PATH 收口失败不得中断凭据发布
        log.warning(f"{label}agent PATH finalize skipped: {type(_np_e).__name__}: {_np_e}")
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
        _token = str(env.get("GRAPE_SESSION_TOKEN") or "").strip()
        ready = session_token_format_ok(_token)
        reason = "ok" if ready else ("invalid_token" if _token else "no_token")
        _channel = "env"
    if ready:
        env["GRAPE_AUTH_READY"] = "1"
    log.debug(f"{label}auth-ready channel={_channel} ready={ready} reason={reason}")
    try:
        from src.domains.insight.observability import record_runtime_auth_ready
        record_runtime_auth_ready(backend_name, _runtime_agent_type(label), _channel, reason)
    except Exception as _obs_e:
        log.debug(f"auth-ready metric forward failed: {_obs_e}")
    return ready


def _backend_auth_file_channel(backend) -> bool:
    _declared = bool(getattr(backend, "auth_file_channel", False))
    if not _declared and getattr(backend, "scrubs_parent_env", False):
        log.warning(f"backend {getattr(backend, 'name', '') or '?'} scrubs parent env but "
                    f"does not declare auth_file_channel; treating it as a file channel")
        _declared = True
    return _declared


def _publish_cloud_auth_ready(env: dict, *, backend, cwd: str = "", label: str = "") -> bool:
    _file_channel = _backend_auth_file_channel(backend)
    if _file_channel and getattr(backend, "scrubs_parent_env", False):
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
                _auth_state.get("task_env_file"),
                task_id=str(_auth_state.get("task_id") or ""))
        _close_exec_scope(prev_scope)


def _policy_blocked_text(message: str,
                         error_code: str = POLICY_BLOCKED_ERROR_CODE) -> str:
    return f"{error_code}: {message}"


def _policy_denied_done(session_id: str, message: str,
                        error_code: str = POLICY_BLOCKED_ERROR_CODE,
                        stderr: str = "") -> dict:
    return {
        "exit_code": 1,
        "text": _policy_blocked_text(message, error_code),
        "error_code": error_code,
        "oc_session_id": session_id or "",
        "errors": [message],
        "stderr": str(stderr or "")[:POLICY_BLOCK_STDERR_MAX_CHARS],
    }


def _session_preflight_failed_done(session_id: str, error_code: str, reason: str) -> dict:
    return {
        "exit_code": 1,
        "text": "",
        "_error": reason,
        "_error_code": error_code,
        "error_code": error_code,
        "errors": [reason],
        "diagnostics": [{"message": reason, "error_code": error_code, "synthetic": True}],
        "stderr": "",
        "oc_session_id": session_id or "",
    }


def _session_preflight_gate(env: dict, required: bool,
                            auth_contract: dict) -> dict | None:
    """ACP/会话启动门禁：与 direct 共用 preflight 判官，但不在 worker 侧做查表校验。

    worker 可能运行在独立主机且不持有服务端 session_api_tokens 存储；token 有效期与
    轮换已由服务端 /env 同步（sync_task_session_token renew_window）保证，worker 只校验
    注入令牌的格式与认证通道就绪。direct 在本地凭据库可用时额外汇总 verify_session_token。
    """
    if not required:
        return None
    preflight = preflight_acp_session_token(env)
    if (preflight.get("ok")
            and auth_contract.get("channel_ok") and auth_contract.get("ready")):
        return None
    code = preflight.get("error_code") or "AUTH_CHANNEL_NOT_READY"
    reason = preflight.get("reason")
    if not reason:
        reason = (f"会话认证通道未就绪（channel_ok={auth_contract.get('channel_ok')}, "
                  f"ready={auth_contract.get('ready')}），已阻止启动会话")
    return {"error_code": code, "reason": reason}


def _runtime_tool_denial(tool_use: dict, task_id: str, label: str = "") -> tuple[bool, str]:
    try:
        from src.domains.runtime.agents.policy import ensure_policy_manager
        from src.domains.runtime.agents.policy.guard.command_rules import extract_action_context
        from src.domains.runtime.agents.policy.types import Decision
        raw = tool_use.get("input") if isinstance(tool_use, dict) else None
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (ValueError, TypeError):
                raw = {"command": raw}
        title = (tool_use or {}).get("title", "") if isinstance(tool_use, dict) else ""
        tool_name = (tool_use or {}).get("tool", "") if isinstance(tool_use, dict) else ""
        command, paths = extract_action_context(raw, title, tool_name)
        if not command and not paths:
            return False, ""
        result = ensure_policy_manager().check_runtime_action(
            command, paths=paths, task_id=task_id)
        if result.decision is Decision.DENY:
            log.warning(f"{label}runtime tool denied: {result.reason}")
            return True, result.reason
        return False, ""
    except Exception as e:
        log.error(f"{label}runtime tool policy check failed (fail-closed): {type(e).__name__}")
        return True, f"policy check failed (fail-closed): {type(e).__name__}"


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
    label = f"{agent_label} " if agent_label else ""
    _exec_started = time.monotonic()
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
    except Exception as _pe:
        record_policy_error("prompt_injection")
        _msg = f"prompt policy check failed (fail-closed): {type(_pe).__name__}"
        log.error(f"{label}{backend_name or 'agent'} blocked: {_msg}")
        yield ("done", _policy_denied_done(session_id, _msg))
        return
    backend = get_backend(backend_name)
    _text_sep = getattr(backend, "text_separator", "\n")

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
    _assemble_env(env, kind=("chat" if event_type == "chat" else "devops"),
                  label=label, bot_token=bot_token, user_token=user_token,
                  user_id=user_id, repo_key=repo_key)
    if agent_name:
        env["AGENT_NAME"] = agent_name
    # ：与 ACP 入口同一判据——自报 task_env_file_channel 且有 prepare_env
    # 钩子的引擎（dsh 原生后端）才分离命中清洗正则的任务级变量；不命中正则的键原样进 env。
    _file_channel = bool(getattr(backend, "task_env_file_channel", False)
                         and callable(getattr(backend, "prepare_env", None)))
    _task_env_items: dict = {}
    if _file_channel:
        env_extra, _task_env_items = split_task_env(env_extra)
    _require_token = session_token_preflight_required(env_extra, event_seq)
    _strip_ambient_auth_env(env, env_extra, _require_token)
    if env_extra:
        env.update(env_extra)
    if _file_channel:
        try:
            from ..engine.session_tmpdir import session_tmpdir_fact_items
            # split_task_env 已把敏感名（含 GRAPE_SESSION_TMP_KEY）挪进 _task_env_items，
            # 以 items 打底 + env 覆盖才能拿到完整决策视图（同 _stream_acp）。
            _fact_src = dict(_task_env_items)
            _fact_src.update(env)
            for _k, _v in session_tmpdir_fact_items(_fact_src).items():
                _task_env_items.setdefault(_k, _v)
        except Exception as _sfe:
            log.warning(f"{label}session tmpdir fact items failed: {_sfe}")
    # ：仅注入 GRAPE_AUTH_FILE 时归一导出 GRAPE_SESSION_TOKEN（显式 token 优先）。
    normalize_session_token_env(env, source=f"{label}task env", cwd=cwd,
                                task_id=str(env.get("GRAPE_TASK_ID") or ""))
    # ：临时目录事件按引擎归属。
    env.setdefault("GRAPE_ENGINE_NAME", getattr(backend, "name", "") or "")
    from src.domains.runtime.engine.cli_env_guard import sanitize_engine_env
    sanitize_engine_env(env)
    _auth_file_channel = _backend_auth_file_channel(backend)
    _apply_runtime_env_contract(env, event_type=event_type, account=account,
                                repo_key=repo_key, label=label,
                                backend_name=(getattr(backend, "name", "") or ""),
                                event_seq=event_seq)
    _wb_block = _work_branch_missing_block_payload(
        env, label=label, backend_name=(getattr(backend, "name", "") or ""),
        event_type=event_type, event_seq=event_seq, repo_key=repo_key)
    if _wb_block:
        yield ("done", _wb_block)
        return

    _auth_file = None
    try:
        _prepare_env = getattr(backend, "prepare_env", None)
        if callable(_prepare_env):
            if _auth_state is not None:
                _auth_state["task_id"] = str(env.get("GRAPE_TASK_ID") or "")
                _auth_state["prepare_env_attempted"] = True
            _auth_file = _call_prepare_env(_prepare_env, env, cwd, _task_env_items)
            if _auth_state is not None:
                _auth_state["auth_file"] = _auth_file
                # ：记下本任务落盘的任务级 env 文件供 finally 显式删（同 _stream_acp）；
                # 只认本次确有过分离 + 前缀一致 + mtime 不早于本任务起点。
                if _file_channel:
                    _candidate = env.get(ENV_FILE_VAR) or ""
                    if _candidate and os.path.basename(_candidate).startswith(ENV_FILE_PREFIX):
                        try:
                            if os.path.getmtime(_candidate) >= _auth_state["started_at"] - 1:
                                _auth_state["task_env_file"] = _candidate
                        except OSError as _mtime_err:
                            log.debug(f"task env file mtime probe skipped: "
                                      f"{type(_mtime_err).__name__}: {_mtime_err}")
    except Exception as _pe:
        log.warning(f"{label}prepare_env failed: {_pe}")
    if _auth_file:
        ensure_auth_file_shell_shim(env, cwd, source=f"{label}task env",
                                    task_id=str(env.get("GRAPE_TASK_ID") or ""))

    # ：prepare_env 之后才记录，清单才包含它落盘的
    # GRAPE_AUTH_FILE / GRAPE_TASK_ENV_FILE 等最终注入键。
    _log_task_env_keys(env, label=label,
                       backend_name=(getattr(backend, "name", "") or ""))

    # ：唯一发布点（同 _stream_acp）；只认 prepare_env 返回值。
    _publish_auth_ready(env, cwd=cwd, file_channel=_auth_file_channel,
                        auth_file=_auth_file, label=label,
                        backend_name=(getattr(backend, "name", "") or ""))
    # ：发布后立即自检认证契约（AUTH_FILE / AUTH_READY / token 三通道），不满足只告警不阻断。
    _auth_contract = _check_auth_env_contract(
        env, file_channel=_auth_file_channel, label=label,
        backend_name=(getattr(backend, "name", "") or ""), required=_require_token)
    _gate = _session_preflight_gate(env, _require_token, _auth_contract)
    if _gate is not None:
        log.error(f"{label}{getattr(backend, 'name', '') or 'agent'} {_gate['reason']}")
        yield ("done", _session_preflight_failed_done(
            session_id, _gate["error_code"], _gate["reason"]))
        return

    _guard_path = _attach_session_tmpdir_guard(env, cwd, label)
    if _guard_path and _auth_state is not None:
        _auth_state["task_env_file"] = _guard_path

    try:
        from src.kernel.config import replace_skill_dir_placeholders
        prompt = replace_skill_dir_placeholders(prompt)
    except Exception:
        pass

    _tokens = [t for t in (bot_token, user_token) if t]


    from src.domains.runtime.engine.os_adapter import find_cli, is_shell_wrapper
    agent_cmd = find_cli(backend.binary)
    if not agent_cmd:
        log.error(f"{label}{backend.name} CLI not found in PATH")
        from src.domains.runtime.agents.failure_info import (
            SESSION_START_SPAWN_FAILED, session_start_failure_entry)
        _not_found_msg = f"{backend.name} not found"
        yield ("done", {
            "exit_code": -1, "text": "", "oc_session_id": session_id,
            "errors": [_not_found_msg], "stderr": "",
            "error_code": SESSION_START_SPAWN_FAILED,
            "diagnostics": [session_start_failure_entry(
                SESSION_START_SPAWN_FAILED, _not_found_msg)],
        })
        return
    if is_shell_wrapper(agent_cmd):
        log.warning(
            f"{label}{backend.name} CLI resolved to shell wrapper '{agent_cmd}' "
            f"(.cmd/.bat): multi-line prompts may be truncated on Windows "
            f"(issue #351); prompt_via_stdin={backend.prompt_via_stdin}; "
            f"prefer installing the engine's .exe"
        )

    _exit_evidence: dict = {"binary": agent_cmd, "argv": [], "stderr_full": "",
                            "stdout_tail": [], "stderr_truncated": False}

    def _record_engine_exit_for(done_payload):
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

    def _run_once(use_session_id: str, attempt: int = 1, timeout=None):
        _max_exec = max_exec_seconds
        if timeout is not None:
            try:
                _lim = float(timeout)
                _max_exec = (_lim if not _max_exec
                             else min(float(_max_exec), _lim))
            except (TypeError, ValueError):
                pass
        _prepare = getattr(backend, "prepare_prompt", None)
        if _prepare is None:
            with contextlib.nullcontext(prompt) as invocation_prompt:
                yield from _run_once_impl(use_session_id, invocation_prompt, _text_sep=_text_sep, _tokens=_tokens, agent_cmd=agent_cmd, backend=backend, cwd=cwd, env=env, label=label, max_exec_seconds=_max_exec, prompt=prompt, attempt=attempt)
        else:
            with _prepare(prompt, cwd) as invocation_prompt:
                yield from _run_once_impl(use_session_id, invocation_prompt, _text_sep=_text_sep, _tokens=_tokens, agent_cmd=agent_cmd, backend=backend, cwd=cwd, env=env, label=label, max_exec_seconds=_max_exec, prompt=prompt, attempt=attempt)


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
                diagnostics=_engine_diag_fields(_first_session_run),
                retry_attempt=1, retry_outcome=_session_outcome)
            done.setdefault("diagnostics", [])
            done["diagnostics"] = list(done["diagnostics"]) + [_session_rec]
            log_engine_anomaly(
                f"{label}{backend.name} session retry {_session_outcome} "
                f"(final exit={done.get('exit_code')})",
                backend_name=backend.name, exit_code=done.get("exit_code"),
                kind="session_retry_result")

    _waf_handled = False
    if _done_cloudwaf_block(done).get("blocked"):
        _waf_handled = True
        log.warning(f"{label}{backend.name} CloudWAF 418 blocked LLM response, "
                    f"retrying in-process with session preserved")
        _waf_budget = min(
            _CLOUDWAF_RETRY_BUDGET_SECONDS,
            max(0.0, float(max_exec_seconds or 0)
                - (time.monotonic() - _exec_started)))
        for _we, _wd in _retry_cloudwaf_once_inprocess(
                lambda _sid, timeout=None: _run_once(_sid, timeout=timeout),
                done, session_id, label=label, budget_seconds=_waf_budget):
            if _we == "done":
                done = _wd
            else:
                yield (_we, _wd)

    # ── ：零输出瞬退受控重试（最多 1 次）──
    # 仅当「非零退出 + parsed_count==0 + stderr 空 + 耗时 <60s」时重试；有真实
    # stderr/长耗时/有帧无终态一律不重试，避免对真实错误做无效重试。
    # 幂等：重试复用同一事件执行（event_active_guard 已原子抢占），不新建事件/
    # 不重复调度；只追加 attempt 标记，usage/task_messages 由各轮自身事件流驱动。
    _zero_output_transient = (
        backend.name == "atomcode"
        and not _waf_handled
        and done.get("error_code") == "ENGINE_EXITED_NO_OUTPUT"
        and done.get("exit_code", 0) != 0
        and (done.get("parsed_count") or 0) == 0
        and not (done.get("stderr") or "").strip()
        and (done.get("duration_ms") or 0) < 60000
    )
    if _zero_output_transient:
        _first_attempt = {
            "first_exit_code": done.get("exit_code"),
            "first_parsed_count": done.get("parsed_count") or 0,
            "first_reader_total": done.get("reader_total") or 0,
            "first_stderr_bytes": (done.get("evidence") or {}).get("stderr_bytes", 0),
            "first_duration_ms": done.get("duration_ms") or 0,
        }
        _first_runtime_health = done.get("runtime_health") or ""
        log.warning(f"{label}{backend.name} zero-output transient exit="
                    f"{done.get('exit_code')} (parsed=0 stderr=0 "
                    f"duration={done.get('duration_ms')}ms), retrying once")
        run_gen_z = _run_once("", attempt=2)
        done_z = None
        for evt_type, data in run_gen_z:
            if evt_type == "done":
                done_z = data
            else:
                yield (evt_type, data)
        if done_z is not None:
            done = done_z
            done["attempt"] = 2
            if _first_runtime_health and not done.get("runtime_health"):
                done["runtime_health"] = _first_runtime_health
            if isinstance(done.get("evidence"), dict):
                done["evidence"].update(_first_attempt)
                done["evidence"]["attempt"] = 2

    _abrupt_exit = (
        backend.name != "atomcode"
        and not _waf_handled
        and done.get("exit_code", 0) != 0
        and not (done.get("stderr") or "").strip()
        and (done.get("parsed_count") or 0) >= 1
        and not session_missing
        and str(done.get("engine_failure_category") or "") not in (
            ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR,
            ENGINE_FAILURE_CATEGORY_ENGINE_CRASH)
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
            _abrupt_notes = [e for e in (done.get("errors") or [])
                             if e.startswith(("OOM kill (", "killed by SIGKILL"))]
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
                diagnostics=_engine_diag_fields(
                    _first_run,
                    engine_failure_category=_first_run.get(
                        "engine_failure_category", ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY),
                    engine_failure_action=_first_run.get(
                        "engine_failure_action", ENGINE_FAILURE_ACTION_RETRY_ONCE)),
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

    if (model_retry_max > 0 and not session_missing and not _abrupt_exit
            and not _waf_handled
            and done.get("exit_code", 0) != 0
            and not (done.get("text") or "").strip()
            and str(done.get("engine_failure_category") or "")
            != ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR):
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
                if str(done.get("engine_failure_category") or "") == \
                        ENGINE_FAILURE_CATEGORY_PROMPT_PARAM_ERROR:
                    break
                try:
                    _mf_retry = classify_model_failure(
                        " ".join(done.get("errors") or []) + " " + (done.get("stderr") or ""),
                        done.get("exit_code"))
                except Exception:
                    break
                if _mf_retry.get("category") not in RETRYABLE_CATEGORIES:
                    break

    def _is_invalid_completion(d: dict) -> bool:
        return (
            d.get("exit_code", 0) == 0
            and (d.get("text") or "").strip() == ""
        )

    _invalid_done = _is_invalid_completion(done)

    def _record_invalid_retry(target, first, *, retry_outcome, side_effects,
                              error_class=""):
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
            side_effects=side_effects, error_class=error_class,
            retriable=bool(error_class))
        target.setdefault("diagnostics", [])
        target["diagnostics"] = list(target["diagnostics"]) + [record]

    if _invalid_done and not session_missing:
        from src.domains.runtime.engine.transient_retry import EMPTY_OUTPUT
        _tc = done.get("text_count") or 0
        _kc = done.get("tool_count") or 0
        if backend.name == "atomcode":
            _first_invalid = done
            _retry_outcome = "no-retry"
            _retry_done = None
            _text_total = _tc
            _tool_total = _kc
            _side_effects = _side_effects_from_counts(_text_total, _tool_total)
            _recovered = False
            if _tc == 0 and _kc == 0:
                log_engine_anomaly(
                    f"{label}{backend.name} invalid completion: exit=0 with 0 text/0 tool, "
                    f"retrying once with session preserved",
                    backend_name=backend.name, exit_code=0,
                    kind="atomcode_invalid_completion_retry")
                _retry_session = done.get("oc_session_id") or session_id
                _retry_outcome = "error"
                _side_effects = "unknown"
                _retry_done = yield from _run_once_passthrough(
                    _run_once, _retry_session)
                if _retry_done is not None:
                    _still_invalid = _is_invalid_completion(_retry_done)
                    _retry_failed = _retry_done.get("exit_code", 0) != 0
                    _recovered = (not _still_invalid) and not _retry_failed
                    _retry_outcome = ("recovered" if _recovered
                                      else ("still_invalid" if _still_invalid
                                            else "still_failed"))
                    _text_total, _tool_total = _merge_completion_counts(
                        _first_invalid, _retry_done)
                    _side_effects = _side_effects_from_counts(
                        _text_total, _tool_total)
                    done = _retry_done
            if _recovered:
                _record_invalid_retry(
                    done, _first_invalid,
                    retry_outcome=_retry_outcome,
                    side_effects=_side_effects)
                done.setdefault("errors", [])
                done["errors"] = list(done["errors"]) + [
                    "recovered after AtomCode empty completion auto-retry "
                    "(session preserved)"]
                yield ("done", done)
                return
            _finalize_atomcode_empty_completion(
                done, _first_invalid, backend_name=backend.name, label=label,
                retry_done=_retry_done, retry_outcome=_retry_outcome,
                side_effects=_side_effects, text_total=_text_total,
                tool_total=_tool_total)
            yield ("done", done)
            return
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
                from src.domains.runtime.engine.transient_retry import EMPTY_OUTPUT
                _record_invalid_retry(done3, _first_invalid,
                                      retry_outcome=_outcome,
                                      side_effects=_side_effects,
                                      error_class=EMPTY_OUTPUT if _still_invalid else "")
                if _still_invalid:
                    done3.setdefault("errors", []).append(
                        "invalid completion: engine exited 0 with empty output after "
                        "one auto-retry (model stream anomaly)")
                    done3["exit_code"] = 1
                    done3["engine_failure_category"] = ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY
                    done3["engine_failure_action"] = ENGINE_FAILURE_ACTION_RETRY_ONCE
                    log_engine_anomaly(
                        f"{label}{backend.name} invalid completion retry still empty, "
                        f"marking terminal failure (side_effects={_side_effects})",
                        backend_name=backend.name, exit_code=1,
                        kind="invalid_completion_retry_result")
                done = done3
        else:
            done.setdefault("errors", []).append(
                f"engine exited 0 with empty text after {_tc} text/{_kc} tool events "
                f"(suspected model stream anomaly, manual re-dispatch advised)")
            record = engine_anomaly_record(
                message=(f"{backend.name} invalid completion: exit=0 with empty text "
                         f"after {_tc} text/{_kc} tool events, no auto-retry"),
                backend_name=backend.name, exit_code=0,
                parsed_count=done.get("parsed_count"), text_count=_tc, tool_count=_kc,
                diagnostics=_engine_diag_fields(
                    done,
                    engine_failure_category=ENGINE_FAILURE_CATEGORY_MODEL_STREAM_ANOMALY,
                    engine_failure_action=ENGINE_FAILURE_ACTION_RETRY_ONCE),
                retry_outcome="no-retry", error_class=EMPTY_OUTPUT, retriable=True)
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
    attempt=int,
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
    _recent_tool_call=object,
    step_count=int,
    use_session_id=str,
)


class ExecutionContext:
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
        "_recent_tool_call",
        "_line_queue",
        "_line_queue_lock",
        "_log_tail",
        "_now",
        "_oom_kill_baseline",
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
        "_sbx_guard",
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
        "attempt",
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
            ctx.backend._serve_port = ctx._serve_port
        except Exception as _pe_err:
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
    if hasattr(os, "getpgid"):
        ctx._popen_kwargs["start_new_session"] = True

    ctx._proc_env = ctx._serve_env

    

def _make_bwrap_guard(ctx):
    task_id = str((getattr(ctx, "env", None) or {}).get("GRAPE_TASK_ID") or "").strip()
    if not task_id:
        return None
    try:
        from src.domains.runtime.agents.sandbox.backends.bwrap import BwrapSandbox
        from src.domains.runtime.agents.sandbox.alert import AlertEngine
        from src.domains.runtime.agents.sandbox.isolation.network import NullNetworkIsolation
        from src.domains.runtime.agents.sandbox.isolation.resource import NullResourceLimiter
        from src.domains.runtime.agents.sandbox.isolation.seccomp import NullSeccompProgram
        guard = BwrapSandbox(
            cwd=ctx.cwd, exec_backend=ctx.backend.name, task_id=task_id,
            network=NullNetworkIsolation(), limiter=NullResourceLimiter(),
            seccomp=NullSeccompProgram(), alert_engine=AlertEngine(),
            engine_type="")
        guard.__enter__()
        return guard
    except Exception as e:
        log.warning(f"{ctx.label}bwrap process guard init failed: {e}")
        return None


def _release_sbx_guard(ctx):
    guard = getattr(ctx, "_sbx_guard", None)
    if guard is None:
        return
    ctx._sbx_guard = None
    try:
        guard._unregister_security_breaker()
    except Exception as e:
        log.debug(f"{ctx.label}bwrap process guard release failed: {e}")


def _run_once_start(ctx):
    yield from ()
    _rg_surv = ctx._rg_surv
    _sbx_on = ctx._sbx_on
    build_bwrap_cmd = ctx.build_bwrap_cmd
    ctx._cmd = [ctx.agent_cmd] + ctx.args
    _release_sbx_guard(ctx)
    try:
        from src.domains.runtime.agents.sandbox import sandbox_enabled
        _sbx_on = sandbox_enabled(ctx.backend.name)
    except Exception as _sbx_e:
        log.warning(f"{ctx.label}{ctx.backend.name} sandbox criterion import "
                    f"failed, fail-closed to sandbox-on: {_sbx_e}")
        _sbx_on = True
    if _sbx_on:
        try:
            from src.domains.runtime.agents.sandbox import build_bwrap_cmd
            ctx._wrap = build_bwrap_cmd(ctx.cwd, backend_name=ctx.backend.name)
            if ctx._wrap:
                if ctx.backend.name == "atomcode":
                    ctx._wrap = ctx._wrap[:-1] + ["--ro-bind", ctx.invocation_prompt, ctx.invocation_prompt, "--"]
                ctx._cmd = ctx._wrap + ctx._cmd
                log.info(f"{ctx.label}{ctx.backend.name} sandboxed via bwrap (cwd={ctx.cwd})")
                ctx._sbx_guard = _make_bwrap_guard(ctx)
        except Exception as _bw_e:
            _note_bwrap_fail_once(
                f"{ctx.label}{ctx.backend.name} bwrap wrap failed, running unsandboxed: {_bw_e}")

    ctx._proc_env = env_policy.build_agent_env(ctx._serve_env)

    if ctx._sbx_guard is not None:
        ctx.proc = ctx._sbx_guard.spawn(
            ctx._cmd,
            stdin=ctx.stdin_pipe, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=ctx.cwd, env=ctx._proc_env, bufsize=0, **ctx._popen_kwargs
        )
    else:
        ctx.proc = spawn_popen(
            ctx._cmd,
            stdin=ctx.stdin_pipe, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=ctx.cwd, env=ctx._proc_env, bufsize=0, **ctx._popen_kwargs
        )
    _track_proc(ctx.proc, backend=ctx.backend.name, cwd=ctx.cwd)
    try:
        from src.domains.runtime.engine import repogit as _rg_surv
        if hasattr(os, "getpgid"):
            _rg_surv.register_workspace_child_pgid(ctx.cwd, os.getpgid(ctx.proc.pid))
    except Exception as _cs_e:
        log.debug(f"{ctx.label}workspace child survival register skipped: {_cs_e}")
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
    ctx.error_frames = []
    ctx.diagnostics = []

    def _record_error(entry, synthetic: bool = False) -> None:
        if isinstance(entry, dict):
            text = _redact(str(entry.get("message") or ""), ctx._tokens)
            ctx.frame: dict = {"message": text}
            for _key in _FRAME_STRUCTURED_KEYS:
                _val = entry.get(_key)
                if _val is not None and str(_val).strip():
                    ctx.frame[_key] = _val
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
            ctx.diagnostics.append(_bound_diag_record(ctx.frame))
        else:
            ctx.error_frames.append(ctx.frame)
    ctx._terminal_seen = False
    ctx._usage_seen = False
    ctx._usage_fallback = None
    ctx._log_tail = []
    ctx.step_count = 0
    ctx._last_output = time.monotonic()
    ctx._run_started_at = time.monotonic()
    try:
        from src.domains.runtime.agents.termination_attribution import (
            collect_cgroup_evidence)
        _cg_start = collect_cgroup_evidence()
        _events_start = _cg_start.get("memory_events")
        ctx._oom_kill_baseline = (
            _events_start.get("oom_kill")
            if isinstance(_events_start, dict) else None)
    except Exception:
        ctx._oom_kill_baseline = None
    ctx._last_tool_call = None
    ctx._recent_tool_call = None
    ctx._last_reasoning = None
    _reader_total = 0
    ctx._text_count = 0
    ctx._tool_count = 0
    try:
        from src.domains.runtime.engine import timeout_policy as _tp
        ctx._policy = _tp.resolve_policy_for_injection(task=None, task_env=ctx.env)
        ctx._policy_silent = float(ctx._policy["silent_window"])
        # F3：窗口/tier 解析与云沙箱分支同源（_resolve_cloud_silent_window
        # 单一实现，显式值经 _positive_float 归一）；心跳派生在调用侧单独处理。
        ctx._silent_window, ctx._timeout_tier = _resolve_cloud_silent_window(
            ctx.env, ctx.max_exec_seconds)
        ctx._heartbeat_interval = _tp.derive_heartbeat_interval(
            ctx._silent_window, ctx.env.get("RUNTIME_HEARTBEAT_INTERVAL")
            or os.environ.get("RUNTIME_HEARTBEAT_INTERVAL"))
    except Exception:
        _tp = None
        ctx._silent_window, ctx._timeout_tier = _resolve_cloud_silent_window(
            ctx.env, ctx.max_exec_seconds)
        ctx._heartbeat_interval = 0.0
    ctx._heartbeat_enabled = ctx._heartbeat_interval >= 1.0
    ctx._last_heartbeat = time.monotonic()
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
    if _tp is not None:
        ctx._progress_window = _tp.progress_inflight_threshold(
            ctx._silent_window, ctx._silent_extend_cap)
    else:
        ctx._progress_window = max(ctx._silent_window * 3.0,
                               ctx._silent_window + 2.0 * ctx._silent_extend_cap)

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

    ctx._stderr_tail = _StderrTailBuffer(_stderr_tail_bytes_for(ctx.env))
    def _stderr_reader():
        try:
            for raw_line in iter(ctx.proc.stderr.readline, b""):
                ctx._stderr_tail.append(raw_line.decode("utf-8", errors="replace"))
        except Exception:
            pass
    ctx._stderr_thread = threading.Thread(target=_stderr_reader, daemon=True)
    ctx._stderr_thread.start()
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
            ctx._last_output = time.monotonic()
            for raw_line in ctx.raw_lines:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                _push_log_tail(ctx._log_tail, line)
                ctx.parsed = ctx.backend.parse_output(line)
                if ctx.parsed is None:
                    ctx._raw_count += 1
                    if "session not found" in line.lower():
                        _record_error(line)
                        yield ("raw", _redact(line, ctx._tokens))
                    continue
                ctx._parsed_count += 1
                ctx._terminal_seen = (ctx._terminal_seen or ctx.parsed.get("terminal", False)
                                   or bool(ctx.parsed.get("recoverable")))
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
                    ctx._last_reasoning = time.monotonic()
                    yield ("reasoning", _redact(ctx.parsed["text"], ctx._tokens))
                elif ctx.et == "tool_use":
                    ctx._tool_count += 1
                    ctx._last_tool_call = time.monotonic()
                    _tool_event = {
                        "tool": ctx.parsed.get("tool", ""),
                        "input": ctx.parsed.get("input", {}),
                    }
                    _denied, _deny_reason = _runtime_tool_denial(
                        _tool_event,
                        str((ctx.env or {}).get("GRAPE_TASK_ID") or ctx.new_session_id or ""),
                        f"{ctx.label}{ctx.backend.name} ")
                    if _denied:
                        _safe_terminate(ctx.proc, f"{ctx.label}{ctx.backend.name}")
                        _release_sbx_guard(ctx)
                        yield ("done", _policy_denied_done(
                            ctx.new_session_id, f"dangerous command: {_deny_reason}",
                            COMMAND_BLOCKED_ERROR_CODE))
                        return
                    _tool_input = _redact(
                        json.dumps(ctx.parsed.get("input", {}), ensure_ascii=False,
                                   default=str),
                        ctx._tokens)
                    ctx._recent_tool_call = {
                        "tool": _truncate_head(str(ctx.parsed.get("tool") or ""),
                                               _engine_diag_tool_name_limit()),
                        "input": _truncate_head(_tool_input,
                                                _engine_diag_tool_input_limit()),
                    }
                    yield ("tool_use", {
                        "tool": ctx.parsed.get("tool", ""),
                        "input": _tool_input,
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
                    ctx._txt = ctx.parsed.get("text", "")
                    if ctx._txt:
                        yield (ctx.et, _redact(ctx._txt, ctx._tokens))
                    if ctx.et == "session" and ctx.parsed.get("sessionID"):
                        ctx.new_session_id = ctx.parsed["sessionID"]
                else:
                    yield ("other", ctx.et)
        elif _reader_done:
            log.info(f"{ctx.label}{ctx.backend.name} loop break on reader EOF: raw={ctx._raw_count} parsed={ctx._parsed_count} total_lines={_reader_total}")
            break
        else:
            ctx._now = time.monotonic()
            ctx._proc_alive = ctx.proc.poll() is None
            ctx._heartbeat_age = (None if not ctx._heartbeat_enabled
                              else ctx._now - ctx._last_heartbeat)
            if (ctx._heartbeat_enabled and ctx._proc_alive
                    and ctx._now - ctx._last_heartbeat >= ctx._heartbeat_interval):
                ctx._silent_before_hb = ctx._now - ctx._last_output
                ctx._last_heartbeat = ctx._now
                ctx._heartbeat_age = 0.0
                yield ("heartbeat", {
                    "ts": round(time.time(), 3),
                    "silent_sec": round(ctx._silent_before_hb, 3),
                    "heartbeat_interval": ctx._heartbeat_interval,
                    "tier": ctx._timeout_tier,
                    "step_count": ctx.step_count,
                    "tool_count": ctx._tool_count,
                })
            ctx.elapsed_silent = ctx._now - ctx._last_output
            if ctx.elapsed_silent > ctx._silent_window:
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
                    _remaining_extend = max(
                        0.0, ctx._silent_extend_cap - ctx._silent_extend_total)
                    _extend_granted = min(ctx.elapsed_silent, _remaining_extend)
                    ctx._silent_extend_total += _extend_granted
                    _extend_carry = max(0.0, ctx.elapsed_silent - _extend_granted)
                    ctx._last_output = ctx._now - _extend_carry
                    log.info(f"{ctx.label}{ctx.backend.name} silent {ctx.elapsed_silent:.0f}s but process alive, "
                             f"extending window (granted={_extend_granted:.0f}s, "
                             f"total_extend={ctx._silent_extend_total:.0f}s)")
                    time.sleep(0.1)
                    continue
                log.warning(f"{ctx.label}{ctx.backend.name} no output for {ctx._silent_window:.0f}s"
                            f"(extend_total={ctx._silent_extend_total:.0f}s, "
                            f"reason={ctx._silence_reason}), terminating")
                if not _safe_terminate(ctx.proc, f"{ctx.label}{ctx.backend.name}"):
                    _record_error(f"{ctx.backend.name} terminate failed", synthetic=True)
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
                        ctx._last_output = time.monotonic()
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
                            ctx._terminal_seen = (ctx._terminal_seen or ctx._parsed.get("terminal", False)
                                   or bool(ctx._parsed.get("recoverable")))
                            if ctx._parsed.get("usage_total"):
                                ctx._usage_fallback = ctx._parsed["usage_total"]
                            if ctx._parsed["type"] == "error":
                                _record_error(ctx._parsed)
                        if ctx._parsed["type"] == "text":
                            ctx.collected_text.append(ctx._parsed["text"])
                        elif ctx._parsed["type"] == "tool_use":
                            pass
                ctx._killed = "-9" if ctx._grace_tail.strip() == "" else "grace"
                ctx._grace_exit = -9 if not ctx._grace_tail.strip() else (ctx.proc.returncode if ctx.proc.returncode is not None else -1)
                if ctx.backend.name == "atomcode":
                    if not ctx._terminal_seen:
                        _record_error("AtomCode JSONL ended without a terminal event", synthetic=True)
                    if ctx.error_events and ctx._grace_exit == 0:
                        ctx._grace_exit = 1
                log.info(f"{ctx.label}{ctx.backend.name} hang fallback: tail_chars={len(ctx._grace_tail)} outcome={ctx._killed}")
                from src.domains.runtime.agents.failure_attribution import timeout_error_text
                try:
                    ctx._progress_snapshot = _tp.build_progress_snapshot(
                        ctx.cwd, ctx._text_sep.join(ctx.collected_text), ctx.step_count, ctx._tool_count)
                except Exception as e:
                    ctx._progress_snapshot = None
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
                    "error_frames": list(ctx.error_frames),
                    "diagnostics": _bound_diagnostics(
                        list(ctx.diagnostics) + (
                            [{"message": ctx._timeout_txt, "synthetic": True}]
                            if ctx._timeout_txt else [])),
                    "stderr": _redact(ctx._stderr_tail.text(), ctx._tokens),
                    "backend": ctx.backend.name, "parsed_count": ctx._parsed_count,
                    "text_count": ctx._text_count, "tool_count": ctx._tool_count,
                    "progress_snapshot": _redact_progress_snapshot(
                        ctx._progress_snapshot, ctx._tokens),
                    "timeout_tier": ctx._timeout_tier,
                })
                _reap_and_close_proc(ctx.proc, f"{ctx.label}{ctx.backend.name}")
                _release_sbx_guard(ctx)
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


def _executor_obs_span(name: str, attrs: dict | None = None):
    """A13: trace span; worker closure may lack otel -> no-op, never block."""
    try:
        from src.kernel.otel import feature_span
    except ImportError as _e:
        log.debug("executor otel span unavailable: %s", type(_e).__name__)
        return contextlib.nullcontext()
    return feature_span(name, attrs)


def _executor_obs_profile(labels: dict):
    """A13: profile tags; profiling unavailable -> no-op, never block."""
    try:
        from src.kernel.profiling import feature_profile
    except ImportError as _e:
        log.debug("executor profile unavailable: %s", type(_e).__name__)
        return contextlib.nullcontext()
    return feature_profile(labels)


def _record_engine_failure_classified(category: str, action: str,
                                      reason: str) -> None:
    try:
        from src.kernel.runtime_obs_metrics import (
            record_engine_failure_classified,
        )
    except ImportError as _e:
        log.debug("engine failure metrics unavailable: %s", type(_e).__name__)
        return
    record_engine_failure_classified(category, action, reason)


def _record_engine_anomaly_metric(backend: str, kind: str) -> None:
    try:
        from src.kernel.runtime_obs_metrics import record_engine_anomaly
    except ImportError as _e:
        log.debug("engine anomaly metrics unavailable: %s", type(_e).__name__)
        return
    record_engine_anomaly(backend, kind)


def _collect_engine_exit_diagnostics(ctx) -> dict:
    backend_name = str(ctx.backend.name or "")
    attrs = {"feature": "executor",
             "operation": "engine_failure_diagnostics",
             "backend": backend_name}
    with _executor_obs_span("executor.engine_failure_diagnostics", attrs), \
            _executor_obs_profile({"feature": "executor",
                                   "operation": "engine_failure_diagnostics",
                                   "backend": backend_name}):
        out = _collect_engine_exit_diagnostics_impl(ctx)
        _record_engine_failure_classified(
            str(out.get("engine_failure_category") or ""),
            str(out.get("engine_failure_action") or ""),
            str(out.get("engine_failure_reason") or ""))
        return out


def _collect_engine_exit_diagnostics_impl(ctx) -> dict:
    signal_name = ""
    if isinstance(ctx._termination_attr, dict):
        signal_name = str(ctx._termination_attr.get("termination_signal") or "")
    if not signal_name:
        signal_name = signal_name_for_exit(ctx._exit_code)
    state_db_probe = (_probe_opencode_state_db()
                      if ctx.backend.name == "opencode" else {})
    tail_text = _redact("\n".join(ctx._log_tail), ctx._tokens)
    err_text = " ".join(str(e) for e in (ctx._final_errors or []))
    cls = classify_engine_failure(
        exit_code=ctx._exit_code, stderr=ctx.stderr_output,
        errors=err_text, parsed_count=ctx._parsed_count,
        text_count=ctx._text_count, state_db_probe=state_db_probe,
        signal_name=signal_name)
    return {
        "stdout_tail": _bound_diag_text(tail_text,
                                        limit=_engine_diag_stdout_tail_limit(),
                                        tail=True),
        "stderr_tail": _bound_diag_text(
            _redact(ctx.stderr_output, ctx._tokens),
            limit=_engine_diag_tail_limit(), tail=True),
        "signal": signal_name,
        "state_db_probe": state_db_probe,
        "recent_tool_call": (ctx._recent_tool_call
                             if isinstance(ctx._recent_tool_call, dict) else None),
        "engine_failure_category": str(cls.get("category") or ""),
        "engine_failure_action": str(cls.get("action") or ""),
        "engine_failure_reason": str(cls.get("reason") or ""),
    }


def _append_engine_anomaly(ctx, meta: dict, *, message: str, kind: str) -> None:
    backend_name = str(ctx.backend.name or "")
    attrs = {"feature": "executor", "operation": "engine_anomaly",
             "backend": backend_name, "kind": str(kind or "")}
    with _executor_obs_span("executor.engine_anomaly", attrs), \
            _executor_obs_profile({"feature": "executor",
                                   "operation": "engine_anomaly",
                                   "backend": backend_name}):
        ctx.diagnostics.append(engine_anomaly_record(
            message=message,
            backend_name=ctx.backend.name, exit_code=ctx._exit_code,
            parsed_count=ctx._parsed_count, text_count=ctx._text_count,
            tool_count=ctx._tool_count,
            termination_attr=ctx._termination_attr,
            diagnostics=meta,
            retry_outcome="no-retry"))
        log_engine_anomaly(
            f"{ctx.label}{ctx.backend.name} {message}",
            backend_name=ctx.backend.name, exit_code=ctx._exit_code, kind=kind)
        _record_engine_anomaly_metric(backend_name, str(kind or ""))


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
        ctx._stderr_thread.join(timeout=2)
        _reap_and_close_proc(ctx.proc, f"{ctx.label}{ctx.backend.name}")
        _release_sbx_guard(ctx)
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
                ctx._terminal_seen = (ctx._terminal_seen or ctx.parsed.get("terminal", False)
                                   or bool(ctx.parsed.get("recoverable")))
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
    ctx.stderr_output = ctx._stderr_tail.text()

    log.info(f"{ctx.label}{ctx.backend.name} done: exit={ctx.proc.returncode} text_len={len(ctx.full_text)} stderr={stderr_log_excerpt(ctx.stderr_output)!r}")
    _safe_terminate(ctx.proc, f"{ctx.label}{ctx.backend.name}")
    _untrack_proc(ctx.proc)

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


    ctx._exit_code = ctx.proc.returncode
    ctx._final_errors = list(ctx.error_events)
    ctx._completion_self_report = bool(
        ctx._exit_code > 0 and not ctx.error_frames
        and _has_completion_self_report(ctx.full_text, _runtime_agent_type(ctx.label)))
    _attr_code = -15 if ctx._exit_code == 143 else ctx._exit_code
    ctx._termination_attr = None
    if isinstance(_attr_code, int) and _attr_code < 0:
        from src.domains.runtime.agents.termination_attribution import (
            build_termination_attribution, has_structured_block_reason)
        _pre_block = has_structured_block_reason(
            list(ctx.error_frames or []) + list(ctx._final_errors or []))
        ctx._termination_attr = build_termination_attribution(
            _attr_code,
            had_output=bool(ctx.full_text.strip()),
            elapsed_seconds=time.monotonic() - ctx._run_started_at,
            oom_kill_baseline=ctx._oom_kill_baseline,
            has_structured_reason=_pre_block)

    def _diag(text: str) -> None:
        ctx._final_errors.append(text)
        ctx.diagnostics.append(_bound_diag_record(
            {"message": text, "synthetic": True}))

    _engine_diag_meta: dict = {
        "stdout_tail": "",
        "stderr_tail": "",
        "signal": "",
        "state_db_probe": {},
        "recent_tool_call": (ctx._recent_tool_call
                             if isinstance(ctx._recent_tool_call, dict) else None),
        "engine_failure_category": "",
        "engine_failure_action": "",
    }

    if ctx.backend.name == "atomcode":
        if not ctx._terminal_seen:
            _diag("AtomCode JSONL ended without a terminal event")
        if ctx._final_errors and ctx._exit_code == 0:
            ctx._exit_code = 1
    if not ctx._completion_self_report:
        from src.domains.runtime.agents.failure_attribution import process_exit_attribution
        ctx._exit_attr = process_exit_attribution(ctx._exit_code)
        if ctx._exit_attr:
            _diag(ctx._exit_attr)
        if ctx._exit_code != 0 and not ctx.full_text.strip():
            _diag(f"{ctx.backend.name} exited rc={ctx._exit_code}")
        if ctx._exit_code != 0:
            if ctx._exit_code == -9:
                _oom_ev = _verifiable_oom_evidence(ctx._termination_attr)
                if _oom_ev:
                    _diag(
                        f"OOM kill (cgroup memory.events oom_kill={_oom_ev['oom_kill']} "
                        f"delta, baseline={_oom_ev['oom_kill_baseline']}, "
                        f"total={_oom_ev['oom_kill_total']})")
                else:
                    _diag("killed by SIGKILL")
            _engine_diag_meta.update(_bound_diag_record(
                _collect_engine_exit_diagnostics(ctx)))
            _diag_cat = str(_engine_diag_meta.get("engine_failure_category") or "")
            _diag_act = str(_engine_diag_meta.get("engine_failure_action") or "")
            _tail_text = str(_engine_diag_meta.get("stdout_tail") or "")
            if not ctx.stderr_output.strip():
                if ctx._log_tail:
                    _diag(
                        "agent_logs tail (last 50 lines/4KB):\n" + _tail_text)
                _append_engine_anomaly(
                    ctx, _engine_diag_meta,
                    message=(f"abnormal exit={ctx._exit_code} with empty stderr "
                             f"(no engine last words; parsed={ctx._parsed_count} "
                             f"text={ctx._text_count} tool={ctx._tool_count}, "
                             f"supplemented errors from stdout tail "
                             f"({len(ctx._log_tail)} lines))"),
                    kind="empty_stderr")
            elif _diag_cat:
                _append_engine_anomaly(
                    ctx, _engine_diag_meta,
                    message=(f"exited rc={ctx._exit_code} ({_diag_cat}) "
                             f"action={_diag_act}"),
                    kind="engine_failure")
            _diag(f"{ctx.backend.name} argv: {_argv_evidence(ctx._cmd or (), ctx.prompt or '', ctx._tokens)}")
    if ctx._completion_self_report:
        ctx._final_errors = []
        ctx.diagnostics.clear()
        _engine_diag_meta["engine_failure_category"] = ""
        _engine_diag_meta["engine_failure_action"] = ""

    if ctx.backend.name == "atomcode" and not ctx._usage_seen and ctx._usage_fallback:
        yield ("usage", ctx._usage_fallback)
    ctx._progress_snapshot = None
    if _tp is None:
        log.debug(f"{ctx.label}{ctx.backend.name} progress tracker unavailable; "
                  f"failure exit={ctx._exit_code} carries no resumable snapshot")
    else:
        try:
            ctx._progress_snapshot = _tp.build_progress_snapshot(
                ctx.cwd, ctx._text_sep.join(ctx.collected_text), ctx.step_count, ctx._tool_count)
        except Exception as e:
            log.warning(
                f"{ctx.label}{ctx.backend.name} progress snapshot skipped on failure "
                f"exit={ctx._exit_code} (cwd={ctx.cwd}, tool_count={ctx._tool_count}): {e}")
    if ctx._termination_attr:
        from src.domains.runtime.agents.termination_attribution import (
            attribution_entry, attribution_summary)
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

    # ：退出收敛点无条件采集结构化证据包，并判定引擎协议失败面。
    _duration_ms = int((time.monotonic() - ctx._run_started_at) * 1000)
    _evidence_error_code = ""
    _evidence_error_type = ""
    _runtime_health = ""
    if ctx.backend.name == "atomcode":
        _evidence_error_code, _evidence_error_type = _classify_atomcode_failure(
            exit_code=ctx._exit_code, parsed_count=ctx._parsed_count,
            terminal_seen=ctx._terminal_seen)
        if _evidence_error_code == "ENGINE_EXITED_NO_OUTPUT" and ctx.attempt <= 1:
            _runtime_health = record_runtime_zero_output(ctx.env)["runtime_health"]
    _evidence = _build_failure_evidence(
        exit_code=ctx._exit_code, duration_ms=_duration_ms,
        reader_total=_reader_total, parsed_count=ctx._parsed_count,
        stderr_output=ctx.stderr_output, log_tail=ctx._log_tail, launch_args=ctx.args,
        tokens=ctx._tokens, terminal_seen=ctx._terminal_seen,
        atomcode_version=(_atomcode_cli_version(ctx.env, ctx.backend.binary)
                          if ctx.backend.name == "atomcode" else ""),
        attempt=ctx.attempt, error_code=_evidence_error_code,
        runtime_health=_runtime_health)
    _done_payload = {
        "exit_code": ctx._exit_code, "text": _redact(ctx.full_text, ctx._tokens),
        "oc_session_id": ctx.new_session_id,
        "errors": ctx._final_errors, "stderr": _redact(ctx.stderr_output, ctx._tokens),
        "progress_snapshot": _redact_progress_snapshot(
            ctx._progress_snapshot, ctx._tokens),
        "error_frames": list(ctx.error_frames),
        "diagnostics": _bound_diagnostics(list(ctx.diagnostics)),
        "stdout_tail": _bound_diag_text(
            _redact("\n".join(ctx._log_tail), ctx._tokens),
            limit=_engine_diag_stdout_tail_limit(), tail=True),
        "stderr_tail": _engine_diag_meta["stderr_tail"],
        "signal": _engine_diag_meta["signal"],
        "state_db_probe": _bound_diag_record(_engine_diag_meta["state_db_probe"]),
        "recent_tool_call": _bound_diag_record(
            _engine_diag_meta["recent_tool_call"]),
        "engine_failure_category": _engine_diag_meta["engine_failure_category"],
        "engine_failure_action": _engine_diag_meta["engine_failure_action"],
        "termination_attribution": ctx._termination_attr,
        "backend": ctx.backend.name, "reader_total": _reader_total, "parsed_count": ctx._parsed_count,
        "text_count": ctx._text_count, "tool_count": ctx._tool_count,
        "duration_ms": _duration_ms, "evidence": _evidence, "attempt": ctx.attempt,
    }
    if _evidence_error_code:
        _done_payload["error_code"] = _evidence_error_code
        _done_payload["error_type"] = _evidence_error_type
        _done_payload["phase"] = "engine_protocol"
    if _runtime_health:
        _done_payload["runtime_health"] = _runtime_health
    _release_sbx_guard(ctx)
    yield ("done", _done_payload)
    ctx._diag = _diag
    ctx._reader_total = _reader_total
    ctx._record_error = _record_error
    ctx._tp = _tp
    ctx.build_termination_attribution = build_termination_attribution
    ctx.process_exit_attribution = process_exit_attribution

EXEC_CONTEXT_STAGE_FUNCS = (_run_once_env, _run_once_start, _run_once_stream,
                            _run_once_stream_2, _run_once_terminal)


def _run_once_impl(use_session_id, invocation_prompt, _text_sep=None, _tokens=None, agent_cmd=None, backend=None, cwd=None, env=None, label=None, max_exec_seconds=None, prompt=None, attempt=1):
    ctx = ExecutionContext(_text_sep=_text_sep, _tokens=_tokens, agent_cmd=agent_cmd, backend=backend, cwd=cwd, env=env, invocation_prompt=invocation_prompt, label=label, max_exec_seconds=max_exec_seconds, prompt=prompt, use_session_id=use_session_id, attempt=attempt)
    
    try:
        for _seg in EXEC_CONTEXT_STAGE_FUNCS:
            yield from _seg(ctx)
            if ctx._halt:
                ctx._halt = False
                return
    finally:
        _release_sbx_guard(ctx)




def stream_opencode(prompt, cwd, oc_session_id, event_type="", bot_token="", agent_name=""):
    yield from stream_agent(prompt, cwd, oc_session_id, event_type, backend_name="opencode", bot_token=bot_token, agent_name=agent_name)


async def consume_stream_async(prompt: str, cwd: str, session_id: str = "",
                               event_type: str = "", backend_name: str = "opencode",
                               account: str = "", user_id: int = 0,
                               env_extra: dict | None = None,
                               bot_token: str = "", user_token: str = "",
                               agent_name: str = "", agent_label: str = "",
                               repo_key: str = "") -> AsyncGenerator:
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


def is_cloud_sandbox(sandbox) -> bool:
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

    def __init__(self, pty_handle):
        self._pty = pty_handle
        self._collected = []
        self._exit_code = None

    def stream_stdout(self):
        for chunk in self._pty:
            if isinstance(chunk, bytes):
                text = chunk.decode("utf-8", errors="replace")
            else:
                text = str(chunk)
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            self._collected.append(text)
            yield text

    def iter_events(self):
        import json as _json
        buf = ""
        for chunk in self._pty:
            if isinstance(chunk, bytes):
                text = chunk.decode("utf-8", errors="replace")
            else:
                text = str(chunk)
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
        try:
            self._exit_code = self._pty.wait()
        except Exception as e:
            err_str = str(e)
            log.warning(f"PTY wait returned error: {err_str}")
            import re
            m = re.search(r'exit (?:status|code) (\d+)', err_str)
            self._exit_code = int(m.group(1)) if m else -1
        from src.domains.runtime.agents.sandbox.types import CommandResult
        return CommandResult(
            exit_code=self._exit_code,
            stdout="".join(self._collected),
            stderr="",
        )

    def poll(self):
        if self._exit_code is not None:
            return self._exit_code
        inner = getattr(self._pty, "_h", None) or self._pty
        p = getattr(inner, "poll", None)
        if callable(p):
            try:
                return p()
            except Exception:
                pass
        ec = getattr(inner, "exit_code", None)
        if ec is not None and not callable(ec):
            return ec
        return None

    @property
    def poll_authoritative(self):
        inner = getattr(self._pty, "_h", None) or self._pty
        if callable(getattr(inner, "poll", None)):
            return True
        ec = getattr(inner, "exit_code", None)
        return ec is not None and not callable(ec)

    def kill(self):
        self._pty.kill()

    @property
    def pid(self):
        return self._pty.pid

    @property
    def exit_code(self):
        return self._exit_code


_ACP_CONTEXT_ENV_PREFIXES = ("REPO_", "GRAPE_")

def _is_sensitive_env_name(name: str) -> bool:
    from src.kernel.scene_custom_env import is_secret_name
    if is_secret_name(name):
        return True
    return str(name or "").upper().endswith(("_CREDENTIAL", "_TOKENS", "_KEYS"))


_ACP_CONTEXT_ENV_EXEMPT_KEYS = (
    "REPO_KEY",
)


def is_acp_context_env(name: str) -> bool:
    _n = str(name or "")
    if not _n.startswith(_ACP_CONTEXT_ENV_PREFIXES):
        return False
    from src.kernel.scene_custom_env import CUSTOM_ENV_ALLOW_KEY
    if _n == CUSTOM_ENV_ALLOW_KEY:
        return False
    if _n in _ACP_CONTEXT_ENV_EXEMPT_KEYS:
        return True
    return not _is_sensitive_env_name(_n)


_ACP_CONTEXT_ENV_KEYS = (
    "GRAPE_SESSION_TOKEN", "ACCOUNT", "ISSUE_NUMBER", "ORG_ISSUE_NUMBER",
    "PR_NUMBER", "DEVOPS_EVENT_TYPE", "AGENT_NAME", "GIT_ASKPASS",
    "GRAPE_ISSUE_ID",
    "GRAPE_PR_TICKET_ID",
    "GRAPE_AUTH_READY",
)

_ACP_PLAIN_ENV_KEYS = (
    "NO_COLOR", "TERM", "HERMES_YOLO_MODE", "PYTHONUNBUFFERED",
    "npm_config_registry", "npm_config_cache", "NPM_CONFIG_REGISTRY",
    "NPM_CONFIG_CACHE", "YARN_REGISTRY", "YARN_NPM_REGISTRY_SERVER",
    "YARN_CACHE_FOLDER", "pnpm_config_registry", "pnpm_config_store_dir",
    "PNPM_CONFIG_REGISTRY", "PNPM_CONFIG_STORE_DIR",
)


def _drop_long_lived_vcs_tokens(env: dict) -> None:
    from src.domains.runtime.vcs.clone_endpoint import is_long_lived_vcs_token_env
    for _k in [k for k in env if is_long_lived_vcs_token_env(k)]:
        env.pop(_k, None)


def _build_acp_envs(sandbox_envs: dict, proc_env: dict, label: str = "",
                    credential: str = "") -> dict:
    from src.domains.runtime.vcs.clone_endpoint import is_vcs_token_env
    from src.kernel.vcs_token_mode import MODE_SHORT, resolve_vcs_token_mode

    env = dict(sandbox_envs or {})
    for _k in _ACP_PLAIN_ENV_KEYS:
        if _k in proc_env:
            env[_k] = proc_env[_k]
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
    except Exception as _allow_e:
        log.warning(
            f"{label}ACP custom env allow-list unusable, skip custom fields: {_allow_e}")
    for _k, _v in (proc_env or {}).items():
        if is_acp_context_env(_k):
            env[_k] = _v
    for _k in _ACP_CONTEXT_ENV_KEYS:
        if _k in proc_env:
            env[_k] = proc_env[_k]
    _cred = str(credential or "").strip()
    if _cred.startswith("gcred_"):
        _drop_long_lived_vcs_tokens(env)
        env["GIT_BOT_TOKEN"] = _cred
    elif resolve_vcs_token_mode(proc_env) != MODE_SHORT:
        for _k, _v in (proc_env or {}).items():
            if is_vcs_token_env(_k):
                env[_k] = _v
    else:
        _drop_long_lived_vcs_tokens(env)
    _dropped = sorted(
        _k for _k in (proc_env or {})
        if _k.startswith(_ACP_CONTEXT_ENV_PREFIXES) and _k not in env
    )
    if _dropped:
        log.warning(
            f"{label}ACP env whitelist dropped injected context keys: {_dropped}"
        )
    return env


def _issue_sandbox_git_proxy(repo_full_name: str, session_key: str,
                             label: str = "", proxy_base: str = "") -> tuple[str, str]:
    proxy_base = (str(proxy_base or "").strip()
                  or str(os.environ.get("GRAPE_GIT_PROXY_BASE") or "").strip())
    if not proxy_base or not repo_full_name:
        return "", ""
    try:
        from src.domains.mgmt.public import issue_git_credential
        from src.kernel.repo_key import to_repo_key

        repo_key = to_repo_key(str(repo_full_name))
    except ValueError as exc:
        log.warning(f"{label}one-shot git credential repo key invalid: {exc}")
        return proxy_base, ""
    try:
        grant = issue_git_credential(
            session_key=str(session_key or repo_full_name),
            repo_key=repo_key,
            agent_type="worker",
        )
        return proxy_base, grant
    except (RuntimeError, OSError, TimeoutError) as exc:
        log.warning(f"{label}one-shot git credential issue failed: {exc}")
        return proxy_base, ""


def _configure_cloud_repo(sandbox, *, repo_full_name: str, bot_token: str,
                          work_branch: str, session_key: str,
                          label: str = "") -> str:
    from src.domains.runtime.vcs.clone_endpoint import (
        CloneEndpointError,
        clone_params,
    )

    repo_url = ""
    clone_username = ""
    try:
        _cp = clone_params(repo_full_name, bot_token)
        repo_url = _cp["clone_url"]
        clone_username = _cp["username"]
        log.info(f"{label}clone username source={_cp.get('username_source') or '-'}")
    except CloneEndpointError as e:
        log.error(f"{label}clone username/endpoint unresolved for {repo_full_name}: "
                  f"code={getattr(e, 'code', '') or '-'} err={e}")
    except Exception as e:
        log.warning(f"{label}clone endpoint resolve failed for {repo_full_name}: {e}")
    proxy_base = ""
    credential = ""
    from src.domains.runtime.agents.sandbox.backends.git_proxy import (
        GitProxyRepoConfigurer,
    )
    _proxy_capable = isinstance(sandbox, GitProxyRepoConfigurer)
    if _proxy_capable:
        _resolver = getattr(sandbox, "_git_proxy_base", None)
        if callable(_resolver):
            try:
                proxy_base = str(_resolver() or "").strip()
            except (RuntimeError, OSError, TimeoutError) as e:
                # Only transient resolver failures fall back to env/direct;
                # programming errors propagate to the caller.
                log.warning(f"{label}provider git proxy base resolve failed: {e}")
        if not proxy_base:
            proxy_base = str(os.environ.get("GRAPE_GIT_PROXY_BASE") or "").strip()
        proxy_base, credential = _issue_sandbox_git_proxy(
            repo_full_name, session_key, label=label, proxy_base=proxy_base)
    _repo_kwargs = dict(
        repo_url=repo_url,
        bot_token=bot_token,
        work_branch=work_branch,
        username=clone_username,
    )
    # The proxy credential must be in place before the backend materializes
    # the checkout, so the capability hook runs before configure_repo().
    if _proxy_capable:
        sandbox.configure_git_proxy(proxy_base, credential)
    sandbox.configure_repo(**_repo_kwargs)
    return credential


def _build_cloud_sandbox_env(proc_env: dict, bot_token: str, *,
                             sandbox_creds: dict | None = None,
                             sandbox_envs: dict | None = None) -> dict:
    from src.kernel.vcs_token_mode import MODE_SHORT, resolve_vcs_token_mode

    env = {k: v for k, v in (proc_env or {}).items() if not k.startswith("_LLM_")}
    if bot_token:
        env["GIT_BOT_TOKEN"] = bot_token
    env.update(sandbox_creds or {})
    env.update(sandbox_envs or {})
    if resolve_vcs_token_mode(proc_env) == MODE_SHORT:
        _drop_long_lived_vcs_tokens(env)
    elif str(bot_token or "").startswith("gcred_"):
        _drop_long_lived_vcs_tokens(env)
        env["GIT_BOT_TOKEN"] = bot_token
    return env


def _resolve_cloud_silent_window(proc_env, max_exec_seconds):
    """解析静默窗口与超时档位（Issue #6094；stream_agent 与云沙箱分支同源消费）。

    优先级与 stream_agent 口径一致：任务级/进程级显式 ``AGENT_SILENT_WINDOW`` >
    ``timeout_policy`` 档位派生值（对大 max_exec_seconds 缩放）> 默认。
    显式值一律经 ``timeout_policy.normalize_positive_float`` 归一：非法（非数值/负/NaN）
    回落策略派生值，不再对同一非法值二次 ``float()`` 抛未捕获 ValueError（ F4）。
    返回 ``(silent_window, tier)``。
    """
    env = proc_env or {}
    try:
        from src.domains.runtime.engine import timeout_policy as _tp
        _positive = _tp.normalize_positive_float
        _policy = _tp.resolve_policy(env=env)
        _policy_silent = float(_policy["silent_window"])
        _explicit_silent = _positive(env.get("AGENT_SILENT_WINDOW")
            or os.environ.get("AGENT_SILENT_WINDOW"))
        if _explicit_silent is not None:
            _silent_window = _explicit_silent
        else:
            _silent_window = min(_policy_silent, float(max_exec_seconds))
        return _silent_window, str(_policy.get("tier") or "standard")
    except Exception as _pe:
        log.warning(
            f"cloud silent window policy resolve failed, degrade to default: "
            f"{type(_pe).__name__}: {_pe}")
        _explicit_silent = None
        try:
            from src.domains.runtime.engine.timeout_policy import (
                normalize_positive_float)
            _explicit_silent = normalize_positive_float(
                env.get("AGENT_SILENT_WINDOW")
                or os.environ.get("AGENT_SILENT_WINDOW"))
        except (ImportError, AttributeError, TypeError, ValueError) as _fe:
            log.warning(
                "cloud silent window explicit fallback unusable: "
                f"{type(_fe).__name__}: {_fe}")
        if _explicit_silent is not None:
            return _explicit_silent, "standard"
        return float(min(_CLOUD_SILENT_TIMEOUT_DEFAULT,
                         max_exec_seconds)), "standard"


def _cloud_silent_timeout_seconds(env: dict | None, max_exec_seconds,
                                  window=None) -> float:
    if window is None:
        window, _tier = _resolve_cloud_silent_window(env or {}, max_exec_seconds)
    try:
        cap = float(max_exec_seconds or 0)
    except (TypeError, ValueError):
        cap = 0.0
    if cap > 0:
        window = min(float(window), cap)
    return float(window)


def _cloud_silent_timeout_text(window, tier):
    """云沙箱静默超时的失败文案（保留实际生效窗口与档位，便于归因/排障）。"""
    return f"silent timeout after {window:.0f}s (tier={tier})"


_CLOUD_SILENT_TIMEOUT_DEFAULT = 600.0
_CLOUD_SILENT_HEARTBEAT_DEFAULT = 30.0


def _silent_timeout_result(window_sec: float, elapsed_sec: float, text: str,
                           session_id: str, sandbox_id: str, *,
                           error_code: str = "SILENT_TIMEOUT",
                           ctx: "dict | None" = None) -> dict:
    _ctx = ctx if isinstance(ctx, dict) else {}
    heartbeat_interval = _ctx.get("heartbeat_interval")
    heartbeat_age = _ctx.get("heartbeat_age")
    reason = str(_ctx.get("reason") or "")
    max_exec_seconds = _ctx.get("max_exec_seconds")
    _window = float(window_sec)
    _shown = int(_window) if _window.is_integer() else round(_window, 1)
    _code = str(error_code or "SILENT_TIMEOUT").upper()
    if _code == "NO_PROGRESS":
        _message = f"no_progress: silent timeout after {_shown}s"
        _error_type = "NoProgressHang"
        _error_kind = "no_progress"
        _phase = "stalled"
    else:
        _code = "SILENT_TIMEOUT"
        _message = f"silent timeout after {_shown}s"
        _error_type = "SilentTimeout"
        _error_kind = "silent_timeout"
        _phase = "timeout"
    _elapsed = round(max(0.0, float(elapsed_sec)), 1)
    _hb_interval = (float(heartbeat_interval) if heartbeat_interval is not None
                    else _CLOUD_SILENT_HEARTBEAT_DEFAULT)
    _hb_age = (round(max(0.0, float(heartbeat_age)), 1)
               if heartbeat_age is not None else None)
    _diag = {
        "error_code": _code,
        "error_kind": _error_kind,
        "message": _message,
        "window_sec": _window,
        "elapsed_sec": _elapsed,
        "heartbeat_interval": _hb_interval,
        "heartbeat_age": _hb_age,
        "synthetic": True,
    }
    if reason:
        _diag["reason"] = str(reason)[:120]
    if max_exec_seconds is not None:
        try:
            _diag["max_exec_seconds"] = float(max_exec_seconds)
        except (TypeError, ValueError):
            pass
    _frame = {
        "frame_type": "error",
        "error_code": _code,
        "error_type": _error_type,
        "error_kind": _error_kind,
        "phase": _phase,
        "message": _message,
        "error_source": "executor_watchdog",
        "synthetic": False,
    }
    return {
        "exit_code": -1,
        "text": text,
        "oc_session_id": session_id,
        "_error": _message,
        "_error_code": _code,
        "errors": [_message],
        "stderr": "",
        "sandbox_id": sandbox_id,
        "diagnostics": [_diag],
        "error_frames": [_frame],
        "term_cause": "task_timeout",
        "term_cause_detail": (f"cloud sandbox silent window {_window:.0f}s"),
    }


def _done_cloudwaf_block(done: dict) -> dict:
    if not isinstance(done, dict):
        return {"blocked": False, "event_id": ""}
    try:
        from src.domains.runtime.engine import model_failure as _mf
    except Exception:
        return {"blocked": False, "event_id": ""}
    _explicit = str(done.get("error_code") or "").upper() == "LLM_WAF_BLOCKED"
    _candidates = []
    for _item in (done.get("errors") or []):
        _candidates.append(str(_item or "")[:2000])
    for _frame in (done.get("error_frames") or []):
        if isinstance(_frame, dict):
            _candidates.append(str(_frame.get("message") or "")[:2000])
            _candidates.append(str(_frame.get("error_code") or ""))
            _candidates.append(str(_frame.get("waf_event_id") or ""))
        else:
            _candidates.append(str(_frame or "")[:2000])
    for _diag in (done.get("diagnostics") or []):
        if isinstance(_diag, dict):
            _candidates.append(str(_diag.get("message") or "")[:2000])
            _candidates.append(str(_diag.get("error_code") or ""))
            _candidates.append(str(_diag.get("waf_event_id") or ""))
        else:
            _candidates.append(str(_diag or "")[:2000])
    _stderr = str(done.get("stderr") or "")
    if _stderr:
        _candidates.append(_stderr[:2000])
    _event_id = ""
    _hit_any = _explicit
    for _cand in _candidates:
        _hit = _mf.detect_cloudwaf_block(_cand)
        if _hit.get("blocked"):
            _hit_any = True
        if _hit.get("event_id"):
            _event_id = _hit["event_id"]
            break
    if _hit_any:
        return {"blocked": True, "event_id": _event_id}
    return {"blocked": False, "event_id": ""}


def _apply_cloudwaf_blocked_done(done: dict, *, attempts: int = 0) -> dict:
    if not isinstance(done, dict):
        return done
    _hit = _done_cloudwaf_block(done)
    if not _hit.get("blocked"):
        return done
    _eid = _hit.get("event_id") or ""
    _msg = (f"LLM_WAF_BLOCKED: cloudwaf 418 blocked llm-proxy request "
            f"waf_event_id={_eid or '-'} attempts={attempts}")
    _frame = {
        "frame_type": "error",
        "error_code": "LLM_WAF_BLOCKED",
        "error_type": "LLM_WAF_BLOCKED",
        "error_kind": "llm_waf_blocked",
        "phase": "execution",
        "message": _msg,
        "error_source": "llm_proxy_waf",
        "waf_event_id": _eid,
        "synthetic": False,
    }
    _att = int(attempts or 0)
    _diag = {
        "error_code": "LLM_WAF_BLOCKED",
        "message": _msg,
        "waf_event_id": _eid,
        "attempts": _att,
        "retries": max(0, _att - 1),
        "synthetic": True,
    }
    done["_error"] = _msg
    done["_error_code"] = "LLM_WAF_BLOCKED"
    done["errors"] = [_msg] + [e for e in (done.get("errors") or [])
                               if str(e) != _msg]
    _frames = [f for f in (done.get("error_frames") or [])
               if not (isinstance(f, dict) and f.get("error_code") == "LLM_WAF_BLOCKED")]
    done["error_frames"] = [_frame] + _frames
    _diags = [d for d in (done.get("diagnostics") or [])
              if not (isinstance(d, dict) and d.get("error_code") == "LLM_WAF_BLOCKED")]
    done["diagnostics"] = _diags + [_diag]
    return done


_CLOUDWAF_RETRY_SLEEP_DEFAULT_SECONDS = 4.0
# 来源= §G 与 评论（comment id 215583626）：WAF 进程内最多重试 2 次、总预算 15s。
_CLOUDWAF_RETRY_MAX = 2
_CLOUDWAF_RETRY_BUDGET_SECONDS = 15.0
# 派生值：每次重试至少应分得共享预算的均等份（budget / (max + 1)），无独立魔数；
# 剩余预算不足一份时不再发起重试，与 wrapper 同源（parity 用例锁定）。
_CLOUDWAF_RETRY_MIN_REMAINING_SECONDS = (
    _CLOUDWAF_RETRY_BUDGET_SECONDS / (_CLOUDWAF_RETRY_MAX + 1))


def _cloudwaf_retry_sleep_seconds() -> float:
    raw = (os.environ.get("CLOUDWAF_RETRY_SLEEP_SECONDS") or "").strip()
    if not raw:
        return _CLOUDWAF_RETRY_SLEEP_DEFAULT_SECONDS
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return _CLOUDWAF_RETRY_SLEEP_DEFAULT_SECONDS


def _wrapper_waf_attempts(done: dict) -> int:
    if not isinstance(done, dict):
        return 0
    try:
        _n = int(done.get("attempts") or 0)
    except (TypeError, ValueError):
        _n = 0
    if _n <= 0:
        _hay = " ".join(str(x or "") for x in [
            done.get("_error"), *(done.get("errors") or []),
            *(d.get("message") if isinstance(d, dict) else d
              for d in (done.get("diagnostics") or []))])
        _m = re.search(r"attempts=(\d+)", _hay)
        if _m:
            _n = int(_m.group(1))
    return max(0, _n)


def _retry_cloudwaf_once_inprocess(run_once_fn, done, session_id, *, label="",
                                    max_retries: int = _CLOUDWAF_RETRY_MAX,
                                    budget_seconds: float = _CLOUDWAF_RETRY_BUDGET_SECONDS):
    _initial_attempts = _wrapper_waf_attempts(done)
    if _initial_attempts > 0:
        _effective_max = max(0, max_retries - max(0, _initial_attempts - 1))
    else:
        _effective_max = max_retries
    try:
        _prior_waf_elapsed = max(
            0.0, float(done.get("waf_retry_elapsed_ms") or 0.0) / 1000.0)
    except (TypeError, ValueError):
        _prior_waf_elapsed = 0.0
    budget_seconds = max(0.0, float(budget_seconds) - _prior_waf_elapsed)
    _attempts = 0
    _started = time.monotonic()
    while _done_cloudwaf_block(done).get("blocked"):
        if _attempts >= _effective_max:
            break
        _remaining = budget_seconds - (time.monotonic() - _started)
        if _remaining <= _CLOUDWAF_RETRY_MIN_REMAINING_SECONDS:
            break
        _waf_sleep = _cloudwaf_retry_sleep_seconds()
        if _waf_sleep > 0:
            _cap = min(_waf_sleep, _remaining)
            time.sleep(random.uniform(_cap * 0.5, _cap))
        _remaining = budget_seconds - (time.monotonic() - _started)
        if _remaining <= _CLOUDWAF_RETRY_MIN_REMAINING_SECONDS:
            break
        _attempts += 1
        _sid = done.get("oc_session_id") or session_id or ""
        try:
            _gen = run_once_fn(_sid, timeout=_remaining)
            _next_done = None
            for _evt, _data in _gen:
                if _evt == "done":
                    _next_done = _data
                else:
                    yield (_evt, _data)
        except Exception as _re:
            log.warning(f"{label}cloudwaf retry failed: {_re}")
            break
        if _next_done is None:
            break
        done = _next_done
        if not _done_cloudwaf_block(done).get("blocked"):
            if (done.get("text") or "").strip() or done.get("exit_code", 0) == 0:
                log.info(f"{label}cloudwaf retry recovered attempt={_attempts}")
                break
    if _initial_attempts > 0:
        _final_attempts = _initial_attempts + _attempts
    else:
        _final_attempts = max(1, _attempts + 1)
    yield ("done", _apply_cloudwaf_blocked_done(
        done, attempts=_final_attempts))

def _cloud_silent_policy(env: dict | None, max_exec_seconds, *,
                         window=None, tier=None) -> dict:
    _tenv = env if isinstance(env, dict) else {}
    if window is None:
        try:
            _window, _tier = _resolve_cloud_silent_window(_tenv, max_exec_seconds)
        except Exception:
            _window, _tier = float(min(
                _CLOUD_SILENT_TIMEOUT_DEFAULT,
                float(max_exec_seconds or _CLOUD_SILENT_TIMEOUT_DEFAULT))), "standard"
    else:
        _window, _tier = window, tier or "standard"
    _hb_req = _tenv.get("RUNTIME_HEARTBEAT_INTERVAL") or os.environ.get(
        "RUNTIME_HEARTBEAT_INTERVAL")
    _pol = {}
    try:
        from src.domains.runtime.engine import timeout_policy as _tp
        _hb = _tp.derive_heartbeat_interval(_window, _hb_req)
        _pol = _tp.resolve_policy(env=_tenv)
    except Exception:
        _hb = _CLOUD_SILENT_HEARTBEAT_DEFAULT
    try:
        _cap = float(max_exec_seconds or 0)
    except (TypeError, ValueError):
        _cap = 0.0
    _extend = _pol.get("extend_cap")
    try:
        _extend = float(_extend) if _extend is not None else float(_window)
    except (TypeError, ValueError):
        _extend = float(_window)
    if _cap > 0:
        _extend = min(_extend, _cap)
    if _extend <= 0:
        _extend = float(_window)
    return {
        "silent_window": float(_window),
        "heartbeat_interval": float(_hb),
        "extend_cap": float(_extend),
        "tier": str(_tier or _pol.get("tier") or "standard"),
    }



def _run_cloud_sandbox(sandbox, backend, prompt, cwd, proc_env, session_id,
                       label, max_exec_seconds, use_session_id):
    _policy_task_id = str((proc_env or {}).get("GRAPE_TASK_ID") or session_id or "")
    try:
        from src.domains.runtime.agents.policy import ensure_policy_manager
        from src.domains.runtime.agents.policy.errors import CommandBlocked
        from src.domains.runtime.agents.policy.types import Decision, InputDecision
        _policy = ensure_policy_manager()
        _policy_task_id = str((proc_env or {}).get("GRAPE_TASK_ID") or "").strip() or session_id or ""
        _input_result = _policy.check_input(prompt, task_id=_policy_task_id)
        if _input_result.decision is InputDecision.DENY:
            record_untrusted_blocked()
            raise CommandBlocked(
                f"prompt injection detected: {_input_result.detail}",
                kind="prompt_injection")
        _acp_cmd = [getattr(backend, "binary", "agent"), "acp"]
        _guard_result = _policy.check_command(_acp_cmd, task_id=_policy_task_id)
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

    _refresh_stop = _threading.Event()

    def _lease_env_int(name: str, default: int) -> int:
        try:
            return max(1, int(os.environ.get(name, str(default))))
        except Exception:
            return default

    _lease_ttl = _lease_env_int("CLOUD_WORKER_SANDBOX_LEASE_TTL", 900)
    _refresh_period = _lease_env_int("CLOUD_WORKER_SANDBOX_REFRESH_INTERVAL", 180)
    _hard_deadline_default = time.time() + _lease_env_int(
        "CLOUD_WORKER_SANDBOX_MAX_LIFETIME", 14400)
    _hard_deadline_hit = _threading.Event()
    _sb_sid = getattr(sandbox, "_sandbox_id", "") or ""

    def _ledger_or_none():
        try:
            from src.domains.runtime.agents.sandbox.ledger import get_ledger
            return get_ledger()
        except Exception as _le:
            log.debug(f"{label}ledger unavailable: {_le}")
            return None

    def _refresh_loop():
        while not _refresh_stop.wait(_refresh_period):
            _lg = _ledger_or_none()
            _rec = _lg.get(sandbox_id=_sb_sid) if (_lg is not None and _sb_sid) else None
            try:
                _hard_deadline = float((_rec or {}).get("hard_deadline") or _hard_deadline_default)
            except Exception:
                _hard_deadline = _hard_deadline_default
            if time.time() > _hard_deadline:
                log.error(f"{label}sandbox lease hard deadline exceeded "
                          f"({int(time.time() - _hard_deadline)}s over), killing {_sb_sid}")
                _kill_ok = False
                try:
                    sandbox.kill()
                    _kill_ok = True
                except Exception as _ke:
                    log.warning(f"{label}hard-deadline kill failed: {_ke}")
                if _lg is not None and _sb_sid:
                    try:
                        if _kill_ok:
                            _lg.set_state(_sb_sid, "killed",
                                          last_error="lease hard deadline exceeded")
                        else:
                            _lg.bump_kill_attempts(_sb_sid, "hard-deadline kill failed")
                    except Exception:
                        pass
                _hard_deadline_hit.set()
                return
            try:
                sandbox.refresh(duration=_lease_ttl)
                log.debug(f"{label}cloud sandbox refreshed (lease {_lease_ttl}s)")
                if _lg is not None and _sb_sid:
                    try:
                        _lg.renew(_sb_sid, ttl=_lease_ttl)
                    except Exception as _re:
                        log.debug(f"{label}ledger renew failed: {_re}")
            except Exception as e:
                log.warning(f"{label}cloud sandbox refresh failed: {e}")

    repo_full_name = proc_env.get("REPO_KEY") or proc_env.get("REPO_FULL_NAME", "")
    try:
        from src.domains.runtime.vcs.clone_endpoint import bot_token_from_env as _bot_from_env

        bot_token = _bot_from_env(proc_env, repo_full_name)
    except Exception as _bt_err:
        log.warning(f"{label}bot token env derive failed: {_bt_err}")
        from src.domains.runtime.vcs.clone_endpoint import bot_token_from_env as _fallback_bot
        bot_token = _fallback_bot(proc_env, repo_full_name)
    work_branch = proc_env.get("GRAPE_WORK_BRANCH", "")

    _proxy_credential = ""
    if repo_full_name and bot_token:
        try:
            _proxy_credential = _configure_cloud_repo(
                sandbox,
                repo_full_name=repo_full_name,
                bot_token=bot_token,
                work_branch=work_branch,
                session_key=str(
                    proc_env.get("GRAPE_TASK_ID") or session_id or repo_full_name),
                label=label,
            )
        except Exception as e:
            log.error(f"{label}cloud sandbox repo ensure failed: {e}")
            yield ("done", {"exit_code": -1, "text": "", "oc_session_id": session_id,
                            "errors": [f"repo ensure failed: {e}"], "stderr": ""})
            return


    _refresh_thread = _threading.Thread(target=_refresh_loop, daemon=True)
    _refresh_thread.start()

    if sandbox.repo_dir:
        cwd = sandbox.repo_dir
    else:
        log.warning(f"{label}sandbox.repo_dir empty (git clone failed?), cwd fallback to /tmp")
        cwd = "/tmp"

    import shlex as _shlex
    if cwd:
        try:
            _cwd_check = sandbox.run_command(f"test -d {_shlex.quote(cwd)} && echo exists", timeout=5, background=False)
            if hasattr(_cwd_check, 'stdout') and 'exists' not in (_cwd_check.stdout or ''):
                log.warning(f"{label}cwd {cwd} not found, falling back to /tmp")
                cwd = "/tmp"
        except Exception:
            cwd = "/tmp"

    def _read_declaration(path: str) -> str:
        exists = getattr(sandbox, "file_exists", None)
        if callable(exists):
            try:
                if not exists(path):
                    return ""
            except Exception as _exists_err:
                log.debug(f"{label}declaration exists probe failed: {_exists_err}")
        return sandbox.read_file(path)

    try:
        from src.domains.runtime.engine.task_env_declaration import apply_declared_env
        apply_declared_env(proc_env, cwd, label=label, read_text=_read_declaration)
    except Exception as _declared_err:
        log.warning(f"{label}repo declared env skipped: {_declared_err}")

    import shlex as _shlex
    if isinstance(backend, CloudBackendProvider):
        backend = backend.cloud_backend()

    if isinstance(backend, ProtocolAware) and backend.protocol == "acp":
        from src.domains.runtime.agents.hermes_acp import _run_acp_session
        from src.domains.runtime.agents.hermes_acp import _detect_structured_output, _robust_join_json, _detect_findings_block, _robust_join_findings
        _sandbox_envs = getattr(sandbox, '_init_envs', None) or {}
        _venv_py = _sandbox_envs.get("_HERMES_VENV_PYTHON", "")
        _hermes_bin = _sandbox_envs.get("_HERMES_BIN", "") or _find_hermes_bin(_venv_py, sandbox_mode=True)
        log.info(f"{label}hermes bin: venv_py={_venv_py!r} hermes_bin={_hermes_bin!r} _init_envs_keys={list(_sandbox_envs.keys())}")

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

        _acp_envs = _build_acp_envs(_sandbox_envs, proc_env, label, credential=_proxy_credential)
        _publish_cloud_auth_ready(_acp_envs, backend=backend, cwd=cwd, label=label)

        from src.domains.runtime.agents.sandbox.backends import get_adapter as _get_adapter
        _adapter = _get_adapter(getattr(sandbox, "platform", ""))
        if _adapter is None:
            raise RuntimeError(f"no platform adapter registered for {sandbox.platform!r}")
        _transport = _adapter.build_transport(sandbox, hermes_bin=_hermes_bin, envs=_acp_envs)
        log.info(f"{label}using {type(_transport).__name__} (via adapter.build_transport)")

        _transport.start()
        try:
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
                task_id=_policy_task_id,
            ):
                if evt_type == "done":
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
                    evt_data["sandbox_id"] = getattr(sandbox, "_sandbox_id", "")
                    evt_data["backend"] = "hermes"
                    if _redact_engine:
                        _redact_engine.clear()
                elif isinstance(evt_data, str):
                    evt_data = _redact_text(evt_data)
                yield (evt_type, evt_data)
        finally:
            _refresh_stop.set()
        return

    if hasattr(backend, 'build_remote_invocation'):
        cmd_list, stdin_payload = backend.build_remote_invocation(prompt, session_id)
    else:
        cmd_list = backend.build_args(prompt, session_id)
        stdin_payload = None
        if isinstance(cmd_list, list) and cmd_list and str(cmd_list[0]) not in (
                _binary := getattr(backend, 'binary', ''), getattr(backend, 'name', '')) \
                and _binary:
            cmd_list = [_binary] + cmd_list
        if stdin_payload is None and getattr(backend, 'prompt_via_stdin', False) and prompt:
            stdin_payload = prompt

    if isinstance(cmd_list, list):
        cmd_str = " ".join(_shlex.quote(str(arg)) for arg in cmd_list)
    else:
        cmd_str = str(cmd_list)

    cmd_str = f"export PATH=$PATH:/tmp/pylibs/bin && {cmd_str}"

    log.info(f"{label}cloud sandbox run_command: {cmd_str[:200]}")


    _safe_env = _build_cloud_sandbox_env(
        proc_env, _proxy_credential or bot_token,
        sandbox_creds=getattr(sandbox, '_credentials', None) or {},
        sandbox_envs=getattr(sandbox, '_init_envs', None) or {},
    )
    _publish_cloud_auth_ready(_safe_env, backend=backend, cwd=cwd, label=label)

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
            _use_pty = bool(stdin_payload) and cmd_list == [backend.binary, "acp"]

    if _use_pty:
        log.info(f"{label}using PTY with {_wrapper_name} (CubeSandbox)")
        try:
            from pathlib import Path as _Path
            _wrapper_path = _Path(__file__).parent / "sandbox" / "wrappers" / _wrapper_name
            try:
                _wrapper_code = _wrapper_path.read_text(encoding="utf-8")
            except Exception as _e:
                log.error(f"{label}failed to read {_wrapper_name}: {_e}")
                raise RuntimeError(f"{_wrapper_name} not found: {_e}")
            sandbox.write_file(f"/tmp/{_wrapper_name}", _wrapper_code)
            if _wrapper_name == "acp_wrapper.py":
                _guard_dir = _Path(__file__).parent / "policy" / "guard"
                for _mod_name in ("command_rules.py", "command_text.py", "cloud_cli_obfuscation.py"):
                    try:
                        _mod_code = (_guard_dir / _mod_name).read_text()
                    except Exception as _re_:
                        log.error(f"{label}failed to read {_mod_name}: {_re_}")
                        raise RuntimeError(f"{_mod_name} not found: {_re_}")
                    sandbox.write_file(f"/tmp/{_mod_name}", _mod_code)

            if backend.pty_use_ndjson_common():
                _common_path = _Path(__file__).parent / "sandbox" / "wrappers" / "_ndjson_common.py"
                try:
                    _common_code = _common_path.read_text(encoding="utf-8")
                    sandbox.write_file("/tmp/_ndjson_common.py", _common_code)
                except Exception as _e:
                    log.error(f"{label}failed to read _ndjson_common.py: {_e}")
                    raise RuntimeError(f"_ndjson_common.py not found: {_e}")
                _identity_expected = _wid.expected_identity(
                    _wrapper_name, _wrapper_code, _common_code)

            _safe_env["GRAPE_TASK_PROMPT"] = prompt
            from src.domains.runtime.agents.materializer.asset_paths import REPO_DIR as _ASSET_REPO_DIR
            _safe_env["GRAPE_TASK_CWD"] = cwd or _ASSET_REPO_DIR
            _safe_env["GRAPE_TASK_TIMEOUT"] = str(max_exec_seconds)
            backend.pty_prepare_env(_safe_env, session_id)

            _pty_handle = sandbox.pty_create(
                rows=50, cols=200,
                cwd=cwd or None,
                envs=_safe_env,
                timeout=None,
            )
            _pty_handle.send_stdin("stty raw -echo\n")
            time.sleep(0.3)
            _pty_handle.send_stdin(f"python3 /tmp/{_wrapper_name}; exit\n")
            handle = _PtyExecHandleAdapter(_pty_handle)
        except Exception as e:
            log.error(f"{label}PTY wrapper setup failed: {e}")
            yield ("done", {
                "exit_code": -1, "text": "", "oc_session_id": session_id,
                "errors": [f"PTY wrapper setup failed: {e}"], "stderr": "",
                "sandbox_id": getattr(sandbox, "_sandbox_id", ""),
            })
            return
    else:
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
            if stdin_payload:
                handle.send_stdin(stdin_payload)
                try:
                    handle.close_stdin()
                except Exception:
                    pass
        except Exception as e:
            log.error(f"{label}cloud sandbox run_command failed: {e}")
            yield ("done", {
                "exit_code": -1, "text": "", "oc_session_id": session_id,
                "errors": [f"cloud sandbox execution failed: {e}"], "stderr": "",
                "sandbox_id": getattr(sandbox, "_sandbox_id", ""),
            })
            return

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

    # 流式读 stdout（脱敏后 yield）+ 静默超时窗口解析
    # 用独立线程读 stream_stdout/iter_events，主线程轮询检查静默超时
    # 解决 agent 完全 hang 时 for 循环不 yield 导致超时检查不触发的问题
    import queue as _queue
    import threading as _threading

    collected_text = []
    _last_progress = time.time()
    _last_heartbeat = None
    _run_started_at = time.time()
    _silent_window, _timeout_tier = _resolve_cloud_silent_window(
        proc_env, max_exec_seconds)
    _cloud_policy = _cloud_silent_policy(
        proc_env, max_exec_seconds, window=_silent_window, tier=_timeout_tier)
    _SILENT_TIMEOUT = _cloud_silent_timeout_seconds(
        proc_env, max_exec_seconds, window=_silent_window)
    _CLOUD_HEARTBEAT_INTERVAL = float(_cloud_policy["heartbeat_interval"])
    _CLOUD_EXTEND_CAP = float(_cloud_policy["extend_cap"])
    _CLOUD_EXTEND_TOTAL = 0.0
    _last_extend_granted = 0.0
    _CLOUD_TIER = str(_timeout_tier or _cloud_policy.get("tier") or "standard")
    _stream_q = _queue.Queue()
    _stream_done = _threading.Event()

    _use_iter_events = hasattr(handle, 'iter_events')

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
        return _out

    def _stream_worker():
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

    _pty_done_extracted = False

    def _cloud_handle_alive():
        if _stream_done.is_set():
            return False
        _poll = getattr(handle, "poll", None)
        if callable(_poll):
            try:
                _res = _poll()
                if _res is not None:
                    return False
                if getattr(handle, "poll_authoritative", True):
                    return True
            except Exception:
                pass
        _ec = getattr(handle, "exit_code", None)
        if _ec is not None:
            return False
        _proc = getattr(handle, "_process", None) or getattr(handle, "_proc", None)
        if _proc is not None:
            try:
                return _proc.poll() is None
            except Exception:
                pass
        # 无法判断进程存活时不要默认 True，退回 _hb_active 判定，避免白等延长窗口。
        return False

    def _terminate_cloud_watchdog(now, *, force_max_exec=False):
        nonlocal _CLOUD_EXTEND_TOTAL, _last_extend_granted
        _silent_elapsed = max(0.0, now - _last_progress)
        _total_elapsed = max(0.0, now - _run_started_at)
        _hb_age = (None if _last_heartbeat is None
                   else max(0.0, now - _last_heartbeat))
        _hb_active = (_hb_age is not None
                      and _hb_age <= _CLOUD_HEARTBEAT_INTERVAL * 1.5)
        _alive = _cloud_handle_alive() or _hb_active
        _cap_exhausted = _CLOUD_EXTEND_TOTAL >= _CLOUD_EXTEND_CAP
        _reason = ""
        if force_max_exec:
            _can_extend = False
            _reason = "max_exec_seconds_exceeded"
        else:
            try:
                from src.domains.runtime.engine import timeout_policy as _tp_wd
                _verdict = _tp_wd.silence_verdict(
                    silent_elapsed=_silent_elapsed,
                    silent_window=_SILENT_TIMEOUT,
                    last_heartbeat_age=_hb_age,
                    heartbeat_interval=_CLOUD_HEARTBEAT_INTERVAL,
                    process_alive=_alive,
                    extension_exhausted=_cap_exhausted)
                _can_extend = bool(_verdict.get("active") and _alive
                                   and not _cap_exhausted)
                _reason = str(_verdict.get("reason") or "")
            except Exception:
                _can_extend = bool(_alive and not _cap_exhausted)
                _reason = ("silence_extend_cap_exhausted" if _cap_exhausted
                           else "no_output")
        _remaining_extend = max(0.0, _CLOUD_EXTEND_CAP - _CLOUD_EXTEND_TOTAL)
        if _can_extend and _remaining_extend > 0:
            _last_extend_granted = min(_SILENT_TIMEOUT, _remaining_extend)
            _CLOUD_EXTEND_TOTAL += _last_extend_granted
            log.info(f"{label}cloud sandbox silent {_silent_elapsed:.0f}s but engine alive, "
                     f"extending window (total_extend={_CLOUD_EXTEND_TOTAL:.0f}s)")
            return None
        _code = "NO_PROGRESS" if (_alive or _hb_active) else "SILENT_TIMEOUT"
        log.warning(
            f"{label}cloud sandbox watchdog terminating: code={_code} "
            f"window={_SILENT_TIMEOUT:.0f}s silent={_silent_elapsed:.0f}s "
            f"total={_total_elapsed:.0f}s heartbeat_age={_hb_age} reason={_reason}")
        try:
            handle.kill()
        except Exception:
            pass
        _wd_out = _silent_timeout_result(
            _SILENT_TIMEOUT, _silent_elapsed, "".join(collected_text),
            session_id, getattr(sandbox, "_sandbox_id", ""),
            error_code=_code,
            ctx={"heartbeat_interval": _CLOUD_HEARTBEAT_INTERVAL,
                 "heartbeat_age": _hb_age, "reason": _reason,
                 "max_exec_seconds": max_exec_seconds})
        _wd_out.update({
            "term_cause": "task_timeout",
            "term_cause_detail": _cloud_silent_timeout_text(
                _SILENT_TIMEOUT, _CLOUD_TIER),
        })
        return _wd_out

    try:
        while not _stream_done.is_set():
            if _hard_deadline_hit.is_set():
                log.error(f"{label}cloud sandbox lease hard deadline exceeded, aborting task")
                try:
                    handle.kill()
                except Exception:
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
            _now_wd = time.time()
            try:
                _max_exec_v = float(max_exec_seconds or 0)
            except (TypeError, ValueError):
                _max_exec_v = 0.0
            if _max_exec_v > 0 and (_now_wd - _run_started_at) >= _max_exec_v:
                _wd_done = _terminate_cloud_watchdog(_now_wd, force_max_exec=True)
                if _wd_done is not None:
                    _refresh_stop.set()
                    yield ("done", _wd_done)
                    return
            try:
                item = _stream_q.get(timeout=5)
            except _queue.Empty:
                if time.time() - _last_progress > _SILENT_TIMEOUT:
                    _wd_done = _terminate_cloud_watchdog(time.time())
                    if _wd_done is None:
                        _last_progress += _last_extend_granted
                        continue
                    _refresh_stop.set()
                    yield ("done", _wd_done)
                    return
                continue

            if isinstance(item, Exception):
                log.warning(f"{label}cloud sandbox stream error: {item}")
                break

            if _use_iter_events and isinstance(item, dict):
                evt_type = item.get("type", "")
                if not evt_type:
                    continue
                if evt_type == "heartbeat":
                    _last_heartbeat = time.time()
                    _hb_silent = max(0.0, _last_heartbeat - _last_progress)
                    yield ("heartbeat", {
                        "ts": round(_last_heartbeat, 3),
                        "silent_sec": round(_hb_silent, 3),
                        "heartbeat_interval": _CLOUD_HEARTBEAT_INTERVAL,
                        "tier": _CLOUD_TIER,
                        "step_count": 0,
                        "tool_count": 0,
                        "engine_alive": True,
                    })
                    continue
                _last_progress = time.time()

                if evt_type == "text":
                    content = item.get("content", "")
                    redacted = _redact_text(content)
                    collected_text.append(redacted)
                    yield ("text", redacted)
                elif evt_type == "reasoning":
                    yield ("reasoning", _redact_text(item.get("content", "")))
                elif evt_type == "tool_use":
                    _tool_event = {"tool": item.get("tool", ""),
                                   "input": item.get("input", {}),
                                   "tool_call_id": item.get("tool_call_id", "")}
                    _denied, _deny_reason = _runtime_tool_denial(
                        _tool_event, _policy_task_id, label)
                    if _denied:
                        try:
                            handle.kill()
                        except Exception as _ke:
                            log.warning(f"{label}kill after policy deny failed: {_ke}")
                        _refresh_stop.set()
                        yield ("done", _policy_denied_done(
                            session_id, f"dangerous command: {_deny_reason}",
                            COMMAND_BLOCKED_ERROR_CODE, stderr=_deny_reason))
                        return
                    yield ("tool_use", _tool_event)
                elif evt_type == "policy_decision":
                    try:
                        ensure_policy_manager().record_command_deny(
                            str(item.get("reason", "")),
                            str(item.get("command", "")),
                            task_id=_policy_task_id)
                    except Exception as _pe:
                        log.warning(f"{label}policy_decision audit failed: {_pe}")
                elif evt_type == "tool_finish":
                    yield ("tool_finish", {
                        "text": _redact_text(item.get("content", "")),
                        "tool": item.get("tool", ""),
                        "tool_call_id": item.get("tool_call_id", ""),
                    })
                elif evt_type == "tool_result":
                    _tr_text = _redact_text(item.get("content", ""))
                    _tr_tool = _redact_text(item.get("tool", ""))
                    _tr_id = item.get("tool_call_id", "")
                    if _tr_tool or _tr_id:
                        yield ("tool_result", {"text": _tr_text, "tool": _tr_tool,
                                               "tool_call_id": _tr_id})
                    else:
                        yield ("tool_result", _tr_text)
                elif evt_type == "error":
                    _err_msg = _redact_text(item.get("content", ""))
                    _err_code_item = str(item.get("error_code") or "").strip()
                    if _done_cloudwaf_block({"text": _err_msg, "errors": [_err_msg],
                                             "error_code": _err_code_item}).get("blocked"):
                        log.warning(f"{label}engine CloudWAF 418 error event: {_err_msg[:200]}")
                        _refresh_stop.set()
                        if _redact_engine:
                            _redact_engine.clear()
                        _waf_done = _apply_cloudwaf_blocked_done({
                            "exit_code": item.get("exit_code", -1) or 1,
                            "text": "".join(collected_text),
                            "oc_session_id": session_id,
                            "errors": [_err_msg],
                            "stderr": "",
                            "sandbox_id": getattr(sandbox, "_sandbox_id", ""),
                        })
                        yield ("done", _waf_done)
                        return
                    log.warning(f"{label}engine error event: {_err_msg[:200]}")
                    yield ("text", f"[engine error] {_err_msg}")
                elif evt_type == "step_start":
                    yield ("step_start", item.get("sessionID", ""))
                elif evt_type == "step_finish":
                    yield ("step_finish", item.get("tokens", 0))
                elif evt_type == _wid.IDENTITY_EVENT:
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
                    _pty_done_extracted = True
                    _done_exit = item.get("exit_code", -1)
                    _done_stop = item.get("stop_reason", "")
                    _done_sid = item.get("session_id", "")
                    _done_errors = item.get("errors", [])
                    if _identity_expected is not None and _identity_reported is None:
                        _problem = _wid.mismatch(backend.name, _identity_expected, None)
                        log.error(f"{label}{_problem}")
                        _identity_errors.append(_problem)
                    _evidence_fields = _done_evidence(_done_errors, _identity_errors)
                    final_text = _redact_text("".join(collected_text))
                    _done_stderr = _redact_text(str(item.get("stderr") or ""))
                    _refresh_stop.set()
                    if _redact_engine:
                        _redact_engine.clear()
                    _sandbox_id = getattr(sandbox, "_sandbox_id", "")
                    log.info(f"{label}cloud sandbox done (wrapper): exit={_done_exit}, text_len={len(final_text)}")
                    _done_payload = {
                        "exit_code": _done_exit,
                        "text": final_text,
                        "oc_session_id": _done_sid or session_id,
                        **_evidence_fields,
                        "stderr": _done_stderr,
                        "sandbox_id": _sandbox_id,
                    }
                    if item.get("error_code"):
                        _done_payload["error_code"] = item.get("error_code")
                    if item.get("waf_retry_elapsed_ms"):
                        _done_payload["waf_retry_elapsed_ms"] = int(
                            item.get("waf_retry_elapsed_ms") or 0)
                    _done_payload = _apply_cloudwaf_blocked_done(
                        _done_payload, attempts=int(item.get("attempts") or 0))
                    yield ("done", _done_payload)
                    return
                else:
                    log.warning(f"{label}unknown ndjson event type: {evt_type}")
            else:
                if item:
                    _last_progress = time.time()
                    _ndjson_buf[0] += item
                    while "\n" in _ndjson_buf[0]:
                        _ln, _ndjson_buf[0] = _ndjson_buf[0].split("\n", 1)
                        for _evt, _data in _parse_cli_line(_ln):
                            yield (_evt, _data)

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
        if _ndjson_buf[0].strip():
            for _evt, _data in _parse_cli_line(_ndjson_buf[0]):
                yield (_evt, _data)
            _ndjson_buf[0] = ""
    except Exception as e:
        log.warning(f"{label}cloud sandbox stream outer error: {e}")

    if _pty_done_extracted:
        _refresh_stop.set()
        if _redact_engine:
            _redact_engine.clear()
        return

    try:
        result = handle.wait(timeout=max(max_exec_seconds - 60, 60))
        exit_code = result.exit_code
        final_text = _redact_text("".join(collected_text) or result.stdout or "")
        stderr = _redact_text(result.stderr or "")
    except Exception as e:
        log.error(f"{label}cloud sandbox wait failed: {e}, killing remote process")
        try:
            handle.kill()
        except Exception:
            pass
        exit_code = -1
        final_text = _redact_text("".join(collected_text))
        stderr = str(e)

    _refresh_stop.set()


    if _redact_engine:
        _redact_engine.clear()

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
    if not is_cloud_sandbox(sandbox):
        raise RuntimeError(f"dispatch_execution only for cloud sandbox, got {type(sandbox).__name__}")
    proc_env["GRAPE_SANDBOX_MODE"] = "cloud_sdk"
    log.info(f"{label}{backend.name} sandboxed via cloud SDK (mode=cloud_sdk)")
    yield from _run_cloud_sandbox(
        sandbox, backend, prompt, cwd, proc_env, session_id,
        label, max_exec_seconds, use_session_id or session_id,
    )


_dispatch_execution = dispatch_execution


async def dispatch_execution_async(sandbox, backend, prompt, cwd, proc_env,
                                   session_id="", label="", max_exec_seconds=600,
                                   use_session_id=""):
    import asyncio
    import threading as _threading

    class _ProducerClosed(Exception):
        pass

    _loop = asyncio.get_running_loop()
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
        _closed.set()
        while not q.empty():
            q.get_nowait()
