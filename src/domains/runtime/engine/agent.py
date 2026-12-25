
from src.kernel.user_ids import has_user_id
import sys

if sys.version_info < (3, 10):
    print(f"RuntimeAgent requires Python >= 3.10 (got {sys.version.split()[0]}). "
          f"请用 python3.12 重建 venv: python3.12 -m venv .venv && .venv/bin/pip install aiohttp bcrypt click httpx",
          file=sys.stderr)
    sys.exit(1)

import asyncio, json, os, random, re, time
import contextlib
import base64 as _b64
import urllib.request as _urllib
import shutil as _shutil

# `--self-check` 预检失败退出码：复用 isolated_pidns.EXIT_PREFLIGHT_FAILED
# （单一来源；来源登记见其定义处）。
from src.domains.runtime.engine.isolated_pidns import (
    EXIT_PREFLIGHT_FAILED as _EXIT_PREFLIGHT_FAILED,
)

_CODEARTS_ALLOW_PERMS = [
    {"permission": "browser", "pattern": "*", "action": "ask"},
    {"permission": "edit", "pattern": "*", "action": "allow"},
    {"permission": "write", "pattern": "*", "action": "allow"},
    {"permission": "webfetch", "pattern": "*", "action": "ask"},
    {"permission": "websearch", "pattern": "*", "action": "allow"},
    {"permission": "external_directory_write", "pattern": "*", "action": "allow"},
    {"permission": "external_directory_read", "pattern": "*", "action": "allow"},
    {"permission": "dotfile", "pattern": "*", "action": "ask"},
]

from src.kernel.config import log, CHAT_CWD_BASE, log_context
from src.kernel.security_audit import strip_keyring_local_admin_env
from src.domains.runtime.engine.client import CredentialRevokedError
from src.domains.runtime.engine.metrics_collect import (
    _unix_metrics_psutil_fill, _windows_metrics_fallback, disk_capacity_snapshot,
)
from src.domains.runtime.engine.runtime_id_guard import RuntimeIdMissingError, RUNTIME_ID_MISSING
from src.domains.runtime.engine.acp_bootstrap import _is_spawn_failure
# Issue #6187：探活缺省间隔的唯一来源（worker 周期探测 / server 新鲜窗口 / insight
# 探活循环共用）——两侧缺省漂移会让「新鲜窗口(2×间隔) 短于间隔」重现 #700 healthy 抖动。
from src.domains.runtime.engine.probe_defaults import resolve_probe_interval_seconds
from src.domains.runtime.engine import obs_counter as _obs_counter_mod
# Issue #4423：worker 侧 QA 交付环境装配与 direct 共用 repogit 交付段的唯一实现
# （顶层符号导入 → tests/test_import_symbol_integrity.py 覆盖缺符号；此前 worker 侧
#  `delivery_info` / `GRAPE_DELIVERY_*` 全文 0 命中，交付环境只存在于 direct 的注释里）。
from src.domains.runtime.engine.repogit import (
    QA_DELIVERY_ENV_BUILD_FAILED_METRIC,
    _build_qa_delivery_env,
    record_qa_delivery_env_build_failed,
)
# R11.4: _get_task_token 抽取到 src/domains/mgmt/user/db.py，统一调用。
# （2026-10-21 恢复：fbc499c4a 曾把调用点换成裸 task.get("repo_gitcode_token")，
#   丢失路径 B 托管仓库的实时获取+自动刷新回退，6/29 近期任务 token 为空会受影响。）
# token 取值走 owner 域 public（原 import mgmt.user.db 内部函数）
from src.domains.mgmt import public as _mgmt_token
# Issue #4802 / PR #2744 复审 Required-1：结果失败判据与原因文案的中立单一来源。
# 云端结果经 _execute_fn 注入回流到本文件 _run_loop，生产侧（cloud_worker）与消费侧
# 必须共用同一判据，否则合成文案路径退化时结果会回落到 no done event 兜底。
from src.domains.runtime.engine.result_flags import (
    result_failure_reason as _result_failure_reason,
    result_is_error as _result_is_error,
)

# Issue #6757：claim 后无法执行而回队时的原因码。任务从未执行、只是没抢到可用槽位，
# 与 sandbox_capacity_queue 同语义：服务端据此保留 created_at（不乱序）、按连续
# throttle 转停放退避，避免「领取-退回」热循环。会话冲突与容量不足共用回队契约，
# 仅 reason 区分现场。
_WORKER_CAPACITY_QUEUE_REASON = "worker_capacity_queue"
_SESSION_BUSY_QUEUE_REASON = "session_busy_queue"


def _get_task_token(task: dict) -> str:
    return _mgmt_token.task_token(task)

# 凭据吊销信号（全局）：_wrap 独立 task 中感知 401 时置位，主循环检查后退出进程。
# create_task 的异常不穿透主循环，用 Event 跨 task 传递退出信号。
_credential_revoked = asyncio.Event()

# Issue #3878：被撤权凭据（401/403）是不可恢复错误——无条件 300s 周期重注册只会
# 制造 401 风暴（生产实测单引擎 24h 1,190 条拒绝日志，同 IP 其余引擎全 200）。
# 客户端三件事：
#   1. 按状态码分流：401/403 → 永久错误（落本地终态 + ERROR 告警 + 停止重注册）；
#      网络/5xx/超时保持既有退避重试；
#   2. 本地终态文件（安装形态落 `<install>/data/worker-credential-state.json`，
#      源码裸跑回退 `~/.grape`；token sha256 锚定）：
#      daemon/看门狗拉起重启时若 RUNTIME_TOKEN 未换（hash 一致）→ 不发任何注册
#      请求直接退出（42），把「重启重放 401」的最后一环也止住；
#   3. 恢复只认显式人工动作：换新 token（hash 不同自动失效）/ 删除终态文件 /
#      重装；注册成功也会清除终态（服务端撤销是误判时自愈）。
RUNTIME_CREDENTIAL_INVALID = "RUNTIME_CREDENTIAL_INVALID"
CREDENTIAL_STATE_FILENAME = "worker-credential-state.json"


def _own_install_dir() -> str:
    """本实例安装根——os_adapter.install_dir 的别名（单一实现）。

    一个安装目录 = 一个 worker 实例，实例级状态落在这里才不会被同机其它实例覆盖。
    """
    from src.domains.runtime.engine.os_adapter import install_dir
    return install_dir()


def _credential_state_path():
    """凭据终态文件路径：跟安装根走，源码裸跑才回退 ~/.grape。

    同机可并存多个 worker 实例（`/opt/grape-cw/<uid8>`、普通线、`--dir` 实例），
    各持不同 token；机器级单份文件被后写者整文件覆盖后，先写者的终态即失忆，
    被 daemon/看门狗拉起时重放 401。真实安装（有 VERSION）落 `<install>/data/`；
    源码裸跑回退 `cache_dir()`（GRAPE_CONFIG_DIR 可覆盖，测试注入口）。
    """
    import pathlib
    from src.domains.runtime.engine.contract_guard import cache_dir
    _install = _own_install_dir()
    if _install and os.path.isfile(os.path.join(_install, "VERSION")):
        _data = os.path.join(_install, "data")
        _writable = (os.access(_data, os.W_OK) if os.path.isdir(_data)
                     else os.access(_install, os.W_OK))
        if _writable:
            return pathlib.Path(_data) / CREDENTIAL_STATE_FILENAME
    return cache_dir() / CREDENTIAL_STATE_FILENAME


def _note_credential_invalid(client, device_name, installed, *, reason: str) -> bool:
    token = str(getattr(client, "token", "") or "")
    if _credential_terminal_state_for(token):
        return False
    try:
        import hashlib as _hashlib
        _h = _hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()
    except Exception:
        return False
    _engines = [str((e or {}).get("name") or "") for e in (installed or [])
                if (e or {}).get("name")]
    _now = _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z"
    _state = {"token_hash": _h, "prefix": token[:10], "device_name": device_name or "",
              "engines": _engines, "reason": reason, "marked_at": _now}
    try:
        _path = _credential_state_path()
        _path.parent.mkdir(parents=True, exist_ok=True)
        _tmp = str(_path) + ".tmp"
        with open(_tmp, "w", encoding="utf-8") as _f:
            json.dump(_state, _f, ensure_ascii=False)
        os.replace(_tmp, _path)
    except Exception as _we:
        log.warning(f"credential terminal state persist failed: {_we}")
    log.error(
        f"{RUNTIME_CREDENTIAL_INVALID} credential rejected by server ({reason}): "
        f"device={device_name or '-'} engines={_engines} token_prefix={token[:10]}... "
        f"state_file={_credential_state_path()} — periodic re-registration stopped; "
        f"re-issue the credential on the console, update RUNTIME_TOKEN and restart "
        f"(or remove the state file to force one retry)")
    return True


def _credential_terminal_state_for(token: str) -> dict | None:
    token = str(token or "")
    try:
        import hashlib as _hashlib
        _h = _hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()
    except Exception:
        return None
    try:
        with open(_credential_state_path(), "r", encoding="utf-8") as _f:
            _st = json.load(_f)
        if isinstance(_st, dict) and _st.get("token_hash") == _h:
            return _st
    except FileNotFoundError:
        return None
    except Exception:
        log.warning("credential terminal state file unreadable, treating as absent")
        return None
    return None


def _clear_credential_terminal() -> None:
    try:
        _path = _credential_state_path()
        if _path.exists():
            _path.unlink()
    except Exception as _ce:
        log.debug(f"credential terminal state clear failed: {_ce}")


def _startup_credential_guard(token: str) -> dict | None:
    _st = _credential_terminal_state_for(token)
    if _st:
        print(f"RUNTIME_TOKEN rejected previously ({_st.get('reason')}, marked at "
              f"{_st.get('marked_at')}); worker exiting without register. Re-issue "
              f"the credential and update RUNTIME_TOKEN, or remove "
              f"{_credential_state_path()} to force one retry.", file=sys.stderr)
        log.error(
            f"{RUNTIME_CREDENTIAL_INVALID} startup blocked: token_prefix={token[:10]}... "
            f"was rejected at {_st.get('marked_at')} (reason={_st.get('reason')}); "
            f"no register attempt made")
    return _st

# Worker 日志内存缓冲区——收集最近 ERROR/WARNING 日志，心跳时上报给主控
import collections as _collections
import time as _time_mod
import threading as _threading
import subprocess as _subprocess
import datetime as _datetime


# ===== 引擎探测（worker 端，每 10 分钟对本机引擎发起测试对话）=====
# [P0b B3] 表数据源=engine/descriptors/*.json 的 probe.command（mode=cli_run），
# 运行时派生（原静态表缺 atomcode=worker 探活盲区；insight 侧镜像表缺 dsh/cursor
# ——两侧互补缺口实证，双表自此同源零漂移）。ACP 三引擎（hermes/hwcloud/
# aishell-dsh）由 _probe_engine_worker 名字分支握手探活，不在表。
# [P0b B5 复审 R9] 旧模块级命令表 _PROBE_COMMANDS/_PROBE_TIMEOUT 已删——
# 深探参数单源在 descriptor（probe.command），运行时由 probe_dispatch 派发；
# 模块级缓存还会在 import 时触发 registry 加载（探活命令查询走
# probe_dispatch.probe_deep，无名字分支）。
# ACP 探活超时（Issue：Windows 实测 hermes 冷启动 initialize/session/new 会到
# 20~23s；旧的 15s 会让冷启动机器周期性误报「ACP initialize no response」）。
# 默认 30s，可用 RUNTIME_ACP_PROBE_TIMEOUT 覆盖（5~300s）。
_ACP_PROBE_TIMEOUT = 30
# [P0b B5 探活合一] 名字分支已消：深探统一委托 probe_dispatch.probe_deep
# （按 descriptor probe.mode/impl/command 派发）。本模块保留 ACP 探活实现
# 本体（hermes/hwcloud/aishell-dsh 三函数 + Windows 兼容层）——引擎 quirk
# 代码留实现处，分派知识在 descriptor + probe_dispatch 单点。
from src.domains.runtime.engine import probe_dispatch as _probe_dispatch


def _probe_engine_worker(engine_name: str, cli_path: str, deadline=None) -> dict:
    if deadline is None:
        return _probe_dispatch.probe_deep(engine_name, cli_path)
    return _probe_dispatch.probe_deep(engine_name, cli_path, deadline=deadline)


_ACP_PROMPT_TIMEOUT = 30


def _acp_probe_timeout() -> float:
    raw = (os.environ.get("RUNTIME_ACP_PROBE_TIMEOUT") or "").strip()
    if not raw:
        return float(_ACP_PROBE_TIMEOUT)
    try:
        val = float(raw)
    except ValueError:
        log.warning(f"RUNTIME_ACP_PROBE_TIMEOUT={raw!r} not numeric, "
                    f"using default {_ACP_PROBE_TIMEOUT}s")
        return float(_ACP_PROBE_TIMEOUT)
    if not (5.0 <= val <= 300.0):
        log.warning(f"RUNTIME_ACP_PROBE_TIMEOUT={raw!r} out of range [5, 300], "
                    f"using default {_ACP_PROBE_TIMEOUT}s")
        return float(_ACP_PROBE_TIMEOUT)
    return val
# Issue #423: _read_response 防御性行数上限（保险丝，防失控流）。真正终止条件是 deadline；
# 会话通知量是动态值（三步探活实测 prompt 响应前 36 行），行数上限不得与其耦合。
_ACP_READ_MAX_LINES = 500

# ===== Windows ACP 探测兼容层（os.set_blocking 为 POSIX-only；Windows 管道不支持 select）=====
# 探测原有实现：fd 置非阻塞 + select + os.read。这两个能力在 Windows 上都不存在
# （os.set_blocking 属性缺失 / select.select 仅支持 socket），导致 hermes/hwcloud
# ACP 探活必然 AttributeError 立即失败 → 引擎被判 unhealthy，服务端不派任务。
# 兼容层：后台读线程把字节推进队列，_read_response 侧带 deadline 消费，语义与原实现一致。
_win_acp_pumps: dict = {}


def _win_acp_queue(proc):
    import queue as _queue
    import threading as _threading

    key = id(proc)
    q = _win_acp_pumps.get(key)
    if q is not None:
        return q
    q = _queue.Queue()
    _win_acp_pumps[key] = q

    def _pump():
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                q.put(chunk)
        except Exception:
            pass
        finally:
            q.put(b"")

    _t = _threading.Thread(target=_pump, daemon=True, name="acp-probe-pump")
    _t.start()
    try:
        _win_acp_threads.setdefault(key, []).append(_t)
    except Exception:
        pass
    return q


def _win_acp_read_response(proc, send, buf, req_id: int, timeout: float):
    import json as _json
    import queue as _queue

    q = _win_acp_queue(proc)
    deadline = _time_mod.time() + timeout
    _lines = 0
    while _time_mod.time() < deadline and _lines < _ACP_READ_MAX_LINES:
        _remaining = max(deadline - _time_mod.time(), 0.0)
        try:
            _chunk = q.get(timeout=_remaining) if _remaining > 0 else q.get_nowait()
        except _queue.Empty:
            if proc.poll() is not None:
                return None
            continue
        if not _chunk:
            return None
        buf.extend(_chunk)
        while buf:
            _nl = buf.find(b"\n")
            if _nl < 0:
                if _time_mod.time() >= deadline:
                    return None
                break
            _raw = bytes(buf[:_nl])
            del buf[:_nl + 1]
            _lines += 1
            _line = _raw.strip().decode("utf-8", errors="replace")
            if not _line.startswith("{"):
                continue
            try:
                _msg = _json.loads(_line)
            except _json.JSONDecodeError:
                continue
            if "id" not in _msg or "method" in _msg:
                if "method" in _msg and "id" in _msg:
                    try:
                        send({"jsonrpc": "2.0", "id": _msg["id"], "result": {"optionId": ""}})
                    except Exception:
                        pass
                continue
            if _msg.get("id") == req_id and ("result" in _msg or "error" in _msg):
                return _msg
    return None


_win_acp_stderr: dict = {}
# Issue #1982 复审：按 id(proc) 登记的 pump/stderr 读线程，_close_proc_pipes 关闭
# 管道（产生 EOF/读异常）后 join 回收，避免线程对象与缓存残留。
_win_acp_threads: dict = {}


def _win_acp_drain_stderr(proc):
    import threading as _threading

    key = id(proc)
    buf = _win_acp_stderr.get(key)
    if buf is not None:
        return buf
    buf = bytearray()
    _win_acp_stderr[key] = buf

    def _drain():
        try:
            while True:
                chunk = proc.stderr.read(65536)
                if not chunk:
                    return
                buf.extend(chunk)
                if len(buf) > 16384:
                    del buf[:-16384]
        except Exception:
            return

    _t = _threading.Thread(target=_drain, daemon=True, name="acp-probe-stderr")
    _t.start()
    try:
        _win_acp_threads.setdefault(key, []).append(_t)
    except Exception:
        pass
    return buf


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
    # Windows 探活缓存按 id(proc) 持有引用，关闭后一并释放，避免对象常驻；
    # Issue #1982 复审：先 close（产生 EOF/读异常唤醒读线程）再 join（带超时，
    # 顺序不可反——读线程阻塞在 read 上时先 join 无法唤醒），未退出的守护线程
    # 仅告警不阻塞探活路径。
    try:
        _win_acp_pumps.pop(id(proc), None)
        _win_acp_stderr.pop(id(proc), None)
    except Exception:
        pass
    try:
        for _t in _win_acp_threads.pop(id(proc), None) or []:
            try:
                if _t.is_alive():
                    _t.join(timeout=1.5)
                if _t.is_alive():
                    log.warning(f"acp probe reader thread still alive after join(1.5s): {_t.name}")
            except Exception:
                pass
    except Exception:
        pass


class _ProbeIOTimeout(RuntimeError):
    pass


def _probe_remaining(deadline) -> float | None:
    if deadline is None:
        return None
    return deadline - _time_mod.monotonic()


def _probe_step_timeout(default: float, deadline) -> float:
    _rem = _probe_remaining(deadline)
    if _rem is None:
        return float(default)
    return max(min(float(default), _rem), 0.0)


def _acp_default_deadline() -> float:
    # 无外部 deadline 时自设单次总预算：initialize / session/resume / session/new
    # 三步（_acp_probe_timeout）+ prompt。resume 静默超时会挤占回落 new 的预算，
    # 把本可成功的 new 截断成 no response → false fail 并触发整轮重试（Issue #6187 F3）。
    return _time_mod.monotonic() + _acp_probe_timeout() * 3 + _ACP_PROMPT_TIMEOUT


def _acp_probe_deadline(deadline=None) -> float:
    _own = _acp_default_deadline()
    if deadline is None:
        return _own
    return min(float(deadline), _own)


def _send_bounded(proc, payload: bytes, timeout: float) -> None:
    if timeout <= 0:
        raise _ProbeIOTimeout("probe budget exhausted before stdin write")
    box: dict = {}

    def _write():
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except Exception as _we:  # noqa: BLE001 - 交给调用线程判定
            box["err"] = _we

    _t = _threading.Thread(target=_write, daemon=True, name="acp-probe-send")
    _t.start()
    _t.join(timeout=max(float(timeout), 0.0))
    if _t.is_alive():
        # CS7-07：writer 线程此际仍阻塞在 write() 上，join 会把调用方一并挂死
        # （守护线程设计使然）——不能在此 join。留 daemon 线程遗弃的显式痕迹：
        # 收口由调用方 _terminate_proc_tree 树级终止完成（杀掉持有管道写句柄的
        # 孙进程后 write 自然解除/抛错，均被 _write 内 except 吞掉，无人再读 box）。
        log.warning("acp-probe-send writer still blocked after %.1fs; abandoning "
                    "(tree-kill will release it)", float(timeout))
        raise _ProbeIOTimeout(f"stdin write blocked > {timeout:.1f}s")
    if box.get("err") is not None:
        raise box["err"]


def _terminate_proc_tree(proc, grace: float = 5.0) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception as _pe:  # noqa: BLE001 - poll 不可用按未退出处理
        log.debug(f"probe proc poll failed: {type(_pe).__name__}: {_pe}")

    def _kill_tree():
        if os.name == "nt":
            try:
                _subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True, stdin=_subprocess.DEVNULL, timeout=10,
                )
            except Exception as _ke:  # noqa: BLE001 - 回退到单进程 kill
                log.debug(f"taskkill /T pid={getattr(proc, 'pid', None)} failed: "
                          f"{type(_ke).__name__}: {_ke}")
        else:
            try:
                os.killpg(os.getpgid(proc.pid), 15)
            except Exception as _ke:  # noqa: BLE001 - 回退到单进程 terminate
                log.debug(f"killpg pid={getattr(proc, 'pid', None)} failed: "
                          f"{type(_ke).__name__}: {_ke}")
                try:
                    proc.terminate()
                except Exception as _te:  # noqa: BLE001
                    log.debug(f"terminate pid={getattr(proc, 'pid', None)} failed: {_te}")

    _kill_tree()
    try:
        proc.wait(timeout=grace)
        return
    except Exception as _we:  # noqa: BLE001 - 未退出则强杀整棵树
        log.debug(f"probe proc wait({grace}s) timed out: {type(_we).__name__}")
    if os.name != "nt":
        try:
            os.killpg(os.getpgid(proc.pid), 9)
        except Exception:
            return
    else:
        try:
            _subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True, stdin=_subprocess.DEVNULL, timeout=10,
            )
        except Exception:
            return
    try:
        proc.wait(timeout=2)
    except Exception as _we:  # noqa: BLE001 - 强杀后仍等不到，交给上层告警
        log.warning(f"probe proc pid={getattr(proc, 'pid', None)} still alive after tree kill: "
                    f"{type(_we).__name__}")


def _acp_stderr_tail(proc, timeout: float = 1.0) -> str:
    try:
        if proc is None:
            return ""
        if os.name == "nt":
            _buf = _win_acp_stderr.get(id(proc)) or b""
            _text = bytes(_buf[-16384:]).decode("utf-8", "replace")
            return _text.strip().replace("\n", " | ")[-300:]
        import select as _sel
        _fd = proc.stderr.fileno()
        _deadline = _time_mod.time() + max(float(timeout), 0.0)
        _chunks: list[bytes] = []
        _total = 0
        while _total < 16384:
            _remaining = _deadline - _time_mod.time()
            if _remaining <= 0:
                break
            _ready, _, _ = _sel.select([_fd], [], [], _remaining)
            if not _ready:
                break
            _chunk = os.read(_fd, 65536)
            if not _chunk:
                break
            _chunks.append(_chunk)
            _total += len(_chunk)
        _text = b"".join(_chunks).decode("utf-8", "replace")
        return _text.strip().replace("\n", " | ")[-300:]
    except Exception as _e:  # noqa: BLE001 - 诊断信息取不到不影响结论
        log.debug(f"acp stderr tail unavailable: {type(_e).__name__}: {_e}")
        return ""


# 引擎探测间隔。Issue #6187（D）：缺省 600s → 1800s（30 分钟）——探针会话复用后，
# 剩余噪声（每轮一次 prompt / title_generation）与频率线性相关；缺省值与解析单源在
# probe_defaults（server 新鲜窗口 = 2×本值、insight 循环同源）。RUNTIME_PROBE_INTERVAL
# 覆盖语义不变；非法值统一回退并告警（复审 F2：不再在导入期 ValueError）。
_PROBE_INTERVAL = resolve_probe_interval_seconds()

# Issue #2791（P1-13）：首探时延窗口。worker 安装/启动完成（注册成功、或重注册拾起
# 「起机后新装的引擎」）属于「安装完成事件」，必须立即探测，失败按指数退避重试，
# 把「安装完成 → 首探 ok」压进 60s（P95）。此前只有注册时的一次性探测 + 600s 周期，
# 新装引擎实测要等约 10 分钟才第一次被判 ok（母单 #2747 P1-13）。
_PROBE_RETRY_BASE = float(os.environ.get("RUNTIME_PROBE_RETRY_BASE", "4"))
_PROBE_RETRY_MAX = float(os.environ.get("RUNTIME_PROBE_RETRY_MAX", "20"))
_PROBE_FIRST_WINDOW = float(os.environ.get("RUNTIME_PROBE_FIRST_WINDOW", "60"))

# Issue #2791（评审 P2）：窗口起点必须贴近「安装完成」而不是「检测到安装」。
# 重注册周期（RUNTIME_REREGISTER_INTERVAL，默认 300s）是防 id 静默失效的兜底节奏，
# 拿它做「新装引擎」的唯一发现手段，install→首探 ok 最坏 = 300 + 60 秒（> 60s 口径）。
# 于是再加一档廉价发现（只查 PATH，不跑 CLI/握手，15s 量级）：命中新装引擎即立即
# 重注册 + 进首探窗口，install→ok 上界 ≈ 发现间隔 + 窗口首个尝试点（t=0）。
_FAST_DISCOVER_INTERVAL = float(os.environ.get("RUNTIME_FAST_DISCOVER_INTERVAL", "15"))
# 定期重注册间隔（防服务端重启后 runtime id 静默失效）
_REREGISTER_INTERVAL = float(os.environ.get("RUNTIME_REREGISTER_INTERVAL", "300"))

# Issue #4082（PR #2066 审查 Optional ①）：注册回包部分 id 非法时不把整响应判死——
# 合法 id 已上线，但**缩短下次重注册**（不等满周期）以尽快补齐错 id 的引擎；
# 60s 远大于主循环周期又不至于变成注册风暴。
_PARTIAL_ID_REREGISTER_BACKOFF = float(
    os.environ.get("RUNTIME_PARTIAL_ID_REREGISTER_BACKOFF", "60"))

# Issue #378: 按 agent_type 差异化静默超时阈值（coding/qa 放宽到 1200s，其余默认 300s）。
# 在 _execute_task 中以 setdefault 语义注入 env，底层各 backend 读 env 生效：
#   - executor.py       _silent_window  读 AGENT_SILENT_WINDOW
#   - hermes_acp.py     _SILENT_TIMEOUT 读 HERMES_SILENT_TIMEOUT
#   - hwcloud_acp.py    _SILENT_TIMEOUT 读 RUNTIME_TOOL_SILENT_TIMEOUT（已支持）
# coding/QA 长任务（编译/构建/PR 审查）常长时间无流式输出，300s 会在正常进行中误杀。
_AGENT_SILENT_TIMEOUTS = {"coding": 1200, "qa": 1200, "vod": 1200, "issue": 1200}
# [看门狗 2026-11-12] vod/issue 加入放宽名单: 长工作流(2.5h/30+轮 LLM)每轮赌一次
# "300s 内吐首 token", LLM 网关偶发停摆一次即全盘作废(实测 t_06416195392a:
# API call #30 latency=3.8s 正常, 下一轮 OpenAI client created 后 300s 零事件被杀).
# 与 coding/qa 同口径 1200s. 注意: 该 env 此前在 ACP 会话路径根本没被消费(见 executor.py 修复).
_DEFAULT_SILENT_WINDOW = 300

_worker_url_probe_cache: dict = {}
_worker_url_probe_lock = _threading.Lock()
_worker_probe_results: dict = {}
_worker_probe_lock = _threading.Lock()
_worker_probe_thread = None
_worker_probe_started = False
# Issue #490：已成功发送的探针观测指纹 {engine_name: last_probe}。
# 心跳成功后写回；未变化的观测（last_probe 相同）不再重复发送，避免服务端重放计数。
_last_sent_probe_fingerprint: dict = {}


def _acp_error_detail(resp: dict) -> str:
    err = (resp or {}).get("error") or {}
    if not isinstance(err, dict):
        return str(err)[:400]
    msg = str(err.get("message") or "")
    data = err.get("data")
    details = ""
    if isinstance(data, dict):
        details = str(data.get("details") or data.get("reason") or "")
    elif data:
        details = str(data)
    if details and details not in msg:
        return f"{msg} [details={details}]"[:400]
    return msg[:400]


def _format_no_done_event_message(result) -> str:
    _bits = []
    if isinstance(result, dict):
        try:
            _bits.append(f"result.keys()={sorted(result.keys())}")
        except Exception:  # noqa: BLE001 - 异构 key 排序失败不影响报错
            _bits.append(f"result.keys()={list(result.keys())}")
        # Issue #5432：缺值显式 null，不用 'n/a'（跨仓对账区分「确实没有」与「字段未采」）。
        _sid = result.get("sandbox_id")
        _bits.append(f"sandbox_id={_sid if _sid not in (None, '') else 'null'}")
    _ctx = f" ({', '.join(_bits)})" if _bits else ""
    return f"no done event{_ctx}"


def _failure_stderr_hint(result) -> str:
    if not isinstance(result, dict):
        return ""
    _text = str(result.get("stderr") or "").strip()
    if not _text:
        return ""
    try:
        from src.domains.runtime.engine.payload_guard import redact as _redact
    except Exception:  # noqa: BLE001 - 脱敏模块不可用不阻断失败上报
        _redact = None
    return (_redact(_text) if _redact is not None else _text)[-2000:]


def _report_error_evidence(result) -> list:
    """失败/完成上报的错误证据：一手错误帧在前，合成诊断以 synthetic 标记在后。

    旧 payload 只有文本 errors 时按合成诊断上报——没有结构化帧的文本不能冒充
    一手失败证据，收口因此只按结构判断完成证据。
    """
    if not isinstance(result, dict):
        return []
    frames = list(result.get("error_frames") or [])
    diagnostics = list(result.get("diagnostics") or [])
    if not frames and not diagnostics:
        diagnostics = [{"message": str(e), "synthetic": True}
                       for e in (result.get("errors") or []) if str(e or "").strip()]
    return frames + diagnostics


def _probe_hermes_acp(cli_path: str, deadline=None) -> dict:
    if deadline is None:
        result = _probe_hermes_acp_once(cli_path)
    else:
        result = _probe_hermes_acp_once(cli_path, deadline=deadline)
    if result.get("status") == "fail" and bool(result.get("retryable")):
        _retry_deadline = deadline
        _rem = _probe_remaining(deadline)
        if _rem is not None and _rem <= 0:
            result["error"] = f"{result.get('error', '')} (retry skipped: probe budget exhausted)"
            return result
        if deadline is None:
            retry = _probe_hermes_acp_once(cli_path)
        else:
            retry = _probe_hermes_acp_once(cli_path, deadline=_retry_deadline)
        if retry.get("status") != "fail":
            _retry_suffix = (
                " (retried after stale probe session reset)"
                if result.get("retry_reason") == "stale_probe_session"
                else " (retried after cold-start timeout)")
            retry["output"] = (str(retry.get("output", "")) + _retry_suffix).strip()
            retry["latency"] = round(float(retry.get("latency", 0) or 0), 1)
            return retry
        # 两次都失败：把第一次的原因保留下来（第二次可能只是排队更久）
        retry["error"] = f"{retry.get('error', '')} | first attempt: {result.get('error', '')}"
        return retry
    return result


def _probe_state_base() -> str:
    """探针状态/工作目录的基址：实例配置目录（``os_adapter.config_dir()``）。

    Issue #6187：探针会话与固定 cwd 是实例级状态，必须按实例限域——同一 HOME 上跑
    多个 worker（不同安装根）时，机器级家目录路径会让它们串用同一条会话与同一个
    cwd（不同 HERMES_HOME 时则每轮回落 ``session/new``，降噪静默失效）。因此路径
    只从实例解析入口派生，不在此另推导安装根：

    - 默认目录安装 → ``~/.grape``（非 root）或 ``/etc/grape``（root），与实例既有
      配置/pid/version 同目录；
    - 自定义 ``--dir`` 安装 → ``<install>/etc``；
    - 取不到（异常）→ ``""``，调用点降级：不读不写状态、cwd 回落临时目录。
    """
    try:
        from src.domains.runtime.engine.os_adapter import config_dir
        return config_dir()
    except Exception as _e:  # noqa: BLE001 - 解析失败也要能探活（降级为临时目录）
        log.debug(f"probe state base unavailable: {type(_e).__name__}: {_e}")
        return ""


def _probe_session_state_path() -> str:
    """探针会话持久化文件：``<config_dir>/state/probe-session.json``（Issue #6187）。

    跨进程/重启保持探针会话复用；按 cli 维度分桶，多引擎互不串用；按实例分目录，
    同机多实例互不串用。
    """
    base = _probe_state_base()
    if not base:
        return ""
    return os.path.join(base, "state", "probe-session.json")


def _probe_workspace_path() -> str:
    """固定探针工作目录：``<config_dir>/probe-workspace``（Issue #6187 B 项）。

    替代 ``mkdtemp(prefix="hermes-probe-")``：cwd 稳定，Hermes 侧可按该目录识别
    探针会话（配合约定见 docs/issue-6187/hermes-acp-probe-session-contract.md）。
    按实例分目录——同一 HOME 上的两个 worker 不共用同一 cwd。
    """
    base = _probe_state_base()
    if not base:
        return ""
    return os.path.join(base, "probe-workspace")


def _probe_session_key(cli_path: str) -> str:
    """探针会话状态的分桶键（engine/cli 维度；空路径归 ``hermes``）。"""
    return (cli_path or "").strip() or "hermes"


def _probe_session_fingerprint(cli_path: str) -> str:
    """探针会话的凭据/配置指纹：只随“当前 Hermes 实际读取的配置/凭据”变化。

    指纹 = config.yaml/.env 原文 + Hermes 配置引用到的变量（以及常见 provider
    API key）的当前环境值。无关环境变量抖动不会触发会话重建；config/env 变了
    旧会话的 launch credentials 就不再有效，需要作废重建。
    """
    import hashlib as _hashlib
    import re as _re
    h = _hashlib.sha256()
    h.update((cli_path or "").encode("utf-8", errors="replace"))
    hermes_home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    h.update(hermes_home.encode("utf-8", errors="replace"))
    names = {
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "QWEN_API_KEY",
        "DASHSCOPE_API_KEY", "OPENROUTER_API_KEY",
    }
    for name in ("config.yaml", ".env"):
        fp = os.path.join(hermes_home, name)
        try:
            with open(fp, "rb") as _f:
                raw = _f.read()
        except OSError:
            continue
        h.update(name.encode("ascii"))
        h.update(raw)
        text = raw.decode("utf-8", errors="replace")
        for m in _re.finditer(
                r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
                text):
            names.add(m.group(1) or m.group(2))
        if name == ".env":
            for line in text.splitlines():
                m = _re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
                if m:
                    names.add(m.group(1))
    for k in sorted(names):
        val = os.environ.get(k)
        if val is not None:
            h.update(k.encode("utf-8", errors="replace"))
            h.update(b"=")
            h.update(val.encode("utf-8", errors="replace"))
            h.update(b"\0")
    return h.hexdigest()


def _probe_session_entry_load(cli_path: str) -> dict:
    """读取某个 cli_path 的持久化会话条目（含 sessionId/fingerprint）；缺失→{}。"""
    import json as _json
    path = _probe_session_state_path()
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as _f:
            data = _json.load(_f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as _e:
        log.debug(f"probe session state unreadable ({path}): {type(_e).__name__}: {_e}")
        return {}
    if not isinstance(data, dict):
        return {}
    buckets = data.get("sessions")
    if not isinstance(buckets, dict):
        return {}
    entry = buckets.get(_probe_session_key(cli_path))
    return entry if isinstance(entry, dict) else {}


def _probe_extract_session_id(result) -> str:
    """从 ACP 响应中提取 sessionId（对齐 hermes_acp._extract_session_id 口径）。

    hermes 的 session/resume 成功时把 id 回放在
    ``_meta.hermes.sessionProvenance.acpSessionId``；未知 id 则**不报错**并返回
    不含 sessionId 的结果（`agents/hermes_acp.py` 事故注记）。因此调用方必须按
    「无 id = 复用失败」处理，绝不能把陈旧 id 带进 prompt。
    """
    if not result or not isinstance(result, dict):
        return ""
    sid = result.get("sessionId") or result.get("session_id")
    if sid:
        return sid
    meta = result.get("_meta", {})
    if isinstance(meta, dict):
        provenance = meta.get("hermes", {})
        if isinstance(provenance, dict):
            hp = provenance.get("sessionProvenance", {})
            if isinstance(hp, dict):
                sid = hp.get("acpSessionId") or hp.get("currentHermesSessionId")
                if sid:
                    return sid
    return ""


def _probe_session_id_load(cli_path: str) -> str:
    """读取持久化的探针 sessionId；任何异常/缺失 → ``""``（静默降级）。"""
    entry = _probe_session_entry_load(cli_path)
    sid = entry.get("sessionId")
    return sid if isinstance(sid, str) else ""


def _probe_session_state_write(path: str, data: dict) -> bool:
    """原子写回整个 probe-session.json；调用方需持有 ``_probe_session_state_lock``。"""
    import json as _json
    import tempfile as _tempfile
    parent = os.path.dirname(path)
    tmp = ""
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        _fd, tmp = _tempfile.mkstemp(
            dir=parent or ".", prefix=".probe-session-", suffix=".tmp")
        os.close(_fd)
        with open(tmp, "w", encoding="utf-8") as _f:
            _json.dump(data, _f)
        os.replace(tmp, path)
        tmp = ""
        return True
    except (OSError, TypeError, ValueError) as _e:
        log.debug(f"probe session state write failed ({path}): {type(_e).__name__}: {_e}")
        if tmp:
            try:
                os.unlink(tmp)
            except OSError as _ce:
                log.debug(f"probe session state tmp cleanup skipped: {type(_ce).__name__}: {_ce}")
        return False


def _probe_session_state_lock(path: str):
    """跨进程互斥锁（独立 .lock 文件 + flock），保护状态文件的读-改-写。"""
    import contextlib as _contextlib
    try:
        import fcntl as _fcntl
    except ImportError:
        _fcntl = None

    @_contextlib.contextmanager
    def _locked():
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if _fcntl is None:
            yield
            return
        fd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX)
            yield
        finally:
            try:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
            finally:
                os.close(fd)

    return _locked()


def _probe_session_id_save(cli_path: str, session_id: str, fingerprint: str = "") -> bool:
    """写回探针 sessionId（锁内读-改-写 + 原子替换）；失败只 debug 并返回 False。

    ``fingerprint`` 可由调用方传入（单次探活只算一次）；不传时按当前配置计算。
    """
    import json as _json
    if not session_id:
        return False
    path = _probe_session_state_path()
    if not path:
        return False
    _fp = fingerprint or _probe_session_fingerprint(cli_path)
    try:
        with _probe_session_state_lock(path):
            data: dict = {"version": 1, "sessions": {}}
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as _f:
                        _existing = _json.load(_f)
                    if isinstance(_existing, dict) and isinstance(_existing.get("sessions"), dict):
                        data["sessions"].update(_existing["sessions"])
                except (OSError, ValueError) as _e:
                    log.debug(f"probe session state merge skipped ({path}): "
                              f"{type(_e).__name__}: {_e}")
            data["sessions"][_probe_session_key(cli_path)] = {
                "sessionId": session_id,
                "fingerprint": _fp,
                "updatedAt": _time_mod.strftime("%Y-%m-%dT%H:%M:%SZ", _time_mod.gmtime()),
            }
            return _probe_session_state_write(path, data)
    except OSError as _e:
        log.debug(f"probe session state not writable ({path}): {type(_e).__name__}: {_e}")
        return False


def _probe_session_id_delete(cli_path: str) -> bool:
    """删除状态文件里某个 cli_path 的会话桶（锁内读-改-写 + 原子替换）。"""
    import json as _json
    path = _probe_session_state_path()
    if not path or not os.path.exists(path):
        return False
    key = _probe_session_key(cli_path)
    try:
        with _probe_session_state_lock(path):
            try:
                with open(path, "r", encoding="utf-8") as _f:
                    data = _json.load(_f)
            except FileNotFoundError:
                return False
            except (OSError, ValueError) as _e:
                log.debug(f"probe session state unreadable on delete ({path}): "
                          f"{type(_e).__name__}: {_e}")
                return False
            if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
                return False
            if key not in data["sessions"]:
                return False
            data["sessions"].pop(key, None)
            return _probe_session_state_write(path, data)
    except OSError as _e:
        log.debug(f"probe session state delete failed ({path}): {type(_e).__name__}: {_e}")
        return False


def _probe_workspace_ensure() -> tuple:
    """确保固定探针 cwd 存在，返回 ``(cwd, is_temp)``（Issue #6187 B 项）。

    - 正常：``<config_dir>/probe-workspace``（``exist_ok=True`` 幂等，同实例的并发探针共享）；
    - 家目录只读/不可创建：回落 ``mkdtemp``，由调用方在 ``finally`` 清理（原来的行为）；
    ``is_temp`` 决定 ``finally`` 是否回收目录——固定目录**不得**删除（复用会话的
    cwd 必须稳定，且可能被并发探针共用）。
    """
    import tempfile as _tempfile
    fixed = _probe_workspace_path()
    if fixed:
        try:
            os.makedirs(fixed, exist_ok=True)
            return fixed, False
        except OSError as _e:
            log.debug(f"probe workspace unavailable ({fixed}): {type(_e).__name__}: {_e}")
    return _tempfile.mkdtemp(prefix="hermes-probe-"), True


def _probe_hermes_acp_once(cli_path: str, deadline=None) -> dict:
    import json as _json
    import shutil as _shutil

    agent_cmd = cli_path or _shutil.which("hermes") or _shutil.which("hermes.cmd")
    if not agent_cmd:
        return {"status": "fail", "latency": 0, "error": "hermes CLI not found",
                "retryable": False}

    start = _time_mod.time()
    _probe_fp = _probe_session_fingerprint(agent_cmd)
    proc = None
    # 探针 cwd（try 内赋值，finally 清理需判空）。Issue #6187：正常走固定目录
    # （is_temp=False，绝不删除）；仅家目录不可写时回落临时目录并由 finally 回收。
    _probe_cwd = ""
    _probe_cwd_is_temp = False
    _session_step = "session/new"
    try:
        # 二进制模式（同 _probe_hwcloud_acp 修复——TextIOWrapper 解码缓冲
        # 会吞掉 select 之后的字节；hermes 暂未触发仅因无大块多字节通知，
        # 属潜伏同款 bug，一并修复）。
        proc = _subprocess.Popen(
            [agent_cmd, "acp"],
            stdin=_subprocess.PIPE,
            stdout=_subprocess.PIPE,
            stderr=_subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
            env=strip_keyring_local_admin_env(),
        )
        if os.name == "nt":
            _win_acp_drain_stderr(proc)

        # Issue #5371：本次尝试的绝对 deadline —— 外部总预算与单次 ACP 上限取小。
        _deadline = _acp_probe_deadline(deadline)

        import select as _sel

        def _send(msg: dict):
            _send_bounded(proc, (_json.dumps(msg) + "\n").encode("utf-8"),
                          _probe_step_timeout(_acp_probe_timeout(), _deadline))

        # QA 实测复核（Optional#1 升级）：select 就绪后 readline() 遇「半行未换行数据」
        # 会阻塞在 read 系统调用——deadline 只约束 select、管不到 readline（实测
        # deadline=2s 时探活 >10s 不返回，finally 兜底也执行不到，探测线程永久停摆）。
        # 修复：fd 置非阻塞（os.set_blocking）+ os.read 小块读 + 行缓冲拼行，
        # 每轮 select/read 后都重检 deadline。（用 os.set_blocking 而非 os.fcntl：
        # 部分 Python 构建无 os.fcntl 顶层别名，set_blocking 为标准可移植接口。）
        _fd = proc.stdout.fileno()
        if os.name != "nt":
            os.set_blocking(_fd, False)
        _buf = bytearray()

        def _read_response(req_id: int, timeout: float) -> dict | None:
            if os.name == "nt":
                return _win_acp_read_response(proc, _send, _buf, req_id, timeout)
            deadline = _time_mod.time() + timeout
            _lines = 0
            while _time_mod.time() < deadline and _lines < _ACP_READ_MAX_LINES:
                _remaining = max(deadline - _time_mod.time(), 0)
                _ready, _, _ = _sel.select([_fd], [], [], _remaining)
                if not _ready:
                    return None
                try:
                    _chunk = os.read(_fd, 65536)
                except BlockingIOError:
                    continue
                if not _chunk:
                    return None
                _buf.extend(_chunk)
                while _buf:
                    _nl = _buf.find(b"\n")
                    if _nl < 0:
                        if _time_mod.time() >= deadline:
                            return None
                        break
                    _raw = bytes(_buf[:_nl])
                    del _buf[:_nl + 1]
                    _lines += 1
                    _line = _raw.strip().decode("utf-8", errors="replace")
                    if not _line.startswith("{"):
                        continue
                    try:
                        _msg = _json.loads(_line)
                    except _json.JSONDecodeError:
                        continue
                    if "id" not in _msg or "method" in _msg:
                        if "method" in _msg and "id" in _msg:
                            _send({"jsonrpc": "2.0", "id": _msg["id"],
                                   "result": {"optionId": ""}})
                        continue
                    if _msg.get("id") == req_id and ("result" in _msg or "error" in _msg):
                        return _msg
            return None

        _send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": 1,
                          "clientInfo": {"name": "grape-probe", "version": "1.0"},
                          "capabilities": {}}})
        _step_timeout = _probe_step_timeout(_acp_probe_timeout(), _deadline)
        _init_resp = _read_response(1, _step_timeout)
        if not _init_resp:
            latency = round(_time_mod.time() - start, 1)
            _stderr = _acp_stderr_tail(proc)
            _terminate_proc_tree(proc)
            return {"status": "fail", "latency": latency,
                    "error": f"ACP initialize no response: {_stderr}",
                    "retryable": True}
        if "error" in _init_resp:
            latency = round(_time_mod.time() - start, 1)
            _err = _init_resp["error"].get("message", str(_init_resp["error"]))[:200]
            return {"status": "fail", "latency": latency,
                    "error": f"ACP initialize error: {_err}", "retryable": False}

        # 2. 会话复用（Issue #6187 A）：session/resume 优先，失败回落 session/new。
        # 前置事实（Issue #441）：hermes ACP 服务端对空/不存在的 sessionId 的 prompt
        # 返回 stopReason=refusal，旧探针 sessionId 写死 "" → 升级 #423 refusal 口径后
        # 监控全量 refused；因此必须始终拿「真实可用」的 sessionId 才发 prompt。
        # 复用链：持久化 id（<config_dir>/state/probe-session.json，实例级）存在 → session/resume
        # （hermes 无 session/load，协议矩阵见 docs/issues/hwcloud-runtime-acp-design.md）；
        # 仅「无 error 且能提取到 id」算复用成功。失败/无 id（hermes 对未知 id 静默
        # 新建会话且不回 id）→ 回落 session/new 并写回新 id，绝不让陈旧 id 进 prompt
        # （会把 session not found 的 refusal 误当真故障）。
        # cwd 固定（B 项）——会话 cwd 稳定，Hermes 侧才可能按 cwd 识别探针会话。
        _probe_cwd, _probe_cwd_is_temp = _probe_workspace_ensure()
        _sid = ""
        _persisted_sid = _probe_session_id_load(agent_cmd)
        _persisted_entry = _probe_session_entry_load(agent_cmd) if _persisted_sid else {}
        _persisted_fp = str(_persisted_entry.get("fingerprint") or "")
        if _persisted_sid and _persisted_fp and _persisted_fp != _probe_fp:
            # 凭据/配置已变，旧 session 的 launch credentials 不再有效；直接换新会话，
            # 不去 resume 一个注定被拒的旧会话。
            log.info(f"hermes probe credential/config fingerprint changed for {agent_cmd}; "
                     f"discarding persisted session before resume")
            _probe_session_id_delete(agent_cmd)
            _persisted_sid = ""
            _persisted_fp = ""
        if _persisted_sid:
            _send({"jsonrpc": "2.0", "id": 2, "method": "session/resume",
                   "params": {"cwd": _probe_cwd, "sessionId": _persisted_sid,
                              "mcpServers": []}})
            _resume_resp = _read_response(
                2, _probe_step_timeout(_acp_probe_timeout(), _deadline))
            if _resume_resp and "error" not in _resume_resp:
                _sid = _probe_extract_session_id(_resume_resp.get("result"))
            if _sid:
                _session_step = "session/resume"
            else:
                # 静默降级（本模块既有口径）：不阻断探活，只留调试线索
                _why = "no response" if not _resume_resp else (
                    _acp_error_detail(_resume_resp) if "error" in _resume_resp
                    else "response missing sessionId")
                log.debug(f"hermes probe session/resume unavailable ({_why}); "
                          f"falling back to session/new")
        if not _sid:
            _send({"jsonrpc": "2.0", "id": 3, "method": "session/new",
                   "params": {"cwd": _probe_cwd, "mcpServers": []}})
            _new_resp = _read_response(
                3, _probe_step_timeout(_acp_probe_timeout(), _deadline))
            if not _new_resp or "error" in _new_resp:
                latency = round(_time_mod.time() - start, 1)
                _err = "no response" if not _new_resp else _acp_error_detail(_new_resp)
                return {"status": "fail", "latency": latency,
                        "error": f"ACP session/new: {_err}",
                        "retryable": not _new_resp}
            _sid = _probe_extract_session_id(_new_resp.get("result"))
            if not _sid:
                # session/new 成功但无 sessionId → 不把空 sessionId 带进 prompt（重蹈 #441 覆辙）
                latency = round(_time_mod.time() - start, 1)
                return {"status": "fail", "latency": latency,
                        "error": "ACP session/new: response missing sessionId",
                        "retryable": False}
            # 持久化新 id：下一轮起走 resume（写失败静默降级为每轮新建，不影响本次结果）
            _probe_session_id_save(agent_cmd, _sid, _probe_fp)

        # 3. session/prompt "hi" — 端到端验证 provider + 模型推理（真实 sessionId）
        _send({"jsonrpc": "2.0", "id": 4, "method": "session/prompt",
               "params": {"sessionId": _sid,
                          "prompt": [{"type": "text", "text": "hi"}]}})
        _prompt_resp = _read_response(4, _probe_step_timeout(_ACP_PROMPT_TIMEOUT, _deadline))
        if not _prompt_resp:
            latency = round(_time_mod.time() - start, 1)
            _stderr = _acp_stderr_tail(proc)
            _terminate_proc_tree(proc)
            return {"status": "fail", "latency": latency,
                    "error": f"ACP prompt no response (provider/model unreachable?): {_stderr}",
                    "retryable": True}
        if "error" in _prompt_resp:
            latency = round(_time_mod.time() - start, 1)
            _err = _acp_error_detail(_prompt_resp)
            _tail = _acp_stderr_tail(proc)
            if _tail:
                _err = f"{_err} | stderr: {_tail}"
            _stale_reuse = _session_step == "session/resume"
            _retry_fresh = False
            if _stale_reuse:
                if not _persisted_fp or _persisted_fp != _probe_fp:
                    # 旧状态（无指纹）或指纹已变：允许清一次并回退 session/new；
                    # 新桶会带上指纹，后续即使 provider 持续故障也不会每轮新建会话。
                    log.info(f"hermes probe stale session/resume rejected ({_err[:160]}); "
                             f"discarding bucket for {agent_cmd} and retrying fresh session")
                    _probe_session_id_delete(agent_cmd)
                    _retry_fresh = True
                else:
                    log.info("hermes probe resumed session prompt failed with matching "
                             "credential fingerprint; keeping session to avoid session churn")
            _fail = {"status": "fail", "latency": latency,
                     "error": f"ACP prompt error: {_err}", "retryable": _retry_fresh}
            if _retry_fresh:
                _fail["retry_reason"] = "stale_probe_session"
            return _fail

        latency = round(_time_mod.time() - start, 1)
        _stop = (_prompt_resp.get("result") or {}).get("stopReason", "unknown")
        # Issue #423: refusal 独立标记（协议活着但模型拒绝 ≠ 链路不通）。
        # 服务端心跳落库对非 ok/fail 状态仅记录、不增 probe_fail_count → 不触发连败摘除
        # （spawn_failed 另有独立计数 probe_spawn_fail_count 兜底，连续超阈值才降级）。
        if _stop == "refusal":
            return {"status": "refused", "latency": latency, "error": "",
                    "output": f"ACP initialize+{_session_step}+prompt refused (stopReason=refusal)"}
        return {"status": "ok", "latency": latency, "error": "",
                "output": f"ACP initialize+{_session_step}+prompt ok (stopReason={_stop})"}

    except _ProbeIOTimeout as e:
        # Issue #5371：stdin 写入超出 deadline（子进程/孙进程不再消费 stdin）。
        # F4：这是 I/O 契约失败，不是冷启动超时，重试不会改变子进程不读 stdin
        # 的事实——显式 retryable=False，避免文案含 "timeout" 被误分类。
        latency = round(_time_mod.time() - start, 1)
        return {"status": "fail", "latency": latency,
                "error": f"ACP probe I/O timeout: {e}", "retryable": False}
    except _subprocess.TimeoutExpired:
        latency = round(_time_mod.time() - start, 1)
        return {"status": "fail", "latency": latency,
                "error": f"timeout ({_acp_probe_timeout() + _ACP_PROMPT_TIMEOUT}s)",
                "retryable": True}
    except FileNotFoundError:
        return {"status": "fail", "latency": 0, "error": "hermes CLI not found",
                "retryable": False}
    except OSError as e:
        latency = round(_time_mod.time() - start, 1)
        _msg = f"{type(e).__name__}: {e}"[:200]
        if _is_spawn_failure(e):
            return {"status": "spawn_failed", "latency": latency,
                    "error": f"spawn failed: {_msg}", "retryable": False}
        return {"status": "fail", "latency": latency, "error": _msg, "retryable": False}
    except Exception as e:
        latency = round(_time_mod.time() - start, 1)
        return {"status": "fail", "latency": latency, "error": str(e)[:200],
                "retryable": False}
    finally:
        if proc:
            # Issue #5371：树级终止（Windows shim → python 孙进程），保证 EOF/回收
            # 必然可达，finally 不再因孙进程持管道句柄而失效。
            _terminate_proc_tree(proc, grace=5.0)
            _close_proc_pipes(proc)
        # 探针 cwd 清理：只回收回落路径的临时目录（is_temp）。Issue #6187（B）：
        # 固定目录 <config_dir>/probe-workspace 必须保留——复用会话的 cwd 要稳定，
        # 且并发探针（worker 周期 + insight 循环）共用同一目录，删了会互相打穿。
        if _probe_cwd_is_temp and _probe_cwd:
            try:
                _shutil.rmtree(_probe_cwd, ignore_errors=True)
            except Exception as _ce:  # noqa: BLE001 - 清理失败不影响探活结论
                log.debug(f"probe temp cwd cleanup skipped: {type(_ce).__name__}: {_ce}")




def _probe_hwcloud_acp(cli_path: str, deadline=None) -> dict:
    import json as _json
    import shutil as _shutil

    agent_cmd = cli_path or _shutil.which("hwcloud") or _shutil.which("hwcloud.cmd")
    if not agent_cmd:
        return {"status": "fail", "latency": 0, "error": "hwcloud CLI not found"}

    start = _time_mod.time()
    proc = None
    try:
        # 二进制模式（无 text=True）：TextIOWrapper 的内部解码缓冲会"吞掉"
        # readline 之后仍在 Python 缓冲区里的字节（hwcloud session/new 发 18KB
        # available_skills_update 含多字节 UTF-8 → ③ mcp_servers_update 与
        # ④ response 被 TextIOWrapper 预读进缓冲区）——select 只查内核管道，
        # 查不到 Python 缓冲区 → 永远 not-ready → 15s 超时假阴性。
        # 设备侧对照实测：text=True 0/5 OK，二进制模式 5/5 OK（2026-10-13）。
        # 此前"O_NONBLOCK 与文本缓冲冲突"的结论是同源 bug 的另一种表现。
        proc = _subprocess.Popen(
            [agent_cmd, "serve", "--acp"],
            stdin=_subprocess.PIPE,
            stdout=_subprocess.PIPE,
            stderr=_subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
            env=strip_keyring_local_admin_env(),
        )
        if os.name == "nt":
            _win_acp_drain_stderr(proc)

        # Issue #5371：本次尝试的绝对 deadline（外部总预算与单次 ACP 上限取小）。
        _deadline = _acp_probe_deadline(deadline)

        import select as _sel

        def _send(msg: dict):
            _send_bounded(proc, (_json.dumps(msg) + "\n").encode("utf-8"),
                          _probe_step_timeout(_acp_probe_timeout(), _deadline))

        # select + readline 轮询；二进制模式下 readline 返回 bytes。
        # Issue #423 QA 复核 Optional#1 同构修复：readline() 遇半行未换行数据会阻塞在
        # read 系统调用（deadline 管不到 readline）。改非阻塞 fd（os.set_blocking，
        # 标准可移植接口）+ os.read 小块读 + 行缓冲拼行，每轮 select/read 后重检
        # deadline，半行悬置到 deadline 即返回。
        _fd = proc.stdout.fileno()
        if os.name != "nt":
            os.set_blocking(_fd, False)
        _probe_buf = bytearray()

        def _read_response(req_id: int, timeout: float) -> dict | None:
            if os.name == "nt":
                return _win_acp_read_response(proc, _send, _probe_buf, req_id, timeout)
            # Issue #423 同步审查：本实现已是 deadline 驱动（while deadline，无固定行数上限），
            # 无 hermes 同款 10 行 bug；仅补 _ACP_READ_MAX_LINES 防御上限保持同构。
            deadline = _time_mod.time() + timeout
            _lines = 0
            while _time_mod.time() < deadline and _lines < _ACP_READ_MAX_LINES:
                _ready, _, _ = _sel.select([_fd], [], [], 0.3)
                if not _ready:
                    if proc.poll() is not None:
                        return None
                    continue
                try:
                    _chunk = os.read(_fd, 65536)
                except BlockingIOError:
                    continue
                if not _chunk:
                    return None
                _probe_buf.extend(_chunk)
                while _probe_buf:
                    _nl = _probe_buf.find(b"\n")
                    if _nl < 0:
                        if _time_mod.time() >= deadline:
                            return None
                        break
                    _raw = bytes(_probe_buf[:_nl])
                    del _probe_buf[:_nl + 1]
                    _lines += 1
                    _line = _raw.strip().decode("utf-8", errors="replace")
                    if not _line.startswith("{"):
                        continue
                    try:
                        _msg = _json.loads(_line)
                    except _json.JSONDecodeError:
                        continue
                    if "id" not in _msg or "method" in _msg:
                        if "method" in _msg and "id" in _msg:
                            # 标准 ACP outcome 结构（openagent server.go 3237 处理 union 判别；
                            # 旧 {"optionId": ""} 走 legacy 路径且空值 fail-closed）。
                            # 探活不需要执行工具 → 明确 cancelled。
                            _send({"jsonrpc": "2.0", "id": _msg["id"],
                                   "result": {"outcome": {"outcome": "cancelled"}}})
                        continue
                    if _msg.get("id") == req_id and ("result" in _msg or "error" in _msg):
                        return _msg
            return None

        _send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": 1,
                          "clientInfo": {"name": "grape-probe", "version": "1.0"},
                          "capabilities": {}}})
        _step_timeout = _probe_step_timeout(_acp_probe_timeout(), _deadline)
        _init_resp = _read_response(1, _step_timeout)
        if not _init_resp or "error" in _init_resp:
            latency = round(_time_mod.time() - start, 1)
            _err = "no response" if not _init_resp else _acp_error_detail(_init_resp)
            return {"status": "fail", "latency": latency, "error": f"ACP initialize: {_err}"}

        # 2. session/new（hwcloud 必须先建会话；mcpServers 必须空数组）
        # cwd 用轻量临时目录：家目录在 devspace/网络挂载场景可能不可写或初始化慢
        # （session/new 的 process manager + 持久化依赖 cwd 可用），探活不应受其拖累
        import tempfile as _tempfile
        _probe_cwd = _tempfile.mkdtemp(prefix="hwcloud-probe-")
        _send({"jsonrpc": "2.0", "id": 2, "method": "session/new",
               "params": {"cwd": _probe_cwd, "mcpServers": []}})
        _new_resp = _read_response(2, _step_timeout)
        if not _new_resp or "error" in _new_resp:
            latency = round(_time_mod.time() - start, 1)
            _err = "no response" if not _new_resp else _acp_error_detail(_new_resp)
            return {"status": "fail", "latency": latency, "error": f"ACP session/new: {_err}"}
        _sid = (_new_resp.get("result") or {}).get("sessionId", "")

        _send({"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
               "params": {"sessionId": _sid,
                          "prompt": [{"type": "text", "text": "hi"}]}})
        _prompt_resp = _read_response(3, _probe_step_timeout(_ACP_PROMPT_TIMEOUT, _deadline))
        if not _prompt_resp:
            latency = round(_time_mod.time() - start, 1)
            return {"status": "fail", "latency": latency,
                    "error": f"ACP prompt no response (provider/model unreachable?): {_acp_stderr_tail(proc)}"}
        if "error" in _prompt_resp:
            latency = round(_time_mod.time() - start, 1)
            _err = _prompt_resp["error"].get("message", str(_prompt_resp["error"]))[:200]
            return {"status": "fail", "latency": latency, "error": f"ACP prompt error: {_err}"}

        latency = round(_time_mod.time() - start, 1)
        _stop = (_prompt_resp.get("result") or {}).get("stopReason", "unknown")
        # Issue #423: refusal 独立标记（与 hermes 探活同构；非 ok/fail 不计入连败摘除）
        if _stop == "refusal":
            return {"status": "refused", "latency": latency, "error": "",
                    "output": "ACP initialize+session/new+prompt refused (stopReason=refusal)"}
        return {"status": "ok", "latency": latency, "error": "",
                "output": f"ACP initialize+session/new+prompt ok (stopReason={_stop})"}

    except FileNotFoundError:
        return {"status": "fail", "latency": 0, "error": "hwcloud CLI not found"}
    except OSError as e:
        latency = round(_time_mod.time() - start, 1)
        _msg = f"{type(e).__name__}: {e}"[:200]
        if _is_spawn_failure(e):
            return {"status": "spawn_failed", "latency": latency,
                    "error": f"spawn failed: {_msg}"}
        return {"status": "fail", "latency": latency, "error": _msg}
    except Exception as e:
        latency = round(_time_mod.time() - start, 1)
        return {"status": "fail", "latency": latency, "error": str(e)[:200]}
    finally:
        if proc:
            # Issue #5371：树级终止（同 hermes），保证孙进程回收与管道 EOF。
            _terminate_proc_tree(proc, grace=5.0)
            _close_proc_pipes(proc)



def _probe_aishell_dsh_acp(cli_path: str, deadline=None) -> dict:
    import json as _json
    import shutil as _shutil
    import subprocess as _subprocess
    import threading as _threading
    import queue as _queue
    import tempfile as _tempfile

    # CLI 定位统一走 find_cli（PATH → 默认安装目录 → Uninstall 注册表 InstallLocation
    # 三层兜底）；裸 shutil.which 只是历史上 PATH 时期的后备，装在非默认目录的
    # AI Shell 会漏——与 aishell_acp.py 任务链同一寻路源。
    from src.domains.runtime.engine.os_adapter import find_cli as _find_cli
    agent_cmd = cli_path or _find_cli("aishell")
    if not agent_cmd:
        return {"status": "fail", "latency": 0, "error": "aishell CLI not found"}

    start = _time_mod.time()
    proc = None
    try:
        # 二进制模式 + 读线程（避免 TextIOWrapper 缓冲吞字节导致假阴性，#441 同源教训）
        proc = _subprocess.Popen(
            [agent_cmd, "acp"],
            stdin=_subprocess.PIPE,
            stdout=_subprocess.PIPE,
            stderr=_subprocess.DEVNULL,
            bufsize=0,
            start_new_session=True,
            env=strip_keyring_local_admin_env(),
        )
        lines: "_queue.Queue" = _queue.Queue()

        def _reader():
            try:
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    lines.put(line.decode("utf-8", errors="replace").strip())
            except Exception:
                pass
            finally:
                lines.put(None)

        _threading.Thread(target=_reader, daemon=True).start()

        def _send(msg: dict):
            _send_bounded(proc, (_json.dumps(msg) + "\n").encode("utf-8"),
                          _probe_step_timeout(_acp_probe_timeout(),
                                              _acp_probe_deadline(deadline)))

        _next_id = [0]

        def _rpc(method: str, params: dict | None, timeout: float) -> tuple[dict | None, str | None]:
            _next_id[0] += 1
            rid = _next_id[0]
            msg = {"jsonrpc": "2.0", "id": rid, "method": method}
            if params is not None:
                msg["params"] = params
            try:
                _send(msg)
            except Exception as e:
                return None, f"write {method}: {e}"
            deadline = _time_mod.time() + timeout
            while _time_mod.time() < deadline:
                if proc.poll() is not None:
                    return None, f"{method}: process exited"
                try:
                    item = lines.get(timeout=0.3)
                except _queue.Empty:
                    continue
                if item is None:
                    return None, f"{method}: stdout EOF"
                try:
                    raw = _json.loads(item)
                except _json.JSONDecodeError:
                    continue
                if raw.get("id") != rid:
                    continue
                if "error" in raw:
                    err = raw["error"]
                    return None, err.get("message", str(err))[:200]
                return raw.get("result") or {}, None
            return None, f"{method} timeout after {timeout}s"

        result, err = _rpc("initialize", {
            "protocolVersion": 1,
            "clientInfo": {"name": "grape-probe", "version": "0.1.0"},
            "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}},
        }, 30)
        if err:
            return {"status": "fail", "latency": round(_time_mod.time() - start, 1),
                    "error": f"initialize: {err}"}
        version = ((result or {}).get("agentInfo") or {}).get("version", "")

        result, err = _rpc("session/new", {"cwd": _tempfile.gettempdir(), "mcpServers": []}, 30)
        if err:
            return {"status": "fail", "latency": round(_time_mod.time() - start, 1),
                    "error": f"session/new: {err}"}
        sid = (result or {}).get("sessionId", "")

        # 设模型（默认 trial 无凭据必失败，跳过选第一个非 trial 路由；已配好则跳过）
        for opt in (result or {}).get("configOptions") or []:
            if not isinstance(opt, dict) or opt.get("id") != "model":
                continue
            cur = opt.get("currentValue", "")
            if cur and cur != '["aishell","trial"]':
                break
            picked = ""
            for g in (opt.get("options") or []):
                for item in (g.get("options") or [] if isinstance(g, dict) else []):
                    v = item.get("value", "") if isinstance(item, dict) else ""
                    if v and v != '["aishell","trial"]':
                        picked = v
                        break
                if picked:
                    break
            if picked:
                _, err = _rpc("session/set_config_option", {
                    "sessionId": sid, "configId": "model", "value": picked}, 20)
                if err:
                    return {"status": "fail", "latency": round(_time_mod.time() - start, 1),
                            "error": f"set_config_option: {err}"}
            break

        _prompt_id = _next_id[0] + 1
        _next_id[0] += 1
        _send({"jsonrpc": "2.0", "id": _prompt_id, "method": "session/prompt",
               "params": {"sessionId": sid,
                          "prompt": [{"type": "text", "text": "只回复 ok"}]}})
        deadline = _time_mod.time() + 60
        stop_reason = ""
        while _time_mod.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                item = lines.get(timeout=0.3)
            except _queue.Empty:
                continue
            if item is None:
                break
            try:
                raw = _json.loads(item)
            except _json.JSONDecodeError:
                continue
            if raw.get("id") == _prompt_id:
                if "error" in raw:
                    return {"status": "fail", "latency": round(_time_mod.time() - start, 1),
                            "error": f"prompt: {raw['error'].get('message', '')[:200]}"}
                stop_reason = (raw.get("result") or {}).get("stopReason", "")
                break

        latency = round(_time_mod.time() - start, 1)
        if stop_reason == "end_turn":
            out = {"status": "ok", "latency": latency}
            if version:
                out["version"] = version
            return out
        return {"status": "fail", "latency": latency,
                "error": f"prompt stopReason={stop_reason or 'none'}"}
    except OSError as e:
        latency = round(_time_mod.time() - start, 1)
        _msg = f"{type(e).__name__}: {e}"[:200]
        if _is_spawn_failure(e):
            return {"status": "spawn_failed", "latency": latency,
                    "error": f"spawn failed: {_msg}"}
        return {"status": "fail", "latency": latency, "error": _msg}
    except Exception as e:
        return {"status": "fail", "latency": round(_time_mod.time() - start, 1),
                "error": str(e)[:200]}
    finally:
        if proc is not None:
            # Issue #5371：先树级终止再关管道——stdin.close() 在管道写满时会阻塞。
            _terminate_proc_tree(proc, grace=5.0)
            _close_proc_pipes(proc)


def _attach_backend_capability(result: dict, engine_name: str) -> dict:
    try:
        from src.domains.runtime.engine.backend_capability import (
            STATUS_AVAILABLE, status_from_probe)
        ps = str(result.get("status") or "").lower()
        if ps == "ok":
            status = STATUS_AVAILABLE
        else:
            status = status_from_probe(engine_name, ps, result.get("error", ""))
        result["backend_status"] = status
        result["backend_reason"] = ("" if status == STATUS_AVAILABLE
                                    else str(result.get("error") or "")[:240])
    except Exception as e:
        result.setdefault("backend_status", "unknown")
        result.setdefault("backend_reason", f"capability mapping failed: {e}"[:240])
    return result


def _probe_backoff_seconds(fail_streak: int, base: float | None = None,
                           cap: float | None = None) -> float:
    _b = _PROBE_RETRY_BASE if base is None else base
    _c = _PROBE_RETRY_MAX if cap is None else cap
    if fail_streak <= 0:
        return 0.0
    return min(_b * (2 ** (fail_streak - 1)), _c)


def _probe_first_window_plan(window: float | None = None, base: float | None = None,
                             cap: float | None = None) -> list:
    _w = _PROBE_FIRST_WINDOW if window is None else window
    _plan = [0.0]
    _t = 0.0
    _streak = 0
    while True:
        _streak += 1
        _next = _t + _probe_backoff_seconds(_streak, base=base, cap=cap)
        if _next > _w:
            break
        _plan.append(_next)
        _t = _next
    return _plan


def _probe_engines_first_window(engines, reason: str = "install", window: float | None = None,
                                probe_fn=None, sleep_fn=None, now_fn=None) -> dict:
    _w = _PROBE_FIRST_WINDOW if window is None else window
    _probe = probe_fn or (lambda eng: _probe_engine_worker(eng["name"], eng.get("cli_path", "")))
    _sleep = sleep_fn or _time_mod.sleep
    _now = now_fn or _time_mod.monotonic
    _iso = lambda: _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z"

    results = {}
    pending = {}
    for eng in engines or []:
        _name = eng.get("name") or ""
        if not _name:
            continue
        if not eng.get("installed"):
            # 未安装不是「首探失败」：置 skip，不进重试（装完会由重注册拾起）
            _skip_res = {"status": "skip", "latency": 0, "last_probe": _iso(),
                         "error": "not installed"}
            results[_name] = _attach_backend_capability(_skip_res, _name)
            continue
        pending[_name] = eng

    if pending:
        log.info(f"worker engine probe (first window/{reason}): probing {sorted(pending)} immediately "
                 f"(retry backoff base={_PROBE_RETRY_BASE}s cap={_PROBE_RETRY_MAX}s window={_w}s)")
    _t0 = _now()
    # 单一时间表：窗口循环只消费 _probe_first_window_plan 的排点（不在此另算退避），
    # 免得「计划表」与「实跑表」两份推导各自漂移（评审判断项）。
    _plan = _probe_first_window_plan(window=_w)
    _attempt = 0
    try:
        for _idx, _point in enumerate(_plan):
            _attempt += 1
            for _name in list(pending):
                _res = None
                try:
                    _res = dict(_probe(pending[_name]) or {})
                except Exception as _pe:
                    _res = {"status": "fail", "latency": 0,
                            "reason": _probe_dispatch._classify_probe_failure(str(_pe)),
                            "error": str(_pe)[:200]}
                _attach_backend_capability(_res, _name)
                _res["last_probe"] = _iso()
                results[_name] = _res
                if _res.get("status") == "ok":
                    pending.pop(_name, None)
            if not pending:
                break
            if _idx + 1 >= len(_plan):
                log.info(f"worker engine probe (first window/{reason}): {sorted(pending)} still not ok "
                         f"after {_now() - _t0:.0f}s ({_attempt} attempts), "
                         f"hand over to periodic probe ({_PROBE_INTERVAL}s)")
                break
            _delay = _plan[_idx + 1] - _point
            if (_now() - _t0) + _delay > _w:
                log.info(f"worker engine probe (first window/{reason}): {sorted(pending)} still not ok "
                         f"after {_now() - _t0:.0f}s, hand over to periodic probe ({_PROBE_INTERVAL}s)")
                break
            _sleep(_delay)
    except Exception as _we:
        log.warning(f"worker engine probe (first window/{reason}) error: {_we}")
    finally:
        try:
            with _worker_probe_lock:
                _worker_probe_results.update(results)
        except Exception:
            pass
    return results


def _start_first_probe_window(engines, reason: str = "install"):
    _list = [e for e in (engines or []) if e.get("name")]
    if not _list:
        return None
    _t = _threading.Thread(target=_probe_engines_first_window, args=(_list,),
                           kwargs={"reason": reason}, daemon=True,
                           name="worker-engine-first-probe")
    _t.start()
    return _t


def _new_engines(prev_installed, installed) -> list:
    _prev = {e.get("name") for e in (prev_installed or []) if e.get("name")}
    return [e for e in (installed or []) if e.get("name") and e.get("installed")
            and e.get("name") not in _prev]


def _probe_after_reregister(prev_installed, installed):
    try:
        _new = _new_engines(prev_installed, installed)
        if not _new:
            return []
        log.info(f"worker engine probe: newly installed engine(s) {[e['name'] for e in _new]} "
                 f"detected on re-register, triggering first probe window immediately")
        _start_first_probe_window(_new, reason="install")
        return _new
    except Exception as e:
        log.warning(f"worker first-probe after re-register failed: {e}")
        return []


def _scan_installed_cheap() -> list:
    from src.domains.runtime.engine.registry import discover_runtimes
    from src.domains.runtime.agents.executor import local_discovery_bypass
    with local_discovery_bypass():
        rows = discover_runtimes() or []
    return [{"name": r.get("name"), "installed": bool(r.get("installed")),
             "cli_path": r.get("cli_path") or ""}
            for r in rows if r.get("name")]


def _is_cloud_worker_mode() -> bool:
    if (os.environ.get("GRAPE_RUNTIME_MODE", "") or "").strip().lower() == "cloud_worker":
        return True
    return bool((os.environ.get("CLOUD_WORKER_PROVIDER", "") or "").strip())


# [云 worker 可观测性] 「领取列表为空」告警的节流间隔（秒）。
# 数值来源：与既有心跳/巡检节奏对齐的运维约定——一次空窗不应刷成多行噪声，
# 又不能长到让「注册正常但不领取」这类回归长时间静默；排障时可用
# RUNTIME_EMPTY_IDS_WARN_INTERVAL 覆盖（调小到个位数即可逐轮观察）。
EMPTY_IDS_WARN_INTERVAL_DEFAULT = 60.0


def _empty_ids_warn_interval() -> float:
    _raw = (os.environ.get("RUNTIME_EMPTY_IDS_WARN_INTERVAL", "") or "").strip()
    if _raw:
        try:
            _v = float(_raw)
            if _v > 0:
                return _v
        except (TypeError, ValueError):
            pass
    return EMPTY_IDS_WARN_INTERVAL_DEFAULT


# Issue #7470 QA（架构 A13）：重注册触发/成功/失败是设备重连可观测的核心事件，
# 只有日志时无法按结果与触发原因做速率告警；补 Counter 可聚合序列。
# 注册失败降级 None（worker 包无 prometheus_client），不阻断重注册主链路；
# 重导入经 registry 锚点复用同一实例，避免 DuplicateTimeseries。
_REREGISTER_ANCHOR = "_grape_runtime_reregister_event_total"
_reregister_event_total = None


try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    _reregister_event_total = _obs_counter_mod.register(
        _REREGISTER_ANCHOR,
        "grape_runtime_reregister_event_total",
        "worker re-register events by event/trigger/result (issue #7470)",
        ["event", "trigger", "result"])
except Exception as _e:  # noqa: BLE001
    _reregister_event_total = None
    log.warning(f"reregister event counter unavailable: {type(_e).__name__}: {_e}")


def metrics_reregister(event: str, trigger: str = "", result: str = "") -> None:
    """重注册事件计数（event=reregister_trigger/reregistered/reregister_failed）。"""
    _obs_counter_mod.increment(
        _reregister_event_total, event=event, trigger=trigger or "unknown",
        result=result or "unknown")


def _fast_install_triggered(installed, scan_fn=None) -> list:
    if scan_fn is None and _is_cloud_worker_mode():
        return []
    try:
        _scan = scan_fn() if scan_fn is not None else _scan_installed_cheap()
    except Exception as e:
        log.warning(f"worker engine discovery (cheap scan) failed: {e}")
        return []
    return _new_engines(installed, _scan)


def _register_partial_ids(client) -> list:
    raw = getattr(client, "last_register_invalid_ids", None)
    return [str(x) for x in raw] if isinstance(raw, (list, tuple, set)) else []


async def _recover_orphans(client, rids, *, phase: str) -> None:
    """启动/重注册时清扫该 runtime 遗留的 running 任务（Issue #6757）。

    服务端按活跃度 / 年龄 / attempts 策略把真孤儿回队或判死；worker 只负责触发，
    把回收计数落日志，使「重启后无悬空 running 残留」可观测、可核对。
    """
    for rid in rids:
        try:
            info = await client.recover_orphans(rid)
        except Exception as e:
            log.warning(f"{phase} orphan sweep rid={rid} failed: {e}")
            continue
        info = info if isinstance(info, dict) else {}
        log.info(f"{phase} orphan sweep rid={rid}: recovered={info.get('recovered', 0)} "
                 f"force_failed={info.get('force_failed', 0)} "
                 f"skipped_active={info.get('skipped_active', 0)} "
                 f"skipped_young={info.get('skipped_young', 0)}")


async def _reregister_cycle(client, installed, device_name, *, now, last_reregister,
                            last_fast_scan, cli_version: str = "", force: bool = False,
                            fast_interval: float | None = None,
                            reregister_interval: float | None = None,
                            scan_fn=None, reregister_fn=None, probe_fn=None) -> dict:
    # A13：一次重注册在 Tempo 是一条可检索 span，在 Pyroscope 按 feature 归因；
    # 未启用 OTel/Pyroscope 时两者都是零开销空上下文。
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    with feature_span("runtime.reregister.cycle", {
            "force": bool(force),
            "engine_count": len(installed or []),
    }), feature_profile({"feature": "runtime.reregister", "operation": "cycle"}):
        return await _reregister_cycle_impl(
            client, installed, device_name, now=now,
            last_reregister=last_reregister, last_fast_scan=last_fast_scan,
            cli_version=cli_version, force=force, fast_interval=fast_interval,
            reregister_interval=reregister_interval, scan_fn=scan_fn,
            reregister_fn=reregister_fn, probe_fn=probe_fn)


async def _reregister_cycle_impl(client, installed, device_name, *, now, last_reregister,
                                 last_fast_scan, cli_version: str = "", force: bool = False,
                                 fast_interval: float | None = None,
                                 reregister_interval: float | None = None,
                                 scan_fn=None, reregister_fn=None, probe_fn=None) -> dict:
    _fast_iv = _FAST_DISCOVER_INTERVAL if fast_interval is None else fast_interval
    _rr_iv = _REREGISTER_INTERVAL if reregister_interval is None else reregister_interval
    _state = {"did": False, "triggered_by": "", "ok": True,
              "runtime_ids": None, "engine_by_rid": None, "installed": installed,
              "partial_invalid_ids": [],
              "last_reregister": last_reregister, "last_fast_scan": last_fast_scan}

    _periodic = (now - last_reregister) >= _rr_iv
    _install_event = False
    if not (force or _periodic) and (now - last_fast_scan) >= _fast_iv:
        _state["last_fast_scan"] = now
        _install_event = bool(_fast_install_triggered(installed, scan_fn=scan_fn))
        if _install_event:
            log.info(f"worker engine discovery: new engine installed after startup "
                     f"({(_fast_iv)}s cadence), re-registering immediately")
    if not (force or _periodic or _install_event):
        return _state

    _state.update({"did": True,
                   "triggered_by": "forced" if force else ("periodic" if _periodic else "install")})
    from src.kernel.otel import annotate_current_span as _annotate_span
    _annotate_span(trigger=_state["triggered_by"],
                   engine_count=len(installed or []))
    log.info("runtime_reregister_event: " + json.dumps({
        "event": "reregister_trigger", "trigger": _state["triggered_by"],
        "engine_count": len(installed or [])}))
    metrics_reregister("reregister_trigger", trigger=_state["triggered_by"])
    _rereg = reregister_fn or _reregister
    # Issue #3878：按状态码分流。401（CredentialRevokedError）/ 403 是**不可恢复**
    # 认证拒绝——凭据撤权不会自愈，重试只会放大 401 风暴（实测 24h 1,190 条）。
    # 落本地终态（幂等）+ ERROR 告警后上抛，调用方退出进程（退出码 42）；
    # 网络/5xx/重试耗尽维持 `ok=False` 的既有退避语义，不进终态。
    # 记录调用前的错误对象身份：`_reregister` 的瞬时扫描分支不发 HTTP 直接返回
    # None，此时 last_http_error 会残留上一次的 403；只有本次调用刷新了错误对象
    #（identity 变化）才认定为永久拒绝，避免把陈旧 403 误判为凭据失效而停 worker。
    _prev_http_error = getattr(client, "last_http_error", None)
    try:
        _rr = await _rereg(client, installed, device_name, cli_version=cli_version)
    except CredentialRevokedError:
        _note_credential_invalid(client, device_name, installed,
                                 reason="401 credential revoked")
        raise
    if _rr is None:
        _state["ok"] = False
        # `client._request` 对 403 不抛错而是回 None + last_http_error.status=403
        #（register 端鉴权/范围拒绝），旧语义把它与网络抖动一起无限退避——
        # 这里补上 401/403 的永久分支（401 正常在上抛路径，此分支兜底对齐
        # Fake/旧客户端）。status=0（网络/重试耗尽）及其它 4xx 仍走退避。
        _err = getattr(client, "last_http_error", None)
        _last_status = 0
        if _err is not None and _err is not _prev_http_error:
            try:
                _last_status = int((_err or {}).get("status") or 0)
            except (TypeError, ValueError):
                _last_status = 0
        if _last_status in (401, 403):
            _note_credential_invalid(client, device_name, installed,
                                     reason=f"{_last_status} credential rejected")
            raise CredentialRevokedError(f"register rejected with HTTP {_last_status}")
    if _rr is not None:
        runtime_ids, engine_by_rid, _installed = _rr
        _state.update({"runtime_ids": runtime_ids, "engine_by_rid": engine_by_rid,
                       "installed": _installed})
        # Issue #4082（PR #2066 审查 Optional ①）：回包里部分 id 非法 → 合法 id 已照常
        # 上线，但把下次重注册提前到 backoff 后（不停等满周期），尽快补齐缺 id 的引擎。
        _partial = _register_partial_ids(client)
        _state["partial_invalid_ids"] = _partial
        if _partial:
            log.warning(f"register reply carried {len(_partial)} invalid runtime id(s) {_partial}; "
                        f"kept valid ids {runtime_ids}, re-registering in "
                        f"{min(_rr_iv, _PARTIAL_ID_REREGISTER_BACKOFF):.0f}s to backfill them")
        _probe = probe_fn or _probe_after_reregister
        _probe(installed, _installed)
    else:
        _state["ok"] = False
    _state["last_reregister"] = now
    _state["last_fast_scan"] = now
    if _state.get("partial_invalid_ids"):
        # 部分回填：把「下次周期重注册到期时刻」提前到 backoff 之后（见常量注释）
        _state["last_reregister"] = now - _rr_iv + min(_rr_iv, _PARTIAL_ID_REREGISTER_BACKOFF)
    from src.kernel.otel import annotate_current_span as _annotate_span
    _annotate_span(ok=bool(_state.get("ok")),
                   runtime_ids=_state.get("runtime_ids"),
                   partial_invalid_ids=_state.get("partial_invalid_ids"))
    return _state


def tags_probe_reporter_for(reporters: dict, rid, *, scene: str = "", make=None):
    rep = reporters.get(rid)
    if rep is None:
        if make is not None:
            rep = make()
        else:
            from src.domains.runtime.engine.runtime_id_guard import ProbeFailureReporter
            rep = ProbeFailureReporter(scene=scene)
        if getattr(rep, "rid", None) is None:
            rep.rid = rid
        reporters[rid] = rep
    return rep


def prune_tags_probe_reporters(reporters: dict, live_ids) -> list:
    live = {str(x) for x in (live_ids or [])}
    dropped = [rid for rid in list(reporters) if str(rid) not in live]
    for rid in dropped:
        reporters.pop(rid, None)
    return dropped


def _handle_tags_probe_result(reporter, rid, reason: str, engine_name: str = "") -> bool:
    if not reason:
        reporter.observe("")
        return False
    # 先计数，再决定是否打详细日志：claim 循环每轮每引擎都探一次，逐次打日志同样是
    # 噪声（原文「401 日志噪声」的另一种形态）。只在首次失败与达到告警阈值时出声。
    due = reporter.observe(reason)
    if reporter.consecutive == 1 or due:
        if reason == "id_missing":
            log.error(f"{RUNTIME_ID_MISSING} rid={rid} engine={engine_name or '-'}: no valid "
                      f"runtime id — tag probe/claim skipped (no HTTP), forcing re-register")
        elif reason == "no_tags":
            log.warning(f"runtime tags probe: rid={rid} engine={engine_name or '-'} registered "
                        f"but has no tags (empty role_tags/scene_tags → dispatch has no basis)")
        elif reason == "unauthorized":
            log.error(f"runtime tags probe unauthorized: rid={rid} engine={engine_name or '-'} "
                      f"(401 on probe = config/ownership mismatch, not credential revocation)")
        elif reason == "not_found":
            log.warning(f"runtime tags probe not_found: rid={rid} (runtime row deleted or in "
                        f"re-derive window)")
        else:
            # PR #2066 审查 Optional ②：契约外失败不静默——归 other 桶计数，达阈值时带原始
            # reason 出声（首次失败已由 reporter 的 _log_reason_once 记过，不重复刷）
            if due:
                log.warning(f"runtime tags probe rid={rid} engine={engine_name or '-'} kept "
                            f"failing with non-contract reason={reason} "
                            f"(counted as '{reporter.last_reason}', "
                            f"{reporter.consecutive} in a row)")
    if due:
        log.error(f"runtime tags probe failed {reporter.consecutive} times in a row "
                  f"(rid={rid} engine={engine_name or '-'} reason={reason} host={reporter.host}) "
                  f"— failure signal reported to master")
    return reason == "id_missing"


def _worker_probe_once(deadline=None):
    try:
        engines = _discover_local_runtimes()
        for eng in engines:
            if not eng.get("installed"):
                _skip = {"status": "skip", "latency": 0,
                         "last_probe": _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z",
                         "error": "not installed"}
                _attach_backend_capability(_skip, eng["name"])
                with _worker_probe_lock:
                    _worker_probe_results[eng["name"]] = _skip
                continue
            _remaining = _probe_remaining(deadline)
            if _remaining is not None and _remaining <= 0:
                # 预算是 worker 级的（跨引擎总预算），耗尽时这台引擎一次都没探：
                # budget=0 表示没为它开出等待窗口，configured_budget 仍是它自己的配置值。
                _budget_fail = {"status": "fail", "latency": 0,
                                "last_probe": _datetime.datetime.now(
                                    _datetime.timezone.utc).isoformat() + "Z",
                                "budget": 0.0,
                                "configured_budget": _probe_dispatch.probe_timeout_budget(
                                    eng["name"]),
                                "reason": _probe_dispatch._PROBE_FAIL_BUDGET,
                                "error": "probe budget exhausted before this engine was probed"}
                log.warning(f"worker engine probe: {eng['name']} -> fail (probe budget exhausted)")
                _attach_backend_capability(_budget_fail, eng["name"])
                with _worker_probe_lock:
                    _worker_probe_results[eng["name"]] = _budget_fail
                continue
            log.info(f"worker engine probe: testing {eng['name']}...")
            if deadline is None:
                result = _probe_engine_worker(eng["name"], eng.get("cli_path", ""))
            else:
                result = _probe_engine_worker(eng["name"], eng.get("cli_path", ""),
                                              deadline=deadline)
            _attach_backend_capability(result, eng["name"])
            result["last_probe"] = _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z"
            with _worker_probe_lock:
                _worker_probe_results[eng["name"]] = result
            log.info(f"worker engine probe: {eng['name']} -> {result['status']} ({result['latency']}s)")
    except Exception as e:
        log.warning(f"worker engine probe (initial) error: {e}")


def _probe_after_registration(installed, deadline=None) -> list:
    try:
        if deadline is None:
            _worker_probe_once()
        else:
            _worker_probe_once(deadline=deadline)
    except Exception as e:
        log.warning(f"worker probe after registration failed: {e}")
    try:
        _not_ok = [r for r in (installed or []) if r.get("installed")
                   and (_worker_probe_results.get(r.get("name")) or {}).get("status") != "ok"]
        if _not_ok:
            _start_first_probe_window(_not_ok, reason="startup")
            return _not_ok
    except Exception as _pfw:
        log.warning(f"worker first-probe window (startup) failed to start: {_pfw}")
    return []


# Issue #5371：注册后探测总预算（秒）。等待探测线程的宽限余量：预算已由
# _worker_probe_once 内部逐引擎执行，外层 asyncio.wait 只在预算耗尽后兜底一次。
# 默认 10s 的来源（复审 B2）：线程不可取消，预算耗尽后主协程最多再等它「卡在
# 单个阻塞步」的那一步收口——进程树终止的既有上界即 10s：Windows 走
# `taskkill /T /F` 的 timeout=10，POSIX 走 `_terminate_proc_tree(grace=5.0)`
# 的进程级等待 + 管道 drain 采样；取两者较大值 10s，与全程最长阻塞步同源，
# 不另立新数字。RUNTIME_PROBE_BUDGET_GRACE 可调。
_PROBE_BUDGET_GRACE = float(os.environ.get("RUNTIME_PROBE_BUDGET_GRACE", "10"))


def _iso_epoch_seconds(value) -> float | None:
    _txt = str(value or "").strip()
    if not _txt:
        return None
    if _txt.endswith("Z"):
        _txt = _txt[:-1]
    try:
        _dt = _datetime.datetime.fromisoformat(_txt)
    except ValueError:
        return None
    if _dt.tzinfo is None:
        _dt = _dt.replace(tzinfo=_datetime.timezone.utc)
    return _dt.timestamp()


def _mark_unprobed_engines_failed(installed, round_started_iso: str) -> None:
    _now = _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z"
    _round_epoch = _iso_epoch_seconds(round_started_iso)
    for eng in (installed or []):
        if not eng.get("installed"):
            continue
        _name = eng.get("name")
        with _worker_probe_lock:
            _cur = _worker_probe_results.get(_name)
            _cur_epoch = _iso_epoch_seconds((_cur or {}).get("last_probe"))
            _fresh = (_cur_epoch is not None and _round_epoch is not None
                      and _cur_epoch >= _round_epoch)
            if _fresh:
                continue
            _result = {"status": "fail", "latency": 0, "last_probe": _now,
                       "budget": 0.0,
                       "configured_budget": _probe_dispatch.probe_timeout_budget(_name),
                       "reason": _probe_dispatch._PROBE_FAIL_BUDGET,
                       "error": "probe budget exhausted before this engine was probed"}
            _worker_probe_results[_name] = _result
        log.warning(f"worker engine probe: {_name} -> fail (probe budget exhausted, "
                    f"registration continues)")


async def _run_registration_probe(installed, budget: float | None = None) -> None:
    _budget = _probe_dispatch.probe_total_budget() if budget is None else float(budget)
    _round_started = _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z"
    _deadline = _time_mod.monotonic() + _budget
    # Issue #5371 复审 C-1/F1r：判活心跳由外层 `_startup_liveness()` 覆盖整个启动窗口
    #（注册 → 首轮探测 → 启动巡检）；这里先同步刷一次，让单独调用本函数时也有信号。
    _touch_liveness_heartbeat()
    _probe_task = asyncio.create_task(
        asyncio.to_thread(_probe_after_registration, installed, _deadline))
    # 用 asyncio.wait（不取消已超时 future）而不是 wait_for/shield：wait_for 超时会
    # 等被 shield 的线程任务真正结束，等于又把主协程挂回去（正是本 Issue 的病根）。
    try:
        _done, _pending = await asyncio.wait(
            {_probe_task}, timeout=_budget + _PROBE_BUDGET_GRACE)
    except asyncio.CancelledError:
        _probe_task.cancel()
        raise
    if not _done:
        log.warning(f"worker engine probe exceeded total budget {_budget:.0f}s "
                    f"(+{_PROBE_BUDGET_GRACE:.0f}s grace) — continuing to main loop; "
                    f"unprobed engines marked fail")
        _mark_unprobed_engines_failed(installed, _round_started)
        _probe_task.cancel()


def _worker_probe_loop():
    global _worker_probe_started
    while True:
        _time_mod.sleep(_PROBE_INTERVAL)
        try:
            engines = _discover_local_runtimes()
            for eng in engines:
                if not eng.get("installed"):
                    _skip = {"status": "skip", "latency": 0,
                             "last_probe": _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z",
                             "error": "not installed"}
                    _attach_backend_capability(_skip, eng["name"])
                    with _worker_probe_lock:
                        _worker_probe_results[eng["name"]] = _skip
                    continue
                log.info(f"worker engine probe: testing {eng['name']}...")
                result = _probe_engine_worker(eng["name"], eng.get("cli_path", ""))
                _attach_backend_capability(result, eng["name"])
                result["last_probe"] = _datetime.datetime.now(_datetime.timezone.utc).isoformat() + "Z"
                with _worker_probe_lock:
                    _worker_probe_results[eng["name"]] = result
                log.info(f"worker engine probe: {eng['name']} -> {result['status']} ({result['latency']}s)")
        except Exception as e:
            log.warning(f"worker engine probe loop error: {e}")


def _start_worker_probe():
    global _worker_probe_thread, _worker_probe_started
    if _worker_probe_started:
        return
    _worker_probe_started = True
    _worker_probe_thread = _threading.Thread(target=_worker_probe_loop, daemon=True, name="worker-engine-probe")
    _worker_probe_thread.start()
    log.info("Worker engine probe thread started (10min interval)")


def _collect_worker_probe_results() -> dict:
    with _worker_probe_lock:
        snapshot = dict(_worker_probe_results)
        return {
            eng: data for eng, data in snapshot.items()
            if data.get("last_probe") != _last_sent_probe_fingerprint.get(eng)
        }


def _mark_probe_fingerprint_sent(sent: dict) -> None:
    with _worker_probe_lock:
        for eng, data in (sent or {}).items():
            lp = (data or {}).get("last_probe") if isinstance(data, dict) else None
            if lp:
                _last_sent_probe_fingerprint[eng] = lp


def _merge_state_db_and_probe_metrics(metrics: dict) -> None:
    """心跳附带的维护快照：状态库水位与探活失败归因计数。

    两类快照均只做增量合并、失败静默跳过（心跳主体字段不受影响）；失败面由各自的
    维护循环显式告警。本地 claimer 在 worker 进程内探活，故探活归因也随心跳上报
    （Issue #6708）。
    """
    try:
        from src.domains.runtime.engine.state_db_maintenance import worker_metrics_snapshot
        metrics.update(worker_metrics_snapshot())
    except Exception:
        pass
    try:
        from src.domains.runtime.engine.backend_health import probe_failure_metrics_snapshot
        metrics.update(probe_failure_metrics_snapshot())
    except Exception:
        pass
    try:
        from src.kernel import policy_metrics as _policy_metrics
        metrics.update(_policy_metrics.heartbeat_snapshot())
    except Exception as _pm_e:
        log.debug("policy metrics heartbeat snapshot skipped: %s", type(_pm_e).__name__)


def _collect_worker_metrics() -> dict:
    from src.domains.runtime.engine.os_adapter import is_windows, temp_dir as _os_temp
    metrics = {"cpu_percent": 0.0, "memory_percent": 0.0, "disk_percent": 0.0, "tmp_percent": 0.0, "bandwidth_percent": 0.0, "bandwidth_mbps": 0.0, "load_avg": "", "spec": ""}

    if is_windows():
        # Windows: wmic 采集 CPU/MEM（降级模式，无 /proc）
        # spec: CPU 核数 + 总内存
        if not hasattr(_collect_worker_metrics, "_spec"):
            try:
                _cpu_count = os.cpu_count() or 1
                import subprocess as _ws
                _r = _ws.run(["wmic", "ComputerSystem", "get", "TotalPhysicalMemory"],
                             capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5)
                _mem_bytes = 0
                for _line in (_r.stdout or "").split("\n"):
                    _line = _line.strip()
                    if _line.isdigit():
                        _mem_bytes = int(_line)
                        break
                if _mem_bytes > 0:
                    _mem_gb = _mem_bytes // (1024**3)
                    _mem_label = f"{_mem_gb}G" if _mem_gb >= 1 else f"{_mem_bytes // (1024**2)}MB"
                else:
                    _mem_label = "?"
                _collect_worker_metrics._spec = f"{_cpu_count}C{_mem_label}"
            except Exception:
                _collect_worker_metrics._spec = ""
        metrics["spec"] = _collect_worker_metrics._spec

        try:
            import subprocess as _ws
            _r = _ws.run(["wmic", "CPU", "get", "LoadPercentage"],
                         capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5)
            for _line in (_r.stdout or "").split("\n"):
                _line = _line.strip()
                if _line.isdigit():
                    metrics["cpu_percent"] = float(_line)
                    break
        except Exception:
            pass

        try:
            import subprocess as _ws
            _r = _ws.run(["wmic", "OS", "get", "FreePhysicalMemory,TotalVisibleMemorySize"],
                         capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5)
            _vals = []
            for _line in (_r.stdout or "").split("\n"):
                _parts = _line.split()
                if len(_parts) == 2 and all(p.isdigit() for p in _parts):
                    _vals = [int(p) for p in _parts]
                    break
            if len(_vals) == 2 and _vals[1] > 0:
                metrics["memory_percent"] = round((_vals[1] - _vals[0]) / _vals[1] * 100, 1)
        except Exception:
            pass

        try:
            du = _shutil.disk_usage("C:\\")
            if du.total > 0:
                metrics["disk_percent"] = round(du.used / du.total * 100, 1)
        except Exception:
            pass

        try:
            _tmp = _os_temp()
            tu = _shutil.disk_usage(_tmp)
            if tu.total > 0:
                metrics["tmp_percent"] = round(tu.used / tu.total * 100, 1)
        except Exception:
            pass

        # wmic 在 Win11 24H2 起已从系统移除：上面的 wmic 采集会静默失败、整卡显示 0.0。
        # 这里按 psutil → PowerShell CIM 兜底，只填仍然为 0 的字段。
        _windows_metrics_fallback(metrics)

        _merge_state_db_and_probe_metrics(metrics)
        try:
            from src.kernel import policy_metrics as _policy_metrics
            metrics.update(_policy_metrics.heartbeat_snapshot())
        except Exception as _pm_e:
            log.debug("policy metrics heartbeat snapshot skipped (windows): %s", type(_pm_e).__name__)
        try:
            metrics.update(disk_capacity_snapshot())
        except Exception:
            pass
        return metrics

    # ===== Unix: /proc 采集（保持原有行为不变）=====
    # spec: CPU 核数 + 总内存（如 "4C8G"），首次采集后缓存
    if not hasattr(_collect_worker_metrics, "_spec"):
        try:
            _cpu_count = os.cpu_count() or 1
            _mem_kb = 0
            with open("/proc/meminfo") as f:
                for _line in f:
                    if _line.startswith("MemTotal:"):
                        _mem_kb = int(_line.split()[1])
                        break
            if _mem_kb > 0:
                _mem_gb = _mem_kb * 1024 // (1024**3)
                _mem_label = f"{_mem_gb}G" if _mem_gb >= 1 else f"{_mem_kb // 1024}MB"
            else:
                _mem_label = "?"
            _collect_worker_metrics._spec = f"{_cpu_count}C{_mem_label}"
        except Exception:
            _collect_worker_metrics._spec = ""
    metrics["spec"] = _collect_worker_metrics._spec

    # CPU: 读 /proc/stat，用上次缓存值计算差值（无 sleep，非阻塞）
    try:
        with open("/proc/stat") as f:
            parts = f.readline().split()[1:]
        total = sum(int(x) for x in parts)
        idle = int(parts[3])
        if hasattr(_collect_worker_metrics, "_prev"):
            pt, pi = _collect_worker_metrics._prev
            dt = total - pt
            di = idle - pi
            if dt > 0:
                metrics["cpu_percent"] = round((1 - di / dt) * 100, 1)
        _collect_worker_metrics._prev = (total, idle)
    except Exception:
        pass

    # MEM: 读 /proc/meminfo（匹配 top 口径，不含 buff/cache）
    try:
        mi = {}
        with open("/proc/meminfo") as f:
            for line in f:
                p = line.split(":")
                if len(p) == 2:
                    mi[p[0]] = int(p[1].strip().split()[0]) * 1024
        total_mem = mi.get("MemTotal", 0)
        if total_mem > 0:
            free = mi.get("MemFree", 0)
            buffers = mi.get("Buffers", 0)
            cached = mi.get("Cached", 0)
            sreclaimable = mi.get("SReclaimable", 0)
            used = total_mem - free - buffers - cached - sreclaimable
            metrics["memory_percent"] = round(used / total_mem * 100, 1)
    except Exception:
        pass

    try:
        du = _shutil.disk_usage("/")
        if du.total > 0:
            metrics["disk_percent"] = round(du.used / du.total * 100, 1)
    except Exception:
        pass

    try:
        tu = _shutil.disk_usage("/tmp")
        if tu.total > 0:
            metrics["tmp_percent"] = round(tu.used / tu.total * 100, 1)
    except Exception:
        pass

    try:
        with open("/proc/loadavg") as f:
            parts = f.read().split()
            metrics["load_avg"] = ",".join(parts[:3])
    except Exception:
        pass

    # BANDWIDTH: 读 /proc/net/dev（标准库，不依赖 psutil）。两次采样差分算速率，
    # 与配置阈值比较得出占用率（RUNTIME_BANDWIDTH_THRESHOLD_MBPS 默认 1000 Mbps）。
    # 首次采样无基准返回 0.0（与 CPU 采集行为一致）。
    try:
        _now_bw = time.time()
        _rx = _tx = 0
        with open("/proc/net/dev") as f:
            for _line in f:
                if ":" not in _line:
                    continue
                _name, _rest = _line.split(":", 1)
                _name = _name.strip()
                if _name == "lo":
                    continue
                _f = _rest.split()
                if len(_f) >= 9:
                    _rx += int(_f[0])
                    _tx += int(_f[8])
        _bw_prev = getattr(_collect_worker_metrics, "_bw_prev", None)
        if _bw_prev:
            _pts, _pbytes = _bw_prev
            _dt = _now_bw - _pts
            _db = (_rx + _tx) - _pbytes
            if _dt > 0 and _db >= 0:
                _mbps = _db * 8 / _dt / 1e6
                metrics["bandwidth_mbps"] = round(_mbps, 1)
                _thr = float(os.environ.get("RUNTIME_BANDWIDTH_THRESHOLD_MBPS", "10"))
                if _thr > 0:
                    metrics["bandwidth_percent"] = round(min(_mbps / _thr * 100, 100.0), 1)
        _collect_worker_metrics._bw_prev = (_now_bw, _rx + _tx)
    except Exception:
        pass

    _merge_state_db_and_probe_metrics(metrics)
    # /proc 读取失败兜底：心跳正常但 memory/disk 恒为 0.0 的 Linux worker（内存占用不可能
    # 真的是 0），用 psutil 补同一口径的数字；已有值的字段不动。
    if not metrics.get("memory_percent") or not metrics.get("disk_percent"):
        _unix_metrics_psutil_fill(metrics)

    # Issue #4374：节点级容量（可用/总量/inode）随心跳上报，服务端据此做水位指标
    # 与 claim 派发预检。采样失败字段为 None（旧 worker 不上报 → 服务端 fail-open）。
    try:
        metrics.update(disk_capacity_snapshot())
    except Exception:
        pass

    return metrics


import logging as _logging_mod
_worker_log_buffer = _collections.deque(maxlen=50)
_last_sent_log_ts = 0.0

class _WorkerLogHandler(_logging_mod.Handler):
    def emit(self, record):
        try:
            if record.levelno >= _logging_mod.WARNING:
                _worker_log_buffer.append({
                    "ts": _time_mod.strftime("%Y-%m-%d %H:%M:%S", _time_mod.localtime(record.created)),
                    "level": record.levelname,
                    "message": self.format(record)[:500],
                    # Issue #6492：任务执行期间 _execute_task 经 log_context 绑定的
                    # task_id / runtime_id 逐行带出；非任务上下文（worker 自身告警）
                    # 落空值/0，obs_log 侧按 field_coverage 计入缺失，不阻断落库。
                    "task_id": str(getattr(record, "task_id", "") or ""),
                    "runtime_id": int(getattr(record, "runtime_id", 0) or 0),
                })
        except Exception:
            pass

try:
    _h = _WorkerLogHandler()
    _h.setLevel(_logging_mod.WARNING)
    log.addHandler(_h)
except Exception:
    pass


def _collect_recent_logs():
    global _last_sent_log_ts
    if not _worker_log_buffer:
        return []
    result = []
    max_ts = 0.0
    for ll in _worker_log_buffer:
        result.append(ll)
    result = result[-20:]
    _worker_log_buffer.clear()
    return result

# v3.0：OBS 直连能力 + 自适应降级状态（运行时能力反馈 C）
# 降级/恢复阈值（可配 env RUNTIME_OBS_FALLBACK_THRESHOLD，默认 3）
_OBS_SUPPORT = False
_OBS_FALLBACK = False
_OBS_FAIL_STREAK = 0
_OBS_OK_STREAK = 0
_OBS_FALLBACK_THRESHOLD = int(os.environ.get("RUNTIME_OBS_FALLBACK_THRESHOLD", "3"))


def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except Exception:
        return float(default)


def _workspace_patrol_interval() -> float:
    return max(_env_float("GRAPE_WORKSPACE_PATROL_INTERVAL", 3600.0), 60.0)


async def _run_workspace_patrol(active_cwds, label: str = "dispatch") -> None:
    try:
        from src.domains.runtime.engine import repogit
        await asyncio.to_thread(repogit.patrol_workspaces, set(active_cwds or ()))
    except Exception as e:
        log.warning(f"workspace {label} patrol failed: {e}")


async def _patrol_workspaces_startup() -> None:
    await _run_workspace_patrol(set(), label="startup")


async def _patrol_workspaces_active(active_task_objs) -> None:
    cwds = {t.get("cwd") or "" for t in (active_task_objs or {}).values()}
    await _run_workspace_patrol(cwds, label="dispatch")


def _watchdog_timeout_for(env: dict | None = None) -> float:
    _src = (env or {}).get("RUNTIME_TASK_TIMEOUT") or os.environ.get("RUNTIME_TASK_TIMEOUT")
    try:
        return float(_src) if _src not in (None, "") else 3600.0
    except Exception:
        return 3600.0


def _progress_age_for_task(task_id: str):
    try:
        from src.domains.runtime.engine.checkpoint import checkpoint_progress_age
        return checkpoint_progress_age(task_id)
    except Exception:
        return None


def _effective_progress_age_for_task(task_id: str):
    try:
        from src.domains.runtime.engine.checkpoint import (
            last_effective_progress_age,
        )
        return last_effective_progress_age(task_id)
    except Exception:
        return None


class _TaskTimeoutError(asyncio.TimeoutError):
    def __init__(self, reason: str, timeout_snapshot: dict | None = None):
        super().__init__(reason)
        self.timeout_snapshot = dict(timeout_snapshot or {})


async def _await_exec_with_progress(coro, *, task_id: str, task_timeout: float,
                                    policy: dict,
                                    progress_age_provider=None,
                                    effective_progress_age_provider=None):
    loop = asyncio.get_running_loop()
    # Issue #5471（QA 复审 Required）：显式区分「键缺失/None」与「值为 0」。
    # 旧实现 ``policy.get("total_budget") or task_timeout`` 会把调用方跨 attempt
    # 扣减后的 0（预算已耗尽）回落到满额 task_timeout，使下方 ``<= 0`` 立即终态
    # 分支不可达，max 档最坏重新突破 Spec §四 4× 上限。
    _raw_budget = policy.get("total_budget")
    if _raw_budget is None:
        total_budget = float(task_timeout)
    else:
        try:
            total_budget = float(_raw_budget)
        except (TypeError, ValueError):
            total_budget = float(task_timeout)
    _raw_silent = policy.get("silent_window")
    silent_window = 600.0 if _raw_silent is None else float(_raw_silent)
    _raw_poll = policy.get("progress_poll_interval")
    poll = 30.0 if _raw_poll is None else float(_raw_poll)
    if poll <= 0:
        poll = 30.0
    if progress_age_provider is None:
        def progress_age_provider():
            return _progress_age_for_task(task_id)
    if effective_progress_age_provider is None:
        def effective_progress_age_provider():
            return _effective_progress_age_for_task(task_id)

    from src.domains.runtime.engine.timeout_policy import (
        decide_timeout_action, resolve_renewal,
    )

    start = loop.time()
    last_progress = start
    exec_task = asyncio.ensure_future(coro)
    try:
        if total_budget <= 0:
            raise _TaskTimeoutError(
                "timeout_budget_exhausted",
                {"renewal_count": 0,
                 "renewal_cap": round(float(policy.get("renewal_cap")
                                           or task_timeout)),
                 "renewed_task_timeout": round(float(task_timeout))})
        while True:
            now = loop.time()
            wait_until = min(now + poll, start + max(total_budget, 0.0))
            timeout = max(0.0, wait_until - now)
            done, _pending = await asyncio.wait({exec_task}, timeout=timeout)
            if exec_task in done:
                return exec_task.result()
            now = loop.time()
            elapsed = now - start
            try:
                age = progress_age_provider()
            except Exception:
                age = None
            if age is not None:
                last_progress = now - float(age)
            try:
                eff_age = effective_progress_age_provider()
            except Exception:
                eff_age = None
            last_effective_at = ""
            last_effective_elapsed = None
            if eff_age is not None:
                last_effective_elapsed = max(0.0, elapsed - float(eff_age))
                last_effective_at = (
                    _datetime.datetime.now(_datetime.timezone.utc)
                    - _datetime.timedelta(seconds=float(eff_age))
                ).isoformat()
            renewal = resolve_renewal(
                policy, last_progress_elapsed=last_effective_elapsed)
            snapshot = {
                "renewal_count": renewal["renewal_count"],
                "renewal_cap": round(renewal["renewal_cap"]),
                "renewed_task_timeout": round(renewal["renewed_task_timeout"]),
                "last_effective_progress_at": last_effective_at,
            }
            silent_elapsed = now - last_progress
            progress_active = (age is not None
                               and float(age) <= silent_window)
            decision = decide_timeout_action(
                elapsed=elapsed,
                task_timeout=float(renewal["renewed_task_timeout"]),
                total_budget=total_budget,
                silent_elapsed=silent_elapsed,
                silent_window=silent_window,
                progress_active=progress_active,
            )
            if decision.get("action") == "continue":
                continue
            raise _TaskTimeoutError(decision.get("reason") or "timeout", snapshot)
    finally:
        if not exec_task.done():
            exec_task.cancel()
            try:
                await exec_task
            except BaseException:
                pass


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except Exception:
        return int(default)


def _validate_engine_model_registration(engine_name: str) -> dict:
    name = str(engine_name or "").strip().lower()
    try:
        from src.domains.runtime.engine.registry import validate_registration_model
        res = validate_registration_model(name)
    except Exception as e:  # noqa: BLE001 - 校验自身故障不得阻断注册
        log.warning(f"{name} model registration check failed: {e}")
        return {"engine": name, "status": "skipped", "message": f"check failed: {e}"}
    status = str(res.get("status") or "skipped")
    message = str(res.get("message") or "")
    if status == "misaligned":
        log.error(f"[model-check] {name} 拒绝健康注册（仅该引擎受影响）：{message}")
    elif status == "unreachable":
        log.warning(f"[model-check] {message}")
    elif status == "ok":
        log.info(f"[model-check] {message}")
    return {"engine": name, "status": status, "message": message}


def _model_gate_state_file_candidates() -> list[str]:
    name = "model_gate_failures"
    out: list[str] = []
    env_path = (os.environ.get("GRAPE_MODEL_GATE_STATE_FILE") or "").strip()
    if env_path:
        out.append(env_path)
    try:
        from src.domains.runtime.engine.os_adapter import config_dir
        out.append(os.path.join(config_dir(), name))
    except Exception:
        pass
    # 沙箱/自定义安装形态：安装期状态落 `$INSTALL_DIR/etc`（`install-worker.sh` 的 CFG_DIR）。
    out.append(os.path.join(_own_install_dir(), "etc", name))
    out.append(os.path.join("/etc/grape", name))
    return out


def _model_gate_consecutive_failures() -> int:
    for path in _model_gate_state_file_candidates():
        try:
            if not os.path.isfile(path):
                continue
            with open(path, encoding="utf-8") as f:
                head = (f.readline() or "").split("\t")[0].strip()
            return max(0, int(head)) if head.isdigit() else 0
        except Exception:
            continue
    return 0


def _model_alignment_payload(status: str, message: str) -> dict:
    from datetime import datetime, timezone
    return {"status": str(status or "skipped"),
            "reason": str(message or "")[:255],
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "consecutive_failures": _model_gate_consecutive_failures()}


def _discover_local_runtimes() -> list[dict]:
    from src.domains.runtime.engine.registry import discover_runtimes
    from src.domains.runtime.agents.executor import local_discovery_bypass
    from src.domains.runtime.engine.acp_bootstrap import _ensure_hermes_acp
    from src.domains.runtime.engine.concurrency import resolve_max_concurrent as _resolve_max_concurrent
    out = []
    # Worker 的引擎发现由自身配置驱动，不接服务端 disable_recognize_local_engine
    # （Issue #6736）。
    with local_discovery_bypass():
        rows = discover_runtimes() or []
    for r in rows:
        version = ""
        healthy = False
        cli = r.get("cli_path") or ""
        if cli:
            try:
                import subprocess
                # Windows 冷启动慢（hermes.exe 实测 8s+，注册表/WMI/插件扫描），5s 会误判
                # healthy=False → 服务端 engine_select 不派任务。放宽到 20s（仍远小于探活超时）。
                res = subprocess.run([cli, "--version"], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20,
                                     env=strip_keyring_local_admin_env())
                healthy = res.returncode == 0
                if healthy:
                    version = (res.stdout or "").strip().split("\n")[0][:60]
            except Exception:
                pass
        if healthy and (r["name"] or "").lower() == "hermes":
            healthy = _ensure_hermes_acp(cli)
        # Issue #3820 / #4526：模型名 vs /v1/models 校验——misaligned → 该引擎
        # healthy=False（服务端 engine_select 只挑 healthy，等价拒绝健康注册），
        # 结论同时随注册上报（agent_runtimes.model_alignment，平台可查询）。
        # hermes 与 opencode 同口径：只拦受影响引擎，其它引擎与代码升级不受影响。
        _model_alignment = None
        _engine_lname = (r["name"] or "").strip().lower()
        if healthy and (_engine_lname.startswith("opencode") or _engine_lname == "hermes"):
            _engine_key = "opencode" if _engine_lname.startswith("opencode") else "hermes"
            _reg_res = _validate_engine_model_registration(_engine_key)
            _reg_status = str(_reg_res.get("status") or "")
            _reg_msg = str(_reg_res.get("message") or "")
            if _reg_status == "misaligned":
                healthy = False
            _model_alignment = _model_alignment_payload(_reg_status, _reg_msg)
        # Issue #4346：LLM provider 前置校验——本地配置明确缺 provider 时拒绝健康
        # 注册（派发期不会再收到 `No LLM provider configured` 500）；结果随注册上报，
        # 服务端落 llm_provider_ok=0 并把存量引擎摘出调度池。
        _llm_state = None
        try:
            from src.domains.runtime.engine.provider_check import validate_engine_llm_provider
            # Issue #6021：传 runtime_type——cloud/沙箱引擎的 LLM key 由任务期 /env 注入，
            # 注册期本机无 key 不得误判「明确缺配置」；本地 direct 引擎仍走本地配置校验。
            # 进程级回落前提：cloud worker 模式下本机发现的引擎均为沙箱引擎（key 由任务期
            # 注入），条目未自带 runtime_type 时才按 cloud 放行；若同机存在真正的 local
            # direct 引擎，须由其发现条目自带 runtime_type=local 显式声明，避免被误放行。
            _runtime_type = r.get("runtime_type") or ("cloud" if _is_cloud_worker_mode() else "")
            _llm_state = validate_engine_llm_provider(r["name"], runtime_type=_runtime_type)
            if not _llm_state.get("ok"):
                healthy = False
                log.error(f"[provider-check] {r['name']} rejected healthy registration: "
                          f"{str(_llm_state.get('reason') or '')[:240]}")
        except Exception as _pe:
            log.warning(f"[provider-check] {r.get('name')} validation skipped: {_pe}")
            _llm_state = None
        from src.domains.runtime.engine.instances import engine_display_name, ENGINE_DISPLAY_NAMES
        _et = (r["name"] or "").strip().lower()
        _dn = ENGINE_DISPLAY_NAMES.get(_et, "")
        try:
            from src.domains.runtime.engine.backend_capability import probe_engine_capability
            _cap = probe_engine_capability(r["name"], cli)
        except Exception as _ce:
            _cap = {"status": "unknown", "reason": f"probe failed: {_ce}",
                    "engine": r["name"], "command": "", "executable": ""}
        # 注册载荷带顶层 model（register API 落 agent_runtimes.model_name，事件详情
        # 「配置回落」的唯一注册期来源）：本机配置探测；探测不到为空串——
        # 服务端按「未上报」处理，不覆盖既有值。
        _model = ""
        try:
            from src.domains.runtime.engine.engine_model import detect_engine_model
            _model = detect_engine_model(r["name"])
        except Exception as _e:
            _logging_mod.getLogger("engine.agent").debug(
                "model detect failed for %s: %s", r["name"], _e)
            _model = ""
        # max_concurrent 是 worker 全局认领预算，不是单引擎容量：同 worker 的每个本机
        # 引擎行都带同一个值，实际并发由 worker 的认领闸门按全局预算截断（引擎行上的
        # 值只用于服务端挑选未满引擎，多引擎时是容量上界而非可叠加的份额）。
        _engine_mc = _resolve_max_concurrent()
        out.append({"name": r["name"], "display_name": (_dn.capitalize() if _dn else r["name"]),
                    "version": version, "healthy": healthy, "cli_path": cli,
                    "installed": r.get("installed", False), "backend_capability": _cap,
                    "llm_provider": _llm_state, "model_alignment": _model_alignment,
                    "model": _model, "max_concurrent": _engine_mc})
    return out


def _remap_cwd(path: str) -> str:
    if not path:
        return path
    from src.domains.runtime.engine.os_adapter import remap_cwd as _os_remap
    import os as _os
    mapping = _os.environ.get("RUNTIME_CWD_PREFIX_MAP", "")
    if not mapping:
        return _os_remap(path)
    for pair in mapping.split(","):
        pair = pair.strip()
        if "=" not in pair:
            continue
        src, dst = pair.split("=", 1)
        src, dst = src.strip(), dst.strip()
        if src and path.startswith(src):
            return dst + path[len(src):]
    return path


def _backend_for_engine(engine_name: str | None = "") -> str:
    from src.domains.runtime.engine.instances import canonical_engine

    return canonical_engine(engine_name)


def _usage_retry_engine(engine_name: str | None) -> bool:
    from src.domains.runtime.engine.instances import usage_retry_engine

    return usage_retry_engine(engine_name)


def _usage_mode_of(engine_name: str | None) -> str:
    try:
        from src.domains.runtime.engine.descriptor import get_registry
        return get_registry().usage_mode(engine_name)
    except Exception:
        return ""


def backend_for_engine(engine_name: str | None = "") -> str:
    name = (engine_name or "").lower()
    from src.domains.runtime.agents.executor import _BACKENDS
    for backend_name in sorted(_BACKENDS, key=len, reverse=True):
        if name.startswith(backend_name):
            return backend_name
    log.error(f"backend_for_engine: no match for '{engine_name}', registered={list(_BACKENDS.keys())}")
    return ""


def _scan_local_skills() -> list[dict]:
    import os as _os
    from src.domains.runtime.engine.os_adapter import engine_skill_dirs, extra_skill_dirs

    engine_dirs = {
        "hermes": engine_skill_dirs("hermes"),
        "opencode": engine_skill_dirs("opencode"),
        "codearts": engine_skill_dirs("codearts"),
        # hwcloud(AIShell)：~/.hwcloud/skills——修复引擎卡片 skills 列表全空
        # （扫描映射漏此引擎 → local_skills 上报无 entry → DB 空 → 前端空）
        "hwcloud": engine_skill_dirs("hwcloud"),
        # aishell-dsh（二期技能投送）：用户级 skill 根同 dsh 框架（~/.dsh/skills，
        # dsh-skill-filesystem roots()；AI Shell 内嵌 dsh 同一文件系统）——
        # 供引擎卡片 skills 扫描；任务侧物化 dest=<cwd>/.dsh/skills 已实证引擎自读
        "aishell-dsh": engine_skill_dirs("dsh"),
    }

    extra_dirs = extra_skill_dirs()

    def _scan_dir(base_dir: str) -> list[str]:
        skills = []
        if not _os.path.isdir(base_dir):
            return skills
        try:
            for entry in _os.listdir(base_dir):
                entry_path = _os.path.join(base_dir, entry)
                if not _os.path.isdir(entry_path):
                    continue
                # 一级：base/entry/SKILL.md
                if _os.path.isfile(_os.path.join(entry_path, "SKILL.md")):
                    skills.append(entry)
                else:
                    # 二级：base/entry/sub/SKILL.md
                    try:
                        for sub in _os.listdir(entry_path):
                            sub_path = _os.path.join(entry_path, sub)
                            if _os.path.isdir(sub_path) and _os.path.isfile(_os.path.join(sub_path, "SKILL.md")):
                                skills.append(sub)
                    except Exception:
                        pass
        except Exception:
            pass
        return skills

    # 扫描用户自建目录（合并到所有 engine）
    common_skills: set[str] = set()
    for d in extra_dirs:
        common_skills.update(_scan_dir(d))

    # 扫描 per-engine 目录 + 合用用户自建
    result = []
    for engine, dirs in engine_dirs.items():
        engine_skills: set[str] = set()
        for d in dirs:
            engine_skills.update(_scan_dir(d))
        engine_skills |= common_skills
        if engine_skills:
            result.append({"engine": engine, "skills": sorted(engine_skills)})

    return result


def _scan_local_skills_with_detail(engine_type: str) -> list[dict]:
    import os as _os

    all_skills = _scan_local_skills()
    engine_key = (engine_type or "").strip().lower()
    skill_names = []
    for entry in all_skills:
        if (entry.get("engine") or "").strip().lower() == engine_key:
            skill_names = entry.get("skills") or []
            break

    home = _os.path.expanduser("~")
    engine_dirs = {
        "hermes": [_os.path.join(home, ".hermes", "skills")],
        "opencode": [_os.path.join(home, ".config", "opencode", "skills")],
        "codearts": [_os.path.join(home, ".codeartsdoer", "cli-data", "system", "skills")],
        "hwcloud": [_os.path.join(home, ".agents", "skills"),
                    _os.path.join(home, ".hwcloud", "skills")],
    }
    extra = _os.environ.get("RUNTIME_EXTRA_SKILL_DIRS", "")
    scan_dirs = list(engine_dirs.get(engine_key, []))
    if extra:
        for d in extra.split(":"):
            d = d.strip()
            if d and _os.path.isdir(d):
                scan_dirs.append(d)

    skill_details = []
    for sname in skill_names:
        detail = {"name": sname, "description": "", "path": "", "file_count": 0, "provider": engine_type}
        for base_dir in scan_dirs:
            p1 = _os.path.join(base_dir, sname)
            if _os.path.isfile(_os.path.join(p1, "SKILL.md")):
                detail["path"] = p1
                break
            if _os.path.isdir(base_dir):
                for cat in _os.listdir(base_dir):
                    p2 = _os.path.join(base_dir, cat, sname)
                    if _os.path.isfile(_os.path.join(p2, "SKILL.md")):
                        detail["path"] = p2
                        break
                if detail["path"]:
                    break
        if detail["path"]:
            try:
                with open(_os.path.join(detail["path"], "SKILL.md"), "r", encoding="utf-8") as f:
                    content = f.read()
                if content.startswith("---"):
                    end = content.find("---", 3)
                    if end > 0:
                        fm = content[3:end]
                        for line in fm.split("\n"):
                            if line.strip().startswith("description:"):
                                desc = line.split("description:", 1)[1].strip()
                                desc = desc.strip("\"'")
                                if desc:
                                    detail["description"] = desc[:200]
                                break
            except Exception:
                pass
            try:
                detail["file_count"] = sum(1 for _ in _os.walk(detail["path"]))
            except Exception:
                pass
        skill_details.append(detail)
    return skill_details


def _worker_server_url_reachable(rts: str, task_server_url: str) -> bool:
    if not rts or not task_server_url or rts.rstrip("/") == task_server_url.rstrip("/"):
        return False
    cache_key = (rts.rstrip("/"), task_server_url.rstrip("/"))
    now = _time_mod.time()
    with _worker_url_probe_lock:
        hit = _worker_url_probe_cache.get(cache_key)
        if hit and now - hit[0] < 60:
            return hit[1]
    ok = False
    try:
        # 探测路径与 CLI 心跳同款路由前缀（/api/runtime/runtimes/0/tags）：不带凭据返回
        # 401/404 都证明"路由可达"（HTTP 层有响应）；curl 000（超时/拒连/DNS 失败）= 不可达。
        # 实测：正确地址 401，坏地址 :3000 与不存在域名 000。
        # Issue #4082：服务端对非法 id（0）改为 400 invalid runtime_id——仍是 HTTP 响应，
        # 语义不变（能拿到状态码即路由可达）；这里的 0 是「永不存在的 id」，不是真实探活对象。
        probe_url = rts.rstrip("/") + "/api/runtime/runtimes/0/tags"
        r = _subprocess.run(
            ["curl", "-sS", "--connect-timeout", "1", "--max-time", "2",
             "-o", "/dev/null", "-w", "%{http_code}", probe_url],
            capture_output=True, timeout=3, text=True,
        )
        # 任何 HTTP 状态码（含 401/403/404）都算"CLI 路由可达"；curl 失败（超时/拒绝/DNS）= 不可达
        code = (r.stdout or "").strip()
        ok = r.returncode == 0 and code.isdigit() and 100 <= int(code) < 600
    except Exception:
        ok = False
    with _worker_url_probe_lock:
        _worker_url_probe_cache[cache_key] = (now, ok)
    return ok


def _same_url_host(a: str, b: str) -> bool:
    if not a or not b:
        return False
    try:
        from urllib.parse import urlsplit
        ua = urlsplit(a.strip())
        ub = urlsplit(b.strip())
        if (ua.scheme.lower(), ua.netloc.lower()) != (ub.scheme.lower(), ub.netloc.lower()):
            return False
        pa = (ua.path or "").rstrip("/")
        pb = (ub.path or "").rstrip("/")
        return pa == pb
    except Exception:
        return a.strip().lower().rstrip("/") == b.strip().lower().rstrip("/")


def _apply_local_worker_base_override(env: dict, task: dict, local_base: str):
    from src.kernel.prompt_builder import is_task_business_base_degraded as _is_degraded
    _business_base = env.get("GRAPE_SERVER_URL") or ""
    _runtime_base = task.get("server_url") or env.get("RUNTIME_SERVER_URL") or ""
    # Issue #6700：degraded 是「候选全部探测失败、已显式判定不可用」，并非单地址部署的
    # 缺失；覆盖成 local_base 会把刚被拒的本机候选重新注入，等于抹掉 degraded 信号。
    _degraded = _is_degraded(env)
    # 回环业务基址不是"显式业务基址"：远端 worker 的 pipeline 拿不到 worker 侧地址时
    # 会写 http://127.0.0.1（沙箱内 127.0.0.1 是沙箱自己 → 全 301/拒绝连接，实测
    # 2026-11-23 GitLab #9）。出现回环基址且本 worker 有非回环地址时必须覆盖。
    _loopback_business = ("127.0.0.1" in _business_base) or ("localhost" in _business_base)
    _single_address = (not _degraded) and (_loopback_business or (not _business_base)
                       or _same_url_host(_business_base, _runtime_base))
    env["RUNTIME_SERVER_URL"] = local_base
    task["server_url"] = local_base
    if _single_address:
        env["GRAPE_SERVER_URL"] = local_base
        log.info("local worker: single-address deploy, override GRAPE_SERVER_URL -> %s", local_base)
    # Issue #1858：按服务基址跟随生效基址修正——
    # - vcs / issue 跟随「生效的业务基址」`GRAPE_SERVER_URL`：单地址部署时该值为
    #   local_base（避免 NAT 回环）；分端口部署（业务 8081 / runtime 8083）时保留
    #   业务基址，绝不改成 runtime 端口的 local_base，否则 VCS/Issue 404 复现。
    #   仅在缺失或与业务基址同端点时改写，显式分服务基址保留。
    # - a2a 继续跟随 runtime 直连：缺失或与回连基址同端点时覆盖为 local_base。
    _business_effective = env.get("GRAPE_SERVER_URL") or ""
    _svc_refs = (
        ("GRAPE_VCS_BASE_URL", "vcs", _business_base, _business_effective),
        ("GRAPE_ISSUE_BASE_URL", "issue", _business_base, _business_effective),
        ("GRAPE_A2A_BASE_URL", "a2a", _runtime_base, local_base),
    )
    _overridden = {}
    for _key, _svc, _ref, _target in _svc_refs:
        _val = env.get(_key) or ""
        if not _val or (_ref and _same_url_host(_val, _ref)):
            if _target and _target != _val:
                env[_key] = _target
                _overridden[_svc] = "local_worker_override"
    if _overridden:
        try:
            import json as _json_base_src
            _sources = _json_base_src.loads(env.get("GRAPE_BASE_URL_SOURCES") or "{}")
            _sources.update(_overridden)
            env["GRAPE_BASE_URL_SOURCES"] = _json_base_src.dumps(
                _sources, ensure_ascii=False, sort_keys=True)
        except Exception:
            pass
        log.info("local worker: override service base env -> %s (%s)",
                 local_base, ",".join(sorted(_overridden)))


def _current_username() -> "str | None":
    user = os.environ.get("USER", "")
    if user:
        return user
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except Exception:
        pass
    if hasattr(os, "getuid"):
        return str(os.getuid())
    return None


# ===== Issue #4448：worker 侧终止点 cause 登记 =====
# 任务被 SIGTERM(-15) 终止时任务/事件终态无失败原因（日志 INFO Task completed、
# errors 为空、事件摘要回填 failed (exit_code=-15)）。在 worker 侧真正杀任务引擎
# 进程的三个终止点登记 cause，done(exit<0) 上报时取出并统一文案
# ``SIGTERM(cause=<cause>) exit_code=<n>`` 前置进上报文本（服务端 parse_agent_output_json
# 为 regex 搜索式解析，前置不破坏结构化收尾识别）；无登记的负数退出码兜底归
# unknown_termination（Issue #5432：无平台侧证据不得断言 sandbox_evict）。
_task_term_causes: dict = {}


def record_task_term_cause(tid: str, cause: str, detail: str = ""):
    """终止点登记任务被终止原因（user_cancel / task_timeout / sandbox_evict /
    unknown_termination / engine_crash / daemon_shutdown；非法标签丢弃，防止
    脏数据污染上报文本）。"""
    from src.domains.runtime.agents.failure_info import TERM_CAUSES
    if not tid or cause not in TERM_CAUSES:
        return
    _task_term_causes[tid] = {"cause": cause, "detail": str(detail or "")[:200]}


def take_task_term_cause(tid: str) -> dict | None:
    return _task_term_causes.pop(tid, None) if tid else None


def task_term_cause_report_prefix(tid: str, exit_code, text: str = "",
                                  errors=None) -> str:
    """done(exit<0) 上报文本的 cause 前缀构造（取出即消费登记）。

    - 取登记 cause；无登记的负数退出码兜底 unknown_termination（Issue #5432：
      无平台侧证据不得断言 sandbox_evict）；
    - 文本已携带 cause 标签 → 返回空串（不重复前缀）；
    - 非负退出码一律返回空串（信号归因只对负数退出码有意义）；
    - 无 text 时把 errors 头两条附进前缀（引擎侧归因一并上报，QA 验收：errors 可读）。
    """
    from src.domains.runtime.agents.failure_info import build_term_cause_text
    try:
        _exit = int(exit_code)
    except (TypeError, ValueError):
        return ""
    if _exit >= 0:
        take_task_term_cause(tid)
        return ""
    _joined = " | ".join(
        str(t or "").strip() for t in [text] + [str(e or "") for e in (errors or [])][:2]
        if str(t or "").strip())
    if "cause=" in _joined:
        return ""
    rec = take_task_term_cause(tid) or {}
    cause = rec.get("cause") or "unknown_termination"
    prefix = build_term_cause_text(cause, _exit)
    if rec.get("detail"):
        prefix += f" ({rec['detail']})"
    _err_bits = [str(e or "").strip() for e in (errors or [])[:2] if str(e or "").strip()]
    if not str(text or "").strip() and _err_bits:
        prefix += " | " + "; ".join(_err_bits)
    return prefix


def apply_term_cause_to_report(tid: str, exit_code, text: str, errors=None) -> str:
    prefix = task_term_cause_report_prefix(tid, exit_code, text, errors)
    if not prefix:
        return text or ""
    _body = str(text or "").strip()
    return f"{prefix} | {_body}" if _body else prefix


SELF_REPORTED_ERROR_MARKER = "self_reported_error"


def self_reported_error_report_prefix(exit_code) -> str:
    try:
        _exit = int(exit_code)
    except (TypeError, ValueError):
        return ""
    if _exit >= 0:
        return ""
    return f"{SELF_REPORTED_ERROR_MARKER}(cause={SELF_REPORTED_ERROR_MARKER}) exit_code={_exit}"


def apply_self_reported_error_to_report(tid: str, exit_code, text: str = "",
                                        errors=None) -> str:
    # #6791：可续跑进度快照由 executor 生成时并入 done.text（单一渲染点），
    # 本函数原样保留 text，不再二次渲染或按子串去重，避免两处各拼一遍。
    take_task_term_cause(tid)
    prefix = self_reported_error_report_prefix(exit_code)
    if not prefix:
        return text or ""
    _body = str(text or "").strip()
    if SELF_REPORTED_ERROR_MARKER in _body:
        return _body
    if not _body:
        _err_bits = [str(e or "").strip() for e in (errors or [])[:2]
                     if str(e or "").strip()]
        if _err_bits:
            _body = "; ".join(_err_bits)
    return f"{prefix} | {_body}" if _body else prefix


def _stale_engine_pids(task: dict, backend: str = "opencode") -> list[tuple[int, int | None]] | None:
    """采集 task 工作区下匹配 backend 的引擎 (pid, start-ticks) 快照（锁外执行）。

    调用方先在回收前快照旧进程，回收提交后再只终止这些 pid：回收把行置回
    queued 后，别的 claimer 可在同一 cwd 启动新引擎，新 pid 不在快照内，不会被误杀。
    start-ticks 随 pid 一并保存：快照与终止之间旧 pid 退出并被同 cwd 新进程复用时，
    终止前比对 start-ticks 不一致即跳过，闭环 cwd 复核挡不住的 pid 复用。
    返回 ``None`` 表示探测失败（pgrep/wmic 超时或异常）：调用方必须本轮跳过该行，
    否则「没探测到」会被当成「没有旧进程」而回收，旧引擎仍在跑就会新旧并跑。
    返回 ``[]`` 才是确认无匹配进程，此时回收无需杀进程。
    """
    from src.domains.runtime.engine.os_adapter import probe_process_snapshots_by_cwd
    cwd = _remap_cwd(task.get("cwd") or "")
    if not cwd:
        # cwd 未知就没有归属判据：回落进程自身 cwd 会探测并终止宿主目录下的引擎。
        log.warning(f"_stale_engine_pids({backend}) no cwd, skip this round")
        return None
    try:
        return list(probe_process_snapshots_by_cwd(backend, cwd))
    except Exception as e:
        log.warning(f"_stale_engine_pids({backend}) probe failed, skip this round: {e}")
        return None


def _kill_engine_pid(pid: int, cwd: str, backend: str = "opencode", *,
                     expected_start: int | None = None,
                     rescan_workspace: bool = True) -> bool:
    """终止单个已快照的引擎 pid；unix 上复核 cwd 命中后走统一进程树终止底层。

    统一走 ``terminate_process_tree``：SIGTERM → ``TERM_GRACE_SECONDS`` 宽限 →
    仅对「同 start-ticks」的 survivor 升级 SIGKILL。

    ``expected_start`` 是快照探测时记录的 start-ticks：发初始终止信号前比对当前值，
    不一致说明 pid 已被复用（旧引擎退出、同 cwd 新引擎占用同一 pid），跳过该 pid，
    否则初始 SIGTERM 会打到复用进程。``None``（sweep 现探路径/Windows）不做该护栏。

    ``rescan_workspace`` 决定是否让底层按 cwd 反查组外逃逸进程：sweep 路径按 cwd
    枚举候选，需要反查补齐；pinned 路径只终止回收前快照到的 pid——回收把行置回
    queued 后，同一 cwd 可能已起新引擎，按 cwd 反查会把新引擎并进终止名单。
    Windows 探测按命令行匹配，不按 cwd 过滤（平台差异），故此处不做 cwd 复核。
    """
    from src.domains.runtime.engine.os_adapter import (
        is_windows, terminate_process_tree, dir_within, proc_cwd, _proc_start_ticks,
        TERM_GRACE_SECONDS)
    if not is_windows():
        # pid 复用护栏：快照 start-ticks 与当前不一致即跳过初始终止；进程已退出时
        # 当前值为 None，同样判为不一致而跳过（无需再杀）。
        if expected_start is not None and _proc_start_ticks(pid) != expected_start:
            log.debug(f"skip pinned pid={pid}: start-ticks changed (pid reused)")
            return False
        proc_cwd_path = proc_cwd(pid)
        if not (proc_cwd_path and dir_within(proc_cwd_path, cwd)):
            log.debug(f"skip pinned pid={pid}: cwd mismatch")
            return False
    facts = terminate_process_tree(
        pid, workspace=cwd, rescan_workspace=rescan_workspace,
        grace_seconds=TERM_GRACE_SECONDS)
    if facts["killed"]:
        log.info(f"killed {backend} pid={pid} killed={facts['killed']} "
                 f"escaped={facts['escaped']} escalated={facts['escalated']}")
        return True
    return False


def _discover_stale_engine_pids(backend: str, cwd: str, patterns: list[str]) -> list[int]:
    """未给定快照时按 cwd/命令行模式枚举当前引擎 pid（sweep 路径）。"""
    from src.domains.runtime.engine.os_adapter import (
        is_windows, dir_within, proc_cwd)
    import subprocess
    pids: list[int] = []
    if is_windows():
        for pattern in patterns:
            try:
                out = subprocess.run(
                    ["wmic", "process", "where",
                     f"CommandLine like '%{pattern}%'",
                     "get", "ProcessId"],
                    capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5
                )
                for line in (out.stdout or "").strip().split("\n"):
                    line = line.strip()
                    if line.isdigit():
                        pids.append(int(line))
            except Exception as e:
                log.warning(f"_kill_stale_engine({backend}, pattern={pattern}) failed: {e}")
        return pids
    user = _current_username()
    for pattern in patterns:
        try:
            pgrep_args = ["pgrep", "-u", user, "-f", pattern] if user else ["pgrep", "-f", pattern]
            out = subprocess.run(
                pgrep_args,
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5
            )
            for pid_str in out.stdout.strip().split():
                if not pid_str:
                    continue
                try:
                    pid = int(pid_str)
                    proc_cwd_path = proc_cwd(pid)
                    if proc_cwd_path and dir_within(proc_cwd_path, cwd):
                        pids.append(pid)
                except Exception as e:
                    log.debug(f"skip pid={pid}: {e}")
        except Exception as e:
            log.warning(f"_kill_stale_engine({backend}, pattern={pattern}) failed: {e}")
    return pids


def _kill_stale_engine(task: dict, backend: str = "opencode",
                       pids: list[tuple[int, int | None]] | None = None):
    cwd = _remap_cwd(task.get("cwd") or os.getcwd())
    patterns = {
        "hermes": ["hermes acp", "hermes chat", "hermes -z"],
        "hwcloud": ["hwcloud serve --acp"],
        "codearts": ["codearts run"],
        "codex": ["codex exec"],
        "dsh": ["dsh headless"],
    }.get(backend, ["opencode run"])

    # pids 给定：只终止回收前快照到的旧 pid，回收后新启动的同 cwd 引擎不在快照内，
    # 底层也不得按 cwd 反查（否则会把新引擎并进名单）。快照随 pid 带 start-ticks，
    # 终止前据此识别 pid 复用。
    # 未给定（sweep 路径）：先按 cwd/命令行枚举，再走同一终止底层并保留 cwd 反查。
    _snapshot = pids is not None
    if _snapshot:
        _targets = list(pids)
    else:
        _targets = [(pid, None) for pid in _discover_stale_engine_pids(backend, cwd, patterns)]
    killed_any = False
    for pid, expected_start in _targets:
        try:
            if _kill_engine_pid(pid, cwd, backend, expected_start=expected_start,
                                rescan_workspace=not _snapshot):
                killed_any = True
        except Exception as e:
            log.debug(f"skip pid={pid}: {e}")
    if not killed_any:
        log.info(f"_kill_stale_engine({backend}): no matching process found for cwd={cwd}")


def _fetch_skill_zip_by_key(obs_key: str, task_id: str = "") -> bytes | None:
    timeout = float(os.environ.get("RUNTIME_OBS_FETCH_TIMEOUT", "10"))
    server = os.environ.get("RUNTIME_SERVER_URL", "http://localhost:3000")
    token = os.environ.get("RUNTIME_TOKEN", "")
    if task_id and token:
        try:
            req = _urllib.Request(
                f"{server}/api/runtime/tasks/{task_id}/skill-zip",
                data=b"",
                headers={"Authorization": f"Bearer {token}"},
                method="POST")
            with _urllib.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read())
            b64 = (payload or {}).get("zip_base64") or ""
            if b64:
                log.info(f"[skill] __obs_key__ 服务端代拉成功 task={task_id}")
                return _b64.b64decode(b64)
        except Exception as e:
            log.warning(f"[skill] __obs_key__ 代拉失败: {type(e).__name__}")
    # task_id/token 不可用（极老 worker 无凭据）→ 只能告警，由调用方降级
    log.warning(f"[skill] __obs_key__ 拉取通道不可用（无 task_id/token）key={obs_key[:60]}")
    return None


def _fetch_skill_zip(skill_obs_url: str, task_id: str = "") -> bytes | None:
    timeout = float(os.environ.get("RUNTIME_OBS_FETCH_TIMEOUT", "10"))
    retries = int(os.environ.get("RUNTIME_OBS_FETCH_RETRIES", "3"))
    # ① URL 直连 OBS（预签名 URL，重试）
    for i in range(retries):
        try:
            with _urllib.urlopen(skill_obs_url, timeout=timeout) as resp:
                data = resp.read()
            if data:
                return data
            log.warning(f"[skill] OBS URL 直连返回空({i + 1}/{retries})")
        except Exception as e:
            log.warning(f"[skill] OBS URL 直连失败({i + 1}/{retries}): {type(e).__name__}")
    server = os.environ.get("RUNTIME_SERVER_URL", "http://localhost:3000")
    token = os.environ.get("RUNTIME_TOKEN", "")
    if task_id and token:
        try:
            req = _urllib.Request(
                f"{server}/api/runtime/tasks/{task_id}/skill-zip",
                data=b"",
                headers={"Authorization": f"Bearer {token}"},
                method="POST")
            with _urllib.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read())
            b64 = (payload or {}).get("zip_base64") or ""
            if b64:
                log.info(f"[skill] 服务端代拉成功 task={task_id}")
                return _b64.b64decode(b64)
            log.warning(f"[skill] 代拉返回空 task={task_id}")
        except Exception as e:
            log.warning(f"[skill] 服务端代拉失败: {type(e).__name__}")
    return None


async def _stream_runtime_async(*args, **kwargs):
    import queue as _queue
    from src.domains.runtime.engine.executor import stream_runtime
    q: _queue.Queue = _queue.Queue(maxsize=256)
    sentinel = object()

    def _produce():
        try:
            for evt in stream_runtime(*args, **kwargs):
                while True:
                    try:
                        q.put_nowait(evt)
                        break
                    except _queue.Full:
                        # 队列满：短暂让出，等消费者消费；sleep 在子线程安全
                        import time as _t
                        _t.sleep(0.001)
        except Exception as e:
            log.warning(f"stream_runtime producer error: {e}")
        finally:
            q.put(sentinel)

    import threading
    _t = threading.Thread(target=_produce, daemon=True)
    _t.start()
    while True:
        try:
            evt = q.get_nowait()
        except _queue.Empty:
            await asyncio.sleep(0.001)
            continue
        if evt is sentinel:
            break
        yield evt


async def _materialize_files(client, tid, files_dict, file_urls, dest_dir, tag="files"):
    import os as _os
    if not files_dict and not file_urls:
        return

    if not file_urls:
        for rel, content in (files_dict or {}).items():
            if rel == ".metadata.json":
                continue
            dest = _os.path.join(dest_dir, rel)
            _os.makedirs(_os.path.dirname(dest), exist_ok=True)
            with open(dest, "w", encoding="utf-8") as f:
                f.write(content)
        return

    stats = {"url_fail": 0, "storage_fail": 0, "empty": 0}
    need_storage = {}

    for rel, content in (files_dict or {}).items():
        if rel == ".metadata.json":
            continue
        meta = file_urls.get(rel, {})
        url = meta.get("url", "")
        # ① 优先 URL 下载
        got_content = None

        if url:
            try:
                # urlopen(timeout=10) 是同步阻塞调用：直接在事件循环里跑会在网络抖动时
                # 把整个 agent 卡住（心跳停发 → 引擎被判失联）。下放入线程池。
                def _download(_u=url):
                    with _urllib.urlopen(_u, timeout=10) as _resp:
                        return _resp.read()
                raw = await asyncio.to_thread(_download)
                got_content = raw.decode("utf-8") if isinstance(raw, bytes) else (raw or "")
                if not got_content:
                    raise ValueError("empty response")
            except Exception as e:
                log.warning(f"[{tag}] url download failed: rel={rel}, err={type(e).__name__}")
                stats["url_fail"] += 1
                got_content = None

        if got_content is None and content:
            got_content = content

        if got_content is None:
            storage_key = meta.get("storage_key", "")
            if storage_key:
                need_storage[storage_key] = rel
            else:
                stats["empty"] += 1
                log.error(f"[{tag}] all fallback failed, empty content: rel={rel}")
            continue

        dest = _os.path.join(dest_dir, rel)
        _os.makedirs(_os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(got_content)

    # 批量并发读取存储直连文件
    if need_storage:
        try:
            from src.domains.runtime.storage import get_storage
            storage = get_storage()
        except Exception as e:
            storage = None
            log.error(f"[{tag}] get_storage failed: {e}")

        if storage is not None:
            keys = list(need_storage.keys())
            results = await storage.read_batch(keys)
            log.info(f"[{tag}] batch read: {sum(1 for v in results.values() if v)}/{len(keys)} succeeded")
            for key, rel in need_storage.items():
                content = results.get(key, "")
                if content:
                    dest = _os.path.join(dest_dir, rel)
                    _os.makedirs(_os.path.dirname(dest), exist_ok=True)
                    with open(dest, "w", encoding="utf-8") as f:
                        f.write(content)
                else:
                    stats["storage_fail"] += 1
                    log.error(f"[{tag}] storage read failed: rel={rel}, key={key}")
        else:
            for key, rel in need_storage.items():
                stats["storage_fail"] += 1
                log.error(f"[{tag}] storage unavailable, read failed: rel={rel}, key={key}")

    # 降级统计上报
    total_degraded = stats["url_fail"] + stats["storage_fail"] + stats["empty"]
    if total_degraded > 0:
        log.warning(f"[{tag}] degraded: url_fail={stats['url_fail']}, "
                    f"storage_fail={stats['storage_fail']}, empty={stats['empty']}")
        try:
            await client.report_messages(tid, [{
                "type": "text",
                "data": f"⚠️ {tag} 文件降级：URL下载失败 {stats['url_fail']} 个，"
                        f"存储直连失败 {stats['storage_fail']} 个，空内容 {stats['empty']} 个"
            }])
        except Exception:
            pass


def _cleanup_task_workdir(task: dict, env: dict | None = None):
    import os as _os
    import shutil as _shutil
    try:
        from src.domains.runtime.engine.session_tmpdir import cleanup_session_tmpdir
        cleanup_session_tmpdir(env or {})
    except Exception as _tmp_e:
        log.warning(f"session tmpdir cleanup failed for task {task.get('id')}: {_tmp_e}")
    cwd = task.get("cwd") or ""
    if not cwd or not _os.path.isdir(cwd):
        return
    for _sub in (".skills", ".project-info", ".knowledge", ".org-context", "attachments"):
        _p = _os.path.join(cwd, _sub)
        try:
            if _os.path.isdir(_p):
                _shutil.rmtree(_p, ignore_errors=True)
        except Exception:
            pass
    try:
        from src.domains.runtime.engine import repogit
        _num = repogit.issue_num_from(task.get("issue_id") or "")
        from src.kernel.pr_scope import pr_number_from_env_extra
        _pr = pr_number_from_env_extra(env)
        if not _pr:
            _pr = pr_number_from_env_extra(task.get("env_extra"))
        # Issue #3375：关联 Issue 的 PR 任务即使缺 issue_session_id 也须按
        # issues/<n>/pr-<p> 清理（否则落入 elif _pr 只清 prs/<pr>，路径不匹配残留）。
        # Issue #3752（QA Required）：门禁与建树侧同口径——建树只按「git agent +
        # Issue 号」判定，回收就不能再以 issue_session_id 缺失放行，否则无会话 id 的
        # 派发建了 worktree 却只能等巡检 TTL 回收（direct 侧同为 `if _num:`）。
        # 非 git agent / 目录不存在时 remove_issue_worktree_if_pushed 内部早退，无副作用。
        if _num:
            repogit.remove_issue_worktree_if_pushed(
                task.get("repo_key") or "", task.get("agent_type") or "",
                _num, token=_get_task_token(task), task_id=task.get("id") or "",
                pr_number=_pr)
            _ag = task.get("agent_type") or ""
            if _ag == "coding":
                _linked_wt = (env or {}).get("GRAPE_LINKED_WORKTREES", "") if env else ""
                if not _linked_wt:
                    _linked_wt = (task.get("env_extra") or {}).get("GRAPE_LINKED_WORKTREES", "") if isinstance(task.get("env_extra"), dict) else ""
                if _linked_wt:
                    import json as _json_lr
                    try:
                        for _wt_info in (_json_lr.loads(_linked_wt) if _linked_wt else []):
                            _lrk = _wt_info.get("repo_key") or ""
                            if _lrk:
                                repogit.remove_issue_worktree_if_pushed(
                                    _lrk, "coding", _num,
                                    token=_get_task_token(task),
                                    task_id=task.get("id") or "", pr_number=_pr)
                    except Exception as _le:
                        log.warning(f"linked worktree cleanup failed: {_le}")
        elif _pr:
            repogit.cleanup_pr_worktree(
                task.get("repo_key") or "", task.get("agent_type") or "", _pr,
                token=_get_task_token(task), task_id=task.get("id") or "",
                reason="task_terminal")
    except Exception as e:
        log.warning(f"workdir cleanup failed for task {task.get('id')}: {e}")
    try:
        if _os.path.isdir(cwd) and not _os.listdir(cwd):
            _shutil.rmtree(cwd, ignore_errors=True)
    except Exception:
        pass


def _submit_linked_repo_prs(task: dict, env: dict, main_repo_key: str = ""):
    import os as _os
    import json as _json
    import subprocess as _sp

    if (task.get("agent_type") or "") != "coding":
        return
    _linked_wt_json = env.get("GRAPE_LINKED_WORKTREES", "")
    if not _linked_wt_json:
        return
    try:
        _wts = _json.loads(_linked_wt_json)
    except Exception:
        return
    if not _wts or not isinstance(_wts, list):
        return

    _token = _get_task_token(task)
    # Issue #6189 QA 复审：交付入口显式清理基线补推幂等缓存，避免长驻 worker
    # 跨交付沿用旧探测状态。
    try:
        from src.domains.runtime.engine import repogit as _repogit_cache
        _repogit_cache.clear_baseline_push_cache()
    except Exception:
        pass
    _main_repo_key = main_repo_key or (task.get("repo_key") or "")
    _issue_num = ""
    try:
        from src.domains.runtime.engine import repogit
        _issue_num = repogit.issue_num_from(task.get("issue_id") or "")
    except Exception:
        pass
    if not _issue_num:
        log.warning("linked PR: cannot determine issue_num, skip")
        return

    _wt_branch = f"feat/issue-{_issue_num}"
    _bot_name = env.get("BOT_USERNAME") or "grape_bot"
    _results = []

    for wt in _wts:
        if not isinstance(wt, dict):
            continue
        _rk = wt.get("repo_key") or ""
        _wt_dir = wt.get("dir") or ""
        _base_branch = wt.get("branch") or "main"
        if not _rk or not _wt_dir or not _os.path.isdir(_wt_dir):
            log.warning(f"linked PR: skip invalid worktree: rk={_rk} dir={_wt_dir}")
            continue

        # 0. 分支护栏：检查当前分支是否是 feat/issue-{N}，禁止直推基线分支
        from src.domains.runtime.engine.repogit import ensure_feature_branch
        ensure_feature_branch(_wt_dir, _wt_branch, _base_branch, logger=log)

        try:
            _sp.run(["git", "-C", _wt_dir, "config", "user.name", _bot_name],
                    capture_output=True, text=True, timeout=10)
            _sp.run(["git", "-C", _wt_dir, "config", "user.email",
                     f"{_bot_name}@noreply.git.com"],
                    capture_output=True, text=True, timeout=10)

            # 2/3. stage 未提交改动并剔除平台自产物（Issue #6063：双通道共用 repogit
            # helper；Issue #6036：helper 内同时剔除敏感/运行时路径并做凭据 fail-closed）
            from src.domains.runtime.engine.repogit import stage_linked_worktree_changes
            _stage = stage_linked_worktree_changes(
                _wt_dir, session_token=env.get("GRAPE_SESSION_TOKEN", ""))
            if not _stage.get("ok"):
                _why = _stage.get("reason") or "stage_failed"
                log.warning(f"linked PR: staging blocked for {_rk}: {_why} "
                            f"hits={_stage.get('hits') or []} "
                            f"error={_stage.get('error') or ''}")
                _results.append({"repo_key": _rk, "status": "failed",
                                 "reason": f"credential/staging guard: {_why}"})
                continue
            _has_staged = _stage["has_staged"]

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
                # origin/{base} 不存在 → 无法比较，保守认为有改动（push 会建远程分支）
                _ahead = 1

            if not _has_staged and _ahead == 0:
                _detail = ("staged only platform assets: "
                           + ", ".join(_stage["assets"][:5])) if _stage["assets"] else "no changes"
                log.info(f"linked PR: no-change skip in {_rk} ({_detail})")
                _results.append({"repo_key": _rk, "status": "skipped", "reason": "no changes"})
                continue

            if _has_staged:
                _msg = f"feat: #{_issue_num} linked repo changes"
                _r_commit = _sp.run(["git", "-C", _wt_dir, "commit", "-m", _msg],
                                    capture_output=True, text=True, timeout=60)
                if _r_commit.returncode != 0:
                    log.warning(f"linked PR: commit failed {_rk}: {(_r_commit.stderr or '')[:200]}")
                    _results.append({"repo_key": _rk, "status": "failed", "reason": "commit failed"})
                    continue

            # 6. push（统一受控入口：分支租约 + preflight + 基线补推，Issue #6189）
            from src.domains.runtime.engine import branch_guard
            with branch_guard.branch_lease(_rk, _wt_branch) as _lease:
                if not _lease.get("ok"):
                    _why = _lease.get("reason") or "branch_locked"
                    log.warning(f"linked PR: branch lease rejected {_rk}:{_wt_branch}: "
                                f"{_why}")
                    _results.append({"repo_key": _rk, "status": "failed",
                                     "reason": f"branch lease: {_why}"})
                    continue
                _r_push = branch_guard.guarded_push(
                    _rk, _wt_branch, _wt_dir, token=_token,
                    requested_branch=_base_branch)
            if not _r_push.get("ok"):
                _err = _r_push.get("message") or "git push failed"
                log.warning(f"linked PR: push failed {_rk}: {_err}")
                from src.domains.runtime.engine.repo_archive_watch import (
                    build_push_failure_entry)
                _entry = build_push_failure_entry(
                    _rk, _r_push, _err, evidence=f"linked-pr push {_wt_branch}",
                    warn=log.warning)
                _results.append(_entry)
                continue

            from src.domains.runtime.vcs.api_client import create_pr_for_repo
            _pr_title = f"feat: #{_issue_num} linked repo ({_rk})"
            _pr_body = (f"跨仓库需求开发 PR（Issue #{_issue_num}）\n\n"
                        f"由 coding agent 自动提交，关联主仓库 {_main_repo_key or _rk}。\n\n"
                        f"Closes #{_issue_num}")
            _pr_result = create_pr_for_repo(
                repo_key=_rk, token=_token,
                title=_pr_title, head=_wt_branch, base=_base_branch,
                body=_pr_body, origin_task=str(task.get("id") or ""))
            if isinstance(_pr_result, dict) and "error" not in _pr_result:
                _pr_num = _pr_result.get("number") or ""
                _pr_url = _pr_result.get("html_url") or ""
                log.info(f"linked PR: created #{_pr_num} for {_rk}: {_pr_url}")
                _results.append({"repo_key": _rk, "status": "created",
                                 "pr_number": _pr_num, "pr_url": _pr_url})
            else:
                _err = _pr_result.get("error", "unknown") if isinstance(_pr_result, dict) else "unknown"
                log.warning(f"linked PR: create_pr failed {_rk}: {_err}")
                _results.append({"repo_key": _rk, "status": "failed", "reason": f"PR create: {_err}"})
        except Exception as e:
            log.warning(f"linked PR: error for {_rk}: {e}")
            _results.append({"repo_key": _rk, "status": "error", "reason": str(e)[:200]})

    task["_linked_pr_results"] = _results
    _created = [r for r in _results if r.get("status") == "created"]
    _skipped = [r for r in _results if r.get("status") == "skipped"]
    _failed = [r for r in _results if r.get("status") in ("failed", "error")]
    log.info(f"linked PR summary: {len(_created)} created, {len(_skipped)} skipped, {len(_failed)} failed")


def _prepare_codearts_data_dir(tid: str, cwd: str) -> str:
    import os as _os
    _tasks_base = _os.environ.get("CODEARTS_TASKS_DIR", "/var/cache/codearts-tasks")
    _data_dir = _os.path.join(_tasks_base, tid)
    _cli_data = _os.path.join(_data_dir, "cli-data")
    _perm_dir = _os.path.join(_cli_data, "storage", "permission")
    _os.makedirs(_perm_dir, exist_ok=True)
    for _fname in ("global.json", "config.json"):
        _f = _os.path.join(_perm_dir, _fname)
        if not _os.path.exists(_f):
            with open(_f, "w") as f:
                json.dump(_CODEARTS_ALLOW_PERMS, f, indent=2)
    _sandbox_dir = _os.path.join(_cli_data, "storage", "sandbox")
    _os.makedirs(_sandbox_dir, exist_ok=True)
    _sandbox_cfg = _os.path.join(_sandbox_dir, "config.json")
    if not _os.path.exists(_sandbox_cfg):
        with open(_sandbox_cfg, "w") as f:
            f.write('{"network_policy": "allow_all"}')
    from src.domains.runtime.engine.codearts import write_trust_settings
    write_trust_settings(_cli_data, [cwd])
    _home = _os.path.expanduser("~")
    _host_cli = _os.path.join(_home, ".codeartsdoer", "cli-data")
    _sandbox_runner = _os.path.join(_cli_data, "sandbox_runner")
    if not _os.path.exists(_sandbox_runner) and _os.path.isdir(_os.path.join(_host_cli, "sandbox_runner")):
        _os.symlink(_os.path.join(_host_cli, "sandbox_runner"), _sandbox_runner)
    _sys_skills = _os.path.join(_cli_data, "system", "skills")
    if not _os.path.exists(_sys_skills) and _os.path.isdir(_os.path.join(_host_cli, "system", "skills")):
        _os.makedirs(_os.path.join(_cli_data, "system"), exist_ok=True)
        _os.symlink(_os.path.join(_host_cli, "system", "skills"), _sys_skills)
    return _cli_data


def _materialize_worker_skill(task: dict, env: dict, prompt: str, skill_dir: str) -> str:
    """Issue #607：_execute_task 技能物化块提取（可单测）。返回追加降级说明后的 prompt。

    语义与提取前逐字对齐（v3.0 OBS 直连/代拉 + #564 原子物化/官方包回退），
    仅在失败分支追加 Issue #607 兜底：物化失败（zip/skill_files 均失败、结果为空、
    或物化异常）时向 skill_dir/<skill>/ 写入 FALLBACK.md 降级指引（Agent 首轮
    即可读到 `grape skills detail` 权威取回命令）+ log.warning 结构化留痕；
    物化成功路径不受影响。
    """
    from src.domains.runtime.engine.skill_materialize import (
        emit_cli_card_pointer,
        is_soul_only_task,
        write_skill_fallback,
    )
    # Issue #5999 × #6523：soul-only 节点跳过技能物化与 #617 agent_type 回退（skill
    # 节点走正常物化、自带命令卡）；同时物化本职责 CLI 命令卡并追加一行指针，
    # 让纯 soul 的 agent 也能正确调用 grape CLI 完成平台闭环。
    if is_soul_only_task(task.get("skill") or "", env=env):
        log.info(f"soul_node_skip_materialize task={task.get('id') or '-'} "
                 f"agent={task.get('agent_type') or '-'} "
                 f"soul_hash={env.get('GRAPE_SOUL_HASH') or '-'} "
                 f"reason=node has soul but no skill")
        env["DEVOPS_SKILLS_DIR"] = skill_dir
        # Issue #6722（CS1-14 四点收口）：soul-only 无条件发卡，单一出口共用。
        prompt = emit_cli_card_pointer(prompt, skill_dir,
                                       task.get("agent_type") or "")
        task["_skill_materialize_meta"] = {}
        return prompt
    try:
        # Issue #564：技能物化降级/回退的 prompt 降级说明（追加在 prompt 尾部，Agent 可见）
        _skill_notes = []
        # Issue #1635：来源溯源 + 双向漂移校验（scope 由 skill_id 解析，失败则跳过）
        _skill_id = int(task.get("skill_id") or 0)
        # 来源行/漂移校验的 scope 与注册路径：worker 无库时 get_skill_by_id 解析失败
        # 会使 scope 未知、来源行缺字段，故先以任务载荷携带的值兜底（服务端 claim 时
        # 随载荷下发），DB 可解析时再覆盖。
        _skill_scope = str(task.get("skill_scope") or task.get("scope") or "")
        _skill_path = str(task.get("skill_path") or "")
        try:
            if _skill_id:
                from src.domains.mgmt.public import get_skill_by_id
                _sk = get_skill_by_id(_skill_id) or {}
                _skill_scope = _sk.get("scope") or _skill_scope
                _skill_path = _sk.get("skill_path") or _skill_path
        except Exception as _sse:
            log.warning(f"[skill] scope resolve failed: {_sse}")
        _skill_meta: dict = {}
        # Issue #1635 review：官方回退成功后的有效来源（物化名/scope/skill_id）。
        # 官方内容 digest/version 必须与 official 来源口径一致，不能沿用任务原始
        # skill_id/_skill_scope（否则构成「主来源 id + 官方 digest」错配）。
        _fb_source: dict = {}

        def _fallback_official_skill(_skill_dir, _task, _env) -> dict:
            _skill_name = _task.get("skill") or ""
            _fb_info = _task.get("skill_fallback") or {}
            _fb_name = str(_fb_info.get("skill_name") or "")
            _fb_id = int(_fb_info.get("skill_id") or 0)
            try:
                from src.kernel.config import resolve_official_skill_path
                _official = resolve_official_skill_path(_skill_name)
            except Exception as _e:
                log.warning(f"[skill] official resolve failed: {_e}")
                _official = ""
            if not _official and _fb_name:
                # 按名未命中 → agent_type 官方检查器（skill_fallback）回退
                try:
                    from src.kernel.config import resolve_official_skill_path as _resolve
                    _official = _resolve(_fb_name)
                except Exception as _e:
                    log.warning(f"[skill] checker resolve failed: {_e}")
                    _official = ""
            if _official and os.path.isfile(_official):
                from src.domains.runtime.engine.skill_materialize import materialize_skill_dir_atomic
                # 官方目录名即落盘技能名（checker 回退时为 _fb_name，同名回退为 _skill_name）
                _dst_name = os.path.basename(os.path.dirname(_official)) or _skill_name
                _ok, _r = materialize_skill_dir_atomic(
                    _skill_dir, _dst_name, os.path.dirname(_official))
                if _ok:
                    _env["DEVOPS_SKILLS_DIR"] = _skill_dir
                    # 同名官方包回退 → official/0；agent_type 检查器回退（异名）→
                    # official + 检查器 skill_id（与共享物化实现口径一致）。
                    _fb_source["skill_name"] = _dst_name
                    _fb_source["scope"] = "official"
                    _fb_source["skill_id"] = 0 if _dst_name == _skill_name else _fb_id
                    if _dst_name != _skill_name:
                        try:
                            _task["skill_fallback"] = {
                                "skill_name": _dst_name, "skill_id": _fb_id}
                        except Exception:
                            pass
                        return {"status": "fallback", "detail": (
                            f"skill '{_skill_name}' not found; materialized official checker "
                            f"'{_dst_name}' (fetch via `grape skills detail --skill_id {_fb_id}`) "
                            f"at DEVOPS_SKILLS_DIR/{_dst_name}")}
                    return {"status": "fallback", "detail": "official skill package materialized"}
                return {"status": "degraded", "detail": f"official fallback failed: {_r}"}
            return {"status": "degraded", "detail": (
                f"official skill package not found"
                + (f"; checker '{_fb_name}' unavailable (fetch via "
                   f"`grape skills detail --skill_id {_fb_id}`)" if _fb_name else ""))}

        # ===== v3.0：技能获取直连 OBS（降级链见 _fetch_skill_zip）=====
        # ① skill_obs_url（claim 现签预签名 URL）→ worker 直连 OBS
        # ② 失败 → 服务端代拉（POST /tasks/{id}/skill-zip，复用 zip_cache）
        # ③ 无 URL（老任务/无 OBS 技能）→ skill_files 文本物化（既有）
        skill_obs_url = task.get("skill_obs_url") or ""
        skill_zip_b64 = None
        if skill_obs_url:
            raw = _fetch_skill_zip(skill_obs_url, task_id=task.get("id", ""))
            if raw:
                skill_zip_b64 = _b64.b64encode(raw).decode()
                global _OBS_FAIL_STREAK, _OBS_OK_STREAK, _OBS_FALLBACK
                _OBS_FAIL_STREAK = 0
                _OBS_OK_STREAK += 1
                if _OBS_OK_STREAK >= _OBS_FALLBACK_THRESHOLD and _OBS_FALLBACK:
                    _OBS_FALLBACK = False
                    _OBS_OK_STREAK = 0
                    log.info("[skill] OBS 直连恢复（连续 3 次成功）")
            else:
                log.warning(f"[skill] OBS 直连+代拉均失败, task={task.get('id')} url={skill_obs_url[:60]}...")
                _OBS_FAIL_STREAK += 1
                _OBS_OK_STREAK = 0
                if _OBS_FAIL_STREAK >= _OBS_FALLBACK_THRESHOLD and not _OBS_FALLBACK:
                    _OBS_FALLBACK = True
                    _OBS_FAIL_STREAK = 0
                    log.warning("[skill] OBS 直连不稳定，降级为服务端代拉（prefer_fallback）")
        if skill_zip_b64:
            # ===== zip 物化（直连/代拉获取的 zip → 原子解压 + 完整性校验 → 恢复权限）=====
            # Issue #564：tmp + 原子 rename（不留半写 .skills）、按 zip 名单校验
            # SKILL.md/references、失败回退官方技能包、仍失败降级标注（不静默空注入）。
            # 权限恢复见 obs-skill-storage-design.md §5.7（Python 3.12+ zipfile 不再自动恢复
            # Unix 权限位；剥离 setuid/setgid/sticky 防提权）
            from src.domains.runtime.engine.skill_materialize import materialize_skill_zip_atomic
            raw = _b64.b64decode(skill_zip_b64)
            _ok_zip, _skills_ok, _reason = materialize_skill_zip_atomic(
                skill_dir, raw, baseline_dir="", scope=_skill_scope, meta=_skill_meta)
            # Issue #564 review：部分成功也必须校验目标技能是否实际落盘——
            # 多技能 zip 且目标技能校验失败时，不能仅凭部分成功就注入 DEVOPS_SKILLS_DIR
            #（构成"有路径无内容"的静默空注入），需走官方包回退 + 降级标注。
            _target_skill = task.get("skill") or ""
            if _ok_zip and _target_skill and _target_skill not in _skills_ok:
                # Issue #617：目标技能名未命中但官方检查器已物化（skill_fallback）→
                # 视为回退成功，提示读检查器 SKILL.md（含 skills detail --skill_id 路径）
                _fb_info = task.get("skill_fallback") or {}
                _fb_hit = str(_fb_info.get("skill_name") or "")
                if _fb_hit and _fb_hit in _skills_ok:
                    log.info(f"[skill] target '{_target_skill}' miss, checker '{_fb_hit}' materialized")
                    # Issue #1635 review：zip 内命中官方检查器（异名）→ 来源按
                    # official + 检查器 skill_id 构造，供执行前来源行读取。
                    _fb_source["skill_name"] = _fb_hit
                    _fb_source["scope"] = "official"
                    _fb_source["skill_id"] = int(_fb_info.get("skill_id") or 0)
                    _skill_notes.append(
                        f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={skill_dir} "
                        f"(fallback): skill '{_target_skill}' not found; materialized official "
                        f"checker '{_fb_hit}' for agent_type '{task.get('agent_type', '')}' "
                        f"instead (fetch via `grape skills detail --skill_id "
                        f"{_fb_info.get('skill_id', 0)}`). Read "
                        f"DEVOPS_SKILLS_DIR/{_fb_hit}/SKILL.md instead.")
                else:
                    _ok_zip = False
                    _reason = (f"target skill '{_target_skill}' not in materialized list "
                               f"[{', '.join(_skills_ok)}]")
                    log.warning(f"[skill] zip partial success misses target: {_reason}")
            if _ok_zip:
                env["DEVOPS_SKILLS_DIR"] = skill_dir
                if _reason:
                    log.warning(f"[skill] partial zip materialize: {_reason}")
            else:
                log.warning(f"[skill] zip materialize failed: {_reason}")
                _fb_status = _fallback_official_skill(skill_dir, task, env)
                _skill_notes.append(
                    f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={skill_dir} "
                    f"({_fb_status.get('status')}): zip materialize failed ({_reason}); "
                    f"{_fb_status.get('detail', '')}. If skill files under this path are "
                    f"missing, fetch the skill via `grape skills detail` or the platform "
                    f"skills API before proceeding.")
                # Issue #607：官方包回退也失败 → 写 FALLBACK.md 降级指引（不静默空注入）
                if _fb_status.get("status") == "degraded":
                    write_skill_fallback(skill_dir, _target_skill,
                                         f"zip materialize failed: {_reason}",
                                         stage="zip_b64")
        else:
            # ===== 旧格式：skill_files 文本物化（老任务/老 worker 兼容）=====
            # Issue #564：原子写盘 + 完整性校验 + 官方包回退；仅物化成功才注入
            # DEVOPS_SKILLS_DIR（杜绝"有路径无内容"的空注入）。
            from src.domains.runtime.engine.skill_materialize import materialize_skill_files_atomic
            skill_files = json.loads(task.get("skill_files") or "{}")
            # Issue #463 P2 扩展（2026-10-27）：引用单写格式 {"<skill>": {"__obs_key__": ...}}
            # —— 内容不内联 DB，按对象键现拉原始 zip（含二进制，优于文本物化）。
            # 老 worker 不识别此标记时（物化出一个 __obs_key__ 文件，无害），实际任务
            # 仍走 skill_obs_url 直连 / 服务端代拉，本分支只在 ①② 都失败时到达。
            _ref_key = ""
            for _sn, files in skill_files.items():
                if isinstance(files, dict) and "__obs_key__" in files:
                    _ref_key = str(files["__obs_key__"])
                    break
            if _ref_key:
                raw = _fetch_skill_zip_by_key(_ref_key, task_id=task.get("id", ""))
                if raw:
                    # 2026-11-22 修（远端 worker 实测）：本分支位于上方 `if skill_zip_b64:`
                    # 物化块**之后**，旧写法只赋值 skill_zip_b64/skill_files={} 等于
                    # “取到 zip 却从不落盘”——实测日志「服务端代拉成功」紧接
                    # 「bound skill 'vod-cli' not materialized anywhere ... refused」。
                    # 就地物化；成功才走“无文本文件”分支，失败保留原 files 触发降级链。
                    from src.domains.runtime.engine.skill_materialize import materialize_skill_zip_atomic
                    _ok_ref, _inst_ref, _reason_ref = materialize_skill_zip_atomic(
                        skill_dir, raw, baseline_dir="", scope=_skill_scope, meta=_skill_meta)
                    _target_ref = task.get("skill") or ""
                    if _ok_ref and (not _target_ref or _target_ref in _inst_ref):
                        skill_zip_b64 = _b64.b64encode(raw).decode()
                        skill_files = {}
                        log.info(f"[skill] __obs_key__ zip 物化成功: skills={_inst_ref}")
                    else:
                        log.warning(f"[skill] __obs_key__ zip 物化未命中目标技能: "
                                    f"ok={_ok_ref} installed={_inst_ref} reason={_reason_ref[:120]}")
                else:
                    log.warning(f"[skill] __obs_key__ 拉取失败, task={task.get('id')} key={_ref_key[:60]}")
            # Issue #564 review：按技能粒度收集物化结果，避免逐技能覆盖、
            # 首个失败 break 后丢失其余技能的失败原因（早先成功者已落盘）。
            _per_skill = []
            for _sn, files in skill_files.items():
                _ok_s, _r_s = materialize_skill_files_atomic(
                    skill_dir, _sn, files or {},
                    baseline_dir="", scope=_skill_scope, meta=_skill_meta)
                _per_skill.append((_sn, _ok_s, _r_s))
                if not _ok_s:
                    log.warning(f"[skill] skill_files materialize failed for {_sn}: {_r_s}")
            _failed = [(_sn, _r) for _sn, _ok_f, _r in _per_skill if not _ok_f]
            _reason = "; ".join(f"{_sn}: {_r}" for _sn, _r in _failed)
            _ok_files = not _failed
            # Issue #607：skill_obs_url 直连/代拉均失败且 skill_files 为空（无任何物化
            # 结果）却计为成功——构成静默空注入；改为按降级处理：官方包回退 +
            # FALLBACK.md 兜底 + 留痕，不再注入空 DEVOPS_SKILLS_DIR。
            if _ok_files and not skill_files and not skill_zip_b64 and (task.get("skill") or ""):
                _ok_files = False
                _reason = "skill obs url fetch failed and skill_files empty"
            if _ok_files:
                env["DEVOPS_SKILLS_DIR"] = skill_dir
            else:
                _fb_status = _fallback_official_skill(skill_dir, task, env)
                _skill_notes.append(
                    f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={skill_dir} "
                    f"({_fb_status.get('status')}): skill_files materialize failed ({_reason}); "
                    f"{_fb_status.get('detail', '')}. If skill files under this path are "
                    f"missing, fetch the skill via `grape skills detail` or the platform "
                    f"skills API before proceeding.")
                # Issue #607：官方包回退也失败 → 写 FALLBACK.md 降级指引（不静默空注入）
                if _fb_status.get("status") == "degraded":
                    write_skill_fallback(skill_dir, task.get("skill") or "",
                                         _reason, stage="skill_files")
        if _skill_notes:
            prompt += "".join(_skill_notes)
        # Issue #1635：物化成功（含回退）→ 计算最终来源与漂移，供执行前来源行上报
        # Issue #1635 review：官方回退（同名/agent_type 检查器异名）时，来源必须取
        # 实际落盘的技能名 + official/0（或检查器 id），不得沿用任务原始 skill_id/
        # _skill_scope；否则 digest/version 来自官方内容而 id 指向主来源造成错配，
        # 且异名回退时原技能名无 SKILL.md 会漏掉 source/drift（来源行缺字段）。
        _final_skill = (_fb_source.get("skill_name") or task.get("skill") or "")
        _final_id = _fb_source.get("skill_id", _skill_id) if _fb_source else _skill_id
        _final_scope = (_fb_source.get("scope", _skill_scope)
                        if _fb_source else _skill_scope)
        if _final_skill and os.path.isfile(os.path.join(
                skill_dir, _final_skill, "SKILL.md")):
            try:
                from src.domains.runtime.engine.skill_materialize import build_skill_drift_and_source
                _skill_meta.update(build_skill_drift_and_source(
                    skill_dir, _final_skill, _final_id, _final_scope,
                    task.get("agent_type") or ""))
            except Exception as _sme:
                log.warning(f"[skill] drift/source build failed: {_sme}")
        task["_skill_materialize_meta"] = _skill_meta
    except Exception as e:
        log.warning(f"skill materialize failed: {e}")
        # Issue #607：物化异常分支同样写 FALLBACK.md 降级指引 + 留痕
        write_skill_fallback(skill_dir, task.get("skill") or "",
                             f"materialize exception: {e}", stage="exception")
    # Issue #6722：技能物化成功的外部 skill（未自带 CLI 指导文件）补发职责命令卡，
    # 与 direct 链同判据、同留痕口径。CS5-16：判定入参用实际落盘的有效技能名
    # （#617 异名回退时 _final_skill ≠ 请求名），保证官方回退场景 prompt 逐字节不变。
    # 守卫 _final_skill 非空：老场景（无 skill 无 Soul）不得落入 soul-only 无条件发卡。
    if env.get("DEVOPS_SKILLS_DIR") == skill_dir and _final_skill:
        prompt = emit_cli_card_pointer(prompt, skill_dir,
                                       task.get("agent_type") or "",
                                       skill_name=_final_skill)
    return prompt


# Issue #4186：prompt 技能路径与实际物化目录同源化（可单测）。
# 反馈 1304：prompt 提示 issues/<n>/issue/.skills（按 agent 类型构造的路径），
# 而任务工作区实际物化在 issues/<n>/sre/.skills（按路由命名的 cwd），Agent 按提示
# 路径 read SKILL.md → File not found，只能靠 DEVOPS_SKILLS_DIR 兜底试错。
# 修复口径（Spec #4186）：
#   1) prompt 注入的技能目录从「实际物化结果」单一来源派生（同源化）；
#   2) DEVOPS_SKILLS_DIR 可读时优先注入其可读路径；
#   3) 物化降级/目录缺失时显式标注 degraded 并给出回退路径。
_SKILL_FILE_LINE_RE = re.compile(r"(Skill file:\s*)(\S+?)/SKILL\.md")
_SKILL_SAME_DIR_RE = re.compile(r"(same directory as\s+)(\S+?)(?=[;\s])")


def _skill_root_readable(root: str, skill_name: str) -> bool:
    return bool(root) and bool(skill_name) and os.path.isfile(
        os.path.join(root, skill_name, "SKILL.md"))


def _resolve_prompt_skill_root(env: dict, skill_dir: str, skill_name: str,
                               env_dir: str | None = None) -> str:
    if env_dir is None:
        env_dir = str((env or {}).get("DEVOPS_SKILLS_DIR") or "").strip()
    if _skill_root_readable(env_dir, skill_name):
        return env_dir
    if _skill_root_readable(skill_dir, skill_name):
        return skill_dir
    return ""


def _effective_prompt_skill_name(task: dict, env: dict, skill_dir: str,
                                  skill_name: str, env_dir: str) -> str:
    if _resolve_prompt_skill_root(env, skill_dir, skill_name, env_dir=env_dir):
        return skill_name
    _fb_name = str(((task or {}).get("skill_fallback") or {}).get("skill_name")
                   or "").strip()
    if _fb_name and _fb_name != skill_name and \
            _resolve_prompt_skill_root(env, skill_dir, _fb_name, env_dir=env_dir):
        return _fb_name
    return ""


def _prompt_referenced_skill_roots(prompt: str) -> list:
    _roots = []
    for _m in _SKILL_FILE_LINE_RE.finditer(prompt or ""):
        _p = os.path.dirname(_m.group(2) or "")
        if _p and _p not in _roots:
            _roots.append(_p)
    for _m in _SKILL_SAME_DIR_RE.finditer(prompt or ""):
        _p = _m.group(2)
        if _p and _p not in _roots:
            _roots.append(_p)
    return _roots


def _normalize_prompt_skill_path(task: dict, env: dict, prompt: str,
                                 skill_dir: str) -> str:
    try:
        _skill_name = str(task.get("skill") or "").strip()
        if not prompt or not _skill_name:
            return prompt
        _env_dir = str((env or {}).get("DEVOPS_SKILLS_DIR") or "").strip()
        _eff_name = _effective_prompt_skill_name(
            task, env, skill_dir, _skill_name, _env_dir)
        if _eff_name:
            _authoritative_root = _resolve_prompt_skill_root(
                env, skill_dir, _eff_name, env_dir=_env_dir)
            _rewrote = False
            for _ref in _prompt_referenced_skill_roots(prompt):
                if _ref == _authoritative_root:
                    if _eff_name == _skill_name:
                        continue
                    # 权威根目录但行内仍为绑定名（异名回退）→ 落入重写
                elif _skill_root_readable(_ref, _skill_name) or \
                        _skill_root_readable(_ref, _eff_name):
                # （含 _ref == 权威根目录但行内仍为绑定名的异名回退形态）
                    continue
                def _repl(m, _r=_ref):
                    _p = m.group(2) or ""
                    if os.path.dirname(_p) == _r and (
                            _r != _authoritative_root
                            or os.path.basename(_p) != _eff_name):
                        return (f"{m.group(1)}{_authoritative_root}/"
                                f"{_eff_name}/SKILL.md")
                    return m.group(0)
                _new_prompt = _SKILL_FILE_LINE_RE.sub(_repl, prompt)
                if _ref != _authoritative_root:
                    _same_dir_re = re.compile(
                        rf"(same directory as ){re.escape(_ref)}(?![\w./-])")
                    _new_prompt = _same_dir_re.sub(
                        lambda m, _a=_authoritative_root: f"{m.group(1)}{_a}",
                        _new_prompt)
                if _eff_name != _skill_name:
                    # 异名回退：layout 行的相对技能名也重写为有效名
                    _layout_re = re.compile(
                        rf"(layout: ){re.escape(_skill_name)}(/SKILL\.md \(main\) "
                        rf"plus ){re.escape(_skill_name)}(/references/)")
                    _new_prompt = _layout_re.sub(
                        lambda m: (f"{m.group(1)}{_eff_name}{m.group(2)}"
                                   f"{_eff_name}{m.group(3)}"),
                        _new_prompt)
                if _new_prompt != prompt:
                    prompt = _new_prompt
                    _rewrote = True
                    log.warning(
                        f"[skill] #4186 prompt skill path realigned: "
                        f"'{_ref}' not readable, rewritten to "
                        f"'{_authoritative_root}' (skill '{_eff_name}') "
                        f"(route name != agent type)")
            if _rewrote and "[Skill Materialization Notice]" not in prompt:
                prompt += (
                    f"\n\n[Skill Materialization Notice] "
                    f"DEVOPS_SKILLS_DIR={_authoritative_root} "
                    f"(aligned): the skill path previously injected into this prompt "
                    f"did not match the actually materialized workspace directory; "
                    f"it has been rewritten to the readable path above. Read "
                    f"{_authoritative_root}/{_eff_name}/SKILL.md directly.")
            return prompt
        # 无可读 SKILL.md：显式 degraded + 回退路径（Spec 验收 3）
        _fallback_dir = _env_dir or skill_dir
        prompt += (
            f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={_fallback_dir} "
            f"(degraded): skill '{_skill_name}' SKILL.md is not readable under the "
            f"injected skill path or DEVOPS_SKILLS_DIR on this worker; the injected "
            f"path may point to a directory that was never materialized here. "
            f"Fetch the skill via `grape skills detail` or the platform skills API "
            f"before proceeding.")
        log.warning(f"[skill] #4186 no readable SKILL.md for '{_skill_name}' "
                    f"(skill_dir={skill_dir}, DEVOPS_SKILLS_DIR={_env_dir or 'unset'})")
        return prompt
    except Exception as _e:
        # QA review：异常分支不静默返回原 prompt——补显式 degraded 标注，
        # 避免 Agent 按可能不可读的注入路径取技能且无回退提示。
        log.warning(f"[skill] #4186 prompt skill path normalize failed: {_e}")
        try:
            _exc_dir = str((env or {}).get("DEVOPS_SKILLS_DIR") or "").strip() \
                or skill_dir
            if "[Skill Materialization Notice]" not in prompt:
                prompt += (
                    f"\n\n[Skill Materialization Notice] DEVOPS_SKILLS_DIR={_exc_dir} "
                    f"(degraded): prompt skill path normalization failed "
                    f"({_e}); the injected skill path may be unreadable. "
                    f"Fetch the skill via `grape skills detail` or the platform "
                    f"skills API before proceeding.")
        except Exception as _e2:
            log.warning(f"[skill] #4186 degraded note append failed: {_e2}")
        return prompt


def _repull_bound_skill(task: dict, skill_dir: str, tid: str = "",
                        engine_name: str = "") -> dict:
    """绑定技能未落地时按注册源重拉（Issue #6695，worker 侧取包通道）。

    只复用本次 claim 已下发的通道（预签名 URL / ``__obs_key__`` 服务端代拉 /
    注册目录），不新增取包路径；限速与失败归类在 ``repull_registered_skill``
    内收口。重拉轨迹一并落进任务 errors——换引擎或换 worker 之后，逐轮的
    尝试次数与结果仍需可反查。
    """
    from src.domains.runtime.engine.skill_materialize import (
        build_repull_fetch, repull_registered_skill, split_obs_reference)
    _name = (task.get("skill") or "").strip()
    _obs_url = str(task.get("skill_obs_url") or "")
    _obs_key = ""
    try:
        for _sn, _f in (json.loads(task.get("skill_files") or "{}") or {}).items():
            _body, _key = split_obs_reference(_f)
            if _key:
                _obs_key = _key
                break
    except Exception as _fe:
        log.warning(f"[skill] task {tid}: skill_files parse failed: {_fe}")
    _task_id = str(task.get("id") or tid or "")
    _path = str(task.get("skill_path") or "")
    if _path and os.path.isfile(_path):
        _path = os.path.dirname(_path)
    if _path and not os.path.isdir(_path):
        _path = ""

    _out = repull_registered_skill(
        skill_dir, _name, skill_id=int(task.get("skill_id") or 0),
        scope=str(task.get("skill_scope") or task.get("scope") or ""),
        fetch_zip=build_repull_fetch(
            zip_url=_obs_url, obs_key=_obs_key,
            fetch_url=lambda _u: _fetch_skill_zip(_u, task_id=_task_id),
            fetch_key=lambda _k: _fetch_skill_zip_by_key(_k, task_id=_task_id)),
        source_dir=_path, meta=task.get("_skill_materialize_meta") or {},
        stage="consistency_gate")
    try:
        from src.domains.runtime.engine.transient_retry import _append_task_error
        _append_task_error(_task_id, {
            "error_code": "SKILL_REPULL",
            "ts": _datetime.datetime.utcnow().isoformat(),
            "skill": _name,
            "skill_id": int(_out.get("skill_id") or 0),
            "scope": _out.get("scope") or "",
            "engine": engine_name or "",
            "source": _out.get("source") or "",
            "attempts": int(_out.get("attempts") or 0),
            "result": _out.get("status") or "",
            "cause": _out.get("cause") or "",
            "rate_limited": bool(_out.get("rate_limited")),
            "detail": (_out.get("detail") or "")[:200],
        })
    except Exception as _te:
        log.warning(f"[skill] task {tid}: repull trail write failed: {_te}")
    return _out


async def _skill_consistency_gate(client, tid: str, task: dict, skill_dir: str, _res,
                                  env: dict | None = None,
                                  engine_name: str = "") -> dict | None:
    try:
        from src.domains.runtime.engine.skill_materialize import (verify_skill_execution_consistency,
                                                   skill_mismatch_error,
                                                   apply_repull_verdict)
        from src.domains.runtime.engine.task_log_stream import build_skill_source_message
        # 双源互校：task["skill"]（绑定基准权威源）vs env GRAPE_BOUND_SKILL（下发镜像）
        _bound_task = (task.get("skill") or "").strip()
        _bound_env = ((env or {}).get("GRAPE_BOUND_SKILL") or "").strip()
        if _bound_task and _bound_env and _bound_task != _bound_env:
            _x_reason = (f"bound skill sources disagree: task.skill='{_bound_task}' "
                         f"but env GRAPE_BOUND_SKILL='{_bound_env}'; refusing execution "
                         f"to prevent wrong-skill run (Issue #887)")
            log.error(f"[skill] task {tid} refused to execute: {_x_reason}")
            try:
                await client.report_messages(tid, [build_skill_source_message(
                    _bound_task, _bound_env, "env_conflict",
                    ok=False, reason=_x_reason)])
            except Exception as _rme:
                log.warning(f"task {tid}: skill source log report failed: {_rme}")
            try:
                _res.dispose()
            except Exception:
                pass
            return {"_error": f"[skill_mismatch] {_x_reason}", "_started": False}
        if not _bound_task and _bound_env:
            task = dict(task)
            task["skill"] = _bound_env
        _extra_dirs: list[str] = []
        try:
            from src.domains.runtime.engine.os_adapter import engine_skill_dirs as _esd
            _extra_dirs = _esd(_backend_for_engine(engine_name))
        except Exception as _ede:
            log.warning(f"task {tid}: engine skill dirs resolve failed: {_ede}")
        _mm = task.get("_skill_materialize_meta") or {}
        # 一致性判定在「绑定未落盘」异常路径内含 time.sleep 有界等待（默认 3s，
        # GRAPE_SKILL_VERIFY_WAIT_SEC 上限 30s）；本协程跑在 worker 事件循环上，
        # 直接同步调用会让同循环任务的流式输出、心跳、日志整体停摆——等待交给线程。
        _sv = await asyncio.to_thread(
            verify_skill_execution_consistency,
            task.get("skill") or "", skill_dir, task.get("skill_fallback") or None,
            extra_scan_dirs=_extra_dirs,
            skill_origin=str((env or {}).get("GRAPE_SKILL_ORIGIN") or ""))
        try:
            await client.report_messages(tid, [build_skill_source_message(
                _sv.get("bound", ""), _sv.get("actual", ""), _sv.get("source", ""),
                ok=_sv.get("ok", True), reason=_sv.get("reason", ""),
                source_info=_mm.get("source") or None,
                drift=_mm.get("drift") or None)])
        except Exception as _rme:
            log.warning(f"task {tid}: skill source log report failed: {_rme}")
        if not _sv.get("ok"):
            # 自愈：绑定的技能没落在任务技能目录里 —— 最常见的原因不是"技能不存在"，
            # 而是这次的物化根本没发生（换过部署目录、换过执行用户、或源解析在服务端
            # 与引擎侧口径不一致）。此时引擎本地就能拿到官方源，直接再物化一次即可，
            # 没有必要让整条任务失败（2026-11-16 Issue #94 实证：租户 checkout 侧的 .grape/skills
            # 577 个文件齐备、resolve 成功，任务仍然报 not materialized）。
            _healed = False
            _b = (task.get("skill") or "").strip()
            if _b and skill_dir:
                try:
                    from src.kernel.config import resolve_official_skill_path as _rosp_h
                    from src.domains.runtime.engine.skill_materialize import (
                        materialize_skill_dir_atomic as _msda_h)
                    _src_h = _rosp_h(_b)
                    if _src_h and os.path.isfile(_src_h):
                        _hok, _hr = _msda_h(skill_dir, _b, os.path.dirname(_src_h))
                        if _hok:
                            log.warning(f"[skill] task {tid}: bound skill '{_b}' was not materialised; "
                                        f"self-healed from {_src_h} into {skill_dir}")
                            _healed = True
                        else:
                            log.warning(f"[skill] task {tid}: self-heal failed for '{_b}': {_hr}")
                except Exception as _he:  # noqa: BLE001
                    log.warning(f"[skill] task {tid}: self-heal attempt raised: {_he}")
            # Issue #6695：自愈 ②——官方源没有这个技能（repo/user 绑定的技能只在注册源
            # 里），上一步无从下手，按注册源重拉一次并原子物化。重拉失败按
            # 「注册源在、本轮没落地」归类成可重试派发错误：换引擎或换 worker 重派，
            # 新一轮 claim 会重新下发取包通道；绑定非法则维持 Issue #887 拒执行。
            _repull: dict = {}
            if not _healed and _b and skill_dir:
                _repull = await asyncio.to_thread(
                    _repull_bound_skill, task, skill_dir, tid, engine_name)
            if _healed or _repull.get("status") == "ok":
                # Issue #6862：自愈/重拉后重判定——来源以重物化后的事实为准，不让失败判定
                # （ok=False）留在任务日志与拒跑诊断里。retries 仍是首次判定的等待重探
                # 次数（自愈不是重探），不被重判覆盖。
                _wait_retries = int(_sv.get("retries") or 0)
                _sv = await asyncio.to_thread(
                    verify_skill_execution_consistency,
                    task.get("skill") or "", skill_dir, task.get("skill_fallback") or None,
                    extra_scan_dirs=_extra_dirs,
                    skill_origin=str((env or {}).get("GRAPE_SKILL_ORIGIN") or ""))
                _sv["source"] = "rematerialized"
                _sv["retries"] = _wait_retries
                log.warning(f"[skill] task {tid}: bound skill '{_b}' re-materialised "
                            f"(source={_repull.get('source') or 'official'}); consistency "
                            f"re-checked -> ok={_sv.get('ok')}")
                try:
                    await client.report_messages(tid, [build_skill_source_message(
                        _sv.get("bound", ""), _sv.get("actual", ""), _sv.get("source", ""),
                        ok=_sv.get("ok", True), reason=_sv.get("reason", ""),
                        source_info=_mm.get("source") or None,
                        drift=_mm.get("drift") or None)])
                except Exception as _rme2:
                    log.warning(f"task {tid}: skill source log report failed: {_rme2}")
            if not _sv.get("ok"):
                _err = skill_mismatch_error(apply_repull_verdict(_sv, _repull))
                log.error(f"[skill] task {tid} refused to execute: {_err}")
                try:
                    _res.dispose()
                except Exception:
                    pass
                return {"_error": _err, "_started": False}
    except Exception as _sve:
        log.warning(f"task {tid}: skill consistency verify failed (degraded pass): {_sve}")
    return None


# Issue #4203：每个 tid 的网络错误连续 flush 窗口计数（达到阈值即把批次落盘，
# 防止内存 batch 在 OOM SIGKILL 下丢失；成功送达即清零）
_msg_flush_retry_streak: dict[str, int] = {}


def _msg_flush_persist_after() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_WORKER_MSG_FLUSH_PERSIST_AFTER", "3")))
    except (TypeError, ValueError):
        return 3


def _persist_failed_batch(tid: str, batch: list) -> int:
    import time as _time
    entries = []
    try:
        from src.domains.runtime.engine.message_report import truncate_message, build_msg_entry_id
        _ts = _time.time()
        for i, m in enumerate(batch):
            entries.append({"kind": "messages", "task_id": build_msg_entry_id(tid, _ts, i),
                            "task": tid, "message": truncate_message(m)})
        persisted = _report_queue().add_many(entries)
    except Exception as e:
        log.warning(f"task {tid} report batch persist failed: {e}")
        return 0
    if persisted >= len(batch):
        log.info(f"task {tid} report batch persisted for replay: {persisted} message(s)")
        return persisted
    log.warning(f"task {tid} report batch persist incomplete: {persisted}/{len(batch)} "
                f"message(s) durable, keeping batch in memory")
    return persisted


def _enqueue_blocked_placeholder(tid: str, placeholder: dict) -> bool:
    """把 418 环境阻断占位入补报队列（不落被拦原文）。

    补报队列 add 落盘失败只返回 False；未真正入队即事实未落地，返回 False 让调用方
    保留下轮重投，绝不把「未送达」当「已处理」。占位本身不含原文，重放不会再触发 418。
    """
    import time as _time
    from src.domains.runtime.engine.message_report import build_msg_entry_id
    try:
        ok = _report_queue().add({
            "kind": "messages",
            "task_id": build_msg_entry_id(tid, _time.time(), 0),
            "task": tid,
            "message": placeholder,
        })
    except Exception as e:
        log.warning(f"task {tid} waf placeholder enqueue failed: {e}")
        return False
    if ok:
        log.info(f"task {tid} waf placeholder persisted for replay")
    return bool(ok)


async def _flush_report_batch(client, tid: str, batch: list) -> str:
    from src.domains.runtime.engine.client import ReportBatchError, WafBlockedError
    from src.domains.runtime.engine.message_report import (
        build_waf_blocked_placeholder,
        degrade_failed_batch,
    )
    global _msg_flush_retry_streak
    try:
        _resp = await client.report_messages(tid, batch)
    except ReportBatchError as e:
        # 4xx 批次级失败（413/400）：拆批重发 → 单条仍失败发占位 + 落补报队列。
        # 418（CloudWAF 内容拦截）由 degrade_failed_batch 走专用分支：不拆批、不发
        # dropped 占位、不入补报队列（Issue #6849）。
        try:
            _degrade = await degrade_failed_batch(
                lambda msgs: client.report_messages(tid, msgs), tid, batch, e,
                enqueue=_report_queue().add)
            # 418 占位两次都没送达且未能入补报队列：事实未落地，不能按 "ok" 清批。
            # 保留的是 minimal 占位（不含被拦原文），不是原批次——原文重放必再次 418。
            if _degrade.get("retry"):
                _ph = _degrade.get("placeholder")
                if _ph and _enqueue_blocked_placeholder(tid, _ph):
                    return "ok"
                _msg_flush_retry_streak[tid] = _msg_flush_retry_streak.get(tid, 0) + 1
                return "retry"
        except CredentialRevokedError:
            _msg_flush_retry_streak.pop(tid, None)
            raise
        except Exception as _de:
            # QA 复审修复（Spec #3）：降级链路自身抛错时绝不能仍返回 "ok"
            # 静默清空 batch（原缺陷换入口复现）。兜底：批量落本地持久化补报队列
            # （截断防 413），由 _report_replay_loop 后续重放；落盘不全才返回
            # "retry" 保留 batch 下个窗口重试——两条路径都不丢消息。
            log.warning(f"task {tid} report degrade failed: {_de}")
            if isinstance(e, WafBlockedError):
                # 418 原文不得落补报队列：只入队不含原文的最小占位。
                if _enqueue_blocked_placeholder(
                        tid, build_waf_blocked_placeholder(batch, e, minimal=True)):
                    return "ok"
            elif await asyncio.to_thread(_persist_failed_batch, tid, batch) >= len(batch):
                return "ok"
            _msg_flush_retry_streak[tid] = _msg_flush_retry_streak.get(tid, 0) + 1
            return "retry"
        _msg_flush_retry_streak.pop(tid, None)
        return "ok"
    except CredentialRevokedError:
        _msg_flush_retry_streak.pop(tid, None)
        raise
    if _resp is None:
        _msg_flush_retry_streak.pop(tid, None)
        return "terminal"
    if isinstance(_resp, dict) and _resp.get("status") == "ok":
        _seq_end = _resp.get("seq_end")
        if _seq_end is not None:
            log.info(f"task {tid} messages acknowledged: count={len(batch)} "
                     f"seq_range={_resp.get('seq_start')}..{_seq_end}")
        _msg_flush_retry_streak.pop(tid, None)
        return "ok"
    # 网络错误（{}）：连续 N 个窗口仍失败 → 落盘后清空（Issue #4203：内存 batch
    # 在 SIGKILL 下必丢，持久化后交由补报重放循环续投）；未达阈值保留 batch 下个
    # 窗口重试（不清空，防止静默丢失）。
    _streak = _msg_flush_retry_streak.get(tid, 0) + 1
    _persist_after = _msg_flush_persist_after()
    if _streak >= _persist_after:
        # 批量落盘放线程池：add_many 只重写一次 jsonl，但仍不能占用事件循环
        # （心跳/摘流恰好在这个网络故障窗口里最需要响应）。
        if await asyncio.to_thread(_persist_failed_batch, tid, batch) >= len(batch):
            _msg_flush_retry_streak.pop(tid, None)
            return "ok"
        # 落盘未成功：保留 batch 下个窗口继续重试，不清空、不谎报 ok
        _msg_flush_retry_streak[tid] = _streak
        return "retry"
    _msg_flush_retry_streak[tid] = _streak
    log.warning(f"task {tid} report batch network error (streak={_streak}/"
                f"{_persist_after}), keeping batch for retry")
    return "retry"


def _abort_task_terminal(task, engine_name, env, res, started: bool, reason: str) -> dict:
    tid = task.get("id", "")
    log.warning(f"task {tid} report_messages returned None (task terminated?), aborting: {reason}")
    record_task_term_cause(tid, "user_cancel", f"server terminal (410), {reason}")
    _kill_stale_engine(task, _backend_for_engine(engine_name))
    res.dispose()
    _cleanup_task_workdir(task, env)
    return {"_error": f"task terminated by server (aborted {reason})", "_started": started}


def _task_span(task: dict, engine_name: str = ""):
    try:
        from opentelemetry import trace as _otel_trace
        _tracer = _otel_trace.get_tracer("grape.agent")
        return _tracer.start_as_current_span(
            f"agent.task.{task.get('agent_type') or 'unknown'}",
            attributes={
                "grape.repo_key": str(task.get("repo_key") or ""),
                "grape.issue_id": str(task.get("issue_id") or ""),
                "grape.event_seq": str(task.get("event_seq") or ""),
                "grape.task_id": str(task.get("id") or ""),
                "grape.engine": engine_name or "",
            },
        )
    except Exception:
        import contextlib
        return contextlib.nullcontext()


async def _execute_task(client, task, engine_name: str = ""):
    """执行单个任务的外层包装：把 repo / issue / seq 绑进日志上下文。

    绑定后，任务执行期间的所有日志行都会带上 repo_key / issue_id / seq 三个字段，
    Grafana(Loki) 可以直接按仓库名、Issue 号或事件 seq 过滤排障。

    Issue #6492：task_id / runtime_id 一并绑定——worker 侧 WARNING/ERROR 行经
    _WorkerLogHandler → 心跳 log_lines 落 obs_log 时逐行带出归属键，`obs logs
    --task_id` 下钻不再恒空。runtime_id 取 task 行值（claim 响应携带）。
    """
    _seq = task.get("event_seq")
    try:
        _rid = int(task.get("runtime_id") or 0)
    except (TypeError, ValueError):
        _rid = 0
    with log_context(
        repo_key=task.get("repo_key") or "",
        issue_id=task.get("issue_id") or "",
        seq="" if _seq is None else _seq,
        user_id=task.get("user_id") if task.get("user_id") is not None else None,
        task_id=task.get("id") or "",
        runtime_id=_rid,
    ):
        with _task_span(task, engine_name):
            return await _execute_task_impl(client, task, engine_name)


def platform_card_block_result(tid: str, repo_key: str, exc) -> dict:
    code = getattr(exc, "code", "platform_not_registered")
    log.error(f"task {tid} blocked by platform card: code={code} "
              f"repo_key={repo_key or ''} err={exc}")
    return {"_error": f"{code}: {exc}", "_started": False}


def credential_block_result(tid: str, repo_key: str, token_result=None,
                            failure_scene=None) -> "dict | None":
    from src.domains.runtime.engine import repogit

    reason = repogit.worktree_credential_error(repo_key, token_result=token_result,
                                               failure_scene=failure_scene)
    if not reason:
        return None
    log.error(f"task {tid} blocked by credential: {reason} repo_key={repo_key or ''}")
    return {"_error": reason, "_started": False}


def worktree_block_result(tid: str, repo_key: str, issue_num=None,
                          agent_type: str = "") -> "dict | None":
    from src.domains.runtime.engine import repogit
    from src.kernel.token_resolver import resolve_exec_token

    # Issue #3923 审查 Optional：一次阻断只解析一次凭据链，结果下传给
    # 凭据归因与错误面（原实现会重复解析 3 次，失败路径成本被放大）。
    token_result = resolve_exec_token(repo_key)
    # Issue #3923 复审 Required：**先读现场、再问凭据**。空仓断言只在没有
    # repo_base 阶段现场时成立（fetch/init 失败会让本地 0 refs，此时空仓是
    # 失败的后果，不是原因）；否则 401/网络原文会被 empty_repo 抹掉。
    scene = repogit.worktree_last_failure(repo_key, issue_num=issue_num,
                                          agent_type=agent_type)
    # 凭据归因成立（确实无凭据/空仓）→ 沿用既有阻断语义与文案
    cred = credential_block_result(tid, repo_key, token_result=token_result,
                                   failure_scene=scene)
    if cred:
        return cred
    reason = repogit.worktree_failure_error(repo_key, issue_num=issue_num,
                                            agent_type=agent_type,
                                            token_result=token_result,
                                            failure_scene=scene)
    if not reason:
        return None
    log.error(f"task {tid} blocked by worktree failure: {reason} repo_key={repo_key or ''}")
    return {"_error": reason, "_started": False}


def _backfill_task_event_type(task: dict) -> bool:
    """Issue #5030：worker 读侧兜底——任务行 event_type 为空时按 event_seq 回查 events。

    远端 worker 只读 `task.event_type`（local_claimer 才有 `_rebuild_evt_from_task`
    的重建逻辑），历史直派任务行恒为空 → 注入 `DEVOPS_EVENT_TYPE=""` → #2395 契约
    校验判缺失，任务在降级环境下执行；`event_type == "chat"` 的用户身份判定也跟着失真。

    回填写进本次任务的工作副本（``task["event_type"]``），日志标注 seq → 回填值，
    供排查存量任务。回填失败（events 行已清理 / 查询异常）只记日志，不阻断执行。

    Returns:
        True = 本次发生了回填。
    """
    if (task.get("event_type") or "").strip():
        return False
    seq = task.get("event_seq") or 0
    if not seq:
        return False
    from src.domains.runtime.event_store import resolve_event_type_for_seq
    value, hit = resolve_event_type_for_seq(
        seq, context=f"task {task.get('id') or ''}: event_type backfill")
    if not hit:
        log.info(f"task {task.get('id') or ''}: event_type empty and events seq={seq} has "
                 f"no event_type; keep empty (degraded env)")
        return False
    task["event_type"] = value
    log.info(f"task {task.get('id') or ''}: event_type backfilled from events seq={seq} "
             f"-> {value} (was empty)")
    return True


async def _execute_task_impl(client, task, engine_name: str = ""):
    import os as _os
    tid = task.get("id", "")
    # Issue #5030：读侧兜底——任务行 event_type 为空时按 event_seq 回填 events.event_type，
    # 必须在 chat 身份判定与 stream_runtime 注入之前（否则空值一路传导成契约缺失）。
    try:
        _backfill_task_event_type(task)
    except Exception as _bf_e:  # noqa: BLE001 - 回填是补偿逻辑，绝不影响主执行链路
        log.warning(f"task {tid}: event_type backfill skipped: {_bf_e}")
    # Issue #3752：cwd 一律由任务目标仓派生，**不得**回退到 worker 自身进程 cwd
    # （旧实现 `task.get("cwd") or os.getcwd()` 在任务行 cwd 缺失时落到 worker 检出目录
    #  → coding 会话在 foreign repo 上跑 git，凭据注入 403 repo scope mismatch）。
    from src.domains.runtime.engine import repogit as _repogit_cwd
    cwd, _cwd_src = _repogit_cwd.resolve_task_cwd(
        task.get("repo_key") or "", task.get("agent_type") or "",
        task.get("issue_id") or "", task.get("cwd") or "", remap=_remap_cwd)
    if _cwd_src != "task":
        log.warning(f"task {tid}: cwd derived from {_cwd_src} "
                    f"(repo={(task.get('repo_key') or '') or '-'}) -> {cwd}")
    task["cwd"] = cwd
    _engine_tag = f"|engine:{engine_name}" if engine_name else ""

    # MR-2（2026-11-05）：任务执行 span——从任务行 trace_context 恢复 enqueue 的 trace
    # （同一 trace 的子段，A→C→worker 全链串联）；OTel 未启用/坏数据 → 跳过零影响。
    # span 存 task["__exec_span__"]，由外层调用的 finally 收口（覆盖超时/重试路径）。
    _exec_span = None
    try:
        from src.kernel.otel import start_task_span
        _exec_span, _ = start_task_span(f"task {tid} execute {engine_name or ''}", {
            "task_id": tid, "engine": engine_name, "agent_type": task.get("agent_type", ""),
            "skill": task.get("skill", ""), "repo_key": task.get("repo_key", ""),
            "attempts": task.get("attempts", 0),
        }, trace_context=task.get("trace_context") or "")
        if _exec_span is not None:
            task["__exec_span__"] = _exec_span
    except Exception:
        _exec_span = None

    # LLM 用量采集（可观测性）：必须在引擎启动前记基线——hermes 的账本是累计值、
    # hwcloud 日志是 append-only，两者都要靠基线才能算出"本次任务"的增量。
    # 用本地 cwd（与各引擎 ACP 隔离目录的 cwd-hash 算法同源），失败静默降级。
    # （2026-10-21 恢复：fbc499c4a 重构 #378 看门狗时误删本块，导致 worker 侧
    #   用量上报断流——snake-game01 一仓 9 任务仅 1 条记录的根因，见 issue 记录。）
    from src.domains.runtime.engine.usage_collect import UsageCollector
    _usage_col = UsageCollector(_backend_for_engine(engine_name), cwd=cwd)
    try:
        _usage_col.start()
    except Exception as _ue:
        log.warning(f"usage collector start failed task={tid}: {_ue}")

    from src.domains.runtime.engine.resource_stack import TaskResourceStack
    _res = TaskResourceStack(task_id=tid, cwd=cwd)
    # Issue #516 M2：进度快照——流式事件周期性原子落盘；超时被杀前留有可用快照，
    # 自动重试时加载注入续跑上下文（见下方 resume 段）。成功/异常路径随 dispose 清理。
    from src.domains.runtime.engine.checkpoint import TaskCheckpoint
    _ckpt = TaskCheckpoint(tid, attempt=task.get("attempts") or 0)
    # Issue #5165：快照携带可续跑工作快照（worktree diff / todo / 最后步骤），
    # 超时收尾 result 与重试续跑上下文共用同一份 progress_snapshot。
    # 复审：计数由流式事件实时累计（executor 的 step_start/tool_use），不再写死 0；
    # 读取走 TaskCheckpoint 公共访问器，不再耦合 ``_ckpt._events`` 私有属性。
    _progress_counts = {"step": 0, "tool": 0}
    try:
        from src.domains.runtime.engine.timeout_policy import build_progress_snapshot

        def _progress_provider(_ckpt=_ckpt, _cwd=cwd, _counts=_progress_counts):
            return build_progress_snapshot(
                _cwd, _ckpt.recent_text(), _counts["step"], _counts["tool"],
                attempt=_ckpt.attempt)

        _ckpt.set_snapshot_provider(_progress_provider)
    except Exception as _spe:
        log.warning(f"task {tid}: progress snapshot provider skipped: {_spe}")
    _res.track_checkpoint(_ckpt)
    for pat in [
        "/tmp/tf-deploy-*", "/tmp/tf-sys-xhy*", "/tmp/blog-build-*",
        "/tmp/blog-deploy*", "/tmp/blog-gen*", "/tmp/blog-publish-*",
        "/tmp/blog-sys-*.tar.gz", "/tmp/ptmpl_*", "/tmp/tf-state-backup.json",
        "/tmp/inventory_state.json", "/tmp/inventory*.json", "/tmp/.*.so",
        "/tmp/hermes-acp-*", "/tmp/hermes-iso-*", "/tmp/hermes-results",
        "/tmp/hermes-sandbox-*", "/tmp/hermes-snap-*", "/tmp/tirith-install-*",
        # issue #238: hermes-iso-* 已迁移到 ~/.cache；hermes-acp-homes 是持久化目录不清理
        os.path.expanduser("~/.cache/hermes-iso-*"),
    ]:
        _res.track_tmp_pattern(pat)

    try:
        _os.makedirs(cwd, exist_ok=True)
    except Exception:
        pass

    from src.domains.runtime.engine.dependency_check import validate_task_dependencies, DependencyError
    try:
        validate_task_dependencies(task, engine_name)
    except DependencyError as _de:
        _res.dispose()
        return {"_error": str(_de), "_started": False}

    from src.domains.runtime.engine.context_compaction import should_compact, compact_messages

    env = {}
    _fresh_env = {}
    _claim_env_extra_error = str(task.get("env_extra_error") or "")
    _env_snapshot_present = bool(task.get("env_extra")) or bool(_claim_env_extra_error)
    _snapshot_ok = False
    _snapshot_status = ""
    _ee_plain = {}
    _env_extra_included = False
    try:
        _get_extra = getattr(client, "get_task_env_with_extra", None)
        if _get_extra is not None:
            _fresh_env, _env_extra_included, _ee_plain = await _get_extra(tid)
        else:  # 兼容只实现旧 get_task_env 的调用方/测试 stub
            _fresh_env, _env_extra_included, _ee_plain = await client.get_task_env(tid), False, {}
        _fresh_env = _fresh_env or {}
        _ee_plain = _ee_plain if isinstance(_ee_plain, dict) else {}
        if _fresh_env:
            env.update(_fresh_env)
    except Exception:
        _fresh_env, _env_extra_included, _ee_plain = {}, False, {}
    from src.domains.runtime.engine.env_extra_security import use_api_env_snapshot
    _api_snap, _use_api_snap = use_api_env_snapshot(_env_extra_included, _ee_plain)
    if _use_api_snap:
        # 新服务端已在 /env 里给明文 env 快照（空 dict 也是合法快照）：worker 不再本地解。
        _snap = dict(_api_snap)
        _snap.update(env)   # /env 的新鲜值优先，与旧顺序一致
        env = _snap
        # 下游（sandbox_context / deploy_evidence 等）读 task["env_extra"]：
        # 换成明文 dict（它们的 decrypt_env_extra 收到 dict 会直接返回），不再需要密钥。
        task["env_extra"] = dict(_api_snap)
        task.pop("env_extra_error", None)  # /env 已给可用快照，claim 期错误不再适用
        _snapshot_ok = True
    elif _env_snapshot_present:
        if _claim_env_extra_error and not task.get("env_extra"):
            # claim 出口已把不可解的信封压成 env_extra={}；拿空值本地解密会被判成
            # 合法空快照，跳过显式失败守卫，所以这里直接按 claim 失败处理。
            _snapshot_status = f"claim:{_claim_env_extra_error}"
        else:
            # 旧服务端没有 env_extra_plain：仍本地解兜底（这条路径才需要 credential key）。
            # 必须用 with_status 版本：decrypt_env_extra 会吞异常返回 {}，无法判定失败。
            try:
                from src.domains.runtime.engine.env_extra_security import resolve_env_extra_snapshot
                _local_env, _local_ok, _snapshot_status = resolve_env_extra_snapshot(
                    task.get("env_extra"), task_id=str(task.get("id") or tid),
                    credential_id=task.get("credential_id"))
                if _local_ok:
                    _local_env.update(env)
                    env = _local_env
                    _snapshot_ok = True
            except Exception as _se:
                _snapshot_status = f"resolve_error:{type(_se).__name__}"
    if _env_snapshot_present and not _snapshot_ok:
        # 新 worker 不再必然持有 credential key：/env 没给 env_extra_plain，且本地
        # 解不了或 claim 出口已解密失败时，不能带着空 env 继续跑（症状会是
        # workspace baseline mismatch 之类难查的失败），必须显式失败。
        try:
            _res.dispose()
        except Exception:
            pass
        _why = (f"claim 出口解密失败（env_extra_error={_claim_env_extra_error}）"
                if _claim_env_extra_error else "本地解密失败")
        _msg = (f"任务 env 无法获取：/env 未返回可用的 env_extra_plain，且{_why}"
                f"（status={_snapshot_status or 'unknown'}）。"
                f"请升级服务端到返回 env_extra_plain 的版本，或检查 claim/worker 侧凭据密钥"
                f"（credential_keys）；task={tid}")
        log.error(_msg)
        return {"_error": _msg, "_started": False}
    # Issue #4479：任务 env 快照不得携带 PYTHONHOME/PYTHONPATH——子进程里的 grape 会按
    # 外部 PYTHONHOME 加载异版本标准库，启动即 SRE module mismatch（早于 CLI 用户代码）。
    # 进程级净化见 _start_cli_env_check；此处防 env_extra 显式下发污染变量。
    try:
        from src.domains.runtime.engine.cli_env_guard import sanitize_task_env as _sanitize_task_env
        _sanitize_task_env(env)
    except Exception as e:
        log.warning(f"task {tid} python env sanitize skipped: {e}")
    # Issue #378: 按 agent_type 注入差异化静默超时 env（coding/qa=1200s，其余默认 300s）。
    # setdefault 语义：上层 env_extra / fresh_env 已显式设置（手动调参）时不覆盖。
    # 注入到局部 env dict（并发安全，不写 os.environ 避免 async 交错竞态，见 L1774 注释），
    # 经 env_extra → stream_agent env.update(env_extra) → 各 backend 读 env 生效。
    # Issue #5165：超时/心跳策略单一来源（timeout_policy）优先——先解析再注入，
    # 档位倍率（standard 1x / long 2x / xlong 3x / max 4x）真实驱动 worker 静默窗口
    # 与任务超时；worker(executor)/ACP 全局超时/scheduler 读同一口径。
    # setdefault 不覆盖 env_extra 显式手动调参（任务级 env 最高优先，且不乘档位）。
    # Issue #5165（QA 复审 S1）：以 os.environ 为底叠加任务 env 解析——否则部署级
    # RUNTIME_TASK_TIMEOUT/AGENT_SILENT_WINDOW 在注入路径被忽略，看门狗（读
    # os.environ）与实际注入值同任务两套值。注入逻辑抽到 timeout_policy 单一实现，
    # 避免 agent.py / cloud_worker.py 双写漂移（QA 五轮 S2）。
    try:
        from src.domains.runtime.engine import timeout_policy as _tp
        _policy = _tp.apply_policy_env(env, task=task)
    except Exception as _pe:
        _policy = None
        log.warning(f"task {tid}: timeout policy inject skipped: {_pe}")
    if _policy is None:
        # 策略解析失败时的旧链路兜底（不应发生；保留差异化静默超时）。
        _ag_silent = _AGENT_SILENT_TIMEOUTS.get((task.get("agent_type") or "").lower())
        if _ag_silent:
            env.setdefault("AGENT_SILENT_WINDOW", str(_ag_silent))
            env.setdefault("HERMES_SILENT_TIMEOUT", str(_ag_silent))
            env.setdefault("RUNTIME_TOOL_SILENT_TIMEOUT", str(_ag_silent))
    # 本机 worker 修正对外服务地址：任务入队时 plugin 广播 runtime_id=0，server_url 被写成
    # 公网 server_base_url（如 http://123.249.19.227）。本机 worker 抢到任务后，agent 内部
    # A2A/tasks 等调用若走公网会 NAT 回环不通（超时）；必须覆盖为 localhost 直连。
    # 远程 worker 的 RUNTIME_SERVER_URL 是公网，不受影响（保持原 server_url）。
    _rts = os.environ.get("RUNTIME_SERVER_URL", "") or ""
    _is_local_worker = ("localhost" in _rts) or ("127.0.0.1" in _rts) or _rts.startswith("127.")
    _local_base = ""
    _old_server_url = task.get("server_url") or ""
    # 业务基址若是回环，即便回连基址一样也要进覆盖分支：这是两个不同的键，
    # 任务行 server_url 已是本 worker 地址 ≠ 沙箱里 GRAPE_SERVER_URL 可用。
    _business_loop = (("127.0.0.1" in (env.get("GRAPE_SERVER_URL") or ""))
                      or ("localhost" in (env.get("GRAPE_SERVER_URL") or "")))
    if _is_local_worker or _business_loop or _worker_server_url_reachable(_rts, _old_server_url):
        # 判定改为实测可达（2026-10-12 seq#552 复盘）：本地 worker 或内网 worker
        # （RUNTIME_SERVER_URL 直连可达，如内网 worker 直连主控内网地址 3ms）
        # 都覆盖为本 worker 直连地址；远程公网 worker（内网不可达）保持原
        # server_url（公网 base）。旧逻辑只认 localhost/127.*，内网 worker 的
        # A2A 走 meta.server_base_url 公网地址 NAT 回环不通 → a2a 调用反复超时
        # （实测：内网直连 200/3ms，公网地址 NAT 回环三次 5s 超时全挂）。
        _local_base = _rts.rstrip("/") if _rts else "http://127.0.0.1:3000"
        # 端口拼接规则（2026-10-15 修复）：https:// 走标准 443，绝不补端口——老规则"无端口
        # 一律补 :3000"是 devops-bot 直连 3000 时代的遗产，会把 https://www.grapedev.cn 拼成
        # www.grapedev.cn:3000（0005 liufei worker 实测 8 次错误覆盖，2 任务失败）。
        # 仅 http:// 且明确是本机（127.0.0.1/localhost）才补 3000；http:// 内网 IP 不动
        # （非 3000 端口的服务端地址本就带端口进 RUNTIME_SERVER_URL）。
        if _local_base.startswith("https://"):
            pass
        elif _local_base.startswith("http://") and (
            "localhost" in _local_base or _local_base.split("://", 1)[1].startswith(("127.", "localhost"))
        ):
            if ":" not in _local_base.split("://", 1)[1]:
                _local_base = _local_base + ":3000"
        # 其他（http:// 内网域名/IP 无端口）：保持原样，不猜端口
        # Issue #1577：本机/内网 worker 覆盖 worker runtime 基址（RUNTIME_SERVER_URL /
        # task.server_url，A2A/tasks 直连用）；双地址部署保留显式业务 API 基址
        # GRAPE_SERVER_URL，单地址部署仍覆盖为本机直连（改造前等价，避免 NAT 回环不通）。
        _apply_local_worker_base_override(env, task, _local_base)
        log.info(f"local worker: override RUNTIME_SERVER_URL/server_url -> {_local_base}")
    # Issue #1858：执行前三面基址前置校验——缺失即显式告警（禁止静默回退 localhost），
    # 提示服务端派发/worker env 重拉注入，便于 runbook 前置检查定位。
    _missing_svc_bases = [k for k in ("GRAPE_VCS_BASE_URL", "GRAPE_ISSUE_BASE_URL",
                                      "GRAPE_A2A_BASE_URL") if not (env.get(k) or "").strip()]
    if _missing_svc_bases:
        log.warning(
            "task %s missing service base env: %s; server dispatch should inject "
            "GRAPE_VCS_BASE_URL / GRAPE_ISSUE_BASE_URL / GRAPE_A2A_BASE_URL "
            "(worker env refresh covers historical snapshots)", tid, ",".join(_missing_svc_bases))
    # git worktree 前置（coding/qa/sre，X 工作模型）：必须先建 worktree 再落地技能，
    # 否则 cwd 被 .skills 物化占住（目录存在但无 .git）会导致 `git worktree add` 报
    # "already exists"，coding agent 拿不到 git 基线后自行在项目根外建 worktree → 权限卡死。
    # 见 coding-worktree-skill-collision.md §4.1（方案 A）。
    # P2（vcs-env-token-boundary-audit）：不再把 GIT_ASKPASS 注入 agent env——git 操作走 `grape git`。
    # Issue #2514：基线分叉/不可达 → WorkspaceBaselineError 在此显式阻断（不静默复用错基线），
    # 返回 _error 由 _wrap 上报 failed，任务**不进入** Agent 执行。
    from src.domains.runtime.engine.repogit import WorkspaceBaselineError as _WsBaselineError
    from src.domains.runtime.vcs.platform_card import PlatformCardMissingError as _PlatformCardMissing
    from src.domains.runtime.engine import repogit
    _wt_repo_key = task.get("repo_key") or ""
    _wt_agent = task.get("agent_type") or ""
    _wt_wanted = False
    _wt = ""
    _ws_identity: dict = {}
    _num = 0
    # Issue #4423：worker 建树段与 direct 路径同口径——inspector（qa）必须传交付上下文，
    # 否则只补 env 仍是半截（delivery_info 永远为空 → sha 恒空 → 门禁恒 degraded）。
    _is_inspector = False
    _delivery_info: dict = {}
    try:
        _num = repogit.issue_num_from(task.get("issue_id") or "")
        # Issue #3752：建树只按「git agent + Issue 号」判定，**不再**依赖
        # `issue_session_id`。旧门禁下，会话 id 缺失的派发（跨仓/历史任务行）直接跳过
        # 建树 → 目标仓永远没有 feat/issue-<N> worktree，coding 只能在外仓/只读形态下游走。
        _wt_wanted = bool(repogit.is_git_agent(task.get("agent_type") or "") and _num)
        if _wt_wanted:
            _wb = env.get("GRAPE_WORK_BRANCH", "")
            _is_inspector = repogit.is_inspector_agent(_wt_agent)
            _delivery_ctx = bool(_is_inspector or _wt_agent == "coding")
            _wt = repogit.ensure_issue_worktree(
                task.get("repo_key") or "", task.get("agent_type") or "",
                _num, token=_get_task_token(task),
                work_branch=_wb, task_id=tid,
                pr_number=env.get("PR_NUMBER", ""),
                strict_override=env.get("GRAPE_WORKSPACE_STRICT"),
                delivery_branch=f"feat/issue-{_num}" if _is_inspector else "",
                delivery_info=_delivery_info if _delivery_ctx else None,
                delivery_sha=(env.get("GRAPE_REVIEW_HEAD_SHA") or "").strip()
if (_delivery_ctx or env.get("PR_NUMBER")) else "",
                delivery_ref=(env.get("GRAPE_REVIEW_HEAD_REF") or "").strip()
                if (_delivery_ctx or env.get("PR_NUMBER")) else "",
                author_pr_head=bool(_wt_agent == "coding" and env.get("PR_NUMBER", "")),
                no_progress_task={"repo_key": task.get("repo_key") or "",
                                  "skill": task.get("skill") or "",
                                  "env_extra": env},
                event_seq=task.get("event_seq"))
            # Issue #3752：建树成功后会话 cwd 收敛到该 worktree——后续 .skills/
            # .project-info 物化、git 操作与 GRAPE_GIT_DIR 必须同源，否则「工作区建好了、
            # 会话却还在别的目录」会再次复现本单现场。
            if _wt and os.path.abspath(_wt) != os.path.abspath(cwd):
                log.warning(f"task {tid}: rebind session cwd to issue worktree "
                            f"{cwd} -> {_wt} (repo={_wt_repo_key or '-'})")
                cwd = _wt
                task["cwd"] = cwd
                for _obj in (_res, _usage_col):
                    try:
                        _obj.cwd = cwd
                    except Exception:
                        pass
            if _wt:
                try:
                    _ag = repogit.ensure_agents_md_present(
                        cwd, source_dirs=(repogit.repo_base_dir(_wt_repo_key),),
                        token=_get_task_token(task))
                    if _ag.get("restored"):
                        log.info(f"task {tid}: restored AGENTS.md at claim/execution side "
                                 f"(source={_ag.get('source') or '-'})")
                    elif _ag.get("base_has") and not _ag.get("present"):
                        log.warning(f"task {tid}: AGENTS.md missing and restore failed: "
                                    f"{_ag.get('detail') or '-'}")
                except Exception as _ag_e:
                    log.warning(f"task {tid}: AGENTS.md claim-side repair failed: {_ag_e}")
            # Issue #5241：把 worktree 落盘的 PR head 元数据补进任务 env（payload 未带
            # head sha、仅 A2A 给 pr_number 时由建树层从 pulls get 解析），供 Agent
            # Step 0 校验本地 HEAD；不覆盖派发侧已注入的权威值。
            if _wt and _num:
                try:
                    _prh = repogit.read_workspace_pr_head(_wt)
                    if _prh.get("sha"):
                        env.setdefault("GRAPE_PR_HEAD_SHA", _prh["sha"])
                        env.setdefault("GRAPE_PR_HEAD_REF", _prh["ref"])
                        env.setdefault("GRAPE_REVIEW_HEAD_SHA", _prh["sha"])
                        env.setdefault("GRAPE_REVIEW_HEAD_REF", _prh["ref"])
                    if _prh.get("head_check"):
                        env.setdefault("GRAPE_PR_HEAD_ALIGNED",
                                       "1" if _prh["head_check"] == "verified" else "0")
                    if _prh.get("hint"):
                        env.setdefault("GRAPE_PR_HEAD_HINT", _prh["hint"])
                except Exception as _prh_e:
                    log.debug(f"task {tid}: pr head env inject failed: {_prh_e}")
            if _wt:
                try:
                    _ws_identity = repogit.read_workspace_identity(_wt)
                    if not _ws_identity:
                        log.warning(f"task {tid}: workspace identity marker missing at {_wt}")
                except Exception as _wi_e:
                    log.warning(f"task {tid}: workspace identity read failed: {_wi_e}")
            # Issue #3713：建树没成且凭据侧不可用 → 把 stage 带进 task errors 并阻断，
            # 不再放任 agent 以「git 元数据只读」自述降级、零交付仍 completed。
            if not _wt:
                # Issue #3923：凭据归因**成立**才报凭据；worker 上归因不可用（端口未绑）
                # 时透传 git 原文与失败阶段，不再默认落 credential_not_configured。
                _blocked = worktree_block_result(
                    tid, task.get("repo_key") or "", issue_num=_num,
                    agent_type=task.get("agent_type") or "")
                if _blocked:
                    _res.dispose()
                    return _blocked
                # Issue #3482（C）：关闭 fail-open——需要工作区却没建起来 = 错误，
                # 不得让任务以「只读会话」跑完再 completed（缺交付物却无报错）。
                # （合并注：#3713 凭据侧不可用已在上面临断，此处为非凭据失败的兜底阻断。）
                # Issue #4353/#5006：真冲突 → WORKSPACE_WORKTREE_CONFLICT；repo_base
                # 网络/超时失败 → GIT_FETCH_TIMEOUT/GIT_FETCH_NETWORK，二者可区分。
                _wt_code = repogit.worktree_failure_code(
                    task.get("repo_key") or "", issue_num=_num,
                    agent_type=task.get("agent_type") or "")
                _wt_msg = (f"[workspace_unavailable] Issue #{_num} "
                           f"{task.get('agent_type') or ''} 工作区不可用：git worktree 创建失败；"
                           f"任务置 failed，不以只读 completed 收尾")
                if _wt_code:
                    _wt_msg += f"；error_code={_wt_code}"
                log.error(f"task {tid} {_wt_msg}")
                _res.dispose()
                return {"_error": _wt_msg, "_error_code": _wt_code or "",
                        "_started": False}
            # Issue #6158：认领/建树成功后写入任务提交绑定（workspace_id + task_sha +
            # head_ref/base_ref），供 tasks current 自省与 commit-binding 权威读回。
            # 写入失败不回滚任务（绑定可由控制端重试补写），但必须留可取证告警。
            try:
                from src.domains.runtime.engine.commit_binding import (
                    record_commit_binding_from_workspace,
                )
                record_commit_binding_from_workspace(
                    task_id=tid,
                    repo_key=task.get("repo_key") or "",
                    workspace_dir=_wt,
                    base_ref=_wb,
                    token=_get_task_token(task),
                    expected_old_sha=None)
            except Exception as _cb_e:
                log.warning(f"task {tid}: record commit binding failed: {_cb_e}")
            # Issue #4423：inspector 建树成功后装配交付环境四键——与 direct 路径 import 的
            # 是同一函数对象（repogit._build_qa_delivery_env），四键口径因此不可能分叉。
            if _is_inspector:
                try:
                    env.update(_build_qa_delivery_env(
                        env, task.get("repo_key") or "", _num, _wt,
                        token=_get_task_token(task), delivery_info=_delivery_info,
                        task_id=tid))
                except Exception as e:
                    # 装配失败 = 交付环境缺失（编译期/契约缺陷），定级 ERROR + 结构化指标，
                    # 不再只留一条 WARNING 在日志里长期漂移。
                    log.error(f"task {tid} build QA delivery env failed: {e} "
                              f"(metric={QA_DELIVERY_ENV_BUILD_FAILED_METRIC}, "
                              f"issue=#{_num}, agent={_wt_agent})")
                    record_qa_delivery_env_build_failed(_wt_agent)
                # Issue #5981：执行时锚点漂移已刷新工作区 → 同步 env 锚点到 live head。
                from src.domains.runtime.engine.review_anchor import sync_env_anchor_logged
                sync_env_anchor_logged(env, _delivery_info,
                                       log_prefix=f"task {tid} issue=#{_num} ")
    except _WsBaselineError as _wb_err:
        log.error(f"task {tid} blocked by workspace baseline guard: {_wb_err} "
                  f"fields={_wb_err.to_dict()}")
        # Issue #5981：锚点漂移兜底——无法对齐执行时 pulls head 时回帖双 sha（不产出 finding）。
        from src.domains.runtime.engine.review_anchor import post_fallback_for_exception
        post_fallback_for_exception(
            _wb_err, _wt_repo_key, pr_number=env.get("PR_NUMBER", ""),
            token=_get_task_token(task), agent_type=_wt_agent or "qa",
            log_prefix=f"task {tid} ")
        _res.dispose()
        return {"_error": str(_wb_err), "_started": False}
    except _PlatformCardMissing as _pc_err:
        # Issue #3632：平台未注册（三条卡来源全断）≠ 工作区 git 不可写。
        # 原先这里只 WARNING 一条就放行 agent，agent 拿不到 clone 地址 → 自述
        # "git 只读降级交付" → 任务 completed/exit 0，工作区空、无 PR、无 QA 交办。
        # 现在显式阻断并把 code 带进任务错误（构造逻辑见 platform_card_block_result）。
        _res.dispose()
        return platform_card_block_result(tid, task.get("repo_key") or "", _pc_err)
    except Exception as e:
        # Issue #3923 复审 Required：建树异常不得只 WARNING 一条就放行——旧行为让
        # agent 在无工作区状态下继续执行、自述降级交付，正是本 Issue 要消灭的形态。
        log.error(f"git worktree ensure failed: {e}")
        # Issue #3752：与建树门禁同口径——不再以 issue_session_id 缺失为由放行 git agent
        if repogit.is_git_agent(_wt_agent):
            _blocked = worktree_block_result(tid, _wt_repo_key, issue_num=_num,
                                             agent_type=_wt_agent)
            if not _blocked:
                # 异常发生在失败现场落盘之前（如 repo_base_dir 自身抛错）：
                # 仍按不可建树阻断，错误面如实带异常原文。
                _blocked = {"_error": f"worktree_failed: {e}", "_started": False}
            _res.dispose()
            return _blocked
        if _wt_wanted:
            _wt_msg = (f"[workspace_unavailable] Issue #{_num} "
                       f"{task.get('agent_type') or ''} 工作区不可用：{str(e)[:300]}；"
                       f"任务置 failed，不以只读 completed 收尾")
            log.error(f"task {tid} {_wt_msg}")
            _res.dispose()
            return {"_error": _wt_msg, "_started": False}
        log.warning(f"git worktree ensure failed: {e}")
    # Issue #2225 / #6017：会话级唯一暂存目录必须在建树与 cwd rebind **之后**初始化——
    # 否则只读 /tmp 触发 workspace .tmp 回退时，`.tmp` 会先落进「已存在且无 .git」的
    # 目标目录，prepare_worktree_target 判定为残留并把整个目录隔离移走，随后重建的
    # worktree 不含 `.tmp`，$TASK_TMPDIR 指向已不存在的路径。此处 workspace=cwd 已是
    # 建树后的最终工作区，回退目录随 worktree 生命周期持久。
    try:
        from src.domains.runtime.engine.session_tmpdir import (
            SessionTmpdirFallbackError, ensure_session_tmpdir, verify_session_tmpdir)
        # Issue #7320：初始化/切换事件按引擎归属构建。
        if engine_name:
            env.setdefault("GRAPE_ENGINE_NAME", engine_name)
        ensure_session_tmpdir(env, tid, workspace=cwd)
        # Issue #6285 执行前校验：执行前再比一次工作区期望令牌与声明探针，块间清空即回退。
        verify_session_tmpdir(env, workspace=cwd)
    except SessionTmpdirFallbackError as _tmp_e:
        # Issue #7320：临时根声明失效且全部回退档不可用——任务无法在可用临时目录上执行。
        # 显式置 failed，不再把已消失/不可写的 TASK_TMPDIR 交给下游，任由 cannot stat 成为现场。
        _tmp_msg = f"[session_tmpdir_unavailable] task {tid} 任务临时目录不可用：{_tmp_e}"
        log.error(_tmp_msg)
        _res.dispose()
        return {"_error": _tmp_msg, "_started": False}
    except Exception as _tmp_e:
        log.warning(f"task {tid}: ensure session tmpdir failed: {_tmp_e}")
    # Issue #4996：目标实现仓建树/可写性必须在物化与 Agent 执行前完成；
    # 任一仓库不可写均 fail-closed，降级交付方式是 Issue 评论内联补丁。
    # 目标仓为空时关联仓去重仍会读取本变量，故先绑定为空列表（Issue #6692）。
    _target_worktrees = []
    try:
        _targets = repogit.target_linked_repos_from_env(env)
        if _targets:
            _target_block, _target_worktrees = repogit.target_repo_writable_block(
                _targets, _wt_agent, _num, env=env, task_id=tid,
                pr_number=env.get("PR_NUMBER", ""))
            if _target_block:
                log.error(f"task {tid} blocked by target repo preflight: "
                           f"{_target_block.get('_error') or ''}")
                _res.dispose()
                return _target_block
            if _target_worktrees:
                env["GRAPE_LINKED_WORKTREES"] = json.dumps(
                    [{"repo_key": item["repo_key"], "branch": item.get("branch") or "",
                      "dir": item["worktree_dir"]} for item in _target_worktrees],
                    ensure_ascii=False)
    except Exception as e:
        log.error(f"task {tid} target repo preflight failed: {e}")
        _res.dispose()
        return {"_error": f"[target_repo_unresolved] 目标实现仓库声明解析失败：{e}",
                "_started": False}
    # Issue #3752：开工前 CWD ↔ 目标仓归属守卫。工作目录不属于任务目标仓时 fail-closed，
    # 不在 foreign repo 上继续执行（否则 git 凭据注入 403 repo scope mismatch 会被
    # 误读成「仓库没配凭据」，正是本单现场）。
    try:
        _bind_block = repogit.repo_session_mismatch_block(
            cwd, _wt_repo_key, _wt_agent, _num)
        if _bind_block:
            log.error(f"task {tid} blocked by repo session mismatch: "
                      f"{_bind_block.get('_error') or ''}")
            _res.dispose()
            return _bind_block
    except Exception as _bind_e:
        # 守卫自身异常不得静默放行外仓执行：保守按无法判定处理并告警
        log.warning(f"task {tid} repo session binding guard failed: {_bind_e}")
    # Issue #242/#4996: 关联仓库 worktree 初始化（coding/sre agent 多仓库并行操作）
    # Issue #466: 传 env（含 GRAPE_LINKED_REPO_TOKENS，服务端派发时随 env_extra 下发），
    # token 解析 env 优先 → 本地 Repo.bot_token 回退
    try:
        from src.domains.runtime.engine import repogit
        _linked_repos_env = env.get("GRAPE_LINKED_REPOS", "")
        if _linked_repos_env and task.get("agent_type") in ("coding", "sre", "qa"):
            import json as _json_lr
            _linked_repos_list = _json_lr.loads(_linked_repos_env) if _linked_repos_env else []
            if _linked_repos_list:
                _num_lr = repogit.issue_num_from(task.get("issue_id") or "")
                # Issue #2514：关联仓基线分叉按仓降级（repogit 内记 baseline_blocked_linked）
                _wt_list = repogit.ensure_linked_repo_worktrees(
                    _linked_repos_list, task.get("agent_type", ""), _num_lr,
                    token=_get_task_token(task), env=env, task_id=tid,
                    pr_number=env.get("PR_NUMBER", ""))
                if _wt_list:
                    env["GRAPE_LINKED_WORKTREES"] = repogit.linked_worktrees_env_value(
                        _wt_list, _target_worktrees)
                    log.info(f"linked repos: {len(_wt_list)} worktrees initialized for issue={_num_lr} agent={task.get('agent_type','')}")
    except Exception as e:
        log.error(f"task {tid} linked repos worktree init failed: "
                  f"code=LINKED_WORKTREES_INJECT_FAILED repo_key={task.get('repo_key','')} "
                  f"agent_type={task.get('agent_type','')} "
                  f"issue_number={task.get('issue_id') or ''} reason={e}")
        from src.domains.runtime.engine.transient_retry import record_linked_worktrees_inject_failed
        record_linked_worktrees_inject_failed(
            tid, task.get("repo_key", ""), task.get("agent_type", ""), e,
            issue_number=task.get("issue_id") or "")
    skill_dir = _os.path.join(cwd, ".skills")
    prompt = (task.get("prompt") or "").replace("{{SKILL_DIR}}", skill_dir)
    # Issue #1577 / 架构审查 M3：worker 端残留占位符按同一语义兜底——
    # {{SERVER_URL}}=业务 API（env GRAPE_SERVER_URL）、{{RUNTIME_SERVER_URL}}=回连基址，
    # 不再把业务占位符填成 A2A 地址（先替换长占位符，避免子串误命中）。
    # Issue #6700：degraded 时不得用 task.server_url 兜底业务占位符，否则回填刚被拒的地址。
    from src.kernel.prompt_builder import is_task_business_base_degraded as _is_biz_degraded
    _prompt_biz_url = ("" if _is_biz_degraded(env)
                       else (env.get("GRAPE_SERVER_URL") or task.get("server_url") or ""))
    _prompt_runtime_url = env.get("RUNTIME_SERVER_URL") or task.get("server_url") or ""
    prompt = (prompt.replace("{{RUNTIME_SERVER_URL}}", _prompt_runtime_url)
                    .replace("{{SERVER_URL}}", _prompt_biz_url))
    # Issue #7358：GRAPE_SKIP_PRERENDER 显式降级——默认关闭；开启时在任务 env 与
    # 提示词中标注降级原因，避免把跳过预渲染的产物当成正常构建结果。降级 env 随
    # task 携带，供完成/失败终态上报时统一加前缀。
    try:
        from src.domains.runtime.engine.prerender_skip import apply_skip_prerender_logged
        prompt = apply_skip_prerender_logged(task, env, prompt, log, f"task {tid}")
    except Exception as _pre_e:
        log.warning(f"task {tid}: prerender degrade marker skipped: {_pre_e}")
    # 本机 worker：prompt 里 build_prompt 已把 {{SERVER_URL}} 替换成公网 server_base_url
    # （worker 端此处 .replace("{{SERVER_URL}}") 是空操作），需把 prompt 里已硬编码的公网
    # 地址回改为 localhost，否则本机 worker 的 A2A 走公网 NAT 回环不通（超时）。
    if _is_local_worker and _old_server_url and _local_base and _old_server_url != _local_base:
        prompt = prompt.replace(_old_server_url, _local_base)
        log.info(f"local worker: rewrote prompt server_url {_old_server_url} -> {_local_base}")
    # Issue #516 M2：超时自动重试续跑——_wrap 重试轮次给 task 打了 _grape_resume_attempt，
    # 此处加载上一轮进度快照，把最近事件摘要追加为续跑上下文（避免从零重做已完成步骤）。
    # 快照损坏/缺失 → 降级从零跑（仅记日志）。注入逻辑见 checkpoint.inject_resume（可单测）。
    from src.domains.runtime.engine.checkpoint import inject_resume
    prompt, _resumed = inject_resume(task, env, prompt, _ckpt)
    if _resumed:
        log.info(f"task {tid}: retry resumed from checkpoint {os.path.basename(_ckpt.path)}")
    elif int(task.get("_grape_resume_attempt") or 0) >= 2:
        log.info(f"task {tid}: retry without usable checkpoint, running from scratch")
    try:
        from src.domains.runtime.engine.worktree_guard import inject_reset_context
        prompt, _reset_notified = inject_reset_context(task, env, prompt)
        if _reset_notified:
            log.warning(f"task {tid}: worktree was reset before this run, "
                        f"reset context injected into env/prompt")
    except Exception as _rge:
        log.warning(f"task {tid}: worktree reset context inject failed: {_rge}")
    # Issue #4619：上一轮超时保活的 WIP 快照只注入恢复提示/入口，不自动应用。
    from src.domains.runtime.engine.worktree_guard import inject_wip_context
    prompt, _wip_notified = inject_wip_context(task, env, prompt, wt_dir=cwd)
    if _wip_notified:
        log.warning(f"task {tid}: WIP snapshot restore context injected into "
                    f"env/prompt")
    # Issue #2245（M2）：git 写权限自检——只读会话注入标记与降级提示，避免编码中途失败
    # Issue #4353：日志口径走 repogit.describe_git_write_mode（与 direct 端同源）——
    # refuse degrade（真冲突 / error_code=WORKSPACE_WORKTREE_CONFLICT）与
    # read-only mode marked 互斥，冲突与工作区缺失都不再出现 read-only 措辞。
    try:
        from src.domains.runtime.engine.repogit import (
            describe_git_write_mode, inject_git_write_context,
        )
        _wt_view = dict(task or {})
        _wt_view["worktree_dir"] = _wt_view.get("worktree_dir") or _wt
        _wt_view["task_id"] = _wt_view.get("task_id") or tid
        _wt_view["pr_number"] = (_wt_view.get("pr_number")
                                 or env.get("PR_NUMBER", "") or "")
        prompt, _git_write = inject_git_write_context(
            _wt_view, env, prompt, token=_get_task_token(task))
        if _git_write and not _git_write.get("writable"):
            _gw_level, _gw_msg = describe_git_write_mode(_git_write)
            if _gw_level == "error":
                log.error(f"task {tid}: {_gw_msg}")
            else:
                log.warning(f"task {tid}: {_gw_msg}")
    except Exception as _gwe:
        log.warning(f"task {tid}: git write context inject failed: {_gwe}")
    # Issue #5044：任务进入执行态 → 在工作区写租约（含 .skills 物化期）。巡检/僵尸
    # 回收读取租约，执行期一律跳过；任务终态清理（_cleanup_task_workdir）时释放。
    if _wt:
        try:
            repogit.begin_workspace_lease(_wt, task_id=tid, owner=_wt_agent)
        except Exception as _lease_e:
            log.warning(f"task {tid}: workspace lease write failed {_wt}: {_lease_e}")
    # Issue #5176：Maven 本地仓库/wrapper home 落会话工作区（可写、跨命令复用），
    # 并从种子缓存预热常用依赖（如 h2）；非 Maven 项目零副作用。
    # Issue #6568：JDK 候选清单一并注入（GRAPE_JAVA_HOME_CANDIDATES / GRAPE_JDK17_HOME），
    # 显式 JAVA_HOME 不被覆盖；无 17 候选时提示会话自行提供。
    try:
        from src.domains.runtime.engine.workspace_cache_env import maybe_inject_maven_env
        _mvn = maybe_inject_maven_env(env, cwd)
        if _mvn.get("applicable"):
            log.info(f"task {tid}: maven workspace cache wired "
                     f"repo={_mvn.get('repo_local') or '-'} "
                     f"seeded={(_mvn.get('preseed') or {}).get('copied') or []}")
            if _mvn.get("jdk17_home"):
                log.info(f"task {tid}: jdk17 available: "
                         f"JAVA_HOME={_mvn.get('jdk17_home')} "
                         f"candidates={_mvn.get('jdk_candidates')}")
            elif _mvn.get("jdk_candidates") is not None and not _mvn.get("jdk_java_home_respected"):
                log.warning(f"task {tid}: no JDK>=17 candidate found on this host "
                            f"(jvm root scan empty); target>=17 mvn builds will fail "
                            f"with 'invalid target release' (Issue #6568)")
    except Exception as _mv_e:
        log.warning(f"task {tid}: maven workspace env inject failed: {_mv_e}")
    # Issue #7358：原生二进制缓存按架构分目录，并清理与主机架构不符的存量分发副本。
    try:
        from src.domains.runtime.engine.workspace_cache_env import (
            maybe_inject_native_cache_env_logged,
        )
        maybe_inject_native_cache_env_logged(env, cwd, log, f"task {tid}")
    except Exception as _nc_e:
        log.warning(f"task {tid}: native cache env inject failed: {_nc_e}")
    # Issue #5176：工作区/gitdir/Maven 缓存不可写 → 前置显式失败 + 降级指引
    # （fail-closed，对齐 #3482；不再中途才报底层 IO 错误）。
    try:
        from src.domains.runtime.engine.dependency_check import (
            validate_workspace_execution_env,
        )
        validate_workspace_execution_env(task, env)
    except DependencyError as _wsde:
        log.error(f"task {tid}: workspace preflight failed: {_wsde}")
        _res.dispose()
        return {"_error": str(_wsde), "_started": False}
    except Exception as _wsde_e:
        log.warning(f"task {tid}: workspace preflight check skipped: {_wsde_e}")
    # Issue #4507：worker 执行环境必须带业务 API 基址（GRAPE_SERVER_URL）——缺失时
    # 引擎内 `grape` CLI 静默回落 localhost:8000（远程 worker 不可达）→ 显式失败，
    # 不静默以降级地址执行。放在建树/工位预检之后：工作区问题优先按 workspace 语义失败。
    try:
        from src.kernel.prompt_builder import (
            ensure_task_business_base_env as _ensure_biz_env,
            is_task_business_base_degraded as _is_biz_degraded,
            SERVER_URL_MISSING_CODE as _SRV_MISSING,
            SERVER_URL_DEGRADED_CODE as _SRV_DEGRADED,
        )
        _svc_ok, _svc_msg = _ensure_biz_env(env, where="worker")
        if not _svc_ok:
            log.error(f"task {tid} {_svc_msg}")
            _res.dispose()
            return {"_error": _svc_msg, "_started": False,
                    "error_code": (_SRV_DEGRADED if _is_biz_degraded(env)
                                   else _SRV_MISSING)}
    except Exception as _sbe:
        log.warning(f"task {tid}: server base env guard skipped: {_sbe}")
    # Issue #607：技能物化块提取为 _materialize_worker_skill（可单测）；物化失败分支
    # 向 .skills/<skill>/ 写入 FALLBACK.md 降级指引 + log.warning 结构化留痕。
    prompt = _materialize_worker_skill(task, env, prompt, skill_dir)
    # Issue #4186：物化后对 prompt 注入的技能路径做存在性探测 + 同源化重写
    # （DEVOPS_SKILLS_DIR 可读路径优先；无任何可读 SKILL.md 时 degraded 标注
    # + 回退路径），消除「issue/.skills 提示 vs sre/ 实际物化」的错配。
    prompt = _normalize_prompt_skill_path(task, env, prompt, skill_dir)
    # Issue #887：执行前技能一致性硬校验（fail-fast）+ 来源日志标注——绑定 skill 未物化
    # 而本地缓存存在其它技能时拒绝执行（events seq=46108：绑定 caserun-prep 实际执行
    # casegen-prep，静默跑错流程并跳过环境硬校验）。扫描范围含引擎原生技能目录，
    # 并与 env GRAPE_BOUND_SKILL 双源互校。
    _sv_err = await _skill_consistency_gate(client, tid, task, skill_dir, _res,
                                            env=env, engine_name=engine_name)
    if _sv_err:
        return _sv_err
    proj_dir = _os.path.join(cwd, ".project-info")
    try:
        proj_files = json.loads(task.get("project_info_files") or "{}")
        proj_file_urls = json.loads(task.get("project_info_file_urls") or "{}")
        await _materialize_files(client, tid, proj_files, proj_file_urls, proj_dir,
                                 tag="project-info")
        prompt = prompt.replace("{{PROJECT_INFO_DIR}}", proj_dir)
    except Exception as e:
        log.warning(f"project-info materialize failed: {e}")
    know_dir = _os.path.join(cwd, ".knowledge")
    try:
        know_files = json.loads(task.get("knowledge_files") or "{}")
        know_file_urls = json.loads(task.get("knowledge_file_urls") or "{}")
        # 组织快照单独物化到 .org-context/，不混入普通 .knowledge/
        org_prefix = "org-context/"
        org_files = {k[len(org_prefix):]: v for k, v in know_files.items()
                     if str(k).startswith(org_prefix)}
        org_urls = {k[len(org_prefix):]: v for k, v in know_file_urls.items()
                    if str(k).startswith(org_prefix)}
        regular_files = {k: v for k, v in know_files.items()
                         if not str(k).startswith(org_prefix)}
        regular_urls = {k: v for k, v in know_file_urls.items()
                        if not str(k).startswith(org_prefix)}
        if regular_files or regular_urls:
            await _materialize_files(client, tid, regular_files, regular_urls,
                                     know_dir, tag="knowledge")
        prompt = prompt.replace("{{KNOWLEDGE_DIR}}", know_dir)
        if org_files or org_urls:
            org_dir = _os.path.join(cwd, ".org-context")
            await _materialize_files(client, tid, org_files, org_urls,
                                     org_dir, tag="org-context")
            prompt = prompt.replace("{{ORG_CONTEXT_DIR}}", org_dir)
    except Exception as e:
        log.warning(f"knowledge materialize failed: {e}")

    # Issue #4555：附件物化到 {ws}/attachments/（worktree 初始化之后、prompt 最终
    # 注入之前）。单文件超限/下载失败仅降级记录；物化后做引用路径存在性自检，
    # 缺失的本地路径改写为带 expires_at 的签名 URL，死路径不进入 prompt。
    att_dir = _os.path.join(cwd, "attachments")
    try:
        from src.domains.runtime.engine.attachment_materialize import (
            apply_attachment_prompt, materialize_attachments, parse_attachments,
        )
        _atts = parse_attachments(task.get("attachments"))
        # 与 direct 对齐：payload 清单为空（采集降级/瞬时失败）时按 Issue 回查
        # _attach_list 兜底，避免 prompt_builder 已注入的占位符在 worker 侧被替换成
        # 不存在的绝对路径（死路径）。角色门控由 collect_task_attachments 统一承担。
        if not _atts:
            from src.domains.runtime.issues_center import collect_task_attachments
            _atts = collect_task_attachments(
                task.get("repo_key"), task.get("issue_id"), task.get("agent_type"))
        if _atts:
            _att_res = await asyncio.to_thread(materialize_attachments, _atts, att_dir)
            if _att_res.get("degraded"):
                log.warning(f"task {tid}: attachments degraded "
                            f"{[d.get('filename') for d in _att_res['degraded']]}")
        prompt, _att_missing = apply_attachment_prompt(
            prompt, att_dir, _atts,
            log_prefix=f"task {tid}: attachment prompt self-check")
        if _att_missing:
            log.warning(f"task {tid}: attachment path self-check missing: {_att_missing}")
    except Exception as e:
        log.warning(f"attachment materialize failed for task {tid}: {e}")

    # ── 方案 G: codearts per-task 独立数据目录 ──
    # 通过 KERNEL_DATA_DIR 指向 per-task 临时目录，预写 global.json + sandbox/config.json
    # + settings.json（Issue #471 C2 目录信任）实现 per-process 权限隔离，
    # 不影响宿主机全局配置。
    # env 是局部变量，并发安全（不用 os.environ 避免 async 交错竞态）。
    # 通过 env_extra 传给 stream_agent → env.update(env_extra) 覆盖 get_env 的默认值。
    _engine = engine_name or ""
    if "codearts" in _engine.lower():
        from src.domains.runtime.engine.codearts import (
            CODEARTS_PER_TASK_DATA_ENV, WRAPPER_STATE_OVERRIDDEN,
            codearts_per_task_data_enabled, note_wrapper_overridden,
            probe_wrapper_kernel_data_dir)
        if not codearts_per_task_data_enabled():
            # Issue #5370 回滚开关：CODEARTS_PER_TASK_DATA=0 → 回落宿主机 cli-data
            # （per-task 目录与 wrapper 补丁都不参与），用于灰度快速止损。
            log.info(f"[Agent:{task.get('agent_type') or ''}] codearts per-task data dir "
                     f"disabled ({CODEARTS_PER_TASK_DATA_ENV}=0), host cli-data in use")
        else:
            try:
                env["KERNEL_DATA_DIR"] = _prepare_codearts_data_dir(tid, cwd)
                _tasks_base = _os.environ.get("CODEARTS_TASKS_DIR", "/var/cache/codearts-tasks")
                _res.track_tmp_pattern(f"{_tasks_base}/{tid}")
                log.info(f"[Agent:{task.get('agent_type') or ''}] codearts data dir: {env['KERNEL_DATA_DIR']}")
                # Issue #5370：任务启动前静态校验安装器 wrapper 是否仍无条件 export
                # KERNEL_DATA_DIR（覆盖上一条注入值 → per-task 写白名单失效）。
                # 命中 → log.error + 指标 +1 + 任务 errors 落结构化条目（任务详情可见）。
                _wd_probe = probe_wrapper_kernel_data_dir()
                if _wd_probe.get("status") == WRAPPER_STATE_OVERRIDDEN:
                    _overridden_reason = note_wrapper_overridden(_wd_probe)
                    if _overridden_reason:
                        # PR #2879 QA CS1-17：不再写无读取方的 task 级覆盖标注键（死赋值）；
                        # 任务详情可见性由下方 errors 条目承担，
                        # 条目形态的单一真源在 codearts.codearts_data_dir_overridden_error_entry。
                        try:
                            from src.domains.runtime.engine.transient_retry import (
                                _append_task_error)
                            from src.domains.runtime.engine.codearts import (
                                codearts_data_dir_overridden_error_entry)
                            _append_task_error(
                                tid, codearts_data_dir_overridden_error_entry(
                                    _wd_probe, _overridden_reason))
                        except Exception as _oae:
                            log.warning(f"codearts data-dir-overridden error record failed: {_oae}")
            except Exception as e:
                log.warning(f"codearts data dir setup failed: {e}")

    # Issue #5939：git 任务启动自检——git 身份为空/缺键时阻断（fail-closed），
    # 避免 runbook 把 user.name/user.email 配成空串后 commit 报 empty ident name。
    # 不以 "BOT_USERNAME in env" 作前置：包内 env 缺失时也必须检查并阻断，不得 fail-open。
    try:
        if _repogit_cwd.is_git_agent(task.get("agent_type") or ""):
            from src.domains.runtime.engine.cli_env_guard import check_git_identity as _check_git_identity
            _gi = _check_git_identity(env=env, log=log.warning)
            if _gi.get("status") == "blocked":
                _gi_msg = f"git_identity_missing: {_gi.get('detail')}"
                log.warning(f"task {tid}: startup git identity self-check blocked: {_gi.get('detail')}")
                return {"_error": _gi_msg, "_started": False}
    except Exception as _gi_e:
        log.warning(f"task {tid}: git identity self-check skipped: {_gi_e}")

    done = None
    batch = []
    started = False
    _identity_sent = False

    async def _deliver_workspace_identity() -> None:
        nonlocal _identity_sent
        if not _ws_identity or _identity_sent:
            return
        try:
            _result = await client.task_start(tid, _ws_identity)
        except Exception as _wi_send_e:
            log.warning(f"task {tid}: workspace identity delivery failed: {_wi_send_e}")
            return
        if _result is None:
            log.warning(f"task {tid}: workspace identity delivery returned no response")
            return
        _identity_sent = True

    # Issue #5222：worker 侧「最后工具调用 / 最后有效进展」探针（所有引擎同一采集点）。
    # 判定真源是 server 侧 task_messages 时间戳，本探针只把同一 `liveness.classify_progress`
    _last_flush = time.monotonic()
    _progress_probe = None
    try:
        from src.domains.runtime.engine.executor import stream_runtime
        _agent_label = f"[Agent:{task.get('agent_type') or ''}|repo:{task.get('repo_key') or ''}{_engine_tag}]"
        _esq_parts = [f"seq={task.get('event_seq') or '?'}"]
        _issue_num = (task.get("issue_id") or "").strip().lstrip("#")
        if _issue_num and _issue_num != "0":
            _esq_parts.append(f"issue:#{_issue_num}")
        _agent_type = task.get("agent_type") or ""
        if _agent_type:
            _esq_parts.append(f"agent:{_agent_type}")
        _repo_key = task.get("repo_key") or ""
        if _repo_key:
            _esq_parts.append(f"repo:{_repo_key}")
        if engine_name:
            _esq_parts.append(f"engine:{engine_name}")
        _esq = "|".join(_esq_parts)
        # Issue #5222：探针在此创建（前缀已算好）；构造失败不影响执行流。
        try:
            from src.domains.runtime.engine.liveness import ProgressProbe as _ProgressProbe
            _progress_probe = _ProgressProbe(label=f"[{_esq}]")
        except Exception:
            _progress_probe = None
        # chat 任务以用户身份执行（回帖/建 issue 等 GitCode API 操作）——注入用户级 token。
        # Issue #344: 不再从 task payload 读缓存的明文 token，改为实时从 external_identities
        # 获取（带预刷新），避免缓存过期 token 导致 agent 调 GitCode API 401。
        # username 从 DB 查询（不依赖 task payload 的 account 字段，防止用户改名后不一致）。
        user_token = ""
        if (task.get("agent_type") or "") == "chat" or (task.get("event_type") or "") == "chat":
            _task_user_id = task.get("user_id") or 0
            if has_user_id(_task_user_id):
                try:
                    from src.api.deps import get_user_token_with_refresh
                    from src.domains.mgmt.public import get_grape_account_by_id
                    _acc = get_grape_account_by_id(_task_user_id)
                    if _acc:
                        user_token = get_user_token_with_refresh(_acc["username"], user_id=_task_user_id) or ""
                except Exception as e:
                    log.warning(f"chat user token resolve failed: {e}")
        # Issue #6889：仓库自声明的 E2E/前端验收 env 在 worktree 就绪后合入任务 env
        # （cwd 此时是最终工作区），并经放行清单透传到 agent 拉起的 webServer 子进程。
        try:
            from src.domains.runtime.engine.task_env_declaration import apply_declared_env
            apply_declared_env(env, cwd, label=f"task {tid}: ")
        except Exception as _decl_env_err:
            log.warning(f"task {tid}: repo declared env skipped: {_decl_env_err}")
        async for evt_type, data in _stream_runtime_async(
            prompt, cwd, session_id=task.get("runtime_session_id") or "",
            event_type=task.get("event_type") or "",
            backend_name=_backend_for_engine(engine_name),
            account=task.get("account") or "", user_id=task.get("user_id") or 0,
            env_extra=env, bot_token=_get_task_token(task),
            user_token=user_token,
            agent_label=_agent_label,
            repo_key=task.get("repo_key") or "",
            # Issue #5030：契约告警文案带 seq 便于定位（回填后 task.event_seq 即权威序号）
            event_seq=task.get("event_seq") or 0,
        ):
            if evt_type == "done":
                done = data
                # Issue #5165 AC5：消费 executor 产出的权威 progress_snapshot
                # （worktree diff/todo/真实计数），落进 checkpoint 供超时/重试续跑读取。
                try:
                    if isinstance(data, dict):
                        _ckpt.record_snapshot(data.get("progress_snapshot"))
                    _ckpt.flush()
                except Exception:
                    pass
                continue
            _usage_col.feed(evt_type, data)
            await _deliver_workspace_identity()
            if not started and evt_type in ("step_start", "text", "tool_use"):
                started = True
            # 逐步日志（本地模式同款，供 worker 侧 journalctl 观察执行过程）；前缀含 seq 便于定位
            if evt_type == "step_start":
                log.info(f"  [{_esq}] ▶ {data}")
            elif evt_type == "text":
                log.info(f"  [{_esq}] 💬 {str(data)[:120]}")
            elif evt_type == "reasoning":
                log.info(f"  [{_esq}] 🤔 {str(data)[:120]}")
            elif evt_type == "tool_use":
                log.info(f"  [{_esq}] 🔧 {str(data)[:150]}")
            elif evt_type == "step_finish":
                log.info(f"  [{_esq}] ✅ {data}")
            elif evt_type == "task:retry":
                # issue #403：模型流瞬时异常自动重试（用户侧可感知，事件流已透出）
                log.warning(f"  [{_esq}] ↻ auto-retry: {data}")
            if _progress_probe is not None:
                _progress_probe.feed(evt_type)
                _progress_probe.check()
            batch.append({"type": evt_type, "data": data if not isinstance(data, str) else data})
            # Issue #516 M2：进度快照——喂流式事件（内存 tail + 周期原子落盘）
            try:
                # Issue #5165：真实步数/工具数（executor 的 step_start/tool_use）随快照上报，
                # 不再写死 0；provider 读公共访问器，避免耦合私有 _events。
                if evt_type == "step_start":
                    _progress_counts["step"] += 1
                elif evt_type == "tool_use":
                    _progress_counts["tool"] += 1
                _ckpt.feed(evt_type, data)
            except Exception:
                pass
            if should_compact(batch):
                batch = compact_messages(batch)
            _now = time.monotonic()
            if len(batch) >= 50 or (_last_flush and _now - _last_flush >= 0.5):
                _outcome = await _flush_report_batch(client, tid, batch)
                if _outcome == "terminal":
                    return _abort_task_terminal(task, engine_name, env, _res, started,
                                                "during execution")
                if _outcome == "ok":
                    batch = []
                _last_flush = _now
        # Issue #2136：引擎未产出任何事件（或事件前即结束）时仍补投一次身份，
        # 保证「已建工作区 → 身份必达」，不因事件类型缺失静默丢失审计字段。
        await _deliver_workspace_identity()
        if batch:
            _outcome = await _flush_report_batch(client, tid, batch)
            if _outcome == "terminal":
                return _abort_task_terminal(task, engine_name, env, _res, started,
                                            "at final flush")
        _success = (done is not None
                    and not (isinstance(done, dict) and done.get("_error")))
        if _success:
            try:
                await asyncio.to_thread(_submit_linked_repo_prs, task, env,
                                        task.get("repo_key") or "")
            except Exception as _e:
                log.warning(f"linked PR submission failed for task {tid}: {_e}")
        await _report_llm_usage(client, tid, _usage_col, done)
        # done/complete/fail 由调用方（_wrap）在 timeout 外处理，防止网络重试超时覆盖完成状态
        _res.dispose()
        if _success:
            try:
                from src.domains.runtime.engine.worktree_guard import (
                    clear_wip_snapshot_for_task,
                )
                if clear_wip_snapshot_for_task(
                        task, token=_get_task_token(task), remap=_remap_cwd):
                    log.info(f"task {tid}: WIP snapshot cleared after completion")
            except Exception as _wce:
                log.warning(f"task {tid}: WIP snapshot cleanup failed: {_wce}")
        _cleanup_task_workdir(task, env)
        return done
    except CredentialRevokedError:
        # 凭据被吊销（revoke）——杀引擎进程，上抛让 _wrap/主循环退出 worker。
        # PR 提交跳过（GitCode token 虽可用，但凭据已吊销说明设备已被管理员移除，
        # 不应继续产出——避免"代码合入但服务端状态脱节"）。
        log.error(f"task {tid}: credential revoked during execution, killing engine and aborting")
        _kill_stale_engine(task, _backend_for_engine(engine_name))
        _res.dispose()
        _cleanup_task_workdir(task, env)
        raise
    except Exception as e:
        log.warning(f"task {tid} stream failed: {e}")
        # Issue #5222：失败路径一并落一条进展快照（含四类时间戳），便于区分
        # 「模型流中断/子进程挂起」与「reasoning 空转」，无需再回捞 agent_logs 估算。
        if _progress_probe is not None:
            try:
                _snap = _progress_probe.snapshot()
                log.warning(
                    f"[progress][{_esq}] stream failed snapshot: verdict={_snap.get('progress_verdict')} "
                    f"kind={_snap.get('stall_kind')} "
                    f"no_effective_progress={_snap.get('last_effective_progress_sec')}s "
                    f"last_tool_call={_snap.get('last_tool_call_sec')}s "
                    f"last_reasoning={_snap.get('last_reasoning_sec')}s "
                    f"tool_calls={_snap.get('tool_calls')} events={_snap.get('events')}")
            except Exception:
                pass
        try:
            await _report_llm_usage(client, tid, _usage_col, done)
        except Exception:
            pass
        _res.dispose()
        _cleanup_task_workdir(task, env)
        return {"_error": str(e), "_started": started}


def _usage_payload(u: dict, engine: str = "") -> dict:
    from src.domains.runtime.engine.usage_collect import model_unknown

    def _n(v):
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    suffix = str(u.get("_source_suffix") or "").strip()
    eng = (engine or "").strip().lower()
    if eng and suffix:
        src = f"{eng}:{suffix}"
    else:
        src = eng
    return {
        "provider": str(u.get("provider") or ""),
        # 取不到模型名归一哨兵（Issue #6456）：atomcode 事件流 usage 不带 model
        # 字段、hermes 直报缺 model 时都会走到这里；记录自带真实模型名时以记录为准。
        "model": str(u.get("model") or "") or model_unknown(),
        "input": _n(u.get("input")),
        "output": _n(u.get("output")),
        "cache_read": _n(u.get("cache_read")),
        "cache_write": _n(u.get("cache_write")),
        "reasoning": _n(u.get("reasoning")),
        "turn": _n(u.get("turn")),
        "cost_usd": u.get("cost_usd"),
        # PR !2367：取数层级留痕（tier:ledger=state.db 账本 / tier:fed=PromptResponse
        # 直报），复用 cost_status 列不加 schema。已有 cost_status 时以记录自带为准。
        "cost_status": str(u.get("cost_status") or (f"tier:{u.get('_tier')}" if u.get("_tier") else "")),
        "source": src,
    }


async def _report_llm_usage(client, tid: str, collector, done) -> None:
    try:
        sid = done.get("oc_session_id") if isinstance(done, dict) else ""
        usages = collector.finish(session_id=sid or "")
        if not usages and _usage_retry_engine(collector.engine):
            await asyncio.sleep(1.5)
            usages = collector.finish(session_id=sid or "")
        if not usages:
            # hermes_cumulative 三级（账本/直报/camel）全空；opencode_watermark 等其余
            # 有账本引擎同样可能因引擎表结构变更而静默读空。done 事件为空 = 引擎根本
            # 没跑（如 session/new 失败）→ 正常缺失；done 有内容 = 任务实际执行过 →
            # 链路坏了，静默 0 不可接受，必须可见。
            mode = _usage_mode_of(collector.engine)
            if done and mode and mode != "none":
                log.warning(f"llm usage empty while task ran task={tid} "
                            f"engine={collector.engine} mode={mode} — usage chain broken?")
            return
        sent = 0
        for u in usages:
            await client.report_usage(tid, _usage_payload(u, collector.engine))
            sent += 1
        log.info(f"llm usage collected task={tid} engine={collector.engine} "
                 f"records={len(usages)} sent={sent}")
    except Exception as e:
        log.warning(f"llm usage collect/report failed task={tid}: {e}")


def _register_failed(ids: list[int], installed: list[dict]) -> bool:
    return (not ids) and bool(installed)


async def _reregister(client, prev_installed, device_name, cli_version: str = "") -> tuple[list[int], dict, list] | None:
    from src.domains.runtime.engine.client import CredentialRevokedError
    await client.reset_session()
    log.warning("re-registering with server to refresh runtime ids...")
    try:
        # [云模式重注册修复 2026-11-11] prev_installed 含云引擎 → 重锚原云列表，
        # 不做本地重发现。根因（服务端重启→云引擎孤儿态，.17 S2 cred15 实测）：
        # _reregister 原逻辑无条件本地重发现（Issue #471 C1，为本机 worker 设计），
        # cloud_worker 复用 _run_loop 时心跳连败≥3 / 5min 定期重注册会把云引擎
        # 心跳列表 [22,25] 整体换成本机引擎——后果三连：
        # ① 云引擎被挤出心跳列表 → 服务端 100s reap 永久 offline；
        # ② 本机引擎被误注到沙箱凭据下（cred15 污染行 20/21/29，与 cred14 正身行并存）；
        # ③ 模板 hash 未变 → _refresh_templates 不再重注册 → 非重启 worker 不可恢复。
        # 云条目按 name 锚定注册（UPDATE 分支）拿回原 rid，心跳即刻恢复。
        _discovered = None
        _cloud_prev = [r for r in (prev_installed or [])
                       if (r.get("runtime_type") or "") == "cloud"]
        _register_payload = None
        if _cloud_prev:
            installed = list(prev_installed)
            _register_payload = installed
        elif (os.environ.get("CLOUD_WORKER_PROVIDER", "") or "").strip():
            # [云模式锚定 2026-11-16] cloud_worker 的 runtime.env 恒有 CLOUD_WORKER_PROVIDER——
            # 模板列表是云 worker 的唯一引擎源，不做本地重发现。fresh 实例实锤（aw11 E-02）：
            # boot 时服务端模板为空（探测批 ~18min 后才上报），首个 5min 定期重注册的
            # _cloud_prev 为空 → 走 C1 本地发现 → 本机引擎误注到沙箱凭据下 + 顶掉
            # runtime_ids，且模板落地后不可自愈（云条目永远进不了 prev_installed）。
            installed = list(prev_installed or [])
            _register_payload = installed
        else:
            # C1：重新发现本机引擎（启动后新安装的引擎在此被拾起）。
            # Issue #3928：注册载荷带上 discovered 全量（含 installed=false）——
            # 服务端只更新已存在的 runtime 行（不建幽灵行），用于把「曾经安装、
            # 后来 CLI 被移除/不在 PATH」的存量实例标记为 unavailable 并熔断；
            # 旧实现把 installed=false 过滤掉 → 存量行永远 healthy=1 继续认领
            #（17641 codearts-cred0 根因）。
            _discovered = _discover_local_runtimes()
            installed = [r for r in _discovered if r.get("installed")]
            _register_payload = _discovered
        # S3：重扫「已安装」为空（快照曾有已安装引擎）→ 沿用快照不注册（异常扫描自愈交给下轮）。
        # QA 复审 Optional：判空必须按「已安装数」而不是 payload 非空——C1 载荷按设计带
        # installed=false 条目（供服务端标记 CLI 已被移除的存量实例），若按 payload 判空，
        # 一次扫描抖动导致「全 installed=false」时会把该 worker 的整机 runtime 置
        # installed=0/healthy=0 并熔断，只能等下一轮扫描自愈。
        # 边界：仅当快照里曾有多台已安装引擎（≥2）才按瞬时抖动处理；单引擎主机
        # 「唯一 CLI 被移除」与扫描抖动无法区分，仍按 17641 根因链路如实上报（否则
        # 存量行永远 healthy=1 继续认领）。
        _installed_now = [r for r in (installed or []) if r.get("installed")]
        _prev_installed_count = sum(1 for r in (prev_installed or []) if r.get("installed"))
        # S3（Issue #471）：重扫整体为空 = 扫描本身失败/瞬时异常，与「扫描到了、但
        # installed=false」是两回事——后者才是 17641 的「CLI 已被移除」形态（条目齐全
        # 只差 installed 位）。因此「发现列表为空且快照曾有已安装引擎」一律沿用快照，
        # 不再受快照台数限制：单引擎主机一次扫描异常不得被注册成空列表清空在线态
        # （test_issue_471_reregister_robustness::test_rescan_transient_empty_skips_register_call）。
        if _discovered is not None and not _discovered and _prev_installed_count >= 1:
            log.warning("re-scan returned nothing while snapshot had "
                        f"{_prev_installed_count} installed engine(s); keeping snapshot "
                        "(transient scan?)")
            return None
        if not _installed_now and _prev_installed_count >= 2:
            log.warning("re-scan found no installed engines while snapshot had "
                        f"{_prev_installed_count}; keeping snapshot (transient scan?)")
            return None
        _ls = _scan_local_skills()
        _payload = installed if _register_payload is None else _register_payload
        ids, _probe = await client.register(_payload, device_name=device_name, cli_version=cli_version, local_skills=_ls)
        if ids:
            await _recover_orphans(client, ids, phase="reregister")
            engine_by_rid = _engine_by_rid_from_register(client, ids, installed, device_name)
            log.info(f"re-registered successfully, new runtime ids: {ids}")
            log.info("runtime_reregister_event: " + json.dumps({
                "event": "reregistered", "result": "ok",
                "runtime_ids": ids, "engines": len(installed or [])}))
            metrics_reregister("reregistered", result="ok")
            return ids, engine_by_rid, installed
        if not installed:
            # C1：无引擎为正常状态——注册成功，ids 为空。
            # Issue #3928：payload 可能含 installed=false 的存量引擎（本轮已由服务端
            # 标记 unavailable），这里仍按「无可用引擎」返回，不把它们放进心跳列表。
            log.info("re-registered with no installed engines (normal state); "
                     "stale/unavailable runtime rows were marked offline-capable")
            return [], {}, []
        log.warning("re-register returned empty ids despite installed engines")
    except CredentialRevokedError:
        raise
    except Exception as e:
        log.warning(f"re-register failed: {e}")
        # 结构化字段易被聚合检索放大，只落异常族与 errno，不落原始文本。
        log.warning("runtime_reregister_event: " + json.dumps({
            "event": "reregister_failed", "result": "failed",
            "error_type": type(e).__name__,
            "errno": getattr(e, "errno", None)}))
        metrics_reregister("reregister_failed", result="failed")
    return None


def _probe_runtimes_detail(client):
    return getattr(client, "last_register_detail", None)


def _engine_by_rid_from_register(client, ids, installed, device_name=""):
    from src.domains.runtime.engine.instances import instance_name
    _installed = installed or []
    _name_by_rid = {}
    for _rt in (_probe_runtimes_detail(client) or []):
        if isinstance(_rt, dict) and _rt.get("id") is not None:
            _name_by_rid[_rt["id"]] = str(_rt.get("name") or "").strip().lower()
    _local_by_name = {str(r.get("name") or "").strip().lower(): r for r in _installed}
    engine_by_rid = {}
    for _idx, rid in enumerate(ids):
        _nm = _name_by_rid.get(rid, "")
        _r = _local_by_name.get(_nm) if _nm else None
        if _r is None:
            # 兜底：按位置对齐（服务端未返回明细/name 未知时保持旧行为）
            _r = _installed[_idx] if _idx < len(_installed) else {}
        engine_by_rid[rid] = instance_name(_r.get("name", ""), device_name, 0)
    return engine_by_rid


_report_queue_obj = None


def _report_queue():
    global _report_queue_obj
    if _report_queue_obj is None:
        from src.domains.runtime.engine.worker_report_queue import WorkerReportQueue
        _report_queue_obj = WorkerReportQueue()
    return _report_queue_obj


async def _report_replay_loop(client):
    _interval = float(os.environ.get("GRAPE_WORKER_REPORT_REPLAY_INTERVAL", "10"))
    while True:
        try:
            from src.domains.runtime.engine.worker_report_queue import replay_pending_reports
            q = _report_queue()
            if q.size():
                await replay_pending_reports(client, q)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning(f"worker_report_queue: replay loop error: {e}")
        await asyncio.sleep(_interval)


def _liveness_heartbeat_path() -> str:
    from src.kernel.config import LOG_DIR
    return os.path.join(LOG_DIR, "worker-heartbeat")


def _touch_liveness_heartbeat() -> None:
    try:
        _path = _liveness_heartbeat_path()
        _parent = os.path.dirname(_path)
        if _parent:
            os.makedirs(_parent, exist_ok=True)
        with open(_path, "a", encoding="utf-8"):
            pass
        # open("a") + close 不保证刷新 mtime（POSIX 实测不变，Windows 同样不可依赖
        # 文件系统副作用）——daemon 判停滞只看 mtime，必须显式刷新。
        os.utime(_path, None)
    except Exception as _e:  # noqa: BLE001 - 只是给 daemon 的可观测信号
        log.debug(f"liveness heartbeat touch failed: {type(_e).__name__}: {_e}")


# Issue #5371 复审 C-1 / CS1-14：启动期判活心跳周期**与在线态同源**——
# 复用 `RUNTIME_HEARTBEAT_INTERVAL`（默认 15s，`_run_loop` 用同一个 env 取心跳间隔），
# 不另立字面量；daemon 看门狗默认 180s = 12× 默认心跳，口径见 plan §4/§5。
_STARTUP_HEARTBEAT_ENV = "RUNTIME_HEARTBEAT_INTERVAL"
# 0.05s 下限：只防 0/负值把循环打成忙等；两处（默认值分支/覆盖值分支）共用同一常量，
# 调下限只改这一处，也留住「为什么是 0.05」。
_STARTUP_HEARTBEAT_FLOOR = 0.05
_STARTUP_HEARTBEAT_DEFAULT = 15.0


def _startup_heartbeat_interval(override: float | None = None) -> float:
    if override is not None:
        return max(float(override), _STARTUP_HEARTBEAT_FLOOR)
    return max(_env_float(_STARTUP_HEARTBEAT_ENV, _STARTUP_HEARTBEAT_DEFAULT),
               _STARTUP_HEARTBEAT_FLOOR)


async def _startup_heartbeat_ticker(interval: float | None = None) -> None:
    _iv = _startup_heartbeat_interval(interval)
    while True:
        _touch_liveness_heartbeat()
        await asyncio.sleep(_iv)


@contextlib.asynccontextmanager
async def _startup_liveness():
    _touch_liveness_heartbeat()
    _task = asyncio.create_task(_startup_heartbeat_ticker())
    try:
        yield
    finally:
        # 主循环起来后由 _presence_heartbeat_loop 接手判活信号，ticker 收工。
        # 复审 CS7-07：cancel 后必须 await 收敛——只投递取消请求既不保证立即生效，
        # 也会让 ticker 里非 CancelledError 的异常成为无人取回的后台异常被静默丢弃。
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
        except Exception as _e:  # noqa: BLE001 - 心跳线程异常不该掀翻启动流程，但要出声
            log.warning(f"startup heartbeat ticker exited with error: "
                        f"{type(_e).__name__}: {_e}")


async def _presence_heartbeat_loop(client, runtime_ids, interval: float,
                                   on_heartbeat=None) -> None:
    while True:
        _touch_liveness_heartbeat()
        try:
            _resp = await client.heartbeat(runtime_ids)
            # Issue #7400：心跳回执可能携带服务端定向 bound-claim 请求
            # （wake_claims），与主循环心跳同口径吸收，避免只由主循环节拍消费时丢唤醒。
            if on_heartbeat is not None:
                on_heartbeat(_resp)
        except Exception as _e:
            log.debug(f"presence heartbeat failed (will retry): {_e}")
        await asyncio.sleep(interval)


# Issue #7186：空转时把 claim 节奏放慢到该上限 = 业务允许的最坏领取延迟（Spec R4：30s）。
# 服务端 hold 已把一轮阻塞到 30s；无 hold（多引擎/关闭/旧服务端立即返回）时客户端退避
# 也按此节律起步——两者都让 60s 空转窗口只发出 2 次请求，相对 3s 轮询基线（20 次）降 10 倍。
CLAIM_IDLE_BACKOFF_MAX_SECONDS = 30.0


def _claim_wait_seconds_env() -> float:
    # 默认 30s 与退避上限同值：hold 到期即达到空转节流节律；0 关闭 hold，退回客户端退避。
    try:
        return max(0.0, float(os.environ.get("RUNTIME_CLAIM_WAIT_SECONDS", "30")))
    except (TypeError, ValueError):
        return 30.0


def _claim_idle_interval(active: bool, poll_interval: float) -> float:
    """空转轮次后的目标间隔：有任务/满载回到 poll_interval，否则直接到上限。"""
    floor = max(float(poll_interval or 0), 0.0)
    return floor if active else max(floor, CLAIM_IDLE_BACKOFF_MAX_SECONDS)


async def _claim_directed_task(client, rid, spec, *, supports_obs_url=False,
                               prefer_fallback=False):
    """Issue #7400：对服务端定向请求执行一次 bound claim（认领即执行入口）。

    spec 携带服务端补偿投递的 expected 身份（task_id + event_seq + tag）：有 tag 走
    claim-by-tag-bound，无 tag 走 claim-bound，都是原子对号认领，不回退 FIFO。返回
    与普通 claim 同形的响应（含 ``task``），由主循环复用既有执行链。
    """
    _tid = str((spec or {}).get("task_id") or "")
    _seq = int((spec or {}).get("event_seq") or 0)
    if not _tid or not _seq:
        return None
    _tag = str((spec or {}).get("tag") or "")
    if _tag:
        return await client.claim_by_tag_bound(
            rid, _tag, expected_task_id=_tid, expected_event_seq=_seq,
            supports_obs_url=supports_obs_url, prefer_fallback=prefer_fallback)
    return await client.claim_bound(
        rid, expected_task_id=_tid, expected_event_seq=_seq,
        supports_obs_url=supports_obs_url, prefer_fallback=prefer_fallback)


async def _run_loop(client, runtime_ids, poll_interval, heartbeat_interval, max_concurrent,
                    engine_by_rid: dict | None = None, installed=None, device_name="",
                    _test_execute=None, _test_active=None, _test_active_tasks=None,
                    _test_active_task_objs=None, _execute_fn=None,
                    _test_active_run_tokens=None, claim_wait_seconds: float | None = None):
    # tid → 认领时的 started_at（执行代次 / run_token）。服务端每次回炉 + 重新派发都会刷新
    active_sessions = _test_active if _test_active is not None else set()
    active_tasks = _test_active_tasks if _test_active_tasks is not None else {}
    active_task_objs = _test_active_task_objs if _test_active_task_objs is not None else {}
    active_run_tokens = (_test_active_run_tokens if _test_active_run_tokens is not None else {})
    # Issue #7400：服务端定向 bound-claim 请求（心跳回执 wake_claims）：rid → 待认领
    # 身份列表。引擎从心跳回执取到后立即 bound claim 并执行，而不是等服务端替它认领
    # （服务端认领后本进程不会执行，任务会停在 running 悬空）。
    _wake_claims: dict[int, list[dict]] = {}
    _wake_event = asyncio.Event()

    def _absorb_wake_claims(resp) -> None:
        if not isinstance(resp, dict):
            return
        _items = resp.get("wake_claims")
        if not _items:
            return
        _added = False
        for _it in _items:
            if not isinstance(_it, dict):
                continue
            try:
                _wrid = int(_it.get("runtime_id") or 0)
            except (TypeError, ValueError):
                continue
            _wtid = str(_it.get("task_id") or "")
            try:
                _wseq = int(_it.get("event_seq") or 0)
            except (TypeError, ValueError):
                _wseq = 0
            if _wrid <= 0 or not _wtid or not _wseq:
                continue
            _lst = _wake_claims.setdefault(_wrid, [])
            if any(_x.get("task_id") == _wtid for _x in _lst):
                continue
            _lst.append({"task_id": _wtid, "event_seq": _wseq,
                         "tag": str(_it.get("tag") or "")})
            _added = True
        if _added:
            _wake_event.set()
    # 被回炉摘掉的旧执行轮标识 (tid, run_token)：旧协程稍后退出/上报时据此判定「已过期」，
    # 既不覆盖新一轮账本、也不把上一轮结果重复上报（服务端会按 run_token 409）。
    _restart_count = {}
    _stale_tokens: set = set()
    # hermes 引擎限并发 1（模型 API 分钟限流，实测并发双开 429，见 #53）——限量由
    # hermes_active_tids 承担；旧实现用 int 计数且只在正常收尾里 -= 1，
    hermes_active_tids = set()
    _requeue_cooldown = {}
    _sid_watchdog_last = 0.0
    _workspace_patrol_last = asyncio.get_running_loop().time()
    last_heartbeat = 0.0
    _empty_ids_warn_at = 0.0
    _empty_ids_warn_interval_s = _empty_ids_warn_interval()
    # 初值回拨一个间隔，让「首次满载」当轮就出日志（含父子等待提示），之后按间隔节流。
    _capacity_warn_at = -_empty_ids_warn_interval_s
    if claim_wait_seconds is None:
        claim_wait_seconds = _claim_wait_seconds_env()
    claim_wait_seconds = max(0.0, float(claim_wait_seconds or 0))

    async def _purge_active_task(tid: str) -> None:
        _obj = active_task_objs.get(tid)
        _sid = active_tasks.get(tid, "")
        _old_tok = str(active_run_tokens.get(tid, "") or "")
        if _old_tok:
            _stale_tokens.add((tid, _old_tok))
        if _obj:
            try:
                _bk = _backend_for_engine(_obj.get("_engine_name") or "")
                await asyncio.get_running_loop().run_in_executor(
                    None, _kill_stale_engine, _obj, _bk)
            except Exception as _ke:
                log.warning(f"purge {tid}: kill stale engine failed: {_ke}")
        active_sessions.discard(_sid)
        active_tasks.pop(tid, None)
        active_task_objs.pop(tid, None)
        active_run_tokens.pop(tid, None)
        try:
            _report_queue().remove(tid)
        except Exception as _qe:
            log.debug(f"purge {tid}: drop pending reports skipped: {_qe}")

    def _has_free_slot(engine_name: str = "") -> bool:
        """本 worker 是否还能再执行一个任务（领取前容量闸门，Issue #6757）。

        满载时不 claim：服务端 claim 会把任务置 running，领了不执行就是悬空。
        hermes 引擎额外限并发 1（模型 API 分钟限流，双开 429，见 #53）。
        """
        if len(active_sessions) >= max_concurrent:
            return False
        if engine_name == "hermes" and hermes_active_tids:
            return False
        return True

    def _a2a_wait_parent_hint() -> str:
        """满载时若在途含 chat 父任务，给出父子同 worker 死锁的显式线索（Issue #6757）。

        父任务占满会话槽同步等 A2A 子任务时，子任务永远拿不到槽位——仅凭
        「worker at capacity」看不出这层父子关系。据在途任务的 event_type/agent_type
        识别 chat 父任务，把「父占槽 → 子不可调度」写进日志，而不是静默死等。
        """
        for _t in active_task_objs.values():
            if (str(_t.get("event_type") or "") == "chat"
                    or str(_t.get("agent_type") or "") == "chat"):
                return ("; a chat parent task is holding a slot and may be waiting on an "
                        "a2a child — the child cannot be scheduled until a slot frees")
        return ""

    async def _requeue_claimed(tid: str, sid: str, reason: str, *,
                              run_token: str = "") -> None:
        """claim 后无法执行时统一回队，避免任务停在 running 悬空（Issue #6757）。

        各分支 reason 不同（会话冲突 / worker 容量 / hermes 串行），回队契约一致：
        - force 跳过活跃度守卫——任务刚被本 worker claim、started_at 刚写入，守卫会
          误判「仍在产出」而拒回，任务续悬空；
        - run_token 做代次守卫——回队请求重试不会误伤已重新 claim 的新一轮；
        - queue_wait 保留原始 created_at 并按连续 throttle 停放退避，杜绝领取-退回热循环。
        """
        try:
            await client.requeue(tid, force=True, run_token=run_token,
                                 queue_wait=reason)
        except Exception as e:
            log.warning(f"requeue task {tid} on {reason} failed: {e}")
        # 仅在本任务确实是该 sid 的登记者时才释放会话槽：会话冲突分支里 sid 属于
        # 另一活跃任务，误 release 会凭空放出一个槽。
        if active_tasks.get(tid) == sid:
            active_sessions.discard(sid)
        active_tasks.pop(tid, None)
        active_task_objs.pop(tid, None)
        active_run_tokens.pop(tid, None)
        hermes_active_tids.discard(tid)

    _start_worker_probe()
    # Step 4：补报队列重放后台任务（master 停机窗口完成/失败未上报，重连后自动补报）
    try:
        asyncio.create_task(_report_replay_loop(client), name="worker-report-replay")
    except Exception as e:
        log.warning(f"start report replay loop failed: {e}")
    # 在线态心跳：严格按 heartbeat_interval 刷新 last_seen。
    # 主循环里的心跳要等 claim/tags 跑完这一轮才轮到，于是 last_seen 的间隔等于主循环周期
    # （实测 18-79s，而同一端点直接压测只要 0.05s）；服务端按心跳间隔判活，漂到分钟级就是
    # 「凭据经常失联」。这里只发最小 payload 保活，日志/指标/probe/取消检查仍由主循环负责。
    asyncio.create_task(_presence_heartbeat_loop(client, runtime_ids, heartbeat_interval,
                                                 on_heartbeat=_absorb_wake_claims),
                        name="worker-presence-heartbeat")
    heartbeat_fail_streak = 0
    HEARTBEAT_FAIL_THRESHOLD = 3
    RE_REGISTER_INTERVAL = _REREGISTER_INTERVAL
    last_reregister = asyncio.get_running_loop().time()
    last_fast_discover = last_reregister
    engine_by_rid = engine_by_rid or {}
    # Issue #4082：标签探活连续失败上报器——**每个 rid 一个**（阈值内不出声防刷）。
    # 无标签是稳态、401 是配置问题、id_missing 是注册态缺失——三者都要显式可观测。
    # ⚠️ 不能用一个共享实例：同轮任一引擎成功探活会把其它引擎的连败清零，多引擎主机上
    # 告警永远不触发（PR #2066 审查 Required）。创建/回收见 tags_probe_reporter_for /
    # prune_tags_probe_reporters。
    _tags_probe_scene = (os.environ.get("GRAPE_SCENE_ID") or "").strip()
    _tags_probe_reporters: dict = {}

    def _tags_probe_reporter(rid):
        return tags_probe_reporter_for(_tags_probe_reporters, rid, scene=_tags_probe_scene)

    # 自动升级状态
    pending_upgrade = False
    upgrade_target_version = ""
    upgrade_fail_count = 0
    last_upgrade_attempt = 0.0
    last_version_check = 0.0
    _local_ver_cached = ""
    _hb_session_just_reset = False
    UPGRADE_BACKOFF_BASE = float(os.environ.get("RUNTIME_UPGRADE_BACKOFF_BASE", "60"))
    UPGRADE_BACKOFF_MAX = float(os.environ.get("RUNTIME_UPGRADE_BACKOFF_MAX", "1800"))
    UPGRADE_MAX_RETRIES = int(os.environ.get("RUNTIME_UPGRADE_MAX_RETRIES", "5"))
    VERSION_CHECK_INTERVAL = float(os.environ.get("RUNTIME_VERSION_CHECK_INTERVAL", "3600"))

    while True:
        # ---- 重注册：周期兜底（防 id 静默失效）+ 安装完成事件（SUB-60s 发现）----
        # 决策与执行单点在 _reregister_cycle，本处只搬运状态。
        now = asyncio.get_running_loop().time()
        # ---- Issue #2514：派发前 workspace 巡检（节流）----
        # worktree list 对账 + prune + 回收「无活跃任务且超 GRAPE_WORKSPACE_TTL_HOURS」的
        # 带标记残留；在跑任务 cwd 经 active_dirs 白名单保护（in-flight 工作树不误删）。
        if now - _workspace_patrol_last >= _workspace_patrol_interval():
            _workspace_patrol_last = now
            await _patrol_workspaces_active(active_task_objs)
        _rrc = await _reregister_cycle(
            client, installed, device_name, now=now,
            last_reregister=last_reregister, last_fast_scan=last_fast_discover,
            cli_version=_read_local_worker_version(),
            reregister_interval=RE_REGISTER_INTERVAL)
        last_reregister = _rrc["last_reregister"]
        last_fast_discover = _rrc["last_fast_scan"]
        if _rrc["did"] and _rrc["ok"]:
            _new_ids = _rrc["runtime_ids"]
            if _new_ids is not None:
                runtime_ids[:] = _new_ids
            if _rrc["engine_by_rid"]:
                engine_by_rid = _rrc["engine_by_rid"]
            installed = _rrc["installed"]
            heartbeat_fail_streak = 0
            # 重注册换过 id：回收消失 rid 的探活上报器（存活 rid 的连败计数保留）
            prune_tags_probe_reporters(_tags_probe_reporters, runtime_ids)

        # 同 worker 多引擎：随机打乱 rid 顺序，避免固定轮询导致排前面的引擎吃满、后面的引擎闲置
        _shuffled_rids = list(runtime_ids)
        if not _shuffled_rids and _is_cloud_worker_mode() and (now - _empty_ids_warn_at) >= _empty_ids_warn_interval_s:
            # 云 worker 没有 rid 就等于「谁都不会来领」——此前完全静默，只能靠服务端
            # 0 条 claim 反推。节流 60s，人肉看日志即可发现。
            _empty_ids_warn_at = now
            log.warning("cloud worker: runtime_ids is empty — no engine to claim; "
                        "waiting for template refresh to register cloud engines")
        random.shuffle(_shuffled_rids)
        # Issue #4082：本轮任一次 id_missing → 本轮结束后强制重注册（退避，见下方）
        _reregister_due = False
        # Issue #7186：本轮耗时决定尾部还要不要补睡——服务端 hold 已消耗的时间不重复等待。
        _round_t0 = asyncio.get_running_loop().time()
        _claimed_any = False
        # 满载跳过 claim 不是空转：退避会吃掉刚空出的并发槽，故与领取成功同样重置退避。
        _capacity_skipped = False
        # 多引擎串行 claim 时逐个 hold 会把整轮拉长到 N×hold（排后面的引擎最坏等 N×hold）；
        # 单引擎多 tag 时逐 tag 再叠加 legacy claim 同样会 (N_tags+1)×hold。因此每轮只
        # 保留一份 hold 预算，且只用在所有 tag 非阻塞探测之后（真有任务时立即返回，
        # 无任务时才阻塞一次），领取延迟不超过一个轮询周期。
        _round_claim_wait = claim_wait_seconds if len(runtime_ids) <= 1 else 0.0
        for rid in _shuffled_rids:
            try:
                _claim_resp = None
                _db_tags = []
                _probe_reason = ""
                try:
                    # Issue #4082：探活带失败归因（id_missing 不发请求 / no_tags /
                    # unauthorized / not_found），不再 `except: tags=[]` 吞掉一切。
                    # 测试 Fake / 旧客户端无 probe_tags 时回落 get_tags（无归因）。
                    _probe = getattr(client, "probe_tags", None)
                    if _probe is not None:
                        _db_tags, _probe_reason = await _probe(rid)
                    else:
                        _db_tags = await client.get_tags(rid)
                except Exception as _pe:
                    _db_tags, _probe_reason = [], "network"
                    log.warning(f"runtime tags probe rid={rid} error: {_pe}")
                if _handle_tags_probe_result(_tags_probe_reporter(rid), rid, _probe_reason,
                                             engine_by_rid.get(rid, "")):
                    _reregister_due = True
                if _probe_reason == "id_missing":
                    # id 非法时 claim/claim_by_tag 同样会被守卫拦下（零 HTTP），
                    # 本轮直接换下一个 rid，重注册由本轮末尾统一触发（退避）
                    continue
                # Issue #6757：满载不 claim——claim 会把任务置 running，领了却执行不了
                # 就是悬空。闸门放在探活之后：满载期间仍逐轮上报 tag/健康，避免调度侧
                # 以探活新鲜度误判本引擎不健康。节流日志避免每轮 poll 刷屏。
                if not _has_free_slot(engine_by_rid.get(rid, "")):
                    _capacity_skipped = True
                    if now - _capacity_warn_at >= _empty_ids_warn_interval_s:
                        _capacity_warn_at = now
                        log.info(
                            f"worker at capacity (sessions {len(active_sessions)}/{max_concurrent}, "
                            f"hermes_active={len(hermes_active_tids)}), skip claim this round"
                            + _a2a_wait_parent_hint())
                    continue
                # Issue #7400：先处理服务端随心跳下发的定向 bound-claim 请求——
                # 补齐「服务端判死前补偿」的最后一公里：补偿只投递 expected 身份，
                # 由本引擎原子认领并走下方既有执行链；认领成功就不再走普通 claim。
                for _spec in _wake_claims.pop(rid, []):
                    try:
                        _wresp = await _claim_directed_task(
                            client, rid, _spec,
                            supports_obs_url=_OBS_SUPPORT, prefer_fallback=_OBS_FALLBACK)
                    except Exception as _we:
                        log.warning(f"directed bound claim rid={rid} "
                                    f"task={_spec.get('task_id')} failed: {_we}")
                        _wresp = None
                    if _wresp and _wresp.get("task"):
                        _claim_resp = _wresp
                        log.info(f"task {(_wresp.get('task') or {}).get('id')} claimed via "
                                 f"directed bound claim (rid={rid}, Issue #7400)")
                        break
                if _db_tags and not (_claim_resp and _claim_resp.get("task")):
                    for _tag in _db_tags:
                        # tag 探测保持非阻塞：逐 tag hold 会把一轮拉长到 N_tags×hold。
                        _resp = await client.claim_by_tag(rid, _tag,
                                                          supports_obs_url=_OBS_SUPPORT,
                                                          prefer_fallback=_OBS_FALLBACK,
                                                          wait_seconds=0.0)
                        if _resp and _resp.get("task"):
                            _claim_resp = _resp
                            break
                        # 无 task 但有 scan_request → 也要处理（空闲扫描）
                        if _resp and _resp.get("scan_request") and not _claim_resp:
                            _claim_resp = _resp
                if not _claim_resp or not _claim_resp.get("task"):
                    # 全部 tag 均无任务时才用掉本轮唯一的 hold 预算。
                    _legacy_wait = (_round_claim_wait
                                    if not (_claim_resp and _claim_resp.get("scan_request"))
                                    else 0.0)
                    _legacy_resp = await client.claim(rid, supports_obs_url=_OBS_SUPPORT,
                                              prefer_fallback=_OBS_FALLBACK,
                                              wait_seconds=_legacy_wait)
                    if _legacy_resp and _legacy_resp.get("task"):
                        _claim_resp = _legacy_resp
                    elif _legacy_resp and _legacy_resp.get("scan_request") and not _claim_resp:
                        _claim_resp = _legacy_resp
            except CredentialRevokedError:
                # Issue #3878：claim/claim_by_tag 的 401 同样是凭据失效——此前被下方
                # 兜底 except 当普通 claim 失败吞掉（streak+1 → 强制重注册 → 又 401，
                # 无限循环）。与 _reregister_cycle 同口径：落终态（幂等）+ 置全局
                # 事件，本轮剩余 rid 不再发请求，由循环体的既有检查统一退出进程。
                _note_credential_invalid(client, device_name, installed,
                                        reason="401 on claim")
                _credential_revoked.set()
                break
            except Exception as e:
                if isinstance(e, RuntimeIdMissingError):
                    # Issue #4082：claim/claim_by_tag 守卫命中（非法 id 零 HTTP）——
                    # 归因为 id_missing 并标记本轮结束后强制重注册（退避）
                    _handle_tags_probe_result(_tags_probe_reporter(rid), rid, "id_missing",
                                              engine_by_rid.get(rid, ""))
                    _reregister_due = True
                    continue
                log.warning(f"claim rid={rid} failed: {e}")
                heartbeat_fail_streak += 1
                continue
            if _claim_resp and _claim_resp.get("scan_request"):
                try:
                    _engine_name = engine_by_rid.get(rid, "")
                    _engine_type = _backend_for_engine(_engine_name)
                    _skill_details = _scan_local_skills_with_detail(_engine_type)
                    await client.report_skills(rid, _skill_details)
                    log.info(f"skill scan completed for rid={rid}, reported {len(_skill_details)} skills")
                except Exception as _se:
                    log.warning(f"skill scan failed for rid={rid}: {_se}")
            task = (_claim_resp or {}).get("task") if _claim_resp else None
            if not task:
                continue
            _claimed_any = True
            tid = task.get("id", "")
            e = engine_by_rid.get(rid, "")
            if tid in active_tasks:
                # 代次比对：run_token = 认领结果的 started_at，服务端每次回炉 + 重新派发
                # 都会刷新它。代次变了说明本地这条是上一个执行轮的残留（孤儿），杀掉重启；
                # 代次没变则维持原语义「已在跑，跳过」（守住 seq#1477 的 claim 死循环）。
                _rt_new = str((task or {}).get("started_at") or "")
                _rt_old = str(active_run_tokens.get(tid, "") or "")
                if _rt_new and _rt_old and _rt_new != _rt_old:
                    if _restart_count.get(tid, 0) >= 2:
                        log.warning(f"task {tid} re-dispatched again (run_token {_rt_old} -> "
                                    f"{_rt_new}), restart cap reached, skip")
                        continue
                    _restart_count[tid] = _restart_count.get(tid, 0) + 1
                    log.warning(f"task {tid} re-dispatched (run_token {_rt_old} -> {_rt_new}), "
                                f"purge stale engine and restart (restart #{_restart_count[tid]})")
                    await _purge_active_task(tid)
                else:
                    log.debug(f"task {tid} already active, skip")
                    continue
            # 并发槽 key 与服务端 claim 串行粒度一致（multi-issue-isolation-design.md §3.3）：
            # 有关联 Issue → 按 issue_session_id（跨 Issue 并行）；无（#0/旧任务）→ 回退 agent_session_id。
            # 修复：此前一律用 agent_session_id，导致不同 Issue 的任务在客户端被误判冲突拒收
            #       （服务端已放行并标记 dispatched，客户端却 skip → 任务悬空卡死，见 seq#622）。
            sid = task.get("issue_session_id") or task.get("agent_session_id") or ""
            _run_token = str(task.get("started_at") or "")
            # 三态可观测之一：claimed（已领取，尚未进入执行）。executing 在执行启动成功后
            # 打印，queued 由各 requeue 分支打印回队原因——三态口径对齐。
            log.info(f"task {tid} claimed: rid={rid} engine={e or '-'} sid={sid or '-'}")
            if sid in active_sessions:
                # 幽灵占位止血（Issue #6746）：sid 在槽上但已无活跃任务占据——
                # 判定依据是登记表而非 active_sessions 本身（登记与加槽非原子，
                # 只看槽位会把刚加槽的任务误清）。清掉后本任务可正常接管。
                _occupants = [t for t, s in list(active_tasks.items()) if s == sid]
                _live = [t for t in _occupants
                         if t in active_task_objs and t in active_run_tokens]
                if not _live:
                    active_sessions.discard(sid)
                    log.warning(f"claim conflict: session {sid} has no live task "
                                 f"(ghost slot, occupants={_occupants}), clear stale slot "
                                 f"and take over task {tid}")
                else:
                    # D9 串行槽：同 session 已有【另一个】活跃任务，跳过（服务端 claim 已排除，防御双保险）。
                    # 回滚任务为 queued，避免 dispatched 悬空（skip 后无人执行也不重新排队）。
                    # 冷却：同 sid 60s 内只 requeue 一次，避免每轮 poll(3s) 都 claim→requeue 空转
                    # 饿死后面的任务（seq#1477 chat 任务空转 20min 阻塞 SRE）。
                    _now = asyncio.get_running_loop().time()
                    _last = _requeue_cooldown.get(sid, 0)
                    if _now - _last < 60:
                        # 冷却期也必须回滚：服务端 claim 已把任务置 running，直接 continue 会让它
                        # 永久悬空（事件 #9733：第一次冲突 requeue → 3s 后再 claim 到 → 冷却期
                        # continue → 任务停在 running / runtime_session_id 空 / 零输出）。
                        # 冷却只抑制日志与重置计时，不是用来跳过回滚。
                        await _requeue_claimed(tid, sid, _SESSION_BUSY_QUEUE_REASON,
                                               run_token=_run_token)
                        continue
                    _requeue_cooldown[sid] = _now
                    log.warning(f"claim conflict: session {sid} busy, requeue task {tid}")
                    await _requeue_claimed(tid, sid, _SESSION_BUSY_QUEUE_REASON,
                                           run_token=_run_token)
                    continue
            # Issue #6757：claim 已把任务置 running。容量/引擎限并发二次校验不通过时
            # 必须回队而不能 continue——否则任务停在 running，无人执行也不重排（悬空）。
            # 与上面的会话冲突分支共用 _requeue_claimed，仅 reason 区分现场。
            _block_reason = ""
            if len(active_sessions) >= max_concurrent:
                _block_reason = "worker_capacity"
            elif e == "hermes" and hermes_active_tids:
                # hermes 引擎限并发 1（模型 API 分钟限流，双开实测 429 → 假完成，见 #53）
                _block_reason = "hermes_serial"
            if _block_reason:
                _pc_hint = ""
                if str(task.get("event_type") or "") == "a2a_event":
                    # 父子同 worker 同步等待的显式提示：父任务占住槽位同步等 A2A 子任务时，
                    # 子任务拿不到槽位就会无日志死等；这里至少把「父占槽 → 子不可调度」
                    # 这一事实写进日志，而不是静默悬空。
                    _pc_hint = ("; if a parent task on this worker is synchronously waiting "
                                "for this a2a child, it cannot be scheduled until a slot frees")
                log.warning(
                    f"claimed task {tid} cannot execute ({_block_reason}: sessions "
                    f"{len(active_sessions)}/{max_concurrent}), requeue{_pc_hint}")
                await _requeue_claimed(tid, sid, _WORKER_CAPACITY_QUEUE_REASON,
                                       run_token=_run_token)
                continue
            active_sessions.add(sid)
            active_tasks[tid] = sid
            task["_engine_name"] = e
            task["_claim_time"] = asyncio.get_running_loop().time()
            active_task_objs[tid] = task
            active_run_tokens[tid] = str((task or {}).get("started_at") or "")
            if e == "hermes":
                hermes_active_tids.add(tid)

            async def _wrap_inner(t=task, _tid=tid, s=sid, e=engine_by_rid.get(rid, "")):
                # Issue #516 M1 / #5165：超时上限单一来源见 timeout_policy.resolve_policy——
                # 任务 env > per-skill/per-repo 显式配置 > 全局 env > 档位基准 × 倍率，
                # 档位驱动与 executor 静默窗口、fail 归因同源。
                from src.domains.runtime.engine.task_timeout import (timeout_retry_count,
                                                      retry_backoff_sec)
                # Issue #5165：任务超时与静默窗口同源（timeout_policy）——档位倍率真实
                # 驱动看门狗超时（standard/long/xlong/max），不再走独立 agent-default 链路，
                # 避免 fail 归因（tier）与真实执行值分叉。
                from src.domains.runtime.engine.timeout_policy import resolve_policy as _resolve_policy
                _to_policy = _resolve_policy(task=t)
                task_timeout = float(_to_policy["task_timeout"])
                _timeout_src = str(_to_policy.get("task_timeout_source") or "")
                # Issue #516 M2：超时失败有限次自动重试（默认 1 次，可配置禁用）
                _retry_max = timeout_retry_count(t)
                _retry_backoff = retry_backoff_sec()
                # 立即标记 running（不等引擎首个事件）：hermes chat -q 冷启动+模型响应
                # 常 >120s 才产出首个事件，保持 dispatched 会被服务端 120s 回收逻辑
                # 误判未执行 → 回收重跑循环（attempts 累加 3 次直接 failed，实测 #49 100042）。
                # 引擎启动失败由 fail_task 收尾（running → failed），无悬空风险。
                # task_start 重试（3次/1s间隔）：网络抖动时静默失败会导致任务留在 dispatched
                # 被服务端 300s 回收 → 重跑循环 → 最终"回收超限"failed（实测今天 11/29 失败因此）。
                _start_ok = False
                for _start_attempt in range(3):
                    try:
                        _start_result = await client.task_start(_tid)
                        if _start_result is not None:
                            _start_ok = True
                            break
                    except Exception as _se:
                        log.warning(f"task_start attempt {_start_attempt+1}/3 for {_tid} failed: {_se}")
                    if _start_attempt < 2:
                        await asyncio.sleep(1)
                if not _start_ok:
                    log.warning(f"task_start 3 attempts all failed for {_tid}, failing task to avoid dispatched stall")
                    try:
                        await client.fail(_tid, "task_start failed after 3 retries (network error)")
                    except Exception:
                        pass
                    return
                # 三态可观测之二：executing（真正开始执行）。与 claimed 日志配对，
                # claimed 后长时间没有这条即「已领取未执行」，可按日志搜出来告警。
                log.info(f"task {_tid} executing: engine={e or '-'} sid={s or '-'}")
                # 哨兵：区分「真的超时」与「执行函数返回 None」。旧实现两者共用
                # None，导致 2 秒就结束的任务被上报成 "task timed out after 7200.0s"，
                # 真实原因（引擎根本没给结果）被这句假超时掩埋。
                _TIMED_OUT = object()
                _result = _TIMED_OUT
                _timeout_attempts = 0
                _timeout_reason = ""
                _timeout_snapshot = {}
                try:
                    if _test_execute is not None:
                        await _test_execute(client, t, e)
                    elif _execute_fn is not None:
                        # [沙箱迁移] cloud_worker 注入的云沙箱执行函数（与 _test_execute 同位）。
                        # Issue #5471（QA 复审 Required）：云沙箱路径同样接入外层进度感知
                        # 看门狗——此前直接 await，无 total_budget / phase / timeout_reason，
                        # 长 QA 走云路径时 AC1/AC4 覆盖不到；cloud_worker 的
                        # ``max_exec_seconds`` 同步改用 total_budget（见 _cloud_execute_task）。
                        # 云沙箱不做多 attempt 重跑（执行函数自带沙箱生命周期），只施加
                        # 同一总预算硬上限与终态归因。
                        _cloud_budget = _to_policy.get("total_budget")
                        _cloud_policy = dict(_to_policy)
                        _cloud_policy["total_budget"] = (
                            float(task_timeout) if _cloud_budget is None
                            else float(_cloud_budget))
                        try:
                            _result = await _await_exec_with_progress(
                                _execute_fn(client, t, e),
                                task_id=_tid,
                                task_timeout=task_timeout,
                                policy=_cloud_policy)
                        except asyncio.TimeoutError as _te:
                            _timeout_attempts = 1
                            _timeout_reason = str(_te.args[0]) if _te.args else ""
                            _timeout_snapshot = dict(
                                getattr(_te, "timeout_snapshot", None) or {})
                            log.warning(
                                f"cloud task {_tid} timed out after {task_timeout}s "
                                f"(source={_timeout_src}, "
                                f"reason={_timeout_reason or 'timeout'}), "
                                f"killing sandbox and failing")
                            _kill_stale_engine(t, _backend_for_engine(e))
                            record_task_term_cause(
                                _tid, "task_timeout",
                                f"cloud watchdog kill after {task_timeout}s")
                            _result = _TIMED_OUT
                    else:
                        # timeout 只保护流式执行阶段，complete/fail 在 timeout 外处理。
                        # Issue #516 M2：超时失败有限次自动重试——每次超时 kill 引擎 →
                        # 退避 → 从 checkpoint 快照续跑（_execute_task 内注入续跑上下文）；
                        # 重试耗尽仍超时才走 fail 路径。
                        # Issue #5471：总预算跨 attempt 共享扣减——退避与上一轮耗时
                        # 均计入同一 wall-clock 截止点，避免每次重试重置满额预算
                        # （max 档 2 次 × 7200s = 8×基准，突破 Spec §四 4× 硬顶）。
                        _loop_time = asyncio.get_running_loop().time
                        _raw_total = _to_policy.get("total_budget")
                        if _raw_total is None:
                            _raw_total = task_timeout
                        try:
                            _total_budget = float(_raw_total)
                        except (TypeError, ValueError):
                            _total_budget = float(task_timeout)
                        _budget_deadline = _loop_time() + _total_budget
                        for _attempt in range(1, _retry_max + 2):
                            if _attempt > 1:
                                _remaining = _budget_deadline - _loop_time()
                                # Issue #5471（QA 复审 Required）：预算耗尽或退避
                                # 会跨过截止点时不再发起新 attempt（否则退避后
                                # 立即以 0 预算终态，白等一个 backoff 且日志误导）。
                                if _remaining <= 0 or _remaining <= _retry_backoff:
                                    log.warning(
                                        f"task {_tid} skip timeout auto-retry "
                                        f"{_attempt - 1}/{_retry_max}: remaining "
                                        f"budget {_remaining:.3f}s <= backoff "
                                        f"{_retry_backoff}s (exhausted/crossing deadline)")
                                    break
                                log.info(f"task {_tid} timeout auto-retry {_attempt - 1}/{_retry_max}"
                                         f" (backoff {_retry_backoff}s, remaining "
                                         f"{_remaining:.1f}s, resume from checkpoint)")
                                await asyncio.sleep(_retry_backoff)
                                t["_grape_resume_attempt"] = _attempt
                            try:
                                # Issue #5471：分段等待 + 进度感知续跑——有持续进度时
                                # 不因基础预算到期直接 kill，仅静默窗口无输出或总预算
                                # 耗尽才判超时（替代旧 asyncio.wait_for 单次等待）。
                                _attempt_policy = dict(_to_policy)
                                _attempt_policy["total_budget"] = max(
                                    0.0, _budget_deadline - _loop_time())
                                _result = await _await_exec_with_progress(
                                    _execute_task(client, t, e),
                                    task_id=_tid,
                                    task_timeout=task_timeout,
                                    policy=_attempt_policy)
                                break
                            except asyncio.TimeoutError as _te:
                                _timeout_attempts = _attempt
                                _timeout_reason = str(_te.args[0]) if _te.args else ""
                                _timeout_snapshot = dict(
                                    getattr(_te, "timeout_snapshot", None) or {})
                                _remaining = _budget_deadline - _loop_time()
                                _will_retry = (_attempt <= _retry_max
                                               and _remaining > 0
                                               and _remaining > _retry_backoff)
                                log.warning(
                                    f"task {_tid} timed out after {task_timeout}s (attempt "
                                    f"{_attempt}/{_retry_max + 1}, source={_timeout_src}, "
                                    f"reason={_timeout_reason or 'timeout'}), killing "
                                    f"child processes and failing" +
                                    (", will retry" if _will_retry else ""))
                                _kill_stale_engine(t, _backend_for_engine(e))
                                if _will_retry:
                                    from src.domains.runtime.engine.worktree_guard import (
                                        wip_snapshot_for_task,
                                    )
                                    wip_snapshot_for_task(
                                        t, token=_get_task_token(t),
                                        remap=_remap_cwd)
                                # Issue #4448：超时终止点登记 cause（done 上报带因；
                                # 超时走 fail(-1) 路径时由下方上报点显式清理登记）
                                record_task_term_cause(
                                    _tid, "task_timeout",
                                    f"watchdog kill after {task_timeout}s (attempt {_attempt})")
                                _result = _TIMED_OUT
                            finally:
                                # MR-2：task.execute span 收口（本轮执行结束，含超时路径）
                                _es = t.pop("__exec_span__", None)
                                if _es is not None:
                                    try:
                                        _es.set_attribute("task.attempt", _attempt)
                                        _es.end()
                                    except Exception:
                                        pass
                except CredentialRevokedError:
                    # 凭据吊销——_execute_task 已杀引擎清理。置全局 Event 让主循环
                    # 下一轮退出进程（_wrap 是 create_task，异常不穿透主循环）。
                    log.error(f"task {_tid}: credential revoked, signaling main loop to exit")
                    _credential_revoked.set()
                    return
                except Exception as _exec_err:
                    # 兜底：任何未预期异常（如 skill 物化降级路径的 NameError）都必须
                    # 自报失败，否则任务停在 running → orphan 回收 → attempts cap 判死，
                    # 对外表现为 "possible self-restart loop"，真实原因被掩埋。
                    log.error(f"task {_tid}: execution crashed: {type(_exec_err).__name__}: {_exec_err}")
                    try:
                        await client.fail(_tid, f"execution crashed: {type(_exec_err).__name__}: {_exec_err}")
                    except Exception as _fe:
                        log.warning(f"task {_tid}: fail report after crash failed: {_fe}")
                    return
                # 在 timeout 外处理 complete/fail（网络重试不触发 timeout 覆盖完成状态）
                # Step 4：完成/失败先入补报队列（ms master 停机窗口不丢），ack 后出队
                _run_token = (t or {}).get("started_at") or ""
                # Issue #1011：上报 v2——任务行 engine_uid 快照随上报（v2-first/v1-fallback）
                _task_engine_uid = str((t or {}).get("engine_uid") or "").strip().lower()

                async def _do_report(kind: str, text: str, exit_code: int, **kw):
                    # 完成与失败终态都要带降级前缀：跨作用域从 task 取降级 env。
                    try:
                        from src.domains.runtime.engine.prerender_skip import (
                            annotate_task_result_text,
                        )
                        text = annotate_task_result_text(t, text)
                    except Exception as _ann_e:
                        log.warning(f"task {_tid}: prerender degrade annotation failed: {_ann_e}")
                    _cur_tok = str(active_run_tokens.get(_tid, "") or "")
                    if (_tid, _run_token) in _stale_tokens or (_run_token and _cur_tok and _cur_tok != _run_token):
                        log.info(f"task {_tid}: drop stale report {kind} "
                                 f"(run_token {_run_token} != current {_cur_tok})")
                        return
                    q = _report_queue()
                    q.add({"task_id": _tid, "status": kind, "result_text": text,
                           "exit_code": exit_code, "run_token": _run_token,
                           "session_id": kw.get("session_id", ""),
                           "work_dir": kw.get("work_dir", ""),
                           "engine": kw.get("engine", e),
# Issue #5281：一手错误帧随补报条目持久化，重放时同样透传
                           "task_errors": kw.get("task_errors") or [],
                           # Issue #4802 / 复审 Optional-3：error_code 随补报条目持久化，
                           # 否则重放会丢掉枚举归因（只剩文本），failure_info 无法按枚举聚合。
                           "error_code": str(kw.get("error_code") or ""),
                           "write_denied": bool(kw.get("write_denied")),
                           "engine_uid": _task_engine_uid})
                    q.mark_inflight(_tid)
                    try:
                        if kind == "failed":
                            resp = await client.fail(_tid, text, exit_code=exit_code, run_token=_run_token,
                                                     engine_uid=_task_engine_uid,
                                                     error_code=str(kw.get("error_code") or ""),
                                                     # Issue #6445：无 assistant 文本的失败
                                                     # 只能靠结构化帧送达分类码。
                                                     task_errors=kw.get("task_errors") or [])
                        else:
                            resp = await client.complete(_tid, text, exit_code, run_token=_run_token,
                                                         engine_uid=_task_engine_uid, **kw)
                    except Exception:
                        return
                    finally:
                        q.clear_inflight(_tid)
                    if resp is not None:
                        q.remove(_tid)

                if _test_execute is None:
                    try:
                        # [PR #2744 复审 Required-1 判据同源] 云端结果经 _execute_fn 注入回流
                        # 到本循环：判据与 cloud_worker 共用 result_flags.result_is_error
                        # （收到 error 帧即失败），不再只看 `_error` 真值——否则只置
                        # `_error_frame` 的结果会落到下方 no done event 兜底（#4802 原症状）。
                        if _result_is_error(_result):
                            # Issue #4449：worker 已把任务回队（容量预检超限排队 /
                            # 建箱容量类失败待退避重试）。此时再上报 failed 会把
                            # 回队后的任务判死（或将另一个执行代次的终态写坏），必须跳过。
                            # Issue #4448：fail 路径文本已自带归因（"task terminated by server"），
                            # 登记在此消费清理，防陈旧登记泄漏到同 id 后续任务；跳过上报
                            # （已回队）同样消费清理，避免登记跟着下一轮执行代次泄漏。
                            take_task_term_cause(_tid)
                            if _result.get("_skip_terminal"):
                                _skip_terminal = True
                            else:
                                _skip_terminal = (bool(_result.get("_requeued"))
                                                  and bool(_result.get("_infra")))
                            if _skip_terminal:
                                log.info(f"task {_tid}: skip terminal report, task requeued "
                                         f"(reason={_result.get('_error', '')[:120]})")
                            else:
                                # Issue #4802：失败原因同源提取（`_error` 缺省时按
                                # `_error_frame` 合成非空原因，不再产出空文案）；
                                # 若同时带 stderr 尾部则复用既有 hint 规则追加（先脱敏）。
                                _err_msg = _result_failure_reason(_result)
                                _stderr_hint = _failure_stderr_hint(_result)
                                if _stderr_hint and _stderr_hint not in _err_msg:
                                    _err_msg = f"{_err_msg} | stderr: {_stderr_hint}"
                                # 复审 Optional-3：error_code（枚举白名单）随 fail 透传，
                                # 服务端回填 failure_info，可枚举归因而非仅靠文本匹配。
                                await _do_report("failed", _err_msg, -1,
                                                 error_code=_result.get("_error_code"),
                                                 task_errors=_report_error_evidence(_result))
                        elif _result is _TIMED_OUT:
                            # 超时：透传负数 exit_code，服务端死 session 检测（连续3次负数）才能触发。
                            # Issue #516 M2：保留 "timed out after" 签名（M3 观测聚合依赖），
                            # 追加尝试数（含自动重试）便于排障。
                            # Issue #5165：失败文案带超时归因（档位 / 静默窗口 / 任务类型）
                            # 与可续跑工作快照（worktree diff / todo）；归因值由
                            # timeout_policy 单一来源解析，避免与 executor 实际窗口分叉。
                            _ps_txt = ""
                            _exec_phase = "execution"
                            try:
                                from src.domains.runtime.engine.checkpoint import (
                                    TaskCheckpoint, checkpoint_progress_phase)
                                from src.domains.runtime.engine.timeout_policy import (
                                    render_progress_snapshot_text)
                                _exec_phase = checkpoint_progress_phase(_tid) or "execution"
                                _snap = TaskCheckpoint(_tid).load() or {}
                                _ps_txt = render_progress_snapshot_text(
                                    _snap.get("progress_snapshot")) or ""
                            except Exception:
                                _ps_txt = ""
                            try:
                                from src.domains.runtime.engine.timeout_policy import (
                                    build_timeout_failure_message)
                                # Issue #5165（QA 五轮 AC3）：不传 env（None）——任务 env
                                # 由 task 内的 env 字段读取，进程 env 走 os.environ，
                                # 与看门狗 / 注入路径同源；传 {} 会静默忽略部署级配置。
                                _to_msg = build_timeout_failure_message(
                                    t, task_timeout,
                                    attempts=_timeout_attempts,
                                    retries=_retry_max,
                                    snapshot_text=_ps_txt,
                                    phase=_exec_phase,
                                    timeout_reason=_timeout_reason,
                                    timeout_snapshot=_timeout_snapshot)
                            except Exception:
                                _to_msg = f"task timed out after {task_timeout}s"
                                if _timeout_attempts > 1:
                                    _to_msg += (f" (attempts: {_timeout_attempts}, "
                                                f"retries: {_retry_max})")
                                _to_msg += f", phase={_exec_phase}"
                                if _timeout_reason:
                                    _to_msg += f", timeout_reason={_timeout_reason}"
                                if _ps_txt:
                                    _to_msg += "\n" + _ps_txt
                            # Issue #4448：超时语义已由 "timed out after" 签名承载（服务端
                            # classify_phase → timeout），登记消费清理防泄漏
                            take_task_term_cause(_tid)
                            _timeout_diag = {
                                "error_code": "TASK_TIMEOUT",
                                "phase": _exec_phase,
                                "message": _to_msg,
                            }
                            from src.domains.runtime.engine.timeout_policy import (
                                TIMEOUT_SNAPSHOT_KEYS as _timeout_snapshot_keys,
                            )
                            for _k in _timeout_snapshot_keys:
                                if _timeout_snapshot.get(_k) is not None:
                                    _timeout_diag[_k] = _timeout_snapshot[_k]
                            await _do_report(
                                "failed", _to_msg, -1,
                                error_code="TASK_TIMEOUT",
                                task_errors=[_timeout_diag])
                        elif _result is None:
                            # 执行函数正常返回 None：引擎没有产出任何结果（未启动、提前
                            # 退出、沙箱执行函数没回包）。这不是超时，以前会被报成
                            # "task timed out after {N}s"，把真实原因彻底掩埋。
                            _eng = str(e or "").strip() or "unknown"
                            await _do_report(
                                "failed",
                                f"task produced no result (engine={_eng}, no output, "
                                f"no exit code reported)", -1)
                        elif isinstance(_result, dict) and "exit_code" in _result:
                            _exit = _result.get("exit_code", 0)
                            _text = _result.get("text", "")
                            _errs = _result.get("errors") or []
                            _self_reported_error = bool(_result.get("self_reported_error"))
                            # Issue #6696：信号终止归因的唯一生产点是 executor，error_frames
                            # 与 errors 摘要由收口消费。
                            # 一手错误帧与合成诊断结构化分列上报：收口据结构判断
                            # 完成证据，不对诊断文本做匹配。
                            _task_errors_report = _report_error_evidence(_result)
                            # exit_code=0 + 有文本 → 成功（含中间 error 告警）
                            # exit_code=0 + 无文本 + 有 error → 失败（引擎吞错如 IAM 报错）
                            # exit_code!=0 + 无文本 → 失败（崩溃/超时/启动失败）
                            # exit_code!=0 + 有文本 → 交服务端 complete_task 判断（有结构化输出覆盖逻辑）
                            if _exit == 0 and not _text and _errs:
                                await _do_report("failed", f"engine errors: {'; '.join(_errs[:3])}", _exit,
                                                 task_errors=_task_errors_report)
                            elif _exit != 0 and not _text:
                                # seq#559 排障盲点：errors 空时 fail 消息只剩空壳
                                # （"engine exit_code=-1, errors: "），真实原因不可见。
                                # 兜底拼 stderr（引擎快速失败时常有启动报错）；
                                # 仍无线索时明确标注 errors 为空，提示查 worker 日志。
                                # issue #416：stderr hint 保尾 2000B（崩溃栈在末尾），
                                # 旧 [:200] 保头会把尾巴上的崩溃栈截掉。
                                # PR #2744 复审 Optional-2：同一尾部 hint 规则统一走
                                # _failure_stderr_hint（先脱敏再取尾），避免两条执行面
                                # 一条打码一条直拼的分叉。
                                _stderr_hint = _failure_stderr_hint(_result)
                                _msg = f"engine exit_code={_exit}, errors: {'; '.join(_errs[:3])}"
                                if not _errs and _stderr_hint:
                                    _msg += f" | stderr: {_stderr_hint}"
                                elif not _errs:
                                    _msg += " (engine reported no error details; check worker logs)"
                                # Issue #4448：负数退出码（信号终止）→ fail 文本带可区分
                                # cause 前缀（登记值优先，无登记兜底 unknown_termination）。
                                # Issue #6128：引擎自报错误（stopReason=error）改用
                                # self_reported_error 标记，不合成 SIGHUP。
                                if _self_reported_error:
                                    _msg = apply_self_reported_error_to_report(
                                        _tid, _exit, _msg, _errs)
                                else:
                                    _msg = apply_term_cause_to_report(_tid, _exit, _msg, _errs)
                                await _do_report("failed", _msg, _exit,
                                                 # 无 assistant 文本：文案可能只有快照错误
                                                 # （无 ProviderError 标记），分类码随帧送达
                                                 # 服务端，空响应恢复才不依赖文本判据。
                                                 task_errors=_task_errors_report)
                            else:
                                # Issue #4448：exit!=0 有文本（引擎被 SIGTERM 后产出 done）
                                # → 文本前置 cause 标签；服务端 parse_agent_output_json 为
                                # regex 搜索式解析，前置不破坏结构化收尾识别（有完整收尾
                                # 时 override completed，cause 前缀不影响结论展示）
                                if _self_reported_error:
                                    _text = apply_self_reported_error_to_report(
                                        _tid, _exit, _text, _errs)
                                else:
                                    _text = apply_term_cause_to_report(_tid, _exit, _text, _errs)
                                # Issue #6696：归因只经 error_frames 结构化帧与
                                # failure_info 承载，不追加到 result_text——尾部散文会让
                                # parse_agent_output_json 解析失败，结构化结论随之被
                                # _revive_to_success 丢弃并重跑（违反 #4448）。
                                # Issue #5281：exit!=0 但产出文本时，error 帧此前只进
                                # cause 前缀、随即丢弃 → 服务端 failure_info 只能拿到进度
                                # 叙述。此处把一手错误帧随 complete 上报，收口据此写失败原因。
                                # Issue #5370：codearts 拒绝写证据 + 无 git 改动/commit →
                                # 零产出不得记纯成功。判定在工作区所在节点（本机）完成，
                                # 随 complete 上报 write_denied，服务端复用 delivery_verify
                                # 的 fail-closed 结构改记 codearts_write_denied。
                                _write_denied = False
                                # PR #2879 QA 第 2 轮新观察 1：PR 订阅任务（伪 issue_id
                                # #pr_<n>）与 direct 侧 evt._pr_sub_pr_number 豁免同口径——
                                # 该类任务只回帖交付、工作区天然不产生 commit，按「零产出」
                                # 判会误杀（worker/direct 双口径必须一致）。
                                from src.domains.runtime.engine.delivery_verify import (
                                    is_pr_subscription_issue_id)
                                if ((t.get("agent_type") or "") == "coding"
                                        and not is_pr_subscription_issue_id(t.get("issue_id"))):
                                    try:
                                        from src.domains.runtime.engine.delivery_verify import (
                                            detect_codearts_write_denied)
                                        # CS4-09（PR #2851 双轨第 4 轮 Required，
                                        # #2879 未随迁）：判定内部最多 4 次同步
                                        # subprocess.run（单次超时 10s），直接在事件
                                        # 循环里跑最坏阻塞 ~40s——并发 20/心跳 15s
                                        # 同循环全被拖住。卸载到线程池，fail-closed
                                        # 语义不变（异常仍回落 False）。
                                        _wd = await asyncio.to_thread(
                                            detect_codearts_write_denied,
                                            _text, t.get("cwd") or "", e,
                                            since=(t.get("started_at") or ""))
                                        _write_denied = bool(_wd.get("denied"))
                                    except Exception as _wde:
                                        log.warning(f"task {_tid}: write-denied detection failed: {_wde}")
                                        _write_denied = False
                                await _do_report("completed", _text, _exit,
                                                 session_id=_result.get("oc_session_id", ""),
                                                 work_dir=t.get("cwd") or ".", engine=e,
                                                 task_errors=_task_errors_report,
                                                 write_denied=_write_denied)
                        else:
                            # Issue #4802：兜底消息附 result.keys()/sandbox_id 上下文，
                            # 保留 no done event 关键词以兼容既有看板/检索。
                            await _do_report(
                                "failed", _format_no_done_event_message(_result), -1)
                    except Exception as _ce:
                        log.warning(f"task {_tid} complete/fail callback error: {_ce}")

            async def _wrap(t=task, _tid=tid, s=sid, e=engine_by_rid.get(rid, "")):
                _my_token = str(active_run_tokens.get(_tid, "") or "")
                _my_key = (_tid, _my_token)
                try:
                    await _wrap_inner(t=t, _tid=_tid, s=s, e=e)
                finally:
                    if _my_key in _stale_tokens:
                        _stale_tokens.discard(_my_key)
                        log.info(f"task {_tid}: stale wrapper exit (run_token {_my_token} "
                                 f"superseded), keep current round state")
                    else:
                        active_sessions.discard(s)
                        active_tasks.pop(_tid, None)
                        active_task_objs.pop(_tid, None)
                        active_run_tokens.pop(_tid, None)
                        hermes_active_tids.discard(_tid)

            asyncio.create_task(_wrap())

        # ---- Issue #4082：本轮命中 RUNTIME_ID_MISSING → 强制重注册（退避重试）----
        # 为什么放在本轮末尾而不是循环里：重注册会改写 runtime_ids（原地更新），
        # 在遍历 `_shuffled_rids` 中途换列表会让本轮后续 rid 指向已失效的集合；
        # 一并只做一次注册，避免多个非法 rid 触发多轮注册风暴。
        if _reregister_due:
            log.warning("runtime tags probe/claim hit RUNTIME_ID_MISSING this round — "
                        "forcing re-register to backfill the real runtime id")
            _imrc = await _reregister_cycle(
                client, installed, device_name, now=asyncio.get_running_loop().time(),
                last_reregister=last_reregister, last_fast_scan=last_fast_discover,
                cli_version=_read_local_worker_version(), force=True)
            if _imrc["did"] and _imrc["ok"]:
                _new_ids = _imrc["runtime_ids"]
                if _new_ids is not None:
                    runtime_ids[:] = _new_ids
                if _imrc["engine_by_rid"]:
                    engine_by_rid = _imrc["engine_by_rid"]
                installed = _imrc["installed"]
                last_reregister = _imrc["last_reregister"]
                last_fast_discover = _imrc["last_fast_scan"]
                # 取回 id：回收已消失 rid 的上报器（旧连败随实例丢弃；**存活 rid 的计数保留**，
                # 别的引擎重注册不得清零本引擎的连败——共享单例正是这个缺陷）。
                prune_tags_probe_reporters(_tags_probe_reporters, runtime_ids)
            else:
                _id_backoff = min(30 * (2 ** max(0, heartbeat_fail_streak)), 300)
                log.warning(f"re-register for missing runtime id failed, "
                            f"backing off {_id_backoff:.0f}s")
                await asyncio.sleep(_id_backoff)

        # ---- 凭据吊销信号（_wrap 是独立 task，异常不穿透主循环——用 Event 传递）----
        if _credential_revoked.is_set():
            log.error("credential revoked by server (worker tasks aborted), exiting worker process")
            raise CredentialRevokedError("credential revoked")

        # ---- 心跳 + 失败检测 ----
        now = asyncio.get_running_loop().time()
        if now - last_heartbeat >= heartbeat_interval:
            _recent_logs = _collect_recent_logs()
            _metrics = _collect_worker_metrics()
            _probe_results = _collect_worker_probe_results()
            ok = await client.heartbeat(runtime_ids, log_lines=_recent_logs, metrics=_metrics, probe_results=_probe_results)
            # Issue #7400：服务端定向 bound-claim 请求随心跳回执下发，先吸收再判定。
            _absorb_wake_claims(ok)
            if ok is not None and ok.get("status") == "ok":
                heartbeat_fail_streak = 0
                log.debug(f"heartbeat ok, ids={runtime_ids}")
                # Issue #490：心跳成功后写回已发送观测指纹，未变化的观测下次不再重发
                if _probe_results:
                    _mark_probe_fingerprint_sent(_probe_results)
                cancelled_tasks = ok.get("cancelled_tasks", [])
                if cancelled_tasks:
                    for _tid in cancelled_tasks:
                        if _tid in active_tasks:
                            _sid = active_tasks[_tid]
                            _task = active_task_objs.get(_tid)
                            log.warning(f"heartbeat: task {_tid} cancelled, killing engine")
                            if _task:
                                _kill_stale_engine(_task, _backend_for_engine(_task.get("_engine_name", "")))
                            active_sessions.discard(_sid)
                            active_tasks.pop(_tid, None)
                            active_task_objs.pop(_tid, None)
            else:
                heartbeat_fail_streak += 1
                # Issue #3969：以 RuntimeClient 的连续心跳失败口径为准（单次 502 已被其
                # 退避重试覆盖，只有整轮耗尽才 +1；`consecutive_failures` 为请求级连败）。
                # 这样「单次 502 不判离线、连续 ≥3 轮才判离线」在真实心跳循环里生效，
                # 不再只是仅测试引用的孤立 API。
                if heartbeat_fail_streak >= HEARTBEAT_FAIL_THRESHOLD or \
                        client.heartbeat_offline(HEARTBEAT_FAIL_THRESHOLD):
                    log.warning(
                        f"heartbeat failed (streak={heartbeat_fail_streak}/{HEARTBEAT_FAIL_THRESHOLD}, "
                        f"client_streak={client.heartbeat_fail_streak}, "
                        f"consecutive_failures={client.consecutive_failures}), resetting session")
                    await client.reset_session()
                    _hb_session_just_reset = True
                else:
                    log.debug(f"heartbeat failed (streak={heartbeat_fail_streak}/{HEARTBEAT_FAIL_THRESHOLD}), will retry")
            last_heartbeat = now

            if heartbeat_fail_streak >= HEARTBEAT_FAIL_THRESHOLD or \
                    client.heartbeat_offline(HEARTBEAT_FAIL_THRESHOLD):
                log.warning(f"heartbeat failed {heartbeat_fail_streak} times in a row, triggering re-register")
                log.warning("runtime_reregister_event: " + json.dumps({
                    "event": "reregister_trigger", "reason": "heartbeat_expired",
                    "heartbeat_fail_streak": heartbeat_fail_streak}))
                metrics_reregister("reregister_trigger", trigger="heartbeat_expired")
                # Issue #2791：与周期档共用同一实现（force 档）；新装引擎同样立即进首探窗口
                _hbrc = await _reregister_cycle(
                    client, installed, device_name, now=asyncio.get_running_loop().time(),
                    last_reregister=last_reregister, last_fast_scan=last_fast_discover,
                    cli_version=_read_local_worker_version(), force=True)
                if _hbrc["ok"]:
                    _new_ids = _hbrc["runtime_ids"]
                    if _new_ids is not None:
                        runtime_ids[:] = _new_ids
                    if _hbrc["engine_by_rid"]:
                        engine_by_rid = _hbrc["engine_by_rid"]
                    installed = _hbrc["installed"]
                    heartbeat_fail_streak = 0
                    last_reregister = _hbrc["last_reregister"]
                    last_fast_discover = _hbrc["last_fast_scan"]
                    prune_tags_probe_reporters(_tags_probe_reporters, runtime_ids)
                else:
                    backoff = min(30 * (2 ** (heartbeat_fail_streak - HEARTBEAT_FAIL_THRESHOLD)), 300)
                    log.warning(f"re-register failed, backing off {backoff:.0f}s")
                    await asyncio.sleep(backoff)

            # ---- 版本对比 + 自动升级（每小时检查一次，不是每次心跳）----
            if ok is not None and ok.get("status") == "ok":
                _latest = ok.get("latest_version", "")
                if now - last_version_check >= VERSION_CHECK_INTERVAL or not _local_ver_cached:
                    last_version_check = now
                    if not _local_ver_cached:
                        _local_ver_cached = _read_local_worker_version()
                    _local_ver = _local_ver_cached
                    _latest_n = _normalize_worker_version(_latest)
                    _local_n = _normalize_worker_version(_local_ver)
                    if _latest_n and _latest_n != _local_n:
                        if not pending_upgrade:
                            log.info(f"Version mismatch: local={_local_ver} "
                                     f"server={_latest}, will upgrade when idle")
                        pending_upgrade = True
                        upgrade_target_version = _latest
                    elif _latest_n:
                        if pending_upgrade and _latest_n == _local_n:
                            pending_upgrade = False
                            log.info("Version now matches, clearing pending_upgrade")
                    else:
                        if pending_upgrade:
                            pending_upgrade = False
                            log.info("Auto-upgrade disabled by server (empty latest_version), "
                                     "clearing pending_upgrade")
            elif _hb_session_just_reset:
                _hb_session_just_reset = False
                if now - last_version_check >= VERSION_CHECK_INTERVAL or not _local_ver_cached:
                    last_version_check = now
                    if not _local_ver_cached:
                        _local_ver_cached = _read_local_worker_version()
                    _local_ver = _local_ver_cached
                    try:
                        _latest = await client.latest_version()
                    except CredentialRevokedError:
                        raise
                    except Exception:
                        _latest = ""
                    _latest_n = _normalize_worker_version(_latest)
                    _local_n = _normalize_worker_version(_local_ver)
                    if _latest_n and _latest_n != _local_n:
                        if not pending_upgrade:
                            log.info(f"Version mismatch (heartbeat failing, via latest_version): "
                                     f"local={_local_ver} server={_latest}, will upgrade when idle")
                        pending_upgrade = True
                        upgrade_target_version = _latest
                    elif _latest_n and pending_upgrade and _latest_n == _local_n:
                        pending_upgrade = False
                        log.info("Version now matches (heartbeat failing), clearing pending_upgrade")

        # ---- B2 (Issue #124): 僵尸任务超龄摘除，防 dispatched 任务永久阻塞升级 ----
        # 长时间 dispatched 的任务（引擎进程 hang 住，_wrap 的 finally 不执行）会
        # 让 active_tasks 永不空 → "空闲才升级" 条件永不满足。超龄阈值后查服务端
        # 终态，已终态→直接摘除；未终态但超龄→也摘除并回调 fail（任务实际已卡死）。
        # 改动 1/2/3 生效后这条基本不会命中，保留作第三道兜底：
        # 每轮都跑（原实现要求 pending_upgrade 才跑，未升级的 worker 等于没有兜底），
        # 阈值降到 30 分钟。注意这里只在服务端**已终态**时摘除——非终态的大任务
        # （coding 上限 7200s）还在正常跑，强制 fail 会砍掉健康任务。
        _zombie_threshold = _env_float("RUNTIME_ZOMBIE_TASK_THRESHOLD", 30 * 60)
        if active_tasks:
            _znow = asyncio.get_running_loop().time()
            _zombie_tids = []
            for _ztid, _zsid in list(active_tasks.items()):
                _zt = active_task_objs.get(_ztid)
                if not _zt:
                    continue
                _claim_t = _zt.get("_claim_time", 0)
                if _claim_t and (_znow - _claim_t) >= _zombie_threshold:
                    try:
                        _zstate = await client.get_task_state(_ztid)
                    except Exception:
                        _zstate = ""
                    if _zstate in ("failed", "cancelled", "completed", "not_found"):
                        _zombie_tids.append((_ztid, _zsid, _zstate))
                    # 非终态一律不动：可能是健康长任务（coding 上限 2h），也可能是本地
                    # 记录泄漏——泄漏由代次比对 / finally / queued 幽灵三层处理。
            for _ztid, _zsid, _zstate in _zombie_tids:
                active_sessions.discard(_zsid)
                active_tasks.pop(_ztid, None)
                active_run_tokens.pop(_ztid, None)
                hermes_active_tids.discard(_ztid)
                _zt = active_task_objs.pop(_ztid, None)
                if _zt:
                    _backend = _backend_for_engine(_zt.get("_engine_name") or "")
                    try:
                        _kill_stale_engine(_zt, _backend)
                    except Exception:
                        pass
                log.warning(f"zombie reclamation: tid={_ztid} sid={_zsid} state={_zstate}, "
                            f"removed from active_tasks")

        # ---- 升级执行（待升级 && 无活跃任务 && 退避已过）----
        if pending_upgrade and not active_tasks:
            _now = asyncio.get_running_loop().time()
            _backoff = min(UPGRADE_BACKOFF_BASE * (2 ** upgrade_fail_count), UPGRADE_BACKOFF_MAX)
            if _now - last_upgrade_attempt >= _backoff:
                last_upgrade_attempt = _now
                # 随机延迟 0~60s：多 worker 同时检测到版本差异时错开下载时机
                # 避免所有 worker 同时下载 35MB 包导致主控带宽瞬时占满
                if upgrade_fail_count == 0:
                    import random as _rand
                    _jitter = _rand.uniform(0, 60)
                    log.info(f"Auto-upgrade to {upgrade_target_version} "
                             f"(attempt {upgrade_fail_count + 1}), "
                             f"jitter {_jitter:.0f}s to stagger downloads")
                    await asyncio.sleep(_jitter)
                else:
                    log.info(f"Starting auto-upgrade to {upgrade_target_version} "
                             f"(attempt {upgrade_fail_count + 1})")
                _upgrade_ok = await _perform_upgrade(
                    os.environ.get("RUNTIME_SERVER_URL", ""),
                    os.environ.get("RUNTIME_TOKEN", ""),
                    # 透传设备名：不透传时安装脚本会回落到「worker-<主机名>」，
                    # 设备名/引擎实例名漂移会让服务端按实例名的派发失效。
                    os.environ.get("RUNTIME_DEVICE_NAME", "")
                )
                if not _upgrade_ok:
                    upgrade_fail_count += 1
                    if upgrade_fail_count >= UPGRADE_MAX_RETRIES:
                        # 超过最大重试次数 → 放弃升级，等下次版本检查重新触发
                        pending_upgrade = False
                        log.warning(f"Auto-upgrade gave up after {upgrade_fail_count} failures, "
                                    f"will retry on next version check ({VERSION_CHECK_INTERVAL:.0f}s)")
                    else:
                        # 保持 pending_upgrade = True，用指数退避控制重试频率
                        _next = min(UPGRADE_BACKOFF_BASE * (2 ** upgrade_fail_count), UPGRADE_BACKOFF_MAX)
                        log.warning(f"Auto-upgrade failed (count={upgrade_fail_count}/{UPGRADE_MAX_RETRIES}), "
                                    f"will retry in {_next:.0f}s")
                else:
                    # 安装成功必须当场清旗标。漏掉的后果：pending_upgrade 一直为 True，
                    # 退避 60s 到点又装一遍——2026-12-02 本机实证 724 轮/天、每轮 35MB
                    # 下载 + 重启 runtime-agent。版本戳由安装脚本写入，下一轮比对自然对上。
                    pending_upgrade = False
                    upgrade_fail_count = 0
                    log.info("Auto-upgrade: install succeeded, clearing pending_upgrade")

        # ---- sid 看门狗：清理幽灵 sid ----
        # active_tasks 里的任务如果已在服务端终态（failed/cancelled/completed/not_found），
        # 说明 _wrap 的 finally 没执行（opencode 进程 hang 住），sid 泄漏在 active_sessions。
        # 定期查服务端状态，主动清理，防同 sid 后续任务被假冲突挡住（seq#1485 根因）。
        _watchdog_interval = _env_float("RUNTIME_SID_WATCHDOG_INTERVAL", 60)
        if active_tasks and now - _sid_watchdog_last >= _watchdog_interval:
            _sid_watchdog_last = now
            _ghost_tids = []
            for _tid, _sid in list(active_tasks.items()):
                try:
                    _state = await client.get_task_state(_tid)
                except Exception:
                    _state = ""
                # queued 也算幽灵：worker 认领成功的那个事务里服务端已置 running，
                # 「我手里在跑、服务端说 queued」只可能是被回炉/被 stale 降级回队，
                # 本地这条已经是孤儿。这层兜底让残留最迟 60s 被清掉，而不是等 6 小时。
                if _state in ("failed", "cancelled", "completed", "not_found", "queued") and _state:
                    _ghost_tids.append((_tid, _sid, _state))
                elif not _state:
                    # 查询失败（网络抖动/服务端 500）：跳过，下次再查
                    pass
            for _tid, _sid, _state in _ghost_tids:
                active_sessions.discard(_sid)
                active_tasks.pop(_tid, None)
                active_run_tokens.pop(_tid, None)
                hermes_active_tids.discard(_tid)
                _task = active_task_objs.pop(_tid, None)
                # 杀掉残留引擎进程：用户终止/超时后服务端已标终态，但 worker 上的
                # 引擎进程可能仍在跑（没有服务端→worker 的推送通道通知停进程）。
                # 看门狗发现 task 已终态时主动杀进程，防残留进程继续产出消息/调 complete。
                if _task:
                    _backend = _backend_for_engine(_task.get("_engine_name") or "")
                    try:
                        # Issue #4448：watchdog 杀引擎前登记 cause——cancelled → user_cancel；
                        # 其余服务端终态（timeout_failed 判死为主）→ task_timeout，detail 带
                        # server 状态便于甄别
                        record_task_term_cause(
                            _tid,
                            "user_cancel" if _state == "cancelled" else "task_timeout",
                            f"sid watchdog, server status={_state}")
                        _kill_stale_engine(_task, _backend)
                        log.warning(f"sid watchdog: killed engine for ghost tid={_tid} sid={_sid} (server status={_state}, backend={_backend})")
                    except Exception as _ke:
                        log.warning(f"sid watchdog: kill engine failed for tid={_tid}: {_ke}")
                else:
                    log.warning(f"sid watchdog: cleaned ghost tid={_tid} sid={_sid} (server status={_state}, no task obj for kill)")

        # Issue #7186：有任务/满载立即回到下一轮；空转则放到空转节律，扣掉本轮 claim
        # 已阻塞的时长（hold 生效时不再叠加 sleep）。
        _idle_interval = _claim_idle_interval(_claimed_any or _capacity_skipped, poll_interval)
        _idle_elapsed = asyncio.get_running_loop().time() - _round_t0
        _idle_sleep = max(0.0, _idle_interval - _idle_elapsed)
        # Issue #7400：收到定向 bound-claim 唤醒时立即进入下一轮 claim，不空等
        # 空转节律；无唤醒时按 `_idle_sleep` 抖动等待。
        if _wake_event.is_set():
            _wake_event.clear()
        elif _idle_sleep > 0:
            try:
                await asyncio.wait_for(
                    _wake_event.wait(),
                    timeout=_idle_sleep + random.uniform(0, poll_interval * 0.3))
            except asyncio.TimeoutError:
                pass
            _wake_event.clear()


def _read_local_worker_version() -> str:
    """读取本机 Worker 安装包版本（install-worker.sh / .ps1 写入）。

    路径统一走 os_adapter.version_file()：config_dir() 优先消费安装脚本
    落成的事实键 GRAPE_WORKER_CONFIG_DIR（自定义 --dir 实例 = <install>/etc；默认
    目录 = /etc/grape 或 ~/.grape），与写侧单一事实源，不再四处推导。

    兜底：戳文件缺失（手工部署 / 写戳失败）时退回读安装包自带的 VERSION。
    没有兜底的话本地版本恒为 ""，心跳每次都比对失败 → 每个检查周期都触发一次升级，
    表现为"升级循环"（下载 35MB 包 + 重启 worker）。戳文件在位时行为不变。
    （2026-10-21 恢复：fbc499c4a 误删，67b11da14 为 2026-10-18 worker 升级死循环事故加的防线。）
    """
    from src.domains.runtime.engine.os_adapter import version_file
    # [凭据目录 i7 漏迁移恢复] 沙箱 worker 版本戳在凭据状态目录 etc/ 下
    # (/opt/grape-cw/<cred_uid8>/etc/worker.version)——systemd WorkingDirectory=该目录,
    # 按 cwd 优先读; 读不到(普通 worker/裸跑)回落原路径。漏改后果: local 版本
    # 读到 /etc/grape/worker.version 的陈旧值 → 误判 mismatch → 无意义升级
    # （2026-11-10 .17 双 worker 实证：新实例读到二期旧戳 → 50s 一轮升级重启,
    #   60s 模板刷新环永远跑不完, 引擎永不注册——i7 agent.py:3257 同款修复回迁）
    if os.environ.get("CLOUD_WORKER_CREDENTIAL_UID", "").strip():
        _inst_vp = os.path.join(os.getcwd(), "etc", "worker.version")
        try:
            with open(_inst_vp, "r", encoding="utf-8") as f:
                got = f.read().strip()
            if got:
                return got
        except Exception:
            pass
    vp = version_file()
    try:
        with open(vp, "r", encoding="utf-8") as f:
            got = f.read().strip()
        if got:
            return got
    except Exception:
        pass
    # 兜底：包内 VERSION（worker 以安装目录为 cwd 运行）
    for cand in (os.path.join(os.getcwd(), "VERSION"),):
        try:
            with open(cand, "r", encoding="utf-8") as f:
                got = f.read().strip()
            if got:
                log.warning(f"worker.version missing/empty, falling back to {cand}: {got}")
                return got
        except Exception:
            continue
    return ""


def _normalize_worker_version(ver: str) -> str:
    if not ver or not isinstance(ver, str):
        return ""
    ver = ver.strip()
    ver = re.split(r'-w[a-f0-9]+-p[a-f0-9]+', ver, maxsplit=1)[0]
    if ver.startswith("h-") and len(ver) > 14:
        ver = "h-" + ver[2:14]
    return ver


async def _perform_upgrade(server: str, token: str, device_name: str = "") -> bool:
    import subprocess, tempfile, sys as _sys
    if not server or not token:
        log.error("Auto-upgrade: missing server or token, skipping upgrade")
        return False

    is_win = _sys.platform == "win32"
    if is_win:
        install_script_url = f"{server.rstrip('/')}/api/runtime/install.ps1"
        suffix = ".ps1"
    else:
        install_script_url = f"{server.rstrip('/')}/api/runtime/install"
        suffix = ".sh"

    # Issue #6696：升级窗口标记（读取侧按 TTL 失效，避免重启后永久抑制重派）。
    from src.domains.runtime.agents.termination_attribution import (
        begin_upgrade_window, end_upgrade_window)
    begin_upgrade_window()
    # Worker -> mgmt may be HTTPS; curl for bootstrap/download must trust the
    # same CA as RuntimeClient. RUNTIME_TLS_INSECURE is test-only.
    # Single trust-chain helper shared with the machine-pool pull worker
    # self-upgrade (src/kernel/upgrade_trust.py): no second copy of the CA/env
    # resolution.
    from src.kernel.upgrade_trust import (
        ca_bundle_path, curl_tls_args, expected_sha256 as _trust_sha256,
        insecure_tls_allowed, verify_sha256_file,
    )
    _ca = ca_bundle_path()
    _insecure = insecure_tls_allowed()
    _curl_tls = curl_tls_args()

    fd, tmp_script = tempfile.mkstemp(suffix=suffix)
    try:
        os.close(fd)

        if is_win:
            r = await asyncio.to_thread(
                subprocess.run,
                ["powershell", "-NoProfile", "-Command",
                 f"Invoke-WebRequest -Uri '{install_script_url}' -OutFile '{tmp_script}' -UseBasicParsing"],
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30
            )
            try:
                with open(tmp_script, "rb") as f:
                    raw = f.read()
                if not raw.startswith(b"\xef\xbb\xbf"):
                    with open(tmp_script, "wb") as f:
                        f.write(b"\xef\xbb\xbf" + raw)
            except Exception:
                pass
        else:
            r = await asyncio.to_thread(
                subprocess.run,
                ["curl", "-fsSL", "--connect-timeout", "15"] + _curl_tls +
                [install_script_url, "-o", tmp_script],
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30
            )
        if r.returncode != 0:
            log.error(f"Auto-upgrade: download install script failed: {r.stderr[-300:]}")
            return False

        # Optional integrity pin for the downloaded install script. A full
        # package signature needs a server-side artifact manifest; this gate
        # stops an unsigned/mismatched script before it runs.
        _expect = _trust_sha256("CLOUD_WORKER_UPGRADE_INSTALL_SHA256")
        if _expect:
            _matched, _actual = verify_sha256_file(tmp_script, _expect)
            if not _matched:
                log.error(f"Auto-upgrade: install script sha256 mismatch "
                          f"expected={_expect} actual={_actual}; refusing to run")
                return False
            log.info("Auto-upgrade: install script sha256 verified")

        _install_dir = _own_install_dir()

        # [F4 中改 2026-12-10] 源码裸跑形态（无 VERSION）不得补传 --dir：安装器
        # 会把包解压进该目录（= 源码树）。裸跑形态回落既有行为（不传 --dir，
        # 安装进默认目录），避免把开发树当安装根。
        _install_has_version = os.path.isfile(os.path.join(_install_dir, "VERSION"))

        _upgrade_env = strip_keyring_local_admin_env()
        _upgrade_env["TOKEN"] = token
        if _ca:
            _upgrade_env["CURL_CA_BUNDLE"] = _ca
            _upgrade_env["SSL_CERT_FILE"] = _ca
        elif _insecure:
            _upgrade_env["CURL_CA_BUNDLE"] = ""
        # Issue #4515：安装器按宿主机内存推导 runtime.env 的并发上限。运行中的 worker
        # 已把旧值（旧安装器写死的 20）读进 os.environ，原样传下去会被安装器当成显式
        # 覆盖、存量节点升级后仍是 20——推导只认安装器读到的旧文件语义，这里摘掉本进程
        # 继承的那一份。
        _upgrade_env.pop("RUNTIME_MAX_CONCURRENT_TASKS", None)

        if is_win:
            log.info(f"Auto-upgrade: running install-worker.ps1 (dir={_install_dir})")
            result = await asyncio.to_thread(
                subprocess.run,
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", tmp_script,
                 "-Token", token, "-Server", server] + (["-Dir", _install_dir] if _install_has_version else [])
                + (["-Device", device_name] if device_name else []),
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=600, env=_upgrade_env
            )
        else:
            # 自动升级必须传 --dir：安装目录不由 whoami 派生（whoami 只回
            # cred_type，普通 worker 的自定义目录与默认目录无差别）——不传则
            # 装进默认目录，旧 unit 指旧目录死掉。与 Windows 分支同口径。
            log.info(f"Auto-upgrade: running install-worker.sh (dir={_install_dir})")
            result = await asyncio.to_thread(
                subprocess.run,
                ["bash", tmp_script, "--server", server] + (["--dir", _install_dir] if _install_has_version else [])
                + (["--device", device_name] if device_name else []),
                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=600, env=_upgrade_env
            )

        if result.returncode == 0:
            log.info(f"Auto-upgrade: install script succeeded (rc=0), waiting for restart")
            return True
        log.error(f"Auto-upgrade: install script failed rc={result.returncode}: stderr={result.stderr[-500:]}")
        return False
    except subprocess.TimeoutExpired:
        log.error("Auto-upgrade: install script timed out (600s)")
        return False
    except Exception as e:
        log.error(f"Auto-upgrade failed: {e}")
        return False
    finally:
        try:
            if os.path.exists(tmp_script):
                os.unlink(tmp_script)
        except Exception:
            pass
        end_upgrade_window()


def _check_opencode_api_keys():
    oc_path = os.path.expanduser("~/.config/opencode/opencode.json")
    if not os.path.isfile(oc_path):
        return
    try:
        with open(oc_path, encoding="utf-8") as f:
            raw = f.read()
    except Exception:
        return
    env_refs = set(re.findall(r'\{env:([A-Z_][A-Z0-9_]*)\}', raw))
    if not env_refs:
        return
    missing = [name for name in env_refs if not os.environ.get(name)]
    if not missing:
        log.info(f"opencode.json API key 环境变量检查通过: {', '.join(sorted(env_refs))}")
        return
    log.warning(
        f"⚠ opencode.json 引用了 {len(missing)} 个环境变量但 runtime.env 中缺失: "
        f"{', '.join(sorted(missing))}"
    )
    log.warning(
        "  所有模型调用将返回 'Unauthorized: API key is required'，任务会秒级失败。"
    )
    log.warning(
        "  修复方法（任选一）:"
    )
    from src.domains.runtime.engine.os_adapter import is_windows
    if is_windows():
        log.warning(
            "  ① 追加 key 到 runtime.env: "
            f"Add-Content $HOME\\.grape\\runtime.env '{missing[0]}=<your-key>'; restart-worker"
        )
        log.warning(
            "  ② 重装时传入 key: $env:" + "='xxx'; $env:".join(missing) +
            "='xxx'; irm <server>/api/runtime/install.ps1 | iex"
        )
    else:
        log.warning(
            "  ① 追加 key 到 runtime.env: "
            f"echo '{missing[0]}=<your-key>' >> /etc/grape/runtime.env && systemctl restart runtime-agent"
        )
        log.warning(
            "  ② 重装时传入 key: export " + "=xxx ".join(missing) +
            "=xxx && curl -sSL <server>/api/runtime/install | bash -s -- --token <token>"
        )



def _check_opencode_model_alignment():
    for _engine in ("opencode", "hermes"):
        _check_one_engine_model_alignment(_engine)


def _check_one_engine_model_alignment(engine_name: str):
    try:
        from src.domains.runtime.engine.registry import validate_registration_model
        res = validate_registration_model(engine_name)
    except Exception as e:  # noqa: BLE001 - 启动检查失败不得阻断 worker
        log.warning(f"[model-check] {engine_name} 模型校验执行失败（跳过）：{e}")
        return
    status = res.get("status")
    message = str(res.get("message") or "")
    if status == "misaligned":
        log.error(f"[model-check] 配置模型名不在网关可用列表，{engine_name} 将拒绝健康注册（仅该引擎）：{message}")
        if engine_name.startswith("opencode"):
            log.error("[model-check] 修复：把 ~/.config/opencode/opencode.json 的 model/provider "
                      "改为可用列表中的模型，或换用覆盖该模型的 key")
        else:
            log.error("[model-check] 修复：把 ~/.hermes/config.yaml 的 model.default / "
                      "model_aliases / custom_providers 改为可用列表中的模型，或换用覆盖该模型的 key")
    elif status == "unreachable":
        log.warning(f"[model-check] {message}")
    elif status == "ok":
        log.info(f"[model-check] {message}")
    else:
        log.info(f"[model-check] {engine_name} 模型校验跳过：{message}")


def _start_cli_version_check(log_sink=None):
    say = log_sink or (lambda m: log.warning(m))

    def _run():
        try:
            from src.domains.runtime.engine.cli_version_guard import check as _cli_version_check
            # Issue #7034：同时核对运行解释器下限（整条工具链基线），仍是 warn-only。
            _py = "%d.%d.%d" % sys.version_info[:3]
            out = _cli_version_check(log=say, python_version=_py)
            if out.get("status") == "ok":
                log.info(f"grape CLI version check ok: {out.get('version')}")
        except Exception as e:
            log.warning(f"grape CLI version check failed (non-blocking): {e}")

    t = _threading.Thread(target=_run, name="grape-cli-version-check", daemon=True)
    t.start()
    return t


def _start_cli_env_check(log_sink=None):
    say = log_sink or (lambda m: log.warning(m))
    try:
        from src.domains.runtime.engine.cli_env_guard import strip_process_env
        strip_process_env(log=say)
    except Exception as e:
        log.warning(f"grape CLI python env sanitize failed (non-blocking): {e}")

    def _run():
        try:
            from src.domains.runtime.engine.cli_env_guard import check as _cli_env_check
            out = _cli_env_check(log=say)
            if out.get("status") == "ok":
                log.info("grape CLI python env check ok")
            elif out.get("status") == "unknown":
                log.info(f"grape CLI python env check skipped: {out.get('detail')}")
        except Exception as e:
            log.warning(f"grape CLI python env check failed (non-blocking): {e}")

    t = _threading.Thread(target=_run, name="grape-cli-env-check", daemon=True)
    t.start()
    return t


def _ensure_policy_manager_or_exit():
    """Fail-closed policy initialisation for the local worker."""
    try:
        from src.domains.runtime.agents.policy import ensure_policy_manager
        ensure_policy_manager()
        log.info("policy manager initialized (non-Null)")
    except Exception as _pe:
        log.error("policy manager init failed (fail-closed): %s", type(_pe).__name__)
        raise SystemExit(1)


def main():
    if sys.platform == "win32":
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    from src.domains.runtime.engine.os_adapter import kill_existing_worker, pid_file, config_dir
    try:
        _killed = kill_existing_worker()
        if _killed:
            log.warning("Killed existing worker process (single-instance protection)")
    except Exception as _ke:
        log.warning(f"kill_existing_worker failed: {_ke}")
    try:
        _cfg_dir = config_dir()
        os.makedirs(_cfg_dir, exist_ok=True)
        with open(pid_file(), "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass

    token = os.environ.get("RUNTIME_TOKEN", "")
    server = os.environ.get("RUNTIME_SERVER_URL", "http://localhost:3000")
    poll = _env_float("RUNTIME_POLL_INTERVAL", 3)
    heartbeat = _env_float("RUNTIME_HEARTBEAT_INTERVAL", 15)
    from src.domains.runtime.engine.concurrency import resolve_max_concurrent as _resolve_mc
    max_concurrent = _resolve_mc()

    if not token:
        print("RUNTIME_TOKEN not set", file=sys.stderr)
        sys.exit(1)

    # Issue #3878：启动闸门——上一进程已把该 token 判「凭据失效」（401/403 终态落盘）
    # 且 token 未换 → 不发任何注册请求直接退出（42）。daemon/看门狗 Restart=always
    # 的重启循环在服务端看到的是零 401，直到换新 token（hash 变化）或人工删终态。
    if _startup_credential_guard(token):
        raise SystemExit(42)

    try:
        from src.kernel.session_manager import db as _schema_db
        from src.domains.runtime.distributed_locks_schema import (
            REPAIR_HINT as _schema_hint, startup_selfcheck)
        startup_selfcheck(_schema_db)
    except Exception as _schema_e:
        _schema_msg = (f"worker startup blocked: branch guard runtime schema not ready: "
                       f"{_schema_e.__class__.__name__}: {_schema_e}")
        try:
            _schema_msg += f"; fix: {_schema_hint}"
        except Exception:
            _schema_msg += ("; fix: reinstall/upgrade the worker package and run "
                            "python -m src.domains.runtime.distributed_locks_schema --ensure")
        print(_schema_msg, file=sys.stderr)
        log.error(_schema_msg)
        sys.exit(1)

    # A13：runtime 进程内 Pyroscope feature 级采集入口（未设 GRAPE_PYROSCOPE_ENDPOINT
    # 时零开销 no-op）；重注册/健康分路径的 feature_profile 标签据此生效。
    try:
        from src.kernel.profiling import configure_from_env as _configure_profile
        _configure_profile("grape-runtime")
    except Exception as _pe:
        log.warning(f"profiling setup skipped: {_pe}")

    _ensure_policy_manager_or_exit()

    _check_opencode_api_keys()
    _check_opencode_model_alignment()
    # Issue #2423 M0（#2423 移植）：机器级静态 OV conf 检测（C2 混账号风险可见性；
    # 任务凭据已收敛服务端链路——env 无 OV 凭据 + tk_ 兑换，静态 conf 仅告警提示迁移）。
    try:
        from src.domains.runtime.engine.env_extra_security import warn_static_ov_conf_once
        warn_static_ov_conf_once()
    except Exception:
        pass
    # Issue #4479（反馈 15527）：grape CLI 解释器环境自检——PYTHONHOME/PYTHONPATH 指向
    # 异版本标准库时 grape 启动即 SRE module mismatch；进程级净化在此同步完成（先于任务子进程
    # fork），探活走后台线程。warn-only，不阻断启动。
    _start_cli_env_check(log_sink=lambda m: log.warning(m))
    # Issue #2695（#2695 移植）：worker 侧 grape CLI 版本核对（grape-cli #1634 的 issue_id 本地拦截是否在位）。
    # 走后台 daemon 线程：探活要起子进程（最坏秒级），不得占用 main 的启动关键路径。
    # warn-only：探活失败/版本未知不误报，功能门未发布时不告警（见 cli_version_guard）。
    _start_cli_version_check()

    # Issue #1616/#2085（#1297 移植）：CLI 契约缓存完整性检查（退化即从主控重建缓存
    # 并告警，禁止静默进入 runtime-only 命令缺失态），失败信号经 http_alert_sink
    # 上报主控 observability 管线（退化/重建失败分开计数；上报失败落
    # ~/.grape/contract-guard-alerts.jsonl 本地兜底）。warn-only：不阻断 worker 启动。
    try:
        from src.domains.runtime.engine.contract_guard import (GUARD_DISABLE_ENV, http_alert_sink,
                                                        run_startup_check)
        if (os.environ.get(GUARD_DISABLE_ENV, "") or "").strip().lower() not in ("1", "true", "yes"):
            _guard = run_startup_check(log=lambda m: log.warning(m),
                                       alert_sink=http_alert_sink(base_url=server, token=token))
            if _guard.get("status") == "rebuilt":
                log.info(f"contract guard: {_guard.get('detail')}")
    except Exception as _ge:
        log.warning(f"contract guard startup check failed: {_ge}")

    # Issue #7695: isolated runtime PID namespace / procfs consistency
    # self-check; shared gate (strict fail-fast / explicit degrade marker
    # handling lives in isolated_pidns.run_startup_gate).
    from src.domains.runtime.engine.isolated_pidns import run_startup_gate
    run_startup_gate(log)

    import shutil as _sh
    from src.domains.runtime.engine.os_adapter import is_windows, codearts_tasks_dir as _os_codearts_dir
    _codearts_tasks_dir = os.environ.get("CODEARTS_TASKS_DIR", _os_codearts_dir())
    if is_windows():
        # Windows: 直接使用 LOCALAPPDATA 下的目录，无需权限回退
        try:
            os.makedirs(_codearts_tasks_dir, exist_ok=True)
            log.info(f"created codearts tasks dir: {_codearts_tasks_dir}")
        except Exception as e:
            _codearts_tasks_dir = os.path.join(os.path.expanduser("~"), ".cache", "codearts-tasks")
            os.makedirs(_codearts_tasks_dir, exist_ok=True)
            log.info(f"codearts tasks dir fallback: {_codearts_tasks_dir}")
    else:
        try:
            if not os.path.isdir(_codearts_tasks_dir):
                os.makedirs(_codearts_tasks_dir, exist_ok=True)
                try:
                    os.chmod(_codearts_tasks_dir, 0o1777)
                except PermissionError:
                    pass
                log.info(f"created codearts tasks dir: {_codearts_tasks_dir}")
        except PermissionError:
            _codearts_tasks_dir = os.path.expanduser("~/.cache/codearts-tasks")
            os.makedirs(_codearts_tasks_dir, exist_ok=True)
            log.info(f"codearts tasks dir fallback (no /var/cache access): {_codearts_tasks_dir}")

    from src.domains.runtime.engine.client import RuntimeClient

    async def _amain():
        client = RuntimeClient(server, token)

        # 版本自检（worker-server-delivery-design.md §2.4）：服务端包版本不一致时提示升级
        # B5: 使用归一化比对，兼容老格式版本串
        try:
            latest = await client.latest_version()
            local = _read_local_worker_version()
            if latest and local and _normalize_worker_version(latest) != _normalize_worker_version(local):
                from src.domains.runtime.engine.os_adapter import is_windows
                if is_windows():
                    log.warning(f"Worker 包版本不一致: 本地={local} 服务端={latest}，"
                                f"请重新执行一键安装命令升级: irm {server}/api/runtime/install.ps1 | iex")
                else:
                    log.warning(f"Worker 包版本不一致: 本地={local} 服务端={latest}，"
                                f"请重新执行一键安装命令升级: curl -sSL {server}/api/runtime/install | bash -s -- --token <token>")
        except Exception as e:
            log.warning(f"Worker 版本自检失败: {e}")

        runtimes = _discover_local_runtimes()
        installed = [r for r in runtimes if r.get("installed")]
        if not installed:
            log.info("No engines installed locally yet, registering with empty engine list "
                     "(install engines later, e.g. `npm install -g opencode-ai`; "
                     "they will auto-register without worker restart)")
        device = os.environ.get("RUNTIME_DEVICE_NAME", "")
        if not device:
            from src.domains.runtime.engine.os_adapter import hostname as _hostname
            device = _hostname()
        _local_skills = _scan_local_skills()
        # 注册/孤儿回收段先刷一次判活心跳（架构守护 Informational 1）：register 与
        # recover_orphans 在 _startup_liveness() 块**之前**执行，若该段超看门狗 180s
        # 且尚未写出心跳，daemon 会把健康 worker 树级误杀。探测段入口的同步刷心跳
        # 只覆盖块内——这里把「块外启动段」也先落一次信号（mtime 基线），后续由
        # _startup_liveness 的 ticker 续刷。
        _touch_liveness_heartbeat()
        try:
            ids, probe_url = await client.register(installed, device_name=device,
                                                   cli_version=_read_local_worker_version(),
                                                   local_skills=_local_skills)
        except CredentialRevokedError:
            # Issue #3878：启动即被拒（凭据在 worker 停机期间被吊销/换签）——落终态，
            # 下次 daemon/看门狗拉起由启动闸门拦下（零 HTTP），不再每次重启重放一条 401。
            _note_credential_invalid(client, device, installed,
                                     reason="401 credential revoked (startup register)")
            print("RUNTIME_TOKEN rejected (revoked or invalid), worker exiting. "
                  "Reinstall with a new credential to rejoin.", file=sys.stderr)
            log.error("register 401: credential revoked/invalid, exiting (code 42)")
            raise SystemExit(42)
        if _register_failed(ids, installed):
            log.error("Register failed (check RUNTIME_TOKEN / server URL)")
            return
        # Issue #3878：注册成功 = 服务端认可当前 token——清除历史终态（换 token
        # 自动失效之外的另一条自愈通道：终态只对被拒绝的 token 有效）。
        _clear_credential_terminal()
        # Issue #471 C1：无引擎 worker（ids=[]）注册成功即成功——正常状态进入主循环：
        # 心跳维持凭据在线，周期性 re-register 自动拾起后续安装的引擎。
        # 此前判失败退出 → daemon/systemd 无限重启 + 安装脚本 30s 验证失败回滚循环。
        # v3.0 启动探测（B）：GET probe_url 验证完整链路（网络+签名+读取）
        global _OBS_SUPPORT
        if probe_url:
            try:
                # 同上下：同步 urlopen 必须入线程池，否则启动期就把 loop 占住
                # （心跳/认领协程还没起来就先卡 5s，重试起来会叠加）。
                def _probe_obs():
                    with _urllib.urlopen(probe_url, timeout=5) as _r:
                        return _r.read()
                _OBS_SUPPORT = bool(await asyncio.to_thread(_probe_obs))
            except Exception as e:
                log.warning(f"[skill] 启动探测失败（走 skill_files 兜底）: {type(e).__name__}")
        log.info(f"OBS 直连能力探测: supports_obs_url={_OBS_SUPPORT}")
        # rid → 引擎实例名（`{type}-{device}`）。PR #2066 审查 Optional ①：register
        # 逐条过滤后 `ids` 可能比 `installed` 短，不能再用 zip 位置对齐；按回包 name
        # 配对（与 _reregister 同一实现），明细缺失时回退位置对齐。
        engine_by_rid = _engine_by_rid_from_register(client, ids, installed, device)
        log.info(f"RuntimeAgent registered: {ids} -> {server}, engines={list(engine_by_rid.values())}, "
                 f"poll={poll}s heartbeat={heartbeat}s max_concurrent={max_concurrent}")
        # 同 register 前的那次（见上方 CS 修）——孤儿回收也在 _startup_liveness() 块外，刷一次心跳。
        _touch_liveness_heartbeat()
        await _recover_orphans(client, ids, phase="startup")
        # 注册成功后立即执行一轮引擎探测（线程池 + 总预算），
        # 确保第一次心跳上报时 probe_results 非空，使服务端及时纠正 healthy（ok→升级 / fail→降级）。
        # Issue #2791（P1-13）：注册 = 「启动完成事件」——没 ok 的引擎进首探窗口退避重试，
        # 而不是干等 600s 周期探测。决策/重试链单点在 _probe_after_registration。
        # Issue #5371：旧写法 `await asyncio.to_thread(...)` 无界等待，hermes ACP 探测一旦
        # 停摆就永远不返回，_run_loop / 在线态心跳永不启动。现在总预算内收口，超时即 fail。
        # Issue #5371 复审 F1r：判活心跳必须盖住「探测 + 启动巡检」整段——
        # 巡检里的 git 调用上界 900s，远超 daemon 看门狗窗口 180s。
        async with _startup_liveness():
            await _run_registration_probe(installed)

            await _patrol_workspaces_startup()

        _worker_sweep_task = None
        try:
            from src.domains.runtime.engine.cleanup import sweep_loop
            _worker_sweep_task = asyncio.create_task(sweep_loop())
            log.info("Worker sweeper loop started")
        except Exception as e:
            log.warning(f"Worker sweeper loop start failed: {e}")

        try:
            await _run_loop(client, ids, poll, heartbeat, max_concurrent, engine_by_rid,
                            installed=installed, device_name=device)
        except CredentialRevokedError:
            # 凭据被主控吊销（revoke）——正常退出而非无限重试：
            # 心跳 401 / 任务执行中 401 都会走到这里。
            # 退出码 42 区分于崩溃退出（daemon/看门狗可据此决定是否重启）。
            # Issue #3878：落终态（幂等——周期/强制重注册路径已写过的直接跳过），
            # 保证「心跳/任务路径首遇 401」也有本地可见终态，重启后由启动闸门拦下。
            _note_credential_invalid(client, device, installed,
                                     reason="credential revoked by server (run loop)")
            print("RUNTIME_TOKEN revoked by server, worker exiting. "
                  "Reinstall with a new credential to rejoin.", file=sys.stderr)
            log.error("credential revoked by server, worker exiting (code 42)")
            raise SystemExit(42)
        finally:
            if _worker_sweep_task and not _worker_sweep_task.done():
                _worker_sweep_task.cancel()
            await client.close()

    asyncio.run(_amain())


if __name__ == "__main__":
    # fail-fast：引擎必须以任务属主身份运行。以 root 运行会在 grape-workspaces 下留下
    # root 拥有的目录，随后业务侧（grape）写 issue/<agent> 目录直接 EACCES ——
    # 2026-11-16 #96/#97 流水线卡死的真实根因（runtime-agent.service 里 User=root）。
    # Windows 没有 os.geteuid（AttributeError），必须 hasattr 守卫：否则任何 Windows
    # worker 升级到该版本都会在 __main__ 阶段秒退 → daemon 重试 10 次后放弃 → 升级即离线。
    _euid_is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    # --self-check：给安装/升级脚本用的「能否启动」预检（在停旧 worker 之前跑）。
    # 必须走同一段守卫表达式，这样同类平台差异（如 Windows 无 geteuid）在预检期就暴露。
    if "--self-check" in sys.argv[1:]:
        # 2026-11-19：除了守卫表达式，再多验一层「任务路径要用到的 public 面能否 import」。
        # 事故：Windows worker 缺 fastapi，任务跑到 skill scope 解析才炸（`stream failed`），
        # 安装脚本完全无法预知。这里把 worker 任务路径实际会 import 的跨域 public 面拉一遍，
        # 缺依赖在预检期就 fail，升级直接中止、旧 worker 继续跑。
        _missing = []
        for _m in (
            "src.domains.runtime.public",
            "src.domains.mgmt.public",
            "src.domains.insight.public",
            "src.domains.runtime.engine.skill_materialize",
            "src.kernel.repo_key",
        ):
            try:
                __import__(_m)
            except Exception as _ie:
                _missing.append(f"{_m}: {type(_ie).__name__}: {_ie}")
        if _missing:
            print("self-check FAILED: worker task-path imports broken:", file=sys.stderr)
            for _line in _missing:
                print(f"  - {_line}", file=sys.stderr)
            raise SystemExit(_EXIT_PREFLIGHT_FAILED)
        try:
            from src.kernel.session_manager import db as _schema_db
            from src.domains.runtime.distributed_locks_schema import (
                REPAIR_HINT as _schema_hint, startup_selfcheck)
            startup_selfcheck(_schema_db)
        except Exception as _schema_e:
            print("self-check FAILED: branch guard runtime schema not ready:", file=sys.stderr)
            print(f"  - {_schema_e.__class__.__name__}: {_schema_e}", file=sys.stderr)
            try:
                print(f"  fix: {_schema_hint}", file=sys.stderr)
            except Exception:
                print("  fix: reinstall/upgrade the worker package and run "
                      "python -m src.domains.runtime.distributed_locks_schema --ensure "
                      "in the worker install root", file=sys.stderr)
            raise SystemExit(_EXIT_PREFLIGHT_FAILED)
        print(f"self-check ok: platform={sys.platform} euid_guard={'root' if _euid_is_root else 'nonroot'} "
              f"task_path_imports=5 schema=ok")
        raise SystemExit(0)
    if _euid_is_root and os.environ.get("GRAPE_ALLOW_ROOT_ENGINE") != "1":
        print("refusing to run the engine as root: workspace files would be root-owned and "
              "business writes (issue/<agent> dirs) would fail with EACCES. "
              "Run as the task owner (User=grape) or set GRAPE_ALLOW_ROOT_ENGINE=1.",
              file=sys.stderr)
        raise SystemExit(78)
    main()
