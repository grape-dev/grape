"""域连接注册表（lib 模式的地基）。

目标：每个进程可以有多个域的连接池；域 lib 用它自己的 DSN，而不是"进程当前库"。
这样可以做到：mgmt 进程连 mgmt(.59) + runtime(.243) + insight(.164)，代码不改。

配置：
    GRAPE_DSN_MGMT=mysql://user:pass@host:3306/db
    GRAPE_DSN_RUNTIME=...
    GRAPE_DSN_INSIGHT=...
未配置时：
    - 若请求的域 == 当前进程域（DEVOPS_DB_NAME / GRAPE_PROCESS_ROLE）→ 复用 session_manager.db（存量零回归）
    - 否则 → 返回 None，调用方必须显式降级（禁止静默串库）

开关：
    GRAPE_DOMAIN_LIB=1 启用 lib 模式的跨域连接（默认 0，保持"仅本域"行为）
"""
from __future__ import annotations
from src.kernel.config import log

import os
import threading
import time
from contextlib import contextmanager
from typing import Any
from urllib.parse import unquote, urlparse

_VALID = ("mgmt", "runtime", "insight")
_lock = threading.RLock()
_local = threading.local()
_conns: dict[str, Any] = {}          # 仅放域级锁（domain_lock），连接改线程本地
_forbidden: set[str] = set()         # 永久禁用（配置/鉴权类错误：重试也不会好）
_retry_after: dict[str, float] = {}  # 临时失败的退避时间点（monotonic 秒）
#: 跨域回落告警去重：进程级 set + 锁（每进程每域一次），不用 threading.local
#: ——后者实为「每线程每域一次」，请求工作线程多时会重复刷同一条告警。
_warned_cross_domains: set[str] = set()
_RETRY_BACKOFF_S = 5.0
#: 缓存连接的存活校验节流：空闲超过该秒数才 ping，避免每次取连接都多一次往返。
_PING_IDLE_SECONDS = float(os.environ.get("DB_PING_IDLE_SECONDS", "30"))
#: 探活 ping 的 socket 超时（秒）：死连接上裸 ping 会挂死，必须设上限。
_PING_TIMEOUT_SECONDS = float(os.environ.get("DB_PING_TIMEOUT_SECONDS", "3"))
# 连接一次失败就永久禁用整个域，是 2026-11-15 事故的放大器：
# 本地 runtime MySQL 打满 max_connections（1040）后，mgmt 进程把 runtime 拉黑，
# 之后所有跨域读（meta / scene_category / skill）静默回落到进程库 → 满屏 1146。
# 因此只有「重试也不会成功」的错误才进 _forbidden，其余按 5s 退避重试。
_PERMANENT_ERRNOS = {
    1044,  # ER_DBACCESS_DENIED_ERROR
    1045,  # ER_ACCESS_DENIED_ERROR
    1049,  # ER_BAD_DB_ERROR
    1142,  # ER_TABLEACCESS_DENIED_ERROR
    1143,  # ER_COLUMNACCESS_DENIED_ERROR
    1698,  # ER_ACCESS_DENIED_NO_PASSWORD_ERROR
    2005,  # ER_UNKNOWN_HOST（域名解析失败属于配置错误）
}


def _is_permanent_connect_error(exc: BaseException) -> bool:
    args = getattr(exc, "args", ()) or ()
    if args and isinstance(args[0], int) and args[0] in _PERMANENT_ERRNOS:
        return True
    msg = str(exc).lower()
    return any(s in msg for s in ("access denied", "unknown database",
                                 "unknown mysql server host", "no such file or directory"))


def _thread_conns() -> dict[str, Any]:
    """当前线程的域连接表。

    为什么线程本地：pymysql 连接绑定创建它的线程，共享连接被请求工作线程借用会抛
    InterfaceError(0, '')（典型症状：跨域读的端点偶发「查询失败: (0, '')」）。
    """
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = {}
        _local.conns = conns
    return conns


def _domain_of(name: str) -> str | None:
    low = (name or "").strip().lower()
    if not low:
        return None
    if low.startswith("grape_dev_"):
        low = low[len("grape_dev_"):]
    if low.startswith("grape_") and low.endswith("_db"):
        low = low[len("grape_"):-len("_db")]
    for d in _VALID:
        if low == d or low.startswith(d + "_") or low.endswith("_" + d):
            return d
    return None


def current_domain() -> str | None:
    for key in ("DEVOPS_DB_NAME", "GRAPE_PROCESS_ROLE"):
        d = _domain_of(os.environ.get(key, ""))
        if d:
            return d
    return None


def lib_enabled() -> bool:
    """跨域 lib 模式是否启用。

    口径改为「**有 DSN 就算启用**」：三库部署先把 DSN 文件放到约定的 systemd env 路径
    （GRAPE_3DB_ENV 指向它）并让进程看到 GRAPE_DSN_*，能力就有了，不该再额外要求一个
    GRAPE_DOMAIN_LIB=1。
    少一个开关 = 少一个漏配点（这个开关漏配的后果尤其阴险：*_any 全部静默回落到
    进程主库，三库看起来"照常工作"，直到某个跨域查询撞上 1146）。

    显式置 0 仍然尊重（单库回归/测试要关掉跨域能力时用）。
    """
    explicit = os.environ.get("GRAPE_DOMAIN_LIB", "").strip().lower()
    if explicit in ("0", "false", "no", "off"):
        return False
    if explicit in ("1", "true", "yes", "on"):
        return True
    # 未显式设置 → 看能力：三个 DSN 里有任意一个就认为处于三库拓扑
    return any(dsn_of(d) for d in ("mgmt", "runtime", "insight"))


# 每个角色归属哪个域 —— 期望库名不写死，而是从该域的 DSN 里取，
# 这样换部署（库名不同）不用改代码，也不会把内部库名硬编码进公开仓库。
ROLE_DOMAIN = {
    "mgmt": "mgmt",
    "event": "runtime",
    "worker": "runtime",
    "insight": "insight",
}


def database_of(domain: str) -> str:
    """该域 DSN path 里的库名（脱敏：不含账号/口令/主机）；缺 DSN 或解析失败返回空串。

    日志与启动自检用（`route=domain` 时"实际打到哪个库"）。`expected_db_name` 复用本函数，
    不再各写一份 `parse_dsn` 解析。
    """
    dsn = dsn_of((domain or "").lower())
    if not dsn:
        return ""
    try:
        return (parse_dsn(dsn).get("database") or "").strip()
    except Exception:
        return ""


def expected_db_name(role: str) -> str:
    """本角色应当连的库名：取自该域 DSN 的 path。没有 DSN（单库模式）时返回空串。"""
    domain = ROLE_DOMAIN.get((role or "").strip().lower())
    if not domain:
        return ""
    return database_of(domain)


def describe_connection() -> dict:
    """当前进程实际连的库（给 /health 和启动日志用，一眼看出连错没）。"""
    return {
        "host": os.environ.get("DEVOPS_DB_HOST", ""),
        "port": os.environ.get("DEVOPS_DB_PORT", ""),
        "name": os.environ.get("DEVOPS_DB_NAME", ""),
        "domain": current_domain() or "",
        "domain_lib": lib_enabled(),
        "own_dsn": sorted(d for d in ("mgmt", "runtime", "insight")
                          if dsn_of(d) and uses_own_dsn(d)),
    }


