"""JWT 工具——双 token 机制（access + refresh）+ 密钥轮换（kid）。

集群多实例共享：所有实例配同一个 JWT_SECRET 环境变量。

密钥轮换（kid）：
  - 生产环境通过 JWT_SECRET_KEYS 配置多密钥池，格式 "kid1:secret1,kid2:secret2"
  - JWT_KID_CURRENT 指定当前签发密钥的 kid
  - 签发时 payload 加 kid 字段，用对应 secret 签名
  - 验签时先尝试从 payload 取 kid，从密钥池查 secret；生产判据下已配置有效池时
    无 kid 拒绝（显式开启 JWT_ALLOW_LEGACY_NOKID 时兼容回退 JWT_SECRET）
  - 轮换流程：添加新密钥到 JWT_SECRET_KEYS → 修改 JWT_KID_CURRENT → 旧密钥保留 30 天 → 移除

Access Token：
  - 短有效期（15 分钟）
  - 用于 API 请求 Authorization: Bearer ***
  - 存 localStorage（JS 可读）

Refresh Token：
  - 长有效期（7 天滚动续期）+ 绝对上限（30 天）
  - 只用于 POST /auth/refresh 换新的 access_token
  - 存 HttpOnly cookie——XSS 偷不到
  - max_exp：首次签发时写入，refresh 时继承不更新——30 天后强制登录

主动撤销：
  - refresh_token 里存 token_version
  - 改密码/logout 时 token_version + 1 → 旧 token 版本不匹配 → 失效
  - verify 时需要对比数据库的 token_version（在 deps.py/auth.py 里做）
"""
import hashlib
import os
import time
import logging
import secrets
import threading
from functools import lru_cache
from jose import jwt, JWTError

# JWT_SECRET 从环境变量获取——不提供任何已知默认值（防 token 伪造，fail-closed）。
# 显式配置必须以环境变量 JWT_SECRET 或密钥轮换池（security.json）提供。
JWT_SECRET = os.environ.get("JWT_SECRET", "")
JWT_ALGORITHM = "HS256"

# ===== 管理员 token 作用域（Issue #4224）=====
# 管理员仍在使用初始/默认口令时只能拿受限 token：仅可调改密接口，
# 其余管理接口由 require_admin 返回 403 PASSWORD_CHANGE_REQUIRED。
# 语义：claim 缺省/空串 = 全权（旧 token 与已改密环境零回归）；
#       pwd_change 或任何未知非空值 = 受限（fail-closed，防新增作用域被误当全权）。
ADMIN_SCOPE_PWD_CHANGE = "pwd_change"


def is_restricted_admin_scope(scope: str | None) -> bool:
    """是否为受限管理员作用域：缺省/空串为全权，其余非空值一律按受限处理。"""
    return bool(scope)


# 兼容常量：历史默认文件名，现为空串，不再提供任何可预测回退密钥
_DEFAULT_SECRET = ""

# 密钥轮换（kid）配置
# 从 configs/security.json 读取（通过 security_config 模块）
from src.kernel.security_config import (
    get_jwt_secret_keys, get_jwt_kid_current, is_production,
    get_admin_jwt_secret_keys, get_admin_jwt_kid_current, parse_secret_pool,
    admin_jwt_config_error,
    secret_material_error,
)

_log = logging.getLogger("devops-bot")
# 配置池快照：导入时取值；仅当 (get_jwt_secret_keys(), get_jwt_kid_current()) 相对快照
# 变化时 _refresh_user_pool 重算下面的模块级池变量。
_POOL_SNAPSHOT = (get_jwt_secret_keys(), get_jwt_kid_current())
_SECRET_KEYS_RAW, JWT_KID_CURRENT = _POOL_SNAPSHOT

