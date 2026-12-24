import os
import socket


def engine_host() -> str:
    explicit = (os.environ.get("GRAPE_HOSTNAME") or "").strip()
    if explicit:
        return explicit
    try:
        return socket.gethostname() or "unknown"
    except Exception:
        return "unknown"
