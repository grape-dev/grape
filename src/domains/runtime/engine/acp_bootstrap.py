import errno
import json
import os
import re
import shutil
import subprocess
import threading

from src.kernel.config import log
from src.domains.runtime.engine.child_process_ownership import (
    spawn_popen,
    release_popen,
)
from src.kernel.auth_sdk.auth_token import SESSION_TOKEN_PREFIX
from src.kernel.config import env_int, log

ACP_CHECK_TIMEOUT_DEFAULT = 20


def _resolve_acp_check_timeout() -> int:
    _raw = (os.environ.get("RUNTIME_ACP_CHECK_TIMEOUT") or "").strip()
    if not _raw:
        return ACP_CHECK_TIMEOUT_DEFAULT
    try:
        _val = int(_raw)
    except ValueError:
        log.warning(f"RUNTIME_ACP_CHECK_TIMEOUT 非法值 '{_raw}'（非整数），回退默认 {ACP_CHECK_TIMEOUT_DEFAULT}s")
        return ACP_CHECK_TIMEOUT_DEFAULT
    if _val < 1 or _val > 300:
        log.warning(f"RUNTIME_ACP_CHECK_TIMEOUT 非法值 '{_raw}'（超出 1~300 范围），回退默认 {ACP_CHECK_TIMEOUT_DEFAULT}s")
        return ACP_CHECK_TIMEOUT_DEFAULT
    return _val


ACP_CHECK_TIMEOUT = _resolve_acp_check_timeout()

ACP_OK = "ok"
ACP_SPAWN_FAILED = "spawn_failed"
ACP_MODEL_UNREACHABLE = "model_unreachable"
ACP_NO_SUBCOMMAND = "no_acp_subcommand"
ACP_DEPS_MISSING = "deps_missing"
ACP_FAIL = "fail"

SESSION_TOKEN_OK = "ok"
SESSION_TOKEN_MISSING = "missing"
SESSION_TOKEN_INVALID = "invalid"
SESSION_TOKEN_MISSING_ERROR_CODE = "SESSION_TOKEN_MISSING"
SESSION_TOKEN_INVALID_ERROR_CODE = "SESSION_TOKEN_INVALID"

# Numeric basis (B2 pending): docs/issue-7772/numeric-basis.md and pending-values.md.
# 取得实测前不写最终数值默认值：未配置/非法时重试次数=0（单次预检，不刷新重试）、退避=0.0s（不 sleep）。
# source: new preflight budget, env-overridable, unset disables retry; upstream: task token refresh latency and ACP start budget.
# impact: too low fails transient recovery; too high reintroduces blocking.
# fallback: RUNTIME_SESSION_TOKEN_PREFLIGHT_RETRIES / RUNTIME_SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS; validation: pending recovery latency measurement.
# 来源=五源登记：<undecided: 缺任务令牌同步恢复时延分布与 ACP 启动可接受时延预算测量>；待决策占位，非最终策略值。
SESSION_TOKEN_PREFLIGHT_RETRIES = env_int(
    "RUNTIME_SESSION_TOKEN_PREFLIGHT_RETRIES", 0, minimum=0, maximum=10,
    why="ACP session token preflight refresh retries (unset=no retry, pending measurement)")
SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS = 0.0
_raw_backoff = (os.environ.get("RUNTIME_SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS") or "").strip()
if _raw_backoff:
    try:
        _parsed_backoff = float(_raw_backoff)
    except ValueError:
        log.warning(f"RUNTIME_SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS 非法值 '{_raw_backoff}'，"
                    f"回退默认 {SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS}s")
    else:
        if _parsed_backoff < 0 or _parsed_backoff > 10:
            log.warning(f"RUNTIME_SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS 非法值 '{_raw_backoff}'"
                        f"（超出 0~10 范围），回退默认 {SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS}s")
        else:
            SESSION_TOKEN_PREFLIGHT_BACKOFF_SECONDS = _parsed_backoff


def session_token_format_ok(token: str | None) -> bool:
    return str(token or "").strip().startswith(SESSION_TOKEN_PREFIX)


def session_token_preflight_required(env: dict | None, event_seq: int = 0) -> bool:
    if event_seq:
        return True
    return bool(isinstance(env, dict) and str(env.get("GRAPE_TASK_ID") or "").strip())