def _parse_secret_keys(raw: str) -> dict:
    """解析 JWT_SECRET_KEYS 环境变量为 {kid: secret} 字典。"""
    result = {}
    if not raw:
        return result
    for pair in raw.split(","):
        pair = pair.strip()
        if ":" in pair:
            kid, secret = pair.split(":", 1)
            kid = kid.strip()
            secret = secret.strip()
            if kid and secret:
                result[kid] = secret
    return result


def _evaluate_user_pool(raw: str, kid_current: str) -> tuple[dict[str, str], str, str, str]:
    """解析并校验 security.json 用户 JWT 池：返回 (keys, signing_kid, signing_secret, error)。

    - (raw, kid_current) 均空 → 无池：空 keys、空 error，走 JWT_SECRET / 开发随机回退；
    - 配置非空 → 语法必须合法（parse_secret_pool）；raw 非空时 kid_current 必须非空且
      命中池内，raw 为空但 kid_current 非空也报错；池内每个 secret ≥32 字符；
    - 配置非法 → 返回已解析 keys（供旧 kid 验签）但清空 signing 字段并给出明确 error，
      调用方据此 fail-closed，绝不回退 env/随机密钥。
    """
    raw = raw or ""
    kid_current = kid_current or ""
    if not raw and not kid_current:
        return {}, "", "", ""
    if not raw:
        return {}, "", "", "jwt.kid_current 已配置但 jwt.secret_keys 为空：无法从轮换池签发"
    pool, err = parse_secret_pool(raw, "jwt.secret_keys")
    if err:
        return {}, "", "", err
    if not kid_current:
        return pool, "", "", "jwt.kid_current 未配置：jwt.secret_keys 轮换池必须指定当前签发 kid"
    if kid_current not in pool:
        return pool, "", "", f"jwt.kid_current 不在 jwt.secret_keys 中：{kid_current}"
    for entry_kid, entry_secret in pool.items():
        if len(entry_secret) < 32:
            return pool, "", "", f"jwt.secret_keys[{entry_kid}] 过短（至少 32 字符）"
    return pool, kid_current, pool[kid_current], ""


# 密钥池：kid → secret；配置池非法时保留已解析条目用于旧 kid 验签
_SECRET_KEYS, _SIGNING_KID, _SIGNING_SECRET, _USER_POOL_ERROR = _evaluate_user_pool(
    _SECRET_KEYS_RAW, JWT_KID_CURRENT)

# 过期时间
ACCESS_TOKEN_TTL = 15 * 60       # 15 分钟
REFRESH_TOKEN_TTL = 7 * 24 * 3600  # 7 天（滚动续期）
REFRESH_MAX_LIFETIME = 30 * 24 * 3600  # 30 天（绝对上限——防 token 永久存活）

# 已知不安全的默认值——生产环境拒绝启动（历史默认/常见占位，显式配置也一并拦截）
_INSECURE_SECRETS = {"", "grape-dev-secret-change-in-production", "change-me-in-production", "grape-dev"}

# 开发/测试模式进程内随机兜底密钥（无 JWT_SECRET/密钥池 时生成，不可预测）
_DEV_EPHEMERAL_SECRET = ""

ALLOW_LEGACY_NOKID_ENV = "JWT_ALLOW_LEGACY_NOKID"
_LEGACY_NOKID_FALLBACK_COUNT = 0


def _allow_legacy_nokid() -> bool:
    return os.environ.get(ALLOW_LEGACY_NOKID_ENV, "").strip().lower() in ("1", "true", "yes", "on")

# 用户 JWT 池刷新锁：与 _POOL_SNAPSHOT 配套，保证重算与读取看到完整的一组池变量。
_POOL_LOCK = threading.RLock()


