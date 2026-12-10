
import asyncio

import json

import random

import time

from src.kernel.config import log

CHECK_INTERVAL = 3600

LOCK_TTL = 3000

FAILURE_THRESHOLD = 1

REPO_BATCH_SIZE = 10

REPO_BATCH_INTERVAL = 1

def _verify_bot_token(provider: str) -> dict:
    from src.domains.mgmt.public import create_provider
    _vcs = create_provider(provider)

    from src.domains.mgmt.public import get_global_bot_token_for
    token = get_global_bot_token_for(provider)

    from src.domains.runtime.vcs.platform_card import get_platform_card
    _card = get_platform_card(provider)
    platform_label = (_card.name if _card is not None and _card.name
                      else provider.capitalize())

    if not token:
        return {"healthy": False, "error": f"{platform_label} token not configured", "error_type": "config"}
    try:
        _vcs.verify_token(token)
        return {"healthy": True, "error": "", "error_type": ""}
    except Exception as e:
        err_msg = str(e)[:200]
        from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
        http_code = extract_http_status_from_exc(e)
        if http_code == 401:
            return {"healthy": False, "error": err_msg, "error_type": "auth"}
        return {"healthy": False, "error": err_msg, "error_type": "network"}

def _verify_global_bot_token() -> dict:
    from src.domains.runtime.vcs.providers import _MODULES as _PROVIDER_MODULES
    results = {_p: _verify_bot_token(_p) for _p in _PROVIDER_MODULES}
    try:
        from src.domains.runtime.vcs.platform_card import list_vcs_platforms
        from src.domains.mgmt.public import get_global_bot_token_for
        for _prov in list_vcs_platforms():
            if _prov in results or not get_global_bot_token_for(_prov):
                continue
            results[_prov] = _verify_bot_token(_prov)
    except Exception:
        pass

    for _prov, _res in results.items():
        _update_global_token_status(_prov, _res)

    platforms = dict(results)
    return {
        "platforms": platforms,
    }

def _mark_platform_bot_status(provider: str, token_status: str) -> None:
    try:
        from src.domains.mgmt import public as _mgmt_public

        _mgmt_public.mark_repo_platform_bot_status(provider, token_status)
    except Exception as e:
        log.warning(f"_mark_platform_bot_status({provider}, {token_status}) failed: {e}")

def _update_global_token_status(provider: str, result: dict):
    from src.domains.mgmt.public import set_meta_value, _invalidate_global_bot_cache
    status_key = f"global_{provider}_bot_token_status"

    if result["healthy"]:
        set_meta_value(status_key, "")
        _invalidate_global_bot_cache()
        _mark_platform_bot_status(provider, "ok")
    elif result.get("error_type") == "auth":
        set_meta_value(status_key, "expired")
        _invalidate_global_bot_cache()
        _mark_platform_bot_status(provider, "expired")

async def _verify_repo_bot_tokens():
    from src.domains.mgmt.public import create_provider
    from src.domains.mgmt.public import set_meta_value, _invalidate_global_bot_cache

    repos_to_check = []
    try:
        from src.domains.insight import public as _insight_health
        from src.kernel.repo_key import parse_repo_key as _prk_health
        for _repo_key_cred in _insight_health.list_repo_keys_with_nonempty_credential("bot"):
            repos_to_check.append((_repo_key_cred, _prk_health(_repo_key_cred)[0]))
    except Exception as e:
        log.warning(f"_verify_repo_bot_tokens: query failed: {e}")
        return

    if not repos_to_check:
        return

    log.info(f"bot_token_health: repo token check started ({len(repos_to_check)} repos)")

    for i in range(0, len(repos_to_check), REPO_BATCH_SIZE):
        batch = repos_to_check[i:i + REPO_BATCH_SIZE]
        results = await asyncio.gather(
            *(asyncio.to_thread(_verify_single_repo_token, repo_key, provider)
              for repo_key, provider in batch),
            return_exceptions=True,
        )
        for (repo_key, provider), res in zip(batch, results):
            if isinstance(res, BaseException):
                log.warning(f"bot_token_health: repo token check failed for {repo_key}: {res}")
        if i + REPO_BATCH_SIZE < len(repos_to_check):
            await asyncio.sleep(REPO_BATCH_INTERVAL)

def _verify_single_repo_token(repo_key: str, provider: str):
    from src.domains.mgmt.public import create_provider

    field = create_provider(provider).token_storage_field()
    token = ""
    try:
        from src.domains.mgmt.public import get_repo_credential_value
        token = get_repo_credential_value(repo_key, "bot")
    except Exception as e:
        log.warning(f"_verify_single_repo_token: rc read failed for {repo_key}: {e}")
    if not token and field:
        try:
            from src.domains.mgmt import public as _mgmt_health
            raw = _mgmt_health.repo_bot_token_from_legacy_column_any(repo_key, field)
            if raw:
                from src.domains.mgmt.public import _decrypt_repo_secret
                log.warning(f"bot_token_health: legacy column fallback hit "
                            f"repo={repo_key} field={field}")
                token = _decrypt_repo_secret(raw)
        except Exception as e:
            log.warning(f"_verify_single_repo_token: read token failed for {repo_key}: {e}")
    if not token:
        return

    _vcs = create_provider(provider)
    try:
        _vcs.verify_token(token)
        _set_repo_bot_token_status(repo_key, "")
    except Exception as e:
        from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
        http_code = extract_http_status_from_exc(e)
        if http_code == 401:
            _set_repo_bot_token_status(repo_key, "expired")
            log.warning(f"bot_token_health: repo {repo_key} bot token expired (401)")
        else:
            log.warning(f"bot_token_health: repo {repo_key} verify error (non-401, skipped): {str(e)[:100]}")

