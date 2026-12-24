"""authz DSN 解析与 MySQL 连接参数构造的单一实现。

供 authz db、对账/回填/备份脚本共用，避免同一套解析与连接逻辑散落多份。
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote, urlparse

DEFAULT_ENV_FILE = "/etc/grape-authz/env"
DEFAULT_ENV_NAME = "GRAPE_AUTHZ_DSN"


def resolve_dsn(env_name: str = DEFAULT_ENV_NAME, env_file: str = DEFAULT_ENV_FILE) -> str:
    """环境变量优先，其次读取部署环境文件中的同名键。"""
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
    """把 mysql:// DSN 解析为 pymysql.connect 基础参数。"""
    u = urlparse(dsn)
    return {
        "host": u.hostname,
        "port": u.port or 3306,
        "user": unquote(u.username or ""),
        "password": unquote(u.password or ""),
        "database": (u.path or "").lstrip("/"),
    }


def mysql_connect_kwargs(dsn: str, **overrides) -> dict:
    """返回 pymysql.connect 参数字典；调用方可追加 charset/autocommit/cursorclass 等。"""
    kwargs = parse_mysql_dsn(dsn)
    kwargs.setdefault("charset", "utf8mb4")
    kwargs.update(overrides)
    return kwargs
