"""task_scoped_token 生命周期管理。

纯函数模块，不依赖 FastAPI/HTTP 上下文。
Worker 和服务端都能调。

密钥：security.json ``llm_broker.secret_keys`` + ``kid_current`` 轮换池 >
      env ``GRAPE_LLM_TOKEN_SECRET`` > 开发 keyring 派生；tkh1 票面不含 kid，
      验签逐一尝试池内全部密钥（+ 迁移期 env 旧密钥），轮换保留旧 key 即可零停机。
      解析结果按原始输入安全缓存（仅强且独立结果；弱值/复用不缓存，生产判据另行判定）。
签发：local_services/worker_services 在建箱前调 issue_proxy_token（经
      cloud_worker 注入沙箱 env `_LLM_API_KEY`，rebase_broker_url 同步改写
      `_LLM_BASE_URL` 指向中转路由）
校验：llm_proxy 在 /api/llm-proxy/t1 请求时校验（verify 与吊销名单联判）
失效：cloud_worker 任务收尾/中止时经 services 调 revoke_proxy_token
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone, timedelta

_TOKEN_PREFIX = "tkh1"  # HMAC 票据版本前缀（建箱链仍在用，P2 embedded 切换后退役）
_RANDOM_TOKEN_PREFIX = "sk-grape-"  # 服务端换票随机串前缀（random-token spec §C S2）。
# 平台实证（probe20/21）：CubeSandbox 不改写 env 值（长度/MD5 与原值一致），仅在
# 输出读取层对 sk- 形态脱敏显示——真 key 历来经 env 传递即依赖此特性。sk- 前缀
# 让票据同样落进该脱敏面：65min 一次性凭据不以明文进任务日志（无 sk- 前缀形态会原样透出）。
# 「真 key 永久失效 vs 票 65min 失效」的形态区分不靠肉眼，靠 env 键名与 obs 日志 url=proxy。


def is_ticket(value: str) -> bool:
    """票据形态判定唯一权威（两种并存票面）。

    tkh1 HMAC 票（建箱链仍在发，P2 后退役）与 sk-grape- 随机串票（S2 服务端
    换票）都是合法 task-scoped 票；消费面写死字面量前缀会在换版本后把新票误判成原始 key：
    worker fail-closed 拒建箱、rebase_broker_url 被跳过。改前缀只改本文件一处。
    """
    return bool(value) and (value.startswith(_TOKEN_PREFIX)
                            or value.startswith(_RANDOM_TOKEN_PREFIX))


def _token_ttl() -> int:
    """票据 TTL 派生自任务级看门狗 RUNTIME_TASK_TIMEOUT + 300s 缓冲。

    单一口径在 ``src.kernel.llm_ticket_ttl``（与 key_rotation 的
    llm_broker 宽限默认/校验共用同一来源）：任务超时调大时票据与轮换宽限
    一起跟涨——否则长任务后半程 LLM 请求全部 401，或旧 key 在票过期前被
    prune（轮换验签失败）。
    """
    from src.kernel.llm_ticket_ttl import llm_ticket_ttl_seconds
    return llm_ticket_ttl_seconds()


# 生产判据下票据签名密钥的用途说明（给 secret_material_error 拼可操作错误）。
_LLM_TOKEN_PURPOSE = "LLM 代理票据签名密钥必须独立于用户 JWT 密钥"

# 票据密钥解析缓存：只缓存“强且独立”的安全结果（弱值/复用是否放行取决于生产判据，
# 不缓存，避免开发放行结果被生产复用）。key 覆盖池/当前 kid/env·JWT 原始输入，
# 任一变化即 miss；生产判据不参与（安全结果与判据无关）。
# <undecided: 缓存容量上限 16 需按并发票据材料输入变体数/内存占用实测>
# INSUFFICIENT DATA TO VERIFY
_MATERIAL_CACHE_MAX = 16
_MATERIAL_KEY = tuple[str, str, str, str, str]
_MATERIAL_VALUE = tuple[tuple[tuple[str, str], ...], str, str]
_material_cache: "OrderedDict[_MATERIAL_KEY, _MATERIAL_VALUE]" = OrderedDict()
_material_cache_lock = threading.Lock()


def reset_material_cache() -> None:
    """清空票据密钥解析缓存（测试/热加载用；security_config 的池 LRU 由其 reload 清）。"""
    with _material_cache_lock:
        _material_cache.clear()


def _prod_forbidden_reasons() -> str:
    """生产判据证据串（空串=开发/测试）。"""
    from src.kernel.security_config import dev_envelope_forbidden_reasons
    return "; ".join(dev_envelope_forbidden_reasons())


def _validate_material_if_prod(entries: list[tuple[str, str]]) -> bool:
    """生产判据命中时校验票据密钥材料：≥32 字符且不得复用 JWT 密钥。

    返回 True=强且独立（调用方可缓存），False=弱/复用（本次开发判据下放行，但不可缓存）。
    开发/测试（判据未命中）保留短值可用。强且独立的密钥不收集生产判据——
    验签热路径不读 db-backend.json / 主机标识。
    """
    from src.kernel.security_config import secret_material_error
    weak = [(subject, secret) for subject, secret in entries if len(secret) < 32]
    reuse = [(subject, secret_material_error(secret, subject, _LLM_TOKEN_PURPOSE))
             for subject, secret in entries]
    reuse = [(subject, err) for subject, err in reuse if err]
    if not weak and not reuse:
        return True
    forbidden = _prod_forbidden_reasons()
    if not forbidden:
        return False
    if weak:
        subject, _secret = weak[0]
        raise RuntimeError(
            f"{subject} 过短：生产判据命中时必须 ≥32 字符"
            f"（生产判据：{forbidden}）。请配置 ≥32 字符且与 JWT_SECRET 不同的密钥。")
    subject, err = reuse[0]
    if subject == "GRAPE_LLM_TOKEN_SECRET":
        if "jwt.secret_keys" in err:
            raise RuntimeError(
                "GRAPE_LLM_TOKEN_SECRET 不得与 security.json jwt.secret_keys 中的密钥相同"
                f"（生产判据：{forbidden}）：LLM 代理票据签名密钥必须独立于 JWT 签名密钥。")
        raise RuntimeError(
            "GRAPE_LLM_TOKEN_SECRET 不得与 JWT_SECRET 相同（生产判据命中："
            f"{forbidden}）：LLM 代理票据签名密钥必须独立于 JWT 签名密钥。")
    raise RuntimeError(f"{err}（生产判据：{forbidden}）")


def _config_pool() -> tuple[dict[str, str], str]:
    """读取 llm_broker 轮换池：返回 (pool, kid_current)；未配置返回 ({}, "")。

    结构性错误（格式非法/重复 kid/缺或错 kid_current）在开发与生产都抛 RuntimeError：
    配置了池却无法确定当前签发密钥，不得静默回退 env。
    """
    from src.kernel.security_config import (
        get_llm_broker_kid_current, get_llm_broker_secret_keys, parse_secret_pool)
    raw = get_llm_broker_secret_keys()
    if not raw:
        return {}, ""
    pool, err = parse_secret_pool(raw, "llm_broker.secret_keys")
    if err:
        raise RuntimeError(f"LLM broker 票据密钥池配置非法：{err}")
    kid_current = get_llm_broker_kid_current()
    if not kid_current or kid_current not in pool:
        raise RuntimeError(
            "llm_broker.kid_current 未配置或不在 llm_broker.secret_keys 中："
            "轮换池必须显式指定当前签发 kid")
    return pool, kid_current


def _material_key() -> _MATERIAL_KEY:
    """缓存键：所有影响池解析/材料校验的原始输入。

    含 llm_broker.secret_keys、kid_current、env GRAPE_LLM_TOKEN_SECRET、env
    JWT_SECRET、jwt.secret_keys；生产判据不参与（只缓存强且独立结果，与判据无关）。
    """
    from src.kernel.security_config import (
        get_jwt_secret_keys, get_llm_broker_kid_current, get_llm_broker_secret_keys)
    return (
        get_llm_broker_secret_keys(),
        get_llm_broker_kid_current(),
        (os.environ.get("GRAPE_LLM_TOKEN_SECRET") or "").strip(),
        os.environ.get("JWT_SECRET", "") or "",
        get_jwt_secret_keys(),
    )


def _resolve_material() -> tuple[dict[str, str], str, str]:
    """解析当前票据密钥配置：返回 (pool, kid_current, env_secret)。

    优先级 config 池 > env GRAPE_LLM_TOKEN_SECRET > 开发 keyring 派生；env 旧密钥在
    迁移期仍是验签候选，因此设置了也要通过生产材料校验。

    命中缓存时跳过池解析与全部候选校验；弱值/复用结果不缓存（开发放行结果不得被
    生产判据复用）。返回 pool 副本，调用方修改不影响缓存。
    """
    key = _material_key()
    with _material_cache_lock:
        hit = _material_cache.get(key)
        if hit is not None:
            _material_cache.move_to_end(key)
            pool_items, kid_current, env_secret = hit
            return dict(pool_items), kid_current, env_secret

    pool, kid_current = _config_pool()
    env_secret = key[2]
    entries: list[tuple[str, str]] = []
    if pool:
        entries.extend(
            (f"llm_broker.secret_keys[{kid}]", secret) for kid, secret in pool.items())
    if env_secret:
        entries.append(("GRAPE_LLM_TOKEN_SECRET", env_secret))
    cacheable = _validate_material_if_prod(entries)
    # 未配置任何票据密钥（开发 keyring 派生）不缓存：派生结果由 keyring/prod 判据决定，
    # 由 _dev_derived_secret 每次判定；缓存只覆盖实际配置的强独立密钥。
    if entries and cacheable:
        with _material_cache_lock:
            _material_cache[key] = (tuple(pool.items()), kid_current, env_secret)
            _material_cache.move_to_end(key)
            while len(_material_cache) > _MATERIAL_CACHE_MAX:
                _material_cache.popitem(last=False)
    return pool, kid_current, env_secret


def _dev_derived_secret() -> bytes:
    """无 config/env 时的开发回退：由凭据 keyring 当前签名钥派生；生产判据下拒绝。"""
    _forbidden = _prod_forbidden_reasons()
    if _forbidden:
        raise RuntimeError(
            "GRAPE_LLM_TOKEN_SECRET 未配置：LLM 代理票据签名密钥不得再从 credential keyring 派生"
            f"（生产判据命中：{_forbidden}）。请在 configs/security.json 配置 llm_broker.secret_keys + "
            "kid_current 轮换池，或在**签发/校验票据的进程**（服务端 API 与 llm_proxy；远程 worker "
            "不需要）显式配置 GRAPE_LLM_TOKEN_SECRET。")
    from src.domains.mgmt.auth import credential_crypto as _cc
    kid, key = _cc._ensure_signable_key()
    return hashlib.sha256(f"llm-token:{kid}".encode() + key).digest()


def shared_secret() -> bytes:
    """当前签发密钥（数据面票据与控制面 ctrl 票共用）。

    优先级 config llm_broker.secret_keys + kid_current > env GRAPE_LLM_TOKEN_SECRET >
    开发 keyring 派生。验签可能还要接受池内旧密钥/迁移期 env，见 shared_verify_secrets()。
    """
    return _token_secret()


def _token_secret() -> bytes:
    """当前签发密钥：config 池 kid_current > env GRAPE_LLM_TOKEN_SECRET > 开发 keyring 派生。

    config 池存在时 kid_current 必须命中池内（结构错误始终抛错）；弱值/复用仅在
    生产判据命中时拒绝（开发/测试短值可用）。只有签发/校验 LLM 代理票据的进程需要它。
    """
    pool, kid_current, env_secret = _resolve_material()
    if pool:
        return pool[kid_current].encode()
    if env_secret:
        return env_secret.encode()
    return _dev_derived_secret()


def shared_verify_secrets() -> list[bytes]:
    """验签候选密钥：config 池内全部密钥 + 迁移期仍设置的 env 旧密钥。

    无 config/env 时回落到开发 keyring 派生单密钥。tkh1 票据不含 kid，验签方必须
    逐一尝试；轮换时旧 kid 只要仍在池内，旧票据就仍可验。
    """
    pool, _kid_current, env_secret = _resolve_material()
    candidates: list[bytes] = []
    for secret in pool.values():
        encoded = secret.encode()
        if encoded not in candidates:
            candidates.append(encoded)
    if env_secret:
        encoded = env_secret.encode()
        if encoded not in candidates:
            candidates.append(encoded)
    if not candidates:
        candidates.append(_dev_derived_secret())
    return candidates


def _b64u(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def _b64u_dec(s: str) -> str:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad).decode()


def _sign(secret: bytes, task_id: str, backend_name: str, exp: int) -> str:
    msg = f"{_TOKEN_PREFIX}|{task_id}|{backend_name}|{exp}".encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def _build_token(task_id: str, backend_name: str, exp: int) -> str:
    """tkh1.<b64u(task_id)>.<b64u(backend)>.<exp_epoch>.<hmac_hex>。

    票面自带 task_id/backend/exp + 签名——数据面可本地验签解出归属，
    为阶段 1（数据面零 DB）铺路；吊销权威在失效名单