def assert_role_database(role: str) -> None:
    """启动自检：本角色连的库必须是它该连的那个，否则拒绝启动。

    为什么值得 fail-fast：库连错时进程**照常启动、照常返回 200**，
    只有业务查询查不到数据 —— 表现为「凭据全部 401、引擎全部失联」，
    症状出现在远端机器上，现场只能靠翻 /proc/<pid>/environ 才看得出，
    2026-11-15 为此花了几个小时。
    """
    expect = expected_db_name(role)
    if not expect:
        # 单库模式（没有 DSN）：无从校验，保留原行为
        return
    actual = os.environ.get("DEVOPS_DB_NAME", "").strip()
    if not actual:
        log.error(f"[db-guard] role={role} 未设置 DEVOPS_DB_NAME，无法确认连的是哪个库 —— 拒绝启动")
        raise SystemExit(5)
    if actual != expect:
        log.error(
            f"[db-guard] role={role} 连错库：DEVOPS_DB_NAME={actual}，应为 {expect}。"
            f" 常见原因：unit 缺少 GRAPE_3DB_ENV drop-in（于是 grape-systemd-run.sh 走了单库分支，"
            f"连回旧的 grape_<domain>_db）。拒绝启动，避免带着错库对外服务。"
        )
        raise SystemExit(5)
    log.info(f"[db-guard] role={role} database={describe_connection()}")

    # 跨域 DSN 自检（三库拓扑）：缺一个变量时，跨域读/写会显式失败而不是静默落错库；
    # 这里把“少配”从运行期症状提前到启动日志。需要硬拦时设 GRAPE_3DB_STRICT_DSN=1。
    missing = audit_required_domains()
    if missing:
        log.error(
            f"[db-guard] role={role} 三库拓扑缺少 {', '.join(missing.values())}"
            f"（受影响域：{', '.join(sorted(missing))}）—— 跨域访问会显式失败；"
            f"仓库凭据等数据不会写到非 owner 库"
        )
        if os.environ.get("GRAPE_3DB_STRICT_DSN", "").strip().lower() in ("1", "true", "yes", "on"):
            log.error(f"[db-guard] role={role} 拒绝启动：GRAPE_3DB_STRICT_DSN=1 且 DSNS 不全")
            raise SystemExit(6)


def warn_if_cross_domain_fallback(domain: str) -> None:
    """跨域读拿不到该域 DSN 时告警一次（禁止静默串到进程库）。

    为什么必须响：三库拓扑下缺 GRAPE_DSN_<DOMAIN> 时，`domain_db()` 返回 None，
    调用方"降级"到进程主库——同名表往往是**跨库视图**，视图是建视图时的列快照，
    基表加列后非 owner 侧读该列就 1054、读新表就 1146，表现为 500
    （2026-11-20 实锤：/api/dashboard/{owner}/{repo} 在 insight 进程读
    insight.managed_repos 视图，缺 is_org_repo → 1054 → 500）。单库/共库拓扑下
    `GRAPE_<DOMAIN>_DB_NAME == DEVOPS_DB_NAME`，不会触发本告警。
    """
    domain = (domain or "").lower()
    if domain not in _VALID or domain == current_domain():
        return
    if dsn_of(domain):
        return
    expected = os.environ.get(f"GRAPE_{domain.upper()}_DB_NAME", "").strip()
    actual = os.environ.get("DEVOPS_DB_NAME", "").strip()
    if not (expected and actual and expected != actual):
        return
    with _lock:
        if domain in _warned_cross_domains:
            return
        _warned_cross_domains.add(domain)
    log.error(
        f"[db-guard] 跨域读 {domain} 缺 GRAPE_DSN_{domain.upper()}，回落到进程库 "
        f"{actual}（owner 库应为 {expected}）：同名 VIEW 列漂移会变成 1054/1146 的 500"
    )


#: 域表归属抽样自检的关键表（Issue #3732）：每个有 DSN 的域必查的本域代表表，
#: 优先级高于 owner_map 顺序取样——external_identities 是 1146 事故的实锤表。
_CRITICAL_SAMPLE_TABLES = ("external_identities",)
_SAMPLE_TABLES_PER_DOMAIN = 3
#: 启动自检告警去重的键：(域, 表) 已 log 过就不再 log。四入口各自调用一次，
#: 同一张表在同一进程里重复刷屏没有信息增量；`problems` 返回值保持全量，调用方口径不变。
_warned_residency: set[tuple[str, str]] = set()


def reset_residency_warnings() -> None:
    """清空自检告警去重集合（测试与显式重新自检用）。"""
    with _lock:
        _warned_residency.clear()


def _warn_residency_once(domain: str, subject: str, msg: str) -> None:
    key = (domain, subject)
    with _lock:
        if key in _warned_residency:
            return
        _warned_residency.add(key)
    log.warning(msg)


def _residency_hint(table: str, excluded: set[str]) -> str:
    """缺席表的处置提示：豁免名单内/外两类缺席的运维处置相反。

    豁免名单（`_residency_sample_exclude`）是「外部写入方表」的唯一显式登记；
    不在名单里的缺席，要么本仓迁移缺失，要么是未登记的外部写入方表——
    两个方向都给出，运维按 provenance 取证后择一收口。
    """
    if table in excluded:
        return ("外部写入方表已登记 _residency_sample_exclude（本次缺席属预期，"
                "确认 _provenance 取证仍然成立即可）")
    return ("本仓应有 DDL 而迁移缺失：补对应域的迁移；"
            "若写入方在本仓之外，则取证登记 _residency_sample_exclude")


