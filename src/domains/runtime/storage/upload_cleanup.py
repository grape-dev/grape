import asyncio
import logging
import os

from src.kernel.config import log
from src.kernel.session_manager import db, db_lock

logger = logging.getLogger(__name__)
_bg_tasks: set[asyncio.Task] = set()

_CLEANUP_INTERVAL = 3600.0
_MAX_TEMP_AGE_HOURS = 24
_LOCK_KEY = "upload_cleanup"
_LOCK_TTL = 300


def _cleanup_temp_files():
    from src.kernel.lock import acquire_lock, release_lock
    from src.domains.mgmt.public import list_temp_uploaded_files_before, hard_delete_uploaded_file

    acquired = acquire_lock(_LOCK_KEY, ttl=_LOCK_TTL)
    if not acquired:
        log.info("Upload cleanup: lock contention, skipped (another instance is running)")
        return

    try:
        temp_files = list_temp_uploaded_files_before(_MAX_TEMP_AGE_HOURS)
        if not temp_files:
            return

        cleaned = 0
        for f in temp_files:
            file_key = f.get("file_key", "")
            file_id = f.get("id", 0)
            if not file_key:
                hard_delete_uploaded_file(file_id)
                cleaned += 1
                continue

            try:
                from src.domains.runtime.storage import get_storage
                storage = get_storage()
                if storage:
                    storage.delete_object(file_key)
                else:
                    static_dir = os.path.join(os.path.dirname(__file__), "..", "..", "..", "api", "frontend", "shell", "uploads", "scene-icons")
                    local_path = os.path.join(static_dir, os.path.basename(file_key))
                    if os.path.exists(local_path):
                        os.remove(local_path)
            except Exception as e:
                logger.warning(f"Upload cleanup: delete file '{file_key}' failed: {e}")

            hard_delete_uploaded_file(file_id)
            cleaned += 1

        if cleaned > 0:
            log.info(f"Upload cleanup: removed {cleaned} temp files (age > {_MAX_TEMP_AGE_HOURS}h)")
    finally:
        release_lock(_LOCK_KEY)


_ATTACH_MAX_AGE_HOURS = 48


def _cleanup_stale_attachments():
    from datetime import datetime, timedelta, timezone
    from src.kernel.lock import acquire_lock, release_lock
    from src.kernel.config import OBS_PREFIX

    acquired = acquire_lock("attach_cleanup", ttl=_LOCK_TTL)
    if not acquired:
        log.info("Attachment cleanup: lock contention, skipped")
        return

    try:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=_ATTACH_MAX_AGE_HOURS)
        cleaned = 0

        from src.domains.runtime.storage import get_storage
        storage = get_storage()

        if storage:
            prefix = (OBS_PREFIX or "").strip("/")
            _attach_prefix = f"{prefix}/issue_attachments/"
            cursor = ""
            while True:
                items, cursor = storage.list_objects_with_meta(_attach_prefix, cursor=cursor, limit=1000)
                for item in items:
                    key = item["key"]
                    last_mod = item.get("last_modified", "")
                    if not last_mod:
                        continue
                    try:
                        mod_dt = datetime.fromisoformat(last_mod.replace("Z", "+00:00"))
                    except Exception:
                        continue
                    if mod_dt < cutoff:
                        storage.delete_object(key)
                        cleaned += 1
                if not cursor:
                    break
        else:
            # 本地模式：扫描目录按文件修改时间判断
            _ATTACH_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "data", "issue_attachments")
            _ATTACH_DIR = os.path.abspath(_ATTACH_DIR)
            if not os.path.isdir(_ATTACH_DIR):
                return
            import shutil
            for owner in os.listdir(_ATTACH_DIR):
                owner_dir = os.path.join(_ATTACH_DIR, owner)
                if not os.path.isdir(owner_dir):
                    continue
                for repo in os.listdir(owner_dir):
                    repo_dir = os.path.join(owner_dir, repo)
                    if not os.path.isdir(repo_dir):
                        continue
                    for issue_dir_name in os.listdir(repo_dir):
                        issue_dir = os.path.join(repo_dir, issue_dir_name)
                        if not os.path.isdir(issue_dir):
                            continue
                        all_stale = True
                        for fname in os.listdir(issue_dir):
                            fpath = os.path.join(issue_dir, fname)
                            if not os.path.isfile(fpath):
                                continue
                            try:
                                mtime = datetime.fromtimestamp(os.path.getmtime(fpath), tz=timezone.utc)
                                if mtime >= cutoff:
                                    all_stale = False
                                    break
                            except Exception:
                                pass
                        if all_stale:
                            shutil.rmtree(issue_dir, ignore_errors=True)
                            cleaned += 1

        if cleaned > 0:
            log.info(f"Attachment cleanup: removed {cleaned} stale attachment objects (age > {_ATTACH_MAX_AGE_HOURS}h)")
    finally:
        release_lock("attach_cleanup")


def _sweep_leaked_tmp_dirs():
    import glob
    import shutil
    import tempfile
    import time
    patterns = [os.path.join(tempfile.gettempdir(), "scene_sync_zip_*")]
    swept = 0
    for pattern in patterns:
        for d in glob.glob(pattern):
            try:
                if time.time() - os.path.getmtime(d) > _MAX_TEMP_AGE_HOURS * 3600:
                    shutil.rmtree(d, ignore_errors=True)
                    swept += 1
            except OSError:
                pass
    if swept:
        log.info(f"Upload cleanup: swept {swept} leaked sync temp dirs (>24h)")


async def _upload_cleanup_worker(interval: float = _CLEANUP_INTERVAL):
    from src.domains.runtime.engine.task_lock import run_with_distributed_lock
    await asyncio.sleep(300)
    while True:
        try:
            async with run_with_distributed_lock("upload_cleanup", ttl=600) as acquired:
                if acquired:
                    _cleanup_temp_files()
                    _cleanup_stale_attachments()
                    _sweep_leaked_tmp_dirs()
                else:
                    logger.debug("upload cleanup: lock held by another worker, skipping")
        except asyncio.CancelledError:
            logger.info("Upload cleanup worker cancelled")
            raise
        except Exception:
            logger.exception("Upload cleanup run failed")
        await asyncio.sleep(interval)


def start_upload_cleanup_scheduler():
    t = asyncio.create_task(_upload_cleanup_worker(_CLEANUP_INTERVAL), name="upload-cleanup")
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)
    log.info(f"Upload cleanup scheduler started (interval={_CLEANUP_INTERVAL}s, max_age={_MAX_TEMP_AGE_HOURS}h)")


async def stop_upload_cleanup_scheduler():
    for t in _bg_tasks:
        t.cancel()
    await asyncio.gather(*_bg_tasks, return_exceptions=True)
    log.info("Upload cleanup scheduler stopped")
