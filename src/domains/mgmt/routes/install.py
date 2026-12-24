"""[devbox pull-worker machine pool 2026-12] install-host admin + pull endpoints.

Spec: docs/todo/2026-12-04-devbox auto-install machine pool (B-1 pull model).
Two endpoint families, one router (independent file per spec section 10):

1. Admin console (require_admin): install-host pool CRUD + bootstrap command
   generation (mints a machine-level ``rta_`` credential with cred_type='pull',
   same table / same 401-revocation chain as user credentials).
2. Pull-worker endpoints (machine rta_ auth): ``GET /api/install/pending``
   (atomic claim of one pending install task -- PURE claim, no heartbeat
   semantics: online/resources live in runtime_credentials via the worker
   heartbeat chain, spec 2026-12-05 ruling 6/18) and ``POST /api/install/report``
   (result writeback). No inbound port, no generic remote execution surface --
   the only thing a pull credential can do is fetch the next install task and
   report its outcome.

Tables: grape_t_install_hosts / grape_t_install_records (mgmt domain, migration
202612070004). Host capacity is reserved atomically at queue time
(current_instances+1 WHERE current < max) and released when an install fails;
a failed install NEVER touches the user credential (spec section 9: keep it,
the manual install command still works).
"""
from src.kernel.audit.decorators import audited
import hashlib
import os
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from src.api.deps import require_admin
from src.domains.mgmt.schema_ddl import (
    INSTALL_HOST_DEFAULT_MAX_INSTANCES,
    INSTALL_HOST_DEFAULT_PLATFORM,
)
from src.kernel.config import log