def warn_domain_table_residency(role: str = "") -> list[str]:
    """启动自检（Issue #3732）：域表 ↔ DSN 归属抽样校验，错配只告警不阻断。

    两类错配（单库部署无任何 DSN 时整体 no-op，零噪音零回归）：
    1. 有 DSN 的域：抽样其 table_ownership.json 归属关键表（mgmt 必抽
       external_identities），经 information_schema 确认表在 DSN 指向的库里——
       不在即 DSN 配错库（域 engine 建上去必然 1146）；
    2. 多库拓扑下，非 mgmt 角色（worker/event）缺 GRAPE_DSN_MGMT——
       mgmt 域表的跨域读会静默回落本进程库（runtime），正是本 Issue 的事故形态。

    与 assert_role_database 的分工：后者 fail-fast 校验「本进程主库」；
    本函数只 WARNING 校验「跨域 DSN 的表归属」，不阻断启动（应急可先跑）。

    缺席的分类：豁免名单（`_residency_sample_exclude`）内/外的缺席给出相反的处置提示——
    名单内是外部写入方表的预期缺席，名单外是本仓迁移缺失或未登记的外部写入方。
    同进程同 (域, 对象) 只 log 一次——DSN 解析失败与连接失败按错误类型并入键，
    先出现的一类不会静默掉另一类；`problems` 仍返回全量，调用方口径不变。
    """
    problems: list[str] = []
    if not lib_enabled():
        return problems
    try:
        from src.kernel import table_ownership
        owners = table_ownership.owner_map()
    except Exception as e:  # noqa: BLE001 - 自检失败不阻断启动
        msg = f"[db-guard] 域表归属自检失败：无法加载 table_ownership 清单：{e}"
        log.warning(msg)
        problems.append(msg)
        return problems
    for dom in _VALID:
        dsn = dsn_of(dom)
        if not dsn:
            continue
        try:
            db_name = str(parse_dsn(dsn).get("database") or "")
        except Exception as e:  # noqa: BLE001
            msg = f"[db-guard] {dom} 域 DSN 解析失败（GRAPE_DSN_{dom.upper()} 配置错误？）：{e}"
            _warn_residency_once(dom, "dsn-parse-error", msg)
            problems.append(msg)
            continue
        tables = sorted(t for t, o in owners.items() if o == dom)
        # 豁免名单只影响抽样：这些表由本仓之外的写入方维护，在抽样环境里本来就不存在，
        # 每次启动都报「不在 DSN 库」是误报。归属本身仍留在 tables 段（F1/F2 指认的口径）。
        excluded = table_ownership.residency_sample_excluded()
        # 关键表（external_identities 等 1146 实锤表）不可被豁免：豁免名单只压缩普通抽样项，
        # 否则一张误加的名单就能静默掉 #3732 的强制探针。
        sample = [t for t in _CRITICAL_SAMPLE_TABLES if t in tables]
        sample += [t for t in tables if t not in sample and t not in excluded][:_SAMPLE_TABLES_PER_DOMAIN]
        if not sample:
            continue
        try:
            conn = new_connection(dom)
            try:
                cur = conn.cursor()
                for t in sample:
                    cur.execute(
                        "SELECT 1 FROM information_schema.tables "
                        "WHERE table_schema=%s AND table_name=%s", (db_name, t))
                    if not cur.fetchone():
                        msg = (f"[db-guard] 域表归属错配：{dom} 域关键表 {t} 不在 "
                               f"DSN 库 {db_name}（GRAPE_DSN_{dom.upper()} 指向的库缺表，"
                               f"按域路由的读写必然 1146）——"
                               f"{_residency_hint(t, excluded)}")
                        _warn_residency_once(dom, t, msg)
                        problems.append(msg)
            finally:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001 - 自检失败不阻断启动
            msg = f"[db-guard] {dom} 域表归属自检连接失败（domain={dom}）：{e}"
            _warn_residency_once(dom, "connect-error", msg)
            problems.append(msg)
    role_dom = ROLE_DOMAIN.get((role or "").strip().lower())
    if role_dom and role_dom != "mgmt" and not dsn_of("mgmt"):
        msg = (f"[db-guard] role={role} 检测到域 DSN（三库拓扑）但缺少 GRAPE_DSN_MGMT："
               f"mgmt 域表（external_identities 等）跨域读将回落本进程库并触发 1146"
               f"——请补 GRAPE_DSN_MGMT（参考 grape-systemd-run.sh 的 GRAPE_3DB_ENV）")
        _warn_residency_once(role_dom, "role-mgmt-dsn", msg)
        problems.append(msg)
    return problems


def dsn_of(domain: str) -> str:
    return os.environ.get(f"GRAPE_DSN_{domain.upper()}", "").strip()


def domain_route(domain: str) -> str:
    """目标域的连接路由判定（不建连接，供「必须显式」的调用方使用）。

    返回：
      - ``owner``：有该域 DSN 且 lib 模式启用 → 走该域自有连接；
      - ``process``：目标域就是当前进程域，或单库/共库拓扑（同名库）→ 安全复用进程连接；
      - ``unavailable``：跨域且缺 DSN / DSN 指向不同库 → 只能静默回落进程库，
        调用方必须显式降级（禁止把空结果当真实数据）。

    背景（Issue #4336）：obs 预聚合写侧在 insight 库，读侧若在非 insight 进程且缺
    ``GRAPE_DSN_INSIGHT``，``domain_db()`` 返回 None，旧 ``owner_db`` 会静默回落进程库，
    把空 ``obs_metric_rollup`` 当成真实序列。
    """
    domain = (domain or "").strip().lower()
    if domain not in _VALID:
        raise ValueError(f"unknown domain: {domain}")
    has_dsn = bool(dsn_of(domain))
    if has_dsn and lib_enabled():
        return "owner"
    if current_domain() == domain:
        return "process"
    expected = os.environ.get(f"GRAPE_{domain.upper()}_DB_NAME", "").strip()
    actual = os.environ.get("DEVOPS_DB_NAME", "").strip()
    if expected and actual:
        return "process" if expected == actual else "unavailable"
    if not expected:
        # 没有显式期望库名 → 无法断言是跨库；按单库/未知拓扑处理（零回归）。
        return "process"
    # expected 有值但进程库名未配置：无法确认打到同一库。
    return "unavailable"


def parse_dsn(dsn: str) -> dict:
    """mysql://user:pass@host:port/db?charset=utf8mb4 → kwargs。"""
    u = urlparse(dsn)
    if u.scheme not in ("mysql", ""):
        raise ValueError(f"unsupported DSN scheme: {u.scheme}")
    return {
        "host": u.hostname or "127.0.0.1",
        "port": int(u.port or 3306),
        "user": unquote(u.username or ""),
        "password": unquote(u.password or ""),
        "database": (u.path or "/").lstrip("/").split("?")[0],
        "charset": "utf8mb4",
    }


#: 连接级故障的 MySQL errno：会话已不可用，整条连接必须作废。
#: 1205（锁等待超时）/1062（唯一键）/1054（未知列）这类是**语句级**，连接仍可用。
_CONN_LEVEL_ERRNOS = frozenset({2002, 2003, 2006, 2013, 2014, 2045, 2055, 4031})


def _is_connection_level_error(exc) -> bool:
    """判断异常是否代表「这条连接已经废了」。

    池化只在连接级故障时才丢弃连接：语句级错误（唯一键冲突、未知列、锁等待超时）
    在热路径上并不罕见，按它们作废连接会让池化退化成每次建连。
    """
    try:
        from pymysql import err as _err
        if isinstance(exc, _err.InterfaceError):
            return True
        if isinstance(exc, _err.OperationalError):
            args = getattr(exc, "args", ())
            code = args[0] if args else None
            if isinstance(code, int) and code in _CONN_LEVEL_ERRNOS:
                return True
    except Exception as _e:  # noqa: BLE001 - 分类失败按下方文本兜底
        log.debug(f"classify db error failed: {_e}")
    msg = str(exc).lower()
    return any(m in msg for m in (
        "gone away", "lost connection", "connection lost", "broken pipe", "connection reset",
        "connection aborted", "commands out of sync", "can't connect",
    ))
def _mysql_errno(exc: BaseException) -> int:
    """从驱动异常里取 MySQL 错误码（pymysql: ``(1064, "msg")``）；取不到返回 0。"""
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int):
        return int(args[0])
    return 0