（grape_t_llm_broker_revocations）——票行已停写，不再参与判读。
    """
    sig = _sign(_token_secret(), task_id, backend_name, exp)
    return f"{_TOKEN_PREFIX}.{_b64u(task_id)}.{_b64u(backend_name)}.{exp}.{sig}"


def _verify_local(token: str) -> tuple[str, str]:
    """本地验签（零 DB）：格式 → exp → HMAC 尝试全部候选密钥。

    候选来自 shared_verify_secrets()：config 池内全部密钥 + 迁移期 env 旧密钥；
    无配置/无 env 时开发派生。tkh1 不含 kid，因此按候选逐一比对。
    失败 raise TokenError/TokenExpiredError；密钥配置错误 raise RuntimeError。
    """
    parts = token.split(".")
    if len(parts) != 5 or parts[0] != _TOKEN_PREFIX:
        raise TokenError("Invalid proxy token format")
    try:
        task_id = _b64u_dec(parts[1])
        backend_name = _b64u_dec(parts[2])
        exp = int(parts[3])
    except (ValueError, UnicodeDecodeError):
        raise TokenError("Invalid proxy token payload")
    if time.time() > exp:
        raise TokenExpiredError("Proxy token expired")
    signature = parts[4]
    for secret in shared_verify_secrets():
        if hmac.compare_digest(_sign(secret, task_id, backend_name, exp), signature):
            return task_id, backend_name
    raise TokenError("Invalid proxy token signature")

from src.kernel.config import log


class TokenIssueError(Exception):
    """token 签发失败。"""


class TokenError(Exception):
    """token 校验失败。"""


class TokenExpiredError(TokenError):
    """token 过期。"""


class TokenManager:
    """task_scoped_token 生命周期管理。

    封装签发/校验/失效 + DB 操作。
    不依赖 FastAPI——verify 抛 TokenError/TokenExpiredError，调用方决定 HTTP 状态码。
    """

    def __init__(self, db=None, db_lock=None):
        self._db = db
        self._lock = db_lock

    def _get_db(self):
        """延迟获取 db——构造时可能未初始化。"""
        if self._db is not None and self._lock is not None:
            return self._db, self._lock
        from src.kernel.session_manager import db, db_lock
        return db, db_lock

    def issue(self, task_id: str, backend_name: str) -> str:
        """签发 HMAC token（纯本地），返回明文。

        建箱链（cloud_worker 经 local_services/worker_services）在建箱前调用；
        票据写入沙箱 env `_LLM_API_KEY`（tkh1 形态），`_LLM_BASE_URL` 由
        rebase_broker_url 同步改写为中转 URL——沙箱内引擎拿到的是 65min
        到期即废的票据，真实 key 不进沙箱。
        失败 raise TokenIssueError——不返回空字符串（避免静默失败）。

        票行停写（阶段 3 C4，2026-12-16）：不再 upsert grape_t_task_proxy_tokens——
        吊销权威已移交失效名单（llm_broker_revocations）；票面 exp（TTL 同源派生自
        RUNTIME_TASK_TIMEOUT+300）是防泄漏 token 永久有效的唯一边界。
        """
        _ttl = _token_ttl()
        _exp = int(time.time()) + _ttl
        return _build_token(task_id, backend_name, _exp)

    def verify(self, token: str) -> tuple[str, str]:
        """校验 token，返回 (task_id, backend_name)。

        两段：①本地验签（零 DB）——格式/exp/HMAC，独立进程数据面只依赖这一段
        （凭据/吊销走控制面 resolve）；②失效名单——吊销权威（阶段 3 C3/C4：
        票行停写后行存在性判据物理失效，名单行存在=失效；两形态同读点，
        语义不分裂）。
        失败 raise TokenError（无效）或 TokenExpiredError（过期）。
        调用方决定 HTTP 状态码——proxy.py 映射为 401。
        """
        task_id, backend_name = _verify_local(token)
        try:
            from src.domains.runtime import llm_broker_revocations as _rev
            if _rev.is_revoked(task_id):
                raise TokenError("Proxy token revoked (revocation list)")
            return task_id, backend_name
        except TokenError:
            raise
        except Exception as _e:
            log.error(f"verify proxy token: revocation lookup failed: {_e}")
            raise TokenError("revocation lookup failed") from _e

    def revoke(self, task_id: str) -> None:
        """失效 token（写失效名单 + 删随机串映射行）。executor.py 在 task 结束时调用。

        随机串方案（random-token spec §C S6）：映射行删除=即时吊销（数据面
        查表即 401）；失效名单行仍写（审计/过渡期兼容）。失败 raise（调用方
        知道 token 仍未失效）。
        """
        try:
            from src.domains.runtime import llm_broker_revocations as _rev
            _rev.revoke_task(task_id)
        except Exception as e:
            log.error(f"revoke proxy token failed: {e}")
            raise  # 不再静默吞——调用方需要知道 token 仍然有效
        try:
            from src.domains.runtime import llm_broker_tokens as _tokens
            _tokens.revoke_task(task_id)
        except Exception as e:
            log.error(f"revoke random-token mapping failed: {e}")
            raise


# 全局实例——main.py 构造后注入 app.state。
# 向后兼容：模块级函数保留，内部委托全局 _token_manager。
_token_manager = TokenManager()


def issue_proxy_token(task_id: str, backend_name: str) -> str:
    """签发 task_scoped_token。失败 raise TokenIssueError（含缺密钥的 RuntimeError）。"""
    try:
        return _token_manager.issue(task_id, backend_name)
    except TokenIssueError:
        raise
    except RuntimeError as e:
        raise TokenIssueError(str(e)) from e


def revoke_proxy_token(task_id: str) -> None:
    """失效 task_scoped_token。"""
    _token_manager.revoke(task_id)


def verify_proxy_token(token: str) -> tuple[str, str]:
    """校验 task_scoped_token。raise TokenError/TokenExpiredError（含缺密钥的 RuntimeError）。"""
    try:
        return _token_manager.verify(token)
    except RuntimeError as e:
        raise TokenError(str(e)) from e
