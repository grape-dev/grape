"""第三方凭据加密/解密（D10）。

AES-256-GCM 认证加密，密钥从环境变量读取，支持密钥轮换。

加密值存储格式：{key_id}:{nonce_b64}:{ciphertext_b64}
明文空字符串不加密，直接存储空字符串（无凭据的 OAuth 用户）。
"""
import base64
import os
import secrets
import threading

from src.kernel.config import log

# 密钥缓存
_keys: dict[str, bytes] = {}  # key_id → 32 字节密钥
_current_key_id: str = ""
_loaded = False
_load_lock = threading.Lock()

# 最近一次解析结果（audit_keyring 与 _load_keys 同源，避免重复解析 raw）
_last_ordered: list[str] = []
_last_invalid: list[str] = []

# 内置开发常量密钥的 kid（公开常量；生产环境禁止用它签发信封）
DEV_KID = "dev"

# 启动自检声明的跨进程统一历史 kid 集合（可选，逗号分隔；未设置时只做本进程环自检）
REQUIRED_KIDS_ENV = "GRAPE_REQUIRED_CREDENTIAL_KIDS"


class KeyringConfigError(RuntimeError):
    """密钥环配置在当前环境不可用（如生产环境仅含内置 dev）——区别于「缺库」。"""


def _parse_keyring(raw: str) -> tuple[dict[str, bytes], list[str], list[str]]:
    """解析 `kid1:key1,kid2:key2` 配置。

    返回 `(parsed, ordered, invalid)`：parsed 为 kid→32 字节密钥，ordered 保留配置顺序，
    invalid 为无法解析/长度非 32 字节的项（用于启动自检告警，不静默跳过）。

    invalid 只记录序号与原因（如 `#3(no-kid)` / `cred1(bad-length)`），**绝不回显
    原始配置片段**——运维把裸 base64 密钥漏写 `kid:` 贴进 credential_keys 时，
    密钥材料不能随日志进 Loki。
    """
    parsed: dict[str, bytes] = {}
    ordered: list[str] = []
    invalid: list[str] = []
    for idx, pair in enumerate((raw or "").split(","), start=1):
        pair = pair.strip()
        if not pair:
            continue
        if ":" not in pair:
            invalid.append(f"#{idx}(no-kid)")
            continue
        kid, key_b64 = pair.split(":", 1)
        label = kid.strip() or f"#{idx}"
        try:
            key = base64.b64decode(key_b64)
        except Exception:
            invalid.append(f"{label}(bad-base64)")
            continue
        if len(key) != 32:
            invalid.append(f"{label}(bad-length)")
            continue
        parsed[kid] = key
        ordered.append(kid)
    return parsed, ordered, invalid


def _load_keys():
    """从 security_config 加载密钥，格式：kid1:key1,kid2:key2

    2026-11-21 修复两处（配合 security_config._load 的原子发布）：
    1. 一个有效密钥都没解析出来时**不 latch**（旧实现无条件置 _loaded=True，
       首个读到空配置的进程会永久写 dev 信封，且再也解不开 cred1，直到重启）；
    2. 生产环境密钥环只剩内置 dev 常量时直接抛错——那是公开常量，
       写出的信封在配了 credential_keys 的 worker 侧解不开，属于静默数据损坏。

    Issue #4368：生产环境即使配置里同时含 `dev` 与真实密钥，也**不选 dev 作为当前签发
    kid**（仍保留在环中用于解历史信封）；配置中无法解析的 kid 逐项告警。
    """
    global _loaded, _current_key_id, _last_ordered, _last_invalid
    if _loaded:
        return

    with _load_lock:
        if _loaded:
            return

        from src.kernel.security_config import (
            forbid_dev_envelope_reason, get_credential_keys, is_production)
        raw = get_credential_keys()

        parsed, ordered, invalid = _parse_keyring(raw)
        _last_ordered = ordered
        _last_invalid = invalid
        if invalid:
            log.warning(
                "credential_keys: %d 个 kid 项无法解析已跳过 kids=%s —— "
                "存在历史信封依赖这些 kid 时读侧会解不开（unknown key），"
                "请检查 configs/security.json 的 credential_keys 格式 kid:base64-32B",
                len(invalid), ",".join(invalid))

        if not parsed:
            # 不 latch：允许下次调用重试（security_config._load 失败也不缓存了）
            log.error("credential key ring is EMPTY (no valid kid:base64-32B pair parsed) — "
                      "encrypt/decrypt would fall back to the built-in dev key. Not latching, "
                      "will retry on next call. 检查 configs/security.json 的 credential_keys。")
            return

        # Issue #4367 B：生产拒 dev 条件从 is_production() 扩展为禁令（判据叠加：
        # 目标库 DSN/env 命中 prod、进程在 prod 主机同样算）——即使 security.json
        # 缺失/误配让 is_production() 恒 False，连着生产库的进程也不得签发 dev 信封。
        # Issue #4368：签发 kid 的选择同样按生产判据跳过 dev（见下方 _current_key_id）。
        _forbidden = forbid_dev_envelope_reason()
        prod = is_production()
        if _forbidden and set(parsed) == {DEV_KID}:
            raise KeyringConfigError(
                "refusing built-in 'dev' credential key in production（公开常量，等价明文存凭据）"
                f"：生产判据命中：{_forbidden}。请在 configs/security.json 配置真实 "
                "credential_keys；应急放行需显式设置 GRAPE_ALLOW_DEV_ENVELOPE=1（Issue #4367 B）"
            )

        _keys.update(parsed)
        if not _current_key_id:
            # Issue #4368：生产写侧禁止以 dev 签发——配置同时含 dev 与真实 kid 时跳过 dev。
            _current_key_id = _select_signing_kid(ordered, prod)
        _loaded = True