class _CompatCursor:
    """把 sqlite 方言 SQL（? / INSERT OR IGNORE / PRAGMA）翻译成 MySQL 再执行。"""

    def __init__(self, raw, owner=None):
        self._raw = raw
        self._pycur = None
        # owner = 所属的 _CompatConn：执行/提交出错时由它给连接打上「本轮出过错」标记，
        # 归还时据此真关而不是塞回池（见 _pool_put 的 X1 说明）。
        # 外部构造的游标（sweeper 的第二游标、终态游标包装）拿不到 owner，但它们的 raw
        # cursor 的 .connection 就是我们包装过的裸连接——由 _CompatConn 建连时打上的
        # 反查标记找回 owner，否则这些路径上的连接级错误不会置脏、死连接照样还池。
        if owner is None:
            owner = getattr(getattr(raw, "connection", None), "_compat_owner", None)
        self._owner = owner

    def execute(self, sql: str, params=None):
        """执行语句并返回**游标自身**（sqlite3 语义，与 MySQLCompatCursor 一致）。

        不能返回 pymysql 的 rowcount(int)：调用点普遍写作
        `c.execute(sql, params).fetchone()`（三库 lib 模式下域连接走的就是本兼容游标），
        返回 int 会让分布式锁协议第一步就抛
        `AttributeError: 'int' object has no attribute 'fetchone'`，
        进而让 skill sync / feedback reconcile / table maintenance 每轮都失败。
        需要行数的调用方读 `c.rowcount`（如 runtime public 的 exec_any）。
        """
        from src.kernel.mysql_compat import run_virtual_sql, translate_sql

        if params is not None and not isinstance(params, (tuple, list, dict)):
            params = (params,)
        # PRAGMA / sqlite_master / CREATE [UNIQUE] INDEX IF NOT EXISTS 方言语句：
        # translate_sql 只打标记不翻译，必须由游标自行改写（与 mysql_compat.Cursor
        # 对齐；Issue #5182 起 CREATE INDEX IF NOT EXISTS 走 mysql_compat 公共
        # helper，判存后建索引）。此前本
        # 兼容游标缺这一段，三库分域拓扑下 PRAGMA table_info 原样透传 MySQL → 1064，
        # 启动迁移（managed_repos / user_repos / events repo_key prefix）全部静默失败。
        try:
            if run_virtual_sql(self._raw, sql, params):
                return self
        except Exception as e:  # noqa: BLE001
            # 驱动返回的服务端错误（args[0] 为 MySQL 错误码，如 1146 / 1170）必须
            # 原样上抛：兼容层已经把语句下发过一次，回退只是拿原始 SQL 再打一次
            # 驱动——最终以 1064（语法错）覆盖真实错因，且让迁移失败看起来像
            # 「方言不支持」而不是「表/列不存在」（Issue #5182 QA Nit）。
            # 只有非服务端错误（兼容层自身不可用，如最小 fake 缺接口）才降级回退。
            code = _mysql_errno(e)
            if 1000 <= code <= 2999:
                raise
            log.warning(f"db_registry: virtual sql failed, fallback raw: {sql[:80]!r} ({e})")
        sql2 = translate_sql(sql) or sql
        try:
            if params is None:
                self._raw.execute(sql2)
            else:
                self._raw.execute(sql2, params)
        except Exception as _e:
            self._mark_owner_dirty(_e)
            raise
        return self

    def executemany(self, sql: str, seq):
        """同 execute：执行后返回游标自身（sqlite3 语义）。"""
        from src.kernel.mysql_compat import translate_sql

        try:
            self._raw.executemany(translate_sql(sql) or sql, seq)
        except Exception as _e:
            self._mark_owner_dirty(_e)
            raise
        return self

    def _mark_owner_dirty(self, exc=None):
        """把「本轮执行出错」告诉所属连接：它随后被 close() 时不会被塞回池。

        只有连接级故障（断链、连接被杀）才作废整条连接：语句级错误（唯一键冲突、
        未知列、锁等待超时）不影响连接可用性，否则热路径上的这类可预期错误会
        让池化退化成每次建连。
        """
        if exc is not None and not _is_connection_level_error(exc):
            return
        owner = self._owner
        if owner is None:
            return
        try:
            owner._pool_dirty = True
        except Exception as _e:  # noqa: BLE001 - 标记失败不影响错误上抛
            log.debug(f"mark pooled conn dirty failed: {_e}")

    def fetchall(self):
        try:
            return self._raw.fetchall()
        except Exception as _e:
            self._mark_owner_dirty(_e)
            raise

    def fetchone(self):
        try:
            return self._raw.fetchone()
        except Exception as _e:
            self._mark_owner_dirty(_e)
            raise

    def fetchmany(self, n=1):
        try:
            return self._raw.fetchmany(n)
        except Exception as _e:
            self._mark_owner_dirty(_e)
            raise

    def close(self):
        return self._raw.close()

    def __getattr__(self, item):
        return getattr(self._raw, item)


class _CompatConn:
    """包装 pymysql 连接，返回带方言翻译的游标。"""

    def __init__(self, raw):
        self._raw = raw
        try:
            # 反查标记：外部拿裸游标重新包 _CompatCursor 时（见 _CompatCursor.__init__），
            # 靠它把「本轮出过错」的信号传回本对象。
            raw._compat_owner = self
        except Exception as _e:  # noqa: BLE001 - 标记失败只影响污点传递，不影响连接可用
            log.debug(f"tag compat owner failed: {_e}")

    def cursor(self, *a, **kw):
        return _CompatCursor(self._raw.cursor(*a, **kw), owner=self)

    def commit(self):
        try:
            return self._raw.commit()
        except Exception as _e:
            if _is_connection_level_error(_e):
                self._pool_dirty = True
            raise

    def rollback(self):
        try:
            return self._raw.rollback()
        except Exception as _e:
            if _is_connection_level_error(_e):
                self._pool_dirty = True
            raise

    def close(self):
        # 池化连接归还线程本地池，而不是真关（原因见 new_connection 注释）。
        if _pool_put(self):
            return None
        return self._raw.close()

    def ping(self, *a, **kw):
        return self._raw.ping(*a, **kw)

    def __getattr__(self, item):
        return getattr(self._raw, item)


def _new_conn(domain: str, autocommit: bool = True):
    """建域连接：带 keepalive 与读写超时兜底（与 MySQLCompatDB 同一套阈值）。

    跨网段链路会静默丢弃空闲长连接（对端 ACK 过、包没到库）：没有 keepalive 和
    读超时的话，复用时查询会挂在 socket 读上几十秒到几分钟，并拖住整个域。
    """
    import pymysql

    from src.kernel.mysql_compat import (_DB_READ_TIMEOUT, _DB_WRITE_TIMEOUT,
                                         _enable_tcp_keepalive)

    cfg = parse_dsn(dsn_of(domain))
    # connect_timeout=8s：pymysql 默认 10s，收紧 2s 与域读超时 10s 留余量
    conn = pymysql.connect(autocommit=autocommit, connect_timeout=8,
                           read_timeout=_DB_READ_TIMEOUT,
                           write_timeout=_DB_WRITE_TIMEOUT, **cfg)
    _enable_tcp_keepalive(conn)
    return _CompatConn(conn)


def _bounded_ping(conn, timeout: float) -> None:
    """带 socket 超时的 ping(reconnect=True)。

    裸 ping 在死连接上同样会挂死（等内核 keepalive / NAT RST），所以探活必须自己
    有时间上限；超时即抛，由调用方丢弃重建。
    """
    sock = getattr(conn, "_sock", None)
    prev = None
    try:
        if sock is not None:
            prev = sock.gettimeout()
            sock.settimeout(timeout)
        conn.ping(reconnect=True)
    finally:
        if sock is not None and prev is not None:
            try:
                sock.settimeout(prev)
            except Exception as e:  # noqa: BLE001 - 恢复超时失败不影响探活结论
                log.debug(f"db_registry: restore socket timeout failed: {e}")


def _needs_liveness_check(domain: str) -> bool:
    """该域连接距上次确认存活是否已超过阈值（节流，避免每次多一次往返）。"""
    seen = getattr(_local, "alive_at", None)
    if not seen:
        return True
    return (time.time() - seen.get(domain, 0.0)) >= _PING_IDLE_SECONDS


def _mark_alive(domain: str) -> None:
    seen = getattr(_local, "alive_at", None)
    if seen is None:
        seen = {}
        _local.alive_at = seen
    seen[domain] = time.time()


