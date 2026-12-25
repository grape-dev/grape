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

CONFIG_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "configs"))
_SECURITY_CONFIG_PATH = os.path.join(CONFIG_DIR, "security.json")
_config = None
_config_sig = None
_loaded_config = None
_loaded_path = None
_loaded_storage = "file"
_last_check = 0.0
_load_lock = threading.Lock()
log = logging.getLogger("devops-bot")

_RELOAD_CHECK_SECONDS = 1.0
_DB_RELOAD_MIN_SECONDS = 0.1
_DB_RELOAD_DEFAULT_SECONDS = 1.0
_LOAD_WARN_INTERVAL_SECONDS = 60.0
_last_load_warn = 0.0
_last_load_warn_key = ""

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
    global _last_config_fail_warn
    now = time.monotonic()
    if now - _last_config_fail_warn < _CONFIG_FAIL_WARN_INTERVAL:
        return
    _last_config_fail_warn = now
    log.warning(
        "security DB keyring %s：保留上次成功加载的配置（fail-closed）；下一轮重试", reason)


def _file_signature(path: str):
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return (False, 0, 0, 0)
    except OSError:
        return None
    return (True, st.st_mtime_ns, st.st_size, st.st_ino)


def _clear_pool_parse_caches() -> None:
    for fn in (_parse_secret_pool_cached, _jwt_secret_pool_cached):
        fn.cache_clear()


def _warn_load_problem(path: str, reason: str, *, kept: bool) -> None:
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
        sig = prev
    elif after is not None:
        sig = after
    else:
        sig = prev if prev is not None else (True, 0, 0, 0)
    if not sig[0] and prev is not None and prev[0]:
        sig = prev
    return "ok", loaded, sig, ""


def _db_config_state():
    try:
        from src.kernel import security_keyring_store as _store
        state, raw, err = _store.read_raw_state()
    except Exception as e:
        return "unavailable", None, "", f"{type(e).__name__}: {e}"
    if state != "ok":
        return state, None, raw, err
    if _config is not None and _loaded_storage == "db" and _config_sig == raw:
        return "ok", _config, raw, ""
    try:
        cfg = _store.decode_config(raw)
    except Exception as e:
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
        db_state, db_cfg, db_raw, db_err = _db_config_state()
        if db_state == "ok" and db_cfg is not None:
            if (cfg is not None and path == _loaded_path
                    and _loaded_storage == "db" and db_raw == _config_sig):
                return cfg
            _publish_config(db_cfg, db_raw, path, "db")
            return db_cfg
        if db_state in ("error", "unavailable") and cfg is not None and _loaded_storage == "db":
            _warn_config_failure_keep_old(f"db {db_state}: {db_err}")
            return cfg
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
    global _config_sig, _last_check
    with _load_lock:
        _config_sig = None
        _last_check = 0.0
    return _load()


def reload_if_changed() -> bool:
    global _config, _config_sig, _loaded_config, _loaded_path, _last_check, _loaded_storage
    with _load_lock:
        cfg = _config
        if cfg is not None and cfg is not _loaded_config:
            return False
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
    state, _cfg, _raw, _err = _db_config_state()
    return "db" if state == "ok" else "file"


def get_db_security_snapshot():
    return _db_config_state()


def read_db_security_config() -> dict | None:
    state, cfg, _raw, _err = _db_config_state()
    if state == "ok" and cfg is not None:
        return cfg
    return None


def write_db_security_config(cfg: dict) -> None:
    from src.kernel import security_keyring_store as _store
    _store.write_config(cfg)
    reload()


def get_security_config_path() -> str:
    return _SECURITY_CONFIG_PATH


def get_env() -> str:
    cfg = _load()
    raw = cfg.get("env", "") if isinstance(cfg, dict) else ""
    val = raw.strip().lower() if isinstance(raw, str) else ""
    if val:
        return val
    return "development"


def is_production() -> bool:
    return get_env() == "production"



ALLOW_DEV_ENVELOPE_ENV = "GRAPE_ALLOW_DEV_ENVELOPE"

PROD_HOST_ENV = "GRAPE_HOST_ENV"

_PROD_MARKER_RE = re.compile(r"(?<![a-z0-9])prod(?:uction)?(?![a-z0-9])")


def _has_prod_marker(value: str) -> bool:
    return bool((value or "").strip()) and bool(_PROD_MARKER_RE.search(value.lower()))


def allow_dev_envelope() -> bool:
    return os.environ.get(ALLOW_DEV_ENVELOPE_ENV, "").strip().lower() in ("1", "true", "yes", "on")


_DB_BACKEND_CONFIG_PATH = os.path.join(CONFIG_DIR, "db-backend.json")


