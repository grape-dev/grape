"""内测申请账号归属核验凭据（Issue #6300 A/C 档）。

现状（缺陷）：申请页的账号名由申请人手填，服务端只有「名字存在」探测
（#5297），拿不到「这个名字属于申请人」的证据——141 条已批申请里 57 条
归属对不上，审批白名单回写到他人 login。

方案（本模块承担 C 档 + A 档的凭据面）：
- 申请页点「用我的渠道账号验证」→ 走一次第三方 OAuth（只取身份，不建号
  不写登录会话）→ 回调命中 verify 分支 → 服务端用四主控共享的
  ``GRAPE_DB_ENCRYPTION_KEY`` 签发**一次性短时核验凭据**；
- 凭据是**无状态签名**（base64(payload).hmac），签名验证不落库——任意
  一台主控收到都能验签（修掉旧「预填票据」签在 A 台、申请页打到 B 台即
  失效的问题）；但**单次性作废表是进程级内存**（见下），跨台/跨进程的重
  放面由 TTL+提交频率闸+审计兜底；
- 提交时（beta_apply_submit）验签 + 核对渠道与账号名一致 → 转发上游并带
  ``verified`` 标记，审核侧可区分已核验/未核验。

防重放：payload 内嵌签发时刻 + 短 TTL（10 分钟）；验签只验时效与签名，
**单次性**由提交端点在通过后作废（内存作废表，窗口极短，重放面=同一
凭据在 TTL 内重复提交——提交频率闸已另行覆盖）。
"""
from __future__ import annotations

import base64
import json
import time

from src.kernel.crypto import hmac_sha256 as _crypto_hmac_sha256

#: 核验凭据有效期（秒）。10 分钟与旧预填票据 TTL 对齐：覆盖「授权→回页→填表」
#: 的正常时长；过短会把慢填表的用户逼回手填。
VERIFY_CREDENTIAL_TTL_S = 600.0

#: 签名域分隔常量（与 hmac_sha256 的 purpose 参数配合，防止凭据串被挪用
#: 到其它 HMAC 场景）。
_VERIFY_PURPOSE = "beta_apply_verify:v1"

#: 单次性作废表：{token_id: expire_at}。验签通过且提交成功后写入；
# 后续同 token_id 再来直接拒绝。进程级（允许四台各持一份——重放攻击者
# 至多在「另一台没见过该 id」的缝隙里二次提交，频率闸+审计指标兜住）。
_used_token_ids: "dict[str, float]" = {}


def _sign(message: str) -> str:
    # hmac_sha256(value, purpose) 是项目统一的确定性签名原语（kernel/crypto），
    # 四主控共享 GRAPE_DB_ENCRYPTION_KEY → A 台签 B 台可验。
    return _crypto_hmac_sha256(message, _VERIFY_PURPOSE)


def issue_verify_credential(provider: str, external_login: str) -> str:
    """签发一次性短时核验凭据。返回给前端保存，提交时原样带回。"""
    now = time.time()
    # token_id 用随机值：旧的「毫秒-登录名」把第三方 login 明文留在进程
    # 内存的作废表里，且同毫秒同 login 会撞 id（旧凭据被误判 reused）。
    import secrets as _secrets
    token_id = _secrets.token_urlsafe(12)  # 96 bit：TTL 600s 内单点标识足够
    payload = {
        "v": 1,                      # 版本：将来换签名域时递增
        "id": token_id,              # 单次性锚点
        "provider": provider,
        "login": external_login,
        "iat": now,
        "exp": now + VERIFY_CREDENTIAL_TTL_S,
    }
    body = base64.urlsafe_b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode()
    sig = _sign(body)
    return f"{body}.{sig}"


def verify_credential(token: str, provider: str, external_login: str) -> tuple[bool, str]:
    """验签 + 核对渠道与账号名一致。

    返回 ``(ok, reason)``；reason 供日志/指标分类（expired / signature /
    mismatch / reused / crypto_unavailable），不外泄给前端（400，密钥
    缺失时为 503 CRYPTO_UNAVAILABLE）。
    """
    # 密钥可用性先单独判定：签名依赖 GRAPE_DB_ENCRYPTION_KEY
    # （kernel.crypto._get_key，密钥缺失抛 RuntimeError）。不能与「token 格式坏」
    # 一起归 malformed——否则基础设施故障对用户表现为 400「请重新验证」，
    # 运维在日志里看不到任何线索。reason=crypto_unavailable 由提交端点映射 503
    # （CRYPTO_UNAVAILABLE，与 beta_apply_email 的既有口径一致）。
    try:
        from src.kernel.crypto import _get_key as _ck_key
        _ck_key()
    except Exception as e:
        from src.kernel.config import log as _klog
        _klog.error("beta-apply verify: crypto key unavailable: %s", e)
        return False, "crypto_unavailable"
    try:
        body, sig = str(token or "").rsplit(".", 1)
        expect = _sign(body)
        # 恒定时间比较（hmac.compare_digest）
        import hmac as _hmac
        if not _hmac.compare_digest(sig, expect):
            return False, "signature"
        payload = json.loads(base64.urlsafe_b64decode(body))
    except Exception:
        return False, "malformed"

    if int(payload.get("v", 0)) != 1:
        return False, "version"
    if float(payload.get("exp", 0)) < time.time():
        return False, "expired"
    # 渠道与账号名必须与凭据内的一致（提交者不能拿 A 的核验凭据提交 B 的账号名）
    if str(payload.get("provider") or "") != str(provider or ""):
        return False, "mismatch_provider"
    if str(payload.get("login") or "") != str(external_login or ""):
        return False, "mismatch_login"
    tid = str(payload.get("id") or "")
    if tid and tid in _used_token_ids:
        return False, "reused"
    return True, ""


def consume_credential(token: str) -> None:
    """提交成功后作废凭据（单次性）。无效 token 静默忽略。"""
    try:
        body, _ = str(token or "").rsplit(".", 1)
        payload = json.loads(base64.urlsafe_b64decode(body))
        tid = str(payload.get("id") or "")
        exp = float(payload.get("exp", 0))
        if tid:
            _used_token_ids[tid] = exp
    except Exception:
        return
    # 顺手清过期项
    now = time.time()
    for _k in [k for k, v in _used_token_ids.items() if v < now]:
        _used_token_ids.pop(_k, None)