def domain_db(domain: str):
    """取该域的连接；不可用时返回 None（调用方必须显式处理）。

    规则：
      1) 有 GRAPE_DSN_<DOMAIN> 且 GRAPE_DOMAIN_LIB=1 → 用该 DSN 建（缓存）连接
      2) 域 == 当前进程域 → 复用 session_manager.db（零回归）
      3) 其它 → None
    """
    domain = (domain or "").lower()
    if domain not in _VALID:
        raise ValueError(f"unknown domain: {domain}")
    warn_if_cross_domain_fallback(domain)
    if domain in _forbidden:          # 配置/鉴权类错误：重试也不会好，永久停用
        return None
    if _retry_after.get(domain, 0.0) > time.monotonic():   # 临时失败按退避重试
        return None

    conns = _thread_conns()
    if domain in conns:
        # 存活校验：MySQL 会按 wait_timeout 断开空闲连接（或 DB 重启/网络抖动），
        # 缓存的连接一旦失效，后续所有调用都会抛 InterfaceError(0, '')——
        # 端点表现为 500（如 /api/chat/submit），且只能重启进程恢复。
        # 这里按空闲节流 ping(reconnect=True)：断开时 pymysql 自动重连。
        if _needs_liveness_check(domain):
            try:
                # 探活必须带超时：死连接上的裸 ping 会挂几十秒到几分钟
                _bounded_ping(conns[domain], _PING_TIMEOUT_SECONDS)
                _mark_alive(domain)
            except Exception as _e:  # noqa: BLE001 - ping 失败即丢弃重建
                log.debug(f"domain conn {domain} ping failed, reconnecting: {_e}")
                try:
                    conns[domain].close()
                except Exception as _ce:
                    log.debug(f"close dead domain conn {domain} failed: {_ce}")
                conns.pop(domain, None)

    if domain in conns:
        return conns[domain]

    if lib_enabled() and dsn_of(domain):
        try:
            conn = _new_conn(domain)
        except Exception as exc:  # noqa: BLE001
            if _is_permanent_connect_error(exc):
                _forbidden.add(domain)
                log.warning(f"domain '{domain}' 连接不可用（配置/鉴权错误，已停用）：{exc}")
            else:
                _retry_after[domain] = time.monotonic() + _RETRY_BACKOFF_S
                log.warning(
                    f"domain '{domain}' 连接暂时失败，{_RETRY_BACKOFF_S:.0f}s 后重试：{exc}")
            return None
        _retry_after.pop(domain, None)
        _mark_alive(domain)
        conns[domain] = conn
        return conn

    if domain == current_domain():
        from src.kernel import session_manager

        return session_manager.db

    return None


def uses_own_dsn(domain: str) -> bool:
    """该域是否在用"自己的 DSN"（即表名必须裸写、不能再跨 schema）。"""
    return bool(lib_enabled() and dsn_of(domain) and domain_db(domain) is not None)


class DomainUnavailable(RuntimeError):
    """三库拓扑下无法访问某域：该域 DSN 缺失（**绝不回落进程主库**）。

    为什么必须抛：回落会把该域的读/写静默打到本进程库 —— 读到的是另一张库里的
    同名表（或空壳），写入则把数据落到非 owner 库并用错的密钥加密，生成再也解不开的行。
    这类错误与“数据不存在”不可区分，只能靠显式失败 + 一次告警暴露。
    """

    def __init__(self, domain: str, detail: str = ""):
        self.domain = (domain or "").lower()
        self.detail = detail
        super().__init__(
            f"domain '{self.domain}' unavailable: "
            + (detail or f"GRAPE_DSN_{self.domain.upper()} missing")
        )


def route_of(domain: str) -> str:
    """全仓唯一的路由判定：该域的数据走哪条连接。

    返回：
      "domain" → 用该域自己的连接（有 GRAPE_DSN_<DOMAIN>）
      "local"  → 用进程主库（本域进程，或单库拓扑）
    其余（三库拓扑下缺 DSN 且非本域）→ 抛 DomainUnavailable。
    """
    d = (domain or "").lower()
    if d not in _VALID:
        raise ValueError(f"unknown domain: {d}")
    if not lib_enabled():            # 单库拓扑：只有一个库，主库即所有域
        return "local"
    if d == current_domain():        # 本域进程：主库就是该域（零回归，不另开连接）
        return "local"
    if dsn_of(d):                    # 跨域且有 DSN：用该域连接
        return "domain"
    raise DomainUnavailable(d, f"GRAPE_DSN_{d.upper()} missing in a three-database topology")


def host_label() -> str:
    """降级告警用的主机名（PR #2002 R2 Nit：原 service/webhook 各定义一份）。

    取不到留空——纯日志字段，绝不能影响主流程。
    """
    try:
        return os.uname().nodename
    except Exception:  # noqa: BLE001 - 仅日志字段
        return ""


def conn_facts(domain: str) -> str:
    """日志用连接事实串：`route` / `target_db` / `pid` / `host`（脱敏，Issue #3909）。

    为什么需要：跨域读失败时驱动异常文本里的 schema 名（如
    `grape_prod_mgmt.scene_engine_detach_log`）是线上唯一线索，而「旧进程未重启」与
    「新代码仍打 mgmt 库」两种根因的日志完全同形，验收无法分流。补上路由判定与目标库名后，
    单行日志即可回答「这台主机、这个进程连的是哪个库」。

    脱敏硬约束：只取路由判定与 DSN 的库名（`database_of`），绝不输出完整 DSN / 账号 / 口令。
    """
    route, target_db = "unknown", "-"
    try:
        route = route_of(domain)
    except DomainUnavailable:
        # 三库拓扑缺 GRAPE_DSN_<DOMAIN>：连目标都没有——这本身就是结论（不是回落主库）
        route = "unavailable"
    except Exception as _e:  # noqa: BLE001 - 仅日志字段
        log.debug(f"route_of({domain!r}) failed while building conn facts: {_e}")
    else:
        if route == "domain":
            target_db = database_of(domain) or "-"
        else:  # local：进程主库（单库拓扑或本域进程）
            target_db = os.environ.get("DEVOPS_DB_NAME", "").strip() or "(process main)"
    return (f"route={route} target_db={target_db} "
            f"pid={os.getpid()} host={host_label() or '-'}")


@contextmanager
def cursor_for(domain: str, write: bool = False):
    """按 route_of 取游标：域连接（未提交由连接自身 autocommit）或主库（带进程锁）。

    域侧 public 模块一律用这个原语，禁止各自再写 ``uses_own_dsn ? DSN : 主库`` 的回落。
    """
    route = route_of(domain)
    if route == "domain":
        with cursor(domain) as c:
            yield c
        return
    from src.kernel.session_manager import db as _pdb, db_lock as _plock

    with _plock:
        c = _pdb.cursor()
        try:
            yield c
            if write:
                _pdb.commit()
        finally:
            try:
                c.close()
            except Exception as _e:  # noqa: BLE001
                log.debug(f"close local cursor failed: {_e}")


#: 线程本地连接池（new_connection 用）：建连成本不再摊进 db_lock 持有时间。
_local_pool = threading.local()

#: 池代次（域 → 计数）：reset() / reset_domain() 递增，取用时比对代次即失效。
#: 池是线程本地的，只清调用线程的池会让「换 DSN 后其它线程仍发旧库连接」——
#: 代次放在进程级，任何线程下一次取用都会丢弃旧代次的连接。
_pool_gen = {}