def _select_signing_kid(ordered: list[str], prod: bool) -> str:
    """选择当前签发 kid：生产环境跳过内置 dev，其余保持配置顺序。"""
    candidates = [k for k in ordered if not (prod and k == DEV_KID)]
    return (candidates or ordered)[0]


def _get_current_key() -> tuple[str, bytes]:
    """获取当前签发密钥：(key_id, key_bytes)。"""
    _load_keys()
    if not _keys:
        raise RuntimeError("No credential key configured")
    return _current_key_id, _keys[_current_key_id]


def _get_key_by_id(key_id: str) -> bytes | None:
    """按 key_id 查找密钥（用于解密旧密钥加密的数据）。"""
    _load_keys()
    return _keys.get(key_id)


def audit_keyring(required_kids: list[str] | None = None) -> dict:
    """启动自检（Issue #4368）：返回密钥环快照并告警不可用/缺失的 kid。

    - 配置中无法解析的项 → `invalid`（`_load_keys` 已逐项 WARNING；同一次解析结果，
      不再重复解析 raw）；
    - `required_kids`（缺省读环境变量 ``GRAPE_REQUIRED_CREDENTIAL_KIDS``，逗号分隔）
      不在本进程环中 → `missing`，WARNING 列出缺失列表——多主控/worker 的 kid 集合
      不一致时在启动期可见，而不是等任务 env 被按空处理；
    - 生产环境环中含 `dev` 时 ERROR 提示（`_load_keys` 只拒绝「仅 dev」，
      同时含真实密钥时 dev 仍可用于解历史信封，但不得再签发——见 `_load_keys` 选择逻辑）。

    本函数不改变执行语义（仅告警）；密钥环为空/生产仅 dev 时 `_load_keys` 的异常
    由调用方捕获，这里不重复抛错。
    """
    from src.kernel.security_config import is_production
    try:
        _load_keys()
    except RuntimeError as e:
        return {"kids": [], "current": "", "has_dev": DEV_KID in _keys,
                "invalid": list(_last_invalid), "missing": [], "error": str(e)}
    kids = [k for k in _last_ordered if k in _keys] or list(_keys)
    invalid = list(_last_invalid)
    if required_kids is None:
        required_kids = [x.strip() for x in
                         (os.environ.get(REQUIRED_KIDS_ENV) or "").split(",") if x.strip()]
    missing = [k for k in required_kids if k not in _keys]
    has_dev = DEV_KID in _keys
    result = {
        "kids": kids,
        "current": _current_key_id,
        "has_dev": has_dev,
        "invalid": invalid,
        "missing": missing,
        "error": "",
    }
    if missing:
        try:
            from src.kernel.host_identity import engine_host
            host = engine_host() or "unknown"
        except Exception:
            host = "unknown"
        log.warning(
            "credential keyring missing historical kids=%s (local kids=%s current=%s host=%s) —— "
            "多主控/worker 的 credential_keys 必须同一 kid 集合；缺失 kid 的信封在读写侧会"
            "解不开（任务 env 按空处理）。请统一 configs/security.json 的 credential_keys",
            ",".join(missing), ",".join(kids) or "-", _current_key_id or "-", host)
    if is_production() and has_dev:
        log.error(
            "credential keyring still contains built-in 'dev' kid in production（公开常量）。"
            "当前签发 kid=%s，不会再签发 dev 信封；存量 dev 信封请按 issue-4367 重加密迁移。",
            _current_key_id or "-")
    return result