def _refresh_user_pool() -> bool:
    """配置池相对快照变化时重算用户 JWT 池变量与配置错误；返回是否刷新。

    快照是 ``(get_jwt_secret_keys(), get_jwt_kid_current())`` 的原始值；未变化时直接
    返回 False，不覆盖模块变量（兼容只 monkeypatch ``_SECRET_KEYS`` / ``_SIGNING_*``
    的测试）。配置池增删、kid_current 切换或校验结果变化时一次性重算
    ``_SECRET_KEYS``、``_SIGNING_KID``、``_SIGNING_SECRET``、``JWT_KID_CURRENT``、
    ``_USER_POOL_ERROR`` 并推进快照。配置非法时清空签发密钥，但保留已解析
    ``_SECRET_KEYS`` 供旧 kid 验签。
    """
    global _POOL_SNAPSHOT, _SECRET_KEYS_RAW, JWT_KID_CURRENT, _USER_POOL_ERROR
    global _SECRET_KEYS, _SIGNING_KID, _SIGNING_SECRET
    current = (get_jwt_secret_keys(), get_jwt_kid_current())
    if current == _POOL_SNAPSHOT:
        return False
    with _POOL_LOCK:
        current = (get_jwt_secret_keys(), get_jwt_kid_current())
        if current == _POOL_SNAPSHOT:
            return False
        raw, kid_current = current
        keys, signing_kid, signing_secret, error = _evaluate_user_pool(raw, kid_current)
        _SECRET_KEYS_RAW = raw
        JWT_KID_CURRENT = kid_current
        _SECRET_KEYS = keys
        _SIGNING_KID = signing_kid
        _SIGNING_SECRET = signing_secret
        _USER_POOL_ERROR = error
        _POOL_SNAPSHOT = current
        return True


def user_pool_config_error() -> str:
    """当前 security.json 用户 JWT 池配置错误；空串=无池或池配置合法。"""
    _refresh_user_pool()
    with _POOL_LOCK:
        return _USER_POOL_ERROR


def _user_prod_reasons() -> str:
    """用户 JWT 生产判据（is_production() 或 DB/主机判据）命中原因串；空串=开发/测试。"""
    from src.kernel.security_config import dev_envelope_forbidden_reasons
    reasons = list(dev_envelope_forbidden_reasons())
    # jwt_utils.is_production 可能被测试单独 monkeypatch；dev_envelope_forbidden_reasons
    # 走 security_config.is_production，两条来源都要计入生产判据。
    if is_production() and not any("env=production" in r for r in reasons):
        reasons.insert(0, "security.json env=production")
    return "; ".join(reasons)


def _is_strong_secret(secret: str) -> bool:
    """HS256 强密钥判定：非空、非黑名单、长度 >= 32 字节。"""
    return bool(secret) and secret not in _INSECURE_SECRETS and len(secret) >= 32


def _ensure_dev_ephemeral_secret() -> str:
    """开发/测试模式兜底：进程内一次性生成随机密钥。

    每次进程启动生成不同值（重启后旧 token 失效，可接受）；不落盘、不可预测。
    """
    global _DEV_EPHEMERAL_SECRET
    if not _DEV_EPHEMERAL_SECRET:
        _DEV_EPHEMERAL_SECRET = secrets.token_urlsafe(48)
        _log.warning("JWT_SECRET 未配置：使用进程内随机密钥（仅开发/测试；生产环境必须配置 JWT_SECRET 或密钥池）")
    return _DEV_EPHEMERAL_SECRET


def validate_jwt_secret() -> bool:
    """校验签名密钥安全性。生产判据下必须由合法 jwt 池签发。

    返回 False 当且仅当：
    - jwt 池配置错误（kid_current 缺失/不在池、语法错、secret 过短等）→ False（即使
      JWT_SECRET 很强也不放行）；
    - 无配置池且命中生产判据（is_production() 或 DB/主机判据）→ False（即使
      JWT_SECRET 很强也不放行）；
    其余：池配置合法 → True；非生产无池时强 JWT_SECRET → True，否则开发随机兜底 → True。
    """
    _refresh_user_pool()
    with _POOL_LOCK:
        if _USER_POOL_ERROR:
            return False
        if _SIGNING_SECRET and _SIGNING_KID:
            return True
        if _user_prod_reasons():
            return False
        if _is_strong_secret(JWT_SECRET):
            return True
        return True  # 非生产无池：dev 进程内随机兜底


