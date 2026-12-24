from .catalog import EVENT_CATALOG, seed
from .ddl import OBS_TRACK_DDL_LIST
from .routes import router
from .store import start_writer, stats

__all__ = [
    "OBS_TRACK_DDL_LIST",
    "EVENT_CATALOG",
    "router",
    "bootstrap",
    "stats",
]


def bootstrap() -> None:
    from src.kernel.config import log

    try:
        from src.kernel.db_registry import cursor_for

        with cursor_for("insight", write=True) as c:
            added = seed(c)
        log.info(f"obs-track: 事件目录播种完成（新增 {added} 条）")
    except Exception as e:
        log.warning(f"obs-track: 事件目录播种失败: {e}")

    try:
        start_writer()
        log.info("obs-track: 后台写入线程已启动")
    except Exception as e:
        log.warning(f"obs-track: 写入线程启动失败: {e}")
