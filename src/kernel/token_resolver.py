
import threading
import time

from abc import ABC, abstractmethod

from dataclasses import dataclass, field

import os

from typing import Optional

from src.kernel import repo_bot_observability as _repo_bot_obs
from src.kernel.self_loop_guard import SELF_LOOP_EVENT_TYPES
from src.kernel.config import log
from src.kernel.ports import accounts as _accounts
from src.kernel.ports import pipeline as _pipeline
from src.kernel.ports import repos as _repos
from src.kernel.ports import tokens as _tokens
from src.kernel.ports import vcs_cards as _vcs_cards
from src.kernel.ports import vcs_provider as _vcs_provider
from src.kernel.ports._base import PortNotBound as _PortNotBound
from src.kernel.ports.vcs_provider import VCSProviderPort
from src.kernel.ports.vcs_provider import create_provider_from_repo_key
from src.kernel.opt_truncate import opt_truncate

CREDENTIAL_STAGE_EMPTY = "empty"
CREDENTIAL_STAGE_UNDECRYPTABLE = "undecryptable"
CREDENTIAL_STAGE_EXPIRED = "expired"
CREDENTIAL_STAGES = (CREDENTIAL_STAGE_EMPTY, CREDENTIAL_STAGE_UNDECRYPTABLE,
                     CREDENTIAL_STAGE_EXPIRED)


_REPO_BOT_CACHE_DEFAULT_TTL = 60.0
_REPO_BOT_CACHE_MAX_ENTRIES = 2048
_repo_bot_cache: dict = {}


_GLOBAL_BOT_MISSING_WINDOW_DEFAULT = 3600.0
_global_bot_missing_deduper = None
_global_bot_missing_deduper_lock = threading.Lock()


def _global_bot_missing_window_seconds() -> float:
    try:
        return max(1.0, float(os.environ.get("GRAPE_GLOBAL_BOT_MISSING_WINDOW_SECONDS", "")
                              or _GLOBAL_BOT_MISSING_WINDOW_DEFAULT))
    except (TypeError, ValueError):
        return _GLOBAL_BOT_MISSING_WINDOW_DEFAULT


def global_bot_missing_deduper():
    global _global_bot_missing_deduper
    if _global_bot_missing_deduper is None:
        with _global_bot_missing_deduper_lock:
            if _global_bot_missing_deduper is None:
                from src.kernel.log_dedupe import WindowDeduper
                _global_bot_missing_deduper = WindowDeduper(_global_bot_missing_window_seconds())
    return _global_bot_missing_deduper


def reset_global_bot_missing_dedupe() -> None:
    global_bot_missing_deduper().reset()


def repo_bot_token_cache_ttl() -> float:
    raw = os.environ.get("GRAPE_REPO_BOT_TOKEN_CACHE_TTL", "")
    try:
        ttl = float(raw) if str(raw).strip() != "" else _REPO_BOT_CACHE_DEFAULT_TTL
    except (TypeError, ValueError):
        ttl = _REPO_BOT_CACHE_DEFAULT_TTL
    if ttl <= 0:
        return 0.0
    return min(float(ttl), _REPO_BOT_CACHE_DEFAULT_TTL)


def _repo_bot_cache_get(key: tuple):
    entry = _repo_bot_cache.get(key)
    if not entry:
        return None
    if entry[0] <= time.monotonic():
        _repo_bot_cache.pop(key, None)
        return None
    return entry


_UNCACHEABLE_SOURCES = frozenset({"error", "legacy_rc_error", "rc_schema_missing", "legacy_rc_schema_missing"})


def _repo_bot_cache_put(key: tuple, source: str, value: str, cred_id: str = "") -> None:
    ttl = repo_bot_token_cache_ttl()
    if ttl <= 0 or source in _UNCACHEABLE_SOURCES:
        return
    if len(_repo_bot_cache) >= _REPO_BOT_CACHE_MAX_ENTRIES:
        now = time.monotonic()
        for stale in [k for k, v in _repo_bot_cache.items() if v[0] <= now]:
            _repo_bot_cache.pop(stale, None)
        if len(_repo_bot_cache) >= _REPO_BOT_CACHE_MAX_ENTRIES:
            _repo_bot_cache.clear()
    _repo_bot_cache[key] = (time.monotonic() + ttl, source, value or "", cred_id or "")


def invalidate_repo_bot_token_cache(repo_key: str = "", field: str = "") -> int:
    if not repo_key:
        n = len(_repo_bot_cache)
        _repo_bot_cache.clear()
        return n
    if field:
        return 1 if _repo_bot_cache.pop((str(repo_key), str(field)), None) is not None else 0
    stale_keys = [k for k in _repo_bot_cache if k[0] == str(repo_key)]
    for key in stale_keys:
        _repo_bot_cache.pop(key, None)
    return len(stale_keys)

CREDENTIAL_ATTRIBUTION_RESOLVED = "resolved"
CREDENTIAL_ATTRIBUTION_NONE = "no_credential"
CREDENTIAL_ATTRIBUTION_UNAVAILABLE = "unavailable"
CREDENTIAL_ATTRIBUTION_UNATTRIBUTED = "unattributed"
CREDENTIAL_ATTRIBUTIONS = (CREDENTIAL_ATTRIBUTION_RESOLVED, CREDENTIAL_ATTRIBUTION_NONE,
                           CREDENTIAL_ATTRIBUTION_UNAVAILABLE, CREDENTIAL_ATTRIBUTION_UNATTRIBUTED)

EXPLICIT_REPO_BOT_LEVEL = "rc_bot"

AGENT_IDENTITY_BOT = "bot"
AGENT_IDENTITY_OWNER = "owner"


def _provider_name(provider) -> str:
    if isinstance(provider, str):
        return provider.strip().lower()
    return str(getattr(provider, "provider_name", "") or "").strip().lower()


def _provider_status_meta_key(provider, name: str) -> str:
    if not isinstance(provider, str):
        try:
            key = provider.global_bot_status_meta_key()
            if key:
                return str(key)
        except Exception as e:
            log.warning(f"provider status meta key lookup failed provider={name}: {e}")
    return f"global_{name}_bot_token_status" if name else ""


def _env_positive_float(name: str, fallback: float) -> float:
    try:
        raw = str(os.environ.get(name, "") or "").strip()
        value = float(raw) if raw else fallback
        return value if value > 0 else fallback
    except (TypeError, ValueError):
        return fallback


def _env_positive_int(name: str, fallback: int) -> int:
    try:
        raw = str(os.environ.get(name, "") or "").strip()
        value = int(raw) if raw else fallback
        return value if value > 0 else fallback
    except (TypeError, ValueError):
        return fallback


def _global_bot_config_cache_ttl(configured: bool) -> float:
    _name = ("GRAPE_GLOBAL_BOT_CONFIG_CACHE_TTL" if configured
             else "GRAPE_GLOBAL_BOT_CONFIG_CACHE_NEG_TTL")
    return _env_positive_float(_name, _REPO_BOT_CACHE_DEFAULT_TTL)


