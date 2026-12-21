"""安全配置统一读取模块（2026-11-18 从 mgmt.auth 迁入 kernel）。

迁移原因：本模块只读 configs/security.json，无 DB、无业务逻辑，属基础设施配置；
但 src/kernel/config.py 与 src/kernel/auth_sdk/jwt_utils.py 都需要它，
它留在 src/domains/mgmt/auth/ 会造成 kernel → domain 的反向依赖（架构底线）。

原始说明：安全配置统一读取模块。

从 configs/security.json 读取安全配置（环境标识、JWT 密钥轮换、管理端/LLM broker
签名密钥轮换、凭据加密密钥）。无 security.json 文件时全部使用默认值（开发模式）。

配置优先级：DB mgmt 表 grape_t_security_keyring（加密，部署首次导入后的唯一真源）> configs/security.json（兼容回退）> 兼容环境变量 > 默认值

废弃的环境变量（不再读取）：
  APP_ENV / JWT_SECRET_KEYS / JWT_KID_CURRENT / GRAPE_CREDENTIAL_KEYS

保留的环境变量（兼容回退；security.json 对应配置优先）：
  JWT_SECRET — 基础 JWT 密钥（非本次需求新增，jwt_utils.py 直接读取）
  ADMIN_JWT_SECRET — 管理端 JWT 独立签名密钥（admin_jwt 未配时回退，无 kid 轮换）
  GRAPE_LLM_TOKEN_SECRET — LLM broker 票据 HMAC 密钥（llm_broker 未配时回退，无 kid 轮换）
"""
import os
import json
import hmac
import hashlib
import base64
import logging
import re
import threading
import time
from functools import lru_cache

# 不从 src.kernel.config 导入（避免循环导入——config.py 导入本模块的 is_production）
CONFIG_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "configs"))
_SECURITY_CONFIG_PATH = os.path.join(CONFIG_DIR, "security.json")
_config = None
# 已加载配置对应的文件指纹与路径；外部直接写 _config（测试 monkeypatch）时
# _config is not _loaded_config，_load 原样返回、不参与文件热重载。
_config_sig = None
_loaded_config = None
_loaded_path = None
# 当前权威来源："file" = configs/security.json；"db" = grape_t_security_keyring 加密行。
_loaded_storage = "file"
_last_check = 0.0
_load_lock = threading.Lock()
log = logging.getLogger("devops-bot")

# rationale: 配置池/key_rotation 策略约 1 秒内热加载是 docs/security/key-rotation.md
# 的对外行为契约；security.json 在 TTL 内直接返回缓存，避免每次请求 stat。
_RELOAD_CHECK_SECONDS = 1.0
#: DB 密钥环轮询最小间隔（秒）与默认值。
# <undecided: 1s 轮询在超大集群的读放大上界需要生产测量> INSUFFICIENT DATA TO VERIFY
# <undecided: 0.1s 轮询下限的 DB 读压上界需集群规模测量> INSUFFICIENT DATA TO VERIFY
_DB_RELOAD_MIN_SECONDS = 0.1
_DB_RELOAD_DEFAULT_SECONDS = 1.0
# rationale: 故障持续期间以 60s 节流告警避免日志刷屏（docs/security/key-rotation.md §9
# 告警/只告警口径）；成功加载后重置节流。
_LOAD_WARN_INTERVAL_SECONDS = 60.0
_last_load_warn = 0.0
_last_load_warn_key = ""

#: DB 密钥环轮询间隔（秒）：只做一次按主键的轻量读取，密文未变不 AES 解密；
#: 可用 GRAPE_SECURITY_DB_RELOAD_SECONDS 调大以降低超大集群对 grape_t_security_keyring 的读压力。
try:
    _DB_RELOAD_CHECK_SECONDS = max(
        _DB_RELOAD_MIN_SECONDS,
        float(os.environ.get(
            "GRAPE_SECURITY_DB_RELOAD_SECONDS",
            str(_DB_RELOAD_DEFAULT_SECONDS)) or _DB_RELOAD_DEFAULT_SECONDS))
except ValueError:
    _DB_RELOAD_CHECK_SECONDS = _DB_RELOAD_DEFAULT_SECONDS
_CONFIG_FAIL_WARN_INTERVAL = _LOAD_WARN_INTERVAL_SECONDS
_last_config_fail_warn = 0.0


def _warn_config_failure_keep_old(reason: str) -> None:
    """DB 密钥环读取/解密抖动：保留上次成功配置，告警限频。"""
    global _last_config_fail_warn
    now = time.monotonic()
    if now - _last_config_fail_warn < _CONFIG_FAIL_WARN_INTERVAL:
        return
    _last_config_fail_warn = now
    log.warning(
        "security DB keyring %s：保留上次成功加载的配置（fail-closed）；下一轮重试", reason)


def _file_signature(path: str):
    """文件状态指纹 (exists, mtime_ns, size, ino)；不存在返回 absent 指纹，stat 失败返回 None。"""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return (False, 0, 0, 0)
    except OSError:
        return None
    return (True, st.st_mtime_ns, st.st_size, st.st_ino)


def _clear_pool_parse_caches() -> None:
    """清空按原始串缓存的池解析结果（配置重载后必须重算）。"""
    for fn in (_parse_secret_pool_cached, _jwt_secret_pool_cached):
        fn.cache_clear()


def _warn_load_problem(path: str, reason: str, *, kept: bool) -> None:
    """记录配置读取/校验失败；同一路径与原因的告警按间隔节流。"""
    global _last_load_warn, _last_load_warn_key
    key = f"{path}:{reason}:{kept}"
    now = time.monotonic()
    if key == _last_load_warn_key and now - _last_load_warn < _LOAD_WARN_INTERVAL_SECONDS:
        return
    _last_load_warn = now
    _last_load_warn_key = key
    if kept:
        log.warning("security.json 读取失败，保留 last-known-good（上次成功配置）：%s（%s）", path, reason)
    else:
        log.warning("security.json 读取失败，按无配置（开发/测试）处理：%s（%s）", path, reason)


def _publish_config_locked(path: str, loaded: dict, sig) -> None:
    """发布成功读取的文件配置（调用方持 _load_lock），并清空池解析缓存与告警节流。"""
    global _config, _config_sig, _loaded_config, _loaded_path, _loaded_storage
    global _last_load_warn, _last_load_warn_key
    _config = loaded
    _config_sig = sig
    _loaded_config = loaded
    _loaded_path = path
    _loaded_storage = "file"
    _last_load_warn = 0.0
    _last_load_warn_key = ""
    _clear_pool_parse_caches()


def _security_config_type_error(cfg: dict) -> str:
    """校验已知字段的类型（不校验业务取值）；返回错误文本，空串=通过。"""
    env = cfg.get("env")
    if env is not None and not isinstance(env, str):
        return f"env 必须是字符串，实际为 {type(env).__name__}"
    for block_name in ("jwt", "admin_jwt", "llm_broker"):
        block = cfg.get(block_name)
        if block is None:
            continue
        if not isinstance(block, dict):
            return f"{block_name} 必须是 JSON 对象，实际为 {type(block).__name__}"
        for field in ("secret_keys", "kid_current"):
            val = block.get(field)
            if val is not None and not isinstance(val, str):
                return f"{block_name}.{field} 必须是字符串，实际为 {type(val).__name__}"
    for field in ("credential_keys", "credential_kdf_salt"):
        val = cfg.get(field)
        if val is not None and not isinstance(val, str):
            return f"{field} 必须是字符串，实际为 {type(val).__name__}"
    return ""


