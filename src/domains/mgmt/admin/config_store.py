
import json

import os

from src.kernel.config import log, CONFIG_DIR


_OAUTH_PATH = os.path.join(CONFIG_DIR, "oauth-providers.json")

_PURGE_DONE = False

_BOT_FIELDS = [
    "gitcode_api_token",
    "github_bot_token",
    "github_bot_username",
    "gitcode_webhook_token",
    "webhook_url",
    "bot_usernames",
]

_RUNTIME_FIELDS = [
    "runtime_task_timeout",
    "devstage_template_id",
    "devstage_flavor_id",
    "devstage_cores",
    "devstage_memory",
    "devstage_arch",
    "devbox_relay_url",
    "devbox_api_url",
]

_OAUTH_FIELD_MAP = {
    "gitcode_oauth_client_id": ("gitcode", "client_id"),
    "gitcode_oauth_client_secret": ("gitcode", "client_secret"),
    "github_oauth_client_id": ("github", "client_id"),
    "github_oauth_client_secret": ("github", "client_secret"),
    "gitee_oauth_client_id": ("gitee", "client_id"),
    "gitee_oauth_client_secret": ("gitee", "client_secret"),
    "huawei_oauth_client_id": ("huawei", "client_id"),
    "huawei_oauth_client_secret": ("huawei", "client_secret"),
}

ALL_FIELDS = _BOT_FIELDS + list(_OAUTH_FIELD_MAP.keys())

def get_config_path() -> str:
    from src.kernel.config import bot_seed_path

    return bot_seed_path()

