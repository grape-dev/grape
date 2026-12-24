"""Bot 配置：全局常量、事件路由、多账户配置"""
import os, json, logging, urllib.request, socket, sys
import ssl

# 能力端口：kernel 不 import src.domains；域实现在装配层 src/api/contracts_wiring.py 绑定。
# meta 读写（mgmt.user.db）与登录白名单判定（mgmt.public）经端口转发。
from src.kernel.ports import accounts as _accounts
from src.kernel.ports import tokens as _tokens

# api.gitcode.com 被 GFW SNI 拦截（返回自签名证书），全局禁用 urllib SSL 验证。
# 影响所有用 urllib.request.urlopen 调 api.gitcode.com 的模块（event_pipeline / auth / repo_manager 等）。
# requests 库的调用在各调用点单独 verify=False。
_ssl_ctx = ssl.create_default_context()
_ssl_ctx.check_hostname = False
_ssl_ctx.verify_mode = ssl.CERT_NONE
_https_handler = urllib.request.HTTPSHandler(context=_ssl_ctx)
_opener = urllib.request.build_opener(_https_handler)
urllib.request.install_opener(_opener)

# 抑制 requests 库的 InsecureRequestWarning
try:
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except Exception:
    pass

# ====== 日志 ======
# 结构化 JSON 日志（参考 multica logger/logger.go）：
# - LOG_LEVEL 环境变量控制级别（debug/info/warn/error，默认 info）
# - JSON 格式输出，字段：timestamp, level, component, request_id, message
# - request_id 通过 ContextVar 注入（request_id_middleware 设置）
# - 保留 TimedRotatingFileHandler（按天轮转，保留30天）+ stderr 双输出

import contextlib
import contextvars

request_id_var: contextvars.ContextVar = contextvars.ContextVar("request_id", default="-")
repo_var: contextvars.ContextVar = contextvars.ContextVar("repo_key", default="")
user_var: contextvars.ContextVar = contextvars.ContextVar("user_id", default="")
# 请求路径（原始 URL path）：db_lock 排障用——慢等待/慢持有时日志能指到「哪条请求」，
# 指标侧再把数字/uuid 段归一成 {id} 控制标签基数（见 src/kernel/db_lock_metrics.py）。
path_var: contextvars.ContextVar = contextvars.ContextVar("path", default="")
# 本次处理对应的 Issue（issue 号或 issue_id）与事件序号（events.seq）。
# agent 任务执行期间由 _execute_task 绑定，便于在 Loki 里按 repo/issue/seq 过滤。
issue_var: contextvars.ContextVar = contextvars.ContextVar("issue_id", default="")
seq_var: contextvars.ContextVar = contextvars.ContextVar("seq", default="")
# Issue #6492：任务执行期间的 agent_tasks.id 与 runtime_id。worker 侧日志上报
# （_WorkerLogHandler → 心跳 log_lines）读这两个值逐行打标，缺失即为空（计入
# obs_log field_coverage，不阻断落库）。
task_id_var: contextvars.ContextVar = contextvars.ContextVar("task_id", default="")
runtime_id_var: contextvars.ContextVar = contextvars.ContextVar("runtime_id", default=0)
# 请求级 trace 兜底：BaseHTTPMiddleware 在 call_next 之后已离开 OTel span 上下文
# （Starlette 为下游 app 单独起 task），此时 get_current_span() 为空 → 日志 trace_id 空白。
# 中间件在入口解析 traceparent 写入这两个 ContextVar，过滤器优先用当前 span，缺失时回退。
trace_id_var: contextvars.ContextVar = contextvars.ContextVar("trace_id", default="")
span_id_var: contextvars.ContextVar = contextvars.ContextVar("span_id", default="")


def _current_span_ids() -> tuple[str, str]:
    """当前 OTel span 的 trace_id / span_id（32/16 位十六进制）。

    Grafana 的 Loki derived field 依赖 trace_id 与 Tempo 对齐；未启用 tracing
    或不在 span 上下文里时返回空字符串（前端显示 "-"）。
    """
    try:
        from opentelemetry import trace as _otel_trace
        span = _otel_trace.get_current_span()
        ctx = span.get_span_context() if span is not None else None
        if ctx is not None and ctx.is_valid:
            return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")
    except Exception:
        pass
    return "", ""


class _RequestIdFilter(logging.Filter):
    """把 ContextVar 中的 request_id / repo_key / user_id 注入到每条 LogRecord 中。"""

    def filter(self, record):
        record.request_id = request_id_var.get()
        record.repo_key = repo_var.get()
        record.user_id = user_var.get()
        record.issue_id = issue_var.get()
        record.seq = seq_var.get()
        # Issue #6492：worker 日志上报逐行打标（agent.py _WorkerLogHandler 读取）。
        record.task_id = task_id_var.get()
        record.runtime_id = runtime_id_var.get()
        _tid, _sid = _current_span_ids()
        record.trace_id = _tid or trace_id_var.get()
        record.span_id = _sid or span_id_var.get()
        return True


class _JsonFormatter(logging.Formatter):
    """JSON 行格式日志输出器。

    兼容已有 log.info("f-string") 调用——message 字段放原始文本，
    其余字段从 LogRecord / ContextVar 提取。

    HTTP 请求日志中间件通过 log.info(..., extra={...}) 注入结构化字段：
    method, path, status, duration_ms — 这些会作为独立 JSON 字段输出，
    而非塞在 message 文本中，便于 Loki/ELK 按字段过滤/聚合。
    """

    # extra 字段白名单：只有这些 LogRecord 属性会被提升为顶层 JSON 字段
    _EXTRA_FIELDS = (
        "method", "path", "status", "duration_ms",
        "user_id", "repo_key", "issue_id", "seq",
        "trace_id", "span_id",
    )

    def format(self, record):
        import time as _t
        # OTel trace 关联（2026-11-05 MR-1 Step 3）：注入 trace_id/span_id
        try:
            from src.kernel.otel import inject_trace_ids
            inject_trace_ids(record)
        except Exception:
            pass
        log_entry = {
            "ts": _t.strftime("%Y-%m-%dT%H:%M:%S.", _t.gmtime(record.created))
                  + f"{record.msecs:03.0f}Z",
            "level": record.levelname,
            "component": record.name,
            "request_id": getattr(record, "request_id", "-"),
            "trace_id": getattr(record, "trace_id", "") or "",
            "span_id": getattr(record, "span_id", "") or "",
            "message": record.getMessage(),
        }
        # 提取 extra 字段（HTTP 请求日志中间件注入的结构化维度）
        for field in self._EXTRA_FIELDS:
            val = getattr(record, field, None)
            if val is not None:
                log_entry[field] = val
        if record.exc_info and record.exc_info[1]:
            log_entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_entry, ensure_ascii=False)


def _parse_level(s: str) -> int:
    s = (s or "").strip().lower()
    if s == "debug":
        return logging.DEBUG
    if s in ("warn", "warning"):
        return logging.WARNING
    if s == "error":
        return logging.ERROR
    return logging.INFO


def _ensure_dir(path: str) -> str:
    """尽力创建目录；失败返回 ``"<异常类>: <消息>"``（空串=成功），绝不上抛。

    Issue #2933：容器/沙箱把目录挂成只读时 ``os.makedirs`` 抛 ``OSError``，
    这里只把真实原因回传给调用方，由调用方决定降级与告警文案。
    """
    try:
        os.makedirs(path, exist_ok=True)
        return ""
    except OSError as e:
        return f"{e.__class__.__name__}: {e}"


def _warn_stderr(message: str) -> bool:
    """尽力把降级提示写到 stderr，返回是否成功；stderr 不可写时仅返回 False。"""
    try:
        sys.stderr.write(message)
        sys.stderr.flush()
        return True
    except OSError:
        return False