def _env_conf(name: str, default: float) -> float:
    """Env-tunable numeric constant (B2, QA 2026-12-08 r14): conservative
    defaults that are still pending a measured five-source value ship as
    deployment-tunable instead of silent hard constants. Dirty/empty values
    fall back to the default (same contract as pull_worker_state.env_float)."""
    try:
        return float(os.environ.get(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


router = APIRouter(tags=["install"])

# ===== 数值出处（架构守护 B2「五源」口径，2026-12-08 QA 复审整改）=====
# Host considered "healthy" for scheduling while its machine credential's
# runtime_credentials.last_seen_at (worker heartbeat chain) is within this
# window. 五源①（项目记录 requirement）：heartbeat interval 为
# pull_worker.HEARTBEAT_INTERVAL 默认 15s（env PULL_WORKER_HEARTBEAT_INTERVAL）；
# 300s = 连续 20 次心跳缺失判死——容忍分钟级网络抖动/GC 停顿，又能在 5min 内
# 把死机踢出候选。心跳周期改值时本窗口须按 20 倍关系同步重算。
_HOST_FRESH_SECONDS = 300
# P0 reclaim (spec section 12-1): dispatched with no report for longer than the
# install subprocess timeout + margin -> abort + release the capacity slot.
# 五源①（项目记录）：3600 = 任务超时默认值（locales 的 runtime_timeout_hint
# 「任务超时（秒，默认 3600）」，env RUNTIME_TASK_TIMEOUT 可覆盖）；
# +600s margin = 40 × 15s heartbeat，覆盖子进程收尾与最后一次心跳落地。
# 安装超时改值时必须同步重算本阈值。
_DISPATCHED_RECLAIM_SECONDS = 4200
# pending on a dead host for longer than this -> abort + release.
# B2 (QA 2026-12-08 r16): derived, not a bare number -- 6x the host-fresh
# window (a pending record must outlive any live-but-queued host; 6x is the
# same multiple _DISPATCHED_RECLAIM_SECONDS keeps over the 3600s task cap
# with its 600s margin). Sourced from _HOST_FRESH_SECONDS, which carries the
# heartbeat-chain derivation above; the p99 claim latency measurement stays on
# the decision list, and GRAPE_INSTALL_PENDING_RECLAIM_SECONDS tunes it per
# deployment without a code change.
_PENDING_RECLAIM_SECONDS = _env_conf(
    "GRAPE_INSTALL_PENDING_RECLAIM_SECONDS", 6 * _HOST_FRESH_SECONDS)
# 单机默认容量（创建 host 未显式指定 max_instances 时使用）。
# B2 (QA r16): the unmeasured capacity default ships as 1 = strictly serial
# installs per host (a self-evident conservative floor, not a guessed 10);
# the measured capacity requirement stays on the decision list, admin sets a
# real capacity per host at creation, and
# GRAPE_INSTALL_HOST_DEFAULT_MAX_INSTANCES tunes the default per deployment.
_DEFAULT_MAX_INSTANCES = int(_env_conf(
    "GRAPE_INSTALL_HOST_DEFAULT_MAX_INSTANCES", INSTALL_HOST_DEFAULT_MAX_INSTANCES))
# max_instances 上界 = MySQL signed 32-bit INT 满量程（sqlite 为 64-bit）。
# 五源②（厂商默认）：MySQL INTEGER 有符号 32 位上限 2147483647。
_MAX_INSTANCES_CEIL = 2147483647
_PULL_CRED_TYPE = "pull"

# A13 可观测（架构守护第 8 轮）：install-pool 链路结果计数（claim / report / reclaim
# 三个低频机池动作的 outcome 分布）。注册失败降级 None 不阻断业务路径；经 registry
# 锚点复用同一实例（模式对齐 a2a_dispatch_idempotency._obs_counter，避免
# DuplicateTimeseries；worker 最小依赖不含 prometheus_client —— Issue #2923 同口径）。
_INSTALL_POOL_ANCHOR = "_grape_mgmt_install_pool_total"
_install_pool_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    from src.domains.insight import public as _ins_pub
    from prometheus_client import Counter as _Pc
    _reg = _ins_pub.prometheus_registry()
    _install_pool_total = getattr(_reg, _INSTALL_POOL_ANCHOR, None)
    if _install_pool_total is None:
        _install_pool_total = _Pc(
            "grape_mgmt_install_pool_total",
            "install-pool machine install chain outcomes (issue #6237 A13)",
            ["action", "outcome"], registry=_reg)
        setattr(_reg, _INSTALL_POOL_ANCHOR, _install_pool_total)
except Exception as _e:  # noqa: BLE001 - 观测降级
    _install_pool_total = None
    log.warning(f"install: install-pool counter unavailable: {type(_e).__name__}: {_e}")


def _pool_metrics(action: str, outcome: str) -> None:
    """埋点失败不改变业务判定（Metrics 不可用 = 降级观测）。

    A13 Traces 腿（架构守护 2026-12-08 第 10 轮）：同点开 feature_span，与
    counter 同锚（action/outcome 属性），OTel 未启用时零开销空上下文——机器侧
    pull_worker 无 OTLP endpoint 时行为不变。span 名带 mgmt.install_pool 前缀，
    与 counter grape_mgmt_install_pool_total 命名同源，Tempo 里可按
    service=grape-server-a + name 前缀检索安装链三动作。
    """
    from src.kernel.otel import feature_span
    with feature_span("mgmt.install_pool.%s" % action, {
            "install.action": action, "install.outcome": outcome}):
        if _install_pool_total is not None:
            try:
                _install_pool_total.labels(action=action, outcome=outcome).inc()
            except Exception:  # noqa: BLE001
                log.warning("install: install-pool metric bump failed")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _norm_origin(value: str) -> str:
    """校验并归一化一个「控制器 origin」：`scheme://host:port`，路径必须为空。

    严格口径（2026-12-07 裁定）：只接受 http/https；不允许 userinfo / query /
    fragment / 任何路径；host 转小写；默认端口补齐（http:80 / https:443）；
    含空白或超长一律非法。返回归一化字符串，非法返回 ""。

    为什么严格：这个值决定 `--server`，而安装任务会把**解密后的用户 rta_ token**
    交给该地址执行的 install-worker.sh。宽口径（前缀匹配/通配）等于把用户 token
    的落点交给机器自报值决定。
    """
    raw = (value or "").strip()
    if not raw or len(raw) > 200:
        return ""
    if any(ch in raw for ch in " \t\r\n"):
        return ""
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(raw)
    except Exception:  # noqa: BLE001 - malformed url
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return ""
    if parts.username or parts.password:
        return ""
    host = (parts.hostname or "").lower()
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return ""
    return f"{parts.scheme}://{host}:{port}"


def _server_config() -> dict:
    try:
        from src.kernel.config import read_server_config
        cfg = read_server_config() or {}
        return cfg if isinstance(cfg, dict) else {}
    except Exception:  # noqa: BLE001 - config unavailable: derive nothing
        return {}


def _origin_host(origin: str) -> str:
    try:
        from urllib.parse import urlsplit
        return (urlsplit(origin).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _host_is_ip(host: str) -> bool:
    import ipaddress
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _host_is_private(host: str) -> bool:
    """私有/回环/链路本地（RFC1918 + lo + 169.254）：这些地址出不了内网。"""
    import ipaddress
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


def _host_is_loopback(host: str) -> bool:
    """回环（localhost/127.*/::1/0.0.0.0）：远端安装机不可达，不算对外基址。"""
    if host in ("localhost", "::1", "0.0.0.0", "[::1]"):
        return True
    import ipaddress
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# 派生/探测开关与上次决策（用例里关掉探测，避免依赖测试机网络形态）
_DETECT_LOCAL_IPS = True
_PROBE_LOCAL_PORTS = True
_LAST_PROBES: list = []
_LAST_DECISION: tuple = ()
# host -> 最近一次被拒的自报 origin（告警去噪用）
_LAST_REJECT_WARN: dict = {}


def _port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    # [五源 rationale 2026-12-08 架构守护 B2] 0.4s = 本机 LAN RTT 上界（本地自检只探
    # 本机监听，无跨网段场景）；探多端口串行总耗时有上界（3 端口 < 1.5s），不拖慢 claim。
    """TCP 连一下 host:port（本地自检：地址存在但没监听 = 假候选）。

    只证明「本机在这个地址:端口上有监听」，**不证明远端可达**（防火墙/NAT 在中间）。
    但足以挡掉最常见的一种假候选：网卡地址在，nginx 却只绑定在另一个地址上。
    """
    import socket
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:  # noqa: BLE001 - refused/timeout/unreachable 都算不可用
        return False


def _default_route_ipv4() -> str:
    """默认出口网卡的本地 IPv4（纯标准库、跨平台）。

    UDP `connect()` 只让内核选路、**不发任何包**，随后 `getsockname()` 就是内核为本机
    选定的源地址——Linux / Windows / macOS 行为一致。换几个目标只为容错（无默认路由
    的内网机上全部失败 → 返回 ""）。
    """
    import socket
    for target in ("8.8.8.8", "223.5.5.5", "1.1.1.1"):
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(0.2)   # [五源 rationale] UDP connect 仅内核选路不发包，超时只防无路由黑洞；0.2s = 内核路由表查询耗时上界
            sock.connect((target, 53))      # UDP: 建连即选路，不产生流量
            return str(sock.getsockname()[0] or "")
        except Exception as _e:  # noqa: BLE001 - 无路由/沙箱禁用 socket：试下一个目标
            log.debug(f"install: default-route probe via {target} failed: {_e}")
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception as _e:  # noqa: BLE001 - 探测 socket 关闭失败无害
                    log.debug(f"install: probe socket close failed: {_e}")
    return ""


def _local_private_ipv4() -> list:
    """本机非回环私有 IPv4 候选（**只用标准库**，Linux/Windows/macOS 同一套代码）。

    来源两处：① 默认出口网卡地址（`_default_route_ipv4`）；
    ② `gethostbyname_ex(hostname)`（Windows 上常一次给出多块网卡地址；Linux 上通常
    只有 127.0.1.1，会被回环过滤掉）。只留私网地址。

    不枚举网卡名（标准库没有跨平台接口），也不按名字过滤：容器/隧道网卡的假候选由
    `_port_open` 试连挡掉——那一步比名字名单更准，且同样跨平台。
    """
    if not _DETECT_LOCAL_IPS:
        return []
    import ipaddress
    import socket
    cands = []
    primary = _default_route_ipv4()
    if primary:
        cands.append(primary)
    try:
        _h, _al, addrs = socket.gethostbyname_ex(socket.gethostname())
        cands += [str(a) for a in (addrs or [])]
    except Exception as _e:  # noqa: BLE001 - hostname 不可解析：只用默认出口地址
        log.debug(f"install: gethostbyname_ex failed, fallback to default route only: {_e}")
    out = []
    for addr in cands:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError as _e:
            log.debug(f"install: drop non-IP candidate {addr!r}: {_e}")
            continue
        if ip.version == 4 and ip.is_private and not ip.is_loopback and not ip.is_link_local \
                and addr not in out:
            out.append(addr)
    return out


def _primary_base(cfg: dict) -> str:
    """配置里的「主基址」：`install_host_base_url` > `server_base_url`。"""
    for key in ("install_host_base_url", "server_base_url"):
        val = (cfg.get(key) or "").strip()
        if val:
            return val
    return ""


def _explicit_base_configured(cfg: dict) -> bool:
    """四个 install 键任一有非空白值 = 显式配置（与 `_primary_base` 同口径：
    纯空白不算，否则会抑制 meta 回落）。"""
    lst = cfg.get("install_host_base_urls")
    if isinstance(lst, str) and lst.strip():
        return True
    if isinstance(lst, (list, tuple)) and any(str(p).strip() for p in lst):
        return True
    return any((cfg.get(k) or "").strip() for k in
               ("install_host_base_url", "browser_callback_url", "server_base_url"))


def _fallback_base() -> str:
    """server-config.json 四个 install 键都未显式配置时的回落基址。

    与全仓统一口径同源（get_server_base_url()：meta.server_base_url >
    webhook_url 派生），不另造解析；回环地址对远端安装机不可达，视为未
    配置（Issue #6667：生产只配 meta 时白名单不再恒空）。
    """
    try:
        from src.domains.mgmt.user.db import get_server_base_url
        raw = (get_server_base_url() or "").strip()
    except Exception as e:  # noqa: BLE001 - meta 不可读：回落空，决策走 unset
        log.warning(f"install: meta server_base_url unreadable, fallback empty: "
                    f"{type(e).__name__}: {e}")
        return ""
    if not raw:
        return ""
    base = _norm_origin(raw)
    if base and not _host_is_loopback(_origin_host(base)):
        return raw
    return ""


def _derived_internal_origins(cfg: dict, primary_raw: str) -> list:
    """主基址是**公网 IP** 时，自动补内网候选（运维不用手填）。

    裁定（2026-12-07 用户口径）：
    - 主基址是**域名** → 不补任何 IP（域名统一就用域名，DNS split-horizon 另说）；
    - 主基址是**内网 IP** → 已经可达，不补；
    - 主基址是**公网 IP** → 补一条内网 origin，来源按序：
      ① `browser_callback_url`（若其 host 是私有 IP——它本就是内网入口）；
      ② 本机网卡上探测到的私有 IPv4（同 scheme/port），**先试连一次该 ip:port**，
         连不上即丢弃（地址在、但没监听是常见假候选，例如 nginx 只绑了公网 IP）。
    探测结果存进 `_LAST_PROBES`，只用于日志（`_install_base_decision` 打印）。
    """
    global _LAST_PROBES
    _LAST_PROBES = []
    base = _norm_origin(primary_raw)
    if not base:
        return []
    host = _origin_host(base)
    if not _host_is_ip(host) or _host_is_private(host):
        return []                      # 域名 / 内网 IP：不派生
    from urllib.parse import urlsplit
    parts = urlsplit(base)
    scheme, port = parts.scheme, parts.port or (443 if parts.scheme == "https" else 80)
    out = []
    cb = _norm_origin(cfg.get("browser_callback_url") or "")
    if cb and _host_is_private(_origin_host(cb)):
        out.append(cb)
        _LAST_PROBES.append((cb, "declared"))
    for addr in _local_private_ipv4():
        cand = f"{scheme}://{addr}:{port}"
        if _PROBE_LOCAL_PORTS and not _port_open(addr, port):
            _LAST_PROBES.append((cand, "unreachable-local"))
            continue
        _LAST_PROBES.append((cand, "ok" if _PROBE_LOCAL_PORTS else "unprobed"))
        if cand not in out:
            out.append(cand)
    return out


def _install_base_decision() -> "tuple[list, str]":
    """(白名单, 默认下发基址)，并在**结果变化时**打一条可定位的日志。

    claim 每 30s 调一次；只有决策变化才 log.info，避免刷屏（kind=unset 例外：
    空白名单是配置缺陷，常态打 warning 可诊断）。日志里带主基址、主基址种类
    （域名/公网 IP/内网 IP）、每个内网候选的探测结论和最终选定值。
    """
    global _LAST_DECISION
    cfg = _server_config()
    primary_raw = _primary_base(cfg)
    # 显式配置优先：四个键任一有非空白值就不回落（不把 meta 值合并进白名单，
    # 否则等于为同一事实维护第二配置源，显式覆盖语义被稀释）。
    explicit = _explicit_base_configured(cfg)
    fallback = "" if explicit else _fallback_base()
    if not primary_raw and fallback:
        primary_raw = fallback
    allow_raw = []
    lst = cfg.get("install_host_base_urls")
    if isinstance(lst, str):
        allow_raw += [p for p in lst.split(",")]
    elif isinstance(lst, (list, tuple)):
        allow_raw += [str(p) for p in lst]
    for key in ("install_host_base_url", "browser_callback_url", "server_base_url"):
        if cfg.get(key):
            allow_raw.append(str(cfg[key]))
    if fallback:
        allow_raw.append(fallback)
    allow_raw += _derived_internal_origins(cfg, primary_raw)
    probes = list(_LAST_PROBES)
    allow = []
    for item in allow_raw:
        norm = _norm_origin(item)
        if norm and norm not in allow:
            allow.append(norm)
    primary = _norm_origin(primary_raw)
    if primary:
        phost = _origin_host(primary)
        kind = ("domain" if not _host_is_ip(phost)
                else ("private-ip" if _host_is_private(phost) else "public-ip"))
        internal = [u for u in allow if _host_is_private(_origin_host(u))] if kind == "public-ip" else []
        default = internal[0] if internal else primary_raw.strip().rstrip("/")
    else:
        kind = "unset"
        cb = (cfg.get("browser_callback_url") or "").strip().rstrip("/")
        default = cb or ""
    sig = (primary_raw, kind, tuple(allow), default)
    if kind == "unset":
        # 空白名单是配置缺陷（自报值必拒、bootstrap 命令为空）：常态可见可诊断，
        # 不等变化。其余按变化打一条。
        log.warning(f"install: base decision primary={primary_raw!r} kind=unset "
                    f"allowlist={allow} -> default={default!r}; no external base "
                    f"configured (install_host_base_urls / browser_callback_url / "
                    f"server_base_url / meta.server_base_url)")
    elif sig != _LAST_DECISION:
        log.info(f"install: base decision primary={primary_raw!r} kind={kind} "
                 f"allowlist={allow} probes={probes} -> default={default!r}")
    _LAST_DECISION = sig
    return allow, default


def _install_base_urls() -> list:
    """允许下发给安装机的控制器 origin 白名单（有序去重，见 `_install_base_decision`）。"""
    return _install_base_decision()[0]


def _install_default_base() -> str:
    """下发给安装机的默认基址（见 `_install_base_decision`）。"""
    return _install_base_decision()[1]


def _server_base() -> str:
    """Authoritative outbound controller URL for machine-pool bootstrap commands.

    e2e 2026-12-05 correction: must be the NGINX ENTRYPOINT, not worker_connect_url
    -- the latter is often configured as the worker-process direct port
    (127.0.0.1:8083) for cloud workers on the same host, which is unreachable from
    the remote machine a pull worker installs on, and lacks the mgmt-side routes
    (/api/install/*, /api/runtime/install-pull) anyway.

    2026-12-07: `install_host_base_url` (when configured) now wins over
    `server_base_url`, so production can hand out one domain while sandbox
    callback keep using server_base_url.
    """
    return _install_default_base()


def _resolve_reported(reported: str, allowed: list) -> "tuple[str, str]":
    """自报 origin 的白名单裁决：(要落库的值, 拒绝时的 warn 文本)。

    不在白名单 → 落库值 ""（**不覆盖**库里既有值），并给一条可检索的 warn。
    """
    if not reported:
        return "", ""
    if reported in allowed:
        return reported, ""
    return "", (f"install: reported controller URL outside the allowlist, ignored: "
                f"{reported!r} (allowlist: {allowed})")


def _host_server_url(hid: str) -> str:
    """该机器最近一次自报且通过白名单的 origin（空 = 没报过/被拒）。"""
    from src.kernel.session_manager import db, db_lock
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT last_server_url FROM grape_t_install_hosts WHERE id=?", (hid,))
            row = c.fetchone()
        return (str(row[0]) if row and row[0] else "").strip()
    except Exception:  # noqa: BLE001 - column absent on an un-migrated DB: use default
        return ""


# ---------------------------------------------------------------------------
# machine credential minting (machine-level rta_, cred_type='pull')
# ---------------------------------------------------------------------------

def _mint_pull_credential(name: str, admin_user: dict) -> tuple[str, str, str]:
    """Mint a machine-level pull credential. Returns (credential_uid, token,
    name) — uid8 anchors every machine-side path/unit/registry key (spec §十-6,
    2026-12-05 uid-first discipline; DB-internal ids never leave the DB via
    this module's responses). Same runtime_credentials table/chain as user
    credentials (spec: no new device_token system); cred_type='pull' marks the
    machine pool membership and is only honored by the /api/install/*
    endpoints.

    REQ-B3 exemption (explicit): the machine-pool install chain IS the
    credential-authority side for machine-level pull credentials (REQ-D01
    access registration). Token generation here is immediately handed to the
    runtime credential authority's single write seam
    (runtime_lib.insert_runtime_credential, portable
    insert_runtime_credential fallback) — this module never writes
    runtime_credentials directly and never bypasses the authority's
    query/verify/rotate paths. The exemption is scoped to this one mint call.

    Uses the same dual-path write as settings.create_runtime_credential
    (cross-process lib first, portable named insert as fallback).
    """
    owner = f"admin:{admin_user.get('username') or 'console'}"
    token = "rta_" + secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    # uid minted here and written with the credential row; returned to callers
    # as the ONLY cross-boundary identifier (uid-first discipline, spec §十-6)
    from src.kernel.sandbox_uid import new_provider_uid
    uid = new_provider_uid()
    out: dict = {}
    done = False
    try:
        from src.kernel.domain_read import runtime_lib
        from src.kernel import cross_write
        _rt = runtime_lib(foreign_only=True)
        if _rt is not None:
            out.update(_rt.insert_runtime_credential(
                token_hash, name, "global", "", owner, "", "",
                cred_type=_PULL_CRED_TYPE, platform="", credential_uid=uid))
            done = True
    except Exception as e:  # noqa: BLE001 - fall through to portable insert
        log.warning(f"install: mint pull credential via lib failed: {e}")
    if not done:
        try:
            from src.domains.runtime import public as _rt_pub
            res = _rt_pub.insert_runtime_credential(
                token_hash, name, "global", "", owner, "", "",
                cred_type=_PULL_CRED_TYPE, platform="", credential_uid=uid)
        except Exception as e:
            raise HTTPException(status_code=500, detail={
                "code": 500, "message": f"机器凭据生成失败: {e}"})
        out.update(res)
    if out.get("action") == "duplicate":
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": f"凭据名称已存在（全局唯一）: {name}"})
    return uid, token, name


def _discard_minted_pull_credential(uid: str, cred_id: int) -> None:
    """回滚 create_install_host 已铸的机器凭据（REQ-D01/D08 幂等注册）。

    host 行插入或 uid 反查失败时，半注册态不能留孤儿机器凭据（凭据链会把它当
    合法成员喂 401 封桶预算、池容量也会算错）。已解析出 DB id 走既有删除原语；
    id 尚未解析出来（反查失败）时按 credential_uid 删除兜底。回滚自身失败只记
    错误日志，绝不掩盖原始异常。
    """
    try:
        from src.domains.runtime import public as _rt_pub
        if cred_id:
            _rt_pub.delete_runtime_credential(str(cred_id))
        else:
            _rt_pub.exec_any("runtime_credential_delete_by_uid", (uid,))
    except Exception as e:  # noqa: BLE001 - rollback is best-effort, original error wins
        log.error(f"install: rollback of minted credential uid={uid} failed: {e}")


# ---------------------------------------------------------------------------
# host pool helpers (mgmt tables, same-domain reads/writes)
# ---------------------------------------------------------------------------

def _host_row(hid: str) -> tuple | None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        # columns: id, name, credential_id, max_instances, platform, enabled,
        # current_instances, last_install_at, last_error (2026-12-05 ruling 18:
        # last_seen_at/cpus/mem/disk dropped -- heartbeat chain is the only truth)
        c.execute("SELECT id, name, credential_id, max_instances, platform, enabled, "
                  "current_instances, last_install_at, last_error "
                  "FROM grape_t_install_hosts WHERE id=?", (hid,))
        return c.fetchone()


def _host_row_by_credential(credential_id: int) -> tuple | None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, name, credential_id, max_instances, platform, enabled, "
                  "current_instances, last_install_at, last_error "
                  "FROM grape_t_install_hosts WHERE credential_id=?", (credential_id,))
        return c.fetchone()


def _parse_db_ts(raw: str) -> "float | None":
    """DB timestamp -> epoch seconds, both dialect shapes (e2e 2026-12-05,
    MySQL backend): tz-aware ISO ('2026-12-05T04:11:52.341926+00:00', what
    MySQL DATETIME(6) + the runtime domain writes) AND the plain sqlite form
    'YYYY-MM-DD HH:MM:SS'. Returns None when unparseable (callers fail closed
    / treat as aged out). tz stripped: stores write UTC, we compare server UTC."""
    import datetime as _dt

    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        ts = _dt.datetime.fromisoformat(raw)
    except ValueError:
        try:
            ts = _dt.datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    # tz-aware (MySQL form): .timestamp() is the unambiguous UTC epoch --
    # do NOT strip tz, stripping reinterprets the UTC wall clock as local
    # (+8h skew on a CST server: timestamps land in the future, freshness
    # checks pass forever, ages go negative).
    # naive (sqlite form): .timestamp() interprets it as server-local, which
    # matches how the sqlite path writes it (local time.strftime).
    return ts.timestamp()


def _host_rows(hids, c) -> dict:
    """Batched _host_row on a caller-provided cursor (CS4-13): one SELECT for
    a set of host ids instead of one per id -- the reclaim sweep and the
    candidate scan both walked _host_row row-by-row (each taking the process
    db_lock on its own). Absent ids are simply missing from the map."""
    ids = [h for h in dict.fromkeys(hids) if h]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    c.execute("SELECT id, name, credential_id, max_instances, platform, enabled, "
              "current_instances, last_install_at, last_error "
              "FROM grape_t_install_hosts WHERE id IN (" + marks + ")", ids)
    return {r[0]: r for r in (c.fetchall() or [])}


def _host_cred_alive(row) -> bool:
    """P1 (spec section 12-2) + ruling 18: a host is schedulable only when its
    machine credential is status='active' AND heartbeat-fresh (last_seen_at via
    the worker heartbeat chain -- a generic revoke now also kicks the host out
    of the candidate scan instead of waiting for staleness)."""
    cred_id = row[2]
    try:
        from src.domains.runtime import public as _rt_pub
        c_row = _rt_pub.read_one_any("runtime_credential_status_seen_by_id", (cred_id,))
        if not c_row or str(c_row[0] or "").lower() != "active":
            return False
        seen = (str(c_row[1] or "")).strip()
        if not seen:
            return False
        ts = _parse_db_ts(seen)
        if ts is None:
            return False
        return (time.time() - ts) <= _HOST_FRESH_SECONDS
    except Exception as e:  # noqa: BLE001 - fail-closed on lookup errors
        log.warning(f"install: host cred alive check failed (cred={cred_id}): {e}")
        return False


def _pick_install_host() -> dict:
    """Machine selector (spec section 3-2, 2026-12-04 revision: pool is
    form-agnostic -- platform column informational, NOT a filter; what gets
    installed is decided by task params, not the machine).
    enabled + fresh + spare,
    ordered by (spare DESC, last_install_at ASC). Reserves capacity atomically
    (current_instances+1 WHERE current < max); returns the winning host dict.
    All full -> HTTPException with the deterministic full-pool error message.
    """
    # candidate scan goes through the lock-free reader (A7 ratchet: no bulk
    # scans under the process db_lock); only the reservation UPDATE takes the lock
    from src.kernel.bulk_read import reader
    with reader() as c:
        c.execute("SELECT id FROM grape_t_install_hosts WHERE enabled=1", ())
        ids = [r[0] for r in (c.fetchall() or [])]
    # indices (9-col row): 3=max_instances, 6=current_instances, 7=last_install_at
    # CS4-13: host rows batched through the same lock-free reader (A7 ratchet:
    # no bulk scans under the process db_lock) instead of _host_row per id.
    with reader() as c:
        rows = [r for r in _host_rows(ids, c).values()
                if r[5] and _host_cred_alive(r) and r[6] < r[3]]
    rows.sort(key=lambda r: (-(r[3] - r[6]), r[7] or ""))
    from src.kernel.session_manager import db, db_lock
    for row in rows:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_t_install_hosts SET current_instances=current_instances+1, "
                "last_install_at=? WHERE id=? AND current_instances < max_instances",
                (_now(), row[0]))
            db.commit()
            if c.rowcount == 1:
                return {"id": row[0], "name": row[1], "max_instances": row[3]}
    raise HTTPException(status_code=409, detail={
        "code": 409, "message": "安装机资源已满，请联系管理员"})


def _queue_install_record(owner_name: str, credential_id: int, token: str,
                          device_name: str = "") -> dict:
    """Queue a pending install record on a healthy host (capacity reserved at
    queue time). Token is stored encrypted (kernel.crypto) and only ever sent
    back over HTTPS to the reporting host that claims the record."""
    from src.kernel.session_manager import db, db_lock
    from src.kernel.crypto import encrypt
    host = _pick_install_host()
    from src.kernel.id_gen import uuid7_str
    rid = uuid7_str()
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO grape_t_install_records "
                "(id, owner_name, host_id, credential_id, token_cipher, device_name, status, "
                "failure_reason, log_excerpt, dispatched_at, finished_at) "
                "VALUES (?,?,?,?,?,?,'pending','','','','')",
                (rid, owner_name or "", host["id"], credential_id, encrypt(token), device_name))
            db.commit()
    except Exception as e:  # noqa: BLE001 - capacity was already reserved: must roll back
        # 容量预留与入队非原子（QA 2026-12-08 复审 Medium）：_pick_install_host 已原子
        # current_instances+1，INSERT 失败若不回扣，槽位没有对应记录可被 P0 回收
        # （回收只扫 records 表）→ 池容量永久漏计。此处显式回扣后原样抛出。
        try:
            with db_lock:
                c2 = db.cursor()
                c2.execute(
                    "UPDATE grape_t_install_hosts SET current_instances=current_instances-1 "
                    "WHERE id=? AND current_instances > 0", (host["id"],))
                db.commit()
            log.warning(f"install: queue insert failed, capacity released "
                        f"host={host['id']} reason={e}")
        except Exception as rb_e:  # noqa: BLE001 - never mask the original failure
            log.error(f"install: capacity rollback FAILED host={host['id']} "
                      f"(manual current_instances fix required): {rb_e}")
        raise
    log.info(f"install: queued record={rid} host={host['id']} ({host['name']}) "
             f"credential={credential_id}")
    return {"record_id": rid, "host_id": host["id"], "host_name": host["name"]}


