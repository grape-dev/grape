# -*- coding: utf-8 -*-
"""codearts-acp 后端 — 内部版 codearts runtime（2.02 线）的 ACP 接入（P0b 接入样板）。

按 P0a/P0b 目标形态接入（executor.py _stream_acp docstring 认定）：
descriptor（codearts-acp.json）+ 本薄 backend + _BACKENDS 一行注册 +
probe_dispatch impl token 一行 + discover capability token 一行，零 executor
分派核心改动、零名字分支。

版本事实（docs/todo/2026-11-19-codearts-26.11.11-provider-acp.md，实测）：
- 公网 26.x（26.8.8 / 26.11.11）：`codearts acp` 在 BLOCKED_COMMANDS2 被封装层
  硬封禁（KERNEL_APP_TYPE="cli" 编译期字面量），本引擎对它恒 installed=False
  （discover.capability=codearts_acp → codearts_acp_capable 判定）。
- 内部 runtime（包版本 1.0.6，自报 2.02）：ACP stdio JSON-RPC 完整可用——
  initialize → session/new(configOptions: model/mode) → session/update
  (agent_message_chunk / usage_update / state_update) → session/prompt
  (stopReason=end_turn)。与 hermes/hwcloud 同为 stdio 形态，无需 acpws 桥。

quirk 清单（全部收在本模块，不进共享层）：
1. ACP 进程级存在性门禁：CODEARTS_CLI_AK/SK 缺失时 initialize 不会来
   （打印「认证失败，没有设置环境变量…」）——get_env 对二者 setdefault dummy
   （存在性闸门，dummy 可过；真值走 user_credentials → _collect_server_env 注入）。
2. 自定义 provider 注册表闸门：26.11.x / 内部版共用同一机制——不设
   CUSTOM_PROVIDER_KEYS 则 provider 注册表为空，所有任务 Model not found
   （§2/§10.4 双版本实测）。get_env 从 codearts_cli.json 的 provider 键派生
   该值，env CUSTOM_PROVIDER_KEYS 显式指定优先。
3. session/new 已带模型默认值（codearts_cli.json 的 model 字段，
   §10.7 实测 currentValue="opengw/glm-5.3"），无需 session/set_config_option。
4. agent_message_chunk / tool_call 形态与基类 _ACPSimpleClient 默认处理一致
   （content.text / title+rawInput），无需客户端子类；usage_update 基类忽略
   （usage.mode=none，一期不做账本，token 计量后续按 usage_update 轨道补）。

与本文件配套的单测: tests/runtime/test_codearts_acp_engine.py（L1 段，
fake stdio 引擎 + 能力闸门/派生单测）。B7 契约套件 L0 自动纳入本 descriptor。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
from typing import Generator

from src.domains.runtime.agents.acp_client import _ACPSimpleClient

log = logging.getLogger("devops-bot")

_MODEL_CONFIG_PATH = os.path.join(
    os.path.expanduser("~"), ".codeartsdoer", "codearts_cli.json"
)

# B2 具名常量（PR #2272 F2 整改 + 第 3 轮 C1 实测替换占位）。
# ① initialize/session-new 的 JSON-RPC 应答等待：30s = 2.5× 冷启动 P95 余量。
#    实测（内部 2.02 真机 /usr/local/bin/codearts，2026-11-26，10 轮冷启动
#    initialize+session/new 端到端）：p50=7.94s / p95=11.70s / max=11.70s。
_ACP_REQUEST_TIMEOUT = 30.0
# ② 深探子进程 kill 后 wait() 收尾等待：5s = 40× 实测 max 余量。
#    实测（同上 10 轮）：max=0.119s、p50=0.064s——kill 后子进程亚秒退出，
#    5s 只作异常兜底（正常路径远早于该值返回）。
_PROC_KILL_WAIT = 5.0
# ③ 事件泵 prompt_done 轮询间隔：0.05s = 同层既有引擎一致口径
#    （aishell_acp.py:502 / hermes_acp.py:739,2181 / hwcloud_acp.py:588，
#    QA 第 4 轮 C1' 裁定对齐，不再独立占位）。
_EVENT_PUMP_INTERVAL = 0.05
# ④ 子进程遗言落袋余量：EOF 收口后等 stderr 末行写完的短暂 sleep。
#    0.1s = 2× _EVENT_PUMP_INTERVAL 口径（同模块既有节拍），非实测约束。
_CRASH_TAIL_GRACE = 0.1
# PR #2272 F3：ACP 模式默认数据目录（folder-trust 必须写到 CLI 实际读取的位置）。
# 实测口径（2026-11-27，本机内部 2.02）：无 KERNEL_DATA_DIR 时 kernel 日志与
# opencode.db 均落 ~/.local/share/opencode（XDG_DATA_HOME 可覆盖，与
# usage_collect.py:95 同一约定）——settings.json 同源。~/.codeartsdoer/cli-data
# 是 ndjson/run 模式显式 setdefault 的口径（engine/codearts.py:177），不是 ACP
# 默认读取位置；此前把信任预写落到那里 = 纯净机静默 no-op（架构守护 F3）。
# 显式 KERNEL_DATA_DIR（get_env quirk 6 注入或运维覆盖）优先级最高。
_OPENCODE_DATA_DIRNAME = "opencode"


def _acp_data_dir(env: dict | None) -> str:
    """folder-trust 写入目录 = CLI 实际读取的数据目录（PR #2272 F3 单源）。

    优先级：env KERNEL_DATA_DIR（quirk 6 隔离注入 / 运维显式覆盖）→
    XDG_DATA_HOME/<opencode> → ~/.local/share/<opencode>（CLI 默认同源）。
    """
    env = env or {}
    if env.get("KERNEL_DATA_DIR"):
        return env["KERNEL_DATA_DIR"]
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "share")
    return os.path.join(data_home, _OPENCODE_DATA_DIRNAME)


class _FolderTrustLock:
    """folder-trust 读改写的跨平台文件锁（PR #2272 F4）。

    POSIX 用 fcntl.flock；Windows 用 msvcrt.locking（本仓 os_adapter 明确
    登记了 codearts 的 Windows 安装位，prepare_env 不能在该平台静默 no-op）。
    两者皆不可用（非预期平台）时退化为无锁执行并留痕——信任写入失败本就
    不阻断任务（prepare_env 宽 except 语义），锁缺失同理降级而非吞掉整步。
    """

    def __init__(self, lock_path: str):
        self._path = lock_path
        self._fh = None

    def __enter__(self):
        self._fh = open(self._path, "w")
        try:
            import fcntl
            fcntl.flock(self._fh, fcntl.LOCK_EX)
        except ImportError:
            # Windows: msvcrt.locking（Linux stubs 无该属性，用 getattr 兜住
            # 静态检查；运行时本分支只在 fcntl 不可用的平台上触达）
            try:
                import msvcrt
                _lock = getattr(msvcrt, "LK_LOCK", None)
                _fn = getattr(msvcrt, "locking", None)
                if _lock is None or _fn is None:
                    raise ImportError("msvcrt.locking unavailable")
                self._fh.seek(0)
                _fn(self._fh.fileno(), _lock, 1)
            except (ImportError, OSError) as e:
                log.warning(f"folder-trust lock unavailable, "
                            f"proceeding unlocked: {e}")
        except OSError as e:
            log.warning(f"folder-trust flock failed, proceeding unlocked: {e}")
        return self

    def __exit__(self, *exc):
        if self._fh is None:
            return False
        try:
            import fcntl
            fcntl.flock(self._fh, fcntl.LOCK_UN)
        except (ImportError, OSError):
            try:
                import msvcrt
                _unlock = getattr(msvcrt, "LK_UNLCK", None)
                _fn = getattr(msvcrt, "locking", None)
                if _unlock is not None and _fn is not None:
                    self._fh.seek(0)
                    _fn(self._fh.fileno(), _unlock, 1)
            except (ImportError, OSError):
                pass
        try:
            self._fh.close()
        except OSError:
            pass
        self._fh = None
        return False


def _prewrite_folder_trust(data_dir: str, cwd: str) -> None:
    """把 cwd 幂等并入指定数据目录的 trustedFolders（prepare_env / 探活共用）。

    _FolderTrustLock 串行化读改写（F4 跨平台锁）；write_trust_settings 保留
    enabled 标志（精确放行，而非全局关信任）。
    """
    from src.domains.runtime.engine.codearts import write_trust_settings
    os.makedirs(data_dir, exist_ok=True)
    lock_path = os.path.join(data_dir, ".folder-trust.lock")
    with _FolderTrustLock(lock_path):
        write_trust_settings(data_dir, [cwd])


def _custom_provider_keys() -> str:
    """从 codearts_cli.json 的 provider 键派生 CUSTOM_PROVIDER_KEYS（§2 闸门）。

    env CUSTOM_PROVIDER_KEYS 显式指定优先；config 读取失败回退空串
    （= 不注册自定义 provider，任务将报 Model not found——探测/日志可诊断，
    不在此猜测默认值掩盖配置缺失）。
    """
    explicit = (os.environ.get("CUSTOM_PROVIDER_KEYS") or "").strip()
    if explicit:
        return explicit
    try:
        with open(_MODEL_CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
        providers = cfg.get("provider") or {}
        keys = [k for k in providers.keys() if k and k != "huaweicloud-maas"]
        return ",".join(sorted(keys))
    except Exception:
        return ""


def codearts_acp_capable(cli_path: str) -> bool:
    """discover 防误识别闸门：该 codearts 二进制是否真的放行 `acp` 子命令。

    公网 26.x：`acp` 在 BLOCKED_COMMANDS2，`codearts acp --help` 打印
    `The 'acp' command is not supported.` 且 exit 1 → False；
    内部 2.02：正常打印 usage 且 exit 0 → True。
    判据只看实际行为，不看版本号（§10.6：两版本线参数互斥，版本号不可靠）。

    探测骨架（缓存/负 TTL/env 可调超时/告警去重/显式 utf-8 解码）复用
    cli_capability_probe.run_capability_probe——#1190 已确立口径单源化
    （PR #2272 F7 整改），判据差异只在本函数的 judge 回调里。
    """
    if not cli_path:
        return False

    def _judge(returncode: int, out: str, tail: str) -> tuple[bool, str]:
        if returncode != 0:
            return False, f"exit={returncode}" + (f": {tail}" if tail else "")
        if "not supported" in out:
            return False, ("acp command blocked (public 26.x BLOCKED_COMMANDS2)"
                           + (f": {tail}" if tail else ""))
        return True, ""

    from src.domains.runtime.agents.cli_capability_probe import run_capability_probe
    return run_capability_probe(
        cli_path, ["acp", "--help"], _judge, "codearts-acp",
        cache=codearts_acp_capable._cache, warned=codearts_acp_capable._warned,
    )


codearts_acp_capable._cache = {}    # cli_path -> (monotonic_ts, capable, ttl_used)
codearts_acp_capable._warned = set()  # (cli_path, reason) 告警去重


def _probe_codearts_acp(cli_path: str) -> dict:
    """深探（probe_dispatch impl token=codearts_acp）：initialize + session/new。

    到 session/new 为止 = ACP 通道活 + AK/SK 存在性门已过（dummy 可过）。
    不发 session/prompt——模型调用会打真实网关（dummy AK 下 503 IAM unavailable
    是华为侧正常回包，不是本引擎不健康，§10.2 实测），探活只判通道不判模型。

    folder-trust 预写（真机事故根因）：探活曾用 worker cwd
    （如 worker 部署根目录）裸起进程——folderTrust.enabled 且 cwd 不在
    trustedFolders 时 CLI 读完 AK/SK 即 fatal exit 1，request() 死等满
    30s 把真因掩盖成超时。探活与执行（prepare_env）不同：不该动宿主真实
    数据目录，也不依赖「探活 cwd 恰好被信任」——用专用探针数据目录
    （KERNEL_DATA_DIR 重定向到 <data_dir>-probe，同 ndjson probe_env 的
    cli-data-probe 思路）并在其中把探活 cwd 写进 trustedFolders。预写失败
    降级继续（探活会走到 folder-trust 闸门，由 EOF 快速失败带出真因）。
    """
    import time as _time

    if not cli_path:
        return {"status": "fail", "latency": 0, "error": "codearts CLI not found"}
    env = dict(os.environ)
    env.setdefault("CODEARTS_CLI_AK", "dummy")
    env.setdefault("CODEARTS_CLI_SK", "dummy")
    try:
        _probe_dir = _acp_data_dir(env) + "-probe"
        _prewrite_folder_trust(_probe_dir, os.getcwd())
        env["KERNEL_DATA_DIR"] = _probe_dir
    except Exception as e:  # noqa: BLE001 - 信任预写失败不阻断探活，留痕即可
        log.warning(f"codearts-acp probe folder-trust prewrite failed: {e}")
    _kw: dict = {}
    if hasattr(os, "getpgid"):
        _kw["start_new_session"] = True
    start = _time.time()
    proc = None
    try:
        proc = subprocess.Popen(
            [cli_path, "acp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, bufsize=0, **_kw,
        )
        assert proc.stdin is not None and proc.stdout is not None
        client = _ACPSimpleClient(stdin=proc.stdin, stdout=proc.stdout, label="probe-codearts-acp ")
        err_out: list[str] = []

        def _stderr_reader():
            assert proc.stderr is not None
            for raw in proc.stderr:
                err_out.append(raw.decode("utf-8", "replace"))
            # keep last line

        threading.Thread(target=_stderr_reader, daemon=True).start()

        def _reader():
            assert proc.stdout is not None
            try:
                for raw in proc.stdout:
                    try:
                        client.handle_line(raw.decode("utf-8", "replace").strip())
                    except Exception:
                        pass
            finally:
                # 子进程秒退（管道 EOF）不再让 request() 死等满 30s：
                # 立即 fail 所有 pending，错误带出退出码（顺带修）。
                _exit = proc.poll()
                client.notify_eof(
                    f"agent exited early (exit={_exit})"
                    if _exit is not None else "agent stdout closed (EOF)")

        threading.Thread(target=_reader, daemon=True).start()

        init, err = client.request("initialize", {
            "protocolVersion": 1,
            "clientInfo": {"name": "grape-probe", "version": "0.1.0"},
            "clientCapabilities": {},
        }, timeout=_ACP_REQUEST_TIMEOUT)
        if err or not init:
            _tail = (err_out[-1].strip() if err_out else "")[:200]
            # AK/SK 存在性门禁的失败文案（§5：exit 0 但打印认证失败）
            if "CODEARTS_CLI_AK" in "\n".join(err_out) or "认证失败" in "\n".join(err_out):
                return {"status": "fail", "latency": round(_time.time() - start, 1),
                        "error": "ACP auth gate: CODEARTS_CLI_AK/SK not set"}
            _why = " | ".join(x for x in (err, _tail) if x)
            return {"status": "fail", "latency": round(_time.time() - start, 1),
                    "error": f"initialize no response ({_why})"}

        sess, err = client.request("session/new",
                                  {"cwd": os.getcwd(), "mcpServers": []},
                                  timeout=_ACP_REQUEST_TIMEOUT)
        latency = round(_time.time() - start, 1)
        if err or not (sess or {}).get("sessionId"):
            return {"status": "fail", "latency": latency,
                    "error": f"session/new failed: {err}"}
        return {"status": "ok", "latency": latency, "error": "",
                "output": "ACP initialize + session/new OK"}
    except subprocess.TimeoutExpired:
        return {"status": "fail", "latency": round(_time.time() - start, 1),
                "error": f"timeout ({_ACP_REQUEST_TIMEOUT}s)"}
    except FileNotFoundError:
        return {"status": "fail", "latency": 0, "error": "CLI not found"}
    except OSError as e:
        # spawn 三态（PR #2272 F5 整改）：资源类 spawn 失败（EMFILE/ENOMEM 等）
        # 单独成态——service.py 认领闸门与 recovery 连续失败告警依赖 spawn_failed
        # 拦截派单（与 probe_dispatch.py ACP 分支同口径，判定统一走 acp_bootstrap）。
        from src.domains.runtime.engine.acp_bootstrap import _is_spawn_failure
        latency = round(_time.time() - start, 1)
        _msg = f"{type(e).__name__}: {e}"[:200]
        if _is_spawn_failure(e):
            return {"status": "spawn_failed", "latency": latency,
                    "error": f"spawn failed: {_msg}"}
        return {"status": "fail", "latency": latency, "error": _msg}
    except Exception as e:
        return {"status": "fail", "latency": round(_time.time() - start, 1),
                "error": str(e)[:200]}
    finally:
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=_PROC_KILL_WAIT)
            except Exception:
                pass


class CodeArtsACPBackend:
    """codearts-acp ACP 后端 — 不走 build_args/parse_output，stream_execute 直 yield 事件。"""

    name = "codearts-acp"
    binary = "codearts"
    prompt_via_stdin = False  # ACP 模式用 JSON-RPC，不用 stdin 传 prompt

    # [P0a A3] ACP 能力钩子：executor.stream_agent 按 callable(acp_backend) 分派
    # 统一 _stream_acp。本 backend 自身就是 ACP 后端 → 返回 self。
    def acp_backend(self):
        return self

    @staticmethod
    def _capable_cli_path(find_cli_fn) -> str:
        """Issue #471-C2(ACP)：双版本共存机器上选第一个 capable 的 CLI。

        find_cli 返回 PATH/兜底的第一个命中，不区分外部版 26.x 与内部版 2.x
        （双版本验证机实测：PATH 上有 26.11.11、runtime 包里有 2.02 时，find_cli 命中
        外版，`codearts acp` 直接 not supported exit 1）。本引擎的执行器必须
        是内部版——按候选序逐个跑 codearts_acp_capable 行为探测
        （缓存生效，单候选成本一次 --help），返回第一个放行 acp 的路径；
        全部落空回退 find_cli 原值（discover 闸门会以同一判据拒绝注册，
        行为一致不漂移）。
        PR #2272 F1：候选枚举下沉到 os_adapter.find_cli_candidates，
        discover 侧（executor.discover_backends）与执行侧同一候选序，
        双版本选型口径单源。
        """
        try:
            from src.domains.runtime.engine.os_adapter import find_cli_candidates
        except Exception:
            return find_cli_fn("codearts")
        for path in find_cli_candidates("codearts"):
            if codearts_acp_capable(path):
                return path
        _hit = find_cli_fn("codearts")
        return _hit or ""

    def build_args(self, prompt: str, session_id: str = "") -> list[str]:
        # ACP 模式不用 CLI 参数传 prompt；保留接口以兼容 AgentRuntime 契约
        return ["acp"]

    def get_env(self, account: str = "", user_id: int = 0) -> dict:
        """基础 env：存在性门禁 + provider 注册表闸门（见模块 docstring quirk 1/2）。"""
        env = os.environ.copy()
        env["NO_COLOR"] = "1"
        env["TERM"] = "dumb"
        # quirk 1：ACP 进程级 AK/SK 存在性门禁（真值由凭据注入链覆盖，dummy 保底过闸）
        env.setdefault("CODEARTS_CLI_AK", "dummy")
        env.setdefault("CODEARTS_CLI_SK", "dummy")
        # quirk 2：自定义 provider 注册表闸门
        keys = _custom_provider_keys()
        if keys:
            env["CUSTOM_PROVIDER_KEYS"] = keys
        # quirk 3：network-interceptor 禁装契约（对齐 legacy engine/codearts.py get_env）。
        # 内部版 runtime 2.02 的 fetch hook 默认拒绝一切外部域名（仅放行内网 IP 与
        # .huawei.com/.myhuaweicloud.com 后缀）；PLUGIN_ENV=hc 时 runtime 明确跳过
        # interceptor 安装（"hc do not need to setup network interceptor"），
        # OPENCODE_MODE=tui 同为其策略开关。缺这两个变量 → 自定义 provider baseURL
        # 被 NetworkInterceptedError 拦截，拦截文案还会被当模型回复吐回（2026-11-26
        # event 33 实测：无 env 回复即 "Network request blocked: …"，
        # 补齐后同 prompt 真实返回 "ok"）。
        env.setdefault("PLUGIN_ENV", "hc")
        env.setdefault("OPENCODE_MODE", "tui")
        # quirk 5：模型 provider 注册链（对齐 legacy engine/codearts.py get_env）。
        # OPENCODE_CONFIG 指向含 provider.opengw 的配置文件 + CUSTOM_PROVIDER_KEYS
        # 放行合并——缺一即 Model not found / 回落华为 maas 打 503（2026-11-27
        # wrapper 退役实测：无这组 env 时 custom-model-loader count=0，会话
        # 回复华为 snap-access 503；11-26 wrapper 时代同 CLI 日志 provider=opengw
        # 200）。KERNEL_CONFIG_DIR 同为 CLI 定位配置目录的锚（缺省回落不稳）。
        env.setdefault("OPENCODE_CONFIG", _MODEL_CONFIG_PATH)
        env.setdefault("KERNEL_CONFIG_DIR",
                       os.path.dirname(_MODEL_CONFIG_PATH))
        # quirk 6：防公网 opencode 库 schema-drift 撞库（2026-11-27 wrapper 退役实测）。
        # 内部版 CLI 默认把 opencode.db 开在 ~/.local/share/opencode/——若该目录
        # 已被公网 26.x 版本建过库（两版本表结构互不认），启动即
        # 'CREATE TABLE workspace ... already exists' 秒炸。公网版卸载不会清它的
        # 数据目录，所以"曾经装过公网版"的机器永远踩。判据 = 默认库文件存在且
        # 本机隔离目录（华为 runtime 包布局 cli-data/）也有库 → 注入隔离
        # KERNEL_DATA_DIR；其余机器（纯净/沙箱）走默认宿主路径零变化。
        # 显式 env 优先（setdefault 语义），运维可强制覆盖。
        if "KERNEL_DATA_DIR" not in env:
            _default_db = os.path.expanduser(
                "~/.local/share/opencode/opencode.db")
            _pkg_cli_data = os.path.expanduser(
                "~/runtime/codearts/cli-data")
            if os.path.exists(_default_db) and os.path.isdir(_pkg_cli_data):
                env["KERNEL_DATA_DIR"] = _pkg_cli_data
        # quirk 4：CLI 定位不依赖 PATH——内部版 runtime 包的标准安装位
        # （~/runtime/codearts/installers/bin/，沙箱外华为包默认解包形态）
        # 与华为包通用安装位（~/.codeartsdoer/installers/）作为 find_cli 的
        # 兜底候选（engine_search_paths）；无 wrapper/PATH 注入的普通机也能
        # 发现引擎（2026-11-27：本地验证机手写 wrapper 退役的前提）。
        return env

    def prepare_env(self, env: dict, cwd: str = "") -> None:
        """Issue #471-C2(ACP)：per-task 预写 codearts folder-trust，根治无 TTY exit 1。

        与 codearts run 运行时（agent.py _prepare_codearts_data_dir）不同：ACP
        依赖宿主数据目录的 opencode.db / provider 配置，故不重定向 per-task
        KERNEL_DATA_DIR（重定向会触发空库 migration 等已知问题），只把任务
        cwd 幂等并入 CLI 实际读取的数据目录（_acp_data_dir，PR #2272 F3 单源）
        的 trustedFolders，保留 enabled 标志（精确放行，而非全局关信任）。
        并发多任务用 _FolderTrustLock 串行化读改写（PR #2272 F4：POSIX
        fcntl / Windows msvcrt，不再顶层 import fcntl 让 Windows 静默 no-op）。

        调用点：executor._stream_acp 已有 prepare_env 钩子（token 文件用途
        dsh 在用），本方法返回 None 即可（返回值仅 dsh 用于 token 清理）。
        详见 docs/todo/2026-11-27-codearts信任目录问题.md §5.1（本机实测：
        无 trust 时 codearts acp 在 initialize/session/new 阶段
        「文件夹未被信任: <cwd>」exit 1 → worker 熔断循环）。
        """
        try:
            _prewrite_folder_trust(_acp_data_dir(env), cwd or os.getcwd())
        except Exception as e:  # noqa: BLE001 - 信任预写失败不阻断任务，留痕即可
            log.warning(f"codearts-acp prepare_env folder-trust failed: {e}")
        return None

    def stream_execute(
        self,
        prompt: str,
        cwd: str,
        session_id: str = "",
        env: dict | None = None,
        max_exec_seconds: int = 600,
        agent_label: str = "",
    ) -> Generator:
        """ACP 协议执行，yield (event_type, data) 事件（契约与 aishell/hwcloud 一致）。

        事件：step_start / text / tool_use / tool_finish / tool_result /
        done{rc, exit_code, session_id, oc_session_id, text, stderr,
        stop_reason, errors}（exit_code/oc_session_id 为生产 ACP 契约主键，
        rc 为兼容别名——PR #2272 F1）。
        resume 一期不做（内部版 sessionCapabilities 含 resume，后续按需补）。
        """
        label = f"{agent_label} " if agent_label else ""
        from src.domains.runtime.engine.os_adapter import find_cli as _find_cli

        agent_cmd = self._capable_cli_path(_find_cli) or shutil.which(self.binary + ".cmd")
        if not agent_cmd:
            log.error(f"{label}codearts-acp ACP CLI not found in PATH")
            yield ("done", {
                "rc": -1, "exit_code": -1, "text": "", "session_id": session_id,
                "oc_session_id": session_id,
                "errors": ["codearts-acp engine not available: codearts CLI not found in PATH"],
                "stderr": "",
            })
            return

        proc_env = dict(env) if env else os.environ.copy()
        log.info(f"{label}codearts-acp ACP starting: cwd={cwd}")

        _popen_kwargs: dict = {}
        if hasattr(os, "getpgid"):
            _popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(
            [agent_cmd, "acp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=cwd or ".", env=proc_env, bufsize=0, **_popen_kwargs,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        try:
            from src.domains.runtime.agents.executor import _track_proc, _untrack_proc, _safe_terminate
        except ImportError:
            _track_proc = _untrack_proc = lambda p: None
            _safe_terminate = lambda p, l: None

        _track_proc(proc)

        client = _ACPSimpleClient(stdin=proc.stdin, stdout=proc.stdout, label=label)

        event_queue: list[tuple[str, object]] = []
        queue_lock = threading.Lock()
        reader_done = threading.Event()
        prompt_done = threading.Event()
        prompt_result: dict = {}
        stderr_tail: list[str] = []
        new_session_id = session_id
        collected_text: list[str] = []
        # 思考通道聚合（issue #5474 根因）：glm 推理档存在「整轮只出
        # agent_thought_chunk、零个 agent_message_chunk」的轮次——模型把完整
        # 答复起草在思考通道里然后 end_turn，done.text 为空，上游只能落
        #「本轮未生成答复」兜底文案（2026-12-08 grape-8070 实测：任务
        # t_8dffe285e9a4 thinking 140 条 / text 0 条，思考里已含完整目录清单）。
        # collected_thinking 留作 done.text 空轮的兜底素材。
        collected_thinking: list[str] = []

        def _enqueue(evt_type: str, data) -> None:
            with queue_lock:
                event_queue.append((evt_type, data))

        def _on_message(msg_type: str, content) -> None:
            # C-b（PR #2272 第 8 轮 C-b）：text chunk 在转发事件流的同时聚合进
            # collected_text——done.text 是 direct_executor/worker 侧 result_text
            # 的主键（exit_code=0 + text="" + errors=[] 会被当 completed 空文本
            # 上报），与 hermes/hwcloud 同层的聚合口径一致。chunk 是同一条输出
            # 流的连续片段（基类已把 agent_message_chunk 分派成 ("text", chunk)），
            # 按序拼接 "" 即完整原文，不插换行。
            if msg_type == "text":
                collected_text.append(content)
            elif msg_type == "thinking":
                # 同 C-b 口径：思考 chunk 按序聚合（拼接不加换行），
                # 供 done.text 空轮兜底，事件流转发不受影响。
                collected_thinking.append(content)
            _enqueue(msg_type, content)

        def _on_prompt_done(result: dict) -> None:
            prompt_result.update(result or {})
            prompt_done.set()

        client.on_message = _on_message
        client.on_prompt_done = _on_prompt_done

        def _reader():
            assert proc.stdout is not None
            try:
                for raw in proc.stdout:
                    line = raw.decode("utf-8", "replace").strip()
                    if line:
                        try:
                            client.handle_line(line)
                        except Exception:
                            pass
            finally:
                reader_done.set()

        def _stderr_reader():
            assert proc.stderr is not None
            for raw in proc.stderr:
                stderr_tail.append(raw.decode("utf-8", "replace"))
            del stderr_tail[:-20]  # 末 20 行遗言

        threading.Thread(target=_reader, daemon=True, name="codearts-acp-reader").start()
        threading.Thread(target=_stderr_reader, daemon=True, name="codearts-acp-stderr").start()

        try:
            yield ("step_start", {"message": "ACP session starting"})

            init, err = client.request("initialize", {
                "protocolVersion": 1,
                "clientInfo": {"name": "grape-agent", "version": "0.1.0"},
                "clientCapabilities": {},
            }, timeout=_ACP_REQUEST_TIMEOUT)
            if err or not init:
                _tail = ("".join(stderr_tail)).strip()[:300]
                yield ("done", {
                    "rc": -1, "exit_code": -1, "session_id": session_id,
                    "oc_session_id": session_id, "text": "",
                    "stderr": _tail,
                    "errors": [f"initialize failed: {err or 'no response'}"],
                })
                return

            sess, err = client.request("session/new",
                                       {"cwd": cwd or os.getcwd(), "mcpServers": []},
                                       timeout=_ACP_REQUEST_TIMEOUT)
            if err or not (sess or {}).get("sessionId"):
                _tail = ("".join(stderr_tail)).strip()[:300]
                yield ("done", {
                    "rc": -1, "exit_code": -1, "session_id": session_id,
                    "oc_session_id": session_id, "text": "",
                    "stderr": _tail,
                    "errors": [f"session/new failed: {err or 'no sessionId'}"],
                })
                return
            new_session_id = (sess or {}).get("sessionId") or ""

            # 与 hermes/hwcloud/mock 生产同构：prompt 前手工注册 pending
            #（_handle_response 只对 _pending 中的 id 触发 on_prompt_done）
            client.set_prompt_req_id(client.next_id())
            with client._lock:
                client._pending[client._prompt_req_id] = prompt_done
            client.write_line((json.dumps({
                "jsonrpc": "2.0", "id": client._prompt_req_id,
                "method": "session/prompt",
                "params": {"sessionId": new_session_id,
                           "prompt": [{"type": "text", "text": prompt}]},
            }) + "\n").encode("utf-8"))

            # 事件泵：prompt 结束、子进程 EOF 或超时前持续吐流
            deadline = None  # 由 max_exec_seconds 控制等待，不额外实现
            import time as _t
            deadline = _t.monotonic() + max_exec_seconds
            timed_out = False
            crashed = False
            while True:
                with queue_lock:
                    batch = list(event_queue)
                    event_queue.clear()
                for evt in batch:
                    yield evt
                if prompt_done.is_set():
                    break
                # PR #2272 F2：子进程 EOF 提前收口——stdout 关闭 + 进程已退出
                # 且 prompt 未答完 = 子进程崩溃/异常退出。此前会按满
                # max_exec_seconds 空等并把原因误写成 prompt timeout，真实
                # 病因（stderr 遗言）被丢弃；现在立即收口并带出末 20 行遗言。
                if reader_done.is_set() and proc.poll() is not None:
                    crashed = True
                    break
                if _t.monotonic() > deadline:
                    timed_out = True
                    break
                prompt_done.wait(timeout=_EVENT_PUMP_INTERVAL)

            # 收尾：drain 剩余事件
            with queue_lock:
                batch = list(event_queue)
                event_queue.clear()
            for evt in batch:
                yield evt

            if timed_out:
                yield ("done", {
                    "rc": -1, "exit_code": -1, "session_id": new_session_id,
                    "oc_session_id": new_session_id, "text": "",
                    "stderr": f"prompt timeout ({max_exec_seconds}s)",
                    "errors": ["prompt timeout"],
                })
                return

            if crashed:
                # 等 stderr 末行落袋（_CRASH_TAIL_GRACE），把子进程遗言带出来
                _t.sleep(_CRASH_TAIL_GRACE)
                _tail = ("".join(stderr_tail)).strip()[:300]
                _exit = proc.poll()
                _why = f"agent process exited early (exit={_exit})"
                yield ("done", {
                    "rc": -1, "exit_code": -1, "session_id": new_session_id,
                    "oc_session_id": new_session_id, "text": "",
                    "stderr": f"{_why}\n{_tail}" if _tail else _why,
                    "errors": [_why],
                })
                return

            stop_reason = prompt_result.get("stopReason", "")
            rc = 0 if stop_reason in ("end_turn", "") else 1
            # C-a（PR #2272 第 8 轮 C-a，seq#559 同型）：stopReason=error 时
            # PromptResponse 的 JSON-RPC error 详情此前被丢弃——errors=[]、
            # stderr=""，消费侧（engine/agent.py）只能拼出空壳失败消息
            # （"(engine reported no error details...)"），排障须登机器复现。
            # acp_client 把 {"stopReason": "error", "result": raw} 传给
            # on_prompt_done，raw["error"]["message"] 即网关/引擎回的真实
            # 原因，done 前补进 errors（截 300 字，与 hwcloud_acp 同口径）。
            done_errors: list[str] = []
            if stop_reason == "error":
                _pr = prompt_result.get("result") or {}
                if isinstance(_pr, dict) and isinstance(_pr.get("error"), dict):
                    _em = _pr["error"].get("message", str(_pr["error"]))[:300]
                    done_errors.append(f"prompt error: {_em}")
                else:
                    done_errors.append("prompt error: engine returned stopReason=error without details")
            full_text = "".join(collected_text)
            # 空轮思考兜底（issue #5474 根因）：end_turn 但零个 text chunk 时，
            # 以思考通道聚合文本作为 done.text——实测该形态下模型已在思考里
            # 起草完整答复（t_8dffe285e9a4：140 条 thinking 拼出完整目录清单），
            # 比落「本轮未生成答复」兜底文案更有用。仅 success 路径生效
            # （stopReason=error 不兜底，让 errors 按实失败语义上报）。
            # 标签（2026-12-08 用户裁定）：固定英文 "thinking:"，不做 i18n、
            # 不加 env 开关；思考在轮末一次性展示（非流式），置于正文位置。
            used_fallback = False
            if not full_text and rc == 0 and collected_thinking:
                full_text = (
                    f"thinking:{os.linesep}{os.linesep}"
                    f"{''.join(collected_thinking)}")
                used_fallback = True
            log.info(
                f"{label}codearts-acp done: stopReason={stop_reason}"
                f" text_chars={len(full_text)}"
                f" thinking_chunks={len(collected_thinking)}"
                f" used_thinking_fallback={used_fallback}")
            # done 契约对齐生产 ACP 形态（aishell/hermes 同层，PR #2272 F1 整改）：
            # exit_code 是 direct_executor/worker 侧的判定主键（worker 缺该键按
            # 「no done event」直接落 failed），oc_session_id 是续聊链路会话号。
            yield ("done", {
                "rc": rc, "exit_code": rc, "session_id": new_session_id,
                "oc_session_id": new_session_id, "text": full_text,
                "stderr": "",
                "stop_reason": stop_reason, "errors": done_errors,
            })
        finally:
            try:
                _safe_terminate(proc, f"{label}codearts-acp")
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                _untrack_proc(proc)
            except Exception:
                pass
