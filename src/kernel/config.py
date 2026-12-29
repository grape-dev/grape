import os, json, logging, urllib.request, socket, sys
import ssl

from src.kernel.ports import accounts as _accounts
from src.kernel.ports import tokens as _tokens
from src.kernel.agent_roles import NON_ROLE_AGENTS, ROLES, role_to_legacy
from src.kernel.hermes_home import hermes_home as _hermes_home_path

_ssl_ctx = ssl.create_default_context()
_ssl_ctx.check_hostname = False
_ssl_ctx.verify_mode = ssl.CERT_NONE
_https_handler = urllib.request.HTTPSHandler(context=_ssl_ctx)
_opener = urllib.request.build_opener(_https_handler)
urllib.request.install_opener(_opener)

try:
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except Exception:
    pass


import contextlib
import contextvars

request_id_var: contextvars.ContextVar = contextvars.ContextVar("request_id", default="-")
repo_var: contextvars.ContextVar = contextvars.ContextVar("repo_key", default="")
user_var: contextvars.ContextVar = contextvars.ContextVar("user_id", default="")
path_var: contextvars.ContextVar = contextvars.ContextVar("path", default="")
issue_var: contextvars.ContextVar = contextvars.ContextVar("issue_id", default="")
seq_var: contextvars.ContextVar = contextvars.ContextVar("seq", default="")
task_id_var: contextvars.ContextVar = contextvars.ContextVar("task_id", default="")
runtime_id_var: contextvars.ContextVar = contextvars.ContextVar("runtime_id", default=0)
trace_id_var: contextvars.ContextVar = contextvars.ContextVar("trace_id", default="")
span_id_var: contextvars.ContextVar = contextvars.ContextVar("span_id", default="")
grape_contract_version_var: contextvars.ContextVar = contextvars.ContextVar(
    "grape_contract_version", default="")
grape_app_id_var: contextvars.ContextVar = contextvars.ContextVar(
    "grape_app_id", default="")
grape_app_version_var: contextvars.ContextVar = contextvars.ContextVar(
    "grape_app_version", default="")


def _current_span_ids() -> tuple[str, str]:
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

    def filter(self, record):
        record.request_id = request_id_var.get()
        record.repo_key = repo_var.get()
        record.user_id = user_var.get()
        record.issue_id = issue_var.get()
        record.seq = seq_var.get()
        record.task_id = task_id_var.get()
        record.runtime_id = runtime_id_var.get()
        _tid, _sid = _current_span_ids()
        record.trace_id = _tid or trace_id_var.get()
        record.span_id = _sid or span_id_var.get()
        record.grape_contract_version = grape_contract_version_var.get()
        record.grape_app_id = grape_app_id_var.get()
        record.grape_app_version = grape_app_version_var.get()
        return True


class _JsonFormatter(logging.Formatter):

    _EXTRA_FIELDS = (
        "method", "path", "status", "duration_ms",
        "user_id", "repo_key", "issue_id", "seq",
        "trace_id", "span_id", "task_id", "runtime_id",
        "grape_contract_version", "grape_app_id", "grape_app_version",
        "alias", "role", "hit_count",
        "event", "cache", "error_type", "error",
    )

    def format(self, record):
        import time as _t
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
        for field in self._EXTRA_FIELDS:
            val = getattr(record, field, None)
            if val is not None:
                log_entry[field] = val
        if record.exc_info and record.exc_info[1]:
            log_entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_entry, ensure_ascii=False)


def _parse_level(s: str, default: int = logging.INFO) -> int:
    s = (s or "").strip().lower()
    if s == "debug":
        return logging.DEBUG
    if s == "info":
        return logging.INFO
    if s in ("warn", "warning"):
        return logging.WARNING
    if s == "error":
        return logging.ERROR
    if s in ("critical", "fatal"):
        return logging.CRITICAL
    return default


_LOG_LEVEL = _parse_level(os.environ.get("LOG_LEVEL", ""))
LOG_QUIET = (os.environ.get("GRAPE_LOG_QUIET") or "").strip().lower() in (
    "1", "true", "yes", "on")