def preflight_acp_session_token(env: dict | None, *, verify=None) -> dict:
    token = str((env or {}).get("GRAPE_SESSION_TOKEN") or "").strip()
    if not token:
        return {"ok": False, "status": SESSION_TOKEN_MISSING,
                "error_code": SESSION_TOKEN_MISSING_ERROR_CODE,
                "reason": "GRAPE_SESSION_TOKEN 未注入（空值），已阻止启动 ACP 会话"}
    if not session_token_format_ok(token):
        return {"ok": False, "status": SESSION_TOKEN_INVALID,
                "error_code": SESSION_TOKEN_INVALID_ERROR_CODE,
                "reason": "GRAPE_SESSION_TOKEN 格式无效，已阻止启动 ACP 会话"}
    if verify is not None:
        try:
            info = verify(token)
        except Exception as exc:
            log.warning(f"session token validity check unavailable: {type(exc).__name__}")
        else:
            if not info:
                return {"ok": False, "status": SESSION_TOKEN_INVALID,
                        "error_code": SESSION_TOKEN_INVALID_ERROR_CODE,
                        "reason": "GRAPE_SESSION_TOKEN 无效或已过期，已阻止启动 ACP 会话"}
    return {"ok": True, "status": SESSION_TOKEN_OK, "error_code": "", "reason": ""}

_SPAWN_FAILED_HINTS = ("too many open files", "errno 24", "errno: 24",
                       "cannot allocate memory", "resource temporarily unavailable")


def _is_spawn_failure(exc: BaseException) -> bool:
    if getattr(exc, "errno", None) in (errno.EMFILE, errno.ENOMEM, errno.EAGAIN):
        return True
    _text = f"{type(exc).__name__}: {exc}".lower()
    return any(k in _text for k in _SPAWN_FAILED_HINTS)


_NO_SUBCOMMAND_HINTS = ("unrecognized arguments", "unknown command",
                        "invalid choice", "no such option")
_DEPS_MISSING_HINTS = ("modulenotfounderror", "importerror", "no module named",
                       "agent-client-protocol", "agent_client_protocol")


def _acp_requests() -> str:
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": 1, "clientCapabilities": {}}}
    new = {"jsonrpc": "2.0", "id": 2, "method": "session/new",
           "params": {"cwd": os.getcwd(), "mcpServers": {}}}
    return json.dumps(init) + "\n" + json.dumps(new) + "\n"


def _is_jsonrpc_response(line: str) -> bool:
    try:
        msg = json.loads(line)
    except Exception:
        return False
    if not isinstance(msg, dict):
        return False
    return any(k in msg for k in ("id", "result", "error", "method"))


def _acp_probe_detailed(cli: str, timeout: float | None = None) -> dict:
    out = {"healthy": False, "status": ACP_FAIL, "reason": ACP_FAIL, "error": ""}
    try:
        proc = spawn_popen([cli, "acp"], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True)
    except OSError as e:
        err = f"{type(e).__name__}: {e}"[:300]
        if _is_spawn_failure(e):
            out.update(status=ACP_SPAWN_FAILED, reason=ACP_SPAWN_FAILED, error=err)
        else:
            out.update(status=ACP_FAIL, reason=ACP_FAIL, error=err)
        return out
    except Exception as e:
        out.update(status=ACP_FAIL, reason=ACP_FAIL, error=f"{type(e).__name__}: {e}"[:300])
        return out

    def _cleanup():
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        for s in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if s:
                    s.close()
            except Exception:
                pass
        release_popen(proc)

    try:
        try:
            proc.stdin.write(_acp_requests())
            proc.stdin.flush()
        except Exception:
            pass
        box = {}

        def _read():
            try:
                box["line"] = proc.stdout.readline()
            except Exception:
                box["line"] = ""

        _wait = ACP_CHECK_TIMEOUT if timeout is None else max(0.1, float(timeout))
        reader = threading.Thread(target=_read, daemon=True)
        reader.start()
        reader.join(_wait)
        line = (box.get("line") if not reader.is_alive() else "") or ""
        line = line.strip()
        if line:
            if _is_jsonrpc_response(line):
                out.update(healthy=True, status=ACP_OK, reason=ACP_OK, error="")
            else:
                out.update(status=ACP_FAIL, reason=ACP_FAIL, error=line[:300])
            return out
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
        try:
            err = proc.stderr.read() or ""
        except Exception:
            err = ""
        low = err.lower()
        if any(k in low for k in _SPAWN_FAILED_HINTS):
            out.update(status=ACP_SPAWN_FAILED, reason=ACP_SPAWN_FAILED, error=err.strip()[:300])
        elif any(k in low for k in _NO_SUBCOMMAND_HINTS):
            out.update(status=ACP_NO_SUBCOMMAND, reason=ACP_NO_SUBCOMMAND, error=err.strip()[:300])
        elif any(k in low for k in _DEPS_MISSING_HINTS):
            out.update(status=ACP_DEPS_MISSING, reason=ACP_DEPS_MISSING, error=err.strip()[:300])
        else:
            out.update(status=ACP_MODEL_UNREACHABLE, reason=ACP_MODEL_UNREACHABLE,
                       error=(err.strip() or f"no JSON-RPC response within {_wait}s")[:300])
        return out
    finally:
        _cleanup()


