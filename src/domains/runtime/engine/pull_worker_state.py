"""Pull worker 状态层（whoami 快照缓存）。

目录口径（2026-12-07 裁定，与 cloud_worker 的 state 布局对齐）：

  /var/lib/grape/pull-worker/           状态根（角色全称，不改名）
      workers/<cred_uid8>/whoami.json   每凭据一个目录（实例键 = credential_uid[:8]）

键化是必须的：ruling 20 允许一台 ECS 接多个 grape server（每 server 一个机器凭据），
12-07 之前的拉取路径是「状态根 + whoami.json」这一层，两个凭据同机时互相覆盖 ——
表现为日志里 rename 抖动（A->B->A）和缓存里最后写入者的名字。缺陷来自两处写者口径
分叉：install-pull.sh 早已按 <root>/<key> 写，worker 侧仍写未键化的根路径。

缓存内容按 cloud_worker 的口径只存安全字段（whoami 响应本就无凭证字段），权限 0600。
"""
import json
import os

from src.kernel.config import log

STATE_ROOT = "/var/lib/grape/pull-worker"
WORKERS_SUBDIR = "workers"
# 身份键统一 credential_uid（uuid）；whoami 响应里的 credential_id（runtime_credentials
# 库内整型主键）无任何消费方，不落盘——落盘即 id 持久化形态（D18），删字段不加豁免。
_CACHE_FIELDS = ("name", "cred_type", "platform", "scope", "credential_uid")


def env_float(name: str, default: float) -> float:
    """Parse an env interval safely: a dirty value (`30s`, empty) must not make
    callers fail to import (pull_worker is a systemd unit -- an import error
    there is a respawn loop forever). Shared here so thin callers stay thin:
    pull_worker.py lives under a hard line budget (test_pull_worker_line_budget)."""
    try:
        return float(os.environ.get(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


def credential_key() -> str:
    """实例键 = credential_uid[:8]（与 install-pull.sh / unit 名同一口径）。"""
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
    """存 whoami 快照（只存安全字段，0600；写失败只告警，不影响主链路）。"""
    try:
        path = whoami_cache_path()
        os.makedirs(state_dir(), exist_ok=True)
        safe = {k: data.get(k, "") for k in _CACHE_FIELDS}
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(safe, f, ensure_ascii=False)
    except Exception as e:  # noqa: BLE001 - best-effort cache
        log.warning(f"[pull] whoami cache write failed: {e}")