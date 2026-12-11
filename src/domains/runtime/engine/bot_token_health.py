
import asyncio

import json

import random

import time

from src.kernel.config import log

# R17.2.10: 仓库级检查分批
CHECK_INTERVAL = 3600

LOCK_TTL = 3000

FAILURE_THRESHOLD = 1

REPO_BATCH_SIZE = 10

REPO_BATCH_INTERVAL = 1

def _verify_bot_token(provider: str) -> dict:
    from src.domains.mgmt.public import create_provider
    _vcs = create_provider(provider)

    # D19：全局 bot token 走统一来源链（get_global_bot_token_for，新平台自动支持）
    from src.domains.mgmt.public import get_global_bot_token_for
    token = get_global_bot_token_for(provider)

    # R25.4/S96：platform_label 走平台卡 name（卡缺位回退 capitalize——
    # "gitcode".capitalize()="Gitcode" ≠ "GitCode"，卡 name 为权威展示名）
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
        # R21.3.2: 超时/5xx → 网络问题，不标记过期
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

    # R17.2.2/R21.2: 标记/清除 per-provider 过期 key
    for _prov, _res in results.items():
        _update_global_token_status(_prov, _res)

    platforms = dict(results)
    return {
        "platforms": platforms,
    }

def _mark_platform_bot_status(provider: str, token_status: str) -> None:
        # bot 健康态；一律走 mgmt public 写原语（幂等 UPDATE，任意拓扑）。
    try:
        from src.domains.mgmt import public as _mgmt_public

        _mgmt_public.mark_repo_platform_bot_status(provider, token_status)
    except Exception as e:
        log.warning(f"_mark_platform_bot_status({provider}, {token_status}) failed: {e}")

def _update_global_token_status(provider: str, result: dict):
    from src.domains.mgmt.public import set_meta_value, _invalidate_global_bot_cache
    status_key = f"global_{provider}_bot_token_status"

    if result["healthy"]:
        # R17.2.3: 200 → 清除过期标记
        set_meta_value(status_key, "")
        _invalidate_global_bot_cache()
        _mark_platform_bot_status(provider, "ok")
    elif result.get("error_type") == "auth":
        # R17.2.2: 401 → 标记过期
        set_meta_value(status_key, "expired")
        _invalidate_global_bot_cache()
        _mark_platform_bot_status(provider, "expired")

async def _verify_repo_bot_tokens():
    from src.domains.mgmt.public import create_provider
    from src.domains.mgmt.public import set_meta_value, _invalidate_global_bot_cache

    repos_to_check = []
    try:
        # S82/D58：凭据唯一权威=grape_t_repo_credentials（同理 managed_repos 列已冻结）。
        # 表归 **insight**：SQL 只留该域 public 一份，`*_any` 原语按拓扑自行路由
        # （自有 DSN → db_registry；单库/测试 → 进程库 + db_lock），本域不再留兜底 SQL。
        from src.domains.insight import public as _insight_health
        # S86/D62：provider 由 repo_key 前缀派生（parse_repo_key 单一入口），
        # 字面 cred_type→provider 映射表移除——第 5 平台自动纳入巡检；
        # bot 凭据族过滤保留（webhook_token 不是 bot token，不进巡检）
        from src.kernel.repo_key import parse_repo_key as _prk_health
        # D99：cred_type 归一——bot 凭据族='bot' 精确匹配（LIKE 反模式消除），
        # 非空 value 的过滤在 owner 侧同一份 SQL 里（与「空值凭据不巡检」原口径一致）
        for _repo_key_cred in _insight_health.list_repo_keys_with_nonempty_credential("bot"):
            repos_to_check.append((_repo_key_cred, _prk_health(_repo_key_cred)[0]))
    except Exception as e:
        log.warning(f"_verify_repo_bot_tokens: query failed: {e}")
        return

    if not repos_to_check:
        return

    # Issue #519: 检查任务启动日志（含仓库数，便于监控/对账检查窗口）
    log.info(f"bot_token_health: repo token check started ({len(repos_to_check)} repos)")

    # R17.2.10 + Issue #519: 分批执行，批内并发（asyncio.gather），
    # 单仓验证经 asyncio.to_thread 在线程池执行，不阻塞事件循环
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

    # 读取仓库级 token：F4/D106 改 rc 优先（grape_t_repo_credentials 唯一权威，
    # cred_type='bot'）；卡列空平台（gitee/gitlab 终态）无列可读。legacy 列
    # 回落仅 gitcode/github 存量行（与 RepoBotToken 同口径，退出 checklist
    # 见 token_resolver——列命中清零后删回落）。
    field = create_provider(provider).token_storage_field()
    token = ""
    try:
        from src.domains.mgmt.public import get_repo_credential_value
        token = get_repo_credential_value(repo_key, "bot")
    except Exception as e:
        log.warning(f"_verify_single_repo_token: rc read failed for {repo_key}: {e}")
    if not token and field:
        try:
            # managed_repos 归 mgmt：legacy 列名由 owner 白名单挑选（未登记列抛
            # KeyError），本域不再用进程库游标拼列名直发 SQL——三库拓扑下进程库
            # 没有 managed_repos（视图 0 → 1146），旧兜底必然被 except 吞成「无 token」
            from src.domains.mgmt import public as _mgmt_health
            raw = _mgmt_health.repo_bot_token_from_legacy_column_any(repo_key, field)
            if raw:
                # N3：列值通道加密，verify 前解密（明文兼容覆盖存量行）
                # legacy 列回落命中（下线判据=零命中）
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
        # R17.2.6: 200 → 清除过期标记
        _set_repo_bot_token_status(repo_key, "")
    except Exception as e:
        from src.domains.runtime.vcs.token_error import extract_http_status_from_exc
        http_code = extract_http_status_from_exc(e)
        if http_code == 401:
            # R17.2.5: 401 → 标记过期
            _set_repo_bot_token_status(repo_key, "expired")
            log.warning(f"bot_token_health: repo {repo_key} bot token expired (401)")
        else:
            # R21.3.7: 超时/5xx → 不标记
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
        # managed_repos 归 mgmt：兜底写走 owner 的任意拓扑原语（单库 → 进程库 +
        # db_lock；三库 → mgmt DSN 自提交），本域不再留 UPDATE 语句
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
            # R21.3.4: 超时/5xx 不计入 FAILURE_THRESHOLD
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
                    # R17.2.4: 仓库级 bot token 检查（Issue #519: async，不阻塞事件循环）
                    await _verify_repo_bot_tokens()
                finally:
                    release_lock("token_health_check")
            # 未抢到锁 = 其他实例在探活，跳过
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
    # 幂等：已有同协程任务则不重复启动
    for t in asyncio.all_tasks(loop):
        coro = t.get_coro()
        if coro is not None and getattr(coro, "__qualname__", "") == bot_token_health_loop.__qualname__ and not t.done():
            return t
    task = loop.create_task(bot_token_health_loop(), name="bot-token-health")
    return task
