"""WeChat credential shape shared by the channel loop and the management API."""
from __future__ import annotations

import json
from typing import Any


def credentials_incomplete(config: Any) -> bool:
    """True when the installation still carries the app_id placeholder instead of a scanned bot token.

    A QR scan writes a bot token that differs from the bot id; a save without a
    real token leaves ``bot_token == app_id``. That shape only ever produces a
    session timeout from ilink, so it is a binding that never completed, not an
    account-level risk-control block. A config that is not a dict cannot carry a
    scanned token either, so it counts as incomplete.
    """
    if not isinstance(config, dict):
        return True
    token = str(config.get("bot_token") or config.get("app_secret") or "")
    app_id = str(config.get("app_id") or config.get("ilink_bot_id") or "")
    return not token or token == app_id


def installation_binding_incomplete(channel_type: Any, config: Any) -> bool:
    """Whether a stored installation is a WeChat row that never completed its scan.

    ``config`` may be the raw JSON string from the installation table or the
    already-decoded dict. Non-WeChat rows are never incomplete.
    """
    if str(channel_type or "").lower() != "wechat":
        return False
    if isinstance(config, str):
        try:
            config = json.loads(config or "{}")
        except Exception:
            return True
    return credentials_incomplete(config)