def load_config() -> dict:
    try:
        from src.kernel.config import bot_seed_path

        _seed_path = bot_seed_path()
        if os.path.exists(_seed_path):
            with open(_seed_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
    except Exception as e:
        log.warning(f"admin config_store: load failed: {e}")
    return {}

def read_public_config() -> dict:
    from src.domains.mgmt.user.db import get_meta_value
    import json as _json
    out = {}
    _BOT_META_MAP = {
        "gitcode_api_token": "global_bot_gitcode_token",
        "github_bot_token": "global_bot_github_token",
        "github_bot_username": "global_bot_github_username",
        "gitcode_webhook_token": "gitcode_webhook_token",
        "webhook_url": "webhook_url",
        "bot_usernames": "global_bot_usernames",
    }
    for field, meta_key in _BOT_META_MAP.items():
        val = get_meta_value(meta_key) or ""
        if field == "bot_usernames" and val:
            try:
                val = _json.loads(val)
            except Exception:
                val = []
        if isinstance(val, list):
            out[field] = val
        elif isinstance(val, str) and val:
            tail = val[-4:] if len(val) >= 4 else val
            out[f"{field}_present"] = True
            out[f"{field}_tail"] = tail
            if field in ("webhook_url", "github_bot_username"):
                out[field] = val
    from src.domains.mgmt.auth.providers import channel_configured, list_providers
    from src.domains.mgmt.auth.credential_source import provider_credentials

    _cred_by_provider: dict[str, tuple[str, str]] = {}

    def _creds(p: str) -> tuple[str, str]:
        if p not in _cred_by_provider:
            cid, sec = provider_credentials.pair(p)
            _cred_by_provider[p] = (cid.value, sec.value)
        return _cred_by_provider[p]

    for flat_field, (provider, cred_field) in _OAUTH_FIELD_MAP.items():
        val = _creds(provider)[0 if cred_field == "client_id" else 1]
        if val:
            out[f"{flat_field}_present"] = True
            out[f"{flat_field}_tail"] = val[-4:] if len(val) >= 4 else val
            if cred_field == "client_id":
                out[flat_field] = val
    out["oauth_status"] = {p: channel_configured(p) for p in list_providers()}
    from src.domains.mgmt.auth.signup_policy import _is_allow_signup
    out["allow_signup"] = "1" if _is_allow_signup() else "0"
    from src.kernel.config import (get_runtime_task_timeout, get_devstage_template_id,
                            get_devstage_flavor, RUNTIME_CONFIG_PATH)
    _rt_meta = {f: (get_meta_value(f) or "") for f in _RUNTIME_FIELDS}
    _fl_eff = get_devstage_flavor()

    def _rt_int(meta_val, fallback):
        try:
            v = int(meta_val)
            return v if v > 0 else fallback
        except Exception:
            return fallback

    out["runtime_task_timeout"] = _rt_int(_rt_meta["runtime_task_timeout"], get_runtime_task_timeout())
    out["devstage_template_id"] = _rt_meta["devstage_template_id"] or get_devstage_template_id()
    out["devstage_flavor_id"] = _rt_meta["devstage_flavor_id"] or _fl_eff["flavor_id"]
    out["devstage_cores"] = _rt_int(_rt_meta["devstage_cores"], _fl_eff["cores"])
    out["devstage_memory"] = _rt_int(_rt_meta["devstage_memory"], _fl_eff["memory"])
    out["devstage_arch"] = _rt_meta["devstage_arch"] or _fl_eff["arch"]
    out["devbox_relay_url"] = _rt_meta["devbox_relay_url"]
    out["devbox_api_url"] = _rt_meta["devbox_api_url"]
    out["devbox_api_url_effective"] = (
        _rt_meta["devbox_api_url"]
        or "https://devbox.developer.myhuaweicloud.com")
    out["runtime_task_timeout_effective"] = get_runtime_task_timeout()
    out["devstage_template_id_effective"] = get_devstage_template_id()
    out["devstage_flavor_effective"] = _fl_eff
    out["runtime_config_file"] = os.path.exists(RUNTIME_CONFIG_PATH)
    _purge_once()
    return out

def save_config(payload: dict) -> dict:
    runtime_payload = {k: v for k, v in payload.items() if k in _RUNTIME_FIELDS}
    if runtime_payload:
        from src.domains.mgmt.user.db import set_meta_value
        for field, val in runtime_payload.items():
            if field in ("runtime_task_timeout", "devstage_cores", "devstage_memory"):
                try:
                    if int(val) <= 0:
                        continue
                except Exception:
                    continue
            set_meta_value(field, str(val))
        from src.kernel.config import invalidate_runtime_config_cache
        invalidate_runtime_config_cache()
        log.info("admin config_store: runtime config updated (DB meta)")

    bot_payload = {k: v for k, v in payload.items() if k in _BOT_FIELDS}
    if bot_payload:
        from src.domains.mgmt.user.db import set_meta_value, get_meta_value
        import json as _json
        _BOT_META_MAP = {
            "gitcode_api_token": "global_bot_gitcode_token",
            "github_bot_token": "global_bot_github_token",
            "github_bot_username": "global_bot_github_username",
            "gitcode_webhook_token": "gitcode_webhook_token",
            "webhook_url": "webhook_url",
            "bot_usernames": "global_bot_usernames",
        }
        from src.domains.mgmt.user.db import db_lock
        _upgrade_triggers = []
        _swap_triggers = []
        with db_lock:
            for field, meta_key in _BOT_META_MAP.items():
                if field in bot_payload:
                    val = bot_payload[field]
                    if field in ("gitcode_api_token", "github_bot_token") and val:
                        _old = get_meta_value(meta_key) or ""
                        provider = field.split("_")[0]
                        if not _old:
                            _upgrade_triggers.append((provider, str(val)))
                        elif _old != str(val):
                            _swap_triggers.append((provider, _old, str(val)))
                    if isinstance(val, list):
                        set_meta_value(meta_key, _json.dumps(val))
                    else:
                        set_meta_value(meta_key, str(val) if val else "")
        _sync_platform_bot_rows(bot_payload)
        from src.domains.mgmt.user.db import _invalidate_global_bot_cache
        _invalidate_global_bot_cache()
        from src.domains.mgmt.user.db import set_meta_value
        if "gitcode_api_token" in bot_payload:
            set_meta_value("global_gitcode_bot_token_status", "")
        if "github_bot_token" in bot_payload:
            set_meta_value("global_github_bot_token_status", "")
        log.info("admin config_store: bot config updated (DB)")

        if _upgrade_triggers:
            from src.domains.mgmt.user.repo_manager import resolve_bot_username
            import threading
            for _provider, _token in _upgrade_triggers:
                _bot_username = resolve_bot_username(_provider)
                if _bot_username:
                    from src.domains.mgmt.user.db import auto_upgrade_path_b_repos
                    threading.Thread(
                        target=auto_upgrade_path_b_repos,
                        args=(_provider, _token, _bot_username),
                        daemon=True,
                    ).start()
                    log.info(f"config_store: triggered auto_upgrade_path_b_repos for {_provider}")

        if _swap_triggers:
            import threading
            for _provider, _old_token, _new_token in _swap_triggers:
                threading.Thread(
                    target=_global_bot_token_swap_wrapper,
                    args=(_provider, _old_token, _new_token),
                    daemon=True,
                ).start()
                log.info(f"config_store: triggered global_bot_token_swap for {_provider}")

    oauth_payload = {k: v for k, v in payload.items() if k in _OAUTH_FIELD_MAP}
    if oauth_payload:
        _table_written = save_oauth_credentials(oauth_payload)
        from src.domains.mgmt.user.db import set_meta_value
        for flat_field, (provider, cred_field) in _OAUTH_FIELD_MAP.items():
            if flat_field not in oauth_payload:
                continue
            val = oauth_payload[flat_field]
            if not val:
                continue
            if cred_field == "client_secret":
                if not _table_written.get(provider):
                    set_meta_value(f"oauth_{provider}_{cred_field}", val)
                    log.warning("admin config_store: oauth channel table unavailable, "
                                "client_secret kept in meta (migration window, provider=%s)",
                                provider)
                continue
            set_meta_value(f"oauth_{provider}_{cred_field}", val)
        _save_oauth_providers(oauth_payload)
        log.info("admin config_store: oauth credentials → channel table (encrypted); "
                 "meta/configs carry no plaintext secret")
        from src.domains.mgmt.auth.providers import invalidate_provider_cache
        invalidate_provider_cache()
        purge_legacy_secret_copies()

    from src.domains.platform.public import sync_from_admin_payload
    sync_from_admin_payload(payload)

    return read_public_config()

def platform_bot_old_token(provider: str) -> str:
    try:
        from sqlalchemy.orm import Session

        from src.domains.mgmt.user.db import _decrypt_repo_secret
        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

        with Session(get_engine()) as s:
            enc = RepoPlatformRepo.get_bot_token_enc(s, provider)
        return _decrypt_repo_secret(enc) if enc else ""
    except Exception as e:
        log.warning(f"platform_bot_old_token({provider}) failed: {e}")
        return ""


def trigger_platform_bot_swap(provider: str, old_token: str, new_token: str) -> None:
    if not (old_token and new_token) or old_token == new_token:
        return
    try:
        import threading

        threading.Thread(target=_global_bot_token_swap_wrapper,
                         args=(provider, old_token, new_token), daemon=True).start()
        log.info(f"config_store: triggered platform bot swap for {provider}")
    except Exception as e:
        log.warning(f"trigger_platform_bot_swap({provider}) failed: {e}")


def _sync_platform_bot_rows(payload: dict) -> None:
    _map = {
        "gitcode_api_token": ("gitcode", "token"),
        "github_bot_token": ("github", "token"),
        "github_bot_username": ("github", "username"),
    }
    _token_field_by_provider = {p: f for f, (p, k) in _map.items() if k == "token"}
    wanted: dict[str, dict] = {}
    old_tokens: dict[str, str] = {}
    for field, (provider, kind) in _map.items():
        if field not in payload:
            continue
        val = payload.get(field)
        if kind == "token":
            if not val:
                continue
            try:
                from src.domains.mgmt.auth.credential_crypto import encrypt
                old_tokens[provider] = platform_bot_old_token(provider)
                wanted.setdefault(provider, {})["token_enc"] = encrypt(str(val))
            except Exception as e:
                log.warning(f"_sync_platform_bot_rows: encrypt failed for {provider}: {e}")
                continue
        else:
            wanted.setdefault(provider, {})["username"] = str(val or "")
    if not wanted:
        return
    try:
        from sqlalchemy.orm import Session

        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo

        with Session(get_engine()) as s:
            for provider, fields in wanted.items():
                RepoPlatformRepo.set_bot(s, provider, **fields)
            s.commit()
        log.info(f"admin config_store: platform bot rows synced {sorted(wanted)}")
        for provider, fields in wanted.items():
            if "token_enc" not in fields:
                continue
            _new_plain = str(payload.get(_token_field_by_provider.get(provider, "")) or "")
            trigger_platform_bot_swap(provider, old_tokens.get(provider, ""), _new_plain)
    except Exception as e:
        log.warning(f"_sync_platform_bot_rows failed: {e}")

def save_oauth_credentials(oauth_payload: dict) -> "dict[str, bool]":
    from src.domains.mgmt.auth.credential_crypto import encrypt

    wanted: dict[str, dict[str, str]] = {}
    for flat_field, (provider, cred_field) in _OAUTH_FIELD_MAP.items():
        val = str(oauth_payload.get(flat_field) or "")
        if not val:
            continue
        col = "client_id_enc" if cred_field == "client_id" else "client_secret_enc"
        wanted.setdefault(provider, {})[col] = encrypt(val)
    if not wanted:
        return {}

    from datetime import datetime, timezone

    from sqlalchemy import update
    from sqlalchemy.orm import Session

    from src.kernel.persistence.engine import get_engine
    from src.kernel.persistence.models_platform_object import OAuthChannelModel
    from src.kernel.persistence.repositories_platform_object import OAuthChannelRepo

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    written: dict[str, bool] = {}
    with Session(get_engine()) as s:
        for provider, cols in wanted.items():
            if OAuthChannelRepo.get(s, provider) is None:
                written[provider] = False
                log.warning("admin config_store: oauth 渠道 %s 不在对象表，凭据未落库", provider)
                continue
            s.execute(
                update(OAuthChannelModel)
                .where(OAuthChannelModel.provider == provider)
                .values(**dict(cols, updated_at=now))
            )
            written[provider] = True
        s.commit()
    if any(written.values()):
        from src.domains.platform.public import bump_epoch

        bump_epoch()
    return written


def _purge_once() -> None:
    global _PURGE_DONE
    if _PURGE_DONE:
        return
    _PURGE_DONE = True
    try:
        purge_legacy_secret_copies()
    except Exception as e:
        log.warning(f"admin config_store: purge_legacy_secret_copies failed: {e}")


def purge_legacy_secret_copies() -> "dict[str, list[str]]":
    from src.domains.mgmt.auth.credential_crypto import decrypt
    from src.domains.mgmt.user.db import get_meta_value, set_meta_value

    removed = {"meta": [], "configs": []}
    providers = {p for p, _cf in _OAUTH_FIELD_MAP.values()}

    backed: set[str] = set()
    try:
        from sqlalchemy.orm import Session

        from src.kernel.persistence.engine import get_engine
        from src.kernel.persistence.repositories_platform_object import OAuthChannelRepo

        with Session(get_engine()) as s:
            for provider in providers:
                row = OAuthChannelRepo.get(s, provider)
                blob = str(getattr(row, "client_secret_enc", "") or "") if row else ""
                if not blob:
                    continue
                try:
                    if decrypt(blob):
                        backed.add(provider)
                except Exception as e:
                    log.warning("purge_legacy_secret_copies: 密文不可解，保留 meta 副本 "
                                "(provider=%s): %s", provider, e)
    except Exception as e:
        log.warning("purge_legacy_secret_copies: 表探测失败，本轮不清理 meta: %s", e)
        return removed

    for provider in sorted(backed):
        key = f"oauth_{provider}_client_secret"
        if (get_meta_value(key) or "").strip():
            set_meta_value(key, "")
            removed["meta"].append(key)

    try:
        raw = get_meta_value("oauth_providers_config") or ""
        if raw.strip():
            cards = json.loads(raw)
            dirty = False
            if isinstance(cards, dict):
                for provider, card in cards.items():
                    if provider not in backed:
                        continue
                    if isinstance(card, dict) and card.pop("client_secret", None):
                        dirty = True
                        removed["meta"].append(f"oauth_providers_config.{provider}.client_secret")
            if dirty:
                set_meta_value("oauth_providers_config", json.dumps(cards, ensure_ascii=False))
    except Exception as e:
        log.warning("purge_legacy_secret_copies: oauth_providers_config 清理失败: %s", e)

    try:
        if os.path.exists(_OAUTH_PATH):
            with open(_OAUTH_PATH, encoding="utf-8") as f:
                data = json.load(f) or {}
            dirty = False
            if isinstance(data, dict):
                for provider, card in data.items():
                    if provider not in backed:
                        continue
                    if isinstance(card, dict) and card.pop("client_secret", None) is not None:
                        dirty = True
                        removed["configs"].append(f"{provider}.client_secret")
            if dirty:
                tmp = _OAUTH_PATH + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                os.replace(tmp, _OAUTH_PATH)
    except Exception as e:
        log.warning("purge_legacy_secret_copies: oauth-providers.json 清理失败: %s", e)

    if removed["meta"] or removed["configs"]:
        log.info("admin config_store: 历史明文 client_secret 已清理 meta=%s configs=%s",
                 removed["meta"], removed["configs"])
    return removed


def _save_oauth_providers(oauth_payload: dict):
    existing = {}
    if os.path.exists(_OAUTH_PATH):
        try:
            with open(_OAUTH_PATH, encoding="utf-8") as f:
                existing = json.load(f) or {}
        except Exception:
            pass
    for flat_field, (provider, cred_field) in _OAUTH_FIELD_MAP.items():
        card = existing.get(provider)
        if isinstance(card, dict):
            card.pop("client_secret", None)
        if flat_field in oauth_payload and cred_field != "client_secret":
            if not isinstance(existing.get(provider), dict):
                existing[provider] = {}
            existing[provider][cred_field] = oauth_payload[flat_field]
    tmp = _OAUTH_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(existing, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _OAUTH_PATH)

def verify_token(provider: str, token: str) -> dict:
    from src.domains.mgmt.vcs import create_provider
    user_data = create_provider(provider).verify_token(token)
    if not isinstance(user_data, dict):
        raise RuntimeError(f"verify_token({provider}): empty user info")
    login = str(user_data.get("login", "") or "")
    return {"provider": provider, "login": login, "name": user_data.get("name") or login}


def verify_token_with_scopes(provider: str, token: str) -> "tuple[dict, 'set[str] | None']":
    from src.domains.mgmt.user.repo_manager import parse_x_oauth_scopes
    from src.domains.mgmt.vcs import create_provider
    provider_obj = create_provider(provider)
    verify = getattr(provider_obj, "verify_token_with_headers", None)
    if callable(verify):
        info, headers = verify(token)
    else:
        info, headers = provider_obj.verify_token(token), {}
    if not isinstance(info, dict):
        raise RuntimeError(f"verify_token_with_scopes({provider}): empty user info")
    login = str(info.get("login", "") or "")
    return {"provider": provider, "login": login,
            "name": info.get("name") or login}, parse_x_oauth_scopes(headers)


def _global_bot_token_swap_wrapper(provider: str, old_token: str, new_token: str):
    try:
        from src.kernel.lock import acquire_lock, release_lock
        if acquire_lock("global_bot_swap", ttl=600):
            try:
                global_bot_token_swap(provider, old_token, new_token)
            finally:
                release_lock("global_bot_swap")
        else:
            log.info(f"global_bot_token_swap: lock not acquired for {provider}, another instance running")
    except Exception as e:
        log.warning(f"global_bot_token_swap: failed for {provider}: {e}")

class WebhookDialectUnresolved(RuntimeError):
    pass


def _swap_webhook_secret(provider: str, new_token: str) -> tuple[bool, str]:
    try:
        from src.domains.mgmt.user.repo_manager import (
            get_hosting_provider_config,
            new_webhook_secret,
            owner_webhook_mode,
            resolve_use_path_b,
        )
        _cfg = get_hosting_provider_config(provider) or {}
        owner = owner_webhook_mode(_cfg, resolve_use_path_b(_cfg, _cfg.get("bot_token") or ""))
    except Exception as e:
        raise WebhookDialectUnresolved(f"{provider}: {e}") from e
    if owner:
        return True, new_webhook_secret()
    return False, new_webhook_secret()


def global_bot_token_swap(provider: str, old_token: str, new_token: str):
    from src.domains.mgmt.vcs import create_provider
    from src.kernel.session_manager import db, db_lock
    from src.domains.mgmt.user.db import get_webhook_url, _get_managed_webhook_id
    from src.kernel.repo_key import split_owner_repo

    _vcs = create_provider(provider)
    platform_label = provider.capitalize()

    try:
        user_data = _vcs.verify_token(new_token)
    except Exception as e:
        log.warning(f"global_bot_token_swap: new {platform_label} token invalid: {e}")
        return

    new_bot_username = (user_data.get("login") or "") if isinstance(user_data, dict) else ""
    if not new_bot_username:
        log.warning(f"global_bot_token_swap: new {platform_label} token verify OK but no login")
        return

    log.info(f"global_bot_token_swap: starting for {platform_label}, new bot={new_bot_username}")

    repos = []
    try:
        with db_lock:
            c = db.cursor()
            from src.domains.mgmt.user.db import _decrypt_repo_secret as _dec_rs
            from src.domains.insight import public as _insight_cred
            _rc_rows = _insight_cred.repo_bot_credential_pairs()
            c.execute(
                "SELECT repo_key, bot_username FROM managed_repos "
                "WHERE (host_user_id IS NULL OR host_user_id='' OR host_user_id='0')")
            _mr_map = {r[0]: r[1] for r in c.fetchall()}
            _rows_join = [(rk, _mr_map[rk], val) for (rk, val) in _rc_rows if rk in _mr_map]
            for row in _rows_join:
                _raw_val = row[2] or ""
                try:
                    _val = _dec_rs(_raw_val)
                except Exception:
                    _val = _raw_val
                if _val != old_token:
                    continue
                repos.append({"repo_key": row[0], "old_bot_username": row[1] or ""})
    except Exception as e:
        log.warning(f"global_bot_token_swap: query repos failed: {e}")
        return

    if not repos:
        log.info(f"global_bot_token_swap: no path A repos using old {platform_label} token")
        return

    log.info(f"global_bot_token_swap: {len(repos)} repos to update")

    _wh_url = get_webhook_url()
    if not _wh_url:
        log.warning("global_bot_token_swap: webhook_url not configured")
        return
    from src.domains.mgmt.user.db import _rebuild_webhook_url_for_provider
    _wh_url = _rebuild_webhook_url_for_provider(_wh_url, provider)

    try:
        _owner_webhook_dialect, _swap_secret = _swap_webhook_secret(provider, new_token)
    except WebhookDialectUnresolved as _de:
        log.error("global_bot_token_swap: resolve webhook dialect failed "
                  f"({provider}): {_de}; swap aborted, no hook or secret touched")
        return

    def _audit_swap(_repo_key: str, _hook_id, _action: str, _reason: str) -> None:
        try:
            from src.domains.mgmt.user.repo_manager import audit_webhook_write as _aww
            _aww("webhook.rebuild", {"repo_key": _repo_key, "provider": provider,
                                     "hook_id": int(_hook_id or 0),
                                     "action": _action, "reason": _reason})
        except Exception as _ae:
            log.warning(f"global_bot_token_swap: audit failed ({_repo_key}): {_ae}")

    for repo_info in repos:
        repo_key = repo_info["repo_key"]
        old_bot_username = repo_info["old_bot_username"]
        try:
            owner, repo_name = split_owner_repo(repo_key)
        except Exception:
            log.warning(f"global_bot_token_swap: cannot split {repo_key}, skipping")
            continue

        if new_bot_username != old_bot_username:
            try:
                from src.domains.mgmt.user.repo_manager import (
                    resolve_dialect, get_github_repo_owner_type_status,
                    invite_permission_for)
                _swap_owner_type = ""
                _swap_dialect = resolve_dialect(provider)
                if _swap_dialect == "github_web":
                    _ot_status = 0
                    for _probe_token in (old_token, new_token):
                        if not _probe_token:
                            continue
                        _ot_info = get_github_repo_owner_type_status(
                            _probe_token, owner, repo_name)
                        if _ot_info.get("ok"):
                            _swap_owner_type = str(_ot_info.get("owner_type") or "")
                            break
                        _ot_status = int(_ot_info.get("status") or 0)
                    if not _swap_owner_type:
                        log.warning(
                            "global_bot_token_swap: GitHub owner_type unavailable "
                            f"for {repo_key} (status={_ot_status}); skip collaborator invite")
                if _swap_dialect in ("github_web", "gitee_v5", "gitlab_v4"):
                    if _swap_dialect == "github_web" and not _swap_owner_type:
                        raise LookupError("owner_type_unavailable")
                    _swap_permission = invite_permission_for(
                        provider, _swap_owner_type if _swap_dialect == "github_web" else "")
                    _vcs.add_collaborator(
                        new_token, owner, repo_name, new_bot_username, _swap_permission)
                else:
                    _vcs.add_collaborator(new_token, owner, repo_name, new_bot_username)
            except Exception as e:
                log.warning(f"global_bot_token_swap: add_collaborator failed for {repo_key} (continuing): {e}")

        _old_hook_id = _get_managed_webhook_id(repo_key)
        if _old_hook_id:
            try:
                _vcs.remove_webhook(new_token, owner, repo_name, str(_old_hook_id))
            except Exception as e:
                log.warning(f"global_bot_token_swap: remove old webhook failed for {repo_key}: {e}")
                _audit_swap(repo_key, _old_hook_id, "error", "remove_failed")
                continue

        _wh_secret_value = _swap_secret

        from src.domains.mgmt.user.db import _encode_webhook_secret as _enc_ws
        _wh_secret_db = _enc_ws(_wh_secret_value)
        try:
            _new_hook_id = _vcs.setup_webhook(new_token, owner, repo_name, _wh_url,
                                              webhook_secret=_wh_secret_value)
        except Exception as e:
            log.warning(f"global_bot_token_swap: setup new webhook failed for {repo_key}: {e}")
            _audit_swap(repo_key, _old_hook_id, "error", "setup_failed")
            continue

        try:
            with db_lock:
                c = db.cursor()
                c.execute(
                    "UPDATE managed_repos SET webhook_id=?, bot_username=?, "
                    "webhook_secret=? WHERE repo_key=?",
                    (str(_new_hook_id), new_bot_username, _wh_secret_db, repo_key),
                )
                from src.domains.mgmt.user.db import _encrypt_repo_secret as _enc_rs
                import time as _t_gb
                from src.kernel.domain_read import runtime_lib as _rt_lib_gb
                from src.kernel import cross_write as _xw_gb
                _rt_gb = _rt_lib_gb(foreign_only=True)
                _gb_ts = _t_gb.strftime("%Y-%m-%d %H:%M:%S")
                _pending_creds: list[tuple[str, str]] = []
                for _ct in ("bot", "webhook"):
                    _gb_done = False
                    if _rt_gb is not None:
                        _rt_gb_ok = _rt_gb
                        _gb_val = _enc_rs(
                            _wh_secret_value
                            if _ct == "webhook"
                            else new_token)
                        _gb_done = _xw_gb.submit_if_lib(
                            _rt_gb_ok, "runtime", "repo_credential_upsert",
                            f"repo-cred:{repo_key}:{_ct}",
                            {"repo_key": repo_key, "cred_type": _ct, "value": _gb_val,
                             "updated_at": _gb_ts},
                            lambda ct=_ct, v=_gb_val: _rt_gb_ok.upsert_repo_credential(
                                repo_key, ct, v, _gb_ts), log)
                    if _gb_done:
                        continue
                    _pending_creds.append(
                        (_ct, _enc_rs(_wh_secret_value if _ct == "webhook" else new_token)))
                if _pending_creds:
                    from src.domains.insight import public as _insight_cred_w
                    _insight_cred_w.upsert_repo_credentials(repo_key, _pending_creds, _gb_ts)
                db.commit()
        except Exception as e:
            log.warning(f"global_bot_token_swap: DB update failed for {repo_key}: {e}")
            _audit_swap(repo_key, _new_hook_id, "error", "db_update_failed")
            continue
        _audit_swap(repo_key, _new_hook_id,
                     "rebuild" if _old_hook_id else "create",
                     "replaced" if _old_hook_id else "created")

        if old_bot_username and old_bot_username != new_bot_username:
            try:
                _vcs.remove_collaborator(new_token, owner, repo_name, old_bot_username)
            except Exception as e:
                log.warning(f"global_bot_token_swap: remove old bot failed for {repo_key} (best-effort): {e}")

    log.info(f"global_bot_token_swap: completed for {platform_label}")