def _get_signing_secret() -> tuple[str, str]:
    """获取签发密钥和对应的 kid。

    返回 (secret, kid)。
    优先使用 kid 密钥池中的密钥；未配置时：生产判据命中 → 抛 RuntimeError（不得回退
    JWT_SECRET/开发随机密钥）；非生产 → 强 JWT_SECRET → 开发随机兜底密钥。
    调用前刷新配置池快照，security.json 热更新后自动切到新 kid。
    配置了 jwt 池但配置非法时同样抛 RuntimeError（fail-closed）。
    """
    _refresh_user_pool()
    with _POOL_LOCK:
        if _USER_POOL_ERROR:
            raise RuntimeError(f"用户 JWT 密钥池配置错误：{_USER_POOL_ERROR}")
        if _SIGNING_SECRET and _SIGNING_KID:
            return _SIGNING_SECRET, _SIGNING_KID
        reasons = _user_prod_reasons()
        if reasons:
            raise RuntimeError(
                "用户 JWT 密钥轮换池未配置：生产判据命中（" + reasons + "），无池时不得"
                "回退 JWT_SECRET 或开发随机密钥；请在 configs/security.json 配置 "
                "jwt.secret_keys 与 jwt.kid_current")
        if _is_strong_secret(JWT_SECRET):
            return JWT_SECRET, ""
        # 无 kid、无强 JWT_SECRET、非生产：开发/测试进程内随机兜底
        return _ensure_dev_ephemeral_secret(), ""


def _get_verify_secret(kid: str) -> str | None:
    """根据 kid 获取验签密钥。

    D46 P1-5: 区分"有 kid 但未知"和"无 kid"两种情况。
    - 有 kid 且在密钥池中且 secret ≥32 字符 → 返回对应 secret
    - 有 kid 但未知、或配置池内该 secret <32 字符 → 返回 None（拒绝验签）
    - 无 kid（旧 token）：生产判据下已配置 jwt 池（含池处于错误态）→ 默认返回 None，
      仅显式开启 JWT_ALLOW_LEGACY_NOKID 时回退强 JWT_SECRET；非生产或未配池保持
      强 JWT_SECRET 回退，无强 env 且生产判据下返回 None，非生产用开发随机兜底密钥
    调用前刷新配置池快照：轮换保留旧 kid 时旧 token 仍可验，移除后拒绝；配置校验
    失败时 `_SECRET_KEYS` 仍保留已解析条目（≥32 的旧 kid 仍可验）。
    """
    global _LEGACY_NOKID_FALLBACK_COUNT
    _refresh_user_pool()
    with _POOL_LOCK:
        if kid:
            secret = _SECRET_KEYS.get(kid)
            if not secret:
                return None
            # 配置池非空时短 secret 即使 kid 命中也不得验签；模块变量 hook（无配置池）
            # 保持既有测试兼容。
            if _SECRET_KEYS_RAW and len(secret) < 32:
                return None
            return secret
        # 无 kid → fallback 到 JWT_SECRET（兼容旧 token）；生产判据下不用开发随机密钥
        pool_configured = bool(_SECRET_KEYS_RAW or JWT_KID_CURRENT or _USER_POOL_ERROR)
        if pool_configured and _user_prod_reasons():
            if not _allow_legacy_nokid():
                return None
            if not _is_strong_secret(JWT_SECRET):
                return None
            _LEGACY_NOKID_FALLBACK_COUNT += 1
            _log.warning(
                "JWT_ALLOW_LEGACY_NOKID 已开启：无 kid 用户 token 回退 JWT_SECRET 验签"
                "（%s 次）", _LEGACY_NOKID_FALLBACK_COUNT)
            return JWT_SECRET
        if _is_strong_secret(JWT_SECRET):
            return JWT_SECRET
        if _user_prod_reasons():
            return None
        return _ensure_dev_ephemeral_secret()