def _global_bot_config_cache_max() -> int:
    return _env_positive_int("GRAPE_GLOBAL_BOT_CONFIG_CACHE_MAX",
                             _REPO_BOT_CACHE_MAX_ENTRIES)


_GLOBAL_BOT_CONFIG_CACHE: dict = {}
_GLOBAL_BOT_CONFIG_LOCK = threading.RLock()
_GLOBAL_BOT_CONFIG_GEN = 0


def clear_global_bot_config_cache() -> None:
    global _GLOBAL_BOT_CONFIG_GEN
    with _GLOBAL_BOT_CONFIG_LOCK:
        _GLOBAL_BOT_CONFIG_CACHE.clear()
        _GLOBAL_BOT_CONFIG_GEN += 1


def _tokens_port_identity() -> int:
    try:
        from src.kernel.ports._base import get_binding
        return id(get_binding("tokens"))
    except Exception:
        return 0


def _global_bot_configured_uncached(provider, name: str) -> bool:
    try:
        source = getattr(_tokens, "global_bot_token_source", None)
    except Exception:
        return True
    if callable(source):
        try:
            value = str(source(name) or "").strip()
            if value and value != "none":
                return True
        except Exception:
            return True
    else:
        try:
            token = _tokens.get_global_bot_token_for(name)
        except Exception:
            return True
        if str(token or "").strip():
            return True
        try:
            decrypt_failed = getattr(_tokens, "global_bot_token_decrypt_failed", None)
        except Exception:
            return True
        if callable(decrypt_failed):
            try:
                if decrypt_failed(name):
                    return True
            except Exception:
                return True
    status_key = _provider_status_meta_key(provider, name)
    if status_key:
        try:
            if _tokens.get_meta_value(status_key) == "expired":
                return True
        except Exception:
            return True
    return False


def global_bot_configured(provider) -> bool:
    """平台是否记录了全局 bot 配置（独立于 token 是否能解密/未过期）。"""
    name = _provider_name(provider)
    if not name:
        return False
    key = (name, _tokens_port_identity())
    now = time.monotonic()
    with _GLOBAL_BOT_CONFIG_LOCK:
        entry = _GLOBAL_BOT_CONFIG_CACHE.get(key)
        if entry and entry[0] > now:
            return bool(entry[1])
        gen = _GLOBAL_BOT_CONFIG_GEN
    result = _global_bot_configured_uncached(provider, name)
    ttl = _global_bot_config_cache_ttl(bool(result))
    _max = _global_bot_config_cache_max()
    with _GLOBAL_BOT_CONFIG_LOCK:
        if gen != _GLOBAL_BOT_CONFIG_GEN:
            result = _global_bot_configured_uncached(provider, name)
            ttl = _global_bot_config_cache_ttl(bool(result))
        if len(_GLOBAL_BOT_CONFIG_CACHE) >= _max:
            _GLOBAL_BOT_CONFIG_CACHE.clear()
        _GLOBAL_BOT_CONFIG_CACHE[key] = (time.monotonic() + ttl, bool(result))
    return bool(result)


def agent_credential_requires_bot(provider) -> bool:
    return global_bot_configured(provider)


def global_bot_identity_required(repo_key: str) -> bool:
    """该仓库所属平台是否要求 Agent 使用 bot 身份（硬阻断口径）。"""
    try:
        from src.kernel.repo_key import parse_repo_key
        _prov = parse_repo_key(repo_key or "")[0]
        if not _prov:
            return False
        return agent_credential_requires_bot(_prov)
    except Exception:
        return True


def global_bot_identity_preferred(repo_key: str) -> bool:
    """平台已配置全局 bot 时始终优先解析 bot。"""
    try:
        from src.kernel.repo_key import parse_repo_key
        _prov = parse_repo_key(repo_key or "")[0]
        if not _prov:
            return False
        return global_bot_configured(_prov)
    except Exception:
        return False


_USER_IDENTITY_AUDIT_AT: dict = {}
_USER_IDENTITY_AUDIT_LOCK = threading.RLock()


def _user_identity_audit_ttl() -> float:
    return _env_positive_float("GRAPE_USER_IDENTITY_AUDIT_TTL",
                               _REPO_BOT_CACHE_DEFAULT_TTL)


def _user_identity_audit_max() -> int:
    return _env_positive_int("GRAPE_USER_IDENTITY_AUDIT_MAX",
                             _REPO_BOT_CACHE_MAX_ENTRIES)


def clear_user_identity_audit_state() -> None:
    with _USER_IDENTITY_AUDIT_LOCK:
        _USER_IDENTITY_AUDIT_AT.clear()


def _prune_user_identity_audit(now: float) -> None:
    _ttl = _user_identity_audit_ttl()
    stale = [k for k, ts in _USER_IDENTITY_AUDIT_AT.items()
             if (now - ts) >= _ttl]
    for k in stale:
        _USER_IDENTITY_AUDIT_AT.pop(k, None)
    _max = _user_identity_audit_max()
    while len(_USER_IDENTITY_AUDIT_AT) >= _max:
        _USER_IDENTITY_AUDIT_AT.pop(next(iter(_USER_IDENTITY_AUDIT_AT)), None)


def _record_user_identity_audit(repo_key: str, provider_name: str) -> None:
    _audit_identity_event(repo_key, provider_name, "user", "owner")


def _audit_identity_event(repo_key: str, provider_name: str,
                          credential_level: str, agent_identity: str) -> None:
    """把凭据层级与身份写入现有 audit_logs.detail JSON（不新增表/字段）。"""
    _key = (str(repo_key or ""), str(provider_name or ""),
            str(credential_level or ""), str(agent_identity or ""))
    _now = time.monotonic()
    with _USER_IDENTITY_AUDIT_LOCK:
        _last = _USER_IDENTITY_AUDIT_AT.get(_key)
        if _last is not None and (_now - _last) < _user_identity_audit_ttl():
            return
        _prune_user_identity_audit(_now)
        _USER_IDENTITY_AUDIT_AT[_key] = _now
    try:
        from src.kernel.security_audit import emit as _emit
        _evt = ("repo_agent_identity_fallback"
                if agent_identity == AGENT_IDENTITY_OWNER
                else "repo_agent_identity_resolved")
        _emit(_evt, {
            "repo_key": str(repo_key or ""),
            "provider": str(provider_name or ""),
            "credential_level": str(credential_level or ""),
            "agent_identity": str(agent_identity or ""),
            "operation": "token_resolve",
        })
    except Exception as e:
        log.warning(f"identity audit emit failed repo={repo_key}: {e}")


def _agent_identity_for_level(level: str) -> str:
    if level in (EXPLICIT_REPO_BOT_LEVEL, "repo_bot", "global_bot"):
        return AGENT_IDENTITY_BOT
    if level == "user":
        return AGENT_IDENTITY_OWNER
    return ""