def startup_audit() -> None:
    """lifespan 单点启动自检（main / grape_server 共用）：异常降级为 WARNING，不阻断启动。"""
    try:
        res = audit_keyring()
        if res.get("error"):
            log.warning("credential keyring startup audit: %s", res["error"])
    except Exception as e:  # noqa: BLE001 - 自检只提升可见性，不阻断启动
        log.warning("credential keyring startup audit skipped (non-fatal): %s", e)


def _ensure_signable_key() -> tuple[str, bytes]:
    """获取签发密钥；生产环境若先前 latch 了 dev，改选环内非 dev（QA #4368 Optional）。

    `_current_key_id` 只在为空时赋值且 `_loaded` 会短路重选——进程若先以非生产判定
    latch 了 dev、之后配置变为生产，旧实现会让此后所有凭据加密硬失败。这里与
    `_load_keys` 的选择逻辑同源：环内有非 dev 就改选，只剩 dev 才拒绝。
    """
    global _current_key_id
    kid, key = _get_current_key()
    if kid != DEV_KID:
        return kid, key
    from src.kernel.security_config import is_production
    if not is_production():
        return kid, key
    with _load_lock:
        non_dev = [k for k in _keys if k != DEV_KID]
        if not non_dev:
            raise KeyringConfigError(
                "refusing to issue built-in 'dev' credential envelope in production"
                "（公开常量，等价明文存凭据）：请配置真实 credential_keys")
        _current_key_id = non_dev[0]
        return _current_key_id, _keys[_current_key_id]


def encrypt(plaintext: str) -> str:
    """加密明文，返回 {key_id}:{nonce_b64}:{ciphertext_b64}。

    明文空字符串直接返回空字符串，不加密。

    OMIT-2 修复：生产环境（GRAPE_CREDENTIAL_KEYS 已设置）要求 cryptography 库必须安装，
    未安装时抛 RuntimeError 拒绝启动，而非降级为明文存储。

    Issue #4367 B：生产判据命中（禁令，判据叠加不单看 is_production）时，
    拒绝明文降级与 kid=dev 信封签发——公开常量信封在生产库里是注定解不开的
    静默数据损坏（3,430 行存量的事故形态），必须让写入方立即可见地失败。
    """
    if not plaintext:
        return ""

    from src.kernel.security_config import forbid_dev_envelope_reason
    _forbidden = forbid_dev_envelope_reason()

    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        # 生产环境（密钥非默认值）拒绝降级为明文
        if _forbidden:
            # Issue #4367 B：今日 9 行明文新数据的成因路径——security.json 缺失/误配
            # （is_production 恒 False）+ 无 cryptography → 凭据明文落库。
            raise RuntimeError(
                "cryptography library not installed and dev-envelope issuance is forbidden "
                f"(production signals: {_forbidden}): refusing plaintext fallback. "
                "Install cryptography and configure configs/security.json credential_keys; "
                "emergency override requires explicit GRAPE_ALLOW_DEV_ENVELOPE=1 (Issue #4367 B)."
            )
        from src.kernel.security_config import get_credential_keys
        _keys_raw = get_credential_keys()
        if _keys_raw and not _keys_raw.startswith("dev:"):
            raise RuntimeError(
                "cryptography library not installed but credential_keys is configured. "
                "Install cryptography for production mode."
            )
        # 开发环境：降级为明文存储
        log.warning("cryptography library not installed, storing plaintext (dev mode)")
        return plaintext

    # Issue #4368：生产写侧不签发 dev 信封（环内有非 dev 就改选，只剩 dev 才拒绝）。
    kid, key = _ensure_signable_key()
    # Issue #4367 B：禁令判据叠加（目标库 DSN/env/主机命中即算）——信封 kid 落库前最后闸口。
    if _forbidden and kid == DEV_KID:
        raise KeyringConfigError(
            "refusing to seal credentials with the built-in 'dev' key while dev-envelope "
            f"issuance is forbidden (production signals: {_forbidden}): the sealed rows "
            "would be undecryptable on credential-key-configured workers. Configure real "
            "credential_keys in configs/security.json; emergency override requires explicit "
            "GRAPE_ALLOW_DEV_ENVELOPE=1 (Issue #4367 B)."
        )
    nonce = secrets.token_bytes(12)
    aesgcm = AESGCM(key)
    ciphertext = aesgcm.encrypt(nonce, plaintext.encode(), None)
    return f"{kid}:{base64.b64encode(nonce).decode()}:{base64.b64encode(ciphertext).decode()}"


