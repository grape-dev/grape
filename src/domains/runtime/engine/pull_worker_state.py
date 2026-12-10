import json
import os

from src.kernel.config import log

STATE_ROOT = "/var/lib/grape/pull-worker"
WORKERS_SUBDIR = "workers"
# 身份键统一 credential_uid（uuid）；whoami 响应里的 credential_id（runtime_credentials
# 库内整型主键）无任何消费方，不落盘——落盘即 id 持久化形态（D18），删字段不加豁免。
_CACHE_FIELDS = ("name", "cred_type", "platform", "scope", "credential_uid")


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


def credential_key() -> str:
    return (os.environ.get("PULL_WORKER_CREDENTIAL_UID") or "").strip()[:8]


def state_dir() -> str:
    key = credential_key()
    if not key:
        log.warning("[pull] PULL_WORKER_CREDENTIAL_UID missing -- state cache uses the shared root")
        return os.path.join(STATE_ROOT, WORKERS_SUBDIR)
    return os.path.join(STATE_ROOT, WORKERS_SUBDIR, key)


def whoami_cache_path() -> str:
    return os.path.join(state_dir(), "whoami.json")


def read_whoami_cache() -> dict:
    try:
        with open(whoami_cache_path(), "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:  # noqa: BLE001 - cache miss is benign
        return {}


def write_whoami_cache(data: dict) -> None:
    try:
        path = whoami_cache_path()
        os.makedirs(state_dir(), exist_ok=True)
        safe = {k: data.get(k, "") for k in _CACHE_FIELDS}
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(safe, f, ensure_ascii=False)
    except Exception as e:  # noqa: BLE001 - best-effort cache
        log.warning(f"[pull] whoami cache write failed: {e}")