# ===== 管理员 token 独立签名密钥（security.json admin_jwt 轮换池 + env 兼容回退）=====

_ADMIN_POOL_LABEL = "admin_jwt.secret_keys"
_ADMIN_SIGNING_PURPOSE = "管理员 token 必须使用与用户 JWT 无关的独立密钥"


def _admin_validate_signing_pool(entries: tuple[tuple[str, str], ...],
                                 kid_current: str) -> tuple[str, str, str]:
    """校验轮换池并选出当前签发密钥：返回 (kid, secret, error)。

    ``kid_current`` 必须命中池内，池内每个 secret ≥32 字符，且每个 secret 不得等于
    ``JWT_SECRET`` 或 ``jwt.secret_keys`` 任一 secret（与启动门禁
    ``admin_jwt_startup_error()`` 同口径，热加载后的运行期签发/验签同样生效）；
    失败返回错误文本，由调用方决定抛 RuntimeError 或按无密钥处理。
    """
    pool = dict(entries)
    if not kid_current or kid_current not in pool:
        return "", "", ("admin_jwt.kid_current 未配置或不在 admin_jwt.secret_keys 中："
                        "轮换池必须显式指定当前签发 kid")
    for entry_kid, entry_secret in entries:
        if len(entry_secret) < 32:
            return "", "", f"admin_jwt.secret_keys[{entry_kid}] 过短（至少 32 字符）"
        mat_err = secret_material_error(
            entry_secret, f"admin_jwt.secret_keys[{entry_kid}]", _ADMIN_SIGNING_PURPOSE)
        if mat_err:
            return "", "", mat_err
    return kid_current, pool[kid_current], ""


def _admin_validate_env_key(env_secret: str) -> str:
    """env 回退密钥校验：空串=可用，否则错误文本（长度 + 材料不得复用 JWT 密钥）。"""
    if len(env_secret) < 32:
        return "ADMIN_JWT_SECRET 过短（至少 32 字符）"
    return secret_material_error(env_secret, "ADMIN_JWT_SECRET", _ADMIN_SIGNING_PURPOSE)


def _admin_material_key() -> tuple[str, str]:
    """校验缓存的材料维度：JWT_SECRET env 与 jwt.secret_keys 原文。

    管理端密钥是否“复用用户 JWT 材料”取决于这两项；它们任一变化（env 重启或
    security.json jwt 池热加载轮换）都必须让 admin 校验缓存失效，否则会把旧的
    通过/拒绝结果粘住。
    """
    return ((os.environ.get("JWT_SECRET", "") or "").strip(),
            get_jwt_secret_keys() or "")


@lru_cache(maxsize=16)
def _admin_pool_entries_cached(pool_raw: str) -> tuple[tuple[tuple[str, str], ...], str]:
    """按池原文缓存解析结果：((kid, secret) 条目, 解析错误)。

    缓存值只含不可变 tuple；需要 dict 的调用方自行复制，不暴露可变内部 dict。
    """
    pool, err = parse_secret_pool(pool_raw, _ADMIN_POOL_LABEL)
    if err:
        return (), err
    return tuple(pool.items()), ""


@lru_cache(maxsize=16)
def _admin_signing_state_cached(pool_raw: str, kid_current: str,
                                jwt_secret_env: str, jwt_pool_raw: str) -> tuple[str, str, str]:
    """按 (池原文, kid_current, JWT 材料快照) 缓存签发校验结果：(kid, secret, 错误文本)。"""
    entries, _parse_err = _admin_pool_entries_cached(pool_raw)
    return _admin_validate_signing_pool(entries, kid_current)