#: 只读专用连接（线程本地、autocommit=True、与进程主库池隔离）。
#: 高频读路径要同时满足两件事：不拿 db_lock（纯读不参与进程级写序列的串行），
#: 又不每次新建连接——跨网段建连含 TCP + TLS + SSLContext 构造，在每秒几十次
#: 上报的 worker 路径上，建连开销反而比原来等锁更贵。
_local_read = threading.local()

#: 回落告警只在首次见到某域时打一条（读路径是高频入口，不能每次打日志）。
_READ_FALLBACK_WARNED: set[str] = set()


def db_lock_held() -> bool:
    """本线程是否已持有进程级 db_lock（读路径判断是否必须看到未提交写）。

    生产 db_lock 是 TrackedRLock（组合包装），可判定的 `_is_owned` 在底层
    threading.RLock 上；探测不到按「未持锁」处理（读路径 fail-open）。
    """
    try:
        from src.kernel.session_manager import db_lock as _plock
    except Exception as _e:  # noqa: BLE001 - 导入失败按未持锁处理
        log.debug(f"db_lock import for ownership probe failed: {_e}")
        return False
    _raw = getattr(_plock, "_lock", _plock)
    _chk = getattr(_raw, "_is_owned", None)
    try:
        return bool(_chk()) if _chk is not None else False
    except Exception as _e:  # noqa: BLE001 - 私有 API 探测失败按未持锁处理
        log.debug(f"db_lock ownership probe failed: {_e}")
        return False


def _single_db_topology() -> bool:
    """单库/测试拓扑判定（口径与 mysql_compat.get_db_backend 一致）。

    只有 MySQL 后端才存在「域独立连接」这回事。后端解析失败时按单库处理：
    宁可回落拿锁，也不连到一个与当前 db 对象无关的 DSN。
    """
    try:
        from src.kernel.mysql_compat import get_db_backend
        return get_db_backend() != "mysql"
    except Exception as _e:  # noqa: BLE001 - 解析失败按单库处理（回落更安全）
        log.debug(f"db backend probe failed: {_e}")
        return True


def _warn_read_fallback(domain: str, reason: str, *details) -> None:
    if domain in _READ_FALLBACK_WARNED:
        return
    _READ_FALLBACK_WARNED.add(domain)
    log.warning(f"read path falls back to locked cursor: domain={domain} reason={reason} "
                + " ".join(str(x) for x in details))


def _own_read_matches_primary(domain: str) -> bool:
    """本域进程锁外读是否安全：DSN 库名必须等于进程主库名。

    本域进程（route=local）的写走进程主库；若 GRAPE_DSN_<DOMAIN> 与
    DEVOPS_DB_NAME 不一致（换库/灰度/配置漂移），锁外读会落到另一个库的同名表，
    正是 route_of 收敛要消灭的「读错库」形态。此时宁可回落原路径（拿锁读主库）。
    跨域读取（route=domain）本来就按该域自己的 DSN 建连，不受此约束。
    """
    try:
        route = route_of(domain)
    except Exception as _e:  # noqa: BLE001 - 跨域缺 DSN：按不安全处理
        _warn_read_fallback(domain, "route_unavailable", _e)
        return False
    if route == "domain":
        return True
    _primary = (os.environ.get("DEVOPS_DB_NAME") or "").strip()
    _dsn_db = database_of(domain)
    if _primary and _dsn_db and _primary == _dsn_db:
        return True
    _warn_read_fallback(domain, "dsn_primary_mismatch",
                        f"dsn_db={_dsn_db or '-'}", f"primary_db={_primary or '-'}")
    return False


def _read_needs_ping(domain: str) -> bool:
    seen = getattr(_local_read, "alive_at", None)
    if not seen:
        return True
    return (time.time() - float(seen.get(domain, 0.0) or 0.0)) >= _PING_IDLE_SECONDS


def _read_mark_alive(domain: str) -> None:
    seen = getattr(_local_read, "alive_at", None)
    if seen is None:
        seen = {}
        _local_read.alive_at = seen
    seen[domain] = time.time()


def _read_conn(domain: str):
    """该线程的只读域连接：复用 + 空闲节流探活，断了丢弃重建。

    探活时间戳独立于 domain_db 的 `_local.alive_at`——共用会让一条刚探活的连接
    替另一条已死连接免掉 ping，随后 execute 直接抛 InterfaceError。
    """
    conns = getattr(_local_read, "conns", None)
    if conns is None:
        conns = {}
        _local_read.conns = conns
    conn = conns.get(domain)
    if conn is not None and _read_needs_ping(domain):
        try:
            _bounded_ping(conn, _PING_TIMEOUT_SECONDS)
        except Exception as _e:  # noqa: BLE001 - 探活失败即丢弃重建，读路径必须 fail-open
            log.debug(f"read conn {domain} ping failed, reconnecting: {_e}")
            try:
                conn.close()
            except Exception as _ce:  # noqa: BLE001 - 关闭失败不影响重建
                log.debug(f"close dead read conn {domain} failed: {_ce}")
            conns.pop(domain, None)
            conn = None
        else:
            _read_mark_alive(domain)
    if conn is None:
        conn = _new_conn(domain, autocommit=True)
        conns[domain] = conn
        _read_mark_alive(domain)
    return conn


@contextmanager
def read_cursor_for(domain: str):
    """只读游标：锁外 + 连接复用。写路径一律继续用 cursor_for / transaction_for。

    回落口径（任一命中就走原路径，行为与改动前完全一致）：
      - 单库/测试拓扑（后端不是 MySQL，与 get_db_backend 同口径）；
      - 未启用跨域能力（GRAPE_DOMAIN_LIB=0）或该域没有自有 DSN；
      - 本域进程的 DSN 库名与进程主库名不一致（读错库比拿锁更危险）。
    其余情况用线程本地只读连接：autocommit=True 不产生悬挂事务、不进进程主库池、
    也不需要 db_lock。pymysql 连接绑定创建线程，线程本地天然按线程隔离。

    调用方本身已在 db_lock 临界区内（需要看到未提交写）时不得用本函数——
    用 `db_lock_held()` 判定后回落 cursor_for。
    """
    d = (domain or "").lower()
    if d not in _VALID:
        raise ValueError(f"unknown domain: {d}")
    if (not lib_enabled()) or _single_db_topology() or not dsn_of(d) \
            or not _own_read_matches_primary(d):
        with cursor_for(d) as c:
            yield c
        return
    conn = _read_conn(d)
    c = conn.cursor()
    try:
        yield c
    finally:
        try:
            c.close()
        except Exception as _e:  # noqa: BLE001 - 关闭失败不影响后续复用
            log.debug(f"close read cursor of {d} failed: {_e}")


@contextmanager
def transaction_for(domain: str):
    """按 route_of 取事务：域连接 → 独立非 autocommit 事务；主库 → 进程锁 + 显式提交。"""
    route = route_of(domain)
    if route == "domain":
        with transaction(domain) as c:
            yield c
        return
    from src.kernel.session_manager import db as _pdb, db_lock as _plock

    with _plock:
        c = _pdb.cursor()
        try:
            yield c
            _pdb.commit()
        except Exception:
            try:
                _pdb.rollback()
            except Exception as _e:  # noqa: BLE001 - 回滚失败不掩盖原异常
                log.debug(f"local rollback failed: {_e}")
            raise
        finally:
            try:
                c.close()
            except Exception as _e:  # noqa: BLE001
                log.debug(f"close local cursor failed: {_e}")