def is_ciphertext(value: str) -> bool:
    """判断一个凭据值是否已是 `{kid}:{nonce_b64}:{ct_b64}` 形态的密文。

    只做形态判定（三段 + nonce 解出来正好 12 字节），不解密、不碰密钥池——
    迁移要判断"这行到底落没落明文"，而 decrypt 对明文是**原样返回**的，
    单看 decrypt 成功与否无法区分两者（D110 实锤：平台行被写进明文 PAT）。
    """
    if not value:
        return False
    parts = value.split(":", 2)
    if len(parts) != 3 or not parts[0] or not parts[0].isprintable():
        return False
    try:
        nonce = base64.b64decode(parts[1], validate=True)
        base64.b64decode(parts[2], validate=True)
    except Exception:
        return False
    return len(nonce) == 12


class UnknownKeyError(ValueError):
    """密文的 kid 不在本进程密钥环里（多半是另一台主机/另一套密钥写的）。

    语义上不是“数据坏了”，而是“这枚钥匙不归我”：按契约视为不可用、回落下一档，
    不能升级成硬失败（2026-11-22 gitee rc 毒行事故的直接触发点）。
    """

    def __init__(self, kid: str):
        self.kid = kid
        super().__init__(f"credential key unknown for kid={kid}")


def decrypt(encrypted: str) -> str:
    """解密 {key_id}:{nonce_b64}:{ciphertext_b64}，返回明文。

    明文空字符串直接返回空字符串。
    兼容明文：无冒号分隔符的值视为明文返回（迁移期）。

    D46 P1-10: 解密失败时抛 ValueError 而非静默返回密文，
    让调用方明确知道解密失败。key_id 不存在也抛异常。
    """
    if not encrypted:
        return ""

    # 兼容明文（无冒号）：迁移期降级
    parts = encrypted.split(":", 2)
    if len(parts) != 3:
        return encrypted

    kid, nonce_b64, ct_b64 = parts
    key = _get_key_by_id(kid)
    if key is None:
        # D46 P1-10: key_id 不存在 → 抛异常，不静默返回密文
        raise UnknownKeyError(kid)

    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = base64.b64decode(nonce_b64)
        ciphertext = base64.b64decode(ct_b64)
        aesgcm = AESGCM(key)
        plaintext = aesgcm.decrypt(nonce, ciphertext, None)
        return plaintext.decode()
    except ImportError:
        raise RuntimeError("cryptography library not installed, cannot decrypt")
    except ValueError:
        raise  # 透传 key_id 不存在的 ValueError
    except Exception as e:
        raise ValueError(f"Decrypt failed: {e}")


def decrypt_field_or_empty(raw: str, *, field: str = "unknown", repo_key: str = "") -> str:
    """凭据字段统一安全解密入口：失败返回空串 + 指标计数 + WARNING（绝不返回密文）。

    供已迁移的 webhook_secret / bot / webhook 平台列 / rc 凭据等「读侧允许降级」
    入口共用（历史直接 decrypt 点尚未全量迁移）；需要显式失败语义的调用方仍使用
    ``decrypt``。返回值空表示「无凭据或解不开」，运维可通过
    ``grape_repo_credential_decrypt_failures_total`` 区分二者。
    """
    if not raw:
        return ""
    try:
        return decrypt(raw) or ""
    except Exception as e:  # noqa: BLE001 - 读路径 fail-closed
        provider = ""
        try:
            rk = str(repo_key or "")
            provider = rk.split(":", 1)[0] if ":" in rk else ""
        except Exception:
            provider = ""
        try:
            from src.domains.insight.observability import (
                record_repo_credential_decrypt_failure,
            )
            record_repo_credential_decrypt_failure(field=field, provider=provider)
        except Exception:
            pass
        log.warning(f"credential decrypt failed, treated as unset: field={field} "
                    f"provider={provider or 'unknown'} error={type(e).__name__}")
        return ""