def _set_repo_bot_token_status(repo_key: str, status: str):
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_bts
    _mg_bts = _mgmt_lib_bts(foreign_only=True)
    if _mg_bts is not None:
        try:
            from src.kernel import cross_write as _xw_bts
            _out_bts: dict = {}

            def _apply_bts() -> None:
                _out_bts["changed"] = _mg_bts.set_repo_fields(
                    repo_key, {"bot_token_status": status})

            _res_bts = _xw_bts.submit(
                "mgmt", "repo_field_update",
                _xw_bts.unique_key(f"repo-bot-token-status:{repo_key}:{status or 'ok'}"),
                {"repo_key": repo_key, "fields": {"bot_token_status": status}}, _apply_bts)
            if _res_bts.get("status") == "failed":
                log.warning(f"_set_repo_bot_token_status: queued for retry ({repo_key}): "
                            f"{_res_bts.get('error')}")
            return
        except Exception as _e:
            log.warning(f"_set_repo_bot_token_status: lib path failed, fallback to mgmt public: {_e}")
    try:
        from src.domains.mgmt import public as _mgmt_health
        _mgmt_health.set_repo_bot_token_status_any(repo_key, status)
    except Exception as e:
        log.warning(f"_set_repo_bot_token_status: update failed for {repo_key}: {e}")

def _get_health_status() -> dict | None:
    try:
        from src.domains.mgmt.public import get_meta_value
        raw = get_meta_value("bot_token_health")
        if raw:
            return json.loads(raw)
    except Exception:
        pass
    return None

def _update_health_status(result: dict):
    from src.domains.mgmt.public import set_meta_value

    prev = _get_health_status()
    prev_platforms = (prev or {}).get("platforms", {})

    platforms_out = {}
    for prov in result.get("platforms", {}):
        pr = result["platforms"].get(prov, {})
        if pr.get("error_type") == "config":
            continue
        prev_p = prev_platforms.get(prov, {})
        prev_failures = prev_p.get("consecutive_failures", 0) if not prev_p.get("healthy") else 0
        if pr["healthy"]:
            failures = 0
        elif pr.get("error_type") == "auth":
            failures = prev_failures + 1
        else:
            failures = prev_failures
        platforms_out[prov] = {
            "healthy": pr["healthy"],
            "degraded": not pr["healthy"] and failures < FAILURE_THRESHOLD,
            "unhealthy": not pr["healthy"] and failures >= FAILURE_THRESHOLD,
            "consecutive_failures": failures,
            "error_type": pr.get("error_type", ""),
            "error": pr.get("error", ""),
        }

    if not platforms_out:
        overall = "healthy"
    elif all(p["healthy"] for p in platforms_out.values()):
        overall = "healthy"
    elif all(p["unhealthy"] for p in platforms_out.values()):
        overall = "unhealthy"
    else:
        overall = "degraded"

    status = {
        "overall": overall,
        "platforms": platforms_out,
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    set_meta_value("bot_token_health", json.dumps(status))

    prev_overall = (prev or {}).get("overall", "healthy")
    if prev_overall == "healthy" and overall != "healthy":
        degraded_provs = [prov for prov, p in platforms_out.items() if not p["healthy"]]
        log.warning(f"bot_token_health: STATUS FLIP healthy→{overall} "
                    f"(platforms: {','.join(degraded_provs)})")
    elif prev_overall != "healthy" and overall == "healthy":
        log.info(f"bot_token_health: STATUS RECOVERED {prev_overall}→healthy")

    if overall == "healthy":
        log.info("bot_token_health: healthy")
    else:
        for prov, p in platforms_out.items():
            if p["unhealthy"]:
                log.warning(f"bot_token_health: {prov} UNHEALTHY (consecutive failures={p['consecutive_failures']}, "
                            f"type={p['error_type']}): {p['error']}")
            elif p["degraded"]:
                log.warning(f"bot_token_health: {prov} degraded (consecutive failures={p['consecutive_failures']}, "
                            f"type={p['error_type']}): {p['error']}")

async def bot_token_health_loop():
    log.info(f"Bot token health loop started ({CHECK_INTERVAL}s interval)")
    while True:
        try:
            from src.kernel.lock import acquire_lock, release_lock
            if acquire_lock("token_health_check", ttl=LOCK_TTL):
                try:
                    result = _verify_global_bot_token()
                    _update_health_status(result)
                    await _verify_repo_bot_tokens()
                finally:
                    release_lock("token_health_check")
        except asyncio.CancelledError:
            log.info("Bot token health loop cancelled")
            raise
        except Exception as e:
            log.warning(f"bot_token_health loop error: {e}")
        await asyncio.sleep(CHECK_INTERVAL + random.uniform(0, 60))

def start_bot_token_health():
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        log.warning("bot_token_health: no running event loop, not started")
        return None
    for t in asyncio.all_tasks(loop):
        coro = t.get_coro()
        if coro is not None and getattr(coro, "__qualname__", "") == bot_token_health_loop.__qualname__ and not t.done():
            return t
    task = loop.create_task(bot_token_health_loop(), name="bot-token-health")
    return task