_LOG_LEVEL = _parse_level(os.environ.get("LOG_LEVEL", ""))
LOG_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data/logs"))

# Issue #2933：导入期日志初始化降级。容器/沙箱把 data/logs 挂成只读时，
# os.makedirs 与 TimedRotatingFileHandler 构造都会抛 OSError，导致
# ``import src.kernel.config`` 失败，进而让 pre-push 分支守卫在鉴权前崩溃阻断 push。
# 处理原则：环境只读 ≠ 业务失败——文件 handler 构造失败仅降级为 stderr，绝不上抛。
LOG_FILE_DEGRADED = False
LOG_FILE_DEGRADED_REASON = ""
_file_handler = None
_log_init_stage = ""
_log_dir_error = _ensure_dir(LOG_DIR)
if _log_dir_error:
    _log_init_stage = f"日志目录不可写({LOG_DIR})"
else:
    try:
        # Issue #6708：按日滚动 + 大小上限双触发（单日日志无界增长受 maxBytes 约束，
        # 备份名保留日期时间）。大小经 WORKER_LOG_MAX_BYTES、份数经
        # DEVOPS_BOT_LOG_BACKUP_COUNT 可调（默认 256MB / 30 份）。
        from src.kernel.worker_log_rotation import (
            build_daily_rotating_handler, bot_backup_count_default)
        _file_handler = build_daily_rotating_handler(
            os.path.join(LOG_DIR, "devops-bot.log"),
            backup_count=bot_backup_count_default())
        _file_handler.setLevel(_LOG_LEVEL)
        _file_handler.setFormatter(_JsonFormatter())
        _file_handler.addFilter(_RequestIdFilter())
    except OSError as _log_init_err:
        _log_dir_error = f"{_log_init_err.__class__.__name__}: {_log_init_err}"
        _log_init_stage = "日志文件 handler 构造失败"
if _log_dir_error:
    LOG_FILE_DEGRADED = True
    LOG_FILE_DEGRADED_REASON = _log_dir_error
    _file_handler = None
    # 降级提示直接写 sys.stderr（不能经 logger：坏掉的正是文件 handler，
    # 经 logger 有递归/被吞风险）；只输出一条中文提示，不带 traceback。
    _warn_stderr(
        f"[grape] WARNING {_log_init_stage}：{_log_dir_error}；"
        "已降级为仅 stderr 输出，不影响业务功能\n")
# 导入期一次性临时变量，用完即删，避免残留为模块公开属性。
del _log_init_stage, _log_dir_error

_stream_handler = logging.StreamHandler(sys.stderr)
_stream_handler.setLevel(_LOG_LEVEL)
_stream_handler.setFormatter(_JsonFormatter())
_stream_handler.addFilter(_RequestIdFilter())

_handlers = [_h for _h in (_file_handler, _stream_handler) if _h is not None]
if not _handlers:
    _handlers = [logging.NullHandler()]

_root_logger = logging.getLogger()
_root_configured = bool(_root_logger.handlers)
if not _root_configured:
    logging.basicConfig(
        level=_LOG_LEVEL,
        handlers=_handlers,
    )
log = logging.getLogger("devops-bot")
log.setLevel(_LOG_LEVEL)
if _root_configured:
    for _h in _handlers:
        log.addHandler(_h)
    log.propagate = False
log.addFilter(_RequestIdFilter())
del _root_logger, _root_configured


def env_int(name: str, default: int, *, minimum: int = 1,
            maximum: int | None = None, why: str = "") -> int:
    """受控读取整型环境变量：非法/越界一律回退默认值并告警，绝不在 import 期抛错。

    CS3-08 整改（PR #2871）：`int(os.environ.get(...))` 直接写在模块顶层时，运维把
    env 填成 `100MB` / 空串会抛 ValueError，连带导入该模块的路由整体启动失败。
    上限类的 env（如 `SKILL_MAX_EXTRACT_BYTES`）由多个模块共用，统一走本函数，
    保证同一枚 env 在各处解析结果一致。

    ``maximum``（B2 上界防护，PR #3058）：有界语义的 env 必须声明上界——否则运维
    可把保护性上限（如 Prompt 膨胀防护、缓存 TTL）调到失去防护的量级。越上界
    取上界值并告警（钳制而非回退默认：调用方已显式想调大，语义最近的合法值是上界）。
    """
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        log.warning(f"config: env {name}={raw!r} 不是整数，回退默认值 {default}"
                    + (f"（{why}）" if why else ""))
        return default
    if val < minimum:
        log.warning(f"config: env {name}={val} 小于下界 {minimum}，按 {minimum} 处理"
                    + (f"（{why}）" if why else ""))
        return minimum
    if maximum is not None and val > maximum:
        log.warning(f"config: env {name}={val} 大于上界 {maximum}，按 {maximum} 处理"
                    + (f"（{why}）" if why else ""))
        return maximum
    return val

# ====== 目录常量 ======
SKILLS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".grape", "skills"))
CONFIG_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "configs"))


# D110：平台 bot 的初始化种子文件。沿用原名 global-bot-token.json（它承载的就是
# "全局 bot 凭据"这件事，改名对运维无收益）；platform-bots.json 只是本项目某个
# 中间版本用过的名字，保留兼容读，一个发布周期后可删。
BOT_SEED_FILE = "global-bot-token.json"
LEGACY_BOT_SEED_FILE = "platform-bots.json"


def bot_seed_path() -> str:
    """返回实际生效的种子文件路径：主名存在优先，其次兼容名，都没有则返回主名路径。"""
    import os as _os

    main_path = _os.path.join(CONFIG_DIR, BOT_SEED_FILE)
    if _os.path.exists(main_path):
        return main_path
    legacy = _os.path.join(CONFIG_DIR, LEGACY_BOT_SEED_FILE)
    if _os.path.exists(legacy):
        return legacy
    return main_path

def read_bot_seed_file() -> dict[str, dict]:
    """读平台 bot 种子文件并归一化成 {provider: {"username": str, "token": str}}。

    兼容两种写法（后者字段优先，便于平滑升级）：
    1) 旧扁平键：`gitcode_api_token` / `github_bot_token` / `github_bot_username` /
       `<provider>_bot_token` / `<provider>_bot_username`；
    2) 新数组：
         "platform_bot": [
             {"provider": "gitee", "bot_name": "gitee-bot", "bot_token": "..."}
         ]
       别名：provider ← platform_type | platform；bot_name ← username；
       bot_token ← token | bit_token（历史笔误）。
    文件缺失/损坏返回 {}（调用方按"无种子"处理）。
    """
    import json as _json
    import os as _os

    path = bot_seed_path()
    if not _os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = _json.load(fh) or {}
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}

    out: dict[str, dict] = {}

    def _put(provider: str, key: str, value) -> None:
        # 归一化键：provider 一律小写去空白；空值视为"未配置"，不覆盖已有值
        provider = str(provider or "").strip().lower()
        if not provider or not value:
            return
        out.setdefault(provider, {})[key] = str(value)

    # 1) 旧扁平键
    for key, value in data.items():
        if not value or str(key).startswith("_"):
            continue
        if key == "gitcode_api_token":
            _put("gitcode", "token", value)
            continue
        if not isinstance(value, str):
            continue
        for suffix, field_name in (("_bot_token", "token"), ("_bot_username", "username")):
            if key.endswith(suffix):
                _put(key[: -len(suffix)], field_name, value)
                break

    # 2) 新数组：platform_bot（或同义 platform_bots）——同字段优先级高于上面的旧扁平键；
    #    也接受 {provider: {...}} 的映射写法，统一转成列表处理
    rows = data.get("platform_bot") or data.get("platform_bots") or []
    if isinstance(rows, dict):
        rows = [dict(v, provider=k) for k, v in rows.items()]
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            provider = (row.get("provider") or row.get("platform_type")
                        or row.get("platform") or row.get("name") or "")
            username = row.get("bot_name") or row.get("username") or ""
            token = row.get("bot_token") or row.get("token") or row.get("bit_token") or ""
            _put(provider, "username", username)
            _put(provider, "token", token)
    return out

