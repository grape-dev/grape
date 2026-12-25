
import asyncio

import logging

from src.kernel.config import log

from src.kernel.session_manager import db, db_lock

from src.kernel.mysql_compat import get_db_backend

logger = logging.getLogger(__name__)

_bg_tasks: set[asyncio.Task] = set()

_COOLDOWN_INTERVAL = 86400.0

_COOLDOWN_DAYS = 30

_INITIAL_DELAY = 300.0

def _get_expired_accounts() -> list[int]:
    try:
        with db_lock:
            c = db.cursor()
            if get_db_backend() == "mysql":
                c.execute(
                    "SELECT id FROM grape_accounts "
                    "WHERE status=3 AND updated_at < DATE_SUB(NOW(), INTERVAL %s DAY)",
                    (_COOLDOWN_DAYS,),
                )
            else:
                import time as _t
                from datetime import datetime, timedelta
                cutoff = (datetime.now() - timedelta(days=_COOLDOWN_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
                c.execute(
                    "SELECT id FROM grape_accounts "
                    "WHERE status=3 AND updated_at < ?",
                    (cutoff,),
                )
            return [row[0] for row in c.fetchall()]
    except Exception as e:
        log.warning(f"Cooldown: query expired accounts failed: {e}")
        return []

def _anonymize_account(user_id: str):
    from src.domains.mgmt.auth import audit as auth_audit
    import time as _t

    org_id = None
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT id FROM organization WHERE owner_id=? AND is_personal=1",
                (user_id,),
            )
            org_row = c.fetchone()
            if org_row:
                org_id = org_row[0]
    except Exception:
        pass

    try:
        with db_lock:
            c = db.cursor()
            now = _t.strftime("%Y-%m-%d %H:%M:%S")

            c.execute(
                "UPDATE grape_accounts SET status=2, updated_at=? "
                "WHERE id=? AND status=3",
                (now, user_id),
            )
            if c.rowcount == 0:
                return

            c.execute(
                "DELETE FROM external_identities WHERE grape_user_id=?",
                (user_id,),
            )

            if org_id:
                c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
                c.execute("DELETE FROM organization WHERE id=?", (org_id,))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (user_id,))
            from src.kernel.domain_read import runtime_lib as _rt_lib_purge
            _rt_purge = _rt_lib_purge(foreign_only=True)
            if _rt_purge is not None:
                try:
                    from src.kernel import cross_write as _xw_purge
                    _rt_purge_ok = _rt_purge
                    _res_purge = _xw_purge.submit(
                        "runtime", "user_rows_purge",
                        _xw_purge.unique_key(f"user-purge:{user_id}"),
                        {"user_id": str(user_id)},
                        lambda: _rt_purge_ok.purge_user_rows(str(user_id)))
                    if _res_purge.get("status") == "failed":
                        log.warning(f"anonymize: runtime purge queued for retry: "
                                    f"{_res_purge.get('error')}")
                except Exception as _e_purge:
                    log.warning(f"anonymize: runtime purge via lib failed, fallback to local SQL: "
                                f"{_e_purge}")
                    _rt_purge = None
            if _rt_purge is None:
                from src.domains.runtime import public as _rt_public
                _rt_public.purge_user_rows(str(user_id), cursor=c)
            c.execute("DELETE FROM user_feedback WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM user_credentials WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM api_tokens WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM session_api_tokens WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM scene_likes WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM skill_likes WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM org_member WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM feishu_onboard_task WHERE user_id=?", (user_id,))
            c.execute("UPDATE unified_user_mapping SET gitcode_user='', github_login='', feishu_open_id='', feishu_name='', app_id='' WHERE user_id=?",
                      (user_id,))

            c.execute(
                "UPDATE grape_accounts SET username=?, email=NULL, "
                "password_hash='', nickname='', avatar_url='', "
                "updated_at=? WHERE id=?",
                (f"deleted_{user_id}", now, user_id),
            )

            db.commit()
    except Exception as e:
        try:
            db.rollback()
        except Exception:
            pass
        log.warning(f"Cooldown: anonymize failed for user {user_id}: {e}")
        return

    try:
        auth_audit.log_audit("account_anonymized", user_id=user_id,
                             detail={"username": f"deleted_{user_id}"})
    except Exception as e:
        log.warning(f"Cooldown: Step 5 failed for user {user_id}: {e}")

    log.info(f"Cooldown: user {user_id} anonymized")

def _cleanup_login_failures():
    import time
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 86400))
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM login_failures WHERE created_at < ?",
                (cutoff,),
            )
            db.commit()
            deleted = c.rowcount
        if deleted:
            log.info(f"Cooldown: cleaned {deleted} expired login_failures records")
    except Exception as e:
        log.warning(f"Cooldown: cleanup login_failures failed: {e}")

def _cleanup_audit_logs():
    from src.api.audit_boot import audit_enabled
    if audit_enabled():
        try:
            from src.domains.mgmt.audit.retention import cleanup

            result = cleanup(
                db, db_lock,
                dialect=("mysql" if get_db_backend() == "mysql" else "sqlite"),
                on_error=lambda exc: log.warning(
                    f"Cooldown: audit retention failed: {exc}"),
            )
            if result["deleted"]:
                log.info(f"Cooldown: audit retention deleted={result['deleted']} "
                         f"archived={result.get('archived', 0)} "
                         f"batches={result['batches']} days={result['days']} "
                         f"cutoff={result['cutoff']}")
            return
        except Exception as e:
            log.warning(f"Cooldown: audit retention unavailable, fallback to direct cleanup: {e}")

    from src.domains.mgmt.audit.retention import cutoff_local, retention_days
    days = retention_days()
    cutoff = cutoff_local(days)
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM audit_logs WHERE created_at < ?",
                (cutoff,),
            )
            db.commit()
            deleted = c.rowcount
        if deleted:
            log.info(f"Cooldown: cleaned {deleted} expired audit_logs records (>{days} days)")
    except Exception as e:
        log.warning(f"Cooldown: cleanup audit_logs failed: {e}")

def run_cooldown_cleanup():
    from src.kernel.lock import acquire_lock, release_lock

    _LOCK_KEY = "cooldown_cleanup"
    _LOCK_TTL = 600

    if not acquire_lock(_LOCK_KEY, ttl=_LOCK_TTL):
        log.info("Cooldown: lock contention, skipped (another instance is running)")
        return

    try:
        _cleanup_login_failures()
        _cleanup_audit_logs()

        expired = _get_expired_accounts()
        if not expired:
            return
        log.info(f"Cooldown: {len(expired)} accounts to anonymize")
        for uid in expired:
            try:
                _anonymize_account(uid)
            except Exception as e:
                log.warning(f"Cooldown: failed to anonymize user {uid}: {e}")
                continue
        log.info(f"Cooldown: cleanup done ({len(expired)} processed)")
    finally:
        release_lock(_LOCK_KEY)

async def _cooldown_worker(interval: float = _COOLDOWN_INTERVAL):
    await asyncio.sleep(_INITIAL_DELAY)
    while True:
        try:
            await asyncio.to_thread(run_cooldown_cleanup)
        except Exception as e:
            log.warning(f"Cooldown worker error: {e}")
        await asyncio.sleep(interval)

def start_cooldown_scheduler():
    t = asyncio.create_task(_cooldown_worker())
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)
    log.info("Cooldown scheduler started")

async def stop_cooldown_scheduler():
    for t in _bg_tasks:
        t.cancel()
    await asyncio.gather(*_bg_tasks, return_exceptions=True)