def _acp_probe(cli: str, timeout: float | None = None) -> tuple:
    det = _acp_probe_detailed(cli, timeout=timeout)
    return bool(det.get("healthy")), det.get("status") or ACP_FAIL


def _acp_check(cli: str, timeout: float | None = None) -> bool:
    ok, _reason = _acp_probe(cli, timeout=timeout)
    return ok


def _pyvenv_scripts_dir(python_exe: str) -> str:
    try:
        d = os.path.dirname(python_exe)
        if os.path.isfile(os.path.join(d, "pyvenv.cfg")):
            return d
        for _ in range(2):
            d = os.path.dirname(d)
            if not d or d == os.path.dirname(d):
                break
            if os.path.isfile(os.path.join(d, "pyvenv.cfg")):
                sub = os.path.join(d, "Scripts")
                if os.path.isfile(os.path.join(sub, "python.exe")):
                    return sub
                if os.path.isdir(os.path.join(d, "bin")):
                    return os.path.join(d, "bin")
    except Exception:
        pass
    base = os.path.dirname(python_exe)
    if (os.path.isfile(os.path.join(base, "python.exe"))
            or os.path.isfile(os.path.join(base, "python"))):
        return base
    return ""


def _resolve_py_launcher_python() -> str:
    try:
        res = subprocess.run(
            ["py", "-3", "-c",
             "import sys; print(sys.executable or getattr(sys, '_base_executable', ''))"],
            capture_output=True, text=True, timeout=10)
        if res.returncode == 0:
            path = (res.stdout or "").strip().splitlines()
            if path and path[0]:
                return path[0]
    except Exception:
        pass
    return ""


_CMD_PY_LINE = re.compile(
    r'^\s*@?\s*"?(py|python|pythonw)"?\s+(?:-\S+\s+)*"([^"\n]+\.exe)"',
    re.IGNORECASE)
_CMD_PY_PLAIN = re.compile(
    r'^\s*@?\s*"?((?:[A-Za-z]:[\\/]|/|%~dp0[\\/]?)[^"\n]*?python(?:w)?\.exe)"?',
    re.IGNORECASE)


def _cmd_python_candidates(content: str, launcher_dir: str = "") -> list:
    out = []
    for line in (content or "").splitlines():
        m = _CMD_PY_PLAIN.search(line)
        if m:
            cand = m.group(1)
            if cand.lower().startswith("%~dp0"):
                if not launcher_dir:
                    continue
                cand = os.path.join(launcher_dir, cand[len("%~dp0"):].lstrip("\\/"))
            out.append(cand.replace("\\", "/"))
            continue
        m2 = _CMD_PY_LINE.search(line)
        if m2:
            cand = m2.group(2)
            if os.path.basename(cand).lower().startswith("python"):
                out.append(cand.replace("\\", "/"))
    return out


def _hermes_venv_bin_windows(cli: str) -> str:
    try:
        launcher_dir = os.path.dirname(os.path.realpath(cli))
        ext = os.path.splitext(cli)[1].lower()
        if ext == ".exe":
            if os.path.isfile(os.path.join(launcher_dir, "python.exe")):
                return launcher_dir
            return ""
        with open(cli, "r", encoding="utf-8", errors="replace") as f:
            content = f.read(8192)
        for cand in _cmd_python_candidates(content, launcher_dir):
            if os.path.isfile(cand):
                scripts = _pyvenv_scripts_dir(cand)
                if scripts:
                    return scripts
        if os.path.isfile(os.path.join(launcher_dir, "python.exe")):
            return launcher_dir
        if re.search(r'^\s*@?\s*"?py"?\s', content, re.IGNORECASE):
            exe = _resolve_py_launcher_python()
            if exe and os.path.isfile(exe):
                scripts = _pyvenv_scripts_dir(exe)
                if scripts:
                    return scripts
        return ""
    except Exception:
        return ""


