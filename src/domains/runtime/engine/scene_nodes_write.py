from __future__ import annotations

import hashlib

UPDATED = "updated"
SKIPPED = "skipped"
MISMATCH = "mismatch"
FAILED = "failed"
LOCAL = "local"


def content_hash(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:12]


def write_scene_nodes(nodes_json: str, row_id: int, expected_hash: str, c,
                      now_iso: str, log=None, action: str = "scene_nodes_update") -> str:
    from src.kernel.domain_read import mgmt_lib

    _mg = mgmt_lib(foreign_only=True)
    if _mg is None:
        from src.domains.mgmt import public as _mgmt_scene_nodes

        _mgmt_scene_nodes.scene_nodes_write_by_id(nodes_json, now_iso, row_id, c)
        return LOCAL

    from src.kernel import cross_write

    _out: dict = {}

    def _apply() -> None:
        _out.update(_mg.set_scene_nodes(nodes_json, row_id=int(row_id),
                                        expected_hash=expected_hash or None))

    key = cross_write.unique_key(f"scene-nodes:{row_id}:{content_hash(nodes_json)}")
    res = cross_write.submit(
        "mgmt", action, key, {"rid": int(row_id), "nodes_json": nodes_json}, _apply)
    if res.get("status") == "duplicate":
        return SKIPPED
    if res.get("status") == "failed":
        if log is not None:
            log.warning(f"scene nodes write failed (queued for retry): row={row_id} "
                        f"err={res.get('error')}")
        return FAILED
    got = str(_out.get("action") or "")
    if got == "updated":
        return UPDATED
    if got == "skipped":
        return SKIPPED
    if got == "mismatch":
        if log is not None:
            log.warning(f"scene nodes write skipped: row={row_id} content changed "
                        f"concurrently (expected_hash mismatch), keep newer content")
        return MISMATCH
    if log is not None:
        log.warning(f"scene nodes write: unexpected lib result {got!r} for row={row_id}")
    return FAILED
