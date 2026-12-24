"""凭据来源解析——通用层（跨沙箱平台不变式，§10.22.0 分层）。

只回答两个问题：**这次该用哪份 credential**、**允不允许换发**。
不含任何平台 API 细节：本模块不出现换发渠道、探活接口、平台私有错误码，也不
import 任何平台实现。平台实现通过 ``exchange_fn`` 注入：

    resolve_credential_source(..., exchange_fn=<平台换发函数>)
    -> 已有 key: source=existing_api_key
    -> 无 key 且允许换发: source=exchange_fn(...) 返回的 CredentialRef
    -> 其余: source=missing_source + reason（credential_missing / api_key_missing /
       provider_not_found / exchange_unavailable）

通用层只做纯选择，不做网络调用、不写状态。job 契约（validate_cred，
payload=provider_id/credential_id）与状态机（pending/valid/invalid/unknown）
同样与平台无关，不在本模块实现（见 provider_validation）。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from src.kernel.config import log

#: 来源：使用已绑定 API key。
SOURCE_EXISTING_KEY = "existing_api_key"
#: 来源：平台层完成换发（通用层不关心换发渠道）。
SOURCE_AK_SK_EXCHANGE = "ak_sk_exchange"
#: 无可用来源。
SOURCE_MISSING = "missing_source"

#: 引用的 credential 不存在（悬空）。
REASON_CREDENTIAL_MISSING = "credential_missing"
#: credential 存在但没有 API key 材料。
REASON_API_KEY_MISSING = "api_key_missing"
#: Provider 不存在。
REASON_PROVIDER_NOT_FOUND = "provider_not_found"
#: 需要换发但平台层换发渠道不可用（通用原因；平台层可细化）。
REASON_EXCHANGE_UNAVAILABLE = "exchange_unavailable"


@dataclass
class CredentialRef:
    """一次解析结果（只有可用性，不含明文密钥）。

    ``scope`` 是通用维度（global / personal / repo），``source``/``reason`` 见上表；
    ``exchange`` 只承载平台层换发产出（如新 credential_id），通用层原样透传。
    """

    source: str = SOURCE_MISSING
    credential_id: int = 0
    provider_id: str = ""
    provider_platform: str = ""
    scope: str = ""
    api_key_available: bool = False
    reason: str = ""
    exchange: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"source": self.source, "credential_id": int(self.credential_id or 0),
                "provider_id": self.provider_id, "platform": self.provider_platform,
                "scope": self.scope, "api_key_available": bool(self.api_key_available),
                "reason": self.reason}


# ── 通用读口（域契约，不是平台实现）──────────────────────────────────────
# 沙箱 Provider / runtime credential 的归属在 mgmt / runtime 域，读写一律走
# 两域的 public 契约；通用层不直接拼 SQL、不跨域直查。

def provider_row(provider_id: str) -> dict:
    """Provider 行：走 mgmt 同域契约，不在通用层拼 SQL（§10.22.0）。"""
    pid = str(provider_id or "").strip()
    if not pid:
        return {}
    from src.domains.mgmt.public import sandbox_provider_by_id
    return sandbox_provider_by_id(pid) or {}


def provider_for_credential(credential_id) -> dict:
    """凭据 → Provider 行（provider_workers mapping 优先，旧列回退）。"""
    cid = int(credential_id or 0)
    if cid <= 0:
        return {}
    try:
        from src.domains.mgmt.public import sandbox_provider_by_credential
        row = sandbox_provider_by_credential(cid) or ()
    except Exception as e:  # noqa: BLE001 - 读失败按「无 Provider」处理，不冒充有 key
        log.warning(f"credential_source: provider row read failed (credential={cid}): {e}")
        return {}
    if not row:
        return {}
    return {"provider_id": str(row[0]), "api_key_present": bool((row[1] or "").strip())}


def credential_row(credential_id) -> dict:
    """凭据行（runtime 域任意拓扑读）；不存在 → {}。

    必须走 runtime 域：集群拓扑下 mgmt 进程直查本域同名表是空影表，会把真实存在
    的凭据读成悬空。
    """
    cid = int(credential_id or 0)
    if cid <= 0:
        return {}
    try:
        from src.domains.runtime.public import admin_runtime_credential_row
        return admin_runtime_credential_row(cid) or {}
    except Exception as e:  # noqa: BLE001 - 读失败按缺失处理（宁可报失效，不伪造 valid）
        log.warning(f"credential_source: credential row read failed (id={cid}): {e}")
        return {}


def credential_candidates(owner_name: str, platform: str, repo_key: str = "") -> list:
    """用户候选凭据 [(credential_id, scope)]：repo 级优先于 personal。

    两次 scope 索引查询（repo / personal），不做多表扫描；legacy ``scope=''``
    由 runtime 域按 personal 兜底识别。
    """
    owner = str(owner_name or "").strip()
    if not owner or not platform:
        return []
    try:
        from src.domains.runtime.public import (
            active_sandbox_credentials_personal,
            active_sandbox_credentials_repo,
        )
        repo = [(int(cid), "repo")
                for cid in (active_sandbox_credentials_repo(owner, platform) or [])]
        personal = [(int(cid), "personal")
                    for cid in (active_sandbox_credentials_personal(owner, platform) or [])]
    except Exception as e:  # noqa: BLE001 - 读失败按无候选处理（换发路径仍可兜底）
        log.warning(f"credential_source: candidate scan failed (owner={owner}): {e}")
        return []
    return repo + personal


# ── 选源策略（Strategy）────────────────────────────────────────────────────
# 依赖方向：策略只读 ResolutionContext，不写状态、不拼 SQL、不含平台 API；
# 平台差异（换发渠道）只经 ``exchange_fn`` 注入。Resolver 按固定顺序组合：
#   ExistingKeyStrategy → ExchangeStrategy → MissingStrategy。
# 任何一步给出 CredentialRef 即终止，保证与旧单函数实现的分支语义一致。

@dataclass
class ResolutionContext:
    """一次选源的全部输入与中间态（只在本模块内流转）。"""

    ref: CredentialRef
    user: dict = field(default_factory=dict)
    platform: str = ""
    repo_key: str = ""
    allow_exchange: bool = False
    exchange_spec: dict = field(default_factory=dict)
    exchange_fn: Callable | None = None
    provider_reader: Callable = provider_row
    credential_reader: Callable = credential_row
    candidates_reader: Callable = credential_candidates
    provider_for_credential_reader: Callable = provider_for_credential
    explicit_credential_id: int = 0
    candidates: list = field(default_factory=list)

    @property
    def is_global(self) -> bool:
        """global（管理员维度）永不换发；由 ExchangeStrategy 显式排除。"""
        return (str(self.ref.scope or "") == "global"
                or any(str(s or "") == "global" for _cid, s in self.candidates))

    def missing(self, reason: str) -> CredentialRef:
        self.ref.source = SOURCE_MISSING
        self.ref.reason = reason
        return self.ref


class ExistingKeyStrategy:
    """复用已绑定的 API key（显式凭据 > Provider 运行时凭据 > repo > personal）。

    找不到可用 key 返回 ``None`` 交给下一个策略；「找不到 Provider / 悬空
    credential」这类终态直接返回 missing，不与换发策略交叉（与旧实现一致）。
    """

    name = "existing_key"

    def resolve(self, ctx: ResolutionContext) -> CredentialRef | None:
        ref = ctx.ref
        explicit = int(ctx.explicit_credential_id or 0)

        # Provider 维度：Provider 自身的 API key 是执行权威来源，不参与换发。
        if ref.provider_id:
            prow = ctx.provider_reader(ref.provider_id)
            if not prow:
                return ctx.missing(REASON_PROVIDER_NOT_FOUND)
            ref.provider_platform = str(prow.get("platform") or "")
            if not explicit:
                explicit = int(prow.get("runtime_credential_id") or 0)
            # credential_id 仅用于审计/展示：行存在才回填，悬空一律归零。
            if prow.get("api_key_present"):
                ref.api_key_available = True
                ref.source = SOURCE_EXISTING_KEY
                ref.credential_id = 0
                if explicit:
                    crow = ctx.credential_reader(explicit)
                    if crow:
                        ref.credential_id = int(explicit)
                        ref.scope = str(crow.get("scope") or ref.scope or "")
                return ref
            ref.credential_id = int(explicit or 0)
            crow = ctx.credential_reader(explicit) if explicit else {}
            if not crow:
                return ctx.missing(REASON_CREDENTIAL_MISSING)
            ref.scope = str(crow.get("scope") or ref.scope or "")
            return ctx.missing(REASON_API_KEY_MISSING)

        # 用户维度：显式 credential_id 优先，否则扫 repo/personal 候选。
        if explicit:
            crow = ctx.credential_reader(explicit)
            if not crow:
                return ctx.missing(REASON_CREDENTIAL_MISSING)
            ref.credential_id = explicit
            ref.scope = str(crow.get("scope") or ref.scope or "")
            ctx.candidates = [(explicit, ref.scope)]
        else:
            ctx.candidates = ctx.candidates_reader(
                str(ctx.user.get("username") or ""), ctx.platform, ctx.repo_key)

        for cid, cand_scope in ctx.candidates:
            prow = ctx.provider_for_credential_reader(cid)
            if prow and prow.get("api_key_present"):
                ref.credential_id = int(cid)
                ref.provider_id = str(prow.get("provider_id") or "")
                ref.provider_platform = ctx.platform or ref.provider_platform
                ref.scope = str(cand_scope or ref.scope or "")
                ref.api_key_available = True
                ref.source = SOURCE_EXISTING_KEY
                return ref
        return None


class ExchangeStrategy:
    """允许换发时把选择权交给平台注入的 ``exchange_fn``。

    明确约束：``global`` scope 不进入本策略（全局 Provider 由管理员维护
    API key，不借用用户 AK/SK）；``allow_exchange=False`` 或未注入换发函数
    也直接跳过，交给 MissingStrategy 给出稳定原因码。
    """

    name = "exchange"

    def resolve(self, ctx: ResolutionContext) -> CredentialRef | None:
        if not ctx.allow_exchange or ctx.exchange_fn is None:
            return None
        if ctx.is_global:
            return None
        return ctx.exchange_fn(user=ctx.user, spec=dict(ctx.exchange_spec or {}),
                               ref=ctx.ref)


class MissingStrategy:
    """最终兜底：有候选但都不可用 → api_key_missing；无候选 → credential_missing。"""

    name = "missing"

    def resolve(self, ctx: ResolutionContext) -> CredentialRef:
        reason = REASON_API_KEY_MISSING if ctx.candidates else REASON_CREDENTIAL_MISSING
        return ctx.missing(reason)


class CredentialSourceResolver:
    """选源策略的组合入口（通用层唯一实现，无平台分支）。"""

    def __init__(self, *, provider_reader=None, credential_reader=None,
                 candidates_reader=None, provider_for_credential_reader=None,
                 strategies=None):
        self._provider = provider_reader or provider_row
        self._credential = credential_reader or credential_row
        self._candidates = candidates_reader or credential_candidates
        self._provider_for_credential = (
            provider_for_credential_reader or provider_for_credential)
        self.strategies = tuple(strategies or (
            ExistingKeyStrategy(), ExchangeStrategy(), MissingStrategy()))

    def resolve(self, *, scope: str = "", provider_id=None, credential_id=0,
                repo_key: str = "", user=None, allow_exchange: bool = False,
                exchange_spec: dict | None = None, exchange_fn=None,
                platform: str = "") -> CredentialRef:
        """按策略顺序解析；``exchange_fn(user=..., spec=..., ref=...)`` 由平台注入。"""
        ctx = ResolutionContext(
            ref=CredentialRef(provider_id=str(provider_id or "").strip(),
                              scope=str(scope or "")),
            user=dict(user or {}),
            platform=platform,
            repo_key=repo_key,
            allow_exchange=allow_exchange,
            exchange_spec=dict(exchange_spec or {}),
            exchange_fn=exchange_fn,
            provider_reader=self._provider,
            credential_reader=self._credential,
            candidates_reader=self._candidates,
            provider_for_credential_reader=self._provider_for_credential,
            explicit_credential_id=int(credential_id or 0),
        )
        for strategy in self.strategies:
            ref = strategy.resolve(ctx)
            if ref is not None:
                return ref
        return ctx.missing(REASON_CREDENTIAL_MISSING)


def resolve_credential_source(*, scope: str = "", provider_id=None, credential_id=0,
                              repo_key: str = "", user=None, allow_exchange: bool = False,
                              exchange_spec: dict | None = None, exchange_fn=None,
                              platform: str = "",
                              provider_reader=None, credential_reader=None,
                              candidates_reader=None,
                              provider_for_credential_reader=None) -> CredentialRef:
    """解析本次请求该用哪份凭据（通用层唯一公开函数，API 不变）。

    优先级：显式 ``credential_id`` > repo 级 key > personal key > （允许时）换发 >
    明确错误。``allow_exchange=False`` 只读不换发，绝不静默成 valid。
    ``exchange_fn`` 由平台层注入，通用层不感知换发渠道，也不对平台错误码做分支。
    """
    return CredentialSourceResolver(
        provider_reader=provider_reader,
        credential_reader=credential_reader,
        candidates_reader=candidates_reader,
        provider_for_credential_reader=provider_for_credential_reader,
    ).resolve(
        scope=scope, provider_id=provider_id, credential_id=credential_id,
        repo_key=repo_key, user=user, allow_exchange=allow_exchange,
        exchange_spec=exchange_spec, exchange_fn=exchange_fn, platform=platform)