def audit_required_domains(required: "list[str] | None" = None) -> dict:
    """启动自检：三库拓扑下缺哪个域的 DSN（返回 {domain: env_name}）。

    只在 lib_enabled()（GRAPE_DOMAIN_LIB=1）时检查；单库部署返回空。
    每个进程都会调一次：把“少配一个变量”从运行时静默降级变成启动期可见告警。
    """
    if not lib_enabled():
        return {}
    missing = {}
    for d in (required or sorted(_VALID)):
        d = d.lower()
        if d == current_domain():
            continue
        if not dsn_of(d):
            missing[d] = f"GRAPE_DSN_{d.upper()}"
    if missing:
        log.error(
            "three-database topology: missing %s — cross-domain access to %s will fail loudly "
            "(no silent fallback to the process database)",
            ", ".join(missing.values()), ", ".join(sorted(missing)),
        )
    return missing


def new_connection(domain: str, autocommit: bool = True, pooled: bool = True):
    """取一条跨线程安全的域连接（线程本地复用，close() 归还入池）。

    为什么需要独立连接：`domain_db()` 返回的是进程级共享连接，pymysql 连接绑定创建它的
    线程，在「进程域 ≠ 表所属域」的跨域路由里被工作线程复用会抛 InterfaceError(0, '')。

    为什么需要池：三库跨网段下单次建连要 TCP + 认证往返（实测 7.2ms），而这类调用点普遍
    写成 `with db_lock: c = _rt_db.cursor()` —— 建连时间被直接算进持有全局进程锁的时间。
    mgmt 生产实测：每秒 30+ 次取游标，锁每秒有三分之一到一半被建连白占，线程大量排队
    （py-spy 采样：73% 的线程在等锁）。改为线程本地复用（同一线程/域/autocommit 语义只留
    一条）后，取游标 7.2ms → 0.01ms，等锁样本降到 7%。

    仍然线程本地（pymysql 连接不能跨线程），并发语义不变；空闲超过 DB_PING_IDLE_SECONDS
    再拿时带超时探活，断了就丢弃重建，绝不把死连接发出去。
    """
    domain = (domain or "").lower()
    if domain not in _VALID:
        raise ValueError(f"unknown domain: {domain}")
    if not (lib_enabled() and dsn_of(domain)):
        raise RuntimeError(f"domain '{domain}' 无自有 DSN")
    key = (domain, bool(autocommit))
    if pooled:
        conn = _pool_take(key)
        if conn is not None:
            return conn
    conn = _new_conn(domain, autocommit=autocommit)
    if not pooled:
        # 池外通道：不打池键 → close() 走真关。持连接级锁（GET_LOCK）或在整轮作业里
        # 独占会话的调用方必须用这条，否则锁/会话状态会随连接驻留池中。
        return conn
    try:
        conn._pool_key = key
        # 记录建连线程：pymysql 连接只能由创建它的线程使用，跨线程 close() 时
        # 绝不能把会话塞进关闭方线程的池（否则关闭方下一次取连接就会拿到别人的会话，
        # 正是 new_connection() 注释里那类 InterfaceError(0, '')）。
        conn._pool_tid = threading.get_ident()
        # 代次盖在**建连时**：借出期间若发生 reset（换 DSN），这条连接代表的是旧库，
        # 归还时不能重新盖成当前代次混进池（否则换库后仍会发旧连接）。
        conn._pool_gen = _pool_generation(domain)
    except Exception as _e:  # noqa: BLE001 - 包装对象正常可写属性，失败不致命
        log.debug(f"tag pooled conn failed (won't be reused): {_e}")
    return conn


def _pool_take(key):
    """线程本地池取连接：空闲超阈值先带超时探活，失败即丢弃重建。"""
    pool = getattr(_local_pool, "conns", None)
    if pool is None:
        pool = {}
        _local_pool.conns = pool
    conn = pool.pop(key, None)
    if conn is None:
        return None
    if getattr(conn, "_pool_gen", None) != _pool_generation(key[0]):
        # reset()/reset_domain() 之后取到的旧代次连接一律作废（换 DSN 后不得发旧库会话）
        log.debug(f"pooled conn {key} predates the last reset, reconnecting")
        _pool_close_raw(conn)
        return None
    idle = time.time() - getattr(conn, "_released_at", 0.0)
    if idle >= _PING_IDLE_SECONDS:
        try:
            _bounded_ping(conn, _PING_TIMEOUT_SECONDS)
        except Exception as _e:  # noqa: BLE001 - 探活失败即丢弃，绝不把死连接发出去
            log.debug(f"pooled conn {key} ping failed, reconnecting: {_e}")
            try:
                conn._raw.close()
            except Exception as _ce:  # noqa: BLE001
                log.debug(f"close dead pooled conn failed: {_ce}")
            return None
    return conn


def _pool_put(conn) -> bool:
    """归还连接到线程本地池；返回 True 表示已回收（调用方不要再 close）。

    出过错（`_pool_dirty`）或底层连接已不可用的，一律返回 False 让调用方真关：
    死连接若被塞回池，下一次取连接时距归还远小于探活阈值 → 不探活、原样发出去、
    再失败、再归还并刷新时间戳，阈值永远不被触发，该线程会长期自锁成持续故障
    （MySQL 重启 / 跨网段 NAT 断链 / wait_timeout 杀连接之后就是这么发生的）。
    改前每次调用都真建连，下一次请求即自愈；池化必须把这份自愈能力补回来。
    """
    key = getattr(conn, "_pool_key", None)
    if key is None:
        return False
    if getattr(conn, "_pool_tid", None) != threading.get_ident():
        log.debug(f"pooled conn {key} released from another thread, closing instead of pooling")
        return False
    if getattr(conn, "_pool_dirty", False):
        log.debug(f"pooled conn {key} failed during use, closing instead of pooling")
        return False
    if not getattr(conn._raw, "open", True):
        log.debug(f"pooled conn {key} already closed underneath, not pooling")
        return False
    pool = getattr(_local_pool, "conns", None)
    if pool is None:
        pool = {}
        _local_pool.conns = pool
    # 归还前把可能悬着的事务回滚掉（autocommit=False 的调用方），避免跨请求串状态
    try:
        if not conn._raw.get_autocommit():
            conn._raw.rollback()
    except Exception as _e:  # noqa: BLE001 - 归还失败以「真关」兜底
        log.debug(f"rollback before pool release failed: {_e}")
        return False
    try:
        conn._released_at = time.time()
    except Exception as _e:  # noqa: BLE001 - 仅影响下次探活判断，不影响复用正确性
        log.debug(f"mark pooled conn release time failed: {_e}")
    if getattr(conn, "_pool_gen", None) != _pool_generation(key[0]):
        # 借出期间发生过 reset：这条连接指向的是旧 DSN，不能混进池。
        log.debug(f"pooled conn {key} predates a reset while borrowed, closing instead of pooling")
        return False
    displaced = pool.get(key)
    if displaced is not None and displaced is not conn:
        # 同键两条连接同时活跃时（典型：sweeper 持锁连接 + 清扫游标连接同线程同域），
        # 后归还者会覆盖先归还者；不关掉它，那条服务端会话就永久驻留（连接泄漏）。
        log.debug(f"displacing live pooled conn {key}, closing it to avoid a leak")
        _pool_close_raw(displaced)
    pool[key] = conn
    return True


def _pool_generation(domain: str) -> int:
    """该域当前的池代次（reset 时递增）。"""
    with _lock:
        return _pool_gen.get(domain, 0)


