from __future__ import annotations

import json

from src.kernel.config import log
from src.kernel.ttl_cache import TTLCache, env_ttl_seconds

PLUGIN_CATEGORY_CACHE = TTLCache(
    "plugin-categories",
    ttl_provider=lambda: env_ttl_seconds("PLUGIN_CATEGORY_CACHE_TTL"),
)
PLUGIN_USAGE_CACHE = TTLCache(
    "plugin-usage",
    ttl_provider=lambda: env_ttl_seconds("PLUGIN_USAGE_CACHE_TTL"),
)


def invalidate_plugin_usage_cache() -> None:
    PLUGIN_USAGE_CACHE.invalidate()


def _load_plugin_categories() -> list[dict]:
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        rows = c.execute(
            "SELECT id, name, slug, icon, order_num FROM grape_t_plugin_category "
            "WHERE is_active=1 ORDER BY order_num, id"
        ).fetchall()
    return [
        {"id": r[0], "name": r[1], "slug": r[2] or "", "icon": r[3] or "",
         "order_num": r[4] or 0}
        for r in rows
    ]


def plugin_categories() -> list[dict]:
    return PLUGIN_CATEGORY_CACHE.get_or_compute("all", _load_plugin_categories)


def _build_plugin_usage_map() -> dict:
    from src.kernel.session_manager import db, db_lock

    usage_map: dict[str, int] = {}
    try:
        with db_lock:
            _uc = db.cursor()
            _usage_rows = _uc.execute(
                "SELECT nodes_json FROM devops_pipeline_scene"
            ).fetchall()
        for _r in _usage_rows:
            try:
                _nodes = json.loads(_r[0]) if _r[0] else []
            except Exception as exc:
                log.debug("plugin usage nodes_json parse skipped: %s", type(exc).__name__)
                continue
            for _n in (_nodes or []):
                for _pn in ((_n.get("plugins") if isinstance(_n, dict) else None) or []):
                    _pn = str(_pn).strip()
                    if _pn:
                        usage_map[_pn] = usage_map.get(_pn, 0) + 1
    except Exception as _ue:
        log.warning("plugins usage_map build failed: %s", _ue)
        raise
    return usage_map


def plugin_usage_map() -> dict:
    try:
        return PLUGIN_USAGE_CACHE.get_or_compute("all", _build_plugin_usage_map)
    except Exception:
        return {}