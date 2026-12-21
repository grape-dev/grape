"""安全密钥环的系统配置存储（DB 唯一真源，加密落库）。

设计约束：
- 存储表归 **mgmt** 域（``grape_t_security_keyring``，主键 ``id`` UUID，
  ``key_name`` 唯一），由注册式迁移创建；mgmt 进程只读写本域表，不再直接访问
  runtime 域的 ``meta`` 表。
- 复用 ``src.kernel.crypto`` 的 AES-256-GCM 体系；KEK 来自既有
  ``GRAPE_DB_ENCRYPTION_KEY``（env 优先，其次 0600 的 configs/crypto.json）。
- DB 中只存密文（``secenc1:<base64>``）；明文只在进程内解密后使用。
- 没有该行时由 ``security_config`` 回退旧 ``security.json``，保证滚动升级/
  回滚兼容；首次部署通过 CLI 把 security.json 导入为加密 DB 行，之后可删除文件。
- 跨域访问统一走 MgmtService 契约（Local provider 在 mgmt 域内执行 SQL /
  读写自有表；mgmt Remote 未启用、密钥环方法显式 fail-closed）；kernel 不再直连 mgmt DB。
"""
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
    """安全密钥环读写/加解密错误。"""


class SecurityKeyringRemoteUnavailable(RuntimeError):
    """mgmt Remote 显式 fail-closed（不暴露密钥环远程契约）。"""


def _mgmt_contract():
    """跨域访问统一经 MgmtService 契约。

    mgmt 目标恒由 GSB 禁止矩阵强制走 Local Provider（mgmt 域内 SQL）；Remote 的
    密钥环方法全部显式 fail-closed，不暴露 mgmt 内部 HTTP 端点。
    """
    return _provider.get_mgmt_service()


def ensure_table(conn=None) -> None:
    """幂等建表；无事务连接时经 MgmtService 契约在 mgmt 域建表。"""
    if conn is not None:
        conn.execute(TABLE_DDL)
        return
    _mgmt_contract().ensure_security_keyring_table()


_last_verify_warn: float | None = None