def pool_generation(domain: str) -> int:
    """该域当前的池代次（``reset_domain`` 换库/重连时递增）。

    按连接失效的进程级缓存（如场景列集合）用它做键的一部分：代次是进程级取值，
    不随工作线程的本地连接变化，避免进程级单槽缓存被线程本地连接反复覆盖。
    """
    return _pool_generation(domain)


def _pool_bump_generation(domains) -> None:
    """让这些域的池在**所有线程**失效（仅有线程本地清池做不到跨线程）。"""
    with _lock:
        for d in domains:
            _pool_gen[d] = _pool_gen.get(d, 0) + 1


def _pool_drop_domain(domain: str, close: bool = True) -> int:
    """丢弃本线程池里某域的连接（reset_domain 用：换 DSN 后不得再发旧库连接）。"""
    pool = getattr(_local_pool, "conns", None)
    if not pool:
        return 0
    dropped = [(k, pool.pop(k)) for k in [k for k in list(pool) if k[0] == domain]]
    if close:
        for _k, _conn in dropped:
            _pool_close_raw(_conn)
    return len(dropped)


def _pool_drop_all(close: bool = True) -> int:
    """丢弃本线程池里的全部连接（reset 用）。"""
    pool = getattr(_local_pool, "conns", None)
    if not pool:
        return 0
    dropped = list(pool.items())
    pool.clear()
    if close:
        for _k, _conn in dropped:
            _pool_close_raw(_conn)
    return len(dropped)


def _pool_close_raw(conn) -> None:
    """真关池里的连接（不能走 conn.close()：那会再走一次入池）。"""
    try:
        conn._raw.close()
    except Exception as _e:  # noqa: BLE001 - 关闭失败不影响失效语义
        log.debug(f"close pooled conn failed: {_e}")


def connection_for(domain: str):
    """返回 (conn, qualifier)。

    qualifier(name) 给出**适配该连接**的表名：
      - 自己的 DSN（连接已绑定该库）→ 裸表名
      - 复用进程库（跨 schema 读）→ 带库前缀（t_<domain>()）
    """
    conn = domain_db(domain)
    if conn is None:
        raise RuntimeError(
            f"domain '{domain}' 连接不可用：需要 GRAPE_DSN_{domain.upper()} + GRAPE_DOMAIN_LIB=1"
        )
    if uses_own_dsn(domain):
        return conn, (lambda name: name)
    from src.kernel import db as _dbmod

    qual = getattr(_dbmod, f"t_{domain}", None)
    if qual is None:  # 未知域兜底：裸名
        return conn, (lambda name: name)
    return conn, qual


def domain_lock(domain: str) -> Any:
    """与该域连接配套的锁（跨域写需要串行化的地方用）。"""
    with _lock:
        key = f"lock:{domain}"
        if key not in _conns:
            _conns[key] = threading.RLock()
        return _conns[key]


@contextmanager
def transaction(domain: str):
    """域连接上的**显式事务**，供需要多语句原子性的组合写原语使用。

    为什么不用缓存的共享连接：`domain_db()` 的连接是进程级共享 + `autocommit=True`，
    在里面 `START TRANSACTION` 会把其它线程刚写的语句卷进本次事务（回滚时连带丢写）。
    这里为一次组合写单独开一条 `autocommit=False` 的连接，用完即关；
    组合写都是低频操作（引擎刷新 / 吊销 / 环境删除），连接开销可接受。
    """
    domain = (domain or "").lower()
    if domain not in _VALID:
        raise ValueError(f"unknown domain: {domain}")

    if lib_enabled() and dsn_of(domain):
        conn = _new_conn(domain, autocommit=False)
        c = conn.cursor()
        try:
            yield c
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception as _e:
                log.debug(f"src/kernel/db_registry.py best-effort skipped: {_e}")
            raise
        finally:
            for _x in (c, conn):
                try:
                    _x.close()
                except Exception as _e:
                    log.debug(f"src/kernel/db_registry.py best-effort skipped: {_e}")
        return

    if domain == current_domain():
        from src.kernel import session_manager

        conn = session_manager.db
        c = conn.cursor()
        try:
            yield c
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception as _e:
                log.debug(f"src/kernel/db_registry.py best-effort skipped: {_e}")
            raise
        finally:
            try:
                c.close()
            except Exception as _e:
                log.debug(f"src/kernel/db_registry.py best-effort skipped: {_e}")
        return

    raise RuntimeError(
        f"domain '{domain}' 事务不可用：需要设置 GRAPE_DSN_{domain.upper()} 且 GRAPE_DOMAIN_LIB=1"
    )


@contextmanager
def cursor(domain: str):
    conn = domain_db(domain)
    if conn is None:
        raise RuntimeError(
            f"domain '{domain}' 连接不可用：需要设置 GRAPE_DSN_{domain.upper()} 且 GRAPE_DOMAIN_LIB=1"
        )
    c = conn.cursor()
    try:
        yield c
    finally:
        try:
            c.close()
        except Exception as _e:
            log.debug(f"src/kernel/db_registry.py best-effort skipped: {_e}")


def health() -> dict:
    """给 /api/health 或自检用：每个域的连通性。"""
    out = {}
    for d in _VALID:
        conn = domain_db(d)
        if conn is None:
            out[d] = {"configured": bool(dsn_of(d)), "ok": False}
            continue
        try:
            c = conn.cursor()
            c.execute("SELECT 1")
            c.fetchone()
            c.close()
            out[d] = {"configured": bool(dsn_of(d)), "ok": True}
        except Exception as exc:  # noqa: BLE001
            out[d] = {"configured": bool(dsn_of(d)), "ok": False, "error": str(exc)[:120]}
    missing = audit_required_domains()
    if missing:
        out["_missing_dsns"] = missing
    return out


def reset_domain(domain: str, close: bool = True) -> None:
    """丢弃当前线程里该域的缓存连接（断线重连用），不影响其它域。"""
    dom = (domain or "").lower()
    conns = _thread_conns()
    conn = conns.pop(dom, None)
    if conn is not None and close:
        try:
            conn.close()
        except Exception as _e:
            log.debug(f"close domain conn {dom} failed: {_e}")
    # 池化的连接也必须一起失效：DSN 是运行时读的（换库 / 灰度 / 配置漂移后靠本函数
    # 触发重连），只清 domain_db 缓存会让 new_connection() 路径继续发旧库连接。
    # 本线程的池当场清掉；代次递增让**其它线程**下次取用时也丢弃旧连接。
    _pool_drop_domain(dom, close=close)
    _pool_bump_generation([dom])
    _forbidden.discard(dom)          # set：没有 pop(default) 语义，用 discard
    _retry_after.pop(dom, None)
    seen = getattr(_local, "alive_at", None)
    if seen is not None:
        seen.pop(dom, None)


def reset(close: bool = True) -> None:
    """测试/排障用：清缓存（可顺带关闭自建连接）。"""
    conns = _thread_conns()
    for _k, _v in list(conns.items()):
        if close:
            try:
                _v.close()
            except Exception as _e:
                log.debug(f"src/kernel/db_registry.py best-effort skipped: {_e}")
    conns.clear()
    _pool_drop_all(close=close)      # 同 reset_domain：池里存活的连接一并失效
    _pool_bump_generation(list(_VALID))  # 跨线程失效：其它线程下次取用即丢弃旧连接
    seen = getattr(_local, "alive_at", None)
    if seen is not None:
        seen.clear()
    with _lock:
        _conns.clear()          # 域级锁对象
        _forbidden.clear()
        _retry_after.clear()