def _hermes_venv_bin(cli: str) -> str:
    try:
        if not os.path.isfile(cli):
            return ""
        if os.path.splitext(cli)[1].lower() in (".exe", ".cmd", ".bat"):
            return _hermes_venv_bin_windows(cli)
        real = os.path.realpath(cli)
        with open(real, "r", encoding="utf-8", errors="replace") as f:
            content = f.read(4096)
        m = re.search(r'exec\s+"([^"\n]+/bin/hermes)"', content)
        if not m:
            m = re.search(r'exec\s+([^\s"\n]+/bin/hermes)(?:\s|")', content)
        if m and os.path.isfile(m.group(1)):
            return os.path.dirname(m.group(1))
        m2 = re.search(r'exec\s+"([^"\n]+/bin/python[0-9.]*)"\s+-m', content)
        if m2 and os.path.isfile(m2.group(1)):
            return os.path.dirname(m2.group(1))
        first = content.splitlines()[0] if content else ""
        if first.startswith("#!"):
            parts = first[2:].strip().split()
            interp = parts[0] if parts else ""
            if (interp.startswith("/") and not interp.endswith("/env")
                    and os.path.basename(interp).startswith("python")
                    and os.path.isfile(interp)):
                return os.path.dirname(interp)
            if interp.endswith("/env") and len(parts) >= 2:
                env_target = parts[1]
                if os.path.basename(env_target).startswith("python"):
                    resolved = shutil.which(env_target) or ""
                    if resolved and os.path.isfile(resolved):
                        return os.path.dirname(resolved)
    except Exception:
        pass
    return ""


def _venv_pip(venv_bin: str) -> str:
    for name in ("pip.exe", "pip"):
        cand = os.path.join(venv_bin, name)
        if os.path.isfile(cand):
            return cand
    return os.path.join(venv_bin, "pip")


def _ensure_hermes_acp(cli: str) -> bool:
    try:
        if not cli:
            return False
        det = _acp_probe_detailed(cli)
        if det.get("healthy"):
            return True
        reason = det.get("status") or ACP_FAIL
        err = det.get("error") or ""
        if reason == ACP_SPAWN_FAILED:
            log.warning(
                f"hermes ACP 探活子进程启动失败（{cli}，reason={reason}，error={err}）。"
                f"常见原因：fd 打满（EMFILE/Errno 24）、内存或进程数受限。"
                f"排查：ulimit -n / lsof -p <worker pid> | wc -l；"
                f"systemd 部署请确认 LimitNOFILE（安装器模板为 524288）。"
                f"该状态不计入探活连续失败，不会摘除引擎。")
            return False
        if reason == ACP_NO_SUBCOMMAND:
            log.warning(
                f"hermes 不支持 acp 子命令（{cli}，reason={reason}，error={err}）。"
                f"请升级 hermes 至支持 ACP 的版本；自动补装无法修复该问题。")
            return False
        if reason == ACP_DEPS_MISSING:
            venv_bin = _hermes_venv_bin(cli)
            hint = (f"{_venv_pip(venv_bin)} install agent-client-protocol"
                    if venv_bin else "pip install agent-client-protocol")
            log.warning(
                f"hermes ACP 依赖缺失（{cli}，reason={reason}，error={err}）。"
                f"请人工在 hermes 所属 venv 安装：{hint}（Issue #1982 起不再自动补装）。")
            return False
        if reason == ACP_MODEL_UNREACHABLE:
            log.warning(
                f"hermes ACP 协议/模型不可达（{cli}，reason={reason}，error={err}）。"
                f"请检查 provider/model 配置与网络连通性（非依赖缺失，不自动补装）。")
            return False
        log.warning(
            f"hermes ACP 探活失败（{cli}，reason={reason}，error={err}）。"
            f"请执行 `{cli} acp` 复现并检查 hermes 版本/依赖/配置。")
        return False
    except Exception as e:
        log.warning(f"hermes ACP 探测异常（按 unhealthy 注册）: {e}")
        return False