# ---------------------------------------------------------------------------
# admin endpoints
# ---------------------------------------------------------------------------

class InstallHostBody(BaseModel):
    name: str = ""
    max_instances: int = _DEFAULT_MAX_INSTANCES
    # 可选：这台机器第一次 bootstrap 用哪个控制器地址（白名单内）。缺省按
    # _install_default_base() 派生。机器跑起来后每轮 claim 自报覆盖它。
    server_url: str = ""


@router.post("/api/admin/install-hosts", operation_id="admin_install_hosts_create",
             summary="Add an install host (mints the machine pull credential)",
             description="Creates a machine-pool host entry and mints a "
                         "machine-level pull credential (cred_type='pull', same "
                         "rta_ chain). The response contains the one-time "
                         "bootstrap command: run it ONCE on the target machine "
                         "(root). The token is shown only in this response.")
@audited
def create_install_host(body: InstallHostBody, user: dict = Depends(require_admin)):
    name = (body.name or "").strip() or f"install-host-{time.strftime('%Y%m%d%H%M%S')}"
    max_instances = int(body.max_instances)
    # Upper bound = signed 32-bit INT max (MySQL INTEGER is signed 32-bit; sqlite is 64-bit).
    # The cap only catches garbage input from the maintainer, not a capacity police:
    # a mistyped absurd value gets the 400 below; a deliberate large value is the
    # operator's to own (2026-12-08 ruling: platform does not second-guess the operator).
    if max_instances < 1 or max_instances > _MAX_INSTANCES_CEIL:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": f"max_instances must be within 1..{_MAX_INSTANCES_CEIL}"})
    # 控制器地址先校验再铸凭据：拒绝时不能留下孤儿 host / 凭据
    base = _server_base()
    if (body.server_url or "").strip():
        _want = _norm_origin(body.server_url)
        if not _want:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": "server_url must be http(s)://host[:port] with no path"})
        _allowed = _install_base_urls()
        if _want not in _allowed:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"server_url not in the install allowlist; add it to "
                           f"install_host_base_urls first ({', '.join(_allowed)})"})
        base = _want
    if not base:
        # 空命令会让前端回退展示裸 token（Issue #6667）：拒绝在铸凭据之前，
        # 不留孤儿 host/凭据。
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "no external controller base URL configured for the install "
                       "bootstrap command; set install_host_base_urls / "
                       "install_host_base_url / server_base_url in "
                       "configs/server-config.json, or meta.server_base_url"})
    uid, token, _ = _mint_pull_credential(name, user)
    cred_id = 0
    try:
        # credential_id stays DB-internal: resolve it from the minted uid only for
        # the hosts-table foreign key (uid-first discipline, spec §十-6); the
        # cross-domain read goes through the runtime public named query seam.
        from src.domains.runtime import public as _rt_pub
        from src.kernel.id_gen import uuid7_str
        from src.kernel.session_manager import db, db_lock
        cred_id = _rt_pub.credential_id_by_uid_any(uid) or 0
        if not cred_id:
            raise HTTPException(status_code=500, detail={
                "code": 500, "message": "credential mint succeeded but uid lookup failed"})
        hid = uuid7_str()
        with db_lock:
            c = db.cursor()
            # 显式给出 NOT NULL TEXT 列的默认值：低版本 MySQL/MariaDB 的翻译层剥除 TEXT
            # 默认值（见 mysql_compat.text_default_mode 的 strip 形态），省略列会 1364。
            # 取值与 schema_ddl 两表 DDL 的默认值一致，SQLite/MySQL 行为无差。
            c.execute(
                "INSERT INTO grape_t_install_hosts "
                "(id, name, credential_id, max_instances, platform, "
                "last_install_at, last_error, last_server_url) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (hid, name, cred_id, max_instances, INSTALL_HOST_DEFAULT_PLATFORM, "", "", ""))
            db.commit()
    except Exception:
        # 注册是「铸凭据 + 插 host 行」两步：任一步失败都必须把已铸凭据吊销，
        # 否则留下孤儿机器凭据并把池容量/吊销链算错（REQ-D01/D08 幂等）。
        from src.kernel.session_manager import db as _db
        try:
            _db.rollback()
        except Exception as e:  # noqa: BLE001 - 回滚兜底，不掩盖原异常
            log.warning(f"install: host insert rollback failed: {e}")
        _discard_minted_pull_credential(uid, cred_id)
        raise
    cmd = ""
    if base:
        cmd = (f"curl -fsSL {base}/api/runtime/install-pull | bash -s -- "
               f"--token {token} --server {base}")
    # 创建安装机是「选哪个 --server」的唯一人工决策点，把白名单和最终值一起留痕
    log.info(f"install: host created id={hid} name={name} credential_uid={uid} "
             f"server={base or ''} allowlist={_install_base_urls()}")
    # C3 审计（架构守护第 8 轮）：机器 pull 凭据发放必须可归因——与用户 worker
    # 凭据同口径走 auth_audit（detail 只记 uid/host/name/操作者，token 一次性返回、
    # 不落审计）。失败不阻断主链路（审计尽力而为是仓内既有口径）。
    try:
        from src.domains.mgmt.auth import audit as auth_audit
        auth_audit.log_audit("runtime_credential_issued",
                             user_id=int(user["id"]), operator_id=int(user["id"]),
                             detail={"action": "machine_pull_mint", "credential_uid": uid,
                                     "host_id": hid, "host_name": name, "cred_type": "pull"})
    except Exception as _ae:  # noqa: BLE001 - audit is best-effort
        log.warning(f"install: machine credential mint audit failed: {_ae}")
    return {"id": hid, "name": name, "credential_uid": uid,
            "token": token,
            "server_url": base,
            "bootstrap_command": cmd,
            "note": "token shown once; the pull worker reports in within one poll "
                    "interval (30s) after bootstrap"}


@router.get("/api/admin/install-hosts", operation_id="admin_install_hosts_list",
            summary="List install hosts (online state joined from credentials)")
def list_install_hosts(user: dict = Depends(require_admin)):
    from src.kernel.bulk_read import reader
    with reader() as c:
        c.execute("SELECT id, name, credential_id, max_instances, platform, enabled, "
                  "current_instances, last_install_at, last_error, created_at "
                  "FROM grape_t_install_hosts ORDER BY id")
        rows = c.fetchall() or []
    keys = ("id", "name", "credential_id", "max_instances", "platform", "enabled",
            "current_instances", "last_install_at", "last_error", "created_at")
    # ruling 18: online/resources are joined per host from runtime_credentials
    # (heartbeat chain, public named query) -- install_hosts carries no live state
    from src.domains.runtime import public as _rt_pub
    hosts = []
    for r in rows:
        h = dict(zip(keys, r))
        try:
            c_row = _rt_pub.read_one_any("runtime_credential_status_seen_by_id",
                                          (h["credential_id"],))
            h["credential_status"] = (c_row[0] if c_row else "") or ""
            h["last_seen_at"] = (c_row[1] if c_row else "") or ""
            h["online"] = _host_cred_alive([h[k] for k in keys])
        except Exception as e:  # noqa: BLE001 - join is display-only
            h["credential_status"], h["last_seen_at"], h["online"] = "", "", False
            log.warning(f"install: host cred join failed (host={h['id']}): {e}")
        hosts.append(h)
    return {"hosts": hosts}


class InstallHostUpdate(BaseModel):
    name: str = ""
    max_instances: int = 0
    enabled: int = -1


@router.put("/api/admin/install-hosts/{hid}", operation_id="admin_install_host_update",
            summary="Update an install host (name / capacity / enable)")
@audited
def update_install_host(hid: str, body: InstallHostUpdate,
                        user: dict = Depends(require_admin)):
    row = _host_row(hid)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "host not found"})
    from src.kernel.session_manager import db, db_lock
    sets, vals, changes = [], [], []
    # C3（架构守护 2026-12-08 QA 复审 Critical）：容量/启停是可影响派单的人为改动，
    # 留痕操作者与旧→新值（create/delete 已有审计日志，update 此前缺失）。
    if (body.name or "").strip():
        sets.append("name=?"); vals.append(body.name.strip())
        changes.append(f"name {row[1]!r}->{body.name.strip()!r}")
    if body.max_instances:
        if body.max_instances < 1 or body.max_instances > _MAX_INSTANCES_CEIL:
            raise HTTPException(status_code=400, detail={
                "code": 400, "message": f"max_instances must be within 1..{_MAX_INSTANCES_CEIL}"})
        if body.max_instances < row[6]:
            raise HTTPException(status_code=409, detail={
                "code": 409,
                "message": f"max_instances below current instances ({row[6]})"})
        sets.append("max_instances=?"); vals.append(body.max_instances)
        changes.append(f"max_instances {row[3]}->{body.max_instances}")
    if body.enabled in (0, 1):
        sets.append("enabled=?"); vals.append(body.enabled)
        changes.append(f"enabled {row[5]}->{body.enabled}")
    if sets:
        with db_lock:
            c = db.cursor()
            vals.append(hid)
            c.execute(f"UPDATE grape_t_install_hosts SET {', '.join(sets)} WHERE id=?",
                      tuple(vals))
            db.commit()
        log.info(f"install: host updated id={hid} name={row[1]} "
                 f"operator={user.get('username') or user.get('id') or ''} "
                 f"changes={'; '.join(changes)}")
        # C3（r14）：审计链与普通日志并行——append-only 事件 install_host_updated，
        # detail 只记 operator/hid/旧→新值串（不含凭据材料），测试断言审计写入。
        from src.domains.mgmt.auth.audit import log_audit
        try:
            log_audit("install_host_updated",
                      user_id=user.get("id") or 0,
                      operator_id=user.get("id") or 0,
                      detail={"hid": hid, "name": row[1],
                              "operator": user.get("username") or "",
                              "changes": "; ".join(changes)})
        except Exception as _ae:  # noqa: BLE001 - 审计 best-effort，不阻断管理面
            log.warning(f"install: host update audit failed: {_ae}")
    return {"ok": True, "host": _host_row(hid)}


