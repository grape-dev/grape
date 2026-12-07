"""authz 部署前置检查（只读；干跑即 GO/NO-GO）。

在目标机执行：
  python scripts/authz_preflight.py --base-dir /var/tmp/grape-dev-ch --port 38085

只做检查，不改任何东西：
  1. 运行树 / apps/authz / venv/python 是否就位
  2. 端口是否空闲（--allow-port-busy 可跳过，用于"停旧之前"预检）
  3. 环境文件是否存在且 600（--skip-env）
  4. DSN 是否可达、目标库表数（--skip-db；缺 DSN 也按跳过）
  5. 旧 grape-auth 是否仍在跑（只报告，不判失败）

退出码：0=GO；1=NO-GO（逐条列出原因）。
"""

from __future__ import annotations

import argparse
import os
import socket
import stat
import sys
from pathlib import Path


def _check_port(port: int) -> tuple[bool, str]:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", port))
        return True, "free"
    except OSError as exc:
        return False, f"in use ({exc})"
    finally:
        sock.close()


def _check_tree(base: Path, require_venv: bool = True) -> list[str]:
    problems = []
    if not base.exists():
        return [f"base dir missing: {base}"]
    if not (base / "apps" / "authz" / "main.py").exists():
        problems.append(f"apps/authz/main.py missing under {base}")
    if not (base / "src" / "domains" / "authz" / "service.py").exists():
        problems.append(f"src/domains/authz missing under {base}")
    if require_venv:
        venv = base / "venv" / "bin" / "python"
        if not venv.exists():
            problems.append(f"venv python missing: {venv}")
    return problems


def _read_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists():
        return data
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        data[key.strip()] = value.strip()
    return data


def _check_env(path: Path) -> tuple[list[str], dict[str, str]]:
    problems: list[str] = []
    env = _read_env_file(path)
    if not path.exists():
        return [f"env file missing: {path}"], env
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode != 0o600:
        problems.append(f"env file mode {oct(mode)} != 0o600")
    for key in ("GRAPE_AUTHZ_DSN", "GRAPE_AUTHZ_TOKEN"):
        if not env.get(key):
            problems.append(f"env missing {key}")
    return problems, env


def _check_db(env: dict[str, str]) -> tuple[list[str], list[str]]:
    """返回 (problems, notes)。只 SELECT/SHOW。"""
    problems: list[str] = []
    notes: list[str] = []
    dsn = env.get("GRAPE_AUTHZ_DSN", "").strip()
    if not dsn:
        return problems, ["DSN 未配置，按跳过处理"]
    if not dsn.startswith("mysql://"):
        return problems, [f"DSN 非 mysql（{dsn.split(':')[0]}），跳过连通性"]
    try:
        import pymysql
        from urllib.parse import unquote, urlparse

        u = urlparse(dsn)
        conn = pymysql.connect(
            host=u.hostname, port=u.port or 3306, user=unquote(u.username or ""),
            password=unquote(u.password or ""), database=(u.path or "").lstrip("/"),
            connect_timeout=5, charset="utf8mb4",
        )
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.execute("SHOW TABLES")
            tables = [list(r.values())[0] for r in cur.fetchall()]
        conn.close()
        notes.append(f"DB 可达，表数={len(tables)}")
    except Exception as exc:  # noqa: BLE001 —— 连不上就是 NO-GO
        problems.append(f"DB 不可达: {str(exc)[:160]}")
    return problems, notes


def _old_unit() -> str:
    import subprocess

    try:
        out = subprocess.run(["systemctl", "is-active", "grape-auth.service"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or out.stderr.strip()
    except Exception as exc:  # noqa: BLE001
        return f"n/a ({str(exc)[:60]})"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-dir", default="/var/tmp/grape-dev-ch")
    parser.add_argument("--port", type=int, default=38085)
    parser.add_argument("--env-file", default="/etc/grape-authz/env")
    parser.add_argument("--allow-port-busy", action="store_true")
    parser.add_argument("--skip-env", action="store_true")
    parser.add_argument("--skip-db", action="store_true")
    parser.add_argument("--skip-venv", action="store_true")
    args = parser.parse_args()

    problems: list[str] = []
    notes: list[str] = []

    base = Path(args.base_dir)
    problems += _check_tree(base, require_venv=not args.skip_venv)
    notes.append(f"tree={base}")

    ok, detail = _check_port(args.port)
    if not ok:
        message = f"port {args.port} {detail}"
        (notes if args.allow_port_busy else problems).append(
            ("WARN " if args.allow_port_busy else "") + message)

    env: dict[str, str] = {}
    if not args.skip_env:
        env_problems, env = _check_env(Path(args.env_file))
        problems += env_problems
    else:
        env = _read_env_file(Path(args.env_file))
        notes.append(f"env check skipped: {args.env_file}")

    if not args.skip_db:
        db_problems, db_notes = _check_db(env)
        problems += db_problems
        notes += db_notes
    else:
        notes.append("db check skipped")

    notes.append(f"old grape-auth: {_old_unit()}")

    for note in notes:
        print(f"INFO  {note}")
    for problem in problems:
        print(f"FAIL  {problem}")
    print("-" * 50)
    if problems:
        print(f"NO-GO（{len(problems)} 项）")
        return 1
    print("GO")
    return 0


if __name__ == "__main__":
    sys.exit(main())