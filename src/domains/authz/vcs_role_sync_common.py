"""VCS 角色同步的通用存储与数值辅助。"""

from __future__ import annotations

import math
import os
from datetime import datetime, timezone

from src.domains.authz import db
from src.kernel.config import log


class CandidateScanError(RuntimeError):
    """候选扫描失败：调用方必须 fail-closed（不得当作空候选）。"""


class SnapshotScanError(RuntimeError):
    """快照/状态读取失败：调用方必须 fail-closed（不得当作空快照）。"""


def _canonical_repo_key(repo_key: str) -> str:
    from src.kernel.repo_key import parse_repo_key, to_repo_key
    try:
        prov, owner, repo = parse_repo_key(repo_key)
        if owner and repo:
            return f"{prov}:{owner}/{repo}" if prov else to_repo_key(f"{owner}/{repo}")
    except Exception:  # noqa: BLE001
        return repo_key
    return repo_key


def _subject_ref(uid) -> str:
    return f"grape:{uid}"


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return value


def _meta_get(key: str) -> str:
    try:
        row = db.conn().execute(
            "SELECT v FROM grape_t_auth_meta WHERE k=?", (key,)
        ).fetchone()
        return str(row["v"]) if row else ""
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] meta read failed key={key}: {exc}")
        return ""


def _meta_set(key: str, value) -> None:
    text = str(value)[:255]
    try:
        c = db.conn()
        cur = c.execute("SELECT v FROM grape_t_auth_meta WHERE k=?", (key,)).fetchone()
        if cur:
            c.execute("UPDATE grape_t_auth_meta SET v=? WHERE k=?", (text, key))
        else:
            c.execute("INSERT INTO grape_t_auth_meta(k,v) VALUES(?,?)", (key, text))
        c.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] meta write failed key={key}: {exc}")


def _meta_delete(key: str) -> None:
    try:
        c = db.conn()
        c.execute("DELETE FROM grape_t_auth_meta WHERE k=?", (key,))
        c.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] meta delete failed key={key}: {exc}")


def _mgmt_rows(name: str, params: tuple = (), *, strict: bool = False) -> list:
    try:
        from src.domains.mgmt.public import read_all_any
        return list(read_all_any(name, params) or ())
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[VCS_ROLE_SYNC] mgmt query failed name={name}: {exc}")
        if strict:
            raise
        return []


def _row_pair(row) -> tuple:
    if hasattr(row, "keys"):
        return row["k"], row["v"]
    return row[0], row[1]


def _parse_iso_utc(text: str) -> float | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _clamp_ratio(value: float, default: float) -> float:
    if not math.isfinite(value):
        return default
    return min(1.0, max(0.0, value))