@router.delete("/api/admin/install-hosts/{hid}", operation_id="admin_install_host_delete",
               summary="Remove an install host (revokes its machine credential)")
@audited
def delete_install_host(hid: str, user: dict = Depends(require_admin)):
    row = _host_row(hid)
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "host not found"})
    cred_id = row[2]
    from src.kernel.session_manager import db, db_lock
    revoked = False
    try:
        from src.domains.runtime import public as _rt_pub
        _rt_pub.delete_runtime_credential(str(cred_id))
        revoked = True
    except Exception as e:  # noqa: BLE001 - row removal still proceeds; log loudly
        log.warning(f"install: machine credential revoke failed (host={hid} cred={cred_id}): {e}")
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_install_hosts WHERE id=?", (hid,))
        db.commit()
    # 自报被拒告警的去噪状态按 host 键控：host 删除后条目回收，不留残键
    _LAST_REJECT_WARN.pop(hid, None)
    # historical audit rows keep host_id; records stay for traceability
    log.info(f"install: host removed id={hid} name={row[1]} credential_revoked={revoked}")
    # C3 审计（架构守护第 8 轮）：机器凭据吊销（随 host 删除联动）必须可归因——
    # revoked=False 的失败形态也留痕（detail 记 revoked 布尔），吊销失败与吊销成功
    # 都是审计事实。token 不落审计。
    try:
        from src.domains.mgmt.auth import audit as auth_audit
        auth_audit.log_audit("runtime_credential_revoked",
                             user_id=int(user["id"]), operator_id=int(user["id"]),
                             detail={"action": "machine_pull_revoke", "host_id": hid,
                                     "host_name": row[1], "cred_id": cred_id,
                                     "revoked": revoked})
    except Exception as _ae:  # noqa: BLE001 - audit is best-effort
        log.warning(f"install: machine credential revoke audit failed: {_ae}")
    return {"ok": True, "credential_revoked": revoked}