def get_bot_identity_token(repo_key: str) -> str:
    """回帖/评论专用：只解析 **bot 身份** token（仓库 bot → 全局 bot），不落用户 token。

    Agent 身份链不看 host_user_id：先仓库级 bot 行，再已配置的全局 bot；
    两者都取不到即返回空串，由调用方按平台 bot 配置决定阻断或显式个人身份。
    """
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    from src.kernel.agent_identity_metrics import observe
    _start = time.monotonic()
    _outcome = "error"
    _prov = str(repo_key or "").split(":", 1)[0].strip().lower()
    try:
        with feature_span("repo.agent_identity.bot_identity_token",
                          {"provider": _prov}), \
                feature_profile({"feature": "repo_agent_identity",
                                 "operation": "bot_identity_token",
                                 "provider": _prov}):
            token = _get_bot_identity_token_impl(repo_key)
            _outcome = "bot" if token else "missing"
            return token
    finally:
        observe("token_resolve", outcome=_outcome, provider=_prov,
                elapsed=time.monotonic() - _start)


def _get_bot_identity_token_impl(repo_key: str) -> str:
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo_key or "")
    if not rk:
        return ""
    try:
        provider = _vcs_provider.create_provider_from_repo_key(rk)
    except Exception as e:
        log.debug(f"get_bot_identity_token: provider 解析失败 ({repo_key}): {e}")
        return ""
    strategies = [RepoBotToken(provider, bypass_path_b=True),
                  GlobalBotToken(provider, bypass_path_b=True)]
    for strat in strategies:
        try:
            tok = strat.get_token(rk)
        except Exception as e:
            log.debug(f"get_bot_identity_token: {strat.level} 取 token 失败: {e}")
            tok = ""
        if tok:
            return tok
    return ""


@dataclass
class TokenResult:
    """token 获取结果，携带级别信息。"""
    token: str = ""               # token 字符串（向后兼容：薄包装取 .token 返回 str）
    level: str = ""               # "rc_bot" / "repo_bot" / "global_bot" / "user"（执行链实际生效级别，受过期短路影响）
    credential_level: str = ""
    agent_identity: str = ""
    provider: Optional[VCSProviderPort] = None  # VCSProviderPort 实例
    repo_key: str = ""            # 仓库标识
    expired: bool = False         # 是否已标记过期（用户 token status=4 时 expired=True 但仍返回 token）
    issue_id: str = ""            # R20.6.1: 自循环检测用——is_self_loop_actor 需要查 running task
    config_level: str = ""        # FR-10.3: 配置级别（不受过期短路影响，供自循环检测读取）
    stage: str = ""               # 显式失败分类（empty/undecryptable/expired），
                                  # 空串 = 未失败。换券面渲染 424+stage，任务面渲染
                                  # credential_<stage>（分类统一、渲染分离）。
    attribution: str = ""         # 归因状态（CREDENTIAL_ATTRIBUTIONS）。
                                  # resolved/no_credential 是「跑完了」，unavailable/unattributed
                                  # 是「跑不了/没跑完」——后者严禁当成「没配凭据」。
    attribution_detail: str = ""  # 归因不可用的原因（端口名/异常摘要），只用于日志与事实陈述。

class TokenStrategy:

    error_code = ""

    def __init__(self, provider: VCSProviderPort):
        self.provider = provider
        self._last_error = ""

    def _note_error(self, detail: str) -> None:
        self._last_error = opt_truncate(str(detail or ""), "TOKEN_ERROR_DETAIL_LIMIT")

    def get_token(self, repo_key: str) -> str:
        self._last_error = ""
        token = self._fetch(repo_key)
        if token and self._is_expired(repo_key):
            return ""
        return token

    def _normalize_repo_key(self, repo_key: str) -> str:
        from src.kernel.repo_key import to_repo_key
        rk = to_repo_key(repo_key)
        return rk or ""

    def _is_path_b(self, repo_key: str) -> bool:
        return str(self._get_host_user_id(repo_key) or "") not in ("", "0")

    def _get_host_user_id(self, repo_key: str) -> "str | int":
        return _tokens.get_host_user_id(repo_key)

    @abstractmethod
    def _fetch(self, repo_key: str) -> str:
        raise NotImplementedError

    def _is_expired(self, repo_key: str) -> bool:
        return False

    def mark_expired(self, repo_key: str):
        pass

    def clear_expired(self, repo_key: str):
        pass

    @property
    def level(self) -> str:
        return ""

class ExplicitRepoBotToken(TokenStrategy):

    error_code = "REPO_TOKEN_EXPIRED"

    @property
    def level(self) -> str:
        return EXPLICIT_REPO_BOT_LEVEL

    def _read_row(self, repo_key: str) -> Optional[dict]:
        self._last_error = ""
        try:
            return _tokens.get_repo_credential_meta(repo_key, "bot")
        except Exception as e:
            log.warning(f"ExplicitRepoBotToken: rc read failed: {e}")
            self._note_error(
                f"explicit rc read failed: {type(e).__name__}: {opt_truncate(str(e), 'TOKEN_ERROR_MSG_LIMIT')}")
            return None

    def _fetch(self, repo_key: str) -> str:
        repo_key = self._normalize_repo_key(repo_key)
        if not repo_key:
            return ""
        row = self._read_row(repo_key)
        if not row or row.get("undecryptable"):
            return ""
        value = str(row.get("value") or "")
        if not value:
            return ""
        self._audit_hit(row, repo_key)
        return value

    def _is_expired(self, repo_key: str) -> bool:
        repo_key = self._normalize_repo_key(repo_key)
        if not repo_key:
            return False
        try:
            return _repos.repo_bot_token_status_any(repo_key) == "expired"
        except Exception as e:
            log.debug(f"ExplicitRepoBotToken._is_expired: {e}")
        return False

    def resolve(self, repo_key: str) -> "tuple[str, str]":
        repo_key = self._normalize_repo_key(repo_key)
        if not repo_key:
            return "", ""
        row = self._read_row(repo_key)
        if not row:
            return "", ""
        if row.get("undecryptable"):
            _why = str(row.get("reason") or "decrypt_failed")
            log.warning(f"ExplicitRepoBotToken: rc row unusable ({_why}), skip to next level "
                        f"repo={repo_key}（密钥不匹配是配置/轮换问题，执行面降级）")
            return "", ""
        value = str(row.get("value") or "")
        if not value:
            return "", ""
        if self._is_expired(repo_key):
            log.warning(f"ExplicitRepoBotToken: rc row marked expired, skip to next level "
                        f"repo={repo_key}（换凭据是运维动作；执行面不因此中断）")
            return "", ""
        self._audit_hit(row, repo_key)
        return value, ""

    def _audit_hit(self, row: dict, repo_key: str) -> None:
        try:
            from src.kernel.persistence.credential_usage_log import log_usage
            log_usage(row.get("id") or "", 0,
                      credential_kind="repo_credentials",
                      executor_context="token_resolve",
                      operation="repo_bot_hit", repo_key=repo_key)
        except Exception as e:
            log.warning(f"ExplicitRepoBotToken: audit hit failed repo={repo_key}: {e}")

    def expired(self, repo_key: str) -> bool:
        return self._is_expired(repo_key)

    def stage(self, repo_key: str) -> str:
        repo_key = self._normalize_repo_key(repo_key)
        if not repo_key:
            return ""
        row = self._read_row(repo_key)
        if not row:
            return ""
        if row.get("undecryptable"):
            return ""
        if not str(row.get("value") or ""):
            return ""
        if self._is_expired(repo_key):
            return ""
        return ""

    def mark_expired(self, repo_key: str):
        repo_key = self._normalize_repo_key(repo_key)
        if not repo_key:
            return
        try:
            _repos.set_repo_bot_token_status_any(repo_key, "expired")
        except Exception as e:
            log.warning(f"ExplicitRepoBotToken.mark_expired: {e}")

    def clear_expired(self, repo_key: str):
        repo_key = self._normalize_repo_key(repo_key)
        if not repo_key:
            return
        try:
            _repos.set_repo_bot_token_status_any(repo_key, "")
        except Exception as e:
            log.warning(f"ExplicitRepoBotToken.clear_expired: {e}")


