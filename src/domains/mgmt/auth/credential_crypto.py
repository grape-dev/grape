"""第三方凭据加密/解密（D10）。

AES-256-GCM 认证加密，密钥从环境变量读取，支持密钥轮换。

加密值存储格式：{key_id}:{nonce_b64}:{ciphertext_b64}
明文空字符串不加密，直接存储空字符串（无凭据的 OAuth 用户）。
"""
import base64
import os
import re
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

# 历史派生 kid 只读兼容的一次性告警开关（见 _get_key_by_id）
_legacy_warned = False

# 历史派生只读回退的显式禁用开关（默认关，兼容迁移/回滚；见 _get_key_by_id）
FORBID_DERIVED_READ_ENV = "GRAPE_FORBID_DERIVED_CREDENTIAL_READ"
_forbid_derived_warned = False

# 启动自检声明的跨进程统一历史 kid 集合（可选，逗号分隔；未设置时只做本进程环自检）
REQUIRED_KIDS_ENV = "GRAPE_REQUIRED_CREDENTIAL_KIDS"

# kid 规范化：与 security_config 启动解析同口径（strip 后仅字母/数字/_/./-）
_KID_RE = re.compile(r"[A-Za-z0-9_.-]+")


class KeyringConfigError(RuntimeError):
    """密钥环配置在当前环境不可用（如生产环境仅含内置 dev）——区别于「缺库」。"""


