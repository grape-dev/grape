from __future__ import annotations

import json
from typing import Any


def credentials_incomplete(config: Any) -> bool:
    if not isinstance(config, dict):
        return True
    token = str(config.get("bot_token") or config.get("app_secret") or "")
    app_id = str(config.get("app_id") or config.get("ilink_bot_id") or "")
    return not token or token == app_id


def installation_binding_incomplete(channel_type: Any, config: Any) -> bool:
    if str(channel_type or "").lower() != "wechat":
        return False
    if isinstance(config, str):
        try:
            config = json.loads(config or "{}")
        except Exception:
            return True
    return credentials_incomplete(config)