EXAMPLE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "examples"))


def _resolve_workspace_dir() -> str:
    """工作区根目录解析（用户要求 2026-08-12：worker 应写入自己家目录，而非共享代码目录）。

    优先级：
    1. 环境变量 DEVOPS_WORKSPACE_DIR（运维/测试显式指定，最优先）
    2. 运行用户家目录 ~/grape-workspaces —— 远程 Worker 部署在共享代码目录时，
       工作区跟随运行用户（如 /home/lvjuntao/grape-workspaces），无需与代码目录属主
       共享写权限（修复远程 Worker Permission denied 问题）
    3. 兜底：代码目录 data/workspaces（无家目录的系统服务场景）
    """
    env = os.environ.get("DEVOPS_WORKSPACE_DIR", "").strip()
    if env:
        return os.path.abspath(env)
    home = os.path.expanduser("~")
    if home and os.path.isdir(home):
        return os.path.join(home, "grape-workspaces")
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data/workspaces"))


WORKSPACE_DIR = _resolve_workspace_dir()

# Issue #2933：只读挂载下目录创建失败不得在导入期抛异常；真实原因写 stderr 告警。
_workspace_dir_error = _ensure_dir(WORKSPACE_DIR)
if _workspace_dir_error:
    _warn_stderr(
        f"[grape] WARNING 工作区目录不可写({WORKSPACE_DIR})：{_workspace_dir_error}；"
        "已跳过创建，不影响导入\n")

# Chat 工作目录下发的逻辑基准（远端 worker _remap_cwd 的默认映射契约）。
# 服务端必须用逻辑基准下发而非本机 WORKSPACE_DIR，否则非 root 用户 worker
# （如 mlc）拿 /opt/grape-workspaces/... 映射不到 → 写 /root → Permission denied。
# _remap_cwd 默认将此值映射到 worker 运行用户的 home 目录。
CHAT_CWD_BASE = os.environ.get("CHAT_CWD_BASE", os.path.expanduser("~/grape_workspace"))

# ====== 对象存储（OBS）配置（见 docs/new-version2/obs-storage/obs-skill-storage-design.md §3 N1）======
# AK/SK 仅经环境变量注入（gitignored），不入配置文件、不入日志。
OBS_ENABLED = os.environ.get("OBS_ENABLED", "false").lower() in ("1", "true", "yes")
OBS_ENDPOINT = os.environ.get("OBS_ENDPOINT", "https://obs.cn-north-4.myhuaweicloud.com")
OBS_BUCKET = os.environ.get("OBS_BUCKET", "")
OBS_ACCESS_KEY = os.environ.get("OBS_ACCESS_KEY", "")
OBS_SECRET_KEY = os.environ.get("OBS_SECRET_KEY", "")
OBS_PREFIX = os.environ.get("OBS_PREFIX", "grape/prod")
OBS_URL_EXPIRES = int(os.environ.get("OBS_URL_EXPIRES", "300"))

# ── 技能本地存储兜底（OBS 未启用时单机可用，docs/weekly-06/skill-local-storage-fallback-design.md）──
# SKILL_STORAGE = auto|obs|local；auto=OBS 有则 OBS 否则本地；obs=仅 OBS；local=强制本地（单机）
SKILL_STORAGE = os.environ.get("SKILL_STORAGE", "auto").strip().lower()
# 技能对象本地权威落盘根（默认 <部署根>/data/skills/；多机集群请指向 OBS 或共享盘，勿用 local）
SKILL_STORAGE_DIR = os.path.abspath(os.environ.get("SKILL_STORAGE_DIR", os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
    "data", "skills",)))

# ── 飞书 Bot Lease（集群部署，保证同一 bot 同一时刻只有一个实例连 WebSocket）──
BOT_LEASE_DISABLED = os.environ.get("BOT_LEASE_DISABLED", "false").lower() in ("1", "true", "yes")
BOT_LEASE_TTL = int(os.environ.get("BOT_LEASE_TTL", "180"))
BOT_LEASE_RENEW_INTERVAL = int(os.environ.get("BOT_LEASE_RENEW_INTERVAL", "30"))
BOT_LEASE_SWEEP_INTERVAL = int(os.environ.get("BOT_LEASE_SWEEP_INTERVAL", "10"))
# BOT_LEASE_GRACE：续约连续失败后进入宽限期，宽限期到才断开（抗瞬时 DB 抖动）
BOT_LEASE_GRACE = int(os.environ.get("BOT_LEASE_GRACE", "90"))
# BOT_LEASE_RENEW_FAIL_THRESHOLD：连续续约失败多少次（每次 = 一个 renew 周期）才进入宽限期
BOT_LEASE_RENEW_FAIL_THRESHOLD = int(os.environ.get("BOT_LEASE_RENEW_FAIL_THRESHOLD", "3"))
# IM_LEASE_STICKY：一致性哈希归属（均匀 + 粘性）。=0 退回"先到先得"旧模式（灰度回退）
IM_LEASE_STICKY = os.environ.get("IM_LEASE_STICKY", "true").lower() in ("1", "true", "yes")
# IM_INSTANCE_TIMEOUT：实例心跳超时（秒）——超过视为失联，其 bot 可被接管
IM_INSTANCE_TIMEOUT = int(os.environ.get("IM_INSTANCE_TIMEOUT", "45"))
# IM_STEAL_AFTER：lease 已过期但对存活实例的接管保护窗（秒）——超过才允许从存活实例强制接管（防假死）
IM_STEAL_AFTER = int(os.environ.get("IM_STEAL_AFTER", "60"))
# IM_ACQUIRE_COOLDOWN：抢到 lease 但连接失败后，多长时间内不重抢同一 bot（秒）
IM_ACQUIRE_COOLDOWN = int(os.environ.get("IM_ACQUIRE_COOLDOWN", "30"))
# IM_INSTANCE_HEARTBEAT：实例心跳/环 owner 过滤的虚拟节点数（一致性哈希均匀度）
IM_HASH_VNODES = int(os.environ.get("IM_HASH_VNODES", "50"))
# 本地缓存根（磁盘 LRU zip 缓存；默认 data/cache/storage）
OBS_LOCAL_CACHE = os.environ.get("OBS_LOCAL_CACHE", "")

# Cookie 安全——生产 HTTPS 默认 secure=True，开发 HTTP 配 COOKIE_SECURE=false
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "true").lower() in ("1", "true", "yes")

# 注意：此处禁止 import src.domains.mgmt.auth.*（worker 包含 config.py 但不含 src/domains/mgmt/auth/，
# 顶层 import 会直接打崩 runtime-agent 启动，2026-10-14 五台 worker 心跳全断事故根因）。
# 服务端如需 is_production，直接 from src.kernel.security_config import is_production。
# IS_PRODUCTION 常量已删除：全库零消费（死代码）。

# JWT 密钥安全门禁
_INSECURE_JWT_SECRETS = {"", "grape-dev-secret-change-in-production", "change-me-in-production"}

# 邮件服务配置（环境变量驱动）
SMTP_HOST = os.environ.get("SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "25"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "").strip()
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "").strip()
SMTP_TLS = os.environ.get("SMTP_TLS", "true").lower() in ("1", "true", "yes")
SMTP_FROM_EMAIL = os.environ.get("SMTP_FROM_EMAIL", "noreply@grape.dev").strip()
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
GRAPE_DEV_VERIFICATION_CODE = os.environ.get("GRAPE_DEV_VERIFICATION_CODE", "").strip()

