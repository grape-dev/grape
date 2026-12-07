"""埋点域（insight）—— 收数、事件目录、维度换码。

对外只暴露四样，接线就四处：

- `OBS_TRACK_DDL_LIST`  给 `db_setup` 建表（8 张，含审计表）
- `router`              给 `grape_insight_server` include_router
- `bootstrap()`         insight 进程启动时调用：播种目录 + 启动写入线程（幂等）
- `stats()`             运维视角的队列水位/丢弃计数

设计约束见方案 §6：约束在 insight 域、写不跨库、热路径不查用户表。
"""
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
    """建表之后调用一次：播种事件目录 + 启动后台写入线程。任何一步失败都只告警。"""
    from src.kernel.config import log

    try:
        # A11：域表只许域连接取数——播种走 cursor_for("insight")，不再拿进程主库 + db_lock
        from src.kernel.db_registry import cursor_for

        with cursor_for("insight", write=True) as c:
            added = seed(c)
        log.info(f"obs-track: 事件目录播种完成（新增 {added} 条）")
    except Exception as e:  # noqa: BLE001 - 播种失败不该阻断进程启动
        log.warning(f"obs-track: 事件目录播种失败: {e}")

    try:
        start_writer()
        log.info("obs-track: 后台写入线程已启动")
    except Exception as e:  # noqa: BLE001
        log.warning(f"obs-track: 写入线程启动失败: {e}")