@lru_cache(maxsize=16)
def _admin_env_key_cached(env_secret: str, jwt_secret_env: str,
                          jwt_pool_raw: str) -> str:
    """按 (env 原值, JWT 材料快照) 缓存回退密钥校验结果；任一变化即换 key 重算。"""
    return _admin_validate_env_key(env_secret)


def _clear_admin_key_caches() -> None:
    """清空管理端密钥解析/校验/运行时材料校验缓存（测试隔离或强制刷新用）。"""
    _admin_pool_entries_cached.cache_clear()
    _admin_signing_state_cached.cache_clear()
    _admin_env_key_cached.cache_clear()
    _admin_runtime_config_error_cached.cache_clear()


def _admin_secret_pool() -> tuple[dict[str, str], str]:
    """security.json admin_jwt.secret_keys 轮换池；未配置返回 ({}, "")。

    只读池原文解析缓存，不做池内全量校验；返回新 dict（缓存条目为不可变 tuple，调用方
    修改返回值不影响缓存与其它调用方）。
    """
    raw = get_admin_jwt_secret_keys()
    if not raw:
        return {}, ""
    entries, err = _admin_pool_entries_cached(raw)
    return dict(entries), err


def _admin_dev_secret() -> str:
    """开发/测试回退密钥：普通签发密钥的域分离哈希（不等于 JWT_SECRET 原值）。"""
    base = _get_signing_secret()[0]
    return hashlib.sha256(b"grape-admin-jwt:" + base.encode("utf-8")).hexdigest()


def _admin_prod_reasons() -> str:
    """生产判据命中原因串（空串=开发/测试）；命中时不得回退开发域分离哈希。"""
    from src.kernel.security_config import dev_envelope_forbidden_reasons
    return "; ".join(dev_envelope_forbidden_reasons())


def _admin_runtime_inputs() -> tuple[str, str, str, str, str, str]:
    """管理端运行时校验的原始输入快照（缓存键）。

    ``(池原文, kid_current, env ADMIN_JWT_SECRET, env JWT_SECRET, jwt 池原文, 生产判据)``。
    池或 env 已配置时材料独立性在开发态同样校验、校验结果与生产判据无关，生产判据用
    空串占位；两者都未配置时才计入（决定是否允许开发域分离哈希回退）。
    """
    pool_raw = get_admin_jwt_secret_keys()
    kid_current = get_admin_jwt_kid_current()
    admin_env = (os.environ.get("ADMIN_JWT_SECRET") or "").strip()
    jwt_secret = (os.environ.get("JWT_SECRET") or "").strip()
    jwt_pool_raw = get_jwt_secret_keys()
    prod_reasons = "" if (pool_raw or admin_env) else _admin_prod_reasons()
    return pool_raw, kid_current, admin_env, jwt_secret, jwt_pool_raw, prod_reasons


@lru_cache(maxsize=64)
def _admin_runtime_config_error_cached(pool_raw: str, kid_current: str, admin_env: str,
                                       jwt_secret: str, jwt_pool_raw: str,
                                       prod_reasons: str) -> str:
    """按全部原始输入缓存管理端运行时校验（与启动门禁共用 admin_jwt_config_error）。"""
    return admin_jwt_config_error(pool_raw, kid_current, admin_env,
                                  jwt_secret, jwt_pool_raw, prod_reasons)


def _admin_runtime_config_error() -> str:
    """管理端运行时签发/验签的配置校验错误（空串=通过），按原始输入缓存。"""
    return _admin_runtime_config_error_cached(*_admin_runtime_inputs())


