#!/usr/bin/env python3
import os
import socket
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

_BACKLOG = 2048
_APP_IMPORT = "src.api.grape_worker_server:app"
_DEFAULT_PORT = 38083
_DEFAULT_HOST = "0.0.0.0"
_DEFAULT_WORKERS = 2


def listen_socket(host: str, port: int) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, port))
    s.listen(_BACKLOG)
    return s


def _requires_target(multiprocess_cls) -> bool:
    import inspect
    try:
        params = inspect.signature(multiprocess_cls).parameters
    except (TypeError, ValueError):
        return False
    target = params.get("target")
    return target is not None and target.default is inspect.Parameter.empty


def build_multiprocess(config, sock, multiprocess_cls=None, server_cls=None):
    if multiprocess_cls is None:
        from uvicorn.supervisors import Multiprocess as multiprocess_cls
    if server_cls is None:
        from uvicorn import Server as server_cls
    if _requires_target(multiprocess_cls):
        return multiprocess_cls(config, target=server_cls(config).run, sockets=[sock])
    try:
        return multiprocess_cls(config, sockets=[sock])
    except TypeError as e:
        if "target" not in str(e):
            raise
        return multiprocess_cls(config, target=server_cls(config).run, sockets=[sock])


def _run(sock: socket.socket, workers: int) -> None:
    import uvicorn
    config = uvicorn.Config(os.environ.get("GRAPE_WORKER_APP") or _APP_IMPORT,
                            workers=workers)
    if workers > 1:
        build_multiprocess(config, sock).run()
    else:
        server = uvicorn.Server(config=config)
        server.run(sockets=[sock])


def resolve_params() -> tuple:
    port = int(os.environ.get("GRAPE_WORKER_PORT") or os.environ.get("GRAPE_PORT")
               or _DEFAULT_PORT)
    host = os.environ.get("GRAPE_HOST") or _DEFAULT_HOST
    workers = int(os.environ.get("GRAPE_UVICORN_WORKERS") or str(_DEFAULT_WORKERS))
    return host, port, workers


def main() -> int:
    host, port, workers = resolve_params()
    try:
        sock = listen_socket(host, port)
    except OSError as e:
        print(f"[start-worker] bind {host}:{port} failed: {e}", file=sys.stderr, flush=True)
        return 1
    print(f"[start-worker] pre-bound {host}:{port} (backlog={_BACKLOG}, workers={workers})",
          flush=True)
    _run(sock, workers)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