_FALLBACK_WARN_INTERVAL_SECONDS = 3600.0
_fallback_warn_at: dict = {}
_fallback_warn_lock = threading.Lock()


def _legacy_fallback_log(repo_key: str, field: str) -> None:
    _key = (repo_key, field)
    _now = time.monotonic()
    with _fallback_warn_lock:
        _last = _fallback_warn_at.get(_key, 0.0)
        _should_warn = (_now - _last) >= _FALLBACK_WARN_INTERVAL_SECONDS
        if _should_warn:
            _fallback_warn_at[_key] = _now
    _msg = (f"RepoBotToken: historical column fallback hit (rc miss) "
            f"repo={repo_key} field={field}")
    if _should_warn:
        log.warning(_msg)
    else:
        log.debug(_msg)


_rc_schema_guard_state: "dict | None" = None
_rc_schema_guard_resolved: bool = False
_rc_schema_guard_warned: bool = False
_RC_SCHEMA_MIGRATION = "202611220001"
_RC_SCHEMA_REMEDIATION = (
    "确认 owner(insight) 库 grape_t_repo_credentials 基表在位后，执行 "
    "python3 scripts/domain_view_freshness.py --repair 重建非 owner 库跨域视图，"
    "再按 scripts/backfill_repo_bot_credentials.py（dry-run→备份→apply→verify→stamp）"
    "完成回填并重启进程")


def reset_rc_schema_guard() -> None:
    """清空 rc 契约守卫状态（测试/运维复检用；纯进程内状态，无外部副作用）。"""
    global _rc_schema_guard_state, _rc_schema_guard_resolved, _rc_schema_guard_warned
    _rc_schema_guard_state = None
    _rc_schema_guard_resolved = False
    _rc_schema_guard_warned = False


def _rc_schema_probe_impl() -> dict:
    """rc 契约探测（tokens 端口转发 insight public 的实现；旧绑定无该符号则抛错）。"""
    return _tokens.repo_credential_schema_ready()


def _rc_schema_state() -> "dict | None":
    """rc 契约列状态，每进程探测一次；探测不可用 → None（不拦截，现行为）。

    ``probe_ok=False``（探测自身失败：连接/方言异常）同样返回 None——探测失败
    绝不能伪装成「rc 关系缺失」把读路径拦掉（#3897 同口径）。
    """
    global _rc_schema_guard_state, _rc_schema_guard_resolved
    if _rc_schema_guard_resolved:
        return _rc_schema_guard_state
    _rc_schema_guard_resolved = True
    _rc_schema_guard_state = None
    try:
        probed = _rc_schema_probe_impl()
    except Exception:
        return None
    if isinstance(probed, dict) and probed.get("probe_ok"):
        _rc_schema_guard_state = probed
    return _rc_schema_guard_state


def _warn_rc_schema_missing(missing) -> None:
    """rc 契约列缺失的一次性 ERROR（含表/缺列/期望迁移/修复命令；每进程一条）。"""
    global _rc_schema_guard_warned
    if _rc_schema_guard_warned:
        return
    _rc_schema_guard_warned = True
    log.error(
        "RepoBotToken: grape_t_repo_credentials 契约列缺失（missing=%s）——"
        "rc 读取停用（本进程跳过 rc 查询，rc miss 每次解析回落 legacy 列）；"
        "期望迁移 %s；remediation: %s",
        ",".join(str(m) for m in (missing or [])) or "unknown",
        _RC_SCHEMA_MIGRATION, _RC_SCHEMA_REMEDIATION)


class RepoBotToken(TokenStrategy):
    """第 2 级：managed_repos.{token_storage_field}

    仓库级 bot 优先参与所有身份解析；host_user_id 不再跳过本级。
    """

    error_code = "REPO_TOKEN_EXPIRED"

    def __init__(self, provider: VCSProviderPort, bypass_path_b: bool = False):
        super().__init__(provider)
        self.bypass_path_b = bypass_path_b

    @property
    def level(self) -> str:
        return "repo_bot"

    def _fetch(self, repo_key: str) -> str:
        self._last_error = ""
        repo_key = self._normalize_repo_key(repo_key)
        if not repo_key:
            return ""
        field = self.provider.token_storage_field()  # bot_gitcode_token / bot_github_token
        cache_key = (repo_key, field or "")
        cached = _repo_bot_cache_get(cache_key)
        if cached is not None:
            return cached[2]
        token, source, cred_id = self._resolve_bot_token(repo_key, field)
        _repo_bot_cache_put(cache_key, source, token, cred_id)
        return token

    def _resolve_bot_token(self, repo_key: str, field: str) -> "tuple[str, str, str]":
        _rc_error = False
        _state = _rc_schema_state()
        _rc_schema_missing = bool(_state is not None and not _state.get("ready", True))
        if _rc_schema_missing:
            _warn_rc_schema_missing(_state.get("missing"))
            self._note_error(
                "rc schema missing: "
                + ",".join(str(m) for m in (_state.get("missing") or [])))
        if not _rc_schema_missing:
            try:
                _rc = _tokens.get_repo_credential_meta(repo_key, "bot")
                if _rc and _rc.get("value"):
                    try:
                        from src.kernel.persistence.credential_usage_log import log_usage
                        log_usage(_rc.get("id") or "", 0,
                                  credential_kind="repo_credentials",
                                  executor_context="token_resolve",
                                  operation="repo_bot_hit", repo_key=repo_key)
                    except Exception:
                        pass
                    return _rc["value"], "rc", str(_rc.get("id") or "")
            except Exception as _rc_err:
                _rc_error = True
                log.warning(f"RepoBotToken: grape_t_repo_credentials read failed: {_rc_err}")
                self._note_error(
                    f"repo credential read failed: {type(_rc_err).__name__}: "
                    f"{opt_truncate(str(_rc_err), 'TOKEN_ERROR_MSG_LIMIT')}")
        if not field:
            if _rc_schema_missing:
                return "", "rc_schema_missing", ""
            return "", ("error" if _rc_error else "none"), ""
        try:
            raw = _repos.repo_bot_token_from_legacy_column_any(repo_key, field)
            if raw:
                provider, repo = _repo_bot_obs.repo_labels(repo_key)
                _repo_bot_obs.observe_legacy_fallback(provider, repo)
                _legacy_fallback_log(repo_key, field)
                try:
                    from src.kernel.persistence.credential_usage_log import log_usage
                    log_usage("", 0, credential_kind="repo_credentials",
                              executor_context="token_resolve",
                              operation="repo_bot_hit_legacy_column",
                              repo_key=repo_key)
                except Exception:
                    pass
                if _rc_schema_missing:
                    return (_tokens.repo_secret_decrypt(raw),
                            "legacy_rc_schema_missing", "")
                return (_tokens.repo_secret_decrypt(raw),
                        ("legacy_rc_error" if _rc_error else "legacy"), "")
            if _rc_schema_missing:
                return "", "rc_schema_missing", ""
            return "", ("error" if _rc_error else "none"), ""
        except Exception as e:
            log.warning(f"RepoBotToken._fetch: {e}")
            self._note_error(f"repo bot legacy read failed: {type(e).__name__}: {opt_truncate(str(e), 'TOKEN_ERROR_MSG_LIMIT')}")
            return "", "error", ""

    def _is_expired(self, repo_key: str) -> bool:
        repo_key = self._normalize_repo_key(repo_key)
        if not repo_key:
            return False
        try:
            return _repos.repo_bot_token_status_any(repo_key) == "expired"
        except Exception as e:
            log.debug(f"RepoBotToken._is_expired: {e}")
        return False

    def mark_expired(self, repo_key: str):
        repo_key = self._normalize_repo_key(repo_key)
        if not repo_key:
            return
        try:
            _repos.set_repo_bot_token_status_any(repo_key, "expired")
        except Exception as e:
            log.warning(f"RepoBotToken.mark_expired: {e}")
        invalidate_repo_bot_token_cache(repo_key)

    def clear_expired(self, repo_key: str):
        repo_key = self._normalize_repo_key(repo_key)
        if not repo_key:
            return
        try:
            _repos.set_repo_bot_token_status_any(repo_key, "")
        except Exception as e:
            log.warning(f"RepoBotToken.clear_expired: {e}")
        invalidate_repo_bot_token_cache(repo_key)

