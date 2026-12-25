from __future__ import annotations

import json
import logging
import time

from src.kernel import provider as _provider

log = logging.getLogger("devops-bot")

META_KEY = "security_keyring"
TABLE_NAME = "grape_t_security_keyring"
ENC_PREFIX = "secenc1:"
_SCHEMA_VERSION = 1
MIGRATION_VERSION = "202612200001"

TABLE_DDL = """CREATE TABLE IF NOT EXISTS grape_t_security_keyring (
    id VARCHAR(36) PRIMARY KEY,
    key_name VARCHAR(128) NOT NULL,
    value LONGTEXT NOT NULL,
    updated_at VARCHAR(64) NOT NULL DEFAULT '',
    UNIQUE(key_name)
)"""


class SecurityKeyringStoreError(RuntimeError):
    pass


class SecurityKeyringRemoteUnavailable(RuntimeError):
    pass


def _mgmt_contract():
    return _provider.get_mgmt_service()


def ensure_table(conn=None) -> None:
    if conn is not None:
        conn.execute(TABLE_DDL)
        return
    _mgmt_contract().ensure_security_keyring_table()


_last_verify_warn: float | None = None


def _warn_verify_contract_failure_limited(exc: Exception) -> bool:
    global _last_verify_warn
    from src.kernel.ports import PortNotBound
    is_assembly = isinstance(exc, PortNotBound)
    is_remote = isinstance(exc, SecurityKeyringRemoteUnavailable)
    if not (is_assembly or is_remote):
        return False
    now = time.monotonic()
    if (_last_verify_warn is None
            or now - _last_verify_warn >= _ASSEMBLY_WARN_INTERVAL_SECONDS):
        _last_verify_warn = now
        log.warning(
            "security_keyring 表校验契约失败（%s: %s）；按未通过处理（fail-closed）",
            type(exc).__name__, exc,
        )
    return True


def verify_table(conn=None) -> bool:
    if conn is None:
        try:
            return bool(_mgmt_contract().verify_security_keyring_table())
        except Exception as e:
            _warn_verify_contract_failure_limited(e)
            return False
    from src.kernel.session_manager import _is_mysql_backend
    if _is_mysql_backend():
        row = conn.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",
            (TABLE_NAME,)).fetchone()
    else:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (TABLE_NAME,)).fetchone()
    return row is not None


def _validate_doc(cfg) -> dict:
    if not isinstance(cfg, dict):
        raise SecurityKeyringStoreError("security 配置根必须是 JSON 对象")
    return cfg