_LOG_STDERR_LEVEL_RAW = (os.environ.get("GRAPE_LOG_STDERR_LEVEL") or "").strip()
if _LOG_STDERR_LEVEL_RAW:
    _LOG_STDERR_LEVEL = _parse_level(
        _LOG_STDERR_LEVEL_RAW, default=logging.ERROR if LOG_QUIET else _LOG_LEVEL)
else:
    _LOG_STDERR_LEVEL = logging.ERROR if LOG_QUIET else _LOG_LEVEL


def _ensure_dir(path: str) -> str:
    try:
        os.makedirs(path, exist_ok=True)
        return ""
    except OSError as e:
        return f"{e.__class__.__name__}: {e}"


def _warn_stderr(message: str) -> bool:
    if LOG_QUIET and _LOG_STDERR_LEVEL > logging.WARNING:
        return False
    try:
        sys.stderr.write(message)
        sys.stderr.flush()
        return True
    except OSError:
        return False


LOG_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data/logs"))

LOG_FILE_DEGRADED = False
LOG_FILE_DEGRADED_REASON = ""
_file_handler = None
_log_init_stage = ""
_log_dir_error = _ensure_dir(LOG_DIR)
if _log_dir_error:
    _log_init_stage = f"日志目录不可写({LOG_DIR})"
else:
    try:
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
    _warn_stderr(
        f"[grape] WARNING {_log_init_stage}：{_log_dir_error}；"
        "已降级为仅 stderr 输出，不影响业务功能\n")
del _log_init_stage, _log_dir_error

_stream_handler = logging.StreamHandler(sys.stderr)
_stream_handler.setLevel(_LOG_STDERR_LEVEL)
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

SKILLS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".grape", "skills"))
CONFIG_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "configs"))


BOT_SEED_FILE = "global-bot-token.json"
LEGACY_BOT_SEED_FILE = "platform-bots.json"


def bot_seed_path() -> str:
    import os as _os

    main_path = _os.path.join(CONFIG_DIR, BOT_SEED_FILE)
    if _os.path.exists(main_path):
        return main_path
    legacy = _os.path.join(CONFIG_DIR, LEGACY_BOT_SEED_FILE)
    if _os.path.exists(legacy):
        return legacy
    return main_path

def read_bot_seed_file() -> dict[str, dict]:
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
        provider = str(provider or "").strip().lower()
        if not provider or not value:
            return
        out.setdefault(provider, {})[key] = str(value)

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
    env = os.environ.get("DEVOPS_WORKSPACE_DIR", "").strip()
    if env:
        return os.path.abspath(env)
    home = os.path.expanduser("~")
    if home and os.path.isdir(home):
        return os.path.join(home, "grape-workspaces")
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data/workspaces"))


WORKSPACE_DIR = _resolve_workspace_dir()

_workspace_dir_error = _ensure_dir(WORKSPACE_DIR)
if _workspace_dir_error:
    _warn_stderr(
        f"[grape] WARNING 工作区目录不可写({WORKSPACE_DIR})：{_workspace_dir_error}；"
        "已跳过创建，不影响导入\n")

CHAT_CWD_BASE = os.environ.get("CHAT_CWD_BASE", os.path.expanduser("~/grape_workspace"))

OBS_ENABLED = os.environ.get("OBS_ENABLED", "false").lower() in ("1", "true", "yes")
OBS_ENDPOINT = os.environ.get("OBS_ENDPOINT", "https://obs.cn-north-4.myhuaweicloud.com")
OBS_BUCKET = os.environ.get("OBS_BUCKET", "")
OBS_ACCESS_KEY = os.environ.get("OBS_ACCESS_KEY", "")
OBS_SECRET_KEY = os.environ.get("OBS_SECRET_KEY", "")
OBS_PREFIX = os.environ.get("OBS_PREFIX", "grape/prod")
OBS_URL_EXPIRES = int(os.environ.get("OBS_URL_EXPIRES", "300"))

SKILL_STORAGE = os.environ.get("SKILL_STORAGE", "auto").strip().lower()
SKILL_STORAGE_DIR = os.path.abspath(os.environ.get("SKILL_STORAGE_DIR", os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
    "data", "skills",)))