class GlobalBotToken(TokenStrategy):
    """第 3 级：全局 bot token（meta 表 {global_bot_meta_key}）

    全局 bot 参与所有身份解析；host_user_id 不再跳过本级。
    """

    error_code = "GLOBAL_TOKEN_EXPIRED"

    def __init__(self, provider: VCSProviderPort, bypass_path_b: bool = False):
        super().__init__(provider)
        self.bypass_path_b = bypass_path_b

    @property
    def level(self) -> str:
        return "global_bot"

    def _fetch(self, repo_key: str) -> str:
        self._last_error = ""
        # S87/D63：统一 get_global_bot_token_for（meta 派生键 + 存量两平台文件 fallback）
        try:
            token = _tokens.get_global_bot_token_for(self.provider.provider_name)
        except Exception as e:
            log.warning(f"GlobalBotToken._fetch: {e}")
            self._note_error(f"global bot read failed: {type(e).__name__}: {opt_truncate(str(e), 'TOKEN_ERROR_MSG_LIMIT')}")
            return ""
        if not token:
            self._warn_missing(repo_key)
        return token

    def _warn_missing(self, repo_key: str) -> None:
        provider = self.provider.provider_name
        _key_repo = str(repo_key or "")
        if _key_repo.startswith(f"{provider}:"):
            _key_repo = _key_repo[len(provider) + 1:]
        decision = global_bot_missing_deduper().note(f"{provider}:{_key_repo}")
        if not decision.emit_full:
            log.debug(
                f"global bot token missing for provider={provider} (repo_key={repo_key}): "
                f"窗口内第 {decision.folded} 次同类告警已折叠")
            return
        try:
            source = _tokens.global_bot_token_source(provider)
        except Exception as e:
            source = f"unknown({type(e).__name__})"
        if decision.folded:
            log.warning(
                f"global bot token missing for provider={provider} (repo_key={repo_key}): "
                f"上一窗口（{int(global_bot_missing_deduper().window_seconds)}s）内另有 "
                f"{decision.folded} 次同类告警已折叠（来源={source}）")
        _hint = ""
        if source == "platform_row_undecryptable":
            _hint = ("（平台行 bot_token_enc 有密文但解密失败：加密密钥轮换/不一致，"
                     "需经管理面重新写入 bot token）")
        log.warning(
            f"global bot token missing for provider={provider} "
            f"(repo_key={repo_key}): 路径 A 仓库策略链将无可用凭据——"
            f"来源链（平台行 bot_token_enc → meta global_bot_{provider}_token → "
            f"种子文件）结论={source}{_hint}；修复入口：管理面 "
            f"PUT /api/admin/repo-platforms/{provider}/bot（或写 meta "
            f"global_bot_{provider}_token）"
        )

    def _is_expired(self, repo_key: str) -> bool:
        status_key = self.provider.global_bot_status_meta_key()
        try:
            return _tokens.get_meta_value(status_key) == "expired"
        except Exception:
            return False

    def mark_expired(self, repo_key: str):
        status_key = self.provider.global_bot_status_meta_key()
        try:
            _tokens.set_meta_value(status_key, "expired")
            _tokens.invalidate_global_bot_cache()
        except Exception as e:
            log.warning(f"GlobalBotToken.mark_expired: {e}")

    def clear_expired(self, repo_key: str):
        status_key = self.provider.global_bot_status_meta_key()
        try:
            _tokens.set_meta_value(status_key, "")
            _tokens.invalidate_global_bot_cache()
        except Exception as e:
            log.warning(f"GlobalBotToken.clear_expired: {e}")

class UserToken(TokenStrategy):

    error_code = "TOKEN_EXPIRED"

    @property
    def level(self) -> str:
        return "user"

    def _fetch(self, repo_key: str) -> str:
        self._last_error = ""
        host_user_id = self._get_host_user_id(repo_key)
        if str(host_user_id or "") in ("", "0"):
            return ""
        try:
            account = _accounts.get_grape_account_by_id(host_user_id)
            if account and account.get("username"):
                return self.provider.fetch_user_token(account["username"], host_user_id)
        except Exception as e:
            log.warning(f"UserToken._fetch: {e}")
            self._note_error(f"user credential read failed: {type(e).__name__}: {opt_truncate(str(e), 'TOKEN_ERROR_MSG_LIMIT')}")
        return ""

    def _fetch_stored(self, repo_key: str) -> str:
        self._last_error = ""
        host_user_id = self._get_host_user_id(repo_key)
        if str(host_user_id or "") in ("", "0"):
            return ""
        try:
            account = _accounts.get_grape_account_by_id(host_user_id)
            if not account:
                return ""
            raw = _accounts.stored_access_token_any(account["id"], self.provider.provider_name)
            if raw:
                return _tokens.decrypt(raw)
        except Exception as e:
            log.warning(f"UserToken._fetch_stored: {e}")
            self._note_error(f"user stored token read failed: {type(e).__name__}: {opt_truncate(str(e), 'TOKEN_ERROR_MSG_LIMIT')}")
        return ""

    def _is_expired(self, repo_key: str) -> bool:
        host_user_id = self._get_host_user_id(repo_key)
        if str(host_user_id or "") in ("", "0"):
            return False
        return _accounts.is_identity_expired(host_user_id, self.provider.provider_name)

    def mark_expired(self, repo_key: str):
        host_user_id = self._get_host_user_id(repo_key)
        if str(host_user_id or "") not in ("", "0"):
            _accounts.mark_identity_expired(host_user_id, self.provider.provider_name)

    def clear_expired(self, repo_key: str):
        pass

