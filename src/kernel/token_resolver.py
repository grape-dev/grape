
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


def get_bot_identity_token(repo_key: str) -> str:
    from src.kernel.repo_key import to_repo_key
    rk = to_repo_key(repo_key or "")
    if not rk:
        return ""
    try:
        provider = _vcs_provider.create_provider_from_repo_key(rk)
    except Exception as e:
        log.debug(f"get_bot_identity_token: provider 解析失败 ({repo_key}): {e}")
        return ""
    _repo_strategy = RepoBotToken(provider, bypass_path_b=True)
    try:
        _path_b = bool(_repo_strategy._is_path_b(rk))
    except Exception as e:
        log.debug(f"get_bot_identity_token: path-B 判定失败 ({rk}): {e}")
        _path_b = False
    strategies = ([_repo_strategy] if _path_b
                  else [_repo_strategy, GlobalBotToken(provider, bypass_path_b=True)])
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
    token: str = ""
    level: str = ""
    provider: Optional[VCSProviderPort] = None
    repo_key: str = ""
    expired: bool = False
    issue_id: str = ""
    config_level: str = ""
    stage: str = ""
    attribution: str = ""
    attribution_detail: str = ""

class TokenStrategy:

    error_code = ""

    def __init__(self, provider: VCSProviderPort):
        self.provider = provider

    def get_token(self, repo_key: str) -> str:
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
        try:
            return _tokens.get_repo_credential_meta(repo_key, "bot")
        except Exception as e:
            log.warning(f"ExplicitRepoBotToken: rc read failed: {e}")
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
        except Exception:
            pass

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

    error_code = "REPO_TOKEN_EXPIRED"

    def __init__(self, provider: VCSProviderPort, bypass_path_b: bool = False):
        super().__init__(provider)
        self.bypass_path_b = bypass_path_b

    @property
    def level(self) -> str:
        return "repo_bot"

    def _fetch(self, repo_key: str) -> str:
        repo_key = self._normalize_repo_key(repo_key)
        if not repo_key:
            return ""
        if self._is_path_b(repo_key) and not self.bypass_path_b:
            return ""
        field = self.provider.token_storage_field()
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

    error_code = "GLOBAL_TOKEN_EXPIRED"

    def __init__(self, provider: VCSProviderPort, bypass_path_b: bool = False):
        super().__init__(provider)
        self.bypass_path_b = bypass_path_b

    @property
    def level(self) -> str:
        return "global_bot"

    def _fetch(self, repo_key: str) -> str:
        if self._is_path_b(repo_key) and not self.bypass_path_b:
            return ""
        token = _tokens.get_global_bot_token_for(self.provider.provider_name)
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
        host_user_id = self._get_host_user_id(repo_key)
        if str(host_user_id or "") in ("", "0"):
            return ""
        try:
            account = _accounts.get_grape_account_by_id(host_user_id)
            if account and account.get("username"):
                return self.provider.fetch_user_token(account["username"], host_user_id)
        except Exception as e:
            log.warning(f"UserToken._fetch: {e}")
        return ""

    def _fetch_stored(self, repo_key: str) -> str:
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
        if head is not None:
            explicit_token, stage = self._explicit_resolve(repo_key)
            if stage:
                return TokenResult(token="", level=EXPLICIT_REPO_BOT_LEVEL,
                                   provider=self.provider, repo_key=repo_key,
                                   config_level=EXPLICIT_REPO_BOT_LEVEL, stage=stage,
                                   attribution=CREDENTIAL_ATTRIBUTION_RESOLVED)
            if explicit_token:
                return TokenResult(token=explicit_token, level=EXPLICIT_REPO_BOT_LEVEL,
                                   provider=self.provider, repo_key=repo_key,
                                   config_level=EXPLICIT_REPO_BOT_LEVEL,
                                   attribution=CREDENTIAL_ATTRIBUTION_RESOLVED)
        for strategy in self.strategies:
            if strategy is head:
                continue
            token = strategy.get_token(repo_key)
            if token:
                return TokenResult(token=token, level=strategy.level,
                                   provider=self.provider, repo_key=repo_key,
                                   expired=strategy._is_expired(repo_key),
                                   config_level=strategy.level,
                                   attribution=CREDENTIAL_ATTRIBUTION_RESOLVED)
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
                return TokenResult(token=explicit_token, level=EXPLICIT_REPO_BOT_LEVEL,
                                   provider=self.provider, repo_key=repo_key,
                                   config_level=EXPLICIT_REPO_BOT_LEVEL)
        for strategy in self.strategies:
            if strategy is head:
                continue
            token = strategy.get_token(repo_key)
            if token:
                expired = strategy._is_expired(repo_key)
                return TokenResult(
                    token=token,
                    level=strategy.level,
                    provider=self.provider,
                    repo_key=repo_key,
                    expired=expired,
                    config_level=strategy.level,
                )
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
            if hasattr(strategy, '_fetch_stored'):
                token = strategy._fetch_stored(repo_key)
            else:
                token = strategy._fetch(repo_key)
            if token:
                _expired = strategy._is_expired(repo_key) if hasattr(strategy, '_is_expired') else False
                return TokenResult(
                    token=token,
                    level=strategy.level,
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