BOT_LEASE_DISABLED = os.environ.get("BOT_LEASE_DISABLED", "false").lower() in ("1", "true", "yes")
BOT_LEASE_TTL = int(os.environ.get("BOT_LEASE_TTL", "180"))
BOT_LEASE_RENEW_INTERVAL = int(os.environ.get("BOT_LEASE_RENEW_INTERVAL", "30"))
BOT_LEASE_SWEEP_INTERVAL = int(os.environ.get("BOT_LEASE_SWEEP_INTERVAL", "10"))
BOT_LEASE_GRACE = int(os.environ.get("BOT_LEASE_GRACE", "90"))
BOT_LEASE_RENEW_FAIL_THRESHOLD = int(os.environ.get("BOT_LEASE_RENEW_FAIL_THRESHOLD", "3"))
IM_LEASE_STICKY = os.environ.get("IM_LEASE_STICKY", "true").lower() in ("1", "true", "yes")
IM_INSTANCE_TIMEOUT = int(os.environ.get("IM_INSTANCE_TIMEOUT", "45"))
IM_STEAL_AFTER = int(os.environ.get("IM_STEAL_AFTER", "60"))
IM_ACQUIRE_COOLDOWN = int(os.environ.get("IM_ACQUIRE_COOLDOWN", "30"))
IM_HASH_VNODES = int(os.environ.get("IM_HASH_VNODES", "50"))
OBS_LOCAL_CACHE = os.environ.get("OBS_LOCAL_CACHE", "")

COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "true").lower() in ("1", "true", "yes")


_INSECURE_JWT_SECRETS = {"", "grape-dev-secret-change-in-production", "change-me-in-production"}

SMTP_HOST = os.environ.get("SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "25"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "").strip()
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "").strip()
SMTP_TLS = os.environ.get("SMTP_TLS", "true").lower() in ("1", "true", "yes")
SMTP_FROM_EMAIL = os.environ.get("SMTP_FROM_EMAIL", "noreply@grape.dev").strip()
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
GRAPE_DEV_VERIFICATION_CODE = os.environ.get("GRAPE_DEV_VERIFICATION_CODE", "").strip()