def detect_and_mark_expired(repo_key: str) -> str:
    try:
        _provider = _vcs_provider.create_provider_from_repo_key(repo_key)
        return TokenResolver(_provider).detect_and_mark_expired(repo_key) or ""
    except Exception as e:
        log.warning(f"detect_and_mark_expired({repo_key}) failed: {e}")
        return ""


def resolve_exec_token(repo_key: str) -> TokenResult:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    from src.kernel.agent_identity_metrics import observe
    _start = time.monotonic()
    _outcome = "error"
    _prov = str(repo_key or "").split(":", 1)[0].strip().lower()
    try:
        with feature_span("repo.agent_identity.token_resolve",
                          {"provider": _prov}), \
                feature_profile({"feature": "repo_agent_identity",
                                 "operation": "token_resolve",
                                 "provider": _prov}):
            res = _resolve_exec_token_impl(repo_key)
            _outcome = str(res.agent_identity or res.stage or "none")
            return res
    finally:
        observe("token_resolve", outcome=_outcome, provider=_prov,
                elapsed=time.monotonic() - _start)


def _resolve_exec_token_impl(repo_key: str) -> TokenResult:
    if not repo_key:
        return TokenResult(token="", level="", repo_key="",
                           attribution=CREDENTIAL_ATTRIBUTION_UNATTRIBUTED,
                           attribution_detail="empty repo_key")
    try:
        provider = _vcs_provider.create_provider_from_repo_key(repo_key)
    except _PortNotBound as e:
        log.warning(f"resolve_exec_token({repo_key}) unavailable: {e}")
        return TokenResult(token="", level="", repo_key=repo_key,
                           attribution=CREDENTIAL_ATTRIBUTION_UNAVAILABLE,
                           attribution_detail=f"vcs_provider 端口未绑定（{e}）")
    except Exception as e:
        log.warning(f"resolve_exec_token({repo_key}) provider failed: {e}")
        return TokenResult(token="", level="", repo_key=repo_key,
                           attribution=CREDENTIAL_ATTRIBUTION_UNATTRIBUTED,
                           attribution_detail=f"provider 构造失败（{e}）")
    try:
        return TokenResolver(provider).resolve_exec_token(repo_key)
    except Exception as e:
        log.warning(f"resolve_exec_token({repo_key}) failed: {e}")
        return TokenResult(token="", level="", repo_key=repo_key,
                           attribution=CREDENTIAL_ATTRIBUTION_UNATTRIBUTED,
                           attribution_detail=f"选择器异常（{e}）")