def _read_security_config(path: str):
    """读取并校验 security.json：返回 (status, loaded, sig, reason)。

    status: ``ok``（合法 dict）/ ``missing``（文件不存在）/ ``invalid``（读取、JSON、
    根类型或已知字段类型错误）。invalid 由调用方决定保留 last-known-good 还是按首次
    无配置处理。
    """
    prev = _file_signature(path)
    try:
        with open(path, encoding="utf-8") as f:
            loaded = json.load(f)
    except FileNotFoundError:
        return "missing", {}, (False, 0, 0, 0), "文件不存在"
    except Exception as e:
        return "invalid", {}, None, f"读取/解析失败：{e}"
    if not isinstance(loaded, dict):
        return "invalid", {}, None, f"顶层必须是 JSON 对象，实际为 {type(loaded).__name__}"
    type_err = _security_config_type_error(loaded)
    if type_err:
        return "invalid", {}, None, type_err
    after = _file_signature(path)
    if prev is not None and after is not None and prev != after and prev[0] and after[0]:
        # 读取期间文件又变化：保留旧指纹，下次检查再次重载，避免把读到一半的内容当稳定版本
        sig = prev
    elif after is not None:
        sig = after
    else:
        sig = prev if prev is not None else (True, 0, 0, 0)
    if not sig[0] and prev is not None and prev[0]:
        sig = prev  # 读取后文件被删：保留存在指纹，下次检查重载为空配置
    return "ok", loaded, sig, ""


def _db_config_state():
    """读 DB 密钥环（grape_t_security_keyring）状态：ok/absent/error/unavailable。

    性能：稳态每个轮询周期只做一次按 key_name 的轻量查询；
    密文与已加载的 ``_config_sig`` 相同则直接复用内存配置，不重复 AES 解密/JSON 解析。
    延迟导入避免 kernel 模块导入期触发 DB/连接初始化；DB 不可用或未建表时
    返回 unavailable，由调用方回退 security.json（滚动升级/回滚兼容）。
    """
    try:
        from src.kernel import security_keyring_store as _store
        state, raw, err = _store.read_raw_state()
    except Exception as e:  # noqa: BLE001
        return "unavailable", None, "", f"{type(e).__name__}: {e}"
    if state != "ok":
        return state, None, raw, err
    if _config is not None and _loaded_storage == "db" and _config_sig == raw:
        return "ok", _config, raw, ""
    try:
        cfg = _store.decode_config(raw)
    except Exception as e:  # noqa: BLE001
        return "error", None, raw, str(e)
    if not isinstance(cfg, dict):
        return "error", None, raw, f"DB 密钥环根必须是 JSON 对象，实际为 {type(cfg).__name__}"
    type_err = _security_config_type_error(cfg)
    if type_err:
        return "error", None, raw, type_err
    return "ok", cfg, raw, ""


def _publish_config(loaded: dict, sig, path: str, storage: str) -> None:
    global _config, _config_sig, _loaded_config, _loaded_path, _loaded_storage
    _clear_pool_parse_caches()
    _config = loaded
    _config_sig = sig
    _loaded_config = loaded
    _loaded_path = path
    _loaded_storage = storage


def _load():
    """加载安全配置（DB 加密密钥环优先，无 DB 行时回退 security.json）。

    - DB 有 mgmt 表 ``grape_t_security_keyring`` 行且可解密：以 DB 为唯一权威源，按密文串
      变化自动重载；DB 读取/解密异常时保留上次成功配置，避免降级。
    - DB 无该行/DB 不可用：保持原 security.json 行为（模块缓存 + 文件指纹 TTL +
      last-known-good）。
    """
    global _config, _config_sig, _loaded_config, _loaded_path, _last_check, _loaded_storage
    cfg = _config
    if cfg is not None:
        if cfg is not _loaded_config:
            return cfg
        ttl = _DB_RELOAD_CHECK_SECONDS if _loaded_storage == "db" else _RELOAD_CHECK_SECONDS
        if (_SECURITY_CONFIG_PATH == _loaded_path
                and time.monotonic() - _last_check < ttl):
            return cfg
    with _load_lock:
        cfg = _config
        if cfg is not None and cfg is not _loaded_config:
            return cfg
        now = time.monotonic()
        path = _SECURITY_CONFIG_PATH
        ttl = _DB_RELOAD_CHECK_SECONDS if _loaded_storage == "db" else _RELOAD_CHECK_SECONDS
        if (cfg is not None and path == _loaded_path
                and now - _last_check < ttl):
            return cfg
        _last_check = now
        # 1) DB 密钥环优先（唯一真源）
        db_state, db_cfg, db_raw, db_err = _db_config_state()
        if db_state == "ok" and db_cfg is not None:
            if (cfg is not None and path == _loaded_path
                    and _loaded_storage == "db" and db_raw == _config_sig):
                return cfg
            _publish_config(db_cfg, db_raw, path, "db")
            return db_cfg
        if db_state in ("error", "unavailable") and cfg is not None and _loaded_storage == "db":
            # DB 抖动/解密失败：保留上次成功 DB 配置，下一轮重试；不降级回开发默认。
            _warn_config_failure_keep_old(f"db {db_state}: {db_err}")
            return cfg
        # 2) 旧文件源
        sig = _file_signature(path)
        if (cfg is not None and path == _loaded_path and _loaded_storage == "file"
                and sig is not None and sig == _config_sig):
            return cfg
        if sig is None and cfg is not None:
            _warn_load_problem(path, "文件状态检查失败（stat）", kept=True)
            return cfg
        status, loaded, new_sig, reason = _read_security_config(path)
        if status == "ok":
            _publish_config_locked(path, loaded, new_sig)
            return loaded
        if cfg is not None:
            if new_sig is not None:
                _config_sig = new_sig
            _warn_load_problem(path, reason, kept=True)
            return cfg
        if status == "missing":
            _publish_config_locked(path, {}, new_sig)
            return {}
        _warn_load_problem(path, reason, kept=False)
        return {}


def reload():
    """强制重读权威安全配置（DB 密钥环优先，其次 security.json）；成功才替换，失败保留 last-known-good。"""
    global _config_sig, _last_check
    with _load_lock:
        _config_sig = None
        _last_check = 0.0
    return _load()


def reload_if_changed() -> bool:
    """忽略 TTL 立即检查权威安全配置是否变化；变化则重载并返回 True。

    DB 密钥环行存在时以 DB 密文串变化判定；无 DB 行/DB 不可用时保持旧文件指纹判定；
    失败时保留 last-known-good 并告警。False 表示未变或配置为外部注入。
    """
    global _config, _config_sig, _loaded_config, _loaded_path, _last_check, _loaded_storage
    with _load_lock:
        cfg = _config
        if cfg is not None and cfg is not _loaded_config:
            return False  # 外部注入：不参与热重载
        path = _SECURITY_CONFIG_PATH
        _last_check = time.monotonic()
        db_state, db_cfg, db_raw, db_err = _db_config_state()
        if db_state == "ok" and db_cfg is not None:
            if (cfg is not None and path == _loaded_path
                    and _loaded_storage == "db" and db_raw == _config_sig):
                return False
            _publish_config(db_cfg, db_raw, path, "db")
            return True
        if db_state in ("error", "unavailable") and cfg is not None and _loaded_storage == "db":
            _warn_config_failure_keep_old(f"db {db_state}: {db_err}")
            return False
        sig = _file_signature(path)
        if (cfg is not None and path == _loaded_path and _loaded_storage == "file"
                and sig is not None and sig == _config_sig):
            return False
        status, loaded, new_sig, reason = _read_security_config(path)
        if status == "ok":
            _publish_config_locked(path, loaded, new_sig)
            return True
        if cfg is not None:
            if new_sig is not None:
                _config_sig = new_sig
            _warn_load_problem(path, reason, kept=True)
            return True
        if status == "missing":
            _publish_config_locked(path, {}, new_sig)
            return True
        _warn_load_problem(path, reason, kept=False)
        return True


