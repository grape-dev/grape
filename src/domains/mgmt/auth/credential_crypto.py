import base64
import os
import re
import secrets
import threading

from src.kernel.config import log

_keys: dict[str, bytes] = {}
_current_key_id: str = ""
_loaded = False
_load_lock = threading.Lock()

_last_ordered: list[str] = []
_last_invalid: list[str] = []

DEV_KID = "dev"

_legacy_warned = False

FORBID_DERIVED_READ_ENV = "GRAPE_FORBID_DERIVED_CREDENTIAL_READ"
_forbid_derived_warned = False

REQUIRED_KIDS_ENV = "GRAPE_REQUIRED_CREDENTIAL_KIDS"

_KID_RE = re.compile(r"[A-Za-z0-9_.-]+")


class KeyringConfigError(RuntimeError):
    pass


def _parse_keyring(raw: str) -> tuple[dict[str, bytes], list[str], list[str]]:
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
            log.error("credential key ring is EMPTY (no valid kid:base64-32B pair parsed) — "
                      "encrypt/decrypt would fall back to the built-in dev key. Not latching, "
                      "will retry on next call. 检查 configs/security.json 的 credential_keys。")
            return

        prod = is_production() or bool(dev_envelope_forbidden_reasons())

        from src.kernel.security_config import credential_key_material_error_for
        for _kid, _key in parsed.items():
            if _kid == DEV_KID or _is_derived_kid(_kid):
                continue
            _material_error = credential_key_material_error_for(_kid, _key)
            if _material_error:
                log.warning(
                    "credential_keys: 独立 kid 材料不独立，禁止用于签发：%s",
                    _material_error)

        _keys.update(parsed)
        if not _current_key_id:
            try:
                _current_key_id = _select_signing_kid(
                    list(_keys), prod, invalid=(invalid if prod else None))
            except KeyringConfigError:
                _current_key_id = ""
        _loaded = True


def _is_derived_kid(kid: str) -> bool:
    kid = (kid or "").strip()
    return kid == "derived" or kid.startswith("derived-") or kid.startswith("hkdf2-")


def _invalid_ring_error(ordered: list[str], invalid: list[str]) -> KeyringConfigError:
    ring = ",".join(ordered) or "-"
    return KeyringConfigError(
        "credential_keys 存在非法项（" + ",".join(invalid) + "），拒绝签发：请按 "
        "kid:base64-32B 修正配置（kid 仅允许字母/数字/_/./-；空 kid、空白 kid 与非法字符均不可用）；"
        "有效 kid=" + ring + "（dev / derived / hkdf2- 家族仍按应急开关处理）")


def _invalid_ring_items() -> list[str]:
    if not _last_invalid or set(_last_ordered) != set(_keys):
        return []
    return list(_last_invalid)


def _select_signing_kid(ordered: list[str], prod: bool, invalid: list[str] | None = None) -> str:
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
    return os.environ.get(FORBID_DERIVED_READ_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def _get_key_by_id(key_id: str) -> bytes | None:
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
    try:
        res = audit_keyring()
        if res.get("error"):
            log.warning("credential keyring startup audit: %s", res["error"])
    except Exception as e:
        log.warning("credential keyring startup audit skipped (non-fatal): %s", e)
    try:
        from src.kernel.security_config import check_kdf_salt_pin
        check_kdf_salt_pin()
    except Exception as e:
        log.warning("credential kdf salt pin check skipped (non-fatal): %s", e)


def _ensure_signable_key() -> tuple[str, bytes]:
    global _current_key_id
    kid, key = _get_current_key()
    from src.kernel.security_config import (
        allow_derived_credential_key, allow_dev_envelope,
        credential_key_material_error_for,
        dev_envelope_forbidden_reasons, is_production)
    prod = is_production() or bool(dev_envelope_forbidden_reasons())
    material_error = credential_key_material_error_for(kid, key)
    if material_error:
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
    if not plaintext:
        return ""

    from src.kernel.security_config import (
        allow_derived_credential_key, dev_envelope_forbidden_reasons,
        forbid_dev_envelope_reason)
    _forbidden = forbid_dev_envelope_reason()

    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        if _forbidden:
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
        log.warning("cryptography library not installed, storing plaintext (dev mode)")
        return plaintext

    kid, key = _ensure_signable_key()
    kid_norm = kid.strip()
    if _forbidden and kid_norm == DEV_KID:
        raise KeyringConfigError(
            "refusing to seal credentials with the built-in 'dev' key while dev-envelope "
            f"issuance is forbidden (production signals: {_forbidden}): the sealed rows "
            "would be undecryptable on credential-key-configured workers. Configure real "
            "credential_keys in configs/security.json; emergency override requires explicit "
            "GRAPE_ALLOW_DEV_ENVELOPE=1 (Issue #4367 B)."
        )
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

    def __init__(self, kid: str):
        self.kid = kid
        super().__init__(f"credential key unknown for kid={kid}")


def decrypt(encrypted: str) -> str:
    if not encrypted:
        return ""

    parts = encrypted.split(":", 2)
    if len(parts) != 3:
        return encrypted

    kid, nonce_b64, ct_b64 = parts
    key = _get_key_by_id(kid)
    if key is None:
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
        raise
    except Exception as e:
        raise ValueError(f"Decrypt failed: {e}")


def decrypt_field_or_empty(raw: str, *, field: str = "unknown", repo_key: str = "") -> str:
    if not raw:
        return ""
    try:
        return decrypt(raw) or ""
    except Exception as e:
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
