from __future__ import annotations

import hashlib

DEFAULT_VNODES = 50


def build_ring(instances: list, vnodes: int = DEFAULT_VNODES) -> list:
    ring: list = []
    for inst in instances:
        for _vn in range(vnodes):
            h = int(hashlib.md5(f"{inst}:{_vn}".encode()).hexdigest()[:8], 16)
            ring.append((h, inst))
    ring.sort()
    return ring


def owner(ring: list, key: str) -> str:
    if not ring:
        return ""
    h = int(hashlib.md5(key.encode()).hexdigest()[:8], 16)
    for hv, inst in ring:
        if hv >= h:
            return inst
    return ring[0][1]


def owners(ring: list, keys: list) -> dict:
    return {k: owner(ring, k) for k in keys}


__all__ = ["build_ring", "owner", "owners", "DEFAULT_VNODES"]