def get_security_storage() -> str:
    """当前安全配置权威存储：``db``（grape_t_security_keyring 可解密）或 ``file``。"""
    state, _cfg, _raw, _err = _db_config_state()
    return "db" if state == "ok" else "file"


def get_db_security_snapshot():
    """轮换组件用：返回 (state, cfg, raw, error)，state=ok/absent/error/unavailable。"""
    return _db_config_state()


def read_db_security_config() -> dict | None:
    """轮换组件用：读取 DB 密钥环配置；无行/不可用/错误返回 None。"""
    state, cfg, _raw, _err = _db_config_state()
    if state == "ok" and cfg is not None:
        return cfg
    return None


def write_db_security_config(cfg: dict) -> None:
    """轮换组件用：加密写回 DB 密钥环并热重载；失败抛异常。"""
    from src.kernel import security_keyring_store as _store
    _store.write_config(cfg)
    reload()


def get_security_config_path() -> str:
    """当前读取的 security.json 路径（测试可 monkeypatch ``_SECURITY_CONFIG_PATH``）。"""
    return _SECURITY_CONFIG_PATH


def get_env() -> str:
    """生产环境标识。security.json env 字段 > 默认 development。

    判定依据仅两个来源，均为 security.json：
    - 文件不存在（或空 {}）→ "development"（开发/测试）；
    - 文件存在且 env 字段为字面 "production" → "production"。
    其他写法（prod/test/`PRODUCTION`/空字符串）都不算生产；字段类型异常按空值处理
    （文件读取路径已由类型校验拦截，直接注入的 _config 也不抛 AttributeError）。
    """
    cfg = _load()
    raw = cfg.get("env", "") if isinstance(cfg, dict) else ""
    val = raw.strip().lower() if isinstance(raw, str) else ""
    if val:
        return val
    return "development"


def is_production() -> bool:
    """是否生产环境。"""
    return get_env() == "production"


# ===== dev 信封签发禁令（Issue #4367 B：写入侧 fail-closed）=====
# 事故：security.json 缺失/env 误配让 is_production() 恒 False，两道「生产拒 dev」
# 守卫全部旁路 → 生产进程持续签发 kid=dev 信封（内置公开常量，等价弱密钥加密），
# 执行侧解不开 → 空 env 静默降级（每小时 52 个任务拿不到下发凭据）。
# 因此「是否允许签发 dev 信封」收敛为显式开关（默认关）+ 判据叠加：
# 不再单看 is_production()，目标库 DSN/env 命中 prod、进程在 prod 主机同样禁止。

#: 显式放行开关（应急用）：默认关。仅在生产判据命中时起作用——判据未命中（开发/
#: 测试）dev 信封照常可用，判据命中时必须显式置 1 才放行，不再有静默签发。
ALLOW_DEV_ENVELOPE_ENV = "GRAPE_ALLOW_DEV_ENVELOPE"

#: 显式 prod 主机标记（A 项运维口径）：部署单元在 prod 主机上启动时设置。
PROD_HOST_ENV = "GRAPE_HOST_ENV"

# prod 标记匹配：词边界内含 prod/production（大小写不敏感）。
# `grape_prod_runtime`、`prod-db-01`、`production` 命中；`productbox`/`reproduction`
# /`grape_dev_runtime` 不误伤（"prod" 后紧跟字母即不算）。
_PROD_MARKER_RE = re.compile(r"(?<![a-z0-9])prod(?:uction)?(?![a-z0-9])")


def _has_prod_marker(value: str) -> bool:
    return bool((value or "").strip()) and bool(_PROD_MARKER_RE.search(value.lower()))


def allow_dev_envelope() -> bool:
    """显式开关：是否允许签发 dev 信封（默认关，仅生产判据命中时生效）。"""
    return os.environ.get(ALLOW_DEV_ENVELOPE_ENV, "").strip().lower() in ("1", "true", "yes", "on")


#: MySQL 连接配置文件，与 src/kernel/mysql_compat.py 的 mysql_config() 同源。
#: 直接读 JSON 而不 import mysql_compat：后者在模块顶层 import pymysql，security_config
#: 是 kernel 底层配置模块，不能因为数据库驱动缺失/环状依赖而拖垮启动。
_DB_BACKEND_CONFIG_PATH = os.path.join(CONFIG_DIR, "db-backend.json")


def _db_backend_config_prod_hits(cfg) -> list[str]:
    """configs/db-backend.json 的 MySQL 连接身份命中 prod 的证据。"""
    mysql = cfg.get("mysql") if isinstance(cfg, dict) else None
    if not isinstance(mysql, dict):
        return []
    hits = []
    for field in ("host", "database"):
        val = mysql.get(field)
        if isinstance(val, str) and _has_prod_marker(val):
            hits.append(f"configs/db-backend.json mysql.{field} 命中 prod")
    return hits