def encode_config(cfg: dict) -> str:
    _validate_doc(cfg)
    try:
        plain = json.dumps(cfg, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except Exception as e:
        raise SecurityKeyringStoreError(f"security 配置无法序列化：{e}") from e
    try:
        from src.kernel import crypto as _crypto
        token = _crypto.encrypt(plain)
    except Exception as e:
        raise SecurityKeyringStoreError(
            "安全配置加密失败：需要可用的 GRAPE_DB_ENCRYPTION_KEY"
            f"（env 或 0600 configs/crypto.json）：{e}") from e
    return ENC_PREFIX + token


def decode_config(raw: str) -> dict:
    if not isinstance(raw, str) or not raw.startswith(ENC_PREFIX):
        raise SecurityKeyringStoreError("security_keyring 密文格式非法（缺少 secenc1: 前缀）")
    token = raw[len(ENC_PREFIX):].strip()
    if not token:
        raise SecurityKeyringStoreError("security_keyring 密文为空")
    try:
        from src.kernel import crypto as _crypto
        plain = _crypto.decrypt(token)
    except Exception as e:
        raise SecurityKeyringStoreError(f"security_keyring 解密失败：{e}") from e
    try:
        doc = json.loads(plain)
    except Exception as e:
        raise SecurityKeyringStoreError(f"security_keyring 明文不是合法 JSON：{e}") from e
    if not isinstance(doc, dict):
        raise SecurityKeyringStoreError("security_keyring 解密后根必须是 JSON 对象")
    return doc


_ASSEMBLY_WARN_INTERVAL_SECONDS = 60.0
_last_assembly_warn: float | None = None


def _warn_assembly_failure_limited(exc: Exception) -> bool:
    global _last_assembly_warn
    from src.kernel.ports import PortNotBound
    if not isinstance(exc, PortNotBound):
        return False
    now = time.monotonic()
    if (_last_assembly_warn is None
            or now - _last_assembly_warn >= _ASSEMBLY_WARN_INTERVAL_SECONDS):
        _last_assembly_warn = now
        log.warning(
            "security_keyring 读取装配失败：kernel ports 未绑定（%s: %s）；"
            "本进程无法经 MgmtService 契约读 DB 密钥环",
            type(exc).__name__, exc,
        )
    return True


def read_raw_state() -> tuple[str, str, str]:
    try:
        result = _mgmt_contract().get_security_keyring_raw()
        if not isinstance(result, dict):
            return "unavailable", "", f"invalid contract response: {type(result).__name__}"
        state = str(result.get("state") or "unavailable")
        if state not in ("ok", "absent", "unavailable"):
            return "unavailable", "", f"invalid contract state: {state}"
        raw = str(result.get("raw") or "")
        error = str(result.get("error") or "")
        if state == "ok" and not raw:
            return "absent", "", ""
        return state, raw, error
    except Exception as e:
        if _warn_assembly_failure_limited(e):
            return "unavailable", "", f"assembly: {type(e).__name__}: {e}"
        return "unavailable", "", f"{type(e).__name__}: {e}"


def load_config_state() -> tuple[str, dict | None, str, str]:
    state, raw, err = read_raw_state()
    if state != "ok":
        return state, None, raw, err
    try:
        cfg = decode_config(raw)
    except SecurityKeyringStoreError as e:
        return "error", None, raw, str(e)
    return "ok", cfg, raw, ""


def write_config(cfg: dict) -> str:
    raw = encode_config(cfg)
    try:
        _mgmt_contract().save_security_keyring_raw(raw)
    except Exception as e:
        raise SecurityKeyringStoreError(f"security_keyring 写 DB 失败：{e}") from e
    return raw


def bootstrap_from_file(path: str | None = None, *, dry_run: bool = False,
                        force: bool = False) -> dict:
    from src.kernel import security_config as _sc
    src_path = path or _sc.get_security_config_path()
    try:
        with open(src_path, encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError as e:
        raise SecurityKeyringStoreError(f"security 配置不存在：{src_path}") from e
    except Exception as e:
        raise SecurityKeyringStoreError(f"security 配置读取/解析失败：{src_path}: {e}") from e
    if not isinstance(doc, dict):
        raise SecurityKeyringStoreError(f"security 配置根必须是 JSON 对象：{src_path}")
    summary = _summarize(doc, src_path)
    state, existing_raw, err = read_raw_state()
    existing = None
    if state == "ok":
        try:
            existing = decode_config(existing_raw)
        except SecurityKeyringStoreError as e:
            if not force:
                raise SecurityKeyringStoreError(
                    "DB 已有 security_keyring 但无法解密（如 KEK 不一致）；"
                    "确认要用当前文件覆盖请加 --force") from e
    if existing is not None:
        if _canonical(existing) == _canonical(doc):
            summary.update(applied=False, already_present=True,
                           meta_key=META_KEY, schema_version=_SCHEMA_VERSION)
            return summary
        if not force:
            raise SecurityKeyringStoreError(
                "DB 已有 security_keyring 且内容与源文件不同；"
                "为防止旧文件覆盖新密钥，确认覆盖请显式加 --force")
    if dry_run:
        summary["applied"] = False
        summary["already_present"] = False
        return summary
    ensure_table()
    write_config(doc)
    state, loaded, raw, err = load_config_state()
    if state != "ok" or loaded is None:
        raise SecurityKeyringStoreError(f"写入后回读验密失败：state={state} err={err}")
    if _canonical(loaded) != _canonical(doc):
        raise SecurityKeyringStoreError("写入后回读内容与源 security.json 不一致")
    summary["applied"] = True
    summary["already_present"] = False
    summary["meta_key"] = META_KEY
    summary["schema_version"] = _SCHEMA_VERSION
    return summary


def _canonical(doc: dict) -> str:
    return json.dumps(doc, sort_keys=True, ensure_ascii=False)


def _summarize(doc: dict, path: str) -> dict:
    def _pool_summary(block) -> dict | None:
        if not isinstance(block, dict):
            return None
        raw = block.get("secret_keys")
        kids = []
        if isinstance(raw, str) and raw.strip():
            for entry in raw.split(","):
                if ":" in entry:
                    kid = entry.split(":", 1)[0].strip()
                    if kid:
                        kids.append(kid)
        return {"kid_current": block.get("kid_current") or "", "kids": kids,
                "has_secret_keys": bool(kids)}

    ck = doc.get("credential_keys")
    ck_kids = [e.split(":", 1)[0].strip() for e in str(ck).split(",") if ":" in e] if ck else []
    return {
        "source_path": path,
        "keys": sorted(k for k in doc.keys() if not str(k).startswith("_")),
        "env": doc.get("env") or "development",
        "credential_key_kids": [k for k in ck_kids if k],
        "jwt": _pool_summary(doc.get("jwt")),
        "admin_jwt": _pool_summary(doc.get("admin_jwt")),
        "llm_broker": _pool_summary(doc.get("llm_broker")),
    }