class TokenResolver:

    def __init__(self, provider: VCSProviderPort):
        self.provider = provider
        self.strategies = [
            ExplicitRepoBotToken(provider),
            RepoBotToken(provider),
            GlobalBotToken(provider),
            UserToken(provider),
        ]

    def _explicit_head(self):
        for strategy in self.strategies:
            if strategy.level == EXPLICIT_REPO_BOT_LEVEL:
                return strategy
        return None

    def _explicit_stage(self, repo_key: str) -> str:
        head = self._explicit_head()
        return head.stage(repo_key) if head is not None else ""

    def _explicit_resolve(self, repo_key: str) -> "tuple[str, str]":
        head = self._explicit_head()
        if head is None:
            return "", ""
        return head.resolve(repo_key)

    def resolve_exec_token(self, repo_key: str) -> TokenResult:
        if not repo_key:
            return TokenResult(token="", level="", provider=self.provider, repo_key="")
        from src.kernel.repo_key import to_repo_key
        repo_key = to_repo_key(repo_key)
        if not repo_key:
            return TokenResult(token="", level="", provider=self.provider, repo_key="")
        head = self._explicit_head()
        _unavailable = []
        if head is not None:
            head._last_error = ""
            explicit_token, stage = self._explicit_resolve(repo_key)
            if stage:
                return TokenResult(token="", level=EXPLICIT_REPO_BOT_LEVEL,
                                   provider=self.provider, repo_key=repo_key,
                                   config_level=EXPLICIT_REPO_BOT_LEVEL, stage=stage,
                                   attribution=CREDENTIAL_ATTRIBUTION_RESOLVED)
            if explicit_token:
                try:
                    _audit_identity_event(repo_key, getattr(self.provider, "provider_name", ""),
                                          EXPLICIT_REPO_BOT_LEVEL, AGENT_IDENTITY_BOT)
                except Exception as e:
                    log.warning(f"explicit repo bot identity audit failed repo={repo_key}: {e}")
                return TokenResult(token=explicit_token, level=EXPLICIT_REPO_BOT_LEVEL,
                                   credential_level=EXPLICIT_REPO_BOT_LEVEL,
                                   agent_identity=AGENT_IDENTITY_BOT,
                                   provider=self.provider, repo_key=repo_key,
                                   config_level=EXPLICIT_REPO_BOT_LEVEL,
                                   attribution=CREDENTIAL_ATTRIBUTION_RESOLVED)
        if head is not None and getattr(head, "_last_error", ""):
            _unavailable.append(head._last_error)
        for strategy in self.strategies:
            if strategy is head:
                continue
            if strategy.level == "user" and agent_credential_requires_bot(self.provider):
                if _unavailable:
                    return TokenResult(
                        token="", level="", provider=self.provider, repo_key=repo_key,
                        attribution=CREDENTIAL_ATTRIBUTION_UNAVAILABLE,
                        attribution_detail=opt_truncate("; ".join(_unavailable), "TOKEN_ATTRIBUTION_DETAIL_LIMIT"))
                return TokenResult(token="", level="", provider=self.provider,
                                   repo_key=repo_key, config_level="global_bot",
                                   stage="bot_permission_required",
                                   attribution=CREDENTIAL_ATTRIBUTION_RESOLVED)
            token = strategy.get_token(repo_key)
            if token:
                _res = TokenResult(token=token, level=strategy.level,
                                   provider=self.provider, repo_key=repo_key,
                                   expired=strategy._is_expired(repo_key),
                                   config_level=strategy.level,
                                   attribution=CREDENTIAL_ATTRIBUTION_RESOLVED)
                if strategy.level == "user":
                    _res.credential_level = "user"
                    _res.agent_identity = AGENT_IDENTITY_OWNER
                    _record_user_identity_audit(repo_key, getattr(self.provider, "provider_name", ""))
                else:
                    _res.credential_level = strategy.level
                    _res.agent_identity = AGENT_IDENTITY_BOT
                    _audit_identity_event(repo_key, getattr(self.provider, "provider_name", ""),
                                          strategy.level, AGENT_IDENTITY_BOT)
                return _res
            if getattr(strategy, "_last_error", ""):
                _unavailable.append(strategy._last_error)
        if _unavailable:
            return TokenResult(token="", level="", provider=self.provider, repo_key=repo_key,
                               attribution=CREDENTIAL_ATTRIBUTION_UNAVAILABLE,
                               attribution_detail=opt_truncate("; ".join(_unavailable), "TOKEN_ATTRIBUTION_DETAIL_LIMIT"))
        # 链跑完仍为空 = 确实没有可用凭据（这是「已完成归因」的结论，不是猜测）
        return TokenResult(token="", level="", provider=self.provider, repo_key=repo_key,
                           attribution=CREDENTIAL_ATTRIBUTION_NONE)

    def get_token(self, repo_key: str) -> str:
        if not repo_key:
            return ""
        from src.kernel.repo_key import to_repo_key
        repo_key = to_repo_key(repo_key)
        if not repo_key:
            return ""
        head = self._explicit_head()
        if head is not None:
            explicit_token, stage = self._explicit_resolve(repo_key)
            if stage:
                log.warning(f"TokenResolver.get_token: explicit repo bot credential unusable "
                            f"({stage}) repo={repo_key} —— 不降级（身份不能混）")
                return ""
            if explicit_token:
                return explicit_token
        for strategy in self.strategies:
            if strategy is head:
                continue
            if strategy.level == "user" and agent_credential_requires_bot(self.provider):
                return ""
            token = strategy.get_token(repo_key)
            if token:
                return token
        return ""

    def read_stored_token(self, repo_key: str) -> str:
        if not repo_key:
            return ""
        from src.kernel.repo_key import to_repo_key
        repo_key = to_repo_key(repo_key)
        if not repo_key:
            return ""
        for strategy in self.strategies:
            if hasattr(strategy, '_fetch_stored'):
                token = strategy._fetch_stored(repo_key)
            else:
                token = strategy._fetch(repo_key)
            if token:
                return token
        return ""

    def resolve(self, repo_key: str) -> TokenResult:
        if not repo_key:
            return TokenResult(token="", level="", provider=self.provider, repo_key="")
        from src.kernel.repo_key import to_repo_key
        repo_key = to_repo_key(repo_key)
        if not repo_key:
            return TokenResult(token="", level="", provider=self.provider, repo_key="")
        head = self._explicit_head()
        if head is not None:
            explicit_token, stage = self._explicit_resolve(repo_key)
            if stage:
                return TokenResult(token="", level=EXPLICIT_REPO_BOT_LEVEL,
                                   provider=self.provider, repo_key=repo_key,
                                   config_level=EXPLICIT_REPO_BOT_LEVEL, stage=stage)
            if explicit_token:
                try:
                    _audit_identity_event(repo_key, getattr(self.provider, "provider_name", ""),
                                          EXPLICIT_REPO_BOT_LEVEL, AGENT_IDENTITY_BOT)
                except Exception as e:
                    log.warning(f"explicit repo bot identity audit failed repo={repo_key}: {e}")
                return TokenResult(token=explicit_token, level=EXPLICIT_REPO_BOT_LEVEL,
                                   credential_level=EXPLICIT_REPO_BOT_LEVEL,
                                   agent_identity=AGENT_IDENTITY_BOT,
                                   provider=self.provider, repo_key=repo_key,
                                   config_level=EXPLICIT_REPO_BOT_LEVEL)
        for strategy in self.strategies:
            if strategy is head:
                continue
            if strategy.level == "user" and agent_credential_requires_bot(self.provider):
                return TokenResult(token="", level="", provider=self.provider,
                                   repo_key=repo_key, config_level="global_bot",
                                   stage="bot_permission_required")
            token = strategy.get_token(repo_key)
            if token:
                expired = strategy._is_expired(repo_key)
                _res = TokenResult(
                    token=token,
                    level=strategy.level,
                    provider=self.provider,
                    repo_key=repo_key,
                    expired=expired,
                    config_level=strategy.level,
                )
                if strategy.level == "user":
                    _res.credential_level = "user"
                    _res.agent_identity = AGENT_IDENTITY_OWNER
                    _record_user_identity_audit(repo_key, getattr(self.provider, "provider_name", ""))
                else:
                    _res.credential_level = strategy.level
                    _res.agent_identity = AGENT_IDENTITY_BOT
                    _audit_identity_event(repo_key, getattr(self.provider, "provider_name", ""),
                                          strategy.level, AGENT_IDENTITY_BOT)
                return _res
        # 全部策略未命中：config_level 取 resolve_config_level 结果
        _config_level = self.resolve_config_level(repo_key).level
        return TokenResult(token="", level="", provider=self.provider, repo_key=repo_key, config_level=_config_level)

    def resolve_config_level(self, repo_key: str) -> TokenResult:
        if not repo_key:
            return TokenResult(token="", level="", provider=self.provider, repo_key="")
        from src.kernel.repo_key import to_repo_key
        repo_key = to_repo_key(repo_key)
        if not repo_key:
            return TokenResult(token="", level="", provider=self.provider, repo_key="")
        for strategy in self.strategies:
            if strategy.level == "user" and agent_credential_requires_bot(self.provider):
                return TokenResult(token="", level="", provider=self.provider,
                                   repo_key=repo_key, config_level="global_bot",
                                   stage="bot_permission_required")
            if hasattr(strategy, '_fetch_stored'):
                token = strategy._fetch_stored(repo_key)
            else:
                token = strategy._fetch(repo_key)
            if token:
                _expired = strategy._is_expired(repo_key) if hasattr(strategy, '_is_expired') else False
                return TokenResult(
                    token=token,
                    level=strategy.level,
                    agent_identity=_agent_identity_for_level(strategy.level),
                    provider=self.provider,
                    repo_key=repo_key,
                    expired=_expired,
                )
        return TokenResult(token="", level="", provider=self.provider, repo_key=repo_key)

    def detect_and_mark_expired(self, repo_key: str) -> str:
        for strategy in self.strategies:
            token = strategy._fetch(repo_key)
            if token:
                if strategy._is_expired(repo_key):
                    return strategy.error_code
                try:
                    self.provider.verify_token(token)
                    return ""
                except Exception as e:
                    http_code = _vcs_cards.extract_http_status_from_exc(e)
                    if http_code == 401:
                        strategy.mark_expired(repo_key)
                        return strategy.error_code
                    else:
                        log.warning(f"TokenResolver.detect_and_mark_expired: verify non-401 error for {repo_key}: {str(e)[:100]}")
                        return ""
        return "NO_TOKEN_AVAILABLE"