def _admin_signing_key() -> tuple[str, str]:
    """管理员 token 独立签名密钥与 kid：admin_jwt 轮换池 > env > 开发域分离哈希。

    ``secret_keys`` 非空时 ``kid_current`` 必须命中池内，且池内每个 secret ≥32 字符，
    否则抛 RuntimeError——配置了轮换池却解析失败不得静默回退 env，否则轮换与吊销
    失效。生产判据命中且轮换池与 env 都未配置时 fail-closed 抛错。池解析按池原文
    缓存、签发校验按 ``(池原文, kid_current)`` 缓存、env 回退按 env 原值缓存；运行时
    材料独立性（复用 JWT_SECRET/jwt.secret_keys、env 过短/复用）复用
    ``admin_jwt_config_error`` 并按原始配置/env 缓存，开发回退每次现算。
    """
    pool_raw = get_admin_jwt_secret_keys()
    if pool_raw:
        _entries, parse_err = _admin_pool_entries_cached(pool_raw)
        if parse_err:
            raise RuntimeError(f"admin_jwt 配置无效：{parse_err}")
        kid, secret, signing_err = _admin_signing_state_cached(
            pool_raw, get_admin_jwt_kid_current() or "", *_admin_material_key())
        if signing_err:
            raise RuntimeError(signing_err)
        err = _admin_runtime_config_error()
        if err:
            raise RuntimeError(err)
        return secret, kid
    env_secret = (os.environ.get("ADMIN_JWT_SECRET") or "").strip()
    if env_secret:
        err = _admin_env_key_cached(env_secret, *_admin_material_key())
        if err:
            raise RuntimeError(err)
        err = _admin_runtime_config_error()
        if err:
            raise RuntimeError(err)
        return env_secret, ""
    err = _admin_runtime_config_error()
    if err:
        raise RuntimeError(err)
    return _admin_dev_secret(), ""


def _admin_verify_secret(kid: str) -> str | None:
    """管理员 token 验签密钥；无法确定返回 None（fail-closed）。

    - 有 kid：只在 security.json ``admin_jwt.secret_keys`` 查（未知 kid、池未配置、解析
      失败或 secret 过短一律拒绝），不回退 env——否则移除旧 kid 后旧 token 仍可验。
      查池走解析缓存，只校验命中 secret 的长度；复用 JWT 材料/配置错误时同样拒绝。
    - 无 kid：兼容旧 token——env ``ADMIN_JWT_SECRET``（≥32 字符且不得复用 JWT 材料）；
      未设置时开发/测试回退域分离哈希，生产判据下无 env 则拒绝。
    """
    if kid:
        if not isinstance(kid, str):
            return None
        pool, err = _admin_secret_pool()
        if err:
            return None
        secret = pool.get(kid)
        if not secret or len(secret) < 32:
            return None
        if _admin_runtime_config_error():
            return None
        return secret
    env_secret = (os.environ.get("ADMIN_JWT_SECRET") or "").strip()
    if env_secret:
        if _admin_env_key_cached(env_secret, *_admin_material_key()):
            return None
        if _admin_runtime_config_error():
            return None
        return env_secret
    if _admin_runtime_config_error():
        return None
    if _admin_prod_reasons():
        return None
    return _admin_dev_secret()


def _admin_signing_secret() -> str:
    """兼容包装：只取管理员签名密钥；新代码用 :func:`_admin_signing_key` 同时取 kid。"""
    return _admin_signing_key()[0]