# ---------------------------------------------------------------------------
# pull-worker endpoints (machine rta_ auth)
# ---------------------------------------------------------------------------

def _require_pull_credential(request: Request) -> dict:
    """Machine-level pull credential auth: Bearer rta_ -> hash lookup (same
    chain as runtime whoami). Only cred_type='pull' + a live host row pass;
    anything else is 401 (revocation kicks the machine out of the pool).

    A9 (QA 2026-12-08 r14): every 401/429 now goes through the shared
    runtime.public reject primitive, so the pull chain feeds the same IP
    failure budget (#4347) and credential reject ledger (#3878/#3751) as the
    runtime auth chain -- one chain, not two divergent revocation
    semantics."""
    token = (request.headers.get("Authorization", "") or "").replace("Bearer ", "").strip()
    from src.domains.runtime import public as _rt_pub
    _rej = _rt_pub.reject_pull_credential
    if not token or not token.startswith("rta_"):
        raise _rej(request, token, "bad_prefix")
    h = hashlib.sha256(token.encode()).hexdigest()
    row = _rt_pub.read_one_any("runtime_credential_scope_by_token", (h,))
    if not row:
        raise _rej(request, token, "not_found")
    cred_id = int(row[0] or 0)
    ctype = ""
    try:
        ctype_row = _rt_pub.read_one_any("runtime_credential_type_by_id", (cred_id,))
        ctype = ((ctype_row[0] if ctype_row else "") or "").lower()
    except Exception:  # noqa: BLE001
        ctype = ""
    if ctype != _PULL_CRED_TYPE:
        raise _rej(request, token, "wrong_type",
                   {"code": 401, "message": "not an install-host credential"})
    host = _host_row_by_credential(cred_id)
    if not host or not host[5]:
        raise _rej(request, token, "host_disabled",
                   {"code": 401, "message": "install host removed or disabled"})
    _uid_row = _rt_pub.read_one_any("runtime_credential_uid_by_id", (cred_id,))
    return {"credential_id": cred_id, "credential_uid": (_uid_row[0] if _uid_row else "") or "",
            "host": host}


