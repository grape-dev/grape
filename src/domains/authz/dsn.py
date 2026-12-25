
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote, urlparse

DEFAULT_ENV_FILE = "/etc/grape-authz/env"
DEFAULT_ENV_NAME = "GRAPE_AUTHZ_DSN"


def resolve_dsn(env_name: str = DEFAULT_ENV_NAME, env_file: str = DEFAULT_ENV_FILE) -> str:
    env = os.environ.get(env_name, "").strip()
    if env:
        return env
    path = Path(env_file)
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith(env_name + "="):
                return line.split("=", 1)[1].strip()
    return ""


def parse_mysql_dsn(dsn: str) -> dict:
    u = urlparse(dsn)
    return {
        "host": u.hostname,
        "port": u.port or 3306,
        "user": unquote(u.username or ""),
        "password": unquote(u.password or ""),
        "database": (u.path or "").lstrip("/"),
    }


def mysql_connect_kwargs(dsn: str, **overrides) -> dict:
    kwargs = parse_mysql_dsn(dsn)
    kwargs.setdefault("charset", "utf8mb4")
    kwargs.update(overrides)
    return kwargs