class TokenActionHandler(ABC):

    @abstractmethod
    def is_self_loop_actor(self, actor: str, event_type: str,
                           result: TokenResult) -> bool:
        pass

    @abstractmethod
    def get_comment_token(self, result: TokenResult) -> str:
        pass

    @abstractmethod
    def post_issue_comment(self, repo_key: str, issue_num: str,
                           body: str, result: TokenResult,
                           agent_type: str = "agent") -> bool:
        pass

    @abstractmethod
    def mark_expired(self, result: TokenResult) -> str:
        pass

    @abstractmethod
    def clear_expired(self, result: TokenResult):
        pass

class SessionTokenHandler(TokenActionHandler):

    def is_self_loop_actor(self, actor, event_type, result):
        return False

    def get_comment_token(self, result):
        return ""

    def post_issue_comment(self, repo_key, issue_num, body, result, agent_type="agent"):
        return False

    def mark_expired(self, result):
        return ""

    def clear_expired(self, result):
        return None

class RepoBotTokenHandler(TokenActionHandler):

    def is_self_loop_actor(self, actor, event_type, result):
        if not actor or not result.repo_key:
            return False
        try:
            bot_username = _repos.repo_bot_username_any(result.repo_key)
            return bool(bot_username) and actor == bot_username
        except Exception as e:
            log.debug(f"RepoBotTokenHandler.is_self_loop_actor: {e}")
        return False

    def get_comment_token(self, result):
        if result.token and not result.expired:
            return result.token
        if result.provider:
            try:
                return _tokens.get_global_bot_token_for(result.provider.provider_name) or ""
            except Exception:
                pass
        return ""

    def post_issue_comment(self, repo_key, issue_num, body, result, agent_type="agent"):
        comment_token = self.get_comment_token(result)
        if not comment_token or not result.provider:
            return False
        body_with_marker = body + "\n<!-- grape-auto-comment -->"
        return _post_comment_via_provider(result.provider, repo_key, issue_num, body_with_marker, comment_token, agent_type)

    def mark_expired(self, result):
        if result.provider and result.repo_key:
            RepoBotToken(result.provider).mark_expired(result.repo_key)
        return "REPO_TOKEN_EXPIRED"

    def clear_expired(self, result):
        if result.provider and result.repo_key:
            RepoBotToken(result.provider).clear_expired(result.repo_key)

class GlobalBotTokenHandler(TokenActionHandler):

    def is_self_loop_actor(self, actor, event_type, result):
        if not actor:
            return False
        try:
            _bot_names = _tokens.get_global_bot_usernames_for(result.provider.provider_name)
            return actor in _bot_names if _bot_names else False
        except Exception:
            return False

    def get_comment_token(self, result):
        if result.token and not result.expired:
            return result.token
        if result.provider and result.repo_key:
            try:
                from src.kernel.token_resolver import RepoBotToken
                _repo_strategy = RepoBotToken(result.provider)
                _repo_token = _repo_strategy._fetch(result.repo_key)
                if _repo_token and not _repo_strategy._is_expired(result.repo_key):
                    return _repo_token
            except Exception:
                pass
        return ""

    def post_issue_comment(self, repo_key, issue_num, body, result, agent_type="agent"):
        comment_token = self.get_comment_token(result)
        if not comment_token or not result.provider:
            return False
        body_with_marker = body + "\n<!-- grape-auto-comment -->"
        return _post_comment_via_provider(result.provider, repo_key, issue_num, body_with_marker, comment_token, agent_type)

    def mark_expired(self, result):
        if result.provider and result.repo_key:
            GlobalBotToken(result.provider).mark_expired(result.repo_key)
        return "GLOBAL_TOKEN_EXPIRED"

    def clear_expired(self, result):
        if result.provider and result.repo_key:
            GlobalBotToken(result.provider).clear_expired(result.repo_key)

class UserTokenHandler(TokenActionHandler):

    def is_self_loop_actor(self, actor, event_type, result):
        if event_type not in SELF_LOOP_EVENT_TYPES:
            return False
        if not result.repo_key:
            return False
        try:
            host_vcs_username = _accounts.get_host_vcs_username(result.repo_key, result.provider.provider_name if result.provider else "")
            if not host_vcs_username or actor != host_vcs_username:
                return False
        except Exception:
            return False
        return _pipeline.check_running_task(result.repo_key, result.issue_id or "")

    def get_comment_token(self, result):
        if result.provider and result.repo_key:
            try:
                _ut = UserToken(result.provider)
                _tok = _ut._fetch(result.repo_key)
                if _tok:
                    return _tok
            except Exception:
                pass
        if result.provider:
            try:
                return _tokens.get_global_bot_token_for(result.provider.provider_name) or ""
            except Exception:
                pass
        return ""

    def post_issue_comment(self, repo_key, issue_num, body, result, agent_type="agent"):
        comment_token = self.get_comment_token(result)
        if not comment_token or not result.provider:
            return False
        body_with_marker = body + "\n<!-- grape-auto-comment -->"
        try:
            return _post_comment_via_provider(result.provider, repo_key, issue_num, body_with_marker, comment_token, agent_type)
        except Exception:
            return False

    def mark_expired(self, result):
        if result.provider and result.repo_key:
            UserToken(result.provider).mark_expired(result.repo_key)
        return "TOKEN_EXPIRED"

    def clear_expired(self, result):
        pass

def create_action_handler(result: TokenResult) -> TokenActionHandler:
    if result.level == EXPLICIT_REPO_BOT_LEVEL:
        return RepoBotTokenHandler()
    if result.level == "repo_bot":
        return RepoBotTokenHandler()
    elif result.level == "global_bot":
        return GlobalBotTokenHandler()
    elif result.level == "user":
        return UserTokenHandler()
    return None

def _post_comment_via_provider(provider: VCSProviderPort, repo_key: str,
                                issue_num: str, body: str, token: str,
                                agent_type: str = "agent") -> bool:
    if not token or not repo_key or not issue_num:
        return False
    try:
        from src.kernel.repo_key import from_repo_key
        _repo = from_repo_key(repo_key)
        if not _repo:
            return False
        return bool(_pipeline._post_result_to_issue(
            _repo, str(issue_num), body, token, agent_type, repo_key,
            agent_result=False))
    except Exception as e:
        from src.kernel.config import log
        log.warning(f"_post_comment_via_provider failed: {e}")
        return False

def credential_workflows_write(user_id: str, provider: str) -> "bool | None":
    try:
        cfg = _tokens.get_credential(user_id, provider, kind="pat") or {}
        if "workflows_write" not in cfg:
            return None
        return cfg.get("workflows_write") is True
    except Exception:
        return None

def _audit_source(user_id: str, provider: str, source: str) -> None:
    try:
        from src.kernel.persistence.credential_usage_log import log_usage
        log_usage("", user_id, credential_kind="user_credentials",
                  executor_context="token_resolve",
                  operation=f"user_token_hit_{source}", repo_key=f"{provider}:")
    except Exception:
        pass