def _parse_keyring(raw: str) -> tuple[dict[str, bytes], list[str], list[str]]:
    """解析 `kid1:key1,kid2:key2` 配置。

    返回 `(parsed, ordered, invalid)`：parsed 为 kid→32 字节密钥，ordered 保留配置顺序，
    invalid 为无法解析/长度非 32 字节/非法 kid 的项（用于启动自检告警，不静默跳过）。

    kid 先 strip 再校验（空、含空白/控制字符或其它非法字符都不入环），与 security_config
    的启动解析同口径——否则 ``dev :<公钥>`` / 空 kid 会绕过 dev/派生家族识别。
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
        kid = kid.strip()
        if not kid:
            invalid.append(f"#{idx}(empty-kid)")
            continue
        if not _KID_RE.fullmatch(kid):
            invalid.append(f"#{idx}(bad-kid)")
            continue
        try:
            key = base64.b64decode(key_b64)
        except Exception:
            invalid.append(f"{kid}(bad-base64)")
            continue
        if len(key) != 32:
            invalid.append(f"{kid}(bad-length)")
            continue
        parsed[kid] = key
        ordered.append(kid)
    return parsed, ordered, invalid


def _load_keys():
    """从 security_config 加载密钥，格式：kid1:key1,kid2:key2

    一个有效密钥都没解析出来时不 latch：允许下次调用重试，避免首个读到空配置的进程
    永久停在空环。当前签发 kid 按生产判据选择（dev/派生家族默认跳过，开关见
    _select_signing_kid）；加载期不因「没有可签发候选」失败——读侧仍需用环内历史 kid
    解存量信封，拒发留给签发时的 _select_signing_kid / encrypt 判定。
    配置中无法解析的 kid 逐项告警，绝不回显原始密钥材料。
    """
    global _loaded, _current_key_id, _last_ordered, _last_invalid
    if _loaded:
        return

    with _load_lock:
        if _loaded:
            return

        from src.kernel.security_config import (
            dev_envelope_forbidden_reasons, get_credential_keys, is_production)
        raw = get_credential_keys()

        parsed, ordered, invalid = _parse_keyring(raw)
        _last_ordered = ordered
        _last_invalid = invalid
        if invalid:
            log.warning(
                "credential_keys: %d 个 kid 项非法/无法解析已跳过 kids=%s —— 签发路径会因"
                "非法项整环拒绝；存在历史信封依赖这些 kid 时读侧会解不开（unknown key），"
                "请检查 configs/security.json 的 credential_keys 格式 kid:base64-32B",
                len(invalid), ",".join(invalid))

        if not parsed:
            # 不 latch：允许下次调用重试（security_config._load 失败也不缓存了）
            log.error("credential key ring is EMPTY (no valid kid:base64-32B pair parsed) — "
                      "encrypt/decrypt would fall back to the built-in dev key. Not latching, "
                      "will retry on next call. 检查 configs/security.json 的 credential_keys。")
            return

        # 生产判据叠加（security.json、目标库 DSN/env、prod 主机）：命中时签发 kid
        # 跳过 dev 与派生家族；应急开关按家族分别放行（见 _select_signing_kid）。
        prod = is_production() or bool(dev_envelope_forbidden_reasons())

        # 独立 kid 不得复用 JWT/dev 公钥材料：启动门禁只在 mgmt 跑，worker/runtime 无门禁；
        # 这里提前告警并让 _select_signing_kid 拒绝它签发（读侧仍保留 kid 以解历史信封）。
        from src.kernel.security_config import credential_key_material_error_for
        for _kid, _key in parsed.items():
            if _kid == DEV_KID or _is_derived_kid(_kid):
                continue
            _material_error = credential_key_material_error_for(_kid, _key)
            if _material_error:
                log.warning(
                    "credential_keys: 独立 kid 材料不独立，禁止用于签发：%s",
                    _material_error)

        # 加载期不因「没有可签发候选」抛错：读侧仍需用环内历史 kid 解存量信封。
        # 拒发在签发时由 _select_signing_kid 判定（应急开关允许时放行 dev/派生密钥）。
        _keys.update(parsed)
        if not _current_key_id:
            try:
                _current_key_id = _select_signing_kid(
                    list(_keys), prod, invalid=(invalid if prod else None))
            except KeyringConfigError:
                _current_key_id = ""
        _loaded = True


def _is_derived_kid(kid: str) -> bool:
    """kid 是否属于 JWT 派生家族（derived / derived-* / hkdf2-*）——只读兼容，生产禁签。"""
    kid = (kid or "").strip()
    return kid == "derived" or kid.startswith("derived-") or kid.startswith("hkdf2-")


def _invalid_ring_error(ordered: list[str], invalid: list[str]) -> KeyringConfigError:
    """非法 credential_keys 项的错误（不泄露密钥材料；与启动门禁同口径）。"""
    ring = ",".join(ordered) or "-"
    return KeyringConfigError(
        "credential_keys 存在非法项（" + ",".join(invalid) + "），拒绝签发：请按 "
        "kid:base64-32B 修正配置（kid 仅允许字母/数字/_/./-；空 kid、空白 kid 与非法字符均不可用）；"
        "有效 kid=" + ring + "（dev / derived / hkdf2- 家族仍按应急开关处理）")


def _invalid_ring_items() -> list[str]:
    """当前已加载环的非法项；仅当 _last_ordered 与 _keys 同源时可信（防手工状态残留）。"""
    if not _last_invalid or set(_last_ordered) != set(_keys):
        return []
    return list(_last_invalid)


def _select_signing_kid(ordered: list[str], prod: bool, invalid: list[str] | None = None) -> str:
    """选择当前签发 kid。

    生产判据下默认跳过 dev 与历史 JWT 派生家族（derived / derived-* / hkdf2-*）；
    迁移窗口的应急开关（GRAPE_ALLOW_DEV_ENVELOPE / GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY）
    显式开启时允许对应家族。独立 kid 一律经 security_config 的公开材料校验：复用
    JWT_SECRET/jwt.secret_keys 或等于内置 dev 公钥的独立 kid 拒绝签发（不静默改选或
    回退到 dev/derived）；任何独立 kid 材料不独立都抛 KeyringConfigError。
    生产判据下环内存在非法项（空/非法 kid、坏 base64/长度）同样拒绝签发——启动门禁
    与 worker/runtime 运行时同口径。没有任何候选时同样抛 KeyringConfigError（调用方
    决定是否推迟到签发时再报；加载/解密路径不应因它失败）。
    """
    if prod and invalid:
        raise _invalid_ring_error(ordered, invalid)
    from src.kernel.security_config import (
        allow_derived_credential_key, allow_dev_envelope,
        credential_key_material_error_for)
    _allow_dev = allow_dev_envelope() if prod else True
    _allow_derived = allow_derived_credential_key() if prod else True
    candidates: list[str] = []
    material_errors: list[str] = []
    for raw_k in ordered:
        k = raw_k.strip() if isinstance(raw_k, str) else ""
        if not k:
            continue
        if k == DEV_KID:
            if _allow_dev:
                candidates.append(k)
            continue
        if _is_derived_kid(k):
            if _allow_derived:
                candidates.append(k)
            continue
        key = _keys.get(k)
        if key is not None:
            material_error = credential_key_material_error_for(k, key)
            if material_error:
                material_errors.append(material_error)
                continue
        candidates.append(k)
    if material_errors:
        raise KeyringConfigError(
            "签发密钥环里存在材料不独立的独立 kid，拒绝签发："
            + "；".join(material_errors)
            + "。请改用与 JWT_SECRET/jwt.secret_keys 无关的随机 32 字节 "
              "credential_keys；dev/derived 家族仍需对应应急开关")
    if not candidates:
        if prod:
            raise KeyringConfigError(
                "生产判据下签发密钥环里没有独立密钥（只有 dev / derived / hkdf2- 派生家族）；"
                "请配置真实 credential_keys kid，或仅在迁移窗口显式开启 "
                "GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY=1 / GRAPE_ALLOW_DEV_ENVELOPE=1")
        raise KeyringConfigError("签发密钥环里没有可用的签发 kid")
    return candidates[0]


def _get_current_key() -> tuple[str, bytes]:
    """获取当前签发密钥：(key_id, key_bytes)。

    _load_keys 不会因“无签发候选”失败（解密仍需历史 kid）；这里在签发时再选一次，
    没有候选才抛 KeyringConfigError。重选以 _keys 实际内容为准：_last_ordered 只服务
    审计快照，可能落后于环内密钥。独立 kid 在返回前再按公开材料校验兜底（防止
    手工/陈旧状态绕过选择路径）；dev/derived 家族由调用方按应急开关处理。
    环内存在非法项（空/非法 kid、坏 base64/长度）时整环拒绝签发，与启动门禁/011 同口径。
    """
    global _current_key_id
    _load_keys()
    from src.kernel.security_config import (
        credential_key_material_error_for, dev_envelope_forbidden_reasons, is_production)
    prod = is_production() or bool(dev_envelope_forbidden_reasons())
    invalid = _invalid_ring_items()
    if not _keys:
        if invalid:
            raise _invalid_ring_error([], invalid)
        raise RuntimeError("No credential key configured")
    # 非法项（空/空白/非法 kid、坏 base64/长度）整环拒绝签发，与启动门禁/011 同口径；
    # 读侧与 audit 仍可用有效项（audit 只走 _load_keys，不经过这里）。
    if invalid:
        raise _invalid_ring_error(list(_keys), invalid)
    if not _current_key_id or _current_key_id not in _keys:
        _current_key_id = _select_signing_kid(
            list(_keys), prod, invalid=(invalid if prod else None))
    kid = _current_key_id
    key = _keys[kid]
    material_error = credential_key_material_error_for(kid, key)
    if material_error:
        raise KeyringConfigError(
            f"凭据签发密钥 kid={kid} 的材料不独立，拒绝签发：{material_error}")
    return kid, key


def forbid_derived_credential_read() -> bool:
    """显式禁用「JWT_SECRET 派生」只读回退（默认关；迁移/回滚窗口后开启）。

    真值口径与 security_config 的 GRAPE_ALLOW_* 一致：1/true/yes/on（忽略大小写与空白）。
    """
    return os.environ.get(FORBID_DERIVED_READ_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def _get_key_by_id(key_id: str) -> bytes | None:
    """按 key_id 查找密钥（用于解密旧密钥加密的数据）。

    密钥环（security.json credential_keys）是唯一事实源；环里没有的 kid 再按
    「JWT_SECRET 派生」归位一次（只读兼容历史信封：``derived`` /
    ``derived-<8hex>`` / ``hkdf2-<8hex>``）。这条路径**不参与签发**——新信封永远
    用环里的当前 kid，存量由 scripts/migrations/011 重封到独立密钥。
    归位成功打一次性 WARNING：说明数据还挂在 JWT_SECRET 上（泄露即全解密）。

    环内命中优先于一切开关：显式配置的 kid（包括 derived 家族名）按环内密钥解。
    环内未命中且 ``GRAPE_FORBID_DERIVED_CREDENTIAL_READ`` 开启时不再派生回退，
    返回 None（调用方按 unknown key 处理）并打一次性 WARNING；默认关闭以保留
    迁移/回滚窗口。
    """
    _load_keys()
    key = _keys.get(key_id)
    if key is not None:
        return key
    if forbid_derived_credential_read():
        _warn_derived_read_forbidden_once(key_id)
        return None
    from src.kernel.security_config import derived_credential_key_for_kid
    legacy = derived_credential_key_for_kid(key_id)
    if legacy is None:
        return None
    _warn_legacy_derived_read_once(key_id)
    return legacy


def _warn_derived_read_forbidden_once(key_id: str) -> None:
    global _forbid_derived_warned
    if _forbid_derived_warned:
        return
    _forbid_derived_warned = True
    log.warning(
        "凭据解密：kid=%s 不在 credential_keys 环内，且 %s 已开启——禁止按 JWT_SECRET "
        "派生回退读取，按 unknown key 处理。确认 scripts/migrations/011 已清零；若该 kid "
        "仍需读取，请把它配入 credential_keys，或临时关闭该开关。",
        key_id, FORBID_DERIVED_READ_ENV)


def _warn_legacy_derived_read_once(key_id: str) -> None:
    global _legacy_warned
    if _legacy_warned:
        return
    _legacy_warned = True
    log.warning(
        "凭据密文仍挂在 JWT_SECRET 派生密钥上（kid=%s，只读兼容）——JWT_SECRET 泄露即可"
        "解密这些凭据。请用 scripts/migrations/011_rewrap_derived_credential_envelopes.py "
        "把它们重封到 credential_keys 里的独立密钥。", key_id)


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
    try:
        from src.kernel.security_config import check_kdf_salt_pin
        check_kdf_salt_pin()
    except Exception as e:  # noqa: BLE001 - 盐指纹不一致只告警，不阻断启动
        log.warning("credential kdf salt pin check skipped (non-fatal): %s", e)


def _ensure_signable_key() -> tuple[str, bytes]:
    """获取签发密钥；当前 kid 在生产判据/应急开关下不可签发时改选。

    生产判据下 dev 归 GRAPE_ALLOW_DEV_ENVELOPE、derived 家族归
    GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY 分别放行，与 _select_signing_kid 同源；
    独立 kid 的材料独立性在本函数、_get_current_key 与 _select_signing_kid 均按公开
    校验拒绝，选不出可签发 kid 或材料不独立时抛 KeyringConfigError。家族判定统一用
    strip 后的 kid，避免 ``"dev "`` 之类未规范化值被当作独立 kid。
    """
    global _current_key_id
    kid, key = _get_current_key()
    from src.kernel.security_config import (
        allow_derived_credential_key, allow_dev_envelope,
        credential_key_material_error_for,
        dev_envelope_forbidden_reasons, is_production)
    prod = is_production() or bool(dev_envelope_forbidden_reasons())
    material_error = credential_key_material_error_for(kid, key)
    if material_error:
        # 独立 kid 材料不独立：不签发，交 _select_signing_kid 按同一校验拒绝并带出原因
        with _load_lock:
            new_kid = _select_signing_kid(list(_keys), prod)
            _current_key_id = new_kid
            return new_kid, _keys[new_kid]
    kid_norm = kid.strip()
    if not prod:
        return kid, key
    if kid_norm == DEV_KID and allow_dev_envelope():
        return kid, key
    if _is_derived_kid(kid_norm) and allow_derived_credential_key():
        return kid, key
    if kid_norm != DEV_KID and not _is_derived_kid(kid_norm):
        return kid, key
    with _load_lock:
        new_kid = _select_signing_kid(list(_keys), prod)
        _current_key_id = new_kid
        return new_kid, _keys[new_kid]


def encrypt(plaintext: str) -> str:
    """加密明文，返回 {key_id}:{nonce_b64}:{ciphertext_b64}。

    明文空字符串直接返回空字符串，不加密。

    生产判据命中时拒绝明文降级、dev 信封与未显式放行的派生家族信封：dev 是公开
    常量，派生密钥由 JWT_SECRET 推出（泄露即可解密），两者都会写出生产侧注定
    解不开或不该由 JWT_SECRET 解开的密文。cryptography 缺失时按同一判据拒绝降级。
    """
    if not plaintext:
        return ""

    from src.kernel.security_config import (
        allow_derived_credential_key, dev_envelope_forbidden_reasons,
        forbid_dev_envelope_reason)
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
    kid_norm = kid.strip()
    # Issue #4367 B：禁令判据叠加（目标库 DSN/env/主机命中即算）——信封 kid 落库前最后闸口。
    if _forbidden and kid_norm == DEV_KID:
        raise KeyringConfigError(
            "refusing to seal credentials with the built-in 'dev' key while dev-envelope "
            f"issuance is forbidden (production signals: {_forbidden}): the sealed rows "
            "would be undecryptable on credential-key-configured workers. Configure real "
            "credential_keys in configs/security.json; emergency override requires explicit "
            "GRAPE_ALLOW_DEV_ENVELOPE=1 (Issue #4367 B)."
        )
    # 派生家族不受 dev 应急开关放行：JWT_SECRET 泄露即可解密这类信封。
    # _forbidden 在 allow_dev 打开时为空，这里按原始判据独立判定，作为落库前最后闸口。
    if _is_derived_kid(kid_norm) and not allow_derived_credential_key():
        _prod_reasons = _forbidden or "; ".join(dev_envelope_forbidden_reasons())
        if _prod_reasons:
            raise KeyringConfigError(
                "refusing to seal credentials with a JWT-derived key while credential-key "
                f"derivation is forbidden (kid={kid}, production signals: {_prod_reasons}): "
                "the sealed rows would be decryptable by anyone holding JWT_SECRET. Configure "
                "an independent credential_keys kid in configs/security.json; emergency override "
                "requires explicit GRAPE_ALLOW_DERIVED_CREDENTIAL_KEY=1 (GRAPE_ALLOW_DEV_ENVELOPE "
                "does not permit derived keys)."
            )
    # 独立 kid 复用 JWT/dev 公钥材料：即使 _ensure_signable_key 被替换或状态陈旧，
    # 落库前仍按与启动门禁同源的公开校验拒绝（材料命中不依赖生产判据）。
    if kid_norm != DEV_KID and not _is_derived_kid(kid_norm):
        from src.kernel.security_config import credential_key_material_error_for
        _material_error = credential_key_material_error_for(kid_norm, key)
        if _material_error:
            raise KeyringConfigError(
                "refusing to seal credentials with non-independent key material "
                f"(kid={kid}): {_material_error}. Configure a random credential_keys kid "
                "unrelated to JWT_SECRET / jwt.secret_keys.")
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