def _db_backend_config_prod_hits(cfg) -> list[str]:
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
    try:
        if not os.path.isfile(_DB_BACKEND_CONFIG_PATH):
            return []
        with open(_DB_BACKEND_CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as e:
        log.warning("生产判据跳过 db-backend.json：%s 读取失败（%s）", _DB_BACKEND_CONFIG_PATH, e)
        return []
    return _db_backend_config_prod_hits(cfg)


def _target_db_prod_hits() -> list[str]:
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
    reasons = []
    if is_production():
        reasons.append("security.json env=production")
    reasons += _target_db_prod_hits()
    reasons += _prod_host_hits()
    return reasons


def forbid_dev_envelope_reason() -> str:
    if allow_dev_envelope():
        return ""
    return "; ".join(dev_envelope_forbidden_reasons())



DERIVED_KID_PREFIX = "hkdf2-"

LEGACY_DERIVED_KID = "derived"

CREDENTIAL_KDF_INFO=b"grape/credential-envelope/v2/aes-256-gcm"

CREDENTIAL_KDF_SALT=b"grape/credential-envelope/v2"

ALLOW_DERIVED_KEY_ENV = "GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY"


def allow_derived_credential_key() -> bool:
    return os.environ.get(ALLOW_DERIVED_KEY_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def _kdf_salt() -> bytes:
    cfg = _load()
    raw = cfg.get("credential_kdf_salt", "") if isinstance(cfg, dict) else ""
    raw = raw.strip() if isinstance(raw, str) else ""
    return raw.encode() if raw else CREDENTIAL_KDF_SALT


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


KDF_SALT_PIN_ENV = "GRAPE_CREDENTIAL_KDF_SALT_PIN"

_salt_pin_problem = ""


def kdf_salt_fingerprint() -> str:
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
    return _hkdf_sha256(jwt_secret.encode(), _kdf_salt(), CREDENTIAL_KDF_INFO)


def legacy_credential_key_from_jwt_secret(jwt_secret: str) -> bytes:
    return hashlib.sha256(jwt_secret.encode()).digest()


def derived_credential_key_for_kid(kid: str) -> bytes | None:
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
    return _secret_config_field("jwt", "secret_keys")


def get_jwt_kid_current() -> str:
    return _secret_config_field("jwt", "kid_current")


def _secret_config_field(block_name: str, field: str) -> str:
    cfg = _load()
    block = cfg.get(block_name) if isinstance(cfg, dict) else None
    if not isinstance(block, dict):
        return ""
    val = block.get(field, "")
    return val.strip() if isinstance(val, str) else ""


def get_admin_jwt_secret_keys() -> str:
    return _secret_config_field("admin_jwt", "secret_keys")


def get_admin_jwt_kid_current() -> str:
    return _secret_config_field("admin_jwt", "kid_current")


def get_llm_broker_secret_keys() -> str:
    return _secret_config_field("llm_broker", "secret_keys")


def get_llm_broker_kid_current() -> str:
    return _secret_config_field("llm_broker", "kid_current")


def get_credential_keys() -> str:
    cfg = _load()
    raw_val = cfg.get("credential_keys", "") if isinstance(cfg, dict) else ""
    val = raw_val.strip() if isinstance(raw_val, str) else ""
    if val:
        return val
    jwt_secret = os.environ.get("JWT_SECRET", "")
    if jwt_secret and len(jwt_secret) >= 32:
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
        kid = DERIVED_KID_PREFIX + derived.hex()[:8]
        return kid + ":" + base64.b64encode(derived).decode()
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


DEV_CREDENTIAL_KEY = b"0" * 32
_CREDENTIAL_KID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _credential_kid_error(kid: str) -> str:
    if not isinstance(kid, str) or not kid:
        return "kid 为空"
    if not _CREDENTIAL_KID_RE.fullmatch(kid):
        return f"kid 含非法字符（仅允许字母、数字、_ . -）：{kid!r}"
    return ""


def _parse_credential_key_ring_checked(keys: str) -> tuple[list[tuple[str, bytes]], str]:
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
    parsed, _err = _parse_credential_key_ring_checked(keys)
    return parsed


def _ring_kid_family(kid: str) -> str:
    k = kid.strip() if isinstance(kid, str) else ""
    if k == "dev":
        return "dev"
    if (k == LEGACY_DERIVED_KID or k.startswith(LEGACY_DERIVED_KID + "-")
            or k.startswith(DERIVED_KID_PREFIX)):
        return "derived"
    return "independent"


def _jwt_key_material_candidates() -> list[tuple[str, bytes]]:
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
    candidates = _jwt_key_material_candidates()
    candidates.append(("内置 dev 公钥（公开常量 b\"0\"*32）相同", DEV_CREDENTIAL_KEY))
    return candidates


def credential_key_material_error_for(kid: str, key: bytes) -> str:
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
    for kid, key in parsed:
        if _ring_kid_family(kid) != "independent":
            continue
        err = credential_key_material_error_for(kid, key)
        if err:
            return err
    return ""


def credential_keys_startup_error() -> str:
    try:
        keys = get_credential_keys()
    except Exception as e:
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
    return dict(_jwt_secret_pool_cached((get_jwt_secret_keys() or "").strip()))


@lru_cache(maxsize=16)
def _parse_secret_pool_cached(raw: str, label: str) -> tuple[tuple[tuple[str, str], ...], str]:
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
    items, err = _parse_secret_pool_cached(raw or "", label)
    return dict(items), err


def secret_material_error(secret: str, subject: str, purpose: str, *,
                          jwt_secret: str | None = None,
                          jwt_pool_raw: str | None = None) -> str:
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
    return admin_jwt_config_error(
        get_admin_jwt_secret_keys(),
        get_admin_jwt_kid_current(),
        os.environ.get("ADMIN_JWT_SECRET", "") or "",
        os.environ.get("JWT_SECRET", "") or "",
        get_jwt_secret_keys(),
        "; ".join(dev_envelope_forbidden_reasons()),
    )