DB_PATH = os.environ.get("DEVOPS_DB_PATH", os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data/sessions.db")))

ACCOUNTS: dict[str, dict] = {}
_DEFAULT_ACCOUNT = ""


def get_account(name=None) -> dict:
    return ACCOUNTS.get(name or "", {})


def _load_accounts():
    try:
        def _detect_server_base():
            _auto_detect = os.environ.get("GRAPE_AUTO_DETECT_URL", "true").lower().strip()
            if _auto_detect in ("0", "false", "no", "off"):
                log.info("_detect_server_base: skipped (GRAPE_AUTO_DETECT_URL=false)")
                return ""
            _port = os.environ.get("GRAPE_PORT", "3000")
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
    pass




def get_domain_agent(evt_type: str, repo_key: str = "", user_id: int = 0) -> str:
    try:
        from src.api.routing import get_domain_agent as _db_route
        return _db_route(evt_type)
    except Exception:
        return ""



LOGIN_WHITELIST_PATH = os.path.join(CONFIG_DIR, "login-whitelist.json")


SLOW_REQUEST_THRESHOLD_MS = int(os.environ.get("SLOW_REQUEST_THRESHOLD_MS", "500"))

SERVER_CONFIG_PATH = os.path.join(CONFIG_DIR, "server-config.json")

CHAT_STREAM_TIMEOUT = int(os.environ.get("CHAT_STREAM_TIMEOUT", "300"))
CHAT_STREAM_HEARTBEAT_INTERVAL = int(os.environ.get("CHAT_STREAM_HEARTBEAT_INTERVAL", "15"))


def read_server_config() -> dict:
    try:
        if os.path.exists(SERVER_CONFIG_PATH):
            with open(SERVER_CONFIG_PATH, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def get_chat_stream_timeout() -> int:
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
_WL_CACHE_TTL = 60.0


RUNTIME_CONFIG_PATH = os.path.join(CONFIG_DIR, "runtime-config.json")

_DEFAULT_TASK_TIMEOUT = 3600
# Issue 正文声明目标仓的默认白名单：内容仓所属 org（Issue #6853 跨仓内容任务）。
# 只登记 provider:owner，跨平台同名 owner 不在此默认信任内（需显式登记）。
_DEFAULT_ISSUE_TARGET_ALLOWED_ORGS = ("gitcode:Lingxi-HandsOn",)
_DEFAULT_DEVSTAGE = {
    "template_id": "4ef59a2b4d3d4909aacd80f6007c00b2",
    "flavor_id": "23ebdfe3b2d34cc4b34a1aaf03d27c54",
    "cores": 3,
    "memory": 6,
    "arch": "ARM",
}

_rt_cfg_cache: dict = {"ts": 0.0, "meta": {}, "file": {}}
_RT_CFG_CACHE_TTL = 60.0


def invalidate_runtime_config_cache():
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
    try:
        keys = ("runtime_task_timeout",
                "devstage_template_id", "devstage_flavor_id",
                "devstage_cores", "devstage_memory", "devstage_arch")
        return {k: _tokens.get_meta_value(k) for k in keys}
    except Exception:
        return {}


def _rt_cfg_sources() -> tuple:
    import time as _t
    now = _t.time()
    if (now - _rt_cfg_cache["ts"]) >= _RT_CFG_CACHE_TTL:
        _rt_cfg_cache["meta"] = _read_runtime_meta()
        _rt_cfg_cache["file"] = _read_runtime_config_file()
        _rt_cfg_cache["ts"] = now
    return _rt_cfg_cache["meta"], _rt_cfg_cache["file"]


def _positive_int(raw, fallback: int) -> int:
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
    runtime-config.json ``issue_target.allowed_orgs`` > 默认（内容仓所属 org）。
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
    """任务超时家族单一来源（秒）。"""
    env = os.environ.get("RUNTIME_TASK_TIMEOUT", "").strip()
    if env:
        try:
            v = int(float(env))
            if v > 0:
                return v
        except Exception:
            pass
    meta, cfg = _rt_cfg_sources()
    v = _positive_int(meta.get("runtime_task_timeout"), 0)
    if v:
        return v
    v = _positive_int(cfg.get("runtime_task_timeout"), 0)
    if v:
        return v
    return _DEFAULT_TASK_TIMEOUT


def get_task_recover_stale_seconds() -> int:
    env = os.environ.get("TASK_RECOVER_STALE_SECONDS", "").strip()
    if env:
        try:
            v = int(float(env))
            if v > 0:
                return v
        except Exception:
            pass
    return get_runtime_task_timeout()


def get_stuck_threshold_minutes() -> int:
    t = get_runtime_task_timeout()
    return max(1, round(t / 60.0 * 22.0 / 60.0))


def get_task_no_progress_threshold_minutes() -> int:
    return get_stuck_threshold_minutes()


def get_orphan_threshold_minutes() -> int:
    t = get_runtime_task_timeout()
    return max(1, round(t / 60.0 * 6))


def get_devstage_template_id() -> str:
    meta, cfg = _rt_cfg_sources()
    v = _first_nonempty(meta.get("devstage_template_id"),
                         (cfg.get("devstage") or {}).get("template_id", ""))
    return v or _DEFAULT_DEVSTAGE["template_id"]


def get_devstage_flavor() -> dict:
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
    with open(RUNTIME_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    invalidate_runtime_config_cache()



def _is_login_whitelist_enabled() -> bool:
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
        result = False
    _WL_ENABLED_CACHE = result
    _WL_CACHE_TS = now
    return result


def invalidate_login_whitelist_cache():
    global _WL_ENABLED_CACHE, _WL_CACHE_TS
    _WL_ENABLED_CACHE = None
    _WL_CACHE_TS = 0.0


def is_user_allowed(provider: str, login: str) -> bool:
    if not login:
        return False

    if not _is_login_whitelist_enabled():
        return True

    import re
    if not re.match(r'^[a-z0-9_]+$', provider or ""):
        log.warning(f"is_user_allowed: invalid provider='{provider}'")
        return False
    try:
        count = _accounts.login_whitelist_count()
        if count == 0:
            log.error(
                "login_whitelist_enabled=true but table is empty — denying all OAuth logins (fail-closed)"
            )
            return False
        if _accounts.login_whitelist_row_match(provider, login):
            return True
        return _accounts.login_whitelist_legacy_column_match(provider, login)
    except Exception:
        pass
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




_OFFICIAL_AGENT_TYPES = tuple(role_to_legacy(r) for r in ROLES) + NON_ROLE_AGENTS


def resolve_official_skill_path(skill_name: str) -> str:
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
                _cand = os.path.join(SKILLS_DIR, _path, "SKILL.md")
                if os.path.isfile(_cand):
                    return _cand
                _parts = _path.split(os.sep)
                if len(_parts) >= 3:
                    _cand2 = os.path.join(SKILLS_DIR, _parts[0], _parts[-1], "SKILL.md")
                    if os.path.isfile(_cand2):
                        return _cand2
        for _at in _OFFICIAL_AGENT_TYPES:
            _cand = os.path.join(SKILLS_DIR, _at, skill_name, "SKILL.md")
            if os.path.isfile(_cand):
                return _cand
        _legacy = os.path.join(SKILLS_DIR, skill_name, "SKILL.md")
        if os.path.isfile(_legacy):
            return _legacy
    except Exception:
        pass
    return ""


_os = os

def replace_skill_dir_placeholders(prompt: str, base_dir: str = "") -> str:
    import re as _re

    base = base_dir or SKILLS_DIR

    def _sub(m):
        name = m.group(1)
        p = resolve_official_skill_path(name)
        return p if p else _os.path.join(base, name, "SKILL.md")

    prompt = _re.sub(r"\{\{SKILL_DIR\}\}/([^/\s]+)/SKILL\.md", _sub, prompt)
    return prompt.replace("{{SKILL_DIR}}", base)




GRAPE_AGENT_SANDBOX = os.environ.get("GRAPE_AGENT_SANDBOX", "off").lower() in ("1", "true", "on", "yes")

BWRAP_RO_SYSTEM = ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc", "/run")

BWRAP_RO_ENGINE_COMMON = ("/usr/local",)
BWRAP_RO_ENGINE = {
    "opencode": ("~/.nvm", "~/.config/opencode", "~/.cache", "~/.opencode"),
    "codearts": ("~/.codeartsdoer", "~/.nvm", "~/.local", "~/.cache"),
    "hermes": ("~/.local",),
    "hwcloud": ("~/.local",),
}

_hermes_home = _hermes_home_path()
BWRAP_RW_ENGINE = {
    "opencode": ("/var/cache/bun-compile",),
    "codearts": ("~/.codeartsdoer", "~/.cache/codearts-tasks", "/var/cache/codearts-tasks", "/var/cache/bun-compile"),
    "hermes": (_hermes_home,),
    "hwcloud": ("~/.cache/hwcloud-acp-homes",),
    "codex": ("~/.codex", "~/.cache"),
}




GRAPE_TRANSIENT_RETRY_MAX = max(0, int(os.environ.get("GRAPE_TRANSIENT_RETRY_MAX", "3") or 3))
GRAPE_TRANSIENT_RETRY_BASE = max(1, int(os.environ.get("GRAPE_TRANSIENT_RETRY_BASE", "10") or 10))
GRAPE_TRANSIENT_RETRY_MAX_DELAY = max(1, int(os.environ.get("GRAPE_TRANSIENT_RETRY_MAX_DELAY", "300") or 300))
GRAPE_TRANSIENT_RETRY_BUDGET = max(0, int(os.environ.get("GRAPE_TRANSIENT_RETRY_BUDGET", "900") or 900))


def dispatch_transient_retry_max() -> int:
    raw = (os.environ.get("GRAPE_DISPATCH_TRANSIENT_RETRY_MAX", "") or "").strip()
    if not raw:
        return 2
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 2


ADMIN_CONSOLE_URL = os.environ.get("ADMIN_CONSOLE_URL", "").rstrip("/")
ADMIN_BETA_APPLY_API_KEY = os.environ.get("ADMIN_BETA_APPLY_API_KEY", "")


@contextlib.contextmanager
def log_context(repo_key=None, issue_id=None, seq=None, user_id=None, task_id=None, runtime_id=None):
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


GRAPE_BOT_OPENED_FULL_PIPELINE = os.environ.get(
    "GRAPE_BOT_OPENED_FULL_PIPELINE", "1").strip().lower() in ("1", "true", "on", "yes")