def _reclaim_stale_records(c) -> int:
    """P0 (spec section 12-1): lazy sweep, run on every poll -- dispatched
    records past the install timeout + margin (crashed pull / stuck subprocess,
    report is the only other release path) and pending records marooned on a
    dead host are aborted with the slot released, so a dead link can never
    silently eat the pool capacity."""

    def _age(ts: str) -> float:
        epoch = _parse_db_ts(ts)
        if epoch is None:
            return 1e9  # unparseable = treat as aged out
        return time.time() - epoch

    c.execute("SELECT id, host_id, status, created_at, dispatched_at "
              "FROM grape_t_install_records "
              "WHERE status IN ('pending','dispatched')")
    _pending = c.fetchall() or []
    # CS4-13: one batched SELECT for the pending rows' hosts instead of
    # _host_row per row (each row took the process db_lock on its own).
    _hosts = _host_rows((r[1] for r in _pending if r[2] == "pending"), c)
    reclaimed = 0
    for rid, rhid, rstatus, created, dispatched in _pending:
        if rstatus == "dispatched":
            stale = _age(dispatched) > _DISPATCHED_RECLAIM_SECONDS
            reason = "reclaimed: dispatched but never reported (pull crash/timeout)"
        else:
            host = _hosts.get(rhid)
            stale = _age(created) > _PENDING_RECLAIM_SECONDS and (
                not host or not _host_cred_alive(host))
            reason = "reclaimed: install host dead/stale (credential not fresh)"
        if not stale:
            continue
        c.execute("UPDATE grape_t_install_records SET status='aborted', "
                  "failure_reason=?, finished_at=? WHERE id=? AND status=?",
                  (reason[:500], _now(), rid, rstatus))
        if c.rowcount == 1:
            c.execute("UPDATE grape_t_install_hosts SET current_instances="
                      "CASE WHEN current_instances > 0 THEN current_instances - 1 "
                      "ELSE 0 END, last_error=? WHERE id=?",
                      (reason[:500], rhid))
            reclaimed += 1
            log.info(f"install: record={rid} reclaimed ({reason}); slot released")
    _pool_metrics("reclaim", "released" if reclaimed else "none")
    return reclaimed


