"""task_scoped_token 生命周期管理。

纯函数模块，不依赖 FastAPI/HTTP 上下文。
Worker 和服务端都能调。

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
import time
from datetime import datetime, timezone, timedelta

_TOKEN_PREFIX = "tkh1"  # HMAC 票据版本前缀（阶段 1 抽独立进程前格式不再变）


def is_ticket(value: str) -> bool:
    """票据形态判定唯一权威（含前缀版本演进）。

    服务端验签与 worker 侧建箱防御共用本谓词——消费面写死字面量前缀会在
    换版本（tkh2…）后把新票误判成原始 key：worker fail-closed 拒建箱、
    rebase_broker_url 被跳过。改前缀只改 _TOKEN_PREFIX 一处。
    """
    return bool(value) and value.startswith(_TOKEN_PREFIX)


def _token_ttl() -> int:
    """票据 TTL 派生自任务级看门狗 RUNTIME_TASK_TIMEOUT + 300s 缓冲。

    同源派生（不是独立魔数）：任务超时调大时票据自动跟涨——否则长任务后半程
    LLM 请求全部 401，且症状伪装成凭据故障（token.py:16 旧注释 3900 的教训）。
    300s 缓冲 <undecided: 需任务看门狗收尾与 LLM 请求排干时序实测>——须覆盖
    CLI 收尾/上游重试最长排干时间；nginx 前置的 proxy_read_timeout（空闲
    300s×2=600s）继承同一未决来源，联动登记。
    """
    raw = (os.environ.get("RUNTIME_TASK_TIMEOUT") or "").strip()
    try:
        task_timeout = int(raw)
    except (TypeError, ValueError):
        task_timeout = 3600
    if task_timeout <= 0:
        task_timeout = 3600
    return task_timeout + 300


def shared_secret() -> bytes:
    """数据面票据与控制面 ctrl 票共用的 HMAC 密钥（单点权威）。

    派生公式（env 优先，缺省回落凭据签名钥派生）被两处消费：
    token.py 签发/校验任务票、llm_broker_control 签发自证 ctrl 票——
    两侧必须逐字一致，否则数据面自签 ctrl 票恒 401（症状伪装成凭据
    故障），故收敛为本函数唯一实现，ctrl 侧 import 消费。
    """
    return _token_secret()


def _token_secret() -> bytes:
    """HMAC 签名密钥：GRAPE_LLM_TOKEN_SECRET 优先，否则派生自凭据 keyring 当前签名钥。

    keyring 回退仅供嵌入式默认（同进程签发/验签稳定）；阶段 1 独立进程部署时
    必须显式配 GRAPE_LLM_TOKEN_SECRET（跨进程共享）。keyring 轮换会使在途票据
    失效——票据 TTL ≤ 任务时长+5min，可接受。
    """
    env_secret = (os.environ.get("GRAPE_LLM_TOKEN_SECRET") or "").strip()
    if env_secret:
        return env_secret.encode()
    from src.domains.mgmt.auth import credential_crypto as _cc
    kid, key = _cc._ensure_signable_key()
    return hashlib.sha256(f"llm-token:{kid}".encode() + key).digest()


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
    """本地验签（零 DB）：格式 → exp → HMAC。失败 raise TokenError/TokenExpiredError。"""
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
    if not hmac.compare_digest(_sign(_token_secret(), task_id, backend_name, exp), parts[4]):
        raise TokenError("Invalid proxy token signature")
    return task_id, backend_name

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
        """失效 token（写失效名单）。executor.py 在 task 结束时调用。

        阶段 3 C3：吊销动作=purge 票行 → 写名单行；失败 raise（调用方知道
        token 仍未失效）。历史票行保留不动（停写后表只读）。
        """
        try:
            from src.domains.runtime import llm_broker_revocations as _rev
            _rev.revoke_task(task_id)
        except Exception as e:
            log.error(f"revoke proxy token failed: {e}")
            raise  # 不再静默吞——调用方需要知道 token 仍然有效


# 全局实例——main.py 构造后注入 app.state。
# 向后兼容：模块级函数保留，内部委托全局 _token_manager。
_token_manager = TokenManager()


def issue_proxy_token(task_id: str, backend_name: str) -> str:
    """签发 task_scoped_token。失败 raise TokenIssueError。"""
    return _token_manager.issue(task_id, backend_name)


def revoke_proxy_token(task_id: str) -> None:
    """失效 task_scoped_token。"""
    _token_manager.revoke(task_id)


def verify_proxy_token(token: str) -> tuple[str, str]:
    """校验 task_scoped_token。raise TokenError/TokenExpiredError。"""
    return _token_manager.verify(token)
