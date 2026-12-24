import os
import time

from src.kernel.config import log

DEFAULT_DRAIN_FILE = "/tmp/grape-worker-draining"
DEFAULT_MAIN_DRAIN_FILE = "/tmp/grape-main-webhook-draining"
_DEFAULT_DRAIN_SECONDS = 5.0


def drain_file_path() -> str:
    return os.environ.get("GRAPE_DRAIN_FILE") or DEFAULT_DRAIN_FILE


def main_drain_file_path() -> str:
    return os.environ.get("GRAPE_MAIN_DRAIN_FILE") or DEFAULT_MAIN_DRAIN_FILE


def is_configured() -> bool:
    return bool(os.environ.get("GRAPE_DRAIN_FILE"))


def is_main_configured() -> bool:
    return bool(os.environ.get("GRAPE_MAIN_DRAIN_FILE"))


def _write_marker(path: str) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
    except Exception as e:
        log.warning(f"drain-state: write marker failed {path}: {e}")


def _remove_marker(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        log.debug(f"drain-state: marker absent on clear {path}")
    except Exception as e:
        log.warning(f"drain-state: remove marker failed {path}: {e}")


def begin_drain(path: "str | None" = None) -> None:
    if not is_configured():
        return
    _write_marker(path or drain_file_path())


def clear_drain(path: "str | None" = None) -> None:
    if not is_configured():
        return
    _remove_marker(path or drain_file_path())


def begin_main_drain(path: "str | None" = None) -> None:
    if not is_main_configured():
        return
    _write_marker(path or main_drain_file_path())


def clear_main_drain(path: "str | None" = None) -> None:
    if not is_main_configured():
        return
    _remove_marker(path or main_drain_file_path())


def is_draining(path: "str | None" = None) -> bool:
    if not is_configured():
        return False
    return os.path.exists(path or drain_file_path())


def is_main_draining(path: "str | None" = None) -> bool:
    if not is_main_configured():
        return False
    return os.path.exists(path or main_drain_file_path())


def drain_seconds() -> float:
    raw = os.environ.get("GRAPE_DRAIN_SECONDS", "")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_DRAIN_SECONDS
    return max(0.0, val)