@router.get("/api/install/pending", operation_id="install_pending",
            summary="Pull-worker poll: claim one pending install task (pure claim)",
            description="Machine-side poll endpoint (machine rta_ auth). PURE claim "
                        "of one pending install task (status pending -> dispatched; "
                        "exactly one claimer wins) -- no heartbeat semantics: online "
                        "state/resources live in runtime_credentials via the worker "
                        "heartbeat chain (spec 2026-12-05 rulings 6/18). Returns the "
                        "task params (user token over HTTPS) or an idle response.")
def install_pending(ctx: dict = Depends(_require_pull_credential),
                    server_url: str = ""):
    """PURE claim + 机器自报地址。

    `server_url`（query 参数）= 该机器 bootstrap 时用的 controller origin
    （pull worker 的 PULL_WORKER_SERVER_URL）。白名单外一律丢弃并 warn —— 这个值
    决定解密后的用户 token 交给谁。
    """
    from src.kernel.session_manager import db, db_lock
    hid = ctx["host"][0]
    _reported = _norm_origin(server_url)
    _allowed = _install_base_urls()
    host_server = ""
    with db_lock:
        c = db.cursor()
        _store, _warn = _resolve_reported(_reported, _allowed)
        if _warn:
            # claim 每 30s 一轮：同一被拒取值只告警一次，取值变化再告警（定位够用）。
            if _LAST_REJECT_WARN.get(hid) != _reported:
                log.warning(f"host {hid} {_warn}")
                _LAST_REJECT_WARN[hid] = _reported
        else:
            _LAST_REJECT_WARN.pop(hid, None)
        if _store:
            c.execute("UPDATE grape_t_install_hosts SET last_server_url=? WHERE id=?",
                      (_store, hid))
        # 读回落库值（可能是本次刚写的）；列不存在（未迁移）走 except → 默认基址
        try:
            c.execute("SELECT last_server_url FROM grape_t_install_hosts WHERE id=?", (hid,))
            _row = c.fetchone()
            host_server = (str(_row[0]) if _row and _row[0] else "").strip()
        except Exception:  # noqa: BLE001 - un-migrated DB: no self-report column yet
            host_server = ""
        _reclaim_stale_records(c)
        # two-step claim: select then guarded update (same atomicity pattern as the
        # capacity reservation; both dialects safe, one claimer wins)
        c.execute("SELECT id, owner_name, credential_id, token_cipher, device_name "
                  "FROM grape_t_install_records WHERE host_id=? AND status='pending' "
                  "ORDER BY id LIMIT 1", (hid,))
        row = c.fetchone()
        task = None
        if row:
            c.execute("UPDATE grape_t_install_records SET status='dispatched', "
                      "dispatched_at=? WHERE id=? AND status='pending'", (_now(), row[0]))
            if c.rowcount == 1:
                task = row
        db.commit()
    if not task:
        _pool_metrics("claim", "idle")
        return {"task": None}
    _pool_metrics("claim", "won")
    from src.kernel.crypto import decrypt
    try:
        token = decrypt(task[3] or "")
    except Exception as e:  # noqa: BLE001
        # P2 (spec section 12-3): never deliver an empty token -- the machine
        # would burn an install on a mystery auth failure. Mark the record
        # failed + release the slot, and surface a 500 for this claim.
        log.error(f"install: token decrypt failed (record={task[0]}): {e}")
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_install_records SET status='failed', "
                      "failure_reason=?, finished_at=? WHERE id=?",
                      (f"controller-side token decrypt failed: {e}"[:500],
                       _now(), task[0]))
            c.execute("UPDATE grape_t_install_hosts SET current_instances="
                      "CASE WHEN current_instances > 0 THEN current_instances - 1 "
                      "ELSE 0 END, last_error=? WHERE id=?",
                      ("controller-side token decrypt failed"[:500], hid))
            db.commit()
        raise HTTPException(status_code=500, detail={
            "code": 500, "message": "install record token undecryptable (record "
                                    f"{task[0]}); marked failed, slot released"})
    server = host_server or _server_base()
    from src.domains.runtime import public as _rt_pub
    _uid = ""
    try:
        _uid_row = _rt_pub.read_one_any("runtime_credential_uid_by_id", (task[2],))
        _uid = (_uid_row[0] if _uid_row else "") or ""
    except Exception as e:  # noqa: BLE001
        log.warning(f"install: uid lookup failed (record={task[0]} cred={task[2]}): {e}")
    log.info(f"install: record={task[0]} claimed by host={hid} user={task[1]} "
             f"user_cred_uid={_uid} server={server}")
    return {"task": {
        "record_id": task[0],
        "owner_name": task[1],
        "credential_uid": _uid,
        "token": token,
        "server": server,
        "device_name": task[4] or "",
        "root": True,
    }}