def _db_backend_file_prod_hits() -> list[str]:
    """读 configs/db-backend.json 判 prod；文件缺失/坏 JSON 不影响其它判据。"""
    try:
        if not os.path.isfile(_DB_BACKEND_CONFIG_PATH):
            return []
        with open(_DB_BACKEND_CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as e:  # noqa: BLE001 - 判据收集不得因配置损坏而中断
        log.warning("生产判据跳过 db-backend.json：%s 读取失败（%s）", _DB_BACKEND_CONFIG_PATH, e)
        return []
    return _db_backend_config_prod_hits(cfg)


def _target_db_prod_hits() -> list[str]:
    """目标库判据：能写 agent_tasks.env_extra 的进程所连库的 DSN/env 命中 prod。

    覆盖单库（DEVOPS_DB_* 与 DEVOPS_DB_URL）与三库拓扑（GRAPE_DSN_* / GRAPE_<域>_DB_NAME）；
    连接还可来自 configs/db-backend.json（mysql.host / mysql.database），一并计入。
    引擎侧无 security.json 的单元只要连着生产库（`grape_prod_runtime` 等）即可被识别，
    不依赖那份可能缺失/误配的 security.json——这正是 #4367 的实际事故形态。
    """
    hits = []
    for name in ("GRAPE_DSN_RUNTIME", "GRAPE_DSN_MGMT", "GRAPE_DSN_INSIGHT",
                 "DEVOPS_DB_URL", "DEVOPS_DB_NAME", "GRAPE_RUNTIME_DB_NAME",
                 "DEVOPS_DB_HOST", "DEVOPS_DB_PATH"):
        val = (os.environ.get(name, "") or "").strip()
        if val and _has_prod_marker(val):
            hits.append(f"{name} 命中 prod")
    hits += _db_backend_file_prod_hits()
    return hits


def _prod_host_hits() -> list[str]:
    """prod 主机判据：显式 GRAPE_HOST_ENV 标记，或引擎主机标识带 prod 段。"""
    hits = []
    marker = (os.environ.get(PROD_HOST_ENV, "") or "").strip().lower()
    if marker in ("prod", "production"):
        hits.append(f"{PROD_HOST_ENV}={marker}")
    host = ""
    try:
        from src.kernel.host_identity import engine_host
        host = (engine_host() or "").strip()
    except Exception:
        host = ""
    if host and _has_prod_marker(host):
        hits.append(f"host={host} 命中 prod")
    return hits


def dev_envelope_forbidden_reasons() -> list[str]:
    """生产判据收集（B：判据叠加，不单看 is_production()）。返回证据清单。"""
    reasons = []
    if is_production():
        reasons.append("security.json env=production")
    reasons += _target_db_prod_hits()
    reasons += _prod_host_hits()
    return reasons


def forbid_dev_envelope_reason() -> str:
    """dev 信封签发禁令（单一事实源）：命中任一生产判据且未显式放行 → 返回原因串；允许则返回空串。

    消费方：get_credential_keys 的 dev 常量回落、credential_crypto 的密钥环/明文降级/
    签发路径。语义见 ALLOW_DEV_ENVELOPE_ENV：判据命中时默认拒绝（fail-closed），
    显式置 GRAPE_ALLOW_DEV_ENVELOPE=1 才放行；开发/测试（判据未命中）行为不变。
    """
    if allow_dev_envelope():
        return ""
    return "; ".join(dev_envelope_forbidden_reasons())


# ===== 凭据信封 KDF（密钥分离 + 域分隔）=====
# 旧路径：AES-256-GCM 密钥 = sha256(JWT_SECRET)（单轮、无盐、无域分隔），
# 后果是 JWT_SECRET 同时是 token 签名密钥与全部存量凭据的加密密钥。
# 新路径：HKDF-SHA256(ikm=JWT_SECRET, salt=安装级盐, info=域标签) → 32 字节独立子密钥；
# 生产判据命中时直接禁止派生（凭据密钥必须显式配置且与 JWT_SECRET 无关）。

#: 新派生 kid 前缀（HKDF v2）。``hkdf2-<8hex>`` 的 hex 是派生密钥字节的指纹，
#: 与早期的 ``derived-<8hex>``（sha256 单轮）互不认识，避免不同 KDF 的密文串味。
DERIVED_KID_PREFIX = "hkdf2-"

#: 历史 kid（只读兼容，不得再签发）：无版本 ``derived`` 与 ``derived-<8hex>``（sha256 单轮）。
LEGACY_DERIVED_KID = "derived"

#: KDF 域分隔标签：与 JWT 签名/其它用途分开，同一份 ikm 不会派生出可复用的同一字节串。
CREDENTIAL_KDF_INFO=b"grape/credential-envelope/v2/aes-256-gcm"

#: 默认盐（security.json ``credential_kdf_salt`` 可覆盖为安装级随机串）。
#: 盐不是秘密，作用是让「同一起源密钥 + 不同安装」派生不出同一密钥，并阻断跨用途字典法。
CREDENTIAL_KDF_SALT=b"grape/credential-envelope/v2"

#: 应急放行开关：判据命中生产时仍允许从 JWT_SECRET 派生凭据密钥（仅迁移窗口用，默认关）。
ALLOW_DERIVED_KEY_ENV = "GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY"


def allow_derived_credential_key() -> bool:
    """显式放行「凭据密钥由 JWT_SECRET 派生」（默认关；仅迁移窗口应急）。"""
    return os.environ.get(ALLOW_DERIVED_KEY_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def _kdf_salt() -> bytes:
    """安装级盐：security.json credential_kdf_salt > 应用级默认盐。"""
    cfg = _load()
    raw = cfg.get("credential_kdf_salt", "") if isinstance(cfg, dict) else ""
    raw = raw.strip() if isinstance(raw, str) else ""
    return raw.encode() if raw else CREDENTIAL_KDF_SALT


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """RFC 5869 HKDF-SHA256（extract + expand），无第三方依赖。

    先用 salt 做 extract 压成 PRK，再用 info 做 expand 派生子密钥——
    与「单轮 sha256(secret)」的区别正是这两步：盐阻断跨安装同密钥，
    info 阻断同 ikm 在不同用途间复用字节。
    """
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


#: 盐指纹钉（pin）文件：启动自检用它发现「credential_kdf_salt 被改」。
KDF_SALT_PIN_ENV = "GRAPE_CREDENTIAL_KDF_SALT_PIN"

#: 最近一次盐指纹不一致的说明（空=一致/未检查）。
_salt_pin_problem = ""


def kdf_salt_fingerprint() -> str:
    """当前盐的指纹（不是盐本身，可安全写日志）。"""
    return hashlib.sha256(_kdf_salt()).hexdigest()[:16]


def _kdf_salt_pin_path() -> str:
    raw = os.environ.get(KDF_SALT_PIN_ENV, "").strip()
    if raw:
        return raw
    try:
        from src.kernel.config import WORKSPACE_DIR
        return os.path.join(WORKSPACE_DIR, "data", ".credential_kdf_salt.pin")
    except Exception:
        return ""


def check_kdf_salt_pin() -> str:
    """启动自检：盐指纹与首次派生时记录的不一致 → 返回说明；一致/首次 → ""。

    首次调用写入当前指纹（老部署没有 pin 时以当前盐为准，只保护之后的改动）；
    不一致时只告警不退出——显式 credential_keys 不受盐影响，靠派生读旧 hkdf2
    信封的部署才会解不开，必须让运维看见。
    """
    global _salt_pin_problem
    path = _kdf_salt_pin_path()
    if not path:
        return ""
    fp = kdf_salt_fingerprint()
    try:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as _pf:
                pinned = _pf.read().strip()
            if pinned and pinned != fp:
                msg = ("credential_kdf_salt 与首次派生时不一致（pin=%s，current=%s）："
                       "已存在的 hkdf2- 信封会变成未知 kid、解不开。"
                       "如已迁移到显式 credential_keys 且无 hkdf2 残留，可删除 %s 或忽略；"
                       "否则请把盐改回原值。" % (pinned, fp, path))
                _salt_pin_problem = msg
                log.warning(msg)
                return msg
            return ""
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(fp + "\n")
        return ""
    except OSError as e:
        log.warning("credential_kdf_salt pin 读写失败（%s）：%s", path, e)
        return ""


def credential_key_from_jwt_secret(jwt_secret: str) -> bytes:
    """新路径派生：HKDF-SHA256（32 字节）。"""
    return _hkdf_sha256(jwt_secret.encode(), _kdf_salt(), CREDENTIAL_KDF_INFO)


def legacy_credential_key_from_jwt_secret(jwt_secret: str) -> bytes:
    """历史路径派生：sha256(JWT_SECRET) 单轮——**只用于解密存量密文**，不得再签发。"""
    return hashlib.sha256(jwt_secret.encode()).digest()


def derived_credential_key_for_kid(kid: str) -> bytes | None:
    """按 kid 归位「由 JWT_SECRET 派生」的密钥（读侧兼容 / 迁移用）。

    支持三类历史 kid，解不开就返回 None（调用方按 unknown kid 处理）：

    - ``hkdf2-<8hex>``：新 HKDF 派生，指纹必须与 kid 后缀一致；
    - ``derived-<8hex>``：旧 sha256 派生（版本化前身），指纹必须一致；
    - ``derived``：更早的无版本 kid，密钥字节无从校验，只能交给 AES-GCM 认证失败兜底。

    该函数**不改任何缓存/状态**，可被迁移脚本直接调用；返回的字节只用于解密，
    签发侧永远走 :func:`get_credential_keys` / credential_crypto 的密钥环。
    """
    secret = os.environ.get("JWT_SECRET", "")
    if not secret:
        if kid and get_jwt_secret_keys():
            _warn_env_secret_missing_once()
        return None
    if not kid:
        return None
    if kid.startswith(DERIVED_KID_PREFIX):
        key = credential_key_from_jwt_secret(secret)
        if key.hex()[:8] != kid[len(DERIVED_KID_PREFIX):]:
            return None
        return key
    if kid.startswith(LEGACY_DERIVED_KID + "-"):
        key = legacy_credential_key_from_jwt_secret(secret)
        if key.hex()[:8] != kid[len(LEGACY_DERIVED_KID) + 1:]:
            return None
        return key
    if kid == LEGACY_DERIVED_KID:
        return legacy_credential_key_from_jwt_secret(secret)
    return None


def get_jwt_secret_keys() -> str:
    """JWT 密钥池。security.json jwt.secret_keys > 空（jwt_utils 内部 fallback 到 JWT_SECRET）。"""
    return _secret_config_field("jwt", "secret_keys")


def get_jwt_kid_current() -> str:
    """当前签发密钥 kid。security.json jwt.kid_current > 空。"""
    return _secret_config_field("jwt", "kid_current")


def _secret_config_field(block_name: str, field: str) -> str:
    """读取 security.json 中密钥块的字符串字段；缺失/空/类型异常统一返回空串。"""
    cfg = _load()
    block = cfg.get(block_name) if isinstance(cfg, dict) else None
    if not isinstance(block, dict):
        return ""
    val = block.get(field, "")
    return val.strip() if isinstance(val, str) else ""


def get_admin_jwt_secret_keys() -> str:
    """管理端 JWT 密钥池。security.json admin_jwt.secret_keys（kid:secret 逗号分隔）> 空。"""
    return _secret_config_field("admin_jwt", "secret_keys")


def get_admin_jwt_kid_current() -> str:
    """管理端当前签发 kid。security.json admin_jwt.kid_current > 空。"""
    return _secret_config_field("admin_jwt", "kid_current")


def get_llm_broker_secret_keys() -> str:
    """LLM broker 票据 HMAC 密钥池。security.json llm_broker.secret_keys > 空。"""
    return _secret_config_field("llm_broker", "secret_keys")


def get_llm_broker_kid_current() -> str:
    """LLM broker 当前签发 kid。security.json llm_broker.kid_current > 空。"""
    return _secret_config_field("llm_broker", "kid_current")


def get_credential_keys() -> str:
    """凭据加密密钥。security.json credential_keys > 从 JWT_SECRET 派生 > 默认测试密钥。

    Issue #3054 P1-3（只加可观测性，不改派生语义）：JWT_SECRET 兜底派生出的 kid 恒为
    ``derived``——两台主机 JWT_SECRET 不同时 kid 相同、密钥字节不同，密文跨主机解不开
    而 kid 对不上号，是"Decrypt failed: 空异常 + 静默回落旧密钥环存储"的根因。兜底路径打一次
    WARNING，让"没配 credential_keys"在日志里可见。

    安全加固（密钥分离 + KDF 升级，2026-12-19）
    ------------------------------------------
    旧实现把 ``sha256(JWT_SECRET)`` 直接当 AES-256-GCM 密钥：
      ① 密钥未分离——同一份 JWT_SECRET 既签 token 又开凭据库，泄露一次全盘皆输
         （读 /proc/1/environ 拿到 JWT_SECRET 即可解密 sessions.db 里的 bot token/PAT）；
      ② KDF 过弱——单轮 sha256、无盐、无域分隔，且输入可预测（HS256 密钥就是字符串）。
    现在：
      * 派生路径改用 HKDF-SHA256（extract + expand，带盐与 info 域分隔），
        kid 前缀 ``hkdf2-<8hex>``，与 JWT 签名用途在密码学上彻底分离；
      * 判据命中生产（prod 库 DSN / prod 主机 / security.json env=production）时
        **不再允许**派生：凭据密钥必须是与 JWT_SECRET 无关的独立密钥，
        否则拒绝签发（fail-closed）。应急放行：显式 ``GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY=1``；
      * 历史 kid（``derived`` / ``derived-<8hex>`` / ``dev``）仍可按需解密（只读兼容，
        见 :func:`derived_credential_key_for_kid`），存量数据用
        ``scripts/migrations/011_rewrap_derived_credential_envelopes.py`` 重封到独立密钥。
    存量迁移完成后（含 JSON 列里内嵌的信封），生产侧凭据密文与 JWT_SECRET 无推导关系。
    注意本函数只读 **env** 的 ``JWT_SECRET``：若某环境把 JWT 密钥只放在
    ``security.json``（``jwt.secret_keys``），历史 derived 信封在这里会归位失败，
    迁移前必须把 JWT_SECRET 补进启动环境（见 :func:`derived_credential_key_for_kid`）。
    """
    cfg = _load()
    raw_val = cfg.get("credential_keys", "") if isinstance(cfg, dict) else ""
    val = raw_val.strip() if isinstance(raw_val, str) else ""
    if val:
        return val
    # 兜底：从 JWT_SECRET 派生 32 字节密钥（HKDF-SHA256；生产判据命中时拒绝派生）
    jwt_secret = os.environ.get("JWT_SECRET", "")
    if jwt_secret and len(jwt_secret) >= 32:
        # 不能用 forbid_dev_envelope_reason()：它在 GRAPE_ALLOW_DEV_ENVELOPE=1 时返回空串，
        # 会连带把「禁止派生」也放行（一个开关串到两个禁令上）。这里直接用原始判据清单，
        # 只有 GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY 才能放过派生（2026-12-19 review）。
        _forbidden = "; ".join(dev_envelope_forbidden_reasons())
        if _forbidden and not allow_derived_credential_key():
            raise RuntimeError(
                "凭据密钥不得由 JWT_SECRET 派生（同一份密钥既签 token 又开凭据 = "
                "JWT_SECRET 一泄露，全部存量凭据可解密）。生产判据命中："
                f"{_forbidden}。请在 configs/security.json 显式配置与 JWT_SECRET 无关的 "
                "credential_keys=\\\"<kid>:<base64-32B>\\\"；应急放行需显式设置 "
                f"{ALLOW_DERIVED_KEY_ENV}=1（仅用于迁移窗口）。"
            )
        _warn_derived_keys_once()
        derived = credential_key_from_jwt_secret(jwt_secret)
        # kid 必须能区分密钥字节：两台主机 JWT_SECRET 不同时，旧 kid "derived" 相同、
        # 密钥不同 → 解不开却看不出原因（2026-11-22 gitee rc 毒行事故）。
        # 版本化后，异主机的行 kid 互不认识 → 归为 unknown kid → 视为不可用、回落下一档，
        # 而不是把一次配置差异升级成流水线硬失败。
        kid = DERIVED_KID_PREFIX + derived.hex()[:8]
        return kid + ":" + base64.b64encode(derived).decode()
    # 兜底到内置 dev 常量：该密钥是公开常量，等于明文存凭据，且 worker 侧
    # （配有 credential_keys 的进程）根本解不开 → 任务信封全废。
    # 生产环境直接拒绝，让故障在入队时可见，而不是写下一条注定跑不起来的任务。
    # Issue #4367 B：拒绝条件从 is_production() 扩展为禁令（判据叠加：目标库
    # DSN/env 命中 prod、进程在 prod 主机同样算）——security.json 缺失/误配
    # 导致 is_production() 恒 False 时，连着生产库的进程不再静默回落 dev 常量。
    _forbidden = forbid_dev_envelope_reason()
    if _forbidden:
        raise RuntimeError(
            "credential_keys 未配置且 JWT_SECRET 不足 32 字节：拒绝回落到内置 dev 密钥"
            "（公开常量，等价于明文存凭据）。生产判据命中："
            f"{_forbidden}。请在 configs/security.json 配置 "
            "credential_keys=\"<kid>:<base64-32B>\"；应急放行需显式设置 "
            f"{ALLOW_DEV_ENVELOPE_ENV}=1（Issue #4367 B）。"
        )
    _warn_dev_keys_once()
    return "dev:MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="


_derived_warned = False
_dev_warned = False
_env_secret_warned = False


def _warn_env_secret_missing_once() -> None:
    """security.json 有 jwt.secret_keys、但进程 env 没有 JWT_SECRET 时打一次 WARNING。

    历史 derived 信封只能按 env 的 JWT_SECRET 归位；不提示的话，迁移脚本会把
    「本进程拿不到 JWT_SECRET」误归因成「历史上换过 JWT_SECRET」。
    """
    global _env_secret_warned
    if _env_secret_warned:
        return
    _env_secret_warned = True
    log.warning("历史 derived 凭据信封无法归位：本进程 env 没有 JWT_SECRET，"
                "而 security.json 配了 jwt.secret_keys（本函数不读该密钥池，"
                "无法判断历史派生用的是哪一份）。迁移/兼容解密前请把 JWT_SECRET "
                "补进启动环境（set -a && . /etc/grape/grape.env && set +a）；"
                "此时「解不开」不等于「换过密钥」。")


def _warn_derived_keys_once() -> None:
    global _derived_warned
    if _derived_warned:
        return
    _derived_warned = True
    log.warning("credential_keys 未配置：凭据密钥由 JWT_SECRET 经 HKDF-SHA256 派生"
                "（kid=hkdf2-<8hex>，随密钥字节变化）。该路径与 JWT 签名密钥同源——"
                "JWT_SECRET 泄露即可解密存量凭据；生产判据下已被拒绝。"
                "多主机 JWT_SECRET 不一致时异主机的行会归为 unknown kid，按「不可用 → 回落」处理。"
                "请在 security.json 配置与 JWT_SECRET 无关的 credential_keys（kid:base64, ...），"
                "并用 scripts/migrations/011_rewrap_derived_credential_envelopes.py 重封存量。")


def _warn_dev_keys_once() -> None:
    global _dev_warned
    if _dev_warned:
        return
    _dev_warned = True
    log.error("credential_keys 未配置且无 JWT_SECRET：改用内置 dev 密钥（公开常量）。"
              "写到库里的 enc:v1:dev:* 信封，配置了 credential_keys 的 worker 解不开，"
              "任务会以空 env 运行（症状：秒级失败 workspace baseline mismatch / "
              "reason=head_unreachable）。请立即配置 configs/security.json 的 credential_keys。")


#: 内置 dev 公钥常量（与 get_credential_keys 的 dev 兜底一致）；公开可知，禁止用于独立签发。
DEV_CREDENTIAL_KEY = b"0" * 32
_CREDENTIAL_KID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _credential_kid_error(kid: str) -> str:
    """凭据 kid 合法性：去空白后非空且仅含字母/数字/_ . -；返回错误文本或空串。"""
    if not isinstance(kid, str) or not kid:
        return "kid 为空"
    if not _CREDENTIAL_KID_RE.fullmatch(kid):
        return f"kid 含非法字符（仅允许字母、数字、_ . -）：{kid!r}"
    return ""


def _parse_credential_key_ring_checked(keys: str) -> tuple[list[tuple[str, bytes]], str]:
    """严格解析 credential_keys：返回 ([(kid, key)], error)。

    kid 先去空白，再要求非空且匹配 ``^[A-Za-z0-9_.-]+$``；密钥必须是 32 字节 base64。
    任意一项非法即整体拒绝（返回错误文本），启动门禁与运行时共用同一口径。空项
    （逗号间空白）跳过；空环返回 ([], "")，由调用方按未配置处理。
    """
    if not isinstance(keys, str):
        return [], "credential_keys 必须是字符串"
    parsed: list[tuple[str, bytes]] = []
    for idx, pair in enumerate(keys.split(","), start=1):
        item = pair.strip()
        if not item:
            continue
        if ":" not in item:
            return [], f"credential_keys 第 {idx} 项缺少 kid: 格式（应为 kid:base64key）"
        kid_part, kb = item.split(":", 1)
        kid = kid_part.strip()
        kerr = _credential_kid_error(kid)
        if kerr:
            return [], f"credential_keys 第 {idx} 项 {kerr}"
        try:
            raw = base64.b64decode(kb.strip())
        except Exception:
            return [], f"credential_keys[{kid}] 密钥不是合法 base64"
        if len(raw) != 32:
            return [], f"credential_keys[{kid}] 密钥不是合法 32 字节 base64（解码后 {len(raw)} 字节）"
        parsed.append((kid, raw))
    return parsed, ""


def _parse_credential_key_ring(keys: str) -> list[tuple[str, bytes]]:
    """兼容包装：返回严格解析通过的 [(kid, key)]；非法项由 checked 调用方报错。"""
    parsed, _err = _parse_credential_key_ring_checked(keys)
    return parsed


def _ring_kid_family(kid: str) -> str:
    """凭据密钥 kid 家族：dev / derived（含 derived-、hkdf2-）/ independent。

    kid 先去空白再判家族，避免 ``"dev "`` 之类伪装成 independent；空 kid 归
    independent，由解析/调用方拒绝，不在此处吞掉。
    """
    k = kid.strip() if isinstance(kid, str) else ""
    if k == "dev":
        return "dev"
    if (k == LEGACY_DERIVED_KID or k.startswith(LEGACY_DERIVED_KID + "-")
            or k.startswith(DERIVED_KID_PREFIX)):
        return "derived"
    return "independent"


def _jwt_key_material_candidates() -> list[tuple[str, bytes]]:
    """独立签发 kid 不得复用的 JWT 侧密钥材料：[(命中说明, 字节)]。

    env JWT_SECRET 与 security.json jwt.secret_keys 里同一份密钥可能被当成凭据密钥
    复用：原文恰为 32 字节、base64 解码为 32 字节，或 sha256/HKDF 派生。
    """
    candidates: list[tuple[str, bytes]] = []
    jwt_secret = os.environ.get("JWT_SECRET", "") or ""
    if jwt_secret:
        _raw = jwt_secret.encode("utf-8")
        if len(_raw) == 32:
            candidates.append(("JWT_SECRET 原文字节相同", _raw))
        try:
            _b64 = base64.b64decode(jwt_secret)
        except Exception:
            _b64 = b""
        if len(_b64) == 32:
            candidates.append(("JWT_SECRET base64 解码后的 32 字节相同", _b64))
        candidates.append(("JWT_SECRET 的派生结果相同（sha256(JWT_SECRET)）",
                           legacy_credential_key_from_jwt_secret(jwt_secret)))
        candidates.append(("JWT_SECRET 的派生结果相同（HKDF(JWT_SECRET, credential_kdf_salt)）",
                           credential_key_from_jwt_secret(jwt_secret)))
    for kid, secret in _jwt_secret_pool().items():
        _source = f"security.json jwt.secret_keys（kid={kid}）"
        _raw = secret.encode("utf-8")
        if len(_raw) == 32:
            candidates.append((f"{_source} 原文字节相同", _raw))
        try:
            _b64 = base64.b64decode(secret)
        except Exception:
            _b64 = b""
        if len(_b64) == 32:
            candidates.append((f"{_source} base64 解码后的 32 字节相同", _b64))
        candidates.append((f"{_source} 的派生结果相同（sha256(secret)）",
                           legacy_credential_key_from_jwt_secret(secret)))
        candidates.append((f"{_source} 的派生结果相同（HKDF(secret, credential_kdf_salt)）",
                           credential_key_from_jwt_secret(secret)))
    return candidates


def _credential_material_candidates() -> list[tuple[str, bytes]]:
    """独立凭据密钥禁止复用的全部材料：JWT 侧材料 + 内置 dev 公钥常量。"""
    candidates = _jwt_key_material_candidates()
    candidates.append(("内置 dev 公钥（公开常量 b\"0\"*32）相同", DEV_CREDENTIAL_KEY))
    return candidates


def credential_key_material_error_for(kid: str, key: bytes) -> str:
    """独立凭据 kid 的密钥材料不得复用 JWT 侧密钥或内置 dev 公钥。

    供 credential_crypto / 011 运行时与迁移路径调用。``dev`` / ``derived``（含
    ``derived-*``、``hkdf2-*``）家族返回空串——它们不参与生产签发，由调用方按
    legacy/应急开关处理；``independent`` 家族命中 env JWT_SECRET 原文(32B)/sha256/
    HKDF、jwt.secret_keys 原文(32B)/base64(32B)/sha256/HKDF，或内置 dev 公钥
    ``b"0"*32`` 时返回可操作错误文本；未命中返回空串。kid 先 strip 再判家族。
    """
    kid_norm = kid.strip() if isinstance(kid, str) else ""
    if _ring_kid_family(kid_norm) != "independent":
        return ""
    if not isinstance(key, (bytes, bytearray)):
        return f"凭据密钥 kid={kid_norm or '?'} 材料类型无效：需 32 字节原始密钥"
    key_bytes = bytes(key)
    if len(key_bytes) != 32:
        return ""
    for phrase, material in _credential_material_candidates():
        if hmac.compare_digest(key_bytes, material):
            return (
                f"凭据密钥 kid={kid_norm or '?'} 与 {phrase}：这不是独立密钥，"
                "持有 JWT 侧密钥即可解密全部凭据。请改用与 JWT_SECRET、"
                "jwt.secret_keys、内置 dev 公钥无关的随机 32 字节密钥写入 security.json "
                "credential_keys，例如 python3 -c \"import base64,secrets; "
                "print('ck1:'+base64.b64encode(secrets.token_bytes(32)).decode())\"。"
            )
    return ""


def _credential_key_material_error(parsed: list[tuple[str, bytes]]) -> str:
    """独立签发 kid 的密钥不得复用 JWT 侧密钥材料或内置 dev 公钥。

    JWT 密钥泄露即可解密同源写出的全部凭据信封，把它换个 kid 名配进 credential_keys
    不算密钥分离；公开的 dev 公钥常量同理。历史 derived/dev 条目只用于解密旧信封、
    不参与签发，回滚期间允许它们留在环里（迁移完成后由 011 重封到独立 kid）。
    """
    for kid, key in parsed:
        if _ring_kid_family(kid) != "independent":
            continue
        err = credential_key_material_error_for(kid, key)
        if err:
            return err
    return ""


def credential_keys_startup_error() -> str:
    """启动门禁用：返回凭据密钥配置错误文本（空串=OK）。

    口径：生产判据（含 prod DSN/主机）命中或 is_production() 为真时，必须配置
    credential_keys，且环内必须有可签发的独立 kid。环内每项 kid 必须去空白后非空且
    仅含字母/数字/_ . -，密钥必须解出 32 字节；任一非法项直接报错。没有独立 kid 时，
    只有环内实际存在的家族与对应应急开关都匹配才放行：dev 只认
    GRAPE_ALLOW_DEV_ENVELOPE，derived / derived-* / hkdf2- 只认
    GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY。另校验独立签发 kid 的材料不得复用 env
    JWT_SECRET（原文 32 字节、sha256/HKDF 派生）、security.json jwt.secret_keys 各
    secret（原文 32 字节、base64 解码 32 字节、sha256/HKDF 派生）或内置 dev 公钥。
    get_credential_keys() 的异常转成可汇总的文本。
    """
    try:
        keys = get_credential_keys()
    except Exception as e:  # noqa: BLE001 - 汇总到 errors 而非裸 traceback
        return f"凭据加密密钥不可用：{e}"
    if not (is_production() or dev_envelope_forbidden_reasons()):
        return ""
    parsed, ring_err = _parse_credential_key_ring_checked(keys)
    if ring_err:
        return ring_err
    if not parsed:
        return "生产环境必须配置凭据加密密钥（security.json credential_keys，格式 kid:base64key）"
    material_error = _credential_key_material_error(parsed)
    if material_error:
        return material_error
    families = {_ring_kid_family(kid) for kid, _key in parsed}
    if "independent" in families:
        return ""
    if "dev" in families and allow_dev_envelope():
        return ""
    if "derived" in families and allow_derived_credential_key():
        return ""
    present = []
    if "dev" in families:
        present.append(f"dev（放行需 {ALLOW_DEV_ENVELOPE_ENV}=1）")
    if "derived" in families:
        present.append(f"derived/derived-*/hkdf2-（放行需 {ALLOW_DERIVED_KEY_ENV}=1）")
    return ("生产判据下凭据密钥环没有独立签发 kid（环内只有 "
            + "、".join(present)
            + "）；请在 security.json 配置独立 credential_keys kid，"
              "或仅在迁移窗口显式开启与环内家族匹配的应急开关 "
              f"{ALLOW_DEV_ENVELOPE_ENV} / {ALLOW_DERIVED_KEY_ENV}")


@lru_cache(maxsize=16)
def _jwt_secret_pool_cached(raw: str) -> tuple[tuple[str, str], ...]:
    """按原始配置串缓存 jwt 池解析（热路径不重复 split/trim）。"""
    if not raw:
        return ()
    pool: dict[str, str] = {}
    for idx, item in enumerate(raw.split(","), start=1):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            kid, secret = item.split(":", 1)
            kid, secret = kid.strip(), secret.strip()
            if kid and secret:
                pool[kid] = secret
            continue
        pool[f"#{idx}"] = item
    return tuple(pool.items())


def _jwt_secret_pool() -> dict[str, str]:
    """security.json jwt.secret_keys → {kid: secret}；无 kid 的裸 secret 记为 ``#<序号>``。

    kid:secret 写法与 jwt_utils._parse_secret_keys 一致；额外接受只写 secret（无冒号）
    的配置：门禁要判断的是 ADMIN_JWT_SECRET 是否复用了池里的密钥，宁可多认一种写法
    也不能漏判。解析结果按原始配置串缓存，reload() 清空。
    """
    return dict(_jwt_secret_pool_cached((get_jwt_secret_keys() or "").strip()))


@lru_cache(maxsize=16)
def _parse_secret_pool_cached(raw: str, label: str) -> tuple[tuple[tuple[str, str], ...], str]:
    """按 (原始配置串, 字段名) 缓存轮换池解析结果；返回不可变条目与错误文本。"""
    pool: dict[str, str] = {}
    for idx, item in enumerate((raw or "").split(","), start=1):
        item = item.strip()
        if not item:
            continue
        if ":" not in item:
            return (), f"{label} 第 {idx} 项缺少 kid: 前缀（格式 kid:secret）"
        kid, secret = item.split(":", 1)
        kid, secret = kid.strip(), secret.strip()
        if not kid or not secret:
            return (), f"{label} 第 {idx} 项 kid 或 secret 为空"
        if kid in pool:
            return (), f"{label} 的 kid 重复：{kid}"
        pool[kid] = secret
    return tuple(pool.items()), ""


def parse_secret_pool(raw: str, label: str) -> tuple[dict[str, str], str]:
    """解析 ``kid:secret,kid2:secret2`` 轮换池；返回 (pool, error)。

    供 admin_jwt / llm_broker 的密钥池复用：条目必须带 kid 与非空 secret，重复 kid
    直接拒绝——轮换池要求 kid 唯一，否则新旧密钥无法区分。解析结果按原始串缓存，
    热路径（每次验签/签发）不再重复 split/trim；reload() 清空。
    """
    items, err = _parse_secret_pool_cached(raw or "", label)
    return dict(items), err


def secret_material_error(secret: str, subject: str, purpose: str, *,
                          jwt_secret: str | None = None,
                          jwt_pool_raw: str | None = None) -> str:
    """密钥材料不得等于 env JWT_SECRET 或 jwt.secret_keys 任一 secret。

    ``purpose`` 写清该密钥的用途（管理员签名 / 票据签名），命中时拼进可操作错误；
    不比较 credential_keys（AES 密钥是 base64 32 字节，与文本 secret 形态不同，由
    credential_keys_startup_error 单独校验其与 JWT 派生结果的关系）。
    ``jwt_secret`` / ``jwt_pool_raw`` 可由调用方传入原始值（运行时缓存按这些原始值
    键控，避免在缓存内再读全局导致键与实际校验输入不一致）；缺省读当前 env/config。
    """
    if not secret:
        return ""
    if jwt_secret is None:
        jwt_secret = (os.environ.get("JWT_SECRET", "") or "").strip()
    if jwt_pool_raw is None:
        jwt_pool = _jwt_secret_pool()
    else:
        jwt_pool = dict(_jwt_secret_pool_cached((jwt_pool_raw or "").strip()))
    if jwt_secret and hmac.compare_digest(secret.encode("utf-8"), jwt_secret.encode("utf-8")):
        return (f"{subject} 与 JWT_SECRET 相同：{purpose}，否则 JWT_SECRET 泄露即可复用；"
                "请另生成随机密钥（≥32 字符）")
    for kid, pool_secret in jwt_pool.items():
        if hmac.compare_digest(secret.encode("utf-8"), pool_secret.encode("utf-8")):
            return (f"{subject} 与 security.json jwt.secret_keys 中的密钥相同（kid={kid}）："
                    f"{purpose}；请另生成随机密钥（≥32 字符）")
    return ""


_ADMIN_PURPOSE = "管理员 token 必须使用与用户 JWT 无关的独立密钥"


def admin_jwt_config_error(admin_pool_raw: str, kid_current: str, admin_env: str,
                           jwt_secret: str, jwt_pool_raw: str,
                           prod_reasons: str = "") -> str:
    """管理端独立签名密钥校验（纯函数，原始输入均为参数）。

    启动门禁与运行时签发/验签共用同一实现：轮换池优先、env 兼容回退；池必须语法
    合法且 ``kid_current`` 命中，池内 secret 与 env 均 ≥32 字符，且不得复用 env
    JWT_SECRET 或 jwt.secret_keys；``prod_reasons`` 非空且池/env 都未配置时拒绝。
    """
    pool_raw = (admin_pool_raw or "").strip()
    kid_cur = (kid_current or "").strip()
    env_secret = (admin_env or "").strip()
    jwt_secret = (jwt_secret or "").strip()
    jwt_pool_raw = (jwt_pool_raw or "").strip()
    if pool_raw:
        pool, err = parse_secret_pool(pool_raw, "admin_jwt.secret_keys")
        if err:
            return err
        if not kid_cur or kid_cur not in pool:
            return ("admin_jwt.kid_current 未配置或不在 admin_jwt.secret_keys 中："
                    "轮换池必须显式指定当前签发 kid")
        for kid, secret in pool.items():
            if len(secret) < 32:
                return f"admin_jwt.secret_keys[{kid}] 过短（至少 32 字符）"
            err = secret_material_error(
                secret, f"admin_jwt.secret_keys[{kid}]", _ADMIN_PURPOSE,
                jwt_secret=jwt_secret, jwt_pool_raw=jwt_pool_raw)
            if err:
                return err
    if env_secret:
        if len(env_secret) < 32:
            return "ADMIN_JWT_SECRET 过短（至少 32 字符）"
        err = secret_material_error(
            env_secret, "ADMIN_JWT_SECRET", _ADMIN_PURPOSE,
            jwt_secret=jwt_secret, jwt_pool_raw=jwt_pool_raw)
        if err:
            return err
    if pool_raw or env_secret:
        return ""
    if not prod_reasons:
        return ""
    return ("生产判据下必须配置管理端独立签名密钥：在 configs/security.json 的 "
            "admin_jwt.secret_keys 写 kid:secret 轮换池并用 kid_current 指定当前 kid，"
            "或设置环境变量 ADMIN_JWT_SECRET（无 kid 轮换）；不得由 JWT_SECRET 或 "
            "credential_keys 派生")


def admin_jwt_startup_error() -> str:
    """启动门禁：管理端 token 独立签名密钥（轮换池优先，env 兼容回退）。

    优先级：security.json ``admin_jwt.secret_keys`` + ``kid_current`` > env
    ``ADMIN_JWT_SECRET``（无 kid 的旧 token 验签仍用 env，故设置了也要通过材料校验）。
    生产判据下两者至少显式配置一项；``secret_keys`` 非空时必须指定合法 ``kid_current``。
    每个 secret ≥32 字符，且不得等于 env JWT_SECRET 或 jwt.secret_keys 任一 secret。
    校验逻辑与运行时共用 :func:`admin_jwt_config_error`。
    """
    return admin_jwt_config_error(
        get_admin_jwt_secret_keys(),
        get_admin_jwt_kid_current(),
        os.environ.get("ADMIN_JWT_SECRET", "") or "",
        os.environ.get("JWT_SECRET", "") or "",
        get_jwt_secret_keys(),
        "; ".join(dev_envelope_forbidden_reasons()),
    )