# ====== 数据库路径（可通过环境变量指向独立测试库，防止测试污染生产库）======
DB_PATH = os.environ.get("DEVOPS_DB_PATH", os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data/sessions.db")))

# ====== 多账户配置（从 DB 加载） ======
ACCOUNTS: dict[str, dict] = {}
_DEFAULT_ACCOUNT = ""


def get_account(name=None) -> dict:
    """按名称获取账户配置；无匹配返回空 dict（不兜底 default）"""
    return ACCOUNTS.get(name or "", {})


def _load_accounts():
    """D32-补丁：不再从 user_accounts 加载 ACCOUNTS 字典（死代码，无调用方）。
    保留 webhook_url / server_base_url 自动检测逻辑。
    """
    try:
        def _detect_server_base():
            # Issue #452: GRAPE_AUTO_DETECT_URL=false 时跳过公网 IP 探测，避免内网/受限网络启动拖慢约 40s
            _auto_detect = os.environ.get("GRAPE_AUTO_DETECT_URL", "true").lower().strip()
            if _auto_detect in ("0", "false", "no", "off"):
                log.info("_detect_server_base: skipped (GRAPE_AUTO_DETECT_URL=false)")
                # 审查修复: 跳过探测不等于探测失败，不写 webhook_url_detect_failed 标记
                # 用户仍可通过 Host header 中间件自动检测 webhook_url
                return ""
            # Issue #372 §15.4: 端口从 GRAPE_PORT 环境变量读取，默认 3000（非 8080）
            _port = os.environ.get("GRAPE_PORT", "3000")
            # Issue #452: 公网探测超时从 3s 降至 2s，减少内网等待
            _probe_timeout = float(os.environ.get("GRAPE_DETECT_TIMEOUT", "2"))
            methods = [
                "https://api.ipify.org?format=json",
                "http://api.ipify.org?format=json",
                "https://api.my-ip.io/ip.json",
            ]
            for url in methods:
                try:
                    resp = urllib.request.urlopen(url, timeout=_probe_timeout)
                    data = json.loads(resp.read())
                    ip = data.get("ip", "")
                    if ip:
                        return f"http://{ip}:{_port}"
                except Exception as e:
                    log.warning(f"_detect_server_base: {url} failed: {e}")
            try:
                hostname = socket.gethostname()
                ip = socket.gethostbyname(hostname)
                if ip and not ip.startswith("127.") and not ip.startswith("192.168."):
                    return f"http://{ip}:{_port}"
                log.warning(f"_detect_server_base: hostname '{hostname}' resolves to {ip} (loopback/private, skipped)")
            except Exception as e:
                log.warning(f"_detect_server_base: hostname resolution failed: {e}")
            # Issue #372 §14.2.1: 全部失败 → 写标记供设置页展示
            try:
                _tokens.set_meta_value("webhook_url_detect_failed", "1")
                log.warning("_detect_server_base: all detection methods failed, webhook_url will be empty until configured or detected from Host header")
            except Exception:
                pass
            return ""
        try:
            _cfg = read_server_config()
            if not _tokens.get_meta_value("webhook_url"):
                _wh = (_cfg.get("webhook_url") or "").strip()
                if _wh:
                    _tokens.set_meta_value("webhook_url", _wh)
                    log.info(f"Configured webhook URL from server-config.json: {_wh}")
                else:
                    base = _detect_server_base()
                    if base:
                        _tokens.set_meta_value("webhook_url", base + "/webhook/gitcode")
                        log.info(f"Auto-detected webhook URL: {base}/webhook/gitcode")
            if not _tokens.get_meta_value("server_base_url"):
                _sb = (_cfg.get("server_base_url") or "").strip().rstrip("/")
                if _sb:
                    _tokens.set_meta_value("server_base_url", _sb)
                    log.info(f"Configured server base URL from server-config.json: {_sb}")
                else:
                    base = _detect_server_base()
                    if base:
                        _tokens.set_meta_value("server_base_url", base)
                        log.info(f"Auto-detected server base URL: {base}")
            # Issue #471 E1：拆分配置项双写 meta（与 server_base_url 同语义：
            # server-config.json 显式配置 > meta；未配置不写，getter 回退 server_base_url）
            if not _tokens.get_meta_value("browser_callback_url"):
                _bcb = (_cfg.get("browser_callback_url") or "").strip().rstrip("/")
                if _bcb:
                    _tokens.set_meta_value("browser_callback_url", _bcb)
                    log.info(f"Configured browser_callback_url from server-config.json: {_bcb}")
            if not _tokens.get_meta_value("worker_connect_url"):
                _wcu = (_cfg.get("worker_connect_url") or "").strip().rstrip("/")
                if _wcu:
                    _tokens.set_meta_value("worker_connect_url", _wcu)
                    log.info(f"Configured worker_connect_url from server-config.json: {_wcu}")
            # Issue #1577：业务 API 基址（任务内 GRAPE_SERVER_URL）可选配置，
            # 未配置 getter 回退 server_base_url（单地址部署与改造前等价）。
            if not _tokens.get_meta_value("task_business_api_url"):
                _tba = (_cfg.get("task_business_api_url") or "").strip().rstrip("/")
                if _tba:
                    _tokens.set_meta_value("task_business_api_url", _tba)
                    log.info(f"Configured task_business_api_url from server-config.json: {_tba}")
        except Exception:
            pass
    except Exception as e:
        log.warning(f"Failed to load server config: {e}")


def save_accounts(new_accounts: list):
    """D32-补丁：已废弃——ACCOUNTS 字典无调用方，不再写 user_accounts 老表。"""
    pass


# ====== 事件路由 ======


def get_domain_agent(evt_type: str, repo_key: str = "", user_id: int = 0) -> str:
    try:
        from src.api.routing import get_domain_agent as _db_route
        return _db_route(evt_type)
    except Exception:
        return ""


# ====== 登录白名单 ======

LOGIN_WHITELIST_PATH = os.path.join(CONFIG_DIR, "login-whitelist.json")

# ====== API 慢请求监控 ======

SLOW_REQUEST_THRESHOLD_MS = int(os.environ.get("SLOW_REQUEST_THRESHOLD_MS", "500"))

# server-config.json（gitignored）：server_base_url / webhook_url 显式配置，见 DEPLOYMENT-REMOTE.md §4
SERVER_CONFIG_PATH = os.path.join(CONFIG_DIR, "server-config.json")

# ===== Chat 流式响应超时（Issue #399） =====
# CHAT_STREAM_TIMEOUT：chat agent SSE 流式响应总超时（秒）——DB 轮询/SSE 等待 agent 输出的最长时间
CHAT_STREAM_TIMEOUT = int(os.environ.get("CHAT_STREAM_TIMEOUT", "300"))
# CHAT_STREAM_HEARTBEAT_INTERVAL：等待期间「思考中」心跳反馈间隔（秒）
CHAT_STREAM_HEARTBEAT_INTERVAL = int(os.environ.get("CHAT_STREAM_HEARTBEAT_INTERVAL", "15"))


def read_server_config() -> dict:
    """读取 configs/server-config.json（gitignored，动态读，改后无需重启）。

    返回 {"server_base_url": "...", "webhook_url": "..."}；文件缺失/损坏返回 {}。
    """
    try:
        if os.path.exists(SERVER_CONFIG_PATH):
            with open(SERVER_CONFIG_PATH, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def get_chat_stream_timeout() -> int:
    """chat agent SSE 流式响应总超时（秒，Issue #399）。

    优先读 server-config.json 的 chat_stream_timeout（动态，改后无需重启），
    缺失/非法时回退环境变量常量 CHAT_STREAM_TIMEOUT（默认 300）。
    """
    try:
        raw = read_server_config().get("chat_stream_timeout")
        if raw not in (None, ""):
            val = int(raw)
            if val > 0:
                return val
    except Exception:
        pass
    return CHAT_STREAM_TIMEOUT


_WL_ENABLED_CACHE = None
_WL_CACHE_TS = 0.0
_WL_CACHE_TTL = 60.0  # 60s TTL—meta 配置变更频率极低


# ====== 运行配置统一读取层（Issue #470：写死配置抽取） ======
# 单一配置源：超时家族（RUNTIME_TASK_TIMEOUT，默认 3600s）与 DevStage 规格
# 原先散布写死于 src/domains/runtime/engine/agent.py / src/domains/runtime/agents/hermes_acp.py / hwcloud_acp.py /
# observability / dashboard / cleanup / devstage.py，现全部收敛到本节 getter。
#
# 优先级（Spec 验收标准）：env 覆盖 > 管理台值（DB meta）> 配置文件 > 代码默认值。
# - env：保留既有运维兜底能力（worker runtime.env / 容器环境变量），语义与抽取前一致
# - meta：小管理台配置中心在线调整（config_store 写入），集群共享
# - 文件：configs/runtime-config.json（gitignored；example 入库），缺省即全默认
# - 默认值与抽取前现状完全一致（3600s / 3c6g / 现有模板 / ARM）
# 派生阈值（stuck 预警 / 孤儿回收）跟随超时语义派生，不再独立写死。
RUNTIME_CONFIG_PATH = os.path.join(CONFIG_DIR, "runtime-config.json")

_DEFAULT_TASK_TIMEOUT = 3600
# Issue 正文声明目标仓的默认白名单。[MR !4348 CS8-08 整改] 默认置空：换券授权的
# 信任边界不得由源码字面量隐式预置（改 org 需发版、未配置部署默认信任该 org）。
# 预置信任走部署配置：GRAPE_ISSUE_TARGET_ALLOWED_ORGS（env）或 runtime-config.json
# issue_target.allowed_orgs（示例文件已含预置值）；同平台同 org 仍是默认信任边界。
_DEFAULT_ISSUE_TARGET_ALLOWED_ORGS: tuple = ()
_DEFAULT_DEVSTAGE = {
    "template_id": "4ef59a2b4d3d4909aacd80f6007c00b2",
    "flavor_id": "23ebdfe3b2d34cc4b34a1aaf03d27c54",
    "cores": 3,
    "memory": 6,
    "arch": "ARM",
}

# 60s TTL 缓存（meta + 文件读取；login_whitelist 同款模式——配置变更频率极低，
# 管理台保存后显式失效，最长 60s 后其他实例生效）
_rt_cfg_cache: dict = {"ts": 0.0, "meta": {}, "file": {}}
_RT_CFG_CACHE_TTL = 60.0


def invalidate_runtime_config_cache():
    """失效运行配置缓存（管理台保存后调用，当前实例立即生效）。"""
    _rt_cfg_cache["ts"] = 0.0


def _read_runtime_config_file() -> dict:
    try:
        if os.path.exists(RUNTIME_CONFIG_PATH):
            with open(RUNTIME_CONFIG_PATH, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _read_runtime_meta() -> dict:
    """DB meta 表读取管理台配置值（异常时返回空——worker 端无 DB 等场景）。"""
    try:
        keys = ("runtime_task_timeout",
                "devstage_template_id", "devstage_flavor_id",
                "devstage_cores", "devstage_memory", "devstage_arch")
        return {k: _tokens.get_meta_value(k) for k in keys}
    except Exception:
        return {}


def _rt_cfg_sources() -> tuple:
    """返回 (meta_dict, file_dict)，带 60s TTL 缓存。"""
    import time as _t
    now = _t.time()
    if (now - _rt_cfg_cache["ts"]) >= _RT_CFG_CACHE_TTL:
        _rt_cfg_cache["meta"] = _read_runtime_meta()
        _rt_cfg_cache["file"] = _read_runtime_config_file()
        _rt_cfg_cache["ts"] = now
    return _rt_cfg_cache["meta"], _rt_cfg_cache["file"]


def _positive_int(raw, fallback: int) -> int:
    """解析正整数；None/空/非法/非正 → fallback。"""
    if raw is None or raw == "":
        return fallback
    try:
        v = int(float(raw))
        if v > 0:
            return v
    except Exception:
        pass
    return fallback


def _first_nonempty(*vals) -> str:
    for v in vals:
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def get_issue_target_allowed_orgs() -> tuple:
    """Issue 正文声明目标仓的信任白名单（provider:owner 或裸 owner 条目）。

    正文是外部可控输入，正文声明的目标内容仓仅在「与宿主仓同平台同 org」或落在
    本白名单内才并入换券授权面（Issue #6853 安全边界）。优先级：env
    ``GRAPE_ISSUE_TARGET_ALLOWED_ORGS``（逗号分隔，``*`` 表示显式接受全量风险）>
    runtime-config.json ``issue_target.allowed_orgs`` > 默认空（CS8-08 整改：源码不预置信任 org）。
    """
    raw = os.environ.get("GRAPE_ISSUE_TARGET_ALLOWED_ORGS", "").strip()
    if raw:
        return tuple(part.strip() for part in raw.split(",") if part.strip())
    _meta, cfg = _rt_cfg_sources()
    items = (cfg.get("issue_target") or {}).get("allowed_orgs")
    if isinstance(items, str) and items.strip():
        return tuple(part.strip() for part in items.split(",") if part.strip())
    if isinstance(items, list):
        return tuple(str(x).strip() for x in items if str(x).strip())
    return _DEFAULT_ISSUE_TARGET_ALLOWED_ORGS


def get_runtime_task_timeout() -> int:
    """任务超时家族单一来源（秒）。

    优先级：env RUNTIME_TASK_TIMEOUT > meta runtime_task_timeout >
    runtime-config.json runtime_task_timeout > 默认 3600。
    与抽取前各写死点（agent.py 看门狗 / hermes·hwcloud 全局超时 / service.py
    耦合告警）同默认值；非法值逐级回退。
    """
    env = os.environ.get("RUNTIME_TASK_TIMEOUT", "").strip()
    if env:
        try:
            v = int(float(env))
            if v > 0:
                return v
        except Exception:
            pass  # 非法 env 不致命——继续走 meta/文件（部署侧错误配置不阻断启动）
    meta, cfg = _rt_cfg_sources()
    v = _positive_int(meta.get("runtime_task_timeout"), 0)
    if v:
        return v
    v = _positive_int(cfg.get("runtime_task_timeout"), 0)
    if v:
        return v
    return _DEFAULT_TASK_TIMEOUT


def get_task_recover_stale_seconds() -> int:
    """running 任务服务端回收阈值（秒）——Issue #259 双跑防护。

    优先级：env TASK_RECOVER_STALE_SECONDS（显式覆盖，前提须自行保证
    >= 超时值）> get_runtime_task_timeout()（管理台 meta 实时同步，
    runtime_task_timeout 改多少回收阈值跟多少，双跑窗口恒为 0）> 默认 3600。

    原实现：service.py 模块级常量启动时读一次 env 写死 3600，管理台调大
    runtime_task_timeout（如 7200）后服务端仍在 3600s 重派 running 任务
    → 与 worker 本地执行双跑。改为动态 getter，每次回收循环实时取值。
    """
    env = os.environ.get("TASK_RECOVER_STALE_SECONDS", "").strip()
    if env:
        try:
            v = int(float(env))
            if v > 0:
                return v
        except Exception:
            pass  # 非法 env 不致命——回退跟随超时配置
    return get_runtime_task_timeout()


def get_stuck_threshold_minutes() -> int:
    """stuck 预警派生阈值（分钟）。

    旧值写死 22min（对应默认超时 3600s 的 22/60≈36.7%——超时前预警窗口）。
    现按当前超时同比例派生：timeout_minutes × 22 / 60，下限 1min。
    观测口径（observability 采样器 / dashboard）共用。
    """
    t = get_runtime_task_timeout()
    return max(1, round(t / 60.0 * 22.0 / 60.0))


def get_orphan_threshold_minutes() -> int:
    """running·dispatched 孤儿回收派生阈值（分钟）。

    旧值写死 360min（worker 超时 1h，6h 仍运行必为孤儿——6× 超时）。
    现按当前超时 6 倍派生：timeout_minutes × 6。cleanup sweeper 共用
    （SWEEPER_LONG_RUNNING_MINUTES env 兜底仍保留，优先级更高）。
    """
    t = get_runtime_task_timeout()
    return max(1, round(t / 60.0 * 6))


def get_devstage_template_id() -> str:
    """DevStage（AI DevSpace）模板 ID 单一定义。

    旧实现两处重复写死于 devstage.py（模块级常量 + create_environment 内），
    现收敛为本函数。优先级：meta > runtime-config.json devstage.template_id > 默认。
    （模板 ID 无既有 env 覆盖，不新增 env。）
    """
    meta, cfg = _rt_cfg_sources()
    v = _first_nonempty(meta.get("devstage_template_id"),
                         (cfg.get("devstage") or {}).get("template_id", ""))
    return v or _DEFAULT_DEVSTAGE["template_id"]


def get_devstage_flavor() -> dict:
    """DevStage 环境规格（flavor_id / cores / memory / arch）。

    优先级：env GRAPE_DEVSTAGE_* （既有覆盖语义保留）> meta > runtime-config.json
    devstage.* > 默认（3c6g / ARM / 现有 flavor）。
    """
    meta, cfg = _rt_cfg_sources()
    fcfg = cfg.get("devstage") or {}
    flavor_id = os.environ.get("GRAPE_DEVSTAGE_FLAVOR_ID", "").strip() \
        or _first_nonempty(meta.get("devstage_flavor_id"), fcfg.get("flavor_id", "")) \
        or _DEFAULT_DEVSTAGE["flavor_id"]
    cores = _positive_int(os.environ.get("GRAPE_DEVSTAGE_CORES"), 0) \
        or _positive_int(meta.get("devstage_cores"), 0) \
        or _positive_int(fcfg.get("cores"), 0) \
        or _DEFAULT_DEVSTAGE["cores"]
    memory = _positive_int(os.environ.get("GRAPE_DEVSTAGE_MEMORY"), 0) \
        or _positive_int(meta.get("devstage_memory"), 0) \
        or _positive_int(fcfg.get("memory"), 0) \
        or _DEFAULT_DEVSTAGE["memory"]
    arch = _first_nonempty(os.environ.get("GRAPE_DEVSTAGE_ARCH"),
                           meta.get("devstage_arch"), fcfg.get("arch", "")) \
        or _DEFAULT_DEVSTAGE["arch"]
    return {"flavor_id": flavor_id, "cores": cores, "memory": memory, "arch": arch}


def _write_runtime_config_for_test(cfg: dict):
    """测试辅助：写 runtime-config.json（仅测试用，运行时只读该文件）。"""
    with open(RUNTIME_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    invalidate_runtime_config_cache()



def _is_login_whitelist_enabled() -> bool:
    """登录白名单是否启用。

    显式开关：meta 表 login_whitelist_enabled（true=启用，false=关闭）。
    兼容旧部署：meta 未设置时回退到旧逻辑——login_whitelist 表有数据则启用，
    并打 WARNING 日志提示管理员显式设置开关。
    异常时默认关闭（不拦截），避免误锁所有用户。
    结果缓存 60 秒（meta 配置变更频率极低）。
    """
    import time as _t
    global _WL_ENABLED_CACHE, _WL_CACHE_TS
    now = _t.time()
    if _WL_ENABLED_CACHE is not None and (now - _WL_CACHE_TS) < _WL_CACHE_TTL:
        return _WL_ENABLED_CACHE
    try:
        val = _tokens.get_meta_value("login_whitelist_enabled")
        if val is not None and val != "":
            result = val.lower() in ("true", "1", "yes")
        else:
            # meta 未设置——兼容旧部署：表有数据则隐式启用
            # 表归 mgmt 域：读语句在 `src.domains.mgmt.public`（任意拓扑原语），
            # kernel 侧不再持有该表的 SQL（三库独立后进程库没有此表）。
            count = _accounts.login_whitelist_count()
            if count > 0:
                log.warning(
                    "login_whitelist has %d entries but meta 'login_whitelist_enabled' is not set. "
                    "Falling back to legacy implicit enable. "
                    "Set meta 'login_whitelist_enabled=true' to explicitly enable, "
                    "or 'false' to disable.", count
                )
                result = True
            else:
                result = False
    except Exception:
        result = False  # 异常时默认关闭（不拦截）
    _WL_ENABLED_CACHE = result
    _WL_CACHE_TS = now
    return result


def invalidate_login_whitelist_cache():
    """Invalidate the login_whitelist_enabled cache.

    Called by admin/db.py set_login_whitelist_enabled() so that toggling
    the whitelist takes effect immediately instead of waiting up to 60s.
    """
    global _WL_ENABLED_CACHE, _WL_CACHE_TS
    _WL_ENABLED_CACHE = None
    _WL_CACHE_TS = 0.0


def is_user_allowed(provider: str, login: str) -> bool:
    """通用白名单判定（行式双读）——需显式启用才校验，未启用时全部放行。

    2026-11-12 行式化（weekly-11）：provider=OAuth 渠道 key（回调路由参数，
    全链贯穿零转换），不再接收白名单列名（渠道卡 whitelist_column 字段已退役）。

    开关：meta 表 login_whitelist_enabled（true=启用，未设置=关闭）
    判定序（逐人兜底，任一命中即放行——不按表/按渠道整体切换，避免管理员
    加首条新条目时锁死存量列式用户）：
    1. 新行：WHERE provider=? AND LOWER(username)=LOWER(?)
    2. 老列兜底：列名由 provider key 派生 f"{provider}_username"（存量
       gitcode/github/gitee_username 列全符合该规律，无需读卡）；
       列不存在（新装/该渠道无老列）=无老数据 → 拒绝
    未启用时：直接返回 True；启用+表空：全部拒绝（fail-closed，2026-11-12 拍板）
    降级：DB 不可用时读 login-whitelist.json 文件
    - 文件缺失 / whitelist 为空 → 拒绝
    - 读取异常 → 拒绝（fail-closed；管理台走独立密码链 admin_accounts，
      可登入即时补条目，不构成不可逆锁死）
    """
    if not login:
        return False

    # 显式开关检查——关闭时全部放行
    if not _is_login_whitelist_enabled():
        return True

    # provider 格式校验（防 SQL 注入——用于派生老列名）
    import re
    if not re.match(r'^[a-z0-9_]+$', provider or ""):
        log.warning(f"is_user_allowed: invalid provider='{provider}'")
        return False
    # 查 DB——行式新行优先，老列兜底
    # 表归 mgmt 域：三条语句都在 `src.domains.mgmt.public`（任意拓扑原语）。
    # 老列的列名由 owner 域从 provider 派生并过白名单，kernel 不再拼列名/SQL。
    try:
        # fail-closed（2026-11-12 拍板，取代原 P2-6 全放行）：
        # 开关已启用而表空 = 未配置任何人 → 拒绝所有 OAuth 登录。
        # 管理台走独立密码链（admin_accounts），可登入即时补条目，不构成不可逆锁死。
        count = _accounts.login_whitelist_count()
        if count == 0:
            log.error(
                "login_whitelist_enabled=true but table is empty — denying all OAuth logins (fail-closed)"
            )
            return False
        # 1) 新行查询（行式：provider + username）
        if _accounts.login_whitelist_row_match(provider, login):
            return True
        # 2) 老列兜底（列名由 provider 派生；物理列不存在 = 该渠道无老数据）
        return _accounts.login_whitelist_legacy_column_match(provider, login)
    except Exception:
        pass  # DB 不可用，降级文件
    # 降级：读文件（fail-closed：开关已启用时，文件缺失/空/损坏一律拒绝）
    try:
        if not os.path.exists(LOGIN_WHITELIST_PATH):
            log.error(
                "login whitelist enabled but %s is missing — denying (fail-closed)", LOGIN_WHITELIST_PATH
            )
            return False
        with open(LOGIN_WHITELIST_PATH, encoding="utf-8") as f:
            data = json.load(f)
        wl = data.get("whitelist") if isinstance(data, dict) else None
        if not wl:
            log.error(
                "login whitelist enabled but %s has no entries — denying (fail-closed)", LOGIN_WHITELIST_PATH
            )
            return False
        return login.lower() in [w.lower() for w in wl]
    except Exception as _file_err:
        log.error("login whitelist enabled but file fallback failed (%s) — denying (fail-closed)", _file_err)
        return False


# 2026-11-12 行式化（weekly-11）：is_gitcode_user_allowed / is_github_user_allowed
# 平台名特化包装函数退役——行式模型下调用方直接传 provider key
# （is_user_allowed(provider, login)），列名特化无存在意义。
# 退役锁：tests/mgmt/test_login_whitelist_row_model.py 断言符号不存在。


# ====== 技能目录解析（按 agent_type 一层分组：skills/<agent_type>/<skill>/SKILL.md）======
# org：组织流水线三节点技能（Issue #2118）随仓库提交在 .grape/skills/org/，不属于
# sync_skills.sh 的官方技能目录（SKILL_AGENT_DIRS 不含 org，部署不会删除），
# 因此必须在此登记，否则 sid=0 时官方内置包兜底失效。
_OFFICIAL_AGENT_TYPES = ("vod", "issue", "coding", "qa", "sre", "chat", "auto", "org")


def resolve_official_skill_path(skill_name: str) -> str:
    """官方技能 SKILL.md 绝对路径。

    解析顺序：
    1. skill-description.json 的 path 字段（3 层：agent_type/sub_scene/skill）
    2. path 去掉中间层（2 层兼容：agent_type/skill）
    3. skills/<agent_type>/<skill>/SKILL.md（按 agent_type 扫描）
    4. skills/<skill>/SKILL.md（旧平铺兼容）
    返回空串表示未找到。
    """
    if not skill_name:
        return ""
    try:
        _cfg = os.path.join(CONFIG_DIR, "skill-description.json")
        if os.path.isfile(_cfg):
            with open(_cfg, "r", encoding="utf-8") as _f:
                _data = json.load(_f)
            _info = _data.get(skill_name) or {}
            _path = (_info.get("path") or "").strip().replace("/", os.sep)
            if _path:
                # 1. 完整 path（3 层：agent_type/sub_scene/skill）
                _cand = os.path.join(SKILLS_DIR, _path, "SKILL.md")
                if os.path.isfile(_cand):
                    return _cand
                # 2. 去掉中间层（2 层兼容：agent_type/skill）
                _parts = _path.split(os.sep)
                if len(_parts) >= 3:
                    _cand2 = os.path.join(SKILLS_DIR, _parts[0], _parts[-1], "SKILL.md")
                    if os.path.isfile(_cand2):
                        return _cand2
        # 3. 按 agent_type 扫描（2 层）
        for _at in _OFFICIAL_AGENT_TYPES:
            _cand = os.path.join(SKILLS_DIR, _at, skill_name, "SKILL.md")
            if os.path.isfile(_cand):
                return _cand
        # 4. 旧平铺（1 层）
        _legacy = os.path.join(SKILLS_DIR, skill_name, "SKILL.md")
        if os.path.isfile(_legacy):
            return _legacy
    except Exception:
        pass
    return ""


_os = os

def replace_skill_dir_placeholders(prompt: str, base_dir: str = "") -> str:
    """将 prompt 中 `{{SKILL_DIR}}/<skill>/SKILL.md` 替换为实际技能路径。

    用于 direct（服务端本地）执行：技能按 agent_type 分组存储在
    `skills/<agent_type>/<skill>/SKILL.md`。兼容旧平铺布局与 worker 侧
    只展开 `{{SKILL_DIR}}` 的调用（worker 物化后仍是 <skill>/ 平铺）。

    - 匹配到技能名 → 替换为 resolve_official_skill_path 结果；
    - 未匹配（如 {{SKILL_DIR}} 单独出现）→ 替换为 base_dir / SKILLS_DIR。
    """
    import re as _re

    base = base_dir or SKILLS_DIR

    def _sub(m):
        name = m.group(1)
        p = resolve_official_skill_path(name)
        return p if p else _os.path.join(base, name, "SKILL.md")

    prompt = _re.sub(r"\{\{SKILL_DIR\}\}/([^/\s]+)/SKILL\.md", _sub, prompt)
    return prompt.replace("{{SKILL_DIR}}", base)


# 延迟到 main.py 中显式调用，避免循环导入
# _load_accounts()


# ====== Agent 文件系统隔离（组件2：bwrap 锁）======
# 默认关闭（开 = 设 GRAPE_AGENT_SANDBOX=on）；bwrap 沙箱隔离 agent 子进程。
# 关闭原因：Issue #168 — bwrap 白名单不完整，DevStage worker 三引擎全部失败。
# 白名单修复由 Issue #156 系统性解决后方可重新开启。
GRAPE_AGENT_SANDBOX = os.environ.get("GRAPE_AGENT_SANDBOX", "off").lower() in ("1", "true", "on", "yes")

# bwrap 白名单（只读）——基础系统：动态库 / CA 证书 / DNS / nsswitch / 基础命令。
# 注意：/run 必须挂（/etc/resolv.conf 是 symlink → /run/systemd/resolve/stub-resolv.conf，
# 缺 /run 则沙箱内 DNS 解析失败、出网全 000）。绝对不放行 configs/、data/、WORKSPACE 其他仓库、/root、~/.grape 等敏感/越界路径。
# /etc 整体挂载（含 resolv.conf / hosts / ssl 证书等基础配置）。
BWRAP_RO_SYSTEM = ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc", "/run")

# bwrap 白名单（只读）——引擎运行时，按后端名展开；二进制 + 配置 + 运行时（~ 由 sandbox 模块展开）。
# 三引擎白名单不同（§7 兼容性清单），分别覆盖；不存在目录自动跳过。
# 注：codearts 是 opencode 的华为云定制版（Node 应用），依赖模型与 opencode 一致：
#   ~/.nvm(Node 运行时) + ~/.local(codearts 二进制) + ~/.cache(Node 缓存) + ~/.codeartsdoer(专属配置)；
#   未实测（当前环境无 codearts 引擎），目录按推断补齐，留待真实环境 K6 验证。
BWRAP_RO_ENGINE_COMMON = ("/usr/local",)
BWRAP_RO_ENGINE = {
    "opencode": ("~/.nvm", "~/.config/opencode", "~/.cache", "~/.opencode"),
    "codearts": ("~/.codeartsdoer", "~/.nvm", "~/.local", "~/.cache"),
    "hermes": ("~/.local",),
    # hwcloud: 二进制在 ~/.local/bin（同 hermes），settings/会话由 OPENAGENT_CLI_CONFIG
    # 指到 ~/.cache/hwcloud-acp-homes/<cwd-hash>/（BWRAP_RW_ENGINE rw 挂载）。
    "hwcloud": ("~/.local",),
    # codex: 二进制 /usr/local/bin/codex 已在 COMMON(/usr/local) 覆盖。
    # ~/.codex 和 ~/.cache 在 BWRAP_RW_ENGINE 中 rw 挂载（需写 sessions/logs/cache）。
}

# bwrap 白名单（读写）——引擎缓存；hermes overlay 由 sandbox 模块按 md5(cwd) 动态计算绑定。
# 注意：hermes 的 HERMES_HOME 必须 rw —— hermes_acp._build_overlay_home 把 HERMES_HOME 的
# logs/skills/plugins/cache 等子目录 symlink 进 overlay，hermes 运行时读写全落到 HERMES_HOME 真身；
# ro 会导致写 logs 报 [Errno 30] Read-only file system（2026-09-03 实测踩坑）。
# codearts 底层同 opencode 用 bun，需 /var/cache/bun-compile 写权限（JIT .so 缓存）。
_hermes_home = os.path.expanduser(os.environ.get("HERMES_HOME", "~/.hermes"))
BWRAP_RW_ENGINE = {
    "opencode": ("/var/cache/bun-compile",),
    "codearts": ("~/.codeartsdoer", "~/.cache/codearts-tasks", "/var/cache/codearts-tasks", "/var/cache/bun-compile"),
    "hermes": (_hermes_home,),
    # hwcloud: 会话 sqlite + per-task settings.json 全在 ~/.cache/hwcloud-acp-homes/
    # （hwcloud_acp._task_home_root，按 cwd-hash 分片；sandbox 模块同 hermes overlay
    # 按 md5(cwd) 动态 rw-bind，这里是根目录兜底挂载）
    "hwcloud": ("~/.cache/hwcloud-acp-homes",),
    # codex: 运行时写 ~/.codex（sqlite/sessions/logs/history）+ ~/.cache（缓存）
    "codex": ("~/.codex", "~/.cache"),
}




# ===== 模型流瞬时异常自动重试（issue #403，判定层收口）=====
# 对可重试的流类瞬时异常（上游 IAM 瞬断/流中断/network error/exit 0 空输出）在任务终态
# 收敛点延迟 requeue 重跑：
# - GRAPE_TRANSIENT_RETRY_MAX：最大重试次数（默认 3；0 = 关闭自动重试）
# - GRAPE_TRANSIENT_RETRY_BASE：指数退避基数秒（第 n 次重试前等待 base × 2^n）
# - GRAPE_TRANSIENT_RETRY_MAX_DELAY：单次退避间隔上限秒（默认 300s，禁止无限放大）
# - GRAPE_TRANSIENT_RETRY_BUDGET：累计退避总预算秒（默认 900s；0 = 不限预算，仅受 MAX 约束）
# Issue #5068：初始间隔 / 最大间隔 / 总预算三者均可配置，预算耗尽后结构化失败原因
# 区分「可重试（可重新派发）」与「需人工介入」。
# 注意：非瞬时错误（鉴权/配置/模型不存在）与有写操作证据的失败不重试（transient_retry.py 分类器+闸门）。
# Issue #5068 数值五源④ measured 定案（MR !3108 架构复审 F2/B2）：现网 469 个已完成
# 事件 duration 实测 P95=1283s；budget 为累计退避等待上限（默认参数下实际仅 70s），
# P95+实际退避 1353s < 30min 判死线、900 封顶时仍 < 6h，实测关系成立，维持 900。
# （evidence-v2/transient_budget_measurement.md）
# 登记见 docs/issue-5068/pending-values.md。
GRAPE_TRANSIENT_RETRY_MAX = max(0, int(os.environ.get("GRAPE_TRANSIENT_RETRY_MAX", "3") or 3))
GRAPE_TRANSIENT_RETRY_BASE = max(1, int(os.environ.get("GRAPE_TRANSIENT_RETRY_BASE", "10") or 10))
GRAPE_TRANSIENT_RETRY_MAX_DELAY = max(1, int(os.environ.get("GRAPE_TRANSIENT_RETRY_MAX_DELAY", "300") or 300))
GRAPE_TRANSIENT_RETRY_BUDGET = max(0, int(os.environ.get("GRAPE_TRANSIENT_RETRY_BUDGET", "900") or 900))


# QA B2（Issue #6583）：派发期瞬时重试上限——当前为临时工作值，定案需实测收敛。
# 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
#   1. 取值来源：本批派发链路闭环新增（Issue #5098），非既有配置迁移
#   2. 上游约束：无——本服务自管，不透传上游参数
#   3. 影响面：派发期瞬时不可达（离线/心跳过期/后端降级）的重试次数（max 2 次）
#   4. 回退路径：env GRAPE_DISPATCH_TRANSIENT_RETRY_MAX 可覆盖（0=关闭）
#   5. 定案证据：<undecided: 需要派发期瞬时失败恢复时间分布实测来收敛
#      （次数过多放大无效重派负载，过少漏掉瞬时恢复）>
def dispatch_transient_retry_max() -> int:
    """Issue #5098：派发期瞬时不可达（离线/心跳过期/后端降级）的最大重试次数。

    与 ``GRAPE_TRANSIENT_RETRY_MAX``（执行期模型流重试）相互独立：
    - ``GRAPE_DISPATCH_TRANSIENT_RETRY_MAX``：默认 2；``0`` = 关闭派发期瞬时重试
      （退化为立即判死，保持库外旧行为）。
    运行期读取：每次判定都读 env，避免在 import 期固化导致改配置需重启。
    非法值/空值回退默认 2，不炸模块 import（service 是认领/派发热路径依赖）。
    """
    raw = (os.environ.get("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "") or "").strip()
    if not raw:
        return 2
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 2


# ===== Admin Console =====
ADMIN_CONSOLE_URL = os.environ.get("ADMIN_CONSOLE_URL", "").rstrip("/")
ADMIN_BETA_APPLY_API_KEY = os.environ.get("ADMIN_BETA_APPLY_API_KEY", "")


@contextlib.contextmanager
def log_context(repo_key=None, issue_id=None, seq=None, user_id=None,
                task_id=None, runtime_id=None):
    """Bind repo / issue / seq to every log record emitted inside the block.

    Used by agent task execution so Grafana(Loki) log lines carry the git repo
    name, the issue being handled and the event seq. Values are reset on exit,
    so pooled threads do not leak context into the next task.

    Issue #6492：task_id / runtime_id 同块绑定——worker 侧 WARNING/ERROR 日志行
    经 _WorkerLogHandler 上报 obs_log 时逐行带出这两个键，缺失即空值落库并计入
    field_coverage（不阻断）。
    """
    tokens = []
    if repo_key is not None:
        tokens.append((repo_var, repo_var.set(str(repo_key))))
    if issue_id is not None:
        tokens.append((issue_var, issue_var.set(str(issue_id))))
    if seq is not None:
        tokens.append((seq_var, seq_var.set(str(seq))))
    if user_id is not None:
        tokens.append((user_var, user_var.set(str(user_id))))
    if task_id is not None:
        tokens.append((task_id_var, task_id_var.set(str(task_id))))
    if runtime_id is not None:
        try:
            _rid = int(runtime_id)
        except (TypeError, ValueError):
            _rid = 0
        tokens.append((runtime_id_var, runtime_id_var.set(_rid)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


# ===== bot 建单：智能推荐完成后是否进入完整流水线（Issue #565 反转开关，2026-11-04）=====
# 旧行为（Issue #565）：bot 建单只做场景判定，scene_id 写库后短路，不重派 VOD 执行棒。
# 现默认放开：推荐完成即按场景重派 VOD，继续跑完整流水线（issue/coding/qa/sre）。
# 置 0/false/off 可回退到旧的 scene-only 行为；评论族自循环拦截不受本开关影响。
GRAPE_BOT_OPENED_FULL_PIPELINE = os.environ.get(
    "GRAPE_BOT_OPENED_FULL_PIPELINE", "1").strip().lower() in ("1", "true", "on", "yes")