class InstallReportBody(BaseModel):
    record_id: str
    status: str = ""
    exit_code: int = 0
    log_lines: list = []
    failure_reason: str = ""


@router.post("/api/install/report", operation_id="install_report",
             summary="Pull-worker report: install result writeback")
@audited
def install_report(body: InstallReportBody,
                   ctx: dict = Depends(_require_pull_credential)):
    status = (body.status or "").strip().lower()
    # Only terminal states are accepted. An intermediate `running` state was
    # previously whitelisted, but the P0 lazy reclaim sweep only covers
    # pending/dispatched: a machine reporting `running` and then dying would
    # leave the record permanently outside the reclaim net and leak the
    # current_instances slot. The shipped pull worker only reports
    # succeeded/failed, so reject anything else (public contract: terminal only).
    if status not in ("succeeded", "failed"):
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "status must be succeeded|failed"})
    from src.kernel.session_manager import db, db_lock
    hid = ctx["host"][0]
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, status, host_id FROM grape_t_install_records WHERE id=?",
                  (body.record_id,))
        rec = c.fetchone()
        if not rec or rec[2] != hid:
            raise HTTPException(status_code=404, detail={
                "code": 404, "message": "install record not found for this host"})
        excerpt = "\n".join(str(ln) for ln in (body.log_lines or [])[:60])
        # Idempotency gate: only a dispatched record may transition to a
        # terminal state. A duplicate/replayed terminal report must not run
        # the capacity mutation again (failed would re-deduct current_instances).
        c.execute(
            "UPDATE grape_t_install_records SET status=?, exit_code=?, "
            "failure_reason=?, log_excerpt=?, finished_at=? "
            "WHERE id=? AND status='dispatched'",
            (status, body.exit_code, (body.failure_reason or "")[:500], excerpt,
             _now(), body.record_id))
        if c.rowcount == 0:
            # No capacity moves on this path, but the divergence is a state fact:
            # a duplicate terminal report or a record the P0 reclaim already took
            # (aborted) can never be told apart from the caller's success reply
            # unless it is logged here.
            log.warning(f"install: report ignored record={body.record_id} "
                        f"report_status={status} db_status={rec[1]} host={hid}")
            db.commit()
            return {"ok": True}
        db.commit()
        if status in ("succeeded", "failed"):
            # success keeps the reserved capacity slot; failure releases it and
            # records the error for the admin pool view
            if status == "failed":
                c.execute("UPDATE grape_t_install_hosts SET current_instances="
                          "CASE WHEN current_instances > 0 THEN current_instances - 1 "
                          "ELSE 0 END, last_error=? WHERE id=?",
                          ((body.failure_reason or "")[:500], hid))
            else:
                c.execute("UPDATE grape_t_install_hosts SET last_install_at=? "
                          "WHERE id=?", (_now(), hid))
            db.commit()
    _pool_metrics("report", status)
    log.info(f"install: report record={body.record_id} status={status} "
             f"exit={body.exit_code} host={hid}")
    return {"ok": True}



def install_pool_available() -> bool:
    """Whether at least one healthy install host exists (4th-card trigger gate).
    Pool is form-agnostic (platform column informational only, 2026-12-04).
    Same predicate as _pick_install_host minus the capacity reservation."""
    from src.kernel.bulk_read import reader
    try:
        with reader() as c:
            c.execute("SELECT id FROM grape_t_install_hosts WHERE enabled=1", ())
            ids = [r[0] for r in (c.fetchall() or [])]
        for i in ids:
            r = _host_row(i)
            # indices (9-col row): 5=enabled, 6=current, 3=max
            if r and r[5] and r[6] < r[3] and _host_cred_alive(r):
                return True
        return False
    except Exception as e:  # noqa: BLE001 - gate is advisory, never raises
        log.warning(f"install: pool availability check failed: {e}")
        return False


__all__ = ["router", "install_pool_available", "_queue_install_record",
           "_pick_install_host", "_mint_pull_credential"]