def _warn_verify_contract_failure_limited(exc: Exception) -> bool:
    """仅对契约装配/Remote fail-closed 失败补限频 warning，避免与 Local 层重复告警。"""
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
    """迁移后置校验：mgmt 域密钥环表存在。

    ``conn`` 由 mgmt Local 契约传入共享校验实现；无连接时经契约查询。
    缺表返回 False。Local 契约的连接/权限/驱动异常由 Local 层记录上下文 warning
    后向上抛出，包装层统一按未通过返回 False（fail-closed）；若失败来自 kernel
    ports 未装配（PortNotBound）或 Remote fail-closed（RuntimeError），本层再补
    一条限频 warning，避免被误判成「表不存在」且不重复 Local 的日志。
    """
    if conn is None:
        try:
            return bool(_mgmt_contract().verify_security_keyring_table())
        except Exception as e:  # noqa: BLE001 - 统一 fail-closed 返回 False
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
    """把配置文档 JSON 化并用系统加密密钥加密封装。"""
    _validate_doc(cfg)
    try:
        plain = json.dumps(cfg, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except Exception as e:  # noqa: BLE001
        raise SecurityKeyringStoreError(f"security 配置无法序列化：{e}") from e
    try:
        from src.kernel import crypto as _crypto
        token = _crypto.encrypt(plain)
    except Exception as e:  # noqa: BLE001
        raise SecurityKeyringStoreError(
            "安全配置加密失败：需要可用的 GRAPE_DB_ENCRYPTION_KEY"
            f"（env 或 0600 configs/crypto.json）：{e}") from e
    return ENC_PREFIX + token


def decode_config(raw: str) -> dict:
    """解密 DB 中的密文；格式非法/KEK 不匹配/密文损坏都 fail-closed 抛错。"""
    if not isinstance(raw, str) or not raw.startswith(ENC_PREFIX):
        raise SecurityKeyringStoreError("security_keyring 密文格式非法（缺少 secenc1: 前缀）")
    token = raw[len(ENC_PREFIX):].strip()
    if not token:
        raise SecurityKeyringStoreError("security_keyring 密文为空")
    try:
        from src.kernel import crypto as _crypto
        plain = _crypto.decrypt(token)
    except Exception as e:  # noqa: BLE001
        raise SecurityKeyringStoreError(f"security_keyring 解密失败：{e}") from e
    try:
        doc = json.loads(plain)
    except Exception as e:  # noqa: BLE001
        raise SecurityKeyringStoreError(f"security_keyring 明文不是合法 JSON：{e}") from e
    if not isinstance(doc, dict):
        raise SecurityKeyringStoreError("security_keyring 解密后根必须是 JSON 对象")
    return doc


#: 装配/校验失败告警限频窗口：与 _LOAD_WARN_INTERVAL_SECONDS 同口径 60s，
#: 避免故障持续期刷屏，同时保证首次失败立即告警（哨兵 None）。
#: 待生产警报响应时效/日志量实测后按需调整（见 docs/security/key-rotation.md §9.1）。
_ASSEMBLY_WARN_INTERVAL_SECONDS = 60.0
_last_assembly_warn: float | None = None


def _warn_assembly_failure_limited(exc: Exception) -> bool:
    """装配失败（kernel ports 未绑定）限频告警；返回是否为装配失败。"""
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
    """经 MgmtService 契约读 mgmt 域密钥环原始密文状态：返回 (state, raw, error)。

    state ∈ ``ok``（行存在且可读）/ ``absent``（无该行）/ ``unavailable``
    （契约/DB 不可用/查询失败）。解密委托给 ``decode_config``。
    装配失败（PortNotBound）与 DB 故障区分：错误串带 ``assembly:`` 前缀并限频 warning，
    不把端口未绑定伪装成普通「无 DB 行」。
    """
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
    except Exception as e:  # noqa: BLE001 - 契约/DB 不可用时由调用方回退文件
        if _warn_assembly_failure_limited(e):
            return "unavailable", "", f"assembly: {type(e).__name__}: {e}"
        return "unavailable", "", f"{type(e).__name__}: {e}"


def load_config_state() -> tuple[str, dict | None, str, str]:
    """读取并解密安全配置：返回 (state, cfg, raw, error)。

    state ∈ ``ok`` / ``absent`` / ``error``（行存在但解密/格式错误）/
    ``unavailable``（DB 连接或表不可用）。
    """
    state, raw, err = read_raw_state()
    if state != "ok":
        return state, None, raw, err
    try:
        cfg = decode_config(raw)
    except SecurityKeyringStoreError as e:
        return "error", None, raw, str(e)
    return "ok", cfg, raw, ""


def write_config(cfg: dict) -> str:
    """加密后经 MgmtService 契约写入/更新 mgmt 密钥环行，返回落库的密文串。"""
    raw = encode_config(cfg)
    try:
        _mgmt_contract().save_security_keyring_raw(raw)
    except Exception as e:  # noqa: BLE001
        raise SecurityKeyringStoreError(f"security_keyring 写 DB 失败：{e}") from e
    return raw


def bootstrap_from_file(path: str | None = None, *, dry_run: bool = False,
                        force: bool = False) -> dict:
    """首次部署：把现有 security.json 配置加密写入 DB，验证回读并返回摘要。

    - DB 已有可解密行且内容相同：幂等返回 ``already_present=True``，不重写；
    - DB 已有行但内容不同：默认拒绝（防误用旧文件回滚密钥），需显式 ``force=True``；
    - ``dry_run=True``：只计算摘要，不写 DB。
    只输出键名/kid 数量等非敏感信息，不返回 secret 值。
    """
    from src.kernel import security_config as _sc
    src_path = path or _sc.get_security_config_path()
    try:
        with open(src_path, encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError as e:
        raise SecurityKeyringStoreError(f"security 配置不存在：{src_path}") from e
    except Exception as e:  # noqa: BLE001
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
    # 首次部署允许在空库上幂等建表（四进程 mgmt 启动也会迁移建表；CLI 导入不依赖它先跑过）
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
    """非敏感摘要（不包含任何 secret 原文/密文）。"""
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