def create_access_token(user_id: str, username: str, token_version: int = 0,
                        login_provider: str = "", role: str = "", scope: str = "") -> str:
    """签发 access token——短有效期（15 分钟），用于 API 请求。

    access_token 不带 max_exp——30 天上限只管控 refresh 长令牌。
    login_provider：登录来源平台（gitcode/github），用于 _get_user_provider_and_token
    按登录平台优先返回对应 token。密码登录/旧 token 缺省空值，fallback 到现有逻辑。
    role：admin 时置 'admin'，供 require_admin 校验；普通用户缺省空。
    """
    if role == "admin":
        secret, kid = _admin_signing_key()
    else:
        secret, kid = _get_signing_secret()
    payload = {
        "sub": str(user_id),
        "username": username,
        "type": "access",
        "ver": token_version,
        "iat": int(time.time()),
        "exp": int(time.time()) + ACCESS_TOKEN_TTL,
    }
    if kid:
        payload["kid"] = kid
    if login_provider:
        payload["login_provider"] = login_provider
    if role:
        payload["role"] = role
    if scope:
        payload["scope"] = scope
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def create_refresh_token(user_id: str, username: str, token_version: int = 0,
                         max_exp: int = None, login_provider: str = "", role: str = "", scope: str = "") -> str:
    """签发 refresh token——长有效期（7 天滚动）+ 绝对上限（30 天）。

    max_exp：绝对过期时间戳（首次签发时 = now + 30 天）。
    refresh 换新 refresh 时继承旧 max_exp 不重新生成。
    到达 max_exp 后强制登录——防止 token 永久存活。
    login_provider：登录来源平台（gitcode/github），滚动续期时继承，
    使刷新后的 access_token 仍携带登录来源。
    role：admin 时置 'admin'；供 /api/admin/refresh 校验。
    """
    if role == "admin":
        secret, kid = _admin_signing_key()
    else:
        secret, kid = _get_signing_secret()
    now = int(time.time())
    if max_exp is None:
        # 首次签发——设置 30 天绝对上限
        max_exp = now + REFRESH_MAX_LIFETIME
    payload = {
        "sub": str(user_id),
        "username": username,
        "type": "refresh",
        "ver": token_version,
        "max_exp": max_exp,  # 绝对上限——refresh 时继承不更新
        "iat": now,
        "exp": now + REFRESH_TOKEN_TTL,  # 滚动续期——每次 refresh 重新算 7 天
    }
    if kid:
        payload["kid"] = kid
    if login_provider:
        payload["login_provider"] = login_provider
    if role:
        payload["role"] = role
    if scope:
        payload["scope"] = scope
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def verify_access_token(token: str) -> dict | None:
    """验证 access token——返回 payload 或 None。

    只验证签名和过期——不查数据库。
    token_version 校验在 deps.py 里做（对比数据库）。
    """
    try:
        # 先解码 header 取 kid（不验签）
        unverified = jwt.get_unverified_claims(token)
        if unverified.get("role") == "admin":
            # admin 专属密钥验签：有 kid 只查 admin_jwt 池；无 kid 兼容旧 env/开发密钥
            try:
                secret = _admin_verify_secret(unverified.get("kid", ""))
            except Exception:
                return None
        else:
            kid = unverified.get("kid", "")
            secret = _get_verify_secret(kid)
        if secret is None:
            return None
        payload = jwt.decode(token, secret, algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "access":
            return None
        return payload
    except (JWTError, ValueError, TypeError):
        return None


def verify_refresh_token(token: str) -> dict | None:
    """验证 refresh token——返回 payload 或 None。

    验证签名 + 过期 + max_exp（绝对上限）。
    不查数据库——token_version 校验在 auth.py refresh 端点里做。

    4 个条件全通过才有效：
    1. 签名合法（JWTError 不抛）
    2. type=refresh
    3. exp 未过期（滚动续期 7 天）
    4. max_exp 未到达（绝对上限 30 天）
    """
    try:
        unverified = jwt.get_unverified_claims(token)
        if unverified.get("role") == "admin":
            try:
                secret = _admin_verify_secret(unverified.get("kid", ""))
            except Exception:
                return None
        else:
            kid = unverified.get("kid", "")
            secret = _get_verify_secret(kid)
        if secret is None:
            return None
        payload = jwt.decode(token, secret, algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "refresh":
            return None
        # 检查 max_exp 绝对上限
        max_exp = payload.get("max_exp")
        if max_exp and int(time.time()) > int(max_exp):
            return None  # 到达 30 天绝对上限——强制登录
        return payload
    except (JWTError, ValueError, TypeError):
        return None
